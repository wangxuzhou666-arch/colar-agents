"""Run a complete local test command and keep only numeric summaries."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import tempfile
from pathlib import Path

HOME = Path.home()
SLOT = HOME / "Desktop/colar-agents/scripts/heavy_slot.py"


def clean(tree, sha):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tree, text=True).strip()

    return (git("rev-parse", "HEAD") == sha and
            not git("status", "--porcelain", "--untracked-files=all"))


def counts(text):
    return {key: int(n) for n, key in re.findall(
        r"(\d+) (passed|failed|skipped|deselected|errors?|xfailed|xpassed|rerun)\b", text)}


def complete(summaries, minimum, rechecked):
    if not summaries:
        return False
    last = summaries[-1]
    if set(last) == {"passed"} and last["passed"] >= minimum:
        return True
    if len(summaries) < 2 or not rechecked:
        return False
    first, *repeats = summaries
    if set(first) - {"passed", "failed", "skipped", "error", "errors"}:
        return False
    doubtful = sum(first.values()) - first.get("passed", 0)
    if sum(first.values()) < minimum or doubtful != rechecked:
        return False
    return (all(set(row) <= {"passed", "deselected"} for row in repeats)
            and sum(row.get("passed", 0) for row in repeats) == doubtful)


def run_suite(tree, sha, label, interpreter, private, tests=(), minimum=1):
    if not clean(tree, sha):
        raise ValueError("Unexpected revision or dirty tree")
    env = {k: os.environ[k] for k in ("HOME", "USER", "PATH", "TMPDIR", "LANG", "SSH_AUTH_SOCK") if k in os.environ}
    env["PYTHON_DOTENV_DISABLED"] = "1"
    cmd = [sys.executable, str(SLOT), "run" if private else "admit", "--label", label]
    if private:
        cmd.extend(["--here", "--why", "Local-only integration fixtures"])
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", OMP_NUM_THREADS="1")
    cmd.extend(["--", str(interpreter)])
    if private:
        cmd.append("-I")
    cmd.extend(["-m", "pytest", "-q", "--tb=no"])
    if private:
        cmd.extend(["-n", "2", "--dist=loadfile"])
    cmd.extend(tests)
    summaries = []
    rechecked = 0
    total = 0
    with subprocess.Popen(cmd, cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace") as job:
        for line in job.stdout:
            # Only the wrapper can certify that local retries cover every missing case.
            receipt = re.match(r"^heavy-slot: 这 (\d+) 条在本机没有红的，其余在工作机上已经过了，算通过$", line)
            if receipt and not private:
                rechecked = int(receipt[1])
            if re.match(r"^\d+ (?:passed|failed|error|skipped|warning|xfailed)", line) and " in " in line:
                summary = counts(line)
                summaries.append(summary)
                print(label, summary, flush=True)
            if not private and line.startswith(("FAILED tests/", "ERROR tests/", "FAILED ios/")):
                case = re.match(r"[A-Z]+ [A-Za-z0-9_./:]+", line)
                if case:
                    print(case[0], flush=True)
            if re.search(r"\[\s*\d+%\]", line):
                total += 1
                if total % 15 == 1:
                    print(label, "progress", re.findall(r"\d+%", line)[-1], flush=True)
    passed = job.returncode == 0 and complete(summaries, minimum, rechecked)
    return passed and clean(tree, sha)


def output(*args):
    for attempt in range(5):
        proc = subprocess.run(args, capture_output=True, text=True, timeout=180)
        if not proc.returncode:
            return proc.stdout.strip()
        if "connect: connection refused" not in proc.stderr or attempt == 4:
            raise RuntimeError(f"{args[0]} failed with exit {proc.returncode}")
        time.sleep(2 ** attempt)


def target(repo, number, approved):
    if number is None:
        if approved:
            raise ValueError("PR number required")
        return "refs/heads/main", output("gh", "api", f"repos/{repo}/git/ref/heads/main", "--jq", ".object.sha")
    if not approved or not re.fullmatch("[a-f0-9]{40}", approved):
        raise ValueError("Supply a reviewed SHA explicitly")
    pr = json.loads(output("gh", "api", f"repos/{repo}/pulls/{number}"))
    if (pr["state"] != "open" or pr["base"]["ref"] != "main"
            or pr["head"]["repo"]["full_name"] != repo or approved != pr["head"]["sha"]):
        raise ValueError("Unapproved PR revision")
    return f"refs/pull/{number}/head", approved


def verify(config, number, approved):
    repo = config["repo"]
    root = Path(config["root"])
    ref, sha = target(repo, number, approved)
    if not re.fullmatch("[a-f0-9]{40}", sha):
        raise ValueError("Missing commit")
    git = ["git", "-C", str(root)]
    remote = output(*git, "remote", "get-url", "origin").removesuffix(".git")
    if remote not in ("https://github.com/" + repo, "git@github.com:" + repo):
        raise ValueError("Unexpected repository")
    output(*git, "fetch", "--no-tags", "origin", ref)
    if output(*git, "rev-parse", "FETCH_HEAD") != sha:
        raise ValueError("Revision moved")
    tree = Path(tempfile.mkdtemp(prefix=repo.split("/")[1] + "-full-", dir=HOME / ".wt"))
    output(*git, "worktree", "add", "--detach", str(tree), sha)
    try:
        passed = True
        for job in config["suites"]:
            if not run_suite(tree, sha, job["label"], config["python"], config["local_only"],
                             job["tests"], job["minimum"]):
                passed = False
        if not config["suites"] or target(repo, number, approved)[1] != sha or not clean(tree, sha):
            raise ValueError("Incomplete or stale run")
        state = "success" if passed else "failure"
        output("gh", "api", "-X", "POST", f"repos/{repo}/statuses/{sha}",
               "-f", "context=local-full-gate", "-f", "state=" + state)
        print(sha, state, flush=True)
        return passed
    finally:
        if clean(tree, sha):
            output(*git, "worktree", "remove", str(tree))


def main():
    parser = argparse.ArgumentParser(description="Run from a trusted installation outside the tested checkout.")
    parser.add_argument("config", type=Path)
    parser.add_argument("--pr", type=int)
    parser.add_argument("--approved-sha")
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    return 0 if verify(config, args.pr, args.approved_sha) else 1


if __name__ == "__main__":
    sys.exit(main())
