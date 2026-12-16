#!/usr/bin/env python3
"""Collect the inputs for a pre-PR review of the current stroom work branch.

Run from inside a stroom checkout. Reads only: it fetches origin's staging
branches and writes into the output folder, nothing else.

    gather.py <out-dir> [staging-branch] [--untracked] [--uncommitted]

By default the whole branch is reviewed: its commits and any uncommitted
changes, against where it left the staging branch. --uncommitted reviews only
what is not committed yet (staged and unstaged), against HEAD.

Untracked files are left out unless --untracked is given: they are usually
local files that will not be committed. Staged new files are always included.

Writes, as review-gate.yml does for a PR: pr.json, files.txt, issue.json, and
for each part n, part-<n>.patch and this-run-<n>.md (the "This run" section of
the prompt). Parts are cut by gate.py's own split(), about 3,000 changed lines
each, so they match what CI will review.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

UPSTREAM = os.environ.get("UPSTREAM_REPO", "gchq/stroom")
# This file lives at claude/skills/stroom-review/ in the stroom-review repo and
# is installed by symlink, so resolve() finds the repo's own prompt and gate.py.
REPO = Path(__file__).resolve().parents[3]
CHECKS = Path(os.environ.get("REVIEW_CHECKS", REPO / "review-checks-claude.md"))
GATE = CHECKS.parent / "scripts" / "gate.py"


def load_split():
    """gate.py's split(), so parts are cut exactly as CI cuts them."""
    spec = importlib.util.spec_from_file_location("gate", GATE)
    gate = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(gate)
    except Exception as e:
        sys.exit(f"Can't load split() from {GATE}: {e}")
    return gate.split


def git(*args, check=True):
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def find_base():
    """The origin/staging/* branch with the fewest commits not on HEAD's side:
    the one this work branch was started from."""
    refs = git("for-each-ref", "--format=%(refname:short)", "refs/remotes/origin/staging/").split()
    if not refs:
        sys.exit("No origin/staging/* branches found. Pass the staging branch as an argument.")
    counts = sorted((int(git("rev-list", "--count", f"{r}..HEAD")), r) for r in refs)
    best = [r for n, r in counts if n == counts[0][0]]
    if len(best) > 1:
        sys.exit("Can't tell which staging branch this work is for. Candidates:\n  "
                 + "\n  ".join(b.removeprefix("origin/") for b in best)
                 + "\nPass one as an argument.")
    return best[0].removeprefix("origin/")


def main():
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if flags - {"--untracked", "--uncommitted"}:
        sys.exit(f"Unknown option: {' '.join(sorted(flags))}\n{__doc__}")
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    with_untracked = "--untracked" in flags
    only_uncommitted = "--uncommitted" in flags
    if not args:
        sys.exit(__doc__)
    out = Path(args[0]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    root = git("rev-parse", "--show-toplevel").strip()
    os.chdir(root)

    git("fetch", "--quiet", "origin", "+refs/heads/staging/*:refs/remotes/origin/staging/*",
        check=False)
    base = args[1].removeprefix("origin/") if len(args) > 1 else find_base()
    if not base.startswith("staging/"):
        sys.exit(f"{base} is not a staging branch.")
    mb = git("merge-base", f"origin/{base}", "HEAD").strip()
    head = git("rev-parse", "HEAD").strip()
    branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()

    # The whole branch is diffed against where it left staging; uncommitted
    # changes alone against HEAD.
    since = head if only_uncommitted else mb
    files, untracked_patch = {}, {}
    for line in git("diff", "--numstat", since).splitlines():
        a, d, p = line.split("\t", 2)
        files[p] = (0 if a == "-" else int(a)) + (0 if d == "-" else int(d))
    untracked = git("ls-files", "--others", "--exclude-standard").splitlines()
    skipped = [] if with_untracked else untracked
    for p in (untracked if with_untracked else []):
        r = subprocess.run(["git", "diff", "--no-color", "--no-index", "/dev/null", p],
                           capture_output=True, text=True)
        untracked_patch[p] = r.stdout
        files[p] = r.stdout.count("\n+") - 1 if r.stdout else 0
    if not files:
        sys.exit("No uncommitted changes to review." if only_uncommitted
                 else f"No changes between {base} and the working tree.")

    commits = [dict(zip(("oid", "messageHeadline", "messageBody"), c.split("\x1f")))
               for c in git("log", "--format=%H%x1f%s%x1f%b%x1e", f"{mb}..HEAD").split("\x1e")
               if not only_uncommitted
               if c.strip()]
    for c in commits:
        c["oid"] = c["oid"].strip()
    pr = {"title": "", "body": "", "author": {"login": git("config", "user.name").strip()},
          "baseRefName": base, "headRefName": branch, "headRefOid": head,
          "files": [{"path": p, "changedLines": n} for p, n in files.items()],
          "commits": commits}
    (out / "pr.json").write_text(json.dumps(pr, indent=1))
    (out / "files.txt").write_text("".join(f"{p}\t{n}\n" for p, n in files.items()))
    parts = load_split()(list(files.items()))
    for i, part in enumerate(parts, 1):
        tracked = [p for p, _ in part if p not in untracked_patch]
        patch = git("diff", "--no-color", since, "--", *tracked) if tracked else ""
        patch += "".join(untracked_patch[p] for p, _ in part if p in untracked_patch)
        (out / f"part-{i}.patch").write_text(patch)

    m = re.match(r"^staging/(?:[^/]+/)?gh-(\d+)-", base)
    issue = "{}"
    if m:
        r = subprocess.run(["gh", "issue", "view", m.group(1), "--repo", UPSTREAM,
                            "--json", "number,title,body,url,comments"],
                           capture_output=True, text=True)
        issue = r.stdout if r.returncode == 0 and r.stdout.strip() else "{}"
    (out / "issue.json").write_text(issue)

    dirty = any(not l.startswith("??") for l in git("status", "--porcelain").splitlines())
    total = sum(files.values())
    n_parts = len(parts)
    mode_branch = [
        "**Mode:** pre-PR check. No pull request exists yet: this is the author's",
        f"work branch `{branch}`, checked before they open a PR into `{base}`.",
        "pr.json is built from the local branch, so its title and body are empty;",
        "judge P1 and P4 from the upstream issue, the commits and the diff.",
        ("The diff includes uncommitted changes" + (" and untracked files" if with_untracked else "")
         + ", so cite lines as they are in the working tree, and treat commit messages as"
         " incomplete." if dirty else "The working tree is clean: the diff is the committed branch."),
    ]
    mode_uncommitted = [
        "**Mode:** pre-commit check. No pull request exists yet, and this is not the whole",
        f"branch: only the author's uncommitted changes on work branch `{branch}`"
        + (" and its untracked files" if with_untracked else "") + ", against `HEAD`.",
        f"The branch is for a PR into `{base}`; its committed work is not in scope.",
        "Read it for context, but report only problems these changes introduce, worsen",
        "or newly expose. pr.json has no title, body or commits; judge P1 and P4 from",
        "the upstream issue and the diff: does this change belong in the work at all.",
        "Cite lines as they are in the working tree.",
    ]
    for i, part in enumerate(parts, 1):
        size = sum(n for _, n in part)
        others = ("nothing else: this is the whole change" if n_parts == 1
                  else f"the other {n_parts - 1} parts, reviewed separately")
        lines = [
            "## This run", "",
            *(mode_uncommitted if only_uncommitted else mode_branch),
            "",
            f"**Part {i} of {n_parts}. Your files:** {len(part)} files, {size} changed lines. "
            f"Review only these. The change touches {len(files)} files ({total} lines) in all; "
            f"the rest are covered by {others}.", "",
            *[f"- `{p}` ({n})" for p, n in part], "",
            "**Inputs:**", "",
            f"- PR metadata: {out}/pr.json",
            f"- Every changed file, with its changed lines: {out}/files.txt",
            f"- The diff of your files: {out}/part-{i}.patch",
            f"- Upstream issue: {out}/issue.json",
            f"- Source tree at the head: {root} (the working tree)", "",
            ("You own checks P1 and P4 for the whole change: use pr.json, files.txt and the issue."
             if i == 1 else "Skip checks P1 and P4: part 1 covers them for the whole change."),
        ]
        (out / f"this-run-{i}.md").write_text("\n".join(lines) + "\n")

    print(json.dumps({"out": str(out), "checks": str(CHECKS), "base": base, "branch": branch,
                      "files": len(files), "lines": total,
                      "parts": [{"part": i, "files": len(p), "lines": sum(n for _, n in p)}
                                for i, p in enumerate(parts, 1)], "uncommitted": dirty,
                      "scope": "uncommitted" if only_uncommitted else "branch",
                      "untracked_skipped": len(skipped),
                      "issue": json.loads(issue).get("title") if issue != "{}" else None}))


if __name__ == "__main__":
    main()
