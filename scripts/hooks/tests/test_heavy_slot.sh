#!/usr/bin/env bash
# scripts/heavy_slot.py（全机重任务槽）的判别力自证。
#
# 跑法：bash scripts/hooks/tests/test_heavy_slot.sh
# 变异验证：SLOT=<改坏的副本> bash 本脚本 → 对应用例必须转红。已验的变异：
#   出队顺序改成按入队时间（不看优先级）→「部署门插队」红；live_tickets 不删死票 →「死票」红；
#   memory_refusal 恒返回 None →「内存压力」「空闲内存」「危急级」里不放行的各条红；它的压力判据只认 2 →「危急级」里不放行的各条红；
#   run 等满内存上限后遇危急也不放行 →「危急级：run 等满」两条红；run 不 set_inheritable（exec 时锁 fd 被关掉）→「A 占槽时 B 超时」红；
#   admit 的锁 fd 改成可继承且 exec 前不关 →「第一个还在跑时后来的就能放行」红；seconds_until_settled 恒返回 0 → 各条「隔开」红；
#   去掉 ahead == 0 →「先来的先放行」红；去掉危急分支 →「危急级等满不放行」红；去掉 has_expired 的插队 →「等满的不必排到最前」红；
#   cmd_admit 不看 HEAVY_SLOT_HELD →「已在槽内」红；admit 的默认等待上限 / 默认间隔改成别的数 →「默认值」两条红；
#   collect_status 的 held 恒真 / queue 倒序 / memory_refusal 恒 None / holder_alive 恒真 →「status --json」各条红；
#   cpu_ticks 改回问合计的 host_statistics →「次次是新读数」红；少加一个核、空闲取错格、忙闲对调 →「对得上系统的合计」红（第 11 节，只在 macOS 上测）。
# 除了第 11 节，读数全走 HEAVY_SLOT_FAKE_FILE，不看本机真实内存；槽目录在临时目录，不碰 ~/.cache/heavy-slot。
#
# 时序纪律（机器忙的时候起一个 python 就可能要好几秒，靠 sleep 余量成立的断言会偶发假红）：
#   · 占着不放的一方一律用 hold.sh，由测试在断言做完之后 release，不许写成「它 sleep N 秒，断言赶在 N 秒内做完」；
#   · 「它已经排上队 / 已经判过一次」靠等票文件、等 stderr 里的那句话，不靠 sleep 猜；
#   · 真实时间只断言下界。LIMIT 是坏了才会等满的上限，不是正常路径的预算。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SLOT=${SLOT:-$HERE/../../heavy_slot.py}
LIMIT=60
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
export HEAVY_SLOT_DIR="$T/slot" HEAVY_POLL=0.1 HEAVY_REPORT=1000 HEAVY_SLOT_FAKE_FILE="$T/fake"
# 几个等待上限收紧到 LIMIT：实现被改坏、该放行却不放行时，单条最多卡 LIMIT 秒就转红，不会一条卡满默认的一小时
export HEAVY_QUEUE_TIMEOUT=$LIMIT HEAVY_ADMIT_WAIT_MAX=$LIMIT HEAVY_CROWD_WAIT_MAX=$LIMIT
unset HEAVY_SLOT_HELD HEAVY_ADMITTED HEAVY_MEM_WAIT_MAX HEAVY_MIN_FREE_PCT HEAVY_MIN_DISK_GB CLAUDE_CODE_SESSION_ID
pass=0
fail=0

expect() {  # expect <标签> <条件命令…>
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; fi
}
replace_file() { cat > "$1.new" && mv "$1.new" "$1"; }   # 等待者一直在轮询：直接 > 覆写会让它读到空文件，当成「读不到」放行
readings() { echo "$1" | replace_file "$T/fake"; }        # 压力等级 空闲% swap已用GB 磁盘剩余GB
normal() { readings "1 50 2 100"; }
wait_until() {  # wait_until <条件命令…>：最多等 LIMIT 秒
  local i
  for i in $(seq $((LIMIT * 10))); do "$@" && return 0; sleep 0.1; done
  return 1
}
wait_file() { wait_until [ -e "$1" ]; }
has_text() { grep -Eq "$2" "$1" 2>/dev/null; }
wait_text() { wait_until has_text "$1" "$2"; }            # wait_text <文件> <正则>
never_waited() { ! has_text "$1" "等放行"; }              # never_waited <stderr 文件>：别改成要求它是空的，机器卡一下，放行时就会多说一句等了几秒
is_queued() { grep -qs "\"label\": \"$2\"" "$HEAVY_SLOT_DIR/$1"/*.json; }
wait_queued() { wait_until is_queued "$1" "$2"; }         # wait_queued <queue|admit-queue> <label>：票改名落位时已持锁，看到即已排上
slot() { python3 "$SLOT" "$@"; }
start() {  # start <名> <heavy_slot 参数…>：后台起，stderr 进 <名>.err，结束后退出码进 <名>.rc
  local name="$1"; shift
  { slot "$@" 2> "$T/$name.err"; echo $? | replace_file "$T/$name.rc"; } &
}
is_running() { [ ! -e "$T/$1.rc" ]; }
ends_with() { wait_file "$T/$1.rc" && [ "$(cat "$T/$1.rc")" = "$2" ]; }   # ends_with <名> <退出码>
# 被包命令的替身：报到后一直占着，直到 release <名>。临时目录没了、或过了约 10 分钟也会自己退，不留孤儿
cat > "$T/hold.sh" <<'SH'
touch "$1.started"
for _ in $(seq 6000); do
  [ -e "$1.release" ] || [ ! -d "${0%/*}" ] && exit 0
  sleep 0.1
done
SH
release() { touch "$T/$1.release"; }
status_json() {  # status_json <python 表达式，s = 解析后的 status --json>
  slot status --json 2>&1 | python3 -c 'import json, sys; s = json.load(sys.stdin); print(eval(sys.argv[1]))' "$1"
}

# ── 1. run：exec 成目标命令，透传退出码，带 HEAVY_SLOT_HELD ──
normal
out=$(slot run --label t1 -- sh -c 'echo "held=$HEAVY_SLOT_HELD"; exit 3' 2>/dev/null); rc=$?
expect "run 透传退出码（rc=${rc}）" [ "$rc" = 3 ]
expect "run 设 HEAVY_SLOT_HELD（out=${out}）" [ "$out" = "held=t1" ]

# ── 2. 互斥：A 占着时 B 排队超时；A 结束后 B 拿到 ──
start A run --label A -- sh "$T/hold.sh" "$T/A"
wait_file "$T/A.started"
err=$(slot run --label B --wait-max 0.5 -- true 2>&1); rc=$?
expect "A 占槽时 B 超时退 75（rc=${rc}）" [ "$rc" = 75 ]
expect "超时信息点名占槽者（${err}）" grep -q "占槽：A" <<< "$err"
out=$(HEAVY_SLOT_HELD=outer slot run --wait-max 0.5 -- sh -c 'echo reentrant' 2>/dev/null); rc=$?
expect "已在槽内（HEAVY_SLOT_HELD）的重入不排队（rc=$rc out=${out}）" [ "$rc:$out" = "0:reentrant" ]
status=$(slot status 2>&1)
expect "status 显示占槽者（${status}）" grep -q "占槽：A" <<< "$status"
err=$(slot run --label B --wait-max 0.5 --fail-exit 2 -- true 2>&1); rc=$?
expect "--fail-exit 生效（rc=${rc}）" [ "$rc" = 2 ]
release A
expect "A 正常结束" ends_with A 0
slot run --label B -- true 2>/dev/null; rc=$?
expect "A 结束后 B 拿到槽（rc=${rc}）" [ "$rc" = 0 ]
status=$(slot status 2>&1)
expect "空闲时 status 说槽空闲（${status}）" grep -q "槽空闲" <<< "$status"

# ── 3. acquire 给 bash 用：shell 退出后，继承了 fd 的后台子进程仍占着槽 ──
bash -c 'exec 7>>"$(python3 "$1" lockfile)"
python3 "$1" acquire --fd 7 --holder-pid $$ --label shell 2>/dev/null || exit 9
sh "$2/hold.sh" "$2/child" &
exit 0' _ "$SLOT" "$T"; rc=$?
expect "acquire 成功（rc=${rc}）" [ "$rc" = 0 ]
wait_file "$T/child.started"
slot run --label B --wait-max 0.5 -- true 2>/dev/null; rc=$?
expect "协调 shell 已退出、子进程还在跑时槽仍占着（rc=${rc}）" [ "$rc" = 75 ]
release child
slot run --label B -- true 2>/dev/null; rc=$?
expect "子进程退出后槽自动释放（rc=${rc}）" [ "$rc" = 0 ]
bash -c 'python3 "$1" acquire --fd 7 --holder-pid $$ 2>/dev/null' _ "$SLOT"; rc=$?
expect "acquire 的 fd 没打开就拒绝（rc=${rc}）" [ "$rc" = 75 ]

# ── 4. 优先级：先入队的 adhoc 让后入队的 deploy 先出队 ──
: > "$T/order"
start A2 run --label A2 -- sh "$T/hold.sh" "$T/A2"
wait_file "$T/A2.started"
start C run --priority adhoc --label C -- sh -c "echo C >> '$T/order'"
wait_queued queue C
start D run --priority deploy --label D -- sh -c "echo D >> '$T/order'"
wait_queued queue D
# 塔台读的就是这几个字段（session-board/server/heavySlot.ts）
got=$(status_json '[s["held"], s["holder"]["label"], s["holder_alive"], s["memory_refusal"]]')
expect "status --json 给出占槽者（${got}）" [ "$got" = "[True, 'A2', True, None]" ]
got=$(status_json '[(t["label"], t["priority"], type(t["pid"]).__name__, "T" in t["enqueued"]) for t in s["queue"]]')
expect "status --json 按出队顺序列出排队的（${got}）" [ "$got" = "[('D', 'deploy', 'int', True), ('C', 'adhoc', 'int', True)]" ]
release A2
wait
order=$(tr '\n' ' ' < "$T/order")
expect "部署门插队到 adhoc 前面（顺序：${order}）" [ "$order" = "D C " ]

got=$(status_json '[s["held"], s["queue"], s["holder_alive"]]')
expect "都跑完后 status --json 说槽空、没人排、上一个已退出（${got}）" [ "$got" = "[False, [], False]" ]

# ── 5. 死票：主人已死（票上没锁）的票不挡路，并被清掉 ──
dead="$HEAVY_SLOT_DIR/queue/0-00000000000000000001-99999.json"
echo '{"label":"dead"}' > "$dead"
slot run --label E --wait-max 2 -- true 2>/dev/null; rc=$?
expect "死票不挡路（rc=${rc}）" [ "$rc" = 0 ]
expect "死票被清掉" [ ! -e "$dead" ]

# ── 6. 内存判据 ──
readings "2 50 2 100"
err=$(HEAVY_MEM_WAIT_MAX=0.3 slot run --wait-max 5 -- true 2>&1); rc=$?
expect "内存压力：等满上限照常放行（rc=${rc}）" [ "$rc" = 0 ]
expect "内存压力：放行时喊出来（${err}）" grep -q "照常放行" <<< "$err"
err=$(HEAVY_MEM_WAIT_MAX=3600 slot run --wait-max 0.5 -- true 2>&1); rc=$?
expect "内存压力：没等满就排队超时（rc=${rc}）" [ "$rc" = 75 ]
expect "内存压力：超时原因是内存（${err}）" grep -q "内存压力等级 2" <<< "$err"
got=$(status_json 's["memory_refusal"]')
expect "status --json 说明内存为什么不放行（${got}）" grep -q "内存压力等级 2" <<< "$got"
# 危急级的读数都把空闲给足，只剩压力判据能拦：空闲也不足的话，压力判据坏了会被空闲判据顺手拦下
readings "4 50 7 100"
HEAVY_MEM_WAIT_MAX=3600 slot run --wait-max 0.5 -- touch "$T/run_critical" 2>/dev/null; rc=$?
expect "危急级：run 没等满就排队超时，退 75（rc=${rc}）" [ "$rc" = 75 ]
expect "危急级：run 没等满时没有起命令" [ ! -e "$T/run_critical" ]
HEAVY_MEM_WAIT_MAX=0.3 slot run --wait-max 5 -- touch "$T/run_critical" 2>/dev/null; rc=$?
expect "危急级：run 等满内存上限照常放行，和 admit 不同（rc=${rc}）" [ "$rc" = 0 ]
expect "危急级：run 等满后真的起了命令" [ -e "$T/run_critical" ]
readings "1 10 2 100"
err=$(HEAVY_MEM_WAIT_MAX=3600 slot run --wait-max 0.5 -- true 2>&1); rc=$?
expect "空闲内存不足时不放行（rc=${rc}）" [ "$rc" = 75 ]
expect "原因是空闲内存（${err}）" grep -q "空闲内存 10%" <<< "$err"
rm -f "$T/fake"
slot run --wait-max 2 -- true 2>/dev/null; rc=$?
expect "读数读不到时放行（fail-open，rc=${rc}）" [ "$rc" = 0 ]

# ── 7. 磁盘不足直接拒绝，不排队 ──
readings "1 50 2 5"
err=$(slot run --wait-max 30 -- true 2>&1); rc=$?
expect "磁盘不足退 75（rc=${rc}）" [ "$rc" = 75 ]
expect "原因是磁盘（${err}）" grep -q "磁盘只剩 5G" <<< "$err"

# ── 8. 旋钮不合法：边界处报错 ──
normal
err=$(HEAVY_POLL=abc slot run -- true 2>&1); rc=$?
expect "旋钮不合法退 75（rc=${rc}）" [ "$rc" = 75 ]
expect "点名旋钮（${err}）" grep -q "HEAVY_POLL" <<< "$err"

# ── 9. admit：不占槽的放行口 ──
# 默认把间隔关掉。测「隔开」时把间隔设成 3600（FOREVER），靠改写 admit.json 里的上次放行时刻让它满，不等真实时间。
export HEAVY_ADMIT_SETTLE=0
FOREVER=3600
RECORD="$HEAVY_SLOT_DIR/admit.json"
stamp_record() { echo "{\"label\":\"stamped\",\"admitted\":\"-\",\"admitted_epoch\":$1}" | replace_file "$RECORD"; }
epoch_of_record() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["admitted_epoch"])' "$RECORD"; }
is_gap_at_least() { python3 -c 'import sys; a, b, low = map(float, sys.argv[1:]); sys.exit(b - a < low)' "$@"; }

normal
out=$(printf 'from-stdin' | slot admit --label q -- sh -c 'echo "held=${HEAVY_SLOT_HELD:-none} $(cat)"; exit 3' 2>"$T/err"); rc=$?
expect "admit 透传退出码（rc=${rc}）" [ "$rc" = 3 ]
expect "admit 透传 stdin，且不冒充占了槽（out=${out}）" [ "$out" = "held=none from-stdin" ]
expect "内存正常时 admit 不用等（$(cat "$T/err")）" never_waited "$T/err"
err=$(slot admit -- /no/such/bin 2>&1); rc=$?
expect "admit 起不来的命令退 127（rc=${rc}）" [ "$rc" = 127 ]
err=$(slot admit --label q 2>&1); rc=$?
expect "admit 没给命令就报错（${err}）" grep -q "admit 后面要跟" <<< "$err"

start A3 run --label A3 -- sh "$T/hold.sh" "$T/A3"
wait_file "$T/A3.started"
start beside admit --label beside -- true
expect "槽被长任务占着时 admit 照样放行" ends_with beside 0
expect "此时长任务确实还占着槽" is_running A3
release A3
wait

readings "2 50 2 100"
start waiter admit --label waiter --wait-max $FOREVER -- touch "$T/admitted"
wait_text "$T/waiter.err" "等放行 .*内存压力等级 2"   # 至少已经判过一次、被内存挡下
status=$(slot status 2>&1)
expect "status 列出等放行的进程（${status}）" grep -Eq "等放行（admit）：1 个（waiter pid [0-9]+）" <<< "$status"
sleep 1.2   # 真的要等：放行时报「等了多久」以等满 1 秒为界
expect "内存吃紧时 admit 不起命令" [ ! -e "$T/admitted" ]
normal
expect "内存缓下来后放行" ends_with waiter 0
expect "被放行的命令真的跑了" [ -e "$T/admitted" ]
expect "等过才放行的会说等了多久（$(cat "$T/waiter.err")）" has_text "$T/waiter.err" "放行，等了"
status=$(slot status 2>&1)
expect "status 显示没人在等、上次放行是谁（${status}）" grep -Eq "等放行（admit）：0 个；上次放行：[0-9-]+T.*（waiter）" <<< "$status"

# 两个等待者：内存缓下来的那一刻只放先来的，后来的要等间隔满；间隔一满，第一个还在跑也照样放。
# first 的轮询调慢到 3 秒：不排队的实现会让轮询快的 second 抢先
readings "2 50 2 100"
stamp_record 0
HEAVY_POLL=3 HEAVY_ADMIT_SETTLE=$FOREVER start first admit --label first --wait-max $FOREVER -- sh "$T/hold.sh" "$T/first"
wait_text "$T/first.err" "内存压力等级 2"
HEAVY_REPORT=0 HEAVY_ADMIT_SETTLE=$FOREVER start second admit --label second --wait-max $FOREVER -- sh "$T/hold.sh" "$T/second"
wait_queued admit-queue second
normal
expect "两个等待者里先来的先放行" wait_file "$T/first.started"
expect "后来的看到刚放行过一个，隔开不放" wait_text "$T/second.err" "刚放行过一个"
expect "先来的放行时后来的还没放行" [ ! -e "$T/second.started" ]
stamp_record 0
expect "间隔满了，第一个还在跑时后来的就能放行（放行口不独占，锁没被继承）" wait_file "$T/second.started"
release first; release second
wait

readings "2 50 2 100"
err=$(slot admit --wait-max 0.4 -- sh -c 'exit 4' 2>&1); rc=$?
expect "警告级等满照常放行（rc=${rc}）" [ "$rc" = 4 ]
expect "等满放行会喊出来（${err}）" grep -q "已等满 0s，照常放行" <<< "$err"
err=$(HEAVY_ADMIT_WAIT_MAX=0.4 slot admit -- sh -c 'exit 4' 2>&1); rc=$?
expect "默认等待上限取 HEAVY_ADMIT_WAIT_MAX（rc=${rc}）" [ "$rc:$(grep -c "已等满 0s" <<< "$err")" = 4:1 ]

# 两个默认值决定「只错峰」有多松，各钉一次。走 main() 的真实取值路径，只换掉要花时间的那一步，把它收到的数印出来
admit_default() {  # admit_default <替换语句>
  python3 -B -c "import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[1])))
import heavy_slot
heavy_slot.exec_command = lambda command: 0
$1
heavy_slot.main(['admit', '--', 'true'])" "$SLOT"
}
normal
default_wait=$(unset HEAVY_ADMIT_WAIT_MAX; admit_default 'heavy_slot.wait_for_admission = lambda **asked: print(round(asked["wait_max"]))')
expect "admit 默认最多等 90 秒（默认值=${default_wait}）" [ "$default_wait" = 90 ]
default_wait=$(unset HEAVY_CROWD_WAIT_MAX; admit_default 'heavy_slot.wait_for_admission = lambda **asked: print(round(asked["crowd_wait_max"]))')
expect "本机跑着的多时 admit 默认最多等 600 秒（默认值=${default_wait}）" [ "$default_wait" = 600 ]
default_settle=$(unset HEAVY_ADMIT_SETTLE; admit_default 'heavy_slot.seconds_until_settled = lambda last, settle: print(round(settle)) or 0.0')
expect "admit 默认两次放行隔 15 秒（默认值=${default_settle}）" [ "$default_settle" = 15 ]
readings "2 50 2 100"

# 等满的也要互相隔开：报到 1 秒以上（上限 0.3）说明早就等满了，而且判过之后仍没放
stamp_record "$(date +%s)"
HEAVY_REPORT=0 HEAVY_ADMIT_SETTLE=$FOREVER start late admit --label late --wait-max 0.3 -- true
expect "等满的仍要和上一个隔开" wait_text "$T/late.err" "等放行 [1-9][0-9]*s，内存压力"
expect "没隔开之前不放" is_running late
stamp_record 0
expect "间隔满了等满的就放行" ends_with late 0

readings "4 50 7 100"
err=$(slot admit --wait-max 0.4 -- touch "$T/critical" 2>&1); rc=$?
expect "危急级等满不放行，退 75（rc=${rc}）" [ "$rc" = 75 ]
expect "危急级不放行说明原因（${err}）" grep -q "内存压力等级 4.*不放行" <<< "$err"
expect "危急级没有起命令" [ ! -e "$T/critical" ]
slot admit --wait-max 0.4 --fail-exit 9 -- true 2>/dev/null; rc=$?
expect "admit 的 --fail-exit 生效（rc=${rc}）" [ "$rc" = 9 ]
out=$(HEAVY_SLOT_HELD=outer HEAVY_ADMIT_SETTLE=$FOREVER slot admit --wait-max 0.4 -- echo reentrant 2>&1); rc=$?
expect "已在槽内的 admit 不等、不看内存（rc=$rc out=${out}）" [ "$rc:$out" = "0:reentrant" ]   # 只要等过，stderr 就会多一句

# 排在前面的愿意久等，不许拖住后面已经等满的
start patient admit --label patient --wait-max $FOREVER -- true
wait_queued admit-queue patient
start expired4 admit --label expired4 --wait-max 0.4 -- true
expect "危急级：等满的不必排到最前就能退" ends_with expired4 75
readings "2 50 2 100"
start expired2 admit --label expired2 --wait-max 0.4 -- true
expect "警告级：等满的不必排到最前就能放行" ends_with expired2 0
expect "愿意久等的还在等" is_running patient
normal
expect "愿意久等的最后也放行" ends_with patient 0
wait
# 排在最前的被挂起了（终端里按了 Ctrl-Z），它自己也早过了上限
stamp_record "$(date +%s)"
HEAVY_REPORT=0 HEAVY_ADMIT_SETTLE=$FOREVER start frozen admit --label frozen --wait-max 0.3 -- true
wait_text "$T/frozen.err" "等放行 [1-9][0-9]*s，刚放行过一个"
frozen_pid=$(status_json 's["admit_queue"][0]["pid"]')
kill -STOP "$frozen_pid"
stamp_record 0
start behind admit --label behind --wait-max 0.4 -- true
expect "排在最前的被挂起了：后面的等满自己那份照样走" ends_with behind 0
kill -CONT "$frozen_pid"
stamp_record 0
expect "挂起的缓过来也放行" ends_with frozen 0
wait

# 间隔的真实时长：两次放行一前一后跑完才读记录，中间没有别人会覆盖它
slot admit -- true 2>/dev/null
before=$(epoch_of_record)
HEAVY_ADMIT_SETTLE=2 slot admit -- true 2>/dev/null
after=$(epoch_of_record)
expect "内存正常时连续两次放行也隔开 settle（${before} → ${after}）" is_gap_at_least "$before" "$after" 2

# 记录在未来（时钟往回拨过）不算数，不能一直等；死票不挡路
stamp_record 99999999999
HEAVY_ADMIT_SETTLE=$FOREVER start future admit --label future -- true
expect "放行记录在未来时不干等" ends_with future 0
stamp_record 0
dead="$HEAVY_SLOT_DIR/admit-queue/0-00000000000000000001-99999.json"
echo '{"label":"dead"}' > "$dead"
start after_dead admit --label after_dead --wait-max $FOREVER -- true
expect "主人已死的票不挡放行" ends_with after_dead 0
expect "主人已死的放行票被清掉" [ ! -e "$dead" ]
rm -f "$dead"
wait

# ── 10. 本机同时跑几个 ──
# 「跑了多久」看位子票文件名里的时刻，测试直接往回拨，不等真实时间
normal
RUNNING="$HEAVY_SLOT_DIR/running"
backdate() {  # backdate <名> <秒>：让占着位子的那个看着已经跑了这么久
  python3 - "$RUNNING" "$1" "$2" <<'PY'
import json, sys, time
from pathlib import Path
folder, label, seconds = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
path = next(path for path in folder.glob("*.json") if json.loads(path.read_text())["label"] == label)
rank, _, pid = path.name.split("-")
path.rename(path.with_name(f"{rank}-{time.time_ns() - seconds * 10 ** 9:020d}-{pid}"))
PY
}
occupy() {  # occupy <名>：在本机占一个位子，直到 release <名>
  start "$1" admit --label "$1" -- sh "$T/hold.sh" "$T/$1"
  wait_file "$T/$1.started"
}
goes_now() { slot admit --label now --wait-max $FOREVER -- true 2> "$T/now.err" & local pid=$!; wait_until is_gone $pid && never_waited "$T/now.err"; }
is_gone() { ! kill -0 "$1" 2>/dev/null; }

for name in p1 p2 p3 p4; do occupy $name; done
expect "本机在跑的不到 5 个：马上放" goes_now
readings "2 50 2 100"
HEAVY_ADMIT_WAIT_MAX=0.4 HEAVY_CROWD_WAIT_MAX=$FOREVER start b1 admit --label b1 -- true
expect "拦住它的只是内存：按平时的上限等" ends_with b1 0
normal
occupy p5
got=$(status_json 'sorted(task["label"] for task in s["running"])')
expect "status --json 列出本机在跑的（${got}）" [ "$got" = "['p1', 'p2', 'p3', 'p4', 'p5']" ]
backdate p1 3600
status=$(slot status 2>&1)
expect "status 说本机在跑几个、各跑了多久（${status}）" grep -Eq "本机在跑：5 个（p1 6[0-9] 分钟、p2 " <<< "$status"
HEAVY_REPORT=0 start b2 admit --label b2 --wait-max $FOREVER -- true
expect "到 5 个（跑了一小时的也算）：新的先等着，说清在等什么" wait_text "$T/b2.err" "本机已经有 5 个在跑（p1、p2、p3、p4、p5），跑完一个再放"
slot run --label straight -- true 2>/dev/null; rc=$?
expect "拿槽的不等位子（rc=${rc}）" [ "$rc" = 0 ]
expect "一个都没跑完：接着等" is_running b2
backdate p5 7201
expect "跑了两小时以上的当常驻服务，不算" ends_with b2 0
release p5

HEAVY_REPORT=0 start c1 admit --label c1 --wait-max $FOREVER -- sh "$T/hold.sh" "$T/c1"
HEAVY_REPORT=0 start c2 admit --label c2 --wait-max $FOREVER -- sh "$T/hold.sh" "$T/c2"
wait_until eval '[ -e "$T/c1.started" ] || [ -e "$T/c2.started" ]'
[ -e "$T/c1.started" ] && { goes=c1; waits=c2; } || { goes=c2; waits=c1; }
expect "只剩一个位子、两个一起来：放了一个，另一个看到已经有 5 个" wait_text "$T/$waits.err" "本机已经有 5 个在跑"
expect "只剩一个位子、两个一起来：另一个没起" [ ! -e "$T/$waits.started" ]
release $goes
expect "跑完一个就放下一个" wait_file "$T/$waits.started"

err=$(HEAVY_CROWD_WAIT_MAX=0.4 slot admit -- sh -c 'exit 4' 2>&1); rc=$?
expect "挤的时候等满另一个上限：照常放行，喊出来（rc=${rc}，${err}）" grep -q "本机已经有 5 个在跑.*已等满 0s，照常放行" <<< "$err"
expect "挤的时候等满照常放行：命令真的跑了（rc=${rc}）" [ "$rc" = 4 ]
err=$(slot admit --wait-max 0.4 -- sh -c 'exit 4' 2>&1); rc=$?
expect "--wait-max 写了就按它，挤的时候也一样（rc=${rc}，${err}）" [ "$rc:$(grep -c "已等满 0s" <<< "$err")" = 4:1 ]
HEAVY_ADMIT_WAIT_MAX=0.4 HEAVY_CROWD_WAIT_MAX=$FOREVER HEAVY_REPORT=0 start e1 admit --label e1 -- true
expect "挤的时候不按平时那个上限放" wait_text "$T/e1.err" "等放行 [1-9][0-9]*s，本机已经有 5 个在跑"
readings "4 50 7 100"
err=$(slot admit --wait-max 0.4 -- true 2>&1); rc=$?
expect "挤着又危急：等满也不放（rc=${rc}）" [ "$rc" = 75 ]
normal
expect "挤着的还没放" is_running e1

# 放行的命令里面再走放行口：外面那层占着位子在等它
out=$(slot admit --label outer --wait-max 0.4 -- sh -c 'echo $$; python3 "$1" admit --label inner -- sh -c "echo \$HEAVY_ADMITTED" 2> "$2/inner.err"' _ "$SLOT" "$T" 2>/dev/null)
expect "里面的不等位子，也不排在外面那些后头（$(cat "$T/inner.err")）" never_waited "$T/inner.err"
expect "里面的看得到外面那层的 pid（${out}）" [ "$(uniq -c <<< "$out" | awk '{print $1}')" = 2 ]
release $waits
expect "让出位子后，挤着的放行了" ends_with e1 0

# 等多久算等满。换掉时钟，把 admit 原样跑一遍：不花真实时间，机器卡几秒也不影响。内存一直在警告，所以放行的那一秒就是等满的那一秒
admitted_at() {  # admitted_at <平时的上限> <挤的上限> [哪几段时间挤，如 0-120,150-200]
  HEAVY_ADMIT_WAIT_MAX=$1 HEAVY_CROWD_WAIT_MAX=$2 HEAVY_POLL=1 python3 -B -c "import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[1])))
import heavy_slot
now, crowded = [0.0], [tuple(map(int, span.split('-'))) for span in sys.argv[2].split(',') if span]
heavy_slot.age_of = lambda path: now[0]
heavy_slot.time.sleep = lambda seconds: now.append(now.pop() + seconds)
heavy_slot.running_here = lambda directory: [heavy_slot.Running('x', '', 0)] * (5 if any(start <= now[0] < end for start, end in crowded) else 4)
heavy_slot.exec_command = lambda command: print(round(now[0])) or 0
heavy_slot.main(['admit', '--', 'true'])" "$SLOT" "${3:-}" 2>/dev/null
}
readings "2 50 2 100"
at=$(admitted_at 90 600); expect "没挤过：等满 90 秒（第 ${at} 秒放）" [ "$at" = 90 ]
at=$(admitted_at 90 600 0-120); expect "挤着等的不算进平时的上限（挤到 120 秒，第 ${at} 秒放）" [ "$at" = 209 ]
at=$(admitted_at 90 600 0-120,150-200); expect "又挤了一阵也不重新等满（第 ${at} 秒放）" [ "$at" = 259 ]
at=$(admitted_at 90 600 0-550); expect "两段加起来不超过挤的上限（挤到 550 秒，第 ${at} 秒放）" [ "$at" = 600 ]
at=$(admitted_at 900 600); expect "没挤过的不受挤的上限限制（第 ${at} 秒放）" [ "$at" = 900 ]
normal

HEAVY_ADMITTED=outer start f1 admit --label f1 -- sh "$T/hold.sh" "$T/f1"
wait_file "$T/f1.started"
expect "里面的不另算：在跑的还是 4 个，新的马上放" goes_now
release f1

# 占着槽的那个也算
start g1 run --label g1 -- sh "$T/hold.sh" "$T/g1"
wait_file "$T/g1.started"
HEAVY_REPORT=0 start g2 admit --label g2 --wait-max $FOREVER -- true
expect "占着槽的也算在跑的" wait_text "$T/g2.err" "本机已经有 5 个在跑（.*g1）"
release g1
expect "槽放开了就放" ends_with g2 0

# 命令退出了、它留下的子进程还在跑：位子还占着
start h1 admit --label h1 -- sh -c 'sh "$1/hold.sh" "$1/h1child" & exit 0' _ "$T"
wait_file "$T/h1child.started"
expect "命令自己已经退出" ends_with h1 0
HEAVY_REPORT=0 start h2 admit --label h2 --wait-max $FOREVER -- true
expect "它留下的子进程还占着位子" wait_text "$T/h2.err" "本机已经有 5 个在跑（.*h1）"
release h1child
expect "子进程也退出了就放" ends_with h2 0

# 谁先走：会话在本机占得少的先走，不是先来先得
CLAUDE_CODE_SESSION_ID=greedy occupy i1
CLAUDE_CODE_SESSION_ID=greedy HEAVY_REPORT=0 start i2 admit --label i2 --wait-max $FOREVER -- sh "$T/hold.sh" "$T/i2"
wait_text "$T/i2.err" "本机已经有 5 个在跑"
CLAUDE_CODE_SESSION_ID=modest HEAVY_REPORT=0 start i3 admit --label i3 --wait-max $FOREVER -- sh "$T/hold.sh" "$T/i3"
wait_text "$T/i3.err" "本机已经有 5 个在跑"
release p4
expect "没占位子的会话后来却先走" wait_file "$T/i3.started"
expect "占着位子的会话先来却还等着" [ ! -e "$T/i2.started" ]
for name in p1 p2 p3 i1 i2 i3; do release $name; done
wait

# 里面去排重任务槽的：外面那层只是在等它，一个任务只算一次
out=$(slot admit --label wrap -- sh -c 'python3 "$1" run --label job -- python3 "$1" status --json' _ "$SLOT" 2>/dev/null \
  | python3 -c 'import json, sys; print([task["label"] for task in json.load(sys.stdin)["running"]])')
expect "里面拿到了槽：只算槽里那个（${out}）" [ "$out" = "['job']" ]
start k1 run --label k1 -- sh "$T/hold.sh" "$T/k1"
wait_file "$T/k1.started"
start k2 admit --label k2 -- sh -c 'python3 "$1" run --label k2job -- true' _ "$SLOT"
expect "放行的脚本在里面排上了槽" wait_queued queue k2job
got=$(status_json '[task["label"] for task in s["running"]]')
expect "里面还在排槽：外面那层不算在跑（${got}）" [ "$got" = "['k1']" ]
release k1
expect "槽放开了，里面的接着跑完" ends_with k2 0

# 在跑的不多时，里面的不先走：不然一个脚本里连着十几条，外面的一条都插不进来
stamp_record "$(date +%s)"
HEAVY_ADMIT_SETTLE=$FOREVER start j1 admit --label j1 --wait-max $FOREVER -- true
wait_queued admit-queue j1
HEAVY_ADMITTED=1 HEAVY_ADMIT_SETTLE=$FOREVER start j2 admit --label j2 --wait-max $FOREVER -- true
wait_queued admit-queue j2
stamp_record 0
expect "在跑的不多时：外面先来的先走" ends_with j1 0
expect "在跑的不多时：里面后来的还隔着" is_running j2
stamp_record 0
expect "在跑的不多时：里面的随后也走" ends_with j2 0
wait

# ── 11. CPU 计数 ──
# 真的问内核，只有 macOS 有这个接口。对不对拿系统现成的合计来比：它会旧上一秒，和开机以来的累计比可以忽略；它只有 32 位，按绕回算差
if [ "$(uname)" = Darwin ]; then
  read -r stale gap <<< "$(python3 -B -c "import ctypes, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[1])))
import heavy_slot
seen = []
for _ in range(30):
    seen.append(heavy_slot.cpu_ticks())
    time.sleep(0.05)
libc, whole, size = ctypes.CDLL(None), (ctypes.c_uint32 * 4)(), ctypes.c_uint32(4)
libc.host_statistics(libc.mach_host_self(), 3, ctypes.byref(whole), ctypes.byref(size))
gaps = [abs((ours - theirs + 2 ** 31) % 2 ** 32 - 2 ** 31) / ours for ours, theirs in zip(seen[-1], (sum(whole) - whole[2], sum(whole)))]
print(sum(before == after for before, after in zip(seen, seen[1:])), round(1000 * max(gaps)))" "$SLOT")"
  expect "连着问也次次是新读数（和上一次一样的有 ${stale} 次）" [ "${stale:-30}" -le 3 ]
  expect "忙的和总的都对得上系统的合计（差千分之 ${gap}）" [ "${gap:-1000}" -le 10 ]
fi

echo "heavy_slot: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
