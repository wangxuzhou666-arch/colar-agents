#!/usr/bin/env python3
"""heavy_slot 的变异自证：逐条改坏一处判据，确认 test_heavy_slot_worker.sh（分到工作机那一半）或 test_heavy_slot.sh（本机同时跑几个）里
对应的用例真的转红。

跑法：python3 scripts/hooks/tests/heavy_slot_worker_mutants.py [-j 并行数] [名字里的关键字]
每条要跑一遍整份测试（几十秒）。并行数默认 2，别在本机往上加；人多手杂的时候派去工作机跑：
  python3 scripts/worker_run.py run --mem 6G -- python3 scripts/hooks/tests/heavy_slot_worker_mutants.py -j 12
名字里带「CPU 计数」的只能在 Mac 上验，别处自动跳过：改了 cpu_ticks 就在本机带这个关键字跑一次。
改坏的是临时目录里的副本。退出码：有变异没转红、转红的不是预期用例、或原样副本不绿 → 1。
没清单可跟的旧变异（槽的排队、内存判据）记在 test_heavy_slot.sh 文件头。
"""
import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple, Optional, Tuple

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parents[1]
ROUTE, BID, SLOT = "worker_route.py", "worker_bid.py", "heavy_slot.py"
WORKER_TESTS, SLOT_TESTS = "test_heavy_slot_worker.sh", "test_heavy_slot.sh"


class Mutant(NamedTuple):
    name: str
    target: str
    old: str
    new: str
    expected_red: str       # 用例标签里的片段
    tests: str = WORKER_TESTS
    only_on: str = ""       # 对应的用例只在这个系统上跑


MUTANTS = [
    # 哪些能去
    Mutant("认不出来的也派", ROUTE, '            raise StayHere(f"{call.program} 不在自动派的名单里")', "            continue", "python3 scripts/anything.py"),
    Mutant("tsc 不带 --noEmit 也派", ROUTE, '"tsc": "--noEmit" in args,', '"tsc": True,', "npx tsc"),
    Mutant("常驻的 vitest 也派", ROUTE, '"vitest": "run" in args or "--run" in args,', '"vitest": True,', "npx vitest："),
    Mutant("脚本自己的 --test 也当成测试", ROUTE, '"node": "--test" in node_options,', '"node": "--test" in args,', "node scripts/deploy.js --test"),
    Mutant("tsx 脚本自己的 --test 也当成测试", ROUTE, '"tsx": "--test" in node_options,', '"tsx": "--test" in args,', "npx tsx scripts/deploy.ts"),
    Mutant("不认 node 前面带值的选项", ROUTE, "skip_options(args, NODE_VALUE_OPTIONS)", "skip_options(args, set())", "node --import tsx --test"),
    Mutant("改文件的也派", ROUTE, "        if flag:", "        if False:", "npx eslint --fix"),
    Mutant("自己要写报告文件的也派", ROUTE, ' or arg.startswith("--junit")', "", "pytest --junitxml=mine.xml"),
    Mutant("套在 shell 里的 pytest 也派", ROUTE, '        if name == "pytest" and pytest_args is None:', "        if False:", "cd sub && pytest -q"),
    Mutant("接着上次状态跑的也派", ROUTE, '"--lf", ', "", "pytest --lf"),
    Mutant("不看点名文件里的 macOS 专有内容", ROUTE, "        if mac_file:", "        if False:", "pytest test_mac.py"),
    Mutant("点名到单条用例就不看文件", ROUTE, 'cwd / arg.split("::", 1)[0]', "cwd / arg", "test_mac.py::test_a"),
    Mutant("sudo 也派", ROUTE, 'LOCAL_WRAPPERS = {"sudo", ', "LOCAL_WRAPPERS = {", "sudo pytest"),
    Mutant("xargs 里的也派", ROUTE, '"xargs", ', "", "xargs pytest -q"),
    Mutant("不看 npm 的 pre 脚本", ROUTE, 'steps = [scripts.get("pre" + name), ', "steps = [", "npm run e2e"),
    Mutant("嵌套不设上限", ROUTE, "segments is None or depth > MAX_DEPTH", "segments is None", "npm run loop"),
    Mutant("不认大写的 Darwin", ROUTE, "[Dd]arwin", "darwin", "大写的 Darwin"),
    Mutant("bash 导出的函数也带", ROUTE, "|BASH_FUNC_.*", "", "bash 导出的函数"),
    Mutant("内存不封顶", ROUTE, "min(MAX_GB, LIGHT_GB + count)", "LIGHT_GB + count", "pytest -n 30"),
    Mutant("-n auto 当成不并行", ROUTE, "if workers.isdigit() else AUTO_WORKERS", "if workers.isdigit() else 0", "pytest -n auto"),
    Mutant("cd 不算数", ROUTE, "            cwd = cwd / os.path.expanduser(args[0] if args else \"~\")", "            pass", "cd 进去的那个仓"),
    Mutant("读不了的文件就崩", ROUTE, "        except OSError as err:\n            raise StayHere(f\"读不了 {arg}\")",
           "        except ZeroDivisionError as err:\n            raise StayHere(f\"读不了 {arg}\")", "点名的文件读不了"),
    # 密钥和环境变量
    Mutant("命令里写着密钥也派", ROUTE, "    if secret:\n", "    if False:\n", "env API_KEY=zzz"),
    Mutant("说了 --anywhere 就连密钥也送", ROUTE, "    if secret:\n", "    if secret and not anywhere:\n", "说了 --anywhere 也只在本机"),
    Mutant("不认连接串里的密码", ROUTE, '    r"|(\\w+)://', '    r"|(\\w+):///', "DB=postgres"),
    Mutant("不认 --token 值 这种写法", ROUTE, '    rf"|--([', '    rf"|--=([', "pytest --api-token zzz"),
    Mutant("空的和引用别的变量的也算写着密钥", ROUTE, "=[\\\"']?[^\\s\\\"'$]\"", "=\"", "env API_KEY= pytest"),
    Mutant("把 --passWithNoTests 认成密钥", ROUTE, "PASS(?![a-z])", "PASS", "--passWithNoTests"),
    Mutant("shell 配置里残留的路径就让命令留在本机", ROUTE, " or is_dead_path(name, value))}", ")}", "指向本机没有的地方的不带"),
    Mutant("名字像密钥的也当成残留的路径", ROUTE, "not SECRET_NAME.search(name) and not TOOL_ENV", "not TOOL_ENV", "环境变量：其余一律不带"),
    Mutant("PYTHONPATH 是一串目录就不带", ROUTE, " and not TOOL_ENV.fullmatch(name) and not os.path.exists(value)\n", " and not os.path.exists(value)\n", "环境变量：测试工具的开关"),
    Mutant("本机噪音也带", ROUTE, "|LIBRARY_PATH|SDKROOT|", "|LIBRARY_PATH|", "本机噪音不带"),
    Mutant("认不出的变量也不管", ROUTE, "    if unknown and not anywhere:", "    if False:", "环境里有认不出的变量：只在本机"),
    Mutant("说了 --anywhere 还为变量留下", ROUTE, "    if unknown and not anywhere:", "    if unknown:", "照样去"),
    Mutant("认不出的变量照带", ROUTE, " if is_known_setting(name, value)}", "}", "其余一律不带"),
    Mutant("名字像密钥的也按值判", ROUTE, "    if SECRET_NAME.search(name) or name", "    if name", "其余一律不带"),
    Mutant("git 钩子里也派", ROUTE, ' or name.startswith("GIT_"):', ":", "在 git 钩子里"),
    Mutant("再长的数字也带", ROUTE, "[0-9]{0,6}|", "[0-9]*|", "其余一律不带"),
    Mutant("ADDOPTS 也带", ROUTE, "PYTEST_(?!ADDOPTS)", "PYTEST_", "其余一律不带"),
    Mutant("测试工具的开关不带", ROUTE, "TOOL_ENV.fullmatch(name) or ", "", "测试工具的开关"),
    Mutant("没带去的变量不说", BID, "        if unknown:\n", "        if False:\n", "点名说一声"),
    Mutant("短名字原样送", ROUTE, "    return [found, *command[1:]] if is_project_bin and", "    return [found, *command[1:]] if False and", "短名字：送 /venv/bin/pytest"),
    Mutant("系统里的短名字也换成本机的完整路径", ROUTE, "    return [found, *command[1:]] if is_project_bin and", "    return [found, *command[1:]] if found and", "短名字：送 pytest"),
    # 抢单
    Mutant("不去掉 no:cacheprovider", BID, 'if arg != "-pno:cacheprovider" and args[index:index + 2] != ["-p", "no:cacheprovider"]\n', "if True\n",
           "去掉 no:cacheprovider"),
    Mutant("连写的 no:cacheprovider 留着", BID, 'arg != "-pno:cacheprovider" and ', "", "和 -p 连着写"),
    Mutant("标签不清洗", BID, 'LABEL_REJECTS.sub("_", label)', "label", "标签里那边不收的字符"),
    Mutant("-n auto 在那边按核数起", BID, ", PYTEST_XDIST_AUTO_NUM_WORKERS=str(AUTO_WORKERS)", "", "-n auto 最多起 8 个"),
    Mutant("暂时不行就不再问", BID, "        if returncode == NOT_STARTED and time", "        if False and time", "隔一阵再问"),
    Mutant("没到点就再问", BID, " and time.monotonic() - self._launched >= RETRY_SEC:", ":", "没到点不再问"),
    Mutant("派不了的也再问", BID, "        if returncode == NOT_STARTED and time", "        if returncode and time", "派不了（125）：不再问"),
    Mutant("撤不回来就一直等", BID, "self._process.wait(WITHDRAW_SEC)", "self._process.wait()", "撤回半天没动静"),
    Mutant("撤不回来也不杀", BID, "            self._process.kill()\n", "", "那个进程被杀掉了"),
    Mutant("那边在等准入时空转", BID, "            self.wait_result(seconds)\n", "            pass\n", "两次轮询之间真的在睡"),
    Mutant("那边说不行之后空转", BID, "            time.sleep(seconds)\n", "            pass\n", "派不了（125）：不再问：之后又轮询了 10 轮"),
    Mutant("那边接下了也睡满一轮", BID, "        if self._process.poll() is None:\n            self.wait_result(seconds)\n        else:\n            time.sleep(seconds)\n",
           "        time.sleep(seconds)\n", "不等下一次轮询"),
    Mutant("撤回时不看那边起没起", BID, "        return self._process.stdout.read().strip() if returncode == 0 else None", "        return None", "已经起来：让给那边"),
    Mutant("不管那边还在不在都等", BID, "        return self._process.poll() in (None, 0)", "        return True", "工作机也不行：拒绝"),
    Mutant("本机被打断时那边接着跑", BID, ', job, "--cancel-on-interrupt"]', ", job]", "一起取消"),
    Mutant("不告诉那边已经在槽里", BID, 'HEAVY_SLOT_HELD="worker", ', "", "已经在槽里"),
    Mutant("被信号杀掉的退码不换写法", BID, "return 128 - returncode if returncode < 0 else returncode", "return returncode", "当成被取消"),
    # 结果怎么用
    Mutant("绿了就算数，不看跳过的", BID, "    if exit_code in CANCELLED or not route.is_check:", "    if exit_code in CANCELLED or exit_code == 0 or not route.is_check:",
           "那边跳过的在本机红了"),
    Mutant("只补跑没过的", BID, "    doubtful = failed | skipped", "    doubtful = failed", "又有没过的又有跳过的"),
    Mutant("预期会失败的也算跳过", BID, ' if mark.get("type") != "pytest.xfail"}', "}", "只有预期会失败的"),
    Mutant("收尾出错的不算没过", BID, 'if marks & {"failure", "error"}:', 'if "failure" in marks:', "再跑只跑那几条"),
    Mutant("没有逐条的结果也往下走", BID, "    if report is None:", "    if False:", "没留下逐条的结果"),
    Mutant("报告没写完就崩", BID, "(FileNotFoundError, ElementTree.ParseError)", "FileNotFoundError", "报告只写了一半"),
    Mutant("上一次的报告留着", BID, "        (cache_dir / REPORT_NAME).unlink(missing_ok=True) ", "        #", "上一次的不能冒充"),
    Mutant("报告不要求记文件名", BID, '"-o", "junit_family=xunit1", ', "", "逐条结果都记到临时目录"),
    Mutant("嵌套的类拼不对", BID, '*classes.split("."), self.name] if classes', "classes, self.name] if classes", "TestO::TestI"),
    Mutant("名字开头一样就当同一个文件", BID, 'if f"{self.classname}.".startswith(f"{module}."):', "if self.classname.startswith(module):", "tests/test_ab.py"),
    Mutant("继承来的只猜一种切法", BID, "for cut in range(1, len(parts) + 1)]", "for cut in range(len(parts), len(parts) + 1)]", "TestC::test_x"),
    Mutant("整个文件跳过的当成一条用例", BID, "        if not self.classname:", "        if False:", "('', 'tests.test_a'"),
    Mutant("没跑到的那条也当过了", BID, "if rerun is None or has_unrun_class or not has_covered(rerun.seen, cases):",
           "if rerun is None or has_unrun_class:", "有一条在本机没跑到"),
    Mutant("类里的没跑到也当过了", BID, " or has_unrun_class or", " or", "清单里还剩着类名"),
    Mutant("单条的也要求清单跑空", BID, "has_unrun_class = cases is whole_files and ", "has_unrun_class = ", "清单里剩着猜错的名字"),
    Mutant("有一路崩了也往下走", BID, "    if WORKER_CRASHED.search(log):", "    if False:", "有一路中途崩了、退 1"),
    Mutant("一条都没跑到的时候不看有没有崩", BID, "    if WORKER_CRASHED.search(log):", "    if failed and WORKER_CRASHED.search(log):", "有一路中途崩了、退 5"),
    Mutant("本机没写报告就拿那边的对", BID, "        report_path.unlink(missing_ok=True) ", "        pass ", "本机再跑时没写出报告"),
    Mutant("本机没写报告就崩", BID, "if rerun is None or has_unrun_class", "if has_unrun_class", "本机再跑时没写出报告"),
    Mutant("再跑时 pytest 自己出错也算过", BID, "if code not in (0, PYTEST_NOTHING_COLLECTED):", "if code == PYTEST_TESTS_FAILED:", "pytest 自己退 3"),
    Mutant("整个文件都跳过当成红", BID, "if code not in (0, PYTEST_NOTHING_COLLECTED):", "if code != 0:", "pytest 退 5：算通过"),
    Mutant("再跑完忘了给结论", BID, "            return Verdict(code)\n        rerun", "            return None\n        rerun", "抛异常死掉"),
    Mutant("覆盖率没到门槛也只复核", BID, "    if coverage_gate and coverage_gate[1]:", "    if False:", "覆盖率也没到门槛"),
    Mutant("配置里的覆盖率认不出来", BID, "coverage_gate is not None or any(", "any(", "写在 pytest 配置里"),
    Mutant("那边绿了就不看日志", BID, "    log = worker_log(job)\n", '    log = worker_log(job) if exit_code else ""\n', "只补跑跳过的"),
    Mutant("Ctrl-C 时杀掉正在取消的进程", BID, "    except KeyboardInterrupt: ", "    except KeyboardInterrupt:\n        follower.kill() ", "跟随时按 Ctrl-C"),
    Mutant("看日志时把跟随的话再打一遍", BID, 'stderr=subprocess.DEVNULL, text=True, errors="replace"', 'text=True, errors="replace"', "不把它再打一遍"),
    Mutant("日志里有乱码就崩", BID, 'text=True, errors="replace", check=False)', "text=True, check=False)", "有乱码也不碍事"),
    Mutant("没跑完也算过", BID, "    if STOPPED_EARLY.search(", "    if False and STOPPED_EARLY.search(", "见红就停"),
    Mutant("红再多也逐条复核", BID, "RECHECK_MAX = 300 ", "RECHECK_MAX = 10 ** 9 ", "红得太多"),
    Mutant("退 1 却没有红的也往下走", BID, "not 0 < len(failed) <= RECHECK_MAX:", "len(failed) > RECHECK_MAX:", "却没有一条是红的"),
    Mutant("跳过太多也整条重跑", BID, "if exit_code == PYTEST_TESTS_FAILED and not 0 <",
           "if len(skipped) > RECHECK_MAX or exit_code == PYTEST_TESTS_FAILED and not 0 <", "跳过得再多"),
    Mutant("复核照样开多进程", BID, '*["-n0"] * is_parallel, ', "", "不开多进程"),
    Mutant("复核照样算覆盖率", BID, '*["--no-cov"] * has_coverage', "", "不算覆盖率"),
    Mutant("没法再跑时算通过", BID, "        return Verdict(exit_code or NOT_STARTED)", "        return Verdict(exit_code)", "那边退 0、本机内存一直危急"),
    Mutant("超内存不加", BID, "if exit_code == OUT_OF_MEMORY and route.mem_gb < MAX_GB:", "if False:", "再派一次"),
    Mutant("超内存拿本机去试", BID, "    if exit_code == OUT_OF_MEMORY:", "    if False:", "12G 也不够"),
    Mutant("没开始也当结果", BID, "    if exit_code == NOT_STARTED:", "    if False:", "确定没开始"),
    Mutant("可能有副作用的也重跑", BID, " or not route.is_check:", ":", "--anywhere 退 125"),
    Mutant("被取消了还重跑", BID, "if exit_code in CANCELLED or ", "if ", "退 143"),
    Mutant("被 Ctrl-C 打断的也重跑", BID, "CANCELLED = {128 + signal.SIGINT, ", "CANCELLED = {", "退 130"),
    Mutant("跟到一半失联也当结果", BID, "if exit_code >= TOOL_ERROR or route", "if exit_code > TOOL_ERROR or route", "vitest 在工作机上退 125"),
    Mutant("那边找不到命令也当结果", BID, "if exit_code >= TOOL_ERROR or route", "if route", "vitest 在工作机上退 127"),
    Mutant("一条都没选中也重跑", BID, "(0, PYTEST_TESTS_FAILED, PYTEST_NOTHING_COLLECTED):\n        return recheck",
           "(0, PYTEST_TESTS_FAILED):\n        return recheck", "pytest 在工作机上退 5"),
    # heavy_slot 里的接线
    Mutant("--here 不管用", SLOT, "    if args.why:\n", "    if False:\n", "--here 带了原因只在本机"),
    Mutant("没有 worker_run.py 也去试", SLOT, "    if not worker_bid.WORKER_RUN.is_file() or getattr(", "    if getattr(", "没有 worker_run.py 时和以前一样"),
    Mutant("已经在槽里的也去派", SLOT, "    if not os.environ.get(HELD_ENV):\n        label = args.label or Path(command[0]).name\n        fd = ",
           "    if True:\n        label = args.label or Path(command[0]).name\n        fd = ", "已经在槽里的直接跑"),
    Mutant("部署门也派", SLOT, ' or getattr(args, "priority", None) == "deploy"', "", "部署门只在本机"),
    Mutant("不看标准输入", SLOT, "    if has_piped_stdin():", "    if False:", "接了管道的只在本机"),
    Mutant("接了管道时不说为什么", SLOT, '"" if wants_here else "。没去工作机：标准输入接着管道或文件，送不过去；命令不读它的话，末尾加 < /dev/null"', '""', "又要等：说清为什么没去"),
    Mutant("标准输入是文件也派", SLOT, " or stat.S_ISREG(mode)", "", "接了文件"),
    Mutant("没有数据的套接字也当要读", SLOT, "        return bool(select.select([sys.stdin], [], [], 0)[0])", "        return True", "没有数据的套接字"),
    Mutant("没有领先时间", SLOT, "            bid.wait_result(head_start) ", "            #", "本机不抢"),
    Mutant("默认不给领先时间", SLOT, "300 if route.is_suite else 30", "0", "默认给工作机 30 秒"),
    Mutant("放行口总给领先时间", SLOT, "        head_start = 0\n", "        head_start = worker_head_start(route)\n", "不给领先时间"),
    Mutant("CPU 满了也不让工作机先", SLOT, "        head_start = worker_head_start(route)\n        print",
           "        head_start = 0\n        print", "工作机还没答：本机先不起"),
    Mutant("放行口不看 CPU", SLOT, "    cpu_full = cpu_full_reading()\n    route", "    cpu_full = None\n    route", "CPU 满时 admit 把能去的派去工作机"),
    Mutant("CPU 没满也算满", SLOT, 'percent >= knob("HEAVY_CPU_FULL_PCT", 85)', "percent >= 0", "CPU 没到线"),
    Mutant("要排队也不去问工作机", SLOT, "                raise NotNow\n", "                pass\n", "离上次放行不到间隔时"),
    Mutant("排队时不看工作机", SLOT, "    try:\n        while True:\n            job = bid.poll() if bid else None\n            if job:\n                return job\n"
           "            is_worker_waiting", "    try:\n        while True:\n            is_worker_waiting", "在排队时工作机接下了"),
    Mutant("放行口不看工作机", SLOT, "            job = bid.poll() if bid else None\n            if job:\n                return job, None\n",
           "", "admit 把能去的派去"),
    Mutant("本机先轮到却不撤回", SLOT, "    job = bid.withdraw() if bid else None       # 槽到手", "    job = None       # 槽到手",
           "那边的排队撤回"),
    Mutant("让给那边却占着槽", SLOT, "        fcntl.flock(slot_fd, fcntl.LOCK_UN)\n        return job", "        return job", "槽马上放开"),
    Mutant("放行后不撤回", SLOT, "    job = bid.withdraw() if bid else None\n    if job:\n        place.close()\n        return job, None\n", "", "那边撤回了"),
    Mutant("等满时不撤回", SLOT, "                job = bid.withdraw()\n                if not job:\n                    raise", "                raise",
           "等满时撤回了"),
    Mutant("等满时那边刚好起来也不管", SLOT, "                if not job:\n                    raise", "                raise", "等满那一刻"),
    Mutant("放行后撤不回来也在本机跑", SLOT, "    if job:\n        place.close()\n        return job, None\n", "", "放行那一刻"),
    Mutant("都正常也去问工作机", SLOT, "    if why_first:\n", "    if True:\n", "内存和 CPU 都正常时"),
    Mutant("磁盘不够就不等工作机", SLOT, "if not (has_had_disk or is_worker_waiting):", "if not has_had_disk:", "磁盘不够：照样能去工作机"),
    Mutant("磁盘只看第一次", SLOT, "            readings = read_readings()      # 每轮", "            readings = read_readings() if last_report is None else readings      # 每轮",
           "后面的不会被它挡住"),
    Mutant("轮到本机时不说", SLOT, '                print(f"heavy-slot: [{label}] 轮到本机了，在本机跑", file=sys.stderr)\n', "", "本机先轮到：说一声"),
    Mutant("磁盘不够照样在本机起", SLOT, '            reason = "磁盘不够，只等工作机" if is_disk_short and is_worker_waiting else None', "            reason = None",
           "磁盘不够、工作机还没接"),
    Mutant("排队中途磁盘一波动就赶出去", SLOT, "has_had_disk = has_had_disk or not is_disk_short", "has_had_disk = not is_disk_short", "不会被赶出去（--here）"),
    Mutant("磁盘不够、又没有工作机可等，也干等", SLOT, "if is_disk_short and is_worker_waiting else None", "if is_disk_short else None", "槽空了照常在本机跑（--anywhere）"),
    Mutant("回本机重跑时又去工作机", SLOT, "            route = verdict.next_route", "            pass", "不再去工作机"),
    Mutant("回本机重跑时不排队", SLOT, "    wait_here(None)\n    return None", "    return None", "整条重跑也要占着槽"),
    Mutant("在工作机跑的不记历史", SLOT, '            append_history(slot_dir(), {**record, "ended": now_iso(), "exit_code": exit_code, "final": verdict.exit_code})\n', "",
           "历史记录：在工作机跑的"),
    Mutant("再跑之前危急只等一轮", SLOT, "            if time.monotonic() >= give_up:", "            if True:", "没到上限之前不止等一轮"),
    Mutant("再跑之前危急就一直等", SLOT, "            if time.monotonic() >= give_up:", "            if False:", "本机内存一直危急没法再跑"),
    Mutant("不说为什么没去", SLOT, "{hint if last_report is None else ''}\", file=sys.stderr)\n                last_report = now\n            pause = bid.pause if bid else time.sleep\n"
           "            pause(poll)", "\", file=sys.stderr)\n                last_report = now\n            pause = bid.pause if bid else time.sleep\n            pause(poll)",
           "说明为什么没去"),
    Mutant("危急时不说怎么去", SLOT, "过会儿再试{hint}", "过会儿再试", "告诉它怎么去工作机"),
    # 整套测试
    Mutant("点了名的也当整套", ROUTE, "    return not is_named and not any(", "    return not any(", "pytest tests/a.py：不是整套测试"),
    Mutant("-k 挑的也当整套", ROUTE, " or PICKS_BY_NAME.match(arg)", "", "pytest -kx：不是整套测试"),
    Mutant("只认单独写的 -k", ROUTE, '"-[qvsxl]*k"', '"-k"', "pytest -xvk x：不是整套测试"),
    Mutant("别的选项的值里有 k 也当成挑", ROUTE, '"-[qvsxl]*k"', '"-[a-z]*k"', "pytest -rsk：是整套测试"),
    Mutant("只列清单的也当整套", ROUTE, '"--fixtures", "--markers", ', "", "pytest --fixtures：不是整套测试"),
    Mutant("不跑的文件当成点了名", ROUTE, " and before not in SKIPS_SOME", "", "pytest --ignore tests/a.py：是整套测试"),
    Mutant("没装 xdist 也多开几路", ROUTE, " and has_xdist(command[command_index(command)[1]], calls[0].cwd):", ":", "没装 xdist：不多开几路"),
    Mutant("自己写了 -n 的也多开", ROUTE, "    if xdist_workers(pytest_args) is None and has_xdist", "    if has_xdist", "venv/bin/pytest -q -n 4"),
    Mutant("多开了几路，内存不跟着加", ROUTE, 'mem_gb=memory_gb("pytest", list(worker_args)))', "mem_gb=route.mem_gb)", "在那边开 8 路、给 12G"),
    Mutant("多开的几路没送过去", BID, "pytest_command(route, cache_dir, *route.worker_args)", "pytest_command(route, cache_dir)", "在那边开 8 路"),
    Mutant("几路一起跑不限线程", BID, "                env = {**ONE_THREAD_EACH, **env}\n", "                pass\n", "每一路只用一个线程"),
    Mutant("限线程盖掉调用者自己设的", BID, "{**ONE_THREAD_EACH, **env}", "{**env, **ONE_THREAD_EACH}", "调用者自己设过的照他的"),
    Mutant("只有一路也限线程", BID, "if xdist_workers([*route.pytest_args, *route.worker_args]) not in {None, *SERIAL}:", "if True:", "也不限线程"),
    Mutant("自己多开的几路撑爆内存也不退回一路", BID, "in (PYTEST_INTERRUPTED, PYTEST_USAGE_ERROR, OUT_OF_MEMORY) and route", "in (PYTEST_INTERRUPTED, PYTEST_USAGE_ERROR) and route",
           "内存撑爆了：改成一路再派一次"),
    Mutant("自己多开的几路见红就停也回本机", BID, "in (PYTEST_INTERRUPTED, PYTEST_USAGE_ERROR, OUT", "in (PYTEST_USAGE_ERROR, OUT", "自己多开了几路、退 2"),
    Mutant("不认我们加的 -n 也回本机", BID, "in (PYTEST_INTERRUPTED, PYTEST_USAGE_ERROR, OUT", "in (PYTEST_INTERRUPTED, OUT", "自己多开了几路、退 4"),
    Mutant("几路收集到的不一样也往下走", BID, "    if route.worker_args and UNEVEN_COLLECTION in log:", "    if False:", "几路收集到的用例不一样"),
    Mutant("整个文件的和单条的混在一起再跑", BID, "filter(None, (whole_files, doubtful - whole_files))", "(doubtful,)", "整个文件的单独跑一次"),
    Mutant("整个文件的也要逐条对上", BID, " or (not case.classname and case.file in files)", "", "单条的单独跑一次"),
    Mutant("整个文件没跑到也当对上了", BID, "(not case.classname and case.file in files)", "not case.classname", "整个没收集的文件在本机也没跑到"),
    Mutant("两边都一条没跑也算过", BID, "    if exit_code == code == PYTEST_NOTHING_COLLECTED:", "    if False:", "按本机的算 5"),
    Mutant("一条都没有也算过", BID, "    if not doubtful:\n        return Verdict(exit_code)", "    if not doubtful:\n        return Verdict(0)", "pytest 在工作机上退 5"),
    Mutant("本机也整个跳过时改成把整套跑一遍", BID, '"--lfnf=none", ', "", "再跑时不开多进程"),
    Mutant("只写 --here 也留在本机", SLOT, "    if args.why:\n", "    if args.here or args.why:\n", "只写 --here 不算数"),
    Mutant("留在本机的原因不记", SLOT,
           '        append_history(slot_dir(), {"label": label, "started": now_iso(), "where": "mac", "why": args.why, "command": command})\n', "",
           "留在本机的原因记进历史"),
    Mutant("整套测试也只给 30 秒", SLOT, "300 if route.is_suite else 30", "30", "整套测试默认给 300 秒"),
    Mutant("整套测试不先问", SLOT, '    if route.is_suite:\n        return "整套测试"\n', "", "整套测试，本机闲着时"),
    Mutant("本机还有别的在跑也不先问", SLOT, "if route.pytest_args is not None and len(running_here(slot_dir())) > own_places else None", "if False else None",
           "点了名的 pytest 先问工作机"),
    Mutant("别的检查也先问", SLOT, "if route.pytest_args is not None and len(running", "if len(running", "别的检查照常在本机起"),
    Mutant("自己外面那层也当成别的在跑", SLOT, "own_places = int(ADMITTED_ENV in os.environ)", "own_places = 0", "外面那层占的位子不是「别的」"),
    Mutant("那边等的时间盖不住本机这边", SLOT, "wait_max=sum(limits.values())", 'wait_max=limits["wait_max"]', "盖得住本机这边的两段等待"),
    Mutant("再跑不占位子", SLOT, "            with contextlib.closing(place):\n", "            place.close()\n            with contextlib.nullcontext():\n",
           "但占一个位子"),
    Mutant("放行的命令不带标记", SLOT, "        os.environ.setdefault(ADMITTED_ENV, str(os.getpid()))\n", "", "环境里带着自己的 pid"),
    Mutant("再跑的命令不带标记", SLOT, "env={ADMITTED_ENV: str(os.getpid()), **os.environ}, ", "", "但占一个位子"),
    # 本机同时跑几个
    Mutant("不限同时几个", SLOT, "    if len(running) < RUNNING_MAX:", "    if True:", "新的先等着", SLOT_TESTS),
    Mutant("多放一个", SLOT, "RUNNING_MAX = 5 ", "RUNNING_MAX = 6 ", "新的先等着", SLOT_TESTS),
    Mutant("少放一个", SLOT, "RUNNING_MAX = 5 ", "RUNNING_MAX = 4 ", "不到 5 个：马上放", SLOT_TESTS),
    Mutant("常驻服务一直算", SLOT, "[task for task in tasks if task.seconds < SERVICE_AFTER_SEC]", "tasks", "当常驻服务", SLOT_TESTS),
    Mutant("跑满一分钟就不算", SLOT, "SERVICE_AFTER_SEC = 2 * 3600 ", "SERVICE_AFTER_SEC = 60 ", "新的先等着", SLOT_TESTS),
    Mutant("占着槽的不算", SLOT, "    if holder:\n        tasks.append", "    if False:\n        tasks.append", "占着槽的也算在跑的", SLOT_TESTS),
    Mutant("里面的也另算一个", SLOT, 'if not place.get("inside") and str(', "if str(", "里面的不另算", SLOT_TESTS),
    Mutant("里面拿到槽的算成两个", SLOT, '(holder, *map(read_json, live_tickets(directory / "queue", None)))', 'map(read_json, live_tickets(directory / "queue", None))',
           "只算槽里那个", SLOT_TESTS),
    Mutant("里面在排槽的，外面那层也算", SLOT, '(holder, *map(read_json, live_tickets(directory / "queue", None)))', "(holder,)", "外面那层不算在跑", SLOT_TESTS),
    Mutant("里面的也等位子", SLOT, "(None if inside else crowd_refusal(", "(crowd_refusal(", "里面的不等位子", SLOT_TESTS),
    Mutant("里面的排在外面那些后头", SLOT, 'return is_crowded and not ticket.get("inside"), ', "return is_crowded, ", "里面的不等位子", SLOT_TESTS),
    Mutant("里面的什么时候都先走", SLOT, 'return is_crowded and not ticket.get("inside"), ', 'return not ticket.get("inside"), ', "外面先来的先走", SLOT_TESTS),
    Mutant("不看会话占了几个", SLOT, 'held[ticket.get("session", "")], path.name', "0, path.name", "占着位子的会话先来却还等着", SLOT_TESTS),
    Mutant("等满了也要排到最前", SLOT, "if (ahead == 0 or has_expired) and try_lock", "if ahead == 0 and try_lock", "被挂起了", SLOT_TESTS),
    Mutant("挤的时候也按平时的上限", SLOT, "crowd_wait_max if is_crowded else max(wait_max, min(crowded_sec + wait_max, crowd_wait_max))", "wait_max", "挤的时候", SLOT_TESTS),
    Mutant("挤着等的也算进平时的上限", SLOT, "crowded_sec += (waited - before) * is_crowded", "pass", "挤着等的不算进平时的上限", SLOT_TESTS),
    Mutant("每挤一次就重新等满", SLOT, "crowded_sec += (waited - before) * is_crowded", "crowded_sec = waited if is_crowded else crowded_sec", "也不重新等满", SLOT_TESTS),
    Mutant("两段加起来不封顶", SLOT, "min(crowded_sec + wait_max, crowd_wait_max)", "crowded_sec + wait_max", "两段加起来不超过", SLOT_TESTS),
    Mutant("没挤过的也被挤的上限截住", SLOT, "max(wait_max, min(crowded_sec + wait_max, crowd_wait_max))", "min(crowded_sec + wait_max, crowd_wait_max)",
           "不受挤的上限限制", SLOT_TESTS),
    Mutant("内存拦着的也按挤的上限", SLOT, "is_crowded = not inside and crowd_refusal(running) is not None", "is_crowded = not inside", "拦住它的只是内存", SLOT_TESTS),
    Mutant("--wait-max 只管平时", SLOT, '"crowd_wait_max": wait_max}\n', '"crowd_wait_max": 5}\n', "--wait-max 写了就按它", SLOT_TESTS),
    Mutant("命令一退出就让出位子", SLOT, "os.set_inheritable(place.fd, True)", "os.set_inheritable(place.fd, False)", "它留下的子进程还占着位子", SLOT_TESTS),
    Mutant("status 不列在跑的", SLOT, "[task._asdict() for task in running_here(directory)]", "[]", "列出本机在跑的", SLOT_TESTS),
    # 问内核要 CPU 计数
    Mutant("CPU 计数改回问合计", SLOT, "    counts = ticks[:size.value]\n",
           "    counts, four = (ctypes.c_uint32 * 4)(), ctypes.c_uint32(4)\n"
           "    libc.host_statistics(libc.mach_host_self(), 3, ctypes.byref(counts), ctypes.byref(four))\n",
           "次次是新读数", SLOT_TESTS, "Darwin"),
    Mutant("CPU 计数少加一个核", SLOT, "counts = ticks[:size.value]", "counts = ticks[states:size.value]", "对得上系统的合计", SLOT_TESTS, "Darwin"),
    Mutant("CPU 计数空闲取错格", SLOT, "cpu_load_info, states, idle = 2, 4, 2 ", "cpu_load_info, states, idle = 2, 4, 3 ", "对得上系统的合计", SLOT_TESTS, "Darwin"),
]


def run_suite(mutant: Optional[Mutant], tests: str) -> Tuple[int, list]:
    """在一份临时副本上跑测试，返回 (退出码, 转红的用例标签)。mutant 为 None 时原样跑。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "scripts"
        root.mkdir()
        for name in (ROUTE, BID, SLOT):
            shutil.copy(SCRIPTS / name, root)
        (root / "hooks").symlink_to(SCRIPTS / "hooks")
        if mutant:
            source = (root / mutant.target).read_text(encoding="utf-8")
            found = source.count(mutant.old)
            assert found == 1, f"{mutant.name}：要改的那段代码应该刚好一处，实有 {found} 处，变异清单没跟上"
            source = source.replace(mutant.old, mutant.new)
            compile(source, mutant.name, "exec")       # 改完连语法都过不了的，什么用例都会红，证明不了东西
            (root / mutant.target).write_text(source, encoding="utf-8")
        done = subprocess.run(["bash", str(TESTS / tests)], env={**os.environ, "SCRIPTS": str(root), "SLOT": str(root / SLOT)},
                              capture_output=True, text=True, errors="replace", check=False)
    return done.returncode, re.findall(r"^FAIL: (.*)$", done.stdout, flags=re.M)


def main() -> int:
    parser = argparse.ArgumentParser(description="变异自证（说明见文件头）")
    parser.add_argument("-j", type=int, default=2, dest="jobs")
    parser.add_argument("keyword", nargs="?", default="")
    args = parser.parse_args()
    named = [mutant for mutant in MUTANTS if args.keyword in mutant.name]
    selected = [None, None, *(mutant for mutant in named if mutant.only_on in ("", platform.system()))]
    tests = [WORKER_TESTS, SLOT_TESTS, *(mutant.tests for mutant in selected[2:])]
    problems = 0
    with ThreadPoolExecutor(args.jobs) as pool:
        for mutant, (code, red) in zip(selected, pool.map(run_suite, selected, tests)):
            is_expected = any(mutant.expected_red in label for label in red) if mutant else code == 0
            problems += not is_expected
            labels = "；".join(label[:40] for label in red[:4]) + (f" 等 {len(red)} 条" if len(red) > 4 else "")
            print(f"{'符合' if is_expected else '不符合!'}  {mutant.name if mutant else '原样副本'} → {labels or '全绿'}", flush=True)
    print(f"{len(selected) - 2} 条变异，{problems} 处不符合预期，{len(named) + 2 - len(selected)} 条这台机器上验不了，跳过")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
