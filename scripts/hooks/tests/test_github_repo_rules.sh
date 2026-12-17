#!/usr/bin/env bash
# scripts/github_repo_rules.py 的判别力自证：从命令行入口跑到 gh api，检查发给 GitHub 的 ruleset 正文。
#   本机检查（tierA --local-checks）只有 context，不带 integration_id；Actions 检查（prci）带 15368
#   tierA 不给参数不加 required_status_checks；tierA 合并方式含 merge（不会被改成只许 squash）；prci 只许 squash
#   参数写错拒绝且不发任何写请求；同名 ruleset 已存在走 PUT 覆盖它，不存在走 POST
#
# 跑法：bash scripts/hooks/tests/test_github_repo_rules.sh
# 变异验证：RULES=<改坏的副本> bash 本脚本 → 对应用例必须转红。已验的变异：
#   local_check 也带 integration_id →「本机检查不带 integration_id」红；
#   actions_check 去掉 integration_id →「prci 检查带 integration_id」红；
#   tier_a_ruleset 改回 SQUASH_ONLY →「tierA 合并方式含 merge」两条红；
#   tier_a_ruleset 去掉 if、总加必过检查 →「tierA 不给参数没有 required_status_checks」红；
#   required_checks_rule 的 strict 改 True →「strict 为 false」两条红；
#   main 里 --local-checks 不校验空名单 →「空名单拒绝」红。
# 隔离：PATH 最前面放假 gh，只认脚本会发的两种 gh api，别的调用一律失败；GH_CONFIG_DIR 指向空目录，
# 万一真 gh 被调到也没有登录态。全程不碰网络、不碰任何真实仓。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
RULES=${RULES:-$HERE/../../github_repo_rules.py}
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/gh-config"
cat > "$T/bin/gh" <<'FAKE_GH'
#!/usr/bin/env bash
# GET 列表返回 $FAKE_GH_DIR/existing；带 --input - 的写请求把正文和参数落盘，并原样回显当作 GitHub 存下的结果
case "$*" in
  "api repos/"*"/rulesets") cat "$FAKE_GH_DIR/existing" ;;
  "api -X "*" --input -") echo "$*" > "$FAKE_GH_DIR/write_args"; tee "$FAKE_GH_DIR/body" ;;
  *) echo "fake gh: 没见过的调用 $*" >&2; exit 1 ;;
esac
FAKE_GH
chmod +x "$T/bin/gh"
export PATH="$T/bin:$PATH" FAKE_GH_DIR="$T" GH_CONFIG_DIR="$T/gh-config"
REPO=probe-owner/probe-repo
pass=0
fail=0

expect() {  # expect <标签> <条件命令…>
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; fi
}
run_rules() {  # run_rules <GET 列表返回的 JSON> <脚本参数…>：输出在 $out，退出码在 $rc，写请求在 $T/body $T/write_args
  printf '%s' "$1" > "$T/existing"; shift
  rm -f "$T/body" "$T/write_args"
  out=$(python3 "$RULES" "$@" 2>&1); rc=$?
}
body_is() {  # body_is <jq 表达式> <期望的紧凑 JSON>
  [ -f "$T/body" ] && [ "$(jq -c "$1" "$T/body")" = "$2" ]
}
CHECKS='.rules[] | select(.type == "required_status_checks") | .parameters'
MERGE='.rules[] | select(.type == "pull_request") | .parameters.allowed_merge_methods'

# ── 1. tierA 不给参数：和原来一样只有 PR 规则，不加必过检查；合并方式含 merge ──
run_rules '[]' tierA "$REPO"
expect "tierA 无参数退出 0（rc=$rc out=${out}）" [ "$rc" = 0 ]
expect "tierA 无参数走 POST 新建" grep -q -- "-X POST repos/$REPO/rulesets --input -" "$T/write_args"
expect "tierA 不给参数没有 required_status_checks" body_is '[.rules[].type]' '["deletion","non_fast_forward","pull_request"]'
expect "tierA 合并方式含 merge（无参数）" body_is "[$MERGE | index(\"merge\") != null]" '[true]'
expect "tierA 没人能绕过（无参数）" body_is '.bypass_actors' '[]'
expect "tierA ruleset 名字是 main-protection" body_is '.name' '"main-protection"'

# ── 2. tierA --local-checks，同名 ruleset 已存在：PUT 覆盖那一条，本机检查只有 context ──
run_rules '[{"id":11,"name":"main-safety"},{"id":7,"name":"main-protection"}]' tierA "$REPO" --local-checks local-full-gate
expect "tierA 本机检查退出 0（rc=$rc out=${out}）" [ "$rc" = 0 ]
expect "已存在的同名 ruleset 走 PUT 覆盖它（$(cat "$T/write_args" 2>/dev/null)）" grep -q -- "-X PUT repos/$REPO/rulesets/7 --input -" "$T/write_args"
expect "输出说更新（${out}）" grep -q "更新" <<< "$out"
expect "本机检查只有 context" body_is "$CHECKS | .required_status_checks" '[{"context":"local-full-gate"}]'
expect "本机检查不带 integration_id（整个正文里都没有）" body_is '[.. | objects | select(has("integration_id"))] | length' '0'
expect "strict 为 false（tierA）" body_is "$CHECKS | .strict_required_status_checks_policy" 'false'
expect "tierA 合并方式含 merge（带本机检查）" body_is "[$MERGE | index(\"merge\") != null]" '[true]'
expect "tierA 没人能绕过（带本机检查）" body_is '.bypass_actors' '[]'

run_rules '[]' tierA "$REPO" --local-checks " local-full-gate , smoke "
expect "逗号分隔多个本机检查、去空白" body_is "$CHECKS | .required_status_checks" '[{"context":"local-full-gate"},{"context":"smoke"}]'

# ── 3. tierA 参数写错：拒绝，且不发写请求 ──
run_rules '[]' tierA "$REPO" --local-checks " , "
expect "空名单拒绝（rc=${rc}）" [ "$rc" != 0 ]
expect "空名单不发写请求" [ ! -f "$T/body" ]
run_rules '[]' tierA "$REPO" --local-check local-full-gate
expect "拼错的参数名拒绝（rc=${rc}）" [ "$rc" != 0 ]
expect "拼错的参数名不发写请求" [ ! -f "$T/body" ]
run_rules '[]' tierA "$REPO" local-full-gate
expect "不带 --local-checks 的裸检查名拒绝（rc=${rc}）" [ "$rc" != 0 ]

# ── 4. prci：只许 squash、Actions 检查带 15368、管理员可绕过（行为同原来）──
run_rules '[]' prci "$REPO" "python (3.12), lint"
expect "prci 退出 0（rc=$rc out=${out}）" [ "$rc" = 0 ]
expect "prci 检查带 integration_id" body_is "$CHECKS | .required_status_checks" '[{"context":"python (3.12)","integration_id":15368},{"context":"lint","integration_id":15368}]'
expect "strict 为 false（prci）" body_is "$CHECKS | .strict_required_status_checks_policy" 'false'
expect "prci 只许 squash" body_is "$MERGE" '["squash"]'
expect "prci 仓库管理员可绕过" body_is '[.bypass_actors[] | [.actor_id, .actor_type, .bypass_mode]]' '[[5,"RepositoryRole","always"]]'
expect "prci 输出说新建、可绕过 1 个（${out}）" [ "$out" = "$REPO [main-pr-ci] 新建：['pull_request', 'required_status_checks']，可绕过的角色 1 个" ]
run_rules '[]' prci "$REPO"
expect "prci 不给检查名拒绝（rc=${rc}）" [ "$rc" != 0 ]

echo "github_repo_rules: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
