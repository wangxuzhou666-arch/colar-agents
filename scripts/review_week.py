"""Read-only weekly digest of stale PRs, failures, missing evidence and reviews."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess

FIELDS = """number createdAt mergedAt isDraft author{login} body headRefOid
reviewThreads(first:50){nodes{isResolved}}
reviews(last:10){nodes{commit{oid}}}
commits(last:1){nodes{commit{statusCheckRollup{state}}}}"""


def findings(pr, now, required):
    if pr["mergedAt"] and now - datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")) > timedelta(days=7):
        return
    opened = datetime.fromisoformat(pr["createdAt"].replace("Z", "+00:00"))
    if not pr["mergedAt"] and now - opened > timedelta(days=14):
        yield "open over 14 days"
    commit = pr["commits"]["nodes"][0]["commit"]
    state = (commit["statusCheckRollup"] or {}).get("state")
    if state in ("FAILURE", "ERROR"):
        yield "failing checks"
    if required and not state:
        yield "no check results"
    if any(not thread["isResolved"] for thread in pr["reviewThreads"]["nodes"]):
        yield "unresolved review"
    if (pr["author"] or {}).get("login") == "dependabot":
        return
    body = re.sub(r"<!--.*?-->", "", pr["body"] or "", flags=re.S)
    fields = ("Scope", "Risk", "Carryover", "Change", "Reason", "Verification",
              "Review", "Negative test", "Exceptions", "Owner")
    values = [re.search(r"(?mi)^- " + re.escape(field) + r":[ \t]*(\S[^\r\n]*)", body)
              for field in fields]
    if not pr["isDraft"] and any(not m or m[1].strip().lower() in {"tbd", "todo", "-", "..."} for m in values):
        yield "missing evidence"
    if pr["mergedAt"] and not any((review["commit"] or {}).get("oid") == pr["headRefOid"]
                                  for review in pr["reviews"]["nodes"]):
        yield "verify final review record"


def report(config):
    now = datetime.now(timezone.utc)
    events = []
    for name, required in config.items():
        owner, repo = name.split("/")
        query = '''query($owner:String!, $repo:String!){
          repository(owner:$owner, name:$repo){
            opened:pullRequests(first:100, states:OPEN){nodes{FIELDS} pageInfo{hasNextPage}}
            merged:pullRequests(first:100, states:MERGED, orderBy:{field:UPDATED_AT,direction:DESC}){
              nodes{FIELDS} pageInfo{hasNextPage}}
          }}'''.replace("FIELDS", FIELDS)
        data = json.loads(subprocess.check_output(
            ["gh", "api", "graphql", "-f", "query=" + query, "-f", "owner=" + owner, "-f", "repo=" + repo],
            timeout=90))["data"]["repository"]
        for group in data.values():
            if group["pageInfo"]["hasNextPage"]:
                events.append((name, "more records to inspect"))
            for pr in group["nodes"]:
                for issue in findings(pr, now, required):
                    events.append((f"{name}#{pr['number']}", issue))
    for issue, count in Counter(issue for _, issue in events).most_common(5):
        print(issue, count)
    for ref, issue in events:
        print(ref, issue)
    print("Reviewed", len(config), "repositories", "at", now.isoformat())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    report(json.loads(parser.parse_args().config.read_text()))
