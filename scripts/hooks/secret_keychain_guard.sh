#!/usr/bin/env bash
# PreToolUse(Bash) 机械硬拦：Claude 不读存个人住址、招聘站登录密码的钥匙串条目，只让后台填表程序读。
#
# 规则：两类私密值存在 macOS 钥匙串，Claude 只负责启动程序，不经手明文：
#   - 住址：service 名 job-form-address（账户名 street1 / street2 / zip）；
#   - 招聘站（Workday 等）注册登录密码：service 名 job-form-login（账户名 password）。
#   填表程序在自己的进程里用 security 读出来直接填进表单。
#   这条 hook 挡的是 Claude 自己在 Bash 里直接查这些条目，防的是顺手查一下、调试时打印出来这类意外暴露；
#   挡不住同一用户下的进程蓄意绕过（见下方已知边界）。
#
# 判定（命中任一条就拦，大小写不敏感）：
#   1. command 里出现 job-form-address 或 job-form-login（不管是 security 查询、grep，还是 heredoc 里写代码）；
#   2. command 里出现 dump-keychain（整库导出，会连带这些条目一起导出）；
#   3. command 里有 find-generic-password 却没有 -s 参数：只按账户名（-a street1 / -a password）查也能查到这些条目。
#   放行：其他 service 的 -s 查询照常放行，包括测试用的假条目 jobaddr-selftest、joblogin-selftest。
# 拦截文案给出替代做法：改引用它的代码用 Edit / Write 工具；验证读取逻辑用 selftest 假条目；
#   确实要动真条目，请 Colar 自己在终端里操作。
#   不设 ALLOW_* 放行前缀：放行口只会被顺手用掉。
#
# 已知边界（只防意外，不追）：
#   - 不经 Claude Bash 工具的读取：Colar 手敲、IDE、填表程序本身（它本来就该读）；
#   - 字符串拼接、变量、base64 之类的混淆写法；Python keyring 库或 Security 框架直接调用；
#   - Claude 用 Bash 启动的程序在子进程里读到住址后又打印到 stdout：由填表程序自己保证不回显（private 字段）。
#
# fail-open：stdin 为空、JSON 解析失败、python3 缺失或崩溃 → 放行（exit 0），不因 hook 自身出错阻断工具。
# 性能：payload 里没有这三个关键词直接 exit 0，不起 python。
# 自证测试：bash scripts/hooks/tests/test_secret_keychain_guard.sh

input=$(cat 2>/dev/null || true)
[ -z "$input" ] && exit 0

lowered=$(printf '%s' "$input" | tr '[:upper:]' '[:lower:]')
case "$lowered" in
  *job-form-address*|*job-form-login*|*dump-keychain*|*find-generic-password*) ;;
  *) exit 0 ;;
esac

hit=$(printf '%s' "$input" | python3 -c '
import json, re, sys

try:
    payload = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
if payload.get("tool_name") != "Bash":
    sys.exit(0)
command = str((payload.get("tool_input") or {}).get("command") or "").lower()

if "job-form-address" in command:
    print("命令里出现了住址条目名 job-form-address")
elif "job-form-login" in command:
    print("命令里出现了招聘站登录密码条目名 job-form-login")
elif "dump-keychain" in command:
    print("dump-keychain 会把整个钥匙串连住址、登录密码一起导出")
elif "find-generic-password" in command and not re.search(r"(^|\s)-s", command):
    print("find-generic-password 没带 -s，按账户名查也会查到住址或登录密码条目")
' 2>/dev/null) || exit 0
[ -z "$hit" ] && exit 0

reason=$(printf '%s' "$hit" | python3 -c '
import json, sys
hit = sys.stdin.read()
print(json.dumps(
    "已拦截：" + hit + "。住址和招聘站登录密码只给后台填表程序在它自己的进程里读，Claude 不查、不打印、不列出。"
    "要改引用这个条目的代码，用 Edit / Write 工具改文件，不要在 Bash 里拼；"
    "要验证钥匙串读取逻辑，用测试条目 jobaddr-selftest 或 joblogin-selftest；"
    "确实要查看或修改真条目，请 Colar 自己在终端里操作。",
    ensure_ascii=False,
))
' 2>/dev/null) || exit 0
[ -z "$reason" ] && exit 0

printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":%s}}\n' "$reason"
exit 0
