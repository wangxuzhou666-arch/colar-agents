#!/usr/bin/env python3
"""worker_run 后三个模块的离线判别力自证，直接调用里面的函数：
  worker_run_plan.py     看懂一条命令要什么：哪些文件送、哪些结果取、哪些环境要重建、哪些地方看不准
  worker_run_inside.py   沙箱里那一段：检出、变成主命令、改动清单、node_modules 缓存
  worker_run_remote.py   沙箱外那一半：任务的结局、准入、起停和清理、取回、沙箱属性、状态、自动上锁
不连 ssh，不用 sudo，不装真的依赖。Mac 侧入口的测试在 test_worker_run.sh，systemd 沙箱的真实效果在 test_worker_run_live.sh。

跑法：python3 scripts/hooks/tests/test_worker_run_parts.py [类名或方法名里的关键字]       Mac 自带的 3.9 和 Linux 上都能跑
变异验证：SCRIPTS=<放着改坏的模块的目录> python3 本脚本 → 对应用例必须转红。
表里的一行算一个用例。转红的打印「FAIL: 用例 · 行」，最后一行是汇总。
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path, PurePath
from types import SimpleNamespace
from typing import NamedTuple, Optional
from unittest import mock

SCRIPTS = Path(os.environ.get("SCRIPTS") or Path(__file__).resolve().parents[2]).resolve()
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))
import worker_run_inside as inside  # noqa: E402 — 从哪个目录 import 要先定好
import worker_run_plan as planning  # noqa: E402
import worker_run_remote as remote  # noqa: E402

G = 1024 ** 3
DAY = 86400
JOB = "20260101-000000-aaaa"
real_run_as_root, real_vault_state = remote.run_as_root, remote.vault_state


def pick_temp_base() -> str:
    """不能落在 Linux 的 /tmp 下：planning.absolute 会把 /tmp 改写成 /private/tmp（Mac 上两者是同一处），造出来的路径就对不上了。"""
    base = os.path.realpath(tempfile.gettempdir())
    if base != "/tmp" and not base.startswith("/tmp/"):
        return base
    return "/private/tmp" if os.path.isdir("/private/tmp") else "/var/tmp"


TEMP_BASE = pick_temp_base()


def isolate_git() -> None:
    """从 git hook 里跑的时候 GIT_DIR 这些都设着，测试仓的命令会落到别的仓上；个人配置也不该影响结果。"""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        del os.environ[name]
    os.environ.update({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    for role in ("AUTHOR", "COMMITTER"):
        os.environ.update({f"GIT_{role}_NAME": "t", f"GIT_{role}_EMAIL": "t@example.invalid"})


def write(path: Path, text: str = "", mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def git(folder: Path, *argv: str, stdin: str = "", **env: str) -> str:
    done = subprocess.run(["git", "-C", str(folder), *argv], input=stdin, capture_output=True, text=True, env={**os.environ, **env}, check=False)
    assert done.returncode == 0, f"git {argv}：{done.stderr}"
    return done.stdout.rstrip("\n")


def commit_all(folder: Path) -> str:
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "x")
    return git(folder, "rev-parse", "HEAD")


class Case(unittest.TestCase):
    """每个用例一个临时目录 self.root，用完就删。"""
    maxDiff = None

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="worker-parts-", dir=TEMP_BASE))
        self.addCleanup(shutil.rmtree, self.root)

    def row(self, label: str):
        return self.subTest(case=label)

    def same(self, label: str, got, want) -> None:
        with self.row(label):
            self.assertEqual(got, want)

    def swap(self, target, **replacements) -> None:
        for name, value in replacements.items():
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def set_env(self, **values: str) -> None:
        patch = mock.patch.dict(os.environ, values)
        patch.start()
        self.addCleanup(patch.stop)


# ───────────────────────── worker_run_plan：文件和位置 ─────────────────────────

class FilesToSend(Case):
    def test_secret_names(self):
        """名字像不像密钥"""
        for name in (".env", ".env.local", ".ENV.production", "id_rsa", "id_ed25519.pub", "server.pem", "tls/server.KEY", "access_token.json",
                     "api-tokens.txt", "client_secret.json", "aws_credentials", "secrets/db.py", "app/Secret/a.py", "credentials/a.py",
                     ".ssh/config", "backup/.aws/config", "cookies.sqlite", ".npmrc", ".netrc"):
            self.same(f"{name} 像", planning.looks_secret(PurePath(name)), True)
        for name in ("tokenizer.py", "tokenise.py", "src/detokenizer.ts", "tokens/colors.ts", "env.py", "src/environment.ts", "key.py",
                     "monkey.py", "identity.py", "pem/reader.py", "cookie_banner.tsx"):
            self.same(f"{name} 不像", planning.looks_secret(PurePath(name)), False)

    def test_source_files(self):
        """算不算源码"""
        for name, size, want in (("a.py", 10, True), ("A.PY", 10, True), ("Makefile", 10, True), ("package.json", 10, True), ("run.sh", 10, True),
                                 ("rows.json", 10, False), ("notes.md", 10, False), ("photo.png", 10, False),
                                 ("exactly-1M.py", 1048576, True), ("over-1M.py", 1048577, False)):
            path = write(self.root / name)
            os.truncate(path, size)
            self.same(name, planning.is_source(path), want)

    def test_reason_to_hold(self):
        """未跟踪的文件为什么不送"""
        top = self.root / "secrets/demo"            # 上级目录叫什么不该影响仓里的文件
        for name in ("src/a.py", ".env.local", "secrets/db.py", "rows.csv", "big.py", "nested/a.py"):
            write(top / name)
        os.truncate(top / "big.py", 1048577)
        write(self.root / "elsewhere.py")
        (top / "inner.py").symlink_to("src/a.py")
        (top / "outer.py").symlink_to(self.root / "elsewhere.py")
        outside, secret, not_source = "指向仓外的链接 / 嵌套的 git 仓", "名字像密钥", "不是源码，或超过 1M"
        for name, want in (("src/a.py", None), ("inner.py", None), ("outer.py", outside), ("nested/", outside), (".env.local", secret),
                           ("secrets/db.py", secret), ("rows.csv", not_source), ("big.py", not_source)):
            self.same(name, planning.reason_to_hold(top, name), want)


class Locations(Case):
    HOME, TOP = Path("/Users/someone"), Path("/Users/someone/code/demo")
    PLACES = planning.Places(HOME, TOP, TOP, TOP, (TOP, Path("/Users/someone/.wt/demo-side"), TOP / ".wt/nested"))
    # 仓不在家目录下：检出放到 $HOME/<仓名>
    MOVED = planning.Places(HOME, Path("/Volumes/disk/demo"), Path("/Volumes/disk/demo/src"), HOME / "demo", (Path("/Volumes/disk/demo"),))

    def test_absolute(self):
        """命令里的一个词当路径看是哪里"""
        self.set_env(HOME="/Users/someone")
        for label, text, want in (
                ("相对路径", "a/b.txt", "/Users/someone/code/demo/src/a/b.txt"), ("往上走", "../b.txt", "/Users/someone/code/demo/b.txt"),
                ("家目录", "~/b.txt", "/Users/someone/b.txt"), ("绝对路径", "/opt/x", "/opt/x"),
                ("/tmp 就是 /private/tmp", "/tmp/x", "/private/tmp/x"), ("/tmp 本身", "/tmp", "/private/tmp"),
                ("只是以 tmp 开头", "/tmpfiles/x", "/tmpfiles/x"), ("网址", "https://example.invalid/a", None), ("空串", "", None),
                ("有换行", "a\nb", None), ("一千个字以内", "a" * 1000, f"/Users/someone/code/demo/src/{'a' * 1000}"), ("太长", "a" * 1001, None)):
            self.same(label, planning.absolute(text, self.TOP / "src"), want and Path(want))
        write(self.root / "real/x")
        (self.root / "link").symlink_to("real")
        self.same("符号链接保持字面上的样子", planning.absolute("link/x", self.root), self.root / "link/x")

    def test_on_worker(self):
        """Mac 上的路径在工作机上是哪里"""
        for label, places, path, want in (
                ("仓里", self.PLACES, "/Users/someone/code/demo/a.py", "/Users/someone/code/demo/a.py"),
                ("家目录下", self.PLACES, "/Users/someone/data/x", "/Users/someone/data/x"),
                ("临时目录下", self.PLACES, "/private/tmp/x", "/private/tmp/x"),
                ("别的地方没有", self.PLACES, "/opt/x", None),
                ("名字只是前面一样", self.PLACES, "/Users/someone-else/x", None),
                ("仓不在家目录下：对应到挪过去的检出", self.MOVED, "/Volumes/disk/demo/a.py", "/Users/someone/demo/a.py"),
                ("仓不在家目录下：旁边的没有", self.MOVED, "/Volumes/disk/other/a.py", None)):
            self.same(label, places.on_worker(Path(path)), want)

    def test_cwd_on_worker(self):
        """命令从哪个目录起"""
        for label, places, cwd, want in (
                ("仓里的子目录", self.PLACES, "/Users/someone/code/demo/src", "/Users/someone/code/demo/src"),
                ("家目录本身", self.PLACES, "/Users/someone", "/Users/someone"), ("临时目录本身", self.PLACES, "/private/tmp", "/private/tmp"),
                ("根目录", self.PLACES, "/", "/"), ("家目录下、仓外", self.PLACES, "/Users/someone/data", "/Users/someone/data"),
                ("工作机上没有的", self.PLACES, "/opt", None),
                ("仓不在家目录下", self.MOVED, "/Volumes/disk/demo/src", "/Users/someone/demo/src")):
            self.same(label, places._replace(cwd=Path(cwd)).cwd_on_worker(), want)

    def test_in_checkout(self):
        """本仓任何一棵工作树里的路径，都对应到当前检出"""
        for label, places, path, want in (
                ("当前这棵", self.PLACES, "/Users/someone/code/demo/lib", "/Users/someone/code/demo/lib"),
                ("另一棵工作树", self.PLACES, "/Users/someone/.wt/demo-side/lib", "/Users/someone/code/demo/lib"),
                ("另一棵工作树的根", self.PLACES, "/Users/someone/.wt/demo-side", "/Users/someone/code/demo"),
                ("套在主仓里面的工作树", self.PLACES, "/Users/someone/code/demo/.wt/nested/lib", "/Users/someone/code/demo/lib"),
                ("名字只是前面一样", self.PLACES, "/Users/someone/.wt/demo-side-2/lib", None),
                ("别的仓", self.PLACES, "/Users/someone/code/other", None),
                ("仓不在家目录下", self.MOVED, "/Volumes/disk/demo/lib", "/Users/someone/demo/lib")):
            self.same(label, places.in_checkout(Path(path)), want)

    def test_below_root(self):
        """判断密钥名时不算仓根和家目录那几级"""
        places = planning.Places(Path("/Users/secret"), Path("/Users/secret/tokens/secrets"), Path("/"), Path("/"), ())
        for path, want in (("/Users/secret/tokens/secrets/a.py", "a.py"), ("/Users/secret/data/a.py", "data/a.py"),
                           ("/private/tmp/x/a.py", "x/a.py"), ("/opt/a.py", "/opt/a.py")):
            self.same(path, places.below_root(Path(path)), PurePath(want))


# ───────────────────────── worker_run_plan：看懂命令 ─────────────────────────

class Found(NamedTuple):
    outputs: dict[str, bool]
    scripts: list[str]
    problems: list[str]


class SurveyCommand(Case):
    """路径写成 repo/…、~/…、tmp/…（工作机上也有的临时目录）、opt/…（只在 Mac 上有）；命令里的 @ 换成这几个目录的上级。"""
    PROVIDED = ("a.py", "run.sh", "tracked.log", "src/b.py")
    TREE = {
        "home/code/demo/a.py": "# 注释里的 ~/data/other.py 不算\nload('~/data/third.py'.strip())\n", "home/code/demo/tracked.log": "见 ~/data/rows.csv\n",
        "home/code/demo/run.sh": "cd \"$(dirname \"$0\")\" && date > here.log\nLOGS=~/logs\npython3 ~/data/third.py > $LOGS/sh.log\ncat ignored.log ../../tool.py\n", "home/code/demo/src/b.py": "",
        "home/code/demo/ignored.log": "x\n", "home/code/demo/build/x": "",
        "home/tool.py": "open('~/data/rows.csv')\nload('~/data/other.py')\n", "home/data/other.py": "load('~/data/third.py')\n",
        "home/data/third.py": "", "home/data/rows.csv": "", "home/full/x.bin": "", "home/old.log": "x\n", "home/secrets/db.py": "",
        "home/my tools/a b.py": "", "home/my tools/rows (1).csv": "", "tmp/kept.txt": "", "opt/tool.py": "",
    }

    @classmethod
    def setUpClass(cls):
        cls.tree = Path(tempfile.mkdtemp(prefix="worker-parts-", dir=TEMP_BASE))
        cls.addClassCleanup(shutil.rmtree, cls.tree)
        for name, text in cls.TREE.items():
            write(cls.tree / name, text)
        cls.home, cls.top = cls.tree / "home", cls.tree / "home/code/demo"
        (cls.home / "empty").mkdir()
        (cls.home / "innocent.py").symlink_to("secrets/db.py")
        (cls.home / "api_token.py").symlink_to("data/third.py")
        cls.places = planning.Places(cls.home, cls.top, cls.top, cls.top, (cls.top,))
        known_env = {"HOME": str(cls.home), "PATH": "/usr/bin:/bin", "TMPDIR": "/tmp", "WR_ONLY_ON_MAC": "1"}
        for patch in (mock.patch.object(planning, "TEMP", cls.tree / "tmp"), mock.patch.dict(os.environ, known_env)):
            patch.start()
            cls.addClassCleanup(patch.stop)

    def short(self, text) -> str:
        text = str(text)
        for folder, name in ((self.top, "repo"), (self.home, "~"), (self.tree / "tmp", "tmp"), (self.tree / "opt", "opt")):
            text = text.replace(str(folder), name)
        return text

    def survey(self, command, *, env=(), sent=(), sent_roots=()) -> Found:
        """command 是字符串就当 sh -c 的那一段。"""
        argv = ["sh", "-c", command] if isinstance(command, str) else command
        survey = planning.Survey(self.places, self.PROVIDED, [self.tree / name for name in sent], [self.tree / name for name in sent_roots])
        survey.examine([part.replace("@", str(self.tree)) for part in argv], dict(env))
        return Found({self.short(path): is_append for path, is_append in survey.outputs.items()},
                     [self.short(path) for path in survey.scripts], [self.short(problem) for problem in survey.problems])

    def expect_outputs(self, label: str, command, outputs: dict[str, bool], **options) -> None:
        """这些命令和在本机跑没有区别，所以一条提醒都不该有。"""
        found = self.survey(command, **options)
        self.same(label, (found.outputs, found.problems), (outputs, []))

    def expect_problems(self, label: str, command, *snippets: str, **options) -> None:
        problems = self.survey(command, **options).problems
        with self.row(label):
            self.assertEqual(len(problems), len(snippets), problems)
            for problem, snippet in zip(problems, snippets):
                self.assertIn(snippet, problem)

    def test_shell_outputs(self):
        """shell 里写明的输出位置"""
        out = {"repo/out.log": False}
        for label, command, outputs in (
                ("重定向", "run > out.log", out), ("重定向，中间没有空格", "run >out.log", out), ("两路一起重定向", "run &> out.log", out),
                ("标准错误的重定向", "run 2> err.log > out.log", {"repo/err.log": False, **out}),
                ("2>&1 里的 1 不是文件", "run > out.log 2>&1", out), ("/dev/null 不用取", "run 2> /dev/null > out.log", out),
                (">> 接在本机没送过去的文件后面", "run >> ignored.log", {"repo/ignored.log": True}),
                ("> 是整个换掉，不是接着写", "run > ignored.log; run > ~/old.log", {"repo/ignored.log": False, "~/old.log": False}),
                ("< 是输入", "run < a.py > out.log", out), ("进程替换", "run | tee >(sort > b.log) > out.log", {"repo/b.log": False, **out}),
                (">> 检出里就有的文件：取回来的已经带着原来的内容", "run >> tracked.log", {"repo/tracked.log": False}),
                (">> 还不存在的文件", "run >> new.log", {"repo/new.log": False}),
                (">> 仓外已有的文件", "run >> ~/old.log", {"~/old.log": True}),
                ("tee", "run | tee out.log", out), ("tee 两个文件", "run | tee out.log ~/new.log", {"~/new.log": False, **out}),
                ("tee -a", "run | tee -a ignored.log", {"repo/ignored.log": True}), ("tee 不带 -a 也是换掉", "run | tee ignored.log", {"repo/ignored.log": False}),
                ("几条命令各写各的", "run > a.log; run | sort > b.log && run >> ignored.log",
                 {"repo/a.log": False, "repo/b.log": False, "repo/ignored.log": True}),
                ("引号里的 > 不是重定向", "run 'a > b.log' > out.log", out), ("引号里带空格的文件名", "run > 'my out.log'", {"repo/my out.log": False}),
                ("注释不算", "run > out.log # > other.log", out), ("词中间的 # 不是注释", "run a#b > out.log", out),
                ("临时目录", "run > @/tmp/new.log", {"tmp/new.log": False})):
            self.expect_outputs(label, command, outputs)
        self.expect_outputs(">> 用 --send 送过去的文件：取回来的已经带着原来的内容", "run >> ~/old.log", {"~/old.log": False},
                            sent=["home/old.log"], sent_roots=["home/old.log"])

    def test_shell_wrappers(self):
        """哪些写法算 sh -c"""
        for argv in (["bash", "-c"], ["/bin/sh", "-c"], ["bash", "-lc"], ["bash", "-e", "-c"], ["bash", "-euo", "pipefail", "-c"], ["bash", "-o", "pipefail", "-c"],
                     ["env", "A=1", "bash", "-c"], ["timeout", "60", "bash", "-c"]):
            self.expect_outputs(" ".join(argv), [*argv, "run > out.log"], {"repo/out.log": False})
        self.expect_outputs("给脚本的参数不算", ["sh", "src/b.py", "run > out.log"], {})

    def test_option_outputs(self):
        """选项里写明的输出位置，和不是输出的选项"""
        a_bin = {"repo/a.bin": False}
        for label, argv, outputs in (
                ("-o", ["run", "-o", "a.bin", "a.py"], a_bin), ("--output=", ["run", "--output=a.bin"], a_bin),
                ("--outfile", ["run", "--outfile", "a.bin"], a_bin), ("--out-dir", ["run", "--out-dir", "dist"], {"repo/dist": False}),
                ("--outDir", ["tsc", "--outDir", "dist"], {"repo/dist": False}), ("--junitxml", ["pytest", "--junitxml", "r.xml"], {"repo/r.xml": False}),
                ("--junitxml=，后面的参数不是输出", ["pytest", "--junitxml=r.xml", "src/b.py"], {"repo/r.xml": False}),
                ("--log-file=", ["pytest", "--log-file=r.log"], {"repo/r.log": False}),
                ("仓外已经有内容的输出目录", ["run", "--out-dir", "~/full"], {"~/full": False}),
                ("--output_dir：下划线的写法", ["run", "--output_dir", "~/full"], {"~/full": False}),
                ("python -O 不是输出选项", ["python3", "-O", "a.py", "-o", "a.bin"], a_bin),
                ("pytest -o cache_dir=… 是改配置", ["pytest", "-o", "cache_dir=@/opt/tool.py", "-o", "a.bin"], a_bin),
                ("pytest -o addopts=… 也是改配置", ["pytest", "-o", "addopts=-q", "-o", "a.bin"], a_bin),
                ("--cache-dir 不送也不取", ["run", "--cache-dir", "~/full", "-o", "a.bin"], a_bin),
                ("--cache-dir= 不送也不取", ["run", "--cache-dir=~/full", "-o", "a.bin"], a_bin),
                ("仓外还不存在的路径", ["run", "~/new.bin"], {"~/new.bin": False}), ("仓外的空目录", ["run", "~/empty"], {"~/empty": False}),
                ("python -c 里还不存在的路径", ["python3", "-c", "open('~/new.bin', 'w').write(\"x\")"], {"~/new.bin": False})):
            self.expect_outputs(label, argv, outputs)

    def test_variables_and_cd(self):
        """变量和 cd 跟着走"""
        for label, command, outputs, options in (
                ("VAR=… 后面的 $VAR", "OUT=~/new.log; run > $OUT", {"~/new.log": False}, {}),
                ("${VAR}/…", "DIR=~/runs; run > ${DIR}/a.log", {"~/runs/a.log": False}, {}),
                ("export VAR=… 后面的 $VAR", "export OUT=~/new.log; run > $OUT", {"~/new.log": False}, {}),
                ("$HOME", "run > $HOME/new.log", {"~/new.log": False}, {}), ("$PWD", "run > $PWD/new.log", {"repo/new.log": False}, {}),
                ("--env 给的变量", "run > $OUT", {"~/new.log": False}, {"env": {"OUT": "~/new.log"}}),
                ("cd 之后的相对路径", "run > a.log; cd src && run > b.log", {"repo/a.log": False, "repo/src/b.log": False}, {}),
                ("cd 到家目录", "cd ~ && run > new.log", {"~/new.log": False}, {}),
                ("cd 到临时目录", "cd @/tmp && run > new.log", {"tmp/new.log": False}, {}),
                ("光一个 cd 是回家目录", "run > a.log; cd && run > new.log", {"repo/a.log": False, "~/new.log": False}, {}),
                ("cd 带选项、带重定向", "cd -P src > /dev/null && run > b.log", {"repo/src/b.log": False}, {}),
                ("$PWD 跟着 cd 走", "cd src && run > $PWD/b.log", {"repo/src/b.log": False}, {}),
                ("括号里的 cd 出了括号就不算", "(cd src && run > a.log)&&run > b.log", {"repo/src/a.log": False, "repo/b.log": False}, {}),
                ("括号里的赋值也是", "OUT=a.log; (OUT=b.log; run > $OUT); run > $OUT", {"repo/b.log": False, "repo/a.log": False}, {}),
                ("括号跨行", "(\ncd src\n)\nrun > b.log", {"repo/b.log": False}, {}),
                ("then、{ 后面的才是命令", "if true; then cd src; fi; { OUT=b.log; run > $OUT; }", {"repo/src/b.log": False}, {}),
                ("cd 去了哪看不出来，不影响绝对路径", "cd $WR_LATER && run a.py > ~/new.log", {"~/new.log": False}, {}),
                ("再 cd 到说得清的地方就又知道了", "cd $WR_LATER; cd ~ && run > new.log", {"~/new.log": False}, {})):
            self.expect_outputs(label, command, outputs, **options)

    def test_nothing_to_warn(self):
        """两边一样的东西不提醒"""
        out = {"repo/out.log": False}
        for label, command, options in (
                ("系统自带的程序和目录", "/bin/sh a.py /usr/share > out.log", {}), ("npm run 后面的是任务名", "npm run build > out.log", {}),
                ("检出里有的目录", "run src > out.log", {}), ("两边都有的变量", "run $TMPDIR $PATH > out.log", {}),
                ("检出里的数据文件不翻开看", "run tracked.log > out.log", {}), ("网址不是路径", "run https://example.invalid/a.csv > out.log", {}),
                ("两边都没有的路径", "run @/opt/nowhere > out.log", {}),
                ("--env 带过去的变量", "run $WR_ONLY_ON_MAC > out.log", {"env": {"WR_ONLY_ON_MAC": "1"}}),
                ("--send 过的目录和里面的文件", "run ~/full ~/full/x.bin > out.log", {"sent": ["home/full/x.bin"], "sent_roots": ["home/full"]})):
            self.expect_outputs(label, command, out, **options)

    def test_scripts(self):
        """仓外脚本自动送，翻开看一层"""
        for label, command, scripts, outputs, problems, options in (
                ("它提到的脚本也送，数据只提醒，再往下不看", ["python3", "~/tool.py"], ["~/tool.py", "~/data/other.py"], {}, 1, {}),
                ("点名两次只送一次", "run ~/data/third.py ~/data/third.py", ["~/data/third.py"], {}, 0, {}),
                ("通配符", "run ~/data/*.py", ["~/data/other.py", "~/data/third.py"], {}, 0, {}),
                ("仓里的脚本也翻开看，注释不算", ["python3", "a.py"], ["~/data/third.py"], {}, 0, {}),
                ("shell 脚本按 shell 看，里面的相对路径不知道相对哪里，不看", ["sh", "run.sh"], ["~/data/third.py"], {"~/logs/sh.log": False}, 0, {}),
                ("引号跨行", "python3 ~/data/third.py 'line1\nline2'", ["~/data/third.py"], {}, 0, {}),
                ("已经 --send 的不再送", "run ~/data/third.py ~/data/other.py", ["~/data/other.py"], {}, 0, {"sent": ["home/data/third.py"]}),
                ("名字里有空格的", ["python3", "~/my tools/a b.py"], ["~/my tools/a b.py"], {}, 0, {})):
            with self.row(label):
                found = self.survey(command, **options)
                self.assertEqual((found.scripts, found.outputs, len(found.problems)), (scripts, outputs, problems))

    def test_problems(self):
        """看不准的地方要说出来"""
        self.expect_problems("仓外的数据文件", ["run", "~/data/rows.csv"], "仓外的文件 ~/data/rows.csv 没有送过去")
        self.expect_problems("名字里有空格和括号的数据文件", ["run", "~/my tools/rows (1).csv"], "~/my tools/rows (1).csv 没有送过去")
        self.expect_problems("脚本里提到的数据文件", ["python3", "~/tool.py"], "仓外的文件 ~/data/rows.csv 没有送过去")
        self.expect_problems("仓外的目录，说两次只提醒一次", "run ~/full; run ~/full", "仓外的目录 ~/full 没有送过去")
        self.expect_problems("名字像密钥的脚本", ["run", "~/secrets/db.py"], "~/secrets/db.py 名字像密钥")
        self.expect_problems("名字清白、指向密钥的链接", ["run", "~/innocent.py"], "~/innocent.py 名字像密钥")
        self.expect_problems("名字像密钥、指向普通文件的链接", ["run", "~/api_token.py"], "~/api_token.py 名字像密钥")
        self.expect_problems("只在 Mac 上有的路径", ["@/opt/tool.py", "a.py"], "opt/tool.py 只在 Mac 上有")
        self.expect_problems("仓里没送过去的文件", ["run", "ignored.log"], "ignored.log 没有送过去")
        self.expect_problems("仓里没送过去的目录", ["python3", "build"], "build 没有送过去")
        self.expect_problems("从没送过去的文件读", "run < ignored.log", "ignored.log 没有送过去")
        self.expect_problems("带点的不是任务名", ["uv", "run", "ignored.log"], "ignored.log 没有送过去")
        self.expect_problems("仓的上级目录", ["run", ".."], "仓外的目录 ~/code 没有送过去")
        self.expect_problems("--send 的目录里被跳过的文件", ["run", "~/full/x.bin"], "~/full/x.bin 没有送过去", sent_roots=["home/full"])
        self.expect_problems("写在命令前面的变量指着的文件", "CONFIG=~/data/rows.csv run", "~/data/rows.csv 没有送过去")
        self.expect_problems("pytest -o 改的配置指着的文件", ["pytest", "-o", "log_config=~/data/rows.csv"], "~/data/rows.csv 没有送过去")
        self.expect_problems("用到 Mac 的环境变量", "run $WR_ONLY_ON_MAC", "WR_ONLY_ON_MAC，没有带过去")
        self.expect_problems("仓外的输出位置里有展不开的变量", "run > ~/$WR_LATER/a.log", "展不开的变量")
        self.expect_problems("仓里的输出位置里有展不开的变量", "for n in 1 2; do run > out_$n.txt; done", "展不开的变量")
        for label, command in (("cd 去的地方展不开", "cd $WR_LATER && run > new.log"), ("cd -", "cd src; cd - && run > new.log"),
                               ("再从那里往下 cd 也一样", "cd $WR_LATER; cd src && run > new.log"), ("命令替换", 'cd "$(git root)/.." && run > new.log')):
            self.expect_problems(label, command, "new.log 写到哪看不出来")
        self.expect_problems("看不出来的地方，$PWD 也是", "cd $WR_LATER && run > $PWD/new.log", "$PWD/new.log 写到哪看不出来")

    def test_paths_inside_code(self):
        """一整段代码里的绝对路径挑得出来"""
        code = "open('/Users/someone/a.csv')\nshutil.copy(\"/private/tmp/b.txt\", '/tmp/c.txt')  # 见 ~/d.txt."
        reader = planning.CommandReader(Path("/repo"), {})
        reader.read_argv(["python3", "-c", code])
        self.same("四种开头，句号不算", [word.text for word in reader.words if "/" in word.text],
                  ["/Users/someone/a.csv", "/private/tmp/b.txt", "/tmp/c.txt", "~/d.txt"])


# ───────────────────────── worker_run_plan：环境 ─────────────────────────

class Environments(Case):
    """这里的环境只有 pyvenv.cfg 和一个可执行文件，看的是「哪些要重建」。"""

    def setUp(self):
        super().setUp()
        self.home, self.top = self.root / "home", self.root / "home/code/demo"
        for prefix in ("home/code/demo/services/api/.venv", "home/code/demo/docs/venv", "home/envs/tool", "home/envs/active", "opt/env"):
            write(self.root / prefix / "pyvenv.cfg")
            write(self.root / prefix / "bin/pytest", mode=0o755)
        write(self.top / "run.sh", "exec ~/envs/tool/bin/pytest\n")
        self.set_env(HOME=str(self.home), PATH=f"{self.home}/envs/active/bin:/usr/bin:/bin")
        self.swap(planning, TEMP=self.root / "tmp")

    def survey(self, *argv: str) -> planning.Survey:
        places = planning.Places(self.home, self.top, self.top, self.top, (self.top,))
        survey = planning.Survey(places, ("run.sh", "services/api/pyproject.toml", "docs/index.md"), (), ())
        survey.examine(list(argv), {})
        return survey

    def found(self, survey: planning.Survey) -> dict[str, list[str]]:
        return {str(real.relative_to(self.root)): sorted(str(link.relative_to(self.root)) for link in links)
                for real, links in survey.environments.items()}

    def test_which(self):
        """要重建哪些虚拟环境"""
        api = {"home/code/demo/services/api/.venv": []}
        tool, active = {"home/envs/tool": []}, {"home/envs/active": []}
        self.same("仓里的：同目录有 Python 清单才算", self.found(self.survey("run")), api)
        self.same("命令点名的", self.found(self.survey(f"{self.home}/envs/tool/bin/pytest", "-q")), {**api, **tool})
        self.same("shell 里点名的", self.found(self.survey("sh", "-c", "true && ~/envs/tool/bin/pytest -q")), {**api, **tool})
        self.same("脚本里点名的", self.found(self.survey("sh", "run.sh")), {**api, **tool})
        activated = self.survey("pytest", "-q")
        self.same("激活过的（在 PATH 里）", (self.found(activated), activated.bin_dirs), ({**api, **active}, [self.home / "envs/active/bin"]))
        self.same("套在 timeout 里面也一样", self.survey("timeout", "60", "pytest", "-q").bin_dirs, activated.bin_dirs)
        self.same("循环里面也一样", self.survey("sh", "-c", "for n in 1 2; do pytest -q; done").bin_dirs, activated.bin_dirs)
        self.same("点名环境里的文件不算没送", self.survey("run", "services/api/.venv/pyvenv.cfg").problems, [])
        unreachable = self.survey(f"{self.root}/opt/env/bin/pytest")
        self.same("不在家目录下的建不了", self.found(unreachable), api)
        with self.row("建不了要说明"):
            self.assertEqual(len(unreachable.problems), 1)
            self.assertIn("工作机上建不了", unreachable.problems[0])
        self.set_env(PATH=f"{self.root}/opt/env/bin:/usr/bin:/bin")
        activated = self.survey("pytest", "-q")
        self.same("激活过的也一样：说明，不进那边的 PATH", (self.found(activated), activated.bin_dirs, activated.problems),
                  (api, [], unreachable.problems))

    def test_linked(self):
        """工作树里的 .venv 常常是指向主仓那份的链接：建真的那份，链接照样摆"""
        (self.top / ".venv").symlink_to(self.home / "envs/tool")
        self.same("真实位置 → 链接", self.found(self.survey("run")),
                  {"home/envs/tool": ["home/code/demo/.venv"], "home/code/demo/services/api/.venv": []})
        (self.top / "venv").symlink_to(self.root / "opt/env")
        (self.root / "opt/link").symlink_to(self.home / "envs/active")
        for label, argv, real in (("指向工作机上没有的地方", ("run",), self.root / "opt/env"),
                                  ("链接本身在工作机上没有的地方", (f"{self.root}/opt/link/bin/pytest",), self.home / "envs/active")):
            with self.row(f"{label}：建不了，要说明"):
                survey = self.survey(*argv)
                self.assertIn(f"虚拟环境 {real} 不在家目录或 /private/tmp 下，工作机上建不了", survey.problems)
                self.assertNotIn(real, survey.environments)


class PythonPackages(Case):
    """真的建一个虚拟环境，手写各种来历的包，再问它装了什么。"""

    def setUp(self):
        super().setUp()
        self.home, self.top, self.side = self.root / "home", self.root / "home/code/demo", self.root / "home/.wt/demo-side"
        self.other = self.root / "home/code/other"
        for folder in (self.top / "my lib", self.top / "old", self.side / "lib", self.other):
            folder.mkdir(parents=True)
        self.places = planning.Places(self.home, self.top, self.top, self.top, (self.top, self.side))
        self.venv = self.top / ".venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(self.venv)], check=True)
        self.packages = next(self.venv.glob("lib/python*/site-packages"))

    def install(self, name: str, url_record: Optional[dict] = None) -> None:
        info = self.packages / f"{name}-1.0.dist-info"
        write(info / "METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
        if url_record:
            write(info / "direct_url.json", json.dumps(url_record))

    def specs(self) -> tuple[list[dict], list[str]]:
        survey = planning.Survey(self.places, (), (), ())
        survey.find_repo_environments()
        return survey.environment_specs(), survey.problems

    def test_pinned(self):
        """每类包怎么装、哪些不装"""
        git_url = {"vcs": "git", "commit_id": "0123abcd", "requested_revision": "main"}
        self.install("plain")
        self.install("vcs", {"url": "https://example.invalid/vcs.git", "vcs_info": git_url, "subdirectory": "py"})
        self.install("archive", {"url": "https://example.invalid/archive.tar.gz", "archive_info": {}})
        self.install("over-ssh", {"url": "ssh://git@example.invalid/x.git", "vcs_info": git_url})
        self.install("here", {"url": f"file://{self.top}", "dir_info": {"editable": True}})
        self.install("other-worktree", {"url": f"file://{self.side}/lib", "dir_info": {"editable": True}})
        self.install("copied", {"url": f"file://{self.top}/my%20lib", "dir_info": {}})
        self.install("foreign", {"url": f"file://{self.other}", "dir_info": {"editable": True}})
        self.install("gone", {"url": f"file://{self.top}/no-longer-there", "dir_info": {"editable": True}})
        self.install("pyobjc-core")
        self.install("mlx-metal")
        write(self.top / "old/legacy.egg-info/PKG-INFO", "Metadata-Version: 2.1\nName: legacy\nVersion: 1.0\n")     # setup.py develop
        write(self.other / "outsider.egg-info/PKG-INFO", "Metadata-Version: 2.1\nName: outsider\nVersion: 1.0\n")
        write(self.packages / "easy-install.pth", f"{self.top}/old\n{self.other}\n")
        write(self.root / "elsewhere/stray-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: stray\nVersion: 1.0\n")
        self.set_env(PYTHONPATH=f"{self.root}/elsewhere")                # 那里的包不是装在环境里的
        (spec,), problems = self.specs()
        vcs = "vcs @ git+https://example.invalid/vcs.git@0123abcd#subdirectory=py"
        archive = "archive @ https://example.invalid/archive.tar.gz"
        self.same("要装的", spec["install"], [archive, f"copied @ file://{self.top}/my%20lib", f"-e {self.top}", f"-e {self.top}/old",
                                             f"-e {self.top}/lib", "plain==1.0", vcs])
        never = "sys_platform == 'never'"
        self.same("跳过的包给永远不成立的条件，谁依赖它都不去公网找", spec["override"],
                  [archive, f"foreign ; {never}", f"gone ; {never}", f"mlx-metal ; {never}", f"outsider ; {never}", f"over-ssh ; {never}",
                   "plain==1.0", f"pyobjc-core ; {never}", vcs])
        self.same("跳过的要说明来历", spec["skipped"],
                  [f"foreign（{self.other}）", f"gone（{self.top}/no-longer-there）", "mlx-metal（Linux 上没有）", f"outsider（{self.other}）",
                   "over-ssh（ssh://git@example.invalid/x.git）", "pyobjc-core（Linux 上没有）"])
        self.same("位置和 Python 版本", (spec["path"], spec["links"], spec["python"], problems),
                  (str(self.venv), [], "{}.{}.{}".format(*sys.version_info[:3]), []))

    def test_broken(self):
        """环境自己的 Python 问不出装了什么：不建，要说明"""
        program = self.venv / "bin/python"
        program.unlink()                    # 它是指向系统 Python 的链接，不能直接写
        for label, put in (("没了", lambda: None), ("太老，跑不动", lambda: write(program, "#!/bin/sh\nexit 1\n", 0o755))):
            put()
            specs, problems = self.specs()
            with self.row(label):
                self.assertEqual((specs, len(problems)), ([], 1))
                self.assertIn("跑不起来", problems[0])


class Python3(Case):
    def test_version(self):
        """Mac 上直接敲 python3 是哪个版本"""
        write(self.root / "bin/python3", f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", 0o755)
        self.set_env(PATH=f"{self.root}/bin")
        self.same("有", planning.python3_version(), "{}.{}.{}".format(*sys.version_info[:3]))
        (self.root / "bin/python3").unlink()
        self.same("没有", planning.python3_version(), "")


class NodeProjects(Case):
    def survey(self, provided: tuple[str, ...], installed_by: str) -> planning.Survey:
        """installed_by：npm / pnpm / link（npm 装的，本身是符号链接）/ 空串（没装）"""
        app = self.root / f"app{len(list(self.root.iterdir()))}"
        app.mkdir()
        modules = app.with_name(f"{app.name}-shared") if installed_by == "link" else app / "node_modules"
        if installed_by:
            write(modules / "pkg/index.js")
        if installed_by == "pnpm":
            write(modules / ".modules.yaml", "layoutVersion: 5\npackageManager: pnpm@9.15.0\n")
        if installed_by == "link":
            (app / "node_modules").symlink_to(modules)
        return planning.Survey(planning.Places(self.root.parent, app, app, app, (app,)), provided, (), ())

    def test_which(self):
        """哪些目录要装 node_modules：以 Mac 上真装了的为准"""
        npm, pnpm = ("package.json", "package-lock.json"), ("package.json", "pnpm-lock.yaml")
        for label, provided, installed_by, want in (
                ("npm 装的", npm, "npm", ["npm"]), ("pnpm 装的", pnpm, "pnpm", ["pnpm"]), ("node_modules 是符号链接", npm, "link", ["npm"]),
                ("有锁但没装", npm, "", []), ("锁是 npm 的，装的却是 pnpm", npm, "pnpm", []), ("锁是 pnpm 的，装的却是 npm", pnpm, "npm", []),
                ("两种锁都有，pnpm 装的", (*npm, "pnpm-lock.yaml"), "pnpm", ["pnpm"]), ("两种锁都有，npm 装的", (*npm, "pnpm-lock.yaml"), "npm", ["npm"]),
                ("package.json 没送过去", ("package-lock.json",), "npm", []), ("没有锁", ("package.json",), "npm", [])):
            self.same(label, list(self.survey(provided, installed_by).node_projects.values()), want)
        survey = self.survey(npm, "npm")
        survey.examine(["node_modules/pkg/index.js"], {})
        self.same("点名 node_modules 里的程序不算没送", survey.problems, [])

    def test_specs(self):
        """pnpm 的版本从 node_modules 里读"""
        pnpm = self.survey(("package.json", "pnpm-lock.yaml"), "pnpm")
        self.same("pnpm", pnpm.node_specs(), [{"path": str(pnpm.places.top), "tool": "pnpm", "version": "9.15.0"}])
        npm = self.survey(("package.json", "package-lock.json"), "npm")
        self.same("npm", npm.node_specs(), [{"path": str(npm.places.top), "tool": "npm", "version": ""}])


# ───────────────────────── worker_run_inside：检出和主命令 ─────────────────────────

IN_SANDBOX = """import pathlib, sys
sys.path.insert(0, sys.argv.pop(1))
import worker_run_inside as inside
inside.WORK = pathlib.Path(sys.argv.pop(1))
inside.main()
"""


class Ran(NamedTuple):
    exit_code: int
    output: str
    began: str
    prepare_log: str
    work: Path
    plan: dict


class CheckoutAndCommand(Case):
    """/work 和家目录都是临时目录；检出、git、主命令都是真的。"""

    @classmethod
    def setUpClass(cls):
        cls.shared = Path(tempfile.mkdtemp(prefix="worker-parts-", dir=TEMP_BASE))
        cls.addClassCleanup(shutil.rmtree, cls.shared)
        cls.source, cls.bare = cls.shared / "source", cls.shared / "repos/demo.git"
        git(cls.shared, "init", "-q", "-b", "main", str(cls.source))
        for name in ("tracked.txt", "removed.txt", "sub/kept.txt"):
            write(cls.source / name, "on main\n")
        cls.trunk = commit_all(cls.source)
        git(cls.source, "checkout", "-q", "-b", "feature")
        write(cls.source / "tracked.txt", "on feature\n")
        cls.base = commit_all(cls.source)
        git(cls.source, "checkout", "-q", "--detach")
        write(cls.source / "tracked.txt", "uncommitted\n")
        (cls.source / "removed.txt").unlink()
        write(cls.source / "new.py", "untracked\n")
        cls.code = commit_all(cls.source)
        git(cls.shared, "init", "-q", "--bare", str(cls.bare))
        git(cls.source, "push", "-q", str(cls.bare), f"{cls.code}:refs/worker/jobs/x/code", f"{cls.trunk}:refs/worker/jobs/x/trunk0")

    def box(self, **fields) -> tuple[Path, dict]:
        """新任务的 /work 和计划。"""
        base = Path(tempfile.mkdtemp(prefix="box-", dir=self.root))
        work, home = base / "work", base / "home"
        for name in ("began", "changes", "prepare.log"):
            write(work / name)
        (work / "repos").symlink_to(self.bare.parent)
        home.mkdir()
        checkout = f"{home}/code/demo"
        return work, {
            "id": JOB, "repo": "demo", "home": str(home), "checkout": checkout, "cwd": checkout, "sha": self.code, "base_sha": self.base,
            "branch": "refs/heads/feature", "origin_head": "refs/remotes/origin/main", "files_sha": "", "folders": [], "bin_dirs": [],
            "refs": {"refs/heads/feature": self.base, "refs/heads/main": self.trunk, "refs/remotes/origin/main": self.trunk},
            "python3": "", "pythons": [], "nodes": [], "setup": None, "env": {}, "command": ["true"], "keep": False, "lang": "C.UTF-8", "tz": "UTC", **fields}

    def check_out(self, work: Path, plan: dict) -> Path:
        with mock.patch.object(inside, "WORK", work):
            inside.make_checkout(plan, inside.base_environment(plan))
        return Path(plan["checkout"])

    def run_job(self, **fields) -> Ran:
        work, plan = self.box(**fields)
        write(work / "plan.json", json.dumps(plan))
        done = self.start(work)
        return Ran(done.returncode, done.stdout, (work / "began").read_text(), (work / "prepare.log").read_text(encoding="utf-8"), work, plan)

    def start(self, work: Path, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-c", IN_SANDBOX, str(SCRIPTS), str(work), *argv], cwd="/", stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", check=False)

    def test_checkout_state(self):
        """检出和 Mac 上的工作区一个样"""
        checkout = self.check_out(*self.box())
        for label, argv, want in (
                ("HEAD 在同名分支上", ["symbolic-ref", "HEAD"], "refs/heads/feature"), ("HEAD 是基准提交", ["rev-parse", "HEAD"], self.base),
                ("本地的主干", ["rev-parse", "main"], self.trunk), ("origin/main", ["rev-parse", "origin/main"], self.trunk),
                ("origin/HEAD", ["symbolic-ref", "refs/remotes/origin/HEAD"], "refs/remotes/origin/main"),
                ("没提交的改动还是没提交", ["status", "--porcelain"], " D removed.txt\n M tracked.txt\n?? new.py"),
                ("索引就是基准提交", ["write-tree"], git(self.source, "rev-parse", f"{self.base}^{{tree}}"))):
            with self.row(label):
                self.assertEqual(git(checkout, *argv), want)
        self.same("内容是工作区的", (checkout / "tracked.txt").read_text(), "uncommitted\n")
        self.same("借用 bare 仓的对象，没有整份复制", [path.name for path in (checkout / ".git/objects").rglob("*") if path.is_file()], ["alternates"])

    def test_checkout_detached(self):
        """Mac 上 HEAD 是游离的，这边也是"""
        checkout = self.check_out(*self.box(branch="", origin_head=""))
        self.same("不在任何分支上", git(checkout, "rev-parse", "--symbolic-full-name", "HEAD"), "HEAD")
        self.same("就是基准提交", git(checkout, "rev-parse", "HEAD"), self.base)

    def test_checkout_shallow(self):
        """浅克隆：历史在哪断的也带过来，git log 不报错"""
        clone, bare = self.root / "clone", self.root / "repos/demo.git"
        git(self.root, "clone", "-q", "--depth", "1", "--branch", "feature", f"file://{self.source}", str(clone))
        git(self.root, "init", "-q", "--bare", str(bare))
        git(bare, "config", "receive.shallowUpdate", "true")
        git(clone, "push", "-q", str(bare), "HEAD:refs/worker/jobs/x/code")
        work, plan = self.box(sha=self.base, refs={"refs/heads/feature": self.base}, origin_head="")
        (work / "repos").unlink()
        (work / "repos").symlink_to(bare.parent)
        self.same("只有一层历史", git(self.check_out(work, plan), "log", "--format=%H"), self.base)

    def test_files_outside(self):
        """仓外的文件落在绝对路径上，要用到的目录先建好"""
        work, plan = self.box()
        home = Path(plan["home"])
        blob = git(self.source, "hash-object", "-w", "--stdin", stdin="echo hi\n")
        index = {"GIT_INDEX_FILE": str(self.root / "index")}
        for mode, path in (("100755", home / "bin/tool.sh"), ("100644", home / "带空格 目录/a.txt")):
            git(self.source, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{str(path)[1:]}", **index)
        plan["files_sha"] = git(self.source, "commit-tree", git(self.source, "write-tree", **index), "-m", "files")
        git(self.source, "push", "-q", str(self.bare), f"{plan['files_sha']}:refs/worker/jobs/{home.parent.name}/files")
        plan.update(folders=[f"{home}/results/today"], cwd=f"{home}/elsewhere")
        checkout = self.check_out(work, plan)
        tool = home / "bin/tool.sh"
        self.same("内容和可执行位", (tool.read_text(), os.access(tool, os.X_OK)), ("echo hi\n", True))
        self.same("名字带空格的", (home / "带空格 目录/a.txt").read_text(), "echo hi\n")
        self.same("输出位置的上级、工作目录都在", (Path(plan["folders"][0]).is_dir(), Path(plan["cwd"]).is_dir()), (True, True))
        self.same("它们不混进检出", git(checkout, "status", "--porcelain"), " D removed.txt\n M tracked.txt\n?? new.py")

    def test_pnpm_store(self):
        """pnpm 在它的默认位置建得了目录，东西落在这个仓的缓存里"""
        work, plan = self.box()
        self.check_out(work, plan)
        with self.row("链接不悬空，指向缓存"):
            (Path(plan["home"]) / ".local/share/pnpm/store").mkdir()
            self.assertTrue((Path(plan["home"]) / ".cache/pnpm/store").is_dir())

    def test_command_verbatim(self):
        """参数、环境变量、工作目录逐字到达"""
        arguments = ["a b", "it's \"quoted\"", "line1\nline2", "", "中文 名字", "$HOME `id` \\ *"]
        value = "值 'x' \"y\"\nline2 $HOME"
        show = "import json, os, sys; print(json.dumps([sys.argv[1:], os.environ['K'], os.getcwd(), os.environ['PWD'], os.environ['WORKER_RUN_JOB']]))"
        work, plan = self.box(command=[sys.executable, "-c", show, *arguments], env={"K": value})
        plan["cwd"] = f"{plan['checkout']}/sub"
        write(work / "plan.json", json.dumps(plan))
        done = self.start(work)
        with self.row("逐字到达"):
            self.assertEqual((done.returncode, json.loads(done.stdout)), (0, [arguments, value, plan["cwd"], plan["cwd"], JOB]))
        self.same("记下主命令开始了", (work / "began").read_text(), "x")

    def test_never_began(self):
        """准备阶段的任何失败：began 是空的，主命令没跑，原因在准备日志里"""
        orphan_script = write(self.root / "orphan.py", "#!/no/such/interpreter\nprint(1)\n", 0o755)
        write(self.root / "bin/uv", "#!/bin/sh\necho no such version >&2\nexit 3\n", 0o755)
        python = {"path": f"{self.root}/venv", "links": [], "python": "3.11.4", "install": [], "override": [], "skipped": []}
        for label, fields, reason in (
                ("检出失败", {"sha": "f" * 40}, "失败（退出码 128）"), ("--setup 失败", {"setup": "echo setting up; exit 9"}, "--setup 失败（退出码 9）"),
                ("工作机上没有这个命令", {"command": ["no-such-command-wr"]}, "没有这个命令：no-such-command-wr"),
                ("#! 指向不存在的解释器", {"command": [str(orphan_script)]}, "主命令起不来"),
                ("装依赖失败", {"pythons": [python], "bin_dirs": [f"{self.root}/bin"]}, "（退出码 3），日志末尾：\nno such version"),
                ("没料到的异常", {"refs": None}, "AttributeError")):
            ran = self.run_job(**{"command": ["echo", "main ran"], **fields})
            with self.row(label):
                self.assertIn(reason, ran.prepare_log)
                self.assertEqual((ran.began, ran.output, ran.exit_code), ("", "", 1))

    def test_identity(self):
        """家目录、用户名、时区、语言跟 Mac 一样；能直接 git commit"""
        ran = self.run_job(lang="en_US.UTF-8", tz="Asia/Tokyo",
                           command=["sh", "-c", "git commit -qam x && git log -1 --format=%an && echo $HOME $USER $LOGNAME $LANG $TZ"])
        self.same("输出", (ran.exit_code, ran.output), (0, f"worker-run\n{ran.plan['home']} home home en_US.UTF-8 Asia/Tokyo\n"))

    def test_command_runs(self):
        """主命令的输出和退出码"""
        no_shebang = write(self.root / "plain", 'echo "plain $1 $2"\n', 0o755)
        for label, command, exit_code, output in (
                ("退出码原样", ["sh", "-c", "echo out; echo err >&2; exit 7"], 7, "out\nerr\n"),
                ("原地变成主命令：被信号杀就是被信号杀", ["sh", "-c", "echo out; kill -KILL $$"], -signal.SIGKILL, "out\n"),
                ("没有 #! 的脚本交给 sh", [str(no_shebang), "a b", "c"], 0, "plain a b c\n"),
                ("SIGPIPE 是默认行为", ["bash", "-c", "yes | head -n 1; echo ${PIPESTATUS[0]}"], 0, "y\n141\n"),
                ("写过文件大小上限就被杀，不是只报写失败", ["bash", "-c", "exec 2> /dev/null; ulimit -f 1; yes > big; echo $?"], 0, "153\n")):
            ran = self.run_job(command=command)
            self.same(label, (ran.exit_code, ran.output, ran.began), (exit_code, output, "x"))

    def test_setup(self):
        """--setup 在主命令之前、同一个目录、带着 --env；它的输出不掺进主命令的"""
        ran = self.run_job(setup='echo "setup $K"; echo setup-err >&2; echo "$K" > from-setup', env={"K": "v"}, command=["cat", "from-setup"])
        self.same("主命令看得到它写的", (ran.exit_code, ran.output), (0, "v\n"))
        self.same("它的输出在准备日志里", ran.prepare_log, "setup v\nsetup-err\n")

    def test_changes_after_run(self):
        """准备阶段写的不算任务改的"""
        ran = self.run_job(setup="echo x > by-setup.txt", command=["sh", "-c", "echo x > by-main.txt"])
        self.assertEqual((ran.exit_code, self.start(ran.work, "changes").returncode), (0, 0))
        self.same("只有主命令写的", json.loads((ran.work / "changes").read_text()), {"count": 1, "bytes": 2, "names": ["by-main.txt"]})

    def fake_uv(self, *unavailable: str) -> Path:
        """记下每次收到的参数、--env 的 K 和两份清单；unavailable 里的版本装不了。返回它所在的目录。"""
        write(self.root / "bin/uv", f"""#!/bin/sh
echo "$* K=${{K-unset}}" >> {self.root}/uv.log
case "$1 $2" in
  "python install") for last; do :; done; case " {' '.join(unavailable)} " in *" $last "*) echo no download; exit 2 ;; esac ;;
  "python find") echo {self.root}/pythons/$4/bin/python3 ;;
  "venv "*) mkdir -p {self.root}/venv/bin ;;
esac
while [ $# -gt 1 ]; do
  case "$1" in -r) cp "$2" {self.root}/install.txt ;; --override) cp "$2" {self.root}/override.txt ;; esac
  shift
done
""", 0o755)
        return self.root / "bin"

    def test_build_python(self):
        """按清单建虚拟环境"""
        tools = self.fake_uv()
        taken = write(self.root / "taken/keep.txt").parent
        write(self.root / "venv/bin/playwright", f"#!/bin/sh\necho \"playwright $* K=${{K-unset}}\" >> {self.root}/uv.log\n", 0o755)
        spec = {"path": f"{self.root}/venv", "links": [f"{self.root}/deep/link", str(taken)], "python": "3.11.4", "skipped": [],
                "install": ["a==1", "-e /repo"], "override": ["a==1", "b ; sys_platform == 'never'"]}
        ran = self.run_job(pythons=[spec], bin_dirs=[str(tools)], env={"K": "secret"}, command=["sh", "-c", "echo $K"])
        self.same("装好才轮到主命令，它拿得到 --env", (ran.exit_code, ran.output), (0, "secret\n"))
        log = (self.root / "uv.log").read_text().splitlines()
        self.same("装依赖时不带 --env 的值", [line.rpartition(" ")[2] for line in log], ["K=unset"] * 4)
        with self.row("Python 版本照 Mac 的，不用系统自带的那份；包装进这个环境，不按项目配置改源；浏览器也装"):
            self.assertRegex(log[1], fr"^venv .*--managed-python --python 3\.11\.4 {self.root}/venv ")
            self.assertIn(f"pip install -q --no-sources --python {self.root}/venv/bin/python -r", log[2])
            self.assertIn("playwright install chromium", log[3])
        with self.row("说了装了什么"):
            self.assertRegex(ran.prepare_log, fr"装好依赖 \d+ 秒：{self.root}/venv（Python 3\.11\.4，2 个包）")
        self.same("清单和覆盖原样交给 uv", ((self.root / "install.txt").read_text(), (self.root / "override.txt").read_text()),
                  ("a==1\n-e /repo\n", "a==1\nb ; sys_platform == 'never'\n"))
        self.same("链接照样摆", os.readlink(self.root / "deep/link"), f"{self.root}/venv")
        self.same("检出里已经有的不碰", (taken.is_symlink(), (taken / "keep.txt").exists()), (False, True))

    def test_python3(self):
        """直接敲的 python3 也是 Mac 上那个版本；没有现成的退到同一个次版本"""
        for label, unavailable, version, installed in (("有现成的", (), "3.11.4", ["3.11.4"]), ("没有现成的", ("3.11.4",), "3.11", ["3.11.4", "3.11"])):
            tools = self.fake_uv(*unavailable)
            write(self.root / f"pythons/{version}/bin/python3", f"#!/bin/sh\necho $0 {version}\n", 0o755)
            ran = self.run_job(python3="3.11.4", bin_dirs=[str(tools)], command=["python3"])
            self.same(label, (ran.exit_code, ran.output), (0, f"{ran.plan['home']}/.local/bin/python3 {version}\n"))
            log = self.root / "uv.log"
            self.same(f"{label}：先装再用", [line.split()[-2] for line in log.read_text().splitlines() if line.startswith("python install")], installed)
            log.unlink()


# ───────────────────────── worker_run_inside：改动清单和 node_modules 缓存 ─────────────────────────

class Changes(Case):
    def setUp(self):
        super().setUp()
        self.work, self.checkout = self.root / "work", self.root / "checkout"
        self.swap(inside, WORK=self.work)
        for name in ("old.txt", "changed.txt", "backdated.txt", ".venv/bin/python", "app/node_modules/pkg/index.js"):
            write(self.checkout / name, "old")
        time.sleep(0.02)
        write(self.work / "began", "x")
        time.sleep(0.02)

    def record(self, *, keep: bool = False) -> dict:
        inside.record_changes({"checkout": str(self.checkout), "keep": keep, "pythons": [{"path": f"{self.checkout}/.venv"}],
                               "nodes": [{"path": f"{self.checkout}/app"}]})
        text = (self.work / "changes").read_text(encoding="utf-8")
        assert text.endswith("\n"), "没有换行的话，那一头会当成没写完"
        return json.loads(text)

    def test_listed(self):
        """只列主命令开始之后写过的，不列生成的"""
        for name in ("changed.txt", "backdated.txt", "new.txt", "deep/er/带空格 名字.txt", "cache/data.bin", ".next/static/a.js",
                     "app/node_modules/pkg/new.js", ".venv/new.py", "src/__pycache__/a.pyc", "a.pyc", "tsconfig.tsbuildinfo", ".next/cache/x",
                     ".pytest_cache/x", ".git/index", ".DS_Store"):
            write(self.checkout / name, "12345")
        os.utime(self.checkout / "backdated.txt", (0, 0))            # 解压、cp -p 会把修改时间写回从前
        self.same("清单", self.record(), {"count": 6, "bytes": 30, "names": [
            ".next/static/a.js", "backdated.txt", "cache/data.bin", "changed.txt", "deep/er/带空格 名字.txt", "new.txt"]})

    def test_truncated(self):
        """太多时名字只列一部分，个数和大小照实"""
        self.swap(inside, CHANGES_LISTED=2)
        for name in ("c", "a", "b"):
            write(self.checkout / name, "12345")
        self.same("清单", self.record(), {"count": 3, "bytes": 15, "names": ["a", "b"]})

    def test_never_began(self):
        """主命令没开始：一个都不算"""
        write(self.work / "began")
        time.sleep(0.02)
        write(self.checkout / "new.txt", "x")
        self.same("清单", self.record(), {"count": 0, "bytes": 0, "names": []})

    def test_dependencies(self):
        """装出来的依赖用完就删，--keep 留着"""
        folders = (self.checkout / ".venv", self.checkout / "app/node_modules")
        self.record(keep=True)
        self.same("--keep", [folder.exists() for folder in folders], [True, True])
        self.record()
        self.same("平时删掉，别的不动", ([folder.exists() for folder in folders], (self.checkout / "old.txt").exists()), ([False, False], True))


class NodeCache(Case):
    SPECS = {"npm": {"package.json": '{"name": "app", "scripts": {"build": "vite build"}}', "package-lock.json": '{"lockfileVersion": 3}'},
             "pnpm": {"package.json": '{"name": "app"}', "pnpm-lock.yaml": "lockfileVersion: '9.0'\n"}}

    def setUp(self):
        super().setUp()
        for name in ("node-a", "node-b"):
            write(self.root / name / "node", mode=0o755)
        (self.root / "node-link").mkdir()
        (self.root / "node-link/node").symlink_to(self.root / "node-a/node")
        self.installed = []
        self.env = {"PATH": "/usr/bin:/bin", "XDG_CACHE_HOME": f"{self.root}/cache"}
        self.store = self.root / "cache/worker-run/node_modules"

    def folder(self, tool: str = "npm", **_) -> Path:
        folder = Path(tempfile.mkdtemp(prefix="app-", dir=self.root))
        for name, text in self.SPECS[tool].items():
            write(folder / name, text)
        return folder

    def key(self, files: Optional[dict] = None, tool: str = "npm", version: str = "", node: str = "node-a") -> str:
        folder = self.folder(tool)
        for name, text in (files or {}).items():
            write(folder / name, text)
        return inside.node_cache_key(folder, {"tool": tool, "version": version}, {"PATH": f"{self.root}/{node}"})

    def test_key(self):
        """键 = 影响安装结果的所有输入"""
        base, pnpm = self.key(), self.key(tool="pnpm", version="9.1.0")
        with self.row("不同任务的检出算出同一个键"):
            self.assertRegex(base, r"^[0-9a-f]{64}$")
            self.assertEqual(self.key(), base)
        for label, other in (("自己的代码变了", self.key({"src/index.ts": "x", "README.md": "x"})), ("node 是指向同一个的链接", self.key(node="node-link"))):
            self.same(f"不影响键：{label}", other, base)
        for label, other in (
                ("锁文件", self.key({"package-lock.json": '{"lockfileVersion": 2}'})), ("package.json", self.key({"package.json": '{"name": "b"}'})),
                (".npmrc", self.key({".npmrc": "legacy-peer-deps=true"})), ("prisma 的 schema", self.key({"schema.prisma": "x"})),
                ("prisma 目录里的 schema", self.key({"prisma/models/user.prisma": "x"})), ("node 的版本", self.key(node="node-b"))):
            with self.row(f"影响键：{label}"):
                self.assertNotIn(other, ("", base))
        for label, other in (("pnpm 的版本", self.key(tool="pnpm", version="9.2.0")), (".pnpmfile.cjs", self.key({".pnpmfile.cjs": "x"}, "pnpm", "9.1.0")),
                             ("pnpm-workspace.yaml 里的设置", self.key({"pnpm-workspace.yaml": "onlyBuiltDependencies:\n- esbuild\n"}, "pnpm", "9.1.0"))):
            with self.row(f"影响键：{label}"):
                self.assertNotIn(other, ("", pnpm))

    def test_not_cacheable(self):
        """会装到目录外面、或者安装时会跑仓里脚本的：不缓存"""
        for label, files, tool in (
                ("npm workspace", {"package.json": '{"workspaces": ["packages/*"]}'}, "npm"),
                ("pnpm workspace", {"pnpm-workspace.yaml": "packages:\n- packages/*\n"}, "pnpm"),
                ("锁里有 file:", {"package-lock.json": '{"a": {"resolved": "file:../lib"}}'}, "npm"),
                ("锁里有 link: true", {"package-lock.json": '{"a": {"resolved": "../lib", "link": true}}'}, "npm"),
                ("锁里有 link:", {"pnpm-lock.yaml": "a:\n  version: link:../lib\n"}, "pnpm"),
                ("锁里有 workspace:", {"pnpm-lock.yaml": "a:\n  specifier: workspace:*\n"}, "pnpm"),
                ("postinstall", {"package.json": '{"scripts": {"postinstall": "node gen.js"}}'}, "npm"),
                ("prepare", {"package.json": '{"scripts": {"prepare": "husky"}}'}, "npm")):
            self.same(label, self.key(files, tool), "")

    def fake_install(self, folder: Path, _spec: dict, _env: dict) -> None:
        self.installed.append(folder)
        write(folder / "node_modules/pkg/index.js", "installed")
        (folder / "node_modules/.bin").mkdir()
        (folder / "node_modules/.bin/pkg").symlink_to("../pkg/index.js")

    def through_cache(self, folder: Path, key: str = "k1") -> str:
        return inside.install_through_cache(folder, {"tool": "npm", "version": ""}, self.env, key)

    def contents(self, folder: Path) -> list[str]:
        return sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_symlink() or path.is_file())

    def test_hit(self):
        """装过一次的直接复制"""
        self.swap(inside, install_node=self.fake_install)
        first, second, third = self.folder(), self.folder(), self.folder()
        self.same("先新装，后复制，键不同就另装", [self.through_cache(first), self.through_cache(second), self.through_cache(third, "k2")],
                  ["新装", "缓存", "新装"])
        self.same("只装了两次", self.installed, [first, third])
        self.same("复制来的一样，链接还是链接", (self.contents(second / "node_modules"), os.readlink(second / "node_modules/.bin/pkg")),
                  ([".bin/pkg", "pkg/index.js"], "../pkg/index.js"))
        for key in ("k1", "k2"):
            os.utime(self.store / key, (time.time() - 15 * DAY,) * 2)
        self.through_cache(self.folder())
        self.same("刚用过的从现在重新算起，顺手清掉太久没用的", [(self.store / key).exists() for key in ("k1", "k2")], [True, False])

    def test_concurrent(self):
        """同一个键同时来两个：一个装，另一个等它装完复制"""
        def install_slowly(*what) -> None:
            time.sleep(0.3)
            self.fake_install(*what)

        self.swap(inside, install_node=install_slowly)
        folders, origins, gate = [self.folder(), self.folder()], [], threading.Barrier(2)

        def one(folder: Path) -> None:
            gate.wait()
            origins.append(self.through_cache(folder))

        threads = [threading.Thread(target=one, args=(folder,)) for folder in folders]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.same("只装一次", (sorted(origins), len(self.installed)), (["新装", "缓存"], 1))
        self.same("两边都齐", [self.contents(folder / "node_modules") for folder in folders], [[".bin/pkg", "pkg/index.js"]] * 2)

    def test_interrupted(self):
        """中途失败不留半份，下一个重新装"""
        real_step = inside.run_step

        def install_badly(folder: Path, *_) -> None:
            write(folder / "node_modules/half.js")
            raise inside.StepFailed("网断了")

        def copy_badly(argv: list[str], **options) -> None:
            if argv[0] == "cp":
                write(Path(argv[-1]) / "half.js")
                raise inside.StepFailed("盘满了")
            real_step(argv, **options)

        for label, replaced in (("装到一半", {"install_node": install_badly}), ("往缓存里存到一半", {"install_node": self.fake_install, "run_step": copy_badly})):
            key = f"key-{len(label)}"
            with mock.patch.multiple(inside, **replaced), self.row(f"{label}：照样报错"):
                self.assertRaises(inside.StepFailed, self.through_cache, self.folder(), key)
            self.same(f"{label}：没有存下来", (self.store / key).exists(), False)
            with mock.patch.object(inside, "install_node", self.fake_install):
                self.same(f"{label}：下一个重新装", self.through_cache(self.folder(), key), "新装")
            self.same(f"{label}：存下来的是完整的一份，没有掺进残留", self.contents(self.store / key), [".bin/pkg", "pkg/index.js"])

    def test_install_commands(self):
        """照锁文件装，版本和 Mac 上的一致；能缓存的走缓存；用到 Playwright 就装好浏览器"""
        for name in ("npm", "pnpm", "corepack", "node"):                # 每个都记下参数，再装出一个 playwright
            write(self.root / "bin" / name, f"""#!/bin/sh
echo "{name} $*" >> "$PWD.log"
mkdir -p node_modules/playwright
: > node_modules/playwright/cli.js
""", 0o755)
        env = {**self.env, "PATH": f"{self.root}/bin:/usr/bin:/bin"}
        npm, pnpm = "npm ci --no-audit --no-fund --prefer-offline", "pnpm install --frozen-lockfile"
        workspace, pinned = '{"workspaces": ["packages/*"]}', '{"packageManager": "pnpm@9.1.0"}'
        for label, tool, version, manifest, origin, commands in (
                ("npm", "npm", "", None, "新装", [npm]), ("npm，同样的再来一次", "npm", "", None, "缓存", []),
                ("npm workspace", "npm", "", workspace, "直接装", [npm]), ("npm workspace，再来一次", "npm", "", workspace, "直接装", [npm]),
                ("pnpm，照 Mac 上装的版本", "pnpm", "9.15.0", None, "新装", ["corepack install -g pnpm@9.15.0", pnpm]),
                ("pnpm，认不出版本", "pnpm", "", None, "新装", ["corepack install -g pnpm@latest", pnpm]),
                ("package.json 里写了用哪个 pnpm", "pnpm", "9.15.0", pinned, "新装", [pnpm])):
            folder = self.folder(tool)
            if manifest:
                write(folder / "package.json", manifest)
            with contextlib.redirect_stdout(io.StringIO()) as said:
                inside.install_dependencies({"python3": "", "pythons": [], "nodes": [{"path": str(folder), "tool": tool, "version": version}]}, env)
            self.same(label, Path(f"{folder}.log").read_text().splitlines(), [*commands, f"node {folder}/node_modules/playwright/cli.js install chromium"])
            with self.row(f"{label}：说了怎么来的"):
                self.assertIn(f"{folder}/node_modules（{origin} ", said.getvalue())

    def test_expiry(self):
        """两周没用过的清掉，正有人用的留着"""
        write(self.store / "interrupted.lock")                  # 装到一半被杀：没有成品，只有半份
        write(self.store / "interrupted.partial/x")
        for key, age_days in (("fresh", 1), ("stale", 15), ("stale-in-use", 15)):
            write(self.store / f"{key}.lock")
            write(self.store / key / "pkg/index.js")
            os.utime(self.store / key, (time.time() - age_days * DAY,) * 2)
        with (self.store / "stale-in-use.lock").open("w") as lock:
            inside.fcntl.flock(lock, inside.fcntl.LOCK_SH)
            inside.expire_node_cache(self.store)
        self.same("留下的", sorted(path.name for path in self.store.iterdir() if path.is_dir()), ["fresh", "stale-in-use"])


# ───────────────────────── worker_run_remote：替身 ─────────────────────────

class RemoteCase(Case):
    """工作机的目录换到临时位置。加密盘状态、剩余空间是变量；以 root 跑的命令记下来，在临时目录里做出同样的效果。"""

    def setUp(self):
        super().setUp()
        work = self.root / "work"
        self.vault, self.free = "unlocked", 100 * G
        self.as_root, self.broken_program = [], ""
        self.swap(remote, WORK=work, REPOS=work / "repos", JOBS=work / "jobs", BOXES=work / "boxes", WAITING=work / "jobs/.waiting",
                  TRASH=work / "boxes/.trash", CGROUPS=self.root / "cgroups", LOCK_PATH=f"{self.root}/lock", ACTIVITY=self.root / "activity",
                  SWAPS=self.root / "swaps", RESOLV_CONF=self.root / "resolv.conf", CORE_PATTERN=self.root / "core_pattern",
                  BOOTSTRAP_MARK=self.root / "bootstrap-version", VAULT_IMAGE=f"{self.root}/vault.img",
                  vault_state=lambda: self.vault, run_as_root=self.run_as_root)
        self.swap(shutil, disk_usage=lambda _path: SimpleNamespace(free=self.free, total=900 * G))
        for folder in (remote.REPOS, remote.WAITING, remote.BOXES, remote.CGROUPS):
            folder.mkdir(parents=True)
        write(remote.RESOLV_CONF, "nameserver 192.0.2.53\n")
        # 真的 sudo 一次都不能碰到
        write(self.root / "bin/sudo", f"""#!/bin/sh
echo "$*" >> {self.root}/sudo.log
shift
case "$1" in xargs | rm | mkdir | tar | mv) exec "$@" ;; sh) echo "pid 42 python3 secret-command" ;; esac
""", 0o755)
        write(self.root / "bin/pgrep", f"#!/bin/sh\n[ \"$1\" = -f ] && exec grep -qE \"$2\" {self.root}/processes\n", 0o755)
        write(self.root / "processes", "sshd: someone@notty\nvim notes@pts/0\n")
        self.set_env(PATH=f"{self.root}/bin:{os.environ['PATH']}")

    def run_as_root(self, program: str, *argv: str) -> None:
        self.as_root.append([program, *argv])
        if program == self.broken_program or (program == "umount" and self.vault != "unlocked"):
            raise remote.WorkerError(f"{program} 失败：假装的")
        if program == "install":                     # -d -o job -g job -m 700 <目录…>
            for path in argv[argv.index("700") + 1:]:
                Path(path).mkdir(exist_ok=True)
        elif program == "systemd-run":
            self.unit(argv[0][len("--unit="):] + ".service").mkdir()
        elif program == "systemctl":
            self.unit(argv[1]).rmdir()
        elif program in ("umount", "cryptsetup", "mount"):
            self.vault = {"umount": "opened", "cryptsetup": "locked", "mount": "unlocked"}[program]

    def unit(self, name: str) -> Path:
        return remote.CGROUPS / name

    def make_repo(self, *job_ids: str) -> str:
        """bare 仓，给每个任务一组引用；返回那个（空的）提交。"""
        bare = remote.REPOS / "demo.git"
        git(self.root, "init", "-q", "--bare", str(bare))
        self.commit = git(bare, "commit-tree", git(bare, "mktree"), "-m", "x")
        for job_id in job_ids:
            for name in ("code", "trunk0"):
                git(bare, "update-ref", f"refs/worker/jobs/{job_id}/{name}", self.commit)
        return self.commit

    def jobs_with_refs(self) -> list[str]:
        names = git(remote.REPOS / "demo.git", "for-each-ref", "--format=%(refname)", "refs/worker/jobs").split()
        return sorted({name.split("/")[3] for name in names})

    def add_job(self, job_id: str = JOB, *, is_running: bool = False, hours_ago: float = 0, began: str = "x", ended: str = "success exited 0\n",
                changes: str = '{"count": 0, "bytes": 0, "names": []}\n', **fields) -> Path:
        job_dir = remote.JOBS / job_id
        record = {"id": job_id, "repo": "demo", "label": "t", "mem_bytes": G, "gpu": False, "session_id": None, "started_monotonic": 0, **fields}
        for name, text in (("job.json", json.dumps(record)), ("began", began), ("exit", ended), ("changes", changes), ("prepare.log", ""), ("output.log", "")):
            write(job_dir / name, text)
        os.utime(job_dir / "exit", (time.time() - hours_ago * 3600,) * 2)
        write(remote.BOXES / "demo" / job_id / "home/checkout.txt")
        if is_running:
            self.unit(f"worker-job-{job_id}.service").mkdir()
        return job_dir

    def left(self) -> list[str]:
        """还留着的任务：控制目录和检出都在的。"""
        jobs = {path.name for path in remote.JOBS.iterdir() if path.name != ".waiting"}
        boxes = {path.name for path in (remote.BOXES / "demo").iterdir()} - {"cache"}
        self.assertEqual(jobs, boxes)
        return sorted(jobs)

    def wait_in_line(self, *job_ids: str) -> None:
        for job_id in job_ids:
            write(remote.WAITING / job_id, json.dumps({"reason": "memory", "mem_bytes": 2 * G, "since": 1000.0}))

    def request(self, job_id: str = JOB, **fields) -> dict:
        return {"id": job_id, "repo": "demo", "label": "秘密标签", "home": "/Users/someone", "mem_bytes": 2 * G, "budget_bytes": 16 * G, "gpu": False,
                "session_id": None, "plan": {"id": job_id}, "inside": "print()\n", "known": {}, **fields}

    def refused(self, call, *arguments) -> tuple[str, str]:
        """（kind, 原因）。没拒绝也照样返回，由调用处那条用例去红：在这里就断言的话，看不出是哪一条。"""
        try:
            call(*arguments)
        except remote.WorkerError as err:
            return err.kind, str(err)
        return "没有拒绝", ""


# ───────────────────────── worker_run_remote：结局和准入 ─────────────────────────

class Outcome(RemoteCase):
    def test_exit_outcome(self):
        """systemd 的记录 → 退出码"""
        for label, record, was_cancelled, want in (
                ("正常退出", "success exited 0\n", False, ("exited", 0)), ("非零退出", "exit-code exited 3\n", False, ("exited", 3)),
                ("被信号杀", "signal killed SEGV\n", False, ("signal SEGV", 139)), ("崩溃", "core-dump dumped ABRT\n", False, ("signal ABRT", 134)),
                ("超内存", "oom-kill killed KILL\n", False, ("memory", 137)), ("超内存时主命令自己先退了", "oom-kill exited 1\n", False, ("memory", 137)),
                ("服务的进程没起来过", "resources\n", False, ("resources", 1)),
                ("被取消", "success killed TERM\n", True, ("cancelled", 143)), ("被取消，自己收拾完才退", "success exited 0\n", True, ("cancelled", 143))):
            outcome = remote.exit_outcome(record, was_cancelled)
            self.same(label, (outcome["reason"], outcome["exit_code"]), want)

    def test_states(self):
        """每种状态"""
        done = {"state": "done", "mem_bytes": G, "began_ns": 1700000000123456789, "changes": {"count": 0, "bytes": 0, "names": []}}
        not_started = {"state": "not_started", "mem_bytes": G}
        for label, job, was_cancelled, want in (
                ("在准备", {"is_running": True, "began": "", "ended": ""}, False, {"state": "preparing"}),
                ("在跑", {"is_running": True, "ended": ""}, False, {"state": "running"}),
                ("主命令退了、还在收尾：不算结束", {"is_running": True}, False, {"state": "running"}),
                ("跑完", {"ended": "exit-code exited 3\n"}, False, {**done, "reason": "exited", "exit_code": 3}),
                ("跑完，改动清单没写完", {"changes": '{"count": 1'}, False, {**done, "reason": "exited", "exit_code": 0, "changes": None}),
                ("跑到一半被取消", {"ended": "success killed TERM\n"}, True, {**done, "reason": "cancelled", "exit_code": 143}),
                ("准备阶段失败", {"began": "", "ended": "exit-code exited 1\n"}, False, {**not_started, "reason": "exited", "exit_code": 1}),
                ("准备阶段超内存", {"began": "", "ended": "oom-kill killed KILL\n"}, False, {**not_started, "reason": "memory", "exit_code": 137}),
                ("准备阶段工作机重启", {"began": "", "ended": ""}, False, {"state": "not_started", "reason": "lost"}),
                ("跑到一半工作机重启", {"ended": ""}, False, {"state": "lost", "reason": "lost"}),
                ("退出码只写了一半", {"ended": "success exited"}, False, {"state": "lost", "reason": "lost"})):
            job_id = f"20260101-000000-{len(list(remote.JOBS.iterdir())):04x}"
            job_dir = self.add_job(job_id, **job)
            os.utime(job_dir / "began", ns=(1700000000123456789,) * 2)
            if was_cancelled:
                write(job_dir / "cancelled")
            with self.row(label):
                self.assertEqual(remote.job_outcome(job_id), want)
        self.same("工作机上没有", remote.job_outcome("20250101-000000-0000"), {"state": "missing"})


class Admission(RemoteCase):
    def refusal(self, mem_gb: int, *, gpu: bool = False, running: tuple = (), ahead: tuple = ()) -> Optional[str]:
        """预算 16G。running 每项是（几 G, 是否显卡），ahead 每项是先来的（几 G, 等了几秒）。返回在等什么。"""
        refusal = remote.admission_refusal({"mem_bytes": mem_gb * G, "gpu": gpu, "budget_bytes": 16 * G},
                                           [{"mem_bytes": size * G, "gpu": has_gpu} for size, has_gpu in running],
                                           [{"mem_bytes": size * G, "since": time.time() - waited} for size, waited in ahead])
        return refusal and refusal[0]

    def test_budget(self):
        """内存预算和显卡"""
        self.same("空着", self.refusal(8), None)
        self.same("正好用满", self.refusal(8, running=((8, False),)), None)
        self.same("超一点", self.refusal(9, running=((8, False),)), "memory")
        self.same("几个加起来超了", self.refusal(4, running=((7, False), (6, False))), "memory")
        self.same("第二个显卡任务", self.refusal(1, gpu=True, running=((1, True),)), "gpu")
        self.same("显卡被占不影响普通任务", self.refusal(1, running=((1, True),)), None)
        self.same("别人不用显卡", self.refusal(1, gpu=True, running=((1, False),)), None)

    def test_queue(self):
        """内存先来先得，但空着的不浪费"""
        self.same("前面的放得下：让它先起", self.refusal(1, ahead=((8, 5),)), "memory")
        self.same("前面的放不下、自己放得下：先起", self.refusal(2, running=((10, False),), ahead=((8, 590),)), None)
        self.same("前面的等满 10 分钟：不许再插队", self.refusal(2, running=((10, False),), ahead=((8, 610),)), "memory")
        self.same("几个里有一个等满就不行", self.refusal(2, running=((10, False),), ahead=((8, 5), (9, 610))), "memory")

    def test_waiters(self):
        """先来的里面，只算还有音讯的、等内存的"""
        for job_id, reason, silent_for in (("1-early", "memory", 0), ("2-gpu", "gpu", 0), ("3-gone", "memory", 31), ("9-late", "memory", 0)):
            write(remote.WAITING / job_id, json.dumps({"reason": reason, "mem_bytes": 3 * G, "since": 1000.0}))
            os.utime(remote.WAITING / job_id, (time.time() - silent_for,) * 2)
        self.same("谁", remote.earlier_waiters("5-me"), [{"reason": "memory", "mem_bytes": 3 * G, "since": 1000.0}])
        self.same("没了音讯的登记顺手清掉", sorted(path.name for path in remote.WAITING.iterdir()), ["1-early", "2-gpu", "9-late"])


# ───────────────────────── worker_run_remote：起、停、清 ─────────────────────────

class Submit(RemoteCase):
    def test_admitted(self):
        """放行：登记删掉，任务起来"""
        commit = self.make_repo(JOB)
        self.wait_in_line(JOB)
        self.same("回答", remote.submit_job(self.request(known={"base": commit}, session_id="s-1")), {"refused": None})
        self.same("登记删掉", list(remote.WAITING.iterdir()), [])
        self.same("服务起来", remote.running_ids(), [JOB])
        job_dir, box = remote.JOBS / JOB, remote.BOXES / "demo"
        record = json.loads((job_dir / "job.json").read_text())
        with self.row("什么时候起的"):
            self.assertLess(abs(record.pop("started_monotonic") - time.monotonic()), 60)
        self.same("记录", record, {"id": JOB, "repo": "demo", "label": "秘密标签", "mem_bytes": 2 * G, "gpu": False, "session_id": "s-1"})
        self.same("列得出来", [job["id"] for job in remote.list_jobs({})["jobs"]], [JOB])
        self.same("沙箱里那一段和计划", ((job_dir / "inside.py").read_text(), json.loads((job_dir / "plan.json").read_text())), ("print()\n", {"id": JOB}))
        self.same("任务只读的两个、能写的三个", {name: oct((job_dir / name).stat().st_mode & 0o777) for name in
                                       ("inside.py", "plan.json", "prepare.log", "began", "changes")},
                  {"inside.py": "0o644", "plan.json": "0o644", "prepare.log": "0o666", "began": "0o666", "changes": "0o666"})
        self.same("此刻的状态", remote.job_outcome(JOB), {"state": "preparing"})
        (_, *owned), launch = self.as_root
        self.same("交给任务用户的目录：不含 <任务号> 这一层", (owned[:7], owned[7:]),
                  (["-d", "-o", "job", "-g", "job", "-m", "700"],
                   [str(box / name) for name in ("cache", f"{JOB}/home", f"{JOB}/home/.cache", f"{JOB}/tmp")]))
        self.same("<任务号> 这一层自己建", (box / JOB).is_dir(), True)
        with self.row("命令是沙箱里那一段；标签不进系统日志"):
            self.assertEqual(launch[-3:], ["/usr/bin/python3", "-I", "/work/inside.py"])
            self.assertNotIn("秘密标签", " ".join(launch))
        self.same("记下基准提交，下次只传增量", git(remote.REPOS / "demo.git", "rev-parse", "refs/worker/known/base"), commit)

    def test_refused(self):
        """不放行：留登记，不起"""
        self.make_repo(JOB)
        self.add_job("20250101-000000-0001", is_running=True, mem_bytes=15 * G, gpu=True)
        for label, fields, kind, reason in (("等内存", {}, "memory", "内存预算 16G，在跑的任务占了 15G"), ("等显卡", {"gpu": True}, "gpu", "显卡上已有任务在跑")):
            self.same(f"{label}：说原因", remote.submit_job(self.request(**fields)), {"refused": reason})
            ticket = json.loads((remote.WAITING / JOB).read_text())
            self.same(f"{label}：登记", (ticket["reason"], ticket["mem_bytes"]), (kind, 2 * G))
        self.wait_in_line(JOB)
        remote.submit_job(self.request())
        self.same("再来问，还是从第一次来的时候算起", json.loads((remote.WAITING / JOB).read_text())["since"], 1000.0)
        self.same("没有起", (remote.running_ids(), self.as_root), (["20250101-000000-0001"], []))

    def test_first_come(self):
        """两个都放得下：先来的先起，不看谁先问"""
        early, late = "20260101-000000-0001", "20260101-000000-0002"
        self.make_repo(early, late)
        self.wait_in_line(early, late)
        self.same("后来的", remote.submit_job(self.request(late)), {"refused": "该先轮到前面的 1 个任务"})
        self.same("先来的", remote.submit_job(self.request(early)), {"refused": None})

    def test_withdrawn(self):
        """引用没了 = 已经撤回：迟到的提交不许再起"""
        self.make_repo()
        self.same("报错", self.refused(remote.submit_job, self.request()), ("failed", "任务已经撤回"))
        self.same("没有起", (remote.running_ids(), self.as_root, (remote.JOBS / JOB).exists()), ([], [], False))

    def test_launch_failure(self):
        """起不来：什么都不留下"""
        other = "20260101-000000-bbbb"
        self.make_repo(JOB, other)
        self.broken_program = "systemd-run"
        self.same("报错", self.refused(remote.submit_job, self.request()), ("failed", "systemd-run 失败：假装的"))
        self.same("控制目录、检出、引用都清掉", (self.left(), self.jobs_with_refs()), ([], [other]))
        remote.RESOLV_CONF.unlink()
        with self.row("没料到的系统错误也一样"):
            self.assertRaises(OSError, remote.submit_job, self.request(other))
            self.assertEqual((self.left(), self.jobs_with_refs()), ([], []))


class Cleanup(RemoteCase):
    OLD, RECENT = "20260101-000000-0001", "20260101-000000-0002"

    def test_expired(self):
        """过期的清掉，在跑的不动"""
        self.make_repo(self.OLD, self.RECENT, JOB)
        self.add_job(self.OLD, hours_ago=24 * 8)
        self.add_job(self.RECENT, hours_ago=24 * 6)
        self.add_job(JOB, hours_ago=24 * 8, is_running=True)
        self.same("清了谁", remote.collect_garbage({"days": 7}), {"expired": [self.OLD], "broken": []})
        self.same("别的都在，它的引用也没了", (self.left(), self.jobs_with_refs()), ([self.RECENT, JOB], [self.RECENT, JOB]))

    def test_low_disk(self):
        """盘快满：从最旧的开始清几个，在跑的和刚结束的不动"""
        self.make_repo()
        hours = {f"20260101-000000-000{9 - age}": age * 5 for age in range(1, 8)}         # 越晚的号结束得越早：看的是结束时间，不是任务号
        for job_id, age in hours.items():
            self.add_job(job_id, hours_ago=age)
        self.add_job("20260101-000000-just", hours_ago=0.5)
        self.add_job("20260101-000000-runs", hours_ago=100, is_running=True)
        self.free = 41 * G
        self.same("够用就不清", remote.expire_jobs(7)["expired"], [])
        self.free = 39 * G
        self.same("不够：最旧的五个", remote.expire_jobs(7)["expired"], [f"20260101-000000-000{number}" for number in (2, 3, 4, 5, 6)])
        self.same("留下的", self.left(), [f"20260101-000000-{name}" for name in ("0007", "0008", "just", "runs")])
        remote.expire_jobs(7)
        self.same("还不够就接着清，一小时内结束的始终不动：结果可能正在取", self.left(), ["20260101-000000-just", "20260101-000000-runs"])

    def test_broken_records(self):
        """断电留下的坏记录、坏仓只影响它自己"""
        self.make_repo(self.OLD, self.RECENT)
        (self.add_job(self.OLD, hours_ago=24 * 9) / "job.json").write_text("")
        self.add_job(self.RECENT, hours_ago=24 * 8)
        (remote.REPOS / "bad.git").mkdir()
        report = remote.expire_jobs(7)
        self.same("都清掉", (report["expired"], self.left(), self.jobs_with_refs()), ([self.OLD, self.RECENT], [], []))
        with self.row("坏仓说出来"):
            self.assertEqual(len(report["broken"]), 1)
            self.assertIn("not a git repository", report["broken"][0])
        (self.add_job(JOB) / "job.json").write_text("")
        self.add_job("20260101-000000-0009")
        self.add_job("20260101-000000-000a", ended="signal killed RTMIN+1\n")
        jobs = remote.list_jobs({})["jobs"]
        self.same("列任务时坏的那条照样列，被实时信号杀掉的也不影响别的", [(job["id"], job["state"]) for job in jobs],
                  [("20260101-000000-0009", "done"), ("20260101-000000-000a", "broken"), (JOB, "broken")])
        self.same("坏的那条，Mac 上要显示的字段也不缺", jobs[-1], {"id": JOB, "state": "broken", "mem_bytes": 0, "repo": "?", "label": "?"})

    def test_stuck(self):
        """一个任务清不掉，别的照清"""
        bad_repo, half_deleted = "20260101-000000-0003", "20260101-000000-0004"
        self.make_repo(bad_repo, half_deleted, JOB)
        for job_id in (bad_repo, half_deleted, JOB):
            self.add_job(job_id, hours_ago=24 * 8)
        (remote.BOXES / "gone").mkdir()
        (remote.BOXES / "demo" / bad_repo).rename(remote.BOXES / "gone" / bad_repo)          # 它的仓没了
        write(remote.TRASH / half_deleted / "x")                                            # 同名的检出已经在垃圾里
        report = remote.expire_jobs(7)
        self.same("清掉的", report["expired"], [JOB])
        self.same("清不掉的各说一条", [line.split("：")[0] for line in report["broken"]], [bad_repo, half_deleted])

    def test_orphans(self):
        """推上来却没跑起来的：过了期才清引用"""
        old, recent, queued, launched = (time.strftime(f"%Y%m%d-%H%M%S-{tail}", time.gmtime(time.time() - hours * 3600))
                                         for hours, tail in ((200, "0001"), (25, "0002"), (23, "0003"), (200, "0004")))
        self.make_repo(old, recent, queued, launched)
        self.add_job(launched, hours_ago=1, is_running=True)
        remote.expire_jobs(7)
        self.same("只清过期的，起来过的不算", self.jobs_with_refs(), sorted([recent, queued, launched]))
        remote.expire_jobs(0)
        self.same("期限给 0 也留着一天内的：可能还在排队，任务号里的时间按 UTC 算", self.jobs_with_refs(), sorted([queued, launched]))

    def test_discard(self):
        """成功后清现场：在跑的不动"""
        self.make_repo(JOB, self.OLD)
        self.add_job(JOB)
        self.add_job(self.OLD, is_running=True)
        for job_id in (JOB, self.OLD):
            self.same(f"{job_id} 回答", remote.discard({"id": job_id}), {})
        self.same("结束的清干净，在跑的还在", (self.left(), self.jobs_with_refs()), ([self.OLD], [self.OLD]))
        with self.row("挪走的检出放到后台去删，只删它们"):
            self.assertRegex((self.root / "sudo.log").read_text(),
                             fr"systemd-run .*--unit=worker-trash\.service sh -c .*rm -rf --one-file-system {remote.TRASH}/\*;")

    def test_withdraw(self):
        """撤回：排队登记和引用收掉；已经起来的，没人要了就停掉，还有人要就不动"""
        self.make_repo(JOB, self.OLD, self.RECENT)
        self.add_job(JOB, is_running=True)
        self.add_job(self.RECENT)
        self.wait_in_line(self.OLD)
        ask = lambda job_id, keep_started, repo="demo": remote.withdraw_job({"id": job_id, "repo": repo, "keep_started": keep_started})  # noqa: E731
        self.same("还在排队的", (ask(self.OLD, True), list(remote.WAITING.iterdir()), self.jobs_with_refs()), ({"is_started": False}, [], [self.RECENT, JOB]))
        self.same("起来了，还有人要", (ask(JOB, True), remote.running_ids(), self.as_root), ({"is_started": True}, [JOB], []))
        self.same("起来了，没人要", (ask(JOB, False), self.as_root), ({"is_started": False}, [["systemctl", "stop", f"worker-job-{JOB}.service"]]))
        self.same("只清它自己", (self.left(), self.jobs_with_refs()), ([self.RECENT], [self.RECENT]))
        self.same("仓都还没有时也不报错", ask(JOB, False, "never-pushed"), {"is_started": False})

    def test_cancel(self):
        """取消：先留记号再停；没在跑的不能变成「被取消」"""
        self.add_job(JOB, is_running=True)
        self.add_job(self.OLD)
        marked = []
        self.swap(remote, run_as_root=lambda *argv: marked.append((argv, (remote.JOBS / JOB / "cancelled").exists())))
        remote.cancel_job({"id": JOB})
        self.same("停的时候记号已经在了", marked, [(("systemctl", "stop", f"worker-job-{JOB}.service"), True)])
        self.same("没在跑的", (self.refused(remote.cancel_job, {"id": self.OLD}), (remote.JOBS / self.OLD / "cancelled").exists()),
                  (("failed", "这个任务没在跑"), False))

    def test_as_root(self):
        """以 root 跑的命令：参数不进 sudo 的命令行，逐字到达"""
        real_run_as_root("mkdir", f"{self.root}/a b", f"{self.root}/$HOME")
        self.same("目录建对了", ((self.root / "a b").is_dir(), (self.root / "$HOME").is_dir()), (True, True))
        self.same("sudo 的命令行", (self.root / "sudo.log").read_text(), "-n xargs -0 mkdir\n")
        with self.row("失败要报出来"):
            self.assertIn("mkdir 失败", self.refused(real_run_as_root, "mkdir", f"{self.root}/a b")[1])


class Prepare(RemoteCase):
    def setUp(self):
        super().setUp()
        write(remote.BOOTSTRAP_MARK, remote.bootstrap_version())
        write(remote.CORE_PATTERN, "core\n")
        write(remote.SWAPS, "Filename\tType\tSize\tUsed\tPriority\n")

    def prepare(self) -> dict:
        return remote.prepare_repo({"repo": "demo", "keep_days": 7})

    def test_ready(self):
        """一切就绪：建好仓，报上次推过的提交和剩余空间"""
        self.same("新仓", self.prepare(), {"known": [], "free_bytes": 100 * G})
        self.same("收得下浅克隆", git(remote.REPOS / "demo.git", "config", "receive.shallowUpdate"), "true")
        shutil.rmtree(remote.REPOS / "demo.git")
        commit = self.make_repo(JOB)
        git(remote.REPOS / "demo.git", "update-ref", "refs/worker/known/base", commit)
        self.add_job(JOB, hours_ago=24 * 8)
        self.same("推过的仓", self.prepare()["known"], [commit])
        self.same("顺手清过期的", self.left(), [])

    def test_refusals(self):
        """不能跑任务的情况各自说清"""
        swap_on = "Filename\tType\tSize\tUsed\tPriority\n/dev/sdc partition 4194304 0 -2\n"
        for label, path, bad, want in (
                ("软件清单变了", remote.BOOTSTRAP_MARK, "另一个版本", ("failed", "先跑一次 bootstrap")),
                ("崩溃转储会送到没加密的盘", remote.CORE_PATTERN, "|/wsl-capture-crash %t %E\n", ("failed", "崩溃转储")),
                ("swap 开着", remote.SWAPS, swap_on, ("failed", "swap 开着"))):
            good = path.read_text()
            write(path, bad)
            kind, reason = self.refused(self.prepare)
            with self.row(label):
                self.assertEqual(kind, want[0])
                self.assertIn(want[1], reason)
            write(path, good)
        remote.BOOTSTRAP_MARK.unlink()
        with self.row("从没准备过"):
            self.assertIn("先跑一次 bootstrap", self.refused(self.prepare)[1])
        write(remote.BOOTSTRAP_MARK, remote.bootstrap_version())
        self.free = 4 * G
        with self.row("盘满：现在不行，以后可以"):
            kind, reason = self.refused(self.prepare)
            self.assertEqual(kind, "busy")
            self.assertIn("只剩 4.0G", reason)
        self.free, self.vault = 100 * G, "locked"
        self.same("上着锁", self.refused(self.prepare), ("locked", "加密盘没解锁"))
        self.vault = "missing"
        self.same("容器不见了：不是解锁能解决的", self.refused(self.prepare), ("failed", "加密盘状态不对：missing"))


    def test_exclusive(self):
        """几个会话同时来：准入、撤回、清理、建仓、上锁、挂载都拿着同一把锁做"""
        held = []

        def note_lock(*_, **__) -> str:
            with open(remote.LOCK_PATH, "a", encoding="utf-8") as lock:
                try:
                    remote.fcntl.flock(lock, remote.fcntl.LOCK_EX | remote.fcntl.LOCK_NB)
                except BlockingIOError:
                    held.append(True)
                else:
                    held.append(False)
            return ""

        def opened_first() -> None:
            self.vault = "opened"
            remote.mount_vault({})

        ask = {"id": JOB, "repo": "demo", "keep_started": False}
        for label, step, prepare, act in (                                   # step：这个动作里要拿着锁做的第一步
                ("建仓", "git", str, self.prepare), ("准入", "launch_job", lambda: self.make_repo(JOB), lambda: remote.submit_job(self.request())),
                ("撤回", "delete_job_refs", str, lambda: remote.withdraw_job(ask)), ("清理", "discard_job", self.add_job, lambda: remote.expire_jobs(0)),
                ("上锁", "unmount_everywhere", str, lambda: remote.lock_vault({"idle_sec": 0})), ("挂载", "run_as_root", str, opened_first)):
            held.clear()
            prepare()
            with mock.patch.object(remote, step, note_lock):
                act()
            self.same(label, held[:1], [True])

    def test_locked(self):
        """上着锁时每个动作都说是上着锁：Mac 解了锁会再来一次"""
        self.vault = "locked"
        ask = {**self.request(), "keep_days": 7, "days": 7, "keep_started": False, "offsets": [0, 0], "once": True}
        for act in (remote.prepare_repo, remote.submit_job, remote.withdraw_job, remote.follow_job, remote.cancel_job, remote.discard,
                    remote.collect_garbage, remote.list_jobs):
            self.same(act.__name__, self.refused(act, ask), ("locked", "加密盘没解锁"))


class Tools(RemoteCase):
    def test_install(self):
        """下载的东西校验值对得上才装"""
        package = self.root / "tool.tar.gz"
        write(self.root / "src/tool-1/bin/tool", "new")
        subprocess.run(["tar", "-czf", str(package), "-C", str(self.root / "src"), "tool-1"], check=True)
        write(self.root / "bin/curl", f"#!/bin/sh\nwhile [ \"$1\" != -o ]; do shift; done\nexec cp {package} \"$2\"\n", 0o755)
        self.swap(remote, TOOLS_DIR=self.root / "tools")
        write(remote.TOOLS_DIR / "tool-1.partial/leftover")
        tool = remote.Tool("tool-1", "https://example.invalid/tool.tar.gz", hashlib.sha256(package.read_bytes()).hexdigest(), ["bin/tool"])
        with self.row("不对"):
            self.assertIn("校验值不对，没有安装", self.refused(remote.install_tool, tool._replace(sha256="0" * 64))[1])
            self.assertFalse((remote.TOOLS_DIR / "tool-1").exists())
        remote.install_tool(tool)
        self.same("对：装好，上次没装完的不掺进来", [str(path.relative_to(remote.TOOLS_DIR)) for path in remote.TOOLS_DIR.rglob("*") if path.is_file()], ["tool-1/bin/tool"])
        write(self.root / "bin/curl", "#!/bin/sh\nexit 22\n", 0o755)
        with self.row("下载失败"):
            self.assertIn("下载失败", self.refused(remote.install_tool, tool._replace(name="tool-2"))[1])


# ───────────────────────── worker_run_remote：日志和取回 ─────────────────────────

@contextlib.contextmanager
def captured_bytes():
    """顶替标准输出，收下写进 sys.stdout.buffer 的字节。"""
    sink = io.BytesIO()
    with contextlib.redirect_stdout(io.TextIOWrapper(sink, write_through=True)) as wrapper:
        yield sink
    wrapper.detach()


class Results(RemoteCase):
    def setUp(self):
        super().setUp()
        self.box_home, self.cache = remote.BOXES / "demo" / JOB / "home", remote.BOXES / "demo/cache"
        self.scratch = remote.BOXES / "demo" / JOB / "tmp"
        for name in ("repo/out.txt", "repo/deep/a.txt", "repo/.git/config", "repo/deep/.git/x"):
            write(self.box_home / name, name)
        write(self.cache / "x")
        write(self.scratch / "y")
        write(self.root / "outside.txt", "TOPSECRET")
        write(remote.BOXES / "demo/other-job/home/x")

    def pull(self, *items: tuple[str, int, bool], max_bytes: int = 1000) -> tuple[dict, dict]:
        """items 的每项是（沙箱里的路径, since_ns, 是不是点名要的）。返回回答，和归档里的 名字 → 内容（目录是 None）。"""
        asked = [{"path": path, "since_ns": since_ns, "is_required": is_required} for path, since_ns, is_required in items]
        with captured_bytes() as sink:
            reply = remote.pull_files({"repo": "demo", "id": JOB, "home": "/Users/someone", "items": asked, "max_bytes": max_bytes})
        sink.seek(0)
        with tarfile.open(fileobj=sink, mode="r:gz") as archive:
            found = {member.name: archive.extractfile(member).read().decode() if member.isreg() else None for member in archive}
        return reply, found

    def test_in_box(self):
        """沙箱里的路径 → 真实文件；任务目录之外的一律没有"""
        (self.box_home / "to-outside").symlink_to(self.root / "outside.txt")
        (self.box_home / "to-etc").symlink_to("/etc")
        (self.box_home / "to-sibling").symlink_to("../../other-job")
        (self.box_home / "to-repo").symlink_to("repo")
        for label, path, want in (
                ("家目录下", "/Users/someone/repo/out.txt", self.box_home / "repo/out.txt"), ("家目录本身", "/Users/someone", self.box_home),
                (".cache 是同仓共用的那份", "/Users/someone/.cache/x", self.cache / "x"), ("临时目录", "/private/tmp/y", self.scratch / "y"),
                ("指向里面的链接", "/Users/someone/to-repo/out.txt", self.box_home / "repo/out.txt"),
                ("指向外面的链接", "/Users/someone/to-outside", None), ("经过指向外面的链接", "/Users/someone/to-etc/hosts", None),
                ("指向别的任务的链接", "/Users/someone/to-sibling/home/x", None), ("家目录之外", "/etc/hosts", None),
                ("名字只是前面一样", "/Users/someone-else/x", None), ("..", "/Users/someone/../../other-job/home/x", None)):
            self.same(label, remote.in_box({"repo": "demo", "id": JOB, "home": "/Users/someone"}, path), want)

    def test_since(self):
        """自动取的只要主命令开始之后写过的；.git 一律不带"""
        time.sleep(0.02)
        since_ns = time.time_ns()
        time.sleep(0.02)
        write(self.box_home / "repo/deep/new.txt")
        source = self.box_home / "repo"
        names = lambda since: [name for _, name in remote.files_to_pull(source, since)]  # noqa: E731
        self.same("全要", names(0), ["/deep", "/deep/a.txt", "/deep/new.txt", "/out.txt"])
        self.same("只要新的（目录跟着变了）", names(since_ns), ["/deep", "/deep/new.txt"])
        self.same("单个文件", remote.files_to_pull(source / "out.txt", 0), [(source / "out.txt", "")])
        self.same("单个文件，没动过", remote.files_to_pull(source / "out.txt", since_ns), [])

    def test_archive(self):
        """归档里的名字是「第几项/相对路径」"""
        os.link(self.box_home / "repo/deep/a.txt", self.box_home / "repo/deep/hard.txt")
        (self.box_home / "to-outside").symlink_to(self.root / "outside.txt")
        reply, found = self.pull(("/Users/someone/repo/out.txt", 0, True), ("/Users/someone/repo/deep", 0, True), ("/Users/someone/nope", 0, True),
                                 ("/Users/someone/maybe", 1, False), ("/Users/someone/to-outside", 0, True))
        self.same("内容；互为硬链接的两份都是实的", found, {"0": "repo/out.txt", "1/a.txt": "repo/deep/a.txt", "1/hard.txt": "repo/deep/a.txt"})
        self.same("点名要的没有才算缺", reply, {"missing": ["/Users/someone/nope", "/Users/someone/to-outside"], "count": 3})
        _, found = self.pull(("/Users/someone/repo", 0, True), max_bytes=10 ** 6)
        self.same("目录自己只是一条，不会把里面的 .git 也带上", sorted(found), ["0/deep", "0/deep/a.txt", "0/deep/hard.txt", "0/out.txt"])

    def test_size_limit(self):
        """超过上限：一个字节都不传，说清多大"""
        write(self.box_home / "big.bin", "x" * 3 * 1024 ** 2)
        asked = {"path": "/Users/someone/big.bin", "since_ns": 0, "is_required": True}
        request = {"repo": "demo", "id": JOB, "home": "/Users/someone", "items": [asked]}
        with captured_bytes() as sink:
            refusal = self.refused(remote.pull_files, {**request, "max_bytes": 3 * 1024 ** 2 - 1})
            self.same("报错", refusal, ("failed", "要取回的有 3MB，超过上限 3MB"))
            self.same("没有输出", sink.getvalue(), b"")
            self.same("正好等于上限就行", remote.pull_files({**request, "max_bytes": 3 * 1024 ** 2})["count"], 1)

    def follow(self, *offsets: int) -> tuple[bytes, dict]:
        with captured_bytes() as sink:
            outcome = remote.follow_job({"id": JOB, "offsets": list(offsets), "once": True})
        return sink.getvalue(), outcome

    def test_follow(self):
        """准备日志、一个 NUL、主命令输出，各自从断点接着给"""
        job_dir = self.add_job(began="", ended="", is_running=True)
        (job_dir / "prepare.log").write_bytes(b"set\0up\n")
        (job_dir / "output.log").write_bytes(b"he\0llo\n")
        self.same("还在准备：没有分隔", self.follow(0, 0), (b"set?up\n", {"state": "preparing"}))
        write(job_dir / "began", "x")
        self.same("主命令开始了：准备日志里的 NUL 换掉，输出里的原样", self.follow(0, 0), (b"set?up\n\0he\0llo\n", {"state": "running"}))
        self.same("从断点接着给，分隔每次都有", self.follow(4, 5), (b"up\n\0o\n", {"state": "running"}))
        self.same("已经清掉的", remote.follow_job({"id": "20250101-000000-0000", "offsets": [0, 0], "once": True}), {"state": "missing"})

    def test_follow_failed_start(self):
        """主命令起不来：「开始了」的标记闪一下又撤掉，原因也要给到"""
        job_dir = self.add_job(began="x", ended="", is_running=True)
        (job_dir / "prepare.log").write_bytes(b"setup\n")
        moves = [lambda: (write(job_dir / "began", ""), write(job_dir / "prepare.log", "setup\nno interpreter\n")),
                 lambda: (write(job_dir / "exit", "exit-code exited 1\n"), self.unit(f"worker-job-{JOB}.service").rmdir())]
        self.swap(remote, client_is_gone=lambda _seconds: moves.pop(0)() and False)
        with captured_bytes() as sink:
            outcome = remote.follow_job({"id": JOB, "offsets": [0, 0], "once": False})
        self.same("日志", (sink.getvalue(), outcome["state"]), (b"setup\nno interpreter\n\0", "not_started"))

    def test_follow_rounds(self):
        """一直跟着：边跑边给，分隔只给一次；任务早就结束了才来，也给得全"""
        job_dir = self.add_job(began="", ended="", is_running=True)
        write(job_dir / "prepare.log", "setup\n")
        while_running = []
        with captured_bytes() as sink:
            moves = [lambda: write(job_dir / "began", "x"), lambda: write(job_dir / "output.log", "one\n"), str,
                     lambda: (while_running.append(sink.getvalue()), write(job_dir / "output.log", "one\ntwo\n"),
                              write(job_dir / "exit", "success exited 0\n"), self.unit(f"worker-job-{JOB}.service").rmdir())]
            self.swap(remote, client_is_gone=lambda _seconds: moves.pop(0)() and False)
            outcome = remote.follow_job({"id": JOB, "offsets": [0, 0], "once": False})
        self.same("还在跑的时候", while_running, [b"setup\n\0one\n"])
        self.same("跑完", (sink.getvalue(), outcome["state"]), (b"setup\n\0one\ntwo\n", "done"))
        with captured_bytes() as sink:
            remote.follow_job({"id": JOB, "offsets": [0, 0], "once": False})
        self.same("来晚了", sink.getvalue(), b"setup\n\0one\ntwo\n")

    def test_client_gone(self):
        """Mac 那头断了要察觉得到，不然跟随进程一直挂着"""
        reading, writing = os.pipe()
        with os.fdopen(reading) as stdin, mock.patch.object(sys, "stdin", stdin):
            self.same("还连着", remote.client_is_gone(0), False)
            os.close(writing)
            self.same("断了", remote.client_is_gone(0), True)


# ───────────────────────── worker_run_remote：沙箱属性 ─────────────────────────

class SandboxProperties(RemoteCase):
    def properties(self, **fields) -> dict[str, list[str]]:
        write(remote.RESOLV_CONF, "# nameserver 192.0.2.9\nsearch lan\nnameserver 198.51.100.1\nnameserver  203.0.113.7\n")
        found = collections.defaultdict(list)
        for line in remote.sandbox_properties(self.request(**fields)):
            name, _, value = line.partition("=")
            found[name].append(value)
        return found

    def test_network(self):
        """只能去公网：局域网、Tailscale、IPv6 全拦，只放行本机和现在用的 DNS"""
        found = self.properties()
        self.same("拦", sorted(" ".join(found["IPAddressDeny"]).split()),
                  ["10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "::/0"])
        self.same("放行", sorted(" ".join(found["IPAddressAllow"]).split()), ["127.0.0.0/8", "198.51.100.1", "203.0.113.7", "::1/128"])

    def test_limits(self):
        """内存、文件大小、身份"""
        found = self.properties(mem_bytes=3 * G)
        for name, want in (("MemoryMax", [str(3 * G)]), ("MemorySwapMax", ["0"]), ("OOMPolicy", ["kill"]), ("LimitFSIZE", ["10G"]),
                           ("LimitCORE", ["0"]), ("User", ["job"]), ("NoNewPrivileges", ["yes"])):
            self.same(name, found[name], want)

    def test_gpu(self):
        """没给 gpu 就没有显卡设备"""
        always = ["/dev/ptmx rw", "char-pts rw"]
        self.same("默认全拦", self.properties()["DevicePolicy"], ["closed"])
        self.same("没给", self.properties()["DeviceAllow"], always)
        self.same("给了", self.properties(gpu=True)["DeviceAllow"], [*always, "/dev/dxg rw"])

    def test_mounts(self):
        """看得见、写得了的只有自己仓的代码、自己的目录和这个仓的缓存"""
        found = self.properties()
        job_dir, box = remote.JOBS / JOB, remote.BOXES / "demo"
        self.same("能写的", sorted(" ".join(found["BindPaths"]).split()), sorted([
            f"{job_dir}/exit:/work/exit", f"{job_dir}/prepare.log:/work/prepare.log", f"{job_dir}/began:/work/began", f"{job_dir}/changes:/work/changes",
            f"{box}/{JOB}/home:/Users/someone", f"{box}/cache:/Users/someone/.cache",
            f"{box}/{JOB}/tmp:/tmp", f"{box}/{JOB}/tmp:/var/tmp", f"{box}/{JOB}/tmp:/private/tmp"]))
        self.same("只读的", sorted(" ".join(found["BindReadOnlyPaths"]).split()), sorted([
            f"{remote.REPOS}/demo.git", "-/mnt/wsl/resolv.conf", f"{job_dir}/inside.py:/work/inside.py", f"{job_dir}/plan.json:/work/plan.json"]))
        self.same("其余的地方盖住", (found["ProtectSystem"], found["ProtectHome"], [part.split(":")[0] for part in found["TemporaryFileSystem"][0].split()]),
                  (["strict"], ["yes"], ["/work", "/run", "/mnt", "/Users", "/private", "/dev/shm"]))


# ───────────────────────── worker_run_remote：状态和上锁 ─────────────────────────

class Status(RemoteCase):
    def setUp(self):
        super().setUp()
        self.real_path = Path
        self.swap(remote, Path=self.relocated)
        self.now, self.alarms = 1000.0, []
        self.swap(signal, alarm=self.alarms.append)
        self.swap(remote, time=SimpleNamespace(time=time.time, monotonic=lambda: self.now, sleep=self.let_pass))
        self.swap(remote, GPU_QUERY=["echo", "NVIDIA GeForce RTX 3060 Laptop GPU, 5, 6144, 7"])
        self.swap(os, cpu_count=lambda: 16)
        write(self.root / "proc/meminfo", "MemTotal: 100 kB\nMemFree: 1 kB\nMemAvailable: 30 kB\nSwapTotal: 50 kB\nSwapFree: 45 kB\n")
        write(self.root / "proc/stat", "cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 1 1 1 1 1 1 1 1 1\n")

    def relocated(self, path: str = ".") -> Path:
        """/proc 和 /sys 换成临时目录里的文件，Mac 上没有它们。"""
        return self.real_path(f"{self.root}{path}" if path.startswith(("/proc/", "/sys/")) else path)

    def let_pass(self, seconds: float) -> None:
        """取样的那一下：整机 1000 格里闲了 250 格，任务用了 0.15 秒的一个核。"""
        self.now += seconds
        write(self.root / "proc/stat", "cpu  500 0 450 900 150 0 0 0 0 0\n")
        for path in remote.CGROUPS.glob("*/cpu.stat"):
            write(path, "usage_usec 1150000\nuser_usec 1\n")

    def test_vault_states(self):
        """加密盘的五种状态"""
        work = remote.WORK
        for label, mounts, mapping, has_image, want in (
                ("挂着", f"/dev/sdd / ext4 rw 0 0\n/dev/mapper/vault {work} ext4 rw 0 0\n", "vault", True, "unlocked"),
                ("/work 上是别的东西", f"/dev/sdd {work} ext4 rw 0 0\n", "vault", True, "foreign"),
                ("映射开着没挂载", "/dev/sdd / ext4 rw 0 0\n", "vault", True, "opened"),
                ("锁着", f"/dev/mapper/vault {work}-old ext4 rw 0 0\n", "swap", True, "locked"), ("容器不见了", "", "swap", False, "missing")):
            write(self.root / "proc/self/mounts", mounts)
            write(self.root / "sys/block/dm-3/dm/name", f"{mapping}\n")
            self.swap(remote, VAULT_IMAGE=str(self.root / ("proc/stat" if has_image else "no-such-file")))
            self.same(label, real_vault_state(), want)

    def test_shape(self):
        """加密盘没挂好时：vault 是 unknown，error 有值，机器的读数照给"""
        machine = {"cores": 16, "cpu_percent": 75.0, "memory": {"used_bytes": 71680, "total_bytes": 102400, "swap_used_bytes": 5120},
                   "gpu": {"name": "NVIDIA GeForce RTX 3060 Laptop GPU", "used_bytes": 5242880, "total_bytes": 6442450944, "busy_percent": 7}}
        self.unit(f"worker-job-{JOB}.service").mkdir()               # 读不到 /work 时，任务的记录也读不到
        for state, vault, error in (("opened", "unknown", "加密盘状态不对：opened"), ("missing", "unknown", "加密盘状态不对：missing"), ("locked", "locked", None)):
            self.vault = state
            write(self.root / "proc/stat", "cpu  100 0 100 700 100 0 0 0 0 0\n")
            self.same(state, remote.collect_status({}), {**machine, "vault": vault, "error": error, "disk": None, "tasks": []})

    def test_tasks(self):
        """解锁时：剩余空间和每个在跑的任务"""
        self.add_job(JOB, is_running=True, mem_bytes=2 * G, gpu=True, session_id="s-1", started_monotonic=988.2)
        self.add_job("20250101-000000-0001")
        cgroup = self.unit(f"worker-job-{JOB}.service")
        write(cgroup / "memory.current", "1000\n")
        write(cgroup / "memory.stat", "anon 600\ninactive_file 300\n")
        write(cgroup / "cpu.stat", "usage_usec 1000000\nuser_usec 1\n")
        status = remote.collect_status({})
        self.same("整体", {name: status[name] for name in ("vault", "error", "disk")},
                  {"vault": "unlocked", "error": None, "disk": {"free_bytes": 100 * G, "total_bytes": 900 * G}})
        self.same("在跑的任务", status["tasks"], [{"id": JOB, "label": "t", "repo": "demo", "mem_limit_bytes": 2 * G, "mem_used_bytes": 700, "cpu_percent": 50.0,
                                            "gpu": True, "elapsed_sec": 12, "session_id": "s-1"}])
        self.same("看状态不算有人在用：塔台每几秒就问一次", remote.ACTIVITY.exists(), False)
        with self.row("哪一步卡住了，比 Mac 那头先退"):
            self.assertEqual(len(self.alarms), 1)
            self.assertIn(self.alarms[0], range(1, 10))

    def test_readings(self):
        """单项读数"""
        cgroup = self.unit(f"worker-job-{JOB}.service")
        self.same("任务已经没了：没有内存读数", remote.memory_in_use(JOB), None)
        write(cgroup / "memory.current", "1000\n")
        self.same("读到一半没了", remote.memory_in_use(JOB), None)
        write(cgroup / "memory.stat", "anon 600\ninactive_file 300\n")
        self.same("不算可以回收的文件缓存", remote.memory_in_use(JOB), 700)
        write(cgroup / "cpu.stat", "usage_usec 1000000\nuser_usec 1\n")
        self.same("取样时已经没了的，不影响别的", remote.sample_cpu([JOB, "20250101-000000-0001"])[1], {JOB: 50.0, "20250101-000000-0001": None})
        write(cgroup / "memory.stat", "anon 600\ninactive_file 1300\n")
        self.same("两次读数错开也不会是负的", remote.memory_in_use(JOB), 0)
        for label, text in (("驱动没起来", "Failed to initialize NVML: Unknown Error\n"), ("程序不在", ""), ("数字读不出来", "NVIDIA X, [N/A], 6144, 0\n")):
            self.same(f"显卡读不到：{label}", remote.parse_gpu(text), None)
        self.same("显卡", remote.parse_gpu("NVIDIA X, 1, 2, 3\n"), {"name": "NVIDIA X", "used_bytes": 1048576, "total_bytes": 2097152, "busy_percent": 3})


class IdleLock(RemoteCase):
    def lock_when_idle(self) -> tuple[str, str]:
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            remote.lock_when_idle()
        return self.vault, printed.getvalue()

    def used(self, minutes_ago: float) -> None:
        write(remote.ACTIVITY)
        os.utime(remote.ACTIVITY, (time.time() - minutes_ago * 60,) * 2)

    def is_just_used(self) -> bool:
        return time.time() - remote.ACTIVITY.stat().st_mtime < 30

    def test_idle(self):
        """空闲够久就锁"""
        self.used(minutes_ago=31)
        self.same("锁上", self.lock_when_idle(), ("locked", "空闲太久，已上锁\n"))
        self.same("先卸载再关设备", [call[:2] for call in self.as_root], [["umount", str(remote.WORK)], ["cryptsetup", "close"]])
        self.as_root.clear()
        self.same("已经锁着：什么都不做", (self.lock_when_idle(), self.as_root), (("locked", ""), []))
        self.vault = "opened"
        self.same("上次停在半路的（卸载了，设备没关）接着关", self.lock_when_idle(), ("locked", "空闲太久，已上锁\n"))
        self.vault = "opened"
        self.used(minutes_ago=0)
        self.same("钥匙刚送到、还没挂载：不动它", self.lock_when_idle(), ("opened", "没有上锁（busy）\n"))

    def test_in_use(self):
        """有人在用就不锁，而且从现在重新算起"""
        self.used(minutes_ago=29)
        self.same("刚用过", self.lock_when_idle(), ("unlocked", "没有上锁（busy）\n"))
        self.used(minutes_ago=300)
        others = (self.root / "processes").read_text()
        write(self.root / "processes", f"{others}sshd-session: someone@pts/1\n")
        self.same("开着终端", (self.lock_when_idle(), self.is_just_used()), (("unlocked", ""), True))
        write(self.root / "processes", others)
        self.used(minutes_ago=300)
        self.add_job(is_running=True)
        self.same("有任务在跑", (self.lock_when_idle(), self.is_just_used()), (("unlocked", ""), True))
        self.unit(f"worker-job-{JOB}.service").rmdir()
        remote.ACTIVITY.unlink()
        self.same("重启后没有记录：从现在算起", (self.lock_when_idle(), self.is_just_used()), (("unlocked", ""), True))
        for label, act in (("派活、跟随、取回", remote.list_jobs), ("解锁", remote.mount_vault)):
            self.used(minutes_ago=300)
            act({})
            self.same(f"{label}都算有人在用", self.is_just_used(), True)

    def test_reason_stays_out_of_log(self):
        """卸不掉时，自动上锁不打印占用者；人来上锁才给看"""
        self.broken_program = "umount"
        self.used(minutes_ago=300)
        self.same("定时器", self.lock_when_idle(), ("unlocked", "没有上锁（busy）\n"))
        kind, reason = self.refused(remote.lock_vault, {"idle_sec": 0})
        with self.row("人"):
            self.assertEqual(kind, "busy")
            self.assertIn("pid 42 python3 secret-command", reason)

    def test_lock(self):
        """人来上锁"""
        self.used(minutes_ago=0)
        self.add_job(is_running=True)
        self.same("有任务在跑：拒绝", self.refused(remote.lock_vault, {"idle_sec": 0}), ("busy", f"有任务在跑，没有上锁：{JOB}"))
        self.unit(f"worker-job-{JOB}.service").rmdir()
        self.same("刚用过也照锁", (remote.lock_vault({"idle_sec": 0}), self.vault), ({"already": False}, "locked"))
        self.same("本来就锁着", remote.lock_vault({"idle_sec": 0}), {"already": True})
        remote.ACTIVITY.unlink()
        self.vault = "opened"
        self.same("上次没关成的接着关", (remote.lock_vault({"idle_sec": 0}), self.vault), ({"already": False}, "locked"))
        self.vault = "foreign"
        self.same("状态不对就不动", self.refused(remote.lock_vault, {"idle_sec": 0}), ("failed", "加密盘状态不对，拒绝操作：foreign"))
        self.vault = "unlocked"
        self.swap(remote, run_as_root=lambda *_: None)
        self.same("每一步都说成功，盘却还开着：不能说锁上了", self.refused(remote.lock_vault, {"idle_sec": 0}), ("failed", "上锁后校验失败：unlocked"))

    def test_mount(self):
        """解锁：先关掉没加密的 swap，再把明文挂出来"""
        self.vault = "opened"
        self.same("挂上", remote.mount_vault({}), {"state": "unlocked"})
        self.same("顺序", [call[0] for call in self.as_root], ["swapoff", "mount"])
        self.vault = "locked"
        self.same("还锁着就只报状态", (remote.mount_vault({}), len(self.as_root)), ({"state": "locked"}, 2))


class Protocol(RemoteCase):
    def ask(self, **request) -> tuple[str, str]:
        """（标准输出, 标准错误）"""
        self.addCleanup(os.umask, os.umask(0o022))
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(request).encode()))
        with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            remote.main()
        return out.getvalue(), err.getvalue()

    def test_replies(self):
        """办成了回 ok，办不成回原因和种类；流式动作的回答走标准错误"""
        self.same("办成了", self.ask(action="list"), ('{"ok": {"jobs": []}}\n', ""))
        self.same("办不成", self.ask(action="cancel", id=JOB), ('{"error": "这个任务没在跑", "kind": "failed"}\n', ""))
        self.vault = "locked"
        self.same("上着锁", self.ask(action="list"), ('{"error": "加密盘没解锁", "kind": "locked"}\n', ""))
        self.same("流式动作", self.ask(action="follow", id=JOB, offsets=[0, 0], once=True), ("", '{"error": "加密盘没解锁", "kind": "locked"}\n'))


# ───────────────────────── 汇总 ─────────────────────────

class Tally(unittest.TestResult):
    """表里一行算一个用例；没有表的方法自己算一个。"""

    def __init__(self):
        super().__init__()
        self.passed = self.failed = 0
        self.with_rows = set()

    def addSubTest(self, test, subtest, err):
        self.with_rows.add(test.id())
        if err is None:
            self.passed += 1
        else:
            self.report(f"{label_of(test)} · {subtest.params['case']}", err)

    def addSuccess(self, test):
        self.passed += test.id() not in self.with_rows

    def addFailure(self, test, err):
        self.report(label_of(test), err)

    addError = addFailure

    def report(self, label: str, err) -> None:
        self.failed += 1
        kind, error, trace = err
        reason = "".join(traceback.format_exception_only(kind, error)).strip().splitlines()
        lines = [f"FAIL: {label}", *(f"      {line}" for line in reason[:12] if line)]
        if not issubclass(kind, AssertionError):
            frame = traceback.extract_tb(trace)[-1]
            lines.append(f"      在 {frame.filename}:{frame.lineno}")
        print("\n".join(lines), file=sys.__stdout__)         # 新版 Python 当场就报，那时用例可能正把 sys.stdout 接走


def label_of(test) -> str:
    return test.shortDescription() or test.id()


def main() -> int:
    isolate_git()
    keyword = sys.argv[1] if len(sys.argv) > 1 else ""
    tests = [test for group in unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__]) for test in group if keyword in test.id()]
    tally = Tally()
    unittest.TestSuite(tests).run(tally)
    print(f"worker_run_parts: {tally.passed} 通过, {tally.failed} 失败")
    return 1 if tally.failed or not tally.passed else 0


if __name__ == "__main__":
    sys.exit(main())
