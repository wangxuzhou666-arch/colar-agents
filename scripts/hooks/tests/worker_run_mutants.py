#!/usr/bin/env python3
"""worker_run 的变异自证：逐条改坏四个源文件里的一处判据，确认测试里对应的用例真的转红。改了判据或者测试以后跑。

跑法：python3 scripts/hooks/tests/worker_run_mutants.py [-j 几条并行] [关键字]
        离线那批，Mac 和 Linux 都能跑。端到端的每条一两分钟，所以全量派到工作机上，约二十分钟（在仓目录里）：
        python3 scripts/worker_run.py run --mem 8G -- python3 scripts/hooks/tests/worker_run_mutants.py -j 14
      WORKER_RUN_LIVE=1 python3 scripts/hooks/tests/worker_run_mutants.py [关键字]
        真机那批（名字以「沙箱」开头），只能在 Mac 上跑，要求和 test_worker_run_live.sh 一样：工作机空着，中途会上锁几次。一条接一条
关键字在名字和源文件名里找。改坏的是临时目录里的副本，源文件不动。
退出码：有变异没按预期转红、要改的代码在源文件里找不到、或者原样副本就不绿 → 1。
"""
from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import NamedTuple

TESTS = Path(__file__).resolve().parent
MAC, PLAN, REMOTE, INSIDE = "worker_run.py", "worker_run_plan.py", "worker_run_remote.py", "worker_run_inside.py"
END_TO_END, PARTS, LIVE = "test_worker_run.sh", "test_worker_run_parts.py", "test_worker_run_live.sh"
IS_LIVE = os.environ.get("WORKER_RUN_LIVE") == "1"
HANG_SEC = 900                     # 改坏的程序可能再也不退
SOURCES = {name: (TESTS.parents[1] / name).read_text(encoding="utf-8") for name in (MAC, PLAN, REMOTE, INSIDE)}


class Mutant(NamedTuple):
    name: str
    target: str                    # 改哪个源文件
    old: str                       # 出现几处就改几处
    new: str
    suite: str                     # 用哪份测试抓
    only: str                      # 只跑其中哪一组：parts 是类名或方法名，真机是节名；空 = 整份
    expected_red: tuple[str, ...]  # 用例标签里的片段，每个都要有对应的红


def command(name: str, old: str, new: str, *expected_red: str, target: str = MAC) -> Mutant:
    """敲命令行才看得出来的。"""
    return Mutant(name, target, old, new, END_TO_END, "", expected_red)


def plan(only: str, name: str, old: str, new: str, *expected_red: str) -> Mutant:
    return Mutant(name, PLAN, old, new, PARTS, only, expected_red)


def inside(only: str, name: str, old: str, new: str, *expected_red: str) -> Mutant:
    return Mutant(name, INSIDE, old, new, PARTS, only, expected_red)


def remote(only: str, name: str, old: str, new: str, *expected_red: str) -> Mutant:
    return Mutant(name, REMOTE, old, new, PARTS, only, expected_red)


def sandbox(only: str, name: str, old: str, new: str, *expected_red: str, target: str = REMOTE) -> Mutant:
    """只有真机上才看得出有没有用的。"""
    return Mutant(f"沙箱：{name}", target, old, new, LIVE, only, expected_red)


MUTANTS = [
    # ── 送什么：真实的仓不动，密钥和数据不送 ──
    command("用真实的索引", '"GIT_INDEX_FILE": str(scratch / "index"), ', "", "都没变"),
    command("新对象写进真实的对象库", ' "GIT_OBJECT_DIRECTORY": str(scratch / "objects"),', "", "都没变"),
    command("主干不推过去", '    named.update({f"trunk{index}": sha for index, sha in enumerate(dict.fromkeys(code.refs.values())) if sha != code.sha})\n', "", "这几个提交都推过去了"),
    command("推送触发仓里的 hook", '"-c", "core.hooksPath=/dev/null", ', "", "仓里的 hook 没被触发"),
    command("带着 git hook 设的变量", ' if not name.startswith("GIT_")}', "}", "从 git hook 里调用也认对仓"),
    command("旧历史照样送", '    refuse_old_history(top, base_sha, head["refs"])\n', "", "就在旧分支上", "合并进来的也算", "本地主干还是旧的"),
    command("只看 HEAD 的历史", '{"要送的提交": base_sha, **refs}.items()', '{"要送的提交": base_sha}.items()', "本地主干还是旧的"),
    command("浅克隆的断点当成旧历史", ' or git(top, "rev-parse", "--is-shallow-repository").strip() == "true"', "", "浅克隆的断点"),
    command("不看 .gitignore", '"--exclude-standard", ', "", "说明哪些像密钥没送"),
    command("名字像密钥的也送", "return bool(SECRET_NAME.fullmatch(path.name)) or any(SECRET_FOLDER.fullmatch(part) for part in path.parts)", "return False",
            "文件清单正好", "内容不在推上去的任何对象里", target=PLAN),
    command("数据也送", "return is_known and path.lstat()", "return path.lstat()", "文件清单正好", "内容不在推上去的任何对象里", target=PLAN),
    command("索引的副本不带修改时间", "shutil.copy2(real_index", "shutil.copyfile(real_index", "同一时刻改的"),
    command("不认稀疏检出", '"--sparse", ', "", "稀疏检出"),
    command("文件名里的回车变成换行", "return os.fsdecode(done.stdout)", 'return os.fsdecode(done.stdout).replace("\\r", "\\n")', "文件清单正好"),
    command("仓外脚本不送", "[*sent, *survey.scripts]", "[*sent]", "仓外脚本送到同一个绝对路径"),
    command("仓外文件丢了可执行位", "'755' if os.access(path, os.X_OK) else '644'", "'644'", "可执行位保留，数据不送"),
    command("点名密钥也送", "if planning.looks_secret(places.below_root(path)) or", "if", "哪怕是指向普通文件的链接"),
    command("--send 不看链接指向谁", ' or planning.looks_secret(places.below_root(path.resolve())):\n            raise ToolError(f"--send',
            ':\n            raise ToolError(f"--send', "点名一个指向密钥的链接"),
    command("--send 目录里的密钥也送", "for member in members if not planning.looks_secret(places.below_root(member))]", "for member in members]", "展开成里面的文件"),
    command("--send 目录里的链接也送", " and not member.is_symlink()", "", "展开成里面的文件"),
    command("--send 不限大小", "if total > SEND_MAX_BYTES:", "if False:", "超过 50M"),
    command("名字带换行的照送", 'if any("\\n" in str(path) for path in files):', "if False:", "名字带换行"),
    # ── 提交、分支、从哪个目录起 ──
    command("--ref 不管用", "{args.ref or 'HEAD'}", "HEAD", "--ref：送的"),
    command("--ref 的值当成 git 的选项", '"--end-of-options", ', "", "以横线开头"),
    command("--ref 还带着分支", '        head["branch"] = ""\n', "        pass\n", "--ref：送的"),
    command("--ref 仍带未提交的改动", "is_clean = args.ref or args.no_dirty", "is_clean = args.no_dirty", "--ref：送的"),
    command("--no-dirty 不管用", "is_clean = args.ref or args.no_dirty", "is_clean = args.ref", "--no-dirty 送的就是 HEAD"),
    command("worktree 用自己的目录名", 'common = git_path(top, "--git-common-dir")', 'common = top / ".git"', "worktree 里取主仓的名字"),
    command("分支当成游离", 'branch if branch != "HEAD" else ""', '""', "都是 Mac 上的"),
    command("游离当成分支", 'branch if branch != "HEAD" else ""', "branch", "游离就是游离"),
    command("本地的主干不送", 'for ref in (origin + trunk, f"refs/heads/{trunk}")', "for ref in (origin + trunk,)", "都是 Mac 上的"),
    command("不带 origin/HEAD", '"origin_head": code.origin_head,', '"origin_head": "",', "都是 Mac 上的"),
    command("估算的基准不含主干", '"known": {"base": code.base_sha, **trunks}', '"known": {"base": code.base_sha}', "估算增量的基准"),
    command("工作机上已有的也算要传", '*(["--not", *exclude] if exclude else [])', "*()", "已有的不算要传的"),
    command("本机没有的提交也拿来估算", ' if kind == "commit"]', "]", "夹着一个本机没有的"),
    command("不说要传多少", "if size > ANNOUNCE_UPLOAD_BYTES:", "if False:", "说一声大约多少"),
    command("仓在别处也原地检出", "else home / repo", "else top", "检出放在家目录里"),
    command("总从仓根起", '"cwd": places.cwd_on_worker() or str(places.home)', '"cwd": str(places.checkout)', "从仓的子目录发起"),
    command("家目录什么样都行", "if not re.fullmatch(HOME_PATH, str(home)):", "if False:", "家目录不是 /Users/"),
    command("输出要用的目录不说", '"folders": survey.folders()', '"folders": []', "那边先建好"),
    # ── 标准输入有内容就报错 ──
    command("不看标准输入", "if stdin_has_content():", "if False:", "标准输入是有内容的管道", "标准输入是heredoc", "标准输入是有内容的文件"),
    command("文件不算有内容", "return facts.st_size > os.lseek(0, 0, os.SEEK_CUR)", "return False", "标准输入是有内容的文件"),
    command("没写完的管道不算有内容", " or (stat.S_ISFIFO(facts.st_mode) and not is_at_end)", "", "还没写完的管道"),
    command("空的管道也算有内容", "is_at_end = waiting[0] == 0 and bool(select.select([0], [], [], 0)[0])", "is_at_end = False", "已经关掉的管道"),
    command("套接字一律算有内容", "return waiting[0] > 0 or (stat", "return True or (stat", "套接字里没有数据"),
    # ── 白名单：不合法的不碰 ssh ──
    command("白名单只看开头", "if not re.fullmatch(pattern, text):", "if not re.match(pattern, text):", "拒绝任务号 20261223-120000-ab12;id", "拒绝标签 a;b"),
    command("任务号不查", 'add_argument("job", type=matching(JOB_ID, "任务号")', 'add_argument("job", type=str', "拒绝任务号"),
    command("仓名不查", 'type=matching(REPO_NAME, "仓名")', "type=str", "拒绝仓名"),
    command("标签不查", 'type=matching(LABEL, "标签")', "type=str", "拒绝标签"),
    command("主机名不查", 'matching(HOST_NAME, "主机名")', "str", "拒绝主机名里塞 ssh 选项"),
    command("内存写法不查", 'type=memory_size, default="8G"', 'type=lambda text: 1024 ** 3, default="8G"', "拒绝内存"),
    command("失败退出码不查范围", " or not 1 <= int(text) <= 255:", ":", "拒绝失败退出码 0", "拒绝失败退出码 256"),
    command("取回路径允许 ..", '".." in path.parts or not text.isprintable()', "not text.isprintable()", "拒绝取回路径 ../x"),
    command("变量写错时回显", 'raise argparse.ArgumentTypeError("--env 要写成', 'raise argparse.ArgumentTypeError(text + "--env 要写成', "不回显值"),
    command("参数写错退 2", "self.exit(EXIT_TOOL, f", "self.exit(2, f", "没见过的参数"),
    # ── 用户的值只在标准输入里，Mac 的环境变量不带 ──
    command("请求放进远端的命令行", "subprocess.run(ssh_argv(REMOTE_COMMAND, lane), input=",
            "subprocess.run(ssh_argv(REMOTE_COMMAND + ' ' + json.dumps(fields), lane), input=", "不出现在 ssh 命令行里"),
    command("转发 SSH agent", '"ForwardAgent": "no"', '"ForwardAgent": "yes"', "不转发 SSH agent"),
    command("Mac 的环境变量都带上", '"env": dict(args.env)', '"env": {**os.environ, **dict(args.env)}', "别的变量一个不带", "Mac 的环境变量不在任何请求里"),
    command("会话号的格式不查", "if not re.fullmatch(SESSION_ID, raw):", "if False:", "会话号格式不对"),
    command("本机记录里存了命令", 'record = {"id": job_id,', 'record = {"command": command, "id": job_id,', "本机记录里不存"),
    command("任务号跟着调用方的时区", "datetime.datetime.now(datetime.timezone.utc)", "datetime.datetime.now()", "任务号按 UTC 编"),
    command("时区不跟 Mac", 'return os.environ.get("TZ") or os.readlink', "return os.readlink", "时区和语言跟 Mac 一样"),
    command("源码每次现读", 'return b"%d\\n%s%s\\n" % (len(REMOTE_SOURCE), REMOTE_SOURCE, request)',
            'source = Path(remote_side.__file__).read_bytes()\n    return b"%d\\n%s%s\\n" % (len(source), source, request)', "排队途中脚本被更新"),
    # ── 退出码：没开始才报 75，开始过就绝不能报 ──
    command("任务自己的 75 原样返回", "if exit_code in (DEFAULT_FAIL_EXIT, fail_exit):", "if exit_code in (fail_exit,):", "任务自己退 75（--fail-exit 9）"),
    command("任务撞上 --fail-exit 的数字原样返回", "if exit_code in (DEFAULT_FAIL_EXIT, fail_exit):", "if exit_code in (DEFAULT_FAIL_EXIT,):", "任务自己退 9（--fail-exit 9）"),
    command("起来之后失联当成没开始", 'raise ToolError(f"{err}。任务可能还在跑', 'raise Unavailable(f"{err}。任务可能还在跑', "绝不能是 75"),
    command("任务不见了当成没开始", 'raise JobMissing(f"工作机上没有任务 {job_id}（', 'raise NotStarted(f"工作机上没有任务 {job_id}（', "起来之后任务不见了"),
    command("任务中断当成没开始", 'raise ToolError(f"任务 {job_id} 中断了', 'raise NotStarted(f"任务 {job_id} 中断了', "任务中断、没有退出码"),
    command("没开始当成出错", "        raise NotStarted(summary)", "        raise ToolError(summary)", "主命令没开始（memory）", "主命令没开始（exited）"),
    command("没开始的不记结论", 'write_local(job_id, "exit.json", {"exit_code": DEFAULT_FAIL_EXIT, "summary": summary})', "pass", "attach 没开始的任务固定退 75"),
    command("没开始的不清现场", "        discard_remote(job_id)\n        raise NotStarted(summary)", "        raise NotStarted(summary)", "没开始的任务，工作机上的现场也清掉"),
    command("不可达当成出错", "if exit_code == 255:", "if False:", "不可达退 75"),
    command("那边崩溃当成没开始", 'raise ToolError(f"工作机那边出错', 'raise Unavailable(f"工作机那边出错', "没料到的异常是 125"),
    command("那边说出错当成没开始", '"failed": ToolError', '"failed": Unavailable', "没 bootstrap 是 125"),
    command("超预算也去排队", "if args.mem > budget:", "if False:", "超过预算的任务直接 75"),
    command("--strict 时超预算报 75", "(ToolError if args.strict else Unavailable)", "(Unavailable)", "--strict 时超过预算是 125"),
    command("没料到的异常退 1", "        traceback.print_exc()\n        return EXIT_TOOL", "        traceback.print_exc()\n        return 1", "没料到的异常（取回目录是个文件）"),
    command("缺了结果不报", 'if reply["missing"]:', "if False:", "有一样没取到"),
    command("没取到结果盖掉任务的退出码", "return exit_code or EXIT_TOOL", "return EXIT_TOOL", "还是任务的退出码"),
    command("超内存不说上限", "被内存上限杀掉（上限", "被杀掉（", "超内存：退 137"),
    command("读输出的一方走了当成出错", "    except BrokenPipeError:  ", "    except ZeroDivisionError:  ", "读输出的一方先走了"),
    # ── 现场什么时候留着 ──
    command("失败的也清现场", "if exit_code == 0 and not (", "if not (", "失败的任务不清现场"),
    command("--keep 也清现场", 'record["keep"] or ', "", "--keep 不清现场"),
    command("有没取回的也清现场", "or has_leftovers or skipped", "or skipped", "现场不清"),
    command("跳过了几个也清现场", "or has_leftovers or skipped", "or has_leftovers", "跳过了几个说清楚"),
    command("没算出来当成没改过", '现场先留着")\n        return True', '现场先留着")\n        return False', "没算出来改过什么"),
    command("没记全当成都取回了", 'is_partial = changes["count"] > len(changes["names"])', "is_partial = False", "没记全"),
    command("取过的还列出来", " if not any(planning.is_within(checkout / name, path) for path in fetched)]", "]", "取过的不再列"),
    command("文件名里的控制字符照打", 'return "".join(char if char.isprintable() else "?" for char in name)', "return name", "控制字符换掉"),
    # ── 加密盘 ──
    command("上着锁不自动解锁", "        unlock()\n    return ask()", "        raise\n    return ask()", "自动解锁"),
    command("解不开当成出错", 'raise Unavailable(f"加密盘解锁失败', 'raise ToolError(f"加密盘解锁失败', "解不开：任务没开始"),
    command("取不到钥匙当成出错", 'raise Unavailable(f"Mac 钥匙串里取不到', 'raise ToolError(f"Mac 钥匙串里取不到', "钥匙取不到"),
    command("钥匙串弹窗一直等", 'cwd="/", timeout=UNLOCK_TIMEOUT_SEC,', 'cwd="/", timeout=None,', "钥匙串弹窗没人点"),
    command("盘本身不对也去取钥匙", 'if state != "locked":', "if False:", "加密盘本身不对"),
    # ── 推送、提交时断线：撤得干净才能说没开始 ──
    command("推送断线当成出错", '        call("mount")  ', "        dict()  ", "推代码时断线"),
    command("推送断了不再试", "        problem = next(filter(None, (run_push([*push, refspec], env, scratch, may_outlive) for refspec in refspecs)), \"\")\n", "",
            "再推一次就成", "两个断点也推得过去"),
    command("再推时还是一次推几个引用", "(run_push([*push, refspec], env, scratch, may_outlive) for refspec in refspecs)", "[run_push([*push, *refspecs], env, scratch, may_outlive)]",
            "两个断点也推得过去"),
    command("推送没成照提交", "    if problem:\n        raise ToolError(f\"git push 失败", "    if False:\n        raise ToolError(f\"git push 失败", "连得上但就是推不过去"),
    command("撤不成也说没开始", "if is_started is None:", "if False:", "撤回也没成"),
    command("提交断线就把起来的杀掉", "WITHDRAW_SEC, keep_started=True)", "WITHDRAW_SEC, keep_started=False)", "说了起来了就别杀"),
    command("起来了也说没有", "if not is_started:", "if True:", "其实起来了"),
    command("撤回时断线不再试", "if time.monotonic() + POLL_SEC > deadline:", "if True:", "撤回第一次也断线"),
    command("没人知道任务号也留着", "    with withdrawn_on_failure(job_id, repo):        # 说出任务号", "    if True:        # 说出任务号", "没人读标准输出"),
    # ── 打断，调用者死了 ──
    command("打断时不撤回", "        withdraw(job_id, repo, WITHDRAW_INTERRUPTED_SEC, keep_started=False)\n", "", "撤回的就是这个任务，刚好起来了也要停掉"),
    command("打断时留着刚起来的任务", "WITHDRAW_INTERRUPTED_SEC, keep_started=False)", "WITHDRAW_INTERRUPTED_SEC, keep_started=True)", "刚好起来了也要停掉"),
    command("打断后留着本机的任务目录", "        shutil.rmtree(cache_dir() / job_id)\n        raise\n    except (Unavailable", "        raise\n    except (Unavailable", "本机不留它的目录"),
    command("调用者死了不知道", 'if getattr(args, "strict", False) or getattr(args, "cancel_on_interrupt", False):', "if False:",
            "被 kill -9：自己撤回并退出", "调用者被 kill -9 时顺手取消"),
    command("SIGTERM 不接", "(signal.SIGINT, signal.SIGTERM, signal.SIGHUP)", "(signal.SIGINT, signal.SIGHUP)", "说清任务不受影响", "撤回的就是这个任务，刚好起来了也要停掉"),
    command("--cancel-on-interrupt 不取消", "if cancel_on_interrupt:", "if False:", "SIGTERM 时顺手取消"),
    command("--strict 被打断时停掉推送", "if may_outlive:", "if False:", "后台传完了"),
    command("平时被打断也留着推送", "if may_outlive:", "if True:", "推送也停掉"),
    command("脱手的推送不删临时目录", '[ ! -e "$0/{ABANDONED}" ] || rm -rf "$0"; ', "", "由它自己删掉"),
    # ── 跟随：断线续上，几个进程只收一次尾 ──
    command("重连从头再收一遍", "offsets=had, once=False", "offsets=[0, 0], once=False", "不重不漏"),
    command("重连不认分隔符", "        receiver.restart()\n", "", "没有混进分隔符"),
    command("准备日志进标准输出", "sys.stderr.buffer.write(head)", "sys.stdout.buffer.write(head)", "标准输出是空的"),
    command("断线的时间一直累加", "if down_since is None or has_been_through:", "if down_since is None:", "网络时好时坏"),
    command("断线多久都不放弃", "if now - down_since >= RECONNECT_MAX_SEC:", "if False:", "起来之后一直连不上：125"),
    command("logs 一直跟着", "offsets=[0, 0], once=True", "offsets=[0, 0], once=False", "logs 打印到此刻为止"),
    command("收尾不排队", "            fcntl.flock(lock, fcntl.LOCK_EX)\n", "", "结果只取一遍"),
    command("收过尾还再收", "if ended is None or extra_items:", "if True:", "照它的结论返回"),
    command("后到的从头打日志", "sys.stdout.buffer, shown_bytes)", "sys.stdout.buffer, 0)", "后到的把没看到的日志也打全"),
    command("那边没了还换掉本机的日志", 'if outcome["state"] != "missing":', "if True:", "本机日志还在"),
    command("不登记跟随者", "with follower_mark(job_id):", "if True:", "正在跟随的进程"),
    command("死了的跟随者也算", " for path in marks if is_locked(path))", " for path in marks)", "也不会留下旧 pid"),
    command("收过尾还要连工作机", "ended = None if args.pull or args.pull_max_mb else replay_ended(args.job)", "ended = None", "离线也能拿到"),
    # ── 取回 ──
    command("没写过的也取", '0 if item["is_required"] else began_ns', "0", "任务没写过的不取"),
    command("点名的只取新写的", '0 if item["is_required"] else began_ns', "began_ns", "早就有的也取"),
    command("用登录的用户取", "command=REMOTE_COMMAND_AS_JOB, ", "", "取回以 job 身份读"),
    command("总是盖掉", 'path.open("ab" if is_append else "wb")', 'path.open("wb")', "tee -a 接在"),
    command("总是接在后面", 'path.open("ab" if is_append else "wb")', 'path.open("ab")', "已经是接好的整份"),
    command("取过的不划掉", '[item for item in record["items"] if item["path"] not in record["fetched"]]', 'record["items"]', "落了地的不再取"),
    command("点名盖住的再取一遍", 'if not any(planning.is_within(Path(item["to"]), Path(other["to"])) for other in named):', "if True:", "只取一遍（rc"),
    command("接着写的又被点名也派", 'elif item["is_append"]:', "elif False:", "接着写的文件又被 --pull 盖住"),
    command("两样落到同一处也派", 'if any(item["to"] == str(target) and item["path"] != worker_path for item in items):', "if False:", "两样结果会落到同一个文件"),
    command("绝对路径也放进任务目录", 'path if is_absolute else cache_dir() / job_id / "pull" / text', 'cache_dir() / job_id / "pull" / text.lstrip("/")', "--pull 绝对路径放回原处"),
    command("可执行位丢掉", "0o755 if mode & 0o100 else 0o644", "0o644", "可执行位跟着回来"),
    command("归档里的 .. 照收", ' or ".." in parts:', ":", "越界（0/../../escaped"),
    command("归档里的第几项不查范围", "or int(index) >= len(items) ", "", "越界（1/escaped"),
    command("归档里的链接照写", "if not (member.isdir() or member.isreg()) or", "if", "符号链接、硬链接、管道不落地"),
    command("归档解开多大都行", "if total_bytes > max_bytes:", "if False:", "解开后超过上限"),
    command("取回时 .git 分大小写", '".git" not in map(str.lower, real.parts)', '".git" not in real.parts', ".git 里的不落地"),
    command("取回时不看链接通到哪", "real = path.resolve()", "real = path", ".git 里的不落地"),
    command("本机的任务记录当场改写", '    draft = path.with_name(f"{name}.{os.getpid()}.partial")\n', "    draft = path\n", "写好再换上去"),
    # ── --strict ──
    command("看不准也派", "if survey.problems and is_strict:", "if False:", "--strict 拒绝「Mac 的环境变量", "--strict 拒绝「参数里有单独的 -"),
    command("当前目录那边没有也不说", "if places.cwd_on_worker() is None:", "if False:", "--strict 拒绝「当前目录 /usr"),
    command("单独的 - 不说", 'if "-" in command:', "if False:", "--strict 拒绝「参数里有单独的 -"),
    command("LFS 和子模块不说", "if lfs_files or submodules:", "if False:", "--strict 拒绝「1 个 LFS 文件"),
    # ── 别的子命令，连接 ──
    command("不可达时 status 也算好", 'return 0 if status["reachable"] else DEFAULT_FAIL_EXIT', "return 0", "给人看的 status 不可达"),
    command("status 和上传挤一条连接", 'lane="st"', 'lane="cm"', "status 走自己的连接"),
    command("超时掐断共用的连接", '"-O", "stop"', '"-O", "exit"', "超时只让旧连接退役"),
    command("bootstrap 不送源码", "source=REMOTE_SOURCE.decode()", 'source=""', "bootstrap 把源码送过去"),
    command("gc 不按给的天数", "days=args.days", "days=KEEP_DAYS", "gc 按给的天数清"),
    command("ssh 和本进程一个会话", "start_new_session=True, ", "", "ssh 都在自己的会话里"),
    command("在仓里起连接", ', cwd="/"', "", "连接都不在仓里起"),

    # ── 看懂命令：送什么、取什么 ──
    plan("FilesToSend", "tokenizer 也算密钥", "(?!i[sz])", "", "tokenizer.py"),
    plan("FilesToSend", "密钥目录不算", "or any(SECRET_FOLDER.fullmatch(part) for part in path.parts)", "", "secrets/db.py"),
    plan("FilesToSend", "正好 1M 不送", "<= SOURCE_MAX_BYTES", "< SOURCE_MAX_BYTES", "exactly-1M"),
    plan("FilesToSend", "多大都送", "return is_known and path.lstat().st_size <= SOURCE_MAX_BYTES", "return is_known", "over-1M"),
    plan("FilesToSend", "指向仓外的链接也送", " or (path.is_symlink() and not is_within(path.resolve(), top.resolve()))", "", "outer.py"),
    plan("FilesToSend", "指向仓里的链接不送", "path.is_symlink() and not is_within(path.resolve(), top.resolve())", "path.is_symlink()", "inner.py"),
    plan("Locations", "/tmp 不当成 /private/tmp", 'return Path(f"/private{path}") if is_within(path, Path("/tmp")) else path', "return path", "/tmp 就是"),
    plan("Locations", "套在主仓里的工作树对应错", "key=lambda tree: len(tree.parts), reverse=True", "key=lambda tree: len(tree.parts)", "套在主仓里面"),
    plan("SurveyCommand", ">> 当成覆盖", 'role = "append" if ">>" in token else', 'role = "output" if ">>" in token else', ">> 接在"),
    plan("SurveyCommand", "> 当成接着写", '"append" if ">>" in token', '"append" if ">" in token', "> 是整个换掉"),
    plan("SurveyCommand", "< 当成输出", '"output" if ">" in token else "arg"', '"output"', "< 是输入"),
    plan("SurveyCommand", "引号跨行就崩", "    except ValueError:             # 引号跨行", "    except ZeroDivisionError:             # 引号跨行", "引号跨行"),
    plan("SurveyCommand", "送过去的文件也接在后面", 'word.role == "append" and path.exists() and not is_there', 'word.role == "append" and path.exists()', "检出里就有的文件"),
    plan("SurveyCommand", "tee 的文件不取", '("append" if is_appending else "output") if program == "tee" else "arg"', '"arg"', "tee"),
    plan("SurveyCommand", "改配置的 -o 当成输出", 'elif next_role == "output" and ASSIGNMENT.fullmatch(text):', "elif False:", "改配置"),
    plan("SurveyCommand", "缓存目录也取", 'else "cache" if CACHE_OPTION.fullmatch(option) else "arg"', 'else "arg"', "--cache-dir"),
    plan("SurveyCommand", "不跟着 cd 走", 'if program == "cd":', "if False:", "cd 之后", "光一个 cd"),
    plan("SurveyCommand", "光一个 cd 不当成回家目录", 'word)), "~")', 'word)), ".")', "光一个 cd"),
    plan("SurveyCommand", "cd 的选项当成目录", '(word for word in words if not re.fullmatch(r"-[-\\w]+", word))', "iter(words)", "cd 带选项"),
    plan("SurveyCommand", "重定向的文件当成 cd 的目录", "in rest if not redirected]", "in reversed(rest)]", "cd 带选项、带重定向"),
    plan("SurveyCommand", "cd 去了哪看不出来就当没 cd", 'None if "$" in target or target == "-" else absolute(target, self.folder)', "absolute(target, self.folder)",
         "cd 去的地方展不开", "cd -"),
    plan("SurveyCommand", "$PWD 一直是开头的目录", 'self.variables["PWD"] = ', "_ = ", "$PWD 跟着"),
    plan("SurveyCommand", "括号里的 cd 带到外面", "self.folder, self.variables = self.outside.pop()", "_, self.variables = self.outside.pop()", "括号里的 cd", "括号跨行"),
    plan("SurveyCommand", "括号里的赋值带到外面", "self.folder, self.variables = self.outside.pop()", "self.folder, _ = self.outside.pop()", "括号里的赋值"),
    plan("SurveyCommand", "写到看不出来的地方也不说", 'if may_open and word.folder is None and word.role != "arg":', "if False:", "cd 去的地方展不开"),
    plan("SurveyCommand", "脚本里的相对路径也说取不回来", "if may_open and word.folder is None", "if word.folder is None", "shell 脚本按 shell 看"),
    plan("SurveyCommand", "只是读的也说取不回来", 'word.folder is None and word.role != "arg":', "word.folder is None:", "不影响绝对路径"),
    plan("SurveyCommand", "then 当成命令", '"if then elif', '"if elif', "then、{"),
    plan("Environments", "循环里的程序认不出来", 'until do {', "until {", "循环里面"),
    plan("SurveyCommand", "2>&1 里的 1 当成文件", 'FD_COPY.sub(" ", ', "(", "2>&1"),
    plan("SurveyCommand", "词中间的 # 当成注释", 're.sub(r"(?<=[^\\s;|&()<>])#", "\\0", line)', "line", "词中间的 #"),
    plan("SurveyCommand", "脚本翻开看到底", "                if may_open:\n                    self.open_script(path)", "                self.open_script(path)", "再往下不看"),
    plan("SurveyCommand", "空的输出目录不取", "is_empty_folder or not path.exists()", "not path.exists()", "空目录"),
    # 看不准的每一类：漏说一类，--strict 就会把它放过去
    plan("SurveyCommand", "用到 Mac 的环境变量不说", 'self.note(f"命令用到 Mac 的环境变量', 'str(f"命令用到 Mac 的环境变量', "用到 Mac 的环境变量"),
    plan("SurveyCommand", "仓里没送过去的不说", 'self.note(f"命令点名的', 'str(f"命令点名的', "仓里没送过去的文件", "仓里没送过去的目录"),
    plan("SurveyCommand", "展不开的变量不说", 'self.note(f"路径 {word.text} 里有', 'str(f"路径 {word.text} 里有', "仓外的输出位置里有", "仓里的输出位置里有"),
    plan("SurveyCommand", "只在 Mac 上有的不说", 'self.note(f"{path} 只在 Mac 上有")', "pass", "只在 Mac 上有的路径"),
    plan("SurveyCommand", "仓外像密钥的不说", 'self.note(f"{path} 名字像密钥，不送")', "pass", "名字像密钥的脚本"),
    plan("SurveyCommand", "不看链接指向密钥", " or looks_secret(self.places.below_root(path.resolve()))", "", "指向密钥的链接"),
    plan("SurveyCommand", "仓外没送的不说", "self.note(f\"仓外的{", "str(f\"仓外的{", "仓外的数据文件", "仓外的目录"),
    plan("SurveyCommand", "两边都有的变量也提醒", "- SET_ON_WORKER)", ")", "两边都有的变量"),
    plan("SurveyCommand", "系统自带的路径也提醒", " and not ON_BOTH_SIDES.fullmatch(str(path))", "", "系统自带"),
    plan("SurveyCommand", "npm run 后面的任务名当成文件", "is_task_name = word.program in TASK_RUNNERS", "is_task_name = False", "任务名"),
    plan("Environments", "建不了的环境不说", 'self.note(f"虚拟环境 {real} 不在', 'str(f"虚拟环境 {real} 不在', "建不了要说明"),
    plan("PythonPackages", "跑不起来的环境不说", 'self.note(f"虚拟环境 {real} 自己的', 'str(f"虚拟环境 {real} 自己的', "说明"),
    # ── 看懂命令：要装什么 ──
    plan("Environments", "环境的链接不记", "if prefix != real:", "if False:", "真实位置"),
    plan("Environments", "激活过的不进 PATH", "self.bin_dirs.append", "list().append", "激活过的"),
    plan("Environments", "套一层 timeout 就认不出程序", "or (program in WRAPPERS and", "or (False and", "套在 timeout 里面"),
    plan("Environments", "没有 Python 清单的目录也算", "if PYTHON_MANIFEST.fullmatch(path.name)}", "}", "Python 清单"),
    plan("PythonPackages", "跳过的包还会去公网找", "override.append(f\"{name} ; sys_platform == 'never'\")", "pass", "永远不成立"),
    plan("PythonPackages", "PYTHONPATH 里的包也算装了的", '"-I", "-c", LIST_PACKAGES', '"-c", LIST_PACKAGES', "跳过的要说明来历"),
    plan("PythonPackages", "仓外源码装的包改去公网装", "elif source is not None or pinned is None", "elif pinned is None", "要装的"),
    plan("PythonPackages", "只有 Mac 用的包也装", " or MAC_ONLY_PACKAGE.fullmatch(name)", "", "要装的"),
    plan("PythonPackages", "拷贝安装的变成可编辑", 'is_editable = url_record', "is_editable = True or url_record", "要装的"),
    plan("NodeProjects", "锁和装的不是一个工具也装", ' and was_made_by_pnpm == (tool == "pnpm")', "", "装的却是"),
    plan("NodeProjects", "Mac 上没装的也装", "if modules.is_dir() and", "if", "没装"),
    plan("NodeProjects", "装出来的东西算没送过去", "return any(is_within(path, folder) for folder in folders)", "return False", "点名 node_modules 里的程序"),

    # ── 沙箱里：检出、什么时候算开始 ──
    inside("test_checkout_state", "HEAD 总是游离的", 'git("symbolic-ref", "HEAD", plan["branch"])', "pass", "HEAD 在同名分支上"),
    inside("test_checkout_state", "没提交的改动显示成已提交", '    git("reset", "-q")\n', "", "索引就是基准提交", "没提交的改动还是没提交"),
    inside("test_checkout_shallow", "浅克隆的断点不带", 'if (bare / "shallow").exists():', "if False:", "浅克隆"),
    inside("test_pnpm_store", "pnpm 的仓库链接悬空", "for folder in (share, pnpm_store):", "for folder in (share,):", "不悬空"),
    inside("test_never_began", "准备之前就说开始了", '        program = prepare(plan, env)\n        began.write_text("x")', '        began.write_text("x")\n        program = prepare(plan, env)',
           "检出失败", "--setup 失败", "工作机上没有这个命令", "装依赖失败"),
    inside("test_never_began", "起不来也算开始过", '            began.write_text("")', "            pass", "#! 指向不存在的解释器"),
    inside("test_never_began", "--setup 失败照跑主命令", 'if done.returncode != 0:\n            raise StepFailed(f"--setup', 'if False:\n            raise StepFailed(f"--setup', "--setup 失败"),
    inside("test_command_runs", "SIGPIPE 和 SIGXFSZ 留着忽略", "for ignored in (signal.SIGPIPE, signal.SIGXFSZ):", "for ignored in ():", "SIGPIPE 是默认行为", "写过文件大小上限就被杀"),
    inside("test_command_runs", "没有 #! 的脚本不跑", "if err.errno != errno.ENOEXEC:", "if True:", "没有 #! 的脚本"),
    inside("test_setup", "主命令的输出进准备日志", "os.dup2(output, 1)", "pass", "主命令看得到它写的"),
    inside("test_build_python", "装依赖时带着 --env", 'run_step(["uv", "venv"', "env = {**env, **plan['env']}; run_step([\"uv\", \"venv\"", "不带 --env"),
    inside("test_python3", "没有那个小版本就失败", 'version = version.rpartition(".")[0]', "pass", "没有现成的"),
    # ── 沙箱里：改动清单的分界 ──
    inside("Changes", "主命令开始之前写的也算", "facts.st_ctime_ns > began_ns and", "", "清单"),
    inside("Changes", "看修改时间不看 ctime", "facts.st_ctime_ns > began_ns", "facts.st_mtime_ns > began_ns", "清单"),
    inside("Changes", "没开始过也列改动", "if began.stat().st_size else []", "", "一个都不算"),
    inside("Changes", "Next 的缓存也列", ' and not (is_next_build and name == "cache")', "", "清单"),
    inside("Changes", "--keep 也删依赖", 'if not plan["keep"]:', "if True:", "--keep"),
    # ── 沙箱里：node_modules 的缓存 ──
    inside("NodeCache", "键里带着检出的位置", "{path.relative_to(folder)} {len(content)}", "{path} {len(content)}", "同一个键"),
    inside("NodeCache", "键里没有 .npmrc", 'folder / ".npmrc", ', "", ".npmrc"),
    inside("NodeCache", "键里没有 node 的版本", "os.path.realpath(shutil.which('node', path=env['PATH']))", "0", "node 的版本"),
    inside("NodeCache", "有成员包的项目也缓存", "if has_members or reaches_outside or", "if reaches_outside or", "workspace"),
    inside("NodeCache", "同一个键同时装两遍", "fcntl.flock(lock, fcntl.LOCK_EX)\n        is_hit", "is_hit", "只装一次"),
    inside("NodeCache", "直接往缓存里装", 'partial = store / f"{key}.partial"', "partial = saved", "没有存下来"),
    inside("NodeCache", "正在用的缓存也清", "LOCK_EX | fcntl.LOCK_NB", "LOCK_SH", "留下的"),
    inside("NodeCache", "用着的缓存不续期", "            os.utime(saved)\n", "", "刚用过的从现在重新算起"),
    inside("NodeCache", "不照锁文件装", '"npm", "ci", ', '"npm", "install", ', "npm"),

    # ── 沙箱外：任务的结局 ──
    remote("Outcome", "准备失败也算开始过", '    if not has_begun:\n        return {"state": "not_started", **ending}\n', "", "准备阶段失败", "准备阶段超内存"),
    remote("Outcome", "中断的都算没开始", '"lost" if has_begun else "not_started"', '"not_started"', "跑到一半工作机重启"),
    remote("Outcome", "准备时中断算开始过", '"lost" if has_begun else "not_started"', '"lost"', "准备阶段工作机重启"),
    remote("Outcome", "写了一半的退出码也信", 'if not exit_record.endswith("\\n"):', "if not exit_record:", "退出码只写了一半"),
    remote("Outcome", "还在收尾就算结束", "    if is_alive:\n", "    if False:\n", "主命令退了、还在收尾"),
    remote("Outcome", "不认内存超限", 'if service_result == "oom-kill":', "if False:", "超内存"),
    remote("Outcome", "不认取消", "    if was_cancelled:\n", "    if False:\n", "被取消"),
    # ── 沙箱外：准入三条 ──
    remote("Admission", "显卡不互斥", 'if request["gpu"] and any(job["gpu"] for job in running):', "if False:", "第二个显卡任务"),
    remote("Admission", "不要显卡的也等显卡", 'if request["gpu"] and any(', "if any(", "显卡被占不影响普通任务"),
    remote("Admission", "不看预算", 'if request["mem_bytes"] > free:', "if False:", "超一点", "几个加起来超了"),
    remote("Admission", "正好用满也拒绝", 'if request["mem_bytes"] > free:', 'if request["mem_bytes"] >= free:', "正好用满"),
    remote("Admission", "后来的抢在放得下的前面", 'waiter["mem_bytes"] <= free or ', "", "前面的放得下"),
    remote("Admission", "放不下的一直挡着别人", 'waiter["mem_bytes"] <= free or time.time() - waiter["since"] > JUMP_QUEUE_SEC', "True", "前面的放不下、自己放得下"),
    remote("Admission", "大任务一直被插队", ' or time.time() - waiter["since"] > JUMP_QUEUE_SEC', "", "等满 10 分钟"),
    remote("Admission", "等显卡的也挡人", ' if waiter["reason"] == "memory"]', "]", "谁"),
    remote("Admission", "没了音讯的一直占位", "> WAITER_ALIVE_SEC:", "> 1e9:", "谁", "顺手清掉"),
    # ── 沙箱外：起、撤、停 ──
    remote("Submit", "撤回了的也起", 'if not git(request["repo"], "for-each-ref", f"{JOB_REFS}{job_id}/code"):', "if False:", "报错", "没有起"),
    remote("Submit", "每问一次就重新排", 'since = json.loads(ticket.read_text())["since"] if ticket.exists() else time.time()', "since = time.time()", "从第一次来的时候算起"),
    remote("Submit", "任务号那层目录也给任务", 'f"{job_id}/tmp")))', 'f"{job_id}/tmp", job_id)))', "不含 <任务号> 这一层"),
    remote("Submit", "起不来不收拾", "        except (WorkerError, OSError):\n            discard_job(job_id)\n", "        except (WorkerError, OSError):\n", "控制目录、检出、引用都清掉"),
    remote("Submit", "标签进系统日志", 'f"--description=worker-run {job_id}"', "f\"--description=worker-run {request['label']}\"", "标签不进系统日志"),
    remote("Cleanup", "撤回时杀掉还有人要的", 'if request["keep_started"] and', "if False and", "起来了，还有人要"),
    remote("Cleanup", "没人要的留着跑", "        if unit_cgroup(job_id).exists():\n            run_as_root", "        if False:\n            run_as_root", "起来了，没人要"),
    remote("Cleanup", "取消时不留记号", '    (JOBS / request["id"] / "cancelled").touch()\n', "", "停的时候记号已经在了"),
    remote("Cleanup", "没在跑的也能取消", '    if not unit_cgroup(request["id"]).exists():\n        raise WorkerError("这个任务没在跑")\n', "", "没在跑的"),
    remote("Cleanup", "root 命令的参数进 sudo 日志", '["sudo", "-n", "xargs", "-0", argv[0]], input="\\0".join(argv[1:])', '["sudo", "-n", *argv], input=""', "sudo 的命令行"),
    # ── 沙箱外：清理不碰在跑的 ──
    remote("Cleanup", "过期清理带上在跑的", " if path.parent.name not in running)", ")", "清了谁"),
    remote("Cleanup", "discard 带上在跑的", 'if not unit_cgroup(request["id"]).exists():\n        discard_job', "if True:\n        discard_job", "在跑的还在"),
    remote("Cleanup", "刚结束的也腾地方", "< time.time() - JUST_ENDED_SEC]", "]", "始终不动"),
    remote("Cleanup", "从最新的清起", "for ended_at, job_id in ended if cutoff", "for ended_at, job_id in ended[::-1] if cutoff", "最旧的五个"),
    remote("Cleanup", "还在排队的引用也清", "cutoff = min(cutoff, time.time() - 86400)", "pass", "期限给 0"),
    remote("Cleanup", "挪走的检出没人删", "    shutil.rmtree(JOBS / job_id)\n    empty_trash()\n", "    shutil.rmtree(JOBS / job_id)\n", "放到后台去删"),
    remote("Cleanup", "一条坏记录谁都清不了", "            except (WorkerError, OSError) as err:\n                broken", "            except ZeroDivisionError as err:\n                broken", "一个任务清不掉，别的照清"),
    # ── 沙箱外：派活之前的检查 ──
    remote("Prepare", "不看 bootstrap 的版本", " or BOOTSTRAP_MARK.read_text() != bootstrap_version()", "", "软件清单变了"),
    remote("Prepare", "不看崩溃转储送到哪", 'if CORE_PATTERN.read_text().startswith("|"):', "if False:", "崩溃转储"),
    remote("Prepare", "不看 swap", "if len(SWAPS.read_text().splitlines()) > 1:\n        raise", "if False:\n        raise", "swap 开着"),
    remote("Prepare", "盘满也接", "if free_bytes < REFUSE_BELOW_BYTES:", "if False:", "盘满"),
    remote("Prepare", "几个会话同时动手", "        fcntl.flock(lock, fcntl.LOCK_EX)\n", "", "准入", "清理", "上锁", "建仓"),
    remote("Prepare", "上着锁时不说", "    if state in (\"locked\", \"opened\"):\n        raise WorkerError(\"加密盘没解锁\", kind=\"locked\")\n", "", "submit_job", "follow_job"),
    remote("Tools", "校验值不对也装", "if digest != tool.sha256:", "if False:", "不对"),
    # ── 沙箱外：取回 ──
    remote("Results", "借链接取任务目录以外的", "return real if real == root.resolve() or root.resolve() in real.parents else None", "return real", "指向外面的链接", "指向别的任务的链接"),
    remote("Results", ".git 也打包", ' and ".git" not in name.split("/")', "", "全要"),
    remote("Results", "没动过的也打包", "path.lstat().st_ctime_ns > since_ns and ", "", "只要新的", "单个文件，没动过"),
    remote("Results", "超过上限也传", 'if total > request["max_bytes"]:', "if False:", "超过上限"),
    remote("Results", "硬链接存成链接", "archive.inodes.clear()", "pass", "硬链接"),
    remote("Results", "一闪而过的开始也当真", '(was_running or outcome["state"] != "running")', "True", "主命令起不来"),
    remote("Results", "取目录时把里面的 .git 也带上", ", recursive=False", "", "不会把里面的 .git 也带上"),
    remote("Results", "分隔给了一次又一次", "if not is_split and outcome", "if outcome", "跑完"),
    remote("Results", "Mac 断了不知道", "return bool(readable)", "return False", "断了"),
    # ── 沙箱外：沙箱的写法（真的拦得住要看真机那批） ──
    remote("SandboxProperties", "换了网络就解析不了域名", "{' '.join(name_servers())}", "", "放行"),
    remote("SandboxProperties", "不给 --gpu 也有显卡", ' if request["gpu"] else []', "", "没给"),
    # ── 沙箱外：状态、上锁 ──
    remote("Status", "文件缓存也算占用", 'max(0, total[""] - reclaimable["inactive_file"])', 'total[""]', "文件缓存"),
    remote("Status", "/work 上挂着别的也算解锁", 'return "unlocked" if devices[-1] == VAULT_DEVICE else "foreign"', 'return "unlocked"', "别的东西"),
    remote("IdleLock", "开着终端也锁", "if running_ids() or has_terminal or", "if running_ids() or", "开着终端"),
    remote("IdleLock", "占用者的命令行进系统日志", 'print(f"没有上锁（{err.kind}）")', 'print(f"没有上锁（{err}）")', "定时器"),
    remote("IdleLock", "有任务在跑也上锁", "        if running:\n", "        if False:\n", "有任务在跑：拒绝"),
    remote("IdleLock", "有人在用也不记", "    ACTIVITY.touch()\n\n\n@contextlib", "\n\n@contextlib", "派活、跟随、取回都算有人在用"),
    remote("IdleLock", "没锁上也说锁上了", '    if state != "locked":\n        raise', "    if False:\n        raise", "不能说锁上了"),
    remote("IdleLock", "上次停在半路的锁不上", '        if state == "opened": ', "        if False: ", "接着关"),
    remote("IdleLock", "解锁时不关 swap", '            run_as_root("swapoff", "-a")\n', "", "顺序"),
    remote("Protocol", "流式动作的回答混进日志", "file=sys.stderr if is_streaming else sys.stdout", "file=sys.stdout", "流式动作"),

    # ── 真机：网络 ──
    sandbox("网络", "不拦内网", 'f"IPAddressDeny={PRIVATE_NETWORKS}", ', "", "任务连不到 Mac", "没收到任务的请求", "别的内网段", "IPv6"),
    sandbox("网络", "Tailscale 的网段不拦", "100.64.0.0/10 ", "", "任务连不到 Mac", "别的内网段"),
    sandbox("网络", "IPv6 不拦", "169.254.0.0/16 ::/0", "169.254.0.0/16", "IPv6"),
    # ── 真机：看得见、写得了什么 ──
    sandbox("沙箱", "家目录看得见", '"ProtectHome=yes",', "", "看不到 /home 里有谁"),
    sandbox("沙箱", "/run 和 /mnt 看得见", "/run:ro /mnt:ro /Users:ro", "/Users:ro", "看不到 /mnt/wslg", "互操作套接字"),
    sandbox("沙箱", "/tmp 用系统盘的", "{scratch}:/tmp {scratch}:/var/tmp ", "", "看不到 /tmp/.X11-unix", "都在加密盘上"),
    sandbox("沙箱", "系统盘可写", '"ProtectSystem=strict", ', "", "别的盘一处都写不了"),
    sandbox("并行", "看得见别的仓", "BindReadOnlyPaths={REPOS / (repo + '.git')}", "BindReadOnlyPaths={REPOS}", "也看不到别的仓"),
    sandbox("并行", "/tmp 和同仓的任务共用", 'f"BindPaths={scratch}:/tmp ', "f\"BindPaths={box / 'cache'}:/tmp ", "看不到对方的家目录、/tmp"),
    sandbox("并行", "所有任务一个用户命名空间", '"PrivateUsers=yes", ', "", "看不到对方的家目录、/tmp、环境变量"),
    sandbox("并行", "任务号那层目录归任务", '("cache", f"{job_id}/home",', '("cache", job_id, f"{job_id}/home",', "换不掉自己那层目录"),
    # ── 真机：做得了、用得了什么 ──
    sandbox("输出与退出码", "不设内存上限", "f\"MemoryMax={request['mem_bytes']}\", ", "", "上限 1G 申请 3G"),
    sandbox("沙箱", "允许换页", '"MemorySwapMax=0", ', "", "不许换页"),
    sandbox("沙箱", "单个文件不限大小", '"LimitFSIZE=10G",', "", "最大 10G"),
    sandbox("沙箱", "允许开用户命名空间", '"RestrictNamespaces=yes", ', "", "开不了新的用户命名空间"),
    sandbox("沙箱", "vsock 不拦", '"RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK", ', "", "vsock"),
    sandbox("沙箱", "显卡不设门", '"DevicePolicy=closed", ', '"DeviceAllow=/dev/dxg rw", ', "打不开显卡"),
    sandbox("落盘", "落盘调用照常执行", '"SystemCallFilter=~fsync:0 fdatasync:0 sync:0 syncfs:0 msync:0 sync_file_range:0", ', "", "fsync 当场返回"),
    # ── 真机：明文不落在加密盘外，上锁锁得干净 ──
    sandbox("明文", "sudo 的命令行带参数", '["sudo", "-n", "xargs", "-0", argv[0]], input="\\0".join(argv[1:])', '["sudo", "-n", *argv], input=""',
            "journal 里没有", "系统盘上"),
    sandbox("上锁与", "只卸自己那份挂载", " && nsenter --mount=$p/ns/mnt umount {WORK}", "", "空闲时上锁", "真的没了"),
    sandbox("上锁与", "上锁不停后台的清理", '        subprocess.run(["sudo", "-n", "systemctl", "stop", TRASH_UNIT]', '        subprocess.run(["true"]', "空闲时上锁"),
    sandbox("空闲", "正在推代码也锁", 'run_as_root("umount", str(WORK))', 'run_as_root("umount", "-l", str(WORK))', "正在推代码"),
    # ── 真机：路径、连接 ──
    sandbox("路径", "仓在 ~/.cache 下也原地检出", 'is_in_cache = home / ".cache" in top.parents', "is_in_cache = False", "仓在 ~/.cache 下", target=MAC),
    sandbox("上传", "不记上次的基准", "        git(repo, \"update-ref\", KNOWN_REFS + name, sha)\n", "        pass\n", "再推还是增量"),
    sandbox("上传", "status 和上传挤一条连接", ', lane="st")', ")", "status 照样很快读得到", target=MAC),
]


def broken_source(mutant: Mutant) -> str:
    return SOURCES[mutant.target].replace(mutant.old, mutant.new)


def why_unusable(mutant: Mutant) -> str:
    """清单没跟上源码的，一条都别跑：没改到、改出语法错的副本证明不了什么。"""
    if mutant.old not in SOURCES[mutant.target]:
        return f"{mutant.target} 里找不到要改的代码"
    try:
        compile(broken_source(mutant), mutant.target, "exec")
    except SyntaxError as err:
        return f"改完有语法错：{err}"
    return ""


class Outcome(NamedTuple):
    is_green: bool
    red: list[str]
    output: str

    def summary(self) -> str:
        """测试自己的汇总行。真机那份后面还跟着收尾时 bootstrap 说的话，所以不能只取最后一行。"""
        return next((line for line in reversed(self.output.splitlines()) if re.search(r"\d+ 通过, \d+ 失败", line)), "没跑到汇总那行")


def run_suite(suite: str, only: str, broken: dict[str, str]) -> Outcome:
    """拿一份副本跑测试；broken 是里面要换成改坏的那个文件。"""
    with tempfile.TemporaryDirectory() as folder:
        copies = Path(folder).resolve()                     # macOS 的临时目录经过链接，测试里比的是真实路径
        for name, text in {**SOURCES, **broken}.items():
            (copies / name).write_text(text, encoding="utf-8")
        program = "bash" if suite.endswith(".sh") else sys.executable
        log = copies / "output.log"                         # 不用管道：测试留下的后台进程攥着管道的话，永远等不到结尾
        with log.open("wb") as sink:
            process = subprocess.Popen([program, str(TESTS / suite), *filter(None, [only])], env={**os.environ, "SCRIPTS": str(copies)},
                                       start_new_session=True, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT)
        try:
            process.wait(HANG_SEC)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)          # 不用 SIGKILL：测试还要收拾它在本机和工作机上造的东西
            process.wait()
        output = log.read_text(encoding="utf-8", errors="replace")
    return Outcome(process.returncode == 0, re.findall(r"^FAIL:?\s+(.*)$", output, flags=re.MULTILINE), output)


def try_mutant(mutant: Mutant) -> tuple[bool, str]:
    outcome = run_suite(mutant.suite, mutant.only, {mutant.target: broken_source(mutant)})
    # 改完连名字都对不上的程序，什么用例都会红，看不出判别力
    crash = re.search(r"\b(?:Name|UnboundLocal|Import)Error\b.*", outcome.output)
    missing = [wanted for wanted in mutant.expected_red if not any(wanted in label for label in outcome.red)]
    labels = "；".join(label[:40] for label in outcome.red[:6]) + (f" 等 {len(outcome.red)} 条" if len(outcome.red) > 6 else "")
    seen = crash[0] if crash else labels or f"全绿：{outcome.summary()}"
    if crash or missing:
        return False, f"没按预期转红!  {mutant.name}（该红没红：{'；'.join(missing)}）→ {seen}"
    return True, f"红  {mutant.name} → {seen}"


def are_originals_green(selected: list[Mutant]) -> bool:
    """用到的测试先拿原样的副本跑一遍：本来就红的用例，转不转红说明不了什么。"""
    is_green = True
    for suite in sorted({mutant.suite for mutant in selected}):
        sections = {mutant.only for mutant in selected if mutant.suite == suite}
        outcome = run_suite(suite, "|".join(sorted(sections)) if suite == LIVE else "", {})
        is_green = is_green and outcome.is_green
        print("\n    ".join([f"{'绿' if outcome.is_green else '不绿!'}  原样的副本 → {outcome.summary()}", *outcome.red]), flush=True)
    return is_green


def main() -> int:
    parser = argparse.ArgumentParser(description="worker_run 的变异自证（说明见文件头）")
    parser.add_argument("-j", "--jobs", type=int, default=2, metavar="N", help="同时跑几条，只管离线那批")
    parser.add_argument("keyword", nargs="?", default="")
    args = parser.parse_args()
    selected = [mutant for mutant in MUTANTS if (mutant.suite == LIVE) == IS_LIVE and args.keyword in f"{mutant.name} {mutant.target}"]
    unusable = [f"{mutant.name}：{reason}" for mutant in selected if (reason := why_unusable(mutant))]
    if unusable or not selected:
        print("\n".join(unusable) or "没有对得上的变异")
        return 1
    if not are_originals_green(selected):
        return 1
    problem_count = 0
    pool = ThreadPoolExecutor(1 if IS_LIVE else args.jobs)
    try:
        for attempt in as_completed([pool.submit(try_mutant, mutant) for mutant in selected]):
            is_caught, line = attempt.result()
            problem_count += not is_caught
            print(line, flush=True)
    finally:
        pool.shutdown(cancel_futures=True)                  # Ctrl-C 以后，排着的不再跑
    print(f"{len(selected)} 条变异，{problem_count} 处不符合预期")
    return 1 if problem_count else 0


if __name__ == "__main__":
    sys.exit(main())
