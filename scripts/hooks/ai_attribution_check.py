#!/usr/bin/env python3
"""ai_attribution_guard.sh 的判定器：外部仓的提交消息 / PR 文本里不许写 AI 工具署名。

stdin 是 PreToolUse(Bash) 的整个 payload（要用 tool_input.command 和 cwd）；命中时 stdout 打印整段 hook
JSON（permissionDecision=deny），未命中不输出、退出码 0。规则全文与已知边界在 ai_attribution_guard.sh 头部注释，
这里只记实现取舍。

为什么不复用 shell_segments.split_segments 切词：它的口径是「找命令词，宁漏勿误」——双引号整段当字面量
（Claude Code 标准提交写法 -m "$(cat <<'EOF' … EOF)" 的正文里一出现双引号就切错）、heredoc 正文直接跳过。
这里要读的恰恰是命令替换和 heredoc 正文，所以自带一个小词法器：认引号 / $'…' / $( ) / 反引号 / heredoc /
重定向 / 管道 / 子 shell，$( ) 递归解析。命令词定位（赋值前缀 / 保留字 / sudo、env 等包装）仍用
shell_segments.command_index，git commit 的吃值选项表用 git_safety_check 的，与 bash_pitfall_guard 规则 8 / 9 同口径。

「内容已知」的口径决定拦不拦：字面量、本条命令里的赋值、heredoc / here-string 正文、cat / echo / printf 的输出、
文件内容算已知；git log、sed、grep 这类变换命令的输出与环境变量一律未知、按空处理。所以清理署名的命令
（git log -1 --format=%B | sed '/Co-Authored-By/d' | git commit --amend -F -）不会因为删除表达式里写了那行而被误拦。
"""
import json
import os
import re
import subprocess
import sys

from git_safety_check import COMMIT_OPTIONAL_SHORT, COMMIT_VALUE_LONG, COMMIT_VALUE_SHORT
from shell_segments import SHELL_C, SHELLS, command_index

OWN_GITHUB_OWNER = "wangxuzhou666-arch"   # GitHub owner 不分大小写，比较前一律转小写

# Co-Authored-By 行里点名 Claude / Anthropic（noreply@anthropic.com 也算）；「=」是 git commit --trailer 的写法。
# 名字前后不许紧贴字母：Claudette 这类人名不算。
CO_AUTHOR = re.compile(r"co-authored-by\s*[:=][^\n]*?(?<![a-z])(?:claude|anthropic)(?![a-z])", re.IGNORECASE)
FOOTER = re.compile(r"generated\s+with\s+\[?claude\s+code\b", re.IGNORECASE)
TOOL_LINK = re.compile(r"claude\.com/claude-code|claude\.ai/code", re.IGNORECASE)   # claude.ai/code 是旧版页脚的链接
COMMIT_PATTERNS = (CO_AUTHOR, FOOTER)
# 裸链接只在 PR 文本里拦（规则原文点名了它）；提交消息里引用 Claude Code 文档链接可能是正当内容
PR_PATTERNS = (CO_AUTHOR, FOOTER, TOOL_LINK)

URL_REMOTE = re.compile(r"^[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)(?::\d*)?/+([^/]+)(?:/+([^/]+))?", re.IGNORECASE)
SCP_REMOTE = re.compile(r"^(?:[^@/]+@)?([^/:]+):/*([^/]+)(?:/+([^/]+))?")
GITHUB_HOST = re.compile(r"(?:^|\.)github\.com$", re.IGNORECASE)
PR_URL = re.compile(r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/pull/", re.IGNORECASE)

# gh pr create / edit 里后面跟一个值的选项（照 gh 2.89 --help 逐项抄；值可能长得像 -x，要连值一起跳过）
GH_PR_VALUE_SHORT = {"create": set("aBbFHlmprTtR"), "edit": set("BbFmtR")}
GH_PR_VALUE_LONG = {
    "create": {"--assignee", "--base", "--body", "--body-file", "--head", "--label", "--milestone",
               "--project", "--recover", "--reviewer", "--template", "--title", "--repo"},
    "edit": {"--add-assignee", "--add-label", "--add-project", "--add-reviewer", "--base", "--body",
             "--body-file", "--milestone", "--remove-assignee", "--remove-label", "--remove-project",
             "--remove-reviewer", "--title", "--repo"},
}
PR_TEXT_OPTIONS = {"-b", "--body", "-F", "--body-file", "-t", "--title"}
GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
MESSAGE_OPTIONS = {"-m", "--message", "-F", "--file", "-C", "-c", "--reuse-message", "--reedit-message"}
REUSE_OPTIONS = {"-C", "-c", "--reuse-message", "--reedit-message"}
# 同一条命令里先跑了这些，HEAD 指向的提交就变了：钩子触发时读到的 HEAD 消息已过期
HEAD_MOVERS = {"commit", "rebase", "reset", "cherry-pick", "am", "merge", "checkout", "switch",
               "pull", "revert", "filter-branch", "filter-repo", "update-ref"}
# 不改动参数里文件的命令：它们碰过的路径，磁盘内容仍可信（其余命令碰过的按「可能已被改」处理）
READ_ONLY = {"cat", "head", "tail", "less", "more", "wc", "grep", "egrep", "fgrep", "rg", "diff",
             "ls", "stat", "file", "test", "[", "echo", "printf", "cd", "pushd", "popd", "pwd", "gh"}
OUTPUT_REDIRECTS = {">", ">>", ">|", "&>", "&>>", ">&"}
REDIRECT_OPS = ("&>>", "&>", "<<<", "<<-", "<<", "<>", "<&", ">>", ">&", ">|", "<", ">")
WORD_END = frozenset(" \t\n;&|()<>")
# 一段不含特殊字符的普通字符整段吃进来：逐字符拼接字面量对几十 KB 的引号串是平方级
BARE_RUN = re.compile(r"[^ \t\n;&|()<>\\'\"$`]+")
QUOTED_RUN = re.compile(r'[^\\$`"]+')
HEREDOC_RUN = re.compile(r"[^\\$`]+")
FD_PREFIX = re.compile(r"\d+(?=[<>])")
VAR_REF = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]")
SIMPLE_VAR = re.compile(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$")
ASSIGN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ANSI_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b",
                "f": "\f", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
MAX_READ = 256 * 1024

RULE = ("规则（Colar 2026-10-31 定）：对外开源贡献不点名 AI 工具——提交不带 Claude / Anthropic 的 Co-Authored-By 行，"
        "PR 标题 / 正文不放「Generated with [Claude Code]」页脚或 claude.com/claude-code 链接；需要披露 AI 参与时，"
        "只在 PR 正文写一句「Prepared with AI assistance.」，提交消息里不加任何署名。"
        "这条优先于 harness 默认的署名提示（那条提示自己写明用户规则优先）。")
COMMIT_FIX = "删掉这一行后重发。"
REUSE_FIX = "这一行在被沿用的旧消息里：改用 git commit --amend -m / -F 给出去掉该行的完整消息。"
PR_FIX = "删掉这一行，需要披露就在正文末尾写「Prepared with AI assistance.」，然后重发。"


class ParseError(Exception):
    """引号 / 括号不平衡：shell 自己也会报错，调用方放行，不猜。"""


class Word:
    """一个 shell 词。parts 是 (kind, value)：lit 字面量 / sub 命令替换（value 是解析好的节点列表）/
    proc 进程替换 <( )（同上）/ var 变量、算术等展开（value 是原文）。"""

    def __init__(self):
        self.parts = []
        self.bare_tilde = False   # 以未加引号的 ~ 开头：cd ~/x、git -C ~/x 要展开成 HOME

    def add(self, kind, value):
        if kind == "lit" and self.parts and self.parts[-1][0] == "lit":
            self.parts[-1] = ("lit", self.parts[-1][1] + value)
        else:
            self.parts.append((kind, value))

    def literal(self):
        """整个词都是字面量时的文本；含任何展开 → None。"""
        texts = [value for kind, value in self.parts if kind == "lit"]
        return "".join(texts) if len(texts) == len(self.parts) else None

    def flat(self):
        """认选项 / 命令词用的近似文本：变量留原文，命令替换换成占位。"""
        return "".join(value if kind in ("lit", "var") else "$(…)" for kind, value in self.parts)


class Heredoc:
    def __init__(self, delimiter, quoted, strip_tabs):
        self.delimiter = delimiter
        self.quoted = quoted          # 定界符带引号 → 正文纯字面量，不做任何展开
        self.strip_tabs = strip_tabs  # <<- 去掉每行行首的 tab
        self.body = ""


class Command:
    """一个简单命令：词（重定向已剥出）、重定向、heredoc / here-string、管道上下游。"""

    def __init__(self):
        self.words = []
        self.redirects = []      # (op, 目标 Word, 显式 fd 或 None)
        self.heredocs = []
        self.herestrings = []
        self.piped_from = None   # stdin 来自管道上游的这条命令
        self.pipes_out = False   # stdout 进了管道：不是这段脚本的最终输出

    def is_empty(self):
        return not (self.words or self.redirects or self.heredocs or self.herestrings)


class ScriptBuilder:
    """parse_script 的累加器：收尾一条命令时顺手接上管道。"""

    def __init__(self):
        self.nodes = []
        self.cur = Command()
        self.pending = []    # 等下一个换行读正文的 heredoc

    def finish(self, pipe=False):
        if self.cur.is_empty():
            return
        self.nodes.append(self.cur)
        nxt = Command()
        if pipe:
            self.cur.pipes_out = True
            nxt.piped_from = self.cur
        self.cur = nxt


class Lexer:
    """把一段 shell 源码解析成节点列表：Command，以及子 shell 的 "(" / ")" 标记（cd 不外泄要靠它）。"""

    def __init__(self, src):
        self.src = src
        self.n = len(src)

    def parse_script(self, i, in_subst):
        """从 i 起解析命令序列；in_subst（$( ) / <( ) 内）时遇到不配对的 ) 结束。返回 (节点列表, 结束位置)。"""
        src, n = self.src, self.n
        b = ScriptBuilder()
        depth = 0
        while i < n:
            c = src[i]
            if c in " \t":
                i += 1
            elif src.startswith("\\\n", i):
                i += 2
            elif c == "\n":
                b.finish()
                i = self.read_heredoc_bodies(i + 1, b.pending)
                b.pending = []
            elif c == "#":   # 走到这里的 # 一定在词首（词中的 # 由 lex_word 当字面量吃掉）
                nl = src.find("\n", i)
                i = n if nl < 0 else nl
            elif c == ";":
                b.finish()
                i += 2 if src.startswith(";;", i) else 1
            elif src.startswith("&&", i) or src.startswith("||", i):
                b.finish()
                i += 2
            elif c == "&" and not src.startswith("&>", i):
                b.finish()   # 后台 &
                i += 1
            elif c == "|":
                b.finish(pipe=True)
                i += 2 if src.startswith("|&", i) else 1
            elif c == "(":
                b.finish()
                b.nodes.append("(")
                depth += 1
                i += 1
            elif c == ")":
                b.finish()
                if depth == 0 and in_subst:
                    return b.nodes, i + 1
                if depth > 0:
                    b.nodes.append(")")
                    depth -= 1
                i += 1   # 顶层多出来的 )（case 的模式 a) 之类）当分隔符，不判整条解析失败
            elif c in "<>&" and not src.startswith(("<(", ">("), i):
                i = self.parse_redirect(i, b, None)
            elif fd := FD_PREFIX.match(src, i):
                i = self.parse_redirect(fd.end(), b, fd.group())
            else:
                word, i = self.lex_word(i)
                b.cur.words.append(word)
        b.finish()
        if in_subst:
            raise ParseError("unterminated $(")
        return b.nodes, i

    def parse_redirect(self, i, b, fd):
        op = next(o for o in REDIRECT_OPS if self.src.startswith(o, i))
        i = self.skip_blanks(i + len(op))
        start = i
        word, i = self.lex_word(i)
        if i == start:
            raise ParseError("redirect without target")
        if op in ("<<", "<<-"):
            heredoc = self.make_heredoc(word, self.src[start:i], op)
            b.cur.heredocs.append(heredoc)
            b.pending.append(heredoc)
        elif op == "<<<":
            b.cur.herestrings.append(word)
        elif not (op in (">&", "<&") and is_fd_word(word)):   # 2>&1 / >&2 / <&- 是 fd 复制 / 关闭，不碰文件
            b.cur.redirects.append((op, word, fd))
        return i

    @staticmethod
    def make_heredoc(word, raw, op):
        delimiter = word.literal()
        if delimiter is None:
            raise ParseError("heredoc delimiter with expansion")
        return Heredoc(delimiter, quoted=any(q in raw for q in "'\"\\"), strip_tabs=(op == "<<-"))

    def read_heredoc_bodies(self, i, pending):
        """从 i（换行之后）起依次读排队中的 heredoc 正文，返回正文结束后的位置。"""
        src, n = self.src, self.n
        for heredoc in pending:
            lines = []
            while i < n:
                nl = src.find("\n", i)
                line = src[i:] if nl < 0 else src[i:nl]
                i = n if nl < 0 else nl + 1
                if heredoc.strip_tabs:
                    line = line.lstrip("\t")
                if line == heredoc.delimiter:
                    break
                lines.append(line)
            heredoc.body = "".join(line + "\n" for line in lines)
        return i

    def skip_blanks(self, i):
        while i < self.n and self.src[i] in " \t":
            i += 1
        return i

    def lex_word(self, i):
        """从 i 起读一个词（不加引号的上下文），返回 (Word, 结束位置)。"""
        src, n = self.src, self.n
        word = Word()
        word.bare_tilde = src.startswith("~", i)
        start = i
        while i < n:
            c = src[i]
            if c in WORD_END:
                if i != start or not src.startswith(("<(", ">("), i):
                    break
                nodes, i = self.parse_script(i + 2, in_subst=True)   # <( ) / >( ) 进程替换，只在词首
                word.add("proc", nodes)
            elif c == "\\":
                if not src.startswith("\\\n", i):   # 反斜杠换行 = 续行，吞掉
                    word.add("lit", src[i + 1:i + 2])
                i += 2
            elif c == "'":
                close = src.find("'", i + 1)
                if close < 0:
                    raise ParseError("unbalanced '")
                word.add("lit", src[i + 1:close])
                i = close + 1
            elif c == '"':
                i = self.lex_quoted(i + 1, word, '"')
            elif c == "$":
                i = self.lex_dollar(i, word, quoted=False)
            elif c == "`":
                i = self.lex_backtick(i, word)
            else:
                run = BARE_RUN.match(src, i)
                word.add("lit", run.group())
                i = run.end()
        return word, i

    def lex_quoted(self, i, word, terminator):
        """双引号内（terminator='"'）或不带引号定界符的 heredoc 正文（terminator=None）：只有 \\ $ ` 会展开。"""
        src, n = self.src, self.n
        escapable = '$`"\\\n' if terminator else "$`\\\n"
        run_pattern = QUOTED_RUN if terminator else HEREDOC_RUN
        while i < n:
            c = src[i]
            if c == terminator:
                return i + 1
            if c == "\\":
                if i + 1 < n and src[i + 1] in escapable:
                    word.add("lit", "" if src[i + 1] == "\n" else src[i + 1])
                    i += 2
                else:
                    word.add("lit", c)   # 不能转义的字符前的反斜杠原样保留
                    i += 1
            elif c == "$":
                i = self.lex_dollar(i, word, quoted=True)
            elif c == "`":
                i = self.lex_backtick(i, word)
            else:
                run = run_pattern.match(src, i)
                word.add("lit", run.group())
                i = run.end()
        if terminator:
            raise ParseError("unbalanced quote")
        return i

    def lex_dollar(self, i, word, quoted):
        """$ 开头的展开：$( ) 递归解析成节点；$'…'（只在引号外）按 ANSI-C 转义成字面量；其余记为内容未知的 var。"""
        src = self.src
        if src.startswith("$((", i):
            end = self.skip_balanced(i + 1, "(", ")")
            word.add("var", src[i:end])
            return end
        if src.startswith("$(", i):
            nodes, end = self.parse_script(i + 2, in_subst=True)
            word.add("sub", nodes)
            return end
        if src.startswith("${", i):
            end = self.skip_balanced(i + 1, "{", "}")
            word.add("var", src[i:end])
            return end
        if not quoted and src.startswith("$'", i):
            text, end = self.lex_ansi_c(i + 2)
            word.add("lit", text)
            return end
        if not quoted and src.startswith('$"', i):
            return self.lex_quoted(i + 2, word, '"')
        ref = VAR_REF.match(src, i + 1)
        if ref:
            word.add("var", src[i:ref.end()])
            return ref.end()
        word.add("lit", "$")
        return i + 1

    def skip_balanced(self, i, opener, closer):
        """src[i] 是 opener，返回与之配对的 closer 之后的位置；引号里的括号不算。"""
        src, n = self.src, self.n
        depth = 0
        while i < n:
            c = src[i]
            if c == "\\":
                i += 2
                continue
            if c in "'\"":
                close = src.find(c, i + 1)
                if close < 0:
                    raise ParseError("unbalanced quote")
                i = close + 1
                continue
            if c == opener:
                depth += 1
            elif c == closer:
                depth -= 1
            i += 1
            if depth == 0:
                return i
        raise ParseError("unbalanced " + opener)

    def lex_backtick(self, i, word):
        """`…`：找到配对的反引号，按反引号里的转义规则还原脚本，再递归解析。"""
        src, n = self.src, self.n
        j, inner = i + 1, []
        while j < n and src[j] != "`":
            if src[j] == "\\" and j + 1 < n and src[j + 1] in "`\\$":
                inner.append(src[j + 1])
                j += 2
            else:
                inner.append(src[j])
                j += 1
        if j >= n:
            raise ParseError("unbalanced `")
        nodes, _ = Lexer("".join(inner)).parse_script(0, in_subst=False)
        word.add("sub", nodes)
        return j + 1

    def lex_ansi_c(self, i):
        """$'…' 的正文（i 在开引号之后）：常用转义换成真字符，返回 (文本, 闭引号之后的位置)。"""
        src, n = self.src, self.n
        out = []
        while i < n and src[i] != "'":
            if src[i] == "\\" and i + 1 < n:
                out.append(ANSI_ESCAPES.get(src[i + 1], src[i:i + 2]))
                i += 2
            else:
                out.append(src[i])
                i += 1
        if i >= n:
            raise ParseError("unbalanced $'")
        return "".join(out), i + 1


def is_fd_word(word):
    text = word.literal()
    return text is not None and (text.isdigit() or text == "-")


def stdout_redirect(op, fd):
    return op in ("&>", "&>>") or (op in OUTPUT_REDIRECTS and fd in (None, "1"))


class Context:
    """沿命令序列推进的判定状态。"""

    def __init__(self, cwd, home):
        self.cwd = cwd                 # 当前目录；None = 推断不了（cd 到未知变量、cd - 等）
        self.home = home
        self.group_cwds = []           # 进子 shell ( … ) 时的 cwd，出来时恢复
        self.variables = {}            # 本条命令里的赋值：名字 → (精确字面值或 None, 已知文本)
        self.written = {}              # 本条命令里重定向写过的文件 → 已知内容（磁盘上的旧内容不再可信）
        self.touched = set()           # 被前面的非只读命令当参数用过的路径：磁盘内容可能已被改
        self.head_moved = False        # 前面已有会改动 HEAD 的 git 命令：读到的 HEAD 消息已过期

    def fork(self):
        """命令替换 / bash -c 跑在子进程里：cd 和赋值不回流，写过的文件仍共享。"""
        child = Context(self.cwd, self.home)
        child.variables = dict(self.variables)
        child.written, child.touched, child.head_moved = self.written, self.touched, self.head_moved
        return child

    def exact_variable(self, raw):
        """$NAME / ${NAME} 的精确值：本条命令里的赋值，或 HOME；其余 None。"""
        m = SIMPLE_VAR.match(raw)
        if not m:
            return None
        if m.group(1) in self.variables:
            return self.variables[m.group(1)][0]
        return self.home if m.group(1) == "HOME" else None

    def variable_text(self, raw):
        """变量在消息文本里的已知部分：本条命令里赋过值的取其已知文本，其余为空。"""
        m = SIMPLE_VAR.match(raw)
        return self.variables[m.group(1)][1] if m and m.group(1) in self.variables else ""


# ---- 已知内容 ----

def word_text(word, ctx):
    """词里能静态确定的文本：字面量、命令替换的已知输出、本条命令里赋过值的变量；其余按空。"""
    pieces = []
    for kind, value in word.parts:
        if kind == "lit":
            pieces.append(value)
        elif kind == "sub":
            pieces.append(script_output(value, ctx))
        elif kind == "var":
            pieces.append(ctx.variable_text(value))
    return "".join(pieces)


def exact_text(word, ctx):
    """词的精确值（路径用）：只含字面量和已知变量时才有，否则 None；未加引号的 ~ 展开成 HOME。"""
    pieces = []
    for kind, value in word.parts:
        if kind == "lit":
            pieces.append(value)
        elif kind == "var" and ctx.exact_variable(value) is not None:
            pieces.append(ctx.exact_variable(value))
        else:
            return None
    text = "".join(pieces)
    if word.bare_tilde and (text == "~" or text.startswith("~/")):
        text = ctx.home + text[1:]
    return text


def word_path(word, ctx, base):
    """词 → 规整后的绝对路径；词推断不了、或相对路径缺基准目录 → None。"""
    text = exact_text(word, ctx) if word is not None else None
    if text is None:
        return None
    if not os.path.isabs(text):
        if base is None:
            return None
        text = os.path.join(base, text)
    return os.path.normpath(text)


def file_text(path, ctx):
    """文件的已知内容：本条命令里刚写过的取写入内容；被前面的命令改过的（sed -i 等）按未知；其余读盘。"""
    if path in ctx.written:
        return ctx.written[path]
    if path is None or path in ctx.touched or not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read(MAX_READ)
    except OSError:
        return ""   # 读不到（权限等）：git / gh 自己会报错，这里按未知放行


def heredoc_text(heredoc, ctx):
    """heredoc 正文：定界符带引号是纯字面量；否则正文里的 $( ) / 反引号 / 变量照常展开（展开部分按已知口径取）。"""
    if heredoc.quoted:
        return heredoc.body
    word = Word()
    try:
        Lexer(heredoc.body).lex_quoted(0, word, None)
    except ParseError:
        return ""   # 正文里 $( 不配对：shell 自己也会报错，按未知处理
    return word_text(word, ctx)


def stdin_text(cmd, ctx):
    """喂给命令 stdin 的已知文本：heredoc / here-string / < 文件 / 管道上游的已知输出。"""
    pieces = [heredoc_text(h, ctx) for h in cmd.heredocs]
    pieces += [word_text(w, ctx) for w in cmd.herestrings]
    pieces += [file_text(word_path(w, ctx, ctx.cwd), ctx) for op, w, _ in cmd.redirects if op in ("<", "<>")]
    if cmd.piped_from is not None:
        pieces.append(command_output(cmd.piped_from, ctx))
    return "\n".join(pieces)


def command_name(cmd):
    """(命令词 basename, 其后的词)；整条只有赋值时命令词为空串。"""
    flat = [w.flat() for w in cmd.words]
    _, k = command_index(flat)
    return (flat[k].rsplit("/", 1)[-1], cmd.words[k + 1:]) if k < len(flat) else ("", [])


def command_stdout(cmd, ctx):
    """只认原样吐出内容的 cat / echo / printf；其余命令（git log、sed、grep …）的输出一律未知，按空处理。"""
    name, args = command_name(cmd)
    if name in ("echo", "printf"):
        return " ".join(word_text(w, ctx) for w in args)
    if name != "cat":
        return ""
    files = [w for w in args if w.flat() == "-" or not w.flat().startswith("-")]
    if not files:
        return stdin_text(cmd, ctx)
    return "\n".join(stdin_text(cmd, ctx) if w.flat() == "-" else file_text(word_path(w, ctx, ctx.cwd), ctx)
                     for w in files)


def command_output(cmd, ctx):
    """命令写到 stdout 的已知文本；stdout 被重定向进文件时为空。"""
    if any(stdout_redirect(op, fd) for op, _, fd in cmd.redirects):
        return ""
    return command_stdout(cmd, ctx)


def script_output(nodes, ctx):
    """$( ) 的已知输出：每条管道末端命令的输出（管道中段的输出进了下游，不算）。"""
    return "\n".join(command_output(n, ctx) for n in nodes if isinstance(n, Command) and not n.pipes_out)


def file_source(flag, value, cmd, ctx, base):
    """-F / --body-file 的 (来源, 内容)：「-」是 stdin，<( ) 是进程替换的输出，其余按路径读（相对 base）。"""
    if value.literal() == "-":
        return f"{flag} -（stdin）", stdin_text(cmd, ctx)
    if len(value.parts) == 1 and value.parts[0][0] == "proc":
        return f"{flag} <( )", script_output(value.parts[0][1], ctx)
    path = word_path(value, ctx, base)
    return f"{flag} 文件 {path or value.flat()}", file_text(path, ctx)


# ---- 选项拆解 ----

def word_suffix(word, count):
    """去掉词开头 count 个字面量字符：--message=… / -mmsg 剥掉选项名，剩下的才是值（值里的 $( ) 照样保留）。"""
    rest = Word()
    for kind, value in word.parts:
        if count and kind == "lit":
            cut = min(count, len(value))
            value, count = value[cut:], count - cut
        if value or kind != "lit":
            rest.add(kind, value)
    return rest


def next_word(args, i):
    return (args[i], i + 1) if i < len(args) else (None, i)   # 选项写在末尾没给值：git / gh 自己会报错


def split_short_cluster(flat, value_short, optional_short):
    """-am / -mmsg / -uno 这类合写短选项 → (纯标志字母集合, 吃值字母, 紧贴值的起始下标)。
    吃值字母之后的字符都属于值；没有吃值字母时后两项为 None。"""
    letters = set()
    for pos in range(1, len(flat)):
        if flat[pos] in optional_short:
            return letters, None, None     # -u<mode> / -S<keyid> 的值只能紧贴，其后都是值，且不是消息
        if flat[pos] in value_short:
            return letters, flat[pos], pos + 1
        letters.add(flat[pos])
    return letters, None, None


def walk_options(args, value_short, optional_short, value_long):
    """拆选项：返回 ([(选项名, 值 Word 或 None)], 标志集合, 位置参数)。吃值的选项连值一起取走，
    合写短选项按 git / gh 的规则拆（-am msg / -mmsg / -bTEXT）；-- 之后都是位置参数。"""
    pairs, flags, positionals = [], set(), []
    i = 0
    while i < len(args):
        word, flat = args[i], args[i].flat()
        i += 1
        if flat == "--":
            positionals += args[i:]
            break
        if flat.startswith("--"):
            name, eq, _ = flat.partition("=")
            if name not in value_long:
                flags.add(name)
            elif eq:
                pairs.append((name, word_suffix(word, len(name) + 1)))
            else:
                value, i = next_word(args, i)
                pairs.append((name, value))
        elif flat.startswith("-") and flat != "-":
            letters, value_letter, offset = split_short_cluster(flat, value_short, optional_short)
            flags.update("-" + ch for ch in letters)
            if value_letter:
                value, i = (word_suffix(word, offset), i) if offset < len(flat) else next_word(args, i)
                pairs.append(("-" + value_letter, value))
        else:
            positionals.append(word)
    return pairs, flags, positionals


# ---- 外部仓判定 ----

def run_git(repo_dir, git_args):
    """跑一条只读 git 查询；起不来 / 超时 → None（调用方按「查不到」放行，与其余 guard 的 fail-open 一致）。"""
    try:
        return subprocess.run(["git", "-C", repo_dir, *git_args], capture_output=True,
                              encoding="utf-8", errors="replace", timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def github_slug(url):
    """GitHub remote URL → (owner, repo)；不是 GitHub（本地路径、huggingface 等）→ None。"""
    m = URL_REMOTE.match(url) or SCP_REMOTE.match(url)
    if not m or not GITHUB_HOST.search(m.group(1)):
        return None
    return m.group(2), (m.group(3) or "").removesuffix(".git")


def foreign_remote(repo_dir):
    """仓库里第一个 owner 不是 Colar 的 GitHub remote → 'remote <名> → <owner>/<repo>'；没有 → None。
    只回 owner/repo、不回 URL：URL 里可能带 token，而拦截文案会进模型上下文。"""
    if repo_dir is None or not os.path.isdir(repo_dir):
        return None
    proc = run_git(repo_dir, ["remote", "-v"])
    for line in proc.stdout.splitlines() if proc else []:
        name, _, rest = line.partition("\t")
        slug = github_slug(rest.rsplit(" ", 1)[0])
        if slug and slug[0].lower() != OWN_GITHUB_OWNER:
            return f"remote {name} → {slug[0]}/{slug[1]}"
    return None


def foreign_slug_arg(slug, label):
    """--repo / GH_REPO 的 [HOST/]OWNER/REPO（完整 URL 也认）→ owner 不是 Colar 时返回依据；值推断不了 → None。"""
    if not slug or "$" in slug:
        return None
    parts = slug.rstrip("/").removesuffix(".git").split("/")
    if len(parts) < 2 or parts[-2].lower() == OWN_GITHUB_OWNER:
        return None
    return f"{label}{parts[-2]}/{parts[-1]}"


def gh_target(pairs, positionals, assigns, ctx):
    """gh pr 的目标仓：--repo / -R > gh pr edit 的 PR 链接 > GH_REPO= 前缀 > cwd 仓的 remote。外部 → 依据；否则 None。"""
    repos = [value for name, value in pairs if name in ("-R", "--repo") and value is not None]
    if repos:
        return foreign_slug_arg(repos[-1].literal(), "--repo ")
    for word in positionals:
        m = PR_URL.match(word.literal() or "")
        if m:
            return None if m.group(1).lower() == OWN_GITHUB_OWNER else f"PR 链接属于 {m.group(1)}/{m.group(2)}"
    gh_repo = [a.partition("=")[2] for a in assigns if a.startswith("GH_REPO=")]
    if gh_repo:
        return foreign_slug_arg(gh_repo[-1], "GH_REPO=")
    return foreign_remote(ctx.cwd)


# ---- 判定 ----

def first_attribution(sources, patterns):
    """[(来源, 文本)] 里第一处署名 → '<来源>里的「<所在行>」'；没有 → None。"""
    for where, text in sources:
        for pattern in patterns:
            m = pattern.search(text)
            if m:
                start = text.rfind("\n", 0, m.start()) + 1
                end = text.find("\n", m.end())
                line = text[start:end if end >= 0 else len(text)].strip()
                return f"{where}里的「{line[:160]}」"
    return None


def deny_text(found, target, fix):
    return f"⛔ ai-attribution-guard: 命中 {found}，目标是外部仓（{target}）。{RULE}{fix}"


def git_target(args, ctx):
    """跳过 git 全局选项，返回（仓库目录, 子命令下标）。-C 可写多次、每个相对前一个；推断不了 → 目录为 None。"""
    repo_dir = ctx.cwd
    i = 0
    while i < len(args) and args[i].flat().startswith("-"):
        name = args[i].flat()
        i += 1
        if name not in GIT_VALUE_OPTS or i >= len(args):
            continue
        if name == "-C":
            repo_dir = word_path(args[i], ctx, repo_dir)
        i += 1
    return repo_dir, i


def commit_sources(pairs, flags, cmd, ctx, repo_dir):
    """git commit 会写进消息的文本 [(来源, 文本)]，以及要原样沿用其消息的提交（--amend 不给新消息时是 HEAD）。"""
    sources, reused = [], []
    for name, value in pairs:
        if value is None:
            continue
        if name in ("-m", "--message"):
            sources.append(("-m 参数", word_text(value, ctx)))
        elif name in ("-F", "--file"):
            sources.append(file_source(name, value, cmd, ctx, repo_dir))
        elif name == "--trailer":
            sources.append(("--trailer 参数", word_text(value, ctx)))
        elif name in REUSE_OPTIONS and value.literal():
            reused.append(value.literal())
    if "--amend" in flags and not any(name in MESSAGE_OPTIONS for name, _ in pairs):
        reused.append("HEAD")
    return sources, reused


def judge_reused(revs, repo_dir, target, ctx):
    """被沿用的旧消息里有署名也拦；同一条命令里 HEAD 已被动过就不查（钩子此刻读到的是旧 HEAD）。"""
    if ctx.head_moved:
        return None
    for rev in revs:
        proc = run_git(repo_dir, ["log", "-1", "--format=%B", rev, "--"])
        found = first_attribution([(f"被沿用的 {rev} 提交消息", proc.stdout if proc else "")], COMMIT_PATTERNS)
        if found:
            return deny_text(found, target, REUSE_FIX)
    return None


def judge_git(args, cmd, ctx):
    repo_dir, k = git_target(args, ctx)
    if k >= len(args) or args[k].literal() != "commit":
        return None
    commit_args = args[k + 1:]
    if any(w.flat() in ("-h", "--help") for w in commit_args):
        return None
    pairs, flags, _ = walk_options(commit_args, COMMIT_VALUE_SHORT, COMMIT_OPTIONAL_SHORT, COMMIT_VALUE_LONG)
    sources, reused = commit_sources(pairs, flags, cmd, ctx, repo_dir)
    found = first_attribution(sources, COMMIT_PATTERNS)
    if found is None and not reused:
        return None
    target = foreign_remote(repo_dir)
    if target is None:
        return None
    if found is not None:
        return deny_text(found, target, COMMIT_FIX)
    return judge_reused(reused, repo_dir, target, ctx)


def judge_gh(args, cmd, ctx, assigns):
    flats = [w.flat() for w in args]
    if len(flats) < 2 or flats[0] != "pr" or flats[1] not in GH_PR_VALUE_SHORT:
        return None
    if "-h" in flats or "--help" in flats:
        return None
    sub = flats[1]
    pairs, _, positionals = walk_options(args[2:], GH_PR_VALUE_SHORT[sub], set(), GH_PR_VALUE_LONG[sub])
    sources = [file_source(name, value, cmd, ctx, ctx.cwd) if name in ("-F", "--body-file")
               else (f"{name} 参数", word_text(value, ctx))
               for name, value in pairs if value is not None and name in PR_TEXT_OPTIONS]
    found = first_attribution(sources, PR_PATTERNS)
    if found is None:
        return None
    target = gh_target(pairs, positionals, assigns, ctx)
    return None if target is None else deny_text(found, target, PR_FIX)


def shell_c_script(args):
    """bash / sh / zsh -c '<脚本>' 的脚本文本（必须是字面量）；不是 -c 形式 → None。"""
    for k, word in enumerate(args[:-1]):
        if SHELL_C.fullmatch(word.flat()):
            return args[k + 1].literal()
    return None


def judge_inline_script(script, ctx):
    if script is None:
        return None
    try:
        nodes, _ = Lexer(script).parse_script(0, in_subst=False)
    except ParseError:
        return None   # 包进去的脚本解析不了：不猜，放行
    return judge_script(nodes, ctx)


def judge_command(cmd, ctx):
    flat = [w.flat() for w in cmd.words]
    assigns, k = command_index(flat)
    if k >= len(flat):
        return None
    name, args = flat[k].rsplit("/", 1)[-1], cmd.words[k + 1:]
    if name in SHELLS:
        return judge_inline_script(shell_c_script(args), ctx.fork())
    if name == "eval":
        texts = [w.literal() for w in args]
        return judge_inline_script(None if None in texts else " ".join(texts), ctx)
    if name == "git":
        return judge_git(args, cmd, ctx)
    if name == "gh":
        return judge_gh(args, cmd, ctx, assigns)
    return None


def judge_substitutions(cmd, ctx):
    """词里的 $( ) / <( ) 先于命令本身执行：包在替换里的 git commit 也要查。"""
    for word in cmd.words:
        for kind, value in word.parts:
            reason = judge_script(value, ctx.fork()) if kind in ("sub", "proc") else None
            if reason:
                return reason
    return None


# ---- 一条命令对后续命令的影响 ----

def is_toplevel_subst(word):
    """cd "$(git rev-parse --show-toplevel)"：bash_pitfall_guard 规则 4 推荐的锚定写法，留在同一个仓。"""
    if len(word.parts) != 1 or word.parts[0][0] != "sub":
        return False
    commands = [n for n in word.parts[0][1] if isinstance(n, Command)]
    return len(commands) == 1 and [w.flat() for w in commands[0].words] == ["git", "rev-parse", "--show-toplevel"]


def cd_target(args, ctx):
    """cd / pushd 之后的目录；cd - 或推断不了 → None。rev-parse 锚定写法沿用当前目录（同一个仓，remote 不变）。"""
    targets = [w for w in args if w.flat() == "-" or not w.flat().startswith("-")]
    if not targets:
        return ctx.home or None
    if is_toplevel_subst(targets[0]):
        return ctx.cwd
    return None if targets[0].flat() == "-" else word_path(targets[0], ctx, ctx.cwd)


def remember_assignments(words, ctx):
    """NAME=值：记下精确字面值（cd $NAME 用）和已知文本（-m "$NAME" 用）。"""
    for word in words:
        name, eq, _ = word.flat().partition("=")
        if eq and ASSIGN_NAME.fullmatch(name):
            value = word_suffix(word, len(name) + 1)
            ctx.variables[name] = (exact_text(value, ctx), word_text(value, ctx))


def record_writes(cmd, ctx):
    """> / >> 写过的文件：记下写入的已知内容，之后读这个文件就用它，不再信磁盘上的旧内容。"""
    for op, target, fd in cmd.redirects:
        path = word_path(target, ctx, ctx.cwd) if op in OUTPUT_REDIRECTS else None
        if path is None:
            continue
        written = command_stdout(cmd, ctx) if stdout_redirect(op, fd) else ""
        prior = file_text(path, ctx) if op in (">>", "&>>") else ""
        ctx.written[path] = prior + written


def moves_head(args, ctx):
    _, k = git_target(args, ctx)
    return k < len(args) and args[k].literal() in HEAD_MOVERS


def record_effects(cmd, ctx):
    """一条命令判完后对后续命令的影响：写过的文件 / cd / 赋值 / 动了 HEAD / 改过的路径。"""
    record_writes(cmd, ctx)
    name, args = command_name(cmd)
    if not name:
        remember_assignments(cmd.words, ctx)
        return
    if name in ("cd", "pushd"):
        ctx.cwd = cd_target(args, ctx)
    elif name == "popd":
        ctx.cwd = None
    elif name == "export":
        remember_assignments(args, ctx)
    elif name == "git" and moves_head(args, ctx):
        ctx.head_moved = True
    if name not in READ_ONLY:
        ctx.touched.update(p for p in (word_path(w, ctx, ctx.cwd) for w in args) if p)


def judge_script(nodes, ctx):
    """逐条判定，返回第一个拦截原因；每条判完再把它对后续命令的影响记进 ctx。"""
    for node in nodes:
        if node == "(":
            ctx.group_cwds.append(ctx.cwd)
            continue
        if node == ")":
            ctx.cwd = ctx.group_cwds.pop()
            continue
        reason = judge_substitutions(node, ctx) or judge_command(node, ctx)
        if reason:
            return reason
        record_effects(node, ctx)
    return None


def main():
    payload = json.loads(sys.stdin.read())
    command = payload.get("tool_input", {}).get("command") or ""
    cwd = payload.get("cwd") or os.getcwd()
    ctx = Context(cwd if os.path.isdir(cwd) else None, os.environ.get("HOME", ""))
    try:
        nodes, _ = Lexer(command).parse_script(0, in_subst=False)
    except ParseError:
        return   # 引号 / 括号不平衡：shell 自己也会报错，不猜，放行
    reason = judge_script(nodes, ctx)
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))


if __name__ == "__main__":
    main()
