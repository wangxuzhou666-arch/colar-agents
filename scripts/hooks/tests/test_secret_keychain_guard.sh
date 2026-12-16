#!/usr/bin/env bash
# secret_keychain_guard.sh 的判别力自证：正例必须输出合法的 deny JSON，反例必须放行（exit 0 且零输出）。
#
# 跑法：bash scripts/hooks/tests/test_secret_keychain_guard.sh
# 变异验证：GUARD=<改坏一条规则的副本> bash 本脚本 → 对应用例必须转红，否则该用例没有判别力。
#
# 分组：P = 必须拦；A = 必须放行；G = 输出契约。
# 覆盖两个真条目：住址 job-form-address（P1–P6）、招聘站登录密码 job-form-login（P7–P12）。
# stdin 一律走临时文件重定向而不是管道，退出码直接取。本仓公开：用例里不出现任何真实住址或密码。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
GUARD=${GUARD:-$HERE/../secret_keychain_guard.sh}
pass=0
fail=0

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
STDIN_FILE="$TMP/stdin.json"
OUT_FILE="$TMP/stdout.txt"

# 造 PreToolUse payload：$1 tool_name · $2 command · $3 description（可空）
build_payload() {
  python3 -c '
import json, sys
open(sys.argv[4], "w").write(json.dumps({
    "hook_event_name": "PreToolUse",
    "tool_name": sys.argv[1],
    "tool_input": {"command": sys.argv[2], "description": sys.argv[3]},
}))' "$1" "$2" "$3" "$STDIN_FILE"
}

run_guard() {
  bash "$GUARD" < "$STDIN_FILE" > "$OUT_FILE" 2>/dev/null
  echo $?
}

is_deny_json() {
  python3 -c '
import json, sys
out = json.load(open(sys.argv[1]))["hookSpecificOutput"]
assert out["hookEventName"] == "PreToolUse"
assert out["permissionDecision"] == "deny"
assert out["permissionDecisionReason"]
' "$OUT_FILE" 2>/dev/null
}

expect_deny() {   # $1 用例名 · $2 tool_name · $3 command
  build_payload "$2" "$3" ""
  code=$(run_guard)
  if [ "$code" = 0 ] && is_deny_json; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1)); echo "FAIL $1：应拦未拦（exit=${code}，输出：$(cat "$OUT_FILE")）"
  fi
}

expect_allow() {  # $1 用例名 · $2 tool_name · $3 command · $4 description
  build_payload "$2" "$3" "${4:-}"
  code=$(run_guard)
  if [ "$code" = 0 ] && [ ! -s "$OUT_FILE" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1)); echo "FAIL $1：应放行却有输出（exit=${code}，输出：$(cat "$OUT_FILE")）"
  fi
}

expect_raw_allow() {  # $1 用例名 · $2 原样 stdin
  printf '%s' "$2" > "$STDIN_FILE"
  code=$(run_guard)
  if [ "$code" = 0 ] && [ ! -s "$OUT_FILE" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1)); echo "FAIL $1：坏输入应 fail-open（exit=${code}）"
  fi
}

# ---- P：必须拦 ----
expect_deny P1 Bash "security find-generic-password -s job-form-address -a street1 -w"
expect_deny P2 Bash "security dump-keychain -d login.keychain"
expect_deny P3 Bash "grep -rn JOB-FORM-ADDRESS /some/dir"
expect_deny P4 Bash "security find-generic-password -a street1 -w"
expect_deny P5 Bash "python3 -c \"import subprocess; subprocess.run(['security','find-generic-password','-s','job-form-address','-w'])\""
expect_deny P6 Bash "cd /x && security find-generic-password -l job-form-address -g"
# 招聘站登录密码条目（job-form-login）与住址同等对待
expect_deny P7 Bash "security find-generic-password -s job-form-login -a password -w"
expect_deny P8 Bash "grep -rn JOB-FORM-LOGIN /some/dir"
expect_deny P9 Bash "python3 -c \"import subprocess; subprocess.run(['security','find-generic-password','-s','job-form-login','-w'])\""
expect_deny P10 Bash "security find-generic-password -a password -w"
expect_deny P11 Bash "cat > /tmp/x.py <<'EOF'
SERVICE = 'job-form-login'
EOF"
expect_deny P12 Bash "security delete-generic-password -s job-form-login -a password"

# ---- A：必须放行 ----
expect_allow A1 Bash "security find-generic-password -s jobaddr-selftest -a street1 -w"
expect_allow A2 Bash "ls -la"
expect_allow A3 Bash "python3 run_batch.py --dry-run" "启动填表程序（它自己读 job-form-address）"
expect_allow A4 Read "job-form-address"
expect_allow A5 Bash "security find-generic-password -s some-api-key -w"
expect_allow A6 Bash "security add-generic-password -U -s jobaddr-selftest -a zip -w 00000"
expect_allow A9 Bash "security find-generic-password -s joblogin-selftest -a password -w"
expect_allow A10 Bash "python3 run_workday3.py --check-credential" "查登录密码条目在不在（程序自己查 job-form-login）"
expect_raw_allow A7 "not json {"
expect_raw_allow A8 ""

echo "secret_keychain_guard: $pass passed, $fail failed"
[ "$fail" = 0 ]
