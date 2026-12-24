#!/usr/bin/env python3
"""把吃内存的任务（测试、构建、模型推理、脚本）从 Mac 派到工作机（Windows 笔记本里的 WSL2 Ubuntu）上跑：日志实时回来，
退出码原样返回，结果文件取回来。在任何 git 仓里，原来的命令一个字不改，前面加 `worker_run.py run --` 就行，不用为项目单独配置。
纯标准库，Python 3.9 可跑。同目录还有三个文件：worker_run_plan.py（看懂命令要什么）、worker_run_remote.py（工作机上沙箱外的那一半）、
worker_run_inside.py（沙箱里的那一段）。

为什么：Mac 只有 16G 内存，几个会话同时跑测试 / 构建就会卡死；heavy_slot.py 只能让它们排队。这里把活挪走。
  工作机的硬盘没加密（Windows 家庭版），所以代码、日志、缓存只放在 WSL 里的 LUKS 加密盘（/work）上，钥匙只在 Mac 钥匙串里。

机制：
  连接 = 一律由 Mac 发起 SSH（网络规则只放行这一个方向），连接复用，闲置 1 分钟后关。
  路径 = 和 Mac 完全一样：家目录、仓、/private/tmp 都在同一个绝对路径，命令从调用时所在的目录起（那个目录不在仓里也行，会建一个空的）。
    仓不在家目录或 /private/tmp 下，或者在 ~/.cache 里（那边是同仓共用的缓存），检出就放在 $HOME/<仓名>。
  送代码 = git push 到工作机的 bare 仓，只传增量，推到专用引用 refs/worker/…，不动任何分支；用临时索引和临时对象目录做快照，
    不碰真实的索引 / 工作区 / 分支 / stash / 对象库。工作机上的 HEAD、分支名、origin/main 和 Mac 一样，没提交的改动在那边也是没提交。
    · 已跟踪文件的改动全送；未跟踪、没被忽略的只送源码类（按扩展名，1M 以内），其余列出来不送。
    · 命令点名的仓外脚本（源码类，1M 以内，在家目录或 /private/tmp 下）自动送到同一个绝对路径。
    · 其他要用到的文件（数据、被忽略的）用 --send 点名，落在同一个绝对路径，合计 50M 以内。
    · 名字像密钥的（.env*、*.pem、id_*、*token*、*secret* 等，清单在 worker_run_plan.py）任何方式都不送；已跟踪的文件不受这条影响。
    · 历史里有 origin 主干没有的根提交就拒绝：那多半是仓剪掉敏感内容、重新开始之前的旧历史，只该留在本机。浅克隆看不出来，不判。
  装依赖 = Mac 上装了什么，工作机就装什么，自动做，--no-env 关掉：
    · Python：命令点名的虚拟环境、仓里的 .venv / venv，在同一个路径上按 Mac 环境里的确切版本重建，Python 自己的小版本也一样
      （直接敲的 python3 同理）。可编辑安装指向本仓的，对应到当前检出；指向别的仓的跳过并说明，不会按名字去公网装。
    · Node：有 package-lock.json / pnpm-lock.yaml、而且 Mac 上真有 node_modules 的目录。装过一次的按内容缓存。
    · 装出来的包里有 playwright 就补一个 Chromium。
  跑任务 = 工作机上无 sudo 的专用用户 job，在一个加固过的 systemd 临时服务里跑，和 SSH 会话无关：Mac 断网、合盖、本进程被杀，任务照跑。
    只看得见自己仓的代码和目录，写不了别处；只能上公网，局域网和 Tailscale 里的机器（包括 Mac）都连不到；内存超过 --mem 就整个杀掉，
    不换页（swap 在没加密的盘上，解锁时就关了）；单个文件（日志也算）最大 10G。
  结果 = 命令里写明的输出位置（重定向、tee、-o / --output / --junitxml 之类），和点了名但 Mac 上还不存在的仓外路径，任务结束后自动放回
    Mac 上的同一个位置，只取任务真的写过的；别的用 --pull。任务在检出里新建或改过、又没取回的文件会列出来，现场留着。
    .git 里的东西一律不取：那里的配置和钩子会在下一次敲 git 时执行。
  准入（在工作机上加锁判定，规则只有这三条）：
    · 在跑的任务的 --mem 之和 + 这次的 ≤ 预算（WORKER_RUN_BUDGET，默认 16G）；
    · --gpu 的任务同时只跑一个（没给 --gpu 的任务打不开显卡）；
    · 内存先来先得，但空着的不浪费：前面的现在放不下，后来的放得下就先起；前面的等满 10 分钟就不许再插队，大任务不会一直等。
      等显卡的不挡别人。
    不满足就每 5 秒再问一次，最多等 --wait-max 秒。等的时候被打断会撤回，工作机上不留任何东西。

用法：
  worker_run.py run [选项] -- <命令…>
      --repo 目录（送哪个仓，默认当前目录所在的；不影响命令从哪个目录起）  --name 仓名（默认取主仓目录名，空格之类换成横线）
      --ref 提交（给了就只送这个提交，不带未提交的改动）  --no-dirty（送 HEAD，不带未提交的改动）
      --mem 8G  --gpu  --label 名字  --env KEY=VALUE（可多次；Mac 的环境变量默认一个都不带，时区和语言跟 Mac 一样）
      --send 路径（可多次，文件或目录）  --no-env（不自动装依赖）  --setup '命令'（装完依赖、主命令之前跑）
      --pull 路径（可多次。相对路径从当前目录算，放进本机的任务目录；绝对路径放回同一个位置）  --pull-to 目录  --pull-max-mb 200
      --keep（成功也保留工作机上的现场和依赖）  --detach（起来就返回，标准输出只有任务号）
      --wait-max 600  --fail-exit 75  --cancel-on-interrupt（停止跟随时顺手取消任务，调用者死了也算）
      --strict（给程序自动派活用）：只要看出可能和在本机跑的结果不同就拒绝，退 125 并逐条说明；平时同样的情况只提醒。
        等准入时被打断或者调用者死了：撤回，退 143。正在传代码时被打断：立刻退 143，代码在后台传完，下次只传增量。
      命令直接执行、不经过 shell；要管道就写 -- bash -c '…'。标准输入不送：里面有内容（管道、heredoc）就报错，写成脚本文件再派。
      标准输出和标准错误合成一路，装依赖的日志走标准错误。
  worker_run.py attach <任务号> [--pull … --pull-to … --pull-max-mb …] [--cancel-on-interrupt]
      重新跟随，拿日志、结果和退出码；跑完了也能 attach，几个进程同时跟随也行。带 --pull 时从留着的现场再取一次文件
  worker_run.py logs <任务号>      打印到此刻为止的日志
  worker_run.py cancel <任务号>    停掉任务
  worker_run.py list               工作机上还留着的任务
  worker_run.py gc [--days 7]      清掉早于这个天数、已经不在跑的任务和专用引用
  worker_run.py status [--json]    见下
  worker_run.py unlock | lock      加密盘。run / attach / logs / list / gc 遇到上锁会自动解锁；有任务在跑时 lock 拒绝；空闲 30 分钟自动上锁
  worker_run.py bootstrap          一次性准备工作机（软件包、job 用户、目录、内核参数、自动上锁的定时器），可重复跑
  Ctrl-C / SIGTERM 只停止跟随，不杀任务。成功又没有东西留下的任务取完结果就清掉；其余的保留 7 天，只留文件和日志，
  装出来的依赖当场删掉；/work 剩下不到 40G 时从最旧的开始清。
  Mac 上每个任务一个目录 ~/.cache/worker-run/<任务号>/：output.log、prepare.log（检出和装依赖）、取回的文件（pull/），不自动删。

退出码：
  任务的退出码原样返回。被信号杀掉 128+信号值；被内存上限杀掉 137，并在标准错误里写明当时的上限；被 cancel 143。
  --fail-exit（默认 75 = EX_TEMPFAIL，同 heavy_slot）：主命令确定没有开始——不可达 / 解不开锁 / 等不到准入 / 检出、装依赖、--setup 失败 /
    工作机上没有这个命令。调用方可以放心退回本机跑。attach 这样的任务固定退 75。
    lock 因为有任务在跑而拒绝、status（不带 --json）发现不可达，也用 75。
  125：工具自己出错（参数不对、推送失败、工作机没 bootstrap、--strict 不派），或者主命令开始之后失联 / 中断 / 结果没取回来，
    或者任务自己退了 75（或 --fail-exit 给的数字）：那个数字只表示「没有开始」，原样返回的话调用方会再跑一遍。
    前一类没有跑过；后两类不要当成没跑过。
  130 / 143：跟随被 Ctrl-C / SIGTERM 打断。任务自己也可能返回这些数字，要区分就看标准错误里 worker-run: 开头的行。

status --json（给塔台等程序读；改字段名要同步改读它的一方）。除非参数或旋钮写错，退出码恒为 0；总耗时上限约 10 秒，只读、不解锁：
  {"reachable": bool, "error": 一句话原因或 null, "vault": "unlocked" | "locked" | "unknown", "cores": int,
   "cpu_percent": 所有核合起来 0–100, "memory": {"used_bytes", "total_bytes", "swap_used_bytes"},
   "gpu": {"name", "used_bytes", "total_bytes", "busy_percent"} 或 null, "disk": {"free_bytes", "total_bytes"}（/work；上锁时 null）,
   "budget_bytes": 准入用的内存预算,
   "tasks": [正在跑的，先开始的在前 {"id", "label", "repo", "mem_limit_bytes", "mem_used_bytes"（不算可回收的文件缓存）或 null,
     "cpu_percent"（100 = 占满一个核）或 null, "gpu": bool, "elapsed_sec"（工作机自己的时钟算的差值，含装依赖）,
     "session_id": run 时 Mac 环境里的 CLAUDE_CODE_SESSION_ID 或 null, "client_pid": Mac 上正在跟随它的进程 pid 或 null}]}
  不可达时 reachable = false、tasks = []，budget_bytes 照给，其余为 null。连得上但读数失败时 reachable = true、vault = "unknown"、error 有值，
  其余为 null。加密盘状态不对（没关干净、容器不见了）时也是 vault = "unknown"、error 有值，但内存、CPU 这些读数照给。

旋钮（环境变量）：WORKER_RUN_HOST（默认 win-worker，~/.ssh/config 里的主机名）· WORKER_RUN_BUDGET（16G）·
  WORKER_RUN_CACHE（~/.cache/worker-run；路径要短，SSH 复用的套接字也放在里面，macOS 上限 104 字节）。

已知限制：
  · 子模块和 LFS 文件只有指针，没有内容。检出里只有当前分支和主干，没有别的分支和标签，origin 没有网址。
  · 看不见的输入：脚本里运行时才拼出来的路径、脚本 import 的仓外同伴文件、不在虚拟环境里的 Python 装的包。要 --send，或者用虚拟环境。
  · yarn / bun 的锁文件、conda 环境不会自动装，用 --setup。
  · 任务共用 job 这一个系统用户：读不到别的任务的内存和文件，按名字也找不到它们的进程，但按进程号发的信号（kill -1）会波及同时在跑的其他任务。
  · 同一个仓的任务共用一份缓存（uv、npm、node_modules），一个任务能改到后来的任务要用的东西。要完全隔开就用不同的 --name。
  · 任务能上公网，所以能把它看得见的东西（这个仓的代码、--env 的值、--send 的文件）发出去。
  · 任务之间共用端口：两个都要占固定端口的任务（起服务的端到端测试）同时在工作机上跑，后一个可能连到前一个的服务上。这种一次派一个。
  · 不限运行时长：卡死的任务要 cancel，否则一直占着预算。各仓的缓存（/work/boxes/<仓名>/cache）不自动清。
  · --env 的值会出现在 Mac 的进程列表里（它是命令行参数）；工作机上只写进加密盘。
  · 未提交的大文件每次都会重传：临时提交不进 Mac 的对象库，下次没法拿它当增量的基准。
"""
from __future__ import annotations

import argparse
import array
import collections
import contextlib
import datetime
import fcntl
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import termios
import threading
import time
import traceback
import unicodedata
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Callable, NamedTuple, Optional

import worker_run_plan as planning
import worker_run_remote as remote_side

EXIT_TOOL = 125
DEFAULT_FAIL_EXIT = 75
KEEP_DAYS = 7
POLL_SEC = 5
REPORT_SEC = 60
RECONNECT_MAX_SEC = 600        # 工作机重启约 2 分钟连得回来，留足余量
STEADY_SEC = 120               # 比探活的时限（90 秒，见 ssh_options）长：撑过这么久的连接一定真的通过
STATUS_TIMEOUT_SEC = 9
QUICK_TIMEOUT_SEC = 60
CLEANUP_TIMEOUT_SEC = 900      # 删一棵带 node_modules 的检出可能要几十秒
ANNOUNCE_UPLOAD_BYTES = 5 * 1024 ** 2
UPLOAD_BYTES_PER_SEC = 1024 ** 2
SEND_MAX_BYTES = 50 * 1024 ** 2
UNLOCK_TIMEOUT_SEC = 60        # 钥匙串自己锁着时会弹窗等人点，不能陪它一直等
WITHDRAW_SEC = 60              # 提交时断线：这么久还联系不上就放弃确认
WITHDRAW_INTERRUPTED_SEC = 20  # 被打断时少等一会儿：发信号的一方可能很快就来 kill -9
ABANDONED = "abandoned"
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT = "win-worker-vault", "colar"
# 启动时就读好：排队和跟随要很久，途中脚本可能被更新，那样同一个任务前后用的就不是一套协议了
REMOTE_SOURCE = Path(remote_side.__file__).read_bytes()
INSIDE_SOURCE = Path(__file__).with_name("worker_run_inside.py").read_text(encoding="utf-8")

JOB_ID = r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}"
REPO_NAME = r"\w[\w.-]{0,63}"
HOME_PATH = r"/Users/[A-Za-z0-9_][A-Za-z0-9._-]*"        # 会写进 systemd 的属性，空格和冒号在那里有别的意思
LABEL = r"[\w .:/@+#-]{1,60}"
HOST_NAME = r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}"
SESSION_ID = r"[A-Za-z0-9_-]{1,64}"
ENV_ASSIGNMENT = r"([A-Za-z_][A-Za-z0-9_]*)=(.*)"

# 远端命令行恒为这一句。源码和请求都从标准输入走，用户给的值不进任何 shell，也不进工作机的进程列表和 sudo 日志
REMOTE_PROGRAM = ("import sys;n=int(sys.stdin.buffer.readline());"
                  "exec(compile(sys.stdin.buffer.read(n),'worker_run_remote','exec'),{'__name__':'__main__'})")
REMOTE_COMMAND = shlex.join(["/usr/bin/python3", "-I", "-c", REMOTE_PROGRAM])
REMOTE_COMMAND_AS_JOB = f"sudo -n -u {remote_side.JOB_USER} {REMOTE_COMMAND}"
OPEN_VAULT_COMMAND = (f"sudo -n modprobe dm_crypt && tr -d '\\n' | sudo -n cryptsetup open --type luks2 --key-file=- "
                      f"{remote_side.VAULT_IMAGE} {remote_side.VAULT_NAME}")


class ToolError(Exception):
    """工具自己出错，或任务起来之后出了岔子 → 125。"""


class JobMissing(ToolError):
    """工作机上没有这个任务。"""


class Unavailable(Exception):
    """现在办不到，任务确定没有开始 → --fail-exit。"""


class NotStarted(Unavailable):
    """任务到了工作机上，但主命令没有开始就结束了。"""


class Unreachable(Unavailable):
    """连不上工作机，或者连接中途断了。"""


class VaultLocked(Unavailable):
    """加密盘上着锁；with_vault 会接住它去解锁。"""


class Interrupted(BaseException):
    """收到 SIGINT / SIGTERM / SIGHUP。和 KeyboardInterrupt 一样不归 Exception 管，免得被当成普通错误接走。"""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def say(message: str) -> None:
    with contextlib.suppress(BrokenPipeError):              # 调用方已经死了也要把该撤的撤掉，不能死在说话上
        print(f"worker-run: {message}", file=sys.stderr, flush=True)


# ───────────────────────── 边界校验 ─────────────────────────

def matching(pattern: str, what: str) -> Callable[[str], str]:
    """给 argparse 用的白名单校验。"""
    def check(text: str) -> str:
        if not re.fullmatch(pattern, text):
            raise argparse.ArgumentTypeError(f"{what}不合法：{text!r}（只允许 {pattern}）")
        return text
    return check


def memory_size(text: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,5})([MG])", text.upper())
    if not match:
        raise argparse.ArgumentTypeError(f"内存大小写成 512M 或 8G 这样：{text!r}")
    return int(match[1]) * {"M": 1024 ** 2, "G": 1024 ** 3}[match[2]]


def env_assignment(text: str) -> tuple[str, str]:
    match = re.fullmatch(ENV_ASSIGNMENT, text, re.DOTALL)
    if not match:
        raise argparse.ArgumentTypeError("--env 要写成 KEY=VALUE，KEY 只能是字母、数字、下划线")    # 不回显：里面可能是密钥
    return match[1], match[2]


def pull_path(text: str) -> str:
    """只查写法；绝对路径在不在允许的范围里，要等知道仓在哪才能判断（wanted_items）。"""
    path = PurePosixPath(text)
    if not text or ".." in path.parts or not text.isprintable():
        raise argparse.ArgumentTypeError(f"--pull 的路径不能是空的，不能有 .. 或控制字符：{text!r}")
    return str(path)


def exit_status(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,3}", text) or not 1 <= int(text) <= 255:
        raise argparse.ArgumentTypeError(f"退出码要在 1–255 之间：{text!r}")
    return int(text)


def knob(name: str, default: str, parse: Callable):
    raw = os.environ.get(name) or default
    try:
        return parse(raw)
    except argparse.ArgumentTypeError as err:
        raise ToolError(f"环境变量 {name}：{err}") from err


def worker_host() -> str:
    return knob("WORKER_RUN_HOST", "win-worker", matching(HOST_NAME, "主机名"))


def budget_bytes() -> int:
    return knob("WORKER_RUN_BUDGET", "16G", memory_size)


def current_session_id() -> Optional[str]:
    raw = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not raw:
        return None
    if not re.fullmatch(SESSION_ID, raw):
        say("CLAUDE_CODE_SESSION_ID 的格式不对，任务不记会话号")
        return None
    return raw


def mac_timezone() -> str:
    return os.environ.get("TZ") or os.readlink("/etc/localtime").split("/zoneinfo/")[-1]


def show_size(size: float) -> str:
    return f"{size / 1024 ** 3:.3g}G" if size >= 1024 ** 3 else f"{size / 1024 ** 2:.0f}M"


# ───────────────────────── 本机目录 ─────────────────────────

def cache_dir() -> Path:
    path = Path(os.environ.get("WORKER_RUN_CACHE") or Path.home() / ".cache" / "worker-run")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def local_dir(job_id: str) -> Path:
    path = cache_dir() / job_id
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def read_local(job_id: str, name: str) -> Optional[dict]:
    path = cache_dir() / job_id / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def write_local(job_id: str, name: str, record: dict) -> None:
    """写好再换上去：同时跟随同一个任务的别的进程，不会读到写了一半的。"""
    path = local_dir(job_id) / name
    draft = path.with_name(f"{name}.{os.getpid()}.partial")
    draft.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    draft.replace(path)


@contextlib.contextmanager
def follower_mark(job_id: str):
    """登记「本进程正在跟随它」。靠文件锁判死活：进程怎么死锁都会放掉，不会留下旧 pid。"""
    path = local_dir(job_id) / f"follower-{os.getpid()}"
    with path.open("w") as mark:
        fcntl.flock(mark, fcntl.LOCK_EX)
        try:
            yield
        finally:
            path.unlink()


def is_locked(path: Path) -> bool:
    try:
        with path.open() as mark:
            fcntl.flock(mark, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:           # 列目录之后它刚好退出
        return False
    return False


def client_pid(job_id: str) -> Optional[int]:
    """还活着的跟随者里最晚开始的那个。"""
    marks = [path for path in (cache_dir() / job_id).glob("follower-*") if re.fullmatch(r"follower-[1-9][0-9]*", path.name)]
    alive = sorted((path.stat().st_mtime, int(path.name.split("-")[1])) for path in marks if is_locked(path))
    return alive[-1][1] if alive else None


# ───────────────────────── SSH ─────────────────────────

def ssh_options(lane: str = "cm") -> list[str]:
    """lane 不同就是两条独立的连接。status 自己一条：大文件上传占满主连接时，排在它后面的 status 会等到超时。
    探活放宽到 90 秒，也是因为上传时回应会排队，太紧会把传到一半的 push 断掉，而 push 不能续传。"""
    options = {
        "BatchMode": "yes", "ConnectTimeout": 8, "ServerAliveInterval": 15, "ServerAliveCountMax": 6, "Compression": "yes",
        "ForwardAgent": "no", "ForwardX11": "no", "ClearAllForwardings": "yes",
        "ControlMaster": "auto", "ControlPersist": 60, "ControlPath": cache_dir() / f"{lane}-%C",
    }
    return [part for name, value in options.items() for part in ("-o", f"{name}={value}")]


def ssh_argv(command: str, lane: str = "cm") -> list[str]:
    return ["ssh", "-T", *ssh_options(lane), worker_host(), command]


def retire_connection(lane: str) -> None:
    """主连接可能已经死了（工作机重启、换网络），让后来的会话另建一条。用 stop 不用 exit：万一它只是慢，别的会话正在上面传东西。"""
    subprocess.run(["ssh", *ssh_options(lane), "-O", "stop", worker_host()], capture_output=True, check=False)


# 下面起 ssh 的几处都带 cwd="/"：谁先连上，谁就在后台变成主连接，工作目录会钉住当时那棵工作树，之后那棵树删不掉

def ensure_master() -> None:
    """用一条短命令把主连接建好、转入后台。不然长会话自己就是主连接，它一被杀，别的进程正复用着的会话全断。"""
    done = subprocess.run(ssh_argv("true"), stdin=subprocess.DEVNULL, capture_output=True, start_new_session=True, cwd="/", check=False)
    unwrap_reply(done.returncode, '{"ok": {}}', done.stderr.decode(errors="replace"))


def payload(action: str, fields: dict) -> bytes:
    request = json.dumps({"action": action, **fields}, ensure_ascii=False).encode()
    return b"%d\n%s%s\n" % (len(REMOTE_SOURCE), REMOTE_SOURCE, request)


def unwrap_reply(exit_code: int, reply_line: str, errors: str) -> dict:
    """255 是 ssh 自己的失败；远端程序只会返回 0（办不成的原因在回复里）或因为没料到的异常返回 1。"""
    last_error = (errors.strip().splitlines() or ["没有更多信息"])[-1]
    if exit_code == 255:
        raise Unreachable(f"连不上工作机 {worker_host()}：{last_error}")
    if exit_code != 0:
        raise ToolError(f"工作机那边出错：\n{errors.strip()}")
    try:
        reply = json.loads(reply_line)
    except ValueError as err:
        raise ToolError(f"工作机的回复读不懂：{reply_line[:200]!r}") from err
    if "ok" in reply:
        return reply["ok"]
    raise {"locked": VaultLocked, "busy": Unavailable, "failed": ToolError}[reply["kind"]](reply["error"])


def call(action: str, *, timeout: float = QUICK_TIMEOUT_SEC, lane: str = "cm", **fields) -> dict:
    """问一句答一句的动作。ssh 放进自己的会话：Ctrl-C 不会连带杀掉别的进程也在用的主连接。"""
    try:
        done = subprocess.run(ssh_argv(REMOTE_COMMAND, lane), input=payload(action, fields), capture_output=True, timeout=timeout,
                              start_new_session=True, cwd="/", check=False)
    except subprocess.TimeoutExpired:
        retire_connection(lane)
        raise Unreachable(f"工作机 {worker_host()} {timeout:.0f} 秒没有回应") from None
    return unwrap_reply(done.returncode, done.stdout.decode(), done.stderr.decode(errors="replace"))


def stream(action: str, sink: Callable[[bytes], object], *, command: str = REMOTE_COMMAND, **fields) -> dict:
    """标准输出一块块交给 sink，返回标准错误末行的回复。标准输入要一直开着：远端靠它读到 EOF 知道这边走了。"""
    ensure_master()
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(ssh_argv(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                                   start_new_session=True, cwd="/")
        try:
            with contextlib.suppress(BrokenPipeError):       # ssh 没连上就退了；原因看下面的退出码
                process.stdin.write(payload(action, fields))
                process.stdin.flush()
            for chunk in iter(lambda: os.read(process.stdout.fileno(), 65536), b""):
                sink(chunk)
            process.wait()
        finally:
            process.kill()
            process.wait()
            process.stdout.close()
            with contextlib.suppress(BrokenPipeError):       # 缓冲里还有没写出去的请求
                process.stdin.close()
        errors.seek(0)
        error_text = errors.read().decode(errors="replace")
    return unwrap_reply(process.returncode, (error_text.strip().splitlines() or [""])[-1], error_text)


# ───────────────────────── 加密盘 ─────────────────────────

def open_vault() -> str:
    """钥匙由 security 直接流进 ssh 的标准输入，不经过本进程，也不进任何命令行、环境变量和报错。返回远端的报错。"""
    key_reader = subprocess.Popen(["security", "find-generic-password", "-a", KEYCHAIN_ACCOUNT, "-s", KEYCHAIN_SERVICE, "-w"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        opened = subprocess.run(ssh_argv(OPEN_VAULT_COMMAND), stdin=key_reader.stdout, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, start_new_session=True, cwd="/", timeout=UNLOCK_TIMEOUT_SEC, check=False)
    except subprocess.TimeoutExpired:
        raise Unavailable(f"解锁等了 {UNLOCK_TIMEOUT_SEC} 秒没有结果：Mac 的钥匙串可能在等人点允许") from None
    finally:
        key_reader.stdout.close()
        key_reader.kill()                                   # 正常早就退了；ssh 先断的话它可能还停在弹窗上，下面的 wait 会一直等
    if key_reader.wait() != 0:
        raise Unavailable(f"Mac 钥匙串里取不到 {KEYCHAIN_SERVICE}，解不开加密盘")
    return opened.stderr.decode(errors="replace").strip()


def unlock() -> bool:
    """返回这次有没有真的解锁（本来就开着是 False）。两个 run 同时来解锁时，后到的那次 open 会失败，所以只看最后的状态。"""
    state = call("mount")["state"]
    if state == "unlocked":
        return False
    if state != "locked":
        raise Unavailable(f"加密盘状态不对，解不开：{state}")
    problem = open_vault()
    state = call("mount")["state"]
    if state != "unlocked":
        raise Unavailable(f"加密盘解锁失败（{state}）：{problem}")
    return True


def with_vault(ask: Callable[[], dict]) -> dict:
    try:
        return ask()
    except VaultLocked:
        say("加密盘上着锁，自动解锁")
        unlock()
    return ask()


# ───────────────────────── 代码 ─────────────────────────

class Code(NamedTuple):
    sha: str                       # 要检出的内容；可能是只存在于临时目录的快照
    base_sha: str                  # Mac 对象库里真有的那个提交，工作机上的 HEAD
    git_env: dict[str, str]
    branch: str = ""               # refs/heads/…；空 = HEAD 是游离的
    refs: dict[str, str] = {}      # 工作机上要建的同名引用（当前分支、主干）
    origin_head: str = ""          # refs/remotes/origin/HEAD 指向谁
    files_sha: str = ""            # 仓外文件和 --send 的文件，单独一棵树


def clean_git_env() -> dict[str, str]:
    """git hook 里 GIT_DIR / GIT_INDEX_FILE 都设着，带着它们会认错仓、改到别人的索引。"""
    return {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}


def git_argv(top: Path) -> list[str]:
    """关掉仓里的 hook：push 会触发 pre-push 门，写索引会触发 post-index-change，这里都不该跑。"""
    return ["git", "-C", str(top), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]


def git(top: Path, *argv: str, env: Optional[dict[str, str]] = None, stdin_text: str = "") -> str:
    done = subprocess.run([*git_argv(top), *argv], env=env or clean_git_env(), input=os.fsencode(stdin_text), capture_output=True,
                          check=False)                    # 不用文本模式：它会把文件名里的回车改成换行（Finder 的 Icon 文件名就带回车）
    if done.returncode != 0:
        raise ToolError(f"git {argv[0]} 失败：{done.stderr.decode(errors='replace').strip()}")
    return os.fsdecode(done.stdout)


def git_path(top: Path, *what: str) -> Path:
    return Path(git(top, "rev-parse", "--path-format=absolute", *what).strip())


def locate_repo(directory: Path, name: Optional[str]) -> tuple[Path, str]:
    try:
        top = git_path(directory, "--show-toplevel")
    except ToolError as err:
        if "not a git repository" not in str(err):
            raise
        raise ToolError(f"{directory.resolve()} 不在 git 仓里。代码是靠 git 送过去的：先 cd 到项目里，或者用 --repo 指一个") from None
    common = git_path(top, "--git-common-dir")          # 在 worktree 里也取主仓的名字，同一个仓的工作树共用一个 bare 仓
    folder = unicodedata.normalize("NFC", common.parent.name if common.name == ".git" else common.stem)
    chosen = unicodedata.normalize("NFC", name) if name else re.sub(r"[^\w.-]+", "-", folder).lstrip(".-")[:64]
    if not re.fullmatch(REPO_NAME, chosen):
        raise ToolError(f"仓名 {chosen!r} 不能直接用（只能有字母、数字、下划线、点、横线），用 --name 给一个")
    return top, chosen


def locate_places(top: Path, repo: str, cwd: Path) -> planning.Places:
    home = Path.home()
    if not re.fullmatch(HOME_PATH, str(home)):
        raise ToolError(f"家目录 {home} 不是 /Users/<用户名> 的样子，工作机上摆不出同样的路径")
    is_in_cache = home / ".cache" in top.parents        # 那边的 ~/.cache 是同仓共用的，检出放进去会留到下一个任务
    checkout = top if (home in top.parents and not is_in_cache) or planning.TEMP in top.parents else home / repo
    if checkout != top:
        say(f"仓不在家目录（~/.cache 不算）或 /private/tmp 下，工作机上放在 {checkout}")
    listing = git(top, "worktree", "list", "--porcelain").splitlines()
    worktrees = tuple(Path(line[len("worktree "):]) for line in listing if line.startswith("worktree "))
    return planning.Places(home, top, cwd, checkout, worktrees)


def describe_head(top: Path) -> dict:
    """当前分支、主干（origin/HEAD 指向的，通常是 main）和本地的同名分支，连同 origin/HEAD 本身。"""
    known = {}
    for line in git(top, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", "refs/heads", "refs/remotes/origin").splitlines():
        ref, sha, points_to = line.split(" ")
        known[ref] = (sha, points_to)
    origin = "refs/remotes/origin/"
    origin_head = known.get(f"{origin}HEAD", ("", ""))[1]
    guesses = [origin_head[len(origin):], "main", "master"]
    trunk = next((name for name in guesses if name and {origin + name, f"refs/heads/{name}"} & set(known)), "")
    branch = git(top, "rev-parse", "--symbolic-full-name", "HEAD").strip()
    refs = {ref: known[ref][0] for ref in (origin + trunk, f"refs/heads/{trunk}") if ref in known}
    return {"origin_head": origin_head, "refs": refs, "branch": branch if branch != "HEAD" else ""}


def refuse_old_history(top: Path, base_sha: str, refs: dict[str, str]) -> None:
    """仓里拦这种推送的 pre-push 门在这里不跑（见 git_argv），所以得自己看。"""
    published = [sha for ref, sha in refs.items() if ref.startswith("refs/remotes/")]
    if not published or git(top, "rev-parse", "--is-shallow-repository").strip() == "true":     # 浅克隆的断点看着也像根提交
        return
    for name, sha in {"要送的提交": base_sha, **refs}.items():
        roots = git(top, "rev-list", "--max-parents=0", sha, "--not", *published).split()
        if roots:
            raise ToolError(f"{name} 的历史里有 origin 主干没有的根提交 {roots[0][:10]}，多半是仓剪掉敏感内容之前的旧历史，不送。只在 Mac 上跑")


def snapshot_env(top: Path, scratch: Path) -> dict[str, str]:
    """索引用副本、新对象写进 scratch：真实仓里不会多出任何东西。"""
    (scratch / "objects").mkdir()
    real_index = git_path(top, "--git-path", "index")
    if real_index.exists():
        shutil.copy2(real_index, scratch / "index")     # 修改时间也要带上：git 靠它认出「和索引同一秒写的文件」要重新比内容
    env = {**clean_git_env(), "GIT_INDEX_FILE": str(scratch / "index"), "GIT_OBJECT_DIRECTORY": str(scratch / "objects"),
           "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(git_path(top, "--git-path", "objects")), "GIT_LITERAL_PATHSPECS": "1"}
    env.update({f"GIT_{role}_{field}": value for role in ("AUTHOR", "COMMITTER")
                for field, value in (("NAME", "worker-run"), ("EMAIL", "worker-run@localhost"))})
    return env


def snapshot_worktree(top: Path, base_sha: str, env: dict[str, str]) -> str:
    """把工作区现状做成 base_sha 之上的一个提交，返回它（工作区干净就是 base_sha 本身）。"""
    names = [name for name in git(top, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if name]
    held = {name: reason for name in names for reason in [planning.reason_to_hold(top, name)] if reason}
    sendable = [name for name in names if name not in held]
    git(top, "add", "--sparse", "-u", env=env)
    if sendable:
        git(top, "add", "--sparse", "--pathspec-from-file=-", "--pathspec-file-nul", env=env, stdin_text="\0".join(sendable))
        say(f"带上 {len(sendable)} 个未跟踪的源码文件：{summarize(sendable)}")
    for reason in sorted(set(held.values())):
        group = [name for name in held if held[name] == reason]
        way_out = "；真是代码就先 git add" if reason == "名字像密钥" else "；要带就加 --send"
        say(f"没送 {len(group)} 个未跟踪的文件（{reason}{way_out}）：{summarize(group)}")
    tree = git(top, "write-tree", env=env).strip()
    if tree == git(top, "rev-parse", f"{base_sha}^{{tree}}").strip():
        return base_sha
    return git(top, "commit-tree", tree, "-p", base_sha, "-m", "worker-run: uncommitted changes", env=env).strip()


def summarize(names: list[str]) -> str:
    return "、".join(map(printable, names[:8])) + (f" 等 {len(names)} 个" if len(names) > 8 else "")


def expand_sends(paths: list[Path], places: planning.Places) -> list[Path]:
    """--send 点名的文件；目录展开成里面的普通文件。名字像密钥的：直接点名就报错，目录里的跳过并说明。"""
    chosen, held = [], []
    for path in paths:
        if not path.exists() or places.on_worker(path) is None:
            raise ToolError(f"--send {path}：不存在，或者不在仓里、家目录、/private/tmp 下")
        if planning.looks_secret(places.below_root(path)) or planning.looks_secret(places.below_root(path.resolve())):
            raise ToolError(f"--send {path}：名字像密钥，任何方式都不送")
        members = [path] if path.is_file() else [member for member in sorted(path.rglob("*"))
                                                 if member.is_file() and not member.is_symlink() and ".git" not in member.parts]
        held += [str(member) for member in members if planning.looks_secret(places.below_root(member))]
        chosen += [member for member in members if not planning.looks_secret(places.below_root(member))]
    if held:
        say(f"--send 的目录里有 {len(held)} 个名字像密钥，没送：{summarize(held)}")
    total = sum(path.stat().st_size for path in chosen)
    if total > SEND_MAX_BYTES:
        raise ToolError(f"--send 合计 {show_size(total)}，超过上限 {show_size(SEND_MAX_BYTES)}")
    return chosen


def bundle_files(top: Path, files: list[Path], places: planning.Places, env: dict[str, str], scratch: Path) -> str:
    """把要落在绝对路径上的文件做成一个单独的提交：树里的路径就是工作机上的绝对路径去掉开头的 /。没有文件返回空串。"""
    if not files:
        return ""
    if any("\n" in str(path) for path in files):
        raise ToolError("要送的文件名里有换行，送不了")
    blobs = git(top, "hash-object", "-w", "--no-filters", "--stdin-paths", env=env, stdin_text="".join(f"{path}\n" for path in files))
    entries = "".join(f"100{'755' if os.access(path, os.X_OK) else '644'} {blob}\t{places.on_worker(path)[1:]}\0"
                      for path, blob in zip(files, blobs.split()))
    env = {**env, "GIT_INDEX_FILE": str(scratch / "files-index")}
    git(top, "update-index", "-z", "--index-info", env=env, stdin_text=entries)
    return git(top, "commit-tree", git(top, "write-tree", env=env).strip(), "-m", "worker-run: files", env=env).strip()


def upload_size(top: Path, code: Code, known: list[str]) -> int:
    """大约要传多少字节（对象在本地的压缩后大小）。known 是工作机上已有的提交；本地没有的那些不算数。"""
    found = git(top, "cat-file", "--batch-check=%(objecttype)", stdin_text="".join(f"{sha}\n" for sha in known)).split("\n")
    exclude = [sha for sha, kind in zip(known, found) if kind == "commit"]
    wanted = [sha for sha in (code.sha, code.files_sha, *code.refs.values()) if sha]
    return int(git(top, "rev-list", "--objects", "--disk-usage", *wanted, *(["--not", *exclude] if exclude else []), env=code.git_env))


@contextlib.contextmanager
def scratch_folder():
    """临时索引和临时对象放这里。脱手的推送还要读它，那时由推送自己删（有 ABANDONED 就是交给它了）。"""
    folder = Path(tempfile.mkdtemp(prefix="worker-run-"))
    try:
        yield folder
    finally:
        if not (folder / ABANDONED).exists():
            with contextlib.suppress(FileNotFoundError):        # 脱手的推送刚好传完，它自己在删
                shutil.rmtree(folder)


def run_push(push: list[str], env: dict[str, str], scratch: Path, may_outlive: bool) -> str:
    """返回报错，空串 = 成功。may_outlive：被打断时让 git push 自己在后台传完，下次只传增量。不然大仓每次都传到一半被抢先，
    永远传不完。它自己一个会话、不接本进程的输入输出，本进程和调用方怎么死都不影响它。"""
    then_clean_up = f'"$@"; code=$?; [ ! -e "$0/{ABANDONED}" ] || rm -rf "$0"; exit $code'
    with (scratch / "push.log").open("w+", encoding="utf-8") as log:
        process = subprocess.Popen(["/bin/sh", "-c", then_clean_up, str(scratch), *push], env=env, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=log, start_new_session=True)
        try:
            exit_code = process.wait()
        except Interrupted:
            if may_outlive:
                (scratch / ABANDONED).touch()
                say("代码在后台继续传完，下次同一个仓只传增量")
            else:
                os.killpg(process.pid, signal.SIGTERM)
            raise
        log.seek(0)
        return "" if exit_code == 0 else log.read().strip() or f"退出码 {exit_code}"


def push_code(top: Path, code: Code, repo: str, job_id: str, known: list[str], scratch: Path, may_outlive: bool) -> None:
    size = upload_size(top, code, known)
    if size > ANNOUNCE_UPLOAD_BYTES:
        say(f"要传约 {show_size(size)}，按 1MB/s 算约 {max(1, round(size / UPLOAD_BYTES_PER_SEC / 60))} 分钟")
    named = {"code": code.sha, "files": code.files_sha}
    named.update({f"trunk{index}": sha for index, sha in enumerate(dict.fromkeys(code.refs.values())) if sha != code.sha})
    push = [*git_argv(top), "push", "--quiet", "--no-follow-tags", "--no-signed", "--recurse-submodules=no",
            f"{worker_host()}:{remote_side.REPOS}/{repo}.git"]
    refspecs = [f"{sha}:{remote_side.JOB_REFS}{job_id}/{name}" for name, sha in named.items() if sha]
    env = {**code.git_env, "GIT_SSH_COMMAND": shlex.join(["ssh", *ssh_options()])}
    ensure_master()                      # 别让 git 在仓里建主连接
    problem = run_push([*push, *refspecs], env, scratch, may_outlive)
    if problem:
        call("mount")                    # 还断着的话在这里变成 Unreachable，按「没开始」处理
        say("推送没成，再推一次")          # 除了断线，浅克隆第一次推也会这样：断点是新的时，git 一次收不下几个引用，要一个一个推
        problem = next(filter(None, (run_push([*push, refspec], env, scratch, may_outlive) for refspec in refspecs)), "")
    if problem:
        raise ToolError(f"git push 失败：{problem}")


# ───────────────────────── 跟随与收尾 ─────────────────────────

class LogReceiver:
    """远端先给准备阶段的日志，再给一个 NUL，然后是任务自己的输出。前一段进标准错误，后一段才进标准输出，不掺在一起。"""

    def __init__(self, prepare_log: BinaryIO, output_log: BinaryIO):
        self.prepare_log, self.output_log = prepare_log, output_log
        self.is_split = False

    def offsets(self) -> list[int]:
        return [self.prepare_log.tell(), self.output_log.tell()]

    def restart(self) -> None:
        """每次（重）连，远端都会重新给一次分隔符。"""
        self.is_split = False

    def __call__(self, chunk: bytes) -> None:
        if not self.is_split:
            head, separator, chunk = chunk.partition(b"\0")
            self.prepare_log.write(head)
            sys.stderr.buffer.write(head)
            sys.stderr.buffer.flush()
            self.is_split = bool(separator)
        self.output_log.write(chunk)
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()


def follow_until_end(job_id: str, receiver: LogReceiver) -> dict:
    """断线就从断点续上；工作机回来以后任务还在就接着跟。连续 RECONNECT_MAX_SEC 连不上才放弃。"""
    down_since = None
    while True:
        receiver.restart()
        began, had = time.monotonic(), receiver.offsets()
        try:
            return with_vault(lambda: stream("follow", receiver, id=job_id, offsets=had, once=False))
        except Unreachable as err:
            now = time.monotonic()
            has_been_through = receiver.is_split or receiver.offsets() != had or now - began >= STEADY_SEC
            if down_since is None or has_been_through:      # 通过就重新算：网络时好时坏、每次只连几十秒的，不能累加成「一直连不上」
                down_since = now
                say(f"{err}。任务不受影响，正在重连")
            if now - down_since >= RECONNECT_MAX_SEC:
                raise
            time.sleep(POLL_SEC)


def describe_outcome(outcome: dict) -> str:
    if outcome["reason"] == "memory":
        return f"被内存上限杀掉（上限 {show_size(outcome['mem_bytes'])}），退出码 {outcome['exit_code']}。加大 --mem 再跑"
    if outcome["reason"] == "cancelled":
        return "已被取消"
    if outcome["reason"] == "exited":
        return f"跑完了，退出码 {outcome['exit_code']}"
    return f"被 {outcome['reason']} 杀掉，退出码 {outcome['exit_code']}"


def describe_not_started(outcome: dict) -> str:
    causes = {"memory": "准备阶段（检出 / 装依赖 / --setup）超过了内存上限，加大 --mem 再跑", "cancelled": "准备阶段被取消",
              "lost": "准备阶段工作机重启过，或者服务被别人停掉", "exited": "准备阶段失败，原因见上面"}
    return f"主命令没有开始：{causes.get(outcome['reason'], outcome['reason'])}"


def may_write(path: Path, root: Path) -> bool:
    """本机现成的符号链接不能把它带到目标外面（工作树里的 node_modules 常常是一条链接），也不能落进任何 .git（Mac 的盘不分大小写）。"""
    real = path.resolve()
    return (path == root or planning.is_within(real, root.resolve())) and ".git" not in map(str.lower, real.parts)


def unpack(archive_file: BinaryIO, items: list[dict], max_bytes: int) -> int:
    """归档里的名字是「第几项/相对路径」，放到哪只由本机记录的 items 决定。只写普通文件和目录，返回跳过的个数。
    归档是工作机给的，不能信：该在那边查过的大小、路径，这里都再查一遍。"""
    skipped = total_bytes = 0
    with tarfile.open(fileobj=archive_file, mode="r|gz") as archive:
        for member in archive:
            index, *parts = PurePosixPath(member.name).parts or [""]
            if not re.fullmatch(r"[0-9]+", index) or int(index) >= len(items) or ".." in parts:
                raise ToolError(f"取回的归档里有越界路径，已停止：{member.name!r}")
            total_bytes += member.size
            if total_bytes > max_bytes:
                raise ToolError(f"取回的归档解开后超过上限 {show_size(max_bytes)}，已停止")
            item = items[int(index)]
            root = Path(item["to"])
            path = root.joinpath(*parts)
            if not (member.isdir() or member.isreg()) or not may_write(path, root):
                skipped += 1
            elif member.isdir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                write_member(archive.extractfile(member), path, member.mode, item["is_append"])
    return skipped


def write_member(content: BinaryIO, path: Path, mode: int, is_append: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab" if is_append else "wb") as output:
        shutil.copyfileobj(content, output)
    path.chmod(0o755 if mode & 0o100 else 0o644)


def pull_results(job_id: str, record: dict, items: list[dict], began_ns: int) -> int:
    """返回跳过了几个。有一样没取回来就抛 ToolError；取得回来的照样落地。取过的从 record 里划掉：>> 的结果取两遍会接两遍。
    自动取回的只要主命令开始之后写过的：没动过的取回来，会盖掉这期间 Mac 上改的。"""
    max_bytes = record["pull_max_mb"] * 1024 ** 2
    asked = [{"path": item["path"], "is_required": item["is_required"], "since_ns": 0 if item["is_required"] else began_ns}
             for item in items]
    with tempfile.TemporaryFile() as archive_file:
        reply = with_vault(lambda: stream("pull", archive_file.write, command=REMOTE_COMMAND_AS_JOB, id=job_id, repo=record["repo"],
                                          home=str(Path.home()), items=asked, max_bytes=max_bytes))
        archive_file.seek(0)
        skipped = unpack(archive_file, items, max_bytes)
    record["fetched"] += [item["path"] for item in items]
    record["items"] = [item for item in record["items"] if item["path"] not in record["fetched"]]
    write_local(job_id, "job.json", record)
    if skipped:
        say(f"取回时跳过 {skipped} 个（符号链接、特殊文件、.git 里的东西）")
    if reply["count"]:
        say(f"结果已取回：{summarize([item['to'] for item in items if Path(item['to']).exists()])}")
    if reply["missing"]:
        raise ToolError(f"工作机上没有这些路径：{'、'.join(reply['missing'])}")
    return skipped


def report_leftovers(job_id: str, record: dict, changes: Optional[dict]) -> bool:
    """任务在检出里写了、又没取回的文件：列出来，返回 True 表示现场要留着。文件名是任务定的，打印前去掉控制字符。"""
    if changes is None:
        say("没算出来任务改过哪些文件（收尾超时），现场先留着")
        return True
    _, top, _, checkout = map(Path, record["places"])
    fetched = [Path(path) for path in record["fetched"]]
    left = [name for name in changes["names"] if not any(planning.is_within(checkout / name, path) for path in fetched)]
    is_partial = changes["count"] > len(changes["names"])
    if not left and is_partial:
        say(f"任务改过 {changes['count']} 个文件，只记下了前 {len(changes['names'])} 个，其余的取回来没有说不准，现场先留着")
    if not left:
        return is_partial
    groups = collections.Counter(name.split("/")[0] + ("/" if "/" in name else "") for name in left)
    listed = [printable(name) + (f"（{count} 个）" if name.endswith("/") else "") for name, count in groups.items()]
    example = shlex.quote(printable(str(top / left[0].split("/")[0])))
    say(f"任务在检出里新建或改过、还没取回的：{summarize(listed)}。现场留着，要取就 {attach_hint(job_id)} --pull {example}")
    return True


def printable(name: str) -> str:
    return "".join(char if char.isprintable() else "?" for char in name)


def discard_remote(job_id: str) -> None:
    try:
        call("discard", timeout=CLEANUP_TIMEOUT_SEC, id=job_id)
    except (Unavailable, ToolError) as err:
        say(f"工作机上的现场没清掉（{err}），过期后会自动清")


def final_exit(outcome: dict, fail_exit: int) -> tuple[int, str]:
    """（退出码, 给人看的结论）"""
    exit_code, summary = outcome["exit_code"], describe_outcome(outcome)
    if exit_code in (DEFAULT_FAIL_EXIT, fail_exit):
        return EXIT_TOOL, f"{summary}。这个数字只用来表示「没有开始」，改报 {EXIT_TOOL}"
    return exit_code, summary


def close_job(job_id: str, outcome: dict, extra_items: list[dict]) -> int:
    """取结果、记下结论、清理工作机，返回退出码。"""
    if outcome["state"] == "missing":
        raise JobMissing(f"工作机上没有任务 {job_id}（可能已经清掉了）")
    if outcome["state"] == "lost":
        raise ToolError(f"任务 {job_id} 中断了，没有退出码：工作机重启过，或者服务被别人停掉。日志只到断掉为止")
    if outcome["state"] == "not_started":
        summary = describe_not_started(outcome)
        write_local(job_id, "exit.json", {"exit_code": DEFAULT_FAIL_EXIT, "summary": summary})
        discard_remote(job_id)
        raise NotStarted(summary)
    record = read_local(job_id, "job.json")
    exit_code, summary = final_exit(outcome, record["fail_exit"])
    say(f"[{record['label']}] {summary}。日志：{local_dir(job_id) / 'output.log'}")
    asked_now = {item["path"] for item in extra_items}
    unfetched = drop_covered([item for item in record["items"] if item["path"] not in asked_now], extra_items)
    skipped = 0
    for items in filter(None, (extra_items, unfetched)):        # 只取点名的话，上次没取成的会在下面连同现场一起删掉
        try:
            skipped += pull_results(job_id, record, items, outcome["began_ns"])
        except ToolError as err:
            say(f"结果没取全：{err}。现场还在，可以改 --pull / --pull-max-mb 后 {attach_hint(job_id)}")
            return exit_code or EXIT_TOOL
    write_local(job_id, "exit.json", {"exit_code": exit_code, "summary": summary})
    has_leftovers = report_leftovers(job_id, record, outcome["changes"])
    if exit_code == 0 and not (record["keep"] or has_leftovers or skipped):
        discard_remote(job_id)
    return exit_code


def follow_to_end(job_id: str, extra_items: list[dict]) -> int:
    """跟到结束，收尾，返回退出码。几个进程可能同时在跟随：日志各写各的，收尾排队来，后到的照先到的结论返回，不再取一遍结果。"""
    folder = local_dir(job_id)
    partials = {name: folder / f"{name}.{os.getpid()}.partial" for name in ("prepare.log", "output.log")}
    try:
        with partials["prepare.log"].open("wb", buffering=0) as prepare_log, partials["output.log"].open("wb", buffering=0) as output_log:
            receiver = LogReceiver(prepare_log, output_log)
            outcome = follow_until_end(job_id, receiver)
            _, shown_bytes = receiver.offsets()
        with (folder / "closing.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if outcome["state"] != "missing":           # 工作机上已经清掉的，本机这份日志就是唯一的一份，不能换
                for name, partial in partials.items():
                    partial.replace(folder / name)
            ended = read_local(job_id, "exit.json")
            if ended is None or extra_items:
                return close_job(job_id, outcome, extra_items)
    finally:
        for partial in partials.values():
            partial.unlink(missing_ok=True)
    show_log(folder / "output.log", sys.stdout.buffer, shown_bytes)
    return conclude(ended, "另一个跟随它的进程已经收过尾")


def show_log(path: Path, target: BinaryIO, offset: int = 0) -> None:
    with path.open("rb") as log:
        log.seek(offset)
        shutil.copyfileobj(log, target)
    target.flush()


def conclude(ended: dict, source: str) -> int:
    """exit.json 里的结论 → 退出码。那里的 75 只可能是「没有开始」，见 final_exit。"""
    if ended["exit_code"] == DEFAULT_FAIL_EXIT:
        raise NotStarted(ended["summary"])
    say(f"{ended['summary']}（{source}）")
    return ended["exit_code"]


def attach_hint(job_id: str) -> str:
    return f"python3 {Path(__file__).resolve()} attach {job_id}"


def stay_with(job_id: str, extra_items: list[dict], cancel_on_interrupt: bool) -> int:
    """任务已经在工作机上之后的一切。主命令可能开始过，就不许再返回「没有开始」那个退出码，否则调用方会在本机重跑一遍。"""
    try:
        with follower_mark(job_id):
            return follow_to_end(job_id, extra_items)
    except (Interrupted, BrokenPipeError):
        if cancel_on_interrupt:
            ignore_signals()
            say(f"被打断，顺手取消任务 {job_id}")
            cancel_quietly(job_id)
        else:
            say(f"停止跟随，任务不受影响。接着看：{attach_hint(job_id)}  取消：把 attach 换成 cancel")
        raise
    except NotStarted:
        raise
    except Unavailable as err:
        raise ToolError(f"{err}。任务可能还在跑，也可能跑完了、只是结果没取回来；连上之后 {attach_hint(job_id)}") from err


def ignore_signals() -> None:
    """收拾现场的时候不许再被打断。"""
    for signum in SIGNALS:
        signal.signal(signum, signal.SIG_IGN)


def cancel_quietly(job_id: str) -> None:
    try:
        call("cancel", id=job_id)
    except (Unavailable, ToolError) as err:
        say(f"没取消成（{err}）")


# ───────────────────────── 子命令 ─────────────────────────

def new_job_id() -> str:
    """用 UTC：排队的先后按任务号比，调用方带着别的 TZ 也不能乱。"""
    return f"{datetime.datetime.now(datetime.timezone.utc):%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def submit_when_admitted(request: dict, wait_max: float) -> None:
    start = time.monotonic()
    last_report = None
    while True:
        refusal = with_vault(lambda: call("submit", **request))["refused"]
        if refusal is None:
            return
        waited = time.monotonic() - start
        if waited >= wait_max:
            raise Unavailable(f"等了 {waited:.0f} 秒（上限 {wait_max:.0f}）没等到准入：{refusal}")
        if last_report is None or waited - last_report >= REPORT_SEC:
            say(f"[{request['label']}] 等准入 {waited:.0f} 秒：{refusal}")
            last_report = waited
        time.sleep(min(POLL_SEC, wait_max - waited))


def withdraw(job_id: str, repo: str, patience_sec: float, *, keep_started: bool) -> Optional[bool]:
    """收掉工作机上关于这个任务的一切：排队登记、引用、已经起来的任务（keep_started 时不动它）。
    返回它是不是起来了、还留着；问不到是 None。"""
    deadline = time.monotonic() + patience_sec
    while True:
        try:
            return call("withdraw", timeout=patience_sec, id=job_id, repo=repo, keep_started=keep_started)["is_started"]
        except VaultLocked:                 # 上着锁就不可能有任务
            return False
        except Unreachable as err:
            if time.monotonic() + POLL_SEC > deadline:
                say(f"没能确认撤回：{err}")
                return None
        except (Unavailable, ToolError) as err:
            say(f"没能确认撤回：{err}")
            return None
        time.sleep(POLL_SEC)


@contextlib.contextmanager
def withdrawn_on_failure(job_id: str, repo: str):
    """被打断：不留下在跑的任务和排队登记。提交失败：撤回；要是只断了回信、任务已经起来了，就当提交成功，往下走。
    问不清楚就不能说「没有开始」。"""
    try:
        yield
    except (Interrupted, BrokenPipeError):          # 标准输出断了 = 没人知道任务号，任务留着也没人管
        ignore_signals()
        withdraw(job_id, repo, WITHDRAW_INTERRUPTED_SEC, keep_started=False)
        shutil.rmtree(cache_dir() / job_id)
        raise
    except (Unavailable, ToolError) as err:
        is_started = withdraw(job_id, repo, WITHDRAW_SEC, keep_started=True)
        if is_started is None:
            raise ToolError(f"{err}。不确定任务有没有起来，连上之后 {attach_hint(job_id)}") from err
        if not is_started:
            shutil.rmtree(cache_dir() / job_id)
            raise
        say(f"{err}。不过任务已经起来了")


def stdin_has_content() -> bool:
    """任务的标准输入是空的，所以调用方喂了东西就跑不对。套接字（Claude Code 起的命令）只在真有数据时算：它一直开着，等不到头。"""
    facts = os.fstat(0)
    if stat.S_ISREG(facts.st_mode):
        return facts.st_size > os.lseek(0, 0, os.SEEK_CUR)
    if not (stat.S_ISFIFO(facts.st_mode) or stat.S_ISSOCK(facts.st_mode)):
        return False
    waiting = array.array("i", [0])
    fcntl.ioctl(0, termios.FIONREAD, waiting)
    is_at_end = waiting[0] == 0 and bool(select.select([0], [], [], 0)[0])
    return waiting[0] > 0 or (stat.S_ISFIFO(facts.st_mode) and not is_at_end)


def read_code(args, top: Path, scratch: Path) -> Code:
    base_sha = git(top, "rev-parse", "--verify", "--end-of-options", f"{args.ref or 'HEAD'}^{{commit}}").strip()
    env = snapshot_env(top, scratch)
    head = describe_head(top)
    if args.ref:
        head["branch"] = ""
    if head["branch"]:
        head["refs"][head["branch"]] = base_sha
    refuse_old_history(top, base_sha, head["refs"])
    is_clean = args.ref or args.no_dirty
    return Code(sha=base_sha if is_clean else snapshot_worktree(top, base_sha, env), base_sha=base_sha, git_env=env, **head)


def survey_command(args, command: list[str], places: planning.Places, code: Code, sent: list[Path]) -> planning.Survey:
    names = [name for name in git(places.top, "ls-tree", "-r", "-z", "--name-only", code.sha, env=code.git_env).split("\0") if name]
    survey = planning.Survey(places, names, sent, args.send)
    survey.examine(command, dict(args.env))
    if places.cwd_on_worker() is None:
        survey.note(f"当前目录 {places.cwd} 在工作机上没有，命令改从家目录起")
    if "-" in command:
        survey.note("参数里有单独的 -，通常表示读标准输入，而任务那边的标准输入是空的")
    lfs_files = git(places.top, "ls-files", ":(top,attr:filter=lfs)").splitlines()
    submodules = [line for line in git(places.top, "ls-files", "--stage").splitlines() if line.startswith("160000 ")]
    if lfs_files or submodules:
        survey.note(f"仓里有 {len(lfs_files)} 个 LFS 文件、{len(submodules)} 个子模块，工作机上只有指针，没有内容")
    return survey


def plan_job(args, command: list[str], places: planning.Places, code: Code, survey: planning.Survey) -> dict:
    """沙箱里那一段（worker_run_inside.py）要的东西。"""
    language = os.environ.get("LANG", "")
    return {
        "home": str(places.home), "checkout": str(places.checkout), "cwd": places.cwd_on_worker() or str(places.home),
        "sha": code.sha, "base_sha": code.base_sha, "branch": code.branch, "refs": code.refs, "origin_head": code.origin_head,
        "files_sha": code.files_sha, "folders": survey.folders(), "bin_dirs": [places.on_worker(path) for path in survey.bin_dirs],
        "python3": "" if args.no_env else planning.python3_version(),
        "pythons": [] if args.no_env else survey.environment_specs(), "nodes": [] if args.no_env else survey.node_specs(),
        "setup": args.setup, "env": dict(args.env), "command": command, "keep": args.keep,
        "lang": language if language in ("C.UTF-8", "en_US.UTF-8") else "C.UTF-8", "tz": mac_timezone(),
    }


def wanted_items(pulls: list[str], pull_to: Optional[Path], places: planning.Places, job_id: str) -> list[dict]:
    """--pull 点名的。相对路径从命令的工作目录算，默认放进本机的任务目录；绝对路径默认放回原处。"""
    items = []
    for text in pulls:
        path = planning.absolute(text, places.cwd)
        worker_path = path and places.on_worker(path)
        if worker_path is None:
            raise ToolError(f"--pull {text}：只能取仓里、家目录或 /private/tmp 下的东西")
        is_absolute = os.path.isabs(text)
        if pull_to:
            target = pull_to.resolve() / (path.name if is_absolute else text)
        else:
            target = path if is_absolute else cache_dir() / job_id / "pull" / text
        if any(item["to"] == str(target) and item["path"] != worker_path for item in items):
            raise ToolError(f"--pull 点名的两样东西都会放到 {target}，后一份会盖掉前一份：分两次取，或者写成相对路径")
        items.append({"path": worker_path, "to": str(target), "is_required": True, "is_append": False})
    return items


def drop_covered(automatic: list[dict], named: list[dict]) -> list[dict]:
    """命令里写明的输出会自动取回；--pull 已经要放到同一个位置的，不再取第二遍。"""
    kept = []
    for item in automatic:
        if not any(planning.is_within(Path(item["to"]), Path(other["to"])) for other in named):
            kept.append(item)
        elif item["is_append"]:         # 本机那份没送过去，工作机上只有新写的
            raise ToolError(f"{item['to']} 在命令里是接着写（>>），会自动接到本机那份后面；--pull 再点名它，本机原有的内容会被盖掉。"
                            "去掉这个 --pull，或者写成相对路径")
    return kept


def announce_plan(plan: dict, survey: planning.Survey, is_strict: bool) -> None:
    """看不准的地方：--strict 就拒绝，平时只提醒。"""
    if survey.problems and is_strict:
        raise ToolError("\n  ".join(["--strict：和在本机跑可能不一样，不派", *survey.problems]))
    for problem in survey.problems:
        say(f"注意：{problem}")
    if survey.scripts:
        say(f"顺带送 {len(survey.scripts)} 个仓外脚本：{summarize([str(path) for path in survey.scripts])}")
    skipped = [package for spec in plan["pythons"] for package in spec["skipped"]]
    if skipped:
        say(f"有 {len(skipped)} 个 Python 包不装：{summarize(skipped)}")


def cmd_run(args) -> int:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise ToolError("run 后面要跟 -- <命令…>")
    if stdin_has_content():
        raise ToolError("标准输入里有内容（管道或 heredoc），送不到任务那边。写成脚本文件再派，命令里点名的脚本会自动送；确实没用就加 < /dev/null")
    budget = budget_bytes()
    if args.mem > budget:           # 永远等不到：--strict 的调用方看到 75 会以为是暂时的，再来试
        raise (ToolError if args.strict else Unavailable)(f"--mem {show_size(args.mem)} 超过工作机的内存预算 {show_size(budget)}")
    top, repo = locate_repo(args.repo, args.name)
    places = locate_places(top, repo, Path.cwd())
    args.send = [planning.absolute(text, places.cwd) or Path(text) for text in args.send]
    job_id = new_job_id()
    label = args.label or re.sub(r"[^\w.-]", "", Path(command[0]).name)[:60] or "job"
    items = wanted_items(args.pull, args.pull_to, places, job_id)
    with scratch_folder() as scratch:
        code = read_code(args, top, scratch)
        sent = expand_sends(args.send, places)
        survey = survey_command(args, command, places, code, sent)
        code = code._replace(files_sha=bundle_files(top, [*sent, *survey.scripts], places, code.git_env, scratch))
        plan = plan_job(args, command, places, code, survey)
        announce_plan(plan, survey, args.strict)
        items += drop_covered([{"path": places.on_worker(path), "to": str(path), "is_required": False, "is_append": is_append}
                               for path, is_append in survey.outputs.items()], items)
        trunks = {f"trunk{index}": sha for index, sha in enumerate(code.refs.values())}
        request = {"id": job_id, "repo": repo, "label": label, "home": plan["home"], "mem_bytes": args.mem, "budget_bytes": budget,
                   "gpu": args.gpu, "session_id": current_session_id(), "plan": {**plan, "id": job_id, "repo": repo},
                   "inside": INSIDE_SOURCE,
                   "known": {"base": code.base_sha, **trunks}}
        ready = with_vault(lambda: call("prepare", timeout=CLEANUP_TIMEOUT_SEC, repo=repo, keep_days=KEEP_DAYS))
        push_code(top, code, repo, job_id, ready["known"], scratch, may_outlive=args.strict)
    record = {"id": job_id, "repo": repo, "label": label, "places": [str(place) for place in places[:4]], "items": items,
              "fetched": [], "pull_max_mb": args.pull_max_mb, "keep": args.keep, "fail_exit": args.fail_exit}
    write_local(job_id, "job.json", record)
    with withdrawn_on_failure(job_id, repo):
        submit_when_admitted(request, args.wait_max)
    with withdrawn_on_failure(job_id, repo):        # 说出任务号之前被打断，也不能把它留在那边
        say(f"[{label}] 任务 {job_id} 已在工作机上跑（内存上限 {show_size(args.mem)}，代码 {code.base_sha[:10]}"
            f"{'，带未提交的改动' if code.sha != code.base_sha else ''}）")
        if args.detach:
            say(f"不跟随。看结果：{attach_hint(job_id)}")
            print(job_id, flush=True)
            return 0
    return stay_with(job_id, [], args.cancel_on_interrupt)


def replay_ended(job_id: str) -> Optional[dict]:
    """已经收过尾的任务：日志和退出码在本机，不用再连工作机。"""
    ended = read_local(job_id, "exit.json")
    if ended is not None:
        show_log(local_dir(job_id) / "prepare.log", sys.stderr.buffer)
        show_log(local_dir(job_id) / "output.log", sys.stdout.buffer)
    return ended


def cmd_attach(args) -> int:
    ended = None if args.pull or args.pull_max_mb else replay_ended(args.job)
    if ended is not None:
        return conclude(ended, "之前已经收尾，这是本机存的日志")
    record = read_local(args.job, "job.json")
    if record is None:
        raise ToolError(f"这台 Mac 上没有任务 {args.job} 的记录")
    if args.pull_max_mb:
        write_local(args.job, "job.json", {**record, "pull_max_mb": args.pull_max_mb})
    places = planning.Places(*map(Path, record["places"]), worktrees=())
    return stay_with(args.job, wanted_items(args.pull, args.pull_to, places, args.job), args.cancel_on_interrupt)


def cmd_logs(args) -> int:
    if replay_ended(args.job) is None:
        with open(os.devnull, "wb", buffering=0) as nowhere:
            receiver = LogReceiver(nowhere, nowhere)
            outcome = with_vault(lambda: stream("follow", receiver, id=args.job, offsets=[0, 0], once=True))
        if outcome["state"] == "missing":
            raise JobMissing(f"工作机上没有任务 {args.job}")
    return 0


def cmd_cancel(args) -> int:
    call("cancel", id=args.job)
    say(f"已停掉 {args.job}")
    return 0


def cmd_list(_args) -> int:
    jobs = with_vault(lambda: call("list"))["jobs"]
    for job in jobs:
        state = {"preparing": "准备中", "running": "在跑", "lost": "中断", "not_started": "没开始", "broken": "记录坏了"}.get(job["state"])
        state = state or f"退出 {job['exit_code']}"
        print(f"{job['id']}  {state:<6}  {show_size(job['mem_bytes']):>5}  {job['repo']}  [{job['label']}]")
    if not jobs:
        print("工作机上没有留着的任务")
    return 0


def cmd_gc(args) -> int:
    reply = with_vault(lambda: call("gc", timeout=CLEANUP_TIMEOUT_SEC, days=args.days))
    print(f"清掉 {len(reply['expired'])} 个任务{'：' + ' '.join(reply['expired']) if reply['expired'] else ''}")
    for problem in reply["broken"]:
        print(f"没清掉  {problem}")
    return 0


def cmd_unlock(_args) -> int:
    print("已解锁，/work 可用" if unlock() else "本来就是解锁状态")
    return 0


def cmd_lock(_args) -> int:
    print("本来就是上锁状态" if call("lock", idle_sec=0)["already"] else "已上锁")
    return 0


def cmd_bootstrap(_args) -> int:
    def show(chunk: bytes) -> None:
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()

    with_vault(lambda: stream("bootstrap", show, source=REMOTE_SOURCE.decode()))
    say("工作机准备好了")
    return 0


def collect_status() -> dict:
    """字段定义见文件头。"""
    budget = budget_bytes()
    try:
        reading = call("status", timeout=STATUS_TIMEOUT_SEC, lane="st")
    except (Unavailable, ToolError) as err:
        is_reachable = not isinstance(err, Unreachable)
        absent = dict.fromkeys(("cores", "cpu_percent", "memory", "gpu", "disk"))
        return {"reachable": is_reachable, "error": str(err).splitlines()[-1], "vault": "unknown" if is_reachable else None,
                **absent, "budget_bytes": budget, "tasks": []}
    tasks = [{**task, "client_pid": client_pid(task["id"])} for task in reading.pop("tasks")]
    return {"reachable": True, **reading, "budget_bytes": budget, "tasks": tasks}


def show_status(status: dict) -> None:
    if status["error"]:
        print(f"工作机：{status['error']}")
    if status["memory"] is None:
        return
    memory, gpu, disk = status["memory"], status["gpu"], status["disk"]
    vault = {"unlocked": "已解锁", "locked": "已上锁", "unknown": "状态不明"}[status["vault"]]
    print(f"加密盘：{vault}" + (f"，/work 剩 {show_size(disk['free_bytes'])}" if disk else ""))
    print(f"内存 {show_size(memory['used_bytes'])} / {show_size(memory['total_bytes'])} · CPU {status['cpu_percent']}%"
          f"（{status['cores']} 线程）· 显存 "
          + (f"{show_size(gpu['used_bytes'])} / {show_size(gpu['total_bytes'])}" if gpu else "读不到"))
    promised = sum(task["mem_limit_bytes"] for task in status["tasks"])
    print(f"在跑 {len(status['tasks'])} 个任务，占预算 {show_size(promised)} / {show_size(status['budget_bytes'])}")
    for task in status["tasks"]:
        print(f"  {task['id']}  [{task['label']}] {task['repo']}  上限 {show_size(task['mem_limit_bytes'])}"
              f"{'  显卡' if task['gpu'] else ''}  已跑 {datetime.timedelta(seconds=task['elapsed_sec'])}")


def cmd_status(args) -> int:
    status = collect_status()
    if args.json:
        print(json.dumps(status, ensure_ascii=False))
        return 0
    show_status(status)
    return 0 if status["reachable"] else DEFAULT_FAIL_EXIT


# ───────────────────────── 入口 ─────────────────────────

class Parser(argparse.ArgumentParser):
    def error(self, message: str):
        """argparse 默认退 2，会和任务自己的退出码混在一起。"""
        self.print_usage(sys.stderr)
        self.exit(EXIT_TOOL, f"{self.prog}: {message}\n")


def add_follow_options(parser: argparse.ArgumentParser, default_max_mb: Optional[int]) -> None:
    parser.add_argument("--cancel-on-interrupt", action="store_true")
    parser.add_argument("--pull", action="append", default=[], type=pull_path, metavar="路径")
    parser.add_argument("--pull-to", type=Path, metavar="目录")
    parser.add_argument("--pull-max-mb", type=int, default=default_max_mb, metavar="MB")


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(description="把吃内存的任务派到工作机上跑（说明见文件头）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--repo", type=Path, default=Path("."), metavar="目录")
    run.add_argument("--name", type=matching(REPO_NAME, "仓名"), metavar="仓名")
    run.add_argument("--ref", metavar="提交")
    run.add_argument("--no-dirty", action="store_true")
    run.add_argument("--mem", type=memory_size, default="8G", metavar="8G")
    run.add_argument("--gpu", action="store_true")
    run.add_argument("--label", type=matching(LABEL, "标签"), metavar="名字")
    run.add_argument("--env", action="append", default=[], type=env_assignment, metavar="KEY=VALUE")
    run.add_argument("--send", action="append", default=[], metavar="路径")
    run.add_argument("--no-env", action="store_true")
    run.add_argument("--setup", metavar="命令")
    run.add_argument("--strict", action="store_true")
    add_follow_options(run, default_max_mb=200)
    run.add_argument("--keep", action="store_true")
    run.add_argument("--detach", action="store_true")
    run.add_argument("--wait-max", type=float, default=600, metavar="秒")
    run.add_argument("--fail-exit", type=exit_status, default=DEFAULT_FAIL_EXIT, metavar="N")
    run.add_argument("command", nargs=argparse.REMAINDER, metavar="-- 命令…")
    for name in ("attach", "logs", "cancel"):
        sub.add_parser(name).add_argument("job", type=matching(JOB_ID, "任务号"), metavar="任务号")
    add_follow_options(sub.choices["attach"], default_max_mb=None)
    sub.add_parser("gc").add_argument("--days", type=float, default=KEEP_DAYS, metavar="天数")
    sub.add_parser("status").add_argument("--json", action="store_true")
    for name in ("list", "unlock", "lock", "bootstrap"):
        sub.add_parser(name)
    return parser


def raise_interrupted(signum: int, _frame) -> None:
    raise Interrupted(signum)


def watch_parent() -> None:
    """调用者被 kill -9 时不会有信号过来，只有父进程号会变。当成收到了 SIGTERM。"""
    parent = os.getppid()

    def poll() -> None:
        while os.getppid() == parent:
            time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=poll, daemon=True).start()


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    for signum in SIGNALS:
        signal.signal(signum, raise_interrupted)
    if getattr(args, "strict", False) or getattr(args, "cancel_on_interrupt", False):
        watch_parent()
    commands = {"run": cmd_run, "attach": cmd_attach, "logs": cmd_logs, "cancel": cmd_cancel, "list": cmd_list, "gc": cmd_gc,
                "status": cmd_status, "unlock": cmd_unlock, "lock": cmd_lock, "bootstrap": cmd_bootstrap}
    try:
        return commands[args.cmd](args)
    except Interrupted as err:
        return 128 + err.signum
    except Unavailable as err:
        say(str(err))
        return getattr(args, "fail_exit", DEFAULT_FAIL_EXIT)
    except ToolError as err:
        say(str(err))
        return EXIT_TOOL
    except BrokenPipeError:                                  # 接了 | head 之类，读的一方先走了
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())       # 否则解释器退出刷缓冲时还会再报一次
        return 128 + signal.SIGPIPE
    except Exception:  # noqa: BLE001 — 顶层 handler：解释器默认退 1，会被当成任务自己的退出码
        traceback.print_exc()
        return EXIT_TOOL


if __name__ == "__main__":
    sys.exit(main())
