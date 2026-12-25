#!/usr/bin/env python3
"""全机重任务槽：同一时刻只让一套「全量测试级」任务跑，按优先级排队，按内存 / 磁盘放行。纯标准库，Python 3.9 可跑。

为什么（2026-11-07 两起事故，Colar 2026-11-08 拍板）：
  19:58 磁盘写满：pytest 临时目录 + 29 棵工作树 + Docker 把盘吃到只剩约 4G，两个会话同时建验证树、跑测试，压垮最后几 G；
  21:52 卡死被强制重启：两套全量测试并行（各 6–8 个 worker、带覆盖率）+ 刚重启的 Docker 虚拟机，把 16G 内存和 swap 一起压满。
  当时的防护都是「仓内、单信号、靠自觉」：织锦 clean_check_all 的全局槽锁在 $GITDIR 里，只管本仓本脚本；覆盖率快照（-n auto）、
  twotrack、各会话手跑的 pytest -n 都看不见它；负载门控只看 CPU load、不看内存。

机制：
  槽 = $HEAVY_SLOT_DIR/slot.lock 上的独占 flock。flock 挂在「打开文件描述」上，由内核持有，最后一个引用它的进程退出就释放——
    崩溃 / kill -9 不留残锁，也没有 pid 复用误判。持锁的 fd 可继承：被包的命令和它的子进程都持有它，协调进程被杀而测试还在跑时，
    槽仍算占着（同 clean_check_all 记 child_pgid 的用意）。
  排队 = $HEAVY_SLOT_DIR/queue/ 下每个等待者一张票（文件名 = 优先级-入队纳秒-pid，字典序即出队顺序），等待者对自己的票持独占锁；
    探活 = 对别人的票加共享锁，加得上说明主人已死，删票。票先以临时名建好、加锁、写完再改名，探活的人看不到「建了还没锁」的票。
    只有排在最前的那张票有资格去抢槽。
  优先级（小的先出队；不抢占正在跑的——杀掉一个跑了 15 分钟的门是纯浪费）：
    deploy(0) 部署门 · gate(1) PR 门 / 手动全量门 · snapshot(2) 覆盖率 / 测试自证 / 夜间档 · adhoc(3) 其余
  放行判据（轮到自己、且槽空时才看）：
    · 磁盘：家目录所在卷剩余 < HEAVY_MIN_DISK_GB → 直接拒绝。等不出空间来，硬跑就是写不了临时文件的假红。
    · 内存：kern.memorystatus_vm_pressure_level 不是 1（正常），或 kern.memorystatus_level（空闲百分比）< HEAVY_MIN_FREE_PCT
      → 等，最多 HEAVY_MEM_WAIT_MAX 秒，等满照常放行并在 stderr 喊出来（槽本身已保证只有一套重任务，剩下的压力来自
      Docker / 浏览器这类槽外的东西，无限期等会让部署门永远起不来）。
      不拿 swap 已用量当闸门：macOS 换出去的页很久不回收，压力过去后它还挂着，拿它当闸门会白等；只记录。
      不拿 load 当闸门：内存颠簸时等换页的进程也算进 load，load 高是结果不是原因。
  放行口（admit）：不占槽，管「什么时候可以起」和「本机同时跑几个」。槽是独占的、会被长任务占几小时，内存吃紧时把每个脚本都赶进槽，
    全机会话就都排在那个长任务后面；放行口只等内存缓下来、跑着的不太多，起了就不再管。
    · 内存判据是同一个 memory_refusal；另外两次放行至少隔 HEAVY_ADMIT_SETTLE 秒，让上一个被放行的命令先把内存占用显出来——
      否则内存缓下来的那一刻，所有等待者看到的都是同一份「正常」读数，会一拥而上。
    · 本机同时跑几个：放行的命令在 running/ 下占一个位子（机制同排队的票，fd 可继承，命令和它的子进程都退出了才让出来），
      占着槽的那个也算。到了 RUNNING_MAX 个就等跑完一个。不用「新的一个一个放」「CPU 满了就少放」「压到 4 个」：排队都更久，
      5 个一起跑没有互相拖垮的话，全部跑完也更晚。5 个在跑时内存老报警，先把 HEAVY_ADMIT_SETTLE 调大，再考虑压这个数。
      run / acquire / deploy 不等位子：槽本身已经保证它们只有一个。
    · 等待者在 admit-queue/ 下各有一张票，谁先走见 count_ahead。「判定 + 记下放行时刻 + 占位子」由 admit.lock 串行化；
      这把锁和等待的票 fd 都不可继承——被包命令一旦带着这把锁，放行口就退化成又一个独占槽。
    · 放行的命令环境里带 HEAVY_ADMITTED=<它的 pid>。它里面再走放行口的不看位子、不另占位子，在跑的太多时排最前：外面那层占着位子
      在等它，让它也去等位子，几个这样的凑在一起就互相等死。它里面去排重任务槽的，外面那层不算在跑。
    · 等满上限：压力等级 4（危急）就不放行，走 --fail-exit；否则照常放行并在 stderr 喊出来，间隔照守。上限分两种：
      因为在跑的太多而不放时是 HEAVY_CROWD_WAIT_MAX（600 秒），得等得到一个跑完；其余是 HEAVY_ADMIT_WAIT_MAX（90 秒），
      只数不挤的时间：把挤着的也算进去，等过 90 秒的在位子一空时就全算等满了，不看先后也不看内存；每挤一次又重新等满 90 秒也不行，
      内存一直警告时每个空位都要白放一阵。两段加起来不超过两个上限里大的那个。
      90 秒要的只是错峰，调大换不来更多保护（放行后涨不涨它看不见，真失控的进程由 mem_watchdog 处理），只会让内存一直偏紧时所有会话停工。
      会话里前台等过了 Bash 工具的超时，命令会自动转到后台接着等，不会丢。改 RUNNING_MAX 或这两个上限，要同步改
      bash_pitfall_guard 规则 11 的提示和 worker-run 的 SKILL.md。

  工作机（同目录 worker_run.py）：能去的命令同时也去那边排，谁先轮到就在谁那里跑，日志和退出码照常从这里出来。
    · 哪些能去：公认的测试 / 检查自动去（判定在 worker_route.py），其余要加 --anywhere；部署门、要读标准输入的只在本机。
      能去却非在本机跑不可的（比如要对照本机环境）写 --here --why <原因>，原因记进 history.log；只写 --here 不算数。
    · 本机随时能起时也先让工作机抢一段时间（worker_head_start），过了还没接下，再两边一起等：run 全都让；admit 只在三种情况让——
      整套 pytest（最占地方）、本机还有别的在跑时的其他 pytest、CPU 满了。其余 admit 在本机能马上起就直接起。
    · CPU 满没满看内核计数的实测占用（cpu_full_reading），不看 load，理由同上。它只决定去不去问工作机，不拦本机起。
    · 在那边没过的和跳过的，由本机再跑一遍那几条（规则在 worker_bid.py）。连不上工作机时和没有它一样，只是在本机排。

用法：
  heavy_slot.py run [--priority P] [--label L] [--wait-max S] [--fail-exit N] [--here --why 原因 | --anywhere] -- <命令…>
      排队拿槽，然后 exec 成该命令（pid 不变），环境里带 HEAVY_SLOT_HELD=<label>。
      --here --why：只在本机跑。--anywhere：这条命令只用到仓里的代码、不碰本机别的东西，在哪跑都一样。
  heavy_slot.py admit [--label L] [--wait-max S] [--fail-exit N] [--here --why 原因 | --anywhere] -- <命令…>
      不占槽，轮到了就 exec 成该命令；不带 HEAVY_SLOT_HELD（它没占槽，里面再调 run 仍要排队）。
      脚本里有整套测试的，写在脚本里那一行前面，外面别再包：包在外面就看不出里面是测试，去不了工作机。
  heavy_slot.py acquire --fd N --holder-pid PID [--priority P] [--label L] [--wait-max S] [--fail-exit N]
      给 bash 用：调用方先 `exec 7>>"$(heavy_slot.py lockfile)"`，本命令对继承来的 fd 7 加锁后退出。锁挂在打开文件描述上，
      调用方 shell 仍持有它，直到 shell 和继承了 fd 7 的子进程全部退出。调用方拿到后自己 export HEAVY_SLOT_HELD。
  heavy_slot.py lockfile   打印槽锁文件路径（顺手建目录）
  heavy_slot.py status [--json]
      谁在占槽、队列、本机在跑几个、几个在等放行、上次放行时刻、此刻的内存 / swap / 磁盘读数。--json 给程序读（塔台的「重任务队列」），
      字段见 collect_status；改字段名要同步改塔台的 server/heavySlot.ts。
  重入：环境里已有 HEAVY_SLOT_HELD（已经在某个槽里）→ run / admit 直接 exec、acquire 直接成功，不再排队。

退出码：run / admit 成功时就是被包命令的退出码（在工作机上跑的也一样）；没拿到槽（排队超时 / 磁盘不足 / 旋钮不合法）、admit 等满仍危急
  → --fail-exit（默认 75 = EX_TEMPFAIL）。

旋钮（环境变量）：HEAVY_SLOT_DIR（默认 ~/.cache/heavy-slot）· HEAVY_QUEUE_TIMEOUT（--wait-max 的默认值，3600）·
  HEAVY_POLL（10）· HEAVY_REPORT（300，排队播报间隔）· HEAVY_MIN_FREE_PCT（20）· HEAVY_MEM_WAIT_MAX（1800）·
  HEAVY_MIN_DISK_GB（20）· HEAVY_ADMIT_WAIT_MAX（90）· HEAVY_CROWD_WAIT_MAX（600；--wait-max 写了就两个都按它）·
  HEAVY_ADMIT_SETTLE（15，两次放行的最小间隔）· HEAVY_CPU_FULL_PCT（85，所有核合起来忙到这个百分比算 CPU 满了）·
  HEAVY_WORKER_HEAD_START（默认整套测试 300、其余 30）· HEAVY_WORKER_RUN（worker_run.py 的路径，指到不存在的文件 = 不用工作机）·
  HEAVY_SLOT_FAKE_FILE（测试注入：一行「压力等级 空闲百分比 swap已用GB 磁盘剩余GB CPU百分比」，每次读数重读，读不了的项当「读不到」，
  不回退真实读数；bash_pitfall_guard 规则 11 的粗筛也读它）。

已知限制：
  · 持锁 fd 会被子进程继承：被包的任务拉起、又没收掉的常驻进程（dev server 等）会让槽一直占着。status 会列出还开着锁文件的进程。
    放行口的位子同理，但只占 SERVICE_AFTER_SEC 秒，再久就当常驻服务不算了。
  · 不做老化：一直有高优先级任务时，低优先级的会一直排着（夜间档本来就避开白天）。
  · 只管走它的任务。手跑的 pytest -n / --cov 由 bash_pitfall_guard 规则 10 拦到这里；没走它的整套 pytest、内存吃紧时的其他脚本、
    CPU 满时能去工作机的测试和检查由规则 11 拦到 admit；
    不过 Claude hook 的会话（Codex 等）靠各仓脚本自己接槽（织锦 clean_check_all / check_all / coverage_snapshot）。
  · admit 放行之后就不管了：放行后过了 HEAVY_ADMIT_SETTLE 才涨起来的任务，下一个等待者看不见它；涨爆由 mem_watchdog 兜底。
  · 等满的等待者也要守间隔，所以同时等满的 N 个里最后一个实际会等到上限 + N × HEAVY_ADMIT_SETTLE。
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import ctypes
import datetime
import fcntl
import functools
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple, Optional

import worker_bid
import worker_route

PRIORITIES = {"deploy": 0, "gate": 1, "snapshot": 2, "adhoc": 3}
HELD_ENV = "HEAVY_SLOT_HELD"
ADMITTED_ENV = "HEAVY_ADMITTED"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
FAKE_ENV = "HEAVY_SLOT_FAKE_FILE"
PRESSURE_NORMAL = 1
PRESSURE_CRITICAL = 4
DEFAULT_FAIL_EXIT = 75
PROBE_TIMEOUT_SEC = 5
CPU_SAMPLE_SEC = 0.5
RUNNING_MAX = 5                     # 见文件头「本机同时跑几个」
SERVICE_AFTER_SEC = 2 * 3600        # 跑了这么久的多半是常驻服务，不再算


class SlotError(Exception):
    """没拿到槽、也不该拿：消息给人看，退出码走 --fail-exit。"""


class NotNow(Exception):
    """这一刻起不了，要等。"""


def knob(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    if raw == "":
        return default
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", raw):
        raise SlotError(f"{name}={raw!r} 不是非负数字")
    return float(raw)


def slot_dir() -> Path:
    path = Path(os.environ.get("HEAVY_SLOT_DIR") or Path.home() / ".cache" / "heavy-slot")
    for queue in ("queue", "admit-queue", "running"):
        (path / queue).mkdir(parents=True, exist_ok=True)
    return path


def lockfile_path() -> Path:
    return slot_dir() / "slot.lock"


# ───────────────────────── 读数 ─────────────────────────

class Readings(NamedTuple):
    pressure: Optional[int]         # 1 正常 / 2 警告 / 4 危急
    free_pct: Optional[float]
    swap_used_gb: Optional[float]
    disk_free_gb: Optional[float]

    def describe(self) -> str:
        def show(value, fmt):
            return "读不到" if value is None else fmt.format(value)
        return (f"内存压力 {show(self.pressure, '{}')} · 空闲 {show(self.free_pct, '{:.0f}%')} · "
                f"swap 已用 {show(self.swap_used_gb, '{:.1f}G')} · 磁盘剩 {show(self.disk_free_gb, '{:.0f}G')}")


def _sysctl(name: str) -> Optional[str]:
    try:
        done = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True,
                              timeout=PROBE_TIMEOUT_SEC, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _number(text: Optional[str], cast):
    try:
        return cast(text) if text is not None else None
    except ValueError:
        return None


def parse_swapusage(text: str) -> Optional[float]:
    """`total = 4096.00M  used = 3167.25M  free = 928.75M  (encrypted)` → 已用 GB。"""
    match = re.search(r"used = ([\d.]+)([KMG])", text)
    if not match:
        return None
    return float(match.group(1)) * {"K": 1 / 1024 ** 2, "M": 1 / 1024, "G": 1.0}[match.group(2)]


def read_readings() -> Readings:
    fake = os.environ.get(FAKE_ENV)
    if fake is not None:
        try:
            fields = Path(fake).read_text(encoding="utf-8").split()
        except OSError:
            fields = []
        padded = fields + [None] * 4
        return Readings(_number(padded[0], int), _number(padded[1], float), _number(padded[2], float),
                        _number(padded[3], float))
    try:
        disk = shutil.disk_usage(Path.home()).free / 1024 ** 3
    except OSError:
        disk = None
    return Readings(_number(_sysctl("kern.memorystatus_vm_pressure_level"), int),
                    _number(_sysctl("kern.memorystatus_level"), float),
                    parse_swapusage(_sysctl("vm.swapusage") or ""), disk)


def cpu_ticks() -> Optional[tuple[int, int]]:
    """开机以来所有核的 (忙, 总) 计数；读不到返回 None。macOS 没有对应的 sysctl，直接问内核。
    逐核问了自己加，不用现成的合计（host_statistics）：那个查得勤了会给一秒内的旧值，几个会话赶在一起查时，隔半秒读到的是同一份。"""
    cpu_load_info, states, idle = 2, 4, 2       # 每个核四个数，依次是 user / system / idle / nice
    cores, size, ticks = ctypes.c_uint32(), ctypes.c_uint32(), ctypes.POINTER(ctypes.c_uint32)()
    try:
        libc = ctypes.CDLL(None)
        failed = libc.host_processor_info(libc.mach_host_self(), cpu_load_info,
                                          ctypes.byref(cores), ctypes.byref(ticks), ctypes.byref(size))
    except (OSError, AttributeError):
        return None
    if failed:
        return None
    counts = ticks[:size.value]
    this_task = ctypes.c_uint32.in_dll(libc, "mach_task_self_")
    libc.vm_deallocate(this_task, ticks, ctypes.c_size_t(size.value * ctypes.sizeof(ctypes.c_uint32)))      # 每问一次内核就新分一页，要还
    return sum(counts) - sum(counts[idle::states]), sum(counts)


def read_cpu_pct() -> Optional[float]:
    """这 CPU_SAMPLE_SEC 秒里所有核合起来忙了百分之几。"""
    fake = os.environ.get(FAKE_ENV)
    if fake is not None:
        try:
            fields = Path(fake).read_text(encoding="utf-8").split()
        except OSError:
            fields = []
        return _number(fields[4], float) if len(fields) > 4 else None
    before = cpu_ticks()
    time.sleep(CPU_SAMPLE_SEC)
    after = cpu_ticks()
    if before is None or after is None or after[1] <= before[1]:        # 32 位计数绕回去的那一次也当读不到
        return None
    return 100 * (after[0] - before[0]) / (after[1] - before[1])


def cpu_full_reading() -> Optional[str]:
    """CPU 满了返回读数（给人看），没满或读不到返回 None。"""
    percent = read_cpu_pct()
    return f"CPU {percent:.0f}%" if percent is not None and percent >= knob("HEAVY_CPU_FULL_PCT", 85) else None


def min_free_pct() -> float:
    return knob("HEAVY_MIN_FREE_PCT", 20)


def memory_refusal(readings: Readings, min_free: float) -> Optional[str]:
    """None = 内存允许放行；否则是不放行的原因。读不到的项不拦（fail-open，同 gate_load.py）。"""
    if readings.pressure is not None and readings.pressure != PRESSURE_NORMAL:
        return f"内存压力等级 {readings.pressure}（1 正常 / 2 警告 / 4 危急）"
    if readings.free_pct is not None and readings.free_pct < min_free:
        return f"空闲内存 {readings.free_pct:.0f}% 低于 {min_free:.0f}%"
    return None


# ───────────────────────── 排队 ─────────────────────────

class Ticket:
    """自己的排队票（在 running/ 里的是占着的位子）：持独占锁直到 close()。"""

    def __init__(self, queue: Path, priority: str, label: str, holder_pid: int, command: list[str], **more):
        self.record = {"pid": holder_pid, "session": os.environ.get(SESSION_ENV, ""), "label": label, "priority": priority,
                       "enqueued": now_iso(), "command": command, **more}
        stem = f"{PRIORITIES[priority]}-{time.time_ns():020d}-{os.getpid()}"
        temp = queue / f".{stem}.tmp"
        self.path = queue / f"{stem}.json"
        self.fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        os.write(self.fd, json.dumps(self.record, ensure_ascii=False).encode())
        os.rename(temp, self.path)

    def close(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()
        os.close(self.fd)


def live_tickets(queue: Path, mine: Optional[Path]) -> list[Path]:
    """按出队顺序返回活着的票；顺手删掉主人已死的票。"""
    alive = []
    for path in sorted(queue.glob("*.json")):
        if path == mine:
            alive.append(path)
            continue
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            alive.append(path)
        else:
            with contextlib.suppress(FileNotFoundError):   # 另一个探活者抢先删了
                path.unlink()
        finally:
            os.close(fd)
    return alive


def age_of(path: Path) -> float:
    """这张票建了多少秒。"""
    return time.time() - int(path.name.split("-")[1]) / 1e9


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def try_lock(fd: int) -> bool:
    """试着拿独占锁，拿到就留着（True）。探测和加锁必须是同一步：分两步时 status 的探测能插进中间。"""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def slot_is_held(directory: Path) -> bool:
    """用共享锁探：几个进程同时探，不会互相当成有人占着。"""
    with open(directory / "slot.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def holder_summary(holder: dict) -> str:
    if not holder:
        return "（占槽者没留记录）"
    return f"{holder.get('label', '?')}（pid {holder.get('pid', '?')}，{holder.get('started', '?')} 起）"


def append_history(directory: Path, record: dict) -> None:
    with open(directory / "history.log", "a", encoding="utf-8") as log:
        log.write(json.dumps({**record, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")


def wait_for_slot(slot_fd: int, *, priority: str, label: str, holder_pid: int, wait_max: float,
                  command: list[str], hint: str = "", bid: Optional[worker_bid.Bid] = None) -> Optional[str]:
    """排队直到拿到槽：返回 None，此时 slot_fd 上持有独占锁。工作机先接下了：返回那边的任务号，不占槽。都没有就抛 SlotError。
    hint 只在第一次播报时带上。"""
    directory = slot_dir()
    poll = knob("HEAVY_POLL", 10) or 0.1
    report_every = knob("HEAVY_REPORT", 300)
    min_free = min_free_pct()
    mem_wait_max = knob("HEAVY_MEM_WAIT_MAX", 1800)
    min_disk = knob("HEAVY_MIN_DISK_GB", 20)

    ticket = Ticket(directory / "queue", priority, label, holder_pid, command, inside=os.environ.get(ADMITTED_ENV, ""))
    start = time.monotonic()
    last_report = None
    mem_refused_since = None
    has_had_disk = False
    try:
        while True:
            job = bid.poll() if bid else None
            if job:
                return job
            is_worker_waiting = bid is not None and bid.is_alive()
            readings = read_readings()      # 每轮重读：等工作机的时候磁盘腾出来了，就该在本机跑，不能一直占着队头
            is_disk_short = readings.disk_free_gb is not None and readings.disk_free_gb < min_disk
            has_had_disk = has_had_disk or not is_disk_short
            if not (has_had_disk or is_worker_waiting):     # 够过一次就算排上了：别的任务写临时文件的一时波动，不该把排了很久的赶出去
                raise SlotError(f"磁盘只剩 {readings.disk_free_gb:.0f}G，低于 {min_disk:.0f}G，不放行（硬跑会写不了临时文件、报假红）。"
                                "先腾空间：du -sh ~/artifacts/*/tmp ~/.wt/* | sort -h | tail；不用的工作树 wt rm / wt park")
            now = time.monotonic()
            live = live_tickets(directory / "queue", ticket.path)
            ahead = live.index(ticket.path)
            reason = "磁盘不够，只等工作机" if is_disk_short and is_worker_waiting else None
            if reason is None and ahead == 0 and try_lock(slot_fd):
                reason = memory_refusal(readings, min_free)
                if reason is None:
                    break
                mem_refused_since = mem_refused_since if mem_refused_since is not None else now
                if now - mem_refused_since >= mem_wait_max:
                    print(f"heavy-slot: ⚠ {reason}，已等满 {mem_wait_max:.0f}s，照常放行（{readings.describe()}）",
                          file=sys.stderr)
                    break
                fcntl.flock(slot_fd, fcntl.LOCK_UN)
            waited = now - start
            wait_on = reason or f"占槽：{holder_summary(read_json(directory / 'holder.json'))}，前面 {ahead} 个"
            if waited >= wait_max:
                raise SlotError(f"排队 {waited:.0f}s 没拿到槽（上限 {wait_max:.0f}s）；{wait_on}。"
                                f"看全貌：python3 {Path(__file__).resolve()} status")
            if last_report is None or now - last_report >= report_every:
                print(f"heavy-slot: [{label}] 排队 {waited:.0f}s，{wait_on}{hint if last_report is None else ''}", file=sys.stderr)
                last_report = now
            pause = bid.pause if bid else time.sleep
            pause(poll)
    finally:
        ticket.close()

    job = bid.withdraw() if bid else None       # 槽到手了才撤：先撤的话，槽又被别人抢走就两头落空
    if job:
        fcntl.flock(slot_fd, fcntl.LOCK_UN)
        return job
    waited = round(time.monotonic() - start, 1)
    record = {"pid": holder_pid, "session": ticket.record["session"], "inside": ticket.record["inside"], "label": label,
              "priority": priority, "started": now_iso(), "started_epoch": time.time(), "waited_sec": waited,
              "started_under_memory_pressure": reason is not None, "readings": readings._asdict(), "command": command}
    (directory / "holder.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    append_history(directory, {**record, "where": "mac"})
    if waited >= 1:
        print(f"heavy-slot: [{label}] 拿到槽，排队 {waited:.0f}s（{readings.describe()}）", file=sys.stderr)
    return None


# ───────────────────────── 放行口 ─────────────────────────

class Running(NamedTuple):
    label: str
    session: str
    seconds: float


def running_here(directory: Path) -> list[Running]:
    """本机在跑的：放行口放出来的，和占着槽的那个。一个任务只算一次：放行口里面又走放行口的，算外面那层；
    里面去排重任务槽的，外面那层只是在等它，不算。"""
    holder = read_json(directory / "holder.json") if slot_is_held(directory) else {}
    wanting_slot = {task.get("inside") for task in (holder, *map(read_json, live_tickets(directory / "queue", None)))}
    places = [(path, read_json(path)) for path in live_tickets(directory / "running", None)]
    tasks = [Running(place.get("label", "?"), place.get("session", ""), age_of(path))
             for path, place in places if not place.get("inside") and str(place.get("pid")) not in wanting_slot]
    if holder:
        tasks.append(Running(holder.get("label", "?"), holder.get("session", ""), time.time() - holder.get("started_epoch", 0)))
    return [task for task in tasks if task.seconds < SERVICE_AFTER_SEC]


def crowd_refusal(running: list[Running]) -> Optional[str]:
    """None = 还能再放一个；否则是先不放的原因。"""
    if len(running) < RUNNING_MAX:
        return None
    return f"本机已经有 {len(running)} 个在跑（{'、'.join(task.label for task in running)}），跑完一个再放"


def count_ahead(queue: Path, mine: Path, running: list[Running]) -> int:
    """前面还有几个。依次看：在跑的太多时，放行口里面又走放行口的先走，它外面那层占着位子在等它（不多时不让它先，不然一个脚本里
    连着十几条，外面的一条都插不进来）；会话在本机跑着的越少越先走，不然一个会话连着派十几个，别的会话就都堵在后面；都一样就先来先得。"""
    held = collections.Counter(task.session for task in running)
    is_crowded = crowd_refusal(running) is not None

    def turn(path: Path) -> tuple[bool, int, str]:
        ticket = read_json(path)
        return is_crowded and not ticket.get("inside"), held[ticket.get("session", "")], path.name

    own = turn(mine)
    return sum(turn(path) < own for path in live_tickets(queue, mine))


def seconds_until_settled(last_admission: dict, settle: float) -> float:
    """离上一次放行还差几秒才满间隔。没有记录、或记录在未来（时钟被往回拨过）都算已满，不能因此一直等。"""
    since = time.time() - last_admission.get("admitted_epoch", 0)
    return settle - since if 0 <= since < settle else 0.0


def wait_for_admission(*, label: str, wait_max: float, crowd_wait_max: float, command: list[str], hint: str = "",
                       bid: Optional[worker_bid.Bid] = None, only_now: bool = False) -> tuple[Optional[str], Optional[Ticket]]:
    """等到可以起为止：返回 (None, 在本机占的位子)，已记下放行时刻。位子的 fd 可继承，命令和它的子进程都退出了才让出来。
    工作机先接下了：返回 (那边的任务号, None)。等满仍危急抛 SlotError。only_now：不等，这一刻起不了就抛 NotNow。"""
    directory = slot_dir()
    record_path = directory / "admit.json"
    poll = knob("HEAVY_POLL", 10) or 0.1
    report_every = knob("HEAVY_REPORT", 300)
    settle = knob("HEAVY_ADMIT_SETTLE", 15)
    min_free = min_free_pct()
    inside = os.environ.get(ADMITTED_ENV, "")

    lock_fd = os.open(directory / "admit.lock", os.O_RDWR | os.O_CREAT, 0o644)
    ticket = Ticket(directory / "admit-queue", "adhoc", label, os.getpid(), command, inside=inside)
    last_report = None
    waited = crowded_sec = 0.0                  # 排了多久；其中多久是因为太挤（两次看之间的整段，都按后一次看到的算）
    try:
        while True:
            job = bid.poll() if bid else None
            if job:
                return job, None
            running = running_here(directory)
            is_crowded = not inside and crowd_refusal(running) is not None
            waited, before = age_of(ticket.path), waited
            crowded_sec += (waited - before) * is_crowded
            patience = crowd_wait_max if is_crowded else max(wait_max, min(crowded_sec + wait_max, crowd_wait_max))
            has_expired = waited >= patience
            ahead = count_ahead(directory / "admit-queue", ticket.path, running)
            wait_on = f"前面还有 {ahead} 个在等放行"
            settle_left = 0.0
            # 等满了就不看排第几：排在前面的可能愿意久等，也可能被挂起了（Ctrl-Z），一直不动
            if (ahead == 0 or has_expired) and try_lock(lock_fd):
                readings = read_readings()
                # 拿到锁再数一遍：上面数过之后，可能又放行了一个
                reason = memory_refusal(readings, min_free) or (None if inside else crowd_refusal(running_here(directory)))
                if has_expired and readings.pressure == PRESSURE_CRITICAL:
                    raise SlotError(f"等了 {waited:.0f}s（上限 {patience:.0f}s），{reason}，不放行（{readings.describe()}）。"
                                    f"现在起只会把整机压垮，过会儿再试{hint}")
                settle_left = seconds_until_settled(read_json(record_path), settle)
                if settle_left == 0 and (reason is None or has_expired):
                    record_path.write_text(json.dumps({"pid": os.getpid(), "label": label, "admitted": now_iso(),
                                                       "admitted_epoch": time.time()}, ensure_ascii=False), encoding="utf-8")
                    place = Ticket(directory / "running", "adhoc", label, os.getpid(), command, inside=inside)
                    os.set_inheritable(place.fd, True)
                    break
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                wait_on = reason or f"刚放行过一个，还差 {settle_left:.0f}s 满 {settle:.0f}s 间隔"
            if only_now:
                raise NotNow
            now = time.monotonic()
            if last_report is None or now - last_report >= report_every:
                print(f"heavy-slot: [{label}] 等放行 {waited:.0f}s，{wait_on}{hint if last_report is None else ''}", file=sys.stderr)
                last_report = now
            pause = bid.pause if bid else time.sleep
            pause(min(seconds for seconds in (poll, settle_left, patience - waited) if seconds > 0))
    finally:
        ticket.close()
        os.close(lock_fd)

    job = bid.withdraw() if bid else None
    if job:
        place.close()
        return job, None
    if reason is not None:
        print(f"heavy-slot: ⚠ {reason}，已等满 {patience:.0f}s，照常放行（{readings.describe()}）", file=sys.stderr)
    elif waited >= 1:
        print(f"heavy-slot: [{label}] 放行，等了 {waited:.0f}s（{readings.describe()}）", file=sys.stderr)
    return None, place


def admission_limits(wait_max: Optional[float]) -> dict[str, float]:
    """调用方说了最多等多久，就两种等法都按它的。"""
    if wait_max is not None:
        return {"wait_max": wait_max, "crowd_wait_max": wait_max}
    return {"wait_max": knob("HEAVY_ADMIT_WAIT_MAX", 90), "crowd_wait_max": knob("HEAVY_CROWD_WAIT_MAX", 600)}


# ───────────────────────── 两边一起排 ─────────────────────────

def has_piped_stdin() -> bool:
    """标准输入接了管道或文件：命令多半要读它，送不过去。"""
    try:
        mode = os.fstat(sys.stdin.fileno()).st_mode
    except (AttributeError, ValueError, OSError):       # 标准输入关着
        return False
    if stat.S_ISSOCK(mode):         # 会话起的命令，标准输入可能是一直开着、没有数据的套接字
        return bool(select.select([sys.stdin], [], [], 0)[0])
    return stat.S_ISFIFO(mode) or stat.S_ISREG(mode)


def worker_head_start(route: worker_route.Route) -> float:
    """先让工作机抢多少秒。整套测试给得长：它在本机要跑十来分钟、几个 G，而工作机一套接一套，按平时的来法九成 4 分钟内能轮到。"""
    return knob("HEAVY_WORKER_HEAD_START", 300 if route.is_suite else 30)


def plan_for_worker(args, command: list[str], label: str) -> tuple[Optional[worker_route.Route], str]:
    """(去工作机的话在那边怎么跑, 去不了时给调用方的提示)。只能在本机跑时第一项是 None。"""
    if not worker_bid.WORKER_RUN.is_file() or getattr(args, "priority", None) == "deploy":
        return None, ""
    wants_here = args.here or args.why
    if has_piped_stdin():
        return None, "" if wants_here else "。没去工作机：标准输入接着管道或文件，送不过去；命令不读它的话，末尾加 < /dev/null"
    try:
        route = worker_route.plan(command, Path.cwd(), anywhere=args.anywhere)
    except worker_route.StayHere as reason:
        return None, "" if wants_here else (f"。没去工作机：{reason}；它要是只用到仓里的代码、不碰本机别的东西，"
                                            "就在 -- 前面加 --anywhere，两边一起排")
    if args.why:
        append_history(slot_dir(), {"label": label, "started": now_iso(), "where": "mac", "why": args.why, "command": command})
        return None, ""
    if args.here:
        print(f"heavy-slot: [{label}] 这条能去工作机，只写 --here 不算数，照常两边排；非在本机跑不可就写 --here --why <原因>", file=sys.stderr)
    return route, ""


def run_admitted(command: list[str], label: str) -> Optional[int]:
    """在本机跑一条小命令（复核用）：只过放行口、不占槽，跑完返回退出码；内存一直危急、等满了也起不了，返回 None。"""
    give_up = time.monotonic() + knob("HEAVY_MEM_WAIT_MAX", 1800)       # 大头已经在工作机上跑完了，多等一会儿比整条重来便宜
    while True:
        try:
            _, place = wait_for_admission(label=label, command=command, **admission_limits(None))
        except SlotError as err:
            print(f"heavy-slot: {err}", file=sys.stderr)
            if time.monotonic() >= give_up:
                return None
        else:
            with contextlib.closing(place):
                done = subprocess.run(command, stdin=subprocess.DEVNULL, env={ADMITTED_ENV: str(os.getpid()), **os.environ}, check=False)
            return worker_bid.exit_status(done.returncode)


def run_on_either(route: worker_route.Route, *, label: str, wait_max: float, head_start: float,
                  wait_here: Callable[[Optional[worker_bid.Bid]], Optional[str]]) -> Optional[int]:
    """两边一起排。在工作机上跑完了返回退出码；轮到本机了返回 None，由调用方起命令。wait_here 是本机这边的排队。"""
    with tempfile.TemporaryDirectory(prefix="heavy-slot-", dir=Path("/tmp").resolve()) as cache_dir:
        while route:
            asked = time.monotonic()
            bid = worker_bid.Bid(route, label=label, cache_dir=Path(cache_dir), wait_max=head_start + wait_max)
            bid.wait_result(head_start)     # 先不入队：排在队头却不抢槽，会白白挡住后面的
            try:
                job = wait_here(bid)
            except SlotError:
                job = bid.withdraw()
                if not job:
                    raise
            if not job:
                print(f"heavy-slot: [{label}] 轮到本机了，在本机跑", file=sys.stderr)
                return None
            record = {"label": label, "started": now_iso(), "waited_sec": round(time.monotonic() - asked, 1), "where": "worker",
                      "job": job, "command": route.command}
            exit_code = worker_bid.follow(job)
            verdict = worker_bid.settle(route, job, exit_code, Path(cache_dir), lambda command: run_admitted(command, label))
            append_history(slot_dir(), {**record, "ended": now_iso(), "exit_code": exit_code, "final": verdict.exit_code})
            if verdict.exit_code is not None:
                return verdict.exit_code
            route = verdict.next_route
    wait_here(None)
    return None


# ───────────────────────── 子命令 ─────────────────────────

def wrapped_command(args) -> list[str]:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise SlotError(f"{args.cmd} 后面要跟 -- <命令…>")
    return command


def exec_command(command: list[str]) -> int:
    """成功不返回：本进程变成被包命令。"""
    try:
        os.execvp(command[0], command)
    except OSError as err:
        print(f"heavy-slot: 起不来 {command[0]}：{err}", file=sys.stderr)
        return 127


def cmd_run(args) -> int:
    command = wrapped_command(args)
    if not os.environ.get(HELD_ENV):
        label = args.label or Path(command[0]).name
        fd = os.open(lockfile_path(), os.O_RDWR | os.O_CREAT, 0o644)
        route, hint = plan_for_worker(args, command, label)

        def wait_here(bid: Optional[worker_bid.Bid] = None) -> Optional[str]:
            return wait_for_slot(fd, priority=args.priority, label=label, holder_pid=os.getpid(), wait_max=args.wait_max,
                                 command=command, hint=hint, bid=bid)

        if route is None:
            wait_here()
        else:
            exit_code = run_on_either(route, label=label, wait_max=args.wait_max, head_start=worker_head_start(route),
                                      wait_here=wait_here)
            if exit_code is not None:
                return exit_code
        os.set_inheritable(fd, True)
        os.environ[HELD_ENV] = label
    return exec_command(command)


def why_worker_first(route: worker_route.Route, cpu_full: Optional[str]) -> Optional[str]:
    """本机这一刻起得了，也先问工作机的原因；None = 不用先问。别的检查只看 CPU：它们在那边红了没有本机复核兜着。"""
    if cpu_full:
        return f"本机 {cpu_full}"
    if route.is_suite:
        return "整套测试"
    own_places = int(ADMITTED_ENV in os.environ)        # 套在放行口里的，外面那层占的位子是自己的，不是「别的」
    return "本机还有别的在跑" if route.pytest_args is not None and len(running_here(slot_dir())) > own_places else None


def admit_on_either(args, command: list[str], label: str) -> Optional[int]:
    """在工作机上跑完了返回退出码；本机放行了返回 None，由调用方起命令。"""
    limits = admission_limits(args.wait_max)
    cpu_full = cpu_full_reading()
    route, hint = plan_for_worker(args, command, label)
    wait = functools.partial(wait_for_admission, label=label, command=command, hint=hint, **limits)
    if route is None:
        wait()
        return None
    why_first = why_worker_first(route, cpu_full)
    if why_first:
        head_start = worker_head_start(route)
        print(f"heavy-slot: [{label}] {why_first}，先问工作机，{head_start:.0f}s 内没接下就两边一起等", file=sys.stderr)
    else:
        head_start = 0
        # 先排上队再看能不能起：几条同时进来时，只看一眼「前面有没有人」会全都以为没人，然后在本机排成一串
        with contextlib.suppress(NotNow):
            wait(only_now=True)
            return None
    return run_on_either(route, label=label, wait_max=sum(limits.values()), head_start=head_start,
                         wait_here=lambda bid: wait(bid=bid)[0])


def cmd_admit(args) -> int:
    command = wrapped_command(args)
    if not os.environ.get(HELD_ENV):
        label = args.label or Path(command[0]).name
        exit_code = admit_on_either(args, command, label)
        if exit_code is not None:
            return exit_code
        os.environ.setdefault(ADMITTED_ENV, str(os.getpid()))
    return exec_command(command)


def cmd_acquire(args) -> int:
    if os.environ.get(HELD_ENV):
        return 0
    try:
        os.fstat(args.fd)
    except OSError:
        raise SlotError(f"fd {args.fd} 没打开：调用方要先 exec {args.fd}>>\"$(heavy_slot.py lockfile)\"")
    wait_for_slot(args.fd, priority=args.priority, label=args.label or "acquire", holder_pid=args.holder_pid,
                  wait_max=args.wait_max, command=["(shell)", str(args.holder_pid)])
    return 0


def pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ValueError, TypeError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def collect_status() -> dict:
    """status 的全部内容。queue 按出队顺序，admit_queue 按入队先后；held 为 False 时 holder 是上一个占槽的（从没有过就是空）。
    running：本机在跑的，算进「同时跑几个」的那些（含占着槽的），seconds 是跑了多久。memory_refusal：槽空着、轮到了却还不放行的内存原因，None = 内存不拦。"""
    directory = slot_dir()
    holder = read_json(directory / "holder.json")
    readings = read_readings()
    return {
        "held": slot_is_held(directory),
        "holder": holder,
        "holder_alive": bool(holder) and pid_alive(holder.get("pid")),
        "queue": [read_json(path) for path in live_tickets(directory / "queue", None)],
        "admit_queue": [read_json(path) for path in live_tickets(directory / "admit-queue", None)],
        "running": [task._asdict() for task in running_here(directory)],
        "last_admission": read_json(directory / "admit.json"),
        "memory_refusal": memory_refusal(readings, min_free_pct()),
        "readings": readings._asdict(),
    }


def cmd_status(args) -> int:
    status = collect_status()
    if args.json:
        print(json.dumps(status, ensure_ascii=False))
        return 0
    holder, tickets = status["holder"], status["queue"]
    if status["held"]:
        print(f"占槽：{holder_summary(holder)}")
        if holder and not status["holder_alive"]:
            waiters = {str(t.get("pid")) for t in tickets}
            try:
                out = subprocess.run(["lsof", "-t", str(lockfile_path())], capture_output=True, text=True,
                                     timeout=30, check=False).stdout.split()
            except (OSError, subprocess.TimeoutExpired):
                out = []
            keepers = [pid for pid in out if pid not in waiters]
            print(f"  ⚠ 记录里的占槽进程已退出，锁还被继承了 fd 的子进程拿着：{' '.join(keepers) or '（lsof 没列出）'}"
                  "（ps -o pid,command -p <pid> 看是谁；多半是任务拉起后没收的常驻进程）")
    else:
        last = f"；上一个：{holder.get('label')}（{holder.get('started')} 起）" if holder else ""
        print(f"槽空闲{last}")
    for index, ticket in enumerate(tickets, 1):
        print(f"  排队 {index}：{ticket.get('label', '?')} [{ticket.get('priority', '?')}] pid {ticket.get('pid', '?')}，"
              f"{ticket.get('enqueued', '?')} 入队")
    running = "、".join(f"{task['label']} {task['seconds'] / 60:.0f} 分钟" for task in status["running"])
    print(f"本机在跑：{len(status['running'])} 个{'（' + running + '）' if running else ''}")
    waiting, last_admission = status["admit_queue"], status["last_admission"]
    names = "、".join(f"{t.get('label', '?')} pid {t.get('pid', '?')}" for t in waiting)
    last_seen = f"{last_admission['admitted']}（{last_admission['label']}）" if last_admission else "没有记录"
    print(f"等放行（admit）：{len(waiting)} 个{'（' + names + '）' if names else ''}；上次放行：{last_seen}")
    print(Readings(**status["readings"]).describe())
    return 0


def cmd_lockfile(_args) -> int:
    print(lockfile_path())
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="全机重任务槽（说明见文件头）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("run", "admit", "acquire"):
        p = sub.add_parser(name)
        if name != "admit":
            p.add_argument("--priority", choices=sorted(PRIORITIES, key=PRIORITIES.get), default="adhoc")
        p.add_argument("--label", default="")
        p.add_argument("--wait-max", type=float, default=None)
        p.add_argument("--fail-exit", type=int, default=DEFAULT_FAIL_EXIT)
        if name in ("run", "admit"):
            place = p.add_mutually_exclusive_group()
            place.add_argument("--here", action="store_true")
            place.add_argument("--anywhere", action="store_true")
            p.add_argument("--why", default="")
            p.add_argument("command", nargs=argparse.REMAINDER)
        else:
            p.add_argument("--fd", type=int, required=True)
            p.add_argument("--holder-pid", type=int, required=True)
    sub.add_parser("status").add_argument("--json", action="store_true")
    sub.add_parser("lockfile")
    args = parser.parse_args(argv)
    fail_exit = getattr(args, "fail_exit", DEFAULT_FAIL_EXIT)
    try:
        if args.cmd in ("run", "acquire") and args.wait_max is None:
            args.wait_max = knob("HEAVY_QUEUE_TIMEOUT", 3600)
        return {"run": cmd_run, "admit": cmd_admit, "acquire": cmd_acquire, "status": cmd_status,
                "lockfile": cmd_lockfile}[args.cmd](args)
    except SlotError as err:
        print(f"heavy-slot: {err}", file=sys.stderr)
        return fail_exit


if __name__ == "__main__":
    sys.exit(main())
