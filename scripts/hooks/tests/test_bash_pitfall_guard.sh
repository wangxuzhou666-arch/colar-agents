#!/usr/bin/env bash
# bash_pitfall_guard.sh 的判别力自证：正例必须 deny 且落在对的规则上，反例必须放行（零输出）。
#
# 跑法：bash scripts/hooks/tests/test_bash_pitfall_guard.sh
# 变异验证：GUARD=<改坏一条规则的副本> bash 本脚本 → 该规则的正例必须转红，否则用例没有判别力。
#
# 规则 5 / 6 / 7 / 8 / 9 的判定器（pipe_status_check.py / zsh_wordsplit_check.py / zsh_modifier_check.py /
# docker_prune_check.py / git_safety_check.py，其中 pipe_status_check、docker_prune_check、git_safety_check 共用
# shell_segments.py）按 guard 自身所在目录查找，所以变异时要把 guard 副本和这六个 .py 一起拷进同一个临时目录，
# 再改其中一个。规则 5 的变异清单：邻接判定改回「整串有 | 且有 $?」→ 误拦类反例转红；清空末段白名单 → deny 正例转红；
# 去掉 pipestatus / pipefail 豁免 → 对应反例转红；live 判定改看剥引号后的词 → 单引号 / heredoc / bash -c 反例转红。
# 规则 10 / 11 的判定器是 heavy_task_check.py / mem_gate_check.py，也共用 shell_segments.py；规则 11 还要 import 上一级目录的
# heavy_slot.py、worker_bid.py、worker_route.py，并看 worker_run.py 在不在，所以变异副本要按 <临时目录>/hooks/ + <临时目录>/*.py 摆，
# 少了它们规则 11 恒放行、正例全红。
#
# 每条规则至少 2 正 2 反，反例优先覆盖规则本身明写的放行例外（venv 绝对路径、cd 锚定、引号等），
# 因为那些例外才是最容易被后来人"顺手收紧"改坏的部分。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
GUARD=${GUARD:-$HERE/../bash_pitfall_guard.sh}
pass=0
fail=0

# 规则 4 靠 payload 的 cwd 字段判断：BARE_DIR 没有 .venv（相当于漂回裸 home），VENV_DIR 自带 .venv/bin
BARE_DIR=$(mktemp -d)
VENV_DIR=$(mktemp -d)
mkdir -p "$VENV_DIR/.venv/bin"
SCRIPTS_DIR=$(mktemp -d /private/tmp/pitfall-guard.XXXXXX)      # 规则 11 只翻这个目录下的脚本
trap 'rm -rf "$BARE_DIR" "$VENV_DIR" "$SCRIPTS_DIR"' EXIT
GUARD=$(cd "$(dirname "$GUARD")" && pwd)/$(basename "$GUARD")
cd "$BARE_DIR" || exit 1      # 不在 git 仓里：整套 pytest 只在仓里才拦，别的规则拿它当例子的用例不受影响
# 规则 11 看内存读数：默认注入「正常」，否则在内存吃紧的机器上跑，其他规则的放行用例会被它拦成假红
export HEAVY_SLOT_FAKE_FILE=$BARE_DIR/mem_readings
echo "1 50 2 100" > "$HEAVY_SLOT_FAKE_FILE"
unset HEAVY_MIN_FREE_PCT

run_guard() {
  # $1 = 命令串（可多行）· $2 = 可选 cwd（不给则 payload 不带 cwd 字段）
  # → 包成 PreToolUse(Bash) 的 stdin JSON 喂给 guard，
  # 再把 guard 的 JSON 解回 "deny: <reason>" 一行文本（reason 是中文，json.dumps 会转成 \uXXXX，直接 grep 对不上）
  printf '%s' "$1" | CWD="${2:-}" python3 -c 'import json,os,sys
payload = {"tool_name":"Bash","tool_input":{"command":sys.stdin.read()}}
if os.environ["CWD"]:
    payload["cwd"] = os.environ["CWD"]
print(json.dumps(payload))' | bash "$GUARD" | python3 -c 'import json,sys
raw = sys.stdin.read().strip()
if raw:
    out = json.loads(raw)["hookSpecificOutput"]
    print(out["permissionDecision"] + ": " + out["permissionDecisionReason"])'
}

expect_deny() {
  # $1 标签 · $2 命令串 · $3 reason 必含的片段（把 deny 钉到具体哪条规则，防止"被别的规则顺手拦下"冒充通过；空的什么都匹配得上，算失败）· $4 可选 cwd
  local out
  out=$(run_guard "$2" "${4:-}")
  if [ -n "$3" ] && printf '%s' "$out" | grep -q '^deny: ' && printf '%s' "$out" | grep -qF -- "$3"; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[deny] $1"
    echo "   cmd: $2"
    echo "   got: ${out:-<allow>}"
  fi
}

expect_allow() {
  # $1 标签 · $2 命令串 · $3 可选 cwd
  local out
  out=$(run_guard "$2" "${3:-}")
  if [ -z "$out" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[allow] $1"
    echo "   cmd: $2"
    echo "   got: $out"
  fi
}

# ---- 规则 4：相对路径 source .venv / 裸 .venv 可执行 ----
# 放行三条件：cwd 自带 .venv/bin（或 payload 没有 cwd，fail-open）· 命令含 wt run · 命令里已有 cd / pushd。
# 下面所有 allow 例都带 BARE_DIR（cwd 无 .venv），否则会被「读不到 cwd 就放行」冒充通过。
expect_deny  "R4 source .venv/bin/activate"    "source .venv/bin/activate && pytest -q"            "cwd 会漂" "$BARE_DIR"
expect_deny  "R4 裸 .venv/bin/python"          ".venv/bin/python scripts/x.py"                     "cwd 会漂" "$BARE_DIR"
expect_deny  "R4 wt 不带 run 不算锚定"         "bash ~/Desktop/colar-agents/scripts/wt list; .venv/bin/python -m pytest" "cwd 会漂" "$BARE_DIR"
expect_deny  "R4 cd 只是词的一部分不算锚定"    "echo abcd /x; .venv/bin/python -m pytest"           "cwd 会漂" "$BARE_DIR"
expect_allow "R4 绝对路径 .venv"               "/Users/colar/Desktop/proj/.venv/bin/python -m pytest" "$BARE_DIR"
expect_allow "R4 同条命令先 cd 绝对路径"       "cd /Users/colar/Desktop/x && .venv/bin/python -m pytest" "$BARE_DIR"
expect_allow "R4 cd \$(git rev-parse --show-toplevel) 锚定" "cd \$(git rev-parse --show-toplevel) && source .venv/bin/activate" "$BARE_DIR"
expect_allow "R4 wt run 已锚定 cwd"            "bash ~/Desktop/colar-agents/scripts/wt run orchestration env PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest" "$BARE_DIR"
expect_allow "R4 cd \$W 变量目录"              "cd \$W && .venv/bin/python -m pytest a.py" "$BARE_DIR"
expect_allow "R4 cd \"\$W\" 带引号变量目录"    "cd \"\$W\" && .venv/bin/python -m pytest a.py" "$BARE_DIR"
expect_allow "R4 cd ~/x 家目录相对"            "cd ~/Desktop/x && source .venv/bin/activate" "$BARE_DIR"
expect_allow "R4 pushd 也算锚定"               "pushd /Users/colar/Desktop/x >/dev/null && .venv/bin/python -m pytest" "$BARE_DIR"
expect_allow "R4 cwd 自带 .venv/bin"           ".venv/bin/python scripts/x.py" "$VENV_DIR"
expect_allow "R4 cwd 自带 .venv 时 source 也放行" "source .venv/bin/activate && pytest -q" "$VENV_DIR"
expect_allow "R4 payload 没有 cwd 则 fail-open" ".venv/bin/python scripts/x.py"

# ---- 规则 5：管道末段是展示型过滤器，紧接着就判 $? ----
# 命中 = live 的 $? 紧邻在「末段属 tail head cut tee sed tr wc sort cat 的真管道」之后；其余一律放行。
expect_deny  "R5 管道后 echo \$?"              "pytest -q | tail -3; echo \$?"                     "管道"
expect_deny  "R5 tee 后 if [ \$? -ne 0 ]"      $'make 2>&1 | tee log.txt\nif [ $? -ne 0 ]; then exit 1; fi' "管道"
expect_deny  "R5 |& 之后 rc=\$?"               "pytest -q |& tail -3; rc=\$?"                       "管道"
expect_deny  "R5 大写 PIPESTATUS 不豁免"       "pytest | tail -3; echo \${PIPESTATUS[0]:-\$?}"     "管道"
expect_deny  "R5 双引号里的 \$? 是 live"       "pytest | head -5; echo \"rc=\$?\""                  "管道"
expect_deny  "R5 \$? 在 && 之后"               "git status --short | head -10 && echo \$?"         "管道"
expect_deny  "R5 管道断行续写"                 $'pytest -q |\n  tail -3; echo $?'                  "管道"
expect_deny  "R5 here-string 之后换行的管道"    $'cat <<< x\npytest -q | tail -3; echo $?'          "管道末段 tail"
expect_deny  "R5 括号包住的管道"               "(uv run pytest 2>&1 | tail -15); echo \"exit: \$?\"" "管道"
expect_deny  "R5 命令替换包住的管道"           "x=\$(pytest | tail -3); echo \$?"                   "管道"
expect_deny  "R5 deny 文案点名末段"            "pytest -q | tail -3; echo \$?"                     "管道末段 tail"
expect_allow "R5 无管道的 \$?"                 "pytest -q; echo \$?"
expect_allow "R5 管道用 pipestatus"            "pytest -q | tail -3; echo \${pipestatus[1]}"
expect_allow "R5 pipestatus 带 \$? 兜底"       "pytest -q | tail -3; echo \${pipestatus[1]:-\$?}"
expect_allow "R5 heredoc 正文里的 rc=\$?"      $'cat > f.sh <<\'EOF\'\nmake | tee log; echo rc=$?\nEOF\nls | wc -l'
expect_allow "R5 \$? 跟在非管道命令后"         "cmd > f 2>&1; echo exit=\$?; git status | wc -l"
expect_allow "R5 \$? 在管道之前"               "echo exit \$? | tee -a log"
expect_allow "R5 set -o pipefail"              "set -o pipefail; pytest -q | tail -3; echo \$?"
expect_allow "R5 setopt pipefail"              "setopt pipefail; pytest -q | tail -3; echo \$?"
expect_allow "R5 bash -c 单引号里的内层脚本"   "bash -c 'pytest | tail -3; echo \$?'"
expect_allow "R5 单引号里的 \$?"               "pytest | tail -3; echo '\$?'"
expect_allow "R5 反斜杠转义的 \$?"             "pytest | tail -3; echo \\\$?"
expect_allow "R5 || 不是管道"                  "a || b; echo \$?"
expect_allow "R5 \$? 与管道之间隔了别的命令"   "pytest | tail -3; echo done; echo \$?"
expect_allow "R5 管道但没有 \$?"               "grep x f | head -30"
expect_allow "R5 || 链但没有管道"              "command -v x || echo no"
expect_allow "R5 末段 grep 放行"               "git diff --stat | grep -c foo; echo n=\$?"
expect_allow "R5 末段 xargs 放行"              "ls | xargs wc -l; echo \$?"
expect_deny  "R5 管道后接 || 链也是末段码"    "pytest | tail -3 || echo \$?"                      "管道"

# ---- 规则 6：zsh 不对裸 $VAR 分词 ----
# 正例 1 = 2026-09-15 织锦原始实例（grep -rlE 管道赋值 → pytest $FILES，30 路径当 1 参数）
expect_deny  "R6 原始实例 grep -rlE → pytest \$FILES" \
  $'R=/Users/colar/Desktop/创业/fabric-agent-demo\nFILES=$(grep -rlE \'routers\\.hub\' $R/api/tests --include=\'*.py\' | grep -v conftest)\nAPI_ENV=dev $R/.venv/bin/python -m pytest $FILES -q -p no:cacheprovider' \
  "分词"
expect_deny  "R6 find → for f in \$FILES"      "FILES=\$(find src -name '*.py'); for f in \$FILES; do wc -l \$f; done" "分词"
expect_deny  "R6 git diff --name-only → \${CHANGED}" $'CHANGED=$(git diff --name-only HEAD~1)\nnpx eslint ${CHANGED}' "分词"
expect_deny  "R6 反引号 ls → wc -l \$LIST"     "LIST=\`ls docs\`; wc -l \$LIST"                     "分词"
expect_deny  "R6 export + rg -l → pytest \$TESTS" "export TESTS=\$(rg -l 'hub' api/tests); pytest \$TESTS" "分词"
expect_allow "R6 \${=FILES} 已显式分词"        "FILES=\$(find src -name '*.py'); pytest \${=FILES}"
expect_allow "R6 \"\$FILES\" 加引号是有意单参数" "FILES=\$(find src -name '*.py'); pytest \"\$FILES\""
expect_allow "R6 单行生产者 git rev-parse"     "SHA=\$(git rev-parse HEAD); git log \$SHA..HEAD --oneline"
expect_allow "R6 非列表生产者 git log -1"      "MSG=\$(git log -1 --format=%s); git commit -m \$MSG"
expect_allow "R6 echo \$FILES | wc -l 数行是对的" "FILES=\$(find src -name '*.py'); echo \$FILES | wc -l"
expect_allow "R6 内联 \$(find) 会分词"         "pytest \$(find api/tests -name 'test_*.py') -q"
expect_allow "R6 数组 FILES=(\$(find))"        "FILES=(\$(find src -name '*.py')); pytest \$FILES"
expect_allow "R6 整条包在 bash -c 里"          "bash -c 'FILES=\$(find src -name \"*.py\"); pytest \$FILES'"
expect_allow "R6 setopt shwordsplit 已开"      "setopt shwordsplit; FILES=\$(find src -name '*.py'); pytest \$FILES"
expect_allow "R6 [ -n \$FILES ] 不吃列表"      "FILES=\$(find src -name '*.py'); [ -n \$FILES ] && echo ok"
expect_allow "R6 here-string <<< \$FILES"      "FILES=\$(git ls-files '*.py'); while read -r f; do wc -l \$f; done <<< \$FILES"
expect_allow "R6 只赋值不消费"                 "FILES=\$(find src -name '*.py'); COUNT=\$FILES"

# ---- 规则 7：未加花括号的 $NAME:<字母> 被 zsh 当修饰符吃掉 ----
# 正例钉 '${b}:r' 是为了同时验证 NAME / 字母 的提取与提示里的修法，不只是"被拦了"。
# 正例 1 = 2026-10-06 事故原句（:r 吞掉扩展名，15 次 push 全败）
expect_deny  "R7 原始事故 refs/heads/\$b:refs/heads/\$b" "git push origin \"refs/heads/\$b:refs/heads/\$b\"" '${b}:r'
expect_deny  "R7 循环里的同一句"               "for b in feat/x feat/y; do git push origin \"refs/heads/\$b:refs/heads/\$b\"; done" '${b}:r'
expect_deny  "R7 裸（无引号）\$dir:h"          "cd \$dir:h && ls"                                   '${dir}:h'
expect_deny  "R7 下划线开头的名字 \$_tag:e"    "echo \"\$_tag:extra\""                              '${_tag}:e'
expect_deny  "R7 双引号里的撇号不开单引号"     "echo \"it's \$b:r\"; echo 'x'"                      '${b}:r'
expect_deny  "R7 单引号段之后的裸 \$b:t"       "awk '{print \$1}' f; echo \$b:t"                    '${b}:t'
expect_allow "R7 \${b}: 已加花括号"            "git push origin \"refs/heads/\${b}:refs/heads/\${b}\""
expect_allow "R7 \$HOST:\$PORT"                "curl \$HOST:\$PORT/health"
expect_allow "R7 \$HOST:8080"                  "curl \$HOST:8080/health"
expect_allow "R7 PATH=\$PATH:/usr/bin"         "export PATH=\$PATH:/usr/bin"
expect_allow "R7 \"\$a\":rest 引号先于冒号收口" "echo \"\$a\":rest"
expect_allow "R7 \$1:x 位置参数"               "echo \$1:x \"\$2:y\""
expect_allow "R7 \$b: 冒号后跟空格"            "echo \"\$b: running\""
expect_allow "R7 \${b:-x} 默认值语法"          "echo \"\${b:-x}\""
expect_allow "R7 \${arr[@]} 数组展开"          "for x in \"\${arr[@]}\"; do echo \"\${x}:ok\"; done"
expect_allow "R7 \\\$ 转义的美元符"            "echo \"\\\$b:r\""
expect_allow "R7 单引号 awk \$NF\":\"\$2"      "awk '{print \$NF\":\"\$2}' f"
expect_allow "R7 单引号 perl 脚本里的 \$x:r"   "perl -e 'print \$x:r'"
expect_allow "R7 单引号 sed 脚本里的 \$x:h"    "sed 's/\$x:h/y/' f"
expect_allow "R7 单引号不平衡则放行不猜"       "echo 'unterminated \$b:r"

# ---- 规则 8：会删镜像 / build cache 的 docker 全局清理 ----
# 正例钉「命中 <标签>」，同时验证判定器认出的是哪一类，不只是"被拦了"。
# 正例 1 = 2026-10-07 事故原句（删掉 colar/pptagent-lab:v1d-f60543fb…，B3 硬阻塞）
expect_deny  "R8 原始事故 image prune -a -f; builder prune -a -f" "docker image prune -a -f; docker builder prune -a -f" "命中 docker image prune -a"
expect_deny  "R8 image prune -af"              "docker image prune -af"                             "命中 docker image prune -a"
expect_deny  "R8 image prune -fa"              "docker image prune -fa"                             "命中 docker image prune -a"
expect_deny  "R8 image prune --all --force"    "docker image prune --all --force"                   "命中 docker image prune -a"
expect_deny  "R8 -a 配 --filter 也不豁免"      "docker image prune -a --filter until=24h -f"        "命中 docker image prune -a"
expect_deny  "R8 system prune -af"             "docker system prune -af"                            "命中 docker system prune -a"
expect_deny  "R8 system prune --all"           "docker system prune --all --volumes"                "命中 docker system prune -a"
expect_deny  "R8 builder prune -a -f"          "docker builder prune -a -f"                         "命中 docker builder prune -a"
expect_deny  "R8 buildx prune --all --force"   "docker buildx prune --all --force"                  "命中 docker buildx prune -a"
expect_deny  "R8 buildx --builder x prune -a"  "docker buildx --builder desktop-linux prune -af"    "命中 docker buildx prune -a"
expect_deny  "R8 docker rmi 指定镜像"          "docker rmi colar/pptagent-lab:v1d"                  "命中 docker rmi"
expect_deny  "R8 docker image rm"              "docker image rm -f 4a875bff"                        "命中 docker image rm"
expect_deny  "R8 docker image remove 别名"     "docker image remove f29eecdc"                       "命中 docker image remove"
expect_deny  "R8 ; 之后"                       "docker ps; docker system prune -af"                 "命中 docker system prune -a"
expect_deny  "R8 && 之后"                      "df -h && docker image prune -af"                    "命中 docker image prune -a"
expect_deny  "R8 | 之后"                       "yes | docker system prune -a"                       "命中 docker system prune -a"
expect_deny  "R8 | xargs docker rmi"           "docker images -q | xargs -n 1 docker rmi"           "命中 docker rmi"
expect_deny  "R8 换行分隔的第二行"             $'df -h\ndocker builder prune -a -f'                 "命中 docker builder prune -a"
expect_deny  "R8 here-string 之后换行"          $'cat <<< x\ndocker system prune -af'               "命中 docker system prune -a"
expect_deny  "R8 反斜杠续行"                   $'docker builder prune \\\n  --all -f'               "命中 docker builder prune -a"
expect_deny  "R8 env 赋值前缀"                 "DOCKER_HOST=unix:///var/run/docker.sock docker image prune -af" "命中 docker image prune -a"
expect_deny  "R8 --context xxx"                "docker --context colima image prune -a -f"          "命中 docker image prune -a"
expect_deny  "R8 -H tcp://…"                   "docker -H tcp://127.0.0.1:2375 system prune -af"    "命中 docker system prune -a"
expect_deny  "R8 --host=… rmi"                 "docker --host=unix:///x.sock rmi abc"               "命中 docker rmi"
expect_deny  "R8 sudo / 绝对路径 docker"       "sudo /usr/local/bin/docker rmi abc"                 "命中 docker rmi"
expect_deny  "R8 bash -c 包裹"                 "bash -c 'docker image prune -af'"                   "命中 docker image prune -a"
expect_deny  "R8 if 条件里"                    "if docker system prune -af; then echo ok; fi"       "命中 docker system prune -a"
expect_deny  "R8 \$(…) 命令替换里"             "echo \$(docker rmi abc)"                            "命中 docker rmi"
expect_deny  "R8 放行前缀只管紧跟的那一条"     "ALLOW_DOCKER_PRUNE=1 docker image prune -af && docker rmi abc" "命中 docker rmi"
expect_deny  "R8 放行值必须是 1"               "ALLOW_DOCKER_PRUNE=0 docker rmi abc"                "命中 docker rmi"
expect_deny  "R8 export 不是放行（非全局开关）" "export ALLOW_DOCKER_PRUNE=1; docker image prune -af" "命中 docker image prune -a"
expect_allow "R8 放行前缀 + image prune -a"    "ALLOW_DOCKER_PRUNE=1 docker image prune -a -f"
expect_allow "R8 放行前缀在 sudo 之前的赋值"   "sudo ALLOW_DOCKER_PRUNE=1 docker rmi abc"
expect_allow "R8 不带 -a 的 image prune"       "docker image prune -f"
expect_allow "R8 不带 -a 的 prune + --filter"  "docker image prune --filter until=24h -f"
expect_allow "R8 不带 -a 的 system prune"      "docker system prune -f"
expect_allow "R8 builder prune --reserved-space" "docker builder prune --reserved-space 10GB -f"
expect_allow "R8 container prune 不删镜像"     "docker container prune -f"
expect_allow "R8 docker ps -a 的 -a"           "docker ps -a"
expect_allow "R8 docker images -a"             "docker images -a"
expect_allow "R8 image ls --digests"           "docker image ls --digests | grep pptagent"
expect_allow "R8 inspect"                      "docker inspect colar/pptagent-lab:v1d && docker image inspect abc"
expect_allow "R8 --help"                       "docker image prune -a --help"
expect_allow "R8 grep 参数里的字样"            "grep -rn \"docker image prune -a\" /Users/colar/x/RUNBOOK.md"
expect_allow "R8 rg 单引号里的字样"            "rg 'docker rmi|docker system prune -af' docs/"
expect_allow "R8 echo 未加引号也只是参数"      "echo docker rmi abc"
expect_allow "R8 commit message 里提到"        "git commit -m \"docs: never run docker system prune -af\""
expect_allow "R8 注释里"                       "docker image ls # 别跑 docker system prune -af"
expect_allow "R8 heredoc 正文里"               $'cat > /Users/colar/x/RUNBOOK.md <<\'EOF\'\n不要运行 docker image prune -a\ndocker rmi abc\nEOF\necho done'
expect_allow "R8 docker run -a stdout 不是 prune" "docker run --rm -a stdout alpine echo hi"

# ---- 规则 9：跳过仓库钩子（--no-verify）/ 强推 ----
# 正例钉「命中 <标签>」：同时验证判定器认出的是哪一类、哪个旗标，不只是"被拦了"。
expect_deny  "R9 commit --no-verify"           "git commit --no-verify -m wip"                      "命中 git commit --no-verify"
expect_deny  "R9 commit -n"                    "git commit -n -m wip"                               "命中 git commit -n"
expect_deny  "R9 commit -anm 合写"             "git commit -anm wip"                                "命中 git commit -n"
expect_deny  "R9 -C 目录 + && 之后"            "git add -A && git -C /Users/colar/x commit --no-verify -m x" "命中 git commit --no-verify"
expect_deny  "R9 merge --no-verify"            "git merge --no-verify origin/main"                  "命中 git merge --no-verify"
expect_deny  "R9 push --no-verify"             "git push --no-verify origin feat/x"                 "命中 git push --no-verify"
expect_deny  "R9 push --force"                 "git push --force origin feat/x"                     "命中 git push --force"
expect_deny  "R9 push -f"                      "git push -f origin feat/x"                          "命中 git push -f"
expect_deny  "R9 push -uf 合写"                "git push -uf origin feat/x"                         "命中 git push -f"
expect_deny  "R9 --force-with-lease"           "git push --force-with-lease origin feat/x"          "命中 git push --force-with-lease"
expect_deny  "R9 --force-with-lease=ref:sha"   "git push --force-with-lease=feat/x:abc123 origin feat/x" "命中 git push --force-with-lease"
expect_deny  "R9 --force-if-includes"          "git push --force-if-includes origin feat/x"         "命中 git push --force-if-includes"
expect_deny  "R9 +refspec"                     "git push origin +feat/x"                            "命中 git push +feat/x"
expect_deny  "R9 引号里的 +refspec 照样是 refspec" "git push origin \"+HEAD:refs/heads/feat/x\""   "命中 git push +HEAD:refs/heads/feat/x"
expect_deny  "R9 旗标写在位置参数之后"         "cd /Users/colar/x && git push origin HEAD --force"  "命中 git push --force"
expect_deny  "R9 -c k=v 全局选项之后"          "git -c core.editor=true push -f origin x"           "命中 git push -f"
expect_deny  "R9 bash -c 包裹"                 "bash -c 'git push -f origin x'"                     "命中 git push -f"
expect_deny  "R9 for 循环里"                   "for b in a b; do git push -f origin \$b; done"      "命中 git push -f"
expect_deny  "R9 放行前缀只管紧跟的那一条"     "ALLOW_GIT_FORCE=1 git push -f origin x && git push -f origin y" "命中 git push -f"
expect_deny  "R9 export 不是放行（非全局开关）" "export ALLOW_GIT_FORCE=1; git push -f origin x"    "命中 git push -f"
expect_deny  "R9 放行值必须是 1"               "ALLOW_GIT_FORCE=0 git push -f origin x"             "命中 git push -f"
expect_deny  "R9 强推的前缀不放行跳钩子"       "ALLOW_GIT_FORCE=1 git push --no-verify origin x"    "命中 git push --no-verify"
expect_deny  "R9 跳钩子的前缀不放行强推"       "ALLOW_NO_VERIFY=1 git push --no-verify --force origin x" "命中 git push --force"
expect_allow "R9 ALLOW_GIT_FORCE=1 放行强推"   "ALLOW_GIT_FORCE=1 git push --force-with-lease origin x"
expect_allow "R9 ALLOW_NO_VERIFY=1 放行跳钩子" "ALLOW_NO_VERIFY=1 git commit --no-verify -m x"
expect_allow "R9 放行前缀在 sudo 之后的赋值"   "sudo ALLOW_GIT_FORCE=1 git push -f origin x"
expect_allow "R9 push -n 是 --dry-run"         "git push -n origin feat/x"
expect_allow "R9 --dry-run 演习不拦"           "git push --dry-run --force origin feat/x"
expect_allow "R9 --delete 删远端分支"          "git push origin --delete feat/x"
expect_allow "R9 -d 删远端分支"                "git push origin -d feat/x"
expect_allow "R9 :分支 删远端分支"             "git push origin :feat/x"
expect_allow "R9 普通推送 -u"                  "git push -u origin feat/x"
expect_allow "R9 -o 的值不是旗标"              "git push -o ci.skip origin feat/x"
expect_allow "R9 --no-force-with-lease 是取消" "git push --no-force-with-lease origin feat/x"
expect_allow "R9 commit -mn：n 是 message"     "git commit -mn"
expect_allow "R9 commit -uno：no 是 -u 的值"   "git commit -uno -m x"
expect_allow "R9 commit --verify"              "git commit --verify -m x"
expect_allow "R9 commit message 里提到"        "git commit -m \"docs: never use --no-verify or git push --force\""
expect_allow "R9 merge -n 是 --no-stat"        "git merge -n origin/main"
expect_allow "R9 git stash push 不是 push"     "git stash push -m wip"
expect_allow "R9 fetch --force 不碰远端"       "git fetch --force origin"
expect_allow "R9 grep 参数里的字样"            "grep -rn \"git push --force\" /Users/colar/x/docs"
expect_allow "R9 echo 未加引号也只是参数"      "echo git push --force"
expect_allow "R9 heredoc 正文里"               $'cat > /Users/colar/x/AGENTS.md <<\'EOF\'\n禁止 git push --force 与 git commit --no-verify\nEOF\necho done'
expect_deny  "R9 here-string 之后换行"          $'cat <<< x\ngit push --force origin feat/x'        "命中 git push --force"
expect_deny  "R9 here-string 之后同一行（对照）" "cat <<< x; git push --force origin feat/x"          "命中 git push --force"
expect_deny  "R9 here-string 的词是反引号替换"  "cat <<< \`git push --force origin feat/x\`"         "命中 git push --force"
expect_deny  "R9 here-string 与 heredoc 混用，定界符之后" $'cat <<< x <<\'EOF\'\n正文\nEOF\ngit push --force origin feat/x' "命中 git push --force"
expect_allow "R9 here-string 之后真 heredoc 的正文里" $'cat <<< x\ncat > /Users/colar/x/AGENTS.md <<\'EOF\'\ngit push --force origin feat/x\nEOF\necho done'
expect_allow "R9 here-string 的词只是字面量"    "cat <<< \"git push --force\""
expect_allow "R9 here-string 的词不是旗标"      "git commit -m x <<< --no-verify"
expect_allow "R9 --help"                       "git push --force --help"

# ---- 规则 9（续）：换钩子目录 core.hooksPath 同属跳钩子，push --mirror 同属强推 ----
# 唯一放行的是本仓配置（默认 / --local）里原样的 .githooks：织锦 SessionStart 钩子每次开会话都跑那一句（反例第一条照抄原句）。
# 键不分大小写（git 本身就不分）；-c / --config-env 不看值，任何子命令都拦。
expect_deny  "R9 -c core.hooksPath=… 换钩子目录" "git -c core.hooksPath=/dev/null commit -m wip"     "命中 git -c core.hooksPath=/dev/null"
expect_deny  "R9 -c 键全小写 core.hookspath"   "git -c core.hookspath=/tmp/empty push origin feat/x" "命中 git -c core.hookspath=/tmp/empty"
expect_deny  "R9 -c 键全大写"                  "git -c CORE.HOOKSPATH=/tmp/empty merge origin/main"  "命中 git -c CORE.HOOKSPATH=/tmp/empty"
expect_deny  "R9 -c 不看值：设成 .githooks 也拦" "git -c core.hooksPath=.githooks commit -m x"       "命中 git -c core.hooksPath=.githooks"
expect_deny  "R9 -c 不限子命令（rebase 跑 pre-rebase）" "git -c core.hooksPath=/dev/null rebase origin/main" "命中 git -c core.hooksPath=/dev/null"
expect_deny  "R9 -c 空值、写在 -C 目录之后"    "git -C /Users/colar/x -c core.hooksPath= commit -m x" "命中 git -c core.hooksPath=："
expect_deny  "R9 --config-env=键=变量"         "git --config-env=core.hooksPath=HOOKS_DIR commit -m x" "命中 git --config-env=core.hooksPath=HOOKS_DIR"
expect_deny  "R9 --config-env 键=变量 分开写"  "git --config-env core.hooksPath=HOOKS_DIR push origin feat/x" "命中 git --config-env core.hooksPath=HOOKS_DIR"
expect_deny  "R9 config 指走钩子目录"          "git config core.hooksPath /dev/null"                "命中 git config core.hooksPath /dev/null"
expect_deny  "R9 config --local 指走"          "git config --local core.hooksPath .git/hooks-off"   "命中 git config core.hooksPath .git/hooks-off"
expect_deny  "R9 config --global 指走"         "git config --global core.hooksPath /tmp/no-hooks"   "命中 git config --global core.hooksPath /tmp/no-hooks"
expect_deny  "R9 config -f <文件> 吃值"        "git config -f .git/config core.hooksPath /tmp/x"    "命中 git config -f core.hooksPath /tmp/x"
expect_deny  "R9 config --type <类型> 吃值"    "git config --type path core.hooksPath /tmp/x"       "命中 git config core.hooksPath /tmp/x"
expect_deny  "R9 config 键大小写混写"          "git config Core.HooksPath /tmp/x"                   "命中 git config core.hooksPath /tmp/x"
expect_deny  "R9 config 设成空值"              "git config core.hooksPath ''"                       "命中 git config core.hooksPath："
expect_deny  "R9 config 放行只认原样 .githooks" "git config core.hooksPath ./.githooks"             "命中 git config core.hooksPath ./.githooks"
expect_deny  "R9 config 在 && 之后"            "cd /Users/colar/x && git config core.hooksPath /dev/null" "命中 git config core.hooksPath /dev/null"
expect_deny  "R9 config --unset"               "git config --unset core.hooksPath"                  "命中 git config --unset core.hooksPath"
expect_deny  "R9 config --local --unset-all"   "git config --local --unset-all core.hooksPath"      "命中 git config --unset core.hooksPath"
expect_deny  "R9 config set 子命令（git 2.46+）" "git config set core.hooksPath /dev/null"          "命中 git config core.hooksPath /dev/null"
expect_deny  "R9 config unset 子命令（git 2.46+）" "git config unset core.hooksPath"                "命中 git config --unset core.hooksPath"
expect_deny  "R9 换钩子目录不认强推的前缀（config）" "ALLOW_GIT_FORCE=1 git config --unset core.hooksPath" "命中 git config --unset core.hooksPath"
expect_deny  "R9 换钩子目录不认强推的前缀（-c）" "ALLOW_GIT_FORCE=1 git -c core.hooksPath=/dev/null commit -m x" "命中 git -c core.hooksPath=/dev/null"
expect_deny  "R9 ALLOW_NO_VERIFY=1 不放行同条强推" "ALLOW_NO_VERIFY=1 git -c core.hooksPath=/dev/null push --force origin x" "命中 git push --force"
expect_deny  "R9 --mirror"                     "git push --mirror origin"                           "命中 git push --mirror"
expect_deny  "R9 --mirror 写在远端之后"        "git push git@github.com:x/y.git --mirror"           "命中 git push --mirror"
expect_deny  "R9 --mirror 不认跳钩子的前缀"    "ALLOW_NO_VERIFY=1 git push --mirror origin"         "命中 git push --mirror"
expect_allow "R9 config SessionStart 原句 .githooks" "git config core.hooksPath .githooks >/dev/null 2>&1 || true"
expect_allow "R9 config --local 设成 .githooks" "git config --local core.hooksPath .githooks"
expect_allow "R9 config set 子命令设成 .githooks" "git config set core.hooksPath .githooks"
expect_allow "R9 config --get core.hooksPath"  "git config --get core.hooksPath"
expect_allow "R9 config 不带值是读"            "git config core.hooksPath"
expect_allow "R9 config --get 带值正则仍是读"  "git config --get core.hooksPath '^\\.githooks\$' || git config core.hooksPath .githooks"
expect_allow "R9 config --list | grep"         "git config --list --show-origin | grep -i hookspath"
expect_allow "R9 config 别的键不拦"            "git config user.email bot@example.com && git config --get core.hooksPath"
expect_allow "R9 -c 别的键不拦"                "git -c user.name=bot commit -m x"
expect_allow "R9 ALLOW_NO_VERIFY=1 放行 -c 换钩子目录" "ALLOW_NO_VERIFY=1 git -c core.hooksPath=/dev/null commit -m x"
expect_allow "R9 ALLOW_NO_VERIFY=1 放行 config 换钩子目录" "ALLOW_NO_VERIFY=1 git config core.hooksPath /dev/null"
expect_allow "R9 ALLOW_GIT_FORCE=1 放行 --mirror" "ALLOW_GIT_FORCE=1 git push --mirror origin"
expect_allow "R9 --mirror --dry-run 演习不拦"  "git push --mirror --dry-run origin"
expect_allow "R9 --delete 写在远端之前"        "git push --delete origin feat/x"
expect_allow "R9 commit message 里提到 hooksPath / --mirror" "git commit -m \"docs: never run git -c core.hooksPath=/dev/null or git push --mirror\""
expect_allow "R9 grep 参数里的 core.hooksPath" "grep -rn \"core.hooksPath /dev/null\" /Users/colar/x/docs"
expect_allow "R9 heredoc 正文里的 hooksPath / --mirror" $'cat > /Users/colar/x/AGENTS.md <<\'EOF\'\n禁止 git config core.hooksPath /dev/null 与 git push --mirror\nEOF\necho done'
# 作用域：本仓配置以外（--global / --system / --worktree / --file / -f）设 core.hooksPath 不看值都拦——
# 全局设成相对路径 .githooks，本机所有没有 .githooks 目录的仓就整体不跑钩子。每个作用域旗标两个方向各一条：设成 .githooks 必拦、只读必放。
expect_deny  "R9 scope --global 设成 .githooks 也拦" "git config --global core.hooksPath .githooks"   "命中 git config --global core.hooksPath .githooks"
expect_deny  "R9 scope --system 设成 .githooks 也拦" "git config --system core.hooksPath .githooks"   "命中 git config --system core.hooksPath .githooks"
expect_deny  "R9 scope --worktree 设成 .githooks 也拦" "git config --worktree core.hooksPath .githooks" "命中 git config --worktree core.hooksPath .githooks"
expect_deny  "R9 scope --file <文件> 设成 .githooks 也拦" "git config --file .git/config core.hooksPath .githooks" "命中 git config --file core.hooksPath .githooks"
expect_deny  "R9 scope --file=<文件> 紧贴写"   "git config --file=/Users/colar/.gitconfig core.hooksPath .githooks" "命中 git config --file core.hooksPath .githooks"
expect_deny  "R9 scope -f <文件> 设成 .githooks 也拦" "git config -f /Users/colar/.gitconfig core.hooksPath .githooks" "命中 git config -f core.hooksPath .githooks"
expect_deny  "R9 scope set --global（git 2.46+）" "git config set --global core.hooksPath .githooks" "命中 git config --global core.hooksPath .githooks"
expect_deny  "R9 scope 不认强推的前缀"         "ALLOW_GIT_FORCE=1 git config --global core.hooksPath .githooks" "命中 git config --global core.hooksPath .githooks"
expect_allow "R9 scope ALLOW_NO_VERIFY=1 放行 --global" "ALLOW_NO_VERIFY=1 git config --global core.hooksPath .githooks"
expect_allow "R9 scope --global --get 是读"    "git config --global --get core.hooksPath"
expect_allow "R9 scope --global 不带值是读"    "git config --global core.hooksPath"
expect_allow "R9 scope --system --get-all 是读" "git config --system --get-all core.hooksPath"
expect_allow "R9 scope --worktree --show-origin 是读" "git config --worktree --show-origin core.hooksPath"
expect_allow "R9 scope --file <文件> --get 是读" "git config --file .git/config --get core.hooksPath"
expect_allow "R9 scope -f <文件> 不带值是读"   "git config -f /Users/colar/.gitconfig core.hooksPath"
expect_allow "R9 scope --global --list | grep 是读" "git config --global --list | grep -i hookspath"
expect_allow "R9 scope get --global（git 2.46+）是读" "git config get --global core.hooksPath"

# ---- 规则 10：没走全机重任务槽的多 worker pytest ----
# 变异清单：删掉 heavy_slot.py 放行 → 「已走槽」反例转红；SERIAL 清空 → 「-n 1」反例转红；
# 不认 python -m pytest → 对应正例转红；shell_segments 的 RUNNERS 去掉 wt → 「wt run」正例转红。
expect_deny  "R10 pytest -n auto"               "pytest -n auto api/tests"                                   "命中 pytest -n auto"
expect_deny  "R10 .venv python -m pytest -n 6"  "/Users/colar/x/.venv/bin/python -m pytest -n 6 api/tests experiments scripts" "命中 pytest -n 6"
expect_deny  "R10 -nauto 紧贴写"                "cd /Users/colar/x && pytest -nauto --cov=src"              "命中 pytest -n auto"
expect_deny  "R10 --numprocesses=logical"       "python3 -m pytest --numprocesses=logical"                  "命中 pytest -n logical"
expect_deny  "R10 赋值前缀 + && 之后"           "cd /Users/colar/x && PYTHON_DOTENV_DISABLED=1 .venv/bin/pytest -n 4 -q" "命中 pytest -n 4"
expect_deny  "R10 wt run 包着"                  "wt run fab-line .venv/bin/python -m pytest -n auto api/tests" "命中 pytest -n auto"
expect_deny  "R10 uv run 包着"                  "uv run pytest -n 8"                                        "命中 pytest -n 8"
expect_deny  "R10 bash -c 包着"                 "bash -c 'pytest -n auto tests'"                             "命中 pytest -n auto"
expect_deny  "R10 here-string 之后换行"         $'cat <<< x\npytest -n auto api/tests'                       "命中 pytest -n auto"
expect_allow "R10 已走槽"                       "python3 /Users/colar/Desktop/colar-agents/scripts/heavy_slot.py run --priority gate --label x -- pytest -n auto api/tests"
expect_allow "R10 已走槽（.venv python 起槽）"  "/Users/colar/x/.venv/bin/python /Users/colar/Desktop/colar-agents/scripts/heavy_slot.py run -- /Users/colar/x/.venv/bin/python -m pytest -n 6"
expect_allow "R10 -n 1 是串行"                  "pytest -n 1 api/tests/test_x.py"
expect_allow "R10 -n 0 是串行"                  "python -m pytest -n 0 -q"
expect_allow "R10 单进程 + --cov 不拦"          "pytest --cov=src api/tests/test_x.py"
expect_allow "R10 --help"                       "pytest -n auto --help"
expect_allow "R10 grep 参数里提到"              "grep -rn \"pytest -n auto\" /Users/colar/x/scripts"
expect_allow "R10 heredoc 正文里提到"           $'cat > /Users/colar/x/NOTES.md <<\'EOF\'\n别直接跑 pytest -n auto\nEOF\necho done'
expect_allow "R10 别的命令的 -n"                "git log -n 5 && pytest api/tests/test_x.py"
expect_deny  "R10 uv run 带选项"                "uv run -q --with pytest-xdist pytest -n 8"                  "命中 pytest -n 8"
expect_deny  "R10 wt run 里再包 env"            "wt run fab-line env A=1 .venv/bin/python -m pytest -n auto" "命中 pytest -n auto"
expect_deny  "R10 /usr/bin/time 包着"           "/usr/bin/time -l pytest -n 4"                               "命中 pytest -n 4"

# ---- 规则 11：内存吃紧时，没走放行口就起新的脚本 / 测试 / 容器 ----
# 读数全部走 HEAVY_SLOT_FAKE_FILE 注入（压力 空闲% swap 磁盘），不看本机真实内存；mem 换读数，本节末尾换回正常。
# 变异清单（每条都已验证会转红）：
#   memory_refusal 或 guard 粗筛的压力判据反向，只改一层 → 压力不正常而空闲充足的拦截各条、「粗筛口径」红。读数正常的放行用例
#     不红（只有粗筛反向时「正常时不起判定器」红）：两层都说吃紧才会拦，没改的那层遮住了错误；两层同时反向，各规则里要起脚本的
#     放行用例才跟着红；
#   memory_refusal 的压力判据只认 2 → 只有「危急但空闲充足」两条红；
#   heavy_slot 的默认阈值改成 25 而 guard 没跟着改 → 「粗筛口径」红；
#   内联类返回 SCRIPT → 「警告级放行内联」红；NEVER_GATED 清空 → 白名单与已走槽两组红；
#   只拦脚本类的开关去掉（危急级也只拦 SCRIPT）→ 「危急级拦内联」红；resolve 恒返回原词 → $PY 事故原句红；
#   重定向不剥离 → 放行内联的两组里带 < 的两条红；
#   shell_segments 的 RUNNERS 去掉 wt → 脚本类用例表里 wt run 那条红（规则 10 的「wt run」也红）；
#   guard 去掉粗筛 → 「正常时不起判定器」红；
#   危急级提示的条件恒假 → 「危急级提示」「内联被拦时指向 Edit / Write」红；只去掉看种类的那半 → 「两次读数之间升到危急」红；
#     只去掉看压力的那半 → 「危急级提示」两条红；
#   heavy_slot 的 RUNNING_MAX 或两个等待上限改了而提示没跟着改 → 「警告级提示说清等多久」「CPU 满：提示说清等多久」红。
WARN="2 50 3 100" LOW_FREE="1 19 3 100" CRITICAL="4 8 7 100"
SLOT_PY='python3 $HOME/Desktop/colar-agents/scripts/heavy_slot.py'
# 每行：该被点名的那一段 ⇥ 整条命令。前七条是两次整机压垮的原文形态
mem_script_cases=$(cat <<'CASES'
python dp2_run.py	cd /some/dir && mkdir -p gt && python dp2_run.py
$PY $P/colorist/e3.py	P=/x; cd $P/ccdgrain_sk; PY=$P/bench/venv/bin/python; $PY $P/colorist/e3.py 2>&1 | grep -v Warn
.venv/bin/python ../skface/t.py	cd /x/work; .venv/bin/python ../skface/t.py 2>&1 | tail -30
python3 sim/mutate.py	cd /x && python3 sim/mutate.py
python3 mut2.py	MUT_TMP=$PWD/muttmp JOBS=8 python3 mut2.py $PWD/snap/scripts/hooks > mut_all.out 2>&1
python3 gen_new.py	time python3 gen_new.py 777001 4000 dev/scripts/hooks 2>&1 | tail -6
.venv/bin/python -m pytest	PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q -p no:cacheprovider api/tests/test_deploy_guards.py
python3 -u -X faulthandler x.py	python3 -u -X faulthandler x.py
python3 -Im pkg.mod	python3 -Im pkg.mod --flag
python3 -W ignore x.py	python3 -W ignore x.py -c not_inline
/opt/homebrew/bin/python3.12 x.py	/opt/homebrew/bin/python3.12 x.py
$PY x.py	export PY=/x/.venv/bin/python; "$PY" x.py
python3 $T	T=/x/train.py; python3 $T
node x.js	node x.js
node -r dotenv/config x.mjs	node -r dotenv/config x.mjs
node --test	node --test
pytest -q	pytest -q api/tests/test_x.py
npm run build	npm run build
npm --prefix /x test	npm --prefix /x test
pnpm --filter web build	cd /x && pnpm --filter web build
yarn start	yarn start
npx vitest	npx vitest run
make -j4 all	make -j4 all
bun test	bun test
bun x.ts	bun x.ts
deno task dev	deno task dev
cargo build	cargo build --release
go test	go test ./...
swift build	swift build
uvicorn app:app	uvicorn app:app --port 8000
docker run	docker run --rm img
docker --context colima build	docker --context colima build -t x .
docker buildx build	docker buildx build -t x .
docker compose -f a.yml up	docker compose -f a.yml up -d
docker-compose up	docker-compose up
.venv/bin/mypy src	cd /x && .venv/bin/mypy src
node_modules/.bin/tsc	node_modules/.bin/tsc -p .
uv run pytest	uv run pytest -q tests/test_x.py
uv run -q --with numpy python x.py	uv run -q --with numpy python x.py
uv run spikes/x.py	uv run spikes/x.py
uv run -m pkg.mod	uv run -m pkg.mod
poetry run python x.py	poetry run python x.py
wt run fab-line env A=1 .venv/bin/python x.py	wt run fab-line env A=1 .venv/bin/python x.py
python x.py	sudo timeout 60 env A=1 python x.py
python x.py	bash -c 'cd /y && python x.py'
/x/bin/python3 -B collect.py	/usr/bin/time -l /x/bin/python3 -B collect.py
/x/.venv/bin/python x.py	sandbox-exec -p '(version 1)(allow default)' /x/.venv/bin/python x.py
python b.py	python3 $HOME/Desktop/colar-agents/scripts/heavy_slot.py admit --label a -- python a.py && python b.py
python3 y.py	python3 $HOME/Desktop/colar-agents/scripts/heavy_slot.py admit --label y -- cd /x && python3 y.py
CASES
)
mem_inline_cases=$(cat <<'CASES'
python3 -c	python3 -c "print(1)"
python3 -Bc	cd /x && python3 -Bc 'import json; print(json.dumps({}))'
python3	cat x.py | python3
python3	python3 > /x/out.txt 2>&1 < /x/in.py
uv run python -c	uv run python -c "print(1)"
node -e	node -e "console.log(1)"
node	node --input-type=module < /x/a.mjs
python3 -m json.tool	curl -s http://127.0.0.1/x | python3 -m json.tool
.venv/bin/ruff check	cd /x && .venv/bin/ruff check src
CASES
)
# 任何读数都不拦：白名单、已走槽 / 放行口、不起项目代码的命令、只是提到
mem_never_cases=$(cat <<'CASES'
node /Users/colar/code/session-board/scripts/todo.mjs done 1
node ~/code/session-board/scripts/todo.mjs set "跑 python3 mut2.py" "收尾"
T=~/code/session-board/scripts/todo.mjs; node $T done 1
python3 $HOME/Desktop/colar-agents/scripts/heavy_slot.py status
python3 $HOME/Desktop/colar-agents/scripts/heavy_slot.py run --priority gate --label x -- pytest -n auto api/tests
cd /x && MUT_TMP=$PWD/muttmp JOBS=8 python3 $HOME/Desktop/colar-agents/scripts/heavy_slot.py admit --label mut -- python3 mut2.py $PWD/snap > mut_all.out 2>&1
H=$HOME/Desktop/colar-agents/scripts/heavy_slot.py; python3 $H admit --label x -- python3 x.py
python3 $HOME/Desktop/colar-agents/scripts/worker_run.py status
W=$HOME/Desktop/colar-agents/scripts/worker_run.py; cd /x && python3 $W run --mem 12G --label x -- .venv/bin/pytest -n 8 api/tests
/x/.venv/bin/python -u /Users/colar/Desktop/colar-agents/scripts/mem_watchdog.py --once
git status --short && git log -n 5
gh pr view 12 --json title
ls -la /x; grep -rn foo /x | sed -n 1,20p; cat /x/a.py | head -5
curl -s http://127.0.0.1:4317/api
grep -n "python3 mut2.py" notes.md
echo python3 mut2.py
git commit -m "chore: run python3 mut2.py under the slot"
ls # python3 mut2.py
python3 --version; node -v; npm --version; pytest --version
npm ls; npm view react version
docker ps -a; docker compose down; docker compose -f a.yml logs web; docker image ls
source /x/.venv/bin/activate
CASES
)
mem_heredoc_edit=$'python3 - <<\'PY\'\nfrom pathlib import Path\np = Path("/x/a.md")\np.write_text(p.read_text().replace("a", "b"))\nPY'
mem_heredoc_mention=$'cat > /x/run.md <<\'EOF\'\npython3 mut2.py\nnpm run build\nEOF\necho done'

mem() { echo "$1" > "$HEAVY_SLOT_FAKE_FILE"; }
expect_mem() {  # $1 deny|allow · $2 读数 · $3 用例表（deny 表带「点名的段」列）
  local segment command
  mem "$2"
  while IFS=$'\t' read -r segment command; do
    case "$1" in
      deny)  expect_deny  "R11 读数「$2」" "$command" "先别直接起：$segment" ;;
      allow) expect_allow "R11 读数「$2」" "${command:-$segment}" ;;
    esac
  done <<< "$3"
}
expect_mem allow "1 50 2 100"  "$mem_script_cases"
expect_mem allow "1 50 2 100"  "$mem_inline_cases"
expect_mem deny  "$WARN"       "$mem_script_cases"
expect_mem allow "$WARN"       "$mem_inline_cases"
expect_mem allow "$WARN"       "$mem_never_cases"
expect_mem deny  "$LOW_FREE"   "$(head -n 7 <<< "$mem_script_cases")"
expect_mem allow "$LOW_FREE"   "$mem_inline_cases"
expect_mem deny  "$CRITICAL"   "$mem_script_cases"
expect_mem deny  "$CRITICAL"   "$mem_inline_cases"
expect_mem allow "$CRITICAL"   "$mem_never_cases"
# 空闲给足，只剩压力判据能拦：$CRITICAL 的空闲只有 8%，压力判据坏了会被空闲判据顺手拦下。期望值写死，不像后面「粗筛口径」那组
# 由 memory_refusal 现算——函数自己错了，那组两边一起错
mem "4 50 7 100"
expect_deny  "R11 危急但空闲充足：拦脚本类"         "python3 x.py"      "先别直接起：python3 x.py"
expect_deny  "R11 危急但空闲充足：拦内联类"         "python3 -c 'print(1)'" "先别直接起：python3 -c"
mem "2 50 7 100"
expect_deny  "R11 警告且空闲充足：拦脚本类"         "python3 x.py"      "先别直接起：python3 x.py"
expect_allow "R11 警告且空闲充足：放行内联类"       "python3 -c 'print(1)'"

mem "1 50 2 100"
expect_allow "R11 here-string 之后换行，内存正常"   $'cat <<< x\npython3 mut2.py'
mem "$WARN"
expect_deny  "R11 here-string 之后换行"             $'cat <<< x\npython3 mut2.py'  "先别直接起：python3 mut2.py"
expect_allow "R11 警告级放行 heredoc 文本改写"      "$mem_heredoc_edit"
expect_allow "R11 警告级不看 heredoc 正文里的命令"  "$mem_heredoc_mention"
expect_deny  "R11 提示给出能直接套用的改法"         "python3 x.py"      "$SLOT_PY admit --label <名> -- "
expect_deny  "R11 提示带当前读数"                   "python3 x.py"      "内存压力 2 · 空闲 50%"
# 提示里等多久照抄 heavy_slot.py 的默认值（取法同 test_heavy_slot.sh）：只改一边就会教 agent 等错时间
admit_waits=$(env -u HEAVY_ADMIT_WAIT_MAX -u HEAVY_CROWD_WAIT_MAX -u HEAVY_SLOT_HELD python3 -B -c 'import sys
sys.path.insert(0, sys.argv[1])
import heavy_slot
heavy_slot.wait_for_admission = lambda **asked: print("通常 %d 秒内放行，本机已经有 %d 个在跑时最多等约 %d 分钟" % (asked["wait_max"], heavy_slot.RUNNING_MAX, asked["crowd_wait_max"] / 60))
heavy_slot.exec_command = lambda command: 0
heavy_slot.main(["admit", "--", "true"])' "$(cd "$(dirname "$GUARD")/.." && pwd)")
expect_deny  "R11 警告级提示说清等多久"             "python3 x.py"      "$admit_waits"
expect_deny  "R11 警告级提示说等得久也别再起一份"   "python3 x.py"      "等得久也别再起一份，前台超时会自动转到后台接着等"
expect_deny  "R11 多 worker pytest 仍归规则 10"     "pytest -n auto"    "命中 pytest -n auto"
mem "$CRITICAL"
expect_deny  "R11 危急级连 heredoc 文本改写也拦"    "$mem_heredoc_edit" "先别直接起：python3 - "
expect_deny  "R11 危急级提示说清等满也不放行"       "python3 x.py"      "危急级：admit 等满也不会放行"
expect_deny  "R11 危急级提示去不了工作机的先告诉 Colar" "python3 x.py"   "去不了的先告诉 Colar"
expect_deny  "R11 提示别的命令怎么去工作机"         "python3 x.py"      "加 --anywhere 也能去"
expect_deny  "R11 内联被拦时指向 Edit / Write"      "$mem_heredoc_edit" "Edit / Write"
expect_allow "R11 危急级不看 heredoc 正文里的命令"  "$mem_heredoc_mention"

# CPU 满、内存正常：只拦能自动去工作机的测试和检查，别的照常放行
# worker_route 遇到认不出的环境变量就不外送，不收干净的话结果会跟着跑测试的机器变
for name in $(compgen -e | grep -vxE 'PATH|HOME|USER|TMPDIR|LANG|LC_[A-Z]+|HEAVY_SLOT_FAKE_FILE'); do export -n "$name"; done
mem "1 50 2 100 97"
expect_deny  "R11 CPU 满：测试去工作机"             "pytest -q tests/test_a.py"  "能去工作机跑，先别直接起：pytest -q tests/test_a.py"
expect_deny  "R11 CPU 满：提示带读数"               "pytest -q tests"   "本机 CPU 满了（CPU 97%）"
expect_deny  "R11 CPU 满：提示给出能直接套用的改法" "pytest -q tests"   "$SLOT_PY admit --label <名> -- "
expect_deny  "R11 CPU 满：提示说清等多久"           "pytest -q tests"   "${admit_waits#*，}"
expect_deny  "R11 CPU 满：cd 之后、带重定向的也认"  "cd / && python3 -m pytest -q tests 2>&1 | tail -5"  "先别直接起：python3 -m pytest -q tests"
expect_allow "R11 CPU 满：别的脚本照常"             "python3 x.py"
# guard 里的名字粗筛不许比 worker_route 认的窄：它认的工具逐个来一遍
while read -r tool; do
  expect_deny "R11 CPU 满：粗筛认得 ${tool%% *}"    "$tool"            "能去工作机跑，先别直接起：$tool"
done < <(python3 -B -c 'import sys
sys.path.insert(0, sys.argv[1])
import worker_route as route
print(*sorted(route.CHECK_TOOLS), *(f"python3 -m {name}" for name in sorted(route.CHECK_MODULES)), sep="\n")
print("py.test", "npx vitest run", "npx tsc --noEmit", "node --test", "npx tsx --test a.ts", "ruff check .", sep="\n")' "$(dirname "$GUARD")/..")
expect_allow "R11 CPU 满：只能在本机跑的测试照常"   "pytest --lf"
expect_allow "R11 CPU 满：已经走放行口的照常"       "$SLOT_PY admit --label a -- pytest -q tests"
expect_allow "R11 CPU 满：只是提到"                 "grep pytest a.md"
expect_allow "R11 CPU 满：只问版本"                 "pytest --version"
expect_allow "R11 CPU 满：只看帮助"                 "ruff check -h"
expect_allow "R11 CPU 满：沙箱里的留在本机"         "sandbox-exec -f p.sb pytest -q tests"
expect_allow "R11 CPU 满：带着认不出的变量"         "DATABASE_URL=x pytest -q tests"
expect_deny  "R11 CPU 满：带着认得的变量照拦"       "PYTHONPATH=. CI=1 pytest -q tests"  "先别直接起：pytest -q tests"
export HEAVY_WORKER_RUN=/nonexistent
expect_allow "R11 CPU 满：没有工作机就不拦"         "pytest -q tests"
unset HEAVY_WORKER_RUN
mem "2 50 2 100 97"
expect_deny  "R11 CPU 满、内存也吃紧：按内存的规矩" "python3 x.py"      "本机内存吃紧"
mem "1 50 2 100 84"
expect_allow "R11 CPU 没到线"                       "pytest -q tests"
mem "1 50 2 100 xx"
expect_allow "R11 CPU 读不到就放行"                 "pytest -q tests"

# 整套 pytest：不管忙不忙，没走派活脚本就拦
mem "1 50 2 100"
REPO=$BARE_DIR/repo
mkdir -p "$REPO/.git" "$BARE_DIR/my repo/.git"
script() { cat > "$SCRIPTS_DIR/$1"; }
script direct.sh <<< $'cd "$1" || exit 9\nPY=/x/bin/python\n"$PY" -B -m pytest -q > "$2/a.log" 2>&1; echo "rc=$?"'
script outer.sh <<< "bash $SCRIPTS_DIR/direct.sh $REPO /x"
script named.sh <<< "cd $REPO; pytest -q tests/test_a.py"
script admitted.sh <<< "cd $REPO; $SLOT_PY admit --label a -- pytest -q > a.log"
cp "$SCRIPTS_DIR/direct.sh" "$REPO/check.sh"
script deep1.sh <<< "bash $SCRIPTS_DIR/deep2.sh"
script deep2.sh <<< "bash $SCRIPTS_DIR/deep3.sh"
script deep3.sh <<< "bash $SCRIPTS_DIR/deep4.sh"
script deep4.sh <<< "cd $REPO; pytest -q"
for n in 1 2 3; do for _ in $(seq 60); do echo "bash $SCRIPTS_DIR/fan$((n + 1)).sh"; done | script fan$n.sh; done
script fan4.sh <<< "echo done"
SUITE="整套测试先问工作机，别直接在本机起："
while IFS=$'\t' read -r label segment command; do
  expect_deny "R11 整套：$label" "$command" "$SUITE$segment"
done <<CASES
直接敲	.venv/bin/python -m pytest -q	(cd $REPO && time CI=1 .venv/bin/python -m pytest -q 2>&1 | tail -6)
解释器写在变量里	/x/bin/python -B -m pytest	PY=/x/bin/python; cd $REPO; \$PY -B -m pytest
点的是目录、有不跑的文件	pytest tests --ignore tests/a.py	cd $REPO && pytest tests --ignore tests/a.py
在命令替换里	uv run pytest -q	cd $REPO && last=\$(uv run pytest -q | tail -1)
在临时脚本里	direct.sh 里的 /x/bin/python -B -m pytest -q	bash $SCRIPTS_DIR/direct.sh $REPO /x
临时脚本直接执行	direct.sh 里的 /x/bin/python	cd $SCRIPTS_DIR && ./direct.sh $REPO /x
脚本里再套脚本	outer.sh 里的 direct.sh 里的 /x/bin/python	zsh -x $SCRIPTS_DIR/outer.sh
脚本外面包了派活脚本	direct.sh 里的 /x/bin/python	S=${SLOT_PY#python3 }; python3 -B "\$S" admit --label a -- bash $SCRIPTS_DIR/direct.sh $REPO /x
派活脚本和测试之间隔着 bash -c	pytest -q	cd $REPO && $SLOT_PY run -- bash -c 'pytest -q > a.log; tail a.log'
派活脚本后面直接跟脚本	direct.sh 里的 /x/bin/python	$SLOT_PY admit --label a -- $SCRIPTS_DIR/direct.sh $REPO /x
派活脚本说了在哪跑都行，还是隔着 bash -c	pytest -q	cd $REPO && $SLOT_PY admit --anywhere -- bash -c 'pytest -q | tee a.log'
脚本套了好几层	deep1.sh 里的 deep2.sh 里的 deep3.sh 里的 deep4.sh 里的 pytest -q	bash $SCRIPTS_DIR/deep1.sh
先查语法再跑	direct.sh 里的 /x/bin/python	bash -n $SCRIPTS_DIR/direct.sh && bash $SCRIPTS_DIR/direct.sh $REPO /x
在反引号里	pytest -q 	cd $REPO && last=\`pytest -q\`
目录名里有空格	pytest -q	cd "$BARE_DIR/my repo" && pytest -q
CASES
while IFS=$'\t' read -r label command; do
  expect_allow "R11 整套：$label" "$command"
done <<CASES
点了名的文件	cd $REPO && pytest -q tests/test_a.py
用 -k 挑的	cd $REPO && pytest -q -k face
参数里有认不出来的变量	cd $REPO && pytest -q \$FILES
参数是命令替换拼的	cd $REPO && pytest -q \$(git diff --name-only)
参数是反引号拼的	cd $REPO && pytest -q \`cat files.txt\`
参数是 xargs 送的	cd $REPO && git diff --name-only -- tests | xargs pytest -q
参数是通配符	cd $REPO && pytest -q tests/test_fa*
文件名在数组里	cd $REPO; FILES=(tests/test_a.py tests/test_b.py); pytest -q "\${FILES[@]}"
文件名和选项在一个变量里	cd $REPO; ARGS="tests/test_a.py -q"; pytest \${ARGS}
变量先空着、再往后加	cd $REPO; ARGS=""; ARGS+=" tests/test_a.py"; pytest \$ARGS
-k 和别的短选项连写	cd $REPO && pytest -xk face
只列不跑	cd $REPO && pytest --fixtures
只查语法	bash -n $SCRIPTS_DIR/direct.sh
不在 git 仓里	cd $BARE_DIR && pytest -q
已经走了派活脚本	cd $REPO && $SLOT_PY admit --label a -- pytest -q 2>&1 | tail -3
已经派到工作机	cd $REPO && python3 /x/worker_run.py run -- bash -c 'pytest -q > a.log'
说了为什么要在本机	$SLOT_PY admit --here --why 读本机文件 -- bash $SCRIPTS_DIR/direct.sh $REPO /x
说了为什么要在本机，用等号连着写	$SLOT_PY admit --here --why=读本机文件 -- bash $SCRIPTS_DIR/direct.sh $REPO /x
脚本里点了名的文件	bash $SCRIPTS_DIR/named.sh
脚本里已经走了派活脚本	bash $SCRIPTS_DIR/admitted.sh
仓里自己的脚本	bash $REPO/check.sh $REPO /x
脚本不存在	bash $SCRIPTS_DIR/missing.sh
只是提到	cd $REPO && grep -rn "pytest -q" docs
沙箱里的	cd $REPO && sandbox-exec -f p.sb pytest -q
带着认不出的变量	cd $REPO && DATABASE_URL=x pytest -q
CASES
expect_deny  "R11 整套：提示给出能直接套用的改法"   "cd $REPO && pytest"  "$SLOT_PY admit --label <名> -- "
expect_deny  "R11 整套：提示只能在本机的怎么写"     "cd $REPO && pytest"  "admit --here --why <原因> --"
expect_deny  "R11 整套：提示改脚本和跑脚本要分两条"   "cd $REPO && pytest"  "先单独一条命令改好，下一条再跑"
HEAVY_WORKER_RUN=/nonexistent expect_allow "R11 整套：没有工作机就不拦" "cd $REPO && pytest"
began=$SECONDS
expect_allow "R11 整套：脚本一层层反复调别的脚本" "bash $SCRIPTS_DIR/fan1.sh"
took=$((SECONDS - began))
if [ $took -lt 10 ]; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL R11 整套：同一个脚本翻了很多遍（${took}s，这个钩子的时限是 10 秒）"; fi
mem "$CRITICAL"
expect_deny  "R11 整套：内存吃紧时也按整套的说"     "cd $REPO && pytest"  "${SUITE}pytest"

# 粗筛口径：guard 里的 bash 判断只是省一次 python，结论必须处处等于 heavy_slot.py 自己的内存闸（含它的默认阈值）
GUARD_DIR=$(cd "$(dirname "$GUARD")" && pwd)
for reading in "1 50" "1 20" "1 19" "1 24" "2 90" "4 5" "3 90" "1 xx" "xx 50" "xx 5" ""; do
  mem "$reading"
  verdict=$(python3 -c 'import sys; sys.path.append(sys.argv[1])
import heavy_slot as slot
print("allow" if slot.memory_refusal(slot.read_readings(), slot.min_free_pct()) is None else "deny")' "$GUARD_DIR/..")
  if [ "$verdict" = deny ]; then
    expect_deny  "R11 粗筛口径与内存闸一致「${reading}」" "python3 x.py" "先别直接起"
  else
    expect_allow "R11 粗筛口径与内存闸一致「${reading}」" "python3 x.py"
  fi
done
mem "1 20"
export HEAVY_MIN_FREE_PCT=20.5
expect_deny  "R11 阈值不是整数时交给判定器"         "python3 x.py"      "先别直接起"
unset HEAVY_MIN_FREE_PCT
rm -f "$HEAVY_SLOT_FAKE_FILE"
expect_allow "R11 读数读不到就放行（fail-open）"    "python3 x.py"

# 内存正常时不许起判定器：把判定器换成一起就留痕、并且必报命中的替身
SPY_DIR=$BARE_DIR/spy/hooks
mkdir -p "$SPY_DIR"
cp "$GUARD_DIR"/*.py "$SPY_DIR/"
cp "$GUARD" "$SPY_DIR/bash_pitfall_guard.sh"
printf 'import sys\nopen(%s, "w").close()\nprint("script", "替身读数", "替身", sep="\\t")\n' "'$BARE_DIR/spy/started'" > "$SPY_DIR/mem_gate_check.py"
REAL_GUARD=$GUARD GUARD=$SPY_DIR/bash_pitfall_guard.sh
mem "1 50 2 100"
expect_allow "R11 正常时不起判定器"                 "python3 x.py"
if [ -e "$BARE_DIR/spy/started" ]; then fail=$((fail + 1)); echo "FAIL R11 内存正常时起了判定器"; else pass=$((pass + 1)); fi
mem "$WARN"
expect_deny  "R11 替身在吃紧时确实会被调到"         "python3 x.py"      "替身"
# 粗筛读到警告、判定器却报 inline，说明两次读数之间压力升到了危急：提示要跟判定器走。用替身固定住这个先后
printf 'print("inline", "替身读数", "替身", sep="\\t")\n' > "$SPY_DIR/mem_gate_check.py"
expect_deny  "R11 两次读数之间升到危急，按危急级提示" "python3 -c 1"     "危急级：admit 等满也不会放行"
rm "$SPY_DIR/mem_gate_check.py"
expect_allow "R11 判定器缺失就放行"                 "python3 x.py"
GUARD=$REAL_GUARD
mem "1 50 2 100"

echo "PASS $pass / FAIL $fail"
[ "$fail" -eq 0 ]
