#!/usr/bin/env bash
# compact_context_reset.sh 的判别力自证：压缩后必须输出作废声明，并带 context-ceiling 的 hook-only 标签，
# 主 loop 才能把它和压缩前那条 context-ceiling 提示对上。
# 「只在压缩后触发」靠 settings.json 里的 matcher "compact"，不归脚本管，本测试不覆盖。
#
# 跑法：bash scripts/hooks/tests/test_compact_context_reset.sh
# 变异验证：HOOK=<改坏的副本> bash 本脚本 → 必须转红。2026-11-04 已验 2 个变异被杀：删掉输出 · 标签改名。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HOOK=${HOOK:-$HERE/../compact_context_reset.sh}

out=$(bash "$HOOK" <<< '{"session_id":"t","hook_event_name":"SessionStart","source":"compact"}')
case "$out" in
  "[context-ceiling::hook-only] "*"压缩前的 context 读数作废"*"[lang::hook-only] "*"中文"*)
    echo "PASS 1 / FAIL 0"
    ;;
  *)
    echo "FAIL 压缩后没有输出带标签的作废声明"
    echo "   got: ${out:-<零输出>}"
    echo "PASS 0 / FAIL 1"
    exit 1
    ;;
esac
