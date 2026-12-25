#!/usr/bin/env python3
"""bash_pitfall_guard 规则 11 的判定器：内存吃紧时，还没走放行口就要起的新工作负载；CPU 满时，能去工作机却要在本机起的测试和检查；
不管忙不忙，没走派活脚本的整套 pytest。

stdin 喂整条 Bash 命令；命中时 stdout 打印一行，制表符分隔：种类（suite / script / inline / cpu）、读数（suite 没有，写 -）、命中的那段命令。
未命中不输出、退出码 0。guard 先粗筛：内存正常、命令里又没有测试 / 检查工具的名字和 .sh，就不起本脚本；这里重读一遍，
内存以 heavy_slot.memory_refusal 为准，CPU 以 heavy_slot.cpu_full_reading 为准。

为什么拦在 PreToolUse：整机压垮发生在 workflow 的子 agent 里——几个子 agent 几乎同时各起一个吃内存的脚本。子 agent 没有
「用户发话」那一刻，memory_watermark（UserPromptSubmit）提醒不到它们。「这条命令吃不吃内存」从文本看不出来，所以判另一件
看得出来的事：它会不会起一个执行任意代码的新进程。会，就先去 heavy_slot.py admit 等一下。

判据（吃紧 = 压力等级不是 1，或空闲百分比低于 HEAVY_MIN_FREE_PCT）：
  压力 2、或只是空闲不足 → 拦脚本类，放行内联类（agent 大量用它做小的文本改写，占用很小）；压力 4（危急）→ 两类都拦。

CPU 满、内存正常：CPU 满只会变慢，压不垮机器，所以只拦 worker_route 认得出、能自动去工作机的那些，拦下来就真能挪走；
  别的脚本（跑变异的、算统计的）看不出碰不碰本机的东西，照常放行。包着 sudo / sandbox-exec 的、带了 admit 也不敢往外送的变量的，
  admit 只会让它留在本机（或者丢掉那层包装），也放行；这台没有 worker_run.py 时整条不拦。

整套 pytest（没点名文件、没用 -k 挑，见 worker_route.is_whole_suite）：在本机要占十来分钟、几个 G，所以不等吃紧，一律先问工作机。
  直接敲的、写在 /private/tmp 下的临时脚本里的都算；外面包了 heavy_slot.py、中间却隔着 bash x.sh / bash -c 的也算——那样看不出里面是测试，
  整个脚本只能留在本机。仓里自己的脚本不翻（各仓自己接派活脚本）；不在 git 仓里的不算（送不过去）；写了 --why 的不算；
  参数里有没认出来的变量、$(…)、反引号、通配符的，和 xargs 送参数的不算（可能是点了名的文件）；bash -n 只查语法，不算。

脚本类（会起一个执行任意代码的新工作负载）：
  - python* 跑脚本文件或 -m 模块；node / tsx / ts-node 跑文件，node --test / --run
  - LAUNCHERS：pytest、tox、nox、torchrun、accelerate、streamlit、uvicorn、gunicorn、jupyter、npx、bunx、uvx、make、xcodebuild
  - SUBCOMMANDS：npm / pnpm / yarn 的 run、test、exec、start、build、dev …；bun / deno / cargo / go / swift 的 run、test、build …；
    bun / deno 直接跟脚本文件
  - docker run / build / start、container run|start、image|builder|buildx build、compose up / run / build / start / restart / watch
    （compose down / stop / ps / logs 不拦：吃紧时正要靠 down 腾内存）
  - 直接调用 .venv/bin/、venv/bin/、node_modules/.bin/ 下的可执行文件
  - 上述命令被 uv / poetry / pipenv run、wt run <名>、sudo / env / timeout / bash -c 等包着；uv run x.py
内联类：python -c、python 从 stdin 读（-、heredoc、管道）、node -e / -p / stdin；以及 LIGHT_TOOLS（格式化、语法检查）。
不命中：
  - NEVER_GATED：heavy_slot.py（已走 run / admit 的就是它）、worker_run.py（活在工作机上跑，本机只传代码和等；内存越紧越该用它）、
    mem_watchdog.py、塔台的 session-board/scripts/todo.mjs（每个会话每轮都要调，拦了会卡死流程）。写死，不做成配置
  - 只问版本 / 帮助；只是「提到」（grep / echo 的参数、注释、heredoc 正文）

变量当解释器（PY=/x/bin/python; $PY a.py）：只认同一条命令里的字面赋值，换成赋的值再判。
已知漏网（宁漏勿误，不写启发式；涨起来由 mem_watchdog 兜底）：
  - 变量的值没有字面写在同一条命令里：早先 export 的、$(which python3) 算出来的、${PY:-python3}、在 bash -c 的脚本里面赋的
  - shell 脚本（bash mutate.sh、./run.sh）：里面除了整套 pytest 都不看，agent 写的 .sh 多半只是 curl / gh 的薄包装
  - wt run <名> 里的整套 pytest：派活脚本要插在 <名> 后面，和提示里说的「命令词前面」不是一个地方
  - 直接执行 ./x.py、find -exec python …、ssh 远端命令、npm install 的安装脚本、docker exec
  - 不执行项目代码但也吃内存的程序：ffmpeg、soffice、无头 Chrome、swiftc、claude -p
切词边界见 shell_segments.py。自证测试：bash scripts/hooks/tests/test_bash_pitfall_guard.sh
"""
import os
import re
import shlex
import sys
from pathlib import Path

from docker_prune_check import DOCKER_VALUE_OPTS
from heavy_task_check import PYTHON, PYTHON_VALUE_OPTS
from shell_segments import (SHELLS, VARIABLE, command_index, expand_word, first_hit, literal_assignments, runner_inner,
                            skip_options, split_segments)

# 追加在末尾而不是插到最前：scripts/ 里的文件名不许盖住标准库
sys.path.append(str(Path(__file__).resolve().parents[1]))
import worker_bid  # noqa: E402 — 要先补 sys.path
import worker_route  # noqa: E402
from heavy_slot import PRESSURE_CRITICAL, cpu_full_reading, memory_refusal, min_free_pct, read_readings  # noqa: E402

SUITE, SCRIPT, INLINE, CPU = "suite", "script", "inline", "cpu"
LABEL_MAX = 80
TEMP_ROOT = Path("/private/tmp")

NEVER_GATED = re.compile(r"(?:^|/)(?:heavy_slot\.py|worker_run\.py|mem_watchdog\.py|session-board/scripts/todo\.mjs)$")
INFO_FLAGS = {"--help", "--version"}
CHECK_INFO_FLAGS = INFO_FLAGS | {"-h", "-V"}      # 只用在 worker_route 认得的测试 / 检查上，它们的这两个短选项都是这个意思
# 当 python -m 模块、或 .venv/bin 下的程序跑时都不执行项目代码
LIGHT_TOOLS = {"json.tool", "py_compile", "ruff"}
LAUNCHERS = {"pytest", "py.test", "tox", "nox", "torchrun", "accelerate", "streamlit", "uvicorn", "gunicorn", "jupyter",
             "npx", "bunx", "uvx", "make", "gmake", "xcodebuild"}
NODE = {"node", "tsx", "ts-node"}
PACKAGE_RUN = {"run", "run-script", "test", "t", "exec", "x", "dlx", "start", "build", "dev"}
# 命令词 → (会执行项目代码的子命令, 子命令之前带值的全局选项)
SUBCOMMANDS = {
    "npm": (PACKAGE_RUN, {"--prefix", "-w", "--workspace"}),
    "pnpm": (PACKAGE_RUN, {"-C", "--dir", "--filter", "-F"}),
    "yarn": (PACKAGE_RUN, {"--cwd"}),
    "bun": ({"run", "test", "x", "build", "start", "dev"}, {"--cwd"}),
    "deno": ({"run", "test", "bench", "task", "serve", "compile"}, set()),
    "cargo": ({"run", "test", "build", "bench"}, {"-C", "--config"}),
    "go": ({"run", "test", "build"}, {"-C"}),
    "swift": ({"run", "test", "build"}, set()),
}
JS_FILE = re.compile(r".+\.(?:[cm]?[jt]s|[jt]sx)")
DOCKER_RUN = {"run", "build", "start"}
DOCKER_GROUPS = {"container": {"run", "start"}, "image": {"build"}, "builder": {"build"}, "buildx": {"build", "bake"}}
COMPOSE_RUN = {"up", "run", "build", "start", "restart", "watch"}
COMPOSE_VALUE_OPTS = {"-f", "--file", "-p", "--project-name", "--project-directory", "--env-file", "--profile"}
PROJECT_BIN = re.compile(r"(?:^|/)(?:\.?venv[^/]*/bin|node_modules/\.bin)/[^/]+$")

# python 的短选项可以连写（-Im mod、-uc '…'）；W / X 带一个值，c / m 之后的词都归脚本
PY_OPTION = re.compile(r"-[bBdEiIOPqsSuvx]*(?:([cmWXhV?])(.*))?", re.DOTALL)
NODE_VALUE_OPTS = {"-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions"}
NODE_INLINE = {"-e", "--eval", "-p", "--print", "-pe", "-c", "--check"}

REDIRECT = re.compile(r"(?:[0-9]*|&)(?:<<<|<>|>>|[<>]\|?)&?(.*)", re.DOTALL)


def strip_redirects(words):
    """去掉 `> out`、`2>&1`、`< x.txt` 这类重定向，免得把操作符或目标当成脚本名。"""
    kept, index = [], 0
    while index < len(words):
        match = REDIRECT.fullmatch(words[index])
        if match is None:
            kept.append(words[index])
        elif match.group(1) == "":
            index += 1      # 目标写在下一个词
        index += 1
    return kept


def script_kind(path, resolve):
    return None if NEVER_GATED.search(resolve(path)) else SCRIPT


def python_kind(args, resolve):
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-":
            return INLINE
        if not arg.startswith("-"):
            return script_kind(arg, resolve)
        if arg in INFO_FLAGS:
            return None
        flag, tail = PY_OPTION.match(arg).groups()
        if flag == "c":
            return INLINE
        if flag == "m":
            return INLINE if (tail or "".join(args[index + 1:index + 2])) in LIGHT_TOOLS else SCRIPT
        if flag in ("h", "V", "?"):
            return None
        index += 2 if flag in ("W", "X") and not tail else 1
    return INLINE


def node_kind(args, resolve):
    index = 0
    while index < len(args):
        arg = args[index]
        option = arg.split("=", 1)[0]
        if arg == "-" or option in NODE_INLINE:
            return INLINE
        if not arg.startswith("-"):
            return script_kind(arg, resolve)
        if option in ("--test", "--run"):
            return SCRIPT
        if arg in INFO_FLAGS or arg in ("-h", "-v"):
            return None
        index += 2 if arg in NODE_VALUE_OPTS else 1
    return INLINE


def pop_subcommand(args, value_opts):
    """跳过全局选项，返回 (子命令, 其后的词)；没有子命令时是 ("", [])。"""
    start = skip_options(args, value_opts)
    return (args[start], args[start + 1:]) if start < len(args) else ("", [])


def runs_project_code(base, args):
    """带子命令的工具：这个子命令会不会执行项目代码。"""
    if base == "docker":
        action, action_args = pop_subcommand(args, DOCKER_VALUE_OPTS)
        if action in DOCKER_GROUPS:
            return pop_subcommand(action_args, {"--builder"})[0] in DOCKER_GROUPS[action]
        if action != "compose":
            return action in DOCKER_RUN
        base, args = "docker-compose", action_args
    if base == "docker-compose":
        return pop_subcommand(args, COMPOSE_VALUE_OPTS)[0] in COMPOSE_RUN
    if base not in SUBCOMMANDS:
        return False
    actions, value_opts = SUBCOMMANDS[base]
    action, _ = pop_subcommand(args, value_opts)
    return action in actions or (base in ("bun", "deno") and JS_FILE.fullmatch(action) is not None)


def workload_kind(word, args, resolve):
    """一个简单命令属于脚本类、内联类、还是都不是（None）。word 是带路径的命令词，变量已换成值。"""
    base = word.rsplit("/", 1)[-1]
    if PYTHON.fullmatch(base):
        return python_kind(args, resolve)
    if base in NODE:
        return node_kind(args, resolve)
    if INFO_FLAGS & set(args):
        return None
    is_project_bin = PROJECT_BIN.search(word) is not None
    if is_project_bin and base in LIGHT_TOOLS:
        return INLINE
    return SCRIPT if is_project_bin or base in LAUNCHERS or runs_project_code(base, args) else None


def find_blocked(cmd, blocked_kinds):
    """第一段该拦的命令 (种类, 原文)；没有返回 None。"""
    values = literal_assignments(cmd)

    def resolve(word):
        match = VARIABLE.fullmatch(word)
        return values.get(match.group(1), word) if match else word

    def leaf(word, rest, _assigns):
        inner = runner_inner(word.rsplit("/", 1)[-1], rest)
        if inner:
            hit = first_hit(shlex.join(inner), leaf, keep_path=True)
            kind = hit[0] if hit else None
        else:
            kind = workload_kind(resolve(word), strip_redirects(rest), resolve)
        return (kind, " ".join([word, *rest])) if kind in blocked_kinds else None

    return first_hit(cmd, leaf, keep_path=True)


def has_local_wrapper(cmd):
    return any(worker_route.LOCAL_WRAPPERS.intersection(words[:command_index(words)[1]]) for words in split_segments(cmd) or [])


def sendable_route(words, assigns, cwd):
    """这段命令能自动去工作机时，在那边怎么跑；不能去返回 None。"""
    _, unknown_vars = worker_route.split_env(dict(assign.split("=", 1) for assign in assigns))
    if unknown_vars or CHECK_INFO_FLAGS.intersection(words):
        return None
    try:
        return worker_route.plan(words, cwd, anywhere=False)
    except worker_route.StayHere:
        return None


def find_sendable(cmd):
    """第一段能自动去工作机的测试 / 检查的原文；没有返回 None。"""
    if has_local_wrapper(cmd):
        return None
    cwd = Path.cwd()

    def leaf(word, rest, assigns):
        nonlocal cwd
        if word == "cd":
            cwd = cwd / os.path.expanduser(rest[0] if rest else "~")
            return None
        return " ".join([word, *rest]) if sendable_route([word, *strip_redirects(rest)], assigns, cwd) else None

    return first_hit(cmd, leaf, keep_path=True)


def find_suite(cmd, cwd, seen):
    """第一段没走派活脚本的整套 pytest 的原文，在临时脚本里的带上脚本名；没有返回 None。seen 是翻过的脚本，每个只翻一次。"""
    if has_local_wrapper(cmd):
        return None
    # 切词会把 $(…) 和反引号里的整个切走，留个记号，免得把用它点了名的当成整套
    cmd = re.sub(r"(?<=\s)`", "$_ `", cmd.replace("$(", "$_ $("))
    values = literal_assignments(cmd)

    def leaf(word, rest, assigns):
        nonlocal cwd
        word, args = expand_word(word, values), [expand_word(arg, values) for arg in strip_redirects(rest)]
        base = word.rsplit("/", 1)[-1]
        if word == "cd":
            cwd = cwd / os.path.expanduser(args[0] if args else "~")
            return None
        if PYTHON.fullmatch(base) and "".join(args[skip_options(args, PYTHON_VALUE_OPTS):][:1]).endswith("heavy_slot.py"):
            split_at = args.index("--") if "--" in args else len(args)
            inner = args[split_at + 1:]
            is_shell = inner and (inner[0].rsplit("/", 1)[-1] in SHELLS or inner[0].endswith(".sh"))
            has_reason = any(arg.startswith("--why") for arg in args[:split_at])
            return first_hit(shlex.join(inner), leaf, keep_path=True) if is_shell and not has_reason else None
        if base in SHELLS or base.endswith(".sh"):
            script = (cwd / os.path.expanduser(next((arg for arg in (word, *args) if arg.endswith(".sh")), ""))).resolve()
            if args[:1] == ["-n"] or script in seen or TEMP_ROOT not in script.parents or not script.is_file():
                return None
            seen.add(script)
            hit = find_suite(script.read_text(encoding="utf-8", errors="replace"), cwd, seen)
            return f"{script.name} 里的 {hit}" if hit else None
        args = " ".join(args).split()       # 变量的值可能是好几个词：ARGS="tests/a.py -q"
        has_unknown = any(re.search(r"[$*]", arg) for arg in args if not arg.startswith("-"))
        is_in_repo = "$" in str(cwd) or any((folder / ".git").exists() for folder in (cwd, *cwd.parents))
        route = sendable_route([word, *args], assigns, cwd) if is_in_repo and not has_unknown else None
        return " ".join([word, *rest]) if route and route.is_suite else None

    return first_hit(cmd, leaf, keep_path=True)


def report(kind, reading, segment):
    label = " ".join(segment.split())
    print(kind, reading, label if len(label) <= LABEL_MAX else label[:LABEL_MAX] + "…", sep="\t")


def main():
    cmd, readings = sys.stdin.read(), read_readings()
    can_send = worker_bid.WORKER_RUN.is_file()
    suite = find_suite(cmd, Path.cwd(), set()) if can_send else None
    if suite:
        report(SUITE, "-", suite)
        return
    if memory_refusal(readings, min_free_pct()) is None:
        segment = find_sendable(cmd) if can_send else None
        cpu_full = cpu_full_reading() if segment else None      # 采样要半秒，没有可挪的就不采
        if cpu_full:
            report(CPU, cpu_full, segment)
        return
    is_critical = readings.pressure == PRESSURE_CRITICAL
    hit = find_blocked(cmd, {SCRIPT, INLINE} if is_critical else {SCRIPT})
    if hit:
        report(hit[0], readings.describe(), hit[1])


if __name__ == "__main__":
    main()
