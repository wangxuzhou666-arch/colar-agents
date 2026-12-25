#!/usr/bin/env bash
# heavy_slot 把任务分到工作机那一半的判别力自证：worker_route（哪些能去）、worker_bid（抢单、结果怎么用）和 heavy_slot 里的接线。
#
# 跑法：bash scripts/hooks/tests/test_heavy_slot_worker.sh
# 变异验证：python3 scripts/hooks/tests/heavy_slot_worker_mutants.py（SCRIPTS=<改坏的一份 scripts 目录> 跑本脚本，对应用例必须转红）。
# 不碰真的工作机：worker_run.py 和 pytest / vitest 都是下面的替身，它们做什么由 $T 里的文件决定，被怎么调用记在 calls.log。
# 本机读数走 HEAVY_SLOT_FAKE_FILE。
#
# 时序纪律同 test_heavy_slot.sh（等文件，不靠 sleep 猜；占着槽的一方由测试放开；真实时间不当预算），另外两条：
#   · 被测命令自己的等待上限默认是 FOREVER，由 limited 到 LIMIT 秒杀掉（退 142）。两个上限不能差不多大：没看见工作机已经接下的实现
#     会等到上限，再从「等满时撤回，发现那边已经起来」那条路拿到一样的结果，看着还是绿的。
#   · 铺垫用的等待（等它排上队、等替身起来）也要过 expect：没等到还往下走，后面的断言测的就不是标签说的那件事。
set -u
# 标准输入接了管道、环境里有认不出的变量，命令都会留在本机。所以从干净的环境起：谁来跑、从哪里起，结果都一样
[ -n "${CLEAN_START:-}" ] || exec env -i CLEAN_START=1 HOME="$HOME" PATH="$PATH" TMPDIR="${TMPDIR:-/tmp}" LANG="${LANG:-en_US.UTF-8}" \
  ${SCRIPTS:+"SCRIPTS=$SCRIPTS"} bash "$0" "$@"
exec < /dev/null

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SCRIPTS=$(cd "${SCRIPTS:-$HERE/../..}" && pwd)
SLOT=$SCRIPTS/heavy_slot.py
LIMIT=30
FOREVER=3600
T=$(cd "$(mktemp -d)" && pwd -P)
trap 'rm -rf "${T:?}"' EXIT
export HEAVY_SLOT_DIR="$T/slot" HEAVY_POLL=0.1 HEAVY_REPORT=1000 HEAVY_SLOT_FAKE_FILE="$T/fake" HEAVY_ADMIT_SETTLE=0
export HEAVY_QUEUE_TIMEOUT=$FOREVER HEAVY_ADMIT_WAIT_MAX=$FOREVER HEAVY_WORKER_RUN="$T/worker_run.py" PYTHONDONTWRITEBYTECODE=1
unset HEAVY_SLOT_HELD HEAVY_MEM_WAIT_MAX HEAVY_MIN_FREE_PCT HEAVY_MIN_DISK_GB
S=$T/state        # 替身的状态，每条用例换一份干净的
pass=0
fail=0

expect() {  # expect <标签> <条件命令…>
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; fi
}
replace_file() { cat > "$1.new" && mv "$1.new" "$1"; }
readings() { echo "$1" | replace_file "$T/fake"; }        # 压力等级 空闲% swap已用GB 磁盘剩余GB [CPU%]
wait_file() {
  local i
  for i in $(seq $((LIMIT * 10))); do [ -e "$1" ] && return 0; sleep 0.1; done
  return 1
}
has_text() { grep -Eqs -- "$2" "$1"; }
lacks_text() { ! has_text "$1" "$2"; }

# ── 替身 ──
cat > "$T/worker_run.py" <<'PY'
import json, os, signal, sys, time
from pathlib import Path
state = Path(__file__).parent / "state"
caller = os.getppid()
verb, argv = sys.argv[1], sys.argv[2:]
JOB = "20260101-000000-abcd"
ASKS_MAX = 4        # 一条用例里正常最多问两次


def note(**call):
    with open(state / "calls.log", "a") as log:
        log.write(json.dumps(call, ensure_ascii=False) + "\n")


def answer(name):        # 每行一个退出码，一次用掉一行，最后一行留着反复用。那个文件出现之前就是「还在等准入」「任务还在跑」
    while not (state / name).exists():
        is_orphan = os.getppid() != caller
        if not Path(__file__).exists() or (is_orphan and not (state / "stubborn").exists()):      # 调用者死了：和真的一样自己撤回
            os._exit(143)
        time.sleep(0.05)
    lines = (state / name).read_text().split()
    if len(lines) > 1:
        (state / name).write_text("\n".join(lines[1:]))
    return int(lines[0])


def leave_report():     # 命令里写明的输出，真的会在跟到结束时放回原处。没另外交代就是「一条，过了」
    asked = [json.loads(line) for line in (state / "calls.log").read_text().splitlines()]
    command = next(call["argv"] for call in reversed(asked) if call["verb"] == "run")
    for arg in command:
        if arg.startswith("--junitxml=") and not (state / "no_report").exists():
            report = state / "report.xml"
            passed = '<testsuites><testsuite><testcase classname="a" name="ok" file="a.py"/></testsuite></testsuites>'
            Path(arg.split("=", 1)[1]).write_text(report.read_text() if report.exists() else passed)
    if (state / "one_report").exists():         # 只有第一次留下报告
        (state / "one_report").rename(state / "no_report")


def withdrawn(*_):
    note(verb="withdrawn")
    if (state / "stubborn").exists():
        return
    if (state / "started_anyway").exists():
        print(JOB, flush=True)
        os._exit(0)
    os._exit(143)


if verb == "run":
    signal.signal(signal.SIGTERM, withdrawn)        # 要赶在记账之前：测试一看到「有人来问」就可能让它撤回
note(verb=verb, argv=argv, cwd=os.getcwd(), pid=os.getpid())
if verb == "run":
    if (state / "calls.log").read_text().count('"verb": "run"') > ASKS_MAX:
        sys.exit(125)       # 问个没完的实现在这里收口，用例马上转红，不用等到时限
    code = answer("run.exit")
    if code == 0:
        print(JOB)
    sys.exit(code)
if verb == "attach":
    print("log-from-worker", flush=True)
    print("note-from-follower", file=sys.stderr)
    if (state / "worker.log").exists():
        sys.stdout.buffer.write((state / "worker.log").read_bytes())
    code = answer("attach.exit")
    leave_report()
    if code < 0:        # 跟随的进程自己被信号杀掉
        os.kill(os.getpid(), -code)
    sys.exit(code)
sys.exit(125)
PY
mkdir -p "$T/bin" "$S" "$T/repo/sub" "$T/web" "$HEAVY_SLOT_DIR"
cd "$T/repo" || exit 1
# 本机的 pytest：不带 --lf 时就是「整条在本机跑」；带 --lf 是补跑清单里那几条：有 lf.pass 就都没红，有 lf.exit 就以那个码退出，都没有就是红着。
# 名字里带 missing 的本机没有，--lf 碰不到；整个文件的，本机收集得到，换成里面的一条；有 lf.no_report 就不写报告。
# 清单跑完要改写（真的 pytest 会划掉过了的），剩下什么由 lf.left 说。
# 顺手记下清单、此刻槽是不是被占着（继承来的锁也算）、在本机占着几个位子、放行的标记指的是谁
cat > "$T/bin/pytest" <<'PY'
#!/usr/bin/env python3
import fcntl, json, os, sys
from pathlib import Path
state = Path(__file__).parent.parent / "state"


def is_slot_taken():
    with open(Path(os.environ["HEAVY_SLOT_DIR"], "slot.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def value_of(prefix):
    return next(arg for arg in sys.argv if arg.startswith(prefix)).split("=", 1)[1]


record = Path(value_of("cache_dir="), "v/cache/lastfailed") if "--lf" in sys.argv else None
only = sorted(json.loads(record.read_text())) if record else None
admitted = os.environ.get("HEAVY_ADMITTED")
with open(state / "local.log", "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "held": os.environ.get("HEAVY_SLOT_HELD"), "slot_taken": is_slot_taken(), "only": only,
                          "places": len(os.listdir(Path(os.environ["HEAVY_SLOT_DIR"], "running"))),
                          "admitted": {str(os.getpid()): "me", str(os.getppid()): "parent"}.get(admitted, admitted)}, ensure_ascii=False) + "\n")
if only is None:
    sys.exit(0)
record.write_text((state / "lf.left").read_text() if (state / "lf.left").exists() else "{}")
cases = [(name if "::" in name else name + "::inside").partition(".py::") for name in only if "missing" not in name]
if not (state / "lf.no_report").exists():
    Path(value_of("--junitxml=")).write_text("<testsuites>%s</testsuites>" % "".join(
        f'<testcase classname="{module}" name="{name}" file="{module}.py"/>' for module, _, name in cases))
if (state / "lf.pass").exists():
    sys.exit(0)
code = int((state / "lf.exit").read_text()) if (state / "lf.exit").exists() else 1
if code < 0:
    os.kill(os.getpid(), -code)
sys.exit(code)
PY
cat > "$T/bin/vitest" <<'SH'
#!/bin/sh
echo "local vitest" >> "${0%/bin/*}/state/local.log"
SH
chmod +x "$T/bin/pytest" "$T/bin/vitest"
cat > "$T/hold.sh" <<'SH'
touch "$1.started"
for _ in $(seq 6000); do
  [ -e "$1.release" ] || [ ! -d "${0%/*}" ] && exit 0
  sleep 0.1
done
SH

round=0
fresh() {  # 每条用例从干净的替身状态开始；上一条的挪到一边，不删，红了好查
  round=$((round + 1))
  mv "$S" "$T/state-$round" && mkdir "$S"
  readings "1 50 2 100"
  export HEAVY_WORKER_HEAD_START=$FOREVER        # 默认：本机绝不抢先，除非工作机那边先说不行
}
worker_says() { tr ' ' '\n' <<< "$1" | replace_file "$S/run.exit"; }        # worker_says <每次来问时的退出码…>：0 接下 · 75 暂时不行 · 125 派不了
worker_takes() { tr ' ' '\n' <<< "$1" | replace_file "$S/attach.exit"; worker_says 0; }     # worker_takes <任务退出码…>

limited() { perl -e 'alarm shift; exec @ARGV or die "exec: $!\n"' "$LIMIT" "$@"; }      # macOS 没有 timeout；定时器跨 exec 保留
heavy() { limited python3 "$SLOT" "$@"; }
heavy_with() {  # heavy_with <worker_bid 的常量>=<秒> <heavy_slot 参数…>：隔多久再问、撤回最多等多久是写死的几分钟、几十秒，换小了跑，别的都是真的
  limited python3 -c 'import os, sys
sys.path.insert(0, os.path.dirname(sys.argv[1]))
import heavy_slot, worker_bid
name, seconds = sys.argv[2].split("=")
getattr(worker_bid, name)       # 常量改了名就在这里报错，不能悄悄失效
setattr(worker_bid, name, float(seconds))
sys.exit(heavy_slot.main(sys.argv[3:]))' "$SLOT" "$@"
}
slot() { heavy "$@" > "$S/out" 2> "$S/err"; }
background() {  # background <名> <命令…>：输出进 $T/<名>.out，结束后退出码进 $T/<名>.rc
  local name="$1"; shift
  { "$@" > "$T/$name.out" 2>&1; echo $? | replace_file "$T/$name.rc"; } &
}
reaches() {  # reaches <名> <条件命令…>：等后台那条走到这一步；它要是已经结束了就不再等
  local name="$1" i; shift
  for i in $(seq $((LIMIT * 10))); do
    "$@" && return 0
    [ -e "$T/$name.rc" ] && break
    sleep 0.1
  done
  "$@"
}
says() { reaches "$1" has_text "$T/$1.out" "$2"; }
ends_with() { wait_file "$T/$1.rc" && [ "$(cat "$T/$1.rc")" = "$2" ]; }
hold() {  # hold <名>：占住槽，直到 release <名>
  background "$1" python3 "$SLOT" run --label "$1" --here --why x --wait-max $LIMIT -- sh "$T/hold.sh" "$T/$1"
  expect "占槽的 $1 起来了" wait_file "$T/$1.started"
}
release() { touch "$T/$1.release"; }
pytest_run() { slot run --label L -- "$T/bin/pytest" tests -q -p no:cacheprovider -n 4 "$@"; }
found() {  # found <结局>:<节点名>…：那边的报告里有这几条（failure / error / skipped / xfail），外加一条过了的
  python3 - "$@" > "$S/report.xml" <<'PY'
import sys
marks = {"failure": "<failure/>", "error": "<error/>", "skipped": '<skipped type="pytest.skip"/>', "xfail": '<skipped type="pytest.xfail"/>'}
print('<testsuites><testsuite><testcase classname="a" name="ok" file="a.py"/>')
for text in sys.argv[1:]:
    outcome, _, node_id = text.partition(":")
    module, _, name = node_id.partition(".py::")
    if not name:        # 整个文件没收集
        module, name, file = "", node_id.removesuffix(".py"), node_id
    else:
        file = f"{module}.py"
    print(f'<testcase classname="{module}" name="{name}" file="{file}">{marks[outcome]}</testcase>')
print("</testsuite></testsuites>")
PY
}
count() { cat "$1" 2>/dev/null | grep -c -- "$2"; }       # 文件不存在也要给出 0，grep -c 直接读会什么都不输出
local_runs() { count "$S/local.log" .; }
runs() { echo "$(local_runs):$(count "$S/calls.log" '"verb": "run"')"; }      # 本机跑了几次:去工作机问了几次
is_asked() { has_text "$S/calls.log" '"verb": "run"'; }
asked_pid() { sed -nE 's/.*"verb": "run".*"pid": ([0-9]+).*/\1/p' "$S/calls.log" | head -1; }
is_dead() { [ -n "$1" ] && ! kill -0 "$1" 2> /dev/null; }
now() { python3 -c 'import time; print(time.time())'; }
has_polled() { [ "$(count "$T/$1.out" "占槽：")" -ge "$2" ]; }
sleeps_between_polls() {  # sleeps_between_polls <名>：再轮询 10 次至少要 0.9 秒（HEAVY_POLL=0.1）。那条要带 HEAVY_REPORT=0，每轮说一句
  local before seen
  before=$(now)
  seen=$(count "$T/$1.out" "占槽：")
  reaches "$1" has_polled "$1" $((seen + 10)) && python3 -c 'import sys; sys.exit(float(sys.argv[2]) - float(sys.argv[1]) < 0.9)' "$before" "$(now)"
}
slot_is_free() { heavy run --here --why x --wait-max 1 -- true 2> /dev/null; }

# ── 1. 哪些命令能去：一行一条，期望 <内存G> 或 stay ──
printf 'def test_a(): pass\n' > "$T/repo/test_plain.py"
printf 'import subprocess\nsubprocess.run(["osascript"])\n' > "$T/repo/test_mac.py"
cat > "$T/web/package.json" <<'JSON'
{"scripts": {"test": "vitest run", "lint": "eslint . && tsc --noEmit", "check": "npm run lint", "ship": "node deploy.mjs",
             "e2e": "vitest run", "pree2e": "node seed.mjs", "loop": "npm run loop"}}
JSON
mkdir -p "$T/venv/bin" "$T/venv/lib/python3.12/site-packages/xdist" "$T/web/node_modules/.bin"
ln -s "$S" "$T/venv/state"
touch "$T/venv/pyvenv.cfg"
cp "$T/bin/pytest" "$T/venv/bin/pytest"
cp "$T/bin/vitest" "$T/web/node_modules/.bin/vitest"
cat > "$T/routes.txt" <<EOF
4	repo	.venv/bin/pytest api/tests -q
4	repo	pytest -n 0 tests
10	repo	.venv/bin/pytest api/tests -n 6
12	repo	pytest -n auto
12	repo	pytest -n 30
12	repo	$T/venv/bin/pytest -q
12	repo	env A=1 $T/venv/bin/pytest tests --ignore tests/a.py
8	repo	$T/venv/bin/pytest -q -n 4
4	repo	$T/venv/bin/pytest -q test_plain.py
4	repo	$T/venv/bin/pytest -q -k face
4	repo	env A=1 .venv/bin/python -B -W ignore -m pytest tests -q
4	repo	env API_KEY= pytest -q
4	repo	bash -c 'API_KEY="\$API_KEY" ruff check .'
8	repo	npx vitest run --passWithNoTests src
4	repo	python3 -m unittest discover -s tests
4	repo	uv run --with x pytest -q
4	repo	uv run -m pytest -q
4	repo	pytest test_plain.py::test_a
8	repo	npx vitest run src
8	repo	npx --no-install vitest run src
4	repo	npx tsc --noEmit -p .
4	repo	node --test
4	repo	node --import tsx --test test/a.ts
4	repo	npx tsx --test test/a.ts
stay	repo	node scripts/deploy.js --test
stay	repo	npx tsx scripts/deploy.ts --test
4	repo	ruff check .
8	web	bash -c 'cd $T/web && npx vitest run src > out.log 2>&1 | grep FAIL | head -5; echo done'
4	repo	bash -c 'cd sub; ruff check .; echo exit \$?'
8	web	npm test
8	web	npm test -- src/a.test.ts
4	web	npm run check
stay	repo	python3 scripts/anything.py
stay	repo	python3 -c 'import pytest'
stay	repo	python3 -m http.server
stay	repo	bash run.sh
stay	repo	git commit -m x
stay	repo	npx next build
stay	repo	npx vitest
stay	repo	npx tsc
stay	repo	npx eslint --fix .
stay	repo	npx vitest run -u
stay	repo	ruff format .
stay	repo	pytest --lf
stay	repo	pytest --junitxml=mine.xml tests
stay	repo	pytest --junit-xml mine.xml tests
stay	repo	bash -c 'cd sub && pytest -q'
stay	repo	env API_KEY=zzz pytest -q
stay	repo	env SSHPASS=zzz pytest -q
stay	repo	env DB=postgres://u:zzz@h/db pytest -q
stay	repo	bash -c "GH_TOKEN='zzz' ruff check ."
stay	repo	pytest --api-token zzz tests
stay	repo	pytest test_mac.py
stay	repo	pytest test_plain.py test_mac.py::test_a
stay	repo	sudo pytest
stay	repo	/usr/bin/time -l pytest
stay	repo	xargs pytest -q
stay	repo	bash -c 'pytest && ./deploy.sh'
stay	repo	bash -c 'source .env; pytest'
stay	repo	bash -c 'pytest; rm -rf build'
stay	repo	bash -c 'echo hi'
stay	repo	bash -c "echo 'broken"
stay	web	npm run ship
stay	web	npm run e2e
stay	web	npm run loop
stay	web	npm run nothing
stay	repo	npm test
EOF
cat > "$T/check_routes.py" <<'PY'
import os, shlex, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import worker_route
home = Path(sys.argv[2])


def check(label, ok):
    print("OK" if ok else "不对", label)


for line in (home / "routes.txt").read_text().splitlines():
    want, folder, text = line.split("\t")
    try:
        got = str(worker_route.plan(shlex.split(text), home / folder, anywhere=False).mem_gb)
    except worker_route.StayHere as reason:
        got, text = "stay", f"{text}（{reason}）"
    except RecursionError:      # 展开得没完没了：只算这一条红，别的照判
        got = "没完没了"
    check(f"{text}：该 {want}，实得 {got}", got == want)

route = worker_route.plan(shlex.split(f"bash -c 'cd {home}/web && npx vitest run'"), Path("/"), anywhere=False)
check("送的是 cd 进去的那个仓", route.repo_dir == home / "web")
route = worker_route.plan(shlex.split(f"bash -c 'cd {home}/repo && python3 x.py'"), Path("/"), anywhere=True)
check("--anywhere：认不出来也去，按大任务给内存，送 cd 进去的那个仓", route[:4] == (home / "repo", route.command, 8, False))
route = worker_route.plan(["uv", "run", "-q", "pytest", "a", "-n", "4"], home, anywhere=False)
check("uv run 里的 pytest 参数认得出来", route.pytest_args == ["a", "-n", "4"])
check("--anywhere：套在 bash -c 里的 pytest 也去", worker_route.plan(["bash", "-c", "pytest a"], home, anywhere=True).pytest_args is None)
for text, is_suite in (("pytest", True), ("pytest tests -q", True), ("pytest --ignore tests/a.py", True), ("pytest --ignore=tests/a.py", True),
                       ("uv run pytest -q", True), ("pytest tests/a.py", False), ("pytest tests/a.py::test_x", False), ("pytest -k x", False),
                       ("pytest -kx", False), ("pytest -xvk x", False), ("pytest -rsk", True), ("pytest --co -q", False),
                       ("pytest --fixtures", False), ("pytest --markers", False), ("npx vitest run", False), ("ruff check .", False)):
    got = worker_route.plan(shlex.split(text), home, anywhere=False).is_suite
    check(f"{text}：{'是' if is_suite else '不是'}整套测试", got == is_suite)
noise = {"PATH": "/x", "TMPDIR": "/y", "CLAUDE_CODE_SESSION_ID": "s", "VSCODE_PID": "1", "HEAVY_POLL": "1", "SDKROOT": str(home), "TMUX_PANE": "%1"}
known = {"PYTHONPATH": "/no/such/src:/tmp", "PYTEST_PLUGINS": "x", "NODE_ENV": "test", "CI": "true", "PORT": "8123", "EMPTY": "", "SOME_DIR": str(home)}
others = {"LLM_PROVIDER": "mock", "GH_PAT": "ghp_1", "PIN_KEY": "1234", "KEY_FILE": str(home), "PLAIN_URL": "http://localhost:1/a", "GIT_DIR": str(home),
          "PYTEST_ADDOPTS": "--lf", "DEAD_KEY_FILE": "/no/such/dir", "PHONE": "13800000000"}
dead = {"REMOVED_TOOL_BIN": "/no/such/tool", "SHARE_DIRS": "/usr/share:/no/such/dir"}
carried, unknown = worker_route.split_env({**noise, **known, **others, **dead})
check(f"环境变量：测试工具的开关、数字、真假、本机真有的路径带过去（少了 {known.keys() - carried.keys()}）", known.items() <= carried.items())
check("环境变量：本机噪音不带，也不算认不出", not noise.keys() & {*carried, *unknown})
check("环境变量：指向本机没有的地方的不带，也不算认不出", not dead.keys() & {*carried, *unknown})
check(f"环境变量：其余一律不带，点名（漏了 {others.keys() & carried.keys()}）", unknown == sorted(others))
for folder, command, sent in ((f"{home}/venv/bin", ["pytest", "a"], f"{home}/venv/bin/pytest"),
                              (f"{home}/web/node_modules/.bin", ["vitest", "run"], f"{home}/web/node_modules/.bin/vitest"),
                              (f"{home}/bin", ["pytest", "a"], "pytest")):
    os.environ["PATH"] = f"{folder}:/usr/bin:/bin"
    got = worker_route.plan(command, home, anywhere=False).command
    check(f"PATH 里先找到 {folder.replace(str(home), '')} 的短名字：送 {sent.replace(str(home), '')}（实得 {got[0]}）", got == [sent, *command[1:]])
check("跑到最后", True)
PY
last=
while IFS= read -r line; do
  expect "判定：$line" [ "${line:0:3}" = "OK " ]
  last=$line
done < <(limited python3 "$T/check_routes.py" "$SCRIPTS" "$T" 2>&1)
expect "判定用例跑全了（最后一行：${last}）" [ "$last" = "OK 跑到最后" ]

# ── 2. 工作机接下：在那边跑，退出码原样回来，本机不起 ──
fresh; worker_takes 0
PYTHONHASHSEED=7 pytest_run; rc=$?
expect "工作机接下：退出码是那边的，本机没起（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
expect "工作机接下：日志从标准输出出来" has_text "$S/out" "log-from-worker"
expect "工作机接下：跟随的进程说的话看得见" has_text "$S/err" "note-from-follower"
expect "派的时候带上 --strict --detach" has_text "$S/calls.log" '"--strict", "--detach"'
expect "派的时候说清送哪个仓、多少内存、叫什么、最多等多久" \
  has_text "$S/calls.log" "\"--repo\", \"$T/repo\", \"--mem\", \"8G\", \"--label\", \"L\", \"--wait-max\", \"$((FOREVER * 2))\""
expect "派的时候带上调用者的环境变量" has_text "$S/calls.log" '"--env=PYTHONHASHSEED=7"'
expect "派的时候告诉里面的脚本已经在槽里" has_text "$S/calls.log" '"--env=HEAVY_SLOT_HELD=worker"'
expect "派的时候说好 -n auto 最多起 8 个" has_text "$S/calls.log" '"--env=PYTEST_XDIST_AUTO_NUM_WORKERS=8"'
REPORTS='"-o", "cache_dir=/[^"]*", "-o", "junit_family=xunit1", "--junitxml=/[^"]*"'       # 每次多带的几个参数
expect "去掉 no:cacheprovider，缓存和逐条结果都记到临时目录" has_text "$S/calls.log" "\"tests\", \"-q\", \"-n\", \"4\", $REPORTS\]"
expect "跟随时本机被打断要连那边一起取消" has_text "$S/calls.log" '"attach", "argv": \["20260101-000000-abcd", "--cancel-on-interrupt"\]'
expect "历史记录：在工作机跑的、任务号、结束时间、退出码" \
  has_text "$HEAVY_SLOT_DIR/history.log" '"where": "worker", "job": "20260101-000000-abcd".*"ended".*"exit_code": 0, "final": 0'
expect "跑完不留排队票" [ -z "$(ls "$HEAVY_SLOT_DIR/queue")" ]
fresh; worker_takes 0
slot run --label "夜间（全量）$(seq -s . 40)" -- "$T/bin/pytest" -p no:cacheprovider a -pno:cacheprovider
expect "标签里那边不收的字符换掉、只留 60 个字，不然整条命令都派不出去" has_text "$S/calls.log" '"--label", "夜间_全量_1\.2\.3\.[0-9.]{48}"'
expect "no:cacheprovider 写在最前面、和 -p 连着写，也都去掉" has_text "$S/calls.log" "/bin/pytest\", \"a\", $REPORTS\]"

# ── 3. 谁先轮到就在谁那里跑 ──
fresh; export HEAVY_WORKER_HEAD_START=0
hold busy
HEAVY_POLL=$FOREVER background both heavy run --label both -- "$T/bin/pytest" a
expect "槽被占着时在本机排队，说得出在等谁" says both "占槽：busy"
worker_takes 0
expect "本机在排队时工作机接下了：马上去工作机，不等下一次轮询" ends_with both 0
expect "本机没起，槽还被别人占着" [ "$(runs):$(ls "$T"/busy.rc 2>/dev/null)" = "0:1:" ]
release busy
wait

fresh; export HEAVY_WORKER_HEAD_START=0
hold busy2
HEAVY_REPORT=0 background mine heavy run --label mine -- "$T/bin/pytest" a -p no:cacheprovider
expect "在本机排队的同时也去问了工作机" reaches mine is_asked
expect "工作机那边还在等的时候，两次轮询之间真的在睡" sleeps_between_polls mine
release busy2
expect "本机先轮到：在本机跑" ends_with mine 0
expect "本机先轮到：只跑了这一遍" [ "$(runs)" = 1:1 ]
expect "本机先轮到：说一声" has_text "$T/mine.out" "轮到本机了，在本机跑"
expect "本机跑之前把那边的排队撤回" has_text "$S/calls.log" "withdrawn"
expect "本机跑的是原命令，占着槽" has_text "$S/local.log" '"argv": \["a", "-p", "no:cacheprovider"\], "held": "mine", "slot_taken": true'
tail -1 "$HEAVY_SLOT_DIR/history.log" > "$S/last_record"
expect "历史记录：在本机跑的" has_text "$S/last_record" '"where": "mac"'
wait

fresh; export HEAVY_WORKER_HEAD_START=0
touch "$S/started_anyway"
hold busy3
background yield heavy run --label yield -- "$T/bin/pytest" a
expect "撤回之前那边已经在等准入" reaches yield is_asked
release busy3
expect "撤回时那边刚好已经起来：让给那边，跟着它的日志" says yield "log-from-worker"
expect "让给那边之后槽马上放开，不等那边跑完" slot_is_free
echo 5 | replace_file "$S/attach.exit"
expect "让给那边之后退出码是那边的" ends_with yield 5
expect "让给那边之后不在两边各跑一遍" [ "$(runs)" = 0:1 ]
wait

fresh; export HEAVY_WORKER_HEAD_START=0
touch "$S/stubborn"
hold busy4
background stuck heavy_with WITHDRAW_SEC=0.3 run --label stuck -- "$T/bin/pytest" a
expect "撤不回来的那条已经在那边等准入" reaches stuck is_asked
release busy4
expect "撤回半天没动静：不再等它，在本机跑" ends_with stuck 0
expect "撤回半天没动静：本机跑了一遍" [ "$(runs)" = 1:1 ]
expect "撤回半天没动静：那个进程被杀掉了，不会过后又在工作机上起一遍" is_dead "$(asked_pid)"
wait

fresh
background lead heavy run --label lead -- "$T/bin/pytest" a
expect "领先时间里先去问工作机" reaches lead is_asked
expect "领先时间里不占队头：别人照样拿得到槽" slot_is_free
expect "领先时间里本机不抢" [ "$(local_runs)" = 0 ]
worker_takes 0
expect "领先时间里工作机接下了" ends_with lead 0
wait

fresh; export HEAVY_WORKER_HEAD_START=0.3
pytest_run; rc=$?
expect "领先时间过了工作机还没接：本机空着就本机跑（rc=${rc}）" [ "$rc:$(local_runs)" = 0:1 ]
default_head_start() {
  (unset HEAVY_WORKER_HEAD_START; limited python3 -c 'import os, sys
sys.path.insert(0, os.path.dirname(sys.argv[1]))
import heavy_slot
heavy_slot.run_on_either = lambda *_args, **asked: print(round(asked["head_start"])) or 0
heavy_slot.main(["run", "--", *sys.argv[2:]])' "$SLOT" "$@")
}
got=$(default_head_start "$T/bin/pytest" a.py)
expect "默认给工作机 30 秒领先时间（默认值=${got}）" [ "$got" = 30 ]
got=$(default_head_start "$T/bin/pytest" a)
expect "整套测试默认给 300 秒（默认值=${got}）" [ "$got" = 300 ]

for code in 75 125; do
  fresh; worker_says $code
  pytest_run; rc=$?
  expect "工作机说不行（${code}）：不等领先时间，马上本机跑（rc=${rc}）" [ "$rc:$(runs)" = 0:1:1 ]
done

fresh; export HEAVY_WORKER_HEAD_START=0
hold busy5
worker_takes 0; worker_says "75 0"
background again heavy_with RETRY_SEC=0 run --label again -- "$T/bin/pytest" a
expect "工作机暂时不行（75）：隔一阵再问，这回接下了" ends_with again 0
expect "工作机暂时不行（75）：一共问了两次，本机没起" [ "$(runs)" = 0:2 ]
release busy5
wait

is_answered() { [ "$(cat "$S/run.exit")" = 0 ]; }        # 第一个回答用掉了；再来问就会接下
asks_once() {  # asks_once <标签> <名> <第一次的回答> <命令…>：在本机排着的时候不再去问
  local label="$1" name="$2" first="$3"; shift 3
  fresh; export HEAVY_WORKER_HEAD_START=0
  hold "$name-busy"
  worker_takes 0; worker_says "$first 0"
  HEAVY_REPORT=0 background "$name" "$@" run --label "$name" -- "$T/bin/pytest" a
  expect "${label}：先问了一次" reaches "$name" is_answered
  expect "${label}：之后又轮询了 10 轮，中间真的在睡" sleeps_between_polls "$name"
  release "$name-busy"
  expect "${label}：轮到本机就在本机跑" ends_with "$name" 0
  expect "$label" [ "$(runs)" = 1:1 ]
  wait
}
asks_once "工作机暂时不行（75）：没到点不再问" patient 75 heavy
asks_once "这条命令派不了（125）：不再问" refused 125 heavy_with RETRY_SEC=0

# 等满才退的用例：上限从小往大试，直到替身在等满之前真的起来过（机器忙时起一个 python 可能要好几秒，那一轮不算）
give_up() {  # give_up <run|admit>：两边都没轮到，退出码进 rc
  local patience
  for patience in 0.5 3 20; do
    slot "$1" --label late --wait-max $patience -- "$T/bin/pytest" a.py; rc=$?
    is_asked && return
  done
}
fresh; export HEAVY_WORKER_HEAD_START=0
hold busy6
give_up run
expect "两边都等满了：退 75，两边都没起（rc=${rc}）" [ "$rc:$(runs)" = 75:0:1 ]
expect "等满时撤回了那边的排队" has_text "$S/calls.log" "withdrawn"
fresh; export HEAVY_WORKER_HEAD_START=0
touch "$S/started_anyway"; echo 5 > "$S/attach.exit"
give_up run
expect "等满那一刻那边刚好已经起来：跟过去，退出码是那边的（rc=${rc}）" [ "$rc:$(runs)" = 5:0:1 ]
slot run --label unknown --wait-max 0.3 -- python3 x.py; rc=$?
expect "认不出来的命令在本机排队时说明为什么没去、怎么去（rc=${rc}）" \
  has_text "$S/err" "占槽：busy6.*没去工作机：python3 不在自动派的名单里.*--anywhere"
MYSQL_PWD=zzz slot run --label switch --wait-max 0.3 -- "$T/bin/pytest" a; rc=$?
expect "环境里有认不出的变量、在本机排队时点名说清（rc=${rc}）" \
  has_text "$S/err" "占槽：busy6.*没去工作机：认不出环境变量 MYSQL_PWD 是开关还是密钥.*--anywhere"
expect "只说名字，不说值" lacks_text "$S/err" zzz
release busy6
wait

# ── 4. 只在本机跑的：工作机随时肯接也不去 ──
stays_here() {  # stays_here <标签> <命令…>：退出码留在 rc
  local label="$1"; shift
  fresh; worker_takes 0
  "$@"; rc=$?
  expect "$label" [ "$(runs)" = 1:0 ]
}
# 屏蔽 SIGTERM（子进程会继承）：改坏的实现去问了工作机又马上撤回时，替身还没起来就被杀，什么都不留下；这样它活得到被看见
deaf() { (trap '' TERM; "$@"); }
unknown=(sh -c "echo ran >> '$S/local.log'; exit 9")
stays_here "--here 带了原因只在本机" slot run --label why --here --why 对照环境 -- "$T/bin/pytest" a
expect "留在本机的原因记进历史" has_text "$HEAVY_SLOT_DIR/history.log" '"label": "why".*"where": "mac", "why": "对照环境", "command": \[".*/bin/pytest", "a"\]'
fresh; worker_takes 0
slot run --here -- "$T/bin/pytest" a; rc=$?
expect "只写 --here 不算数，照样去工作机（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
expect "只写 --here 不算数：说清该怎么写" has_text "$S/err" "只写 --here 不算数.*--here --why <原因>"
stays_here "本来就去不了的命令，--here 写不写原因都一样" slot run --here -- "${unknown[@]}"
expect "本来就去不了的命令写了 --here：不多话" [ ! -s "$S/err" ]
stays_here "部署门只在本机" slot run --priority deploy -- "$T/bin/pytest" a
stays_here "标准输入接了管道的只在本机" slot run -- "$T/bin/pytest" a < <(printf x)
stays_here "标准输入接了文件的只在本机" slot run -- "$T/bin/pytest" a < "$T/routes.txt"
fresh; worker_takes 0; readings "4 50 7 100"
slot admit --wait-max 0.3 -- "$T/bin/pytest" a < <(printf x)
expect "标准输入接了管道、又要等：说清为什么没去、怎么能去（$(cat "$S/err")）" has_text "$S/err" "标准输入接着管道或文件.*< /dev/null"
HEAVY_SLOT_HELD=x stays_here "已经在槽里的直接跑" slot run -- "$T/bin/pytest" a
HEAVY_WORKER_RUN=/nonexistent stays_here "没有 worker_run.py 时在本机跑" slot run -- "$T/bin/pytest" a
expect "没有 worker_run.py 时和以前一样，不多话（$(cat "$S/err")）" [ ! -s "$S/err" ]
stays_here "内存和 CPU 都正常时，点了名的文件 admit 不去麻烦工作机" deaf slot admit -- "$T/bin/pytest" a.py
MYSQL_PWD=zzz stays_here "环境里有认不出的变量：只在本机" slot run -- "$T/bin/pytest" a
GIT_DIR="$T/repo" stays_here "在 git 钩子里：只在本机" slot run -- "$T/bin/pytest" a
stays_here "命令里写着密钥：说了 --anywhere 也只在本机" slot run --anywhere -- env API_KEY=zzz "$T/bin/pytest" a
stays_here "认不出来的命令只在本机" slot run -- "${unknown[@]}"
expect "认不出来的命令：退出码原样（rc=${rc}）" [ "$rc" = 9 ]
fresh; worker_takes 7
slot run --anywhere -- "${unknown[@]}"; rc=$?
expect "--anywhere：认不出来的也去（rc=${rc}）" [ "$rc:$(runs)" = 7:0:1 ]
expect "--anywhere：命令原样送" has_text "$S/calls.log" '"--", "sh", "-c", "echo ran >> [^"]*; exit 9"\]'
fresh; worker_takes 0
MYSQL_PWD=zzz slot run --anywhere -- "$T/bin/pytest" a; rc=$?
expect "--anywhere、环境里有认不出的变量：照样去（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
expect "--anywhere、环境里有认不出的变量：不带过去" lacks_text "$S/calls.log" "zzz"
expect "--anywhere、环境里有认不出的变量：点名说一声" has_text "$S/err" "不带去工作机：MYSQL_PWD"

# ── 5. 本机紧的时候 ──
fresh; readings "4 50 7 100"; worker_takes 0
slot admit -- "$T/bin/pytest" a; rc=$?
expect "内存危急时 admit 把能去的派去工作机（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
fresh; readings "4 50 7 100"
give_up admit
expect "内存危急、工作机也没接：等满退 75（rc=${rc}）" [ "$rc:$(runs)" = 75:0:1 ]
slot admit --wait-max 0.3 -- "${unknown[@]}"
expect "内存危急、命令认不出来：告诉它怎么去工作机" has_text "$S/err" "不放行.*--anywhere"
fresh; readings "2 50 2 100"
background tight heavy admit -- "$T/bin/pytest" a.py
expect "内存吃紧时 admit 不给领先时间，两边一起等" says tight "等放行"
expect "内存吃紧时 admit 去问了工作机" reaches tight is_asked
readings "1 50 2 100"
expect "内存缓下来了工作机还没接：本机跑" ends_with tight 0
expect "内存缓下来了工作机还没接：只在本机跑了一遍" [ "$(runs)" = 1:1 ]
expect "本机跑之前那边撤回了" has_text "$S/calls.log" "withdrawn"
wait
fresh; readings "2 50 2 100"
touch "$S/started_anyway"; echo 5 > "$S/attach.exit"
background tight2 heavy admit -- "$T/bin/pytest" a.py
expect "放行之前那边已经在等准入" reaches tight2 is_asked
readings "1 50 2 100"
expect "放行那一刻那边刚好已经起来：让给那边，退出码是那边的" ends_with tight2 5
expect "放行那一刻那边刚好已经起来：不在两边各跑一遍" [ "$(runs)" = 0:1 ]
wait
# 整套测试：本机闲着也先问工作机
fresh; worker_takes 0
slot admit -- "$T/bin/pytest" a; rc=$?
expect "整套测试，本机闲着时 admit 也先问工作机（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
expect "整套测试：说清为什么先问工作机" has_text "$S/err" "整套测试，先问工作机"
expect "整套测试：在那边等的时间盖得住本机这边的两段等待" has_text "$S/calls.log" "\"--wait-max\", \"$((FOREVER * 2 + 600))\""
expect "没装 xdist：不多开几路，也不限线程" lacks_text "$S/calls.log" '"-n"|OMP_NUM_THREADS'
fresh; worker_says 75
slot admit -- "$T/bin/pytest" a; rc=$?
expect "整套测试、工作机不行：马上回本机跑（rc=${rc}）" [ "$rc:$(runs)" = 0:1:1 ]
expect "放行的命令在本机占着一个位子，环境里带着自己的 pid" has_text "$S/local.log" '"places": 1, "admitted": "me"'
fresh; worker_takes 1; found failure:a.py::t1; touch "$S/lf.pass"
OPENBLAS_NUM_THREADS=3 slot admit -- "$T/venv/bin/pytest" a; rc=$?
expect "环境里装了 xdist：在那边开 8 路、给 12G（rc=${rc}）" has_text "$S/calls.log" "\"--mem\", \"12G\".*\"a\", $REPORTS, \"-n\", \"8\"\]"
expect "几路一起跑：每一路只用一个线程，调用者自己设过的照他的" has_text "$S/calls.log" '"--env=OMP_NUM_THREADS=1", "--env=OPENBLAS_NUM_THREADS=3"'
expect "多开的几路只在那边：本机再跑还是一路" has_text "$S/local.log" "\"argv\": \[\"a\", $REPORTS, \"--lf\", \"--lfnf=none\"\]"
fresh; worker_takes "137 0"
slot admit -- "$T/venv/bin/pytest" a; rc=$?
tail -2 "$S/calls.log" | head -1 > "$S/second"
expect "自己多开的几路把内存撑爆了：改成一路再派一次（rc=${rc}）" [ "$rc:$(runs):$(count "$S/second" '"-n"')" = 0:0:2:0 ]
expect "改成一路再派：说清楚" has_text "$S/err" "8 路一起跑超过了给的 12G 内存，改成一路再派一次"
for code in 2 4; do      # -x 见红就停 / pytest 不认 -n
  fresh; worker_takes "$code 0"
  slot admit -- "$T/venv/bin/pytest" a; rc=$?
  tail -2 "$S/calls.log" | head -1 > "$S/second"
  expect "自己多开了几路、退 ${code}：改成一路再派一次，不回本机（rc=${rc}）" [ "$rc:$(runs):$(count "$S/second" '"-n"')" = 0:0:2:0 ]
  expect "自己多开了几路、退 ${code}：说清楚" has_text "$S/err" "8 路一起跑退了 ${code}，改成一路再派一次"
done
fresh; worker_takes "1 0"; found error:gw1 error:gw2; touch "$S/lf.pass"
echo 'Different tests were collected between gw0 and gw1. The difference is:' > "$S/worker.log"
slot admit -- "$T/venv/bin/pytest" a; rc=$?
expect "几路收集到的用例不一样：改成一路再派一次（rc=${rc}）" [ "$(count "$S/calls.log" '"verb": "run"'):$(count "$S/calls.log" '"-n", "8"')" = 2:1 ]
expect "几路收集到的用例不一样：说清楚" has_text "$S/err" "几路收集到的用例不一样，一条都没跑，改成一路再派一次"
fresh; worker_takes 0
slot run -- "$T/bin/pytest" a -n 4
expect "自己写了 -n 的：不改路数，照样限线程" has_text "$S/calls.log" "\"--env=OMP_NUM_THREADS=1\".*\"-n\", \"4\", $REPORTS\]"
# 本机还有别的在跑：点了名的 pytest 也先问，别的检查不问（它们在那边红了，没有本机复核兜着）
fresh; worker_takes 0
background other heavy admit --label other -- sh "$T/hold.sh" "$T/other"
expect "本机先占上一个位子" wait_file "$T/other.started"
slot admit -- "$T/bin/pytest" a.py; rc=$?
expect "本机还有别的在跑：点了名的 pytest 先问工作机（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
expect "本机还有别的在跑：说清为什么先问" has_text "$S/err" "本机还有别的在跑，先问工作机"
fresh; worker_takes 0
deaf slot admit -- "$T/bin/vitest" run
expect "本机还有别的在跑：别的检查照常在本机起" [ "$(runs)" = 1:0 ]
release other
wait
fresh; worker_takes 0
deaf slot admit -- sh -c "python3 $SLOT admit -- $T/bin/pytest a.py"
expect "套在放行口里的：外面那层占的位子不是「别的」，直接在本机起" [ "$(runs)" = 1:0 ]
# CPU 满、内存正常：本机随时能起，所以要先让一让，不然工作机永远抢不到
fresh; readings "1 50 2 100 97"; worker_takes 0
slot admit -- "$T/bin/pytest" a.py; rc=$?
expect "CPU 满时 admit 把能去的派去工作机（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
expect "CPU 满时说清为什么先问工作机" has_text "$S/err" "本机 CPU 97%，先问工作机"
fresh; readings "1 50 2 100 97"
background full heavy admit -- "$T/bin/pytest" a.py
expect "CPU 满时 admit 去问了工作机" reaches full is_asked
expect "CPU 满、工作机还没答：本机先不起" [ "$(local_runs)" = 0 ]
worker_says 75
expect "CPU 满、工作机不行：本机照常跑" ends_with full 0
expect "CPU 满、工作机不行：只在本机跑了一遍" [ "$(runs)" = 1:1 ]
wait
fresh; readings "1 50 2 100 97"; export HEAVY_WORKER_HEAD_START=0
background full0 heavy admit -- "$T/bin/pytest" a
expect "CPU 满、领先时间过了工作机还没接：本机跑" ends_with full0 0
expect "CPU 满、领先时间过了：只在本机跑了一遍" [ "$(local_runs)" = 1 ]
wait
fresh; readings "1 50 2 100 84"; worker_takes 0
deaf slot admit -- "$T/bin/pytest" a.py
expect "CPU 没到线：在本机跑" [ "$(runs)" = 1:0 ]
fresh; readings "1 50 2 100 97"; worker_takes 0
slot admit -- "${unknown[@]}"; rc=$?
expect "CPU 满、命令认不出来：在本机跑，不等（rc=${rc}）" [ "$rc:$(runs)" = 9:1:0 ]
# 都正常，但要排队等放行：两边一起等
fresh; export HEAVY_ADMIT_SETTLE=$FOREVER
slot admit -- true
worker_takes 0
slot admit -- "$T/bin/pytest" a.py; rc=$?
expect "离上次放行不到间隔时 admit 去问工作机（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
export HEAVY_ADMIT_SETTLE=0; rm -f "$HEAVY_SLOT_DIR/admit.json"
fresh; readings "1 50 2 5"; export HEAVY_WORKER_HEAD_START=0
background short heavy run -- "$T/bin/pytest" a
expect "本机磁盘不够、工作机还没接：说清在等什么" says short "磁盘不够，只等工作机"
expect "本机磁盘不够、工作机还没接：等着，本机不起" [ "$(local_runs)" = 0 ]
worker_takes 0
expect "本机磁盘不够：照样能去工作机" ends_with short 0
expect "本机磁盘不够：只在工作机跑了" [ "$(runs)" = 0:1 ]
wait
fresh; readings "1 50 2 5"
worker_says 75
slot run -- "$T/bin/pytest" a; rc=$?
expect "本机磁盘不够、工作机也不行：拒绝（rc=${rc}）" [ "$rc:$(runs)" = 75:0:1 ]
expect "本机磁盘不够、工作机也不行：原因是磁盘" has_text "$S/err" "磁盘只剩 5G"
for way in "here --why x" anywhere; do      # 只在本机排的；两边排、但工作机一直不行的
  fresh; worker_says 75; export HEAVY_WORKER_HEAD_START=0
  name=${way%% *}
  hold "busy_$name"
  HEAVY_REPORT=0 background "dip_$name" heavy run --label L --$way -- "$T/bin/pytest" a
  expect "排上队了（--${name}）" says "dip_$name" "占槽：busy"
  readings "1 50 2 5"
  polled=$(count "$T/dip_$name.out" "占槽：")
  expect "排队中途磁盘跌下来，不会被赶出去（--${name}）" reaches "dip_$name" has_polled "dip_$name" $((polled + 5))
  release "busy_$name"
  expect "槽空了照常在本机跑（--${name}）" ends_with "dip_$name" 0
done
wait

# ── 6. pytest 在工作机上没过的和跳过的：只在本机再跑那几条，本机说了算 ──
says_in_order() { tr '\n' ' ' < "$S/err" | grep -q "$1.*$2"; }
fresh; worker_takes 1; found failure:a.py::t1 error:a.py::t2; touch "$S/lf.pass"; printf 'not utf-8: \xff\n' > "$S/worker.log"
pytest_run --cov=src; rc=$?
expect "没过的在本机都过了：算通过，日志里有乱码也不碍事（rc=${rc}）" [ "$rc:$(runs)" = 0:1:1 ]
expect "说清楚在本机再跑、结论是什么" says_in_order "有 2 条没过，在本机再跑" "这 2 条在本机没有红的.*算通过"
expect "没有跳过的就不提跳过" lacks_text "$S/err" "跳过"
expect "看那边的日志时不把它再打一遍" [ "$(count "$S/out" log-from-worker):$(count "$S/err" note-from-follower)" = 1:1 ]
expect "再跑只跑那几条" has_text "$S/local.log" '"only": \["a.py::t1", "a.py::t2"\]'
expect "再跑时不开多进程、不算覆盖率" \
  has_text "$S/local.log" "\"tests\", \"-q\", \"-n\", \"4\", \"--cov=src\", $REPORTS, \"--lf\", \"--lfnf=none\", \"-n0\", \"--no-cov\"\]"
expect "再跑不占槽，但占一个位子" has_text "$S/local.log" '"held": null, "slot_taken": false.*"places": 1, "admitted": "parent"'
cache_dir=$(sed -E 's/.*cache_dir=([^"]*)".*/\1/' "$S/local.log")
expect "临时目录收掉了（${cache_dir}）" [ "${cache_dir:0:1}:$(ls -d "$cache_dir" 2>/dev/null)" = "/:" ]
fresh; worker_takes 0; found skipped:a.py::t1 xfail:a.py::t2; touch "$S/lf.pass"
pytest_run; rc=$?
expect "那边绿了但有跳过的，在本机没红：算通过（rc=${rc}）" [ "$rc:$(runs)" = 0:1:1 ]
expect "跳过的在本机再跑，预期会失败的不算" has_text "$S/local.log" '"only": \["a.py::t1"\]'
expect "说清楚是因为跳过了" says_in_order "有 1 条跳过了（可能只是那边缺东西），在本机再跑" "算通过"
fresh; worker_takes 0; found skipped:a.py::t1
pytest_run; rc=$?
expect "那边跳过的在本机红了：退 1（rc=${rc}）" [ "$rc:$(runs)" = 1:1:1 ]
expect "那边跳过的在本机红了：说清楚以本机为准" has_text "$S/err" "在本机也没全过，以这个为准"
fresh; worker_takes 0; found xfail:a.py::t1
pytest_run; rc=$?
expect "只有预期会失败的：直接算通过，本机不跑（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]
fresh; worker_takes 1; found failure:a.py::t1 skipped:b.py::t2; touch "$S/lf.pass"
pytest_run; rc=$?
expect "又有没过的又有跳过的：都再跑（rc=${rc}）" has_text "$S/local.log" '"only": \["a.py::t1", "b.py::t2"\]'
expect "又有没过的又有跳过的：都说" has_text "$S/err" "有 1 条没过，1 条跳过了"
fresh; worker_takes 1; found failure:a.py::t1 failure:a.py::t2
pytest_run; rc=$?
expect "没过的在本机也没过：退 1（rc=${rc}）" [ "$rc:$(runs)" = 1:1:1 ]
for code in 3 -9; do      # pytest 自己出错 / 被杀
  fresh; worker_takes 1; found failure:a.py::t1; echo $code > "$S/lf.exit"
  pytest_run; rc=$?
  expect "再跑时本机的 pytest 自己退 ${code}：不算通过，按 shell 的写法退（rc=${rc}）" [ "$rc:$(runs)" = $((code < 0 ? 128 - code : code)):1:1 ]
done
fresh; worker_takes 0; found skipped:a.py::t1; echo 5 > "$S/lf.exit"
pytest_run; rc=$?
expect "整个文件在本机也跳过，pytest 退 5：算通过（rc=${rc}）" [ "$rc:$(runs)" = 0:1:1 ]
fresh; worker_takes 1; found skipped:b.py failure:a.py::t1; touch "$S/lf.pass"
pytest_run; rc=$?
expect "有整个文件没收集的、又有单条没过的：分两次再跑，都过了算通过（rc=${rc}）" [ "$rc:$(runs)" = 0:2:1 ]
expect "整个文件的单独跑一次" has_text "$S/local.log" '"only": \["b.py"\]'
expect "单条的单独跑一次" has_text "$S/local.log" '"only": \["a.py::t1"\]'
for local in pass:0:0 exit:5:5 exit:1:1; do      # 本机补跑：过了 / 也整个跳过 / 红了
  IFS=: read -r kind value want <<< "$local"
  fresh; worker_takes 5; found skipped:b.py; echo "$value" > "$S/lf.$kind"
  pytest_run; rc=$?
  expect "点名的文件在那边整个跳过、退 5：本机再跑，按本机的算 ${want}（rc=${rc}）" [ "$rc:$(runs)" = "$want:1:1" ]
done
fresh; worker_takes 0; found skipped:missing.py; touch "$S/lf.pass"
pytest_run; rc=$?
expect "整个没收集的文件在本机也没跑到：回本机整条重跑（rc=${rc}）" [ "$rc:$(runs)" = 0:2:1 ]
fresh; worker_takes 0; found skipped:b.py; touch "$S/lf.pass"; echo '{"b.py::TestB": true}' > "$S/lf.left"
pytest_run; rc=$?
expect "整个文件的补跑完，清单里还剩着类名：类里的没跑到，回本机整条重跑（rc=${rc}）" [ "$rc:$(runs)" = 0:2:1 ]
fresh; worker_takes 1; found failure:a.py::t1; touch "$S/lf.pass"; echo '{"guess.py::t1": true}' > "$S/lf.left"
pytest_run; rc=$?
expect "单条的补跑完，清单里剩着猜错的名字：不碍事（rc=${rc}）" [ "$rc:$(runs)" = 0:1:1 ]
fresh; worker_takes 0; found skipped:a.py::t1 skipped:a.py::missing; touch "$S/lf.pass"
pytest_run; rc=$?
expect "有一条在本机没跑到：回本机整条重跑（rc=${rc}）" [ "$rc:$(runs)" = 0:2:1 ]
expect "说清楚为什么整条重跑：没对上" has_text "$S/err" "没对上，回本机整条重跑"
fresh; worker_takes 0; found skipped:a.py::t1; touch "$S/lf.pass" "$S/lf.no_report"
pytest_run; rc=$?
expect "本机再跑时没写出报告：不拿那边那份冒充，回本机整条重跑（rc=${rc}）" [ "$rc:$(runs)" = 0:2:1 ]
fresh; worker_takes 1; found failure:a.py::t1; touch "$S/lf.pass"; echo '!!!! stopping after 1 failures !!!!' > "$S/worker.log"
pytest_run -x; rc=$?
expect "那边见红就停、这条在本机又过了：回本机整条重跑（rc=${rc}）" [ "$rc:$(runs)" = 0:2:1 ]
tail -1 "$S/local.log" > "$S/last_run"
expect "整条重跑用的是原命令" has_text "$S/last_run" '\["tests", "-q", "-p", "no:cacheprovider", "-n", "4", "-x"\]'
expect "整条重跑也要占着槽" has_text "$S/last_run" '"held": "L", "slot_taken": true'
expect "说清楚为什么整条重跑：那轮没跑完" has_text "$S/err" "没跑完就停了，回本机整条重跑"
for code in 1 5; do      # 崩了几条 / 一导入就崩，一条都没跑到
  fresh; worker_takes $code; touch "$S/lf.pass"; echo '[gw3] node down: Not properly terminated' > "$S/worker.log"
  [ $code = 1 ] && found failure:a.py::t1
  pytest_run; rc=$?
  expect "那边有一路中途崩了、退 ${code}：回本机整条重跑（rc=${rc}）" [ "$rc:$(runs):$(count "$S/local.log" '"--lf"')" = 0:1:1:0 ]
  expect "那边有一路中途崩了、退 ${code}：说清楚" has_text "$S/err" "有一路中途崩了，可能有没跑到的，回本机整条重跑"
done
for code in 0 1; do
  fresh; worker_takes $code; touch "$S/no_report"
  pytest_run; rc=$?
  expect "那边退 ${code} 却没留下逐条的结果：回本机整条重跑（rc=${rc}）" [ "$rc:$(runs):$(count "$S/local.log" '"--lf"')" = 0:1:1:0 ]
  expect "说清楚为什么整条重跑：没有逐条的结果（${code}）" has_text "$S/err" "没留下逐条的结果，回本机整条重跑"
done
fresh; worker_takes 1; echo '<testsuites><testsuite><testcase cl' > "$S/report.xml"
pytest_run; rc=$?
expect "那边的报告只写了一半：当成没留下，回本机整条重跑（rc=${rc}）" [ "$rc:$(runs):$(count "$S/local.log" '"--lf"')" = 0:1:1:0 ]
fresh; worker_takes 1
pytest_run; rc=$?
expect "退 1 却没有一条是红的：是那边环境不对，回本机整条重跑（rc=${rc}）" [ "$rc:$(runs):$(count "$S/local.log" '"--lf"')" = 0:1:1:0 ]
expect "说清楚为什么整条重跑：说不清红了几条" has_text "$S/err" "红了 说不清多少 条，像是那边环境不对"
fresh; worker_takes 1; found $(seq -f 'failure:a.py::t%g' 301)
pytest_run; rc=$?
expect "红得太多：回本机整条重跑（rc=${rc}）" [ "$rc:$(runs):$(count "$S/local.log" '"--lf"')" = 0:1:1:0 ]
expect "说清楚为什么整条重跑：红得太多" has_text "$S/err" "红了 301 条，像是那边环境不对"
fresh; worker_takes 0; found $(seq -f 'skipped:a.py::t%g' 301); touch "$S/lf.pass"
pytest_run; rc=$?
expect "跳过得再多也只再跑那几条（rc=${rc}）" [ "$rc:$(runs):$(count "$S/local.log" '"--lf"')" = 0:1:1:1 ]
for code in 0 1; do
  [ $code = 0 ] && outcome=skipped || outcome=failure
  fresh; worker_takes $code; found "${outcome}:a.py::t1"; touch "$S/lf.pass"; readings "4 50 7 100"
  HEAVY_ADMIT_WAIT_MAX=0.2 HEAVY_MEM_WAIT_MAX=0.5 pytest_run; rc=$?
  expect "那边退 ${code}、本机内存一直危急没法再跑：不能算通过（rc=${rc}）" [ "$rc:$(runs)" = $((code ? 1 : 75)):0:1 ]
  expect "说明了这次不算数（${code}）" has_text "$S/err" "这次不算数；缓下来后重跑"
done
expect "没到上限之前不止等一轮（$(count "$S/err" 不放行)）" [ "$(count "$S/err" 不放行)" -ge 2 ]
fresh; worker_takes 0; found skipped:a.py::t1; touch "$S/lf.pass"; readings "4 50 7 100"
HEAVY_ADMIT_WAIT_MAX=0.2 HEAVY_MEM_WAIT_MAX=$FOREVER background calm heavy run --label calm -- "$T/bin/pytest" a
expect "再跑之前内存危急：接着等" says calm "不放行"
readings "1 50 2 100"
expect "内存缓下来了：再跑完，算通过" ends_with calm 0
expect "内存缓下来了：本机只跑了那几条" [ "$(runs)" = 1:1 ]
wait

cat > "$T/node_ids.py" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from worker_bid import Case
for want, case in (("tests/test_a.py::test_x", ("tests.test_a", "test_x", "tests/test_a.py")),
                   ("tests/test_a.py::TestO::TestI::test_x[a.b::c]", ("tests.test_a.TestO.TestI", "test_x[a.b::c]", "tests/test_a.py")),
                   ("su.b/test_a.py::test_x", ("su.b.test_a", "test_x", "su.b/test_a.py")),
                   ("tests/test_a.py", ("", "tests.test_a", "tests/test_a.py")),
                   ("tests/test_a.py::TestC::test_x", ("tests.test_a.TestC", "test_x", "tests/base.py")),
                   ("tests/test_ab.py::test_x", ("tests.test_ab", "test_x", "tests/test_a.py"))):
    print("OK" if want in Case(*case).node_ids() else "不对", want, "←", case)
PY
while IFS= read -r line; do
  expect "报告里的用例换成节点名：$line" [ "${line:0:3}" = "OK " ]
done < <(python3 "$T/node_ids.py" "$SCRIPTS" 2>&1)

# ── 7. 不像是测试没过的 ──
for code in 2 4 75 125 127 139; do
  fresh; worker_takes $code
  pytest_run; rc=$?
  expect "pytest 在工作机上退 ${code}：回本机整条重跑，不再去工作机（rc=${rc}）" [ "$rc:$(runs)" = 0:1:1 ]
  [ $code = 75 ] && why="工作机上没能开始，回本机跑" || why="退了 ${code}，不像是测试没过，回本机整条重跑"
  expect "pytest 在工作机上退 ${code}：说清楚为什么重跑" has_text "$S/err" "$why"
done
for code in 5 130 143; do      # 一条都没选中 / 被打断 / 被取消
  fresh; worker_takes $code
  pytest_run; rc=$?
  expect "pytest 在工作机上退 ${code}：原样返回，不重跑（rc=${rc}）" [ "$rc:$(runs)" = $code:0:1 ]
done
fresh; worker_takes "137 0"
pytest_run; rc=$?
expect "超过给的内存：再派一次（rc=${rc}）" [ "$rc:$(runs)" = 0:0:2 ]
expect "第二次给到 12G" has_text "$S/calls.log" '"--mem", "12G"'
expect "说清楚为什么再派一次" has_text "$S/err" "超过给的 8G 内存，加到 12G"
fresh; worker_takes "137 0"; found failure:a.py::t1; touch "$S/one_report"
pytest_run; rc=$?
expect "再派一次却没留下报告：上一次的不能冒充，回本机整条重跑（rc=${rc}）" [ "$rc:$(runs):$(count "$S/local.log" '"--lf"')" = 0:1:2:0 ]
fresh; worker_takes 137
pytest_run; rc=$?
expect "12G 也不够：不拿本机去试（rc=${rc}）" [ "$rc:$(runs)" = 137:0:2 ]
expect "12G 也不够：说清楚为什么不重跑" has_text "$S/err" "12G 也不够，本机更装不下"
fresh; worker_takes -15
pytest_run; rc=$?
expect "跟随的进程自己被 SIGTERM 杀掉：当成被取消，退 143，不重跑（rc=${rc}）" [ "$rc:$(runs)" = 143:0:1 ]
fresh; worker_takes 1
slot run -- "$T/bin/vitest" run; rc=$?
expect "vitest 红了：原样返回，不重跑（rc=${rc}）" [ "$rc:$(runs)" = 1:0:1 ]
expect "提示怀疑环境差异就加 --here --why" has_text "$S/err" "加 --here --why"
fresh; worker_takes 0
slot run -- "$T/bin/vitest" run; rc=$?
expect "vitest 绿了：也说一声是在工作机上跑的（rc=${rc}）" has_text "$S/err" "在工作机（Linux）上跑的.*跳过的.*加 --here --why"
for code in 125 127; do      # 跟到一半失联 / 工作机上找不到命令
  fresh; worker_takes $code
  slot run -- "$T/bin/vitest" run; rc=$?
  expect "vitest 在工作机上退 ${code}：不是它自己的结果，回本机跑（rc=${rc}）" [ "$rc:$(runs)" = 0:1:1 ]
done

# ── 8. --anywhere 的命令可能有副作用：只有确定没开始才回本机 ──
for code in 1 125 137; do
  fresh; worker_takes $code
  slot run --anywhere -- "${unknown[@]}"; rc=$?
  expect "--anywhere 退 ${code}：原样返回，不重跑（rc=${rc}）" [ "$rc:$(runs)" = $code:0:1 ]
done
fresh; worker_takes 75
slot run --anywhere -- "${unknown[@]}"; rc=$?
expect "--anywhere 确定没开始：回本机跑（rc=${rc}）" [ "$rc:$(runs)" = 9:1:1 ]

# ── 9. 边角 ──
fresh; worker_takes 1; found failure:a.py::t1; touch "$S/lf.pass"
echo 'FAIL Required test coverage of 95% not reached. Total coverage: 50.00%' > "$S/worker.log"
pytest_run --cov=src --cov-fail-under=95; rc=$?
expect "覆盖率也没到门槛：红的那几条复核过了也不算，回本机整条重跑（rc=${rc}）" [ "$rc:$(runs):$(count "$S/local.log" '"--lf"')" = 0:1:1:0 ]
fresh; worker_takes 1; found failure:a.py::t1; touch "$S/lf.pass"
echo 'Required test coverage of 60% reached. Total coverage: 80.00%' > "$S/worker.log"
pytest_run
expect "覆盖率写在 pytest 配置里时，复核也不算覆盖率" has_text "$S/local.log" '"--lf", "--lfnf=none", "-n0", "--no-cov"\]'
fresh; worker_takes 0; found skipped:a.py::t1; touch "$S/lf.pass"
echo 'Required test coverage of 60% reached. Total coverage: 80.00%' > "$S/worker.log"
pytest_run
expect "那边全绿、只补跑跳过的：也不算覆盖率，不然几条的覆盖率不够会报假红" has_text "$S/local.log" '"--lf", "--lfnf=none", "-n0", "--no-cov"\]'

fresh; worker_takes 0
long=$(python3 -c 'print(" or ".join(f"test_case_number_{i}" for i in range(20)))')
slot run -- "$T/bin/pytest" -k "$long"; rc=$?
# 只有 Python 3.9 的 Path.is_file 会为超长的名字抛 OSError，要验这条就把 python3 指到 3.9 再跑
expect "-k 的表达式比文件名上限还长：照样派（rc=${rc}）" [ "$rc:$(runs)" = 0:0:1 ]

printf 'import platform, pytest\npytestmark = pytest.mark.skipif(platform.system() != "Darwin", reason="x")\n' > "$T/repo/test_upper.py"
stays_here "点名的文件里写的是大写的 Darwin：也只在本机" slot run -- "$T/bin/pytest" test_upper.py
printf 'x = 1\n' > "$T/repo/test_locked.py"; chmod 000 "$T/repo/test_locked.py"
stays_here "点名的文件读不了：留在本机，不是崩掉" slot run -- "$T/bin/pytest" test_locked.py

cat > "$T/on_socket.py" <<'PY'
import socket, subprocess, sys
ours, theirs = socket.socketpair()
sys.exit(subprocess.run([sys.executable, *sys.argv[1:]], stdin=theirs).returncode)
PY
fresh; worker_takes 0
limited python3 "$T/on_socket.py" "$SLOT" run -- "$T/bin/pytest" a > "$S/out" 2> "$S/err"
expect "标准输入是一直开着、没有数据的套接字：照样能去" [ "$(runs)" = 0:1 ]

fresh; readings "1 50 2 5"; export HEAVY_WORKER_HEAD_START=0
background first heavy run --label first -- "$T/bin/pytest" a
expect "磁盘不够的那条在等工作机" says first "磁盘不够，只等工作机"
readings "1 50 2 100"
slot run --here --why x --label second --wait-max 5 -- "$T/bin/pytest" b; rc=$?
expect "磁盘腾出来了：后面的不会被它挡住（rc=${rc}）" [ "$rc" = 0 ]
echo 75 | replace_file "$S/run.exit"
wait

cat > "$T/odd_names.py" <<'PY'
import os, sys
sys.path.insert(0, sys.argv[1])
import worker_route
carried, unknown = worker_route.split_env({**os.environ, "BASH_FUNC_greet%%": "() { :; }"})
print([name for name in [*carried, *unknown] if "%" in name])
PY
odd=$(python3 "$T/odd_names.py" "$SCRIPTS")
expect "bash 导出的函数不带过去，也不算认不出（${odd}）" [ "$odd" = "[]" ]

cat > "$T/ctrl_c.py" <<'PY'
import os, signal, subprocess, sys, time
from pathlib import Path
state = Path(sys.argv[1])
process = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, start_new_session=True)
while not (state / "following").exists():
    time.sleep(0.05)
os.killpg(process.pid, signal.SIGINT)       # 终端里按 Ctrl-C：前台进程组里的都收到
process.wait()
PY
cat > "$T/slow_cancel.py" <<'PY'
import os, signal, sys, time
from pathlib import Path
state = Path(__file__).parent / "state"
if sys.argv[1] == "run":
    print("20260101-000000-abcd")
    sys.exit(0)


def cancel(*_):
    time.sleep(1)
    (state / "cancelled").touch()
    os._exit(130)


signal.signal(signal.SIGINT, cancel)
(state / "following").touch()
time.sleep(20)
PY
fresh
HEAVY_WORKER_RUN="$T/slow_cancel.py" limited python3 "$T/ctrl_c.py" "$S" python3 "$SLOT" run -- "$T/bin/pytest" a > "$S/out" 2>&1
expect "跟随时按 Ctrl-C：等那边的任务取消完，不半路杀掉正在取消的进程" [ -e "$S/cancelled" ]

# 抛异常死掉也是退 1，和「测试没过」分不开，所以单独查。每条用例的标准错误都还留着（$T/state-<n>/err、$T/<名>.out）
expect "每条用例的标准错误都留着，能一起查（$(ls "$T"/state-*/err | wc -l) 份）" [ "$(ls "$T"/state-*/err | wc -l)" -ge 40 ]
crashed=$(grep -l "^Traceback" "$T"/state*/err "$T"/*.out)
expect "没有一条是抛异常死掉的（${crashed}）" [ -z "$crashed" ]

echo "heavy_slot_worker: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
