#!/usr/bin/env python3
"""agent_model_guard.sh 的判定器：派 subagent（Agent）或起 workflow（Workflow）都必须显式写 model。

stdin 是 PreToolUse 的整个 payload。退出码 / 输出：
  - 0 + 无输出      放行，包括看不懂的输入
  - 10 + stdout    拦截文案（.sh 转到 stderr 并翻成 hook 的 exit 2；专属码是为了不和 python 自己的 1 / 2 混淆）
规则、实测依据与已知边界见 agent_model_guard.sh 头部注释；JavaScript 的静态分析在 workflow_script.py。
"""
import glob
import json
import os
import sys

# fork 永远继承父模型；其余是只读查询 / 配置类，默认模型够用。Agent 与 Workflow 共用这一份
EXEMPT_TYPES = ("fork", "Explore", "web-fetch", "claude-code-guide", "statusline-setup")
EXEMPT_TEXT = "fork（永远继承父模型）与只读查询 / 配置类 " + " · ".join(EXEMPT_TYPES[1:])
BLOCK_EXIT = 10
MAX_LISTED = 12
SNIPPET_WIDTH = 100


# ---- Agent 工具 ----

def model_missing(model):
    """None、空串、纯空白算没写；其余任何值都算显式选择（只管有没有选，不管选了谁）。"""
    return model is None or (isinstance(model, str) and not model.strip())


def agent_block_message(tool_input):
    subagent_type = tool_input.get("subagent_type")
    if subagent_type is not None and not isinstance(subagent_type, str):
        return None  # 形状不认识：fail-open
    if subagent_type in EXEMPT_TYPES or not model_missing(tool_input.get("model")):
        return None
    return "\n".join((
        "agent-model-guard：本次 Agent 调用已拦截 —— subagent_type=%s，没有显式写 model。"
        % (subagent_type or "未写（即 general-purpose）"),
        "不写 model，subagent 会静默落到 agent 定义里的 model 或默认 subagent 模型，不是你挑的。",
        "改法：给这次调用加上 model 再重发 —— 落实 / 实现类的活写 model: opus（SOUL「模型分工」）；"
        "要别的模型就显式写出来，写了任何值都放行。",
        "免检（不写也放行）：%s。" % EXEMPT_TEXT))


# ---- Workflow 工具 ----

def read_script(path):
    """读不到返回 None（fail-open）。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def workflow_dirs(cwd):
    """已存 workflow 的查找顺序：从 cwd 往上到仓库根的每个 .claude/workflows，近的优先，最后是个人目录。"""
    dirs, here = [], cwd
    while here:
        dirs.append(os.path.join(here, ".claude", "workflows"))
        parent = os.path.dirname(here)
        here = None if parent == here or os.path.exists(os.path.join(here, ".git")) else parent
    personal = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return dirs + [os.path.join(personal, "workflows")]


def parse(source):
    """切不成词的脚本返回 None：括号、引号不配对，Claude Code 自己会拒绝启动。"""
    from workflow_script import Script, ScriptSyntaxError  # 只有 Workflow 用得到，Agent 那条路省掉这次加载
    try:
        return Script(source)
    except ScriptSyntaxError:
        return None


def find_saved(name, cwd):
    """名叫 name 的已存 workflow：[(路径, 源码)]，找不到是空。每个目录里先认文件名，再认 meta.name。"""
    for folder in workflow_dirs(cwd):
        path = os.path.join(folder, name + ".js")
        source = read_script(path)
        if source is not None:
            return [(path, source)]
        for path in sorted(glob.glob(os.path.join(glob.escape(folder), "*.js"))):
            source = read_script(path) or ""
            script = parse(source) if name in source else None
            if script and script.meta_name() == name:
                return [(path, source)]
    return []


def launched_scripts(tool_input, cwd):
    """这次调用会跑的脚本：[(出处, 源码)]。scriptPath 优先于另外两个；script 和 name 同时给时两份都查。"""
    script, name, script_path = (tool_input.get(key) for key in ("script", "name", "scriptPath"))
    if script_path:
        path = os.path.join(cwd, os.path.expanduser(script_path)) if isinstance(script_path, str) else ""
        source = read_script(path)
        return [] if source is None else [(path, source)]
    inline = [("内联 script", script)] if isinstance(script, str) else []
    return inline + (find_saved(name, cwd) if name and isinstance(name, str) else [])


def listed_calls(origin, source, lines):
    rows, lines = source.split("\n"), sorted(set(lines))
    listed = ["    第 %d 行：%s" % (line, " ".join(rows[line - 1].split())[:SNIPPET_WIDTH])
              for line in lines[:MAX_LISTED]]
    if len(lines) > MAX_LISTED:
        listed.append("    还有这些行：%s" % "、".join(map(str, lines[MAX_LISTED:])))
    return ["  " + origin] + listed


def workflow_block_message(tool_input, cwd):
    launched = [(origin, source, parse(source)) for origin, source in launched_scripts(tool_input, cwd)]
    children = {}  # 同一个子 workflow 起几次只查一遍；子 workflow 里不能再起，所以只往下看一层
    for _, _, script in launched:
        for ref in script.child_workflows() if script else ():
            children.update(launched_scripts(ref, cwd))
    launched += [(path + "（子 workflow）", source, parse(source)) for path, source in children.items()]

    listing = []
    for origin, source, script in launched:
        lines = script.unnamed_agents(EXEMPT_TYPES) if script else []
        listing += listed_calls(origin, source, lines) if lines else []
    if not listing:
        return None
    return "\n".join((
        "agent-model-guard：本次 Workflow 调用已拦截 —— 这些 agent() 没有显式写 model，或者看不出写没写：",
        *listing,
        "不写 model，这些 agent 会静默落到 agent 定义里的 model 或默认 subagent 模型，不是你挑的。",
        "改法：在上面每一处调用的 options 里直接写上 model 再重发（脚本在文件里就改文件），例如 "
        "agent(prompt, { label, model: 'opus' }) —— 落实 / 实现类的活写 opus（SOUL「模型分工」）；"
        "要别的模型就显式写出来，写了任何值都放行。",
        "看不出 = options 是函数参数或外面来的值、三元 / if 有一支没写、生成 options 的函数有一条路没 return、"
        "agent 被当成值传出去；同样在那次调用里补 model。"
        "meta.phases 里的 model 只是标签，不算。",
        "免检（不写也放行）：agentType 写明是 %s。" % EXEMPT_TEXT))


def main():
    try:
        payload = json.loads(sys.stdin.buffer.read())
    except ValueError:
        return 0  # stdin 为空或不是 JSON：fail-open
    if not isinstance(payload, dict) or not isinstance(payload.get("tool_input"), dict):
        return 0  # 形状不认识：fail-open
    tool_name, tool_input, cwd = (payload.get(key) for key in ("tool_name", "tool_input", "cwd"))
    if tool_name == "Agent":
        message = agent_block_message(tool_input)
    elif tool_name == "Workflow":
        message = workflow_block_message(tool_input, cwd if isinstance(cwd, str) else "")
    else:
        message = None
    if message is None:
        return 0
    # hook 进程可能没有 UTF-8 locale，点名的那行里也可能有被截断的 emoji；写不出去会变成崩溃 = 放行
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(message)
    return BLOCK_EXIT


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python3 -I 不把脚本目录放进 sys.path
    sys.exit(main())
