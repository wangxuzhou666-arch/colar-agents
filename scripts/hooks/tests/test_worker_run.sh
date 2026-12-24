#!/usr/bin/env bash
# scripts/worker_run.py（把任务派到工作机）的离线端到端自证：真的跑命令行，看退出码、两路输出、发出去的请求和落在本机的文件。
# 不连工作机，不读钥匙串。纯函数的表驱动测试在 test_worker_run_parts.py，真机那一套在 test_worker_run_live.sh。
#
# 跑法：bash scripts/hooks/tests/test_worker_run.sh      macOS 和 Linux 都能跑，要有可写的 /private/tmp（工作机的沙箱里有）
# 变异验证：SCRIPTS=<放着改坏的四个 worker_run*.py 的目录> bash 本脚本 → 对应用例必须转红。
#   已验的变异见 worker_run_mutants.py（python3 scripts/hooks/tests/worker_run_mutants.py 一条命令全跑）。
#
# 工作机由 PATH 里的假 ssh 扮演：git push 落到临时目录里的 bare 仓，其他动作按 $FAKE/<动作>.replies 里的剧本回，
# 每次调用吃掉一行，剩最后一行时一直用它；所有命令行和请求都记下来供断言。
#
# 时序纪律：要「正好停在某一步」的用例，由剧本里的 hold 占住，断言做完再 release 放行；等状态、等文件，不靠 sleep 猜。
set -u
exec < /dev/null                        # 标准输入里有没有内容是要测的行为，不能取决于谁在跑本脚本

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SCRIPTS=$(cd "${SCRIPTS:-$HERE/../..}" && pwd)
PY=${PYTHON:-/usr/bin/python3}          # 系统自带的 3.9 是要支持的最低版本
[ -x "$PY" ] || PY=python3
unset ${!GIT_@} WORKER_RUN_HOST WORKER_RUN_BUDGET CLAUDE_CODE_SESSION_ID PYTHONDONTWRITEBYTECODE
T=$(mktemp -d /private/tmp/wr.XXXXXX) || exit 1                     # 检出路径只认家目录和 /private/tmp；要短，SSH 的套接字也放在下面
FAR=$(cd "$(mktemp -d /var/tmp/wr.XXXXXX)" && pwd -P) || exit 1     # 两处都不在的地方
cleanup() { kill $(jobs -p) 2> /dev/null; rm -rf "${T:?}" "${FAR:?}"; }
trap cleanup EXIT
mkdir -p "$T/bin" "$T/tmp" "$T/fake/repos"
export FAKE="$T/fake" WORKER_RUN_CACHE="$T/cache" TMPDIR="$T/tmp" TZ=UTC
export HOME=/Users/tester               # 不存在也没关系：工具只拿它算路径。真实的家目录一个字节都不碰
export GIT_CONFIG_GLOBAL="$T/gitconfig" GIT_CONFIG_NOSYSTEM=1
printf '[user]\n name = t\n email = t@example.invalid\n' > "$T/gitconfig"
# 这里要起几千个进程。macOS 的 /usr/bin/python3 和 git 是转发壳，每次多花几十毫秒，所以换成真身；字节码缓存指到临时目录，源码旁边不留东西
PY=$("$PY" -c 'import sys; print(sys.executable)')
export PATH="$T/bin:$(git --exec-path):$PATH" PYTHONPYCACHEPREFIX="$T/pyc"
export TEST_SESSION=$("$PY" -c 'import os; print(os.getsid(0))')
pass=0
fail=0

expect() {  # expect <标签> <条件命令…>
  local label="$1"; shift
  if "$@"; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $label"; fi
}
has() { LC_ALL=C grep -qF -- "$2" <<< "$1"; }
lacks() { ! has "$1" "$2"; }
count() { grep -cF -- "$2" <<< "$1"; }                      # count <文本> <片段>：有几行含它
wait_until() { local i; for i in $(seq 300); do "$@" && return 0; sleep 0.1; done; return 1; }
is_gone() { ! kill -0 "$1" 2> /dev/null; }
reap() { wait_until is_gone "$1" || kill -9 "$1"; wait "$1" 2> /dev/null; rc=$?; }       # 等后台那个退出，退出码进 rc；改坏的代码不退也不会挂住本脚本
tool() { "$PY" "$SCRIPTS/worker_run.py" "$@"; }
quick() {  # 和 tool 一样，只是轮询不用等几秒；TWEAK（python 赋值语句）再改别的等待上限。改坏的代码不退的话，一分钟后被闹钟杀掉
  "$PY" -c 'import os, signal, sys; sys.path.insert(0, sys.argv.pop(1))
import worker_run
signal.alarm(60)
worker_run.POLL_SEC = 0.1
exec(os.environ.get("TWEAK", ""), vars(worker_run))
sys.exit(worker_run.main())' "$SCRIPTS" "$@"
}
run_in() {  # run_in <目录> <run 的参数…>：退出码进 rc，标准输出进 out，标准错误进 err
  out=$(cd "$1" && "${TOOL:-tool}" run "${@:2}" 2> "$T/err"); rc=$?; err=$(cat "$T/err")
}
run() { run_in "$REPO" "$@"; }          # 在测试仓里跑
attach() { out=$(quick attach "$@" 2> "$T/err"); rc=$?; err=$(cat "$T/err"); }       # 改坏的代码可能对着连不上的工作机一直重连，所以用 quick
launch() {  # launch <名字> <命令行参数…>：后台起，输出进 <名字>.out / .err，进程号进 bg
  (cd "$REPO" && exec "$PY" "$SCRIPTS/worker_run.py" "${@:2}") > "$T/$1.out" 2> "$T/$1.err" &
  bg=$!
}

# ── 剧本 ──
script() { printf '%s\n' "${@:2}" > "$FAKE/$1.replies"; }                       # script <动作> <一轮的 JSON>…
release() { : > "$FAKE/$1"; }                                                   # 放行剧本里的 "hold": "<名字>"
NOTHING='{"count": 0, "bytes": 0, "names": []}'
OK='{"reply": {"ok": {}}}'
DROP='{"drop": "once"}'
LOCKED='{"reply": {"error": "加密盘没解锁", "kind": "locked"}}'
FAILED='{"reply": {"error": "那边出错了", "kind": "failed"}}'
MISSING='{"reply": {"ok": {"state": "missing"}}}'
WITHDRAWN='{"reply": {"ok": {"is_started": false}}}'
ended() {  # ended <退出码> [原因] [任务在检出里改过什么]：主命令跑过、已经结束
  echo "{\"ok\": {\"state\": \"done\", \"reason\": \"${2:-exited}\", \"exit_code\": $1, \"mem_bytes\": 1073741824, \"began_ns\": 1000, \"changes\": ${3:-$NOTHING}}}"
}
never_began() { echo "{\"ok\": {\"state\": \"not_started\", \"reason\": \"$1\", \"exit_code\": 1, \"mem_bytes\": 1073741824}}"; }
mount_states() { local state lines=(); for state in "$@"; do lines+=("{\"reply\": {\"ok\": {\"state\": \"$state\"}}}"); done; script mount "${lines[@]}"; }
reset_worker() {  # 一台什么都顺利的工作机：任务打一行 hello、退 0、没在检出里留下东西
  rm -f "$FAKE"/*.replies "$FAKE"/go* "$FAKE"/{down,no-key,key-prompt,vault.key}
  : > "$FAKE/argv.log"; : > "$FAKE/requests.log"
  script push '{}'
  script prepare '{"reply": {"ok": {"known": [], "free_bytes": 99999999999}}}'
  script submit '{"reply": {"ok": {"refused": null}}}'
  script follow "{\"log\": \"hello\\n\", \"reply\": $(ended 0)}"
  script pull '{"files": {}}'
  script discard "$OK"; script withdraw "$WITHDRAWN"; script cancel "$OK"
  mount_states unlocked
}
request() {  # request <动作> <python 表达式；r = 这个动作最后一次的请求，p = 里面的 plan>
  "$PY" -c 'import calendar, json, sys, time
asked = [r for r in map(json.loads, open(sys.argv[1], encoding="utf-8")) if r["action"] == sys.argv[2]]
r = asked[-1] if asked else None
p = r.get("plan") if r else None
print(eval(sys.argv[3]))' "$FAKE/requests.log" "$1" "$2"
}
times_asked() { grep -c "^{\"action\": \"$1\"" "$FAKE/requests.log"; }
was_asked() { [ "$(times_asked "$1")" -gt 0 ]; }
this_job() { request submit 'r["id"]'; }

{ echo "#!$PY"; cat <<'PYSSH'; } > "$T/bin/ssh"
"""假工作机。Mac 侧每起一次 ssh 就跑一次。剧本里一轮能写的字段：
  reply          远端的回复；pull 不写就按实际打包的回
  prepare, log   follow 给出的准备日志、任务输出，和真的一样从 offsets 说的位置给起
  is_preparing   follow：还在准备阶段，不给分隔符和输出
  hold           停在这里，直到 $FAKE/<这个名字> 出现。follow 带 once 时不停，照「还在跑」回
  then           放行以后再给的输出
  drop           这里断线。"once" = 下次还连得上，"down" = 之后一直连不上
  files          pull：工作机上有哪些文件 {路径: 内容，或 {"text", "mode", "is_old"}}，按请求里的 items 挑出来打包
  members        pull：不管请求要什么，原样打包这几个 [名字, 种类, 内容]，扮使坏的工作机；内容是数字 = 这么多个零字节
  crash          那边没料到的异常：这段话进标准错误，退 1，没有回复
  garbage        该给回复的地方是这段话"""
import fcntl, io, json, os, re, sys, time

FAKE, argv, parent = os.environ["FAKE"], sys.argv[1:], os.getppid()
command, out = argv[-1], sys.stdout.buffer
# 真的那一半会读的字段，少一个就是 KeyError
NEEDS = {"prepare": "repo keep_days", "submit": "id repo label home mem_bytes budget_bytes gpu session_id plan inside known",
         "follow": "id offsets once", "pull": "id repo home items max_bytes", "withdraw": "id repo keep_started", "cancel": "id",
         "discard": "id", "gc": "days", "lock": "idle_sec", "bootstrap": "source"}


def note(name, line):
    target = os.open(f"{FAKE}/{name}", os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    os.write(target, line.encode() + b"\n")                 # 一次写完：几个 ssh 会同时来记
    os.close(target)


def disconnect(reason):
    print(reason, file=sys.stderr)
    sys.exit(255)


def next_turn(action):
    with open(f"{FAKE}/{action}.replies", "r+", encoding="utf-8") as replies:
        fcntl.flock(replies, fcntl.LOCK_EX)
        lines = replies.read().splitlines()
        if len(lines) > 1:
            replies.seek(0)
            replies.truncate()
            replies.write("\n".join(lines[1:]) + "\n")
    return json.loads(lines[0])


def wait_for_release(turn):
    began = time.monotonic()
    while "hold" in turn and not os.path.exists(f"{FAKE}/{turn['hold']}"):
        if os.getppid() != parent or time.monotonic() - began > 60:      # 对面没了，或者用例红了没人来放行
            sys.exit(1)
        time.sleep(0.02)


def drop_if_told(turn):
    if turn.get("drop") == "down":
        note("down", "")
    if "drop" in turn:
        out.flush()
        disconnect("client_loop: send disconnect: Broken pipe")


def requested_members(items, files):
    """和真的一样：点名的不在就算缺，自动取回的只要 since_ns 之后改过的。改过的算第 2000 纳秒，is_old 的算第 1 纳秒。"""
    members, missing = [], []
    for index, item in enumerate(items):
        found = [path for path in files if path == item["path"] or path.startswith(item["path"] + "/")]
        if item["is_required"] and not found:
            missing.append(item["path"])
        for path in found:
            facts = files[path] if isinstance(files[path], dict) else {"text": files[path]}
            if (1 if facts.get("is_old") else 2000) > item["since_ns"]:
                members.append([f"{index}{path[len(item['path']):]}", "file", facts["text"], facts.get("mode", 0o644)])
    return members, missing


def pack(members):
    import tarfile
    kinds = {"file": tarfile.REGTYPE, "dir": tarfile.DIRTYPE, "link": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE, "fifo": tarfile.FIFOTYPE}
    with tarfile.open(fileobj=out, mode="w|gz") as archive:
        for name, kind, value, *mode in members:
            content = b"\0" * value if isinstance(value, int) else value.encode()
            member = tarfile.TarInfo(name)
            member.type, member.mode = kinds[kind], (mode or [0o755])[0]
            if kind == "file":
                member.size = len(content)
            else:
                member.linkname = value
            archive.addfile(member, io.BytesIO(content) if kind == "file" else None)


note("argv.log", " ".join(argv))
if "-O" not in argv and os.getsid(0) == int(os.environ["TEST_SESSION"]):
    note("same-session", command)
if "-O" not in argv and "git-receive-pack" not in command:
    note("started-in", os.getcwd())
if os.path.exists(f"{FAKE}/down"):
    disconnect("ssh: connect to host win-worker port 22: Operation timed out")
if command == "true" or "-O" in argv:
    sys.exit(0)
if "cryptsetup open" in command:
    with open(f"{FAKE}/vault.key", "wb") as key:
        key.write(sys.stdin.buffer.read())
    sys.exit(0)
if "git-receive-pack" in command:
    repo = re.search(r"/work/repos/([^']+)\.git", command)[1]
    note("requests.log", json.dumps({"action": "push", "repo": repo, "pid": os.getpid()}))
    turn = next_turn("push")
    wait_for_release(turn)
    drop_if_told(turn)
    os.execvp("git", ["git", "receive-pack", f"{FAKE}/repos/{repo}.git"])

stream = sys.stdin.buffer
with open(f"{FAKE}/source", "wb") as source:
    source.write(stream.read(int(stream.readline())))
request = json.loads(stream.readline())
action = request["action"]
lacking = set(NEEDS.get(action, "").split()) - set(request)
if lacking:
    sys.exit(f"{action} 的请求里缺 {' '.join(sorted(lacking))}")
note("requests.log", json.dumps({**request, "as_user": "job" if command.startswith("sudo -n -u job ") else ""}))
bare = f"{FAKE}/repos/{request.get('repo')}.git"
if action == "prepare" and not os.path.exists(bare):
    os.spawnlp(os.P_WAIT, "git", "git", "init", "-q", "--bare", bare)
    os.spawnlp(os.P_WAIT, "git", "git", "--git-dir", bare, "config", "receive.shallowUpdate", "true")
turn = next_turn(action)
if action == "submit" and not os.path.exists(f"{bare}/refs/worker/jobs/{request['id']}/code"):
    turn = {"reply": {"error": "任务已经撤回", "kind": "failed"}}
if "crash" in turn:
    sys.exit(turn["crash"])
if action == "follow":
    prepare, output, later = (turn.get(name, "").encode() for name in ("prepare", "log", "then"))
    prepare_at, output_at = request["offsets"]
    out.write(prepare[prepare_at:] + (b"" if turn.get("is_preparing") else b"\0" + output[output_at:]))
    out.flush()
    if request["once"] and "hold" in turn:
        turn = {"reply": {"ok": {"state": "running"}}}
    else:
        wait_for_release(turn)
        out.write(later[max(0, output_at - len(output)):])
else:
    out.write(turn.get("log", "").encode())
    out.flush()
    wait_for_release(turn)
drop_if_told(turn)
reply = turn.get("reply")
if action == "pull" and "ok" in (reply or {"ok": 1}):
    members, missing = (turn["members"], []) if "members" in turn else requested_members(request["items"], turn["files"])
    pack(members)
    reply = {"ok": {"missing": missing, "count": len(members)}}
print(turn.get("garbage") or json.dumps(reply), file=sys.stderr if action in ("follow", "pull", "bootstrap") else sys.stdout)
PYSSH
cat > "$T/bin/security" <<'SECURITY'
#!/bin/sh
echo "$@" >> "$FAKE/security.log"
[ ! -e "$FAKE/no-key" ] || exit 44
[ ! -e "$FAKE/key-prompt" ] || exec sleep 30
echo KEY-canary
SECURITY
printf '#!/bin/sh\necho 3.99.7\n' > "$T/bin/python3"           # 工具会问直接敲的 python3 是哪个版本
chmod +x "$T/bin/ssh" "$T/bin/security" "$T/bin/python3"

# ── 测试仓：各种改动状态都有一份；当前分支、main、origin/main 是三个不同的提交，main 和当前分支各走各的 ──
REPO="$T/demo"
git init -q -b main "$REPO" && cd "$REPO" || exit 1
printf '.env\nsecrets/\n*.db\n*.log\nnode_modules/\n' > .gitignore
mkdir sub; echo deep > sub/deep.py
for name in tracked.txt removed.txt staged.txt tokens.css; do echo base > "$name"; done
git add -A && git commit -qm init; ORIGIN_SHA=$(git rev-parse HEAD)
echo on-main > tracked.txt; git commit -qam main; MAIN_SHA=$(git rev-parse HEAD)
git checkout -q -b feat/x "$ORIGIN_SHA"; echo on-feature > tracked.txt; git commit -qam feature; HEAD_SHA=$(git rev-parse HEAD)
git update-ref refs/remotes/origin/main "$ORIGIN_SHA"; git symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/main
git branch other "$ORIGIN_SHA"; git update-ref refs/heads/-dash "$MAIN_SHA"      # 名字以横线开头的分支
echo stashed >> tracked.txt; git stash -q                                         # 证明 stash 不被碰
echo changed > tracked.txt; rm removed.txt
echo in-index > staged.txt; echo new-in-index > staged-new.txt; git add staged.txt staged-new.txt; echo in-worktree > staged.txt
mkdir -p "带空格 目录" secrets
echo untracked > "带空格 目录/新 文件.py"; echo dash > ./-rf.py; echo cr > $'re\rturn.py'; printf '#!/bin/sh\n' > tool.sh; chmod +x tool.sh; ln -s tool.sh inner-link.py
echo TOPSECRET > .env; echo TOPSECRET > secrets/key; echo TOPSECRET > data.db; echo TOPSECRET > api_token.py
echo TOPSECRET > notes.txt; head -c 1100000 /dev/zero | tr '\0' '#' > big.py
mkdir "$T/shared_modules"; echo TOPSECRET > "$T/shared_modules/x"; ln -s "$T/shared_modules" node_modules
mkdir nested && git -C nested init -q && echo x > nested/x.py
printf '#!/bin/sh\ntouch "%s/hook-ran"\nexit 1\n' "$T" > .git/hooks/pre-push && chmod +x .git/hooks/pre-push
cp .git/hooks/pre-push .git/hooks/post-index-change
fingerprint() {  # 整个仓（连 .git）每个文件的内容、权限、大小、修改时间。对象库里的不看修改时间：git 碰到已经有的对象会刷新它
  "$PY" - "$REPO" <<'PYPRINT'
import hashlib, os, sys
for folder, folders, names in os.walk(sys.argv[1]):
    folders.sort()
    for name in sorted(names + folders):
        path = os.path.join(folder, name)
        facts = os.lstat(path)
        if os.path.isfile(path) and not os.path.islink(path):
            with open(path, "rb") as content:
                print(path, oct(facts.st_mode), hashlib.sha256(content.read()).hexdigest(), "" if "/.git/objects/" in path else facts.st_mtime_ns)
        else:
            print(path, oct(facts.st_mode), os.readlink(path) if os.path.islink(path) else "")
PYPRINT
}

# ── 1. 送过去的内容对，真实仓一个字节没动 ──
reset_worker
before=$(fingerprint)
run --mem 1G -- true
after=$(fingerprint)
expect "run 走通（rc=${rc} ${err}）" [ "$rc" = 0 ]
expect "任务输出原样到标准输出（${out}）" [ "$out" = hello ]
expect "索引 / 工作区 / HEAD / 分支 / stash / 对象库都没变" [ "${#before}" -gt 5000 -a "$before" = "$after" ]
expect "仓里的 hook 没被触发" [ ! -e "$T/hook-ran" ]
git init -q --bare "$T/any.git"; git push -q "$T/any.git" HEAD:refs/heads/x 2> /dev/null
expect "反证：平常在这个仓里 push，那个 hook 会跑" [ -e "$T/hook-ran" ]
BARE="$FAKE/repos/demo.git"
bare() { git --git-dir="$BARE" "$@"; }
job=$(this_job); sha=$(request submit 'p["sha"]')
show() { bare show "$sha:$1" 2>&1; }
expect "代码推到了这个任务的专用引用" [ "$(bare rev-parse "refs/worker/jobs/$job/code")" = "$sha" ]
expect "没有推别的引用" [ "$(bare for-each-ref --format='%(refname)' | grep -cv "^refs/worker/jobs/$job/")" = 0 ]
expect "临时提交的父提交是 HEAD" [ "$(bare rev-parse "$sha^")" = "$HEAD_SHA" ]
expect "已跟踪的改动送到" [ "$(show tracked.txt)" = changed ]
expect "工作区内容优先于暂存区" [ "$(show staged.txt)" = in-worktree ]
files=$(bare ls-tree -r -z --name-only "$sha" | tr '\0\r' '|@')
expect "文件清单正好是该送的（${files}）" [ "$files" = "-rf.py|.gitignore|inner-link.py|re@turn.py|staged-new.txt|staged.txt|sub/deep.py|tokens.css|tool.sh|tracked.txt|带空格 目录/新 文件.py|" ]
expect "可执行位保留" has "$(bare ls-tree "$sha" tool.sh)" 100755
objects=$(bare cat-file --batch-all-objects --batch | LC_ALL=C tr -d '\0')
expect "反证：推上去的对象读得出内容" has "$objects" in-worktree
expect "被忽略的、数据、像密钥的，内容不在推上去的任何对象里" lacks "$objects" TOPSECRET
expect "说明带了哪些未跟踪的（${err}）" has "$err" "带上 5 个未跟踪的源码文件：-rf.py、inner-link.py、re?turn.py、tool.sh、带空格 目录/新 文件.py"
expect "说明哪些像密钥没送" has "$err" "没送 1 个未跟踪的文件（名字像密钥；真是代码就先 git add）：api_token.py"
expect "说明哪些数据和大文件没送" has "$err" "没送 2 个未跟踪的文件（不是源码，或超过 1M；要带就加 --send）：big.py、notes.txt"
expect "说明哪些指到仓外没送" has "$err" "没送 2 个未跟踪的文件（指向仓外的链接 / 嵌套的 git 仓；要带就加 --send）：nested/、node_modules"
expect "临时目录没留下" [ -z "$(ls "$TMPDIR" | grep worker-run-)" ]

# ── 2. 提交、分支、主干 ──
same_as_mac="['$HEAD_SHA', 'refs/heads/feat/x', 'refs/remotes/origin/main', [('refs/heads/feat/x', '$HEAD_SHA'), ('refs/heads/main', '$MAIN_SHA'), ('refs/remotes/origin/main', '$ORIGIN_SHA')]]"
git_state() { request submit '[p["base_sha"], p["branch"], p["origin_head"], sorted(p["refs"].items())]'; }
expect "HEAD、分支名、本地和远程的主干都是 Mac 上的（$(git_state)）" [ "$(git_state)" = "$same_as_mac" ]
expect "估算增量的基准 = HEAD 和主干" [ "$(request submit '" ".join(sorted(set(r["known"].values())))')" = "$(printf '%s\n' "$HEAD_SHA" "$MAIN_SHA" "$ORIGIN_SHA" | sort | paste -sd' ' -)" ]
expect "这几个提交都推过去了" [ "$(bare cat-file --batch-check='%(objecttype)' <<< "$HEAD_SHA"$'\n'"$MAIN_SHA"$'\n'"$ORIGIN_SHA" | sort -u)" = commit ]
what_ran() { request submit '" ".join([p["sha"], p["base_sha"], p["branch"]])'; }
run --no-dirty -- true
expect "--no-dirty 送的就是 HEAD，分支照旧" [ "$(what_ran)" = "$HEAD_SHA $HEAD_SHA refs/heads/feat/x" ]
run --ref other -- true
expect "--ref：送的、当基准的都是那个提交，不带脏改动，HEAD 是游离的（$(what_ran)）" [ "$(what_ran)" = "$ORIGIN_SHA $ORIGIN_SHA " ]
expect "--ref：推过去的内容也是那个提交的" [ "$(bare show "refs/worker/jobs/$(this_job)/code:tracked.txt")" = base ]
run --ref=-dash -- true
expect "--ref 的值以横线开头，也当提交名而不是 git 的选项（rc=${rc} ${err}）" [ "$rc:$(what_ran)" = "0:$MAIN_SHA $MAIN_SHA " ]
run --ref no-such-ref -- true
expect "提交不存在退 125（rc=${rc}）" [ "$rc" = 125 ]

# 仓剪掉敏感内容、从新的根提交重新开始以后，旧历史还留在本机的分支上
OLD_ROOT=$(git -C "$REPO" commit-tree "$HEAD_SHA^{tree}" -m "before the clean import"); git -C "$REPO" branch old-history "$OLD_ROOT"
MIXED=$(git -C "$REPO" commit-tree "$HEAD_SHA^{tree}" -p "$HEAD_SHA" -p "$OLD_ROOT" -m "merge the old history")
git clone -q "$REPO" "$T/stale" 2> /dev/null; git -C "$T/stale" remote set-head origin main; git -C "$T/stale" branch -q -f main origin/old-history
refuses_history() {  # refuses_history <标签> <哪个引用> <仓> <run 的参数…>
  : > "$FAKE/argv.log"; run_in "$3" "${@:4}" -- true
  expect "旧历史不送：$1（rc=${rc} ${err}）" [ "$rc:$(count "$err" "$2 的历史里有 origin 主干没有的根提交 ${OLD_ROOT:0:10}"):$(wc -l < "$FAKE/argv.log" | tr -d ' ')" = 125:1:0 ]
}
refuses_history "就在旧分支上" 要送的提交 "$REPO" --ref old-history
refuses_history "合并进来的也算" 要送的提交 "$REPO" --ref "$MIXED"
refuses_history "本地主干还是旧的" refs/heads/main "$T/stale"
git clone -q --depth 1 --no-single-branch "file://$REPO" "$T/shallow-all" 2> /dev/null; git -C "$T/shallow-all" remote set-head origin main
run_in "$T/shallow-all" -- true
expect "浅克隆的断点不当成旧历史，两个断点也推得过去（rc=${rc} ${err}）" [ "$rc" = 0 ]

# git hook 里 GIT_DIR / GIT_INDEX_FILE 都设着
git init -q "$T/decoy"
before=$(fingerprint)
(cd "$REPO" && GIT_DIR="$T/decoy/.git" GIT_INDEX_FILE="$REPO/.git/index" GIT_WORK_TREE="$T/decoy" tool run -- true) > /dev/null 2>&1
expect "从 git hook 里调用也认对仓" [ "$(bare show "$(request submit 'p["sha"]'):tracked.txt")" = changed ]
expect "从 git hook 里调用也不碰真实索引" [ "${#before}" -gt 5000 -a "$before" = "$(fingerprint)" ]

git -C "$REPO" worktree add -q --detach "$T/demo-side" HEAD
run_in "$T/demo-side" -- true
expect "worktree 里取主仓的名字，检出还在它自己的路径，干净就送 HEAD，游离就是游离" \
  [ "$(request submit '[r["repo"], p["checkout"], p["sha"], p["branch"]]')" = "['demo', '$T/demo-side', '$HEAD_SHA', '']" ]

git init -q -b main "$T/big" && head -c 6000000 /dev/urandom > "$T/big/blob" && git -C "$T/big" add -A && git -C "$T/big" commit -qm big
run_in "$T/big" -- true
expect "第一次要整传：说一声大约多少（rc=${rc} ${err}）" [ "$rc:$(count "$err" "要传约 6M")" = 0:1 ]
script prepare "{\"reply\": {\"ok\": {\"known\": [\"$(printf '%040d' 7)\", \"$(git -C "$T/big" rev-parse HEAD)\"], \"free_bytes\": 1}}}"
run_in "$T/big" -- true
expect "工作机上已有的不算要传的，夹着一个本机没有的提交也不出错（rc=${rc} ${err}）" [ "$rc:$(count "$err" "要传约")" = 0:0 ]

code_of() { git --git-dir="$FAKE/repos/$1.git" show "refs/worker/jobs/$(this_job)/code:$2" 2>&1; }       # code_of <仓名> <文件>
reset_worker; git init -q -b main "$T/racy" && cd "$T/racy" && git config core.trustctime false
echo aaaa > same.py; touch -t 202601010000 same.py; git add same.py; git commit -qm init; echo bbbb > same.py; touch -t 202601010000 same.py .git/index
run_in "$T/racy" -- true
expect "和索引同一时刻改的、大小也没变的文件，照样认得出改过（$(code_of racy same.py)）" [ "$rc:$(code_of racy same.py)" = 0:bbbb ]
git init -q -b main "$T/sparse" && cd "$T/sparse" && mkdir near far && echo 1 > near/a.py && echo 1 > far/b.py && git add -A && git commit -qm init
git sparse-checkout set near && mkdir -p far && echo new > far/new.py
run_in "$T/sparse" -- true
expect "稀疏检出：范围外的新文件送得过去，没检出的文件不会当成删了（rc=${rc} ${err}）" [ "$rc:$(code_of sparse far/new.py):$(code_of sparse far/b.py)" = 0:new:1 ]
git clone -q --depth 1 "file://$T/demo" "$T/shallow" 2> /dev/null; run_in "$T/shallow" -- true
expect "浅克隆也推得过去（rc=${rc} ${err}）" [ "$rc:$(code_of shallow tracked.txt)" = 0:on-feature ]
expect "推代码之前先单独把主连接建好" [ "$(grep -B1 git-receive-pack "$FAKE/argv.log" | head -1 | awk '{print $NF}')" = true ]

# ── 3. 仓外的脚本和 --send ──
mkdir -p "$T/tools/sub" "$REPO/assets/inner" "$T/keys"
printf 'print("probe")\n' > "$T/tools/probe.py"; chmod +x "$T/tools/probe.py"; echo raw > "$T/tools/raw.bin"
echo wave > "$REPO/assets/a.db"; echo deep > "$REPO/assets/inner/b.db"; echo TOPSECRET > "$REPO/assets/.env"; ln -s a.db "$REPO/assets/link.db"
ln -s "$REPO/.env" "$REPO/innocent.txt"; "$PY" -c 'import sys; open(sys.argv[1], "wb").truncate(51 * 1024 ** 2)' "$REPO/huge.db"
sent_files() { bare -c core.quotePath=false ls-tree -r --format='%(objectmode) /%(path)' "refs/worker/jobs/$(this_job)/files" 2>&1; }
reset_worker; run -- cat "$T/tools/probe.py" "$T/tools/raw.bin"
expect "命令点名的仓外脚本送到同一个绝对路径，可执行位保留，数据不送（$(sent_files)）" [ "$(sent_files)" = "100755 $T/tools/probe.py" ]
expect "内容没走样" [ "$(bare show "refs/worker/jobs/$(this_job)/files:${T#/}/tools/probe.py")" = 'print("probe")' ]
expect "请求里写着去哪取这些文件" [ "$(request submit 'p["files_sha"]')" = "$(bare rev-parse "refs/worker/jobs/$(this_job)/files")" ]
expect "说明顺带送了什么、什么没送" [ "$(count "$err" "顺带送 1 个仓外脚本：$T/tools/probe.py"):$(count "$err" "仓外的文件 $T/tools/raw.bin 没有送过去")" = 1:1 ]
run -- true
expect "没有要另送的就没有这一份" [ "$(request submit 'repr(p["files_sha"])'):$(bare for-each-ref "refs/worker/jobs/$(this_job)/files" | wc -l | tr -d ' ')" = "'':0" ]
run --send data.db --send "$T/tools/raw.bin" -- true
expect "--send 送得了被忽略的和仓外的数据（$(sent_files)）" [ "$(sent_files | sort)" = "$(printf '100644 %s\n' "$REPO/data.db" "$T/tools/raw.bin" | sort)" ]
run_in "$REPO/sub" --send ../assets -- true
expect "--send 目录：展开成里面的文件，链接和像密钥的不送（$(sent_files)）" [ "$(sent_files)" = "$(printf '100644 %s\n' "$REPO/assets/a.db" "$REPO/assets/inner/b.db")" ]
expect "跳过的密钥说了一声（${err}）" has "$err" "--send 的目录里有 1 个名字像密钥，没送：$REPO/assets/.env"
reset_worker
refuses_to_send() {  # refuses_to_send <标签> <路径> <报错里要有的话>
  run --send "$2" -- true
  expect "--send ${1}：退 125 并说明（rc=${rc} ${err}）" [ "$rc:$(count "$err" "$3")" = 125:1 ]
}
refuses_to_send "点名密钥" .env "名字像密钥，任何方式都不送"
refuses_to_send "点名一个指向密钥的链接" innocent.txt "名字像密钥，任何方式都不送"
ln -s ../tracked.txt "$REPO/secrets/link"; refuses_to_send "点名密钥目录里的东西，哪怕是指向普通文件的链接" secrets/link "名字像密钥，任何方式都不送"
refuses_to_send "不存在的路径" nowhere.db "不存在"
refuses_to_send "家目录、仓、/private/tmp 以外的" /etc/hosts "不在仓里"
refuses_to_send "超过 50M" huge.db "超过上限 50M"
mkdir "$REPO/lines"; : > "$REPO/lines/"$'a\nb.db'; refuses_to_send "目录里有名字带换行的文件" lines "文件名里有换行"
expect "以上都没连工作机" [ ! -s "$FAKE/argv.log" ]
rm -r "$REPO"/{assets,lines,innocent.txt,huge.db,secrets/link}

# ── 4. 命令从哪个目录起 ──
reset_worker; mkdir "$T/desk"
where() { request submit '" ".join([p["cwd"], p["checkout"]])'; }
run_in "$REPO/sub" -- true
expect "从仓的子目录发起（$(where)）" [ "$(where)" = "$REPO/sub $REPO" ]
run_in "$T/desk" --repo ../demo -- true
expect "从仓外的目录发起，--repo 不影响它（$(where)）" [ "$(where)" = "$T/desk $REPO" ]
run_in / --repo "$REPO" -- true
expect "从根目录发起" [ "$(where)" = "/ $REPO" ]
run_in /usr --repo "$REPO" -- true
expect "工作机上没有的目录：从家目录起，并说一声（$(where)）" [ "$(where):$(count "$err" "当前目录 /usr 在工作机上没有")" = "/Users/tester $REPO:1" ]
git init -q -b main "$FAR/faraway" && mkdir "$FAR/faraway/sub" && echo x > "$FAR/faraway/sub/x.py"
git -C "$FAR/faraway" add -A && git -C "$FAR/faraway" commit -qm init
script pull '{"files": {"/Users/tester/faraway/sub/made.txt": "made\n"}}'
run_in "$FAR/faraway/sub" -- sh -c 'gen > made.txt'
expect "仓不在家目录和 /private/tmp 下：检出放在家目录里，子目录跟着换（$(where)）" [ "$(where)" = "/Users/tester/faraway/sub /Users/tester/faraway" ]
expect "并且说了放在哪（${err}）" has "$err" "工作机上放在 /Users/tester/faraway"
expect "取回的文件照样放回 Mac 上的原处（rc=${rc} ${err}）" [ "$rc:$(cat "$FAR/faraway/sub/made.txt")" = 0:made ]
run_in "$T" -- true
expect "不在 git 仓里：退 125 并说怎么办（rc=${rc} ${err}）" [ "$rc:$(count "$err" "不在 git 仓里")" = 125:1 ]
HOME=/home/tester run -- true
expect "家目录不是 /Users/<名字> 的样子，那边摆不出同样的路径：125（rc=${rc} ${err}）" [ "$rc:$(count "$err" "家目录 /home/tester 不是")" = 125:1 ]

# ── 5. 标准输入送不过去：有内容就报错，不能悄悄丢掉 ──
reset_worker
refused_stdin() { expect "标准输入是${1}：退 125 并说明（rc=${rc} $(cat "$T/err")）" [ "$rc:$(count "$(cat "$T/err")" "标准输入里有内容")" = 125:1 ]; }
cat_there() { (cd "$REPO" && tool run -- cat) > /dev/null 2> "$T/err"; }
echo typed | cat_there; rc=$?; refused_stdin "有内容的管道"
cat_there <<'TYPED'; rc=$?; refused_stdin "heredoc"
typed
TYPED
cat_there < "$REPO/tracked.txt"; rc=$?; refused_stdin "有内容的文件"
with_stdin() {  # with_stdin <标准输入是什么>：Claude Code 起的命令，标准输入是一个一直开着的套接字
  "$PY" -c 'import os, socket, subprocess, sys
kind, *argv = sys.argv[1:]
ours, theirs = socket.socketpair()
if kind == "open-pipe":
    theirs, _writer = os.pipe()
if kind == "full-socket":
    ours.sendall(b"typed")
sys.exit(subprocess.run(argv, stdin=theirs, cwd=os.environ["REPO"]).returncode)' "$1" "$PY" "$SCRIPTS/worker_run.py" run -- cat > /dev/null 2> "$T/err"
}
export REPO
with_stdin full-socket; rc=$?; refused_stdin "来了数据的套接字"
with_stdin open-pipe; rc=$?; refused_stdin "还没写完的管道（写的一方还在）"
expect "以上都没连工作机" [ ! -s "$FAKE/argv.log" ]
with_stdin quiet-socket; rc=$?
expect "套接字里没有数据：照常跑（rc=${rc} $(cat "$T/err")）" [ "$rc" = 0 ]
cat_there < /dev/null; rc=$?
expect "< /dev/null：照常跑（rc=${rc}）" [ "$rc" = 0 ]
: | cat_there; rc=$?
expect "空的、已经关掉的管道：照常跑（rc=${rc}）" [ "$rc" = 0 ]

# ── 6. 标识符白名单：不合法的一律 125，而且根本不碰 ssh ──
reset_worker
rejects() {  # rejects <标签> <工具参数…>
  local label="$1"; shift; : > "$FAKE/argv.log"
  (cd "$REPO" && tool "$@") > /dev/null 2> "$T/err"; rc=$?
  expect "拒绝${label}，没碰 ssh（rc=${rc}）" [ "$rc:$(wc -l < "$FAKE/argv.log" | tr -d ' ')" = 125:0 ]
}
for bad in '../../etc' '20261223-120000-ab12;id' '$(id)' '-oProxyCommand=id' $'20261223-120000-ab12\n' ''; do
  rejects "任务号 $bad" logs "$bad"
  rejects "任务号 $bad" cancel "$bad"
done
for bad in '$(id)' 'a;b' "a'b" $'a\nb' 'a|b' ''; do rejects "标签 $bad" run --label "$bad" -- true; done
for bad in 'a/b' '../x' '-x' 'a b' '$(id)' '.hidden' ''; do rejects "仓名 $bad" run --name "$bad" -- true; done
for bad in '../x' /etc/passwd "$T/../x" 'a/../../b' '' $'a\nb'; do rejects "取回路径 $bad" run --pull "$bad" -- true; done
for bad in 8 0G -1G 1T '1G;id' ''; do rejects "内存 $bad" run --mem "$bad" -- true; done
for bad in 0 256 -1 x; do rejects "失败退出码 $bad" run --fail-exit "$bad" -- true; done
rejects "变量名 A;B" run --env 'A;B=hunter2' -- true
expect "变量写错：说了怎么写，但不回显值" [ "$(count "$(cat "$T/err")" "--env 要写成 KEY=VALUE"):$(count "$(cat "$T/err")" hunter2)" = 1:0 ]
rejects "没有命令" run --
rejects "没见过的参数" run --nope -- true
WORKER_RUN_HOST="-oProxyCommand=touch $T/pwned" rejects "主机名里塞 ssh 选项" run -- true
WORKER_RUN_BUDGET=lots rejects "预算写错" run -- true
for folder in "we ird" "!!!"; do mkdir "$T/$folder" && git -C "$T/$folder" init -q && git -C "$T/$folder" commit -q --allow-empty -m x; done
rejects "目录名里没有能用的字（要 --name）" run --repo "$T/!!!" -- true
expect "提示用 --name" has "$(cat "$T/err")" "--name"
expect "没有东西被执行" [ ! -e "$T/pwned" ]
tool run --repo "$T/!!!" --name weird -- true > /dev/null 2>&1; rc=$?
expect "给了 --name 就行（rc=${rc}）" [ "$rc:$(request submit 'r["repo"]')" = 0:weird ]
reset_worker; tool run --repo "$T/we ird" -- true > /dev/null 2>&1; rc=$?
expect "目录名带空格：自己换成横线（rc=${rc}）" [ "$rc:$(request submit 'r["repo"]')" = 0:we-ird ]

# ── 7. 用户的值只在标准输入里，不进远端命令行；Mac 的环境变量不带 ──
reset_worker
EVIL="'; touch $T/pwned; \$(touch $T/pwned) \`touch $T/pwned\` \" #"
MAC_CANARY=canary-4711 CLAUDE_CODE_SESSION_ID=3f2a-SESSION TZ=Asia/Tokyo LANG=en_US.UTF-8 \
  run --label 'canary label' --env "K=canary-value $EVIL" --setup "canary-setup $EVIL" --gpu --mem 3G -- canary-command "$EVIL"
expect "带特殊字符的命令走通（rc=${rc} ${err}）" [ "$rc" = 0 ]
argv=$(cat "$FAKE/argv.log")
expect "不转发 SSH agent" has "$argv" "ForwardAgent=no"
expect "连不上会到点放弃，不会一直挂着" has "$argv" "ConnectTimeout=8"
expect "命令 / 环境 / 标签 / setup 不出现在 ssh 命令行里" [ "$(count "$argv" win-worker):$(count "$argv" canary)" = "$(wc -l < "$FAKE/argv.log" | tr -d ' '):0" ]
expect "命令原样到达" [ "$(request submit 'p["command"]')" = "$("$PY" -c 'import sys; print(["canary-command", sys.argv[1]])' "$EVIL")" ]
expect "--env 和 --setup 原样到达，别的变量一个不带" \
  [ "$(request submit 'p["env"], p["setup"]')" = "$("$PY" -c 'import sys; print(({"K": "canary-value " + sys.argv[1]}, "canary-setup " + sys.argv[1]))' "$EVIL")" ]
expect "Mac 的环境变量不在任何请求里" [ "$(grep -c canary-value "$FAKE/requests.log"):$(grep -c canary-4711 "$FAKE/requests.log")" = 1:0 ]
expect "会话号、标签、内存、显卡进元数据" [ "$(request submit '[r["session_id"], r["label"], r["mem_bytes"] / 1024 ** 3, r["gpu"]]')" = "['3f2a-SESSION', 'canary label', 3.0, True]" ]
expect "时区和语言跟 Mac 一样" [ "$(request submit '[p["tz"], p["lang"]]')" = "['Asia/Tokyo', 'en_US.UTF-8']" ]
expect "任务号按 UTC 编，不跟着调用方的时区走（排队先后按它比）" \
  [ "$(request submit '0 <= time.time() - calendar.timegm(time.strptime(r["id"][:15], "%Y%m%d-%H%M%S")) < 600')" = True ]
expect "沙箱里那一段用的就是这份源码" [ "$(request submit "r['inside'] == open('$SCRIPTS/worker_run_inside.py', encoding='utf-8').read()")" = True ]
expect "工作机上那一半用的也是这份源码" cmp -s "$FAKE/source" "$SCRIPTS/worker_run_remote.py"
record=$(cat "$WORKER_RUN_CACHE/$(this_job)/job.json")
expect "本机记录里不存 --env 的值、--setup 和命令" [ "$(count "$record" "canary label"):$(count "$record" canary-value):$(count "$record" canary-setup):$(count "$record" canary-command)" = 1:0:0:0 ]
CLAUDE_CODE_SESSION_ID='x"; id' run -- true
expect "会话号格式不对就记 null（rc=${rc}）" [ "$rc:$(request submit 'r["session_id"]')" = 0:None ]
run -- true
expect "没有会话号就是 null" [ "$(request submit 'r["session_id"]')" = None ]
if [ -L /etc/localtime ]; then
  (unset TZ; cd "$REPO" && tool run -- true) > /dev/null 2>&1
  expect "没设 TZ 就用系统时区" [ "$(request submit 'p["tz"]')" = "$(readlink /etc/localtime | sed 's:.*/zoneinfo/::')" ]
fi
expect "转义没漏：什么都没被执行" [ ! -e "$T/pwned" ]

# ── 8. 依赖：Mac 上真装了的才装 ──
REPO="$T/deps"
git init -q -b main "$REPO" && mkdir "$REPO/node_modules" && echo '{}' > "$REPO/package.json" && echo '{}' > "$REPO/package-lock.json" && echo node_modules/ > "$REPO/.gitignore"
git -C "$REPO" add -A && git -C "$REPO" commit -qm init && "$PY" -m venv --without-pip "$REPO/.venv" && echo .venv/ > "$REPO/.git/info/exclude"
reset_worker; run -- true
expect "仓里的虚拟环境和 node_modules 都在计划里，Python 版本跟 Mac 上一样（rc=${rc} ${err}）" \
  [ "$(request submit '[[s["path"], s["python"]] for s in p["pythons"]] + [[s["path"], s["tool"]] for s in p["nodes"]]')" = "[['$REPO/.venv', '$("$PY" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')'], ['$REPO', 'npm']]" ]
expect "直接敲的 python3 也照 Mac 上的版本" [ "$(request submit 'p["python3"]')" = 3.99.7 ]
run --no-env -- true
expect "--no-env 一样都不装（rc=${rc}）" [ "$rc:$(request submit '[p["python3"], p["pythons"], p["nodes"]]')" = "0:['', [], []]" ]

# ── 往下都用一个干净的小仓 ──
REPO="$T/small"
git init -q -b main "$REPO" && cd "$REPO" || exit 1
printf '*.log\ndata.db\n' > .gitignore; echo a > a.txt; printf 'print(1)\n' > tool.py; git add -A && git commit -qm init; echo data > data.db
BARE="$FAKE/repos/small.git"

# ── 9. 退出码 ──
for code in 0 1 3 125 255; do
  reset_worker; script follow "{\"reply\": $(ended $code)}"; run -- true
  expect "任务退 ${code}，工具也退 ${code}（rc=${rc}）" [ "$rc" = "$code" ]
done
expect "失败的任务不清现场" [ "$(times_asked follow):$(times_asked discard)" = 1:0 ]
renumbered() {  # renumbered <任务自己退几> <run 的参数…>：那个数字只表示「没有开始」，原样返回的话调用方会再跑一遍
  local code="$1"; shift
  reset_worker; script follow "{\"reply\": $(ended "$code")}"; run "$@" -- true
  expect "任务自己退 ${code}（${*:-默认}）：退 125，并写明原来的数字（rc=${rc} ${err}）" [ "$rc:$(count "$err" "退出码 ${code}。")" = 125:1 ]
  attach "$(this_job)"
  expect "再 attach 也一样（rc=${rc} ${err}）" [ "$rc:$(count "$err" "退出码 ${code}。")" = 125:1 ]
}
renumbered 75
renumbered 9 --fail-exit 9
renumbered 75 --fail-exit 9
reset_worker; script follow "{\"reply\": $(ended 9)}"; run -- true
expect "反证：没给 --fail-exit 9 时，9 就是普通的退出码（rc=${rc}）" [ "$rc" = 9 ]
reset_worker; script follow "{\"reply\": $(ended 137 memory)}"; run --mem 1G -- true
expect "超内存：退 137 并说清上限（rc=${rc} ${err}）" [ "$rc:$(count "$err" '被内存上限杀掉（上限 1G）')" = 137:1 ]
reset_worker; script follow "{\"reply\": $(ended 143 cancelled)}"; run -- true
expect "被 cancel：退 143 并说明（rc=${rc} ${err}）" [ "$rc:$(count "$err" 已被取消)" = 143:1 ]
reset_worker; script follow "{\"reply\": $(ended 139 'signal SEGV')}"; run -- true
expect "被信号杀掉：退 128 + 信号值并点名（rc=${rc} ${err}）" [ "$rc:$(count "$err" SEGV)" = 139:1 ]
reset_worker; run -- true
expect "成功又没留下东西的任务会清现场" [ "$(request discard 'r["id"]')" = "$(this_job)" ]
reset_worker; run --keep -- true
expect "--keep 不清现场，也告诉那边别删依赖（rc=${rc}）" [ "$rc:$(times_asked discard):$(request submit 'p["keep"]')" = 0:0:True ]

# ── 10. 确定没有开始 → --fail-exit ──
reset_worker; release down
began=$SECONDS; run -- true
expect "不可达退 75，并说是连不上（rc=${rc} ${err}）" [ "$rc:$(count "$err" "连不上工作机 win-worker")" = 75:1 ]
expect "不可达时很快返回（$((SECONDS - began)) 秒）" [ $((SECONDS - began)) -le 5 ]
run --fail-exit 9 -- true
expect "--fail-exit 生效（rc=${rc}）" [ "$rc" = 9 ]
reset_worker; script submit '{"reply": {"ok": {"refused": "显卡上已有任务在跑"}}}'
run --gpu --wait-max 0 -- true
expect "等不到准入退 75 并说原因（rc=${rc} ${err}）" [ "$rc:$(count "$err" "没等到准入：显卡上已有任务")" = 75:1 ]
expect "没准入就不去跟随，登记和引用都撤掉" [ "$(times_asked follow):$(request withdraw '[r["id"], r["repo"]]')" = "0:['$(this_job)', 'small']" ]
script submit '{"reply": {"ok": {"refused": "内存预算 16G"}}}' '{"reply": {"ok": {"refused": null}}}'
TOOL=quick run -- true
expect "等一轮后准入就照常跑，等的时候说了原因（rc=${rc} ${out} ${err}）" [ "$rc:$out:$(count "$err" "等准入 0 秒：内存预算 16G")" = 0:hello:1 ]
reset_worker; run --mem 17G -- true
expect "超过预算的任务直接 75，不去排队（rc=${rc}）" [ "$rc:$(count "$err" "超过工作机的内存预算 16G"):$(wc -c < "$FAKE/argv.log" | tr -d ' ')" = 75:1:0 ]
WORKER_RUN_BUDGET=20G run --mem 17G -- true
expect "预算能调，也告诉工作机（rc=${rc}）" [ "$rc:$(request submit 'r["budget_bytes"] / 1024 ** 3')" = 0:20.0 ]
reset_worker; script prepare '{"reply": {"error": "加密盘只剩 1.0G，放不下新任务", "kind": "busy"}}'; run -- true
expect "工作机现在接不了：75（rc=${rc} ${err}）" [ "$rc:$(count "$err" "放不下新任务")" = 75:1 ]
reset_worker; script prepare '{"reply": {"error": "工作机还没准备好，先跑一次 bootstrap", "kind": "failed"}}'; run -- true
expect "没 bootstrap 是 125，不是 75（rc=${rc}）" [ "$rc" = 125 ]
reset_worker; script prepare '{"crash": "KeyError: canary"}'; run -- true
expect "那边冒出没料到的异常是 125，不是 75，原话带回来（rc=${rc} ${err}）" [ "$rc:$(count "$err" "KeyError: canary")" = 125:1 ]
not_begun() {  # not_begun <原因> <说明里要有的话>
  reset_worker; script follow "{\"prepare\": \"step 1\\nno such package\\n\", \"reply\": $(never_began "$1")}"
  run --fail-exit 9 -- true
  expect "主命令没开始（${1}）：退 --fail-exit 给的数字，并说明（rc=${rc} ${err}）" [ "$rc:$(count "$err" "主命令没有开始：$2")" = 9:1 ]
}
not_begun memory "准备阶段（检出 / 装依赖 / --setup）超过了内存上限"
not_begun cancelled "准备阶段被取消"
not_begun lost "准备阶段工作机重启过"
not_begun exited "准备阶段失败，原因见上面"
expect "准备阶段的日志走标准错误，标准输出是空的（${out}）" [ "$(count "$err" "no such package"):$out" = 1: ]
job=$(this_job)
expect "没开始的任务，工作机上的现场也清掉" [ "$(request discard 'r["id"]')" = "$job" ]
release down
attach "$job"
expect "attach 没开始的任务固定退 75（rc=${rc} ${err}）" [ "$rc:$(count "$err" "no such package"):$(count "$err" "主命令没有开始")" = 75:1:1 ]
attach "$job"
expect "再 attach 一次还是 75（rc=${rc}）" [ "$rc" = 75 ]
reset_worker; script follow "{\"reply\": $(never_began exited)}"
run --fail-exit 9 --detach -- true; job=$out
attach "$job"
expect "--detach 的任务没开始：attach 也是 75，不是 9（rc=${rc}）" [ "$rc:$(count "$err" "主命令没有开始")" = 75:1 ]

# ── 11. 加密盘 ──
reset_worker; script prepare "$LOCKED" '{"reply": {"ok": {"known": [], "free_bytes": 1}}}'; mount_states locked unlocked
run -- true
expect "上着锁：自动解锁，然后照常跑（rc=${rc} ${err}）" [ "$rc:$out:$(count "$err" 自动解锁)" = 0:hello:1 ]
expect "钥匙走标准输入，不在任何命令行里" [ "$(cat "$FAKE/vault.key"):$(cat "$FAKE/argv.log" "$FAKE/security.log" | grep -c KEY-canary)" = KEY-canary:0 ]
reset_worker; script prepare "$LOCKED"; mount_states locked; release no-key; run -- true
expect "钥匙取不到：任务没开始，75（rc=${rc} ${err}）" [ "$rc:$(count "$err" "Mac 钥匙串里取不到")" = 75:1 ]
reset_worker; script prepare "$LOCKED"; mount_states locked; run -- true
expect "钥匙不对、解不开：任务没开始，75（rc=${rc} ${err}）" [ "$rc:$(count "$err" "加密盘解锁失败")" = 75:1 ]
reset_worker; script prepare "$LOCKED"; mount_states locked; release key-prompt; TWEAK='UNLOCK_TIMEOUT_SEC = 0.5' TOOL=quick run -- true
expect "钥匙串弹窗没人点：到点放弃，任务没开始，75（rc=${rc} ${err}）" [ "$rc:$(count "$err" "可能在等人点允许")" = 75:1 ]
reset_worker; mount_states locked unlocked; got=$(tool unlock 2>&1); rc=$?
expect "unlock（rc=${rc} ${got}）" [ "$rc:$got" = "0:已解锁，/work 可用" ]
got=$(tool unlock 2>&1); rc=$?
expect "本来就开着就不再取钥匙（rc=${rc} ${got}）" [ "$rc:$got:$(count "$(cat "$FAKE/argv.log")" "cryptsetup open")" = "0:本来就是解锁状态:1" ]
mount_states missing; got=$(tool unlock 2>&1); rc=$?
expect "加密盘本身不对：说清楚，也不去取钥匙（rc=${rc} ${got}）" [ "$rc:$(count "$got" "解不开：missing"):$(count "$(cat "$FAKE/argv.log")" "cryptsetup open")" = 75:1:1 ]
script lock '{"reply": {"error": "有任务在跑，没有上锁：x", "kind": "busy"}}'; got=$(tool lock 2>&1); rc=$?
expect "有任务在跑时 lock 拒绝，退 75（rc=${rc} ${got}）" [ "$rc:$(count "$got" "有任务在跑")" = 75:1 ]
script lock '{"reply": {"ok": {"already": false}}}'; got=$(tool lock 2>&1); rc=$?
expect "lock（rc=${rc} ${got}）" [ "$rc:$got" = 0:已上锁 ]

# ── 12. 推送断线、提交断线：撤得干净才能说没开始 ──
reset_worker; script push '{"drop": "down"}'; run -- true
expect "推代码时断线，之后也连不上：75（rc=${rc} ${err}）" [ "$rc:$(count "$err" "连不上工作机")" = 75:1 ]
reset_worker; script push "$DROP" '{}'; run -- true
expect "推代码时断了一下：说一声，再推一次就成（rc=${rc} ${err}）" [ "$rc:$out:$(count "$err" "再推一次"):$(times_asked push)" = 0:hello:1:2 ]
reset_worker; script push "$DROP"; run -- true
expect "连得上但就是推不过去：125，并带上 git 的原话（rc=${rc} ${err}）" [ "$rc:$(count "$err" "git push 失败")" = 125:1 ]
expect "推送没成就不提交" [ "$(was_asked push && times_asked submit)" = 0 ]

here() { ls "$WORKER_RUN_CACHE" | grep -c '^[0-9]'; }       # 本机有几个任务目录
for mode in "" --detach; do
  what="提交时断线${mode:+（--detach）}"
  reset_worker; script submit "$DROP"; before=$(here); run $mode -- true
  expect "${what}，撤回成功：没有开始，75（rc=${rc} ${out} ${err}）" [ "$rc:$out" = 75: ]
  expect "${what}：撤的就是这个任务，而且说了起来了就别杀；本机不留它的目录" [ "$(request withdraw '[r["id"], r["keep_started"]]'):$(here)" = "['$(this_job)', True]:$before" ]
  reset_worker; script submit "$DROP"; script withdraw "$FAILED"; run $mode -- true
  expect "${what}，撤回也没成：可能已经起来了，125（rc=${rc} ${err}）" [ "$rc:$(count "$err" "不确定任务有没有起来")" = 125:1 ]
  expect "${what}：说了怎么 attach，记录也还在（${err}）" [ "$(count "$err" "attach $(this_job)"):$(ls "$WORKER_RUN_CACHE/$(this_job)")" = 1:job.json ]
done
STARTED='{"reply": {"ok": {"is_started": true}}}'
reset_worker; script submit "$DROP"; script withdraw "$STARTED"; script follow "{\"log\": \"hello\\n\", \"reply\": $(ended 6)}"; run -- true
expect "提交时断线、其实起来了：接着跟到结束（rc=${rc} ${out} ${err}）" [ "$rc:$out:$(count "$err" "任务已经起来了")" = 6:hello:1 ]
reset_worker; script submit "$DROP"; script withdraw "$STARTED"; run --detach -- true
expect "提交时断线、其实起来了（--detach）：照常给出任务号（rc=${rc} ${out}）" [ "$rc:$out" = "0:$(this_job)" ]
reset_worker; script submit "$DROP"; script withdraw "$DROP" "$WITHDRAWN"; TOOL=quick run -- true
expect "撤回第一次也断线，再试就成了：75（rc=${rc}）" [ "$rc:$(times_asked withdraw)" = 75:2 ]
reset_worker; script submit '{"drop": "down"}'; TWEAK='WITHDRAW_SEC = 0.5' TOOL=quick run -- true
expect "提交断线后一直联系不上：不知道起没起来，125（rc=${rc} ${err}）" [ "$rc:$(count "$err" "不确定任务有没有起来")" = 125:1 ]
reset_worker; script submit "$DROP"; script withdraw "$LOCKED"; run -- true
expect "提交断线后发现上着锁：不可能有任务，75（rc=${rc}）" [ "$rc" = 75 ]
reset_worker; script submit "$FAILED"; run -- true
expect "那边起任务时出错：125，也撤（rc=${rc} ${err}）" [ "$rc:$(count "$err" "那边出错了"):$(times_asked withdraw)" = 125:1:1 ]
reset_worker; script submit '{"garbage": "Welcome to the worker"}'; run -- true
expect "提交的回复读不懂：不知道起没起来，也撤，125（rc=${rc} ${err}）" [ "$rc:$(count "$err" "Welcome to the worker"):$(times_asked withdraw)" = 125:1:1 ]

# ── 13. 起来之后出的任何事都不能说「没有开始」 ──
reset_worker; script follow "$MISSING"; run -- true
expect "起来之后任务不见了：125（rc=${rc} ${err}）" [ "$rc:$(count "$err" "工作机上没有任务")" = 125:1 ]
script follow '{"reply": {"ok": {"state": "lost", "reason": "lost"}}}'; run -- true
expect "任务中断、没有退出码：125（rc=${rc} ${err}）" [ "$rc:$(count "$err" "中断了，没有退出码")" = 125:1 ]
script follow '{"log": "x", "drop": "down"}'; TWEAK='RECONNECT_MAX_SEC = 0.5' TOOL=quick run -- true
expect "起来之后一直连不上：125，绝不能是 75（rc=${rc}）" [ "$rc" = 125 ]
expect "并告诉怎么接着看（${err}）" has "$err" "连上之后 python3 $SCRIPTS/worker_run.py attach $(this_job)"
reset_worker; script follow "$LOCKED"; mount_states locked; release no-key; run -- true
expect "起来之后上了锁又解不开：125（rc=${rc} ${err}）" [ "$rc:$(count "$err" "Mac 钥匙串里取不到"):$(count "$err" "任务可能还在跑")" = 125:1:1 ]
reset_worker; script pull '{"drop": "down"}'; run -- sh -c 'gen > made.txt'
expect "跑完了、取结果时断线：125（rc=${rc} ${err}）" [ "$rc:$(count "$err" "跑完了，退出码 0")" = 125:1 ]

# ── 14. 跟随：断线续上，两路日志不掺 ──
reset_worker
script follow '{"prepare": "step 1\n", "is_preparing": true, "drop": "once"}' '{"prepare": "step 1\nstep 2\n", "log": "part1\npar", "drop": "once"}' \
  "{\"prepare\": \"step 1\\nstep 2\\n\", \"log\": \"part1\\npart2\\n\", \"reply\": $(ended 4)}"
TOOL=quick run -- true
expect "准备时、跑的时候各断一次线：从断点续上，不重不漏，退出码对（rc=${rc} ${out}）" [ "$rc:$out" = $'4:part1\npart2' ]
expect "准备日志走标准错误，也不重不漏（${err}）" [ "$(grep '^step' <<< "$err")" = $'step 1\nstep 2' ]
kept="$WORKER_RUN_CACHE/$(this_job)"
expect "两份日志都存在本机，没有混进分隔符" [ "$(cat "$kept/prepare.log")|$(tr '\0' '@' < "$kept/output.log")" = $'step 1\nstep 2|part1\npart2' ]
reset_worker; script follow '{"log": "1\n", "drop": "once"}' '{"log": "1\n2\n", "drop": "once"}' '{"log": "1\n2\n3\n", "drop": "once"}' '{"log": "1\n2\n3\n4\n", "drop": "once"}' "{\"log\": \"1\\n2\\n3\\n4\\n\", \"reply\": $(ended 4)}"
TWEAK='POLL_SEC = 0.3; RECONNECT_MAX_SEC = 0.8' TOOL=quick run -- true
expect "网络时好时坏、每次都接上过：不算一直连不上，跟得到结束（rc=${rc} ${out}）" [ "$rc:$out" = $'4:1\n2\n3\n4' ]
reset_worker; script follow '{"prepare": "step 1\n", "is_preparing": true, "drop": "once"}' '{"prepare": "step 1\nstep 2\n", "is_preparing": true, "hold": "go", "drop": "once"}' "{\"reply\": $(ended 4)}"
(cd "$REPO" && TWEAK='RECONNECT_MAX_SEC = 0.5' quick run -- true > /dev/null 2> "$T/bg.err") & bg=$!
wait_until grep -q "step 2" "$T/bg.err"; sleep 0.6; release go; reap "$bg"
expect "准备阶段隔了很久的两次断线，也不算一直连不上（rc=${rc} $(cat "$T/bg.err")）" [ "$rc" = 4 ]
reset_worker; script follow '{"is_preparing": true, "drop": "once"}' '{"is_preparing": true, "hold": "go", "drop": "once"}' "{\"reply\": $(ended 4)}"
(cd "$REPO" && TWEAK='RECONNECT_MAX_SEC = 0.5; STEADY_SEC = 0.5' quick run -- true > /dev/null 2> "$T/bg.err") & bg=$!
followed_twice() { [ "$(times_asked follow)" -ge 2 ]; }
wait_until followed_twice; sleep 0.7; release go; reap "$bg"
expect "其间一个字都没打、但连接撑住了很久，也算连上过（rc=${rc} $(cat "$T/bg.err")）" [ "$rc" = 4 ]
reset_worker; script follow '{"is_preparing": true, "drop": "once"}'
(cd "$REPO" && TWEAK='RECONNECT_MAX_SEC = 0.5' quick run -- true > /dev/null 2> "$T/bg.err") & bg=$!; reap "$bg"
expect "每次都连得上、却什么都收不到：到点就放弃，不会没完没了地重连（rc=${rc} $(tail -1 "$T/bg.err")）" [ "$rc" = 125 ]
reset_worker; script follow "{\"prepare\": \"p\\n\", \"log\": \"a\\u0000b\\u0000c\\n\", \"reply\": $(ended 0)}"
(cd "$REPO" && tool run -- true) > "$T/raw.out" 2> /dev/null
expect "任务自己输出的 NUL 原样保留，不当成分隔符" [ "$(tr '\0' '@' < "$T/raw.out")" = a@b@c ]

reset_worker; script follow "{\"log\": \"tick\\n\", \"hold\": \"go\", \"then\": \"tock\\n\", \"reply\": $(ended 6)}"
launch bg run -- true
expect "日志在任务结束之前就回来" wait_until grep -q tick "$T/bg.out"
job=$(this_job)
script status "{\"reply\": {\"ok\": {\"error\": null, \"vault\": \"unlocked\", \"cores\": 16, \"cpu_percent\": 1.5, \"memory\": null, \"gpu\": null, \"disk\": null, \"tasks\": [{\"id\": \"$job\"}]}}}"
client() { tool status --json | "$PY" -c 'import json, sys; print(json.load(sys.stdin)["tasks"][0]["client_pid"])'; }
expect "status 给出正在跟随的进程" [ "$(client)" = "$bg" ]
"$PY" "$SCRIPTS/worker_run.py" logs "$job" > "$T/logs.out" 2> "$T/logs.err" &
logs=$!
expect "logs 打印到此刻为止就返回，不会一直跟着在跑的任务" wait_until is_gone "$logs"
reap "$logs"
expect "logs 的内容和退出码（rc=${rc} $(cat "$T/logs.out" "$T/logs.err")）" [ "$rc:$(cat "$T/logs.out")" = 0:tick ]
kill -TERM "$bg"; reap "$bg"
expect "SIGTERM：退 143（rc=${rc}）" [ "$rc" = 143 ]
expect "说清任务不受影响、怎么接着看和取消" [ "$(grep -c "任务不受影响.*attach $job.*cancel" "$T/bg.err")" = 1 ]
expect "停止跟随没有去取消、撤回或清理任务" [ "$(times_asked cancel):$(times_asked withdraw):$(times_asked discard)" = 0:0:0 ]
expect "跟随者走了，client_pid 回到 null" [ "$(client)" = None ]
launch bg run -- true; wait_until grep -q tick "$T/bg.out"; kill -INT "$bg"; reap "$bg"
expect "SIGINT：退 130（rc=${rc}）" [ "$rc" = 130 ]
launch bg attach "$job"; wait_until grep -q tick "$T/bg.out"
expect "attach 之后 client_pid 换成新的" [ "$(client)" = "$bg" ]
kill -9 "$bg"; reap "$bg"
expect "跟随者被 kill -9 也不会留下旧 pid" [ "$(client)" = None ]
release go
attach "$job"
expect "attach 拿到退出码和日志（rc=${rc} ${out}）" [ "$rc:$out" = $'6:tick\ntock' ]
release down
attach "$job"
expect "收过尾的任务再 attach，离线也能拿到（rc=${rc} ${out}）" [ "$rc:$out" = $'6:tick\ntock' ]
got=$(tool logs "$job" 2> /dev/null); rc=$?
expect "收过尾的 logs 也不用连工作机（rc=${rc} ${got}）" [ "$rc:$got" = $'0:tick\ntock' ]
rm "$FAKE/down"; script follow "$MISSING"
attach "$job" --pull out
expect "工作机上已清掉的任务再要结果：125，本机日志还在（rc=${rc}）" [ "$rc:$(cat "$WORKER_RUN_CACHE/$job/output.log")" = $'125:tick\ntock' ]
attach 20200101-000000-abcd
expect "不是这台 Mac 发起的任务：125 并说明（rc=${rc} ${err}）" [ "$rc:$(count "$err" "没有任务 20200101-000000-abcd 的记录")" = 125:1 ]
reset_worker; run --detach -- true
expect "--detach：标准输出只有任务号，不跟随（${out}）" [ "$rc:$out:$(times_asked follow)" = "0:$(this_job):0" ]
script follow "$MISSING"; got=$(tool logs "$out" 2>&1); rc=$?
expect "没收过尾、工作机上又没有了的任务，logs 退 125 并说明（rc=${rc} ${got}）" [ "$rc:$(count "$got" "工作机上没有任务 $out")" = 125:1 ]
reset_worker; (cd "$REPO" && tool run --detach -- true 2> "$T/err"; echo $? > "$T/rc") | true
expect "--detach 时没人读标准输出：没人知道任务号，撤掉（rc=$(cat "$T/rc")）" [ "$(cat "$T/rc"):$(request withdraw 'r["id"]')" = "141:$(this_job)" ]
reset_worker; script follow "{\"log\": \"tick\\n\", \"hold\": \"go\", \"then\": \"tock\\n\", \"reply\": $(ended 0)}"
( (cd "$REPO" && tool run -- true 2> "$T/err"; echo $? > "$T/rc") | { head -1; exec < /dev/null; : > "$T/reader-left"; } > /dev/null ) & bg=$!
wait_until test -e "$T/reader-left"; release go; reap "$bg"
expect "跟随时读输出的一方先走了（| head）：退 141，任务不受影响（rc=$(cat "$T/rc") $(cat "$T/err")）" \
  [ "$(cat "$T/rc"):$(grep -c "任务不受影响" "$T/err"):$(times_asked withdraw):$(times_asked cancel):$(times_asked discard)" = 141:1:0:0:0 ]

# ── 15. 几个进程同时跟随 ──
reset_worker; echo old > "$REPO/run.log"
script follow "{\"log\": \"tick\\n\", \"hold\": \"go\", \"reply\": $(ended 4)}"
script pull "{\"hold\": \"go-pull\", \"files\": {\"$REPO/run.log\": \"new\\n\"}}"
launch first run -- sh -c 'gen >> run.log'; first=$bg
wait_until grep -q tick "$T/first.out"
launch second attach "$(this_job)"; second=$bg
wait_until grep -q tick "$T/second.out"
release go; wait_until was_asked pull; sleep 1; release go-pull         # 先到的正在取结果时，后到的也跟完了
reap "$first"; codes=$rc; reap "$second"; codes="$codes $rc"
expect "两个跟随者一起跟到结束：退出码一样，都是任务的（${codes} $(cat "$T/second.err")）" [ "$codes" = "4 4" ]
expect "两边的日志都是完整的一份" [ "$(cat "$T/first.out")|$(cat "$T/second.out")" = "tick|tick" ]
expect "结果只取一遍，>> 没有接两遍（$(cat "$REPO/run.log")）" [ "$(times_asked pull):$(cat "$REPO/run.log")" = $'1:old\nnew' ]

reset_worker
script follow "{\"log\": \"part1\\n\", \"hold\": \"go\", \"then\": \"part2\\n\", \"reply\": $(ended 7)}" '{"log": "part1\n", "hold": "go-late", "drop": "once"}' "$MISSING"
launch first run -- true; first=$bg
wait_until grep -q part1 "$T/first.out"
job=$(this_job)
(quick attach "$job" > "$T/late.out" 2> "$T/late.err") & late=$!
wait_until grep -q part1 "$T/late.out"
release go; reap "$first"; codes=$rc
release go-late; reap "$late"; codes="$codes $rc"
expect "先到的收了尾、现场也清了，后到的照它的结论返回（${codes} $(cat "$T/late.err")）" [ "$codes" = "7 7" ]
expect "后到的把没看到的日志也打全（$(cat "$T/late.out")）" [ "$(cat "$T/late.out")" = $'part1\npart2' ]
expect "本机存的日志没被后到的那半份换掉" [ "$(cat "$WORKER_RUN_CACHE/$job/output.log")" = $'part1\npart2' ]

# ── 16. 取回 ──
reset_worker; mkdir -p "$T/results"; echo old > "$REPO/run.log"
script pull "{\"files\": {\"$REPO/to.txt\": \"R\\n\", \"$T/results/junit.xml\": \"J\\n\", \"$REPO/built\": {\"text\": \"B\\n\", \"mode\": 493}, \"$REPO/run.log\": \"new\\n\", \"$REPO/a.txt\": {\"text\": \"stale\\n\", \"is_old\": true}}}"
echo edited-meanwhile > "$REPO/a.txt"
run -- sh -c "cc -o built x.c > to.txt; pytest --junitxml=$T/results/junit.xml | tee -a run.log; sort -o a.txt a.txt"
expect "命令里写明的输出都放回原处：重定向、--junitxml、-o（rc=${rc} ${err}）" [ "$rc:$(cat "$REPO/to.txt" "$T/results/junit.xml" "$REPO/built" | tr '\n' ' ')" = "0:R J B " ]
expect "tee -a 接在本机原有内容后面（$(cat "$REPO/run.log")）" [ "$(cat "$REPO/run.log")" = $'old\nnew' ]
expect "可执行位跟着回来" [ -x "$REPO/built" -a ! -x "$REPO/to.txt" ]
expect "任务没写过的不取回来，本机这期间改的还在" [ "$(cat "$REPO/a.txt")" = edited-meanwhile ]
expect "输出要落的仓外目录，那边先建好（$(request submit 'p["folders"]')）" has "$(request submit 'p["folders"]')" "'$T/results'"
expect "取回以 job 身份读，不是登录的用户或 root" [ "$(request pull 'r["as_user"]'):$(request submit 'repr(r["as_user"])')" = "job:''" ]
expect "都取回来了，现场就清掉" [ "$(times_asked discard)" = 1 ]
git -C "$REPO" checkout -q a.txt; rm "$REPO"/{to.txt,built,run.log}
reset_worker; script pull "{\"files\": {\"$REPO/a.txt\": \"a\\nmore\\n\"}}"
run -- sh -c 'echo more >> a.txt'
expect ">> 到送过去的文件：那边已经是接好的整份，直接换掉（$(cat "$REPO/a.txt")）" [ "$(cat "$REPO/a.txt")" = $'a\nmore' ]
git -C "$REPO" checkout -q a.txt
reset_worker; script pull "{\"files\": {\"$REPO/late.txt\": \"L\\n\"}}"
run --detach -- sh -c 'gen > late.txt'; attach "$out"
expect "--detach 的任务，结果在 attach 时放回原处（rc=${rc} ${err}）" [ "$rc:$(cat "$REPO/late.txt")" = 0:L ]
rm "$REPO/late.txt"
reset_worker; script pull "$DROP" "{\"files\": {\"$REPO/to.txt\": \"R\\n\", \"$REPO/more.txt\": \"M\\n\"}}"
run -- sh -c 'gen > to.txt'; codes=$rc; attach "$(this_job)" --pull "$REPO/more.txt"; codes="$codes $rc"
expect "上次取结果时断了线，这次点名要别的：上次没取成的也一起取回来（${codes} ${err}）" [ "$codes:$(cat "$REPO/to.txt" "$REPO/more.txt" | tr '\n' ' ')" = "125 0:R M " ]
rm "$REPO/to.txt" "$REPO/more.txt"
reset_worker; script pull "{\"files\": {\"$REPO/to.txt\": \"R\\n\"}}"
TWEAK='write_text = Path.write_text
def checked(path, *rest, **options):
    assert not path.exists(), f"{path.name} 是当场截断的，这时来读它的进程会读到空的"
    return write_text(path, *rest, **options)
Path.write_text = checked' TOOL=quick run -- sh -c 'gen > to.txt'
expect "本机的任务记录是写好再换上去的（rc=${rc} ${err}）" [ "$rc:$(cat "$REPO/to.txt")" = 0:R ]
rm "$REPO/to.txt"
reset_worker; script pull "{\"files\": {\"$REPO/out/to.txt\": \"R\\n\"}}"
run --pull "$REPO/out" -- sh -c 'gen > out/to.txt'
expect "点名的目录里就有命令写的那个文件：只取一遍（rc=${rc} ${err}）" [ "$rc:$(cat "$REPO/out/to.txt"):$(request pull 'len(r["items"])')" = 0:R:1 ]
rm -r "$REPO/out"; echo old > "$REPO/run.log"
for named in "$REPO/run.log" "$REPO"; do
  reset_worker; run --pull "$named" -- sh -c 'gen >> run.log'
  expect "接着写的文件又被 --pull 盖住（${named#"$T"}）：说清楚，不派（rc=${rc} ${err}）" [ "$rc:$(count "$err" "本机原有的内容会被盖掉"):$(cat "$REPO/run.log"):$(times_asked submit)" = 125:1:old:0 ]
done
rm "$REPO/run.log"
rejects "两样结果会落到同一个文件" run --pull "$REPO/a/report.json" --pull "$REPO/b/report.json" --pull-to "$T/both" -- true

mkdir "$REPO/sub"; reset_worker
script pull "{\"files\": {\"$REPO/sub/out/x.txt\": {\"text\": \"X\\n\", \"is_old\": true}, \"$T/results/abs.txt\": \"A\\n\"}}"
run_in "$REPO/sub" --pull out --pull "$T/results/abs.txt" -- true
kept="$WORKER_RUN_CACHE/$(this_job)"
expect "--pull 相对路径从当前目录算，放进任务目录；早就有的也取（rc=${rc} ${err}）" [ "$rc:$(cat "$kept/pull/out/x.txt")" = 0:X ]
expect "--pull 绝对路径放回原处" [ "$(cat "$T/results/abs.txt")" = A ]
run_in "$REPO/sub" --pull out --pull "$T/results/abs.txt" --pull-to "$T/pulled" -- true
expect "--pull-to 都放进这个目录（rc=${rc} ${err}）" [ "$rc:$(cat "$T/pulled/out/x.txt" "$T/pulled/abs.txt" | tr '\n' ' ')" = "0:X A " ]
reset_worker; script pull "{\"files\": {\"$REPO/here.txt\": \"H\\n\"}}"
run --pull here.txt --pull nope.txt --pull-to "$T/pulled" -- true
expect "有一样没取到：任务成功也退 125，点名缺的，现场留着（rc=${rc} ${err}）" [ "$rc:$(count "$err" "工作机上没有这些路径：$REPO/nope.txt"):$(times_asked discard)" = 125:1:0 ]
expect "取得到的照样落地" [ "$(cat "$T/pulled/here.txt")" = H ]
reset_worker; echo old > "$REPO/run.log"; script pull "{\"files\": {\"$REPO/run.log\": \"new\\n\"}}"
run --pull nope.txt -- sh -c 'gen >> run.log'; codes=$rc; attach "$(this_job)"; codes="$codes $rc"
expect "没取全，再 attach：缺的已经说过，返回任务的退出码；落了地的不再取，>> 没有接两遍（${codes} $(cat "$REPO/run.log")）" [ "$codes:$(cat "$REPO/run.log")" = $'125 0:old\nnew' ]
rm "$REPO/run.log"
reset_worker; script follow "{\"reply\": $(ended 3)}"; run --pull nope.txt -- true
expect "任务失败、结果也没取到：还是任务的退出码（rc=${rc}）" [ "$rc" = 3 ]
reset_worker; run --pull-to "$T/gitconfig" --pull here.txt -- true; script pull "{\"files\": {\"$REPO/here.txt\": \"H\\n\"}}"
run --pull-to "$T/gitconfig" --pull here.txt -- true
expect "没料到的异常（取回目录是个文件）退 125，不冒充任务的 1（rc=${rc} ${err}）" [ "$rc:$(count "$err" Traceback)" = 125:1 ]

# ── 17. 取回：归档是工作机给的，不能信 ──
hostile() {  # hostile <成员 JSON 数组> <run 的参数…>
  reset_worker; script pull "{\"members\": $1}"; run "${@:2}" -- true
}
mkdir -p "$T/outside"; ln -s .git "$REPO/alias"; ln -s "$T/outside" "$REPO/away"; before=$(git -C "$REPO" config --list --local)
hostile '[["0/ok.txt", "file", "ok"], ["0/.git/hooks/evil1", "file", "x"], ["0/.GIT/hooks/evil2", "file", "x"], ["0/sub/.Git/evil3", "file", "x"], ["0/alias/hooks/evil4", "file", "x"], ["0/away/evil5", "file", "x"], ["0/.git/config", "file", "[core]\n sshCommand = evil\n"]]' --pull "$REPO"
expect "反证：同一个归档里正常的文件落了地（rc=${rc} ${err}）" [ "$rc:$(cat "$REPO/ok.txt")" = 0:ok ]
expect ".git 里的不落地：换大小写、经本机符号链接绕进去也不行（$(find "$REPO/" "$T/outside" -name 'evil*')）" [ -z "$(find "$REPO/" "$T/outside" -name 'evil*')" ]
expect "仓的配置没被换掉" [ -n "$before" -a "$before" = "$(git -C "$REPO" config --list --local)" ]
expect "跳过了几个说清楚，现场留着（${err}）" [ "$(count "$err" "取回时跳过 6 个"):$(times_asked discard)" = 1:0 ]
reset_worker; script pull '{"members": [["0", "file", "x"]]}'; run -- sh -c 'cc -o alias/hooks/evil6 x.c'
expect "输出位置本身经链接指进 .git，也不落地（rc=${rc} ${err}）" [ "$(count "$err" "取回时跳过 1 个"):$(ls "$REPO/.git/hooks" | grep -c evil)" = 1:0 ]
rm "$REPO"/{alias,away,ok.txt}
hostile '[["0/a.txt", "file", "A"], ["0/link", "link", "/etc/passwd"], ["0/hard", "hardlink", "0/a.txt"], ["0/pipe", "fifo", ""]]' --pull out --pull-to "$T/kinds"
expect "符号链接、硬链接、管道不落地，普通文件照收（$(ls "$T/kinds/out")）" [ "$(ls "$T/kinds/out"):$(count "$err" "取回时跳过 3 个")" = a.txt:1 ]
hostile "[[\"0/d\", \"link\", \"$T/outside\"], [\"0/d/escaped\", \"file\", \"x\"]]" --pull out --pull-to "$T/through"
expect "先放一个链接再从它底下写出去，不成立（$(ls "$T/outside")）" [ "$(cat "$T/through/out/d/escaped"):$(ls "$T/outside")" = x: ]
for escape in "0/../../escaped" "$T/escaped" "../escaped" "1/escaped" "x/escaped" "²/escaped" "."; do
  hostile "[[\"$escape\", \"file\", \"x\"]]" --pull out --pull-to "$T/kinds"
  expect "归档里的名字越界（${escape#"$T"}）就停（rc=${rc} ${err}）" [ "$rc:$(count "$err" "越界路径，已停止"):$(find "$T" -name escaped ! -path '*/through/*' | wc -l | tr -d ' ')" = 125:1:0 ]
done
hostile '[["0/small", "file", 1000], ["0/bomb", "file", 3000000]]' --pull out --pull-to "$T/bomb" --pull-max-mb 1
expect "解开后超过上限就停，超的那个不落地（rc=${rc} ${err}）" [ "$rc:$(count "$err" "超过上限 1M，已停止"):$(ls "$T/bomb/out")" = 125:1:small ]
attach "$(this_job)" --pull-max-mb 10
expect "调大上限再 attach 就取得回来（rc=${rc} ${err}）" [ "$rc:$(wc -c < "$T/bomb/out/bomb" | tr -d ' '):$(request pull 'r["max_bytes"]')" = 0:3000000:10485760 ]
expect "收了尾，再 attach 不会重取" [ "$(attach "$(this_job)"; echo "$rc"):$(times_asked pull)" = 0:2 ]

# ── 18. 任务留下的、没取回的文件 ──
reset_worker; script follow "{\"reply\": $(ended 0 exited '{"count": 3, "bytes": 9, "names": ["build/a", "build/b", "report\u001b[31m.html"]}')}"
run -- true
expect "没取回的列出来，文件名里的控制字符换掉（${err}）" [ "$(count "$err" "还没取回的：build/（2 个）、report?[31m.html。现场留着"):$(count "$err" $'\033')" = 1:0 ]
expect "说了怎么取（${err}）" has "$err" "attach $(this_job) --pull $REPO/build"
expect "现场不清（rc=${rc}）" [ "$rc:$(times_asked discard)" = 0:0 ]
script pull "{\"files\": {\"$REPO/build/a\": \"A\", \"$REPO/build/b\": \"B\"}}"; attach "$(this_job)" --pull "$REPO/build"
expect "从留着的现场再取一次，取过的不再列（rc=${rc} ${err}）" [ "$rc:$(cat "$REPO"/build/*):$(count "$err" "还没取回的：report")" = 0:AB:1 ]
rm -r "$REPO/build"
reset_worker; script follow "{\"reply\": $(ended 0 exited '{"count": 1, "bytes": 9, "names": ["made.txt"]}')}"; script pull "{\"files\": {\"$REPO/made.txt\": \"M\"}}"
run -- sh -c 'gen > made.txt'
expect "留下的都取回来了：不列，现场清掉（rc=${rc} ${err}）" [ "$rc:$(cat "$REPO/made.txt"):$(count "$err" "还没取回的"):$(times_asked discard)" = 0:M:0:1 ]
rm "$REPO/made.txt"
reset_worker; script follow "{\"reply\": $(ended 0 exited '{"count": 9, "bytes": 9, "names": ["made.txt"]}')}"; script pull "{\"files\": {\"$REPO/made.txt\": \"M\"}}"
run -- sh -c 'gen > made.txt'
expect "改过的太多、没记全：说一声，现场留着（rc=${rc} ${err}）" [ "$rc:$(count "$err" "改过 9 个文件，只记下了前 1 个"):$(times_asked discard)" = 0:1:0 ]
rm "$REPO/made.txt"
reset_worker; script follow "{\"reply\": $(ended 0 exited null)}"; run -- true
expect "没算出来改过什么：说一声，现场留着（rc=${rc} ${err}）" [ "$rc:$(count "$err" "没算出来任务改过哪些文件"):$(times_asked discard)" = 0:1:0 ]

# ── 19. --strict：看得出会不一样就不派 ──
strict_refuses() {  # strict_refuses <原因> [-C 目录] <run 的参数…>：带 --strict 退 125、点名原因、没连工作机；同样的命令不带就照跑，只提醒
  local reason="$1" from="$REPO"; shift
  [ "$1" = -C ] && { from="$2"; shift 2; }
  reset_worker; run_in "$from" --strict "$@"
  expect "--strict 拒绝「${reason}」，只有这一条理由（rc=${rc} ${err}）" [ "$rc:$(count "$err" "$reason"):$(grep -c '^  ' <<< "$err"):$(wc -l < "$FAKE/argv.log" | tr -d ' ')" = 125:1:1:0 ]
  run_in "$from" "$@"
  expect "不带 --strict 照跑，只提醒「${reason}」（rc=${rc} ${err}）" [ "$rc:$(grep "注意：" <<< "$err" | grep -cF -- "$reason")" = 0:1 ]
}
mkdir -p "$T/no-python" "$FAR/venv/bin" "$T/crowded"; touch "$T/no-python/pyvenv.cfg" "$FAR/venv/pyvenv.cfg" "$FAR/thing.txt" "$T/crowded/x"; echo TOPSECRET > "$T/keys/id_rsa"
MAC_ONLY=1 strict_refuses "Mac 的环境变量 MAC_ONLY" -- sh -c 'echo $MAC_ONLY'
strict_refuses "$FAR/venv 不在家目录或 /private/tmp 下" -- "$FAR/venv/bin/python" tool.py
strict_refuses "$T/no-python 自己的 Python 跑不起来" -- "$T/no-python/bin/python" tool.py
strict_refuses "命令点名的 data.db 没有送过去" -- cat data.db
strict_refuses '里有展不开的变量，结果取不回来' -- sh -c "gen > $T/results/\$STAMP.txt"
strict_refuses "$FAR/thing.txt 只在 Mac 上有" -- cat "$FAR/thing.txt"
strict_refuses "$T/keys/id_rsa 名字像密钥，不送" -- cat "$T/keys/id_rsa"
strict_refuses "仓外的文件 $T/tools/raw.bin 没有送过去" -- cat "$T/tools/raw.bin"
strict_refuses "仓外的目录 $T/crowded 没有送过去" -- ls "$T/crowded"
strict_refuses "当前目录 /usr 在工作机上没有" -C /usr --repo "$REPO" -- true
strict_refuses "参数里有单独的 -" -- cat -
git init -q -b main "$T/pointers" && echo '*.psd filter=lfs' > "$T/pointers/.gitattributes" && echo pointer > "$T/pointers/x.psd" && git -C "$T/pointers" add -A
git -C "$T/pointers" update-index --add --cacheinfo "160000,$HEAD_SHA,module" && git -C "$T/pointers" commit -qm init
strict_refuses "1 个 LFS 文件、1 个子模块" -C "$T/pointers" -- true
reset_worker; run --strict --mem 17G -- true
expect "--strict 时超过预算是 125：75 会让调用方以为等等就行（rc=${rc}）" [ "$rc:$(count "$err" "超过工作机的内存预算")" = 125:1 ]
strict_allows() { reset_worker; run --strict "$@"; expect "--strict 放行：${*}（rc=${rc} ${err}）" [ "$rc:$out" = 0:hello ]; }
strict_allows -- true
strict_allows -- sh -c 'cat a.txt tool.py > out.txt 2>&1 && echo "$HOME $PWD" | tee -a run.log'
strict_allows -- cat "$T/tools/probe.py" /etc/hosts
strict_allows --send data.db --env MAC_ONLY=1 -- sh -c 'cat data.db; echo $MAC_ONLY'

# ── 20. 打断 ──
no_scratch() { [ -z "$(ls "$TMPDIR" | grep worker-run-)" ]; }
reset_worker; script submit '{"reply": {"ok": {"refused": "内存预算 16G"}}}'; before=$(here)
launch bg run -- true; wait_until was_asked submit; kill -TERM "$bg"; reap "$bg"
expect "等准入时 SIGTERM：退 143（rc=${rc}）" [ "$rc" = 143 ]
expect "撤回的就是这个任务，刚好起来了也要停掉；本机不留它的目录" [ "$(request withdraw '[r["id"], r["keep_started"]]'):$(here)" = "['$(this_job)', False]:$before" ]
orphan() {  # orphan <run 的参数…>：由一个 bash 起工具，好把它的父进程 kill -9。父进程号进 bg，工具的进程号在 child.pid 里
  (cd "$REPO" && exec bash -c '"$@" & echo $! > "$0"; wait' "$T/child.pid" "$PY" "$SCRIPTS/worker_run.py" run "$@") > "$T/bg.out" 2> "$T/bg.err" &
  bg=$!
}
reset_worker; script submit '{"reply": {"ok": {"refused": "内存预算 16G"}}}'
orphan --strict -- true; wait_until was_asked submit; kill -9 "$bg"; reap "$bg"
expect "--strict 等准入时，调用者被 kill -9：自己撤回并退出" wait_until is_gone "$(cat "$T/child.pid")"
expect "撤回的就是这个任务，本机也不留它的目录" [ "$(request withdraw 'r["id"]'):$(here)" = "$(this_job):$before" ]
for how in TERM 9; do
  reset_worker; script follow "{\"log\": \"tick\\n\", \"hold\": \"go\", \"reply\": $(ended 0)}"
  orphan --cancel-on-interrupt -- true; wait_until grep -q tick "$T/bg.out"; child=$(cat "$T/child.pid")
  if [ "$how" = 9 ]; then kill -9 "$bg"; else kill -TERM "$child"; fi
  reap "$bg"; wait_until is_gone "$child"
  expect "--cancel-on-interrupt：$([ "$how" = 9 ] && echo 调用者被 kill -9 || echo SIGTERM) 时顺手取消（$(cat "$T/bg.err")）" [ "$(request cancel 'r["id"]')" = "$(this_job)" ]
done

mkdir "$T/own" && cp "$SCRIPTS"/worker_run*.py "$T/own/"
reset_worker; script submit '{"reply": {"ok": {"refused": "内存预算 16G"}}}'
(SCRIPTS="$T/own" quick run --repo "$REPO" -- true > /dev/null 2>&1) & bg=$!
wait_until was_asked submit; echo '# newer' >> "$T/own/worker_run_remote.py"; script submit '{"reply": {"ok": {"refused": null}}}'; reap "$bg"
expect "排队途中脚本被更新：同一个任务前后还是同一套（rc=${rc}）" [ "$rc:$(cmp "$FAKE/source" "$SCRIPTS/worker_run_remote.py" && echo same)" = 0:same ]

pushed() { git --git-dir="$BARE" for-each-ref --format='%(refname)' "refs/worker/jobs/**/code"; }
interrupt_push() {  # interrupt_push <run 的参数…>：代码传到一半时 SIGTERM
  rm -rf "${BARE:?}"; reset_worker; script push '{"hold": "go"}'
  echo "$RANDOM$RANDOM" > "$REPO/a.txt"
  launch bg run "$@" -- true; wait_until was_asked push
  scratch=$(ls -d "$TMPDIR"/worker-run-*); pusher=$(request push 'r["pid"]')
  kill -TERM "$bg"; reap "$bg"
}
interrupt_push --strict
expect "--strict 传代码时 SIGTERM：不等传完就退 143（rc=${rc} $(cat "$T/bg.err")）" [ "$rc:$(count "$(cat "$T/bg.err")" "代码在后台继续传完"):$(pushed)" = 143:1: ]
expect "后台的 git push 还在，临时目录留给它用" [ -d "$scratch" -a -z "$(is_gone "$pusher" && echo 没了)" ]
release go
expect "后台传完了" wait_until eval '[ -n "$(pushed)" ]'
expect "传过去的是完整的" [ "$(git --git-dir="$BARE" show "$(pushed):a.txt" 2>&1)" = "$(cat "$REPO/a.txt")" ]
expect "临时目录由它自己删掉" wait_until no_scratch
interrupt_push
expect "不带 --strict：退 143，推送也停掉（rc=${rc}）" wait_until is_gone "$pusher"
release go
expect "什么都没传过去，临时目录也没了（rc=${rc} $(pushed)）" [ "$rc:$(pushed):$(no_scratch && echo clean)" = 143::clean ]
git -C "$REPO" checkout -q a.txt

# ── 21. 沙箱里那一段真的认得这份计划：在本机跑一遍，/work 换成 $FAKE，检出和家目录挪到 $T/moved 下 ──
REPO="$T/demo"; reset_worker; run_in "$REPO/sub" --no-env --env "K=$EVIL" --setup 'echo from-setup > made-by-setup' -- sh -c 'pwd; echo "$K"; cat ../tracked.txt; echo more > ../made.txt' "$T/tools/probe.py"
mkdir -p "$T/moved/home"
request submit "json.dumps({**p, 'home': '$T/moved/home', **{name: p[name].replace('$T/', '$T/moved/') for name in ('checkout', 'cwd')}})" > "$FAKE/plan.json"
rm "$T/tools/probe.py"; : > "$FAKE/began"; : > "$FAKE/changes"; : > "$FAKE/prepare.log"
inside() {
  "$PY" -c 'import sys; sys.path.insert(0, sys.argv.pop(1))
import worker_run_inside as inside
inside.WORK = inside.Path(sys.argv.pop(1))
inside.main()' "$SCRIPTS" "$FAKE" "$@" 2>&1
}
moved() { git -C "$T/moved/demo" "$@"; }
got=$(inside); rc=$?
expect "主命令在同一个子目录里跑，变量逐字到达，看到的是没提交的改动（rc=${rc} ${got} $(cat "$FAKE/prepare.log")）" [ "$rc:$got" = "0:$T/moved/demo/sub"$'\n'"$EVIL"$'\nchanged' ]
expect "HEAD、分支、主干跟 Mac 一样" [ "$(moved rev-parse HEAD main origin/main origin/HEAD; moved symbolic-ref HEAD)" = "$(git -C "$REPO" rev-parse HEAD main origin/main origin/HEAD; git -C "$REPO" symbolic-ref HEAD)" ]
status=$(moved -c core.quotePath=false status --porcelain | LC_ALL=C sort | tr '\n' '|')
expect "没提交的改动在那边也是没提交（${status}）" [ "$status" = " D removed.txt| M staged.txt| M tracked.txt|?? \"re\\rturn.py\"|?? \"带空格 目录/\"|?? -rf.py|?? inner-link.py|?? made.txt|?? staged-new.txt|?? sub/made-by-setup|?? tool.sh|" ]
expect "仓外的脚本落在它原来的绝对路径，可执行" [ "$(cat "$T/tools/probe.py"):$([ -x "$T/tools/probe.py" ] && echo x)" = 'print("probe"):x' ]
expect "主命令开始的标记写了" [ -s "$FAKE/began" ]
inside changes
expect "收尾时算出任务改过的（$(cat "$FAKE/changes")）" [ "$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1]))["names"])' "$FAKE/changes")" = "['made.txt']" ]
expect "转义没漏：什么都没被执行" [ ! -e "$T/pwned" ]

# ── 22. status --json 的形状，和别的子命令 ──
REPO="$T/small"; reset_worker; release down
got=$(tool status --json); rc=$?
expect "不可达时 status --json 仍退 0（rc=${rc}）" [ "$rc" = 0 ]
expect "不可达时的字段（${got}）" "$PY" -c 'import json, sys
s = json.loads(sys.argv[1])
assert s.pop("reachable") is False and "连不上" in s.pop("error") and s.pop("tasks") == [] and s.pop("budget_bytes") == 16 * 1024 ** 3
assert set(s) == {"vault", "cores", "cpu_percent", "memory", "gpu", "disk"} and set(s.values()) == {None}' "$got"
tool status > /dev/null; rc=$?
expect "给人看的 status 不可达退 75（rc=${rc}）" [ "$rc" = 75 ]
rm "$FAKE/down"
script status '{"reply": {"ok": {"error": null, "vault": "unlocked", "cores": 16, "cpu_percent": 12.5, "memory": {"used_bytes": 2147483648, "total_bytes": 34359738368}, "gpu": null, "disk": {"free_bytes": 10737418240, "total_bytes": 21474836480}, "tasks": [{"id": "20261223-000000-0001", "label": "big one", "repo": "demo", "mem_limit_bytes": 3221225472, "gpu": true, "elapsed_sec": 3661}]}}}'
got=$(tool status); rc=$?
expect "给人看的 status：磁盘、内存、预算和每个任务（rc=${rc} ${got}）" [ "$rc:$got" = "0:加密盘：已解锁，/work 剩 10G
内存 2G / 32G · CPU 12.5%（16 线程）· 显存 读不到
在跑 1 个任务，占预算 3G / 16G
  20261223-000000-0001  [big one] demo  上限 3G  显卡  已跑 1:01:01" ]
script status '{"hold": "go-never"}'
got=$(TWEAK='assert STATUS_TIMEOUT_SEC <= 9; STATUS_TIMEOUT_SEC = 1' quick status --json); rc=$?
expect "连得上但不回话：到点就按不可达返回（rc=${rc} ${got}）" [ "$rc:$(grep -c '"reachable": false.*没有回应' <<< "$got")" = 0:1 ]
expect "超时只让旧连接退役，不掐断正在上面传东西的会话" [ "$(grep -c -- '-O stop' "$FAKE/argv.log"):$(grep -c -- '-O exit' "$FAKE/argv.log")" = 1:0 ]
expect "status 走自己的连接" has "$(tail -1 "$FAKE/argv.log")" "ControlPath=$WORKER_RUN_CACHE/st-%C"
script status '{"reply": {"error": "读不出来", "kind": "failed"}}'
got=$(tool status --json | "$PY" -c 'import json, sys; s = json.load(sys.stdin); print(s["reachable"], s["vault"], s["error"], s["memory"], s["tasks"])')
expect "连得上但读数失败（${got}）" [ "$got" = "True unknown 读不出来 None []" ]
script status '{"garbage": "Welcome to the worker"}'
got=$(tool status --json 2>&1); rc=$?
expect "工作机的回复读不懂：还是约定的形状，退 0（rc=${rc} ${got}）" [ "$rc:$(grep -c '^{"reachable": true, "error": "工作机的回复读不懂.*"tasks": \[\]}$' <<< "$got")" = 0:1 ]
script list "{\"reply\": {\"ok\": {\"jobs\": [$(for state in preparing running lost not_started broken; do printf '{"id": "20261223-000000-0001", "state": "%s", "mem_bytes": 1073741824, "repo": "demo", "label": "%s"}, ' $state $state; done; echo '{"id": "20261223-000000-0002", "state": "done", "exit_code": 3, "mem_bytes": 536870912, "repo": "demo", "label": "done"}')]}}}"
got=$(tool list); rc=$?
expect "list 每个任务一行，状态说人话（rc=${rc} ${got}）" [ "$rc:$(awk '{print $2}' <<< "$got" | paste -sd' ' -):$(count "$got" "退出 3")" = "0:准备中 在跑 中断 没开始 记录坏了 退出:1" ]
script gc '{"reply": {"ok": {"expired": ["20200101-000000-0001", "20200101-000000-0002"], "broken": ["20200101-000000-0003：读不出来"]}}}'
got=$(tool gc --days 3); rc=$?
expect "gc 按给的天数清，清掉的和清不掉的都列出来（rc=${rc} ${got}）" \
  [ "$rc:$(request gc 'r["days"]'):$(count "$got" "清掉 2 个任务：20200101-000000-0001 20200101-000000-0002"):$(count "$got" "没清掉  20200101-000000-0003")" = 0:3.0:1:1 ]
got=$(tool cancel 20200101-000000-abcd 2>&1); rc=$?
expect "cancel 停的是点名的那个（rc=${rc} ${got}）" [ "$rc:$(request cancel 'r["id"]')" = 0:20200101-000000-abcd ]
script cancel '{"reply": {"error": "这个任务没在跑", "kind": "failed"}}'; tool cancel 20200101-000000-abcd > /dev/null 2>&1; rc=$?
expect "cancel 一个没在跑的：125（rc=${rc}）" [ "$rc" = 125 ]
script bootstrap '{"log": "改动  软件包\n", "reply": {"ok": {}}}'; got=$(tool bootstrap 2>&1); rc=$?
expect "bootstrap 把源码送过去，进度原样打出来（rc=${rc} ${got}）" [ "$rc:$(count "$got" "改动  软件包"):$(request bootstrap "r['source'] == open('$SCRIPTS/worker_run_remote.py', encoding='utf-8').read()")" = 0:1:True ]

# ── 23. 上面所有用例都该守住的 ──
expect "ssh 都在自己的会话里：Ctrl-C 不会连带杀掉别的进程也在用的主连接（$(sort -u "$FAKE/same-session" 2> /dev/null | cut -c1-60)）" [ ! -e "$FAKE/same-session" ]
expect "连接都不在仓里起：变成主连接以后，工作目录会钉住那棵工作树，之后删不掉（$(sort -u "$FAKE/started-in" | head -3)）" [ "$(sort -u "$FAKE/started-in")" = / ]
expect "没有留下临时目录（$(ls "$TMPDIR")）" no_scratch

echo "worker_run: $pass 通过, $fail 失败"
[ "$fail" -eq 0 ]
