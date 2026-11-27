#!/usr/bin/env python3
"""Review gate logic for PRs into staging/* branches of stroomworks/stroom.

Subcommands:
  post-verdict   After the Claude review: post the report, label the PR and
                 request the gatekeeper if there are no blocking findings.
  check-verdict  Fail unless the Claude verdict for the head commit has no
                 blocking findings, or the gatekeeper has overridden it.
  final-gate     Run in the merge queue: every condition for merging.
  pick-gatekeeper  Used by start-work: choose the next gatekeeper.

Uses GITHUB_TOKEN from the environment. Verdict verification needs PyJWT
with crypto support (pip install "pyjwt[crypto]").

Verdicts are posted as PR comments, but a comment can be forged by any
workflow on a work branch. So each verdict carries a GitHub OIDC token whose
audience is the hash of the verdict. Only verdicts whose token was issued to
the pinned review-gate workflow in stroom-review are accepted.
"""
import hashlib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
REVIEW_REPO = os.environ.get("REVIEW_REPO", "stroomworks/stroom-review")
WORK_BOT = os.environ.get("WORK_BOT", "stroomworks-bot[bot]")
ACTIONS_BOT = "github-actions[bot]"
ROSTER = Path(os.environ.get("ROSTER", Path(__file__).resolve().parent.parent / "roster.json"))

MARKER = "<!-- review-gate:verdict "
OVERRIDE_LABEL = "ai-review:accepted"
IN_REVIEW_LABEL = "in-review"
SENSITIVE_LABEL = "sensitive"
WORK_ITEM_LABEL = "work-item"
MAX_COMMENT = 60000
OIDC_ISSUER = "https://token.actions.githubusercontent.com"
GATE_WORKFLOW = f"{REVIEW_REPO}/.github/workflows/review-gate.yml@"


# --- GitHub API ------------------------------------------------------------

def api(method, path, body=None):
    url = path if path.startswith("http") else f"{API}/{path.lstrip('/')}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if os.environ.get("GITHUB_TOKEN"):
        req.add_header("Authorization", f"Bearer {os.environ['GITHUB_TOKEN']}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req) as resp:
        raw = resp.read()
        return (json.loads(raw) if raw else None), resp.headers


def get(path):
    return api("GET", path)[0]


def get_all(path):
    url = f"{API}/{path.lstrip('/')}"
    url += ("&" if "?" in url else "?") + "per_page=100"
    items = []
    while url:
        page, headers = api("GET", url)
        items.extend(page)
        url = None
        for part in (headers.get("Link") or "").split(","):
            if 'rel="next"' in part:
                url = part[part.index("<") + 1:part.index(">")]
    return items


# --- Shared lookups ----------------------------------------------------------

def roster():
    return json.loads(ROSTER.read_text())


def work_item(base_ref):
    """The tracking issue created by start-work for this staging branch."""
    for issue in get_all(f"repos/{REVIEW_REPO}/issues?labels={WORK_ITEM_LABEL}&state=open"):
        if (issue["title"] == base_ref and issue["user"]["login"] == WORK_BOT
                and "pull_request" not in issue):
            return issue
    return None


def gatekeeper_for(base_ref):
    issue = work_item(base_ref)
    if not issue or not issue["assignees"]:
        return None
    return issue["assignees"][0]["login"]


def contributors(repo, number, pr):
    """Everyone who opened, authored or committed any part of the PR."""
    people = {pr["user"]["login"]}
    for c in get_all(f"repos/{repo}/pulls/{number}/commits"):
        if c.get("author"):
            people.add(c["author"]["login"])
        if c.get("committer") and c["committer"]["login"] != "web-flow":
            people.add(c["committer"]["login"])
    return people


def approvers_on(repo, number, sha):
    latest = {}
    for r in get_all(f"repos/{repo}/pulls/{number}/reviews"):
        if r["state"] != "COMMENTED":
            latest[r["user"]["login"]] = r
    return {u for u, r in latest.items() if r["state"] == "APPROVED" and r["commit_id"] == sha}


def audience(verdict):
    digest = hashlib.sha256(json.dumps(verdict, sort_keys=True).encode()).hexdigest()
    return f"review-gate:{digest}"


def oidc_token(aud):
    """OIDC token for this job, bound to the verdict through its audience."""
    url = f"{os.environ['ACTIONS_ID_TOKEN_REQUEST_URL']}&audience={aud}"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}")
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())["value"]


def authentic(verdict, token, repo):
    """True if the token was issued to the pinned gate workflow for this verdict."""
    import jwt  # PyJWT
    try:
        key = jwt.PyJWKClient(f"{OIDC_ISSUER}/.well-known/jwks").get_signing_key_from_jwt(token).key
        # Expiry is not checked: the token proves who produced the verdict,
        # and the verdict itself is bound to a PR number and head commit.
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=audience(verdict),
                            issuer=OIDC_ISSUER, options={"verify_exp": False})
    except Exception as e:
        print(f"::warning::Ignoring verdict with invalid token: {e}")
        return False
    if claims.get("repository") != repo or not claims.get("job_workflow_ref", "").startswith(GATE_WORKFLOW):
        print(f"::warning::Ignoring verdict from {claims.get('job_workflow_ref')}")
        return False
    return True


def find_verdict(repo, number, sha):
    """Latest authentic verdict for this exact PR and head commit."""
    found = None
    for c in get_all(f"repos/{repo}/issues/{number}/comments"):
        if c["user"]["login"] != ACTIONS_BOT or MARKER not in c["body"]:
            continue
        m = re.search(re.escape(MARKER) + r"(\{.*\}) -->", c["body"])
        if not m:
            continue
        try:
            signed = json.loads(m.group(1))
            verdict, token = signed["verdict"], signed["token"]
        except (ValueError, KeyError, TypeError):
            continue
        if verdict.get("sha") == sha and verdict.get("pr") == number and authentic(verdict, token, repo):
            found = (verdict, c["created_at"])
    return found


def override_valid(repo, number, gatekeeper, after):
    """Override label present and last added by the gatekeeper after the verdict."""
    labels = {l["name"] for l in get(f"repos/{repo}/issues/{number}")["labels"]}
    if OVERRIDE_LABEL not in labels:
        return False
    adds = [e for e in get_all(f"repos/{repo}/issues/{number}/events")
            if e["event"] == "labeled" and e["label"]["name"] == OVERRIDE_LABEL]
    return bool(adds) and adds[-1]["actor"]["login"] == gatekeeper and adds[-1]["created_at"] > after


def add_labels(repo, number, labels):
    api("POST", f"repos/{repo}/issues/{number}/labels", {"labels": labels})


def remove_label(repo, number, label):
    try:
        api("DELETE", f"repos/{repo}/issues/{number}/labels/{label}")
    except Exception:
        pass


def comment(repo, number, body):
    api("POST", f"repos/{repo}/issues/{number}/comments", {"body": body})


def fail(messages):
    for m in messages:
        print(f"::error::{m}")
    sys.exit(1)


# --- Subcommands -------------------------------------------------------------

def post_verdict():
    repo, number = os.environ["REPO"], int(os.environ["PR_NUMBER"])
    sha, base_ref = os.environ["HEAD_SHA"], os.environ["BASE_REF"]
    action = os.environ.get("EVENT_ACTION", "")

    result = json.loads(Path(os.environ["RESULT_FILE"]).read_text())
    report = result.get("result", "") if isinstance(result, dict) else ""
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", report, re.S)
    try:
        v = json.loads(blocks[-1])
        verdict = {"pr": number, "sha": sha, "blocking": int(v["blocking"]),
                   "sensitive": bool(v["sensitive"]),
                   "triggers": v.get("sensitive_triggers", [])}
    except Exception:
        comment(repo, number, f"Automated review for `{sha[:7]}` did not produce a valid verdict. "
                              "Re-run the review-gate workflow.")
        fail(["No valid verdict in Claude output"])

    pr = get(f"repos/{repo}/pulls/{number}")
    labels = {l["name"] for l in pr["labels"]}
    if action == "synchronize" and IN_REVIEW_LABEL in labels:
        comment(repo, number, "**Review reset.** New commits were pushed after review started. "
                              "Approvals have been dismissed and the gates are running again.")
        remove_label(repo, number, IN_REVIEW_LABEL)
        remove_label(repo, number, OVERRIDE_LABEL)

    body = report.strip()
    if len(body) > MAX_COMMENT:
        body = body[:MAX_COMMENT] + "\n\n…report truncated; see the workflow log for the full text."
    signed = {"verdict": verdict, "token": oidc_token(audience(verdict))}
    comment(repo, number, f"{body}\n\n_Reviewed commit `{sha[:7]}`._\n{MARKER}{json.dumps(signed)} -->")

    if verdict["sensitive"]:
        add_labels(repo, number, [SENSITIVE_LABEL])
    else:
        remove_label(repo, number, SENSITIVE_LABEL)

    if verdict["blocking"] == 0:
        author = pr["user"]["login"]
        reviewers = []
        gk = gatekeeper_for(base_ref)
        if gk and gk != author:
            reviewers.append(gk)
        if verdict["sensitive"]:
            reviewers += [u for u in roster()["security_reviewers"] if u not in (author, gk)]
        if reviewers:
            api("POST", f"repos/{repo}/pulls/{number}/requested_reviewers", {"reviewers": reviewers})
        add_labels(repo, number, [IN_REVIEW_LABEL])


def check_verdict():
    repo, number = os.environ["REPO"], int(os.environ["PR_NUMBER"])
    sha, base_ref = os.environ["HEAD_SHA"], os.environ["BASE_REF"]
    found = find_verdict(repo, number, sha)
    if not found:
        fail([f"No automated review verdict for head commit {sha[:7]}."])
    verdict, at = found
    if verdict["blocking"] > 0 and not override_valid(repo, number, gatekeeper_for(base_ref), at):
        fail([f"Automated review reported {verdict['blocking']} blocking finding(s). Fix them, or the "
              f"gatekeeper adds the '{OVERRIDE_LABEL}' label with a reason, then re-run this job."])
    print(f"Verdict OK for {sha[:7]}: blocking={verdict['blocking']}")


def final_gate():
    repo = os.environ["REPO"]
    m = re.search(r"/pr-(\d+)-([0-9a-f]{40})$", os.environ["MERGE_GROUP_HEAD_REF"])
    if not m:
        fail(["Cannot identify the PR from the merge group ref."])
    number, sha = int(m.group(1)), m.group(2)
    pr = get(f"repos/{repo}/pulls/{number}")
    base_ref = pr["base"]["ref"]
    problems = []

    if not base_ref.startswith("staging/"):
        print(f"Base {base_ref} is not a staging branch; nothing to enforce.")
        return
    if pr["head"]["sha"] != sha:
        problems.append("The PR head changed after it entered the queue.")

    gk = gatekeeper_for(base_ref)
    who = contributors(repo, number, pr)
    approved = approvers_on(repo, number, sha)

    if not gk:
        problems.append(f"No open work item with a gatekeeper for {base_ref}.")
    elif gk in who:
        problems.append(f"Gatekeeper {gk} contributed to this PR and cannot approve it. Reassign the work item.")
    elif gk not in approved:
        problems.append(f"Gatekeeper {gk} has not approved commit {sha[:7]}.")

    found = find_verdict(repo, number, sha)
    if not found:
        problems.append(f"No automated review verdict for commit {sha[:7]}.")
    else:
        verdict, at = found
        if verdict["blocking"] > 0 and not override_valid(repo, number, gk, at):
            problems.append("Blocking automated findings have not been fixed or overridden by the gatekeeper.")
        if verdict["sensitive"]:
            security = set(roster()["security_reviewers"]) - who - {gk}
            if not approved & security:
                problems.append("Sensitive change: needs an approval from the security group "
                                "(not the gatekeeper or a contributor).")

    if problems:
        fail(problems)
    print(f"PR #{number} passes the final gate. Gatekeeper: {gk}. Approvers: {', '.join(sorted(approved))}")


def pick_gatekeeper():
    """Least-loaded gatekeeper from the roster, excluding the author."""
    author = os.environ["AUTHOR"]
    load = {u: 0 for u in roster()["gatekeepers"] if u != author}
    if not load:
        fail(["No eligible gatekeeper in roster.json"])
    for issue in get_all(f"repos/{REVIEW_REPO}/issues?labels={WORK_ITEM_LABEL}&state=open"):
        for a in issue["assignees"]:
            if a["login"] in load:
                load[a["login"]] += 1
    choice = min(load, key=lambda u: load[u])  # ties go to roster order
    print(choice)


if __name__ == "__main__":
    commands = {"post-verdict": post_verdict, "check-verdict": check_verdict,
                "final-gate": final_gate, "pick-gatekeeper": pick_gatekeeper}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        fail([f"usage: gate.py {{{'|'.join(commands)}}}"])
    commands[sys.argv[1]]()
