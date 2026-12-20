#!/usr/bin/env bash
# agent_model_guard.sh 的判别力自证：
#   D 组（必须拦：exit 2，stderr 钉到 subagent_type 与改法）：general-purpose 不写 model · 不写 subagent_type 也不写 model ·
#         Senior Developer 的 model 是空串 · model 纯空白 · model 是 JSON null · Plan（只读但不在免检集合）·
#         子 agent 里发起（stdin 带 agent_id）
#   A 组（必须放行：exit 0 且零输出）：model=opus · model=sonnet（任何显式值都放行，不是只认 opus）·
#         免检五类不写 model（Explore · fork · web-fetch · claude-code-guide · statusline-setup）·
#         非 Agent 工具（tool_input 故意做成会被拦的形状）·
#         stdin 坏掉（截断 JSON / 空 / 顶层是数组 / tool_input 是字符串 / subagent_type 是数组 / 非 UTF-8 字节）——
#         零输出顺带证明没崩（崩了会有 traceback）
#   F 组：PATH 里没有 python3 → 放行（exit 0；shell 的 command not found 不算拦截）
#
# 跑法：bash scripts/hooks/tests/test_agent_model_guard.sh
# 变异验证：GUARD=<改坏一条判定的副本> bash 本脚本 → 对应用例必须转红，否则该用例没有判别力。
#   2026-12-19 已验 23 个变异全部被杀，且每个转红的正是守那条规则的用例（22 个用例每个至少被一个变异单独点名）：
#   删掉拦截（判定器恒返回 0）· 不写 subagent_type 当放行 · 只看 model 键在不在 · 去掉 strip ·
#   null 按「键在不在」算显式 · 只认 opus · 不看 model（非免检一律拦）· 免检集合逐个删掉五类（5 个）· 免检集合加 Plan ·
#   subagent 里发起的放行 · 不看 tool_name · bash 把任何非零码都翻成 exit 2 · bash 透传判定器原码 ·
#   删掉 JSON 解析的 except · except 收窄成 JSONDecodeError（只有 A14 转红）·
#   删掉三道形状检查（顶层数组 / tool_input / subagent_type 各一个）· 拦截文案丢了改法那行。
#
# 写法上的注意：判断退出码一律不走管道（管道后取 $? 既脆也会被 bash_pitfall_guard 拦）。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
GUARD=${GUARD:-$HERE/../agent_model_guard.sh}
BASH_BIN=$(command -v bash)
pass=0
fail=0

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# ---- payload：Agent 工具调用的 hook stdin 形状 ----
#   $1 tool_name · $2 subagent_type（-- 表示不带这个键）· $3 model（-- 表示不带键，null 表示 JSON null）·
#   [$4 发起方 agent_id，空 = 主 loop]
payload() {
  TOOL="$1" STYPE="$2" MODEL="$3" CALLER="${4-}" python3 -I -c 'import json, os, sys
tool_input = {"description": "test", "prompt": "do the thing"}
if os.environ["STYPE"] != "--":
    tool_input["subagent_type"] = os.environ["STYPE"]
if os.environ["MODEL"] == "null":
    tool_input["model"] = None
elif os.environ["MODEL"] != "--":
    tool_input["model"] = os.environ["MODEL"]
d = {"session_id": "11111111-2222-4333-8444-555555555555", "transcript_path": "/nonexistent/s.jsonl",
     "cwd": "/Users/colar", "permission_mode": "default", "hook_event_name": "PreToolUse",
     "tool_name": os.environ["TOOL"], "tool_input": tool_input, "tool_use_id": "toolu_test"}
if os.environ["CALLER"]:
    d["agent_id"] = os.environ["CALLER"]
    d["agent_type"] = "general-purpose"
sys.stdout.write(json.dumps(d))' > "$TMP/p.json"
}

raw_payload() { printf '%s' "$1" > "$TMP/p.json"; }

# ---- 断言（guard 读文件而非管道，$? 直取 guard 自己的退出码）----
assert_block() { # $1 标签 · 其余参数：stderr 必含片段（钉到具体 subagent_type 与改法，防「被别的判定顺手拦下」冒充通过）
  local label=$1 out rc ok=1 frag
  shift
  out=$(bash "$GUARD" < "$TMP/p.json" 2>&1)
  rc=$?
  [ "$rc" -eq 2 ] || ok=0
  for frag in "$@"; do
    case "$out" in *"$frag"*) : ;; *) ok=0 ;; esac
  done
  if [ "$ok" -eq 1 ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[block] $label"
    echo "   exit: $rc (want 2) / 期待片段: $*"
    echo "   got: ${out:-<空输出=放行>}"
  fi
}

assert_allow() { # $1 标签
  local out rc
  out=$(bash "$GUARD" < "$TMP/p.json" 2>&1)
  rc=$?
  if [ "$rc" -eq 0 ] && [ -z "$out" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[allow] $1"
    echo "   exit: $rc (want 0，且零输出)"
    echo "   got: ${out:-<空>}"
  fi
}

# 改法三要素：补 model、落实类写 opus、免检类型。每条拦截都必须带齐
HOW=("没有显式写 model" "model: opus" "fork" "Explore · web-fetch · claude-code-guide · statusline-setup")

# ============ D 组：必须拦 ============

payload Agent general-purpose --
assert_block "D1 general-purpose 不写 model" "subagent_type=general-purpose" "${HOW[@]}"

payload Agent -- --
assert_block "D2 不写 subagent_type（= general-purpose）也不写 model" "未写（即 general-purpose）" "${HOW[@]}"

payload Agent "Senior Developer" ""
assert_block "D3 Senior Developer 的 model 是空串" "subagent_type=Senior Developer" "${HOW[@]}"

payload Agent general-purpose "   "
assert_block "D4 model 纯空白算没写" "subagent_type=general-purpose"

payload Agent general-purpose null
assert_block "D5 model 是 JSON null 算没写" "subagent_type=general-purpose"

payload Agent Plan --
assert_block "D6 Plan 只读但不在免检集合" "subagent_type=Plan"

payload Agent general-purpose -- a0000000000000001
assert_block "D7 子 agent 里发起（stdin 带 agent_id）照样拦" "subagent_type=general-purpose"

# ============ A 组：必须放行 ============

payload Agent general-purpose opus
assert_allow "A1 model=opus"

payload Agent "Senior Developer" sonnet
assert_allow "A2 显式 model=sonnet 也放行（只逼选择，不逼选哪个）"

payload Agent Explore --
assert_allow "A3 Explore 不写 model（免检）"

payload Agent fork --
assert_allow "A4 fork 不写 model（永远继承父模型）"

payload Agent web-fetch --
assert_allow "A5 web-fetch 不写 model（免检）"

payload Agent claude-code-guide --
assert_allow "A6 claude-code-guide 不写 model（免检）"

payload Agent statusline-setup --
assert_allow "A7 statusline-setup 不写 model（免检）"

payload Bash general-purpose --
assert_allow "A8 不是 Agent 工具（tool_input 是会被拦的形状，matcher 配错时不误伤）"

raw_payload '{"tool_name": "Agent", "tool_input": {"subagent_type": "general-pur'
assert_allow "A9 stdin JSON 截断损坏"

raw_payload ''
assert_allow "A10 stdin 为空"

raw_payload '[{"tool_name": "Agent"}]'
assert_allow "A11 stdin 顶层是数组"

raw_payload '{"tool_name": "Agent", "tool_input": "general-purpose"}'
assert_allow "A12 tool_input 不是对象"

raw_payload '{"tool_name": "Agent", "tool_input": {"subagent_type": ["general-purpose"], "prompt": "x"}}'
assert_allow "A13 subagent_type 不是字符串"

# 钉死 UTF-8 locale：Python 的 UTF-8 mode 关着时 stdin 严格解码，非法字节走 UnicodeDecodeError 这条路
# （C / POSIX locale 会开 UTF-8 mode，改用 surrogateescape，那样只会走到 JSON 解析失败，测不到解码失败）
printf '\xff\xfe{"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}}' > "$TMP/p.json"
out=$(LC_ALL=en_US.UTF-8 bash "$GUARD" < "$TMP/p.json" 2>&1)
rc=$?
if [ "$rc" -eq 0 ] && [ -z "$out" ]; then
  pass=$((pass + 1))
else
  fail=$((fail + 1))
  echo "FAIL[allow] A14 stdin 开头是非 UTF-8 字节"
  echo "   exit: $rc (want 0，且零输出) / got: ${out:-<空>}"
fi

# ============ F 组：python3 缺失 ============
# PATH 只剩一个空目录：guard 里的 python3 找不到（127），必须放行。shell 会往 stderr 打 command not found，
# 那不算拦截（exit 0 时 Claude Code 不把 stderr 当拦截原因），所以这里只看退出码。
mkdir -p "$TMP/emptybin"
payload Agent general-purpose --
out=$(PATH="$TMP/emptybin" "$BASH_BIN" "$GUARD" < "$TMP/p.json" 2>&1)
rc=$?
if [ "$rc" -eq 0 ]; then
  pass=$((pass + 1))
else
  fail=$((fail + 1))
  echo "FAIL[fail-open] F1 PATH 里没有 python3 应放行"
  echo "   exit: $rc (want 0) / got: ${out:-<空>}"
fi

echo "PASS $pass / FAIL $fail"
[ "$fail" -eq 0 ]
