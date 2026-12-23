#!/usr/bin/env bash
# PostToolUse(Bash) + PostToolUseFailure(Bash) + UserPromptSubmit：命令被内存看门狗（scripts/mem_watchdog.py）杀掉后，把原因和去处告诉会话。
#
# 为什么：被杀的命令只留下「Terminated / 退出码 143」，会话不知道是内存超限，会原样重试，再被杀一次。
#
# ⚠️ 接线坑：三个事件都要接。Bash 命令非零退出触发的是 PostToolUseFailure，不是 PostToolUse（后者只在成功时触发），
#   只接 PostToolUse 的话，命令被杀的那一刻恰好收不到。PostToolUse 管的是「后台任务被杀，下一次 Bash 调用时补上」，
#   UserPromptSubmit 管的是「主会话等着用户说话时后台任务被杀」。
#
# 报给谁：只报本会话 claude 进程名下的击杀（顺着父进程链认自己的 claude，判据与看门狗共用同一份代码）。
#   主会话和它的子 agent 共用一个 claude 进程，记录里分不出是谁起的，所以同一个 claude 下的每个 agent 都会各收到一次，
#   消息里带被杀命令和拉起它的 Bash 命令原文，由 agent 自己判断是不是它起的。
# 不重复：收件人 = payload 的 agent_id（只有子 agent 里有），没有就用 session_id（主会话）。每个收件人一个游标文件
#   $MEM_WATCHDOG_DIR/seen/<收件人>，记着「击杀记录看到第几个字节」。
# 放弃的击杀：看门狗先记「要杀」再动手，中途放弃会补一条同 id 的。两条一起读到 → 当没发生；先报了「杀掉了」、后读到放弃 → 补一句更正。
#   靠 id 到看过的那部分里查，不要求两条在同一次里读到。
#
# 快路径：击杀记录不比自己的游标新就退出，只有 bash 内建操作，不起任何外部命令。每个收件人的第一次调用要起一次 Python 建游标。
# 送进上下文的方式：stdout JSON 的 hookSpecificOutput.additionalContext（三个事件都认）。
# hook 自身异常一律静默退出 0，不阻断工具调用；判定器崩了会把 traceback 写到 $MEM_WATCHDOG_DIR/notice-error.log。
# 判定器：同目录 mem_kill_notice.py。自证测试：bash scripts/hooks/tests/test_mem_kill_notice.sh

state_dir="${MEM_WATCHDOG_DIR-$HOME/.cache/mem-watchdog}"     # 设成空串不回落：看门狗遇到空串会拒绝启动，这里跟着什么都不做
kills="$state_dir/kills.jsonl"
[ -e "$kills" ] || exit 0

payload=$(</dev/stdin)
# 字符串值里的引号在 JSON 里都带反斜杠，所以命令或输出里出现 "agent_id":"x" 字样不会匹配上
field() { [[ $payload =~ \"$1\"[[:space:]]*:[[:space:]]*\"([A-Za-z0-9_-]+)\" ]] && REPLY="${BASH_REMATCH[1]}"; }
field agent_id || field session_id || exit 0
recipient="$REPLY"
cursor="$state_dir/seen/$recipient"
[ -e "$cursor" ] && ! [ "$kills" -nt "$cursor" ] && exit 0

field hook_event_name || exit 0
python3 -I "${BASH_SOURCE[0]%/*}/mem_kill_notice.py" "$state_dir" "$recipient" "$REPLY" 2>/dev/null
exit 0
