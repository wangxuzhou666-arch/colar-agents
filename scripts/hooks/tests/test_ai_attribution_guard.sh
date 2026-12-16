#!/usr/bin/env bash
# ai_attribution_guard.sh 的判别力自证：正例必须 deny 且文案点名命中的内容，反例必须放行（零输出）。
#
# 跑法：bash scripts/hooks/tests/test_ai_attribution_guard.sh
# 变异验证：GUARD=<改坏的副本> bash 本脚本 → 对应用例必须转红，否则用例没有判别力。判定器 ai_attribution_check.py
#   按 guard 自身所在目录查找，并 import 同目录的 shell_segments.py / git_safety_check.py，所以变异时把 guard 和
#   这三个 .py 一起拷进同一个临时目录，再改其中一个。
#
# 分组：A = 需求点名的 6 条；B = git commit 的各种写法；C = gh pr；D = remote 归属判定；E = 只是「提到」或在清理署名
#   （必须放行）；F = --amend / -C 沿用旧消息；G = 健壮性与输出契约；T = 耗时；ISO = 隔离自证。
#
# 隔离：所有仓库都在 mktemp 目录里 git init，remote 只是写进配置的 URL，不联网；剥掉 GIT_DIR 等环境变量，
#   GIT_CONFIG_GLOBAL=/dev/null + GIT_CONFIG_NOSYSTEM=1（全局 insteadOf / hooksPath 不进临时仓）；hook 进程的 cwd 固定在
#   非 git 目录、HOME 指向临时目录，只靠 payload 里的 cwd 定位。结尾校验本仓 .git/config 字节未变。
# 写法上的注意：判断退出码一律不走管道（管道后取 $? 既脆也会被 bash_pitfall_guard 拦）。
set -u
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_COMMON_DIR
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
GUARD=${GUARD:-$HERE/../ai_attribution_guard.sh}
SELF_REPO_CONFIG=$(cd "$HERE" && git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)/config
SELF_SUM_BEFORE=$(shasum "$SELF_REPO_CONFIG" 2>/dev/null)
pass=0
fail=0

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
TMP=$(cd "$TMP" && pwd -P)
FAKE_HOME="$TMP/home"
NONGIT="$TMP/not-a-repo"
mkdir -p "$FAKE_HOME" "$NONGIT"

NL=$'\n'
TRAILER='Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>'
FOOTER='🤖 Generated with [Claude Code](https://claude.com/claude-code)'

mk_repo() {   # $1 路径 · 其余参数 "名字=URL"，逐个 git remote add
  local dir=$1 spec
  shift
  git init -q "$dir"
  for spec in "$@"; do git -C "$dir" remote add "${spec%%=*}" "${spec#*=}"; done
}
commit_in() {  # $1 仓库 · $2 提交消息：做一次空提交（HEAD 夹具）
  git -C "$1" -c user.name=t -c user.email=t@localhost commit -q --allow-empty -m "$2"
}

# 外部仓照抄 software-agent-sdk 的 remote 布局：origin = 上游，fork = 自己
EXT="$TMP/ext";            mk_repo "$EXT" origin=https://github.com/OpenHands/software-agent-sdk fork=https://github.com/wangxuzhou666-arch/software-agent-sdk.git
OWN="$TMP/own";            mk_repo "$OWN" origin=https://github.com/wangxuzhou666-arch/colar-memory.git
EXT_SSH="$TMP/ext-ssh";    mk_repo "$EXT_SSH" origin=git@github.com:OpenHands/software-agent-sdk.git
OWN_SSH="$TMP/own-ssh";    mk_repo "$OWN_SSH" origin=git@github.com:wangxuzhou666-arch/house-rules.git
OWN_CASE="$TMP/own-case";  mk_repo "$OWN_CASE" origin=https://github.com/WangXuZhou666-Arch/resume.git
MIXED="$TMP/mixed";        mk_repo "$MIXED" origin=https://github.com/wangxuzhou666-arch/colar-agents.git upstream=https://github.com/msitarzewski/agency-agents.git
HF="$TMP/hf";              mk_repo "$HF" origin=https://huggingface.co/datasets/colar666/gps-image-dataset
NOREMOTE="$TMP/noremote";  mk_repo "$NOREMOTE"
LOCALPATH="$TMP/localpath"; mk_repo "$LOCALPATH" origin="$TMP/elsewhere.git"
CRED="$TMP/cred";          mk_repo "$CRED" origin=https://x-access-token:ghp_SECRET123@github.com/OpenHands/software-agent-sdk.git
SSH_URL="$TMP/ssh-url";    mk_repo "$SSH_URL" origin=ssh://git@ssh.github.com:443/OpenHands/software-agent-sdk.git
mk_repo "$FAKE_HOME/proj" origin=https://github.com/OpenHands/software-agent-sdk
mkdir -p "$EXT/openhands-sdk/llm"
EXT_HEAD="$TMP/ext-head";  mk_repo "$EXT_HEAD" origin=https://github.com/OpenHands/software-agent-sdk
commit_in "$EXT_HEAD" "fix: old${NL}${NL}${TRAILER}"
OWN_HEAD="$TMP/own-head";  mk_repo "$OWN_HEAD" origin=https://github.com/wangxuzhou666-arch/colar-agents.git
commit_in "$OWN_HEAD" "fix: old${NL}${NL}${TRAILER}"
EXT_CLEAN="$TMP/ext-clean"; mk_repo "$EXT_CLEAN" origin=https://github.com/OpenHands/software-agent-sdk
commit_in "$EXT_CLEAN" "fix: old"

printf 'fix(llm): keep whitespace\n\n%s\n' "$TRAILER" > "$TMP/msg-trailer.txt"
printf 'fix(llm): keep whitespace\n\n%s\n' "$TRAILER" > "$EXT/msg.txt"
printf 'fix(llm): keep whitespace\n\n%s\n' "$TRAILER" > "$EXT/old-msg.txt"
printf '## Summary\n\nKeep whitespace.\n\n%s\n' "$FOOTER" > "$TMP/body-footer.md"

run_guard() {   # $1 payload 里的 cwd · $2 命令串 → 打印 "deny: <reason>"；放行时无输出
  python3 -c 'import json, sys
print(json.dumps({"session_id": "t", "cwd": sys.argv[1], "hook_event_name": "PreToolUse",
                  "tool_name": "Bash", "tool_input": {"command": sys.argv[2]}}))' "$1" "$2" \
    | ( cd "$NONGIT" && HOME="$FAKE_HOME" bash "$GUARD" ) \
    | python3 -c 'import json, sys
raw = sys.stdin.read().strip()
if raw:
    out = json.loads(raw)["hookSpecificOutput"]
    print(out["permissionDecision"] + ": " + out["permissionDecisionReason"])'
}

expect_deny() {   # $1 标签 · $2 cwd · $3 命令串 · $4 reason 必含片段（钉住命中的是哪一行 / 哪个依据）
  local out
  out=$(run_guard "$2" "$3")
  if printf '%s' "$out" | grep -q '^deny: ' && printf '%s' "$out" | grep -qF -- "$4"; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1)); echo "FAIL[deny] $1"; echo "   cmd: $3"; echo "   got: ${out:-<allow>}"
  fi
}

expect_allow() {  # $1 标签 · $2 cwd · $3 命令串
  local out
  out=$(run_guard "$2" "$3")
  if [ -z "$out" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1)); echo "FAIL[allow] $1"; echo "   cmd: $3"; echo "   got: $out"
  fi
}

# Claude Code 默认的提交 / PR 写法（外层 CMD 定界符带引号：变量里是原样的命令文本）
STD_COMMIT=$(cat <<'CMD'
git commit -m "$(cat <<'EOF'
fix(llm): don't strip "quoted" whitespace in multiline params

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
EOF
)"
CMD
)
STD_COMMIT_CLEAN=$(cat <<'CMD'
git commit -m "$(cat <<'EOF'
fix(llm): don't strip "quoted" whitespace in multiline params
EOF
)"
CMD
)
STD_PR=$(cat <<'CMD'
gh pr create --title "fix(llm): preserve whitespace" --body "$(cat <<'EOF'
## Summary
- Keep "quoted" whitespace in multiline params

🤖 Generated with [Claude Code](https://claude.com/claude-code)
EOF
)"
CMD
)
STD_PR_CLEAN=$(cat <<'CMD'
gh pr create --title "fix(llm): preserve whitespace" --body "$(cat <<'EOF'
## Summary
- Keep "quoted" whitespace in multiline params

Prepared with AI assistance.
EOF
)"
CMD
)
MSG_TRAILER="fix(llm): keep whitespace${NL}${NL}${TRAILER}"

# ---------------- A 组：需求点名的 6 条 ----------------
expect_deny  "A1 外部仓 + -m 带共同作者行"               "$EXT" "git commit -m \"$MSG_TRAILER\""                 "$TRAILER"
expect_deny  "A2 外部仓 + -F 文件带共同作者行"           "$EXT" "git commit -F $TMP/msg-trailer.txt"             "-F 文件 $TMP/msg-trailer.txt"
expect_allow "A3 自己的仓 + 同样的 -m"                   "$OWN" "git commit -m \"$MSG_TRAILER\""
expect_allow "A4 外部仓 + 不带署名"                      "$EXT" "git commit -m \"fix(llm): keep whitespace\""
expect_deny  "A5 外部仓 gh pr create --body 带页脚"      "$EXT" "gh pr create --title \"fix: x\" --body \"Keep whitespace.${NL}${NL}${FOOTER}\"" "Generated with [Claude Code]"
expect_allow "A6 自己的仓 gh pr create --body 带页脚"    "$OWN" "gh pr create --title \"fix: x\" --body \"Keep whitespace.${NL}${NL}${FOOTER}\""

# ---------------- B 组：git commit 的各种写法（默认外部仓） ----------------
expect_deny  "B1 Claude Code 标准写法，正文含双引号 / 撇号" "$EXT" "$STD_COMMIT"                                  "$TRAILER"
expect_allow "B1b 标准写法不带署名"                      "$EXT" "$STD_COMMIT_CLEAN"
expect_deny  "B2 会话 cwd 不在仓里，cd 进外部仓再提交"   "$NONGIT" "cd $EXT && git add -A && git commit -m \"$MSG_TRAILER\"" "remote origin → OpenHands/software-agent-sdk"
expect_deny  "B3 git -C 外部仓"                          "$NONGIT" "git -C $EXT commit -m \"$MSG_TRAILER\""       "$TRAILER"
expect_allow "B4 git -C 自己的仓优先于会话 cwd"          "$EXT" "git -C $OWN commit -m \"$MSG_TRAILER\""
expect_allow "B5 cd 进自己的仓再提交"                    "$EXT" "cd $OWN && git commit -m \"$MSG_TRAILER\""
expect_deny  "B6 子 shell 里的 cd 不外泄"                "$EXT" "(cd $OWN && git status) && git commit -m \"$MSG_TRAILER\"" "$TRAILER"
expect_deny  "B7 第二个 -m 是共同作者行"                 "$EXT" "git commit -m \"fix: x\" -m \"$TRAILER\""        "$TRAILER"
expect_deny  "B8 -am 合写"                               "$EXT" "git commit -am \"$MSG_TRAILER\""                 "$TRAILER"
expect_deny  "B9 --message=…"                            "$EXT" "git commit --message=\"$MSG_TRAILER\""           "$TRAILER"
expect_deny  "B10 全小写 co-authored-by: claude"         "$EXT" "git commit -m \"fix: x${NL}${NL}co-authored-by: claude <noreply@anthropic.com>\"" "co-authored-by: claude"
expect_deny  "B11 只点名 anthropic 邮箱"                 "$EXT" "git commit -m \"fix: x${NL}${NL}Co-authored-by: Assistant <noreply@anthropic.com>\"" "noreply@anthropic.com"
expect_deny  "B12 --trailer 写共同作者"                  "$EXT" "git commit -m \"fix: x\" --trailer \"Co-authored-by: Claude <noreply@anthropic.com>\"" "--trailer 参数"
expect_deny  "B13 -F - 配 heredoc"                       "$EXT" "git commit -F - <<'EOF'${NL}${MSG_TRAILER}${NL}EOF" "-F -（stdin）"
expect_deny  "B14 cat heredoc | git commit -F -"         "$EXT" "cat <<'EOF' | git commit -F -${NL}${MSG_TRAILER}${NL}EOF" "-F -（stdin）"
expect_deny  "B15 同条命令里 heredoc 写文件再 -F（磁盘上还没有）" "$EXT" "cat > $TMP/fresh-msg.txt <<'EOF'${NL}${MSG_TRAILER}${NL}EOF${NL}git commit -F $TMP/fresh-msg.txt" "-F 文件 $TMP/fresh-msg.txt"
expect_deny  "B16 cd 之后 -F 相对路径"                   "$NONGIT" "cd $EXT && git commit -F msg.txt"              "-F 文件 $EXT/msg.txt"
expect_deny  "B17 提交消息里的 Claude Code 页脚"         "$EXT" "git commit -m \"fix: x${NL}${NL}${FOOTER}\""     "Generated with [Claude Code]"
expect_deny  "B18 bash -c 包裹"                          "$EXT" "bash -c 'git commit -m \"$MSG_TRAILER\"'"        "$TRAILER"
expect_deny  "B19 env 赋值前缀包装"                      "$EXT" "env GIT_EDITOR=true git commit -m \"$MSG_TRAILER\"" "$TRAILER"
expect_deny  "B20 git -C ~/proj（未加引号的 ~ 展开成 HOME）" "$NONGIT" "git -C ~/proj commit -m \"$MSG_TRAILER\""   "$TRAILER"
expect_deny  "B21 同条命令里赋值的 \$MSG"                "$EXT" "MSG=\"$MSG_TRAILER\"; git commit -m \"\$MSG\""   "$TRAILER"
expect_deny  "B22 cd \$(git rev-parse --show-toplevel) 留在同一个仓" "$EXT/openhands-sdk/llm" "cd \$(git rev-parse --show-toplevel) && git commit -m \"$MSG_TRAILER\"" "$TRAILER"
expect_deny  "B23 \$'…' ANSI-C 引号（含 \\' 转义）"       "$EXT" "git commit -m \$'fix: don\\'t strip\\n\\nCo-Authored-By: Claude <noreply@anthropic.com>'" "Co-Authored-By: Claude"
expect_deny  "B27 反引号命令替换"                        "$EXT" "git commit -m \"fix: x\" -m \"\`printf '%s' '$TRAILER'\`\"" "$TRAILER"
expect_deny  "B28 case 分支里的提交（模式 a) 的 ) 不算不配对）" "$EXT" "case \"\$1\" in ship) git commit -m \"$MSG_TRAILER\";; esac" "$TRAILER"
expect_deny  "B24 包在命令替换里的提交"                  "$EXT" "RESULT=\$(git commit -m \"$MSG_TRAILER\") && echo \"\$RESULT\"" "$TRAILER"
expect_deny  "B25 eval 包裹"                             "$EXT" "eval \"git commit -m '$MSG_TRAILER'\""           "$TRAILER"
expect_deny  "B26 2>/dev/null 不算 stdout 重定向"        "$EXT" "cat <<'EOF' 2>/dev/null | git commit -F -${NL}${MSG_TRAILER}${NL}EOF" "-F -（stdin）"

# ---------------- C 组：gh pr（默认外部仓） ----------------
expect_deny  "C1 Claude Code 标准 PR 写法"               "$EXT" "$STD_PR"                                         "--body 参数里的「${FOOTER}」"
expect_allow "C1b 标准写法，正文改成 Prepared with AI assistance." "$EXT" "$STD_PR_CLEAN"
expect_deny  "C2 --body-file 文件带页脚"                 "$EXT" "gh pr create --title x --body-file $TMP/body-footer.md" "--body-file 文件 $TMP/body-footer.md"
expect_deny  "C3 --body-file - 配 heredoc"               "$EXT" "gh pr create --title x --body-file - <<'EOF'${NL}Keep whitespace.${NL}${NL}${FOOTER}${NL}EOF" "--body-file -（stdin）"
expect_deny  "C4 -b 短选项"                              "$EXT" "gh pr create -t x -b \"Keep whitespace. ${FOOTER}\"" "-b 参数"
expect_deny  "C5 gh pr edit <编号> --body"               "$EXT" "gh pr edit 6451 --body \"Keep whitespace.${NL}${NL}${FOOTER}\"" "Generated with [Claude Code]"
expect_deny  "C6 gh pr edit <外部 PR 链接>（cwd 不在仓里）" "$NONGIT" "gh pr edit https://github.com/OpenHands/software-agent-sdk/pull/6451 --body \"${FOOTER}\"" "PR 链接属于 OpenHands/software-agent-sdk"
expect_deny  "C7 --repo 外部仓优先于自己的 cwd"          "$OWN" "gh pr create --repo OpenHands/software-agent-sdk --title x --body \"${FOOTER}\"" "--repo OpenHands/software-agent-sdk"
expect_allow "C8 -R 自己的仓优先于外部 cwd"              "$EXT" "gh pr create -R wangxuzhou666-arch/software-agent-sdk --title x --body \"${FOOTER}\""
expect_deny  "C9 GH_REPO= 前缀（cwd 不在仓里）"          "$NONGIT" "GH_REPO=OpenHands/software-agent-sdk gh pr create --title x --body \"${FOOTER}\"" "GH_REPO=OpenHands/software-agent-sdk"
expect_deny  "C10 正文里的 Co-Authored-By 行"            "$EXT" "gh pr create --title x --body \"Keep whitespace.${NL}${NL}${TRAILER}\"" "$TRAILER"
expect_allow "C11 正文只写 Prepared with AI assistance." "$EXT" "gh pr create --title x --body \"Keep whitespace.${NL}${NL}Prepared with AI assistance.\""
expect_allow "C12 正文正常提到 Claude 模型"              "$EXT" "gh pr create --title x --body \"Fixes tool-call parsing for Claude models.\""
expect_deny  "C13 只有 claude.com/claude-code 链接"      "$EXT" "gh pr create --title x --body \"Hook format: https://claude.com/claude-code\"" "claude.com/claude-code"
expect_allow "C14 gh pr view 不在检查范围"               "$EXT" "gh pr view 6451 --json body | grep -F \"Generated with [Claude Code]\""
expect_deny  "C15 --title 里的页脚"                      "$EXT" "gh pr create --title \"fix: x (Generated with Claude Code)\" --body ok" "--title 参数"

# ---------------- D 组：remote 归属判定 ----------------
expect_deny  "D1 SSH 形式的外部 remote"                  "$EXT_SSH" "git commit -m \"$MSG_TRAILER\""             "remote origin → OpenHands/software-agent-sdk"
expect_allow "D2 SSH 形式的自己的 remote"                "$OWN_SSH" "git commit -m \"$MSG_TRAILER\""
expect_allow "D3 owner 大小写不同仍是自己"               "$OWN_CASE" "git commit -m \"$MSG_TRAILER\""
expect_deny  "D4 origin 自己 + upstream 别人：字面规则算外部" "$MIXED" "git commit -m \"$MSG_TRAILER\""            "remote upstream → msitarzewski/agency-agents"
expect_allow "D5 非 GitHub remote（huggingface）"        "$HF" "git commit -m \"$MSG_TRAILER\""
expect_allow "D6 没有 remote"                            "$NOREMOTE" "git commit -m \"$MSG_TRAILER\""
expect_allow "D7 不在 git 仓"                            "$NONGIT" "git commit -m \"$MSG_TRAILER\""
expect_allow "D8 本地路径 remote"                        "$LOCALPATH" "git commit -m \"$MSG_TRAILER\""
expect_deny  "D9 带凭据的 https remote"                  "$CRED" "git commit -m \"$MSG_TRAILER\""                "remote origin → OpenHands/software-agent-sdk"
out=$(run_guard "$CRED" "git commit -m \"$MSG_TRAILER\"")
if printf '%s' "$out" | grep -q '^deny: ' && ! printf '%s' "$out" | grep -qF "ghp_SECRET123"; then
  pass=$((pass + 1))
else
  fail=$((fail + 1)); echo "FAIL D9b 拦截文案不许带出 remote URL 里的 token"; echo "   got: ${out:-<allow>}"
fi
expect_deny  "D10 ssh://…ssh.github.com:443 形式"        "$SSH_URL" "git commit -m \"$MSG_TRAILER\""             "remote origin → OpenHands/software-agent-sdk"

# ---------------- E 组：只是「提到」或在清理署名（外部仓，必须放行） ----------------
expect_allow "E1 git log --grep 搜署名后再正常提交"      "$EXT" "git log --grep \"Co-Authored-By: Claude\" --oneline && git commit -m \"fix: x\""
expect_allow "E2 清理：git log | sed 删行 | commit --amend -F -" "$EXT" "git log -1 --format=%B | sed '/Co-Authored-By: Claude/d' | git commit --amend -F -"
expect_allow "E3 清理：--amend -m \"\$(git log | grep -v …)\"" "$EXT" "git commit --amend -m \"\$(git log -1 --format=%B | grep -v 'Co-Authored-By: Claude')\""
expect_allow "E4 sed -i 改过的 -F 文件不按磁盘旧内容判"  "$NONGIT" "cd $EXT && sed -i '' '/Co-Authored-By/d' old-msg.txt && git commit -F old-msg.txt"
expect_allow "E5 消息正文正常提到 Claude"                "$EXT" "git commit -m \"fix(llm): handle Claude Opus 5.5 tool calls\""
expect_allow "E6 人类共同作者行"                         "$EXT" "git commit -m \"fix: x${NL}${NL}Co-authored-by: Riven_Zhang <252577530+ZZZriven@users.noreply.github.com>\""
expect_allow "E7 Claudette 这类紧贴字母的人名"           "$EXT" "git commit -m \"fix: x${NL}${NL}Co-authored-by: Claudette Smith <claudette@example.com>\""
expect_allow "E8 只写进 heredoc 文档、没有提交"          "$EXT" "cat > $TMP/notes.md <<'EOF'${NL}Our commit rule: never add${NL}${TRAILER}${NL}EOF"
expect_allow "E9 rg 搜署名"                              "$EXT" "rg \"Co-Authored-By: Claude\" --glob '*.md' && echo 'no commit made'"
expect_allow "E10 不带引号的 heredoc 里 \$(… | grep -v …)" "$EXT" "git commit --amend -F - <<EOF${NL}fix: x${NL}${NL}\$(git log -1 --format=%b | grep -v 'Co-Authored-By: Claude')${NL}EOF"
expect_allow "E11 提交消息里的裸 claude.com/claude-code 链接（只在 PR 文本里拦）" "$EXT" "git commit -m \"docs: link the hook format at https://claude.com/claude-code\""
expect_allow "E12 commit message 里只提到规则名"         "$EXT" "git commit -m \"docs: never add a Claude co-author line to external PRs\""
expect_allow "E13 管道中段的输出进了下游：printf 署名 | grep -v 删掉" "$EXT" "git commit -m \"\$(printf '%s\\n' 'fix: x' '' '$TRAILER' | grep -v Co-Authored)\""

# ---------------- F 组：--amend / -C 沿用旧消息 ----------------
expect_deny  "F1 外部仓 HEAD 带署名 + --amend --no-edit" "$EXT_HEAD" "git commit --amend --no-edit"                 "被沿用的 HEAD 提交消息"
expect_allow "F2 同上，但 --amend -m 给了干净消息"       "$EXT_HEAD" "git commit --amend -m \"fix: old\""
expect_allow "F3 自己的仓 HEAD 带署名 + --amend --no-edit" "$OWN_HEAD" "git commit --amend --no-edit"
expect_allow "F4 外部仓 HEAD 干净 + --amend --no-edit"   "$EXT_CLEAN" "git commit --amend --no-edit"
expect_deny  "F5 -C HEAD 沿用带署名的消息"               "$EXT_HEAD" "git commit -C HEAD"                           "被沿用的 HEAD 提交消息"
expect_allow "F6 同条命令里先改写 HEAD 再 --amend --no-edit" "$EXT_HEAD" "git commit --amend -m \"fix: old\" && git commit --amend --no-edit"
expect_deny  "F7 -a --amend 合用"                        "$EXT_HEAD" "git commit -a --amend --no-edit"              "改用 git commit --amend -m / -F"

# ---------------- G 组：健壮性与输出契约 ----------------
expect_allow "G1 引号不平衡：不猜，放行"                 "$EXT" "git commit -m \"$MSG_TRAILER"
expect_allow "G2 无关命令"                               "$EXT" "ls -la"
expect_deny  "G3 文案给出推荐写法"                       "$EXT" "git commit -m \"$MSG_TRAILER\""                 "Prepared with AI assistance."
expect_deny  "G4 文案点名外部仓依据"                     "$EXT" "git commit -m \"$MSG_TRAILER\""                 "remote origin → OpenHands/software-agent-sdk"
raw=$(python3 -c 'import json, sys; print(json.dumps({"cwd": sys.argv[1], "tool_name": "Bash", "tool_input": {"command": sys.argv[2]}}))' "$EXT" "git commit -m \"$MSG_TRAILER\"" \
  | ( cd "$NONGIT" && bash "$GUARD" ))
if printf '%s' "$raw" | python3 -c 'import json, sys
h = json.load(sys.stdin)["hookSpecificOutput"]
assert h["hookEventName"] == "PreToolUse" and h["permissionDecision"] == "deny"' 2>/dev/null; then
  pass=$((pass + 1))
else
  fail=$((fail + 1)); echo "FAIL G5 输出是合法的 PreToolUse deny JSON"; echo "   got: $raw"
fi
for stdin_case in 'not json' ''; do
  rc=0
  got=$(printf '%s' "$stdin_case" | ( cd "$NONGIT" && bash "$GUARD" ) 2>&1) || rc=$?
  if [ "$rc" = 0 ] && [ -z "$got" ]; then pass=$((pass + 1)); else
    fail=$((fail + 1)); echo "FAIL G6 坏 / 空 stdin 必须静默 exit 0（stdin='$stdin_case'）"; echo "   got(rc=$rc): $got"; fi
done
# fail-open：判定器缺失 / 崩溃都放行
LONE="$TMP/lone"; mkdir -p "$LONE"; cp "$GUARD" "$LONE/"
GUARD_SAVED=$GUARD; GUARD="$LONE/$(basename "$GUARD_SAVED")"
expect_allow "G7 判定器缺失 → 放行"                      "$EXT" "git commit -m \"$MSG_TRAILER\""
printf 'raise SystemExit(1/0)\n' > "$LONE/ai_attribution_check.py"
expect_allow "G8 判定器崩溃 → 放行"                      "$EXT" "git commit -m \"$MSG_TRAILER\""
GUARD=$GUARD_SAVED

# ---------------- T 组：耗时 ----------------
ms() { python3 -c 'import time; print(int(time.time() * 1000))'; }
payload_file="$TMP/.payload.json"
timed_avg() {   # $1 cwd · $2 命令串 → 跑 5 次的平均毫秒
  python3 -c 'import json, sys; print(json.dumps({"cwd": sys.argv[1], "tool_name": "Bash", "tool_input": {"command": sys.argv[2]}}))' "$1" "$2" > "$payload_file"
  local t0 t1
  t0=$(ms)
  for _ in 1 2 3 4 5; do ( cd "$NONGIT" && bash "$GUARD" ) < "$payload_file" > /dev/null 2>&1; done
  t1=$(ms)
  echo $(( (t1 - t0) / 5 ))
}
skip_avg=$(timed_avg "$EXT" "ls -la /Users/colar")
deny_avg=$(timed_avg "$EXT" "$STD_COMMIT")
amend_avg=$(timed_avg "$EXT_HEAD" "git commit --amend --no-edit")
echo "timing: 无关命令 ${skip_avg}ms / 署名命中（起 python + git remote）${deny_avg}ms / --amend 沿用（再加 git log）${amend_avg}ms"
# 兜底上限 400ms：机器繁忙时不误红，但抓得住「每条命令都起重查询」这种数量级回归
if [ "$skip_avg" -lt 50 ] && [ "$deny_avg" -lt 400 ] && [ "$amend_avg" -lt 400 ]; then pass=$((pass + 1)); else
  fail=$((fail + 1)); echo "FAIL T1 耗时超上限（无关命令 < 50ms，命中路径 < 400ms）"; fi

# ---------------- 隔离自证 ----------------
if [ "$(shasum "$SELF_REPO_CONFIG" 2>/dev/null)" = "$SELF_SUM_BEFORE" ]; then pass=$((pass + 1)); else
  fail=$((fail + 1)); echo "FAIL ISO 本仓 $SELF_REPO_CONFIG 在测试期间被改动 —— 隔离失效，立刻人工检查"; fi

echo "PASS $pass / FAIL $fail"
[ "$fail" -eq 0 ]
