#!/usr/bin/env bash
# explore_read_nudge.sh 的判别力自证（只覆盖 context 读数与压缩边界）：
#   C 组（必须报 context-ceiling，读数对得上）：无压缩时 410,175 · 压缩后又涨到恰好 400,000
#   S 组（必须零输出）：手动 /compact 后还没有新调用 · 连读 6 个文件发生在压缩前
#   N 组（必须报 explore-nudge）：无压缩时连读 6 个文件——S2 的对照，证明零输出不是测试看不见
#
# 跑法：bash scripts/hooks/tests/test_explore_read_nudge.sh
# 变异验证：HOOK=<改坏的副本> bash 本脚本 → 对应用例必须转红。
#   2026-11-04 已验 3 个变异全部被杀：修复前原版 · 只加 break 不放行预过滤 · tail 里有压缩边界就整段不报。
#
# 隔离：EXPLORE_NUDGE_LOG=0 关埋点，不碰 ~/.claude/state；TMPDIR 指进临时目录，连读去重状态落在那里。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HOOK=${HOOK:-$HERE/../explore_read_nudge.sh}
pass=0
fail=0

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
export EXPLORE_NUDGE_LOG=0 TMPDIR="$TMP"

# ---- fixture：一份主 loop transcript，参数逐条描述记录 ----
#   u:总量   → 一条带 usage 的 assistant 记录（总量拆进三个计费字段）
#   read     → 一条 Read 的 tool_use
#   compact  → 压缩写下的两条：compact_boundary + 摘要（形状照 2026-11-04 实录）
mk() { # $1 用例名 · 其余参数同上
  python3 -I - "$TMP/$1.jsonl" "${@:2}" <<'PY'
import json, sys
path, specs = sys.argv[1], sys.argv[2:]
out = []
for spec in specs:
    kind, _, total = spec.partition(":")
    if kind == "u":
        n = int(total)
        out.append({"type": "assistant", "isSidechain": False, "message": {"role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2, "cache_read_input_tokens": n - 3}}})
    elif kind == "read":
        out.append({"type": "assistant", "isSidechain": False, "message": {"role": "assistant",
            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": f"/x/f{len(out)}.py"}}]}})
    elif kind == "compact":
        out.append({"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted",
            "isSidechain": False, "compactMetadata": {"trigger": "manual", "preTokens": 412610, "postTokens": 33243}})
        out.append({"type": "user", "isCompactSummary": True, "isSidechain": False,
            "message": {"role": "user", "content": "This session is being continued from a previous conversation."}})
with open(path, "w") as f:
    f.write("\n".join(json.dumps(r) for r in out) + "\n")
PY
}

run() { # $1 用例名 → hook 的 stdout
  printf '{"session_id":"t","transcript_path":"%s","hook_event_name":"UserPromptSubmit","prompt":"hi"}' \
    "$TMP/$1.jsonl" > "$TMP/p.json"
  bash "$HOOK" < "$TMP/p.json"
}

check() { # $1 标签 · $2 必含片段（空串 = 必须零输出）· $3 实际输出
  local ok=0
  if [ -z "$2" ]; then
    [ -z "$3" ] && ok=1
  else
    case "$3" in *"$2"*) ok=1 ;; esac
  fi
  if [ "$ok" -eq 1 ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL $1"
    echo "   want: ${2:-<零输出>}"
    echo "   got:  ${3:-<零输出>}"
  fi
}

mk c1 u:410175
check "C1 无压缩 410,175 → 报警" "[context-ceiling::hook-only] 当前 context 410K" "$(run c1)"
mk c2 u:410175 compact u:400000
check "C2 压缩后又涨到 400,000 → 照样报，且用压缩后的读数" "当前 context 400K" "$(run c2)"
mk s1 u:410175 compact
check "S1 手动 /compact 后还没有新调用 → 不报压缩前的 410K" "" "$(run s1)"
mk s2 read read read read read read compact
check "S2 连读发生在压缩前 → 不算" "" "$(run s2)"
mk n1 read read read read read read
check "N1 无压缩连读 6 个 → 报 explore-nudge" "[explore-nudge::hook-only] 主 loop 已连读 6 个文件" "$(run n1)"

echo "PASS $pass / FAIL $fail"
[ "$fail" -eq 0 ]
