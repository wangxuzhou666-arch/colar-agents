#!/usr/bin/env bash
# subagent_context_cap.sh 的判别力自证（每条规则都有 must-fire 与 must-not-fire）：
#   S 组 作用域：主 loop（无 agent_id）900K 也零输出 · tool_input 里含 "agent_id" 字样的主 loop 也零输出 ·
#         同一份 900K 换成 subagent 必拦 · agent_id 形状不对 fail-open · 非 PreToolUse 事件不管
#   C 组 阈值与口径：100K / 349,999 静默 · 350,000 / 360K / 399,999 警告不拦 · 恰好 400,000（三个字段少加
#         任何一个都掉到线下）/ 410K 拦 · 尾部 <synthetic> 跳过 · 最后一条 usage 在 256KB 窗口外 ·
#         compact 后回落只认最后一条 · workflow 子目录 · output_tokens 不计入
#   E 组 环境变量阈值：SUBAGENT_CTX_HARD / SUBAGENT_CTX_SOFT 生效 · 非法值回落默认
#   W 组 410K 收尾白名单必须放行（并注入 HARD STOP 提醒）；B 组 410K 白名单之外必须拦
#   F 组 fail-open：transcript 不存在 · stdin 损坏 / 为空 · 全坏行 · 还没有 usage · 判定器缺失 ·
#         判定器以 python 自己的 2 退出不算拦 / 以专属 10 退出才翻成 exit 2
#   L 组 日志：拦 / 警告 / skip 各记一行，普通放行不记
#   P 组 与 subagent_resume_guard 对拍：同一份 fixture，两个 hook 在 400K 线上的判定必须一致（口径防漂移）
#   T 组 耗时（宽松兜底 1000ms；目标 < 100ms，见输出里的实测值）
#
# 跑法：bash scripts/hooks/tests/test_subagent_context_cap.sh
# 变异验证：GUARD=<改坏判定的 .sh 副本，同目录放改坏的 .py> bash 本脚本 → 对应用例必须转红。
#   2026-10-26 已验 23 个变异全部被杀：硬线 < 改 <= · 软线 < 改 <= · 漏加 cache_creation · 漏加 input_tokens ·
#   把 output_tokens 算进去 · 不跳过 synthetic · 只读一个窗口 · 不进 workflow 子目录 · 只检查第一个分段 ·
#   双引号里放过 $ · 管道不拦 · diff 不要求 --stat · git -c 当 -C 跳过取值 · add -p 不拦 · heredoc 定界符不要求引号 ·
#   去掉报告工具放行 · 不看 agent_id 形状 · 非 PreToolUse 也管 · 环境变量不生效 · 普通放行也记日志 ·
#   transcript 缺失时拦 · 包装把 python 的 2 也当拦截 · 包装不翻 10。
# 隔离：fixture 全在 mktemp 目录；日志经 SUBAGENT_CTX_CAP_STATE_DIR / SUBAGENT_RESUME_GUARD_STATE_DIR 指进临时目录。
# 写法上的注意：判断退出码一律不走管道（管道后取 $? 既脆也会被 bash_pitfall_guard 拦）。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
GUARD=${GUARD:-$HERE/../subagent_context_cap.sh}
RESUME_GUARD=$HERE/../subagent_resume_guard.sh
pass=0
fail=0

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
STATE="$TMP/state"
export SUBAGENT_CTX_CAP_STATE_DIR="$STATE"
export SUBAGENT_RESUME_GUARD_STATE_DIR="$TMP/resume-state"
unset SUBAGENT_CTX_SOFT SUBAGENT_CTX_HARD

SID=11111111-2222-4333-8444-555555555555
PROJ="$TMP/projects/-Users-test"
SUB="$PROJ/$SID/subagents"
TP="$PROJ/$SID.jsonl"
mkdir -p "$SUB/workflows/wf_0000aaaa-bbb"
: > "$TP"

# ---- fixture：一份 subagent transcript，参数逐条描述记录 ----
#   u:输入:缓存读:缓存写          → 一条带 usage 的 assistant 记录（output_tokens=7）
#   uo:输入:缓存读:缓存写:输出    → 同上但 output_tokens 自定
#   syn                           → <synthetic> 零 usage 记录
#   synu                          → <synthetic> 但 usage 非零（判别 model 名这道防线；真实数据里两道防线重合）
#   big:字节数                    → 一条超大 tool_result（user 记录，不含 usage）
#   user                          → 一条普通 user 记录（不含 usage）
#   junk                          → 一行截断的坏 JSON
mk() { # $1 文件路径 · 其余参数同上
  python3 -I - "$@" <<'PY'
import json, sys
path, specs = sys.argv[1], sys.argv[2:]
out = []
def asst(i, cr, cc, o, model="claude-opus-5-5"):
    return json.dumps({"type": "assistant", "isSidechain": True, "message": {
        "model": model, "role": "assistant", "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": i, "cache_read_input_tokens": cr,
                  "cache_creation_input_tokens": cc, "output_tokens": o}}})
for spec in specs:
    kind, _, rest = spec.partition(":")
    if kind == "u":
        i, cr, cc = (int(x) for x in rest.split(":"))
        out.append(asst(i, cr, cc, 7))
    elif kind == "uo":
        i, cr, cc, o = (int(x) for x in rest.split(":"))
        out.append(asst(i, cr, cc, o))
    elif kind == "syn":
        out.append(asst(0, 0, 0, 0, model="<synthetic>"))
    elif kind == "synu":
        out.append(asst(5, 0, 0, 0, model="<synthetic>"))
    elif kind == "big":
        out.append(json.dumps({"type": "user", "isSidechain": True, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_x", "content": "x" * int(rest)}]}}))
    elif kind == "user":
        out.append(json.dumps({"type": "user", "isSidechain": True, "message": {"role": "user", "content": "go"}}))
    elif kind == "junk":
        out.append("{\"type\": \"assistant\", \"message\": {\"usage\": {\"input_tok")
with open(path, "w") as f:
    f.write("\n".join(out) + "\n")
PY
}

# ---- payload：2026-10-26 探针实测的 PreToolUse 形状 ----
payload() { # $1 agent_id（空 = 主 loop）· $2 tool_name · [$3 Bash 命令 / Write 正文] · [$4 hook_event_name]
  AID="$1" TOOL="$2" CMD="${3-}" EVENT="${4:-PreToolUse}" TPATH="$TP" SESSION="$SID" python3 -I -c 'import json,os,sys
e = os.environ
d = {"session_id": e["SESSION"], "transcript_path": e["TPATH"], "cwd": "/Users/colar",
     "scratchpad_dir": "/private/tmp/x/scratchpad", "prompt_id": "p-1", "permission_mode": "auto",
     "hook_event_name": e["EVENT"], "tool_name": e["TOOL"], "tool_use_id": "toolu_test"}
if e["TOOL"] == "Bash":
    d["tool_input"] = {"command": e["CMD"], "description": "test"}
elif e["TOOL"] == "Write":
    d["tool_input"] = {"file_path": "/tmp/x.py", "content": e["CMD"]}
else:
    d["tool_input"] = {"file_path": "/tmp/x.py"}
if e["AID"]:
    d["agent_id"] = e["AID"]
    d["agent_type"] = "Senior Developer"
    d["effort"] = {"level": "high"}
sys.stdout.write(json.dumps(d))' > "$TMP/p.json"
}

raw_payload() { printf '%s' "$1" > "$TMP/p.json"; }

# ---- 运行与断言（stdout / stderr 分开收，$? 直取 guard 自己的退出码）----
run_guard() { # 结果放进 RC / OUT / ERR
  OUT=$(bash "$GUARD" < "$TMP/p.json" 2> "$TMP/err")
  RC=$?
  ERR=$(< "$TMP/err")
}

ctx_text() { # 从 stdout JSON 取 additionalContext；不是合法 JSON 就输出空
  OUTJSON="$OUT" python3 -I -c 'import json,os,sys
try:
    h = json.loads(os.environ["OUTJSON"])["hookSpecificOutput"]
except (ValueError, KeyError, TypeError):  # 不是合法 hook JSON → 输出空，由调用方断言失败
    sys.exit(0)
if isinstance(h, dict) and h.get("hookEventName") == "PreToolUse":
    sys.stdout.write(str(h.get("additionalContext", "")))'
}

has_all() { # $1 文本 · 其余：必含片段
  local text=$1 frag
  shift
  for frag in "$@"; do
    case "$text" in *"$frag"*) : ;; *) return 1 ;; esac
  done
  return 0
}

report() { # $1 ok(0/1) · $2 种类 · $3 标签 · $4 期待说明
  if [ "$1" -eq 1 ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[$2] $3"
    echo "   want: $4"
    echo "   got: exit=$RC stdout=${OUT:-<空>} stderr=${ERR:-<空>}"
  fi
}

assert_silent() { # $1 标签 —— exit 0 且 stdout / stderr 全空
  run_guard
  local ok=0
  [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [ -z "$ERR" ] && ok=1
  report "$ok" silent "$1" "exit 0 + 零输出"
}

assert_warn() { # $1 标签 · 其余：additionalContext 必含片段
  local label=$1 ok=0 text
  shift
  run_guard
  text=$(ctx_text)
  if [ "$RC" -eq 0 ] && [ -z "$ERR" ] && has_all "$text" "wrap up now" "handoff report" "forbids git writes" "$@" \
     && ! has_all "$text" "HARD STOP"; then
    ok=1
  fi
  report "$ok" warn "$label" "exit 0 + additionalContext 软线警告，含 $*"
}

assert_block() { # $1 标签 · 其余：stderr 必含片段
  local label=$1 ok=0
  shift
  run_guard
  if [ "$RC" -eq 2 ] && [ -z "$OUT" ] && has_all "$ERR" "HARD STOP" "END YOUR TURN" "uncommitted state" "forbids git writes" "$@"; then
    ok=1
  fi
  report "$ok" block "$label" "exit 2 + stderr HARD STOP，含 $*"
}

assert_winddown() { # $1 标签 —— 白名单放行：exit 0、无 stderr、additionalContext 带 HARD STOP 提醒
  local ok=0 text
  run_guard
  text=$(ctx_text)
  if [ "$RC" -eq 0 ] && [ -z "$ERR" ] && has_all "$text" "HARD STOP" "END YOUR TURN"; then
    ok=1
  fi
  report "$ok" wind-down "$1" "exit 0 + additionalContext HARD STOP 提醒"
}

log_lines() { if [ -f "$STATE/debug.jsonl" ]; then wc -l < "$STATE/debug.jsonl" | tr -d ' '; else echo 0; fi; }

assert_logged() { # $1 标签 · $2 之前行数 · $3 decision · [$4 reason] —— 恰好新增一行且字段对得上
  local now ok=0
  now=$(log_lines)
  if [ "$now" -eq $(($2 + 1)) ] && DEC="$3" REASON="${4-}" LOG="$STATE/debug.jsonl" python3 -I -c 'import json,os,sys
last = json.loads(open(os.environ["LOG"]).read().splitlines()[-1])
ok = last.get("decision") == os.environ["DEC"] and last.get("ts")
if os.environ["REASON"]:
    ok = ok and last.get("reason") == os.environ["REASON"]
sys.exit(0 if ok else 1)'; then
    ok=1
  fi
  if [ "$ok" -eq 1 ]; then pass=$((pass + 1)); else
    fail=$((fail + 1)); echo "FAIL[log] $1：debug.jsonl 行数 $2 → ${now}（want +1，decision=$3 ${4-}）"
    [ -f "$STATE/debug.jsonl" ] && tail -n 1 "$STATE/debug.jsonl"
  fi
}

assert_not_logged() { # $1 标签 · $2 之前行数
  if [ "$(log_lines)" -eq "$2" ]; then pass=$((pass + 1)); else
    fail=$((fail + 1)); echo "FAIL[log] $1：普通放行不该写 debug.jsonl，却写了"; fi
}

# ---- fixtures（agentId 形状同 Claude Code：a + 16 位 hex，可带「标签-」前缀）----
A_100=a0000000000000001     # 100K
A_349=a0000000000000002     # 349,999
A_350=a0000000000000003     # 恰好 350,000：3 + 339,997 + 10,000
A_360=a0000000000000004     # 360K
A_399=a0000000000000005     # 399,999
A_400=a0000000000000006     # 恰好 400,000：5 + 389,995 + 10,000 —— 三个字段少加任何一个都会掉到线下
A_410=a0000000000000007     # 410K
A_900=a0000000000000008     # 900K
A_SYN=a0000000000000009     # 410K 之后跟一条 <synthetic> 零 usage
A_BIG=a000000000000000a     # 410K 之后跟一条 300KB tool_result（落在 256KB 首读窗口之外）
A_COMPACT=a000000000000000b # 先 600K、compact 后回落到 120K
A_WF=aworker-00000000000000c5  # workflow 子目录 + 带标签前缀的 id，410K
A_OUT=a000000000000000d     # 上下文 399,000 + output_tokens 50,000（output 不计入 → 只警告）
A_250=a000000000000000e     # 250K（E 组）
A_150=a000000000000000f     # 150K（E 组）
A_JUNK=a0000000000000010    # 全是坏行
A_NOUSE=a0000000000000011   # 只有 user 记录，还没有 usage
A_NOFILE=a00000000000000ff  # 盘上不存在
A_SYNU=a0000000000000012    # 410K 之后跟一条 usage 非零的 <synthetic>

mk "$SUB/agent-$A_100.jsonl"   u:2:99998:0
mk "$SUB/agent-$A_349.jsonl"   u:2:339997:10000
mk "$SUB/agent-$A_350.jsonl"   u:3:339997:10000
mk "$SUB/agent-$A_360.jsonl"   u:2:350000:9998
mk "$SUB/agent-$A_399.jsonl"   u:2:389997:10000
mk "$SUB/agent-$A_400.jsonl"   u:3:150000:2000 u:5:389995:10000
mk "$SUB/agent-$A_410.jsonl"   u:2:400000:9998
mk "$SUB/agent-$A_900.jsonl"   u:2:890000:9998
mk "$SUB/agent-$A_SYN.jsonl"   u:2:400000:9998 syn
mk "$SUB/agent-$A_BIG.jsonl"   u:2:400000:9998 big:307200
mk "$SUB/agent-$A_COMPACT.jsonl" u:2:590000:10000 u:2:110000:10000
mk "$SUB/workflows/wf_0000aaaa-bbb/agent-$A_WF.jsonl" u:2:410000:0
mk "$SUB/agent-$A_OUT.jsonl"   uo:2:389998:9000:50000
mk "$SUB/agent-$A_250.jsonl"   u:2:250000:0
mk "$SUB/agent-$A_150.jsonl"   u:2:150000:0
mk "$SUB/agent-$A_JUNK.jsonl"  junk junk junk
mk "$SUB/agent-$A_NOUSE.jsonl" user user
mk "$SUB/agent-$A_SYNU.jsonl"  u:2:400000:9998 synu

# ============ S 组：只管 subagent ============

payload "" Read
assert_silent "S1 主 loop（无 agent_id）不管多大都零输出"

payload "" Write 'd = data.get("agent_id")  # 正文里出现 "agent_id" 字样'
assert_silent "S2a 主 loop 的 Write 正文含 \"agent_id\" 字样仍零输出"
# 字符串值里的引号会被转义，过不了预筛；真能过预筛的是 tool_input 里有个叫 agent_id 的键（MCP 工具参数）
raw_payload "{\"session_id\":\"$SID\",\"transcript_path\":\"$TP\",\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"mcp__x__lookup\",\"tool_input\":{\"agent_id\":\"$A_900\"}}"
assert_silent "S2b 主 loop 的 tool_input 里有 agent_id 键（过了 bash 预筛进 python）：只认顶层字段，零输出"

payload "$A_900" Read
assert_block "S3 同样 900K 换成 subagent 必拦" "~900K"

payload "../../../etc/passwd" Read
before=$(log_lines)
assert_silent "S4 agent_id 形状不对 → fail-open"
assert_logged "S4 log" "$before" skip bad-agent-id

payload "$A_900" Read "" PostToolUse
assert_silent "S5 非 PreToolUse 事件不归本 hook 管"

# ============ C 组：阈值与口径 ============

payload "$A_100" Read;  assert_silent "C1 100K 静默放行"
payload "$A_349" Edit;  assert_silent "C2 349,999 差 1 到软线，静默放行"
payload "$A_350" Read;  assert_warn "C3 恰好 350,000 到软线即警告" "Context ≥350K" "now ~350K" "Hard stop at 400K"
payload "$A_360" Bash "npm test"
assert_warn "C4 360K 警告且不拦（任何工具）" "now ~360K"
payload "$A_399" Edit;  assert_warn "C5 399,999 差 1 到硬线：只警告不拦" "now ~400K"
payload "$A_400" Edit;  assert_block "C6 恰好 400,000 到硬线即拦" "~400K"
payload "$A_410" Read;  assert_block "C7a 410K Read 拦" "~410K"
payload "$A_410" Edit;  assert_block "C7b 410K Edit 拦"
payload "$A_410" Agent; assert_block "C7c 410K 再派 Agent 也拦"
payload "$A_410" SendMessage; assert_block "C7d 410K SendMessage 拦"
payload "$A_SYN" Read;  assert_block "C8 尾部 <synthetic> 零 usage 要跳过、按上一条真实读数判" "~410K"
payload "$A_SYNU" Read; assert_block "C8b usage 非零的 <synthetic> 也要按 model 名跳过" "~410K"
payload "$A_BIG" Read;  assert_block "C9 最后一条 usage 在 256KB 窗口外，放大窗口后仍要读到" "~410K"
payload "$A_COMPACT" Read; assert_silent "C10 compact 后回落到 120K：只认最后一条，放行"
payload "$A_WF" Read;   assert_block "C11 workflow 子目录里的 agent 也要找到" "~410K"
payload "$A_OUT" Read;  assert_warn "C12 output_tokens 不计入上下文（399K + 50K output 只警告）" "now ~399K"

# ============ E 组：环境变量阈值 ============

payload "$A_250" Read
SUBAGENT_CTX_HARD=200000 assert_block "E1 SUBAGENT_CTX_HARD=200000 → 250K 即拦" "≥200K"
payload "$A_150" Read
SUBAGENT_CTX_SOFT=100000 assert_warn "E2 SUBAGENT_CTX_SOFT=100000 → 150K 即警告" "Context ≥100K"
payload "$A_250" Read
assert_silent "E3 默认阈值下 250K 静默（E1 的对照）"
payload "$A_360" Read
before=$(log_lines)
SUBAGENT_CTX_HARD=abc assert_warn "E4 SUBAGENT_CTX_HARD 非法 → 回落默认 400K（360K 只警告）" "Hard stop at 400K"
python3 -I -c 'import json,sys
lines = [json.loads(l) for l in open(sys.argv[1]).read().splitlines()[int(sys.argv[2]):]]
sys.exit(0 if any(l.get("decision") == "config" and l.get("var") == "SUBAGENT_CTX_HARD" for l in lines) else 1)' \
  "$STATE/debug.jsonl" "$before"
if [ $? -eq 0 ]; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL[log] E4 非法阈值没记 config 日志"; fi
payload "$A_410" Read
SUBAGENT_CTX_HARD=abc assert_block "E5 SUBAGENT_CTX_HARD 非法 → 回落默认后 410K 照拦"

# ============ W 组：410K 收尾白名单必须放行 ============

HEREDOC_COMMIT="git commit -m \"\$(cat <<'EOF'
wip(hooks): partial context cap

Co-Authored-By: Claude <noreply@anthropic.com>
EOF
)\""

w() { payload "$A_410" Bash "$1"; assert_winddown "W $1"; }
w "git status"
w "git status --short"
w "git diff --stat"
w "git --no-pager diff --stat HEAD"
w "git add src/a.py 'docs/b c.md'"
w "git commit -m 'wip: partial, see handoff'"
w "$HEREDOC_COMMIT"
w "git stash push -m 'wip before handoff'"
w "git stash"
w "git -C /Users/test/repo add . && git -C /Users/test/repo commit -m 'wip'"
w "cd /Users/test/repo && git add -A && git commit -m \"wip: half done\""
w "git commit -m 'wip' 2>&1"
w "git add a.py
git commit -m 'wip'"
payload "$A_410" SubagentHandback; assert_winddown "W10 SubagentHandback（交接报告的出口）必须放行"
payload "$A_410" StructuredOutput; assert_winddown "W11 StructuredOutput 必须放行"

# ============ B 组：410K 白名单之外必须拦 ============

b() { payload "$A_410" Bash "$1"; assert_block "B $1"; }
b "git commit && rm -rf x"
b "git status; ls"
b "git status | head"
b "git commit -m \"\$(rm -rf x)\""
b "git commit -m \`id\`"
b "git commit -m \"\$(cat <<EOF
msg \$(rm -rf x)
EOF
)\""
b "$HEREDOC_COMMIT; rm -rf x"
b "git commit -m \"\$(cat <<'EOF'
msg
  EOF
)\""
b "git diff"
b "git diff --stat --output=/tmp/x"
b "git push"
b "git -c core.pager=sh status"
b "git add -p"
b "git commit -pm 'x'"
b "git stash pop"
b "git reset --hard"
b "echo hi"
b "git status > /tmp/x"
b "GIT_EXTERNAL_DIFF=x git diff --stat"
b "git commit -m x || rm x"
b "git commit -m x & rm x"
b "git commit -m \"\$HOME\""
b "bash -c 'git status'"
b "cd /repo && npm test"
b "(git status)"
payload "$A_410" Bash "";   assert_block "B 空命令"
raw_payload "{\"session_id\":\"$SID\",\"transcript_path\":\"$TP\",\"agent_id\":\"$A_410\",\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{}}"
assert_block "B Bash 缺 command 字段"

# ============ F 组：fail-open ============

payload "$A_NOFILE" Read
before=$(log_lines)
assert_silent "F1 transcript 不存在 → 放行"
assert_logged "F1 log" "$before" skip no-transcript

raw_payload "{\"agent_id\": \"$A_410\", \"tool_name\": \"Read\", "
before=$(log_lines)
assert_silent "F2 stdin JSON 损坏 → 放行"
assert_logged "F2 log" "$before" skip bad-stdin

raw_payload ""
assert_silent "F3 stdin 为空 → 放行"

payload "$A_JUNK" Read;  assert_silent "F4 transcript 全是坏行 → 放行"
payload "$A_NOUSE" Read; assert_silent "F5 刚起的 agent 还没有 usage → 放行"

# 判定器内部异常（transcript 读不了）→ 顶层 handler 放行，并把 traceback 记进日志
A_NOPERM=a0000000000000013
mk "$SUB/agent-$A_NOPERM.jsonl" u:2:400000:9998
chmod 000 "$SUB/agent-$A_NOPERM.jsonl"
payload "$A_NOPERM" Read
before=$(log_lines)
assert_silent "F5b 判定器内部异常（410K 但 transcript 无读权限）→ fail-open 放行"
assert_logged "F5b log" "$before" skip internal-error
chmod 644 "$SUB/agent-$A_NOPERM.jsonl"

# 判定器缺失 / python 自己以 2 退出 —— 都不能被翻成拦截；只有专属 10 才翻成 exit 2
FAKE="$TMP/fake-hooks"
mkdir -p "$FAKE"
cp "$GUARD" "$FAKE/subagent_context_cap.sh"
payload "$A_410" Read
OUT=$(bash "$FAKE/subagent_context_cap.sh" < "$TMP/p.json" 2> "$TMP/err"); RC=$?; ERR=$(< "$TMP/err")
report "$([ "$RC" -eq 0 ] && echo 1 || echo 0)" fail-open "F6 判定器 .py 缺失 → 放行" "exit 0"
printf 'import sys\nsys.exit(2)\n' > "$FAKE/subagent_context_cap.py"
OUT=$(bash "$FAKE/subagent_context_cap.sh" < "$TMP/p.json" 2> "$TMP/err"); RC=$?; ERR=$(< "$TMP/err")
report "$([ "$RC" -eq 0 ] && echo 1 || echo 0)" fail-open "F7 判定器以 python 自己的 2 退出 → 不算拦" "exit 0"
printf 'import sys\nraise RuntimeError("boom")\n' > "$FAKE/subagent_context_cap.py"
OUT=$(bash "$FAKE/subagent_context_cap.sh" < "$TMP/p.json" 2> "$TMP/err"); RC=$?; ERR=$(< "$TMP/err")
report "$([ "$RC" -eq 0 ] && echo 1 || echo 0)" fail-open "F8 判定器崩溃 → 放行" "exit 0"
printf 'import sys\nsys.exit(10)\n' > "$FAKE/subagent_context_cap.py"
OUT=$(bash "$FAKE/subagent_context_cap.sh" < "$TMP/p.json" 2> "$TMP/err"); RC=$?; ERR=$(< "$TMP/err")
report "$([ "$RC" -eq 2 ] && echo 1 || echo 0)" mapping "F9 判定器以专属 10 退出 → 翻成 exit 2" "exit 2"

# ============ L 组：日志 ============

payload "$A_410" Read;  before=$(log_lines); run_guard; assert_logged "L1 拦截记 block" "$before" block
payload "$A_360" Read;  before=$(log_lines); run_guard; assert_logged "L2 警告记 warn" "$before" warn
payload "$A_410" Bash "git status"; before=$(log_lines); run_guard; assert_logged "L3 白名单放行记 wind-down" "$before" wind-down
payload "$A_100" Read;  before=$(log_lines); run_guard; assert_not_logged "L4 线下普通放行不记" "$before"
payload "" Read;        before=$(log_lines); run_guard; assert_not_logged "L5 主 loop 不记" "$before"

# ============ P 组：与 subagent_resume_guard 对拍口径 ============
# resume guard 以 SendMessage(to=<agent>) 测同一份 transcript；它的线是 400K。两边 block 与否必须一致。
parity() { # $1 标签 · $2 agent_id
  local cap_block=0 resume_block=0
  payload "$2" Read
  run_guard
  [ "$RC" -eq 2 ] && cap_block=1
  TO="$2" TPATH="$TP" SESSION="$SID" python3 -I -c 'import json,os,sys
sys.stdout.write(json.dumps({"session_id": os.environ["SESSION"], "transcript_path": os.environ["TPATH"],
  "hook_event_name": "PreToolUse", "tool_name": "SendMessage",
  "tool_input": {"to": os.environ["TO"], "summary": "t", "message": "继续干"}}))' > "$TMP/p2.json"
  bash "$RESUME_GUARD" < "$TMP/p2.json" > /dev/null 2>&1
  [ $? -eq 2 ] && resume_block=1
  if [ "$cap_block" -eq "$resume_block" ]; then pass=$((pass + 1)); else
    fail=$((fail + 1)); echo "FAIL[parity] $1：context_cap block=$cap_block / resume_guard block=$resume_block"; fi
}
parity "P1 恰好 400,000" "$A_400"
parity "P2 399,999" "$A_399"
parity "P3 synthetic 尾巴" "$A_SYN"
parity "P4 usage 在 256KB 窗口外" "$A_BIG"
parity "P5 compact 回落" "$A_COMPACT"
parity "P6 workflow 子目录" "$A_WF"

# ============ T 组：耗时 ============
timing() { # $1 标签 —— 跑 10 次取平均毫秒，结果放进 MS
  local t0 t1 i
  t0=${EPOCHREALTIME/./}  # bash ≥ 5：微秒时间戳
  for i in 1 2 3 4 5 6 7 8 9 10; do bash "$GUARD" < "$TMP/p.json" > /dev/null 2>&1; done
  t1=${EPOCHREALTIME/./}
  MS=$(( (t1 - t0) / 10000 ))
  if [ "$MS" -lt 1000 ]; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL[time] $1：${MS}ms"; fi
  echo "   T $1：平均 ${MS}ms/次（目标 < 100ms）"
}
payload "" Read;        timing "主 loop（bash 预筛直接放行）"
payload "$A_100" Read;  timing "subagent 线下"
payload "$A_BIG" Read;  timing "subagent 410K + 300KB 尾巴（放大窗口）"

echo "PASS $pass / FAIL $fail"
[ "$fail" -eq 0 ]
