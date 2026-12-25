#!/usr/bin/env python3
"""heavy_slot 的改派判定：这条命令能不能放到工作机上跑，能的话给多少内存、带哪些环境变量。只判定，不派。纯标准库，Python 3.9 可跑。

自动派的条件（都要满足）：
  · 整条命令里只有公认的测试 / 检查工具（CHECK_TOOLS、CHECK_MODULES）和衔接命令（GLUE）。衔接命令读的文件送不过去时
    worker_run 的 --strict 会拒绝，写的文件它会取回来。
    别的脚本看不出会不会碰本机的东西（登录过的浏览器、钥匙串、部署凭证），要由调用方说 --anywhere；
  · 不改文件（--fix、更新快照）、不接着本机上次的状态跑（pytest --lf）、不常驻（--watch）；
  · 有 pytest 的话，整条命令就是那一次 pytest：没过的和跳过的才能在本机只补跑那几条，套在 sh -c 里就拆不出来；
  · 命令点名的文件里没有 macOS 专有的东西（MAC_ONLY）；
  · 命令里没有写着密钥（这一条说了 --anywhere 也不派），环境里也没有认不出的变量（见 is_known_setting）。
认不出来的一律留在本机：该派没派只是多排一会儿队，不该派的派了会报假红。
整套 pytest（没点名文件、没用 -k 挑）单独标出来：它最占地方，heavy_slot 总是先问工作机；命令没写 -n、环境里又装了 pytest-xdist 的，
在那边开 AUTO_WORKERS 路跑。
派出去之后还有两道：worker_run 的 --strict 拒绝要读送不过去的东西的命令；pytest 在那边没过的和跳过的，由 worker_bid 在本机再跑一遍。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple, Optional

# 追加在末尾而不是插到最前：hooks/ 里的文件名不许盖住标准库
sys.path.append(str(Path(__file__).resolve().parent / "hooks"))
from heavy_task_check import PYTHON, SERIAL, xdist_workers  # noqa: E402 — 要先补 sys.path
from shell_segments import MAX_DEPTH, SHELL_C, SHELLS, command_index, runner_inner, skip_options, split_segments  # noqa: E402

CHECK_TOOLS = {"pytest", "jest", "eslint", "mypy", "pyright"}
CHECK_MODULES = {"pytest", "unittest", "mypy", "pyright"}
GLUE = {"echo", "printf", "export", "set", "true", "false", ":", "test", "[", "exit", "pwd", "date", "sleep",
        "cat", "head", "tail", "grep", "egrep", "wc", "sort", "uniq", "cut", "tr", "tee"}
LOCAL_ONLY_FLAGS = {
    "--fix", "--write", "-u", "--update", "--updateSnapshot", "--update-snapshots", "--snapshot-update",
    "--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first", "--sw", "--stepwise", "--sw-skip", "--stepwise-skip",
    "--watch", "-w", "--ui", "--pdb",
}
LOCAL_WRAPPERS = {"sudo", "sandbox-exec", "xargs", "/usr/bin/time"}     # xargs 要读标准输入；BSD 的 time -l 在 Linux 上不认
PYTHON_RUNNERS = {"uv", "poetry", "pipenv"}
NODE_VALUE_OPTIONS = {"--import", "-r", "--require", "--loader", "--experimental-loader", "-C", "--conditions", "--env-file", "--tsconfig"}
PACKAGE_RUNNERS = {"npx", "bunx"}
PACKAGE_MANAGERS = {"npm", "pnpm", "yarn"}
MAC_ONLY = re.compile(r"[Dd]arwin|osascript|launchctl|plutil|\bpmset\b|memorystatus|hdiutil|codesign|xcrun|pyobjc|AppKit|Quartz|\bmps\b"
                      r"|/Applications/|/opt/homebrew|security find-")
NAMED_FILE_MAX_BYTES = 1024 ** 2

PICKS_SOME = {"--collect-only", "--co", "--fixtures", "--markers", "--version", "--help", "-h"}      # pytest 只列不跑的
PICKS_BY_NAME = re.compile(r"-[qvsxl]*k")      # -k 可以接在不带值的短选项后面：-xvk 名字
SKIPS_SOME = {"--ignore", "--deselect"}     # 后面跟的路径是不跑的，不算点名

LIGHT_GB, SUITE_GB, MAX_GB = 4, 8, 12
AUTO_WORKERS = 8        # -n auto 在工作机上会按 16 线程起 16 个，内存装不下

# 本机环境的噪音：带过去没用，有的还会把那边带歪（PATH、TMPDIR；CPATH、SDKROOT 是系统自带的 python3 塞进来的）。TZ / LANG 由 worker_run 统一带
ENV_NOISE = re.compile(
    r"PATH|HOME|USER|LOGNAME|SHELL|SHLVL|PWD|OLDPWD|TMPDIR|LANG|LANGUAGE|LC_.*|TZ|_|__.*|FPATH|MANPATH|INFOPATH|TERM.*|COLORTERM|LS_?COLORS"
    r"|CLICOLOR|PS[0-9]|EDITOR|VISUAL|PAGER|LESS.*|GIT_(?:EDITOR|PAGER|ASKPASS)|VIRTUAL_ENV.*|COMMAND_MODE|Malloc.*|OSLog.*|OS_ACTIVITY.*|MACH_.*"
    r"|XPC_.*|SSH_.*|CPATH|LIBRARY_PATH|SDKROOT|DISPLAY|SECURITYSESSIONID|LaunchInstanceID|TMUX.*|UV|UV_RUN_RECURSION_DEPTH|NODE_CHANNEL_.*"
    r"|BASH_FUNC_.*|NoDefaultCurrentDirectoryInExePath|(?:AI_AGENT|CLAUDE|ANTHROPIC|CODEX|MCP|VSCODE|ELECTRON|APPLICATION_INSIGHTS|OTEL|HOMEBREW|NVM"
    r"|PNPM|BUN|FNM|COREPACK|CONDA|ZSH|ZDOTDIR|ITERM|WARP|GHOSTTY|KITTY|WEZTERM|HEAVY|WORKER_RUN)[A-Z0-9_]*")
TOOL_ENV = re.compile(r"PYTHON[A-Z0-9_]*|PYTEST_(?!ADDOPTS)[A-Z0-9_]*|NODE_ENV|NODE_NO_WARNINGS")     # ADDOPTS 里可能有 --lf 这类只能在本机用的
PLAIN_VALUE = re.compile(r"[0-9]{0,6}|true|false|yes|no|on|off", re.IGNORECASE)
SECRET_WORDS = r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|PASS(?![a-z])|PWD|CREDENTIAL|COOKIE|AUTH|PRIVATE"     # --passWithNoTests 不算
SECRET_NAME = re.compile(SECRET_WORDS, re.IGNORECASE)
SECRET_IN_COMMAND = re.compile(
    rf"([\w-]*(?:{SECRET_WORDS})[\w-]*)=[\"']?[^\s\"'$]"       # 名字=值。值是空的、引用另一个变量的不算
    rf"|--([\w-]*(?:{SECRET_WORDS})[\w-]*)\s+[^\s\"'$-]"       # --名字 值
    r"|(\w+)://[^/\s:@]*:[^/\s@]+@", re.IGNORECASE)            # 连接串里带着密码


class StayHere(Exception):
    """这条命令留在本机；消息是给人看的原因。"""


class Route(NamedTuple):
    repo_dir: Path                  # 送哪个仓：这个目录所在的
    command: list[str]
    mem_gb: int
    is_check: bool                  # 自动认出来的测试 / 检查：在本机重跑一遍没有副作用
    pytest_args: Optional[list[str]]    # 整条命令就是一次 pytest 调用时，pytest 自己的参数（command 的尾巴）
    is_suite: bool = False
    worker_args: tuple[str, ...] = ()   # 只在工作机上多加的 pytest 参数


class Call(NamedTuple):
    program: str        # 命令词的 basename
    args: list[str]
    cwd: Path


def python_module(args: list[str]) -> tuple[Optional[str], list[str]]:
    """python 的参数 → (-m 跑的模块, 模块自己的参数)；跑的不是模块时是 (None, [])。"""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        if args[index] == "-m" and index + 1 < len(args):
            return args[index + 1], args[index + 2:]
        index += 2 if args[index] in ("-W", "-X") else 1
    return None, []


def package_script(name: str, extra: list[str], cwd: Path) -> str:
    """npm run <name>：package.json 里那条脚本，连同会一起跑的 pre / post。"""
    manifest = next((folder / "package.json" for folder in (cwd, *cwd.parents) if (folder / "package.json").is_file()), None)
    if manifest is None:
        raise StayHere("找不到 package.json")
    try:
        scripts = json.loads(manifest.read_text(encoding="utf-8")).get("scripts", {})
    except (OSError, ValueError) as err:
        raise StayHere(f"读不了 {manifest}") from err
    if name not in scripts:
        raise StayHere(f"package.json 里没有 {name}")
    steps = [scripts.get("pre" + name), " ".join([scripts[name], shlex.join(extra)]), scripts.get("post" + name)]
    return " && ".join(step for step in steps if step)


def unwrapped(program: str, args: list[str], cwd: Path) -> Optional[str]:
    """剥掉一层运行器（uv run、npx、npm test …），给出里面真正要跑的那条 shell 命令；不是运行器返回 None。"""
    if program in PYTHON_RUNNERS:
        return shlex.join(runner_inner(program, args)) or None
    if program in PACKAGE_RUNNERS:
        return shlex.join(args[skip_options(args, {"-p", "--package"}):]) or None
    if program not in PACKAGE_MANAGERS or not args:
        return None
    action, rest = args[0], args[1:]
    if action in ("run", "run-script"):
        rest = rest[skip_options(rest, set()):]
        action, rest = (rest[0], rest[1:]) if rest else ("", [])
    elif action == "exec":
        return shlex.join(rest[1:] if rest[:1] == ["--"] else rest) or None
    elif action not in ("test", "t"):
        return None
    return package_script("test" if action == "t" else action, rest[1:] if rest[:1] == ["--"] else rest, cwd)


def expand_calls(script: str, cwd: Path, depth: int = 0) -> Iterator[Call]:
    """把一条 shell 命令展开成一次次程序调用，cd 折进后面各次调用的 cwd。"""
    segments = split_segments(script)
    if segments is None or depth > MAX_DEPTH:
        raise StayHere("引号不配对或者套得太深，看不懂")
    for words in segments:
        _, start = command_index(words)
        wrappers = LOCAL_WRAPPERS.intersection(words[:start])
        if wrappers:
            raise StayHere(f"用了 {wrappers.pop()}")
        if start == len(words):
            continue
        program, args = words[start].rsplit("/", 1)[-1], words[start + 1:]
        inner = unwrapped(program, args, cwd)
        if program == "cd":
            cwd = cwd / os.path.expanduser(args[0] if args else "~")
        elif program in SHELLS and any(SHELL_C.fullmatch(arg) for arg in args[:-1]):
            script_index = next(index for index, arg in enumerate(args) if SHELL_C.fullmatch(arg)) + 1
            yield from expand_calls(args[script_index], cwd, depth + 1)
        elif inner is not None:
            yield from expand_calls(inner, cwd, depth + 1)
        else:
            yield Call(program, args, cwd)


def check_tool(call: Call) -> Optional[tuple[str, list[str]]]:
    """这次调用是公认的测试 / 检查 → (工具名, 它自己的参数)；不是返回 None。"""
    program, args = call.program, call.args
    node_options = args[:skip_options(args, NODE_VALUE_OPTIONS)]       # 脚本名后面的 --test 是给那个脚本的，不是 node 的测试模式
    if PYTHON.fullmatch(program):
        module, module_args = python_module(args)
        return (module, module_args) if module in CHECK_MODULES else None
    is_check = {
        "py.test": True,
        "vitest": "run" in args or "--run" in args,             # 不带 run 是常驻的 watch
        "tsc": "--noEmit" in args,                              # 不带就会往源码旁边写产物
        "node": "--test" in node_options,
        "tsx": "--test" in node_options,
        "ruff": args[:1] == ["check"] or (args[:1] == ["format"] and "--check" in args),
    }.get(program, program in CHECK_TOOLS)
    return ("pytest" if program == "py.test" else program, args) if is_check else None


def mac_only_file(args: list[str], cwd: Path) -> Optional[str]:
    """命令点名的文件里有没有 macOS 专有的东西；有就返回那个文件。目录不翻：整套测试里的个别几条由本机复核兜。"""
    for arg in args:
        path = cwd / arg.split("::", 1)[0]
        if arg.startswith("-") or not os.path.isfile(path) or path.stat().st_size > NAMED_FILE_MAX_BYTES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError as err:
            raise StayHere(f"读不了 {arg}") from err
        if MAC_ONLY.search(text):
            return arg
    return None


def memory_gb(tool: str, args: list[str]) -> int:
    if tool == "pytest":
        workers = xdist_workers(args) or "0"
        count = int(workers) if workers.isdigit() else AUTO_WORKERS
        return min(MAX_GB, LIGHT_GB + count) if count > 1 else LIGHT_GB
    return SUITE_GB if tool in ("vitest", "jest") else LIGHT_GB


def pytest_tail(command: list[str]) -> Optional[list[str]]:
    """整条命令就是一次 pytest 调用（外面可以有 env、uv run）→ pytest 自己的参数；bash -c 里的不算，参数拼不回去。"""
    _, start = command_index(command)
    if start == len(command):
        return None
    program, args = command[start].rsplit("/", 1)[-1], command[start + 1:]
    if program in PYTHON_RUNNERS:
        return pytest_tail(runner_inner(program, args))
    tool = check_tool(Call(program, args, Path()))
    return tool[1] if tool and tool[0] == "pytest" else None


def is_whole_suite(pytest_args: list[str]) -> bool:
    """没点名文件、没用 -k 挑：多半要跑好几分钟。"""
    is_named = any(re.search(r"\.py(::|$)", arg) and not arg.startswith("-") and before not in SKIPS_SOME
                   for before, arg in zip(["", *pytest_args], pytest_args))
    return not is_named and not any(arg in PICKS_SOME or PICKS_BY_NAME.match(arg) for arg in pytest_args)


def has_xdist(program: str, cwd: Path) -> bool:
    """这个程序所在的虚拟环境装了 pytest-xdist。短名字看不出在哪个环境里，当没装。"""
    return any((cwd / program).parent.parent.glob("lib/python*/site-packages/xdist"))


def with_full_path(command: list[str]) -> list[str]:
    """激活过虚拟环境时 pytest 这样的短名字要靠本机的 PATH 才找得到，换成完整路径再送。"""
    found = shutil.which(command[0])
    is_project_bin = found and ((Path(found).parent.parent / "pyvenv.cfg").is_file() or "node_modules" in Path(found).parts)
    return [found, *command[1:]] if is_project_bin and "/" not in command[0] else command


def plan_check(command: list[str], calls: list[Call]) -> Route:
    """自动派的判定；不能派抛 StayHere。"""
    if not calls:
        raise StayHere("没有要跑的测试或检查")
    pytest_args = pytest_tail(command)
    needed_gb = LIGHT_GB
    for call in calls:
        tool = check_tool(call)
        if tool is None:
            raise StayHere(f"{call.program} 不在自动派的名单里")
        name, args = tool
        flag = next((arg for arg in args if arg in LOCAL_ONLY_FLAGS or arg.startswith("--junit")), None)     # 报告文件 worker_bid 要用
        if flag:
            raise StayHere(f"{name} 带了 {flag}")
        if name == "pytest" and pytest_args is None:
            raise StayHere("pytest 套在别的 shell 命令里，没过的几条拆不出来在本机复核；先 cd 过去、直接写 pytest 就能去")
        mac_file = mac_only_file(args, call.cwd)
        if mac_file:
            raise StayHere(f"{mac_file} 里有 macOS 专有的东西")
        needed_gb = max(needed_gb, memory_gb(name, args))
    command = with_full_path(command)
    route = Route(repo_dir=calls[0].cwd, command=command, mem_gb=needed_gb, is_check=True, pytest_args=pytest_args)
    if pytest_args is None or not is_whole_suite(pytest_args):
        return route
    if xdist_workers(pytest_args) is None and has_xdist(command[command_index(command)[1]], calls[0].cwd):
        worker_args = ("-n", str(AUTO_WORKERS))
        return route._replace(is_suite=True, worker_args=worker_args, mem_gb=memory_gb("pytest", list(worker_args)))
    return route._replace(is_suite=True)


def plan(command: list[str], cwd: Path, *, anywhere: bool) -> Route:
    """anywhere = 调用方担保这条命令在哪跑都一样，认不出来也派。"""
    secret = SECRET_IN_COMMAND.search("\n".join(command))
    if secret:
        raise StayHere(f"命令里写着像密钥的东西（{next(filter(None, secret.groups()))}），说了 --anywhere 也不往外送")
    calls = []
    try:
        calls.extend(call for call in expand_calls(shlex.join(command), cwd) if call.program not in GLUE)
        route = plan_check(command, calls)
    except StayHere:
        if not anywhere:
            raise
        route = Route(repo_dir=calls[0].cwd if calls else cwd, command=with_full_path(command), mem_gb=SUITE_GB, is_check=False,
                      pytest_args=None)
    _, unknown = split_env(dict(os.environ))
    if unknown and not anywhere:
        raise StayHere(f"认不出环境变量 {'、'.join(unknown)} 是开关还是密钥，带和不带都可能出错；是开关就写进命令（env 名字=值 …）")
    return route


def is_known_setting(name: str, value: str) -> bool:
    """能带过去的环境变量：测试工具自己的开关，和看得出不是密钥的值（数字、真假、路径）。本机没有的路径要先用 is_dead_path 去掉。
    那边的任务能上公网，带过去就等于可能被发出去，所以只带认得的，不靠名字像不像密钥来排除。"""
    if SECRET_NAME.search(name) or name.startswith("GIT_"):     # 有 GIT_DIR 这些 = 在 git 钩子里，命令看到的索引和平时不一样
        return False
    return bool(TOOL_ENV.fullmatch(name) or PLAIN_VALUE.fullmatch(value) or value.startswith("/"))


def is_dead_path(name: str, value: str) -> bool:
    """指向本机没有的地方（卸掉的工具留在 shell 配置里的那行、用冒号隔开的一串目录）：命令在本机也用不上，不带就是了。"""
    return value.startswith("/") and not SECRET_NAME.search(name) and not TOOL_ENV.fullmatch(name) and not os.path.exists(value)


def split_env(environ: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """(带过去的环境变量, 认不出、不带的名字)。"""
    wanted = {name: value for name, value in environ.items() if not (ENV_NOISE.fullmatch(name) or is_dead_path(name, value))}
    carried = {name: value for name, value in wanted.items() if is_known_setting(name, value)}
    return carried, sorted(wanted.keys() - carried.keys())
