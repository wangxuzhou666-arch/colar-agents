#!/usr/bin/env python3
"""heavy_slot 的另一条出路：同一条命令也去工作机那边排，谁先轮到就在谁那里跑；在那边跑完了，再判断这个结果能不能直接用。
哪些命令能去由 worker_route 判，送代码和跑任务由 worker_run 做。纯标准库，Python 3.9 可跑。

抢单（Bid）= 一个 `worker_run.py run --strict --detach` 子进程：送代码、等准入，任务起来了就退 0，标准输出只有任务号。
  退 75 = 那边暂时不行（连不上、没等到准入），隔 RETRY_SEC 再试；退 125 = 这条命令派不了，不再试。
  本机先轮到就给它 SIGTERM 撤回；撤回时那边刚好已经起来了，就让给那边。本进程被杀时，它会发现父进程没了、自己撤回。

结果怎么用（settle）：先排除环境差异，本机说了算——
  · 一次 pytest：没过的和跳过的在本机再跑一遍。跳过的也要跑：「缺某样东西就跳过」的用例，在那边缺（没送过去）、在本机不缺，
    不补跑就成了没验过也算绿。点名的文件整份跳过时 pytest 退 5（一条都没跑），也一样补；
  · 红得不像测试没过（收集就报错、被信号杀掉、有一路中途崩了、命令找不到、失联、红得太多），或者覆盖率也没到门槛 → 回本机整条重跑；
  · 超过我们给的内存上限 → 加到顶再派一次；
  · 我们自己多开了几路、又可能是多开惹的（内存撑爆、不认 -n、-x 见红就停、几路收集到的不一样）→ 改成一路再派一次；
  · 其他检查工具：原样返回，提醒一句是在那边跑的，怀疑环境差异就加 --here --why。
  调用方自己说 --anywhere 的命令可能有副作用，只有确定没开始才回本机，其余原样返回。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple, Optional

from worker_route import AUTO_WORKERS, MAX_GB, SERIAL, Route, split_env, xdist_workers

WORKER_RUN = Path(os.environ.get("HEAVY_WORKER_RUN") or Path(__file__).resolve().with_name("worker_run.py"))
NOT_STARTED, TOOL_ERROR = 75, 125       # worker_run 的退出码约定
RETRY_SEC = 300
WITHDRAW_SEC = 30
RECHECK_MAX = 300                       # 红得比这还多，多半是那边环境不对，逐条复核没有意义
OUT_OF_MEMORY = 128 + signal.SIGKILL
CANCELLED = {128 + signal.SIGINT, 128 + signal.SIGTERM}
PYTEST_TESTS_FAILED, PYTEST_INTERRUPTED, PYTEST_USAGE_ERROR, PYTEST_NOTHING_COLLECTED = 1, 2, 4, 5
STOPPED_EARLY = re.compile(r"stopping after \d+ failures")
# 下面两句是 pytest-xdist 打的。崩一路它会补一路，崩够次数就不再派发，剩下的没跑也照样退 1
WORKER_CRASHED = re.compile(r"\[gw\d+\] node down: ")
UNEVEN_COLLECTION = "Different tests were collected between"
COVERAGE_GATE = re.compile(r"(FAIL )?Required test coverage of ")       # pytest-cov 的门槛；不够时它让 pytest 退 1，和有测试没过一样
REPORT_NAME = "report.xml"
# 几路一起跑时，每一路的数值库再各开满 16 个线程，只会互相抢（同一套测试实测 437 秒，限成一个是 309 秒）
ONE_THREAD_EACH = dict.fromkeys(("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OPENCV_FOR_THREADS_NUM"), "1")
LABEL_REJECTS = re.compile(r"[^\w .:/@+#-]")


def say(message: str) -> None:
    print(f"heavy-slot: {message}", file=sys.stderr)


def exit_status(returncode: int) -> int:
    """subprocess 用负数表示被信号杀掉，换成 shell 的写法。"""
    return 128 - returncode if returncode < 0 else returncode


def pytest_command(route: Route, cache_dir: Path, *extra: str) -> list[str]:
    """同一次 pytest 调用，多写一份逐条结果的报告到 cache_dir。-p no:cacheprovider 要去掉，否则 --lf 用不了。"""
    args = route.pytest_args
    kept = [arg for index, arg in enumerate(args)
            if arg != "-pno:cacheprovider" and args[index:index + 2] != ["-p", "no:cacheprovider"]
            and args[max(index - 1, 0):index + 1] != ["-p", "no:cacheprovider"]]
    return [*route.command[:len(route.command) - len(args)], *kept, "-o", f"cache_dir={cache_dir}",
            "-o", "junit_family=xunit1", f"--junitxml={cache_dir / REPORT_NAME}", *extra]      # 默认的 xunit2 不记用例在哪个文件


class Bid:
    """这条命令在工作机那边的排队。"""

    def __init__(self, route: Route, *, label: str, cache_dir: Path, wait_max: float):
        env, unknown = split_env(dict(os.environ))
        if unknown:
            say(f"这些环境变量认不出是开关还是密钥，不带去工作机：{' '.join(unknown)}。要带就写进命令：env 名字=值 …")
        (cache_dir / REPORT_NAME).unlink(missing_ok=True)       # 换大内存再派时，上一次的报告不能冒充这次的
        env.update(HEAVY_SLOT_HELD="worker", PYTEST_XDIST_AUTO_NUM_WORKERS=str(AUTO_WORKERS))
        if route.pytest_args is None:
            command = route.command
        else:
            command = pytest_command(route, cache_dir, *route.worker_args)
            if xdist_workers([*route.pytest_args, *route.worker_args]) not in {None, *SERIAL}:
                env = {**ONE_THREAD_EACH, **env}
        self._argv = [sys.executable, str(WORKER_RUN), "run", "--strict", "--detach", "--repo", str(route.repo_dir),
                      "--mem", f"{route.mem_gb}G", "--label", LABEL_REJECTS.sub("_", label)[:60], "--wait-max", f"{wait_max:.0f}",
                      *(f"--env={name}={value}" for name, value in env.items()), "--", *command]
        self._launch()

    def _launch(self) -> None:
        self._launched = time.monotonic()
        self._process = subprocess.Popen(self._argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)

    def poll(self) -> Optional[str]:
        """那边接下了就返回任务号。"""
        returncode = self._process.poll()
        if returncode == 0:
            return self._process.stdout.read().strip()
        if returncode == NOT_STARTED and time.monotonic() - self._launched >= RETRY_SEC:
            self._launch()
        return None

    def is_alive(self) -> bool:
        """那边正在排，或者已经接下。连不上、隔一会儿再试的不算：不能让调用方陪着干等。"""
        return self._process.poll() in (None, 0)

    def wait_result(self, seconds: float) -> None:
        """最多等这么久，那边一有结果就返回；已经有结果了就不等。"""
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(seconds)

    def pause(self, seconds: float) -> None:
        """睡一会儿；那边一有结果就提前醒。"""
        if self._process.poll() is None:
            self.wait_result(seconds)
        else:
            time.sleep(seconds)

    def withdraw(self) -> Optional[str]:
        """不等那边了。那边已经起来、撤不回来时返回任务号。撤回时正好断线、问不出起没起的，当作没起：最坏是那边白跑一遍，
        那边没有密钥、结果也没人取，留不下什么影响。"""
        with contextlib.suppress(ProcessLookupError):
            self._process.terminate()
        try:
            returncode = self._process.wait(WITHDRAW_SEC)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
            return None
        return self._process.stdout.read().strip() if returncode == 0 else None


def follow(job: str) -> int:
    """跟到任务结束：日志实时打出来，返回退出码。本进程被打断时，那边的任务一起取消。"""
    follower = subprocess.Popen([sys.executable, str(WORKER_RUN), "attach", job, "--cancel-on-interrupt"], stdin=subprocess.DEVNULL)
    try:
        return exit_status(follower.wait())
    except KeyboardInterrupt:       # 它也收到了 Ctrl-C，正在取消那边的任务；换成 subprocess.run 会在 0.25 秒后把它杀掉
        return exit_status(follower.wait())


class Verdict(NamedTuple):
    exit_code: Optional[int] = None         # 有值 = 定了，就返回它
    next_route: Optional[Route] = None      # 没定时：换这个再派；None = 只在本机跑


ONLY_HERE = Verdict()


class Case(NamedTuple):
    """报告里的一条用例。整个文件没收集（importorskip 之类）时也占一条，classname 是空的。"""
    classname: str
    name: str
    file: str

    def node_ids(self) -> list[str]:
        """pytest 的节点名。继承来的用例，file 记的是基类所在的文件，它自己的文件只能从 classname 猜：每种切法都给，猜错的 --lf 会忽略。"""
        if not self.classname:
            return [self.file]
        module = self.file.removesuffix(".py").replace("/", ".")
        if f"{self.classname}.".startswith(f"{module}."):
            classes = self.classname[len(module) + 1:]
            return ["::".join([self.file, *classes.split("."), self.name] if classes else [self.file, self.name])]
        parts = self.classname.split(".")
        return ["::".join(["/".join(parts[:cut]) + ".py", *parts[cut:], self.name]) for cut in range(1, len(parts) + 1)]


class Report(NamedTuple):
    seen: set[Case]
    failed: set[Case]
    skipped: set[Case]


def read_report(path: Path) -> Optional[Report]:
    """pytest 的 junit 报告；没有或者没写完返回 None。预期会失败的（xfail）在里面也标成 skipped，不算跳过。"""
    try:
        document = ElementTree.parse(path)
    except (FileNotFoundError, ElementTree.ParseError):
        return None
    report = Report(set(), set(), set())
    for entry in document.iter("testcase"):
        case = Case(entry.get("classname", ""), entry.get("name", ""), entry.get("file", ""))
        marks = {mark.tag for mark in entry if mark.get("type") != "pytest.xfail"}
        report.seen.add(case)
        if marks & {"failure", "error"}:
            report.failed.add(case)
        elif "skipped" in marks:
            report.skipped.add(case)
    return report


def worker_log(job: str) -> str:
    replay = subprocess.run([sys.executable, str(WORKER_RUN), "attach", job], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, errors="replace", check=False)
    return replay.stdout


def has_covered(seen: set[Case], cases: set[Case]) -> bool:
    """本机再跑的那次跑到了这几条。整个文件没收集的对文件名：本机收集得到的话，报告里是它里面的一条条用例。"""
    files = {case.file for case in seen}
    return all(case in seen or (not case.classname and case.file in files) for case in cases)


def recheck(route: Route, job: str, exit_code: int, cache_dir: Path, run_here: Callable[[list[str]], Optional[int]]) -> Verdict:
    """pytest 在工作机上没过的和跳过的，在本机再跑一遍。run_here 返回退出码，本机太紧跑不了返回 None。"""
    report_path = cache_dir / REPORT_NAME
    report = read_report(report_path)
    if report is None:
        say("工作机上那轮没留下逐条的结果，回本机整条重跑")
        return ONLY_HERE
    _, failed, skipped = report
    log = worker_log(job)
    if WORKER_CRASHED.search(log):
        say("工作机上有一路中途崩了，可能有没跑到的，回本机整条重跑")
        return ONLY_HERE
    if route.worker_args and UNEVEN_COLLECTION in log:
        say("几路收集到的用例不一样，一条都没跑，改成一路再派一次")
        return Verdict(next_route=route._replace(worker_args=()))
    if exit_code == PYTEST_TESTS_FAILED and not 0 < len(failed) <= RECHECK_MAX:
        say(f"工作机上红了 {len(failed) or '说不清多少'} 条，像是那边环境不对，回本机整条重跑")
        return ONLY_HERE
    doubtful = failed | skipped
    if not doubtful:
        return Verdict(exit_code)
    coverage_gate = COVERAGE_GATE.search(log)
    if coverage_gate and coverage_gate[1]:
        say(f"工作机上红了 {len(failed)} 条，覆盖率也没到门槛，只复核这几条不够，回本机整条重跑")
        return ONLY_HERE

    counts = [f"{len(cases)} 条{outcome}" for cases, outcome in ((failed, "没过"), (skipped, "跳过了（可能只是那边缺东西）")) if cases]
    say(f"工作机上有 {'，'.join(counts)}，在本机再跑一遍这几条")
    record = cache_dir / "v" / "cache" / "lastfailed"
    record.parent.mkdir(parents=True, exist_ok=True)
    is_parallel = xdist_workers(route.pytest_args) is not None
    has_coverage = coverage_gate is not None or any(arg.startswith("--cov") for arg in route.pytest_args)
    # --lfnf=none：整个文件在本机也跳过时一条都不剩，不带它 pytest 会改成把整套跑一遍
    command = pytest_command(route, cache_dir, "--lf", "--lfnf=none", *["-n0"] * is_parallel, *["--no-cov"] * has_coverage)
    whole_files = {case for case in doubtful if not case.classname}
    for cases in filter(None, (whole_files, doubtful - whole_files)):       # 分两次：混在一起时 --lf 只跑单条的，整个文件的会漏
        record.write_text(json.dumps({node_id: True for case in cases for node_id in case.node_ids()}), encoding="utf-8")
        report_path.unlink(missing_ok=True)     # 本机这次要是没写报告，不能拿上一份来对
        code = run_here(command)
        if code is None:
            say("本机内存太紧，这几条没法在本机再跑，所以这次不算数；缓下来后重跑")
            return Verdict(exit_code or NOT_STARTED)
        if code not in (0, PYTEST_NOTHING_COLLECTED):       # 整个文件都跳过时，pytest 也退这个码
            say("这几条在本机也没全过，以这个为准")
            return Verdict(code)
        rerun = read_report(report_path)
        # --lf 只把文件名换成里面的函数和类，类里的用例不会跑，类名留在清单里
        has_unrun_class = cases is whole_files and json.loads(record.read_text(encoding="utf-8")) != {}
        if rerun is None or has_unrun_class or not has_covered(rerun.seen, cases):
            say("有几条在本机没对上，回本机整条重跑")
            return ONLY_HERE
    if STOPPED_EARLY.search(log[-2000:]):
        say("这几条在本机都过了，但工作机那轮没跑完就停了，回本机整条重跑")
        return ONLY_HERE
    if exit_code == code == PYTEST_NOTHING_COLLECTED:
        return Verdict(code)
    say(f"这 {len(doubtful)} 条在本机没有红的，其余在工作机上已经过了，算通过")
    return Verdict(0)


def settle(route: Route, job: str, exit_code: int, cache_dir: Path, run_here: Callable[[list[str]], Optional[int]]) -> Verdict:
    """任务在工作机上跑完了：这个退出码能直接用，还是要再跑。规则见文件头。"""
    if exit_code == NOT_STARTED:        # 任务自己退 75 的，worker_run 会换成 125，不会走到这里
        say("工作机上没能开始，回本机跑")
        return ONLY_HERE
    if exit_code in CANCELLED or not route.is_check:
        return Verdict(exit_code)
    if exit_code in (PYTEST_INTERRUPTED, PYTEST_USAGE_ERROR, OUT_OF_MEMORY) and route.worker_args:
        outcome = f"超过了给的 {route.mem_gb}G 内存" if exit_code == OUT_OF_MEMORY else f"退了 {exit_code}"
        say(f"{AUTO_WORKERS} 路一起跑{outcome}，改成一路再派一次")
        return Verdict(next_route=route._replace(worker_args=()))
    if exit_code == OUT_OF_MEMORY and route.mem_gb < MAX_GB:
        say(f"超过给的 {route.mem_gb}G 内存，加到 {MAX_GB}G 再派一次")
        return Verdict(next_route=route._replace(mem_gb=MAX_GB))
    if exit_code == OUT_OF_MEMORY:
        say(f"{MAX_GB}G 也不够，本机更装不下，不重跑")
        return Verdict(exit_code)
    if route.pytest_args is not None and exit_code in (0, PYTEST_TESTS_FAILED, PYTEST_NOTHING_COLLECTED):
        return recheck(route, job, exit_code, cache_dir, run_here)
    if exit_code >= TOOL_ERROR or route.pytest_args is not None:
        say(f"在工作机上退了 {exit_code}，不像是测试没过，回本机整条重跑")
        return ONLY_HERE
    say("这次是在工作机（Linux）上跑的；红的或者跳过的要是像环境差异，就加 --here --why 对照环境 在本机重跑")
    return Verdict(exit_code)
