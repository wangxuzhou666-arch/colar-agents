#!/usr/bin/env python3
"""给一个 GitHub 仓库按 GITHUB-CONVENTIONS.md 的档位配 ruleset（同名 ruleset 已存在就覆盖）。

用法：
  python3 scripts/github_repo_rules.py safety <owner/repo>
      main-safety：禁止强推、禁止删除默认分支，没有人能绕过（B、C 档都要）
  python3 scripts/github_repo_rules.py tierA <owner/repo> [--local-checks "<检查名>,<检查名>"]
      main-protection：main-safety 两条 + 必须走 PR，没有人能绕过（A 档）
      合并方式：ruleset 里 merge / squash / rebase 全放行，实际能用哪种由仓库设置决定（A 档沿用仓库现有方式），
      所以重跑不会把只开了 merge commit 的仓改成只许 squash
      --local-checks：列出的本机检查标记必过；不要求 PR 分支先跟上 main。不给就不加必过检查
  python3 scripts/github_repo_rules.py prci <owner/repo> "<检查名>,<检查名>"
      main-pr-ci：必须走 PR（只许 squash）+ 列出的 GitHub Actions 检查必过，仓库管理员可绕过（B 档，配合 main-safety）

必过检查分两种来源，规则写法不同：
  GitHub Actions 报的（prci）：规则带 integration_id，只认 Actions 报的结果。
      检查名写 GitHub 上显示的名字，矩阵 job 带括号，例如 "python (3.12)"。
      带 paths 过滤的工作流不要列进来：PR 不碰那些路径时它不跑，必过检查会一直等。
  本机发的 commit status（tierA --local-checks）：规则只有 context 名，不带 integration_id。
      带了 integration_id，本机 gh 令牌发的 status 会被服务器拒（"was not set by the expected GitHub app"）；
      用户令牌也建不了 check run，只能发 status：
        gh api repos/<owner/repo>/statuses/<sha> -f state=success -f context=<检查名>
      标记绑在 SHA 上，PR 每推一次新提交都要重新发。有仓库写权限的令牌都能发它，
      所以它防的是「忘了跑本机门」，防不住不跑门直接发 success。
依赖 gh CLI 已登录且有 repo 权限。
"""
import json
import subprocess
import sys

GITHUB_ACTIONS_APP_ID = 15368
REPO_ADMIN_ROLE_ID = 5
SAFETY_RULES = [{"type": "deletion"}, {"type": "non_fast_forward"}]
SQUASH_ONLY = ["squash"]
ANY_MERGE_METHOD = ["merge", "squash", "rebase"]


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


def pull_request_rule(allowed_merge_methods):
    return {"type": "pull_request", "parameters": {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": False,
        "require_code_owner_review": False,
        "require_last_push_approval": False,
        "required_review_thread_resolution": False,
        "allowed_merge_methods": allowed_merge_methods,
    }}


def actions_check(name):
    return {"context": name, "integration_id": GITHUB_ACTIONS_APP_ID}


def local_check(name):
    return {"context": name}


def required_checks_rule(checks):
    return {"type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": False,
        "do_not_enforce_on_create": False,
        "required_status_checks": checks,
    }}


def tier_a_ruleset(local_check_names):
    rules = SAFETY_RULES + [pull_request_rule(ANY_MERGE_METHOD)]
    if local_check_names:
        rules.append(required_checks_rule([local_check(name) for name in local_check_names]))
    return ruleset("main-protection", rules, admin_can_bypass=False)


def prci_ruleset(check_names):
    rules = [pull_request_rule(SQUASH_ONLY), required_checks_rule([actions_check(name) for name in check_names])]
    return ruleset("main-pr-ci", rules, admin_can_bypass=True)


def split_names(arg):
    return [name.strip() for name in arg.split(",") if name.strip()]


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
    mode, repo, extra_args = sys.argv[1], sys.argv[2], sys.argv[3:]
    if mode == "safety":
        apply(repo, ruleset("main-safety", SAFETY_RULES, admin_can_bypass=False))
    elif mode == "tierA":
        if not extra_args:
            local_check_names = []
        elif len(extra_args) == 2 and extra_args[0] == "--local-checks" and split_names(extra_args[1]):
            local_check_names = split_names(extra_args[1])
        else:
            sys.exit('tierA 的可选参数只有 --local-checks "<检查名>,<检查名>"（至少一个检查名）')
        apply(repo, tier_a_ruleset(local_check_names))
    else:
        if not extra_args:
            sys.exit("prci 要给检查名，逗号分隔")
        apply(repo, prci_ruleset(split_names(extra_args[0])))


if __name__ == "__main__":
    main()
