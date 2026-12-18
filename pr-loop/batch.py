#!/usr/bin/env python3
"""批次合并：把几个已过板块门的 PR 合进一条临时批次分支，推送、开草稿 PR、跑前置命令和全量门、发状态标记，
最后打印一段摘要，供仓主一次性决定合不合。纯标准库 + git + gh，Python 3.9+。

本脚本永远不合并任何 PR，永远不 force push。

流程（任何一步没过就停，后面的都不做）
  1. 预检（还没动任何东西）：git / gh / bash 在 PATH 上、gh 已登录、origin 在 github.com 上。
     每个 PR：开着、base 是主干、不是 fork 来的；fetch 主干和各 PR 分支后，远端分支头 == PR 记的头（逐个核对）。
     批次的规矩（门命令、必过门、前置命令、分档参数）取 origin/<主干> 上的 pr-loop.json：
     批里的 PR 改了配置（放宽必过门、换门命令），也管不到判它自己的这一批。
     分档（pr_lane.py，base = origin/<主干>）：高风险档不进批，它自己单独跑一次全量门；分档出错按标准档放行。
     分档器的代码也取 origin/<主干> 上那份（写进临时目录跑），不用运行者本地这份：本地这份可能就是批里某个 PR
     改过的（例如删掉高风险档那一支），由它判就等于 PR 自己给自己定档。主干上没有分档器就停（退出码 2）。
  2. 冲突预演：从 origin/<主干>（--resume 时从批次工作树的头）起，用 git merge-tree --write-tree 把整批 PR 按顺序
     依次预演一遍（只往对象库写临时对象，不动任何分支、索引和工作区），把所有会冲突的 PR 和文件一次列全。
     有冲突就只打印这份清单，不建分支、不开合。冲突的 PR 不计入后面的预演基础：后面的 PR 是对着「去掉它的批次」
     预演的；每个冲突 PR 另标出它是跟起点（主干）冲突，还是只跟批里排在它前面的 PR 冲突。
     「合到哪停到哪」要一个冲突问一次，预演一次就把整批的冲突摆出来。
  3. 从 origin/<主干> 切 batch/<日期>-<序号>（序号取本地与远端都没用过的下一个），建在独立工作树里
     （--worktree，缺省在系统临时目录下），不动当前工作树。
     逐个 git merge --no-ff 已核对的那个提交（不是分支名：核对之后有人再推，也合不进来）。预演之后真合并仍冲突
     （例如仓库自己的合并钩子拒绝）就停：列出冲突文件，工作树留在合并中的状态，不自动解、不 abort。人处理完提交后，
     带同一串 PR 号加 --resume <工作树> 重跑：已经合进去的 PR 自动跳过，其余照常往下走。后面任何一步停下也一样能续。
     每合进一个 PR，跑一次 pr-loop.json 的 batch_post_merge_command（可空；建议填板块门或提交前快查，在批次工作树里
     bash -c，环境里另有 PR_LOOP_PR = 刚合进的 PR 号）。merge-tree 预演只看得到文本冲突：两个 PR 文本上不冲突，
     合到一起却红（例如 A 带进来的文档检查把 B 的措辞判红），只有合完跑一遍才抓得到。红了就停在那个 PR：
     它的合并提交留在批次工作树里，后面的 PR 不合，什么都没推（退出码 5）。--resume 时已合进去的 PR 不重跑这项检查。
     除此之外合并之间不跑测试：完整的测试只在最后的全量门里跑一次（仓库自己的 git 钩子照常生效）。
  4. 运行时预检：全量门命令和每条前置命令的程序在批次工作树里找得到（解释器后面跟的脚本文件也要在）。
     合并后检查的命令在第一次合并之前就查（从主干切出的工作树里要找得到）。
     放在推送之前：找不到就别推、别开 PR、别去排队等全量门。
  5. 推送：git push origin HEAD:refs/heads/<批次分支>，普通推送。全量门之前先推：标记只能挂在远端有的提交上。
  6. 开草稿 PR，标题由脚本给：chore(batch): merge <批次分支> (#a #b …)。仓库不支持草稿时才退回普通 PR，标题加 [WIP]；
     同一分支已有开着的 PR（--resume）就复用。
  7. 前置命令（pr-loop.json 的 batch_pre_commands，按顺序，在批次工作树里 bash -c）：仓库特有的事放这里，例如
     受保护文件改了要先刷新的记录、提交范围预检、依赖锁与运行环境核对。任一条非 0 就停，不跑全量门。
     跑完要求被跟踪的文件没有未提交的改动；它们若新提交了东西，新头必须在已推送的头之后（只能快进），脚本再推一次。
  8. 全量门（full_gate.command，同样 bash -c）：先删掉旧的结果文件，免得门没写结果时读到上一次的。
     前置命令与全量门的环境里有 PR_LOOP_SHA（被测提交）、PR_LOOP_BRANCH（批次分支），全量门另有 PR_LOOP_RESULTS
     （结果文件的绝对路径）。
  9. 用 gate_status.py 的同一段判定发 local-full-gate 标记，打印摘要。

用法
  python3 scripts/pr-loop/batch.py 12 15 18
  python3 scripts/pr-loop/batch.py 12 15 18 --resume <批次工作树>      # 解完冲突之后接着跑
输出：stdout 进度与最后的摘要；全量门自己的输出照原样透出来。
退出码：0 全量门无新红（等仓主点头）· 1 全量门证不了绿 · 2 用法错或预检没过（什么都没推）·
  3 合并冲突：预演查出的（没建分支）或真合并时的（停在批次工作树里）· 4 推送、开 PR 或前置命令失败（全量门没跑）·
  5 合并后检查红了（停在批次工作树里，什么都没推）。
  需要 git 2.38 以上（merge-tree --write-tree）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_status  # noqa: E402  同目录模块：判红与发标记只有一份
import pr_lane  # noqa: E402
import pr_loop_config  # noqa: E402

GH_TIMEOUT_SEC = 120
DRAFT_UNSUPPORTED = "Draft pull requests are not supported"
PR_FIELDS = "number,state,baseRefName,headRefName,headRefOid,isCrossRepository,title"
INTERPRETERS = ("bash", "sh", "zsh", "node")   # 另外 python 开头的都算（python3.12 也是）
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Stop(Exception):
    """流程走不下去：带退出码和原因，main 打印后照退出码退出。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PullRequest:
    number: int
    branch: str
    sha: str
    title: str
    lane: str
    lane_note: str


@dataclass(frozen=True)
class Batch:
    worktree: Path
    branch: str
    slug: str
    config: pr_loop_config.Config
    prs: tuple[PullRequest, ...]


def first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "无输出")


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="surrogateescape")


def git_out(cwd: Path, code: int, *args: str) -> str:
    completed = git(cwd, *args)
    if completed.returncode != 0:
        raise Stop(code, f"git {' '.join(args)} 失败：{first_line(completed.stderr)}")
    return completed.stdout


def gh(code: int, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT_SEC,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise Stop(code, f"gh {' '.join(args[:2])} {GH_TIMEOUT_SEC}s 内没返回（断网或 GitHub 无响应）") from exc


def gh_out(code: int, *args: str) -> str:
    completed = gh(code, *args)
    if completed.returncode != 0:
        raise Stop(code, f"gh {' '.join(args[:2])} 失败：{first_line(completed.stderr)}")
    return completed.stdout


def is_ancestor(cwd: Path, older: str, newer: str) -> bool:
    code = git(cwd, "merge-base", "--is-ancestor", older, newer).returncode
    if code not in (0, 1):
        raise Stop(2, f"git merge-base --is-ancestor {older} {newer} 失败（退出码 {code}）")
    return code == 0


def check_tools() -> None:
    missing = [tool for tool in ("git", "gh", "bash") if shutil.which(tool) is None]
    if missing:
        raise Stop(2, f"PATH 上找不到 {'、'.join(missing)}")
    if gh(2, "auth", "status").returncode != 0:
        raise Stop(2, "gh 没登录（gh auth status 非 0）：先 gh auth login")


def load_local_config(top: Path) -> pr_loop_config.Config:
    try:
        return pr_loop_config.load(top / pr_loop_config.CONFIG_NAME)
    except pr_loop_config.ConfigError as exc:
        raise Stop(2, str(exc)) from exc


def base_config_text(top: Path, main_branch: str) -> str:
    return git_out(top, 2, "show", f"refs/remotes/origin/{main_branch}:{pr_loop_config.CONFIG_NAME}")


def base_config(top: Path, main_branch: str) -> pr_loop_config.Config:
    text = base_config_text(top, main_branch)
    try:
        return pr_loop_config.loads(text, f"origin/{main_branch}:{pr_loop_config.CONFIG_NAME}")
    except pr_loop_config.ConfigError as exc:
        raise Stop(2, str(exc)) from exc


def pr_view(slug: str, main_branch: str, number: int) -> dict:
    view = json.loads(gh_out(2, "pr", "view", str(number), "--repo", slug, "--json", PR_FIELDS))
    problems = [
        *([f"状态是 {view['state']}"] if view["state"] != "OPEN" else []),
        *([f"base 是 {view['baseRefName']}，不是 {main_branch}"] if view["baseRefName"] != main_branch else []),
        *(["来自 fork，头不在 origin 上"] if view["isCrossRepository"] else []),
    ]
    if problems:
        raise Stop(2, f"PR #{number} 不能进批：{'；'.join(problems)}")
    return view


def fetch(top: Path, main_branch: str, views: list[dict]) -> None:
    """显式 refspec：单分支克隆、自定义 fetch 配置下 origin/<分支> 也取得到。"""
    branches = [main_branch, *(view["headRefName"] for view in views)]
    refspecs = [f"+refs/heads/{branch}:refs/remotes/origin/{branch}" for branch in dict.fromkeys(branches)]
    git_out(top, 2, "fetch", "--quiet", "origin", *refspecs)


def lane_of(top: Path, config: pr_loop_config.Config, sha: str) -> tuple[str, str]:
    """用 origin/<主干> 上那份分档器 + 那份配置判：运行者本地那份可能正是批里某个 PR 改过的。
    分档出错按标准档：快档只给成功算出快档的改动，标准档本来就该进批。"""
    main_ref = f"refs/remotes/origin/{config.main_branch}"
    sources = pr_lane.main_classifier(top, config.main_branch)
    if sources is None:
        raise Stop(2, f"origin/{config.main_branch} 上没有 {pr_lane.KIT_DIR}/ 的分档器：批次只认主干上那份，"
                      "先把起步包合进主干")
    completed = pr_lane.run_classifier(sources, ["--repo", str(top), "--base", main_ref, "--head", sha],
                                       base_config_text(top, config.main_branch))
    if completed.returncode != 0:
        return "standard", f"分档脚本出错，按标准档：{first_line(completed.stderr)}"
    else:
        reading = json.loads(completed.stdout)
        return reading["lane"], f"可执行代码行 {reading['code_lines']}/{reading['high_risk_code_lines']}"


def verified(top: Path, config: pr_loop_config.Config, view: dict) -> PullRequest:
    number, branch, sha = view["number"], view["headRefName"], view["headRefOid"]
    remote = git(top, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}").stdout.strip()
    if remote != sha:
        raise Stop(2, f"PR #{number} 的头对不上：PR 记的是 {sha[:12]}，origin/{branch} 是 {remote[:12] or '不存在'}"
                      "（核对期间有人推过？重跑）")
    lane, note = lane_of(top, config, sha)
    if lane == "high":
        raise Stop(2, f"PR #{number} 是高风险档（{note}），不进批：它自己单独跑一次全量门")
    return PullRequest(number, branch, sha, view["title"], lane, note)


def simulate_merge(top: Path, ours: str, theirs: str) -> tuple[str | None, list[str]]:
    """git merge-tree --write-tree：干净时返回 (结果树, [])，冲突时返回 (None, 冲突文件)。"""
    completed = git(top, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", ours, theirs)
    parts = completed.stdout.split("\0")   # 第一段是结果树，其后是冲突文件，以 \0 结尾
    if completed.returncode == 0:
        return parts[0], []
    elif completed.returncode == 1:
        return None, sorted({path for path in parts[1:] if path})
    else:
        raise Stop(2, f"git merge-tree 失败（要 git 2.38 以上）：{first_line(completed.stderr)}")


def preview_conflicts(top: Path, start: str, prs: tuple[PullRequest, ...]) -> None:
    """从 start 起把整批依次预演一遍，会冲突的 PR 和文件一次列全；有冲突就停（退出码 3），什么都没建。"""
    current = start
    found: list[str] = []
    for pr in prs:
        if is_ancestor(top, pr.sha, current):
            continue
        tree, conflicts = simulate_merge(top, current, pr.sha)
        if tree is None:
            against = "跟起点冲突" if simulate_merge(top, start, pr.sha)[0] is None else "只跟批里排在它前面的 PR 冲突"
            found.append(f"  #{pr.number} {pr.branch} @{pr.sha[:12]}（{against}）：{'、'.join(conflicts)}")
        else:
            # 预演用的临时提交只进对象库、没有任何引用指着它，不算建分支
            current = git_out(top, 2, "commit-tree", tree, "-p", current, "-p", pr.sha,
                              "-m", f"pr-loop preview: #{pr.number}").strip()
    if found:
        raise Stop(3, "\n".join([
            f"预演（git merge-tree，从 {start[:12]} 起按顺序）发现 {len(found)} 个 PR 会冲突；没建分支、没开合：", *found,
            "冲突的 PR 不计入后面的预演：排在它后面的 PR 是对着去掉它的批次预演的。",
            "处理：冲突的 PR 在自己的分支上解掉（吸收主干，或等批里排在它前面的 PR 合入主干后再吸收），或移出这一批；然后重跑。",
        ]))


def batch_branch(top: Path, day: str) -> str:
    prefix = f"batch/{day}-"
    local = git_out(top, 2, "for-each-ref", "--format=%(refname)", "refs/heads/batch/")
    remote = git_out(top, 2, "ls-remote", "--heads", "origin")
    names = [line.split("refs/heads/", 1)[1] for line in (local + remote).splitlines() if "refs/heads/" in line]
    used = [int(name[len(prefix):]) for name in names if name.startswith(prefix) and name[len(prefix):].isdigit()]
    return f"{prefix}{max(used, default=0) + 1}"


def add_worktree(top: Path, worktree: Path, branch: str, main_branch: str) -> None:
    if worktree.exists():
        raise Stop(2, f"{worktree} 已存在：换个 --worktree，或用 --resume 接着上次的批次")
    git_out(top, 2, "worktree", "add", "--quiet", "--no-track", "-b", branch, str(worktree),
            f"refs/remotes/origin/{main_branch}")


def resumed_branch(top: Path, worktree: Path) -> str:
    if not worktree.is_dir():
        raise Stop(2, f"--resume 的 {worktree} 不是目录")
    mine = (top / git_out(top, 2, "rev-parse", "--git-common-dir").strip()).resolve()
    theirs = (worktree / git_out(worktree, 2, "rev-parse", "--git-common-dir").strip()).resolve()
    if mine != theirs:
        raise Stop(2, f"{worktree} 不是本仓的工作树")
    branch = git_out(worktree, 2, "symbolic-ref", "--short", "HEAD").strip()
    if not branch.startswith("batch/"):
        raise Stop(2, f"{worktree} 在分支 {branch} 上，不是批次分支")
    if git(worktree, "rev-parse", "--quiet", "--verify", "MERGE_HEAD").returncode == 0:
        raise Stop(3, f"{worktree} 的合并还没收尾：解完冲突、git add、git commit 之后再 --resume")
    if git_out(worktree, 2, "status", "--porcelain", "--untracked-files=no").strip():
        raise Stop(2, f"{worktree} 有未提交的改动：提交或丢掉之后再 --resume")
    return branch


def conflict_report(batch: Batch, pr: PullRequest, completed: subprocess.CompletedProcess, numbers: list[int]) -> str:
    conflicts = [path for path in git_out(batch.worktree, 3, "diff", "--name-only", "-z", "--diff-filter=U").split("\0")
                 if path]
    listed = [f"    {path}" for path in conflicts] if conflicts else [
        f"    （没有冲突文件，git 的原话：{first_line(completed.stderr or completed.stdout)}）"]
    script = Path(__file__).resolve()
    return "\n".join([
        f"合并 PR #{pr.number}（{pr.branch} @{pr.sha[:12]}）停下了，不自动解：", *listed,
        f"批次工作树：{batch.worktree}（合并进行中，什么都还没推）",
        "解完：在批次工作树里 git add 冲突文件、git commit，然后接着跑：",
        f"    python3 {script} {' '.join(map(str, numbers))} --resume {batch.worktree}",
        f"放弃这个 PR：git -C {batch.worktree} merge --abort，--resume 时不带它的号。",
    ])


def check_after_merge(batch: Batch, pr: PullRequest, command: str) -> None:
    head = git_out(batch.worktree, 5, "rev-parse", "HEAD").strip()
    print(f"batch：合并后检查 {command}")
    env = command_env(batch, head, PR_LOOP_PR=str(pr.number))
    code = subprocess.run(["bash", "-c", command], cwd=batch.worktree, env=env).returncode
    if code != 0:
        raise Stop(5, "\n".join([
            f"合入 PR #{pr.number}（{pr.branch} @{pr.sha[:12]}）之后，合并后检查红了（退出码 {code}）：{command}",
            "文本上不冲突、合到一起才红：多半是它和批里排在它前面的 PR（或主干）语义上撞了。后面的 PR 没合，什么都没推。",
            f"批次工作树：{batch.worktree}（PR #{pr.number} 的合并提交还在里面，HEAD = {head[:12]}）",
            f"处理：修在 PR #{pr.number}（或和它撞的那个 PR）自己的分支上，然后重开一批；",
            f"  或把它移出这一批：git -C {batch.worktree} reset --hard HEAD~1，再 --resume，不带 {pr.number}。",
        ]))


def merge_prs(batch: Batch, numbers: list[int]) -> None:
    for pr in batch.prs:
        if is_ancestor(batch.worktree, pr.sha, "HEAD"):
            print(f"batch：PR #{pr.number} @{pr.sha[:12]} 已在批次里，跳过")
            continue
        message = f"Merge PR #{pr.number} ({pr.branch} @{pr.sha[:8]}) into {batch.branch}"
        completed = git(batch.worktree, "merge", "--no-ff", "--no-edit", "-m", message, pr.sha)
        if completed.returncode != 0:
            raise Stop(3, conflict_report(batch, pr, completed, numbers))
        print(f"batch：已合入 PR #{pr.number} @{pr.sha[:12]}")
        if batch.config.batch_post_merge_command is not None:
            check_after_merge(batch, pr, batch.config.batch_post_merge_command)


def command_problem(worktree: Path, command: str) -> str | None:
    """命令跑不起来的原因；跑得起来返回 None。只看程序在不在、解释器要跑的脚本在不在，不跑命令本身。"""
    try:
        words = shlex.split(command)
    except ValueError as exc:
        return f"{command!r} 解析不了：{exc}"
    at = next((i for i, word in enumerate(words) if not _ASSIGNMENT.match(word)), None)
    if at is None:
        return f"{command!r} 里没有要跑的程序"
    program = words[at]
    script = words[at + 1] if at + 1 < len(words) else None
    name = PurePosixPath(program).name
    found = subprocess.run(["bash", "-c", 'type -t "$1" >/dev/null 2>&1', "_", program], cwd=worktree).returncode == 0
    if not found:
        return f"{command!r}：在批次工作树里找不到程序 {program}"
    elif ((name in INTERPRETERS or name.startswith("python")) and script is not None
          and not script.startswith("-") and not (worktree / script).exists()):
        return f"{command!r}：{program} 要跑的 {script} 在批次工作树里不存在"
    else:
        return None


def push(batch: Batch) -> str:
    head = git_out(batch.worktree, 4, "rev-parse", "HEAD").strip()
    completed = git(batch.worktree, "push", "--quiet", "origin", f"HEAD:refs/heads/{batch.branch}")
    if completed.returncode != 0:
        raise Stop(4, f"推送 {batch.branch} 失败（不 force：远端有本地没有的提交就停）：{first_line(completed.stderr)}")
    print(f"batch：已推送 {batch.branch} @{head[:12]}")
    return head


def pr_body(batch: Batch) -> str:
    rows = "\n".join(f"| #{pr.number} | `{pr.branch}` | `{pr.sha[:12]}` | {pr.lane} |" for pr in batch.prs)
    return (f"Batch branch `{batch.branch}`, cut from `origin/{batch.config.main_branch}` by `pr-loop/batch.py`.\n\n"
            "| PR | branch | head | lane |\n|---|---|---|---|\n" + rows + "\n\n"
            "The full gate runs once on the batch head and posts the `local-full-gate` commit status. "
            "Do not merge until that status is green on the current head and the repository owner approves. "
            "The script never merges a pull request.\n")


def open_pr(batch: Batch) -> str:
    existing = json.loads(gh_out(4, "pr", "list", "--repo", batch.slug, "--head", batch.branch, "--state", "open",
                                 "--json", "url"))
    if existing:
        return existing[0]["url"]
    else:
        title = f"chore(batch): merge {batch.branch} ({' '.join(f'#{pr.number}' for pr in batch.prs)})"
        create = ("pr", "create", "--repo", batch.slug, "--base", batch.config.main_branch, "--head", batch.branch,
                  "--body", pr_body(batch))
        drafted = gh(4, *create, "--draft", "--title", title)
        completed = (gh(4, *create, "--title", f"[WIP] {title}")
                     if drafted.returncode != 0 and DRAFT_UNSUPPORTED in drafted.stderr else drafted)
        if completed.returncode != 0:
            raise Stop(4, f"开草稿 PR 失败：{first_line(completed.stderr)}")
        return completed.stdout.strip().splitlines()[-1]


def command_env(batch: Batch, sha: str, **extra: str) -> dict[str, str]:
    return {**os.environ, "PR_LOOP_SHA": sha, "PR_LOOP_BRANCH": batch.branch, **extra}


def run_pre_commands(batch: Batch, pushed: str) -> str:
    """返回全量门要测的提交：前置命令没提交东西就是已推送的头，提交了就再推一次。"""
    for command in batch.config.batch_pre_commands:
        print(f"batch：前置命令 {command}")
        code = subprocess.run(["bash", "-c", command], cwd=batch.worktree, env=command_env(batch, pushed)).returncode
        if code != 0:
            raise Stop(4, f"前置命令退出码 {code}：{command}；全量门没跑")
    if git_out(batch.worktree, 4, "status", "--porcelain", "--untracked-files=no").strip():
        raise Stop(4, "前置命令改了被跟踪的文件却没提交：全量门的结论会对不上推送的提交，停下")
    head = git_out(batch.worktree, 4, "rev-parse", "HEAD").strip()
    if head == pushed:
        return head
    elif is_ancestor(batch.worktree, pushed, head):
        return push(batch)
    else:
        raise Stop(4, "前置命令改写了已推送的历史（新头不在已推送的头之后）：停下，不 force push")


def run_full_gate(batch: Batch, sha: str) -> tuple[int, Path]:
    results = batch.worktree / batch.config.full_gate_results
    results.unlink(missing_ok=True)   # 门没写结果就退出时，不能读到上一次的
    results.parent.mkdir(parents=True, exist_ok=True)
    print(f"batch：全量门 {batch.config.full_gate_command}")
    env = command_env(batch, sha, PR_LOOP_RESULTS=str(results))
    code = subprocess.run(["bash", "-c", batch.config.full_gate_command], cwd=batch.worktree, env=env).returncode
    return code, results


def mark(batch: Batch, sha: str, results: Path) -> tuple[gate_status.Decision, str]:
    decision = gate_status.decide(results, sha, batch.config, batch.worktree, date.today())
    if decision.state is None:
        return decision, f"不发：{decision.description}"
    else:
        error = gate_status.post_status(batch.slug, sha, decision.state, decision.description)
        note = (f"{gate_status.CONTEXT}={decision.state} 已发到 {sha[:12]}" if error is None
                else f"该发 {decision.state} 却没发出去：{error}")
        return decision, note


def summary(batch: Batch, url: str, sha: str, gate_code: int, decision: gate_status.Decision, note: str) -> str:
    # 草稿 PR 过了必过检查，GitHub 也报 mergeStateStatus=CLEAN，但没有合并按钮：先转正才合得了
    conclusion = (f"全量门无新红。要合：草稿先转正 gh pr ready {url}，再 gh pr merge {url} --merge --match-head-commit {sha}"
                  "（头变了就不合）；脚本不合并任何 PR。"
                  if decision.state == "success" else
                  "全量门证不了绿：先别合。找出是哪个 PR 带来的红（看新红条目归谁、或拆小批次重跑），修掉后重跑。")
    return "\n".join([
        "", "==== 批次摘要 ====",
        f"批次分支  {batch.branch} @ {sha}",
        f"工作树    {batch.worktree}",
        f"草稿 PR   {url}",
        "合入的 PR（按顺序）",
        *[f"  #{pr.number} {pr.title} · {pr.branch} @{pr.sha[:12]} · {pr_lane.LANE_ZH[pr.lane]}（{pr.lane_note}）"
          for pr in batch.prs],
        f"前置命令  {len(batch.config.batch_pre_commands)} 条，全部通过",
        f"全量门    退出码 {gate_code} · {decision.description}",
        f"状态标记  {note}",
        f"结论      {conclusion}",
    ])


def run_batch(args: argparse.Namespace) -> int:
    check_tools()
    top = Path(git_out(args.repo, 2, "rev-parse", "--show-toplevel").strip())
    local = load_local_config(top)
    slug = gate_status.repo_slug(gate_status.origin_url(top))
    if slug is None:
        raise Stop(2, "origin 远端缺失或不在 github.com 上：开不了 PR，也发不了标记")
    views = [pr_view(slug, local.main_branch, number) for number in args.numbers]
    fetch(top, local.main_branch, views)
    config = base_config(top, local.main_branch)
    prs = tuple(verified(top, config, view) for view in views)
    if args.resume is None:
        preview_conflicts(top, git_out(top, 2, "rev-parse", f"refs/remotes/origin/{config.main_branch}").strip(), prs)
        branch = batch_branch(top, args.date)
        worktree = (args.worktree or Path(tempfile.gettempdir()) / f"pr-loop-{top.name}-{branch.replace('/', '-')}")
        add_worktree(top, worktree.resolve(), branch, config.main_branch)
    else:
        worktree = args.resume
        branch = resumed_branch(top, worktree.resolve())
        preview_conflicts(top, git_out(worktree, 2, "rev-parse", "HEAD").strip(), prs)
    batch = Batch(worktree.resolve(), branch, slug, config, prs)
    print(f"batch：{branch} → {batch.worktree}")
    early = (command_problem(batch.worktree, config.batch_post_merge_command)
             if config.batch_post_merge_command is not None else None)
    if early is not None:
        raise Stop(2, f"运行时预检没过（还没合、没推送）：合并后检查 {early}")
    merge_prs(batch, args.numbers)
    problems = [problem for problem in (command_problem(batch.worktree, command)
                                        for command in (*config.batch_pre_commands, config.full_gate_command)) if problem]
    if problems:
        raise Stop(2, "运行时预检没过（还没推送）：\n" + "\n".join(f"    {problem}" for problem in problems))
    pushed = push(batch)
    url = open_pr(batch)
    print(f"batch：草稿 PR {url}")
    sha = run_pre_commands(batch, pushed)
    gate_code, results = run_full_gate(batch, sha)
    decision, note = mark(batch, sha, results)
    print(summary(batch, url, sha, gate_code, decision, note))
    return 0 if decision.state == "success" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="批次合并：合进临时分支、推送、开草稿 PR、跑全量门、发标记；永不合并 PR。")
    parser.add_argument("numbers", nargs="+", type=int, metavar="PR号")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="仓里的任意路径，缺省当前目录")
    parser.add_argument("--worktree", type=Path, help="批次工作树放哪；缺省在系统临时目录下")
    parser.add_argument("--resume", type=Path, metavar="工作树", help="接着上次停下的批次（解完冲突之后）")
    parser.add_argument("--date", default=date.today().isoformat(), help="批次分支名里的日期，缺省今天")
    args = parser.parse_args(argv)
    if len(set(args.numbers)) != len(args.numbers):
        parser.error("PR 号有重复")
    if args.resume is not None and args.worktree is not None:
        parser.error("--resume 与 --worktree 二选一")
    if not _DAY.match(args.date):
        parser.error("--date 要是 YYYY-MM-DD")
    try:
        return run_batch(args)
    except Stop as exc:
        print(f"batch：{exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    # 合并后检查、前置命令、全量门的输出直接写同一个 fd；stdout 重定向到文件时按块缓冲，进度行会落到它们后面
    sys.stdout.reconfigure(line_buffering=True)
    sys.exit(main())
