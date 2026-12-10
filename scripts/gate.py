#!/usr/bin/env python3
"""Review gate logic for PRs into staging/* branches of stroomworks/stroom.

Subcommands:
  plan           Before the Claude review: choose a full review or a review of
                 the changes since the last verdict, and split the files into
                 parts, one Claude run each.
  post-verdict   After the Claude review: combine the parts, post the report,
                 and label the PR ('in-review' if there are no blocking
                 findings).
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
import html
import json
import os
import re
import subprocess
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
WORK_ITEM_LABEL = "work-item"
MAX_COMMENT = 60000
PART_LINES = int(os.environ.get("PART_LINES", "6000"))
MAX_PARTS = 10
JSON_BLOCK = r"```json\s*(\{.*?\})\s*```"
LETTERS = {"blocking": "B", "should-fix": "S", "question": "Q"}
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


def verdicts(repo, number):
    """Authentic verdicts on this PR, oldest first, as (verdict, time, comment
    id). The time is when the comment was last edited, because each review
    rewrites the same summary comment."""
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


def ensure_label(repo, name, description):
    """Create the label with a description if the repository lacks it."""
    try:
        api("POST", f"repos/{repo}/labels", {"name": name, "color": SENSITIVE_COLOR,
                                              "description": description[:100]})
    except Exception:
        pass  # it exists already


def remove_label(repo, number, label):
    try:
        api("DELETE", f"repos/{repo}/issues/{number}/labels/{label}")
    except Exception:
        pass


def comment(repo, number, body):
    return api("POST", f"repos/{repo}/issues/{number}/comments", {"body": body})[0]


def edit_comment(repo, comment_id, body):
    api("PATCH", f"repos/{repo}/issues/comments/{comment_id}", {"body": body})


def fail(messages):
    for m in messages:
        print(f"::error::{m}")
    sys.exit(1)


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
    total = sum(n for _, n in files)
    cap = max(PART_LINES, -(-total // MAX_PARTS))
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


def previous_review(repo, number, head, base_ref):
    """The latest verdict on an earlier commit of this PR, with every finding
    so far and its status. Open blockers become accepted if the gatekeeper
    overrode that verdict. None means there is no earlier review."""
    found = None
    for verdict, at, _ in verdicts(repo, number):
        if verdict["sha"] != head and "findings" in verdict:
            found = (verdict, at)
    if not found:
        return None
    verdict, at = found
    register = verdict.get("register") or [
        {"id": f"B{k}", "label": "blocking", "check": f["check"], "title": f["title"],
         "where": f["where"], "sha": verdict["sha"], "status": "open"}
        for k, f in enumerate(verdict["findings"], 1)]
    blockers = [f for f in register if f["label"] == "blocking" and f["status"] == "open"]
    if blockers and override_valid(repo, number, gatekeeper_for(base_ref), at):
        for f in blockers:
            f["status"] = "accepted"
    return {"sha": verdict["sha"], "register": register,
            "sensitive": verdict["sensitive"], "triggers": verdict.get("triggers", []),
            "categories": verdict.get("categories", {})}


def run_section(i, n, part, prev, full, recheck, review, total_files):
    """The end of the prompt for part i: what to review and where it is."""
    if not full:
        mode = (f"Re-review of the changes since `{prev['sha'][:7]}`, the last reviewed commit, "
                f"part {i} of {n}. The diff leaves out what came from the base branch. "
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
          "- Source tree at PR head: the current working directory"]
    if full:
        s += ["", "You own checks P1 and P4 for the whole PR: use pr.json, files.txt and the issue."
              if i == 1 else "Skip checks P1 and P4: part 1 covers them for the whole PR."]
    if recheck:
        s += ["", "**Earlier findings to re-check:**", ""]
        s += [f"- `{f['id']}` · {f['label']} · {f['check']} · {f['title']} · `{f['where']}`"
              for f in recheck]
    return "\n".join(s) + "\n"


# --- Subcommands -------------------------------------------------------------

def plan():
    repo, number = os.environ["REPO"], int(os.environ["PR_NUMBER"])
    head, base, base_ref = os.environ["HEAD_SHA"], os.environ["BASE_SHA"], os.environ["BASE_REF"]
    review = Path(os.environ["REVIEW_DIR"])

    prev = previous_review(repo, number, head, base_ref)
    old = carried(prev["sha"], base, head) if prev else None
    full = old is None
    rng = [f"{base}...{head}"] if full else [old, head]
    all_files = changed(f"{base}...{head}")
    parts = split(changed(*rng))
    (review / "files.txt").write_text("".join(f"{p}\t{n}\n" for p, n in all_files))

    part_of = {path: i for i, part in enumerate(parts, 1) for path, _ in part}
    recheck = {i: [] for i in range(1, len(parts) + 1)}
    for f in prev["register"] if prev else []:
        path = f["where"].split(":")[0]
        if f["status"] == "open" and (f["label"] == "blocking"
                                      or (f["label"] == "should-fix" and path in part_of)):
            f["part"] = part_of.get(path, 1)
            recheck[f["part"]].append(f)

    for i, part in enumerate(parts, 1):
        paths = [p for p, _ in part]
        diff = git("diff", "--no-color", "--no-renames", *rng, "--", *paths) if paths else ""
        (review / f"part-{i}.patch").write_text(diff)
        (review / f"part-{i}.md").write_text(
            run_section(i, len(parts), part, prev, full, recheck[i], review, len(all_files)))
    (review / "plan.json").write_text(json.dumps({"parts": len(parts), "previous": prev, "full": full}))

    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        out.write(f"parts={json.dumps(list(range(1, len(parts) + 1)))}\n")
    kind = (f"re-review since {prev['sha'][:7]}" if not full
            else f"full review (since {prev['sha'][:7]} does not apply cleanly)" if prev else "full review")
    print(f"{kind}: {len(parts)} part(s): " + ", ".join(
        f"{len(p)} files/{sum(k for _, k in p)} lines" for p in parts))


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
    text = re.sub(JSON_BLOCK, "", report, flags=re.S).strip()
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


def findings_table(repo, rows):
    out = ["| ID | Status | Check | Finding | Where | Report |", "| --- | --- | --- | --- | --- | --- |"]
    for f in rows:
        title = f["title"].replace("|", "\\|")
        status = {"open": "open", "accepted": "accepted by the gatekeeper",
                  "fixed": f"fixed in `{f.get('fixed_in', '')[:7]}`"}[f["status"]]
        if f["status"] != "open":
            title = f"~~{title}~~"
        path, _, line = f["where"].partition(":")
        url = f"https://github.com/{repo}/blob/{f['sha']}/{path}" + (f"#L{line}" if line.isdigit() else "")
        where = f"[`{path.rsplit('/', 1)[-1]}{':' + line if line else ''}`]({url})" if path else ""
        label = f"`{f['sha'][:7]}`" + (f" · part {f['report_part']}" if f.get("report_part") else "")
        report = f"[{label}]({f['link']})" if f.get("link") else label
        out.append(f"| **{f['id']}** | {status} | {f['check']} | {title} | {where} | {report} |")
    return out


def sensitive_section(verdict):
    """The summary's account of why the PR is sensitive: its categories, and
    the triggers under each. Triggers from reviews before categories existed
    are listed apart."""
    cats = verdict["categories"]
    named = {t for why in cats.values() for t in why}
    loose = [t for t in verdict["triggers"] if t not in named]
    head = "**Sensitive:** " + (", ".join(f"`{SENSITIVE_LABEL}:{c}`" for c in cats) or "yes")
    lines = [f"- **{c}:** " + "; ".join(why) for c, why in cats.items()]
    if loose:
        lines.append(("- **Not categorised:** " if cats else "- ") + "; ".join(loose))
    if not lines:
        return head
    return "\n".join([head, "", "<details><summary>Why</summary>", "", *lines, "", "</details>"])


def post_verdict():
    repo, number = os.environ["REPO"], int(os.environ["PR_NUMBER"])
    sha = os.environ["HEAD_SHA"]
    action = os.environ.get("EVENT_ACTION", "")
    review = Path(os.environ["REVIEW_DIR"])

    planned = json.loads((review / "plan.json").read_text())
    prev, n, full = planned["previous"], planned["parts"], planned.get("full", not planned["previous"])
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
        if part and f["status"] == "open" and (results[part][1].get("previous") or {}).get(f["id"]) == "fixed":
            f["status"], f["fixed_in"] = "fixed", sha
    earlier = [(v, cid) for v, _, cid in verdicts(repo, number) if "register" in v]
    used = register + [f for v, _ in earlier for f in v["register"]]
    last = {letter: max([int(f["id"][1:]) for f in used if f["id"][0] == letter]
                        + [v.get("last", {}).get(letter, 0) for v, _ in earlier], default=0)
            for letter in LETTERS.values()}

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
                   "title": str(f.get("title") or "not listed; see the report"),
                   "where": str(f.get("where", "")), "sha": sha, "status": "open", "report_part": i}
            if f.get("ref"):
                ids[i][str(f["ref"])] = new["id"]
            found[i].append(new)
        hit = v.get("sensitive_categories") if isinstance(v.get("sensitive_categories"), dict) else {}
        for c, why in hit.items():
            why = [str(t) for t in why] if isinstance(why, list) else [str(why)]
            if c in SENSITIVE_CATEGORIES:
                categories.setdefault(c, [])
                categories[c] += [t for t in why if t not in categories[c]]
            triggers += [t for t in why if t not in triggers]
        sensitive |= bool(v.get("sensitive")) or bool(hit)
        triggers += [t for t in v.get("sensitive_triggers", []) if t not in triggers]

    reports, chunk = [], []
    for i, (report, _, _) in results.items():
        text = part_body(i, n, report, ids[i], found[i])
        if chunk and len("\n\n".join(chunk + [text])) > MAX_COMMENT:
            reports.append(chunk)
            chunk = []
        chunk.append(text)
    reports.append(chunk)
    part_link = {}
    for k, texts in enumerate(reports, 1):
        head = f"### Automated review of `{sha[:7]}`: full reports" + (f" ({k} of {len(reports)})"
                                                                     if len(reports) > 1 else "")
        link = comment(repo, number, "\n\n".join([head] + texts)[:MAX_COMMENT])["html_url"]
        part_link.update({int(re.search(r"Part (\d+) of", t).group(1)): link for t in texts})
    for i, new in found.items():
        for f in new:
            f["link"] = part_link[i]
        register += new

    blockers = [f for f in register if f["label"] == "blocking" and f["status"] == "open"]
    verdict = {"pr": number, "sha": sha, "blocking": len(blockers), "sensitive": sensitive,
               "triggers": triggers,
               "categories": {c: categories[c] for c in SENSITIVE_CATEGORIES if c in categories},
               "findings": [{k: f[k] for k in ("id", "check", "title", "where")} for f in blockers],
               "accepted": [f["id"] for f in register if f["status"] == "accepted"],
               "register": register, "last": last}

    pr = get(f"repos/{repo}/pulls/{number}")
    labels = {l["name"] for l in pr["labels"]}
    if action == "synchronize" and IN_REVIEW_LABEL in labels:
        comment(repo, number, "**Review reset.** New commits were pushed after review started. "
                              "Approvals have been dismissed and the gates are running again.")
        remove_label(repo, number, IN_REVIEW_LABEL)
        remove_label(repo, number, OVERRIDE_LABEL)

    still = {label: sum(1 for f in register if f["label"] == label and f["status"] == "open")
             for label in LETTERS}
    run = (f"a re-review of the changes since `{prev['sha'][:7]}`" if not full else "a full review") \
        + f" of `{sha[:7]}` in {n} part(s)"
    summary = [f"## Automated review: {still['blocking']} blocking · {still['should-fix']} should fix "
               f"· {questions(still['question'])}", "",
               f"_This comment is updated by every review. The last was {run}; its "
               f"[full reports]({part_link[1]})._"]
    if sensitive:
        summary += ["", sensitive_section(verdict)]
    headings = {"blocking": "Blocking", "should-fix": "Should fix", "question": "Questions for the gatekeeper"}
    for label, heading in headings.items():
        rows = sorted((f for f in register if f["label"] == label),
                      key=lambda f: (f["status"] != "open", int(f["id"][1:])))
        if rows:
            summary += ["", f"### {heading}", ""] + findings_table(repo, rows)
    summary += ["", "<details><summary>How much each part of the last review read</summary>", "",
                "The share of its changed lines each part opened, in the diff or the source file.", ""]
    for i, (_, v, out) in results.items():
        stream = out / "stream.jsonl"
        if not stream.exists():
            text = "unknown, no record of its steps"
        else:
            c = coverage(review / f"part-{i}.patch", stream)
            text = "no changed lines" if c is None else f"{c[0]:.0%}, {c[2] - c[1]} of {c[2]} files opened"
        skipped = ", ".join(str(s) for s in v.get("not_assessed") or [])
        summary.append(f"- Part {i}: {text}" + (f". Not assessed: {skipped}" if skipped else ""))
    summary += ["", "</details>"]

    signed = {"verdict": verdict, "token": oidc_token(audience(verdict))}
    body = "\n".join(summary) + f"\n\n_Reviewed commit `{sha[:7]}`._\n{MARKER}{json.dumps(signed)} -->"
    if earlier:
        edit_comment(repo, earlier[-1][1], body)
    else:
        comment(repo, number, body)

    if verdict["sensitive"]:
        for c in verdict["categories"]:
            ensure_label(repo, f"{SENSITIVE_LABEL}:{c}", SENSITIVE_CATEGORIES[c])
        add_labels(repo, number, [SENSITIVE_LABEL] + [f"{SENSITIVE_LABEL}:{c}" for c in verdict["categories"]])
    else:
        remove_label(repo, number, SENSITIVE_LABEL)

    if verdict["blocking"] == 0:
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
    commands = {"plan": plan, "post-verdict": post_verdict, "check-verdict": check_verdict,
                "final-gate": final_gate, "pick-gatekeeper": pick_gatekeeper}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        fail([f"usage: gate.py {{{'|'.join(commands)}}}"])
    commands[sys.argv[1]]()
