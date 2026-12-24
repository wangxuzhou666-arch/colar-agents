#!/usr/bin/env python3
"""worker_run.py 在工作机上、沙箱外执行的那一半（以 colar 的身份）。每次由 Mac 经 SSH 标准输入送过去现编译现跑，两边版本永远一致；
唯一落盘的一份是给自动上锁的定时器用的（install_idle_lock）。
纯标准库；工作机是 Python 3.12，但 Mac 侧要 import 这里的常量、离线测试要在 Mac 上跑这里的判据，所以保持 3.9 可跑。

协议：标准输入第一行 = 源码字节数，接着是源码，再一行 = JSON 请求（action + 字段）。用户给的值全在请求里，不进远端命令行。
  普通动作：标准输出一行 JSON，{"ok": …} 或 {"error": 原因, "kind": "locked" | "busy" | "failed"}。
  流式动作（follow / pull / bootstrap）：标准输出是日志 / tar.gz / 进度，结尾那行 JSON 走标准错误。

磁盘布局（全在加密盘上）：
  /work/repos/<仓名>.git        colar 的 bare 仓。refs/worker/jobs/<任务号>/… 每任务一组；refs/worker/known/… = 上次的基准提交和主干，
                                任务引用清掉以后，下次 push 靠它们找共同祖先，不用整仓重传
  /work/jobs/<任务号>/          控制文件（700）：job.json · output.log · exit（systemd 写）· cancelled，任务看不见；
                                inside.py · plan.json（任务只读）· prepare.log · began · changes（任务能写，见 worker_run_inside.py）
  /work/jobs/.waiting/<任务号>  等准入的登记：在等 memory 还是 gpu、要多少内存、从什么时候开始等
  /work/boxes/<仓名>/           任务能写的唯一地方：cache/（同仓的任务共用）和 <任务号>/{home,tmp}。<任务号> 这一层归 colar：
                                归任务的话，它能把里面的 tmp 换成链接，systemd 绑定时会跟过去
  /work/boxes/.trash/<任务号>   不要的检出先挪到这，由一个独立的服务慢慢删（empty_trash）

沙箱（sandbox_properties）里不直观的几处：
  · 路径和 Mac 一样：home 绑到 Mac 家目录的同一个路径，cache 绑在它的 .cache 上，tmp 绑到 /tmp、/var/tmp、/private/tmp。
    检出就放在 Mac 上仓根的那个路径，配置和脚本里写死的绝对路径照样能用。
  · 不用 systemd 的 PrivateTmp：它建在没加密的系统盘上。
  · fsync 一类的落盘调用直接返回成功：加密盘上一次 13 毫秒，数据库测试会慢好几倍；任务的数据用完即弃，断电重跑就是。
  · PrivateUsers：所有任务共用 job 这一个用户，靠它让并行的任务读不到彼此的 /proc/<pid>/root 和内存。
  · 日志、退出码文件由 systemd 以 root 打开 / 写入，任务自己改不了。
  · 网络只能去公网：局域网和 Tailscale 的网段全拦（Mac 就在里面），只放行 DNS。IPv6 整个不给，因为 Mac 万一有公网 IPv6 地址，
    按网段挡不住。内核不支持这项过滤时 systemd 会照常放行，所以真机测试里有一条专门去连 Mac。
"""
from __future__ import annotations

import calendar
import contextlib
import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import NamedTuple, Optional

WORK = Path("/work")
REPOS, JOBS, BOXES = WORK / "repos", WORK / "jobs", WORK / "boxes"
WAITING = JOBS / ".waiting"
TRASH = BOXES / ".trash"
LOCK_PATH = "/run/lock/worker-run.lock"
VAULT_IMAGE, VAULT_NAME = "/home/colar/vault.img", "vault"
VAULT_DEVICE = f"/dev/mapper/{VAULT_NAME}"
MOUNT_OPTIONS = "noatime,nodev,nosuid"
CGROUPS = Path("/sys/fs/cgroup/system.slice")
UNIT_PREFIX = "worker-job-"
TRASH_UNIT = "worker-trash.service"
JOB_USER = "job"
JOB_REFS = "refs/worker/jobs/"
TASK_WRITES = ("prepare.log", "began", "changes")
KNOWN_REFS = "refs/worker/known/"
WAITER_ALIVE_SEC = 30          # 等待者每几秒来问一次；这么久没来问就当它已经走了
JUMP_QUEUE_SEC = 600           # 等内存等到这么久，后来的就不许再插它的队
STOP_TIMEOUT_SEC = 15
MIN_FREE_BYTES = 40 * 1024 ** 3        # 剩得比这少就开始从最旧的清
REFUSE_BELOW_BYTES = 5 * 1024 ** 3      # 清完还比这少就不接任务
JUST_ENDED_SEC = 3600          # 腾地方时不动刚结束的：结果可能正在往回取
IDLE_LOCK_SEC = 1800
ACTIVITY = Path("/run/lock/worker-run.activity")       # 修改时间 = 上次有人用加密盘。status 不算，塔台每几秒就问一次
# 经 timeout 起：驱动出问题时它会一直不返回；Windows 换驱动、WSL 还没重启时它可能不在。两种都只是没有输出，不影响别的读数
GPU_QUERY = ["timeout", "-k", "1", "4", "/usr/lib/wsl/lib/nvidia-smi",
             "--query-gpu=name,memory.used,memory.total,utilization.gpu", "--format=csv,noheader,nounits"]
PRIVATE_NETWORKS = "10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 ::/0"
CORE_PATTERN = Path("/proc/sys/kernel/core_pattern")
SWAPS = Path("/proc/swaps")
RESOLV_CONF = Path("/etc/resolv.conf")
SYSCTL_FILE = Path("/etc/sysctl.d/60-worker-run.conf")
# WSL 默认把崩溃进程的内存经 /wsl-capture-crash 写到 Windows 的临时目录，那块盘没加密
SYSCTL_TEXT = "# worker_run.py bootstrap: keep crash dumps off the unencrypted Windows disk\nkernel.core_pattern = core\n"

APT_PACKAGES = (
    "age bc build-essential curl ffmpeg git jq keepassxc locales lsof pkg-config procps python3-pip python3-venv ripgrep rsync "
    "sqlite3 tzdata unzip xauth xvfb xz-utils zsh fonts-liberation fonts-noto-cjk fonts-noto-color-emoji fonts-wqy-zenhei "
    # 下面是 Playwright 的 Chromium 在 Ubuntu 24.04 上要的系统库
    "libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 "
    "libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1 libxext6 libxfixes3 "
    "libxkbcommon0 libxrandr2").split()
TOOLS_DIR = Path("/opt/worker-run")
BOOTSTRAP_MARK = TOOLS_DIR / "bootstrap-version"
IDLE_LOCK_SCRIPT = TOOLS_DIR / "worker_run_remote.py"
IDLE_UNITS = {
    "worker-idle-lock.service": f"""[Unit]
Description=worker-run: lock the vault when idle

[Service]
Type=oneshot
User=colar
ExecStart=/usr/bin/python3 -I {IDLE_LOCK_SCRIPT} idle-lock
""",
    "worker-idle-lock.timer": """[Unit]
Description=worker-run: check every few minutes whether the vault is idle

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
""",
}


class Tool(NamedTuple):
    name: str
    url: str
    sha256: str
    binaries: list[str]        # 解包目录里的相对路径，各在 /usr/local/bin 挂一个链接


# 版本和 Mac 上的一致；sha256 取自官方发布页。升级 = 改版本号和 sha256 后重跑 bootstrap
TOOLS = [
    Tool("node-24.13.0", "https://nodejs.org/dist/v24.13.0/node-v24.13.0-linux-x64.tar.gz",
         "6223aad1a81f9d1e7b682c59d12e2de233f7b4c37475cd40d1c89c42b737ffa8",
         ["bin/node", "bin/npm", "bin/npx", "bin/corepack"]),
    Tool("uv-0.13.5", "https://github.com/astral-sh/uv/releases/download/0.13.5/uv-x86_64-unknown-linux-gnu.tar.gz",
         "f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f", ["uv", "uvx"]),
]


class WorkerError(Exception):
    """办不成，原因给人看。kind 决定 Mac 侧怎么处理：locked → 解锁重试；busy → 现在不行、以后可以；failed → 出错。"""

    def __init__(self, message: str, kind: str = "failed"):
        super().__init__(message)
        self.kind = kind


# ───────────────────────── 加密盘 ─────────────────────────

def vault_state() -> str:
    """unlocked / opened（映射开了没挂载）/ locked / missing（容器不在）/ foreign（/work 上挂着别的东西）。
    只读 /proc 和 /sys：status 每几秒来一次，用 sudo 会把系统日志刷满。"""
    devices = [line.split()[0] for line in Path("/proc/self/mounts").read_text().splitlines() if line.split()[1] == str(WORK)]
    if devices:
        return "unlocked" if devices[-1] == VAULT_DEVICE else "foreign"
    if any(path.read_text().strip() == VAULT_NAME for path in Path("/sys/block").glob("dm-*/dm/name")):
        return "opened"
    return "locked" if os.path.exists(VAULT_IMAGE) else "missing"


def require_unlocked() -> None:
    state = vault_state()
    if state in ("locked", "opened"):
        raise WorkerError("加密盘没解锁", kind="locked")
    if state != "unlocked":
        raise WorkerError(f"加密盘状态不对：{state}")
    ACTIVITY.touch()


@contextlib.contextmanager
def exclusive():
    """准入、挂载、上锁互斥。锁文件不能放 /work：它自己开着就会让卸载失败。"""
    with open(LOCK_PATH, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def run_as_root(*argv: str) -> None:
    """参数经标准输入交给 xargs：sudo 会把整条命令行记进系统盘（没加密）的日志，这样日志里没有仓名和路径。"""
    done = subprocess.run(["sudo", "-n", "xargs", "-0", argv[0]], input="\0".join(argv[1:]), text=True, capture_output=True,
                          check=False)
    if done.returncode != 0:
        raise WorkerError(f"{argv[0]} 失败：{done.stderr.strip()}")


def mount_vault(_request: dict) -> dict:
    """只管「映射已打开、还没挂载」这一步；送钥匙（cryptsetup open）由 Mac 单独发起，不经过这里。
    顺手关掉 swap：它在没加密的盘上，每次重启又会开回来，而每次重启后要用到明文都得先过这一步。"""
    with exclusive():
        if vault_state() == "opened":
            run_as_root("swapoff", "-a")
            run_as_root("mount", "-o", MOUNT_OPTIONS, VAULT_DEVICE, str(WORK))
        ACTIVITY.touch()
        return {"state": vault_state()}


def holders_of_work() -> list[str]:
    script = f'for p in /proc/[0-9]*; do ls -l $p/cwd $p/root $p/exe $p/fd 2>/dev/null | grep -qE -- "-> {WORK}(/|$)" ' \
             '&& echo "pid ${p#/proc/} $(tr "\\0" " " < $p/cmdline | cut -c1-100)"; done; true'
    return subprocess.run(["sudo", "-n", "sh", "-c", script], capture_output=True, text=True, check=False).stdout.splitlines()


def unmount_everywhere() -> None:
    """WSL 的根挂载是 private：解锁期间启动的、带独立挂载视图的系统服务（polkitd 之类）各自留着一份 /work，外面卸载传不过去，
    设备就一直被占着、钥匙留在内核里。所以先卸自己这份（有人在用会失败），再逐个进到还挂着它的视图里卸。"""
    try:
        run_as_root("umount", str(WORK))
    except WorkerError as err:
        raise WorkerError("\n  ".join([f"/work 正被占用，没有上锁（{err}）", *holders_of_work()]), kind="busy") from err
    script = f'for p in /proc/[0-9]*; do grep -qs "{VAULT_DEVICE} " $p/mountinfo && nsenter --mount=$p/ns/mnt umount {WORK}; done; true'
    subprocess.run(["sudo", "-n", "sh", "-c", script], capture_output=True, check=False)     # 没卸干净的话，接下来关设备会失败并报出来


def lock_vault(request: dict) -> dict:
    with exclusive():
        running = running_ids()
        if running:
            raise WorkerError(f"有任务在跑，没有上锁：{' '.join(running)}", kind="busy")
        if request["idle_sec"] and time.time() - ACTIVITY.stat().st_mtime < request["idle_sec"]:
            raise WorkerError("刚有人用过，没有上锁", kind="busy")
        state = vault_state()
        if state == "locked":
            return {"already": True}
        if state not in ("unlocked", "opened"):
            raise WorkerError(f"加密盘状态不对，拒绝操作：{state}")
        if state == "opened":             # 上次没关成。先挂回来，和正常情况走同一条路
            run_as_root("mount", "-o", MOUNT_OPTIONS, VAULT_DEVICE, str(WORK))
        subprocess.run(["sudo", "-n", "systemctl", "stop", TRASH_UNIT], capture_output=True, check=False)     # 没删完的下次接着删
        unmount_everywhere()
        run_as_root("cryptsetup", "close", VAULT_NAME)
        state = vault_state()
    if state != "locked":
        raise WorkerError(f"上锁后校验失败：{state}")
    return {"already": False}


def lock_when_idle() -> None:
    """systemd timer 每几分钟跑一次。输出进系统盘的日志，所以原因一律不打印：里面可能有占用者的命令行。
    正在推代码的 git 进程工作目录就在 /work 里，卸载会失败，不用另外判断。"""
    has_terminal = subprocess.run(["pgrep", "-f", "^sshd[^ ]*: .*@pts/"], capture_output=True, check=False).returncode == 0
    if vault_state() not in ("unlocked", "opened"):      # opened：上次上锁停在半路，钥匙还在内核里，也得关掉
        return
    if running_ids() or has_terminal or not ACTIVITY.exists():
        ACTIVITY.touch()
        return
    try:
        lock_vault({"idle_sec": IDLE_LOCK_SEC})
    except WorkerError as err:
        print(f"没有上锁（{err.kind}）")
    else:
        print("空闲太久，已上锁")


# ───────────────────────── 任务记录 ─────────────────────────

def unit_cgroup(job_id: str) -> Path:
    return CGROUPS / f"{UNIT_PREFIX}{job_id}.service"


def running_ids() -> list[str]:
    """服务的 cgroup 还在 = 还有进程占着内存。任务号以时间开头，排序即先开始的在前。"""
    return sorted(path.name[len(UNIT_PREFIX):-len(".service")] for path in CGROUPS.glob(f"{UNIT_PREFIX}*.service"))


def read_job(job_id: str) -> dict:
    return json.loads((JOBS / job_id / "job.json").read_text(encoding="utf-8"))


def exit_outcome(exit_record: str, was_cancelled: bool) -> dict:
    """systemd 的「结果 退出方式 退出状态」→ 退出码。被信号杀掉的按 128+信号值，信号值要用 Linux 的，所以在工作机上算。
    服务的进程没能起来过（比如系统资源不够）时，后两项是空的。"""
    service_result, exit_kind, exit_status = [*exit_record.split(), "", ""][:3]
    if was_cancelled:
        return {"reason": "cancelled", "exit_code": 128 + signal.SIGTERM}
    if service_result == "oom-kill":
        return {"reason": "memory", "exit_code": 128 + signal.SIGKILL}
    if exit_kind == "exited":
        return {"reason": "exited", "exit_code": int(exit_status)}
    if not exit_kind:
        return {"reason": service_result, "exit_code": 1}
    return {"reason": f"signal {exit_status}", "exit_code": 128 + signal.Signals[f"SIG{exit_status}"]}


def job_outcome(job_id: str) -> dict:
    """state：preparing / running / done（带 reason、exit_code、changes）/ not_started（主命令没开始过就结束了）/
    lost（开始过，服务没了却没留下退出码：工作机重启过）/ missing。"""
    job_dir = JOBS / job_id
    if not job_dir.exists():
        return {"state": "missing"}
    is_alive = unit_cgroup(job_id).exists()        # 必须最先读：退出码、标记、改动清单都在 cgroup 消失之前写好
    has_begun = (job_dir / "began").stat().st_size > 0
    if is_alive:
        return {"state": "running" if has_begun else "preparing"}
    exit_record = (job_dir / "exit").read_text()
    if not exit_record.endswith("\n"):
        return {"state": "lost" if has_begun else "not_started", "reason": "lost"}
    ending = {"mem_bytes": read_job(job_id)["mem_bytes"], **exit_outcome(exit_record, (job_dir / "cancelled").exists())}
    if not has_begun:
        return {"state": "not_started", **ending}
    changes = (job_dir / "changes").read_text(encoding="utf-8")
    return {"state": "done", **ending, "began_ns": (job_dir / "began").stat().st_mtime_ns,
            "changes": json.loads(changes) if changes.endswith("\n") else None}


def git(repo: str, *argv: str, stdin_text: str = "") -> str:
    done = subprocess.run(["git", "--git-dir", str(REPOS / f"{repo}.git"), *argv], input=stdin_text, capture_output=True, text=True,
                          check=False)
    if done.returncode != 0:
        raise WorkerError(f"git {argv[0]} 失败：{done.stderr.strip()}")
    return done.stdout


def delete_job_refs(repo: str, job_id: str) -> None:
    git(repo, "update-ref", "--stdin", stdin_text=git(repo, "for-each-ref", "--format=delete %(refname)", JOB_REFS + job_id))


def empty_trash() -> None:
    """正有一个在删的话起不来，不用管：它会多看几遍，把后来的也带上。"""
    script = f"for round in 1 2 3; do rm -rf --one-file-system {TRASH}/*; done"
    subprocess.run(["sudo", "-n", "systemd-run", "--quiet", "--collect", f"--unit={TRASH_UNIT}", "sh", "-c", script],
                   capture_output=True, check=False)


def discard_job(job_id: str) -> None:
    """检出只是挪走：调用时多半拿着锁，当场删几棵大的，别的会话会等到超时。
    仓名从目录找，不靠 job.json：断电会留下空的 job.json，那样的记录也得清得掉。"""
    TRASH.mkdir(exist_ok=True)
    for box in BOXES.glob(f"[!.]*/{job_id}"):
        box.rename(TRASH / job_id)
        delete_job_refs(box.parent.name, job_id)
    shutil.rmtree(JOBS / job_id)
    empty_trash()


def orphan_jobs(cutoff: float) -> set[tuple[str, str]]:
    """推上来却没跑起来的（等准入时 Mac 断线了）。至少放一天：更近的可能还在排队。
    只有任务号里的时间（UTC）可用，它是 Mac 的钟；和天级的期限比，两边差十几秒无所谓。"""
    cutoff = min(cutoff, time.time() - 86400)
    orphans = set()
    for bare in REPOS.glob("*.git"):
        for ref in git(bare.stem, "for-each-ref", "--format=%(refname)", JOB_REFS).split():
            job_id = ref[len(JOB_REFS):].split("/")[0]
            pushed = calendar.timegm(time.strptime(job_id[:15], "%Y%m%d-%H%M%S"))
            if not (JOBS / job_id).exists() and pushed < cutoff:
                orphans.add((bare.stem, job_id))
    return orphans


def due_jobs(cutoff: float) -> list[str]:
    """过期的全部；/work 快满时再加上最旧的几个。真正删是放到后台做的，马上再问空间还是没变，所以一次只加几个，下次 run 接着清。"""
    running = running_ids()
    ended = sorted((path.stat().st_mtime, path.parent.name) for path in JOBS.glob("*/exit") if path.parent.name not in running)
    due = [job_id for ended_at, job_id in ended if ended_at < cutoff]
    if shutil.disk_usage(WORK).free < MIN_FREE_BYTES:
        due += [job_id for ended_at, job_id in ended if cutoff <= ended_at < time.time() - JUST_ENDED_SEC][:5]
    return due


def expire_jobs(days: float) -> dict:
    """一条记录、一个仓坏了（断电留下的半截文件之类）只跳过它自己：每个 run 都要走这里，抛出去就谁都派不了活了。"""
    cutoff = time.time() - days * 86400
    expired, broken = [], []
    with exclusive():                   # 几个 run 会同时走到这里，抢着删同一个任务会有一方报错
        for job_id in due_jobs(cutoff):
            try:
                discard_job(job_id)
            except (WorkerError, OSError) as err:
                broken.append(f"{job_id}：{err}")
            else:
                expired.append(job_id)
        try:
            for repo, job_id in orphan_jobs(cutoff):
                delete_job_refs(repo, job_id)
        except WorkerError as err:
            broken.append(str(err))
    return {"expired": expired, "broken": broken}


# ───────────────────────── 准入与启动 ─────────────────────────

def admission_refusal(request: dict, running: list[dict], earlier: list[dict]) -> Optional[tuple[str, str]]:
    """None = 可以起；否则是（在等什么, 给人看的原因）。earlier = 比它先来、在等内存的。规则写在 worker_run.py 文件头。"""
    if request["gpu"] and any(job["gpu"] for job in running):
        return "gpu", "显卡上已有任务在跑"
    committed = sum(job["mem_bytes"] for job in running)
    free = request["budget_bytes"] - committed
    if request["mem_bytes"] > free:
        return "memory", f"内存预算 {request['budget_bytes'] / 1024 ** 3:g}G，在跑的任务占了 {committed / 1024 ** 3:g}G"
    ahead = [waiter for waiter in earlier if waiter["mem_bytes"] <= free or time.time() - waiter["since"] > JUMP_QUEUE_SEC]
    if ahead:
        return "memory", f"该先轮到前面的 {len(ahead)} 个任务"
    return None


def earlier_waiters(job_id: str) -> list[dict]:
    """比自己先来、还活着、在等内存的。等显卡的不算：显卡可能被占几小时，不该连累只要内存的。"""
    waiters = []
    for path in WAITING.iterdir():
        if time.time() - path.stat().st_mtime > WAITER_ALIVE_SEC:
            path.unlink()
        elif path.name < job_id:
            waiters.append(json.loads(path.read_text()))
    return [waiter for waiter in waiters if waiter["reason"] == "memory"]


def name_servers() -> list[str]:
    """现读：换了网络模式，DNS 地址会变。"""
    return re.findall(r"^nameserver\s+(\S+)", RESOLV_CONF.read_text(), re.MULTILINE)


def sandbox_properties(request: dict) -> list[str]:
    repo, job_id, home = request["repo"], request["id"], request["home"]
    job_dir, box = JOBS / job_id, BOXES / repo
    scratch = box / job_id / "tmp"
    gpu_device = ["DeviceAllow=/dev/dxg rw"] if request["gpu"] else []
    return [
        f"User={JOB_USER}", f"WorkingDirectory={home}",
        f"StandardOutput=append:{job_dir / 'output.log'}", f"StandardError=append:{job_dir / 'output.log'}",
        'ExecStopPost=+/bin/sh -c "echo $SERVICE_RESULT $EXIT_CODE $EXIT_STATUS > /work/exit"',
        "ExecStopPost=-/usr/bin/python3 -I /work/inside.py changes",
        f"MemoryMax={request['mem_bytes']}", "MemorySwapMax=0", "OOMPolicy=kill", f"TimeoutStopSec={STOP_TIMEOUT_SEC}",
        # 看得见什么
        "ProtectSystem=strict", "ProtectHome=yes",
        "TemporaryFileSystem=/work:ro /run:ro /mnt:ro /Users:ro /private:ro /dev/shm:mode=1777",
        f"BindReadOnlyPaths={REPOS / (repo + '.git')} -/mnt/wsl/resolv.conf",
        "BindReadOnlyPaths=" + " ".join(f"{job_dir / name}:/work/{name}" for name in ("inside.py", "plan.json")),
        "BindPaths=" + " ".join(f"{job_dir / name}:/work/{name}" for name in ("exit", *TASK_WRITES)),
        f"BindPaths={box / job_id / 'home'}:{home} {box / 'cache'}:{home}/.cache",
        f"BindPaths={scratch}:/tmp {scratch}:/var/tmp {scratch}:/private/tmp",
        "ProtectProc=invisible", "PrivateIPC=yes", "KeyringMode=private",
        # 做得了什么
        "NoNewPrivileges=yes", "CapabilityBoundingSet=", "PrivateUsers=yes", "RestrictNamespaces=yes", "RestrictSUIDSGID=yes",
        "RestrictRealtime=yes", "LockPersonality=yes", "ProtectKernelTunables=yes", "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes", "ProtectControlGroups=yes", "ProtectClock=yes", "ProtectHostname=yes",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK", "SystemCallArchitectures=native",
        "SystemCallFilter=~@mount @swap @reboot @module @raw-io @clock @cpu-emulation @obsolete", "SystemCallErrorNumber=EPERM",
        "SystemCallFilter=~fsync:0 fdatasync:0 sync:0 syncfs:0 msync:0 sync_file_range:0",       # :0 = 不执行、返回 0
        f"IPAddressDeny={PRIVATE_NETWORKS}", f"IPAddressAllow=127.0.0.0/8 ::1/128 {' '.join(name_servers())}",
        "LimitCORE=0", "LimitFSIZE=10G",         # 失控的任务刷屏时，日志在两边的盘上都不会超过这么大
        # 没给 --gpu 的任务打不开显卡，「显卡同时只跑一个」才是真的
        "DevicePolicy=closed", "DeviceAllow=/dev/ptmx rw", "DeviceAllow=char-pts rw", *gpu_device,
    ]


def launch_job(request: dict) -> None:
    repo, job_id = request["repo"], request["id"]
    job_dir, box = JOBS / job_id, BOXES / repo
    job_dir.mkdir()
    (job_dir / "output.log").touch()
    (job_dir / "inside.py").write_text(request["inside"], encoding="utf-8")
    (job_dir / "plan.json").write_text(json.dumps(request["plan"]), encoding="utf-8")
    for name in ("inside.py", "plan.json"):
        (job_dir / name).chmod(0o644)
    for name in TASK_WRITES:            # 目录是 700，除了绑进去的那个任务没人碰得到
        (job_dir / name).touch()
        (job_dir / name).chmod(0o666)
    kept_fields = ("id", "repo", "label", "mem_bytes", "gpu", "session_id")
    (job_dir / "job.json").write_text(json.dumps({**{name: request[name] for name in kept_fields},
                                                  "started_monotonic": time.monotonic()}, ensure_ascii=False), encoding="utf-8")
    (job_dir / "exit").touch()          # 最后建：扫目录的都从它找起，它在就说明别的控制文件齐了
    (box / job_id).mkdir(parents=True)
    run_as_root("install", "-d", "-o", JOB_USER, "-g", JOB_USER, "-m", "700",
                *(str(box / name) for name in ("cache", f"{job_id}/home", f"{job_id}/home/.cache", f"{job_id}/tmp")))
    for name, sha in request["known"].items():
        git(repo, "update-ref", KNOWN_REFS + name, sha)
    properties = [part for value in sandbox_properties(request) for part in ("-p", value)]
    # 描述只写任务号：它会进系统日志。命令行也一样，所以命令写在 plan.json 里
    run_as_root("systemd-run", f"--unit={UNIT_PREFIX}{job_id}", f"--description=worker-run {job_id}", "--collect", "--quiet",
                "--service-type=exec", *properties, "/usr/bin/python3", "-I", "/work/inside.py")


def submit_job(request: dict) -> dict:
    """能起就起（refused 为 None），不能就登记排队并说明原因。Mac 每隔几秒来问一次，不来问就不会起：
    在这边循环等的话，Mac 早已放弃、退回本机跑了，这边还会自己把任务拉起来。"""
    job_id = request["id"]
    ticket = WAITING / job_id
    with exclusive():
        require_unlocked()
        if not git(request["repo"], "for-each-ref", f"{JOB_REFS}{job_id}/code"):
            raise WorkerError("任务已经撤回")
        refusal = admission_refusal(request, [read_job(running) for running in running_ids()], earlier_waiters(job_id))
        if refusal is not None:
            since = json.loads(ticket.read_text())["since"] if ticket.exists() else time.time()
            ticket.write_text(json.dumps({"reason": refusal[0], "mem_bytes": request["mem_bytes"], "since": since}))
            return {"refused": refusal[1]}
        ticket.unlink(missing_ok=True)
        try:
            launch_job(request)
        except (WorkerError, OSError):
            discard_job(job_id)
            raise
    return {"refused": None}


def withdraw_job(request: dict) -> dict:
    """Mac 不等了：登记、引用都收掉。提交请求也许还在路上，引用没了它到了也起不来。
    任务已经起来的话：keep_started 就不动它，让 Mac 接着跟，因为主命令可能已经跑了一半，杀掉再说「没开始」，调用方会再跑一遍；
    否则停掉（调用方被打断了，没人要它）。"""
    job_id, repo = request["id"], request["repo"]
    with exclusive():
        require_unlocked()
        if request["keep_started"] and (JOBS / job_id / "exit").exists():
            return {"is_started": True}
        (WAITING / job_id).unlink(missing_ok=True)
        if unit_cgroup(job_id).exists():
            run_as_root("systemctl", "stop", f"{UNIT_PREFIX}{job_id}.service")
        if (JOBS / job_id).exists():
            discard_job(job_id)
        elif (REPOS / f"{repo}.git").exists():
            delete_job_refs(repo, job_id)
    return {"is_started": False}


def prepare_repo(request: dict) -> dict:
    """推代码之前的检查和准备。返回上次的基准提交和主干，Mac 侧拿它们估算要传多少。"""
    require_unlocked()
    if not BOOTSTRAP_MARK.exists() or BOOTSTRAP_MARK.read_text() != bootstrap_version():
        raise WorkerError("工作机还没准备好（或者需要的软件变了），先跑一次 bootstrap")
    if CORE_PATTERN.read_text().startswith("|"):
        raise WorkerError("崩溃转储会被送到没加密的 Windows 盘，不能跑任务。先跑一次 bootstrap")
    if len(SWAPS.read_text().splitlines()) > 1:
        raise WorkerError("swap 开着，内存里的代码可能被换到没加密的盘上，不能跑任务。先跑一次 bootstrap")
    expire_jobs(request["keep_days"])
    free_bytes = shutil.disk_usage(WORK).free
    if free_bytes < REFUSE_BELOW_BYTES:
        raise WorkerError(f"加密盘只剩 {free_bytes / 1024 ** 3:.1f}G，放不下新任务", kind="busy")
    repo = request["repo"]
    with exclusive():                   # 同一个新仓的几个任务可能同时走到这里
        if not (REPOS / f"{repo}.git").exists():
            subprocess.run(["git", "init", "-q", "--bare", str(REPOS / f"{repo}.git")], check=True)
            git(repo, "config", "receive.shallowUpdate", "true")          # Mac 上有的仓是浅克隆，默认不收
    return {"known": git(repo, "for-each-ref", "--format=%(objectname)", KNOWN_REFS).split(), "free_bytes": free_bytes}


# ───────────────────────── 跟随、取回、取消 ─────────────────────────

def copy_from(path: Path, offset: int, sink, replaced: bytes = b"") -> int:
    """每次重新打开、读完就关：跟随者不能长期占着 /work 上的文件，否则上不了锁。replaced 里的字节换成问号，长度不变。"""
    with path.open("rb") as log:
        log.seek(offset)
        for chunk in iter(lambda: log.read(65536), b""):
            sink.write(chunk.translate(bytes.maketrans(replaced, b"?" * len(replaced))))
        return log.tell()


def client_is_gone(wait_sec: float) -> bool:
    """标准输入接着 SSH 通道，Mac 那头断了会读到 EOF。没有这一步，安静的任务会让断线的跟随进程一直挂着。"""
    readable, _, _ = select.select([sys.stdin.buffer], [], [], wait_sec)
    return bool(readable)


def follow_job(request: dict) -> dict:
    """先给准备阶段的日志，再给一个 NUL，然后是主命令的输出。两段各自从 Mac 说的位置接着给。
    主命令起不来时，「开始了」的标记会在几毫秒里撤掉，原因接着写进准备日志，所以隔一轮还在跑才换到后一段。"""
    require_unlocked()
    job_dir, (prepare_at, output_at) = JOBS / request["id"], request["offsets"]
    out, is_split, was_running = sys.stdout.buffer, False, request["once"]
    while True:
        outcome = job_outcome(request["id"])
        if outcome["state"] == "missing":
            return outcome
        if not is_split:
            prepare_at = copy_from(job_dir / "prepare.log", prepare_at, out, replaced=b"\0")
        if not is_split and outcome["state"] != "preparing" and (was_running or outcome["state"] != "running"):
            out.write(b"\0")
            is_split = True
        was_running = was_running or outcome["state"] == "running"
        if is_split:
            output_at = copy_from(job_dir / "output.log", output_at, out)
        out.flush()
        if outcome["state"] not in ("preparing", "running") or request["once"] or client_is_gone(0.2):
            return outcome


def in_box(request: dict, path: str) -> Optional[Path]:
    """沙箱里的路径 → 加密盘上的真实文件。None = 不在任务自己的目录里（包括借符号链接指出去的）。"""
    box = BOXES / request["repo"]
    mounts = ((f"{request['home']}/.cache", box / "cache"), (request["home"], box / request["id"] / "home"),
              ("/private/tmp", box / request["id"] / "tmp"))
    for seen_as, root in mounts:
        if path == seen_as or path.startswith(seen_as + "/"):
            real = (root / path[len(seen_as):].lstrip("/")).resolve()
            return real if real == root.resolve() or root.resolve() in real.parents else None
    return None


def files_to_pull(source: Path, since_ns: int) -> list[tuple[Path, str]]:
    """（真实路径, 在归档里的相对名字）。since_ns 不为 0 时只要之后改过的：没动过的取回去会盖掉 Mac 上更新的版本。
    .git 不带：检出里那份是临时的。Mac 那头会再挡一次，这边是为了不把它算进大小。"""
    members = [(source, "")] if not source.is_dir() else [(path, f"/{path.relative_to(source)}") for path in sorted(source.rglob("*"))]
    return [(path, name) for path, name in members if path.lstat().st_ctime_ns > since_ns and ".git" not in name.split("/")]


def pull_files(request: dict) -> dict:
    """以 job 身份跑：任务可以在自己的目录里放指向别处的符号链接，用 colar 或 root 去读就等于替它读任意文件。
    归档里的名字是「第几项/相对路径」，放到哪由 Mac 决定。"""
    members, missing = [], []
    for index, item in enumerate(request["items"]):
        source = in_box(request, item["path"])
        if source is not None and source.exists():
            members += [(path, f"{index}{name}") for path, name in files_to_pull(source, item["since_ns"])]
        elif item["is_required"]:
            missing.append(item["path"])
    total = sum(path.lstat().st_size for path, _ in members)
    if total > request["max_bytes"]:
        raise WorkerError(f"要取回的有 {total / 1024 ** 2:.0f}MB，超过上限 {request['max_bytes'] / 1024 ** 2:.0f}MB")
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
        for path, name in members:
            archive.add(path, arcname=name, recursive=False)
            archive.inodes.clear()              # 不然互为硬链接的第二个文件只会存成一条链接，Mac 那边不收链接
    return {"missing": missing, "count": len(members)}


def cancel_job(request: dict) -> dict:
    require_unlocked()
    if not unit_cgroup(request["id"]).exists():
        raise WorkerError("这个任务没在跑")
    (JOBS / request["id"] / "cancelled").touch()
    run_as_root("systemctl", "stop", f"{UNIT_PREFIX}{request['id']}.service")
    return {}


def discard(request: dict) -> dict:
    require_unlocked()
    if not unit_cgroup(request["id"]).exists():
        discard_job(request["id"])
    return {}


def collect_garbage(request: dict) -> dict:
    require_unlocked()
    return expire_jobs(request["days"])


def describe_job(job_id: str) -> dict:
    try:
        return {**read_job(job_id), **job_outcome(job_id)}
    except (OSError, ValueError, KeyError):     # 断电留下的半截记录，或者被认不出名字的信号杀掉的
        return {"id": job_id, "state": "broken", "mem_bytes": 0, "repo": "?", "label": "?"}


def list_jobs(_request: dict) -> dict:
    require_unlocked()
    return {"jobs": [describe_job(path.parent.name) for path in sorted(JOBS.glob("*/exit"))]}


# ───────────────────────── 状态 ─────────────────────────

def parse_meminfo(text: str) -> dict:
    kilobytes = {line.split(":")[0]: int(line.split()[1]) for line in text.splitlines()}
    return {"used_bytes": (kilobytes["MemTotal"] - kilobytes["MemAvailable"]) * 1024,
            "total_bytes": kilobytes["MemTotal"] * 1024,
            "swap_used_bytes": (kilobytes["SwapTotal"] - kilobytes["SwapFree"]) * 1024}


def parse_gpu(text: str) -> Optional[dict]:
    """`NVIDIA GeForce RTX 3060 Laptop GPU, 0, 6144, 0`（MiB，百分比）。驱动没起来时输出的是报错，一律当读不到。"""
    match = re.fullmatch(r"(.+), (\d+), (\d+), (\d+)", text.strip())
    if not match:
        return None
    return {"name": match[1], "used_bytes": int(match[2]) * 1024 ** 2, "total_bytes": int(match[3]) * 1024 ** 2,
            "busy_percent": int(match[4])}


def cpu_jiffies() -> tuple[int, int]:
    """（全部, 空闲）"""
    fields = [int(value) for value in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
    return sum(fields), fields[3] + fields[4]


def read_cgroup(job_id: str, name: str) -> dict[str, int]:
    """逐行「键 数」；整个文件只有一个数的，键是空串。任务可能恰好在两次读数之间退出，那时是空的。"""
    try:
        text = (unit_cgroup(job_id) / name).read_text()
    except OSError:
        return {}
    pairs = [line.rpartition(" ") for line in text.splitlines()]
    return {key: int(value) for key, _, value in pairs}


def memory_in_use(job_id: str) -> Optional[int]:
    """不算可以随时回收的文件缓存：它会一直涨到上限，但到了上限只是被回收，不会让任务被杀。"""
    total, reclaimable = read_cgroup(job_id, "memory.current"), read_cgroup(job_id, "memory.stat")
    return max(0, total[""] - reclaimable["inactive_file"]) if total and reclaimable else None


def sample_cpu(job_ids: list[str]) -> tuple[float, dict[str, Optional[float]]]:
    """（整机百分比, 每个任务占单核的百分比）"""
    def read_counters():
        return time.monotonic(), cpu_jiffies(), {job_id: read_cgroup(job_id, "cpu.stat").get("usage_usec") for job_id in job_ids}

    began, (total, idle), before = read_counters()
    time.sleep(0.3)
    ended, (total_after, idle_after), after = read_counters()
    machine = 100 * (1 - (idle_after - idle) / (total_after - total))
    tasks = {job_id: None if before[job_id] is None or after[job_id] is None
             else round((after[job_id] - before[job_id]) / (ended - began) / 1e4, 1) for job_id in job_ids}
    return round(machine, 1), tasks


def describe_task(job: dict, cpu_percent: Optional[float]) -> dict:
    job_id = job["id"]
    return {"id": job_id, "label": job["label"], "repo": job["repo"], "mem_limit_bytes": job["mem_bytes"],
            "mem_used_bytes": memory_in_use(job_id), "cpu_percent": cpu_percent, "gpu": job["gpu"],
            "elapsed_sec": round(time.monotonic() - job["started_monotonic"]), "session_id": job["session_id"]}


def collect_status(_request: dict) -> dict:
    """只读，不用 sudo。字段定义在 worker_run.py 文件头；client_pid 由 Mac 侧补。"""
    signal.alarm(8)                     # 塔台每几秒问一次。哪一步卡住了就自己退，不然 Mac 早走了，这边的进程越积越多
    state = vault_state()
    is_unlocked = state == "unlocked"
    jobs = [read_job(job_id) for job_id in running_ids()] if is_unlocked else []     # 趁早读：取样要一秒多，其间任务可能结束并被清掉
    with subprocess.Popen(GPU_QUERY, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as gpu_query:
        cpu_percent, task_cpu = sample_cpu([job["id"] for job in jobs])
        gpu_text = gpu_query.stdout.read()         # 起一次要 1 秒多，所以和 CPU 取样同时进行
    disk = shutil.disk_usage(WORK) if is_unlocked else None
    return {
        "error": None if state in ("unlocked", "locked") else f"加密盘状态不对：{state}",
        "vault": state if state in ("unlocked", "locked") else "unknown",
        "cores": os.cpu_count(), "cpu_percent": cpu_percent, "memory": parse_meminfo(Path("/proc/meminfo").read_text()),
        "gpu": parse_gpu(gpu_text), "disk": disk and {"free_bytes": disk.free, "total_bytes": disk.total},
        "tasks": [describe_task(job, task_cpu[job["id"]]) for job in jobs],
    }


# ───────────────────────── 一次性准备 ─────────────────────────

def bootstrap_version() -> str:
    """软件清单变了就得重跑 bootstrap；prepare 靠它发现。"""
    return hashlib.sha256(repr((APT_PACKAGES, TOOLS, IDLE_UNITS)).encode()).hexdigest()


def report(is_change: bool, what: str) -> None:
    print(f"{'改动' if is_change else '已就绪'}  {what}", flush=True)


def sudo(*argv: str, stdin_text: str = "") -> None:
    """只给 bootstrap 用：命令行会进系统日志，这里的参数都不敏感。"""
    done = subprocess.run(["sudo", "-n", *argv], input=stdin_text, text=True, stdout=subprocess.DEVNULL, check=False)
    if done.returncode != 0:
        raise WorkerError(f"{argv[0]} 失败（退出码 {done.returncode}），原因见上面的输出")


def write_as_root(path: Path, text: str) -> bool:
    """返回有没有真的改。"""
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    sudo("tee", str(path), stdin_text=text)
    return True


def install_tool(tool: Tool) -> None:
    """下载 → 核对 sha256 → 解到临时名 → 改名落位：中途断了不会留下半个装好的目录。"""
    target = TOOLS_DIR / tool.name
    partial = f"{target}.partial"
    with tempfile.NamedTemporaryFile(suffix=".tar.gz") as archive:
        downloaded = subprocess.run(["curl", "-fsSL", "--retry", "3", "-o", archive.name, tool.url], check=False)
        if downloaded.returncode != 0:
            raise WorkerError(f"{tool.name} 下载失败：{tool.url}")
        digest = hashlib.sha256(Path(archive.name).read_bytes()).hexdigest()
        if digest != tool.sha256:
            raise WorkerError(f"{tool.name} 的校验值不对，没有安装：{digest}")
        sudo("rm", "-rf", partial)
        sudo("mkdir", "-p", partial)
        sudo("tar", "-xzf", archive.name, "-C", partial, "--strip-components=1", "--no-same-owner")
    sudo("mv", partial, str(target))


def install_packages() -> None:
    installed = subprocess.run(["dpkg-query", "-W", "-f", "${Package} ${db:Status-Status}\n", *APT_PACKAGES],
                               capture_output=True, text=True, check=False).stdout.splitlines()
    lacking = [name for name in APT_PACKAGES if f"{name} installed" not in installed]
    if lacking:
        wait_for_lock = ("-o", "DPkg::Lock::Timeout=120")          # 开机后系统自己的自动更新可能正占着
        sudo("apt-get", "update", "-qq", *wait_for_lock)
        sudo("env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-qq", "--no-install-recommends",
             *wait_for_lock, *lacking)
    report(bool(lacking), f"软件包：{' '.join(lacking) or f'{len(APT_PACKAGES)} 个都在'}")

    needs_locale = "en_US.utf8" not in subprocess.run(["locale", "-a"], capture_output=True, text=True, check=False).stdout.split()
    if needs_locale:
        sudo("locale-gen", "en_US.UTF-8")
    report(needs_locale, "语言环境 en_US.UTF-8")


def install_tools() -> None:
    for tool in TOOLS:
        needs_install = not (TOOLS_DIR / tool.name).exists()
        if needs_install:
            install_tool(tool)
        for binary in tool.binaries:
            sudo("ln", "-sfn", str(TOOLS_DIR / tool.name / binary), f"/usr/local/bin/{Path(binary).name}")
        report(needs_install, f"{tool.name} → {TOOLS_DIR / tool.name}，/usr/local/bin 里挂链接")
    needs_pnpm = not Path("/usr/local/bin/pnpm").exists()
    if needs_pnpm:
        sudo("/usr/local/bin/corepack", "enable", "--install-directory", "/usr/local/bin")
    report(needs_pnpm, "corepack 的 pnpm / yarn 入口 → /usr/local/bin")


def install_idle_lock(source: str) -> None:
    """定时器要在 Mac 不在的时候也能跑，所以本文件在系统盘上留一份，只给它用。里面没有秘密。"""
    changed = [write_as_root(IDLE_LOCK_SCRIPT, source)]
    changed += [write_as_root(Path("/etc/systemd/system") / name, text) for name, text in IDLE_UNITS.items()]
    if any(changed):
        sudo("systemctl", "daemon-reload")
        sudo("systemctl", "enable", "--now", "worker-idle-lock.timer")
    report(any(changed), f"空闲 {IDLE_LOCK_SEC // 60} 分钟自动上锁：worker-idle-lock.timer")


def bootstrap(request: dict) -> dict:
    """幂等：每步先看现状，已经好了就跳过。"""
    require_unlocked()
    install_packages()
    install_tools()

    needs_user = subprocess.run(["id", JOB_USER], capture_output=True, check=False).returncode != 0
    if needs_user:
        sudo("useradd", "--no-create-home", "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", JOB_USER)
    report(needs_user, f"用户 {JOB_USER}（没有 sudo、不能登录、没有家目录）")

    report(write_as_root(SYSCTL_FILE, SYSCTL_TEXT), f"崩溃转储不再送到 Windows 盘：{SYSCTL_FILE}")
    sudo("sysctl", "-q", "-p", str(SYSCTL_FILE))
    has_swap = len(SWAPS.read_text().splitlines()) > 1
    if has_swap:
        sudo("swapoff", "-a")
    report(has_swap, "swap 关掉（重启后由解锁那一步再关）")

    needs_layout = not WAITING.exists()
    for path, mode in ((WORK, 0o755), (REPOS, 0o755), (BOXES, 0o755), (JOBS, 0o700), (WAITING, 0o700)):
        path.mkdir(exist_ok=True)
        path.chmod(mode)
    report(needs_layout, "目录：/work/repos · /work/boxes（755）· /work/jobs（700）")

    install_idle_lock(request["source"])
    write_as_root(BOOTSTRAP_MARK, bootstrap_version())
    return {}


ACTIONS = {
    "mount": mount_vault, "lock": lock_vault, "prepare": prepare_repo, "submit": submit_job, "withdraw": withdraw_job,
    "cancel": cancel_job, "discard": discard, "gc": collect_garbage, "list": list_jobs, "status": collect_status,
}
STREAMING_ACTIONS = {"follow": follow_job, "pull": pull_files, "bootstrap": bootstrap}


def main() -> None:
    os.umask(0o022)
    request = json.loads(sys.stdin.buffer.readline())
    action = request["action"]
    is_streaming = action in STREAMING_ACTIONS
    try:
        reply = {"ok": (STREAMING_ACTIONS if is_streaming else ACTIONS)[action](request)}
    except WorkerError as err:
        reply = {"error": str(err), "kind": err.kind}
    print(json.dumps(reply, ensure_ascii=False), file=sys.stderr if is_streaming else sys.stdout, flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["idle-lock"]:
        lock_when_idle()
    else:
        main()
