#!/usr/bin/env bash
# agent_model_guard.sh（判定器 agent_model_check.py + workflow_script.py）的判别力自证：
#   D 组（Agent，必须拦：exit 2，stderr 钉到 subagent_type 与改法）：general-purpose 不写 model ·
#         不写 subagent_type 也不写 model · Senior Developer 的 model 是空串 · model 纯空白 · model 是 JSON null ·
#         Plan（只读但不在免检集合）· 子 agent 里发起（stdin 带 agent_id）
#   A 组（Agent，必须放行：exit 0 且零输出）：model=opus · model=sonnet（任何显式值都放行，不是只认 opus）·
#         免检五类不写 model（Explore · fork · web-fetch · claude-code-guide · statusline-setup）·
#         非 Agent 工具（tool_input 故意做成会被拦的形状）·
#         stdin 坏掉（截断 JSON / 空 / 顶层是数组 / tool_input 是字符串 / subagent_type 是数组 / 非 UTF-8 字节）
#   W 组（Workflow，脚本怎么判，每条规则一红一绿）：
#         红 = 拦，而且点名的行号恰好是期望的那几行，多报漏报都算失败；
#         绿 = 放行，再在末尾加一个没写 model 的 agent()，必须恰好只拦那一行 —— 脚本解析失败也是放行，不加这步分不清
#   S 组（Workflow，查哪份脚本）：expert-panel.js 原样放行 · scriptPath 优先于 script / name、相对路径 · name 的查找顺序 ·
#         script 和 name 同时给 · 子 workflow · 子 agent 里发起
#   O 组（Workflow，输入看不懂 → 放行且零输出）：缺字段 · 类型不对 · 文件读不到 · 名字找不到 · 脚本语法不完整 · stdin 坏掉
#   J 组：直接跑判定器，坏输入要自己 exit 0 且零输出，不能靠崩溃蒙混（.sh 把崩溃也当放行）
#   T 组：耗时 —— 73KB 脚本 · 同一个变量有条件地重新赋值 42 次
#   F 组（.sh 自己）：没有 python3 · 判定器文件缺失 · 判定器崩溃 → 放行且零输出；locale 不是 UTF-8 时照样拦
#
# 跑法：bash scripts/hooks/tests/test_agent_model_guard.sh（要 bash ≥ 5）
# 变异验证：把 agent_model_guard.sh 和两个 .py 一起拷到别处，改坏一条，GUARD=<副本里的 .sh> bash 本脚本 →
#   对应用例必须转红，否则该用例没有判别力。已验 128 个变异，全部被杀：
#   共用：免检集合逐个删掉五类（5 个）· 加 Plan · 任何非零码都拦 · 透传判定器原码 · 判定器的 stderr 漏出来 ·
#     不固定 UTF-8 输出 · 删掉每一道形状检查和每一个 except · except 收窄成 JSONDecodeError · 不看 tool_name · 子 agent 发起的放行 ·
#     文案丢了改法 / 行号 / 出处
#   Agent：不看 model · 只认 opus · 去掉 strip · null 算显式
#   查哪份脚本：scriptPath 不优先 / 不看 / 不按 cwd 算 · name 的每一级目录、先后、仓库根止步、CLAUDE_CONFIG_DIR、meta.name ·
#     内联的不查 · 子 workflow 不查
#   切词：注释 · ${…} 不当代码 · 正则与除号 · 关键字当属性名 · 括号配对 · 语句块与对象字面量 · 换行断句
#   作用域：形参 · 解构与别名 · 剩余参数 · 默认值 · for / for await · 遮挡取最外层 · 没给初值
#   求值：三元 / 逻辑只看一支 · 展开 · 简写 / 引号 / 算出来的键 · 先后覆盖 · opts.model = … 的三个条件 · 函数返回值 ·
#     Object.assign / freeze · 属性与下标 · undefined / null / 空白算写了
#     （求值用不动点算法，另做了 79 个变异：77 个被杀，剩下 2 个不改变判定 —— solved 只管速度，
#     to_fixpoint 里的 known | 只是兜底。下面这行「语句」和自引用、|| ?? 跳过空值、按支判定、数组元素都在这 79 个里）
#   语句：if 缺 else · switch 的 default / 贯穿 / break · 循环有没有尽头 · try / catch / finally · 带标签的 break · 死代码
#   判定：第几个参数 · agent( 与 x.agent( / 键名 / 方法名 / 同名局部变量 · 别名 · typeof · 免检 agentType 只要有一支算数
#
# 写法上的注意：判断退出码一律不走管道（管道后取 $? 既脆也会被 bash_pitfall_guard 拦）。
set -u
(( BASH_VERSINFO[0] >= 5 )) || { echo "要 bash 5 以上，现在是 ${BASH_VERSION}：老版本没有 EPOCHREALTIME，T 组会测出 0 毫秒，空转通过"; exit 1; }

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

# 判定器按字节读 stdin，由 json 认编码：开头的 \xff\xfe 会被当成 UTF-16，解出来不是 JSON
printf '\xff\xfe{"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}}' > "$TMP/p.json"
assert_allow "A14 stdin 开头是非 UTF-8 字节"

# ============ Workflow：工具函数 ============
PROJ="$TMP/proj"
HOME_DIR="$TMP/home"
mkdir -p "$PROJ" "$HOME_DIR/.claude/workflows"
unset CLAUDE_CONFIG_DIR

# 脚本正文从 stdin 读进 $TMP/s.js。第 1 行固定是 meta，所以正文从第 2 行数起
js() { { echo "export const meta = { name: 't', description: 't' }"; cat; } > "$TMP/s.js"; }

# 参数是 tool_input 的 key=value：@文件 表示取文件内容，json:… 表示原样 JSON。WF_CWD / WF_CALLER 改 cwd 和发起方
wf_payload() {
  CWD="${WF_CWD:-$PROJ}" CALLER="${WF_CALLER:-}" python3 -I -c 'import json, os, sys
tool_input = {}
for pair in sys.argv[1:]:
    key, _, value = pair.partition("=")
    if value.startswith("@"):
        with open(value[1:], encoding="utf-8", newline="") as f:
            value = f.read()
    elif value.startswith("json:"):
        value = json.loads(value[5:])
    tool_input[key] = value
d = {"session_id": "11111111-2222-4333-8444-555555555555", "transcript_path": "/nonexistent/s.jsonl",
     "cwd": os.environ["CWD"], "permission_mode": "default", "hook_event_name": "PreToolUse",
     "tool_name": "Workflow", "tool_input": tool_input, "tool_use_id": "toolu_test"}
if os.environ["CALLER"]:
    d["agent_id"] = os.environ["CALLER"]
    d["agent_type"] = "general-purpose"
sys.stdout.write(json.dumps(d))' "$@" > "$TMP/p.json"
}

# 拦截文案里点名的行号，空格分隔
named_lines() { printf '%s\n' "$1" | sed -n 's/^ *第 \([0-9][0-9]*\) 行.*/\1/p' | tr '\n' ' ' | sed 's/ $//'; }

WF_HOW=("本次 Workflow 调用已拦截" "没有显式写 model" "model: 'opus'" "Explore · web-fetch · claude-code-guide · statusline-setup")

want_lines() { # $1 标签 · $2 点名的行号必须恰好是这些（多报、漏报都算失败）· 其余：stderr 必含片段
  local label=$1 want=$2 out rc got ok=1 frag
  shift 2
  out=$(HOME="$HOME_DIR" bash "$GUARD" < "$TMP/p.json" 2>&1)
  rc=$?
  got=$(named_lines "$out")
  { [ "$rc" -eq 2 ] && [ "$got" = "$want" ]; } || ok=0
  for frag in "${WF_HOW[@]}" "$@"; do
    case "$out" in *"$frag"*) : ;; *) ok=0 ;; esac
  done
  if [ "$ok" -eq 1 ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[wf-block] $label"
    echo "   exit: $rc (want 2) / 点名行号: ${got:-无} (want $want) / 期待片段: $*"
    echo "   got: ${out:-<空输出=放行>}"
  fi
}

want_silent() { # $1 标签
  local out rc
  out=$(HOME="$HOME_DIR" bash "$GUARD" < "$TMP/p.json" 2>&1)
  rc=$?
  if [ "$rc" -eq 0 ] && [ -z "$out" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[wf-allow] $1"
    echo "   exit: $rc (want 0，且零输出)"
    echo "   got: ${out:-<空>}"
  fi
}

red() { # $1 标签 · $2 期望行号；脚本正文走 stdin
  js
  wf_payload script=@"$TMP/s.js"
  want_lines "$1" "$2" "内联 script"
}

green() { # $1 标签；脚本正文走 stdin。放行之后再在末尾加一个没写 model 的 agent()，必须只拦这一行
  js
  wf_payload script=@"$TMP/s.js"
  want_silent "$1"
  printf ";agent('canary')\n" >> "$TMP/s.js"
  wf_payload script=@"$TMP/s.js"
  want_lines "$1【末尾加漏写的 agent()】" "$(grep -c '' "$TMP/s.js")"
}

# ============ W 组：脚本怎么判（每条规则一红一绿）============

red "W1 红：不给 options / options 里没有 model" "2 3" <<'JS'
const a = await agent('x')
const b = await agent('y', { label: 'y', phase: 'Scan', schema: S })
const c = await agent('z', { label: 'z', model: 'opus' })
JS
green "W1 绿：直接写 model，写谁都行（字面量 / 变量 / args / 简写 / 带引号的键 / 计算键）" <<'JS'
const model = args.tier
agent('a', { label: 'a', model: 'opus' })
agent('b', { model: 'sonnet', effort: 'low' })
agent('c', { model: args.model })
agent('d', { label: 'd', model })
agent('e', { 'model': "haiku" })
agent('f', { ['model']: `opus` })
agent?.('g', { model: 'opus' })
agent('h', { model: args.model || 'opus' })
JS

cat > "$TMP/s.js" <<'JS'
export const meta = {
  name: 't', description: 't',
  phases: [{ title: 'Scan', detail: 'one reader', model: 'opus' }],
}
phase('Scan')
const r = await agent('x', { label: 'x', phase: 'Scan' })
JS
wf_payload script=@"$TMP/s.js"
want_lines "W2 红：meta.phases 里的 model 只是标签" "6"

red "W3 红：字符串 / 模板文字 / 注释 / 正则里的 model: 不算写了" "2 3 4 5 6 7" <<'JS'
agent('a', { label: "model: 'opus'" })
agent('b', { label: `, model: 'opus'` })
agent('c', { label: 'c' /* , model: 'opus' */ }) // , { model: 'opus' }
agent('d', { label: 'd'.replace(/, model: 'opus'/, '') })
agent('e', { label: 'it\'s, model: "opus"' })
agent('f', { label: `\`, model: 'opus', \${x}` })
JS
green "W3 绿：字符串 / 模板文字 / 注释 / 正则里的 agent( 不触发" <<'JS'
// agent('x')
/* agent('x')
   agent('y') */
log('agent(x)'); log("agent('x')"); log('it\'s agent(1)')
log(`agent('x') and \`agent('y')\` and \${agent('z')}
agent('second line')`)
const pattern = /agent\('x'\)|[/'"`]agent('y')/g
JS

red "W4 红：模板字符串的 \${…} 里是代码" "2 3 4" <<'JS'
const note = `before ${await agent('inner', { label: 'x' })} after`
const deep = `a ${ list.map(x => `b ${ agent('deeper') } }`) } c`
const object = `${ { a: `}`, b: agent('in object') }.b }`
JS
green "W4 绿：\${…} 里写了 model 的调用放行" <<'JS'
const note = `before ${await agent('inner', { label: `n ${1 + 1}`, model: 'haiku' })} after { model`
JS

red "W5 红：只认第二个参数的顶层 model 键" "2 3 4 5 6 7 8 9 10" <<'JS'
agent({ prompt: 'x', model: 'opus' })
agent(JSON.stringify({ model: 'opus' }), { label: 'x' })
agent('x', { label: 'x' }, { model: 'opus' })
agent('x', { schema: { type: 'object', properties: { model: { type: 'string' } } } })
agent('x', { modelName: 'opus', 'model-x': 1, models: ['opus'] })
agent('x', { label: pick({ model: 'opus' }) })
agent('x', [{ model: 'opus' }])
agent(...parts, { model: 'opus' })
agent('x', ...rest)
JS
green "W5 绿：顶层写了 model 就够，前后是什么都不影响" <<'JS'
agent(ask({ a: 1 }, [2, 3]), { schema: { type: 'object', properties: { model: { type: 'string' } } }, model: 'opus', })
agent(
  `multi
line, prompt`,
  {
    label: `x:${key}`, // 注释
    run: (a, b) => { return a, b },
    model: 'opus',
  },
)
JS

red "W6 红：常量里没写 model，展开进来也没有" "5 6 7" <<'JS'
const BASE = { effort: 'high' }
const MORE = { ...BASE, label: 'more' }
const NAMED = { model: 'opus' }
agent('a', BASE)
agent('b', { label: 'b', ...MORE })
agent('c', { label: 'c', named: NAMED, ...{ effort: 'low' } })
agent('d', NAMED)
JS
green "W6 绿：同一份脚本里的常量 / 展开把 model 带进来" <<'JS'
const FULL = { model: 'opus' }
const CHEAP = flag ? { model: 'sonnet', effort: 'low' } : FULL
const REVIEW = { ...FULL, effort: 'high' }, LAST = { model: 'haiku' }
agent('last', LAST)
agent('a', FULL)
agent('b', { label: 'b', ...CHEAP })
agent('c', { label: 'c', ...(cheap ? CHEAP : REVIEW) })
agent('d', { label: 'd', ...{ model: 'opus' } })
agent('e', cheap ? { model: 'haiku' } : FULL)
agent('f', (CHEAP))
const late = () => agent('g', LATE)
const LATE = { model: 'opus' }
JS

red "W7 红：三元 / && / || 有一支没写 model" "4 5 6 7 8 9" <<'JS'
const FULL = { model: 'opus' }
const CHEAP = flag ? { model: 'sonnet' } : {}
agent('a', { label: 'a', ...CHEAP })
agent('b', { label: 'b', ...(flag ? FULL : {}) })
agent('c', flag ? { label: 'c' } : FULL)
agent('d', { label: 'd', ...(flag && FULL) })
agent('e', given || FULL)
agent('f', a ? FULL : b ? FULL : { effort: 'low' })
agent('g', a ? FULL : b ? { model: 'haiku' } : CHEAP2)
const CHEAP2 = { model: 'sonnet' }
JS
green "W7 绿：每一支都写了 model；没写的分支由同一个对象里的 model 兜底" <<'JS'
const FULL = { model: 'opus' }
agent('a', { model: 'opus', ...(flag ? { effort: 'low' } : {}) })
agent('b', { ...(flag && FULL), model: 'haiku' })
agent('c', a ? FULL : b ? { model: 'haiku' } : { ...FULL, effort: 'low' })
agent('d', FULL ?? { model: 'opus' })
JS

red "W8 红：options 是形参 / 解构 / 循环变量 / catch 变量，被遮住的同名常量不算" "3 4 5 7 8 9 10 12 15 16 17" <<'JS'
const opts = { model: 'opus' }
const run = (prompt, opts) => agent(prompt, opts)
const one = async opts => agent('x', opts)
function ask(prompt, { opts = {} }, ...rest) { return agent(prompt, opts) }
const pool = {
  start(prompt, opts) { return agent(prompt, opts) },
}; for (const opts of LIST) agent('x', opts)
for (const [key, opts] of LIST) { agent(key, opts) }
try { go() } catch (opts) { agent('x', opts) }
const two = prompt => {
  const { opts } = prompt; return agent('x', { label: 'x', ...opts })
}
const three = prompt => agent(prompt, opts)
const four = ({ item: opts }) => agent('x', opts)
const five = (prompt, ...opts) => agent(prompt, opts)
for await (const opts of STREAM) agent('x', opts)
JS
green "W8 绿：形参之外同一个对象里写了 model；遮挡只在自己的范围里生效" <<'JS'
const opts = { model: 'opus' }
const run = (prompt, given = {}) => agent(prompt, { ...given, model: 'opus' })
const ask = (prompt, given) => agent(prompt, { model: 'opus', ...given })
const pick = (prompt, { label, model = 'opus' } = {}) => agent(prompt, { label, model })
const other = opts => opts.label
function third(opts) { return opts }
agent('x', opts)
for (const opts of LIST) log(opts)
agent('y', { label: 'y', ...opts })
switch (mode) {
  case 'a': { const given = { model: 'haiku' }; agent('a', given); break }
  default: { const given = { label: 'b' }; log(given) }
}
{ const given = { model: 'opus' }; agent('b', given) }
{ const given = { label: 'c' }; log(given) }
try { const given = { model: 'opus' }; agent('c', given) } finally { const given = { label: 'd' }; log(given) }
JS

red "W8 红：形参 / 解构的默认值里写了 model 不算，调用方可以传别的进来" "2 3 4 5" <<'JS'
const run = (prompt, opts = { model: 'opus' }) => agent(prompt, opts)
const ask = ({ prompt, opts = { model: 'opus' } }) => agent(prompt, opts)
const pick = ({ opts = { model: 'opus' }, prompt }) => { return agent(prompt, opts) }
const { opts = { model: 'opus' } } = args; agent('x', opts)
JS

red "W9 红：同名常量各归各的作用域" "8" <<'JS'
const first = item => {
  const opts = { label: 'first', model: 'opus' }
  return agent(item, opts)
}
const second = item => {
  const opts = { label: 'second' }
  return agent(item, opts)
}
JS

red "W10 红：model 是 undefined / null / 空白，等于没写" "3 4 5 6 7 8 9" <<'JS'
const NONE = undefined
agent('a', { model: undefined })
agent('b', { model: null })
agent('c', { model: '' })
agent('d', { model: `  ` })
agent('e', { model: cheap ? 'haiku' : undefined })
agent('f', { model: NONE })
agent('g', { ...{ model: 'opus' }, model: null })
JS
green "W10 绿：其余任何值都算有意识地选了" <<'JS'
const MODEL = cheap ? 'haiku' : 'opus'
agent('a', { model: MODEL })
agent('b', { model: MODELS[tier] })
agent('c', { model: null, ...{ model: 'opus' } })
JS

red "W11 红：不在免检集合 / 看不出是哪类的 agentType 照样要写 model" "2 3 4 5 6 7" <<'JS'
agent('a', { agentType: 'general-purpose' })
agent('b', { agentType: 'Plan' })
agent('c', { agentType: item.agentType })
agent('d', { agentType: deep ? 'Senior Developer' : 'Explore' })
agent('e', { label: "agentType: 'Explore'" })
agent('f', { agentType: 'explore', schema: { agentType: 'Explore' } })
JS
green "W11 绿：非免检类型写了 model" <<'JS'
agent('a', { agentType: 'Plan', model: 'opus' })
agent('b', { agentType: item.agentType, model: 'opus' })
JS
for exempt in fork Explore web-fetch claude-code-guide statusline-setup; do
  green "W11 绿：agentType 是 ${exempt}（免检）" <<JS
agent('a', { label: 'a', agentType: '$exempt' })
JS
done
green "W11 绿：免检类型由常量带进来" <<'JS'
const READER = { agentType: 'Explore', phase: 'Read' }
agent('a', { label: 'a', ...READER })
JS

green "W12 绿：不是 Workflow 全局函数的 agent" <<'JS'
myagent('x'); agents('x'); agent2('x'); $agent('x'); agent_('x')
tools.agent('x')
tools?.agent('x')
tools
  .agent('x')
const spec = { agent: 'x', run: tools.agent, 'agent': 1 }
const helper = { label: 'x', agent(prompt) { return prompt }, async agent() { return 1 } }
class Pool { size = 1; agent(prompt) { return prompt } }
agents.map(agent => agent(1))
agents.map((agent, i) => { agent(i) })
for (const agent of agents) agent('x')
function wrap({ agent }, { runner: [agent2] }) { return agent('x') }
const cast = () => { return { agent: 'reviewer' } }
JS
red "W12 红：同一行里真的那个要认出来" "2 3 4 5 6" <<'JS'
myagent('x'); agent('x')
tools.agent('x') || agent('x')
const spec = { agent: 'x', run: agent('x') }
agents.map(agent => agent(1)); agent('x')
const list = [...agent('x'), agent
  ('y', { model: 'opus' })]
JS

red "W12 红：不写分号的调用后面跟一个裸语句块，不是方法定义" "2" <<'JS'
agent('x')
{ log('block') }
JS

red "W13 红：agent 被当成值传出去，看不出带没带 model" "2 3 5" <<'JS'
await parallel(prompts.map(agent))
const run = agent
run('x', { model: 'opus' })
helper({ agent })
JS
green "W13 绿：只是检查它在不在" <<'JS'
if (typeof agent !== 'function') throw new Error('no agent')
JS

red "W14 红：用展开传实参，看不出 options" "3 4" <<'JS'
const pair = ['x', { model: 'opus' }]
agent(...pair)
agent('x', ...rest, { model: 'opus' })
JS

red "W15 红：正则和除号分得开，后面的引号不会串" "10 12 13" <<'JS'
const quoted = /['"`]/.test(text)
const cleaned = text.replace(/[/'"`\]]/g, '').split(/\//)
const ratio = (done + 1) / total / 2; const half = list[0] / 2; const unit = 'a/b'
if (quoted) /['"]/.exec(text)
const mixed = `${done / total} and ${/[`}]/.source} /`
const next = i++ / 2, quote = "'"
function check() { return /['"]/ } /[`]/.exec(text)
const share = { a: 1 }.a / 2 + `${'/'}` / 3
agent('x', { label: 'x' })
agent('y', { label: 'y', model: 'opus' })
agent('z', { ratio: done / total, quote: "'", tail: 1 / 2 })
const cost = usage.in / 1e6; agent('w'); log(usage.out / 1e6)
JS

red "W16 红：不写分号的脚本，常量在换行处结束" "7 9" <<'JS'
const A = { label: 'a' }
const B = { label: 'b', model: 'opus' }
const C = cheap
  ? A
  : B
const runA = prompt => agent(prompt, A)
const runB = prompt => agent(prompt, B)
const runC = prompt => agent(prompt, C)
JS

red "W17 红：常量的属性里没写 model；下标算不出来时每一项都要写" "3 4 5" <<'JS'
const TIERS = { cheap: { effort: 'low' }, full: { model: 'opus' } }
agent('a', TIERS.cheap)
agent('b', { label: 'b', ...TIERS[tier] })
agent('c', TIERS.missing)
agent('d', TIERS.full)
JS
green "W17 绿：常量的属性把 model 带进来" <<'JS'
const TIERS = { cheap: { model: 'haiku' }, full: { model: 'opus', effort: 'high' }, deep: { extra: { model: 'opus' } } }
agent('a', TIERS.full)
agent('b', { label: 'b', ...TIERS['cheap'] })
agent('c', { label: 'c', ...TIERS.deep.extra })
const PLAIN = { cheap: { model: 'haiku' }, full: { model: 'opus' } }
agent('d', { label: 'd', ...PLAIN[tier] })
JS
red "W17 红：计算键排在后面，不能盖掉前面没写 model 的那一项" "3" <<'JS'
const TIERS = { full: { effort: 'low' }, [key]: { model: 'opus' } }
agent('a', TIERS[tier])
JS

red "W18 红：同脚本函数返回的 options 没写 model；形参原样返回、async 函数（得到的是 Promise）也看不出" "5 6 7 8 10" <<'JS'
const base = label => ({ label })
const pass = opts => opts
function tiered(cheap) { if (cheap) { return { model: 'haiku' } } return { effort: 'high' } }
agent('a', base('a'))
agent('b', pass({ model: 'opus' }))
agent('c', { ...tiered(true) })
agent('d', unknown('d'))
async function later() { return { model: 'opus' } }
agent('e', later())
JS
red "W18 红：每个 return 都要写 model，catch 里的、三元另一支函数里的也算" "3 5" <<'JS'
function safe() { try { return { model: 'opus' } } catch (e) { return { label: 'x' } } }
agent('a', safe())
const pick = cheap ? () => { return { model: 'haiku' } } : () => { return { effort: 'high' } }
agent('b', pick())
JS
green "W18 绿：三元两支函数都返回带 model 的 options；函数体后面另起一行的括号不是在调用它" <<'JS'
const pick = cheap ? () => { return { model: 'haiku' } } : () => { return { model: 'opus' } }
agent('b', pick())
const base = () => { return { model: 'opus' } }
(log('x'))
agent('c', base())
JS
green "W18 绿：同脚本函数返回的 options 写了 model" <<'JS'
const base = (label, extra) => ({ label, ...extra, model: 'opus' })
function tiered(cheap) {
  const inner = () => { return { effort: 'low' } }
  if (cheap) { return { model: 'haiku' } }
  return { model: 'opus', inner }
}
agent('a', base('a'))
agent('b', { schema: S, ...tiered(true) })
JS

red "W19 红：Object.assign / Object.freeze 里没有 model" "3 4" <<'JS'
const FROZEN = Object.freeze({ effort: 'low' })
agent('a', FROZEN)
agent('b', Object.assign({ label: 'b' }, FROZEN))
JS
green "W19 绿：Object.assign / Object.freeze 里有 model" <<'JS'
const FROZEN = Object.freeze({ model: 'opus' })
agent('a', FROZEN)
agent('b', Object.assign({ label: 'b' }, FROZEN))
JS

red "W20 红：X.model = … 只在某个分支里、在调用之后、或赋的是空" "4 7 9 12" <<'JS'
const a = { label: 'a' }
if (cheap) a.model = 'haiku'
agent('a', a)
const b = { label: 'b' }
if (cheap) { b.model = 'haiku' }
agent('b', b)
const c = { label: 'c' }
agent('c', c)
c.model = 'opus'
const d = { model: 'opus' }
d.model = undefined; agent('d', d)
JS
green "W20 绿：X.model = … 自成一句、在调用之前" <<'JS'
const a = { label: 'a' }
a.model = 'opus'
if (deep) a.agentType = 'Plan'
agent('a', a)
const run = (prompt, opts) => { opts.model = 'opus'; return agent(prompt, opts) }
JS

red "W21 红：变量重新赋值后，可能取到的值里有没写 model 的；没给初值的也算一种" "4 7 10 11 12" <<'JS'
let a = { model: 'opus' }
if (cheap) a = { effort: 'low' }
agent('a', a)
let b = { model: 'opus' }
b = { label: 'b' }
agent('b', b)
let c, d = { model: 'opus' }
if (deep) c = { model: 'opus' }
agent('c', c)
for (let e of LIST) { if (deep) e = { model: 'opus' }; agent('e', e) }
const run = f => { if (deep) f = { model: 'opus' }; agent('f', f) }
JS
green "W21 绿：每个可能取到的值都写了 model" <<'JS'
let a = { model: 'opus' }
if (cheap) a = { model: 'haiku' }
agent('a', a)
let b = { label: 'b' }
b = { ...b, model: 'opus' }
agent('b', b)
let c
c = { model: 'opus' }
agent('c', c)
JS

printf "export const meta = { name: 't', description: 't' }\r\n\r\nconst a = await agent(\r\n  'x',\r\n  { label: 'x' },\r\n)\r\n" > "$TMP/s.js"
wf_payload script=@"$TMP/s.js"
want_lines "W22 红：CRLF 换行、跨行调用，报 agent 所在的那一行" "3"

for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14; do echo "agent('x')"; done | js
wf_payload script=@"$TMP/s.js"
want_lines "W23 红：漏写太多时只贴前 12 处的代码，其余只列行号" "2 3 4 5 6 7 8 9 10 11 12 13" "还有这些行：14、15"

red "W24 红：不写分号时按换行断句，下一条语句里的 model 不算这条的" "3 5" <<'JS'
const a = { label: 'a' }
agent('a', a)
const b = { label: 'b' }
agent('b', b)
!quiet && log({ model: 'opus' })
JS
green "W24 绿：跨行的三元 / 逻辑表达式是一整条；同一行里的 ++ 不断句；x.for(…) 不是循环" <<'JS'
const FULL = { model: 'opus' }
const a = cheap
  ? { model: 'haiku' }
  : FULL
agent('a', a)
const b = a
  && FULL
agent('b', b)
const c = FULL
!quiet && log('c')
agent('c', c)
let i = 0
const n = i++, d = { model: 'opus' }
agent('d', d)
const e = { label: 'e' }
const key = Symbol.for('e')
e.model = 'opus'
agent('e', e)
JS

red "W25 红：options 自己补默认值（X.model = X.model || …），以形参为底；别处漏写的照样点名" "7" <<'JS'
const run = (prompt, opts = {}) => {
  opts.model = opts.model || 'opus'
  return agent(prompt, opts)
}
await run('plan', { label: 'plan' })
await agent('find bugs', { label: 'find' })
JS
green "W25 绿：自己补默认值，以循环变量 / JSON.parse / 形参原样返回为底" <<'JS'
for (const job of JOBS) { job.model = job.model || 'opus'; agent('a', job) }
const cfg = JSON.parse(args); cfg.model = cfg.model ?? 'opus'
agent('b', cfg)
const withDefaults = o => { o.model = o.model || 'opus'; return o }
agent('c', withDefaults({ label: 'c' }))
const typed = (prompt, opts) => { opts.agentType = opts.agentType ?? 'Plan'; return agent(prompt, { ...opts, model: 'opus' }) }
JS
red "W25 红：只给 agentType 补默认值，model 还是没写" "2" <<'JS'
const typed = (prompt, opts) => { opts.agentType = opts.agentType ?? 'Plan'; return agent(prompt, opts) }
JS
green "W25 绿：递归函数、循环里互相赋值，值绕回自己" <<'JS'
const pick = n => n ? pick(n - 1) : { model: 'opus' }
agent('a', pick(3))
let a = { model: 'opus' }, b = a
while (more()) { a = { ...b, round: 1 }; b = a; b.effort = 'low'; a.label = 'x'; a = b }
agent('b', b)
JS
red "W25 红：绕回自己的几支里有一支没写 model；永远不返回的函数也看不出" "3 5" <<'JS'
const pick = n => n > 1 ? pick(n - 1) : n ? { model: 'opus' } : { effort: 'low' }
agent('a', pick(3))
const spin = () => spin()
agent('b', { label: 'b', ...spin() })
JS
red "W25 红：两个函数互相调用，先问哪个都要看全" "4 5" <<'JS'
const plan = n => n ? work(n - 1) : { effort: 'low' }
const work = n => n ? plan(n - 1) : { model: 'opus' }
agent('a', plan(3))
agent('b', work(3))
JS

green "W26 绿：|| 和 ?? 左边的空值会被跳过，不会成为结果" <<'JS'
const FULL = { model: 'opus' }
const requested = args?.cheap ? 'haiku' : null
agent('a', { model: requested ?? 'opus' })
agent('b', { model: (cheap ? 'haiku' : undefined) || 'opus' })
agent('c', { model: (cheap ? 'haiku' : '') || 'opus' })
const run = ({ model = null } = {}) => agent('d', { model: model || 'opus' })
let model = null
if (deep) model = 'opus'
agent('e', { model: model || null || 'haiku' })
let given = null, later
if (deep) { given = { model: 'haiku' }; later = { model: 'haiku' } }
agent('f', given || FULL)
agent('g', later ?? FULL)
agent('h', { label: 'h', ...(false || FULL) })
agent('i', { model: requested && 'haiku' || 'opus' })
let tier
if (deep) tier = 'opus'; else tier = 'haiku'
agent('j', { model: tier })
JS
red "W26 红：最后一个操作数是空的；?? 不跳过空串；|| 不跳过空白串；&& 不跳过空值；追不到的形参不算空" "3 4 5 6 7 8" <<'JS'
const requested = args?.cheap ? 'haiku' : null
agent('a', { model: 'haiku' && requested })
agent('b', { model: args.model ?? null })
agent('c', { model: '' ?? 'opus' })
agent('d', { model: '  ' || 'opus' })
agent('e', { model: null && 'opus' })
const run = (prompt, opts) => agent(prompt, opts || { model: 'opus' })
JS

green "W27 绿：每一支要么写了 model，要么是免检 agentType" <<'JS'
const SCOUT = { agentType: 'Explore', effort: 'low' }
const WORKER = { model: 'opus', isolation: 'worktree' }
const TIER = { scout: SCOUT, judge: WORKER }
agent('a', { label: 'a', ...(readonly ? SCOUT : WORKER) })
agent('b', { label: 'b', ...TIER[kind] })
agent('c', readonly ? SCOUT : WORKER)
JS
red "W27 红：有一支两样都没有；两样分在两次互不相干的选择里，可能都落空" "4 5 6" <<'JS'
const SCOUT = { agentType: 'Explore' }, WORKER = { model: 'opus' }
const TIER = { scout: SCOUT, judge: WORKER, plan: { agentType: 'Plan' } }
agent('a', { label: 'a', ...TIER[kind] })
agent('b', { ...(readonly ? SCOUT : {}), ...(hard ? WORKER : {}) })
agent('c', { ...(readonly ? SCOUT : WORKER), agentType: 'Plan' })
JS

red "W28 红：生成 options 的函数可能走到末尾没 return" "6 8 10 12 14 16 18 20 22 24 26 28" <<'JS'
const byKind = kind => {
  if (kind === 'judge') return { model: 'opus' }
  if (kind === 'scan') return { model: 'haiku' }
}
agent('a', { label: 'a', ...byKind(kind) })
const bySwitch = kind => { switch (kind) { case 'judge': return { model: 'opus' }; case 'scan': return { model: 'haiku' } } }
agent('b', bySwitch(kind))
const byLoop = kind => { for (const tier of TIERS) { if (tier.kind === kind) return { model: 'opus' } } }
agent('c', byLoop(kind))
const byBreak = kind => { switch (kind) { case 'scan': break; default: return { model: 'opus' } } }
agent('d', byBreak(kind))
function byTry() { try { return { model: 'opus' } } catch { log('failed') } }
agent('e', byTry())
const byBare = kind => { if (!kind) return; return { model: 'opus' } }
agent('f', byBare(kind))
const byLabel = () => { search: { for (;;) { if (done()) break search; return { model: 'opus' } } } }
agent('g', byLabel())
const byEndless = () => { while (true) { if (done()) break; if (ok()) return { model: 'opus' } } }
agent('h', byEndless())
const nameOf = kind => { if (kind) return 'opus' }
agent('i', { model: nameOf(kind) })
const byThen = kind => { if (kind) { log(kind) } else { return { model: 'opus' } } }
agent('j', byThen(kind))
const byOther = kind => { if (kind) { return { model: 'opus' } } else { log(kind) } }
agent('k', byOther(kind))
const byAttempt = () => { try { if (ok()) return { model: 'opus' } } catch { return { model: 'haiku' } } }
agent('l', byAttempt())
JS
red "W28 红：带标签的 break 从内层循环跳出外层的 while (true)" "3" <<'JS'
const byOuter = () => { outer: while (true) { for (const x of XS) { if (x) break outer } if (ok()) return { model: 'opus' } } }
agent('m', byOuter())
JS
green "W28 绿：每条路径都 return 或 throw" <<'JS'
const byElse = kind => { if (kind === 'a') { return { model: 'opus' } } else if (kind) return { model: 'haiku' }; else throw new Error('x') }
agent('a', byElse(kind))
const bySwitch = kind => { switch (kind) { case 'a': case 'b': log('ab'); case cheap ? 1 : 2: return { model: 'opus' }; default: throw new Error(kind) } }
agent('b', bySwitch(kind))
const byTry = () => { try { return { model: 'opus' } } catch (e) { return { model: 'haiku' } } finally { log('done') } }
agent('c', byTry())
const byFinally = () => { try { log('x') } catch { log('y') } finally { return { model: 'opus' } } }
agent('d', byFinally())
const byEndless = () => { while (true) { for (const x of XS) { if (x) break } if (ok()) return { model: 'opus' } } }
agent('e', byEndless())
const byRetry = () => { for (let i = 0; ; i++) { if (ok(i)) return { model: 'opus' }; else continue } }
agent('f', byRetry())
const byBlock = () => { const a = 1, f = () => { log(a) }; function g() {} class K { m() {} } { return { model: 'opus' } } }
agent('g', byBlock())
const byLabel = () => { outer: for (;;) { switch (next()) { case 1: continue outer; default: break }
  return { model: 'opus' } } }
agent('h', byLabel())
const byDead = kind => { switch (kind) { case 'a': return { model: 'opus' }; break; default: { return { model: 'haiku' }; log('never') } } }
agent('j', byDead(kind))
const byContinue = () => { for (;;) { if (busy()) { continue } else { return { model: 'opus' } } break } }
agent('k', byContinue())
const fail = message => { throw new Error(message) }
agent('i', TIERS_BY_KIND[kind] ? { model: 'opus' } : fail('unknown kind'))
JS

green "W29 绿：常量数组按下标取，每一项都写了 model" <<'JS'
const LADDER = [{ model: 'haiku', effort: 'low' }, { model: 'opus', effort: 'high' }]
for (let i = 0; i < LADDER.length; i++) agent('a', { label: `try-${i}`, ...LADDER[i] })
agent('b', LADDER[0])
const LONGER = [...LADDER, { model: 'opus', effort: 'max' }]
agent('c', LONGER[Math.min(round, LONGER.length - 1)])
JS
red "W29 红：数组里有一项没写，或者有看不到的项（展开外面的、push、按下标赋值）；空数组" "3 5 7 9 11 13 15" <<'JS'
const LADDER = [{ model: 'haiku' }, { effort: 'high' }]
agent('a', LADDER[i])
const GIVEN = [...args.tiers, { model: 'opus' }]
agent('b', GIVEN[i])
const PUSHED = [{ model: 'opus' }]; PUSHED.push({ model: 'haiku' }, { effort: 'low' })
agent('c', PUSHED[i])
const PATCHED = [{ model: 'opus' }]; PATCHED[1] = { effort: 'low' }
agent('d', PATCHED[i])
const EMPTY = []
agent('e', EMPTY[i])
const MAYBE = []; if (deep) MAYBE[0] = { model: 'opus' }
agent('f', MAYBE[i])
const one = { label: 'g' }; one[key] = { model: 'opus' }
agent('g', one)
JS
green "W29 绿：对象表逐项补上的，每一项都写了 model；X['model'] = … 等于 X.model = …" <<'JS'
const TIERS = {}
TIERS.cheap = { model: 'haiku' }
TIERS['full'] = { model: 'opus' }
agent('a', TIERS[tier])
const run = (prompt, opts) => { opts['model'] = 'opus'; return agent(prompt, opts) }
JS
red "W29 红：对象表里有看不到的项" "3 4" <<'JS'
const TIERS = { ...args.tiers, full: { model: 'opus' } }
agent('a', TIERS[tier])
const run = (prompt, tiers) => { tiers.full = { model: 'opus' }; return agent(prompt, tiers[tier]) }
JS

# ============ S 组：要查的脚本从哪来 ============

PANEL="$HERE/../../../workflows/expert-panel.js"
wf_payload scriptPath="$PANEL"
want_silent "S1 expert-panel.js 原样放行"
# 上一条不能是「没解析成所以放行」：把它的满配档抽掉 model，四处调用必须恰好全被点名
sed "s/^const FULL_OPTS = { model: 'opus' }/const FULL_OPTS = {}/" "$PANEL" > "$TMP/panel.js"
wf_payload scriptPath="$TMP/panel.js"
want_lines "S1 expert-panel.js 抽掉满配档的 model" \
  "$(grep -nE '(=>|return|await) agent\($' "$PANEL" | cut -d: -f1 | tr '\n' ' ' | sed 's/ $//')" "$TMP/panel.js"

bad() { printf "export const meta = { name: '%s', description: 't' }\nlog('x')\nagent('%s')\n" "$1" "$1"; }
good() { printf "export const meta = { name: '%s', description: 't' }\nagent('%s', { model: 'opus' })\n" "$1" "$1"; }
bad bad > "$TMP/bad.js"
good good > "$TMP/good.js"

wf_payload scriptPath="$TMP/bad.js" resumeFromRunId=wf_00000000-000
want_lines "S2 scriptPath（续跑也查）" "3" "$TMP/bad.js"
wf_payload scriptPath="$TMP/good.js" script=@"$TMP/bad.js" name=bad
want_silent "S3 scriptPath 优先于 script / name：只查它（好）"
wf_payload scriptPath="$TMP/bad.js" script=@"$TMP/good.js"
want_lines "S3 scriptPath 优先于 script / name：只查它（坏）" "3" "$TMP/bad.js"
cp "$TMP/bad.js" "$PROJ/local.js"
wf_payload scriptPath=local.js
want_lines "S4 相对的 scriptPath 按 cwd 算" "3" "$PROJ/local.js"

SAVED="$HOME_DIR/.claude/workflows"
bad mine > "$SAVED/mine.js"
wf_payload name=mine args=json:'{"q": 1}'
want_lines "S5 name：个人目录 ~/.claude/workflows" "3" "$SAVED/mine.js"
good fine > "$SAVED/fine.js"
wf_payload name=fine
want_silent "S5 name：个人目录里写全了 model 的"
bad renamed > "$SAVED/other-file.js"
wf_payload name=renamed
want_lines "S5 name：文件名对不上时按 meta.name 找" "3" "$SAVED/other-file.js"

# 仓库 ${PROJ}：根上和子包里各有一份；仓库上一级目录里的不算
mkdir -p "$PROJ/.git" "$PROJ/.claude/workflows" "$PROJ/pkg/.claude/workflows" "$PROJ/pkg/src" "$TMP/.claude/workflows"
good mine > "$PROJ/.claude/workflows/mine.js"
wf_payload name=mine
want_silent "S6 name：项目目录优先于个人目录"
bad mine > "$PROJ/pkg/.claude/workflows/mine.js"
WF_CWD="$PROJ/pkg/src" wf_payload name=mine
want_lines "S6 name：从 cwd 往上，近的优先" "3" "$PROJ/pkg/.claude/workflows/mine.js"
bad fine > "$PROJ/.claude/workflows/fine.js"
WF_CWD="$PROJ/pkg/src" wf_payload name=fine
want_lines "S6 name：一直找到仓库根" "3" "$PROJ/.claude/workflows/fine.js"
bad above > "$TMP/.claude/workflows/above.js"
wf_payload name=above
want_silent "S6 name：不越过仓库根往上找"
mkdir -p "$TMP/config/workflows"
bad conf > "$TMP/config/workflows/conf.js"
wf_payload name=conf
export CLAUDE_CONFIG_DIR="$TMP/config"
want_lines "S7 name：CLAUDE_CONFIG_DIR 改了个人目录" "3" "$TMP/config/workflows/conf.js"
unset CLAUDE_CONFIG_DIR

wf_payload script=@"$TMP/good.js" name=renamed
want_lines "S8 script 和 name 同时给：已存的那份也查" "3" "$SAVED/other-file.js"
wf_payload script=@"$TMP/bad.js" name=no-such-workflow
want_lines "S8 script 和 name 同时给：内联的那份也查" "3" "内联 script"

js <<JS
await workflow('renamed', { q: 1 })
await workflow({ scriptPath: '$TMP/bad.js' })
agent('x', { model: 'opus' })
JS
wf_payload script=@"$TMP/s.js"
want_lines "S9 workflow() 起的子 workflow 也查" "3 3" "$SAVED/other-file.js" "$TMP/bad.js" "子 workflow"
green "S9 绿：子 workflow 写全了 / 名字算不出来 / 只是提到" <<JS
await workflow({ scriptPath: '$TMP/good.js' })
await workflow(args.next); tools.workflow('renamed'); log("workflow('renamed')")
await workflow('no-such-workflow')
JS

js <<'JS'
const run = (prompt, opts) => { opts.model = opts.model || 'opus'; return agent(prompt, opts) }
JS
cp "$TMP/s.js" "$TMP/defaults.js"
js <<JS
await workflow({ scriptPath: '$TMP/defaults.js' })
agent('x')
JS
wf_payload script=@"$TMP/s.js"
want_lines "S9 子 workflow 里 options 自己补默认值，主脚本照查" "3"

js <<'JS'
agent('x')
JS
WF_CALLER=a0000000000000001 wf_payload script=@"$TMP/s.js"
want_lines "S10 子 agent 里发起（stdin 带 agent_id）照样拦" "2"

# ============ O 组：输入看不懂 → 放行且零输出 ============

wf_payload
want_silent "O1 tool_input 是空对象"
wf_payload args=json:'{"question": "x"}' title=x
want_silent "O1 没有 script / name / scriptPath"
wf_payload script=json:'["agent(1)"]'
want_silent "O2 script 不是字符串"
wf_payload scriptPath=json:'{"path": "x"}' script=@"$TMP/bad.js"
want_silent "O2 scriptPath 不是字符串"
wf_payload name=json:'7'
want_silent "O2 name 不是字符串"
wf_payload scriptPath="$TMP/no-such.js"
want_silent "O3 scriptPath 指的文件不存在"
wf_payload scriptPath="$TMP"
want_silent "O3 scriptPath 是目录"
wf_payload name=no-such-workflow
want_silent "O4 name 找不到"
wf_payload name="plugin:audit"
want_silent "O4 插件里的 workflow（plugin:name）"
wf_payload script=
want_silent "O5 script 是空串"
for broken in "agent('x'" "agent('x)" 'agent(`x)' 'agent(`${x`)' "agent('x'))" "agent('x'] }"; do
  js <<<"$broken"
  wf_payload script=@"$TMP/s.js"
  want_silent "O6 脚本语法不完整：$broken"
done
raw_payload '{"tool_name": "Workflow", "tool_input": "agent(1)"}'
want_silent "O7 tool_input 不是对象"
raw_payload '{"tool_name": "Workflow", "tool_input": {"script": "agent('
want_silent "O8 stdin JSON 截断损坏"
raw_payload '{"tool_name": "workflow", "tool_input": {"script": "agent(1)"}}'
want_silent "O9 不是 Workflow 工具"
# 主脚本漏写、子脚本语法坏：子脚本查不了，不能把主脚本的问题一起吞掉
printf 'agent(' > "$TMP/broken.js"
js <<JS
await workflow({ scriptPath: '$TMP/broken.js' })
agent('x')
JS
wf_payload script=@"$TMP/s.js"
want_lines "O10 子脚本解析不了，主脚本照查" "3"
green "O11 没有 agent() 的脚本" <<'JS'
phase('Scan'); log('nothing to run')
JS

# ============ J 组：直接跑判定器 ============
# .sh 把判定器崩溃也当放行，上面的零输出分不清「认出来不归它管」和「崩了」；这里要求判定器自己 exit 0、零输出
JUDGE="$(dirname "$GUARD")/agent_model_check.py"
for raw in '' '{"tool_name": "Agent", "tool_in' '{"tool_name": "Agent\xff"}' '[1]' '{}' \
  '{"tool_name": "Agent", "tool_input": "x"}' '{"tool_name": "Agent", "tool_input": {"subagent_type": ["x"]}}' \
  '{"tool_name": "Workflow", "tool_input": "x"}' '{"tool_name": "Workflow", "tool_input": {"script": 1}}' \
  '{"tool_name": "Workflow", "tool_input": {"name": 1}}' '{"tool_name": "Workflow", "tool_input": {"scriptPath": 1}}' \
  '{"tool_name": "Workflow", "tool_input": {"scriptPath": "/nonexistent/x.js"}}' \
  '{"tool_name": "Workflow", "tool_input": {"name": "no-such-workflow"}}' \
  '{"tool_name": "Workflow", "tool_input": {"script": "agent("}}'; do
  printf '%b' "$raw" > "$TMP/p.json"
  out=$(HOME="$HOME_DIR" python3 -I "$JUDGE" < "$TMP/p.json" 2>&1)
  rc=$?
  if [ "$rc" -eq 0 ] && [ -z "$out" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[judge] J1 判定器认得出、不崩：${raw:-<空 stdin>}"
    echo "   exit: $rc (want 0，且零输出) / got: ${out:-<空>}"
  fi
done

# ============ T 组：耗时（宽松兜底 1000ms）============
took_ms() { # guard 跑一次 $TMP/p.json 的毫秒数，5 次平均。bash ≥ 5：EPOCHREALTIME 是微秒时间戳
  local t0 t1
  t0=${EPOCHREALTIME/./}
  # 限 CPU 5 秒：判定写坏时可能跑到天荒地老，让用例失败而不是卡住
  for _ in 1 2 3 4 5; do (ulimit -t 5; HOME="$HOME_DIR" bash "$GUARD" < "$TMP/p.json" > /dev/null 2>&1); done
  t1=${EPOCHREALTIME/./}
  echo $(( (t1 - t0) / 5000 ))
}
python3 -I -c '
print("export const meta = { name: \"t\", description: \"t\" }")
print("const FULL = { model: \"opus\" }")
stage = """const run{i} = (item, i) => {{
  // stage {i}: don\x27t trust quotes in comments
  const opts{i} = i / 2 > 1 ? {{ label: `r{i}:${{item.key}}`, ...FULL }} : {{ ...FULL, effort: \x27low\x27 }}
  return agent(`You review ${{item.name.replace(/[\x27"`]/g, \x27\x27)}} (part ${{i / 2}}).
Read the "whole" file; it\x27s {filler}`, {{ phase: \x27Scan\x27, ...opts{i} }})
}}"""
for i in range(200):
    print(stage.format(i=i, filler="long " * 12))' > "$TMP/s.js"
wf_payload script=@"$TMP/s.js"
want_silent "T1 $(($(wc -c < "$TMP/s.js") / 1024))KB 脚本、200 个写了 model 的 agent() 放行"
MS=$(took_ms)
if [ "$MS" -lt 1000 ]; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL[time] T1：${MS}ms"; fi
echo "   T1 $(($(wc -c < "$TMP/s.js") / 1024))KB 脚本：平均 ${MS}ms/次"

# 每次都读旧值再赋的变量：求值顺序不能把各次赋值的排列都走一遍
{
  echo "let state = { round: 0, model: 'haiku' }"
  echo "while (state.round < 5) {"
  echo "  const r = await agent('step', { label: 'step', model: state.model })"
  for i in $(seq 1 40); do echo "  if (r.k$i) state = { ...state, k$i: r.k$i }"; done
  echo "  if (r.hard) state = { ...state, model: 'opus' }"
  echo "  state = { ...state, round: state.round + 1 }"
  echo "}"
  echo "agent('summarize', state)"
  echo "agent('report')"
} | js
wf_payload script=@"$TMP/s.js"
MS=$(took_ms)
if [ "$MS" -lt 1000 ]; then
  pass=$((pass + 1))
  want_lines "T2 同一个变量有条件地重新赋值 42 次" "$(grep -c '' "$TMP/s.js")"
else
  fail=$((fail + 1))
  echo "FAIL[time] T2 同一个变量有条件地重新赋值 42 次：${MS}ms"
fi
echo "   T2 同一个变量重新赋值 42 次：平均 ${MS}ms/次"

# 语法写错的脚本也不能让判定器空转：忘了给返回的对象加括号。alarm 到点会杀掉判定器，退出码不是 10（拦）就算红
wf_payload script="const mk = (l) => { label: l, model: 'opus' }
await agent('p', mk('a'))"
perl -e 'alarm 5; exec @ARGV' python3 "$(dirname "$GUARD")/agent_model_check.py" < "$TMP/p.json" > /dev/null 2>&1
RC=$?
if [ "$RC" -eq 10 ]; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL[time] T3 忘了加括号的箭头函数：判定器 exit ${RC}（want 10，142 = 超时）"; fi

# ============ F 组：python3 缺失、判定器缺失 / 崩溃 → 放行且零输出 ============
want_quiet() { # $1 标签 · $2 guard 路径 · $3 PATH
  local out rc
  out=$(PATH="$3" "$BASH_BIN" "$2" < "$TMP/p.json" 2>&1)
  rc=$?
  if [ "$rc" -eq 0 ] && [ -z "$out" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL[fail-open] $1"
    echo "   exit: $rc (want 0，且零输出) / got: ${out:-<空>}"
  fi
}
mkdir -p "$TMP/emptybin" "$TMP/alone"
cp "$GUARD" "$TMP/alone/guard.sh"
for tool in Agent Workflow; do
  if [ "$tool" = Agent ]; then payload Agent general-purpose --; else wf_payload script=@"$TMP/bad.js"; fi
  # PATH 只剩一个空目录：guard 里的 python3 找不到（127）
  want_quiet "F1 ${tool}：PATH 里没有 python3" "$GUARD" "$TMP/emptybin"
  want_quiet "F2 ${tool}：判定器文件缺失" "$TMP/alone/guard.sh" "$PATH"
  for crash in 'raise RuntimeError("boom")' 'import sys; print("half a message"); sys.exit(1)'; do
    printf '%s\n' "$crash" > "$TMP/alone/agent_model_check.py"
    want_quiet "F3 ${tool}：判定器崩溃（${crash}）" "$TMP/alone/guard.sh" "$PATH"
  done
  rm -f "$TMP/alone/agent_model_check.py"
done

# 判定器的 stdout 跟着 locale 走：不是 UTF-8 时中文写不出去，一崩就静默放行
payload Agent general-purpose --
LC_ALL=en_US.ISO8859-1 assert_block "F4 locale 不是 UTF-8 时照样拦" "subagent_type=general-purpose" "${HOW[@]}"

# 点名的那一行里有不成对的代理字符（被截断的 emoji）
printf '%s' '{"tool_name":"Workflow","tool_input":{"script":"agent(\u0027\ud800\u0027)"},"cwd":"/tmp"}' > "$TMP/p.json"
assert_block "F5 摘录里有写不出去的字符时照样拦" "agent("

echo "PASS $pass / FAIL $fail"
[ "$fail" -eq 0 ]
