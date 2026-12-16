#!/usr/bin/env python3
"""subagent_context_cap 的判定器（由同名 .sh 包装调用；规则、实测依据、口径全文见 .sh 头部注释）。

stdin：PreToolUse payload（JSON）。退出码 / 输出：
  - 0 + 无输出                 放行（主 loop / 线下 / 自身出错 fail-open）
  - 0 + stdout JSON            放行并经 hookSpecificOutput.additionalContext 给 subagent 注入提醒
                               （软线警告；或硬线后的收尾白名单调用）
  - 10 + stderr                硬拦：subagent 上下文 ≥ 硬线且本次调用不在收尾白名单
                               （.sh 把 10 翻成 hook 的 exit 2；专属码是为了不和 python 自己的 2 混淆）
"""
import contextlib
import json
import os
import re
import sys
# glob / datetime / traceback 按需再 import：普通放行路径用不到，省掉 subagent 每次工具调用的启动开销

DEFAULT_SOFT = 350000
DEFAULT_HARD = 400000  # 400K：大模型 smart zone 的界限（Colar 2026-10-11 定，2026-10-26 升级为对所有 subagent 硬停）
STATE_DIR = (os.environ.get("SUBAGENT_CTX_CAP_STATE_DIR")
             or os.path.expanduser("~/.claude/state/subagent-context-cap"))
DEBUG_LOG_MAX = 512 * 1024
TAIL_WINDOWS = (256 * 1024, 4 * 1024 * 1024)  # 同 subagent_resume_guard：先读尾部 256KB，找不到 usage 再放大到 4MB
AGENT_ID_RE = re.compile(r"a(?:[A-Za-z0-9_-]{1,63}-)?[0-9a-f]{16}")

# 交付收尾报告的工具：硬线后必须放行，否则 subagent 的交接报告送不回调用方（work 直接丢）
REPORT_TOOLS = {"SubagentHandback", "StructuredOutput"}
BLOCK_EXIT = 10  # .sh 包装把它翻成 hook 的 exit 2


def append_log(entry):
    """追加一行 JSONL 到 debug.jsonl。"""
    from datetime import datetime, timezone
    entry = dict(ts=datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    path = os.path.join(STATE_DIR, "debug.jsonl")
    with contextlib.suppress(OSError):  # 旁路降级：日志目录不可写 / 磁盘满不能影响判定
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > DEBUG_LOG_MAX:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)


def thresholds():
    """读 SUBAGENT_CTX_SOFT / SUBAGENT_CTX_HARD；非法值回落默认并记一行日志。"""
    vals = {}
    for name, default in (("SUBAGENT_CTX_SOFT", DEFAULT_SOFT), ("SUBAGENT_CTX_HARD", DEFAULT_HARD)):
        raw = os.environ.get(name, "").strip()
        if not raw:
            vals[name] = default
        elif raw.isascii() and raw.isdigit() and int(raw) > 0:
            vals[name] = int(raw)
        else:
            append_log({"decision": "config", "reason": "bad-env", "var": name, "value": raw[:40]})
            vals[name] = default
    soft, hard = vals["SUBAGENT_CTX_SOFT"], vals["SUBAGENT_CTX_HARD"]
    return min(soft, hard), hard


# ---- 上下文测量：与 subagent_resume_guard.sh 内联的同名函数逐字同口径 ----
# 那边保持内联是为了它的 GUARD=<改坏的副本> 变异验证能整体生效；改口径必须两边一起改，
# tests/test_subagent_context_cap.sh 的 P 组会拿同一份 fixture 对拍两个 hook。

def find_agent_transcript(transcript_path, session_id, agent_id):
    """在本会话的 subagents 目录里找 agent-<id>.jsonl；找不到返回 None。"""
    bases = []
    if transcript_path.endswith(".jsonl"):
        bases.append(transcript_path[:-len(".jsonl")])
    if transcript_path and session_id:
        bases.append(os.path.join(os.path.dirname(transcript_path), session_id))
    name = "agent-%s.jsonl" % agent_id
    for base in bases:
        sub = os.path.join(base, "subagents")
        direct = os.path.join(sub, name)
        if os.path.isfile(direct):
            return direct
        # workflow 起的 agent 落在 subagents/workflows/<wf_id>/ 下
        import glob
        for pattern in (os.path.join(sub, "*", name), os.path.join(sub, "*", "*", name)):
            hits = sorted(glob.glob(pattern))
            if hits:
                return hits[0]
    return None


def last_context_tokens(path):
    """最后一条真实 assistant 记录的上下文大小；找不到返回 None。"""
    size = os.path.getsize(path)
    for window in TAIL_WINDOWS:
        with open(path, "rb") as f:
            f.seek(max(0, size - window))
            tail_bytes = f.read()
        lines = tail_bytes.split(b"\n")
        if size > window:
            lines = lines[1:]  # 窗口的第一行多半被截断
        for raw in reversed(lines):
            if b"\"usage\"" not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            msg = rec.get("message")
            if rec.get("type") != "assistant" or not isinstance(msg, dict):
                continue
            usage = msg.get("usage")
            # <synthetic> 是 API 出错 / 被打断时补的占位消息，usage 全 0，不代表真实上下文
            if not isinstance(usage, dict) or msg.get("model") == "<synthetic>":
                continue
            ctx = ((usage.get("input_tokens") or 0)
                   + (usage.get("cache_read_input_tokens") or 0)
                   + (usage.get("cache_creation_input_tokens") or 0))
            if ctx > 0:
                return ctx
        if size <= window:
            break
    return None


# ---- 硬线后的 Bash 收尾白名单（宁误拦勿漏放：解析不了 / 有任何可疑构造 → 不算白名单 → 拦）----

HEREDOC_OPEN = re.compile(r"\"\$\(cat <<(-?)(['\"])([A-Za-z_][A-Za-z0-9_]*)\2\n")
HEREDOC_PLACEHOLDER = "'<heredoc>'"


def strip_commit_heredocs(cmd):
    """把 Claude Code 标准提交写法 -m "$(cat <<'EOF' … EOF )" 换成一个字面量占位词。
    只认定界符带引号的形式（正文不做任何展开，是纯字面量）；没有正确闭合 → 返回 None（拦）。"""
    pieces, pos = [], 0
    while True:
        m = HEREDOC_OPEN.search(cmd, pos)
        if not m:
            pieces.append(cmd[pos:])
            return "".join(pieces)
        strip_tabs, tag = m.group(1) == "-", m.group(3)
        i, closed = m.end(), False
        while i <= len(cmd):
            nl = cmd.find("\n", i)
            line = cmd[i:] if nl < 0 else cmd[i:nl]
            nxt = len(cmd) if nl < 0 else nl + 1
            if (line.lstrip("\t") if strip_tabs else line) == tag:
                rest = re.match(r"[ \t\n]*\)\"", cmd[nxt:])
                if not rest:
                    return None
                pieces.append(cmd[pos:m.start()])
                pieces.append(HEREDOC_PLACEHOLDER)
                pos = nxt + rest.end()
                closed = True
                break
            if nl < 0:
                break
            i = nxt
        if not closed:
            return None


def strict_segments(cmd):
    """切成简单命令的词列表，只认 && ; 换行 三种分隔。
    管道 / 后台 / || / 重定向（单独的 2>&1 除外）/ 命令替换 / 变量展开 / 子 shell / 引号不平衡 → None。"""
    segments, words, word = [], [], []
    has_word = False
    i, n = 0, len(cmd)

    def end_word():
        nonlocal word, has_word
        if has_word:
            words.append("".join(word))
        word, has_word = [], False

    def end_segment():
        nonlocal words
        end_word()
        if words:
            segments.append(words)
        words = []

    while i < n:
        c = cmd[i]
        if c == "\\":
            if i + 1 >= n:
                return None
            if cmd[i + 1] != "\n":  # 反斜杠换行 = 续行
                word.append(cmd[i + 1])
                has_word = True
            i += 2
        elif c == "'":
            close = cmd.find("'", i + 1)
            if close < 0:
                return None
            word.append(cmd[i + 1:close])
            has_word = True
            i = close + 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and cmd[j] != '"':
                if cmd[j] in "$`":
                    return None  # 双引号里的 $… / `…` 会展开或执行
                if cmd[j] == "\\" and j + 1 < n:
                    buf.append(cmd[j + 1])
                    j += 2
                else:
                    buf.append(cmd[j])
                    j += 1
            if j >= n:
                return None
            word.append("".join(buf))
            has_word = True
            i = j + 1
        elif c in " \t":
            end_word()
            i += 1
        elif c in "\n;":
            end_segment()
            i += 1
        elif cmd.startswith("&&", i):
            end_segment()
            i += 2
        elif (not has_word and cmd.startswith("2>&1", i)
              and (i + 4 == n or cmd[i + 4] in " \t\n;&")):
            i += 4  # 单独的 2>&1：只合并输出流，不碰文件
        elif c in "|&<>()$`{}!" or (c == "#" and not has_word):
            return None
        else:
            word.append(c)
            has_word = True
            i += 1
    end_segment()
    return segments


def _short_flags(args):
    """所有短选项捆绑里的字母（-am → {a, m}）。"""
    letters = set()
    for a in args:
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            letters.update(a[1:])
    return letters


INTERACTIVE_LONG = {"--interactive", "--patch", "--edit"}


def git_segment_allowed(w):
    """一个简单命令是否属于收尾白名单。"""
    if not w:
        return False
    if w[0] == "cd":  # subagent 每次 Bash 的 cwd 会被重置，cd <repo> && git … 是常态；cd 本身零副作用
        return len(w) == 2 and not w[1].startswith("-")
    if w[0] != "git":
        return False
    i = 1
    while i < len(w) and w[i] in ("-C", "--no-pager"):
        if w[i] == "-C":
            if i + 1 >= len(w):
                return False
            i += 2
        else:
            i += 1
    if i >= len(w):
        return False
    sub, args = w[i], w[i + 1:]
    if any(a in INTERACTIVE_LONG for a in args):
        return False
    if sub == "status":
        return True
    if sub == "diff":
        return (any(a.startswith("--stat") for a in args)
                and not any(a.startswith(("--output", "--ext-diff", "--textconv")) for a in args))
    if sub == "add":
        return not (_short_flags(args) & set("ipe"))
    if sub == "commit":
        return not (_short_flags(args) & set("pe"))
    if sub == "stash":
        return not args or (args[0] == "push" and "p" not in _short_flags(args[1:]))
    return False


def bash_winddown_allowed(command):
    if not isinstance(command, str) or not command.strip():
        return False
    stripped = strip_commit_heredocs(command)
    if stripped is None:
        return False
    segments = strict_segments(stripped)
    if not segments:
        return False
    return all(git_segment_allowed(w) for w in segments)


# ---- 文案 ----

def soft_text(ctx, soft, hard):
    return ("[subagent-context-cap] Context ≥%dK (now ~%dK): wrap up now — commit WIP with a clear message "
            "(unless your brief forbids git writes: then leave it on disk and list the uncommitted state in your report), "
            "then end your turn with a handoff report (done / not done / next steps / files touched). "
            "Hard stop at %dK." % (soft // 1000, round(ctx / 1000), hard // 1000))


def hard_text(ctx, hard):
    return ("HARD STOP: subagent context ≥%dK (now ~%dK). Do not continue the task. Commit or stash WIP if not done (unless your brief forbids git writes: then just list it), "
            "then END YOUR TURN with a handoff report: what is done, what is not, exact next steps, files touched, "
            "uncommitted state.\n"
            "Still allowed: SubagentHandback / StructuredOutput (deliver the report there if you have that tool), and "
            "Bash made only of: git status · git diff --stat · git add <paths> · git commit … · git stash push … "
            "(optionally git -C <repo> or a leading cd <repo>; join with && only; no pipes, redirects, $(…) or other "
            "commands — the standard -m \"$(cat <<'EOF' … EOF)\" commit message is fine). "
            "Every other tool call will be blocked." % (hard // 1000, round(ctx / 1000)))


def emit_context(text):
    sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                        "additionalContext": text}}, ensure_ascii=False))


def main():
    try:
        hook_input = json.load(sys.stdin)
    except ValueError:
        append_log({"decision": "skip", "reason": "bad-stdin"})
        return 0
    if not isinstance(hook_input, dict):
        append_log({"decision": "skip", "reason": "bad-stdin"})
        return 0
    agent_id = hook_input.get("agent_id")
    if not agent_id:
        return 0  # 主 loop（payload 没有 agent_id）不归本 hook 管 —— 它有 explore_read_nudge
    if hook_input.get("hook_event_name") not in (None, "PreToolUse"):
        return 0

    session_id = hook_input.get("session_id") if isinstance(hook_input.get("session_id"), str) else ""
    tool = hook_input.get("tool_name") if isinstance(hook_input.get("tool_name"), str) else ""
    log = {"session": session_id, "agent": agent_id if isinstance(agent_id, str) else repr(agent_id)[:40],
           "tool": tool}

    if not isinstance(agent_id, str) or not AGENT_ID_RE.fullmatch(agent_id.strip().lower()):
        append_log(dict(log, decision="skip", reason="bad-agent-id"))
        return 0
    agent_id = agent_id.strip().lower()
    transcript_path = hook_input.get("transcript_path") if isinstance(hook_input.get("transcript_path"), str) else ""
    path = find_agent_transcript(transcript_path, session_id, agent_id)
    if path is None:
        append_log(dict(log, decision="skip", reason="no-transcript"))
        return 0
    ctx = last_context_tokens(path)
    if ctx is None:
        return 0  # 刚起的 agent 还没有 usage 记录：正常情况，不记日志
    soft, hard = thresholds()
    log["ctx"] = ctx

    if ctx < soft:
        return 0
    if ctx < hard:
        append_log(dict(log, decision="warn"))
        emit_context(soft_text(ctx, soft, hard))
        return 0

    tool_input = hook_input.get("tool_input") if isinstance(hook_input.get("tool_input"), dict) else {}
    if tool in REPORT_TOOLS or (tool == "Bash" and bash_winddown_allowed(tool_input.get("command"))):
        append_log(dict(log, decision="wind-down"))
        emit_context("[subagent-context-cap] " + hard_text(ctx, hard))
        return 0

    append_log(dict(log, decision="block"))
    sys.stderr.write("[subagent-context-cap] " + hard_text(ctx, hard) + "\n")
    return BLOCK_EXIT


if __name__ == "__main__":
    try:
        code = main()
    except Exception:  # noqa: BLE001 — 顶层 handler：hook 自身任何 bug 都放行（fail-open），绝不卡死 session；traceback 进 debug.jsonl
        import traceback
        append_log({"decision": "skip", "reason": "internal-error", "traceback": traceback.format_exc(limit=6)[-1500:]})
        code = 0
    sys.exit(code)
