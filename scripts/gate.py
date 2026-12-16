#!/usr/bin/env python3
"""Review gate logic for PRs into staging/* branches of stroomworks/stroom.

Subcommands:
  plan           Before the Claude review: choose a full review or a review of
                 the changes since the last verdict, and split the files into
                 parts, one Claude run each.
  post-verdict   After the Claude review: combine the parts, post the full
                 reports, write the summary into the PR description, hide
                 the reports of earlier reviews as outdated, and label the PR
                 ('in-review' if there are no blocking findings).
  check-verdict  Fail unless the Claude verdict for the head commit has no
                 blocking findings, or someone who is not a contributor has
                 overridden them. Shows the summary on the job's page.
  follow-ups     Run on a schedule: for each PR merged into a staging branch,
                 add the findings it left open to that branch's follow-ups
                 issue, and tick the ones it fixed.

Replies: the author (or anyone with write access) can answer a finding
without changing code, in a PR comment whose line starts with its ID, such as
"B1: ...". Every review shows the replies to each open finding to Claude, who
checks what they claim against the code and may resolve the finding as
answered. To have a reply read without a push, use "Re-run all jobs" on
the review-gate run: a review run again at the head the last verdict was for
only re-checks the open findings.

Follow-ups: blocking and should-fix findings still open or accepted when a
PR merges go into one issue per staging branch. Questions are for the PR's
reviewer and are not carried over. Every later review of a PR into that
branch checks all its open follow-ups, and one is ticked when the PR that
fixed it merges. People can also tick them by hand.

Merging also needs one approval, which GitHub enforces itself: from anyone
with write access other than the author or the last pusher.

Uses GITHUB_TOKEN from the environment. Verdict verification needs PyJWT
with crypto support (pip install "pyjwt[crypto]").

Verdicts are posted as PR comments, but a comment can be forged by any
workflow on a work branch. So each verdict carries a GitHub OIDC token whose
audience is the hash of the verdict. Only verdicts whose token was issued to
the pinned review-gate workflow in stroom-review are accepted.
"""
import hashlib
import html
import io
import json
import os
import re
import socket
import subprocess
from datetime import datetime, timezone
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
REVIEW_REPO = os.environ.get("REVIEW_REPO", "stroomworks/stroom-review")
ACTIONS_BOT = "github-actions[bot]"

MARKER = "<!-- review-gate:verdict "
# The gate's section of the PR description, which holds the summary.
SUMMARY_START = "<!-- review-gate:summary -->"
SUMMARY_END = "<!-- /review-gate:summary -->"
# Marks a full-reports comment, so later reviews can hide it as outdated.
REPORT_MARKER = "<!-- review-gate:report -->"
# Gate comments a later review hides as outdated: full reports (the second
# pattern is their heading before REPORT_MARKER existed), the old "Review
# reset" notice, and notices of parts that failed.
OUTDATED = re.compile(re.escape(REPORT_MARKER) + r"|^### Automated review of `|^\*\*Review reset\.\*\*"
                      r"|^Automated review for `[0-9a-f]+`: part ", re.M)
LEGACY_REPORT = re.compile(r"^### Automated review of `([0-9a-f]{7,})`: full reports", re.M)
OVERRIDE_LABEL = "ai-review:accepted"
IN_REVIEW_LABEL = "in-review"
SENSITIVE_LABEL = "sensitive"
# Each sensitive category gets its own label, sensitive:<id>. The prompt's
# "Sensitive triggers" table lists the same IDs.
SENSITIVE_CATEGORIES = {
    "auth": "Authentication, sessions, tokens, permissions or the security context",
    "endpoint": "REST resources or a new externally reachable endpoint",
    "data-change": "Deleting, purging, reprocessing, bulk-updating or migrating data, retention",
    "query": "Query construction: SQL, search expressions, dashboard queries",
    "untrusted-input": "Parsing untrusted input: XML, XSLT, JSON, user regex, uploads, import/export",
    "system": "File-system paths, process execution, outbound HTTP",
    "crypto": "Cryptography or secrets",
    "serialisation": "Serialisation or deserialisation",
    "ai": "Sending data to an AI/LLM service or acting on its output",
    "dependencies": "Dependencies, build scripts, verification-metadata.xml",
    "ci": "CI workflows or repository configuration",
}
SENSITIVE_COLOR = "d93f0b"
MAX_COMMENT = 60000
API_ATTEMPTS = 4   # one call and up to three retries
# Each part is one Claude run with a fixed step budget, so parts stay small
# enough to read in full however large the PR is. Above PART_GUARD parts the
# review only runs with LARGE_LABEL, which catches a PR against the wrong base
# before it costs anything. MATRIX_LIMIT is GitHub's limit on jobs in a matrix.
PART_LINES = int(os.environ.get("PART_LINES", "3000"))
PART_GUARD = int(os.environ.get("PART_GUARD", "100"))
MATRIX_LIMIT = 256
LARGE_LABEL = "ai-review:large"
FOLLOW_UPS_LABEL = "follow-ups"
RECORDED_LABEL = "follow-ups:recorded"
FOLLOW_UPS_MARKER = "<!-- review-gate:follow-ups "
FOLLOW_UPS_COLOR = "fbca04"
# The bot that writes follow-ups issues. Issues by anyone else are ignored.
BOT_LOGIN = os.environ.get("BOT_LOGIN", "stroomworks-bot[bot]")
# A reply to a finding: a line that starts with the finding's ID, optionally
# bold, then a colon or a dash. Quoted lines (">") are not replies.
REPLY = re.compile(r"^[ \t]*(?:\*\*|__)?([BSQ]\d+)(?:\*\*|__)?[ \t]*[:\-\u2013\u2014]", re.M)
# Who may reply: the PR's author, or anyone the repository lists as an owner,
# member or collaborator. Replies from bots and other people are ignored.
REPLIERS = {"OWNER", "MEMBER", "COLLABORATOR"}
REPLY_CHARS = 4000   # each reply is cut to this length
TICK = re.compile(r"^- \[([ xX])\] \*\*#(\d+) · ([BSQ]\d+)\*\*", re.M)
JSON_BLOCK = r"```json\s*(\{.*?\})\s*```"
LETTERS = {"blocking": "B", "should-fix": "S", "question": "Q"}
OIDC_ISSUER = "https://token.actions.githubusercontent.com"
GATE_WORKFLOW = f"{REVIEW_REPO}/.github/workflows/review-gate.yml@"


# --- GitHub API ------------------------------------------------------------

def api(method, path, body=None, token=None):
    """A REST call with GITHUB_TOKEN, or with token if given."""
    url = path if path.startswith("http") else f"{API}/{path.lstrip('/')}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    token = token or os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    # GitHub's API fails now and then with a 5xx, or a 429 when calls come
    # too fast. Retry those a few times with a growing wait, or as long as
    # Retry-After asks. A POST that failed with 500, 502 or 504 may still have
    # been carried out, and repeating it could post a comment twice, so a POST
    # is retried only after a 429 or 503, which mean the request was refused.
    retry = {429, 503} if method == "POST" else {429, 500, 502, 503, 504}
    for attempt in range(API_ATTEMPTS):
        last = attempt == API_ATTEMPTS - 1
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                return (json.loads(raw) if raw else None), resp.headers
        except urllib.error.HTTPError as e:
            if e.code not in retry or last:
                # Put GitHub's reason in the message, so a traceback says why
                # (a 403 names the missing permission), and keep the body
                # readable for a caller that reads it.
                body = e.read()
                detail = body.decode(errors="replace").strip()[:300]
                raise urllib.error.HTTPError(e.url, e.code, f"{e.msg}: {detail}" if detail else e.msg,
                                             e.headers, io.BytesIO(body)) from None
            wait = min(int(e.headers.get("Retry-After") or 0) or 2 ** (attempt + 1), 60)
            reason = f"HTTP {e.code}"
        except urllib.error.URLError as e:
            # A network failure. A POST is retried only if it never reached
            # GitHub; a timeout may come after GitHub carried it out.
            reached = not isinstance(e.reason, (ConnectionRefusedError, socket.gaierror))
            if last or not isinstance(e.reason, OSError) or (method == "POST" and reached):
                raise
            wait, reason = 2 ** (attempt + 1), str(e.reason)
        print(f"::warning::GitHub API {method} {url.split('?')[0]}: {reason}; retrying in {wait}s")
        time.sleep(wait)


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


def graphql(query, **variables):
    """A GraphQL call. GitHub reports its errors with a 200 response."""
    result = api("POST", f"{API}/graphql", {"query": query, "variables": variables})[0] or {}
    if result.get("errors"):
        raise RuntimeError("; ".join(str(e.get("message", e)) for e in result["errors"]))
    return result


# --- Shared lookups ----------------------------------------------------------

def pr_commits(repo, number, pr):
    """Every commit in the PR. The pull request commits API stops at 250, so
    page through the compare API instead, which has no such limit. A PR from
    another repository falls back to the capped list."""
    if pr["head"]["repo"] and pr["head"]["repo"]["full_name"] != repo:
        return get_all(f"repos/{repo}/pulls/{number}/commits")
    rng = f"{pr['base']['sha']}...{pr['head']['sha']}"
    commits, page = [], 1
    while True:
        result = get(f"repos/{repo}/compare/{rng}?per_page=100&page={page}")
        commits += result["commits"]
        if not result["commits"] or len(commits) >= result["total_commits"]:
            return commits
        page += 1


def contributors(repo, number, pr):
    """Everyone who opened, authored or committed any part of the PR."""
    people = {pr["user"]["login"]}
    for c in pr_commits(repo, number, pr):
        if c.get("author"):
            people.add(c["author"]["login"])
        if c.get("committer") and c["committer"]["login"] != "web-flow":
            people.add(c["committer"]["login"])
    return people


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


def verdicts(repo, number):
    """Authentic verdicts on this PR, oldest first, as (verdict, time, comment
    id). The time is when the comment was last edited, because each review
    rewrites the same verdict comment."""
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
        if verdict.get("pr") == number and authentic(verdict, token, repo):
            yield verdict, c["updated_at"], c["id"]


def find_verdict(repo, number, sha):
    """Latest authentic verdict for this exact PR and head commit."""
    found = None
    for verdict, at, _ in verdicts(repo, number):
        if verdict.get("sha") == sha:
            found = (verdict, at)
    return found


def override_valid(repo, number, after):
    """Override label present, and last added after the verdict by someone
    who did not contribute to the PR. Adding a label already needs triage
    access or more."""
    labels = {l["name"] for l in get(f"repos/{repo}/issues/{number}")["labels"]}
    if OVERRIDE_LABEL not in labels:
        return False
    adds = [e for e in get_all(f"repos/{repo}/issues/{number}/events")
            if e["event"] == "labeled" and e["label"]["name"] == OVERRIDE_LABEL]
    if not adds or adds[-1]["created_at"] <= after:
        return False
    who = contributors(repo, number, get(f"repos/{repo}/pulls/{number}"))
    return adds[-1]["actor"]["login"] not in who


def add_labels(repo, number, labels):
    api("POST", f"repos/{repo}/issues/{number}/labels", {"labels": labels})


def ensure_label(repo, name, description, color=SENSITIVE_COLOR):
    """Create the label with a description if the repository lacks it."""
    try:
        api("POST", f"repos/{repo}/labels", {"name": name, "color": color,
                                              "description": description[:100]})
    except Exception:
        pass  # it exists already


def remove_label(repo, number, label):
    try:
        api("DELETE", f"repos/{repo}/issues/{number}/labels/{label}")
    except Exception:
        pass


# A reference to another repository's issue or PR, as owner/repo#N or as an
# issue or PR URL, makes GitHub add "mentioned this" to that issue. Reviews
# summarise the upstream issue, so without this every review of a PR would
# show up on the upstream issue's timeline. Code spans, code blocks and HTML
# comments are not linked by GitHub, so they are left alone.
SKIP_SPANS = re.compile(r"<!--.*?-->|^(?:```|~~~).*?^(?:```|~~~)[ \t]*$|`[^`\n]*`", re.S | re.M)
OTHER_LINK = re.compile(r"\[([^\]\n]*)\]\((https?://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/\d+[^)\s]*)\)")
OTHER_URL = re.compile(r"(?<![\w/`])https?://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/\d+(?:[^\s)\]>`]*[^\s)\]>`.,;:!?])?")
OTHER_REF = re.compile(r"(?<![\w/`.-])([\w.-]+/[\w.-]+)#\d+\b")
# A bare #N or GH-N. In a fork, a number the fork has no issue or PR for
# links to the parent repository, so "#5092" in a review of a stroomworks
# PR mentions the PR on the upstream issue.
BARE_REF = re.compile(r"(?<![\w&/`#-])(?:#|GH-)\d+\b", re.I)


def unlink(repo, text):
    """text with references to other repositories' issues and PRs put in code
    spans, so posting it does not mention them on those issues."""
    def other(m, group):
        return m.group(group).lower() != repo.lower()

    def plain(chunk):
        chunk = OTHER_LINK.sub(lambda m: f"{m.group(1)} (`{m.group(2)}`)" if other(m, 3) else m.group(0), chunk)
        chunk = OTHER_URL.sub(lambda m: f"`{m.group(0)}`" if other(m, 1) else m.group(0), chunk)
        return OTHER_REF.sub(lambda m: f"`{m.group(0)}`" if other(m, 1) else m.group(0), chunk)

    out, at = [], 0
    for m in SKIP_SPANS.finditer(text):
        out += [plain(text[at:m.start()]), m.group(0)]
        at = m.end()
    return "".join(out + [plain(text[at:])])


def branch_name(branch):
    """A staging branch's short name for plain text, where code spans don't
    work: issue and PR titles, and commit messages. The gh-<issue> part goes,
    because GitHub reads it as a reference to issue <issue>, which in a fork
    with no such issue is the upstream one. staging/7.14/gh-5092-pathways
    becomes "pathways (7.14)"; staging/gh-5092-pathways becomes "pathways"."""
    m = re.match(r"^staging/(?:([^/]+)/)?gh-\d+-(.+)$", branch)
    if not m:
        return BARE_REF.sub("", branch)
    return m.group(2) + (f" ({m.group(1)})" if m.group(1) else "")


def unlink_bare(text):
    """Claude's text with bare #N and GH-N references put in code spans, so
    GitHub does not link them. Only for text Claude wrote: the gate's own
    references to PRs in the same repository, such as "#140 S1", should
    stay links."""
    out, at = [], 0
    for m in SKIP_SPANS.finditer(text):
        out += [BARE_REF.sub(lambda r: f"`{r.group(0)}`", text[at:m.start()]), m.group(0)]
        at = m.end()
    return "".join(out + [BARE_REF.sub(lambda r: f"`{r.group(0)}`", text[at:])])


def comment(repo, number, body):
    return api("POST", f"repos/{repo}/issues/{number}/comments", {"body": unlink(repo, body)})[0]


def edit_comment(repo, comment_id, body):
    api("PATCH", f"repos/{repo}/issues/comments/{comment_id}", {"body": unlink(repo, body)})


def fail(messages):
    for m in messages:
        print(f"::error::{m}")
    sys.exit(1)


# --- Follow-ups --------------------------------------------------------------

def follow_ups_issue(repo, branch):
    """The bot's follow-ups issue for a staging branch, with its items after
    applying any boxes people ticked or unticked by hand, and the titles of
    the PRs they came from. (None, [], {}) if there is none yet."""
    for issue in get_all(f"repos/{repo}/issues?labels={FOLLOW_UPS_LABEL}&state=all"):
        if issue["user"]["login"] != BOT_LOGIN or "pull_request" in issue:
            continue
        body = issue["body"] or ""
        m = re.search(re.escape(FOLLOW_UPS_MARKER) + r"(\{.*\}) -->", body)
        try:
            state = json.loads(m.group(1)) if m else {}
        except ValueError:
            continue
        if state.get("branch") == branch:
            items = state.get("items", [])
            ticked = {f"#{t[1]} {t[2]}": t[0] != " " for t in TICK.findall(body)}
            for f in items:
                box = ticked.get(f["key"])
                if box and f["status"] == "open":
                    f["status"] = "done"
                elif box is False and f["status"] != "open":
                    f["status"] = "open"
                    f.pop("fixed_by", None)
            return issue, items, state.get("prs", {})
    return None, [], {}


def follow_up_line(repo, f):
    path, _, line = f["where"].partition(":")
    url = f"https://github.com/{repo}/blob/{f['sha']}/{path}" + (f"#L{line}" if line.isdigit() else "")
    where = f" · [`{path.rsplit('/', 1)[-1]}{':' + line if line else ''}`]({url})" if path else ""
    report = f" · [report]({f['link']})" if f.get("link") else ""
    label = f["label"] + (" (accepted)" if f.get("accepted") else "")
    done = {"open": "", "done": " · ticked by hand",
            "fixed": f" · fixed by #{f.get('fixed_by')}"}[f["status"]]
    title = f["title"].replace("\n", " ")
    return (f"- [{' ' if f['status'] == 'open' else 'x'}] **#{f['pr']} · {f['id']}** · {label} · "
            f"{f['check']} · {title}{where}{report}{done}")


def by_pr(repo, items, prs):
    """Items under a heading per PR, in the order the PRs merged, blockers
    first within each."""
    out = []
    for number in dict.fromkeys(f["pr"] for f in items):
        title = prs.get(str(number), "").replace("\n", " ")
        out += ["", f"#### #{number}" + (f": {title}" if title else ""), ""]
        out += [follow_up_line(repo, f) for f in sorted(
            (f for f in items if f["pr"] == number),
            key=lambda f: (f["label"] != "blocking", int(f["id"][1:])))]
    return out


def follow_ups_body(repo, branch, items, prs):
    still = [f for f in items if f["status"] == "open"]
    done = [f for f in items if f["status"] != "open"]
    out = [f"Blocking and should-fix findings that were still open, or accepted, when their PRs "
           f"merged into `{branch}`. Questions are for each PR's reviewer and are not carried over.", "",
           "Every later PR into this branch is checked against each open finding by the automated "
           "review, and a finding is ticked when the PR that fixed it merges. Tick a finding by hand "
           "if it is dealt with another way, or untick it to reopen it. This issue closes when every "
           "finding is ticked, and reopens if a new one is added.", "",
           f"### Open ({len(still)})"]
    out += by_pr(repo, still, prs) or ["", "None."]
    if done:
        out += ["", f"<details><summary>Done ({len(done)})</summary>"]
        out += by_pr(repo, done, prs) + ["", "</details>"]
    # ">" escaped, so no title can end the HTML comment early
    hidden = json.dumps({"branch": branch, "prs": prs, "items": items},
                        separators=(",", ":")).replace(">", "\\u003e")
    return "\n".join(out) + f"\n\n{FOLLOW_UPS_MARKER}{hidden} -->"


def save_follow_ups(repo, branch, issue, items, prs):
    """Create or update the branch's follow-ups issue, open while any finding
    is open. Returns the issue."""
    body = unlink(repo, follow_ups_body(repo, branch, items, prs))
    state = "open" if any(f["status"] == "open" for f in items) else "closed"
    if issue:
        return api("PATCH", f"repos/{repo}/issues/{issue['number']}", {"body": body, "state": state})[0]
    issue = api("POST", f"repos/{repo}/issues", {"title": f"Follow-ups: {branch_name(branch)} staging branch",
                                                  "body": body,
                                                  "labels": [FOLLOW_UPS_LABEL]})[0]
    if state == "closed":
        issue = api("PATCH", f"repos/{repo}/issues/{issue['number']}", {"state": "closed"})[0]
    return issue


# --- Planning the review -----------------------------------------------------

def git(*args):
    return subprocess.run(["git", "-C", os.environ["SRC"], *args],
                          check=True, capture_output=True, text=True).stdout


def have_commit(sha):
    """True if the commit is in the clone, fetching it if needed: after a
    rebase or force-push, an earlier reviewed commit is on no branch."""
    def present():
        return subprocess.run(["git", "-C", os.environ["SRC"], "cat-file", "-e", f"{sha}^{{commit}}"],
                              capture_output=True).returncode == 0
    if not present():
        subprocess.run(["git", "-C", os.environ["SRC"], "fetch", "--quiet", "--no-tags", "origin", sha],
                       capture_output=True)
    return present()


def carried(reviewed, base, head):
    """The tree of the reviewed commit carried onto the base branch commit
    that head is built on, or None if it does not merge cleanly. Diffing it
    with head gives the author's changes since that review and nothing from
    the base branch, whether the author merged the base branch in, rebased
    onto it, or neither."""
    if not have_commit(reviewed):
        return None
    onto = git("merge-base", base, head).strip()
    r = subprocess.run(["git", "-C", os.environ["SRC"], "merge-tree", "--write-tree", onto, reviewed],
                       capture_output=True, text=True)
    return r.stdout.split("\n", 1)[0].strip() if r.returncode == 0 else None


def changed(*rng):
    """(path, changed lines) for each file the range changes."""
    files = []
    for line in git("diff", "--numstat", "--no-renames", *rng).splitlines():
        added, deleted, path = line.split("\t", 2)
        lines = 0 if added == "-" else int(added) + int(deleted)
        files.append((path, max(lines, 1)))
    return files


def split(files):
    """Files in path order, cut into parts of about PART_LINES changed lines,
    keeping each top-level directory in one part where it fits."""
    cap = PART_LINES
    groups = {}
    for path, n in files:
        groups.setdefault(path.split("/")[0], []).append((path, n))
    parts, part, size = [], [], 0
    for _, members in sorted(groups.items()):
        if part and size + sum(n for _, n in members) > cap:
            parts.append(part)
            part, size = [], 0
        for path, n in members:
            if part and size + n > cap:
                parts.append(part)
                part, size = [], 0
            part.append((path, n))
            size += n
    if part:
        parts.append(part)
    return parts or [[]]


def previous_review(repo, number):
    """The latest verdict on this PR, with every finding so far and its
    status. It may be for the current head, when the review is run again
    without a push. Open blockers become accepted if that verdict was
    overridden. None means there is no earlier review."""
    found = None
    for verdict, at, _ in verdicts(repo, number):
        if "findings" in verdict:
            found = (verdict, at)
    if not found:
        return None
    verdict, at = found
    register = verdict.get("register") or [
        {"id": f"B{k}", "label": "blocking", "check": f["check"], "title": f["title"],
         "where": f["where"], "sha": verdict["sha"], "status": "open"}
        for k, f in enumerate(verdict["findings"], 1)]
    blockers = [f for f in register if f["label"] == "blocking" and f["status"] == "open"]
    if blockers and override_valid(repo, number, at):
        for f in blockers:
            f["status"] = "accepted"
    return {"sha": verdict["sha"], "register": register,
            "sensitive": verdict["sensitive"], "triggers": verdict.get("triggers", []),
            "categories": verdict.get("categories", {}),
            "followups_fixed": verdict.get("followups_fixed", []),
            "history": verdict.get("history")}


def reply_parts(text):
    """(finding ID, reply text) for each finding a comment answers. A comment
    can answer several: each answer runs from its ID to the next one."""
    hits = list(REPLY.finditer(text or ""))
    return [(m.group(1), text[m.start():hits[k + 1].start() if k + 1 < len(hits) else len(text)].strip())
            for k, m in enumerate(hits)]


def may_reply(c, author):
    user = c.get("user") or {}
    if user.get("type") == "Bot" or user.get("login", "").endswith("[bot]"):
        return False
    return user.get("login") == author or c.get("author_association") in REPLIERS


def replies(repo, number, author, ids):
    """Replies to the findings in ids, oldest first, from the PR's comments,
    its review comments and its reviews: {id: [{by, at, url, text}]}."""
    comments = (get_all(f"repos/{repo}/issues/{number}/comments")
                + get_all(f"repos/{repo}/pulls/{number}/comments")
                + [dict(r, updated_at=r.get("submitted_at")) for r in get_all(f"repos/{repo}/pulls/{number}/reviews")])
    found = {}
    for c in comments:
        if not may_reply(c, author) or not c.get("updated_at"):
            continue
        for fid, text in reply_parts(c.get("body")):
            if fid in ids:
                found.setdefault(fid, []).append({
                    "by": c["user"]["login"], "at": c["updated_at"], "url": c.get("html_url"),
                    "text": text[:REPLY_CHARS] + (" [cut short]" if len(text) > REPLY_CHARS else "")})
    for fid in found:
        found[fid].sort(key=lambda r: r["at"])
    return found


def run_section(i, n, part, prev, full, recheck, review, total_files, followups=(), answers=None,
                again=False):
    """The end of the prompt for part i: what to review and where it is."""
    answers = answers or {}
    if again:
        mode = (f"Re-check of the open findings at `{prev['sha'][:7]}`, the last reviewed commit, "
                "which is still the PR head. Nothing has changed since that review, so there is no diff "
                "and no new finding to look for: the review was run again because of replies to "
                "earlier findings. Follow **Re-reviews** step 1 and **Replies to findings** above for "
                "each finding listed below.")
    elif not full:
        mode = (f"Re-review of the changes since `{prev['sha'][:7]}`, the last reviewed commit, "
                f"part {i} of {n}. The diff leaves out what came from the base branch, and files "
                "the PR no longer changes. "
                "Follow **Re-reviews** above.")
    elif prev:
        mode = (f"Full review, part {i} of {n}. The last reviewed commit, `{prev['sha'][:7]}`, no "
                "longer applies cleanly to the base branch, so every change is reviewed again. Also "
                "re-check the earlier findings listed below as in **Re-reviews** step 1, and do not "
                "report them again as new findings.")
    else:
        mode = f"Full review, part {i} of {n}."
    others = "other parts" if full else "other parts, or by earlier reviews"
    s = ["## This run", "", f"**Mode:** {mode}", "",
         f"**Your files:** {len(part)} files, {sum(k for _, k in part)} changed lines. Review only "
         f"these. The PR changes {total_files} files in all; the rest are covered by {others}.", ""]
    s += [f"- `{p}` ({k})" for p, k in part] or ["- none"]
    s += ["", "**Inputs:**", "",
          f"- PR metadata: {review}/pr.json (its file list can be cut short; use files.txt)",
          f"- Every file the PR changes, with its changed lines: {review}/files.txt",
          f"- The diff of your files: {review}/part-{i}.patch",
          f"- Upstream issue: {review}/issue.json",
          f"- Replies to earlier findings: {review}/replies.json",
          "- Source tree at PR head: the current working directory"]
    if full and not again:
        s += ["", "You own checks P1 and P4 for the whole PR: use pr.json, files.txt and the issue."
              if i == 1 else "Skip checks P1 and P4: part 1 covers them for the whole PR."]
    if recheck:
        s += ["", "**Earlier findings to re-check:**", ""]
        s += [f"- `{f['id']}` · {f['label']} · {f['check']} · {f['title']} · `{f['where']}`"
              + (f" · {len(answers[f['id']])} repl{'y' if len(answers[f['id']]) == 1 else 'ies'} in replies.json"
                 if answers.get(f["id"]) else "")
              for f in recheck]
    if followups:
        s += ["", "**Follow-ups from earlier PRs into this staging branch:**", ""]
        s += [f"- `{f['key']}` · {f['label']} · {f['check']} · {f['title']} · `{f['where']}`"
              for f in followups]
    return "\n".join(s) + "\n"


# --- Subcommands -------------------------------------------------------------

def size_check(repo, number, parts):
    """Stop before reviewing a PR too large to be what its author meant, unless
    someone has labelled it as intended."""
    lines = sum(n for part in parts for _, n in part)
    if len(parts) > MATRIX_LIMIT:
        fail([f"This review would need {len(parts)} parts of about {PART_LINES} changed lines "
              f"({lines} lines), more than the {MATRIX_LIMIT} jobs a workflow can run. "
              "Check the PR's base branch, or split the PR."])
    labels = {l["name"] for l in get(f"repos/{repo}/issues/{number}")["labels"]}
    if len(parts) > PART_GUARD and LARGE_LABEL not in labels:
        fail([f"This review would need {len(parts)} parts ({lines} changed lines), more than "
              f"{PART_GUARD}. Check that the PR's base branch is right. If the size is intended, "
              f"add the '{LARGE_LABEL}' label and use \"Re-run failed jobs\"."])


def plan():
    repo, number = os.environ["REPO"], int(os.environ["PR_NUMBER"])
    head, base = os.environ["HEAD_SHA"], os.environ["BASE_SHA"]
    review = Path(os.environ["REVIEW_DIR"])

    prev = previous_review(repo, number)
    # The same head as the last review: the review was run again by hand,
    # usually after replies, so only the open findings are re-checked.
    again = bool(prev) and prev["sha"] == head
    old = carried(prev["sha"], base, head) if prev and not again else None
    full = old is None and not again
    rng = [f"{base}...{head}"] if full else [old or head, head]
    all_files = changed(f"{base}...{head}")
    # A re-review covers only files the PR still changes against the base. A
    # file put back as it is on the base, by a revert for example, is no
    # longer part of the PR, so there is nothing in it to review.
    in_pr = {p for p, _ in all_files}
    touched = {p for p, _ in changed(*rng)}
    parts = split([f for f in changed(*rng) if f[0] in in_pr])
    size_check(repo, number, parts)
    # Replies to open findings.
    author = (json.loads((review / "pr.json").read_text()).get("author") or {}).get("login")
    open_ids = {f["id"] for f in prev["register"] if f["status"] == "open"} if prev else set()
    answers = replies(repo, number, author, open_ids) if open_ids else {}
    (review / "replies.json").write_text(json.dumps(answers, indent=1))
    (review / "files.txt").write_text("".join(f"{p}\t{n}\n" for p, n in all_files))

    # Every open blocker and should-fix finding is re-checked on every run, not
    # only those whose file changed: a fix is often somewhere else, such as a
    # test, the CHANGELOG, a caller or a commit message. Each goes to the part
    # that has its file, or else to the part with the fewest re-checks so far.
    part_of = {path: i for i, part in enumerate(parts, 1) for path, _ in part}
    recheck = {i: [] for i in range(1, len(parts) + 1)}
    # Open questions are re-checked when this run's commits touch their file,
    # so one about a change the PR has since undone can be resolved.
    # Any open finding with a reply is re-checked too, and on a run again at
    # the same head every open finding is.
    for f in prev["register"] if prev else []:
        path = f["where"].split(":")[0]
        if f["status"] == "open" and (again or f["id"] in answers or f["label"] in ("blocking", "should-fix")
                                      or (f["label"] == "question" and path in touched)):
            f["part"] = part_of.get(path) or min(recheck, key=lambda i: (len(recheck[i]), i))
            recheck[f["part"]].append(f)

    # Every open follow-up from earlier PRs into this staging branch is checked
    # on every run, wherever its fix might be: by the part that has its file,
    # or else by the part with the fewest checks so far.
    followups = {i: [] for i in recheck}
    issue = None
    if os.environ.get("BASE_REF", "").startswith("staging/") and not again:
        issue, items, _ = follow_ups_issue(repo, os.environ["BASE_REF"])
        for f in items:
            if f["status"] == "open":
                path = f["where"].split(":")[0]
                i = part_of.get(path) or min(
                    followups, key=lambda k: (len(recheck[k]) + len(followups[k]), k))
                followups[i].append(f)

    for i, part in enumerate(parts, 1):
        paths = [p for p, _ in part]
        diff = git("diff", "--no-color", "--no-renames", *rng, "--", *paths) if paths else ""
        (review / f"part-{i}.patch").write_text(diff)
        (review / f"part-{i}.md").write_text(
            run_section(i, len(parts), part, prev, full, recheck[i], review, len(all_files), followups[i],
                        answers, again))
    (review / "plan.json").write_text(json.dumps({
        "parts": len(parts), "previous": prev, "full": full, "again": again,
        "files": sum(len(part) for part in parts),
        "followups": {f["key"]: i for i, fs in followups.items() for f in fs},
        "followups_issue": issue["html_url"] if issue else None}))

    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        out.write(f"parts={json.dumps(list(range(1, len(parts) + 1)))}\n")
    kind = ("re-check of the open findings after replies" if again
            else f"re-review since {prev['sha'][:7]}" if not full
            else f"full review (since {prev['sha'][:7]} does not apply cleanly)" if prev else "full review")
    print(f"{kind}: {len(parts)} part(s): " + ", ".join(
        f"{len(p)} files/{sum(k for _, k in p)} lines" for p in parts))
    if answers:
        print("Replies to " + ", ".join(sorted(answers, key=lambda k: ("BSQ".index(k[0]), int(k[1:])))))
    checks = sum(len(fs) for fs in followups.values())
    if checks:
        print(f"Checking {checks} follow-up(s) from earlier PRs: {issue['html_url']}")


def part_result(results, i):
    """Part i's report, parsed verdict and output folder, from its latest
    attempt that has a verdict."""
    attempts = sorted(results.glob(f"result-part-{i}-attempt*"),
                      key=lambda d: int(d.name.rsplit("attempt", 1)[1]), reverse=True)
    for d in attempts:
        try:
            report = json.loads((d / "result.json").read_text()).get("result", "")
            return report, json.loads(re.findall(JSON_BLOCK, report, re.S)[-1]), d
        except Exception:
            continue
    return None


def changed_lines(patch):
    """(patch line, file, line in the new file or None) for each added or
    removed line in a patch."""
    lines, path, new, in_hunk = [], None, 0, False
    for no, line in enumerate(patch.read_text().splitlines(), 1):
        if line.startswith("diff --git "):
            path, in_hunk = line.rsplit(" b/", 1)[1], False
        elif line.startswith("@@"):
            new, in_hunk = int(re.search(r"\+(\d+)", line).group(1)), True
        elif not in_hunk or line.startswith("\\"):
            continue
        elif line.startswith("+"):
            lines.append((no, path, new))
            new += 1
        elif line.startswith("-"):
            lines.append((no, path, None))
        else:
            new += 1
    return lines


def reads(stream):
    """(file, first line, last line) for each Read the review made that did
    not fail."""
    made, failed = {}, set()
    for raw in stream.read_text().splitlines():
        try:
            msg = json.loads(raw)
            content = msg["message"]["content"]
        except (ValueError, KeyError, TypeError):
            continue
        for c in content if isinstance(content, list) else []:
            if msg.get("type") == "assistant" and c.get("type") == "tool_use" and c.get("name") == "Read":
                args = c.get("input") or {}
                first = int(args.get("offset") or 1)
                made[c["id"]] = (str(args.get("file_path", "")), first,
                                 first + int(args.get("limit") or 2000) - 1)
            elif msg.get("type") == "user" and c.get("type") == "tool_result" and c.get("is_error"):
                failed.add(c.get("tool_use_id"))
    return [r for k, r in made.items() if k not in failed]


def coverage(patch, stream):
    """How much of a part's changed code its review opened, in the patch or in
    the source file: (share of changed lines, files never opened, files)."""
    lines, ranges = changed_lines(patch), reads(stream)

    def seen(no, path, new):
        return any((f.endswith("/" + patch.name) and a <= no <= b)
                   or (new is not None and f.endswith("/" + path) and a <= new <= b)
                   for f, a, b in ranges)

    if not lines:
        return None
    hits = [(line[1], seen(*line)) for line in lines]
    opened = {}
    for path, hit in hits:
        opened[path] = opened.get(path, False) or hit
    share = sum(1 for _, hit in hits if hit) / len(hits)
    return share, sum(1 for o in opened.values() if not o), len(opened)


def label_of(f):
    label = str(f.get("label", "")).lower().replace("_", "-").replace(" ", "-")
    return label if label in LETTERS else None


FINDING_HEAD = re.compile(r"^\*\*\[([^\]]+)\]\s*(.+?)\*\*\s*$")


def summary_html(text):
    """Markdown title text as HTML for a <summary>, which GitHub does not
    render as Markdown."""
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(text, quote=False))


def fold_findings(text):
    """Fold each finding of a report under its own heading line, e.g.
    "S11 · should-fix · C3 · title". A finding runs from its bold
    "**[ID] ...**" line to the next finding, heading or the end, and code
    fences inside it are kept whole."""
    out, block, fence = [], None, None

    def close():
        if block:
            head, body = block
            out.extend([f"<details><summary><b>{html.escape(head[0])}</b> · {summary_html(head[1])}</summary>",
                        "", *"\n".join(body).strip("\n").split("\n"), "", "</details>", ""])

    for line in text.split("\n"):
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence):
                fence = None
        elif stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
        else:
            m = FINDING_HEAD.match(line)
            if m or re.match(r"#{1,6} ", line):
                close()
                block = ((m.group(1), m.group(2)), []) if m else None
                if m:
                    continue
        if block:
            block[1].append(line)
        else:
            out.append(line)
    close()
    return "\n".join(out).strip()


def part_body(i, n, report, ids, found):
    """Part i's report, folded, with its own finding numbers replaced by the
    PR-wide ones. The part's heading line lists those numbers, and each
    finding is folded on its own."""
    text = unlink_bare(re.sub(JSON_BLOCK, "", report, flags=re.S).strip())
    text = re.sub(r"^#{2,3} ", "#### ", text, flags=re.M)
    text = re.sub(r"\bF-\d+\b", lambda m: ids.get(m.group(0), m.group(0)), text)
    listed = ", ".join(f["id"] for f in found)
    head = f"Part {i} of {n}: {counts_text(found)}" + (f" · {listed}" if listed else "")
    return f"<details><summary>{head}</summary>\n\n{fold_findings(text)}\n\n</details>"


def counts_text(found):
    n = {label: sum(1 for f in found if f["label"] == label) for label in LETTERS}
    return f"{n['blocking']} blocking, {n['should-fix']} should fix, {questions(n['question'])}"


def questions(k):
    return f"{k} question" + ("" if k == 1 else "s")


def where_link(repo, f):
    path, _, line = f["where"].partition(":")
    if not path:
        return ""
    url = f"https://github.com/{repo}/blob/{f['sha']}/{path}" + (f"#L{line}" if line.isdigit() else "")
    return f"[`{path.rsplit('/', 1)[-1]}{':' + line if line else ''}`]({url})"


def reload_link(url):
    """A link from the summary to a comment on the same PR, made to load the
    page again. A link that only changes the #fragment highlights the comment
    but does not scroll to it; a page load does."""
    if not url or "#" not in url:
        return url
    page, fragment = url.split("#", 1)
    return f"{page}{'&' if '?' in page else '?'}from=summary#{fragment}"


def report_link(f):
    label = f"`{f['sha'][:7]}`" + (f" · part {f['report_part']}" if f.get("report_part") else "")
    return f"[{label}]({reload_link(f['link'])})" if f.get("link") else label


def cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def findings_table(repo, rows):
    """Open findings: what still needs the author or the reviewer."""
    out = ["| ID | Check | Finding | Where | Report |", "| --- | --- | --- | --- | --- |"]
    for f in rows:
        fid = f"**{f['id']}**" + (" (accepted)" if f["status"] == "accepted" else "")
        out.append(f"| {fid} | {f['check']} | {cell(f['title'])} | {where_link(repo, f)} | {report_link(f)} |")
    return out


def resolved_table(rows):
    out = ["| ID | Finding | Resolved |", "| --- | --- | --- |"]
    for f in rows:
        how = (f"answered by a [reply]({reload_link(f['answered_by'])})" if f.get("answered_by") else "answered by a reply"
               ) if f["status"] == "answered" else f"fixed in `{f.get('fixed_in', '')[:7]}`"
        out.append(f"| **{f['id']}** | ~~{cell(f['title'])}~~ | {how} |")
    return out


def ids_text(ids, limit=8):
    """Finding IDs as text, or a count when there are many."""
    if not ids:
        return "nothing"
    if len(ids) <= limit:
        return " ".join(ids)
    blocking = sum(1 for i in ids if i.startswith("B"))
    return f"{len(ids)}" + (f" ({blocking} blocking)" if blocking else "")


def when_text(at):
    try:
        return datetime.fromisoformat(at.replace("Z", "+00:00")).strftime("%-d %b %H:%M")
    except (ValueError, AttributeError):
        return ""


def by_id(f):
    return "BSQ".index(f["id"][0]), int(f["id"][1:])


def history_table(register, history):
    out = ["| Commit | When (UTC) | Kind | Raised | Resolved |", "| --- | --- | --- | --- | --- |"]
    for h in reversed(history):
        short = h["sha"][:7]
        # A re-check after replies reviews the same commit as the review
        # before it, so it raises nothing, and findings answered by replies
        # belong to the review that answered them.
        again = h.get("kind") == "replies"
        raised = [] if again else [f["id"] for f in sorted(register, key=by_id) if f["sha"][:7] == short]
        resolved = [f["id"] for f in sorted(register, key=by_id)
                    if (f.get("answered_at") == h.get("at") if f["status"] == "answered"
                        else not again and f.get("fixed_in", "")[:7] == short)]
        kind = "after replies" if again else h.get("kind", "")
        out.append(f"| `{short}` | {when_text(h.get('at'))} | {kind} "
                   f"| {ids_text(raised)} | {ids_text(resolved)} |")
    return out


def sensitive_section(verdict):
    """One chip per category, and the triggers folded under each, so a PR
    that touches many areas still gets a short section. Triggers from
    reviews before categories existed are listed apart."""
    cats = verdict["categories"]
    named = {t for why in cats.values() for t in why}
    loose = [t for t in verdict["triggers"] if t not in named]
    head = "**Sensitive:** " + (" ".join(f"`{SENSITIVE_LABEL}:{c}`" for c in cats) or "yes")
    groups = list(cats.items()) + ([("not categorised", loose)] if loose else [])
    if not groups:
        return head
    total = sum(len(why) for _, why in groups)
    lines = [head, "", f"<details><summary>Why it is sensitive: {len(cats)} categories, "
                       f"{total} trigger{'s' if total != 1 else ''}</summary>", ""]
    for c, why in groups:
        lines += [f"<details><summary><b>{html.escape(c)}</b>: {len(why)} "
                  f"trigger{'s' if len(why) != 1 else ''}</summary>", "", *[f"- {t}" for t in why], "",
                  "</details>", ""]
    return "\n".join(lines + ["</details>"])


def seed_history(repo, number, register):
    """The review history of a PR whose last verdict predates it, from the
    headings of its earlier full-reports comments."""
    seen, history = set(), []
    for c in get_all(f"repos/{repo}/issues/{number}/comments"):
        m = LEGACY_REPORT.search(c["body"]) if c["user"]["login"] == ACTIONS_BOT else None
        if m and m.group(1)[:7] not in seen:
            seen.add(m.group(1)[:7])
            history.append({"sha": m.group(1)[:7], "at": c["created_at"],
                            "kind": "full" if not history else "review"})
    return history


def set_summary(repo, number, pr, section):
    """Write the summary into the gate's section of the PR description,
    adding the section below the author's text the first time. Returns False
    if the description could not be changed."""
    body = pr.get("body") or ""
    block = f"{SUMMARY_START}\n{unlink(repo, section)}\n{SUMMARY_END}"
    if SUMMARY_START in body and SUMMARY_END in body:
        new = body[:body.index(SUMMARY_START)] + block + body[body.index(SUMMARY_END) + len(SUMMARY_END):]
    else:
        new = (body.rstrip() + "\n\n---\n\n" if body.strip() else "") + block
    try:
        api("PATCH", f"repos/{repo}/pulls/{number}", {"body": new})
        return True
    except Exception as e:
        print(f"::warning::Could not write the summary into the PR description: {e}")
        return False


def summary_of(body):
    """The gate's section of a PR description, or None."""
    body = body or ""
    if SUMMARY_START not in body or SUMMARY_END not in body:
        return None
    return body[body.index(SUMMARY_START) + len(SUMMARY_START):body.index(SUMMARY_END)].strip()


def linked_comments(register):
    """The report comments that the summary's open findings link to."""
    return {int(m.group(1)) for f in register if f["status"] in ("open", "accepted")
            for m in [re.search(r"#issuecomment-(\d+)", f.get("link") or "")] if m}


def hide_outdated(repo, number, keep):
    """Collapse the gate's earlier report comments as outdated: they stay on
    the PR, one click away, but no longer fill its conversation. Comments in
    keep are shown, and shown again if an earlier review hid them, because a
    link to a hidden comment does not open it."""
    reports = {c["node_id"]: c["id"] in keep for c in get_all(f"repos/{repo}/issues/{number}/comments")
               if c["user"]["login"] == ACTIONS_BOT and MARKER not in c["body"] and OUTDATED.search(c["body"])}
    nodes = list(reports)
    hidden = shown = 0
    for k in range(0, len(nodes), 100):
        try:
            found = graphql("query($ids: [ID!]!) { nodes(ids: $ids) { ... on IssueComment { id isMinimized } } }",
                            ids=nodes[k:k + 100])
            for n in (found.get("data") or {}).get("nodes") or []:
                if n and not reports.get(n["id"]) and not n.get("isMinimized"):
                    graphql("mutation($id: ID!) { minimizeComment(input: {subjectId: $id, classifier: OUTDATED})"
                            " { minimizedComment { isMinimized } } }", id=n["id"])
                    hidden += 1
                elif n and reports.get(n["id"]) and n.get("isMinimized"):
                    graphql("mutation($id: ID!) { unminimizeComment(input: {subjectId: $id})"
                            " { unminimizedComment { isMinimized } } }", id=n["id"])
                    shown += 1
        except Exception as e:
            print(f"::warning::Could not hide earlier reports as outdated: {e}")
            return
    if hidden:
        print(f"Hid {hidden} earlier comment(s) as outdated.")
    if shown:
        print(f"Showed {shown} earlier report(s) again: open findings link to them.")


def post_verdict():
    repo, number = os.environ["REPO"], int(os.environ["PR_NUMBER"])
    sha = os.environ["HEAD_SHA"]
    action = os.environ.get("EVENT_ACTION", "")
    review = Path(os.environ["REVIEW_DIR"])

    planned = json.loads((review / "plan.json").read_text())
    prev, n, full = planned["previous"], planned["parts"], planned.get("full", not planned["previous"])
    again = planned.get("again", False)
    answers = json.loads((review / "replies.json").read_text()) if (review / "replies.json").exists() else {}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results = {i: part_result(review / "results", i) for i in range(1, n + 1)}
    missing = [str(i) for i, r in results.items() if r is None]
    if missing:
        comment(repo, number, f"Automated review for `{sha[:7]}`: part {', '.join(missing)} of {n} "
                              "did not produce a valid verdict. Use \"Re-run failed jobs\"; only the "
                              "failed parts run again.")
        fail([f"No valid verdict from part {', '.join(missing)} of {n}"])

    register = prev["register"] if prev else []
    for f in register:
        part = f.pop("part", None)
        state = (results[part][1].get("previous") or {}).get(f["id"]) if part and f["status"] == "open" else None
        if state == "fixed":
            f["status"], f["fixed_in"] = "fixed", sha
        elif state == "answered" and answers.get(f["id"]):
            # Only a finding that has a reply can be answered.
            f["status"], f["answered_at"], f["answered_in"] = "answered", now, sha
            f["answered_by"] = answers[f["id"]][-1].get("url")
    resolved_now = [f["id"] for f in sorted(register, key=by_id)
                    if f.get("fixed_in") == sha and f["status"] == "fixed" or f.get("answered_at") == now]
    # Follow-ups from earlier PRs that this PR fixes, kept across re-reviews:
    # a later check of one overrides an earlier one.
    fixes = set(prev.get("followups_fixed", [])) if prev else set()
    for key, part in planned.get("followups", {}).items():
        state = (results[part][1].get("previous") or {}).get(key)
        if state == "fixed":
            fixes.add(key)
        elif state == "open":
            fixes.discard(key)
    earlier = [(v, cid) for v, _, cid in verdicts(repo, number) if "register" in v]
    used = register + [f for v, _ in earlier for f in v["register"]]
    last = {letter: max([int(f["id"][1:]) for f in used if f["id"][0] == letter]
                        + [v.get("last", {}).get(letter, 0) for v, _ in earlier], default=0)
            for letter in LETTERS.values()}

    # Once a PR is sensitive it stays so, and categories are only added.
    sensitive = bool(prev and prev["sensitive"])
    triggers = list(prev["triggers"]) if prev else []
    categories = {c: list(t) for c, t in (prev or {}).get("categories", {}).items()}
    found, ids = {}, {}
    for i, (_, v, _) in results.items():
        listed = [f for f in v.get("findings") or [] if isinstance(f, dict) and label_of(f)]
        listed += [{"label": "blocking"}] * (int(v.get("blocking", 0))
                                             - sum(1 for f in listed if label_of(f) == "blocking"))
        found[i], ids[i] = [], {}
        for f in listed:
            letter = LETTERS[label_of(f)]
            last[letter] += 1
            new = {"id": f"{letter}{last[letter]}", "label": label_of(f), "check": str(f.get("check", "")),
                   "title": unlink_bare(str(f.get("title") or "not listed; see the report")),
                   "where": str(f.get("where", "")), "sha": sha, "status": "open", "report_part": i}
            if f.get("ref"):
                ids[i][str(f["ref"])] = new["id"]
            found[i].append(new)
        hit = v.get("sensitive_categories") if isinstance(v.get("sensitive_categories"), dict) else {}
        for c, why in hit.items():
            why = [unlink_bare(str(t)) for t in why] if isinstance(why, list) else [unlink_bare(str(why))]
            if c in SENSITIVE_CATEGORIES:
                categories.setdefault(c, [])
                categories[c] += [t for t in why if t not in categories[c]]
            triggers += [t for t in why if t not in triggers]
        sensitive |= bool(v.get("sensitive")) or bool(hit)
        triggers += [t for t in map(unlink_bare, map(str, v.get("sensitive_triggers", []))) if t not in triggers]

    # The full reports, headed with what this review did, so each one still
    # reads as a line of history once a later review hides it.
    raised_now = [f["id"] for i in found for f in found[i]]
    kind = "Re-check after replies" if again else "Full review" if full else "Re-review"
    files = planned.get("files")
    did = (f"{kind} of `{sha[:7]}`" + (f" · {files} file{'s' if files != 1 else ''}" if files is not None else "")
           + (f" in {n} parts" if n > 1 else "")
           + f" · raised {ids_text(raised_now)}, resolved {ids_text(resolved_now)}")
    reports, chunk = [], []
    for i, (report, _, _) in results.items():
        text = part_body(i, n, report, ids[i], found[i])
        if chunk and len("\n\n".join(chunk + [text])) > MAX_COMMENT:
            reports.append(chunk)
            chunk = []
        chunk.append(text)
    reports.append(chunk)
    part_link, posted = {}, set()
    for k, texts in enumerate(reports, 1):
        head = f"### {did}" + (f" (reports {k} of {len(reports)})" if len(reports) > 1 else "")
        made = comment(repo, number, "\n\n".join([head] + texts + [REPORT_MARKER])[:MAX_COMMENT])
        posted.add(made["id"])
        part_link.update({int(re.search(r"Part (\d+) of", t).group(1)): made["html_url"] for t in texts})
    for i, new in found.items():
        for f in new:
            f["link"] = part_link[i]
        register += new

    history = (prev or {}).get("history") or (seed_history(repo, number, register) if prev else [])
    # A re-check after replies is added to the history of the same commit; any
    # other review of a commit already listed replaces it.
    history = [h for h in history if again or h["sha"][:7] != sha[:7]] + [
        {"sha": sha, "at": now, "kind": "replies" if again else "full" if full else "re-review",
         "parts": n, "files": files}]

    blockers = [f for f in register if f["label"] == "blocking" and f["status"] == "open"]
    verdict = {"pr": number, "sha": sha, "blocking": len(blockers), "sensitive": sensitive,
               "triggers": triggers,
               "categories": {c: categories[c] for c in SENSITIVE_CATEGORIES if c in categories},
               "findings": [{k: f[k] for k in ("id", "check", "title", "where")} for f in blockers],
               "accepted": [f["id"] for f in register if f["status"] == "accepted"],
               "register": register, "last": last,
               "followups_fixed": sorted(fixes, key=lambda k: (int(k.split()[0][1:]), k)),
               "history": history}

    pr = get(f"repos/{repo}/pulls/{number}")
    labels = {l["name"] for l in pr["labels"]}
    if action == "synchronize" and IN_REVIEW_LABEL in labels and not again:
        remove_label(repo, number, OVERRIDE_LABEL)

    # The summary: a status line, then only what still needs someone, with
    # everything settled folded away.
    still = {label: sum(1 for f in register if f["label"] == label and f["status"] in ("open", "accepted"))
             for label in LETTERS}
    rest = f"{still['should-fix']} should fix · {questions(still['question'])}"
    counts = (f"{len(blockers)} blocking to fix · {rest}" if blockers else f"nothing blocking · {rest}")
    status = (f"**Blocked:** {counts}." if blockers else f"**Ready for a human reviewer:** {counts}.")
    behind = pr["head"]["sha"] != sha
    reviewed = (f"Reviewed `{sha[:7]}`" + (", and a newer commit is being reviewed" if behind
                                          else ", the current head")
                + f" · {len(history)} review{'s' if len(history) != 1 else ''} so far · "
                  f"[latest full reports]({reload_link(part_link[1])})")
    summary = ["## Automated review", "", f"> {status}", f"> _{reviewed}_"]
    if sensitive:
        summary += ["", sensitive_section(verdict)]
    if fixes:
        where = (f"[follow-ups issue]({planned['followups_issue']})" if planned.get("followups_issue")
                 else "follow-ups issue")
        summary += ["", f"**Fixes follow-ups from earlier PRs:** {', '.join(verdict['followups_fixed'])}. "
                        f"They are ticked in the staging branch's {where} when this PR merges."]
    headings = {"blocking": "Blocking", "should-fix": "Should fix", "question": "Questions for the reviewer"}
    for label, heading in headings.items():
        rows = sorted((f for f in register if f["label"] == label and f["status"] in ("open", "accepted")),
                      key=lambda f: int(f["id"][1:]))
        if rows:
            summary += ["", f"### {heading} ({len(rows)})", ""] + findings_table(repo, rows)
    done = sorted((f for f in register if f["status"] in ("fixed", "answered")), key=by_id)
    if done:
        k = {label: sum(1 for f in done if f["label"] == label) for label in LETTERS}
        parts_text = ", ".join(t for t in (f"{k['blocking']} blocking" if k["blocking"] else "",
                                           f"{k['should-fix']} should fix" if k["should-fix"] else "",
                                           questions(k["question"]) if k["question"] else "") if t)
        summary += ["", f"<details><summary>Resolved ({len(done)}): {parts_text}</summary>", "",
                    *resolved_table(done), "", "</details>"]
    summary += ["", f"<details><summary>Review history ({len(history)})</summary>", "",
                *history_table(register, history), "", "</details>"]
    summary += ["", "<details><summary>How much each part of the last review read</summary>", "",
                "The share of its changed lines each part opened, in the diff or the source file.", ""]
    for i, (_, v, out) in results.items():
        stream = out / "stream.jsonl"
        if not stream.exists():
            text = "unknown, no record of its steps"
        else:
            c = coverage(review / f"part-{i}.patch", stream)
            text = "no changed lines" if c is None else f"{c[0]:.0%}, {c[2] - c[1]} of {c[2]} files opened"
        skipped = unlink_bare(", ".join(str(s) for s in v.get("not_assessed") or []))
        summary.append(f"- Part {i}: {text}" + (f". Not assessed: {skipped}" if skipped else ""))
    summary += ["", "</details>"]
    section = "\n".join(summary)

    # The signed verdict stays in one comment, edited in place. The summary
    # goes in the PR description, where it is the first thing on the page; if
    # that cannot be written, the comment carries the whole summary instead.
    in_description = set_summary(repo, number, pr, section)
    signed = {"verdict": verdict, "token": oidc_token(audience(verdict))}
    shown = (f"**Automated review of `{sha[:7]}`:** {counts}. The summary is in the PR description."
             if in_description else section)
    body = shown + f"\n\n_Reviewed commit `{sha[:7]}`._\n{MARKER}{json.dumps(signed)} -->"
    if earlier:
        edit_comment(repo, earlier[-1][1], body)
        keep = posted | {earlier[-1][1]}
    else:
        keep = posted | {comment(repo, number, body)["id"]}
    # Reports that open findings link to stay visible, so the links work.
    hide_outdated(repo, number, keep | linked_comments(register))

    # Labels change only where the result differs, so a re-review with the
    # same outcome leaves them alone.
    if verdict["sensitive"]:
        want = [SENSITIVE_LABEL] + [f"{SENSITIVE_LABEL}:{c}" for c in verdict["categories"]]
        for c in verdict["categories"]:
            if f"{SENSITIVE_LABEL}:{c}" not in labels:
                ensure_label(repo, f"{SENSITIVE_LABEL}:{c}", SENSITIVE_CATEGORIES[c])
        if [l for l in want if l not in labels]:
            add_labels(repo, number, [l for l in want if l not in labels])
    elif SENSITIVE_LABEL in labels:
        remove_label(repo, number, SENSITIVE_LABEL)

    if verdict["blocking"] == 0 and IN_REVIEW_LABEL not in labels:
        add_labels(repo, number, [IN_REVIEW_LABEL])
    elif verdict["blocking"] > 0 and IN_REVIEW_LABEL in labels:
        remove_label(repo, number, IN_REVIEW_LABEL)


def check_verdict():
    repo, number = os.environ["REPO"], int(os.environ["PR_NUMBER"])
    sha = os.environ["HEAD_SHA"]
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        section = summary_of(get(f"repos/{repo}/pulls/{number}").get("body"))
        if section:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
                out.write(section + "\n")
    found = find_verdict(repo, number, sha)
    if not found:
        fail([f"No automated review verdict for head commit {sha[:7]}."])
    verdict, at = found
    if verdict["blocking"] > 0 and not override_valid(repo, number, at):
        fail([f"Automated review reported {verdict['blocking']} blocking finding(s). Fix them, or someone "
              f"who has not contributed to this PR adds the '{OVERRIDE_LABEL}' label with a reason, "
              "then re-run this job."])
    print(f"Verdict OK for {sha[:7]}: blocking={verdict['blocking']}")


def follow_ups():
    """For each PR merged into a staging branch and not yet recorded, oldest
    merge first: tick the follow-ups its last verdict fixed, add the findings
    it left open or accepted, then label the PR as recorded. Adding a finding
    twice is harmless, so a run that stops part way can simply run again."""
    repo = os.environ["REPO"]
    merged = sorted((p for p in get_all(f"repos/{repo}/pulls?state=closed")
                     if p["merged_at"] and p["base"]["ref"].startswith("staging/")
                     and RECORDED_LABEL not in {l["name"] for l in p["labels"]}),
                    key=lambda p: p["merged_at"])
    if not merged:
        print("No newly merged PRs into staging branches.")
        return
    ensure_label(repo, FOLLOW_UPS_LABEL, "Findings left open when PRs merged into a staging branch",
                 FOLLOW_UPS_COLOR)
    ensure_label(repo, RECORDED_LABEL, "This PR's open findings are in its staging branch's follow-ups issue",
                 FOLLOW_UPS_COLOR)
    issues = {}
    for pr in merged:
        number, branch = pr["number"], pr["base"]["ref"]
        if branch not in issues:
            issues[branch] = follow_ups_issue(repo, branch)
        issue, items, prs = issues[branch]
        found = find_verdict(repo, number, pr["head"]["sha"])
        if not found:
            latest = list(verdicts(repo, number))
            found = latest[-1][:2] if latest else None
        if not found:
            print(f"::warning::#{number} merged into {branch} with no automated review verdict; "
                  "nothing to record.")
        else:
            verdict = found[0]
            fixed = set(verdict.get("followups_fixed", []))
            ticked = 0
            for f in items:
                if f["key"] in fixed and f["status"] == "open":
                    f["status"], f["fixed_by"] = "fixed", number
                    ticked += 1
            known = {f["key"] for f in items}
            # Questions are for the PR's reviewer: approving the PR answers them.
            new = [f for f in verdict.get("register", []) if f["status"] in ("open", "accepted")
                   and f["label"] in ("blocking", "should-fix")
                   and f"#{number} {f['id']}" not in known]
            # A blocker still open at merge was overridden, or the merge bypassed the gate.
            items += [{"key": f"#{number} {f['id']}", "pr": number, "id": f["id"], "label": f["label"],
                       "check": f["check"], "title": f["title"], "where": f["where"], "sha": f["sha"],
                       "link": f.get("link"), "status": "open",
                       "accepted": f["label"] == "blocking"} for f in new]
            if new:
                prs[str(number)] = pr["title"]
            if issue or items:
                issue = save_follow_ups(repo, branch, issue, items, prs)
                issues[branch] = (issue, items, prs)
            print(f"#{number} into {branch}: {len(new)} follow-up(s) added, "
                  f"{ticked} ticked as fixed" + (f": {issue['html_url']}" if issue else ""))
        add_labels(repo, number, [RECORDED_LABEL])


if __name__ == "__main__":
    commands = {"plan": plan, "post-verdict": post_verdict, "check-verdict": check_verdict,
                "follow-ups": follow_ups}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        fail([f"usage: gate.py {{{'|'.join(commands)}}}"])
    commands[sys.argv[1]]()
