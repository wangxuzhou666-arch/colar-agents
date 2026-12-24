#!/usr/bin/env python3
"""worker_run.py 在沙箱里执行的那一段：以 job 用户跑，看到的路径和 Mac 上一样。随任务请求送来，只读地挂在 /work/inside.py。

  inside.py           检出代码 → 放仓外文件 → 装依赖 → --setup → 记下「主命令开始了」→ 原地变成主命令
  inside.py changes   主命令结束以后（怎么结束的都跑）：算出它在检出里新建或改过什么，写进 /work/changes；删掉装出来的依赖

「主命令开始了」= /work/began 里有内容。在那之前的任何失败（检出、依赖、--setup、超内存、找不到命令）都算任务没有开始，
  Mac 侧只看这个标记，不从退出码猜。标记的修改时间也是「任务改过什么」的分界：文件的 ctime 比它晚就算改过。
前半段的输出进 /work/prepare.log（Mac 上走标准错误），主命令的输出不掺任何东西。
装依赖时不带 --env 的值：NODE_ENV=production 这类会改变装出来的内容，而 Mac 上那份不是这么装的。

node_modules 的缓存（$HOME/.cache/worker-run/node_modules/<键>）：键 = 影响安装结果的所有输入。会装到目录外面、
  或者安装时会跑仓里脚本的项目不缓存，每次直接装。Python 环境不缓存：uv 自己的缓存已经够快。
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

WORK = Path("/work")
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/usr/lib/wsl/lib"
NODE_CACHE_DAYS = 14
TAIL_LINES = 40
CHANGES_LISTED = 2000
# 安装时会跑的仓内脚本。装出来的东西可能取决于仓里任何文件，没法算键
INSTALL_SCRIPTS = frozenset(("preinstall", "install", "postinstall", "prepublish", "preprepare", "prepare", "postprepare"))
GENERATED_FOLDERS = frozenset((".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                               ".cache", ".turbo", ".parcel-cache", ".vite", ".tox", ".nox", ".gradle", ".hypothesis"))
GENERATED_FILE = re.compile(r".*\.(pyc|tsbuildinfo)|\.eslintcache|\.DS_Store")


class StepFailed(Exception):
    """准备工作失败，原因已经写成给人看的话。"""


def say(message: str) -> None:
    print(f"worker-run: {message}", flush=True)


def run_step(argv: list[str], *, cwd: str, env: dict[str, str]) -> None:
    with tempfile.TemporaryFile() as log:
        done = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, check=False)
        if done.returncode == 0:
            return
        log.seek(0)
        tail = log.read().decode(errors="replace").strip().splitlines()[-TAIL_LINES:]
    raise StepFailed("\n".join([f"{shlex.join(argv[:6])} 失败（退出码 {done.returncode}），日志末尾：", *tail]))


# ───────────────────────── 环境变量 ─────────────────────────

def base_environment(plan: dict) -> dict[str, str]:
    home = plan["home"]
    cache = f"{home}/.cache"
    return {
        "HOME": home, "USER": Path(home).name, "LOGNAME": Path(home).name, "SHELL": "/bin/bash", "TMPDIR": "/tmp",
        "LANG": plan["lang"], "TZ": plan["tz"],
        "PATH": ":".join([*plan["bin_dirs"], f"{home}/.local/bin", SYSTEM_PATH]),
        "XDG_CACHE_HOME": cache, "npm_config_cache": f"{cache}/npm",
        "NPM_CONFIG_PREFIX": f"{home}/.local", "UV_PYTHON_INSTALL_DIR": f"{cache}/uv-python",
        "UV_LINK_MODE": "copy",                     # 缓存和检出是两个挂载，硬链接本来就建不成，省掉那句警告
        "UV_HTTP_TIMEOUT": "600",                   # 默认 30 秒：网慢时几百 MB 的包（torch 那类）下到一半就断
        "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
        "PLAYWRIGHT_SKIP_BROWSER_GC": "1",          # 它会删掉「装它的目录已经不在」的浏览器，而每个任务的目录都会不在
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONUNBUFFERED": "1",                    # 输出是文件不是终端，不关缓冲的话日志要等攒满几 K 才出来
        "WORKER_RUN_JOB": plan["id"],
    }


# ───────────────────────── 代码 ─────────────────────────

def make_checkout(plan: dict, env: dict[str, str]) -> None:
    """工作区 = Mac 工作区的样子；HEAD、分支、索引 = 基准提交。于是没提交的改动在这里也显示成没提交。"""
    checkout = Path(plan["checkout"])
    checkout.mkdir(parents=True, exist_ok=True)

    def git(*argv: str, **extra_env: str) -> None:
        run_step(["git", *argv], cwd=str(checkout), env={**env, **extra_env})

    for name, value in (("user.name", "worker-run"), ("user.email", "worker-run@localhost"), ("init.defaultBranch", "main"),
                        ("advice.detachedHead", "false")):
        git("config", "--global", name, value)
    git("init", "-q")
    bare = WORK / "repos" / f"{plan['repo']}.git"
    (checkout / ".git/objects/info/alternates").write_text(f"{bare}/objects\n", encoding="utf-8")
    if (bare / "shallow").exists():                 # Mac 上是浅克隆：历史在哪断的要一起告诉检出，不然 git log 会报对象损坏
        shutil.copyfile(bare / "shallow", checkout / ".git/shallow")
    git("update-ref", "--no-deref", "HEAD", plan["sha"])
    git("reset", "-q", "--hard")                    # 不用 checkout：盘写满时它只打印一行错、照样退 0，任务就会在残缺的代码上跑
    for ref, sha in plan["refs"].items():
        git("update-ref", ref, sha)
    if plan["origin_head"]:
        git("symbolic-ref", "refs/remotes/origin/HEAD", plan["origin_head"])
    if plan["branch"]:
        git("symbolic-ref", "HEAD", plan["branch"])
    else:
        git("update-ref", "--no-deref", "HEAD", plan["base_sha"])
    git("reset", "-q")
    if plan["files_sha"]:
        with tempfile.TemporaryDirectory() as scratch:
            git("read-tree", plan["files_sha"], GIT_INDEX_FILE=f"{scratch}/index")
            git("checkout-index", "-a", "-f", "--prefix=/", GIT_INDEX_FILE=f"{scratch}/index")
    for folder in (*plan["folders"], plan["cwd"]):
        Path(folder).mkdir(parents=True, exist_ok=True)
    # pnpm 的仓库默认放这里。用环境变量挪的话 npm 每次都会警告不认识它。目标要先建好：链接悬空时 pnpm 建不了目录
    share, pnpm_store = Path(plan["home"]) / ".local/share", Path(env["XDG_CACHE_HOME"]) / "pnpm"
    for folder in (share, pnpm_store):
        folder.mkdir(parents=True, exist_ok=True)
    (share / "pnpm").symlink_to(pnpm_store)


# ───────────────────────── 依赖 ─────────────────────────

def add_browser(cli: list[str], cwd: str, env: dict[str, str]) -> None:
    if not Path(cli[-1]).exists():
        return
    if not (Path(env["XDG_CACHE_HOME"]) / "ms-playwright").exists():
        say("这个仓第一次在工作机上用 Playwright，要下载 Chromium，得一两分钟")
    run_step([*cli, "install", "chromium"], cwd=cwd, env=env)


def install_python(version: str, plan: dict, env: dict[str, str]) -> str:
    """返回实际装的版本。小版本也要一样：标准库的行为（解析 HTML、URL）会变。uv 没有现成的，才退到同一个次版本。
    不用系统自带的那份：版本号相同，但发行版打过补丁。"""
    try:
        run_step(["uv", "python", "install", "-q", version], cwd=plan["checkout"], env=env)
    except StepFailed:
        version = version.rpartition(".")[0]
        run_step(["uv", "python", "install", "-q", version], cwd=plan["checkout"], env=env)
    return version


def link_python3(version: str, plan: dict, env: dict[str, str]) -> str:
    """让直接敲的 python3 也和 Mac 上是同一个版本。"""
    version = install_python(version, plan, env)
    found = subprocess.run(["uv", "python", "find", "--managed-python", version], env=env, capture_output=True, text=True, check=True)
    link = Path(plan["home"]) / ".local/bin/python3"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(found.stdout.strip())
    return ""


def build_python(spec: dict, plan: dict, env: dict[str, str]) -> str:
    prefix = Path(spec["path"])
    prefix.parent.mkdir(parents=True, exist_ok=True)
    version = install_python(spec["python"], plan, env)
    run_step(["uv", "venv", "-q", "--no-project", "--managed-python", "--python", version, str(prefix)], cwd=plan["checkout"], env=env)
    if spec["install"]:
        with tempfile.TemporaryDirectory() as scratch:
            install, override = Path(scratch) / "install.txt", Path(scratch) / "override.txt"
            install.write_text("\n".join(spec["install"]) + "\n", encoding="utf-8")
            override.write_text("\n".join(spec["override"]) + "\n", encoding="utf-8")
            run_step(["uv", "pip", "install", "-q", "--no-sources", "--python", str(prefix / "bin/python"), "-r", str(install),
                      "--override", str(override)], cwd=plan["checkout"], env=env)
    for link in spec["links"]:
        if not os.path.lexists(link):
            Path(link).parent.mkdir(parents=True, exist_ok=True)
            Path(link).symlink_to(prefix)
    add_browser([str(prefix / "bin/playwright")], plan["checkout"], env)
    return f"{prefix}（Python {version}，{len(spec['install'])} 个包）"


def node_cache_key(folder: Path, spec: dict, env: dict[str, str]) -> str:
    """空串 = 不能缓存。"""
    manifest = json.loads((folder / "package.json").read_text(encoding="utf-8"))
    lock = folder / {"npm": "package-lock.json", "pnpm": "pnpm-lock.yaml"}[spec["tool"]]
    settings = folder / "pnpm-workspace.yaml"
    has_members = "workspaces" in manifest or (settings.exists() and "packages:" in settings.read_text(encoding="utf-8"))
    reaches_outside = re.search(r"""\b(file|link|workspace):|"link": *true""", lock.read_text(encoding="utf-8"))
    if has_members or reaches_outside or INSTALL_SCRIPTS & set(manifest.get("scripts", {})):
        return ""
    digest = hashlib.sha256(f"{spec['tool']} {spec['version']} {os.path.realpath(shutil.which('node', path=env['PATH']))}".encode())
    # @prisma/client 装的时候会读仓里的 schema 生成代码
    inputs = [folder / "package.json", lock, folder / ".npmrc", folder / ".pnpmfile.cjs", settings,
              *sorted(folder.glob("*.prisma")), *sorted(folder.glob("prisma/**/*.prisma"))]
    for path in inputs:
        content = path.read_bytes() if path.exists() else b""
        digest.update(f"\n{path.relative_to(folder)} {len(content)}\n".encode() + content)
    return digest.hexdigest()


def install_node(folder: Path, spec: dict, env: dict[str, str]) -> None:
    if spec["tool"] == "npm":
        run_step(["npm", "ci", "--no-audit", "--no-fund", "--prefer-offline"], cwd=str(folder), env=env)
        return
    if "packageManager" not in json.loads((folder / "package.json").read_text(encoding="utf-8")):
        run_step(["corepack", "install", "-g", f"pnpm@{spec['version'] or 'latest'}"], cwd=str(folder), env=env)
    run_step(["pnpm", "install", "--frozen-lockfile"], cwd=str(folder), env=env)


def build_node(spec: dict, _plan: dict, env: dict[str, str]) -> str:
    folder = Path(spec["path"])
    key = node_cache_key(folder, spec, env)
    began = time.monotonic()
    if key:
        origin = install_through_cache(folder, spec, env, key)
    else:
        install_node(folder, spec, env)
        origin = "直接装"
    for package in ("@playwright/test", "playwright", "playwright-core"):
        cli = folder / "node_modules" / package / "cli.js"
        if cli.exists():
            add_browser(["node", str(cli)], str(folder), env)
            break
    return f"{folder}/node_modules（{origin} {time.monotonic() - began:.0f} 秒）"


def install_through_cache(folder: Path, spec: dict, env: dict[str, str], key: str) -> str:
    """同一个键同时只有一个任务在装，别的等它装完直接复制。先复制到临时名再改名，中途被杀不会留下半份。"""
    store = Path(env["XDG_CACHE_HOME"]) / "worker-run" / "node_modules"
    store.mkdir(parents=True, exist_ok=True)
    saved, modules = store / key, folder / "node_modules"
    with (store / f"{key}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        is_hit = saved.exists()
        if is_hit:
            os.utime(saved)
            fcntl.flock(lock, fcntl.LOCK_SH)
            run_step(["cp", "-a", str(saved), str(modules)], cwd=str(folder), env=env)
        else:
            install_node(folder, spec, env)
            partial = store / f"{key}.partial"
            run_step(["rm", "-rf", str(partial)], cwd=str(folder), env=env)
            run_step(["cp", "-a", str(modules), str(partial)], cwd=str(folder), env=env)
            partial.rename(saved)
    expire_node_cache(store)
    return "缓存" if is_hit else "新装"


def expire_node_cache(store: Path) -> None:
    for lock_path in store.glob("*.lock"):
        saved = lock_path.with_suffix("")
        if saved.exists() and time.time() - saved.stat().st_mtime < NODE_CACHE_DAYS * 86400:
            continue
        with lock_path.open("w") as lock, contextlib.suppress(BlockingIOError):      # 有人正在用就留到下次
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for leftover in (saved, lock_path.with_suffix(".partial")):
                shutil.rmtree(leftover, ignore_errors=True)


def install_dependencies(plan: dict, env: dict[str, str]) -> None:
    steps = [*((link_python3, version) for version in [plan["python3"]] if version),
             *((build_python, spec) for spec in plan["pythons"]), *((build_node, spec) for spec in plan["nodes"])]
    if not steps:
        return
    began = time.monotonic()
    pool = ThreadPoolExecutor(len(steps))
    futures = [pool.submit(build, spec, plan, env) for build, spec in steps]
    built = [future.result() for future in as_completed(futures)]       # 有一步失败就立刻抛出去，剩下的随进程一起结束
    if any(built):
        say(f"装好依赖 {time.monotonic() - began:.0f} 秒：{'；'.join(sorted(filter(None, built)))}")


def dependency_folders(plan: dict) -> list[str]:
    return [*(spec["path"] for spec in plan["pythons"]), *(f"{spec['path']}/node_modules" for spec in plan["nodes"])]


# ───────────────────────── 主命令 ─────────────────────────

def prepare(plan: dict, env: dict[str, str]) -> str:
    """返回主命令的可执行文件路径。"""
    make_checkout(plan, env)
    os.chdir(plan["cwd"])
    install_dependencies(plan, env)
    full_env = {**env, **plan["env"], "PWD": plan["cwd"]}
    if plan["setup"]:
        done = subprocess.run(["bash", "-c", plan["setup"]], env=full_env, stdin=subprocess.DEVNULL, check=False)
        if done.returncode != 0:
            raise StepFailed(f"--setup 失败（退出码 {done.returncode}）")
    program = shutil.which(plan["command"][0], path=full_env["PATH"])
    if program is None:
        raise StepFailed(f"工作机上没有这个命令：{plan['command'][0]}")
    return program


def become(program: str, command: list[str], env: dict[str, str]) -> None:
    """正常不返回。没有 #! 行的脚本按 shell 的老规矩交给 sh。"""
    for ignored in (signal.SIGPIPE, signal.SIGXFSZ):         # Python 启动时把它们设成了忽略，会被主命令继承
        signal.signal(ignored, signal.SIG_DFL)
    try:
        os.execve(program, command, env)
    except OSError as err:
        if err.errno != errno.ENOEXEC:
            raise
    os.execve("/bin/sh", ["sh", program, *command[1:]], env)


def run_job(plan: dict) -> None:
    env = base_environment(plan)
    output = os.dup(1)
    with (WORK / "prepare.log").open("ab") as log:
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
    began = WORK / "began"
    try:
        program = prepare(plan, env)
        began.write_text("x")
        time.sleep(0.01)                                    # 文件时间按时钟滴答取整；跨过一格，主命令写的才一定比标记晚
        errors = os.dup(1)
        os.dup2(output, 1)
        os.dup2(output, 2)
        try:
            become(program, plan["command"], {**env, **plan["env"], "PWD": plan["cwd"]})
        finally:                                            # 走到这里 = 没变成主命令（比如 #! 指的解释器这边没有）
            began.write_text("")
            os.dup2(errors, 1)
            os.dup2(errors, 2)
    except StepFailed as err:
        say(f"{err}")
    except OSError as err:
        say(f"主命令起不来：{err}")
    except Exception:  # noqa: BLE001 — 顶层：任何没料到的错都要落进日志，然后按「没有开始」结束
        traceback.print_exc()
    sys.stdout.flush()
    os._exit(1)                                             # 还在装别的依赖的线程不等了，进程树由 systemd 收走


# ───────────────────────── 收尾 ─────────────────────────

def changed_files(checkout: Path, began_ns: int) -> list[tuple[str, int]]:
    changed = []
    for folder, folders, names in os.walk(checkout):
        is_next_build = os.path.basename(folder) == ".next"
        folders[:] = [name for name in folders if name not in GENERATED_FOLDERS and not (is_next_build and name == "cache")]
        for name in names:
            path = os.path.join(folder, name)
            facts = os.lstat(path)
            if facts.st_ctime_ns > began_ns and not GENERATED_FILE.fullmatch(name):
                changed.append((os.path.relpath(path, checkout), facts.st_size))
    return sorted(changed)


def record_changes(plan: dict) -> None:
    began = WORK / "began"
    changed = changed_files(Path(plan["checkout"]), began.stat().st_mtime_ns) if began.stat().st_size else []
    (WORK / "changes").write_text(json.dumps({"count": len(changed), "bytes": sum(size for _, size in changed),
                                              "names": [name for name, _ in changed[:CHANGES_LISTED]]}) + "\n", encoding="utf-8")
    if not plan["keep"]:
        subprocess.run(["rm", "-rf", "--", *dependency_folders(plan)], check=False)


def main() -> None:
    plan = json.loads((WORK / "plan.json").read_text(encoding="utf-8"))
    if sys.argv[1:] == ["changes"]:
        record_changes(plan)
    else:
        run_job(plan)


if __name__ == "__main__":
    main()
