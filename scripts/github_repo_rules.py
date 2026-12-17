#!/usr/bin/env python3
"""给一个 GitHub 仓库按 GITHUB-CONVENTIONS.md 的档位配 ruleset（同名 ruleset 已存在就覆盖）。

用法：
  python3 scripts/github_repo_rules.py safety <owner/repo>
      main-safety：禁止强推、禁止删除默认分支，没有人能绕过（B、C 档都要）
  python3 scripts/github_repo_rules.py tierA <owner/repo>
      main-protection：main-safety 两条 + 必须走 PR（只许 squash），没有人能绕过（A 档）
  python3 scripts/github_repo_rules.py prci <owner/repo> "<检查名>,<检查名>"
      main-pr-ci：必须走 PR（只许 squash）+ 列出的检查必过，仓库管理员可绕过（B 档，配合 main-safety）

检查名写 GitHub 上显示的名字，矩阵 job 带括号，例如 "python (3.12)"；只认 GitHub Actions 报的结果。
带 paths 过滤的工作流不要列进来：PR 不碰那些路径时它不跑，必过检查会一直等。
依赖 gh CLI 已登录且有 repo 权限。
"""
import json
import subprocess
import sys

GITHUB_ACTIONS_APP_ID = 15368
REPO_ADMIN_ROLE_ID = 5
SAFETY_RULES = [{"type": "deletion"}, {"type": "non_fast_forward"}]


def ruleset(name, rules, admin_can_bypass):
    bypass = [{"actor_id": REPO_ADMIN_ROLE_ID, "actor_type": "RepositoryRole", "bypass_mode": "always"}]
    return {
        "name": name,
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "bypass_actors": bypass if admin_can_bypass else [],
        "rules": rules,
    }


def pull_request_rule():
    return {"type": "pull_request", "parameters": {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": False,
        "require_code_owner_review": False,
        "require_last_push_approval": False,
        "required_review_thread_resolution": False,
        "allowed_merge_methods": ["squash"],
    }}


def required_checks_rule(check_names):
    return {"type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": False,
        "do_not_enforce_on_create": False,
        "required_status_checks": [{"context": name, "integration_id": GITHUB_ACTIONS_APP_ID} for name in check_names],
    }}


def gh_api(*args, body=None):
    gh_run = subprocess.run(["gh", "api", *args], input=json.dumps(body) if body else None,
                            capture_output=True, text=True)
    if gh_run.returncode != 0:
        sys.exit(f"gh api {' '.join(args)} 失败：{gh_run.stderr.strip() or gh_run.stdout.strip()}")
    return json.loads(gh_run.stdout or "null")


def apply(repo, body):
    existing = [r for r in gh_api(f"repos/{repo}/rulesets") if r["name"] == body["name"]]
    if existing:
        saved = gh_api("-X", "PUT", f"repos/{repo}/rulesets/{existing[0]['id']}", "--input", "-", body=body)
    else:
        saved = gh_api("-X", "POST", f"repos/{repo}/rulesets", "--input", "-", body=body)
    rule_types = [rule["type"] for rule in saved["rules"]]
    print(f"{repo} [{saved['name']}] {'更新' if existing else '新建'}：{rule_types}，可绕过的角色 {len(saved.get('bypass_actors') or [])} 个")


def main():
    if len(sys.argv) < 3 or sys.argv[1] not in ("safety", "tierA", "prci"):
        sys.exit(__doc__)
    mode, repo = sys.argv[1], sys.argv[2]
    if mode == "safety":
        apply(repo, ruleset("main-safety", SAFETY_RULES, admin_can_bypass=False))
    elif mode == "tierA":
        apply(repo, ruleset("main-protection", SAFETY_RULES + [pull_request_rule()], admin_can_bypass=False))
    else:
        if len(sys.argv) < 4:
            sys.exit("prci 要给检查名，逗号分隔")
        check_names = [name.strip() for name in sys.argv[3].split(",") if name.strip()]
        apply(repo, ruleset("main-pr-ci", [pull_request_rule(), required_checks_rule(check_names)], admin_can_bypass=True))


if __name__ == "__main__":
    main()
