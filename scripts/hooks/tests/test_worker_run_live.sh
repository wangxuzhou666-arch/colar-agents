#!/usr/bin/env bash
# scripts/worker_run.py 的真机端到端测试：真的连工作机、真的在沙箱里跑。安全相关的保证只有在这里跑过才算数。
#
# 跑法：WORKER_RUN_LIVE=1 bash scripts/hooks/tests/test_worker_run_live.sh [节名]      （全跑约 3 分钟；没设开关就跳过）
#   节名写几个字就行，按正则匹配（'网络|落盘'），每一节都能单独跑。VERBOSE=1 额外打出每条的实际输出。
#   变异验证：SCRIPTS=<放着四个源文件副本的目录>，改坏其中一处 → 对应用例必须转红。
# 要求：Mac 上有 uv、npm、pnpm，局域网和 Tailscale 都连着；工作机跑过 bootstrap，这会儿没有别人的任务（有就直接退出，不干扰）。
# 只用现造的小仓（名字 wr-live-<pid>-*），结束时把它们在工作机上的 bare 仓、任务目录、缓存都删掉。
# 会给加密盘上锁再解锁几次，中间短暂打开过 swap；结束时盘是解锁的，swap 是关的。
set -u
[ "${WORKER_RUN_LIVE:-}" = 1 ] || { echo "worker_run 真机测试：跳过（要跑就设 WORKER_RUN_LIVE=1）"; exit 0; }

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ORIGINAL=$(cd "$HERE/../.." && pwd)
SCRIPTS=$(cd "${SCRIPTS:-$ORIGINAL}" && pwd)
ONLY=${1:-.}
PY=${PYTHON:-/usr/bin/python3}
T=$(mktemp -d /private/tmp/wr-live.XXXXXX)      # 要短：SSH 复用的套接字也在这下面，macOS 路径上限 104 字节
IN_HOME=$(mktemp -d "$HOME/.wr-live.XXXXXX")
FAR=$(cd "$(mktemp -d)" && pwd -P)              # 既不在家目录也不在 /private/tmp 下
mkdir -p "$HOME/.cache"; IN_CACHE=$(mktemp -d "$HOME/.cache/wr-live.XXXXXX")
NAME="wr-live-$$"
CANARY="canary$$x$RANDOM"
A="$T/$NAME-a" B="$T/$NAME-b"
export WORKER_RUN_CACHE="$T/cache" PYTHONDONTWRITEBYTECODE=1 GIT_CONFIG_GLOBAL="$T/gitconfig" GIT_CONFIG_NOSYSTEM=1
unset WORKER_RUN_HOST WORKER_RUN_BUDGET CLAUDE_CODE_SESSION_ID VIRTUAL_ENV
printf '[user]\n name = t\n email = t@example.invalid\n' > "$T/gitconfig"
exec < /dev/null
OPTIONS=(--mem 1G --no-env)     # 不装依赖：每个新仓第一次装都要现下载一份 Python。只有「装依赖」那一节去掉它
pass=0
fail=0

expect() {
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); echo "ok    $label"; else fail=$((fail + 1)); echo "FAIL  $label"; fi
}
section() { grep -Eq -- "$ONLY" <<< "$1" && echo "── $1"; }
has() { grep -qF -- "$2" <<< "$1"; }
lacks() { ! has "$1" "$2"; }
matches() { grep -Eq -- "$2" <<< "$1"; }
wait_until() { local i; for i in $(seq 300); do "$@" && return 0; sleep 0.1; done; return 1; }
has_ended() { ! kill -0 "$1" 2>/dev/null; }
tool() { "$PY" "$SCRIPTS/worker_run.py" "$@"; }
job_in() { grep -oE '[0-9]{8}-[0-9]{6}-[0-9a-f]{4}' <<< "$1" | head -1; }
run_in() {  # run_in <目录> <run 的参数…>：rc / out / err / job
  out=$(cd "$1" && tool run "${OPTIONS[@]}" "${@:2}" 2> "$T/err"); rc=$?; err=$(cat "$T/err"); job=$(job_in "$err")
  [ -z "${VERBOSE:-}" ] || printf '%s\n' "--- rc=$rc" "$out" "$err" "---"
}
run() { run_in "$A" "$@"; }
start() { (cd "$1" && tool run "${OPTIONS[@]}" --detach "${@:2}" 2> "$T/err"); }      # start <目录> <run 的参数…>：起来就返回，打印任务号
on_worker() { ssh -o BatchMode=yes -o ControlMaster=auto -o ControlPersist=60 -o ControlPath="$T/ssh" win-worker "$@"; }
# 要 root 或 job 身份的命令从标准输入给：写在命令行里会被 sudo 记进系统盘的日志，污染「明文不落在加密盘外」那一节
as_root() { on_worker 'sudo -n sh 2>&1'; }
as_job() { on_worker 'sudo -n -u job sh 2>&1'; }
traces() {  # traces <仓名> <任务号>：工作机上还留着这个任务的什么
  on_worker "ls -d /work/jobs/$2 /work/jobs/.waiting/$2 /work/boxes/$1/$2 /work/boxes/.trash/$2 2>/dev/null; git -C /work/repos/$1.git for-each-ref refs/worker/jobs/$2"
}
is_gone() { [ -z "$(traces "$1" "$2")" ]; }        # 检出是先挪走、再由后台慢慢删的，所以要配 wait_until
status_field() { tool status --json | "$PY" -c 'import json, sys; s = json.load(sys.stdin); print(eval(sys.argv[1]))' "$1"; }
wait_idle() { local i; for i in $(seq 30); do [ "$(status_field 'len(s["tasks"])')" = 0 ] && return 0; sleep 2; done; return 1; }
new_repo() {
  mkdir -p "$1/sub" && git -C "$1" init -q -b main && printf '%s\n' .env '*.log' .venv/ node_modules/ '*.egg-info/' __pycache__/ > "$1/.gitignore"
  echo base > "$1/tracked.txt"; echo base > "$1/sub/removed.txt"
  commit_all "$1" init
}
commit_all() { git -C "$1" add -A && git -C "$1" commit -qm "$2"; }
cleanup() {
  # shellcheck disable=SC2046
  kill $(jobs -p) 2>/dev/null
  pkill -CONT -f "ssh: $T/cache/"
  tool unlock > /dev/null
  as_root > /dev/null <<REMOTE
systemctl stop wr-live-holder
systemctl show -P ExecStart worker-trash | grep -q sleep && systemctl stop worker-trash      # 上锁那一节造的占盘服务；真在删东西的不动
for record in \$(grep -l '"repo": "$NAME-' /work/jobs/*/job.json); do
  folder=\$(dirname "\$record"); systemctl stop "worker-job-\$(basename "\$folder")" 2> /dev/null; rm -rf "\$folder"
done
rm -rf /work/boxes/$NAME-* /work/repos/$NAME-*.git /work/jobs/.wr-live /tmp/wr-live-stamp
swapoff -a
find /tmp /var/tmp /dev/shm -user job -delete      # 沙箱被改坏的变异会把文件写到这些地方
REMOTE
  [ "$SCRIPTS" = "$ORIGINAL" ] || "$PY" "$ORIGINAL/worker_run.py" bootstrap > /dev/null      # 自动上锁那份脚本可能被换成了改坏的
  on_worker -O exit 2> /dev/null; pkill -f "ssh: $T/cache/"
  rm -rf "${T:?}" "${IN_HOME:?}" "${FAR:?}" "${IN_CACHE:?}" "/private/tmp/env-$CANARY"      # 最后一个是「明文不落在加密盘外」那节写在 /tmp 的，会被取回来
}

trap 'rm -rf "${T:?}" "${IN_HOME:?}" "${FAR:?}" "${IN_CACHE:?}"' EXIT
busy=$(status_field 'len(s["tasks"]) if s["reachable"] else s["error"]')
[ "$busy" = 0 ] || { echo "工作机不空闲或不可达（${busy}），不跑"; exit 1; }
trap cleanup EXIT
trap 'exit 130' INT; trap 'exit 143' TERM         # 等手上那条命令跑完再收拾，不然它会在收拾之后又把仓建回来
new_repo "$A"; new_repo "$B"
on_worker 'touch /tmp/wr-live-stamp; mkdir -p /work/jobs/.wr-live'

if section "输出与退出码"; then
(cd "$A" && tool run "${OPTIONS[@]}" -- bash -c 'for i in 1 2 3; do echo tick; sleep 1; done' 2>/dev/null) \
  | "$PY" -c 'import sys, time
arrivals = [time.monotonic() for _ in iter(sys.stdin.readline, "")]
print(*[round(b - a, 1) for a, b in zip(arrivals, arrivals[1:])])' > "$T/gaps"; rc=${PIPESTATUS[0]}
expect "正常任务退 0（rc=${rc}）" [ "$rc" = 0 ]
expect "输出逐行实时回来（两行间隔秒数：$(cat "$T/gaps")）" "$PY" -c 'import sys; gaps = [float(g) for g in sys.argv[1].split()]; sys.exit(not (len(gaps) == 2 and min(gaps) > 0.5))' "$(cat "$T/gaps")"
run -- sh -c 'echo to-stderr >&2; exit 3'
expect "退出码 3 原样返回，标准错误也回来（rc=${rc} out=${out}）" [ "$rc:$out" = 3:to-stderr ]
run -- python3 -c 'print("begun", flush=True); b = bytearray(3 * 1024 ** 3); print("not killed", len(b))'
expect "上限 1G 申请 3G：被杀，退 137，没有换页逃过去（rc=${rc} out=${out}）" [ "$rc:$out" = 137:begun ]
expect "说清被内存上限杀掉（${err##*$'\n'}）" has "$err" "被内存上限杀掉（上限 1G）"
run -- python3 -c 'import ctypes; ctypes.string_at(0)'
expect "崩溃退 139（rc=${rc}）" [ "$rc" = 139 ]
run -- bash -c 'ulimit -Sf 1000; head -c 3000000 /dev/zero | tr "\0" x'
expect "刷屏的任务写到单文件上限就被杀（这里压到 1000K 来试）：退 153，日志停在那里（rc=${rc}，收到 ${#out} 字节）" [ "$rc:${#out}" = 153:1024000 ]
expect "崩溃转储不送 Windows 盘" [ "$(on_worker 'cat /proc/sys/kernel/core_pattern')" = core ]
fi

if section "主命令没有开始"; then
run --setup 'echo setup-said; exit 4' -- echo main-ran
expect "--setup 失败：退 75，主命令不跑（rc=${rc} out=${out}）" [ "$rc:$out" = 75: ]
expect "原因和 --setup 自己的输出都看得到（$(tail -3 <<< "$err" | tr '\n' ' ')）" [ "$(grep -c -e '^setup-said$' -e '--setup 失败（退出码 4）' -e '主命令没有开始' <<< "$err")" = 3 ]
expect "工作机上不留它的现场" wait_until is_gone "$NAME-a" "$job"
tool attach "$job" > /dev/null 2>&1; rc=$?
expect "事后 attach 也是 75（rc=${rc}）" [ "$rc" = 75 ]
run --keep -- true
expect "反证：--keep 的任务，同样的查法查得到" [ "$(traces "$NAME-a" "$job" | grep -c "$job")" -ge 3 ]
run -- no-such-command-xyz
expect "工作机上没有这个命令：75，点名是哪个（rc=${rc}）" [ "$rc:$(grep -c '没有这个命令：no-such-command-xyz' <<< "$err")" = 75:1 ]
run --setup 'python3 -c "bytearray(3 * 1024 ** 3)"' -- echo main-ran
expect "准备阶段超内存：75，说清是内存（rc=${rc} out=${out} ${err##*$'\n'}）" [ "$rc:$out:$(grep -c '主命令没有开始：.*内存上限' <<< "$err")" = 75::1 ]
expect "这种也不留现场" wait_until is_gone "$NAME-a" "$job"
fi

if section "路径和 git 状态"; then
F="$T/$NAME-facts"
new_repo "$F"
git -C "$F" update-ref refs/remotes/origin/main HEAD; git -C "$F" symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/main
git -C "$F" checkout -qb topic/one
cat > "$F/facts.sh" <<'FACTS'
top=$(git rev-parse --show-toplevel)
pwd; echo "$PWD" ~ "$USER" "$top"
LC_ALL=C ls -A "$top" "$top/sub"; cat "$top/tracked.txt" "$top/new.py"
git status --short --branch
git rev-parse HEAD main origin/main
git symbolic-ref HEAD; git symbolic-ref refs/remotes/origin/HEAD
git log --format='%H %s'
FACTS
commit_all "$F" second
echo keep > "$F/sub/keep.txt"; commit_all "$F" third
echo "changed-$CANARY" > "$F/tracked.txt"; rm "$F/sub/removed.txt"; echo "untracked-$CANARY" > "$F/new.py"
want=$(cd "$F/sub" && bash ../facts.sh)
echo IGNORED > "$F/.env"; echo note > "$F/notes.txt"      # 不该送的两个，等 want 算完再造：送过去了，两边的文件清单就对不上
run_in "$F/sub" -- bash -c 'bash ../facts.sh; git worktree add -q --detach ../../side HEAD && cat ../../side/tracked.txt'
expect "从子目录发起：目录、文件、分支、主干、未提交的改动，和 Mac 上跑同一个脚本一字不差（$(diff <(echo "$want") <(sed '$d' <<< "$out") | head -4 | tr '\n' ' ')）" [ "$(sed '$d' <<< "$out")" = "$want" ]
expect "反证：比的内容里确实有分支名和三种未提交的改动" [ "$(grep -c -e '^## topic/one$' -e '^ M \.\./tracked.txt$' -e '^ D removed.txt$' -e '^[?][?] \.\./new.py$' <<< "$want")" = 4 ]
expect "检出是真 git 仓：能建 worktree，拿到的是提交过的内容" [ "$(tail -1 <<< "$out")" = base ]

git clone -q --depth 1 "file://$F" "$T/$NAME-shallow"; echo "changed-$CANARY" > "$T/$NAME-shallow/tracked.txt"
history='git log --format="%H %s"; git status --short; cat tracked.txt'
run_in "$T/$NAME-shallow" -- bash -c "$history"
expect "浅克隆也送得过去，历史断在同一处（rc=${rc} ${out//$'\n'/ }）" [ "$rc:$out" = "0:$(cd "$T/$NAME-shallow" && bash -c "$history")" ]

mkdir "$T/elsewhere" "$T/scripts"; echo here > "$T/elsewhere/mac-only.txt"; echo "data-$CANARY" > "$T/scripts/data.csv"
echo 'import os, sys; print(os.getcwd(), os.listdir(), __file__, open(sys.argv[1]).read().strip())' > "$T/scripts/outside.py"
run_in "$T/elsewhere" --repo "$F" --send "$T/scripts/data.csv" -- python3 "$T/scripts/outside.py" "$T/scripts/data.csv"
expect "从仓外目录发起：工作目录是同一个路径（空的），点名的仓外脚本和 --send 的数据也在同一个路径（${out}）" [ "$out" = "$T/elsewhere [] $T/scripts/outside.py data-$CANARY" ]

new_repo "$FAR/$NAME-far"
run_in "$FAR/$NAME-far/sub" -- bash -c "pwd; echo mapped > out.txt; echo same-place > /tmp/${T##*/}/alias; cat $T/alias"
expect "仓不在家目录或 /private/tmp 下：检出放在 ~/<仓名>；/tmp 和 /private/tmp 是同一处（${out//$'\n'/ }）" [ "$out" = "$HOME/$NAME-far/sub"$'\n'same-place ]
expect "两种路径写的结果都回到 Mac 上的原处" [ "$(cat "$FAR/$NAME-far/sub/out.txt" "$T/alias" 2>&1)" = mapped$'\n'same-place ]

new_repo "$IN_HOME/$NAME-中文仓"
run_in "$IN_HOME/$NAME-中文仓" -- bash -c 'pwd; echo 内容 > 结果.txt'
expect "家目录下的中文仓名走通，路径一样，结果取得回来（rc=${rc} ${out}）" [ "$rc:$out:$(cat "$IN_HOME/$NAME-中文仓/结果.txt" 2>&1)" = "0:$IN_HOME/$NAME-中文仓:内容" ]

new_repo "$IN_CACHE/$NAME-cached"
run_in "$IN_CACHE/$NAME-cached" -- python3 -c 'open("left.txt", "w").write("x")'
run_in "$IN_CACHE/$NAME-cached" -- ls
expect "仓在 ~/.cache 下（工作机上那里是同仓共用的缓存）：后一个任务的检出里没有前一个留下的文件（rc=${rc} ${out//$'\n'/ }）" [ "$rc:$out" = $'0:sub\ntracked.txt' ]
fi

if section "沙箱"; then
denied=(
  "sudo 用不了" 'sudo -n true'
  "看不到 /home 里有谁" 'ls -d /home/colar'
  "读不了加密盘容器文件" 'head -c1 /home/colar/vault.img'
  "挂载不了" 'mount -t tmpfs none /mnt'
  "开不了新的用户命名空间" 'unshare -U true'
  "看不到 /mnt/wslg" 'ls /mnt/wslg'
  "看不到 /tmp/.X11-unix" 'ls /tmp/.X11-unix'
  "看不到 WSL 的互操作套接字" 'ls /run/WSL'
  "看不到控制目录" 'ls /work/jobs'
  "看不到别的任务的目录" 'ls /work/boxes'
  "改不了自己的退出码" 'echo "success exited 0" > /work/exit'
  "改不了收尾时还要跑的那段程序" 'echo x >> /work/inside.py'
  "改不了 bare 仓" "touch /work/repos/$NAME-a.git/x"
  "没给 --gpu 打不开显卡" 'nvidia-smi -L'
  "开不了通往 Windows 的 vsock" 'python3 -c "import socket; socket.socket(40, socket.SOCK_STREAM)"'
)
labels=() commands=()
for ((i = 0; i < ${#denied[@]}; i += 2)); do labels+=("${denied[i]}"); commands+=("${denied[i + 1]}"); done
run -- bash -c 'for command; do said=$(bash -c "$command" 2>&1); echo "$? $(tail -1 <<< "$said" | cut -c1-110)"; done' _ "${commands[@]}"
count=0
while read -r code said; do expect "${labels[count]}（${code} ${said}）" [ "${code:-0}" != 0 ]; count=$((count + 1)); done <<< "$out"
expect "上面每一条都真的试过（${count}）" [ "$count" = "${#labels[@]}" ]
on_worker 'ls -d /home/colar/vault.img /mnt/wslg /tmp/.X11-unix /run/WSL /work/jobs /work/boxes && sudo -n true && unshare -U true && /usr/lib/wsl/lib/nvidia-smi -L && python3 -c "import socket; socket.socket(40, socket.SOCK_STREAM)"' > "$T/outside.log" 2>&1; rc=$?
expect "反证：沙箱外这些都看得到、做得了（$(tail -1 "$T/outside.log")）" [ "$rc" = 0 ]

cat > "$A/inspect.sh" <<'INSPECT'
echo "身份：$(id -un) $(id -Gn)"
echo "上限：$(ulimit -Hf) $(ulimit -Sf) $(ulimit -Hc) $(cat /sys/fs/cgroup/system.slice/worker-job-$WORKER_RUN_JOB.service/memory.swap.max)"
for folder in . /tmp /var/tmp /private/tmp ~ ~/.cache "$TMPDIR" "$(pip cache dir)" "$(uv cache dir)" "$(uv python dir)" "$(npm config get cache)" "$XDG_CACHE_HOME"; do
  mkdir -p "$folder" && echo x > "$folder/writable" && df --output=source "$folder" | tail -1
done | sort | uniq -c | xargs echo 落盘：
# 除了内核自己的那些虚拟文件系统，还有哪些挂载是可写的
awk '$6 ~ /^rw/ { for (i = 7; $i != "-"; i++); print $(i + 1), $(i + 2) }' /proc/self/mountinfo \
  | grep -vE '^(proc|sysfs|tmpfs|devtmpfs|devpts|mqueue|hugetlbfs|cgroup2|binfmt_misc|fusectl|configfs|selinuxfs|debugfs|tracefs|bpf|securityfs|pstore) ' \
  | sort -u | xargs echo 可写的盘：
echo "时区和字符集：$(date +%z) $(locale charmap 2>&1 | xargs)"
python3 - <<'PROBE'
import multiprocessing, pty, socket, tempfile
probes = {"伪终端": pty.openpty, "进程间的锁": multiprocessing.Lock, "本机套接字": lambda: socket.socket(socket.AF_UNIX).bind(tempfile.mktemp())}
for name, probe in probes.items():
    try:
        probe()
    except OSError as err:
        print(f"测试常用：{name}用不了（{err}）")
    else:
        print(f"测试常用：{name}能用")
PROBE
echo "值：$K"
echo "变量：$(env | cut -d= -f1 | sort | xargs)"
INSPECT
TZ=Asia/Tokyo run --env "K=value with \$HOME and 'quotes'" -- bash inspect.sh      # 工作机多半和 Mac 同一个时区，换一个才看得出来
expect "专用用户，不在任何别的组里" has "$out" "身份：job job"
expect "单个文件（日志也算）最大 10G；不许转储，不许换页（$(grep 上限： <<< "$out")）" has "$out" "上限：10485760 10485760 0 0"
expect "检出、家目录、临时目录、各种缓存都写得进，而且都在加密盘上（$(grep 落盘： <<< "$out")）" [ "$(grep 落盘： <<< "$out")" = "落盘： 12 /dev/mapper/vault" ]
expect "别的盘一处都写不了（$(grep 可写的盘： <<< "$out")）" [ "$(grep 可写的盘： <<< "$out")" = "可写的盘： ext4 /dev/mapper/vault" ]
expect "没有紧到妨碍跑测试（$(grep 测试常用： <<< "$out" | xargs)）" [ "$(grep 测试常用： <<< "$out")" = $'测试常用：伪终端能用\n测试常用：进程间的锁能用\n测试常用：本机套接字能用' ]
expect "时区跟着 Mac 走，字符集是 UTF-8（$(grep 时区 <<< "$out")）" has "$out" "时区和字符集：+0900 UTF-8"
expect "--env 逐字到达" has "$out" "值：value with \$HOME and 'quotes'"
expect "Mac 的环境变量没带过来（$(grep 变量： <<< "$out")）" matches "$(grep 变量： <<< "$out" | grep -v -e WORKER_RUN_CACHE -e GIT_CONFIG_GLOBAL)" ' WORKER_RUN_JOB '
fi

if section "网络"; then
cat > "$A/probe_network.py" <<'PROBE'
import errno, http.server, socket, sys, threading, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor

def datagram(family, address):
    """过滤生效时内核当场拒发（EPERM），和对方在不在、两边在不在一个网里都没关系，所以比「连不上」说明问题。"""
    with socket.socket(family, socket.SOCK_DGRAM) as sender:
        try:
            sender.sendto(b"x", address)
        except OSError as err:
            return errno.errorcode[err.errno]
    return "sent"

def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as reply:
            return str(reply.status)
    except urllib.error.HTTPError as err:
        return str(err.code)
    except OSError as err:
        return f"连不上（{err}）"

class Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
    def log_message(self, *_args):
        pass

port, *mac_addresses = sys.argv[1:]
with ThreadPoolExecutor() as pool:
    fetched = pool.map(fetch, [f"http://{address}:{port}/from-task" for address in mac_addresses])
for address, page in zip(mac_addresses, fetched):
    print("Mac", datagram(socket.AF_INET, (address, int(port))), page)
private = ("10.0.0.1", "172.16.0.1", "192.168.0.1", "100.64.0.1", "169.254.1.1")
print("内网段", *(datagram(socket.AF_INET, (address, 9)) for address in private))
# 组播一定有路由，不然没有公网 IPv6 的机器上会先报「网络不可达」，看不出过滤在不在
interfaces = [index for index, name in socket.if_nameindex() if name != "lo"]
print("IPv6", *(datagram(socket.AF_INET6, ("ff02::1", 9, 0, index)) for index in interfaces))
local = http.server.HTTPServer(("127.0.0.1", 0), Quiet)
threading.Thread(target=local.serve_forever, daemon=True).start()
print("回环", fetch(f"http://127.0.0.1:{local.server_port}/"))
print("公网", fetch("https://pypi.org/simple/six/"))
PROBE
mkdir "$T/empty"
"$PY" -u -m http.server 0 --bind 0.0.0.0 --directory "$T/empty" > "$T/server.log" 2>&1 & server=$!
wait_until grep -q ' port ' "$T/server.log"
port=$(sed -nE 's/.* port ([0-9]+) .*/\1/p' "$T/server.log" | head -1)
addresses=$(ifconfig | awk '$1 == "inet" && $2 !~ /^(127|169\.254)\./ { print $2 }')
tailnet=$(awk -F. '$1 == 100 && $2 >= 64 && $2 < 128' <<< "$addresses"); lan=$(grep -vxF -- "$tailnet" <<< "$addresses")
for address in $lan $tailnet; do curl -s -o /dev/null -m 3 "http://$address:$port/from-mac"; done
expect "反证：Mac 上起的服务，从局域网和 Tailscale 地址都连得通" [ -n "$lan" -a -n "$tailnet" -a "$(grep -c from-mac "$T/server.log")" = "$(wc -l <<< "$addresses" | tr -d ' ')" ]
for address in $lan; do on_worker "curl -s -o /dev/null -m 3 http://$address:$port/from-outside"; done
if grep -q from-outside "$T/server.log"; then
  echo "ok    反证：工作机上沙箱外的进程连得到 Mac 的局域网地址"; pass=$((pass + 1))
else
  echo "注意  这会儿沙箱外也连不到 Mac 的局域网地址（不在一个网里？），「连不到 Mac」只剩内核拒发这一层证据"
fi
# shellcheck disable=SC2086
run -- python3 probe_network.py "$port" $lan $tailnet
kill "$server"
expect "任务连不到 Mac 的任何地址，包当场被内核拒发（$(grep '^Mac' <<< "$out" | sort | uniq -c | tr '\n' ' ')）" [ "$(grep -c '^Mac EPERM 连不上' <<< "$out"):$(grep -c '^Mac' <<< "$out")" = "$(wc -l <<< "$addresses" | tr -d ' '):$(wc -l <<< "$addresses" | tr -d ' ')" ]
expect "Mac 那头也没收到任务的请求" lacks "$(cat "$T/server.log")" from-task
expect "别的内网段、CGNAT、链路本地都发不出去（$(grep 内网段 <<< "$out")）" has "$out" "内网段 EPERM EPERM EPERM EPERM EPERM"
expect "IPv6 也发不出去（$(grep IPv6 <<< "$out")）" matches "$out" '^IPv6( EPERM)+$'
expect "公网连得上，域名解析得了（$(grep 公网 <<< "$out")）" has "$out" "公网 200"
expect "本机回环照常能用（$(grep 回环 <<< "$out")）" has "$out" "回环 200"
fi

if section "落盘调用"; then
cat > "$A/sync_often.py" <<'SYNC'
import os, sqlite3, sys, time
folder, count = sys.argv[1], int(sys.argv[2])
began = time.monotonic()
with open(f"{folder}/synced", "wb", buffering=0) as log:
    for _ in range(count):
        log.write(b"x" * 4096)
        os.fsync(log.fileno())
fsync_ms = (time.monotonic() - began) / count * 1000
database = sqlite3.connect(f"{folder}/often.db")
database.execute("create table t(x)")
for number in range(count):
    with database:
        database.execute("insert into t values (?)", (number,))
reader = sqlite3.connect(f"{folder}/often.db")
print(round(fsync_ms, 3), reader.execute("select count(*) from t").fetchone()[0], reader.execute("pragma integrity_check").fetchone()[0])
SYNC
run -- python3 sync_often.py . 500
inside=${out%% *}; outside=$(on_worker 'python3 - /work/jobs/.wr-live 20' < "$A/sync_often.py"); outside=${outside%% *}
expect "fsync 当场返回：每次 ${inside} 毫秒，沙箱外同一块盘上 ${outside} 毫秒" "$PY" -c 'import sys; sys.exit(not float(sys.argv[1]) * 20 < float(sys.argv[2]))' "$inside" "$outside"
expect "sqlite 逐条提交 500 次，另开一个连接读得全、库没坏（${out}）" [ "${out#* }" = "500 ok" ]
fi

if section "并行的任务互相隔离"; then
same=$(start "$A" --env "SECRET=other-$CANARY" -- bash -c 'for d in ~ /tmp ~/.cache; do echo "$SECRET" > $d/mark; done; sleep 60')
other=$(start "$B" -- sleep 60)
cat > "$A/look_around.sh" <<'LOOK'
for i in $(seq 100); do [ -s ~/.cache/mark ] && break; sleep 0.1; done
echo "同仓共用的缓存里：$(cat ~/.cache/mark)"
echo "家目录和 /tmp 里：$(ls -A ~ /tmp | grep -c '^mark$')"
echo "别的任务的环境变量：$(cat /proc/[0-9]*/environ 2>/dev/null | tr '\0' '\n' | grep -c '^SECRET=')"
echo "借 /proc 看别的任务的 /tmp：$(ls /proc/[0-9]*/root/tmp 2>/dev/null | grep -c '^mark$')"
echo "仓：$(ls /work/repos)"
pkill -x sleep; echo "按名字杀 sleep：$?"
LOOK
run -- bash look_around.sh
expect "同仓的任务只共用缓存；看不到对方的家目录、/tmp、环境变量、进程，也看不到别的仓（${out//$'\n'/；}）" [ "$out" = "同仓共用的缓存里：other-$CANARY
家目录和 /tmp 里：0
别的任务的环境变量：0
借 /proc 看别的任务的 /tmp：0
仓：$NAME-a.git
按名字杀 sleep：1" ]
expect "反证：那个环境变量在沙箱外用 root 读得到" [ "$(as_root <<< "cat /proc/[0-9]*/environ 2> /dev/null | tr '\\0' '\\n' | grep -c '^SECRET=other-$CANARY\$'")" -ge 1 ]
got=$(as_job <<< "cd /work/boxes/$NAME-a/$same && touch tmp/x && echo own-tmp; mv tmp moved")
expect "任务换不掉自己那层目录，就没法把 tmp 换成链接（${got//$'\n'/；}）" [ "$(grep -c -e '^own-tmp$' -e 'Permission denied' <<< "$got")" = 2 ]
got=$(tool status --json)
expect "status --json 里有它们，先开始的在前（${got}）" "$PY" -c 'import json, sys
s = json.loads(sys.argv[1]); same, other = s["tasks"]
assert s["reachable"] and s["error"] is None and s["vault"] == "unlocked" and s["cores"] == int(sys.argv[4]) and 0 <= s["cpu_percent"] <= 100
assert 0 < s["memory"]["used_bytes"] < s["memory"]["total_bytes"] and s["gpu"]["total_bytes"] > 0 and s["disk"]["free_bytes"] > 0
assert [same["id"], other["id"]] == sys.argv[2].split() and [same["repo"], other["repo"]] == sys.argv[3].split()
assert other["mem_limit_bytes"] == 1024 ** 3 and other["mem_used_bytes"] > 0 and other["cpu_percent"] is not None and other["gpu"] is False
assert 0 < other["elapsed_sec"] < 60 and other["client_pid"] is None' "$got" "$same $other" "$NAME-a $NAME-b" "$(on_worker nproc)"
tool lock > "$T/lock.out" 2>&1; rc=$?
expect "有任务在跑时拒绝上锁，说清是哪几个（rc=${rc} $(cat "$T/lock.out")）" [ "$rc:$(grep -c "有任务在跑，没有上锁：$same $other" "$T/lock.out")" = 75:1 ]
tool cancel "$other" > /dev/null 2>&1; tool attach "$other" > /dev/null 2>&1; rc=$?
expect "cancel 之后 attach 得到 143（rc=${rc}）" [ "$rc" = 143 ]
tool cancel "$same" > /dev/null 2>&1
fi

if section "脱离与跟随"; then
echo before > "$A/run.log"                      # 被忽略的，工作机上没有：任务的 >> 要接在 Mac 这份后面
job=$(start "$A" -- bash -c 'echo early; sleep 4; echo late; echo after >> run.log; exit 5')
has_logged() { has "$(tool logs "$job" 2>/dev/null)" early; }
expect "logs 看得到此刻为止的日志" wait_until has_logged
expect "list 里有它，状态是在跑" matches "$(tool list 2>&1)" "^$job  在跑 .* $NAME-a  \[bash\]"
tool attach "$job" > "$T/first.out" 2> "$T/first.err" & first=$!
tool attach "$job" > "$T/second.out" 2> "$T/second.err"; second_rc=$?; wait "$first"; first_rc=$?
expect "--detach 之后两个进程同时跟随：都拿到全部日志和退出码（rc=${first_rc} ${second_rc}；$(tail -qn 1 "$T/first.err" "$T/second.err" | cut -c1-120 | xargs)）" [ "$first_rc:$second_rc:$(cat "$T/first.out" "$T/second.out" | xargs)" = "5:5:early late early late" ]
expect "结果只取一遍，>> 的没有接两遍（$(xargs < "$A/run.log")）" [ "$(xargs < "$A/run.log")" = "before after" ]

(cd "$A" && exec "$PY" "$SCRIPTS/worker_run.py" run "${OPTIONS[@]}" -- sh -c 'echo begun; sleep 4; echo survived; exit 7') > "$T/killed.out" 2> "$T/killed.err" & follower=$!
wait_until grep -q begun "$T/killed.out"
kill -9 $follower; wait $follower 2>/dev/null
expect "跟随者死时任务还没结束" [ "$(cat "$T/killed.out")" = begun ]
out=$(tool attach "$(job_in "$(cat "$T/killed.err")")" 2>/dev/null); rc=$?
expect "跟随中途 kill -9 本地进程，任务照样跑完（rc=${rc} out=${out//$'\n'/ }）" [ "$rc:$out" = $'7:begun\nsurvived' ]

(cd "$A" && tool run "${OPTIONS[@]}" -- sh -c 'echo begun; sleep 3; echo after-drop; exit 8') > "$T/dropped.out" 2> "$T/dropped.err" & follower=$!
wait_until grep -q begun "$T/dropped.out"
pkill -f "ssh: $T/cache/cm-.*\[mux\]"; dropped=$?
wait $follower; rc=$?
expect "跟随中途主连接被杀（pkill 退 ${dropped}）：自动重连，日志不重不漏，退出码对（rc=${rc}）" [ "$dropped:$rc:$(xargs < "$T/dropped.out")" = "0:8:begun after-drop" ]
expect "重连时说了一声（$(grep 重连 "$T/dropped.err")）" grep -q "正在重连" "$T/dropped.err"
job=$(job_in "$(cat "$T/dropped.err")")
on_worker ": > /work/jobs/$job/exit"; rm "$T/cache/$job/exit.json"      # 造出「服务没了、退出码没留下」：工作机中途重启后就是这个样子
tool attach "$job" > /dev/null 2> "$T/err"; rc=$?
expect "任务中断（工作机重启过）：125 并说明（rc=${rc} $(tail -1 "$T/err")）" [ "$rc:$(grep -c '中断了，没有退出码' "$T/err")" = 125:1 ]
fi

if section "上传占满链路时"; then
U="$T/$NAME-upload"
new_repo "$U"; head -c 7000000 /dev/urandom > "$U/big.bin"; commit_all "$U" big
(cd "$U" && tool run "${OPTIONS[@]}" -- sh -c 'wc -c < big.bin') > "$T/upload.out" 2> "$T/upload.err" & upload=$!
wait_until grep -q "要传约" "$T/upload.err"; sleep 1
pkill -STOP -f "ssh: $T/cache/cm-.*\[mux\]"; paused=$?     # 链路慢的时候上传会把这条连接占满；快的时候看不出差别，所以直接让它停住
began=$SECONDS; status_field 's["reachable"], s["error"]' > "$T/polled" & poll=$!
wait_until has_ended $poll; seconds=$((SECONDS - began))
pkill -CONT -f "ssh: $T/cache/cm-.*\[mux\]"; wait $poll
expect "上传用的那条连接堵死时，status 照样很快读得到（停住了：pkill 退 ${paused}；$(cat "$T/polled")，${seconds} 秒）" [ "$paused:$(cat "$T/polled")" = "0:(True, None)" -a "$seconds" -le 5 ]
wait $upload; rc=$?
expect "上传没被打断（rc=${rc} 收到 $(cat "$T/upload.out") 字节）" [ "$rc:$(cat "$T/upload.out")" = 0:7000000 ]
echo small > "$U/tracked.txt"; run_in "$U" -- wc -c big.bin
expect "任务引用清掉以后再推还是增量：不再报要传多少（rc=${rc} ${out}）" [ "$rc:$out:$(grep -c 要传约 <<< "$err")" = "0:7000000 big.bin:0" ]
expect "成功的任务取完结果就清掉，什么都不留" wait_until is_gone "$NAME-upload" "$job"
expect "bare 仓里没有动任何分支和标签，只有专用引用" [ "$(on_worker "git -C /work/repos/$NAME-upload.git for-each-ref --format='%(refname)'" | grep -vc '^refs/worker/known/')" = 0 ]
fi

if section "取回"; then
R="$T/$NAME-pull"
new_repo "$R"; mkdir "$T/results"; echo before > "$R/run.log"
cat > "$R/produce.py" <<'PRODUCE'
import sys
with open(sys.argv[-1], "w") as report:
    report.write("junit")
with open("left-over.txt", "w") as unnamed:
    unnamed.write("left")
PRODUCE
run_in "$R" -- bash -c "mkdir -p reports/子目录; echo redirected-$CANARY > redirected.txt; echo teed | tee teed.txt; echo after >> run.log
  python3 produce.py --junitxml reports/子目录/j.xml; echo outside > $T/results/new.json; exit 0"
expect "命令里写明的输出自动回到 Mac 原处：重定向、tee、--junitxml、仓外的绝对路径（rc=${rc}）" [ "$rc:$(cat "$R/redirected.txt" "$R/teed.txt" "$R/reports/子目录/j.xml" "$T/results/new.json" 2>&1 | xargs)" = "0:redirected-$CANARY teed junitoutside" ]
expect "本机已有、没送过去的文件，>> 是接在后面（$(xargs < "$R/run.log")）" [ "$(xargs < "$R/run.log")" = "before after" ]
expect "没人提到的产物只列出来，不自己放回 Mac" [ "$(grep -c '还没取回的：left-over.txt。' <<< "$err"):$(ls "$R" | grep -c left-over)" = 1:0 ]
expect "这时现场留着" [ "$(traces "$NAME-pull" "$job" | grep -c "$job")" -ge 3 ]
hint=$(sed -n 's/.*要取就 //p' <<< "$err")
(cd / && eval "$hint") > /dev/null 2>&1; rc=$?
expect "照提示的命令 attach --pull 就取回原处（rc=${rc}）" [ "$rc:$(cat "$R/left-over.txt" 2>&1)" = 0:left ]
expect "取干净了，工作机上的现场就清掉" wait_until is_gone "$NAME-pull" "$job"

cat > "$R/slow.py" <<'SLOW'
import sys, time
time.sleep(3)
with open(sys.argv[2], "w") as written:
    written.write("written\n")
SLOW
job=$(start "$R" -- python3 slow.py --output written.txt --log-file tracked.txt)
echo newer-on-mac > "$R/tracked.txt"
tool attach "$job" > /dev/null 2>&1; rc=$?
expect "任务没写过的输出位置不取：不会盖掉这期间 Mac 上改的（rc=${rc} $(cat "$R/tracked.txt")）" [ "$rc:$(cat "$R/written.txt" "$R/tracked.txt" 2>&1 | xargs)" = "0:written newer-on-mac" ]
expect "反证：它确实被当成了这条命令的输出位置" [ "$(grep -c '/tracked.txt"' "$T/cache/$job/job.json")" = 1 ]

run_in "$R" --pull . --pull etc-link/passwd --pull-to "$T/all" -- ln -s /etc etc-link
expect "借符号链接取检出以外的文件：当成不存在，退 125（rc=${rc} $(grep 没取全 <<< "$err" | cut -c1-80)）" [ "$rc:$(grep -c '工作机上没有这些路径：.*etc-link/passwd' <<< "$err"):$(find "$T/all" -name passwd | wc -l | tr -d ' ')" = 125:1:0 ]
expect "取得回来的照样落地；--pull . 不带 .git，任务造的符号链接不落地（$(ls -A "$T/all" | xargs)）" [ -f "$T/all/tracked.txt" -a ! -e "$T/all/.git" -a ! -L "$T/all/etc-link" ]

run_in "$R" --pull big --pull-max-mb 1 --pull-to "$T/pulled" -- python3 -c 'open("big", "wb").write(b"x" * 3000000)'
expect "超过大小闸拒绝并说明（rc=${rc} $(tail -1 <<< "$err" | cut -c1-80)）" [ "$rc:$(grep -c '超过上限 1MB' <<< "$err"):$(ls "$T/pulled" 2>/dev/null)" = 125:1: ]
tool attach "$job" --pull-max-mb 10 > /dev/null 2>&1; rc=$?
expect "调大上限再 attach 就取得回来（rc=${rc}）" [ "$rc:$(wc -c < "$T/pulled/big" | tr -d ' ')" = 0:3000000 ]
fi

if section "装依赖"; then
D="$T/$NAME-deps"
new_repo "$D"; mkdir "$D/web" "$D/web-pnpm"
cat > "$D/pyproject.toml" <<'TOML'
[build-system]
requires = ["setuptools"]
build-backend = "setuptools.build_meta"
[project]
name = "wr-live-demo"
version = "0.1"
[tool.setuptools]
py-modules = ["demo"]
TOML
# 不能和 demo.py 放在同一个目录：脚本所在的目录总在导入路径最前面，没装上也导得到
cat > "$D/sub/check_deps.py" <<'CHECK'
import os, subprocess, sys
import demo, six
def ask(*argv, folder="."):
    return subprocess.run(argv, cwd=folder, capture_output=True, text=True).stdout.strip()

show_version = "import sys; print(sys.version.split()[0])"
print(sys.version.split()[0], six.__version__, demo.VALUE, demo.__file__, os.path.realpath(sys.prefix))
print("python3", ask("python3", "-c", show_version))
for folder in ("web", "web-pnpm"):
    print(ask("node", "-p", "require('ms')('1h') + ' ' + require.resolve('ms')", folder=folder))
CHECK
echo 'VALUE = "base"' > "$D/demo.py"
for folder in web web-pnpm; do echo '{"name": "wr-live-demo", "private": true, "dependencies": {"ms": "2.1.2"}}' > "$D/$folder/package.json"; done
# 版本都挑不是最新、也不是工作机自带的：照着 Mac 上装的来，才会一样
(cd "$D" && uv venv -q --python 3.11 .venv && uv pip install -q --python .venv/bin/python six==1.16.0 -e . \
  && cd web && npm install --silent --no-audit --no-fund && cd ../web-pnpm && pnpm install --silent) || echo "注意  Mac 上的测试环境没建成，下面几条会红"
commit_all "$D" deps; echo "VALUE = 'dirty-$CANARY'" > "$D/demo.py"
mkdir "$T/bin"; ln -s "$(cd "$D" && uv python find --no-project 3.11)" "$T/bin/python3"      # 这台 Mac 上直接敲的 python3 也当成是它，少下载一份
OPTIONS=(--mem 1G); OLD_PATH=$PATH; PATH="$T/bin:$PATH"
want=$(cd "$D" && .venv/bin/python sub/check_deps.py)
began=$SECONDS; run_in "$D" -- .venv/bin/python sub/check_deps.py
expect "Python、npm、pnpm 的包自动装好，和 Mac 上跑同一个脚本一字不差：Python 的小版本、包的版本、本仓的可编辑安装（带未提交的改动）（$((SECONDS - began)) 秒，$(diff <(echo "$want") <(echo "$out") | head -4 | tr '\n' ' ')）" [ "$rc:$out" = "0:$want" ]
expect "反证：比的内容里确实有那几样" [ "$(grep -c -e "^3\.11\.[0-9]* 1\.16\.0 dirty-$CANARY $D/demo.py $D/.venv\$" -e '^python3 3\.11\.[0-9]*$' -e "^3600000 $D/web/node_modules/" -e "^3600000 $D/web-pnpm/node_modules/" <<< "$want")" = 4 ]
expect "装依赖的日志走标准错误，两份 node_modules 都是新装的" [ "$(grep -o 'node_modules（新装' <<< "$err" | wc -l | tr -d ' ')" = 2 ]

mkdir "$T/shared"; mv "$D/.venv" "$T/shared/venv"; ln -s "$T/shared/venv" "$D/.venv"
want=$(cd "$D" && .venv/bin/python sub/check_deps.py)
run_in "$D" -- bash -c '.venv/bin/python sub/check_deps.py; exit 3'
expect ".venv 是指向别处的符号链接也行，环境建在链接指的那个路径（rc=${rc} $(diff <(echo "$want") <(echo "$out") | head -4 | tr '\n' ' ')）" [ "$rc:$out:$(grep -c " $T/shared/venv\$" <<< "$want")" = "3:$want:1" ]
expect "node_modules 第二次走缓存" [ "$(grep -o 'node_modules（缓存' <<< "$err" | wc -l | tr -d ' ')" = 2 ]
got=$(as_root <<< "cd /work/boxes/$NAME-deps/$job/tmp/${T##*/} && find . -name check_deps.py -o -name node_modules -o -name venv | sort | xargs")
expect "失败的任务留着现场，但装出来的依赖当场删掉（${got}）" [ "$got" = "./$NAME-deps/sub/check_deps.py" ]

sed -i '' 's/2\.1\.2/2.1.3/' "$D/web/package.json"
run_in "$D" -- echo main-ran
expect "锁文件对不上、装不了：75，主命令不跑，带回安装日志的末尾（rc=${rc} out=${out}）" [ "$rc:$out:$(grep -c -e 'npm ci .*失败' -e 'package.json and package-lock.json' <<< "$err")" = 75::2 ]
run_in "$D" --no-env -- ls -A . web
expect "--no-env 就不装（${out//$'\n'/ }）" [ "$rc:$(grep -c -x -e demo.py -e .venv -e node_modules <<< "$out")" = 0:1 ]
OPTIONS=(--mem 1G --no-env); PATH=$OLD_PATH
fi

if section "显卡与准入"; then
first=$(cd "$A" && tool run "${OPTIONS[@]}" --gpu --detach -- sh -c 'nvidia-smi -L; sleep 7' 2>/dev/null)
run --gpu --wait-max 0 -- true
expect "显卡上有任务时第二个 --gpu 等不到，退 75（rc=${rc}）" [ "$rc:$(grep -c '显卡上已有任务' <<< "$err")" = 75:1 ]
run -- true
expect "不要显卡的任务不受影响（rc=${rc}）" [ "$rc" = 0 ]
run --gpu -- nvidia-smi -L
expect "前一个结束后排到了，--gpu 里 nvidia-smi 可用（${out}）" matches "$out" 'GPU 0: NVIDIA'
tool attach "$first" > /dev/null 2>&1
export WORKER_RUN_BUDGET=3G                    # 2G 的在跑：再来一个 2G 的放不下，1G 的放得下
first=$(cd "$A" && tool run --no-env --mem 2G --detach -- sleep 8 2>/dev/null)
(cd "$A" && tool run --no-env --mem 2G -- echo big) > "$T/big.out" 2> "$T/big.err" & big=$!
wait_until grep -q 等准入 "$T/big.err"
run -- echo small
expect "前面的还放不下，后来的放得下就先跑（rc=${rc} ${out}，这时前面的输出：$(cat "$T/big.out")）" [ "$rc:$out:$(cat "$T/big.out")" = 0:small: ]
had=$(ls "$T/cache")
(cd "$A" && exec "$PY" "$SCRIPTS/worker_run.py" run --no-env --mem 2G -- echo never) > "$T/queued.out" 2> "$T/queued.err" & queued=$!
wait_until grep -q 等准入 "$T/queued.err"
job=$(ls "$T/cache" | grep -vxF -- "$had"); got=$(traces "$NAME-a" "$job")
kill -TERM $queued; wait $queued; rc=$?
expect "反证：排队时那边有它的登记和代码引用（${got//$'\n'/；}）" [ "$(grep -c -e "^/work/jobs/.waiting/$job\$" -e "refs/worker/jobs/$job/code\$" <<< "$got")" = 2 ]
expect "排队时被打断：退 143，登记和引用都撤掉（rc=${rc}）" [ "$rc:$(traces "$NAME-a" "$job")" = 143: ]
wait $big; rc=$?
expect "预算满的那个等前一个结束再跑（rc=${rc} $(cat "$T/big.out")）" [ "$rc:$(cat "$T/big.out"):$(grep -c '内存预算 3G' "$T/big.err")" = 0:big:1 ]
tool attach "$first" > /dev/null 2>&1; unset WORKER_RUN_BUDGET
fi

if section "明文不落在加密盘外"; then
echo "print('source-$CANARY')" > "$A/file-$CANARY.py"
run --label "label-$CANARY" --env "E=env-$CANARY" --setup "echo setup-$CANARY" -- sh -c "echo output-$CANARY; echo x > /tmp/\$E; exit 1"
expect "这个任务的输出确实带着记号（rc=${rc}）" has "$out" "output-$CANARY"
leaks=$(on_worker "sudo journalctl --no-pager -o export --since -30min | grep -a -c -e '$CANARY' -e '$NAME'")
expect "journal 里没有命令、输出、环境变量、标签、仓名、文件名（命中 ${leaks}）" [ "$leaks" = 0 ]
units=$(on_worker "sudo journalctl --no-pager --since -30min | grep -c 'worker-job-'")
expect "反证：同一段 journal 里确实有这些任务的启停记录（${units} 行）" [ "$units" -gt 0 ]
printf '%s\n' "$CANARY" "$NAME" | on_worker 'cat > /work/jobs/.wr-live/patterns; sync; sudo find / -xdev -newer /tmp/wr-live-stamp ! -path /home/colar/vault.img > /work/jobs/.wr-live/recent'
leaks=$(on_worker 'cd /work/jobs/.wr-live; grep -F -f patterns recent; tr "\n" "\0" < recent | sudo xargs -0 grep -a -l -s -F -D skip -d skip -f /work/jobs/.wr-live/patterns')
expect "系统盘上测试期间改过的文件，名字和内容里都没有（扫了 $(on_worker 'wc -l < /work/jobs/.wr-live/recent') 个，命中：${leaks:-无}）" [ -z "$leaks" ]
expect "反证：加密盘上找得到" [ -n "$(on_worker "sudo grep -rlF -f /work/jobs/.wr-live/patterns /work/jobs --include=output.log | head -1")" ]
fi

if section "上锁与自动解锁"; then
expect "没有别人的任务在跑（这一节要上锁）" wait_idle
swaps() { on_worker 'tail -n +2 /proc/swaps | wc -l'; }
expect "swap 关着" [ "$(swaps)" = 0 ]
# 解锁期间启动、带独立挂载视图的系统服务会留着一份 /work，上锁必须连它那份一起卸掉
on_worker 'sudo systemd-run --quiet --collect --unit=wr-live-holder -p PrivateTmp=yes sleep 60 && sleep 1; sudo grep -c /dev/mapper/vault /proc/$(systemctl show -P MainPID wr-live-holder)/mountinfo' > "$T/held"
expect "反证：确实有别的挂载视图留着一份 /work" [ "$(cat "$T/held")" = 1 ]
on_worker 'while systemctl is-active -q worker-trash; do sleep 0.2; done; mkdir -p /work/boxes/.trash
           sudo systemd-run --quiet --collect --unit=worker-trash --working-directory=/work/boxes/.trash sleep 60'
expect "反证：清旧检出的后台服务正占着 /work" [ "$(on_worker 'systemctl is-active worker-trash')" = active ]
got=$(tool lock 2>&1); rc=$?
expect "空闲时上锁（rc=${rc} ${got}）" [ "$rc:$got" = 0:已上锁 ]
expect "内核里的映射（含钥匙）真的没了" [ "$(on_worker 'sudo dmsetup ls; ls /dev/mapper')" = $'No devices found\ncontrol' ]
on_worker 'sudo systemctl stop wr-live-holder'
expect "上锁后 status --json：locked、没有磁盘读数、不会顺手解锁" [ "$(status_field 's["vault"], s["disk"], s["tasks"], s["error"]')$(status_field 's["vault"]')" = "('locked', None, [], None)locked" ]
expect "上锁后 /work 里什么都没有" [ "$(on_worker 'sudo ls -A /work | wc -l')" = 0 ]
open_swap='sudo swapon $(sudo blkid -t TYPE=swap -o device)'
on_worker "$open_swap"                          # 工作机每次重启，swap 都会自己开回来
expect "反证：swap 这时开着" [ "$(swaps)" = 1 ]
run -- echo unlocked-by-run
expect "上锁时 run 自动解锁（rc=${rc} ${out}）" [ "$rc:$out" = 0:unlocked-by-run ]
expect "解锁那一步又把 swap 关掉了" [ "$(swaps)" = 0 ]
on_worker "$open_swap"
run -- echo main-ran
expect "解锁之后 swap 又被打开：不派，叫人先跑 bootstrap，退 125（rc=${rc} out=${out} ${err##*$'\n'}）" [ "$rc:$out:$(grep -c 'swap 开着.*bootstrap' <<< "$err")" = 125::1 ]
tool lock > /dev/null
(cd "$B" && tool run "${OPTIONS[@]}" -- echo from-b) > "$T/both" 2>&1 & other=$!
run -- echo from-a; wait $other; other=$?
expect "两个 run 同时撞上上锁：都跑成（rc=${rc} ${other}）" [ "$rc:$other:$out" = 0:0:from-a ]
fi

if section "空闲自动上锁"; then
tool bootstrap > /dev/null 2>&1                 # 定时器跑的是工作机系统盘上的一份副本，先让它跟上当前源码
out=$(tool bootstrap 2>/dev/null); rc=$?
expect "bootstrap 第二遍全是已就绪（rc=${rc} $(grep -v '^已就绪' <<< "$out")）" [ "$rc:$(grep -vc '^已就绪' <<< "$out")" = 0:0 -a "$(wc -l <<< "$out")" -ge 9 ]
expect "定时器开着" [ "$(on_worker 'systemctl is-active worker-idle-lock.timer')" = active ]
check_idle() {  # check_idle <上次有人用是多久以前>：跑一次定时器里的那个检查，打印加密盘的状态
  on_worker "touch -d '$1' /run/lock/worker-run.activity; sudo systemctl reset-failed worker-idle-lock.service; sudo systemctl start worker-idle-lock.service"
  status_field 's["vault"]'
}
idle_sec() { on_worker 'echo $(($(date +%s) - $(stat -c %Y /run/lock/worker-run.activity)))'; }
expect "没有别人的任务在跑（这一节要上锁）" wait_idle
run -- true
expect "20 分钟前有人用过：不锁" [ "$(check_idle '20 minutes ago')" = unlocked ]
job=$(start "$A" -- sleep 30)
expect "有任务在跑：不锁，空闲时间从这会儿重新算" [ "$(check_idle '2 hours ago')" = unlocked -a "$(idle_sec)" -lt 60 ]
tool cancel "$job" 2>/dev/null
on_worker "sleep 8 | git receive-pack /work/repos/$NAME-a.git" > /dev/null 2>&1 & pushing=$!      # 推代码时工作机那头的进程
wait_until on_worker 'pgrep -f "[g]it.receive-pack" > /dev/null'
expect "正在推代码：不锁" [ "$(check_idle '2 hours ago')" = unlocked ]
wait $pushing
ssh -tt -o BatchMode=yes -o ControlPath=none win-worker 'sleep 6' > /dev/null 2>&1 & terminal=$!
wait_until on_worker 'pgrep -f "[@]pts/" > /dev/null'
expect "有人开着终端：不锁" [ "$(check_idle '2 hours ago')" = unlocked ]
wait $terminal
expect "2 小时没人用：锁上" [ "$(check_idle '2 hours ago')" = locked ]
expect "这样锁上之后，映射（含钥匙）也没了" [ "$(on_worker 'sudo dmsetup ls')" = "No devices found" ]
tool unlock > /dev/null
on_worker 'sudo umount /work'                   # 上锁停在半路的样子：卸载了，映射没关成，钥匙还在内核里
expect "反证：映射这时还在" [ "$(on_worker 'sudo dmsetup ls | wc -l; mountpoint -q /work || echo unmounted' | xargs)" = "1 unmounted" ]
check_idle '2 hours ago' > /dev/null
expect "上次没关成的，空闲检查会接着关掉（映射：$(on_worker 'sudo dmsetup ls' | xargs)）" [ "$(on_worker 'sudo dmsetup ls')" = "No devices found" ]
tool unlock > /dev/null
fi

if section "不可达"; then
unreachable() {  # unreachable <文件> <主机> <工具参数…>：输出进文件，末行是「退出码 秒数」
  local began=$SECONDS
  (cd "$A" && WORKER_RUN_HOST="$2" tool "${@:3}") > "$1" 2>&1; echo "$? $((SECONDS - began))" >> "$1"
}
unreachable "$T/u1" no-such-worker run "${OPTIONS[@]}" -- true & u1=$!
unreachable "$T/u2" 192.0.2.1 run "${OPTIONS[@]}" -- true & u2=$!
unreachable "$T/u3" 192.0.2.1 status --json & u3=$!
wait $u1 $u2 $u3
read -r rc seconds <<< "$(tail -1 "$T/u1")"
expect "主机名写错很快退 75（rc=${rc}，${seconds} 秒）" [ "$rc" = 75 -a "$seconds" -le 12 ]
read -r rc seconds <<< "$(tail -1 "$T/u2")"
expect "地址没人应答也很快退 75（rc=${rc}，${seconds} 秒）" [ "$rc" = 75 -a "$seconds" -le 15 ]
read -r rc seconds <<< "$(tail -1 "$T/u3")"
expect "这时 status --json 退 0、10 秒左右返回（rc=${rc}，${seconds} 秒）" [ "$rc" = 0 -a "$seconds" -le 11 ]
fi

[ $((pass + fail)) -gt 0 ] || echo "没有哪一节的名字对得上：$ONLY"
echo "worker_run 真机：$pass 通过, $fail 失败"
[ "$pass" -gt 0 ] && [ "$fail" -eq 0 ]
