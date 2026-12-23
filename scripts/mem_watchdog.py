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
    例外：路径经过应用包的 Contents/Developer/ 的不受保护，那是 Xcode 的工具链目录，/usr/bin/python3、git、clang、swiftc 的真身都在
    里面。保护的目的是不杀有未保存内容的图形应用，命令行工具链不是；而用系统自带的 Python 跑的脚本一样会失控。
  · 取不到可执行文件路径的（刚退出，或文件已被删）。
  启动时间早于父进程的不算它的孩子（扫描途中父 pid 被复用）；只在往下找后代时这么判，往上护祖先时不判，两边都偏向不杀。
  孤儿：曾被直接看到是 claude 后代的进程，父进程退出、被 launchd 收养后仍然可杀，这是有意的——后台起的失控脚本在外壳退出后正是
    这种形态。按（pid，启动时间）记，pid 复用不会误认。从没直接看到过的 launchd 子进程一律不算，哪怕它和已知后代同一个进程组。
    `nohup … &` 的外壳只活十几毫秒，一轮一次的扫描看不到，所以订阅 claude 和它所有后代的 fork 事件，一 fork 就去看一眼生了谁。

什么时候杀：
  R1 单进程 footprint 超过 MEM_WATCHDOG_CAP_GB → 杀它。
  R2 压力等级为 4（危急）→ 杀集合里最大的一个，前提是不小于 MEM_WATCHDOG_CRIT_FLOOR_GB；任何一次击杀后冷却
     MEM_WATCHDOG_COOLDOWN 秒再考虑下一个（内存释放要时间，不等会连着错杀）。等级 2（警告）不杀。
  杀法：下手前重扫一遍，目标和它的后代先 SIGTERM，最多等 3 秒，还活着的 SIGKILL。兄弟进程不动，也不按进程组杀（MCP server 的组长是
    VSCode）。每次发信号前逐个重读：启动时间对不上（pid 换了主人），或原地 exec 成了 claude / 受保护的程序，就不发。后代里有
    claude，或目标自己已经变成 claude / 受保护的程序、它的上层变成了受保护应用 → 整个放弃这次击杀，记一条带 aborted 的记录；后代里有受保护应用 → 跳过它和它的
    子树，取不到路径的只跳过它自己，其余照杀。

子命令：
  run                常驻，每 MEM_WATCHDOG_TICK 秒一轮
  once [--kill] [--dry-run] [--top N]   只跑一轮，读数、可杀集合里最大的 N 个、会杀谁，以 JSON 打到 stdout。
                     默认不发信号；带 --kill 才真杀，此时 --dry-run 或 MEM_WATCHDOG_DRY_RUN=1 任一个仍能拦住
  status             常驻在不在跑、最近的击杀、此刻占用前几名

击杀记录：$MEM_WATCHDOG_DIR/kills.jsonl，一行一条，发信号之前落盘（hooks/mem_kill_notice.sh 在命令结束的瞬间就来读，晚写它就看不到）。
  文件只对本人可读：命令行里可能带密钥。只追加、不轮转也不清空：通知 hook 的游标记的是字节位置，清空后新记录会被漏报。

压力变化：$MEM_WATCHDOG_DIR/pressure.log，等级变了才记一行「时间 旧等级 新等级 空闲百分比」，用来事后算这台机器有多久处于警告级。
  只有常驻进程写。旧等级是 - 表示常驻刚启动：前一段到哪儿结束不知道，别把停机那段算进去。

旋钮（环境变量）：MEM_WATCHDOG_TICK（2）· MEM_WATCHDOG_CAP_GB（6）· MEM_WATCHDOG_CRIT_FLOOR_GB（1）· MEM_WATCHDOG_COOLDOWN（10）·
  MEM_WATCHDOG_DRY_RUN（1 = 照常判定和记录，不发信号、不弹通知）· MEM_WATCHDOG_DIR（~/.cache/mem-watchdog）·
  MEM_WATCHDOG_ONLY_CLAUDE_PID（只管这一个 claude 的后代；真杀的测试靠它不碰别的会话）·
  MEM_WATCHDOG_FAKE_FILE（测试注入：假数据文件，形状见 FakeSystem；这个模式下绝不碰真进程）。
  值不合法就报错退出，不回落默认：把 DRY_RUN=true 当成「没开空跑」会真杀。DRY_RUN、ONLY_CLAUDE_PID、FAKE_FILE 设了但为空也算
  不合法（空串当「没设」分别意味着真杀、管全部会话、碰真进程）。

已知限制：
  · 常驻进程起来之前（或重启期间）就已经成了孤儿的进程不管。once / status 是单次扫描，同样看不到它们。
  · 机器负载高时孤儿偶尔会漏记（负载 10 左右实测 179 次漏 2 次）：外壳 fork 完几乎立刻退出，赶不上在它退出前看一眼。漏了只是不杀，
    不会错杀。
  · Safari 的真身在系统的 Cryptexes 卷里，不在那三个目录下，所以不受保护；用 open 打开的本来就不是会话的后代，不受影响。
  · 以 `node cli.js` 形式跑的旧版 CLI 不认（可执行文件是 node）。它在最外层时名下的进程不受管；它是某个原生 claude 的后代时，
    它和它名下的进程跟普通后代一样可杀。
  · 可执行文件名形如 7.7.7、路径又取不到的非 claude 程序会被认成 claude。
  · 重扫后不重读占用：读数之后已经降下来的目标照样会杀。
  · 「重读身份 → 发信号」之间仍有极短的空档，系统不提供原子操作。宽限期重扫之后才 exec 成 claude 的后代，它的祖先照样补 SIGKILL。
  · claude 起过的 tmux server，之后用户在里面开的窗格一直可杀，直到看门狗重启。
  · 应用包里的无界面用法（Blender、LibreOffice、无头 Chrome）吃满内存也不管，从应用包里的命令行工具拉起的子进程同样不管。
  · 应用边界靠路径认：应用自更新删掉旧文件后路径取不到，它本身仍不杀，但挡不住它的子进程。
  · 别的用户的进程读不到启动时间，经过它们的父子关系只能部分校验。
  · claude 进程自己不受管。它内嵌的 grep / find 也是同一个可执行文件，一并放过。
  · R1 看单个进程：一群各占 2G 的 worker 只有到系统危急时才由 R2 逐个处理。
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
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, NamedTuple, Optional, Set, Tuple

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


def _env_pid(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    if raw is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise StartError(f"{name}={raw!r} 不是进程号")
    return int(raw)


class Config(NamedTuple):
    tick_sec: float
    cap_bytes: float
    crit_floor_bytes: float
    cooldown_sec: float
    dry_run: bool
    only_claude_pid: Optional[int]

    @classmethod
    def from_env(cls, dry_run: bool = False) -> "Config":
        return cls(tick_sec=_positive_knob("MEM_WATCHDOG_TICK", 2),
                   cap_bytes=_positive_knob("MEM_WATCHDOG_CAP_GB", 6) * GB,
                   crit_floor_bytes=knob("MEM_WATCHDOG_CRIT_FLOOR_GB", 1) * GB,
                   cooldown_sec=knob("MEM_WATCHDOG_COOLDOWN", 10),
                   dry_run=_env_flag("MEM_WATCHDOG_DRY_RUN") or dry_run,
                   only_claude_pid=_env_pid("MEM_WATCHDOG_ONLY_CLAUDE_PID"))


def state_dir() -> Path:
    path = Path(os.environ.get("MEM_WATCHDOG_DIR") or Path.home() / ".cache" / "mem-watchdog")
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


def is_exempt(process: Process) -> bool:
    has_path = process.exe.startswith("/")
    return not has_path or is_protected_app(process)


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
      vanished（表里有、读数时已经没了）· ignores_term（只有 SIGKILL 杀得死）· born / gone（何时出现 / 消失）·
      link_only（别的用户的进程：只在整表扫描里出现）· listed_under（问这个 pid 的孩子时也把它列出来，模拟列名单后 pid 换了主人）·
      becomes（[时刻, {字段}]：到点起覆盖这些字段而身份不变，用来表达原地 exec 和读到撕裂的 ppid）。
    帧还可带 scan_fails（这一帧第几次扫表抛 OSError）· notify_fails（发通知抛 RuntimeError）。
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
        if target and (signum == signal.SIGKILL or not self._specs[target.identity].get("ignores_term")):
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
    fake = os.environ.get(FAKE_ENV)
    if fake == "":
        raise StartError(f"{FAKE_ENV} 设成了空串")
    return LiveSystem() if fake is None else FakeSystem(Path(fake))


def nearest_claude(pid: int) -> Optional[Process]:
    """顺着父进程链找最近的 claude；mem_kill_notice 用它认自己属于哪个会话，判据必须和看门狗同一份。"""
    system = LiveSystem()
    process = system.process(pid)
    while process and not is_claude(process):
        process = system.process(process.ppid)
    return process


# ───────────────────────── 判定与击杀 ─────────────────────────

class Reading(NamedTuple):
    footprint: int
    process: Process
    claude: Identity     # 属于哪个会话。读数时就记下：杀完重扫后，已退出的进程在归属表里查不到了


def short_command(command: str) -> str:
    """压成一行并截断。Claude 的 Bash 工具在真正的命令前面套了几百字的 shell 准备语句，不剥掉的话截断后只剩它。"""
    wrapper_end = command.find(" && eval ") if "/shell-snapshots/" in command else -1
    if wrapper_end != -1:
        command = command[wrapper_end + len(" && eval "):]
    one_line = " ".join(command.split())
    return one_line if len(one_line) <= COMMAND_MAX else one_line[:COMMAND_MAX] + "…"


def _parent_chain(table: Dict[int, Process], process: Process) -> Iterator[Process]:
    seen = {process.pid}        # 表里可能成环：pid 0 的父进程是它自己，扫描途中 pid 复用也会拼出环
    parent = table.get(process.ppid)
    while parent and parent.pid not in seen:
        seen.add(parent.pid)
        yield parent
        parent = table.get(parent.ppid)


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
        self._owners: Dict[Identity, Identity] = {}               # 直接看到过的后代 → 所属 claude
        self._struck: Set[Identity] = set()
        self._last_strike_at: Optional[float] = None
        self._is_pressure_readable = True
        self._logged_pressure: Optional[int] = None

    def observe(self) -> None:
        """扫一遍进程表，更新血缘和可杀集合。"""
        table = self.system.processes()
        claude_like = [process for process in table.values() if is_claude(process)]
        claudes = {process.pid: process for process in claude_like if not process.link_only}
        owners = self._trace_owners(table, claudes)
        protected = {os.getpid()}       # 从会话里手工跑时，看门狗自己也是 claude 的后代
        for claude in claude_like:      # 别的用户名下的 claude 一样要护住它的祖先
            protected.add(claude.pid)
            protected.update(ancestor.pid for ancestor in _parent_chain(table, claude))

        self.table, self.claudes = table, claudes
        descendants = {pid: table[pid] for pid in owners if pid not in protected}
        self.exempt = {pid: process for pid, process in descendants.items() if is_exempt(process)}
        self.killable = {pid: process for pid, process in descendants.items() if pid not in self.exempt}
        self._owners = {table[pid].identity: owner for pid, owner in owners.items()}
        self._struck &= {process.identity for process in table.values()}

    def _trace_owners(self, table: Dict[int, Process], claudes: Dict[int, Process]) -> Dict[int, Identity]:
        children = defaultdict(list)
        owners: Dict[int, Identity] = {}
        for process in table.values():
            if process.link_only:
                continue
            parent = table.get(process.ppid)
            # 当孤儿看的三种：父进程不在表里；是别的用户的进程（launchd、sudo）；启动得比自己还晚（父 pid 被复用了）
            if parent is None or parent.link_only or process.started < parent.started:
                owner = self._owners.get(process.identity)
            else:
                children[parent.pid].append(process.pid)
                if parent.pid not in claudes:
                    continue
                owner = self._scoped(claudes[parent.pid])
            if owner:
                owners[process.pid] = owner
        pending = list(owners)
        while pending:
            pid = pending.pop()
            if pid in claudes or is_protected_app(table[pid]):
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
            elif is_protected_app(parent):
                owner = None
            else:
                owner = self._owners.get(parent.identity)
            children = self.system.children(parent.pid) if owner else []
            # 列名单和读详情之间 pid 可能换了主人：读回来的父进程和启动时间都要对得上
            fresh = [child for child in children
                     if child.ppid == parent.pid and child.started >= parent.started and child.identity not in self._owners]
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
        if not targets and pressure == PRESSURE_CRITICAL and self._is_cooled_down():
            rule, targets = "R2", [reading for reading in candidates[:1] if reading.footprint >= self.config.crit_floor_bytes]
        kills = self._strike(rule, targets, pressure, free_pct) if targets else []
        return {"pressure": pressure, "free_pct": free_pct, "readings": readings, "kills": kills}

    def _is_cooled_down(self) -> bool:
        return (self._last_strike_at is None
                or self.system.clock() - self._last_strike_at >= self.config.cooldown_sec)

    def _describe_kill(self, rule: str, target: Reading, pressure: Optional[int], free_pct: Optional[int]) -> dict:
        process = target.process
        claude_pid, claude_started = target.claude
        ancestors = []
        for ancestor in _parent_chain(self.table, process):
            if ancestor.pid == claude_pid or ancestor.link_only:
                break
            ancestors.append({"pid": ancestor.pid, "command": short_command(self.system.command(ancestor))})
        return {"time": now_iso(), "rule": rule, "dry_run": self.config.dry_run, "pid": process.pid,
                "footprint_gb": round(target.footprint / GB, 2), "command": short_command(self.system.command(process)),
                "claude_pid": claude_pid, "claude_started": claude_started, "ancestors": ancestors,
                "pressure": pressure, "free_pct": free_pct, "aborted": None}

    def _strike(self, rule: str, targets: List[Reading], pressure: Optional[int], free_pct: Optional[int]) -> List[dict]:
        self.observe()      # 读占用花了时间，机器颠簸时更久：下手前重扫，目标可能已退出、换了主人，或刚拉起一个 claude
        kills, strikes = [], []
        for target in targets:
            current = self._current(target.process)
            if current is None:
                continue
            kill = self._describe_kill(rule, target, pressure, free_pct)
            if is_claude(current) or is_exempt(current):       # 原地 exec：pid 和启动时间都没变
                kill["aborted"] = "目标自己已经变成 claude 或受保护的程序，放弃"
            elif self._is_behind_app(current):
                kill["aborted"] = "目标的上层变成了受保护应用，放弃"
            elif any(is_claude(member) for member in self._family(target.process)):
                kill["aborted"] = "后代里有 claude，整个放弃"
            else:
                strikes.append((kill, self._victims(target.process)))
            kills.append(kill)
        self._append_kills(kills)       # 先落记录再发信号
        if strikes:
            # 已处理的不再当候选：正在退出的大进程要几秒才放完内存，空跑时它更是一直都在，不记下来每轮都会重复记一条
            self._struck.update(victim.identity for _, victims in strikes for victim in victims)
            self._last_strike_at = self.system.clock()
            if not self.config.dry_run:
                is_finished = False
                try:
                    self._terminate(strikes)
                    is_finished = True
                finally:
                    if not is_finished:     # 中途出错可能只发过 SIGTERM：放回候选，下一轮重新判
                        self._struck.difference_update(victim.identity for _, victims in strikes for victim in victims)
        return kills

    def _current(self, process: Process) -> Optional[Process]:
        """现在占着这个 pid 的还是它，就给出刚读到的样子（可执行文件可能已经 exec 换掉了）。"""
        current = self.system.process(process.pid)
        return current if current is not None and current.identity == process.identity else None

    def _signal(self, process: Process, signum: int) -> None:
        current = self._current(process)
        if current and not is_claude(current) and not is_exempt(current):
            self.system.send_signal(current.pid, signum)

    def _terminate(self, strikes: List[Tuple[dict, List[Process]]]) -> None:
        everyone = {victim.identity: victim for _, victims in strikes for victim in victims}    # 去重：一个目标可能是另一个的后代
        for victim in everyone.values():
            self._signal(victim, signal.SIGTERM)
        self._wait_for_exit(list(everyone.values()))
        self.observe()      # 宽限期里它们可能又生了孩子
        for kill, victims in strikes:
            remaining = [member for victim in victims for member in self._family(victim)]     # 已退出的不在表里
            if any(is_claude(member) for member in remaining):
                kill["aborted"] = "收到 SIGTERM 后没退出，又拉起了 claude，不补 SIGKILL"
                self._append_kills([kill])
                self._struck.difference_update(victim.identity for victim in victims)   # 等那个 claude 走了还能再处理它
                continue
            for member in (member for victim in victims for member in self._victims(victim)):
                if not self._is_behind_app(member):
                    self._signal(member, signal.SIGKILL)
            self._announce(kill)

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

    def _family(self, root: Process) -> List[Process]:
        """root 和它在最近一次扫描里的全部后代，什么都不跳过：只用来看里面有没有 claude，多认一个只会少杀。
        root 的 pid 已换主人就是空的。"""
        children = _by_parent(self.table)
        family = [process for process in self.table.values() if process.identity == root.identity]
        seen = {root.pid}
        for member in family:       # 边走边长
            fresh = [child for child in children[member.pid] if child.pid not in seen]
            seen.update(child.pid for child in fresh)
            family.extend(fresh)
        return family

    def _victims(self, root: Process) -> List[Process]:
        """该发信号的：从 root 往下走，受保护应用连同整棵子树不进，别的用户的进程只穿过。
        root 的 pid 已换主人就是空的，免得把新主人的孩子算进来。"""
        children = _by_parent(self.table)
        walk = [(process, process.started) for process in self.table.values() if process.identity == root.identity]
        seen, victims = {root.pid}, []
        for member, started_floor in walk:      # 边走边长
            if is_protected_app(member):
                continue
            if not is_exempt(member) and member.pid != os.getpid():
                victims.append(member)
            for child in children[member.pid]:
                # 启动得比父进程早的不是它的孩子：扫描途中父 pid 被复用了
                if child.pid not in seen and (child.link_only or child.started >= started_floor):
                    seen.add(child.pid)
                    walk.append((child, started_floor if child.link_only else child.started))
        return victims

    def _is_behind_app(self, process: Process) -> bool:
        """它和所属的 claude 之间隔着一个受保护应用。"""
        for ancestor in _parent_chain(self.table, process):
            if is_claude(ancestor):
                return False
            if is_protected_app(ancestor):
                return True
        return False

    def _wait_for_exit(self, victims: List[Process]) -> None:
        deadline = self.system.clock() + GRACE_SEC
        while self.system.clock() < deadline and any(self._current(victim) for victim in victims):
            self.system.pause(GRACE_POLL_SEC)


# ───────────────────────── 子命令 ─────────────────────────

def read_kills(raw: bytes) -> List[dict]:
    kills = []
    for line in raw.splitlines():
        try:
            kills.append(json.loads(line))
        except ValueError:
            log.warning("击杀记录里有一行坏的，跳过：%r", line[:200])
    return kills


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
    log.info("开始：每 %gs 一轮，单进程上限 %gG，危急时下限 %gG%s", config.tick_sec, config.cap_bytes / GB,
             config.crit_floor_bytes / GB, "，空跑（只记录不杀）" if config.dry_run else "")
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
              "crit_floor_gb": round(config.crit_floor_bytes / GB, 3),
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
    watchdog = Watchdog(Config.from_env(), open_system(), directory)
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
