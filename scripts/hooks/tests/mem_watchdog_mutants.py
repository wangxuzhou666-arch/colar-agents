#!/usr/bin/env python3
"""内存看门狗、击杀通知 hook、安装脚本的变异自证：逐条改坏一处判据，确认测试里对应的用例真的转红。

跑法：python3 scripts/hooks/tests/mem_watchdog_mutants.py [名字里的关键字]（改了判据再跑，不进日常测试）
  全跑占满 4 个 worker，有负载的机器上实测 168 条约 44 分钟，现在多少条按比例估；走独占槽：python3 scripts/heavy_slot.py run --label mw-mutants -- <上面那条命令>
改坏的是临时目录里的副本。needs_e2e 的几条要真发信号才验得出，只收「不影响可杀集合」的变异；其余一律跳过真杀那段。
退出码：有变异没转红、转红的不是预期用例、或原样副本不绿 → 1。
"""
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple, Tuple

WORKERS = 4     # 每条变异各用各的临时目录，互不相干；要真发信号的那几条看时序，仍然一条一条跑
TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parents[1]
WATCHDOG, NOTICE_PY, NOTICE_SH, INSTALLER = ("mem_watchdog.py", "hooks/mem_kill_notice.py", "hooks/mem_kill_notice.sh",
                                             "install_mem_watchdog.sh")
SUITES = {WATCHDOG: ("test_mem_watchdog.sh", "WATCHDOG", WATCHDOG), NOTICE_PY: ("test_mem_kill_notice.sh", "HOOK", NOTICE_SH),
          NOTICE_SH: ("test_mem_kill_notice.sh", "HOOK", NOTICE_SH),
          INSTALLER: ("test_install_mem_watchdog.sh", "INSTALLER", INSTALLER)}


class Mutant(NamedTuple):
    name: str
    target: str
    old: str                # 在目标文件里必须恰好出现一次
    new: str
    expected_red: str       # 空格分隔，每个都要红。用例编号按整个编号比；安装脚本的用例没有编号，按标签片段比
    needs_e2e: bool = False
    also: Tuple[Tuple[str, str], ...] = ()      # 一起改坏的另外几处：两层防线互相遮住时，两层都拆才看得出差别


MUTANTS = [
    # 可杀集合
    Mutant("不排除 claude 自身", WATCHDOG, "return is_claude(process) or self._is_exempt(process)", "return self._is_exempt(process)", "A6"),
    Mutant("不排除 claude 的祖先", WATCHDOG, "for ancestor in _parent_chain(table.get, claude)}", "for ancestor in ()}",
           "A6 A8 S1.1 S1.2 S1.3 S1.5 S1.7"),
    Mutant("全机进程都可杀", WATCHDOG, "descendants = [table[pid] for pid in owners]", "descendants = list(table.values())", "A1"),
    Mutant("不认 claude.exe", WATCHDOG, '("claude", "claude.exe")', '("claude",)', "A9"),
    Mutant("路径丢失后不认版本号短名", WATCHDOG, r'r"(^|/claude/versions/)', r'r"(/claude/versions/)', "A9"),
    Mutant("claude 判据放宽成前缀", WATCHDOG, 'if name in ("claude", "claude.exe"):', 'if name.startswith("claude"):', "A10"),
    Mutant("只剩短名的 claude 列进豁免名单", WATCHDOG, "if self._is_exempt(process) and not is_claude(process)}", "if self._is_exempt(process)}", "A13"),
    Mutant("ONLY_CLAUDE_PID 不生效", WATCHDOG, "return claude.identity if self.config.only_claude_pid in (None, claude.pid) else None",
           "return claude.identity", "A11 B8"),
    # 安全边界一：claude 的祖先
    Mutant("只保护最外层 claude 的祖先", WATCHDOG, "for claude in claude_like for ancestor",
           "for claude in claude_like if not any(is_claude(outer) for outer in _parent_chain(table.get, claude)) for ancestor", "S1.1 S1.2"),
    Mutant("下手前不重扫", WATCHDOG, "        self.observe()      # 读占用", "        # 读占用", "S1.3 S3.1"),
    Mutant("复查不看后代里有没有 claude", WATCHDOG, "if current.pid in self._claude_ancestors:", "if False:", "A6 A8 S1.3 S1.4 S1.5 S1.7 S1.8 S1.9"),
    Mutant("放弃了不留记录", WATCHDOG, "if refusal != GONE]", "if not refusal]", "S1.3 S1.4 L1.2 L8.7"),
    Mutant("宽限期后不复查目标", WATCHDOG, "            if refusal in (None, GONE):\n", "            if True:\n", "S1.5 S1.6 L8.9"),
    Mutant("落盘后才放弃的不补记录", WATCHDOG, "        self._append_kills([kill])\n", "", "S1.5 S1.7 S3.2 L1.1 L1.5 L1.6 L8.5 L8.8"),
    Mutant("放弃了还弹通知", WATCHDOG, "        for strike in self._signal_all(standing, signal.SIGKILL):\n",
           "        self._signal_all(standing, signal.SIGKILL)\n        for strike in strikes:\n", "S1.5 L1.6 L8.5 L8.9"),
    Mutant("动过手就永远不管", WATCHDOG, "            self._last_strike_at = self.system.clock()\n",
           "            self._last_strike_at = self.system.clock()\n"
           "            self._struck.update(victim.identity for strike in strikes for victim in strike.victims)\n", "S1.6 S1.9 L5.2"),
    Mutant("走进 claude 名下继续找", WATCHDOG, "            if is_claude(member):\n                continue\n", "", "S1.9"),
    # 记录落盘到发信号之间
    Mutant("落盘后不重扫", WATCHDOG, "        self.observe()      # 读命令行和写盘", "        # 读命令行和写盘", "S1.7 S1.8 S3.2 L8.8"),
    Mutant("落盘后重扫了但不复查", WATCHDOG, "            if refusal:\n", "            if False:\n", "S1.7 S1.8 S3.2 L8.8"),
    Mutant("补的放弃记录换了 id", WATCHDOG, 'kill["aborted"] = reason', "kill.update(id=uuid.uuid4().hex, aborted=reason)", "S1.5 S1.7 L8.5"),
    Mutant("每次击杀都用同一个 id", WATCHDOG, '{"id": uuid.uuid4().hex,', '{"id": "same",', "S1.6"),
    Mutant("目标最后一刻变了，后代照发", WATCHDOG, "for strike in going for victim in strike.victims):", "for strike in strikes for victim in strike.victims):",
           "L1.5 L1.6"),
    Mutant("目标最后一刻变了，不算放弃", WATCHDOG,
           '                self._abort(strike.kill, f"发 {signal.Signals(signum).name} 前一刻，目标自己变成了 claude 或受保护的程序")\n',
           "                going.append(strike)\n", "L1.5 L1.6"),
    Mutant("status 把放弃的那次算两条", WATCHDOG, 'kills[kill.get("id", number)] = kill', "kills[number] = kill", "H7"),
    Mutant("没有 id 的旧记录并成一条", WATCHDOG, 'kill.get("id", number)', 'kill.get("id")', "H8"),
    # 安全边界二：认 claude 只看可执行文件
    Mutant("按命令行认 claude", WATCHDOG, "for process in table.values() if is_claude(process)]",
           'for process in table.values() if is_claude(process) or (not process.link_only and "claude" in self.system.command(process))]',
           "S2.1 S2.2 S2.3 S2.4 S2.5"),
    Mutant("路径里有 claude 字样就算", WATCHDOG, 'if name in ("claude", "claude.exe"):', 'if "claude" in process.exe:', "S2.5 A10"),
    # 安全边界三：发信号前核对身份
    Mutant("复查不核对目标还在不在", WATCHDOG, "        if current is None:\n            return GONE\n",
           "        current = current or process\n", "S3.1 S3.2"),
    Mutant("发信号前不核对身份", WATCHDOG, "        current = if_same(self.system.process(process.pid), process)\n",
           "        current = self.system.process(process.pid)\n", "S3.3 S3.4 S3.5 S3.7"),
    Mutant("身份只比 pid", WATCHDOG, "current.identity == process.identity else None", "current.pid == process.pid else None",
           "S3.1 S3.2 S3.3 S3.4 S3.5 S3.6 S3.7"),
    Mutant("找后代时根只比 pid", WATCHDOG, "(if_same(self.table.get(root.pid), root) for root in roots)", "(self.table.get(root.pid) for root in roots)", "S3.6"),
    # 安全边界四：孤儿只认直接看到过的
    Mutant("launchd 的孩子都算孤儿", WATCHDOG, "owner = self._owners.get(process.identity)\n",
           "owner = self._owners.get(process.identity) or next((claude.identity for claude in self.claudes.values()), None)\n", "S4.1 S4.2 A5"),
    Mutant("不记孤儿", WATCHDOG, "owner = self._owners.get(process.identity)\n", "owner = None\n", "B1 B3 B5"),
    Mutant("孤儿只按 pid 认", WATCHDOG, "owner = self._owners.get(process.identity)\n",
           "owner = {known[0]: owner for known, owner in self._owners.items()}.get(process.pid)\n", "B4"),
    Mutant("fork 了不去看孩子", WATCHDOG, "watchdog.note_forks(forked_pids)", "pass", "B5 B6"),
    Mutant("fork 时只看一层", WATCHDOG, "            pending += fresh_pids\n", "", "B6"),
    Mutant("无关进程 fork 的孩子也记", WATCHDOG, "self._owners.get(parent.identity)", "self._owners.get(parent.identity, (100, 1))", "B7"),
    # 安全边界五：三个应用目录与取不到路径的
    Mutant("不看应用目录", WATCHDOG, "return is_in_app and TOOLCHAIN_DIR not in process.exe", "return False",
           "S5.0 S5.1 S5.2 S5.3 S5.7 S5.8"),
    Mutant("工具链目录也保护", WATCHDOG, "return is_in_app and TOOLCHAIN_DIR not in process.exe", "return is_in_app", "S5.9"),
    Mutant("整个 Xcode.app 都不保护", WATCHDOG, 'TOOLCHAIN_DIR = ".app/Contents/Developer/"', 'TOOLCHAIN_DIR = "/Xcode.app/"', "S5.0"),
    Mutant("路径里有 Developer 就不保护", WATCHDOG, 'TOOLCHAIN_DIR = ".app/Contents/Developer/"', 'TOOLCHAIN_DIR = "/Developer/"', "S5.1"),
    Mutant("放宽成任意位置的 .app", WATCHDOG, 'process.exe.startswith(APP_ROOTS) and ".app/"', '".app/"', "S5.4"),
    Mutant("应用目录下不是 .app 的也排除", WATCHDOG, 'process.exe.startswith(APP_ROOTS) and ".app/" in process.exe', "process.exe.startswith(APP_ROOTS)", "S5.5"),
    Mutant("去掉 /Applications", WATCHDOG, '("/Applications/", "/System', '("/System', "S5.1 S5.7"),
    Mutant("去掉 /System/Applications", WATCHDOG, '"/System/Applications/", ', "", "S5.2"),
    Mutant("去掉 ~/Applications", WATCHDOG, ', os.path.realpath(os.path.expanduser("~/Applications")) + "/")', ")", "S5.3"),
    Mutant("~/Applications 不解析链接", WATCHDOG, 'os.path.realpath(os.path.expanduser("~/Applications"))', 'os.path.expanduser("~/Applications")', "S5.3"),
    Mutant("取不到路径的默认可杀", WATCHDOG, "return not has_path or self._recognize_app(process)",
           "return has_path and self._recognize_app(process)", "S5.6 S5.7"),
    # 谁跟着收信号有两层：扫表时按 _refusal 挑一遍，发之前按现读到的样子再拦一遍
    Mutant("挑后代时不看能不能动手", WATCHDOG, "            if self._refusal(member) is None:\n", "            if True:\n", "S5.7 S5.10 S1.9 L7.2 L8.6 L8.10"),
    Mutant("复查不看它自己是谁", WATCHDOG, '            return "是看门狗自己"\n        if self._is_untouchable(current):',
           '            return "是看门狗自己"\n        if False:', "A6 S5.6 L1.2"),
    Mutant("发之前不看它变成了谁", WATCHDOG, "            return True\n        if self._is_untouchable(current):", "            return True\n        if False:",
           "L1.3 L1.4 L1.5 L1.6"),
    Mutant("发之前只看是不是应用", WATCHDOG, "            return True\n        if self._is_untouchable(current):",
           "            return True\n        if self._is_exempt(current):", "L1.3 L1.4 L1.5 L1.6"),
    Mutant("发之前只看是不是 claude", WATCHDOG, "            return True\n        if self._is_untouchable(current):",
           "            return True\n        if is_claude(current):", "L1.3 L1.4 L1.5 L1.6"),
    Mutant("两层都拆：信号也发给被排除的后代", WATCHDOG, "            if self._refusal(member) is None:\n", "            if True:\n", "S5.7 S5.8 S1.9 L1.3 L1.4",
           also=(("            return True\n        if self._is_untouchable(current):", "            return True\n        if False:"),)),
    # R1
    Mutant("R1 比较反向", WATCHDOG, "reading.footprint > self.config.cap_bytes", "reading.footprint < self.config.cap_bytes", "C1 C2"),
    Mutant("R1 边界含等号", WATCHDOG, "reading.footprint > self.config.cap_bytes", "reading.footprint >= self.config.cap_bytes", "C1"),
    Mutant("后代不一起杀", WATCHDOG, "for child in self._children[member.pid]:", "for child in ():", "C5"),
    Mutant("动手前不记下后代", WATCHDOG, "strikes.append(Strike(kill, target, self._victims([target])))", "strikes.append(Strike(kill, target, [target]))", "S1.9"),
    Mutant("不补 SIGKILL", WATCHDOG, "for strike in self._signal_all(standing, signal.SIGKILL):", "for strike in standing:", "C8"),
    Mutant("不给 SIGTERM 的机会", WATCHDOG, "self._signal_all(strikes, signal.SIGTERM)", "self._signal_all(strikes, signal.SIGKILL)", "C2 C8"),
    Mutant("杀完再查归属", WATCHDOG, '"claude_pid": reading.claude[0]', '"claude_pid": self._owners[process.identity][0]', "C2 F2"),
    Mutant("套着的目标收两遍", WATCHDOG, "            if member.identity not in targets:\n", "            if True:\n", "C9 L11.1"),
    Mutant("共同的后代收两遍", WATCHDOG, "list(dict.fromkeys(process for process in standing if process))", "[process for process in standing if process]", "C9"),
    # R2
    Mutant("R2 警告级也杀", WATCHDOG, "pressure == PRESSURE_CRITICAL", "pressure >= 2", "D2"),
    Mutant("R2 从小到大挑", WATCHDOG, "return sorted(found, reverse=True)", "return sorted(found)", "D1"),
    Mutant("R2 一次全杀", WATCHDOG, "for reading in candidates[:1] if", "for reading in candidates if", "D1"),
    Mutant("R2 没有下限", WATCHDOG, "if reading.footprint >= self.config.crit_floor_bytes]", "]", "D3"),
    Mutant("R2 下限不含等号", WATCHDOG, "reading.footprint >= self.config.crit_floor_bytes", "reading.footprint > self.config.crit_floor_bytes", "D4"),
    Mutant("R2 不冷却", WATCHDOG, "pressure == PRESSURE_CRITICAL and self._is_cooled_down()", "pressure == PRESSURE_CRITICAL", "D5 D8"),
    Mutant("冷却到点不放行", WATCHDOG, "self._last_strike_at >= self.config.cooldown_sec", "self._last_strike_at > self.config.cooldown_sec", "D6"),
    Mutant("R1 也受冷却限制", WATCHDOG, "if reading.footprint > self.config.cap_bytes]",
           "if reading.footprint > self.config.cap_bytes and self._is_cooled_down()]", "D7"),
    # 默认阈值与 R2 的开关
    Mutant("默认上限写回 6", WATCHDOG, '"MEM_WATCHDOG_CAP_GB", 8)', '"MEM_WATCHDOG_CAP_GB", 6)', "M1 M6 M7"),
    Mutant("默认上限放宽到 10", WATCHDOG, '"MEM_WATCHDOG_CAP_GB", 8)', '"MEM_WATCHDOG_CAP_GB", 10)', "M1 M2"),
    Mutant("下限没设时按 1G 开着 R2", WATCHDOG, "return None if raw is None else knob(name, 0) * GB", "return GB if raw is None else knob(name, 0) * GB",
           "M3 M4 M5 M6 M7"),
    Mutant("下限为空时仍然执行 R2", WATCHDOG, "self.config.crit_floor_bytes is not None and ", "", "M3 M5",
           also=(("if reading.footprint >= self.config.crit_floor_bytes]", "if reading.footprint >= (self.config.crit_floor_bytes or 0)]"),)),
    Mutant("下限为空时拿它去比大小", WATCHDOG, "self.config.crit_floor_bytes is not None and ", "", "M3 M5"),
    Mutant("设了下限也不执行 R2", WATCHDOG, "self.config.crit_floor_bytes is not None and ", "self.config.crit_floor_bytes is None and ", "D1 D4 M8"),
    Mutant("下限 0 当成关", WATCHDOG, "self.config.crit_floor_bytes is not None and ", "self.config.crit_floor_bytes and ", "M11"),
    Mutant("下限空串当没设", WATCHDOG, '    if raw == "":       # knob', "    if False:       # knob", "F6.9"),
    Mutant("下限不校验写法", WATCHDOG, "else knob(name, 0) * GB", 'else float(re.sub("[^0-9.]", "", raw) or 0) * GB', "F6.10 F6.11"),
    Mutant("R2 开着也说关", WATCHDOG, 'crit_rule = "关" if self.crit_floor_bytes is None else', 'crit_rule = "关" if True else', "M9 M10"),
    Mutant("R2 关着也说开", WATCHDOG, 'crit_rule = "关" if', 'crit_rule = "开，下限 1G" if', "M6 M7"),
    Mutant("启动日志不说阈值", WATCHDOG, "config.tick_sec, config.describe_thresholds(),", 'config.tick_sec, "",', "M6 M9"),
    Mutant("status 不说阈值", WATCHDOG, '    print(f"阈值（按这个终端的环境变量）：{config.describe_thresholds()}")\n', "", "M7 M10"),
    Mutant("once 在 R2 关着时报 0", WATCHDOG, '"crit_floor_gb": None if', '"crit_floor_gb": 0 if', "M4"),
    Mutant("once 在 R2 开着时也报 null", WATCHDOG, '"crit_floor_gb": None if config.crit_floor_bytes is None else', '"crit_floor_gb": None if True else', "M8 M11"),
    Mutant("压力读不到拖垮整轮", WATCHDOG, "        except OSError:\n            if self._is_pressure", "        except ZeroDivisionError:\n            if self._is_pressure", "D9"),
    Mutant("压力日志不限流", WATCHDOG, "if self._is_pressure_readable:", "if True:", "D10"),
    # 空跑与健壮性
    Mutant("空跑照样发信号", WATCHDOG, "            if self.config.dry_run:     # 没真杀", "            if False:     # 没真杀", "E1 E2"),
    Mutant("空跑每轮重复记", WATCHDOG, "                self._struck.update(victim.identity for strike in strikes for victim in strike.victims)\n",
           "                pass\n", "E2"),
    Mutant("进程消失当错误", WATCHDOG, "            with contextlib.suppress(ProcessLookupError):\n                found.append",
           "            with contextlib.suppress(ZeroDivisionError):\n                found.append", "F1"),
    Mutant("一轮出错就退出", WATCHDOG, "except Exception as err:", "except OSError as err:", "F3"),
    Mutant("故障日志不限流", WATCHDOG, "if repr(err) != last_failure or now", "if True or now", "F4"),
    Mutant("记录写不进就不杀", WATCHDOG, "        except OSError:\n            log.exception(\"击杀", "        except ZeroDivisionError:\n            log.exception(\"击杀", "F5"),
    Mutant("上限允许为 0", WATCHDOG, '_positive_knob("MEM_WATCHDOG_CAP_GB", 8)', 'knob("MEM_WATCHDOG_CAP_GB", 8)', "F6.1"),
    Mutant("DRY_RUN=true 当成没开", WATCHDOG, 'if raw not in (None, "0", "1"):', "if False:", "F6.4 F6.5"),
    Mutant("记录带出环境变量", WATCHDOG, '.split(b"\\0")[:argc]', '.split(b"\\0")', "I1"),
    Mutant("量 RSS", WATCHDOG, "return usage.phys_footprint", "return usage.resident_size", "I1"),
    Mutant("锁被碰一下就放弃启动", WATCHDOG, "LOCK_WAIT_SEC = 3", "LOCK_WAIT_SEC = 0", "H5"),
    # 压力变化日志
    Mutant("压力每轮都记", WATCHDOG, "if pressure in (None, self._logged_pressure):", "if pressure is None:", "K1"),
    Mutant("压力读不到也当变化", WATCHDOG, "if pressure in (None, self._logged_pressure):", "if pressure == self._logged_pressure:", "K1"),
    Mutant("新旧等级写反", WATCHDOG, "{self._logged_pressure or '-'} {pressure} {free_pct}", "{pressure} {self._logged_pressure or '-'} {free_pct}", "K1"),
    Mutant("once 也写压力日志", WATCHDOG, "        pressure, free_pct = self._read_pressure()\n",
           "        pressure, free_pct = self._read_pressure()\n        self.log_pressure_change(pressure, free_pct)\n", "K3"),
    Mutant("先写压力日志再判定", WATCHDOG, "        readings = self.readings()\n        candidates",
           "        readings = self.readings()\n        self.log_pressure_change(pressure, free_pct)\n        candidates", "K4"),
    # 真发信号才验得出的
    Mutant("不订阅 fork", WATCHDOG, "                system.watch_forks(watchdog.watched_pids())\n", "", "J8", needs_e2e=True),
    Mutant("不订阅刚见到的孩子", WATCHDOG, "            self.system.watch_forks(fresh_pids)\n", "", "J8", needs_e2e=True),
    Mutant("先发信号后落记录", WATCHDOG, "        self._append_kills(kills)       # 先", "        threading.Timer(1, self._append_kills, [kills]).start()       # 先",
           "J9", needs_e2e=True),
    Mutant("宽限期里生的孩子不管", WATCHDOG, "        self.observe()      # 宽限期", "        # 宽限期", "J10", needs_e2e=True),
    Mutant("按进程组杀", WATCHDOG, "os.kill(pid, signum)", "os.killpg(os.getpgid(pid), signum)", "J4", needs_e2e=True),
    # 别的用户的进程
    Mutant("别的用户的进程不进表", WATCHDOG, "self.process(pid) or self._link(pid)", "self.process(pid)", "I1"),
    Mutant("祖先链穿不过别的用户", WATCHDOG, "while parent and parent.pid not in seen:",
           "while parent and parent.pid not in seen and not parent.link_only:", "L2.1 L2.2"),
    Mutant("击杀范围穿不过别的用户", WATCHDOG, "(child.link_only or child.started >= parent.started)", "child.started >= parent.started", "L2.3"),
    Mutant("别的用户的进程进了可杀名单", WATCHDOG, "            if process.link_only:\n                continue\n", "", "L2.5"),
    Mutant("别的用户的 claude 不护祖先", WATCHDOG, "for claude in claude_like for ancestor", "for claude in self.claudes.values() for ancestor", "L2.4"),
    Mutant("别的用户的 claude 当会话根", WATCHDOG, "for process in claude_like if not process.link_only}", "for process in claude_like}", "L2.4"),
    Mutant("launchd 进表后孤儿丢了", WATCHDOG, "if parent is None or parent.link_only or", "if parent is None or", "L2.6"),
    Mutant("记录把别的用户列成祖先", WATCHDOG, " or ancestor.link_only:", ":", "L2.6"),
    # 空的环境变量
    Mutant("DRY_RUN 空串当没设", WATCHDOG, "raw = os.environ.get(name)\n    if raw not in", "raw = os.environ.get(name) or None\n    if raw not in", "F6.5"),
    Mutant("ONLY_CLAUDE_PID 空串和 0 当没设", WATCHDOG, "    if raw is None:\n        return None\n",
           '    if raw in (None, "", "0"):\n        return None\n', "F6.6 F6.7"),
    Mutant("FAKE_FILE 空串走真机", WATCHDOG, "fake_path = _env_path(FAKE_ENV)", "fake_path = _env_path(FAKE_ENV) if os.environ.get(FAKE_ENV) else None", "F7"),
    Mutant("状态目录空串当没设", WATCHDOG, 'path = _env_path("MEM_WATCHDOG_DIR") or', 'path = Path(os.environ.get("MEM_WATCHDOG_DIR") or "/") if os.environ.get("MEM_WATCHDOG_DIR") else',
           "F8.1"),
    # 父子判定与启动时间
    Mutant("父子判定不比启动时间", WATCHDOG, " and (child.link_only or child.started >= parent.started)", "", "L4.1 L4.2 L4.3 L4.4"),
    Mutant("父子判定不比父进程", WATCHDOG, "child.ppid == parent.pid and ", "", "L4.5"),
    Mutant("整表扫描不判父子", WATCHDOG, " or not is_child(process, parent):", ":", "L4.1 L4.2"),
    Mutant("击杀范围不判父子", WATCHDOG, "if child.pid not in seen and is_child(child, member):", "if child.pid not in seen:", "L4.3"),
    Mutant("fork 时不判父子", WATCHDOG, "if is_child(child, parent) and child.identity", "if child.identity", "L4.4 L4.5"),
    Mutant("穿过别的用户时丢了时间下限", WATCHDOG, "walk.append(child._replace(started=member.started) if child.link_only else child)", "walk.append(child)", "L4.3"),
    Mutant("父 pid 换人后不按孤儿认", WATCHDOG, "owner = self._owners.get(process.identity)\n",
           "owner = None if parent and not parent.link_only else self._owners.get(process.identity)\n", "L4.6"),
    # 出错、成环、自己、开销
    Mutant("补过 SIGKILL 的还当候选", WATCHDOG, "            self._struck.add(current.identity)\n", "            pass\n", "L5.4"),
    Mutant("祖先链不防环", WATCHDOG, "while parent and parent.pid not in seen:", "while parent:", "L6.1 L6.2 L6.4 L6.5"),
    Mutant("击杀范围不防环", WATCHDOG, "if child.pid not in seen and is_child(child, member):", "if is_child(child, member):", "L6.3"),
    Mutant("应用子树不防环", WATCHDOG, "if member.pid not in shielded and not is_claude(member):", "if not is_claude(member):", "L6.5"),
    Mutant("不排除看门狗自己", WATCHDOG, "if current.pid == self.system.own_pid():", "if False:", "L7.1 L7.2"),
    Mutant("判定里直接用真实 pid", WATCHDOG, "if current.pid == self.system.own_pid():", "if current.pid == os.getpid():", "L7.1 L7.2"),
    Mutant("补刀时每个进程各走一遍子树", WATCHDOG, "for member in self._victims(victim for strike in going for victim in strike.victims):",
           "for member in {member: 1 for strike in going for victim in strike.victims for member in self._victims([victim])}:", "L11.1"),
    Mutant("每个进程各走一遍祖先链", WATCHDOG, "if current.pid in self._claude_ancestors:",
           "if current.pid in self._claude_ancestors or list(_parent_chain(self.table.get, current)) is None:", "L11.1"),
    # 受保护应用是边界
    # 也是两层：归属不经应用往下传，复查再看是否落在应用身后
    Mutant("应用只护住它自己，不护子树", WATCHDOG, "                pending += self._children[member.pid]\n", "", "S5.7 L8.6 L8.7 L8.8 L8.9 L8.10"),
    Mutant("应用里开出来的照记归属", WATCHDOG, "if pid in self.claudes or pid in self._shielded:", "if pid in self.claudes:", "L8.4"),
    Mutant("两层都拆：应用不是边界", WATCHDOG, "                pending += self._children[member.pid]\n", "", "L8.1 L8.4 S5.7 L10.2.1 L10.2.2",
           also=(("if pid in self.claudes or pid in self._shielded:", "if pid in self.claudes:"),)),
    Mutant("复查不看是否在应用身后", WATCHDOG, "if current.pid in self._shielded:", "if False:", "S5.7 L8.6 L8.7 L8.8 L8.9 L8.10"),
    Mutant("应用边界不在 claude 处停", WATCHDOG, "if member.pid not in shielded and not is_claude(member):", "if member.pid not in shielded:", "A1 L8.2 L10.8"),
    Mutant("fork 时应用身份盖过 claude", WATCHDOG, "            if is_claude(parent):\n", "            if is_claude(parent) and not self._recognize_app(parent):\n", "L10.9"),
    Mutant("fork 时经应用照记", WATCHDOG, "elif self._recognize_app(parent):", "elif False:", "L8.3"),
    # 应用包运行中被挪走
    Mutant("应用只看此刻的路径", WATCHDOG, "return process.identity in self._apps", "return is_protected_app(process)",
           "L10.1.1 L10.2.1 L10.2.2 L10.3.1 L10.3.2 L10.4 L10.6"),
    Mutant("fork 时只看此刻的路径", WATCHDOG, "elif self._recognize_app(parent):", "elif is_protected_app(parent):", "L10.3.1 L10.3.2 L10.4"),
    Mutant("应用只按 pid 记", WATCHDOG, "return process.identity in self._apps", "return process.pid in {pid for pid, _ in self._apps}", "L10.5",
           also=(("        self._apps &= identities\n", ""),)),
    Mutant("应用登记不清理", WATCHDOG, "        self._apps &= identities\n", "", "L10.7"),
    # once 默认只看
    Mutant("once 默认真杀", WATCHDOG, "args.dry_run or not args.kill", "args.dry_run", "L9.1 L9.2"),
    Mutant("--kill 盖过 --dry-run", WATCHDOG, "args.dry_run or not args.kill", "not args.kill", "L9.3"),
    Mutant("--kill 盖过环境变量", WATCHDOG, 'dry_run=_env_flag("MEM_WATCHDOG_DRY_RUN") or dry_run', "dry_run=dry_run", "L9.4"),
    # 通知 hook
    Mutant("不看归属", NOTICE_PY, '(kill["claude_pid"], kill["claude_started"]) == claude]', "claude]", "3.1"),
    Mutant("归属只比 pid", NOTICE_PY, '(kill["claude_pid"], kill["claude_started"]) == claude]', 'kill["claude_pid"] == claude[0]]', "3.2"),
    Mutant("空跑也报", NOTICE_PY, 'return not kill["dry_run"] and not', "return not", "4.1 4.3"),
    Mutant("放弃的也报", NOTICE_PY, ' and not kill["aborted"]', "", "4.4 4.5 4.6"),
    Mutant("放弃了不发更正", NOTICE_PY, "retracted_ids = reported_then_aborted(seen_raw, unseen)", "retracted_ids = set()", "4.8"),
    Mutant("没听说过的也收更正", NOTICE_PY, '"id" in kill} & reported', '"id" in kill}', "4.4 4.6 4.11 4.13"),
    Mutant("更正只按 pid 对", NOTICE_PY, """    reported = {kill.get("id") for kill in mem_watchdog.read_kills(seen_raw) if is_real(kill)}
    return {kill["id"] for kill in unseen if kill["aborted"] and "id" in kill} & reported""",
           """    reported = {kill["pid"] for kill in mem_watchdog.read_kills(seen_raw) if is_real(kill)}
    return {kill["id"] for kill in unseen if kill["aborted"] and "id" in kill and kill["pid"] in reported}""", "4.13"),
    Mutant("没有 id 的也当对上了", NOTICE_PY, """{kill["id"] for kill in unseen if kill["aborted"] and "id" in kill}""",
           """{kill.get("id") for kill in unseen if kill["aborted"]}""", "4.15"),
    Mutant("更正写成又杀了一个", NOTICE_PY, """def describe(kill):
    if kill["aborted"]:""", """def describe(kill):
    if False:""", "4.8 4.9"),
    Mutant("状态目录空串回落默认", NOTICE_SH, "${MEM_WATCHDOG_DIR-$HOME", "${MEM_WATCHDOG_DIR:-$HOME", "5.5"),
    Mutant("游标不推进", NOTICE_PY, "cursor.write(str(len(complete)))", 'cursor.write(seen_bytes or "0")', "2.1 2.2"),
    Mutant("游标不加锁", NOTICE_PY, "        fcntl.flock(cursor, fcntl.LOCK_EX)\n        cursor.seek(0)\n        seen_bytes = cursor.read()\n",
           "        cursor.seek(0)\n        seen_bytes = cursor.read()\n        time.sleep(0.2)\n", "2.6"),
    Mutant("游标不回拨", NOTICE_PY, "CURSOR_BACKDATE_SEC = 2", "CURSOR_BACKDATE_SEC = 0", "2.7"),
    Mutant("第一次调用不限时", NOTICE_PY, "    if not seen_bytes:\n", "    if False:\n", "6.1"),
    Mutant("有游标也限时", NOTICE_PY, "    if not seen_bytes:\n", "    if True:\n", "6.3"),
    Mutant("半行也读", NOTICE_PY, 'complete = raw[:raw.rfind(b"\\n") + 1]', "complete = raw", "8.2"),
    Mutant("崩溃不留底", NOTICE_PY, "    except Exception:", "    except ZeroDivisionError:", "9.3"),
    Mutant("收件人只认会话", NOTICE_SH, "field agent_id || field session_id", "field session_id", "2.3"),
    Mutant("收件人匹配转义过的引号", NOTICE_SH, r'\"$1\"[[:space:]]*:[[:space:]]*\"([A-Za-z0-9_-]+)\"', "$1[^A-Za-z0-9]+([A-Za-z0-9_-]+)", "7.2"),
    Mutant("没有快路径", NOTICE_SH, '[ -e "$cursor" ] && ! [ "$kills" -nt "$cursor" ] && exit 0\n', "", "5.3"),
    Mutant("判据写反：旧的才读", NOTICE_SH, '! [ "$kills" -nt "$cursor" ]', '[ "$kills" -nt "$cursor" ]', "2.4"),
    # 安装脚本
    Mutant("登记完就报成功", INSTALLER, 'if [ "$status_line" = "常驻：在跑" ]; then', "if true; then", "谎报"),
    Mutant("plist 仍指向开发仓", INSTALLER, "<string>$SCRIPT</string>", "<string>$DEV_REPO/scripts/mem_watchdog.py</string>", "不是开发仓或工作树"),
    Mutant("上线副本默认停在本地 main", INSTALLER, "ref=refs/remotes/origin/main ", "ref=main ", "不是本地"),
    Mutant("--ref 被忽略", INSTALLER, 'ref="$2"; shift ;;', "shift ;;", "盖过默认值"),
    Mutant("目标提交缺脚本也继续装", INSTALLER, 'cat-file -e "${target}:scripts/mem_watchdog.py"', 'cat-file -e "$target"', "没有看门狗脚本时拒绝"),
    Mutant("不校验副本的 origin", INSTALLER, '[ "$live_origin" = "$DEV_REPO" ] ||', "true ||", "不是这个开发仓时拒绝"),
    Mutant("副本有改动也照样更新", INSTALLER, '[ -z "$live_changes" ] ||', "true ||", "没提交的改动时拒绝更新 没跟踪的文件也算改动"),
    Mutant("更新副本时不取新提交", INSTALLER, 'git -C "$LIVE_DIR" fetch --quiet origin "$target"', "true", "重装就更新副本"),
    Mutant("卸载时删上线副本", INSTALLER, 'rm -f "$PLIST"', 'rm -rf "$PLIST" "$LIVE_DIR"', "卸载不删上线副本"),
    Mutant("空跑没写进 plist", INSTALLER, "--dry-run) dry_run=1 ;;", "--dry-run) ;;", "空跑写进"),
    Mutant("写错参数按真杀装", INSTALLER, '>&2; exit 2 ;;', '>&2 ;;', "参数写错"),
    Mutant("登记失败不重试", INSTALLER, '[ "$attempt" = 5 ] && exit 1', "exit 1", "重试"),
]


def run_suite(root: Path, target: str, needs_e2e: bool):
    suite, variable, entry = SUITES[target]
    env = dict(os.environ, **{variable: str(root / entry)}, MEM_WATCHDOG_TEST_E2E="1" if needs_e2e else "0")
    done = subprocess.run(["bash", str(TESTS / suite)], env=env, capture_output=True, text=True, check=False)
    return done.returncode, re.findall(r"^FAIL: (.*)$", done.stdout, flags=re.M), done.stdout.strip().splitlines()[-1:]


def copy_scripts(root: Path) -> None:
    (root / "hooks").mkdir()
    for relative in [*SUITES, "heavy_slot.py", "worker_bid.py", "worker_route.py", "hooks/heavy_task_check.py", "hooks/shell_segments.py"]:
        shutil.copy(SCRIPTS / relative, root / relative)


def try_mutant(mutant: Mutant) -> Tuple[bool, str]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        copy_scripts(root)
        source = (root / mutant.target).read_text(encoding="utf-8")
        for old, new in ((mutant.old, mutant.new), *mutant.also):
            assert source.count(old) == 1, f"{mutant.name}：要改的那段代码该恰好有一处，实有 {source.count(old)} 处，变异清单没跟上：{old}"
            source = source.replace(old, new)
        (root / mutant.target).write_text(source, encoding="utf-8")
        _, red, _ = run_suite(root, mutant.target, mutant.needs_e2e)
    if mutant.target == INSTALLER:
        is_killed = all(any(wanted in label for label in red) for wanted in mutant.expected_red.split())
    else:       # 整个编号相等才算：按子串比的话，预期 A1 会被 A10 满足
        is_killed = set(mutant.expected_red.split()) <= {label.split()[0] for label in red}
    numbers = " ".join(dict.fromkeys(label.split()[0] for label in red)) if mutant.target != INSTALLER else "；".join(red)
    return is_killed, f"{'红' if is_killed else '没按预期转红!'}  {mutant.name}（预期 {mutant.expected_red}）→ {numbers or '全绿'}"


def main() -> int:
    keyword = sys.argv[1] if len(sys.argv) > 1 else ""
    problems = 0
    for target in () if keyword else (WATCHDOG, NOTICE_SH, INSTALLER):
        with tempfile.TemporaryDirectory() as directory:
            copy_scripts(Path(directory))
            code, _, summary = run_suite(Path(directory), target, needs_e2e=True)
        problems += code != 0
        print(f"{'绿' if code == 0 else '不绿!'}  原样副本 {target}：{summary}", flush=True)
    selected = [mutant for mutant in MUTANTS if keyword in mutant.name]
    with ThreadPoolExecutor(WORKERS) as pool:
        outcomes = pool.map(try_mutant, [mutant for mutant in selected if not mutant.needs_e2e])
        for is_killed, line in itertools.chain(outcomes, map(try_mutant, [mutant for mutant in selected if mutant.needs_e2e])):
            problems += not is_killed
            print(line, flush=True)
    print(f"{len(selected)} 条变异，{problems} 处不符合预期")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
