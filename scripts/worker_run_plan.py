#!/usr/bin/env python3
"""worker_run.py 的一部分：看懂一条命令在工作机上跑需要什么。只读本机，不联网，不改任何东西。

三个问题：
  要装什么   命令点名的虚拟环境、仓里的 .venv / venv、有锁文件而且本机真装了的 node_modules。以「Mac 上装了什么」为准，不猜锁文件。
  要送什么   命令点名的仓外脚本自动送；数据、目录、像密钥的一律不送，只报告。
  要取什么   命令里写明的输出位置，还有点了名但 Mac 上还不存在的仓外路径。
看不准的写进 Survey.problems：--strict 时有一条就不派，平时只提醒。

命令怎么拆：argv 逐个看；sh / bash / zsh -c 后面那段按 shell 拆，认得重定向、tee、NAME=value 之后的 $NAME；
  点名的脚本再往里看一层，只看绝对路径和虚拟环境。拆不出来的（命令替换、运行时才拼的路径）看不见，这是已知的盲区。
"""
from __future__ import annotations

import glob
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path, PurePath
from typing import Iterable, NamedTuple, Optional
from urllib.parse import quote, unquote, urlparse

TEMP = Path("/private/tmp")
SOURCE_MAX_BYTES = 1024 ** 2
SOURCE_SUFFIXES = frozenset((
    ".py .pyi .pyx .js .jsx .mjs .cjs .ts .tsx .mts .cts .vue .svelte .astro .css .scss .sass .less .sh .bash .zsh .fish "
    ".c .h .cc .cpp .cxx .hh .hpp .m .mm .swift .go .rs .java .kt .kts .scala .rb .php .pl .lua .r .jl .cs .fs .ex .exs .erl "
    ".hs .ml .clj .zig .nim .dart .proto .graphql .gql .prisma .glsl .wgsl .vert .frag .metal .cu .cmake .gradle .mk .toml").split())
SOURCE_NAMES = frozenset((
    "makefile gnumakefile dockerfile containerfile justfile rakefile gemfile procfile cmakelists.txt package.json "
    "package-lock.json pnpm-lock.yaml pnpm-workspace.yaml tsconfig.json requirements.txt requirements-dev.txt uv.lock "
    "setup.cfg pytest.ini tox.ini").split())
# tokenizer / tokenize 是代码里的常用词，不算
SECRET_NAME = re.compile(
    r"\.env.*|id_.*|.*credential.*|.*secret.*|.*token(?!i[sz]).*|cookies([-.].*)?|login data.*"
    r"|.*\.(pem|key|p12|pfx|ppk|jks|keystore|kdbx|keychain|keychain-db|binarycookies)|\.(npmrc|netrc|pypirc|pgpass|git-credentials)",
    re.IGNORECASE)
SECRET_FOLDER = re.compile(r"\.(ssh|aws|gnupg|kube|azure|docker|password-store)|secrets?|credentials?|keychains", re.IGNORECASE)
MAC_ONLY_PACKAGE = re.compile(r"pyobjc([-_].*)?|mlx[-_]metal|tensorflow[-_](metal|macos)", re.IGNORECASE)
PYTHON_MANIFEST = re.compile(r"pyproject\.toml|setup\.(py|cfg)|requirements.*\.(txt|in)|Pipfile|(uv|poetry)\.lock")

SHELLS = frozenset(("sh", "bash", "zsh", "dash"))
SHELL_SUFFIXES = frozenset((".sh", ".bash", ".zsh"))
SHELL_KEYWORDS = frozenset("if then elif else while until do { !".split())       # 后面跟着的才是命令
WRAPPERS = frozenset(("env", "exec", "command", "time", "nohup", "nice", "timeout", "gtimeout", "caffeinate"))
# 它们后面的光杆单词是任务名，不是文件：npm run build 里的 build 常常正好也是一个被忽略的目录
TASK_RUNNERS = frozenset(("npm", "npx", "pnpm", "yarn", "bun", "make", "just", "uv", "uvx", "poetry", "cargo", "go", "git"))
# 单独一个 -o 分大小写：python -O 是优化开关
OUTPUT_OPTION = re.compile(r"(?-i:-o)|--?(?:[^\W_]+[-_])*(?:out(?:put)?(?:[-_]?(?:file|dir|path))?|junit[-_]?xml|log[-_]?file)", re.IGNORECASE)
CACHE_OPTION = re.compile(r"-*(?:\w+-)*\w*cache[-_]?(?:dir|directory|path|location)", re.IGNORECASE)
OPERATOR = re.compile(r"[();<>|&]+")
FD_COPY = re.compile(r"[<>]&(?:\d+-?|-)")            # 2>&1：后面的 1 是描述符，不是文件
ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
VARIABLE = re.compile(r"\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)\})")
EMBEDDED_PATH = re.compile(r"""(?:/Users/|/private/tmp/|/tmp/|~/)[^\s"'`()<>|;,:*?$\\]+""")
ON_BOTH_SIDES = re.compile(r"/(bin|sbin|dev|etc|usr/(bin|sbin|lib|share|include))(/.*)?|/")
SET_ON_WORKER = frozenset(("HOME", "PWD", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TZ", "XDG_CACHE_HOME"))

LIST_PACKAGES = """
import importlib.metadata as metadata, json, sys
found = {}
for dist in metadata.distributions():
    name = dist.metadata["Name"]
    if name:
        found.setdefault(name, [dist.version, json.loads(dist.read_text("direct_url.json") or "{}"), str(dist.locate_file(""))])
print(json.dumps({"python": "%d.%d.%d" % sys.version_info[:3], "packages": found}))
"""


# ───────────────────────── 文件该不该送 ─────────────────────────

def looks_secret(path: PurePath) -> bool:
    """path 只该含要判断的那几级（相对仓根 / 家目录），不然用户名和上级目录名也会算进去。"""
    return bool(SECRET_NAME.fullmatch(path.name)) or any(SECRET_FOLDER.fullmatch(part) for part in path.parts)


def is_source(path: Path) -> bool:
    is_known = path.suffix.lower() in SOURCE_SUFFIXES or path.name.lower() in SOURCE_NAMES
    return is_known and path.lstat().st_size <= SOURCE_MAX_BYTES


def is_within(path: PurePath, folder: PurePath) -> bool:
    return path == folder or folder in path.parents


def reason_to_hold(top: Path, name: str) -> Optional[str]:
    """未跟踪、没被忽略的文件为什么不送；None = 送。name 以 / 结尾的是嵌套的 git 仓。"""
    path = top / name
    if name.endswith("/") or (path.is_symlink() and not is_within(path.resolve(), top.resolve())):
        return "指向仓外的链接 / 嵌套的 git 仓"
    if looks_secret(PurePath(name)):
        return "名字像密钥"
    if not is_source(path):
        return "不是源码，或超过 1M"
    return None


# ───────────────────────── 位置 ─────────────────────────

def absolute(text: str, folder: Optional[Path]) -> Optional[Path]:
    """命令里的一个词当路径看是哪里；None = 不像路径，或者是相对路径而 folder 不知道。不解析符号链接：工作机上要的是字面上的同一个路径。"""
    text = os.path.expanduser(text)
    if not text or not text.isprintable() or "://" in text or len(text) > 1000 or (folder is None and not text.startswith("/")):
        return None
    path = Path(os.path.normpath((folder or Path("/")) / text))
    return Path(f"/private{path}") if is_within(path, Path("/tmp")) else path


class Places(NamedTuple):
    home: Path
    top: Path                      # Mac 上的仓根
    cwd: Path                      # 命令从哪个目录发起
    checkout: Path                 # 检出在工作机上的路径；仓在家目录或 /private/tmp 下时就是 top
    worktrees: tuple[Path, ...]    # 同一个仓的所有工作树

    def on_worker(self, path: Path) -> Optional[str]:
        """Mac 上的路径在工作机上是哪里；None = 工作机上没有那块地方。"""
        if is_within(path, self.top):
            return str(self.checkout / path.relative_to(self.top))
        return str(path) if self.home in path.parents or TEMP in path.parents else None

    def cwd_on_worker(self) -> Optional[str]:
        return str(self.cwd) if self.cwd in (self.home, TEMP, Path("/")) else self.on_worker(self.cwd)

    def below_root(self, path: Path) -> PurePath:
        """去掉仓根 / 家目录 / 临时目录这一截，给 looks_secret 用。"""
        for root in (self.top, self.home, TEMP):
            if root in path.parents:
                return path.relative_to(root)
        return path

    def in_checkout(self, source: Path) -> Optional[str]:
        """本仓（或本仓另一棵工作树）里的路径，对应到当前检出里的同一处。"""
        for root in sorted({self.top, *self.worktrees}, key=lambda tree: len(tree.parts), reverse=True):
            if is_within(source, root):
                return str(self.checkout / source.relative_to(root))
        return None


# ───────────────────────── 拆命令 ─────────────────────────

class Word(NamedTuple):
    text: str
    role: str = "arg"              # arg / output / append（>> 和 tee -a）
    program: str = ""              # 它是哪个程序的参数；空 = 它自己就是程序
    folder: Optional[Path] = Path("/")       # 相对路径从哪算起（跟着前面的 cd 走）；None = 前面 cd 去了哪看不出来


def lex(line: str) -> list[str]:
    # shlex 把词中间的 # 也当注释（a#b、${V#x}），shell 只认词开头的：先换掉，拆完再换回来
    lexer = shlex.shlex(re.sub(r"(?<=[^\s;|&()<>])#", "\0", line), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return [token.replace("\0", "#") for token in lexer]
    except ValueError:             # 引号跨行或在 heredoc 里
        return re.findall(r"""[^\s"'`();|&<>]+""", line)


def is_shell_text(argv: list[str], position: int) -> bool:
    """argv[position] 是不是 sh -c 后面那段：往前只隔着选项就碰到一个 shell。"""
    if position < 2 or not re.fullmatch(r"-\w*c", argv[position - 1]):
        return False
    before = position - 2
    while before > 0 and (argv[before].startswith(("-", "+")) or re.fullmatch(r"[-+]\w*[oO]", argv[before - 1])):
        before -= 1
    return PurePath(argv[before]).name in SHELLS


class CommandReader:
    """把 argv 或一段 shell 拆成 Word，记住 NAME=value 好展开后面的 $NAME，也记住 cd 到了哪。"""

    def __init__(self, folder: Path, variables: dict[str, str]):
        self.folder: Optional[Path] = folder
        self.variables = dict(variables)
        self.outside: list[tuple[Optional[Path], dict[str, str]]] = []        # 每进一层括号，记下外面的 folder 和 variables
        self.unknown: set[str] = set()
        self.words: list[Word] = []

    def read_argv(self, argv: list[str]) -> None:
        texts = [position for position in range(len(argv)) if is_shell_text(argv, position)]
        self.read_command([(argument, "") for position, argument in enumerate(argv) if position not in texts])
        for position in texts:
            self.read_shell(argv[position])

    def read_shell(self, text: str) -> None:
        for line in FD_COPY.sub(" ", text.replace("\\\n", " ")).splitlines():
            segment, role = [], ""
            for token in lex(line):
                if not OPERATOR.fullmatch(token):
                    segment.append((self.expand(token), role))
                    role = ""
                elif "(" not in token and (">" in token or "<" in token):
                    role = "append" if ">>" in token else "output" if ">" in token else "arg"
                else:
                    self.read_command(segment)
                    self.cross_brackets(token)
                    segment = []
            self.read_command(segment)

    def cross_brackets(self, operator: str) -> None:
        """括号里是子 shell：里面的 cd 和赋值，出了括号就不算。"""
        for mark in operator:
            if mark == "(":
                self.outside.append((self.folder, dict(self.variables)))
            elif mark == ")" and self.outside:                # case 的 a) 没有左括号
                self.folder, self.variables = self.outside.pop()

    def expand(self, text: str) -> str:
        def value_of(match: re.Match) -> str:
            name = match[1] or match[2]
            if name not in self.variables:
                self.unknown.add(name)
            return self.variables.get(name, match[0])
        return VARIABLE.sub(value_of, text)

    def read_command(self, segment: list[tuple[str, str]]) -> None:
        """一条简单命令。segment 的每项是（词, 重定向给它定的角色）。"""
        segment = list(itertools.dropwhile(lambda word: word[0] in SHELL_KEYWORDS and not word[1], segment))
        program, rest, next_role, assigned = "", [], "", []
        is_appending = any(text in ("-a", "--append") for text, _ in segment)
        for position, (text, redirected) in enumerate(segment):
            assignment = ASSIGNMENT.fullmatch(text) if program in ("", "export") and not redirected else None
            option, equals, value = text.partition("=")
            if redirected:
                self.add(text, redirected, program or "?")
            elif assignment:
                assigned.append((assignment[1], assignment[2]))
            elif not program or (program in WRAPPERS and not re.match(r"[-\d]|\w+=", text)):
                self.add(text, "arg", "")
                program, rest = PurePath(text).name, segment[position + 1:]
            elif text.startswith("-") and len(text) > 1:
                is_output = OUTPUT_OPTION.fullmatch(option) and program not in SHELLS | {"set"}      # set -o pipefail 是开关
                role = "output" if is_output else "cache" if CACHE_OPTION.fullmatch(option) else "arg"
                if equals:
                    self.add(value, role, program)
                next_role = role if role != "arg" and not equals else ""
            elif next_role == "output" and ASSIGNMENT.fullmatch(text):       # pytest -o cache_dir=…：这个 -o 是改配置，不是输出
                self.add(value, "cache" if CACHE_OPTION.fullmatch(option) else "arg", program)
                next_role = ""
            else:
                default = ("append" if is_appending else "output") if program == "tee" else "arg"
                self.add(text, next_role or default, program)
                next_role = ""
        if program == "cd":
            self.change_folder([text for text, redirected in rest if not redirected])
        if program not in ("", "export"):
            for _, value in assigned:           # PYTHONPATH=… pytest：是给程序读的
                self.add(value, "arg", program)
        else:                                   # OUT=…; 只是记下来，不算用到
            self.variables.update(assigned)

    def change_folder(self, words: list[str]) -> None:
        target = next((word for word in words if not re.fullmatch(r"-[-\w]+", word)), "~")
        self.folder = None if "$" in target or target == "-" else absolute(target, self.folder)
        self.variables["PWD"] = "$PWD" if self.folder is None else str(self.folder)

    def add(self, text: str, role: str, program: str) -> None:
        path = absolute(text, self.folder)
        is_code = re.search(r"""[\s"'()]""", text) and not (path and os.path.exists(path))       # 名字里带空格的路径不算
        if is_code and role == "arg":           # 一整段代码（python -c '…'）：把里面的绝对路径挑出来
            self.words += [Word(found.rstrip("."), "arg", program or "?", self.folder) for found in EMBEDDED_PATH.findall(text)]
        elif role != "cache":                                         # 缓存目录程序自己会建，丢了也不影响结果
            self.words.append(Word(text, role, program, self.folder))


# ───────────────────────── 虚拟环境 ─────────────────────────

def environment_prefix(program: Path) -> Optional[Path]:
    prefix = program.parent.parent
    return prefix if program.parent.name == "bin" and (prefix / "pyvenv.cfg").is_file() else None


def list_packages(prefix: Path) -> Optional[dict]:
    """问环境自己的解释器装了什么。None = 问不出来（底层的 Python 被删了、版本太老）。"""
    interpreter = prefix / "bin" / "python"
    if not os.access(interpreter, os.X_OK):
        return None
    done = subprocess.run([str(interpreter), "-I", "-c", LIST_PACKAGES], capture_output=True, text=True, check=False)
    return json.loads(done.stdout) if done.returncode == 0 else None


def python3_version() -> str:
    """在 Mac 上直接敲 python3 用的是哪个版本；没有就是空串。"""
    program = shutil.which("python3")
    if program is None:
        return ""
    show_version = "import sys; print('%d.%d.%d' % sys.version_info[:3])"
    return subprocess.run([program, "-I", "-c", show_version], capture_output=True, text=True, check=False).stdout.strip()


def local_source(url_record: dict, location: str) -> Optional[Path]:
    """从本机目录装的（可编辑安装、pip install .、老式 develop）返回那个目录。"""
    url = urlparse(url_record.get("url", ""))
    if url.scheme == "file":
        return Path(unquote(url.path))
    is_installed_copy = "site-packages" in Path(location).parts or "dist-packages" in Path(location).parts
    return None if url_record or is_installed_copy else Path(location)


def remote_requirement(name: str, version: str, url_record: dict) -> Optional[str]:
    url = url_record.get("url", "")
    if not url:
        return f"{name}=={version}"
    if not url.startswith("https://"):
        return None
    vcs = url_record.get("vcs_info")
    pinned = f"{vcs['vcs']}+{url}@{vcs['commit_id']}" if vcs else url
    subdirectory = url_record.get("subdirectory")
    return f"{name} @ {pinned}" + (f"#subdirectory={subdirectory}" if subdirectory else "")


class Requirements(NamedTuple):
    install: list[str]             # requirements.txt 的行
    override: list[str]            # uv 的 --override：消掉环境里本来就有的版本冲突；跳过的包给一个永远不成立的条件，谁依赖它都不去公网找
    skipped: list[str]


def pin_requirements(packages: dict[str, list], places: Places) -> Requirements:
    install, override, skipped = [], [], []
    for name, (version, url_record, location) in sorted(packages.items()):
        source = local_source(url_record, location)
        inside = source and source.is_dir() and places.in_checkout(source.resolve())
        pinned = remote_requirement(name, version, url_record)
        if inside:
            is_editable = url_record.get("dir_info", {}).get("editable", not url_record)
            install.append(f"-e {inside}" if is_editable else f"{name} @ file://{quote(inside)}")
        elif source is not None or pinned is None or MAC_ONLY_PACKAGE.fullmatch(name):
            skipped.append(f"{name}（{source or url_record.get('url') or 'Linux 上没有'}）")
            override.append(f"{name} ; sys_platform == 'never'")
        else:
            install.append(pinned)
            override.append(pinned)
    return Requirements(install, override, skipped)


# ───────────────────────── 查一条命令 ─────────────────────────

class Survey:
    def __init__(self, places: Places, provided: Iterable[str], sent: Iterable[Path], sent_roots: Iterable[Path]):
        """provided：会出现在检出里的文件（相对仓根）；sent：--send 真正送出去的文件；sent_roots：--send 点名的路径（可以是目录）。"""
        self.places = places
        self.provided = {places.top / name for name in provided}
        self.provided_folders = {parent for path in self.provided for parent in path.parents if is_within(parent, places.top)}
        self.sent, self.sent_roots = set(sent), list(sent_roots)
        self.environments: dict[Path, set[Path]] = {}         # 真实位置 → 指向它的链接
        self.bin_dirs: list[Path] = []
        self.node_projects = self.find_node_projects()
        self.scripts: list[Path] = []
        self.outputs: dict[Path, bool] = {}                   # 位置 → 是不是接在本机已有内容后面
        self.problems: list[str] = []

    def note(self, problem: str) -> None:
        if problem not in self.problems:
            self.problems.append(problem)

    # ── 入口 ──

    def examine(self, command: list[str], env: dict[str, str]) -> None:
        self.find_repo_environments()
        reader = CommandReader(self.places.cwd, {"HOME": str(self.places.home), "PWD": str(self.places.cwd), **env})
        reader.read_argv(command)
        for word in reader.words:
            self.look_at(word, may_open=True)
        for name in sorted((reader.unknown & set(os.environ)) - SET_ON_WORKER):
            self.note(f"命令用到 Mac 的环境变量 {name}，没有带过去（要带就加 --env {name}=…）")

    # ── 依赖 ──

    def find_repo_environments(self) -> None:
        folders = {path.parent for path in self.provided if PYTHON_MANIFEST.fullmatch(path.name)}
        for folder in sorted({self.places.top, *folders}):
            for name in (".venv", "venv"):
                if (folder / name / "pyvenv.cfg").is_file():
                    self.need_environment(folder / name)

    def need_environment(self, prefix: Path) -> None:
        real = prefix.resolve()
        if self.places.on_worker(real) is None or self.places.on_worker(prefix) is None:
            self.note(f"虚拟环境 {real} 不在家目录或 /private/tmp 下，工作机上建不了")
            return
        links = self.environments.setdefault(real, set())
        if prefix != real:
            links.add(prefix)

    def find_node_projects(self) -> dict[Path, str]:
        """目录 → npm / pnpm。只要有锁文件、而且 Mac 上真装了的。"""
        projects = {}
        for name, tool in (("package-lock.json", "npm"), ("pnpm-lock.yaml", "pnpm")):
            for lock in (path for path in self.provided if path.name == name and "node_modules" not in path.parts):
                modules = lock.parent / "node_modules"
                was_made_by_pnpm = (modules / ".modules.yaml").exists()
                if modules.is_dir() and lock.with_name("package.json") in self.provided and was_made_by_pnpm == (tool == "pnpm"):
                    projects[lock.parent] = tool
        return projects

    def is_dependency(self, path: Path) -> bool:
        folders = [*(folder / "node_modules" for folder in self.node_projects),
                   *(place for real, links in self.environments.items() for place in (real, *links))]
        return any(is_within(path, folder) for folder in folders)

    def will_be_there(self, path: Path) -> bool:
        return (path in self.provided or path in self.provided_folders or path in self.sent or self.is_dependency(path)
                or (path.is_dir() and any(is_within(path, root) for root in self.sent_roots)))

    # ── 一个词一个词看 ──

    def look_at(self, word: Word, *, may_open: bool) -> None:
        """may_open：命令里直接点名的脚本还要翻开看一层；翻开之后看到的就不再翻了。"""
        if not word.program and "/" not in word.text:
            self.look_on_path(word.text)
            return
        path = absolute(word.text, word.folder)
        if path is None:
            if may_open and word.folder is None and word.role != "arg":
                self.note(f"{word.text} 写到哪看不出来（前面 cd 去的地方展不开），结果取不回来")
            return
        prefix = environment_prefix(path)
        if prefix is not None:
            self.need_environment(prefix)
        elif is_within(path, self.places.top):
            if may_open:                        # 脚本正文里的相对路径不知道相对哪里，不看
                self.look_inside(word, path)
        elif not word.text.startswith(("/", "~/")) and not may_open:
            return
        elif re.search(r"[*?\[]", word.text):
            for match in sorted(glob.glob(str(path))):
                self.look_outside(word, Path(match), may_open)
        else:
            self.look_outside(word, path, may_open)

    def look_on_path(self, name: str) -> None:
        found = shutil.which(name)
        prefix = found and environment_prefix(Path(found))
        if prefix:
            self.need_environment(prefix)
            if self.places.on_worker(prefix) and prefix / "bin" not in self.bin_dirs:
                self.bin_dirs.append(prefix / "bin")

    def look_inside(self, word: Word, path: Path) -> None:
        """仓里的路径。"""
        is_there = self.will_be_there(path)
        is_task_name = word.program in TASK_RUNNERS and not re.search(r"[/.]", word.text)
        if word.role != "arg" and "$" in word.text:
            self.note(f"路径 {word.text} 里有展不开的变量，结果取不回来")
        elif word.role != "arg":
            self.outputs[path] = word.role == "append" and path.exists() and not is_there
        elif is_there and path.is_file():
            self.open_script(path)
        elif not is_there and not is_task_name and path.exists():
            self.note(f"命令点名的 {word.text} 没有送过去（被忽略、不是源码或名字像密钥）")

    def look_outside(self, word: Word, path: Path, may_open: bool) -> None:
        """仓外的路径。"""
        is_reachable = self.places.on_worker(path) is not None
        is_empty_folder = is_reachable and path.is_dir() and not any(path.iterdir())
        if "$" in word.text:
            self.note(f"路径 {word.text} 里有展不开的变量，结果取不回来")
        elif not is_reachable:
            if path.exists() and path not in (self.places.home, TEMP) and not ON_BOTH_SIDES.fullmatch(str(path)):
                self.note(f"{path} 只在 Mac 上有")
        elif word.role != "arg" or is_empty_folder or not path.exists():
            self.outputs[path] = word.role == "append" and path.is_file() and not self.will_be_there(path)
        elif self.will_be_there(path):
            return
        elif looks_secret(self.places.below_root(path)) or looks_secret(self.places.below_root(path.resolve())):
            self.note(f"{path} 名字像密钥，不送")
        elif path.is_file() and is_source(path.resolve()):
            if path not in self.scripts:
                self.scripts.append(path)
                if may_open:
                    self.open_script(path)
        else:
            self.note(f"仓外的{'目录' if path.is_dir() else '文件'} {path} 没有送过去（要带就加 --send）")

    def open_script(self, path: Path) -> None:
        if not is_source(path.resolve()):
            return
        text = path.read_text(encoding="utf-8", errors="replace")
        reader = CommandReader(self.places.cwd, {"HOME": str(self.places.home)})
        if path.suffix.lower() in SHELL_SUFFIXES:
            reader.read_shell(text)
        else:
            code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "//")))
            reader.add(f" {code}", "arg", "?")
        for word in reader.words:
            self.look_at(word, may_open=False)

    # ── 结论 ──

    def environment_specs(self) -> list[dict]:
        specs = []
        for real, links in self.environments.items():
            listing = list_packages(real)
            if listing is None:
                self.note(f"虚拟环境 {real} 自己的 Python 跑不起来，工作机上没有建")
                continue
            requirements = pin_requirements(listing["packages"], self.places)
            specs.append({"path": self.places.on_worker(real), "links": sorted(filter(None, map(self.places.on_worker, links))),
                          "python": listing["python"], **requirements._asdict()})
        return specs

    def node_specs(self) -> list[dict]:
        specs = []
        for folder, tool in self.node_projects.items():
            record = folder / "node_modules" / ".modules.yaml"
            version = tool == "pnpm" and re.search(r"pnpm@(\d[\w.-]*)", record.read_text(encoding="utf-8"))
            specs.append({"path": self.places.on_worker(folder), "tool": tool, "version": version[1] if version else ""})
        return specs

    def folders(self) -> list[str]:
        """工作机上要先建好的目录：输出位置的上级，Mac 上有才建，不然命令在两边的表现不一样。"""
        wanted = [path if path.is_dir() else path.parent for path in self.outputs]
        return sorted({place for path in wanted if path.is_dir() for place in [self.places.on_worker(path)] if place})
