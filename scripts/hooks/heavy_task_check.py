#!/usr/bin/env python3
"""bash_pitfall_guard 规则 10 的判定器：没走全机重任务槽的多 worker pytest（pytest-xdist -n ≥2 / auto / logical）。

stdin 喂整条 Bash 命令；命中时 stdout 打印一行命中标签（如 "pytest -n auto"），未命中不输出、退出码 0。

为什么拦（2026-11-07 实证，Colar 2026-11-08 拍板）：两个会话各跑一套全量测试（-n auto 8 个 worker + 覆盖率，
另一套 -n 6），再加刚重启的 Docker 虚拟机，把 16G 内存和 swap 一起压满，机器卡死被强制重启。每个会话自己看都只跑了
「一套」，没有任何地方统管全机。全机重任务槽（scripts/heavy_slot.py）就是那个统管点，这条规则把手跑的多 worker
pytest 拦到槽里去。只看 -n：内存乘数是 xdist 的 worker 数；单进程 pytest（带不带 --cov）约 0.5–1G，不拦。

命中：
  - pytest / py.test 带 -n <N≥2|auto|logical>（也认 -nauto、-n4、--numprocesses N、--numprocesses=N）
  - python* -m pytest 带同样的参数（含 .venv/bin/python、python3.12）
  - 被 uv run / poetry run / pipenv run / wt run <名> 包着的上述命令；其余 sudo / env / timeout / bash -c 包装由 shell_segments 处理
不命中：
  - -n 0 / -n 1、不带 -n、带 --help
  - 已经走了派活脚本：命令词是 python*，跑的脚本是 …/heavy_slot.py 或 …/worker_run.py（活在工作机上）。脚本前面有 python 自己的选项、
    路径写在同一条命令赋过值的变量里（HS=…/heavy_slot.py; python3 "$HS" run …）都认
  - 只是「提到」：作为别的命令的参数（grep / echo）、注释、heredoc 正文
各仓自己接了槽的入口脚本（织锦 clean_check_all.sh / check_all.sh / coverage_snapshot.py）不在这里拦，它们内部排队。
"""
import re
import shlex
import sys

from shell_segments import expand_word, first_hit, literal_assignments, runner_inner, skip_options

PYTHON = re.compile(r"python[0-9.]*")
PYTHON_VALUE_OPTS = {"-W", "-X"}
DISPATCHERS = ("heavy_slot.py", "worker_run.py")
SERIAL = {"0", "1"}


def xdist_workers(args):
    """pytest 参数里的 -n 取值；没有 -n 返回 None。"""
    for index, arg in enumerate(args):
        if arg in ("-n", "--numprocesses"):
            return args[index + 1] if index + 1 < len(args) else None
        if arg.startswith("--numprocesses="):
            return arg.split("=", 1)[1]
        if arg.startswith("-n") and not arg.startswith("--"):
            return arg[2:].lstrip("=")
    return None


def pytest_hit(args):
    if "--help" in args or "-h" in args:
        return None
    workers = xdist_workers(args)
    if workers is None or workers in SERIAL:
        return None
    return "pytest -n " + workers


def find_heavy(cmd):
    values = literal_assignments(cmd)

    def leaf(word, rest, _assigns):
        base = expand_word(word, values).rsplit("/", 1)[-1]
        if base in ("pytest", "py.test"):
            return pytest_hit(rest)
        if PYTHON.fullmatch(base):
            script = expand_word("".join(rest[skip_options(rest, PYTHON_VALUE_OPTS):][:1]), values)
            if script.endswith(DISPATCHERS):
                return None
            for index, arg in enumerate(rest):
                if arg == "-m" and rest[index + 1:index + 2] == ["pytest"]:
                    return pytest_hit(rest[index + 2:])
                if arg == "-mpytest":
                    return pytest_hit(rest[index + 1:])
            return None
        inner = runner_inner(base, rest)
        # 重走一遍切词：被包的还可能是 env A=1 pytest 或 bash -c
        return first_hit(shlex.join(inner), leaf, keep_path=True) if inner else None

    return first_hit(cmd, leaf, keep_path=True)


def main():
    hit = find_heavy(sys.stdin.read())
    if hit:
        print(hit)


if __name__ == "__main__":
    main()
