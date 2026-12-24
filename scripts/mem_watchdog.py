#!/usr/bin/env python3
"""内存看门狗：盯住所有 Claude 会话拉起的进程，谁涨过头就杀谁。纯标准库，/usr/bin/python3（3.9）可跑。

为什么要在外面看着：macOS 没法给进程设内存上限（ulimit -v / -d 与 setrlimit(RLIMIT_AS / DATA / RSS) 都直接失败），而一个失控的
  Python 进程能在一两分钟里涨到十几 GB，把整机压死。任务起来之前的提醒和闸门管不到跑起来以后的事。

量什么：phys_footprint（libproc 的 proc_pid_rusage），不是 RSS。被压缩和换出去的页不算进 RSS，出事的进程 RSS 看着正常、
  footprint 已经是内存条的两倍。读数和表都走 ctypes，一次子进程都不起：机器颠簸时 fork 一个 ps 本身就可能卡住。

谁可以杀（安全边界）：claude 进程的后代，减去下面几种。claude 自己拉起的 MCP server 这类长驻子进程也是后代，同样可杀；
  常驻的看门狗由 launchd 拉起，不在集合里；从会话里手工跑时它认出自己并排除。
  · 所有 claude 进程。只看可执行文件是谁，不看命令行：文件名是 claude / claude.exe（VSCode 扩展的 native-binary/claude、npm 装的
    bin/claude.exe），或路径形如 …/claude/versions/<版本号>（原生安装器，文件名就是版本号）。`python3 ~/.claude/x.py`、带
    `--project claude` 的命令都不是 claude。会话跑着时扩展自动更新会删掉旧目录，路径就取不到了，这时退回内核记的可执行文件短名；
    不退回的话，它会突然变成「不是 claude」。
  · 任何一个 claude 的祖先，不只是最外层那个：跑 `claude -p` 的脚本既是外层会话的后代，又是内层会话的祖先，杀它等于杀内层会话。
    两者之间隔着别的用户的进程（sudo、login）也算：那种进程读不到详情，但 ppid 和短名读得到，只用来连父子关系。
  · 真实可执行文件在 /Applications、/System/Applications 或本用户的 ~/Applications 下某个 .app 包里的：可能是用户正开着、有未保存内容
    的窗口。它是一道边界：经它开出来的整棵子树（IDE 终端里用户手工跑的东西）都不可杀，子树里的 claude 仍单独认，
    它的后代照常可杀。只有这三个目录，别处的 .app 照杀（测试拉起的无头浏览器装在 ~/Library/Caches 下）。
    见过一次就按（pid，启动时间）记住，直到它退出：运行中的应用包被拖进废纸篓，内核报的路径立刻跟着变，被删掉就只剩短名。
    例外：路径经过应用包的 Contents/Developer/ 的不受保护，那是 Xcode 的工具链目录，/usr/bin/python3、git、clang、swiftc 的真身都在
    里面。保护的目的是不杀有未保存内容的图形应用，命令行工具链不是；而用系统自带的 Python 跑的脚本一样会失控。
  · 取不到可执行文件路径的（刚退出，或文件已被删）。
  启动时间早于父进程的不算它的孩子（扫描途中父 pid 被复用）；只在往下找后代时这么判，护 claude 的祖先和护应用的子树时不判，都偏向不杀。
  孤儿：曾被直接看到是 claude 后代的进程，父进程退出、被 launchd 收养后仍然可杀，这是有意的——后台起的失控脚本在外壳退出后正是
    这种形态。按（pid，启动时间）记，pid 复用不会误认。从没直接看到过的 launchd 子进程一律不算，哪怕它和已知后代同一个进程组。
    `nohup … &` 的外壳只活十几毫秒，一轮一次的扫描看不到，所以订阅 claude 和它所有后代的 fork 事件，一 fork 就去看一眼生了谁。

什么时候杀：
  R1 单进程 footprint 超过 MEM_WATCHDOG_CAP_GB → 杀它。
  R2 默认关，设了 MEM_WATCHDOG_CRIT_FLOOR_GB 才开：压力等级为 4（危急）→ 杀集合里最大的一个，前提是不小于这个下限；任何一次击杀后
     冷却 MEM_WATCHDOG_COOLDOWN 秒再考虑下一个（内存释放要时间，不等会连着错杀）。等级 2（警告）不杀。
     默认关是因为危急说的是整机，不说明是谁造成的：集合里最大的那个可能只是正常任务。
  杀法：下手前重扫一遍，复查目标 → 记录落盘 → 再扫一遍，按同一套条件再查一次（读命令行和写盘在内存危急时会很慢）→ 目标和它的后代
    先 SIGTERM，最多等 3 秒 → 重扫，第三次复查，还活着的 SIGKILL。每个信号发出前还要单独重读那个进程。兄弟进程不动，也不按进程组杀
    （MCP server 的组长是 VSCode）。
  放弃：哪次复查发现目标自己变成了 claude / 受保护的程序、后代里有了 claude、或上层变成了受保护应用，这次击杀就整个停下，剩下的信号
    都不发，记录标上 aborted。只是某个后代不能碰（变成了 claude 或它的祖先、是受保护应用或在它身后、取不到路径）就只跳过它，其余照杀。

子命令：
  run                常驻，每 MEM_WATCHDOG_TICK 秒一轮
  once [--kill] [--dry-run] [--top N]   只跑一轮，读数、可杀集合里最大的 N 个、会杀谁，以 JSON 打到 stdout。
                     默认不发信号；带 --kill 才真杀，此时 --dry-run 或 MEM_WATCHDOG_DRY_RUN=1 任一个仍能拦住
  status             常驻在不在跑、最近的击杀、阈值、此刻占用前几名。阈值按跑 status 的这个终端的环境变量算，常驻进程自己用的看它日志里的「开始」

击杀记录：$MEM_WATCHDOG_DIR/kills.jsonl，一行一条，发信号之前落盘（hooks/mem_kill_notice.sh 在命令结束的瞬间就来读，晚写它就看不到）。
  落盘之后才放弃的，再追加一条同 id、带 aborted 的，以后一条为准（read_kills 已经合并好）。
  文件只对本人可读：命令行里可能带密钥。只追加、不轮转也不清空：通知 hook 的游标记的是字节位置，清空后新记录会被漏报。

压力变化：$MEM_WATCHDOG_DIR/pressure.log，等级变了才记一行「时间 旧等级 新等级 空闲百分比」，用来事后算这台机器有多久处于警告级。
  只有常驻进程写。旧等级是 - 表示常驻刚启动：前一段到哪儿结束不知道，别把停机那段算进去。

旋钮（环境变量）：MEM_WATCHDOG_TICK（2）· MEM_WATCHDOG_CAP_GB（8）· MEM_WATCHDOG_COOLDOWN（10）·
  MEM_WATCHDOG_CRIT_FLOOR_GB（没设 = R2 关；设了 = R2 开，值是下限，0 = 开着且不设下限）·
  MEM_WATCHDOG_DRY_RUN（1 = 照常判定和记录，不发信号、不弹通知）· MEM_WATCHDOG_DIR（~/.cache/mem-watchdog）·
  MEM_WATCHDOG_ONLY_CLAUDE_PID（只管这一个 claude 的后代；真杀的测试靠它不碰别的会话）·
  MEM_WATCHDOG_FAKE_FILE（测试注入：假数据文件，形状见 FakeSystem；这个模式下绝不碰真进程）。
  值不合法就报错退出，不回落默认：把 DRY_RUN=true 当成「没开空跑」会真杀。DRY_RUN、CRIT_FLOOR_GB、ONLY_CLAUDE_PID、FAKE_FILE、DIR
  设了但为空也算不合法（空串当「没设」分别意味着真杀、R2 悄悄关着、管全部会话、碰真进程、写进常驻进程的状态目录）。
  TICK、CAP_GB、COOLDOWN 设成空串等于没设，用默认值。

已知限制：
  · 常驻进程起来之前（或重启期间）就已经成了孤儿的进程不管。once / status 是单次扫描，同样看不到它们。
  · 机器负载高时孤儿偶尔会漏记（负载 10 左右实测 179 次漏 2 次）：外壳 fork 完几乎立刻退出，赶不上在它退出前看一眼。漏了只是不杀，
    不会错杀。
  · Safari 的真身在系统的 Cryptexes 卷里，不在那三个目录下，所以不受保护；用 open 打开的本来就不是会话的后代，不受影响。
  · 以 `node cli.js` 形式跑的旧版 CLI 不认（可执行文件是 node）。它在最外层时名下的进程不受管；它是某个原生 claude 的后代时，
    它和它名下的进程跟普通后代一样可杀。
  · 可执行文件名形如 7.7.7、路径又取不到的非 claude 程序会被认成 claude。
  · 重扫后不重读占用：读数之后已经降下来的目标照样会杀。
  · 「重读身份 → 发信号」之间仍有极短的空档，系统不提供原子操作。每个信号之前的重读只看那个进程自己，看不出它刚成了 claude 的祖先、
    或刚落到应用身后：那要整表扫描才知道，而从最后一次扫描到发完信号平时有几毫秒，机器颠簸时更久。
    落在这段里才冒出来的 claude，它的祖先照样会收到信号。
  · claude 起过的 tmux server，之后用户在里面开的窗格一直可杀，直到看门狗重启。
  · 应用包里的无界面用法（Blender、LibreOffice、无头 Chrome）吃满内存也不管，从应用包里的命令行工具拉起的子进程同样不管。
  · 应用是看到过它在那三个目录里才认的：看门狗起来（或重启）之前就已经被挪走的认不出，会被当成普通进程；已经被删掉的取不到路径，
    自己不杀，但挡不住它的子进程。once 是单次扫描，同样如此。
  · 应用包里的启动器 exec 到包外的程序后，仍按受保护应用算：它和它的子树都不管。
  · 应用包里的命令行代理（装在某个 .app 里的 CLI）拉起的整棵子树不管。
  · 别的用户的进程读不到启动时间，经过它们的父子关系只能部分校验。
  · claude → sudo -u 本用户 → worker：worker 不会单独进可杀集合（父进程是别的用户的），但它的上层目标被杀时会跟着收信号。
  · `server & exec claude`：exec 不换 pid，之前起的 server 就成了 claude 的孩子，因此可杀。
  · 系统时钟往回拨过：真孩子会显得比父进程老，从而不受管。
  · 一次扫描内 pid 被复用可能误判父子。macOS 按顺序分配 pid，实际几乎不会发生。
  · 击杀过程持续抛错（扫不了表、发信号被拒）时：每轮重记一条、重发 SIGTERM，但到不了 SIGKILL，记录文件一直涨；这些记录不带 aborted，
    通知 hook 会当成真杀报给会话。
  · claude 进程自己不受管。它内嵌的 grep / find 也是同一个可执行文件，一并放过。
  · R1 看单个进程：一群各占 2G 的 worker 谁都不超上限，R2 默认又关着，合起来把内存吃满也没人管。要管就设
    MEM_WATCHDOG_CRIT_FLOOR_GB（比如 1）打开 R2，系统危急时从最大的杀起，一次一个。常驻进程看不到终端里 export 的值，要写进它的 plist 的
    EnvironmentVariables 再重新加载；重跑安装脚本会重写 plist，加的那项就没了，R2 又关上。
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import json
import logging
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict
from itertools import chain
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Set, Tuple

from heavy_slot import PRESSURE_CRITICAL, SlotError, knob, now_iso

log = logging.getLogger("mem-watchdog")

GB = 1024 ** 3
GRACE_SEC = 3.0
GRACE_POLL_SEC = 0.1
REPEAT_FAILURE_LOG_SEC = 600  # 同一个故障每轮都在，日志只隔这么久记一次，否则几天就把盘写满
NOTIFY_TIMEOUT_SEC = 10
LOCK_WAIT_SEC = 3
COMMAND_MAX = 400
FAKE_ENV = "MEM_WATCHDOG_FAKE_FILE"
GONE = "目标在发信号之前就退出了"
RULES = {"R1": "单进程内存超过上限", "R2": "系统内存危急，占用最大的先杀"}

Identity = Tuple[int, int]    # (pid, 启动时间)：单靠 pid 会在复用后认错人


class StartError(Exception):
    """起不来、也不该起：消息给人看，退出码 2。"""


# ───────────────────────── 配置 ─────────────────────────

def _positive_knob(name: str, default: float) -> float:
    value = knob(name, default)
    if value <= 0:
        raise StartError(f"{name}={value:g} 必须大于 0")
    return value


def _env_flag(name: str) -> bool:
    raw = os.environ.get(name)
    if raw not in (None, "0", "1"):
        raise StartError(f"{name}={raw!r} 只认 0 / 1")
    return raw == "1"


def _env_path(name: str) -> Optional[Path]:
    raw = os.environ.get(name)
    if raw == "":
        raise StartError(f"{name} 设成了空串")
    return None if raw is None else Path(raw)


def _env_pid(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    if raw is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise StartError(f"{name}={raw!r} 不是进程号")
    return int(raw)


def _env_crit_floor_bytes() -> Optional[float]:
    name = "MEM_WATCHDOG_CRIT_FLOOR_GB"
    raw = os.environ.get(name)
    if raw == "":       # knob 把空串当没设，在这里就是 R2 悄悄关着
        raise StartError(f"{name} 设成了空串：要关 R2 就别设它")
    return None if raw is None else knob(name, 0) * GB      # 走到这里一定设了，默认值 0 用不上


class Config(NamedTuple):
    tick_sec: float
    cap_bytes: float
    crit_floor_bytes: Optional[float]       # None = R2 关；0 是开着、不设下限
    cooldown_sec: float
    dry_run: bool
    only_claude_pid: Optional[int]

    @classmethod
    def from_env(cls, dry_run: bool = False) -> "Config":
        return cls(tick_sec=_positive_knob("MEM_WATCHDOG_TICK", 2),
                   cap_bytes=_positive_knob("MEM_WATCHDOG_CAP_GB", 8) * GB,
                   crit_floor_bytes=_env_crit_floor_bytes(),
                   cooldown_sec=knob("MEM_WATCHDOG_COOLDOWN", 10),
                   dry_run=_env_flag("MEM_WATCHDOG_DRY_RUN") or dry_run,
                   only_claude_pid=_env_pid("MEM_WATCHDOG_ONLY_CLAUDE_PID"))

    def describe_thresholds(self) -> str:
        crit_rule = "关" if self.crit_floor_bytes is None else f"开，下限 {self.crit_floor_bytes / GB:g}G"
        return f"单进程上限 {self.cap_bytes / GB:g}G，R2（系统危急时杀最大的）{crit_rule}"


def state_dir() -> Path:
    path = _env_path("MEM_WATCHDOG_DIR") or Path.home() / ".cache" / "mem-watchdog"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def open_kills_for_append(directory: Path) -> int:
    return os.open(directory / "kills.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)


# ───────────────────────── 进程表与读数 ─────────────────────────

class Process(NamedTuple):
    pid: int
    ppid: int
    started: int     # 微秒
    exe: str         # 真实可执行文件的绝对路径；取不到路径时是内核记的短名（不带斜杠）
    link_only: bool = False     # 别的用户的进程：只有 ppid 和短名可信（启动时间记 0），只用来连父子关系

    @property
    def identity(self) -> Identity:
        return (self.pid, self.started)


def is_claude(process: Process) -> bool:
    name = process.exe.rsplit("/", 1)[-1]
    if name in ("claude", "claude.exe"):
        return True
    return re.search(r"(^|/claude/versions/)\d+\.\d+\.\d+[^/]*$", process.exe) is not None


# realpath：内核给的是解析过链接的真实路径，家目录要是经链接过去的，不解析就永远对不上
APP_ROOTS = ("/Applications/", "/System/Applications/", os.path.realpath(os.path.expanduser("~/Applications")) + "/")
TOOLCHAIN_DIR = ".app/Contents/Developer/"


def is_protected_app(process: Process) -> bool:
    is_in_app = process.exe.startswith(APP_ROOTS) and ".app/" in process.exe
    return is_in_app and TOOLCHAIN_DIR not in process.exe


def is_child(child: Process, parent: Process) -> bool:
    """往下找后代时，谁是谁的孩子只在这里判：父进程对得上，且启动不比它早（比它早的是父 pid 被复用了）。
    别的用户的进程读不到启动时间，只看父进程。"""
    return child.ppid == parent.pid and (child.link_only or child.started >= parent.started)


def if_same(current: Optional[Process], process: Process) -> Optional[Process]:
    """现在占着这个 pid 的还是它，就给出现在的样子（可执行文件可能已经 exec 换掉了）；没了或换了主人是 None。"""
    return current if current is not None and current.identity == process.identity else None


class _BsdInfo(ctypes.Structure):
    """<sys/proc_info.h> 的 struct proc_bsdinfo。"""
    _fields_ = ([(name, ctypes.c_uint32) for name in
                 ("flags", "status", "xstatus", "pid", "ppid", "uid", "gid", "ruid", "rgid", "svuid", "svgid", "reserved")]
                + [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
                + [(name, ctypes.c_uint32) for name in ("nfiles", "pgid", "pjobc", "e_tdev", "e_tpgid")]
                + [("nice", ctypes.c_int32), ("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)])


class _BsdShortInfo(ctypes.Structure):
    """<sys/proc_info.h> 的 struct proc_bsdshortinfo。"""
    _fields_ = ([(name, ctypes.c_uint32) for name in ("pid", "ppid", "pgid", "status")]
                + [("comm", ctypes.c_char * 16)]
                + [(name, ctypes.c_uint32) for name in ("flags", "uid", "gid", "ruid", "rgid", "svuid", "svgid", "rfu")])


class _RusageV0(ctypes.Structure):
    """<sys/resource.h> 的 struct rusage_info_v0。"""
    _fields_ = ([("uuid", ctypes.c_uint8 * 16)]
                + [(name, ctypes.c_uint64) for name in
                   ("user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired_size",
                    "resident_size", "phys_footprint", "proc_start_abstime", "proc_exit_abstime")])


class LiveSystem:
    """真机。别的用户（含 root）的进程读不到详情，在表里只占一个 link_only 的位置，永远不会被杀。"""
    PROC_PIDTBSDINFO, PROC_PPID_ONLY, PROC_PIDT_SHORTBSDINFO = 3, 6, 13
    CTL_KERN, KERN_PROCARGS2 = 1, 49
    ARGS_BUFFER_BYTES = 1 << 20     # = kern.argmax；给小了内核直接报错或截掉开头
    MAX_PIDS = 16384

    def __init__(self) -> None:
        self._libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        self._libc = ctypes.CDLL(None, use_errno=True)
        self._fork_events = select.kqueue()

    def own_pid(self) -> int:
        return os.getpid()

    def process(self, pid: int) -> Optional[Process]:
        """None = 已退出（含僵尸），或不是本用户的进程。"""
        info = _BsdInfo()
        size = ctypes.sizeof(info)
        if self._libproc.proc_pidinfo(pid, self.PROC_PIDTBSDINFO, ctypes.c_uint64(0), ctypes.byref(info), size) != size:
            return None
        path = ctypes.create_string_buffer(4096)
        has_path = self._libproc.proc_pidpath(pid, path, len(path)) > 0
        exe = path.value if has_path else info.comm
        return Process(pid, info.ppid, info.start_sec * 1_000_000 + info.start_usec,
                       exe.decode(errors="replace"))

    def processes(self) -> Dict[int, Process]:
        pids = (ctypes.c_int * self.MAX_PIDS)()
        count = self._libproc.proc_listallpids(pids, ctypes.sizeof(pids))
        if count <= 0:
            raise OSError(ctypes.get_errno(), "proc_listallpids 失败")
        found = (self.process(pid) or self._link(pid) for pid in pids[:count])
        return {process.pid: process for process in found if process}

    def _link(self, pid: int) -> Optional[Process]:
        """读不到详情时只取父子关系。已退出的和僵尸这里也读不到。"""
        info = _BsdShortInfo()
        size = ctypes.sizeof(info)
        if self._libproc.proc_pidinfo(pid, self.PROC_PIDT_SHORTBSDINFO, ctypes.c_uint64(0), ctypes.byref(info), size) != size:
            return None
        return Process(pid, info.ppid, 0, info.comm.decode(errors="replace"), link_only=True)

    def children(self, pid: int) -> List[Process]:
        """只问内核「谁的父进程是它」，比整表扫描快几十倍；外壳 fork 完几毫秒就退出，整表扫描赶不上。"""
        pids = (ctypes.c_int * 1024)()
        size = self._libproc.proc_listpids(self.PROC_PPID_ONLY, pid, pids, ctypes.sizeof(pids))
        found = (self.process(child) for child in pids[:max(size, 0) // ctypes.sizeof(ctypes.c_int)])
        return [child for child in found if child]

    def footprint(self, process: Process) -> int:
        usage = _RusageV0()
        if self._libproc.proc_pid_rusage(process.pid, 0, ctypes.byref(usage)) != 0:
            raise ProcessLookupError(process.pid)
        return usage.phys_footprint

    def command(self, process: Process) -> str:
        size = ctypes.c_size_t(self.ARGS_BUFFER_BYTES)
        buffer = ctypes.create_string_buffer(size.value)
        mib = (ctypes.c_int * 3)(self.CTL_KERN, self.KERN_PROCARGS2, process.pid)
        if self._libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
            return process.exe      # 刚退出，参数读不到了
        raw = buffer.raw[:size.value]
        argc = int.from_bytes(raw[:4], sys.byteorder)
        _exe, _, padded_args = raw[4:].partition(b"\0")
        args = padded_args.lstrip(b"\0").split(b"\0")[:argc]     # 参数后面紧跟环境变量，多取会把密钥写进记录
        return b" ".join(args).decode(errors="replace")

    def _sysctl_int(self, name: str) -> int:
        value, size = ctypes.c_uint32(), ctypes.c_size_t(4)
        if self._libc.sysctlbyname(name.encode(), ctypes.byref(value), ctypes.byref(size), None, 0) != 0:
            raise OSError(ctypes.get_errno(), f"读不到 {name}")
        return value.value

    def pressure(self) -> Tuple[int, int]:
        """（压力等级 1 正常 / 2 警告 / 4 危急，空闲百分比）"""
        return self._sysctl_int("kern.memorystatus_vm_pressure_level"), self._sysctl_int("kern.memorystatus_level")

    def send_signal(self, pid: int, signum: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signum)

    def notify(self, title: str, message: str) -> None:
        # 放线程里：内存危急时 osascript 可能几秒都起不来，不能让它拖住下一轮
        threading.Thread(target=self._show_notification, args=(title, message)).start()

    @staticmethod
    def _show_notification(title: str, message: str) -> None:
        script = ["-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run"]
        try:
            subprocess.run(["osascript", *script, title, message], capture_output=True, timeout=NOTIFY_TIMEOUT_SEC, check=True)
        except (OSError, subprocess.SubprocessError):
            log.exception("通知没弹出来（击杀已完成，记录在 kills.jsonl）")

    def watch_forks(self, pids: Iterable[int]) -> None:
        """重复登记同一个 pid 无副作用；进程退出后内核自动注销。"""
        for pid in pids:
            event = select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_CLEAR, select.KQ_NOTE_FORK)
            with contextlib.suppress(ProcessLookupError):
                self._fork_events.control([event], 0, 0)

    def wakes(self, tick_sec: float) -> Iterator[Optional[List[int]]]:
        """到点醒来给 None；有进程 fork 了给出它们的 pid。"""
        next_tick = time.monotonic()
        while True:
            remaining = next_tick - time.monotonic()
            if remaining <= 0:
                next_tick = time.monotonic() + tick_sec
                yield None
            else:
                events = self._fork_events.control(None, 64, remaining)
                if events:
                    yield [event.ident for event in events]

    def clock(self) -> float:
        return time.monotonic()

    def pause(self, seconds: float) -> None:
        time.sleep(seconds)


class FakeSystem:
    """测试注入。文件是 {"frames": [帧…]}，常驻循环每次醒来吃一帧，吃完就退出；once / status 只看第一帧。

    帧：now（虚拟秒）· forked（有它就是 fork 醒来：哪些 pid 刚 fork 过）· pressure · free_pct · processes。
    进程：pid · ppid · started · exe · footprint_mb，可选 command（默认等于 exe）·
      vanished（表里有、读数时已经没了）· ignores_term（只有 SIGKILL 杀得死）· lingers（收了 SIGKILL 也还在表里：内存没放完）·
      born / gone（何时出现 / 消失）·
      link_only（别的用户的进程：只在整表扫描里出现）· listed_under（问这个 pid 的孩子时也把它列出来，模拟列名单后 pid 换了主人）·
      becomes（[时刻, {字段}]：到点起覆盖这些字段而身份不变，用来表达原地 exec 和读到撕裂的 ppid）。
    帧还可带 scan_fails（这一帧第几次扫表抛 OSError）· notify_fails（发通知抛 RuntimeError）· own_pid（看门狗自己是哪个 pid；
      不写就是一个不存在的，拿真实 pid 去比会偶尔撞上假数据里的）。
      born / gone 以这一帧里的扫表次数计时：2 = 第 2 次扫表就看得到变化，2.5 = 第 2 次扫表之后才变。pid 换主人 = 两条同 pid 的进程接力。
    信号和通知只追加到「假数据文件名.actions」，不碰真进程：假 pid 完全可能撞上真的。
    """

    def __init__(self, path: Path) -> None:
        self._frames = json.loads(path.read_text(encoding="utf-8"))["frames"]
        self._actions_path = path.with_name(path.name + ".actions")
        self._dead: Set[Identity] = set()
        self._load(self._frames[0])

    def _load(self, frame: dict) -> None:
        self._frame = frame
        self._now = float(frame.get("now", 0))
        self._moment = 0.5
        self._specs = {(spec["pid"], 0 if spec.get("link_only") else spec["started"]): spec for spec in frame["processes"]}

    def _record_action(self, **action) -> None:
        with open(self._actions_path, "a", encoding="utf-8") as actions:
            actions.write(json.dumps(action, ensure_ascii=False) + "\n")

    def _present(self) -> List[Process]:
        alive = [(identity, spec) for identity, spec in self._specs.items()
                 if identity not in self._dead and spec.get("born", 0) <= self._moment < spec.get("gone", sys.maxsize)]
        changed = [(identity, dict(spec, **spec["becomes"][1]) if "becomes" in spec and self._moment >= spec["becomes"][0] else spec)
                   for identity, spec in alive]
        return [Process(pid, spec["ppid"], started, spec["exe"], spec.get("link_only", False)) for (pid, started), spec in changed]

    def own_pid(self) -> int:
        return self._frame.get("own_pid", -1)

    def process(self, pid: int) -> Optional[Process]:
        return next((process for process in self._present() if process.pid == pid and not process.link_only), None)

    def processes(self) -> Dict[int, Process]:
        self._moment += 0.5
        if self._moment == self._frame.get("scan_fails"):
            raise OSError("假数据：进程表读不到")
        found = {process.pid: process for process in self._present()}
        self._moment += 0.5
        return found

    def children(self, pid: int) -> List[Process]:
        return [process for process in self._present()
                if not process.link_only and (process.ppid == pid or self._specs[process.identity].get("listed_under") == pid)]

    def footprint(self, process: Process) -> int:
        spec = self._specs[process.identity]
        if spec.get("vanished"):
            raise ProcessLookupError(process.pid)
        return int(spec["footprint_mb"] * 1024 ** 2)

    def command(self, process: Process) -> str:
        return self._specs[process.identity].get("command", process.exe)

    def pressure(self) -> Tuple[int, int]:
        if self._frame["pressure"] is None:
            raise OSError("假数据：压力读不到")
        return self._frame["pressure"], self._frame["free_pct"]

    def send_signal(self, pid: int, signum: int) -> None:
        self._record_action(signal=signal.Signals(signum).name, pid=pid)
        target = self.process(pid)
        spec = self._specs[target.identity] if target else {}
        is_fatal = not spec.get("lingers") if signum == signal.SIGKILL else not spec.get("ignores_term")
        if target and is_fatal:
            self._dead.add(target.identity)

    def notify(self, title: str, message: str) -> None:
        if self._frame.get("notify_fails"):
            raise RuntimeError("假数据：通知线程起不来")
        self._record_action(notify=title, message=message)

    def watch_forks(self, _pids: Iterable[int]) -> None:
        """fork 醒来由帧的 forked 字段指定。"""

    def wakes(self, _tick_sec: float) -> Iterator[Optional[List[int]]]:
        for frame in self._frames:
            self._load(frame)
            yield frame.get("forked")

    def clock(self) -> float:
        return self._now

    def pause(self, seconds: float) -> None:
        self._now += seconds


def open_system():
    fake_path = _env_path(FAKE_ENV)
    return LiveSystem() if fake_path is None else FakeSystem(fake_path)


def nearest_claude(pid: int) -> Optional[Process]:
    """顺着父进程链找最近的 claude；mem_kill_notice 用它认自己属于哪个会话，判据必须和看门狗同一份。"""
    system = LiveSystem()
    process = system.process(pid)
    lineage = chain([process], _parent_chain(system.process, process)) if process else ()
    return next((member for member in lineage if is_claude(member)), None)


# ───────────────────────── 判定与击杀 ─────────────────────────

class Reading(NamedTuple):
    footprint: int
    process: Process
    claude: Identity     # 属于哪个会话。读数时就记下：杀完重扫后，已退出的进程在归属表里查不到了


class Strike(NamedTuple):
    kill: dict                  # 击杀记录
    target: Process
    victims: List[Process]      # 目标和跟着它收信号的后代。发信号之前就记下：目标一死，后代改挂到 launchd 名下，再也找不回来


def short_command(command: str) -> str:
    """压成一行并截断。Claude 的 Bash 工具在真正的命令前面套了几百字的 shell 准备语句，不剥掉的话截断后只剩它。"""
    wrapper_end = command.find(" && eval ") if "/shell-snapshots/" in command else -1
    if wrapper_end != -1:
        command = command[wrapper_end + len(" && eval "):]
    one_line = " ".join(command.split())
    return one_line if len(one_line) <= COMMAND_MAX else one_line[:COMMAND_MAX] + "…"


def _parent_chain(read: Callable[[int], Optional[Process]], process: Process) -> Iterator[Process]:
    """read 按 pid 取进程：扫好的表用 table.get，现读用 system.process。"""
    seen = {process.pid}        # 可能成环：pid 0 的父进程是它自己，读的途中 pid 复用也会拼出环
    parent = read(process.ppid)
    while parent and parent.pid not in seen:
        seen.add(parent.pid)
        yield parent
        parent = read(parent.ppid)


def _by_parent(table: Dict[int, Process]) -> Dict[int, List[Process]]:
    children = defaultdict(list)
    for process in table.values():
        children[process.ppid].append(process)
    return children


class Watchdog:
    def __init__(self, config: Config, system, directory: Path) -> None:
        self.config = config
        self.system = system
        self.directory = directory
        self.table: Dict[int, Process] = {}
        self.claudes: Dict[int, Process] = {}
        self.killable: Dict[int, Process] = {}
        self.exempt: Dict[int, Process] = {}
        self._children: Dict[int, List[Process]] = {}             # 下面三个跟着 table 走，每次扫描只算一遍
        self._claude_ancestors: Set[int] = set()                  # 任何一个 claude 的祖先
        self._shielded: Set[int] = set()                          # 受保护应用和经它开出来的
        self._apps: Set[Identity] = set()                         # 见过是受保护应用的
        self._owners: Dict[Identity, Identity] = {}               # 直接看到过的后代 → 所属 claude
        self._struck: Set[Identity] = set()
        self._last_strike_at: Optional[float] = None
        self._is_pressure_readable = True
        self._logged_pressure: Optional[int] = None

    def observe(self) -> None:
        """扫一遍进程表，更新血缘和可杀集合。"""
        table = self.system.processes()
        claude_like = [process for process in table.values() if is_claude(process)]     # 别的用户名下的 claude 一样要护住它的祖先
        self.table, self._children = table, _by_parent(table)
        self.claudes = {process.pid: process for process in claude_like if not process.link_only}
        self._claude_ancestors = {ancestor.pid for claude in claude_like for ancestor in _parent_chain(table.get, claude)}
        identities = {process.identity for process in table.values()}
        self._struck &= identities
        self._apps &= identities
        self._shielded = self._find_shielded()
        owners = self._trace_owners()
        self._owners = {table[pid].identity: owner for pid, owner in owners.items()}
        descendants = [table[pid] for pid in owners]
        self.killable = {process.pid: process for process in descendants if self._refusal(process) is None}
        self.exempt = {process.pid: process for process in descendants if self._is_exempt(process) and not is_claude(process)}

    def _recognize_app(self, process: Process) -> bool:
        """它是不是受保护应用，认出来就记住：运行中的应用包被挪走或删掉后，内核报的路径跟着变，只看此刻的路径会突然认不出。"""
        if is_protected_app(process):
            self._apps.add(process.identity)
        return process.identity in self._apps

    def _is_exempt(self, process: Process) -> bool:
        has_path = process.exe.startswith("/")
        return not has_path or self._recognize_app(process)

    def _is_untouchable(self, process: Process) -> bool:
        return is_claude(process) or self._is_exempt(process)

    def _find_shielded(self) -> Set[int]:
        """受保护应用是边界：它和经它开出来的整棵子树都不可杀，到下一个 claude 为止。只看 ppid、不比启动时间：多认一个只会少杀。"""
        pending = [process for process in self.table.values() if self._recognize_app(process)]
        shielded: Set[int] = set()
        while pending:
            member = pending.pop()
            if member.pid not in shielded and not is_claude(member):
                shielded.add(member.pid)
                pending += self._children[member.pid]
        return shielded

    def _refusal(self, process: Process) -> Optional[str]:
        """按最近一次扫描，现在为什么不能对它动手；None = 可以。可杀集合、下手前后的每次复查、哪些后代跟着收信号，都用这一份。"""
        current = if_same(self.table.get(process.pid), process)
        if current is None:
            return GONE
        if current.pid == self.system.own_pid():        # 从会话里手工跑时，看门狗自己也是 claude 的后代
            return "是看门狗自己"
        if self._is_untouchable(current):
            return "目标自己已经变成 claude 或受保护的程序"
        if current.pid in self._claude_ancestors:
            return "后代里有 claude"
        if current.pid in self._shielded:
            return "目标的上层变成了受保护应用"
        return None

    def _trace_owners(self) -> Dict[int, Identity]:
        children = defaultdict(list)
        owners: Dict[int, Identity] = {}
        for process in self.table.values():
            if process.link_only:
                continue
            parent = self.table.get(process.ppid)
            # 当孤儿看的三种：父进程不在表里；是别的用户的进程（launchd、sudo）；父 pid 被复用了
            if parent is None or parent.link_only or not is_child(process, parent):
                owner = self._owners.get(process.identity)
            else:
                children[parent.pid].append(process.pid)
                if parent.pid not in self.claudes:
                    continue
                owner = self._scoped(parent)
            if owner:
                owners[process.pid] = owner
        pending = list(owners)      # 不会转圈：每个进程只有一个父进程，这里的起点（孤儿、claude 的孩子）都不在环里
        while pending:
            pid = pending.pop()
            if pid in self.claudes or pid in self._shielded:
                continue        # claude 的孩子归它自己，上面已经记过；应用里开出来的东西不算会话的
            for child in children[pid]:
                owners[child] = owners[pid]
                pending.append(child)
        return owners

    def _scoped(self, claude: Process) -> Optional[Identity]:
        return claude.identity if self.config.only_claude_pid in (None, claude.pid) else None

    def note_forks(self, parent_pids: List[int]) -> None:
        """记下这几个进程刚生的孩子。对每个孩子先订阅再去看它又生了谁，中间没有漏看的空档。"""
        pending = list(parent_pids)
        while pending:
            parent = self.system.process(pending.pop())
            if parent is None:
                continue
            if is_claude(parent):
                owner = self._scoped(parent)
            elif self._recognize_app(parent):
                owner = None
            else:
                owner = self._owners.get(parent.identity)
            children = self.system.children(parent.pid) if owner else []
            # 列名单和读详情之间 pid 可能换了主人，读回来的要重新对一遍
            fresh = [child for child in children if is_child(child, parent) and child.identity not in self._owners]
            self._owners.update((child.identity, owner) for child in fresh)
            fresh_pids = [child.pid for child in fresh]
            self.system.watch_forks(fresh_pids)
            pending += fresh_pids

    def watched_pids(self) -> Set[int]:
        return {pid for pid, claude in self.claudes.items() if self._scoped(claude)} | {pid for pid, _ in self._owners}

    def readings(self) -> List[Reading]:
        """可杀集合的占用，大的在前。扫完表到读数之间退出的进程直接略过，这是常态。"""
        found = []
        for process in self.killable.values():
            with contextlib.suppress(ProcessLookupError):
                found.append(Reading(self.system.footprint(process), process, self._owners[process.identity]))
        return sorted(found, reverse=True)

    def describe(self, reading: Reading) -> dict:
        process = reading.process
        return {"pid": process.pid, "footprint_gb": round(reading.footprint / GB, 3),
                "claude_pid": reading.claude[0], "command": short_command(self.system.command(process))}

    def _read_pressure(self) -> Tuple[Optional[int], Optional[int]]:
        try:
            pressure = self.system.pressure()
        except OSError:
            if self._is_pressure_readable:      # 系统要是换了键名，每轮都会失败，只在刚坏的时候记一次
                log.exception("压力读不到：R2 不判，R1 照常，直到读得到为止")
            pressure = None, None
        self._is_pressure_readable = pressure[0] is not None
        return pressure

    def log_pressure_change(self, pressure: Optional[int], free_pct: Optional[int]) -> None:
        if pressure in (None, self._logged_pressure):
            return
        with open(self.directory / "pressure.log", "a", encoding="utf-8") as pressure_log:
            pressure_log.write(f"{now_iso()} {self._logged_pressure or '-'} {pressure} {free_pct}\n")
        self._logged_pressure = pressure

    def run_round(self) -> dict:
        """跑一轮，返回本轮的读数与（会）杀了谁。"""
        self.observe()
        pressure, free_pct = self._read_pressure()
        readings = self.readings()
        candidates = [reading for reading in readings if reading.process.identity not in self._struck]
        rule, targets = "R1", [reading for reading in candidates if reading.footprint > self.config.cap_bytes]
        if not targets and self.config.crit_floor_bytes is not None and pressure == PRESSURE_CRITICAL and self._is_cooled_down():
            rule, targets = "R2", [reading for reading in candidates[:1] if reading.footprint >= self.config.crit_floor_bytes]
        kills = self._strike(rule, targets, pressure, free_pct) if targets else []
        return {"pressure": pressure, "free_pct": free_pct, "readings": readings, "kills": kills}

    def _is_cooled_down(self) -> bool:
        return (self._last_strike_at is None
                or self.system.clock() - self._last_strike_at >= self.config.cooldown_sec)

    def _describe_kill(self, rule: str, target: Reading, refusal: Optional[str], pressure: Optional[int],
                       free_pct: Optional[int]) -> dict:
        process = target.process
        claude_pid, claude_started = target.claude
        ancestors = []
        for ancestor in _parent_chain(self.table.get, process):
            if ancestor.pid == claude_pid or ancestor.link_only:
                break
            ancestors.append({"pid": ancestor.pid, "command": short_command(self.system.command(ancestor))})
        return {"id": uuid.uuid4().hex, "time": now_iso(), "rule": rule, "dry_run": self.config.dry_run, "pid": process.pid,
                "footprint_gb": round(target.footprint / GB, 2), "command": short_command(self.system.command(process)),
                "claude_pid": claude_pid, "claude_started": claude_started, "ancestors": ancestors,
                "pressure": pressure, "free_pct": free_pct, "aborted": refusal}

    def _strike(self, rule: str, targets: List[Reading], pressure: Optional[int], free_pct: Optional[int]) -> List[dict]:
        self.observe()      # 读占用花了时间，机器颠簸时更久：下手前重扫，目标可能已退出、换了主人，或刚拉起一个 claude
        refusals = [(target, self._refusal(target.process)) for target in targets]
        planned = [(self._describe_kill(rule, target, refusal, pressure, free_pct), target.process)
                   for target, refusal in refusals if refusal != GONE]
        kills = [kill for kill, _ in planned]
        self._append_kills(kills)       # 先落记录再发信号
        self.observe()      # 读命令行和写盘也花时间，内存危急时最慢：按同一套条件再查一遍
        strikes = []
        for kill, target in planned:
            if kill["aborted"]:
                continue
            refusal = self._refusal(target)
            if refusal:
                self._abort(kill, refusal)
            else:
                strikes.append(Strike(kill, target, self._victims([target])))
        if strikes:
            self._last_strike_at = self.system.clock()
            if self.config.dry_run:     # 没真杀，它一直都在：不记下来每轮都会重复记一条
                self._struck.update(victim.identity for strike in strikes for victim in strike.victims)
            else:
                self._terminate(strikes)
        return kills

    def _abort(self, kill: dict, reason: str) -> None:
        """记录已经落盘之后才放弃：补一条同 id 的，读的人以后一条为准。"""
        kill["aborted"] = reason
        self._append_kills([kill])

    def _signal(self, process: Process, signum: int) -> bool:
        """发之前重读一遍，已经不在了就不发。返回 False = 它还在，但已经变成不能碰的，没发。"""
        current = if_same(self.system.process(process.pid), process)
        if current is None:
            return True
        if self._is_untouchable(current):
            return False
        self.system.send_signal(current.pid, signum)
        if signum == signal.SIGKILL:        # 不再当候选：大进程要几秒才放完内存，这期间它还在表里
            self._struck.add(current.identity)
        return True

    def _signal_all(self, strikes: List[Strike], signum: int) -> List[Strike]:
        """给每次击杀的目标和后代发信号，返回没放弃的。目标先发：它要是扫描之后才变成不能碰的，后代就成了它名下的，一个都不发。"""
        going = []
        for strike in strikes:
            if self._signal(strike.target, signum):
                going.append(strike)
            else:
                self._abort(strike.kill, f"发 {signal.Signals(signum).name} 前一刻，目标自己变成了 claude 或受保护的程序")
        targets = {strike.target.identity for strike in strikes}
        for member in self._victims(victim for strike in going for victim in strike.victims):
            if member.identity not in targets:
                self._signal(member, signum)
        return going

    def _terminate(self, strikes: List[Strike]) -> None:
        signaled = self._signal_all(strikes, signal.SIGTERM)
        self._wait_for_exit([victim for strike in signaled for victim in strike.victims])
        self.observe()      # 宽限期里它们可能又生了孩子，也可能已经不是原来的程序
        standing = []
        for strike in signaled:
            refusal = self._refusal(strike.target)
            if refusal in (None, GONE):
                standing.append(strike)
            else:
                self._abort(strike.kill, f"收到 SIGTERM 后没退出，不补 SIGKILL：{refusal}")
        for strike in self._signal_all(standing, signal.SIGKILL):
            self._announce(strike.kill)

    def _announce(self, kill: dict) -> None:
        log.warning("已杀 pid %s（%sG，%s）：%s", kill["pid"], kill["footprint_gb"], RULES[kill["rule"]], kill["command"])
        # 通知只有两行：解释器的长路径去掉目录，不然看不到脚本名
        brief_command = re.sub(r"^\S*/", "", kill["command"])[:120]
        self.system.notify("内存看门狗杀掉了一个进程", f"{kill['footprint_gb']}G · {RULES[kill['rule']]} · {brief_command}")

    def _append_kills(self, kills: List[dict]) -> None:
        lines = "".join(json.dumps(kill, ensure_ascii=False) + "\n" for kill in kills)
        try:
            fd = open_kills_for_append(self.directory)
            with open(fd, "a", encoding="utf-8") as kills_file:
                kills_file.write(lines)
        except OSError:
            log.exception("击杀记录写不进去，照杀：%s", lines)

    def _victims(self, roots: Iterable[Process]) -> List[Process]:
        """该发信号的：这些进程和它们的后代里现在能动手的，每个只列一次。已退出或 pid 换了主人的 root 不算，免得把新主人的孩子算进来。
        别的用户的进程只穿过；走到 claude 就停，它名下的是另一个会话。"""
        standing = (if_same(self.table.get(root.pid), root) for root in roots)
        walk = list(dict.fromkeys(process for process in standing if process))
        seen, victims = {process.pid for process in walk}, []
        for member in walk:      # 边走边长
            if self._refusal(member) is None:
                victims.append(member)
            if is_claude(member):
                continue
            for child in self._children[member.pid]:
                if child.pid not in seen and is_child(child, member):
                    seen.add(child.pid)
                    # 别的用户的进程读不到启动时间：沿用上一层的，隔着它的孩子一样要比
                    walk.append(child._replace(started=member.started) if child.link_only else child)
        return victims

    def _wait_for_exit(self, victims: List[Process]) -> None:
        deadline = self.system.clock() + GRACE_SEC
        while self.system.clock() < deadline and any(if_same(self.system.process(victim.pid), victim) for victim in victims):
            self.system.pause(GRACE_POLL_SEC)


# ───────────────────────── 子命令 ─────────────────────────

def read_kills(raw: bytes) -> List[dict]:
    """同一次击杀可能有两条：发信号前先记一条，后来放弃了再补一条同 id 的。以后一条为准，只给一条。"""
    kills = {}
    for number, line in enumerate(raw.splitlines()):
        try:
            kill = json.loads(line)
        except ValueError:
            log.warning("击杀记录里有一行坏的，跳过：%r", line[:200])
        else:
            kills[kill.get("id", number)] = kill        # 旧版本写的没有 id，各算各的
    return list(kills.values())


def _acquire_run_lock(directory: Path):
    """返回持锁的文件对象，调用方要一直留着它。先等几秒再放弃：status 探活会碰一下这把锁，重装时旧进程也可能还没退干净。"""
    lock = open(directory / "run.lock", "w", encoding="utf-8")
    deadline = time.monotonic() + LOCK_WAIT_SEC
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            if time.monotonic() >= deadline:
                raise StartError(f"已经有一个在跑（{lock.name} 被占着），两个一起跑会重复记录、重复通知") from err
        else:
            return lock
        time.sleep(0.1)


def cmd_run(_args) -> int:
    config, system, directory = Config.from_env(), open_system(), state_dir()
    _lock = _acquire_run_lock(directory)
    os.close(open_kills_for_append(directory))      # 先建空文件：通知 hook 从第一次调用起就能记下「看到哪了」
    watchdog = Watchdog(config, system, directory)
    log.info("开始：每 %gs 一轮，%s%s", config.tick_sec, config.describe_thresholds(), "，空跑（只记录不杀）" if config.dry_run else "")
    last_failure, last_failure_at = "", 0.0
    for forked_pids in system.wakes(config.tick_sec):
        try:
            if forked_pids is not None:
                watchdog.note_forks(forked_pids)
            else:
                outcome = watchdog.run_round()
                system.watch_forks(watchdog.watched_pids())
                # 放最后：盘满写不进去会跳到下面的 except，那时该杀的、该订阅的都已做完
                watchdog.log_pressure_change(outcome["pressure"], outcome["free_pct"])
        except Exception as err:  # noqa: BLE001 — 顶层 handler：看门狗一退整机就没有兜底了，任何一轮出错都接着跑下一轮
            now = time.monotonic()
            if repr(err) != last_failure or now - last_failure_at >= REPEAT_FAILURE_LOG_SEC:
                log.exception("这一轮出错，下一轮照跑")
                last_failure, last_failure_at = repr(err), now
    return 0


def cmd_once(args) -> int:
    config = Config.from_env(dry_run=args.dry_run or not args.kill)
    watchdog = Watchdog(config, open_system(), state_dir())
    outcome = watchdog.run_round()
    report = {"dry_run": config.dry_run, "cap_gb": round(config.cap_bytes / GB, 3),
              "crit_floor_gb": None if config.crit_floor_bytes is None else round(config.crit_floor_bytes / GB, 3),
              "pressure": outcome["pressure"], "free_pct": outcome["free_pct"],
              "claude_pids": sorted(watchdog.claudes), "killable_count": len(outcome["readings"]),
              "killable_top": [watchdog.describe(reading) for reading in outcome["readings"][:args.top]],
              "exempt": [{"pid": process.pid, "exe": process.exe, "command": short_command(watchdog.system.command(process))}
                         for process in watchdog.exempt.values()],
              "kills": outcome["kills"]}
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


def _is_resident_running(directory: Path) -> bool:
    with open(directory / "run.lock", "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def cmd_status(args) -> int:
    directory = state_dir()
    print("常驻：" + ("在跑" if _is_resident_running(directory) else "没在跑"))
    kills_path = directory / "kills.jsonl"
    kills = read_kills(kills_path.read_bytes()) if kills_path.exists() else []
    recent = kills[max(0, len(kills) - args.top):]
    print(f"击杀记录：共 {len(kills)} 条，最近 {len(recent)} 条")
    for kill in recent:
        mark = f"（{kill['aborted']}）" if kill["aborted"] else "（空跑，没真杀）" if kill["dry_run"] else ""
        print(f"  {kill['time']} {kill['rule']}{mark} {kill['footprint_gb']}G pid {kill['pid']} "
              f"会话 {kill['claude_pid']}：{kill['command'][:160]}")
    config = Config.from_env()
    print(f"阈值（按这个终端的环境变量）：{config.describe_thresholds()}")
    watchdog = Watchdog(config, open_system(), directory)
    watchdog.observe()
    print(f"可杀集合：{len(watchdog.killable)} 个进程（本次单独扫描，看不到常驻进程记着的孤儿）")
    for reading in watchdog.readings()[:args.top]:
        described = watchdog.describe(reading)
        print(f"  {described['footprint_gb']:.2f}G pid {described['pid']} 会话 {described['claude_pid']}：{described['command'][:160]}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="内存看门狗（说明见文件头）")
    subcommands = parser.add_subparsers(dest="cmd", required=True)
    subcommands.add_parser("run").set_defaults(func=cmd_run)
    once = subcommands.add_parser("once")
    once.add_argument("--kill", action="store_true")
    once.add_argument("--dry-run", action="store_true")
    once.add_argument("--top", type=int, default=15)
    once.set_defaults(func=cmd_once)
    status = subcommands.add_parser("status")
    status.add_argument("--top", type=int, default=10)
    status.set_defaults(func=cmd_status)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (StartError, SlotError) as err:      # SlotError：旋钮不是数字，来自共用的 knob
        print(f"mem-watchdog: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
