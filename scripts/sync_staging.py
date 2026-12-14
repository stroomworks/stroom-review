#!/usr/bin/env python3
"""Nightly sync of each staging branch from its mirror branch.

A staging branch is named staging/<target>/gh-<issue>-<slug>, and <target>
is the mirror branch it follows, such as master or 7.14. Run straight after
the mirror branches are synced from upstream, this merges each target into
its staging branches with one merge commit, made by the stroomworks-bot,
which the staging-protection ruleset lets past its PR rule. Upstream code is
already reviewed upstream, so no PR or Claude review is involved, and open
work PRs are not disturbed: the review gate leaves out changes that came
from the base branch.

A staging branch with no target in its name (the older staging/gh-<issue>-
<slug>), or whose target is not a mirror branch, is left alone.

When a merge conflicts, the branch is left as it is, and a "Staging sync
conflict" issue says how to merge by hand. It is assigned to whoever ran
start-work for the branch, found from the start-work run named after it, or
for a branch made before runs were named, to the authors of the open PRs
into it. A later sync that succeeds closes it.

Uses GITHUB_TOKEN from the environment: the bot's token, with Contents and
Issues read and write on the repository. REVIEW_TOKEN, if set, reads the
start-work runs of stroom-review.
"""
import json
import os
import re
import sys
import urllib.error
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gate import REVIEW_REPO, api, branch_name, ensure_label, get_all  # noqa: E402

REPO = os.environ.get("REPO", "stroomworks/stroom")
BOT_LOGIN = os.environ.get("BOT_LOGIN", "stroomworks-bot[bot]")
LABEL = "staging-sync"
LABEL_COLOR = "c5def5"
STAGING = re.compile(r"^staging/([^/]+)/gh-\d+-")
MIRROR = re.compile(r"^(master|\d+\.\d+)$")
# The conflict issue is found by this hidden marker, not its title. Titles and
# commit messages leave out the branch's full name, whose gh-<issue> part
# GitHub would read as a reference to the upstream issue (see branch_name).
MARKER = "<!-- staging-sync "
FOUND = re.compile(re.escape(MARKER) + r"(\{.*?\}) -->")


def title(branch, target):
    return f"Staging sync conflict: {target} into the {branch_name(branch)} staging branch"


def conflict_body(branch, target, now):
    return "\n".join([
        f"The nightly sync could not merge `{target}` into `{branch}`: the merge conflicts. "
        f"Until it is resolved, `{branch}` falls further behind `{target}` each night.",
        "",
        "To fix it, merge by hand in a work branch and open a PR into the staging branch:",
        "",
        "```bash",
        "git fetch origin",
        f"git switch -c work/<you>/sync-{target} origin/{branch}",
        f"git merge origin/{target}   # resolve the conflicts, then commit",
        "git push -u origin HEAD",
        f'gh pr create --base {branch} --title "Merge {target} into the staging branch"',
        "```",
        "",
        "The review gate reviews that PR like any other, including the upstream changes it "
        "brings in. If the review would be too large, it says so and asks for the "
        "`ai-review:large` label.",
        "",
        "This issue closes itself after the next nightly sync that succeeds.",
        "",
        f"_Last tried: {now}._",
        f"{MARKER}{json.dumps({'branch': branch})} -->",
    ])


def owners(branch, starts):
    """Who to assign a conflict on the branch: whoever ran start-work for it,
    or else the authors of the open PRs into it. Bots are left out."""
    who = [starts[branch]] if branch in starts else [
        p["user"]["login"] for p in get_all(f"repos/{REPO}/pulls?state=open&base={branch}")]
    return list(dict.fromkeys(w for w in who if w and not w.endswith("[bot]")))[:10]


def start_work_runs():
    """{staging branch: login of whoever started it}, from the names of
    stroom-review's successful start-work runs, latest first. Empty if they
    cannot be read."""
    try:
        runs = api("GET", f"repos/{REVIEW_REPO}/actions/workflows/start-work.yml/runs"
                          "?status=success&per_page=100", token=os.environ.get("REVIEW_TOKEN"))[0]
    except Exception as e:
        print(f"::warning::Could not read the start-work runs, so conflicts go to PR authors: {e}")
        return {}
    starts = {}
    for run in (runs or {}).get("workflow_runs", []):
        name = run.get("display_title") or ""
        actor = (run.get("triggering_actor") or run.get("actor") or {}).get("login")
        if name.startswith("start-work: ") and actor:
            starts.setdefault(name[len("start-work: "):].strip(), actor)
    return starts


def branch_of(issue):
    m = FOUND.search(issue.get("body") or "")
    try:
        return json.loads(m.group(1)).get("branch") if m else None
    except ValueError:
        return None


def main():
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    branches = sorted(b["name"] for b in get_all(f"repos/{REPO}/branches"))
    mirrors = {b for b in branches if MIRROR.match(b)}
    issues = {branch_of(i): i for i in get_all(f"repos/{REPO}/issues?state=open&labels={LABEL}")
              if i["user"]["login"] == BOT_LOGIN and "pull_request" not in i}
    rows, failed, starts = [], 0, None

    for branch in branches:
        m = STAGING.match(branch)
        if not branch.startswith("staging/"):
            continue
        target = m.group(1) if m else None
        if target not in mirrors:
            rows.append((branch, target or "none", "skipped: no mirror branch in its name"))
            continue
        issue = issues.get(branch)
        try:
            merged, _ = api("POST", f"repos/{REPO}/merges", {
                "base": branch, "head": target,
                "commit_message": f"Merge {target} into the staging branch\n\n"
                                  f"Nightly sync of the staging branch from its mirror branch, {target}."})
            outcome = f"merged as `{merged['sha'][:7]}`" if merged else "already up to date"
            if issue:
                api("POST", f"repos/{REPO}/issues/{issue['number']}/comments",
                    {"body": f"The nightly sync merged `{target}` into `{branch}` cleanly on {now}. "
                             "Closing."})
                api("PATCH", f"repos/{REPO}/issues/{issue['number']}", {"state": "closed"})
                outcome += f"; closed #{issue['number']}"
        except urllib.error.HTTPError as e:
            if e.code != 409:
                # 403 or 422 usually means the bot is not on the
                # staging-protection ruleset's bypass list.
                detail = e.read().decode(errors="replace")[:300]
                print(f"::error::Could not merge {target} into {branch}: HTTP {e.code} {detail}")
                rows.append((branch, target, f"failed: HTTP {e.code}"))
                failed += 1
                continue
            body = conflict_body(branch, target, now)
            if issue:
                api("PATCH", f"repos/{REPO}/issues/{issue['number']}", {"body": body})
            else:
                ensure_label(REPO, LABEL, "A staging branch could not be synced from its mirror branch",
                             LABEL_COLOR)
                issue = api("POST", f"repos/{REPO}/issues",
                            {"title": title(branch, target), "body": body, "labels": [LABEL]})[0]
            if not issue.get("assignees"):
                # Read once, and only when a conflict needs someone. GitHub
                # skips anyone who cannot be assigned in the repository.
                starts = start_work_runs() if starts is None else starts
                who = owners(branch, starts)
                if who:
                    api("POST", f"repos/{REPO}/issues/{issue['number']}/assignees", {"assignees": who})
            print(f"::warning::{target} conflicts with {branch}: issue #{issue['number']}")
            outcome = f"conflict, see #{issue['number']}"
        rows.append((branch, target, outcome))
        print(f"{branch} <- {target}: {outcome}")

    summary = ["### Staging branches", "", "| Branch | Mirror branch | Result |", "| --- | --- | --- |"]
    summary += [f"| `{b}` | `{t}` | {r} |" for b, t, r in rows] or ["| none | | |"]
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            out.write("\n".join(summary) + "\n")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
