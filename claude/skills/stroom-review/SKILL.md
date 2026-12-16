---
name: stroom-review
description: Run the stroom review gate's automated Claude review on the current stroom work branch before a PR exists, against the staging branch it is for. Use when the user asks for a pre-PR check, a gate review of their branch, or "/stroom-review [staging branch]".
argument-hint: "[staging/<target>/gh-<issue>-<slug>] [--uncommitted] [--untracked]"
---

# Pre-PR review

The same review the `review-gate` workflow runs on PRs into `staging/*`, run
on the local work branch before the PR is opened. It uses the gate's own
prompt, `review-checks-claude.md` in the stroom-review repo, so the checks
never drift from CI.

## 1. Gather the inputs

The current directory must be inside a clone of `stroomworks/stroom`; if it
isn't, ask the user where their stroom checkout is. Run, with `<out>` a new folder in the session scratchpad:

```
python3 ~/.claude/skills/stroom-review/gather.py <out> [staging-branch]
```

By default the whole branch is reviewed: its commits plus any uncommitted
changes, against where it left the staging branch. Add `--uncommitted` when
the user asks to review only their current, not-yet-committed changes (for
example "review what I've changed", "check before I commit"); that diffs the
working tree against `HEAD` and is usually one small part.

Untracked files are left out: they are usually local files (notes, tools,
build output) that won't be committed. Add `--untracked` only if the user asks
to include them. Staged new files and edits to tracked files are always
reviewed.

Pass the staging branch if the user named one. Otherwise the script picks the
`origin/staging/*` branch the work branch came from, and stops with a list of
candidates if it can't tell: ask the user which one, then rerun.

It prints JSON: `out`, `scope`, `checks` (path of the prompt), `base`, `branch`, file
and line counts, `parts` (each part's files and lines), whether there are
uncommitted changes, `untracked_skipped` (how many untracked files were
left out), and the upstream issue title (null if none was found).
Tell the user in one line what is being reviewed: the scope (whole branch
or uncommitted changes only), the branch, the base, the
size, the number of parts, whether uncommitted changes are included, and how
many untracked files were left out (if any). If
`issue` is null, say so: P1 will be judged without the issue.

Parts are cut by `gate.py`'s own `split()`, about 3,000 changed lines each,
so they are the parts CI will review. More than 6 parts: stop and ask the
user before reviewing, since each part costs a full review.

## 2. Review

Every part is reviewed by a `stroom-reviewer` agent
(`~/.claude/agents/stroom-reviewer.md`), even when there is only one part.
That agent has only Read, Grep and Glob, so the review is read-only by
construction, as in CI, and a branch's content cannot steer it into running
or changing anything. Do not review a part yourself.

Launch one `stroom-reviewer` agent per part, all in a single message so they
run side by side. Give each this brief, filled in:

> Part <n> of <N> of a pre-PR review of a stroom branch.
> Review prompt: `<checks>`
> This run: `<out>/this-run-<n>.md`
> Source tree: `<root>`; inputs: `<out>`

If the `stroom-reviewer` agent type is not available (agents are loaded when
a session starts), tell the user to restart Claude Code, and stop. Do not
fall back to an agent type with more tools.

Each agent replies with its full report ending in a JSON verdict block. Save
each reply verbatim to `<out>/report-<n>.md`. If a reply has no parseable
verdict block, rerun that part once; if it fails again, report the part as
not reviewed.

## 3. Report

With one part, show the report from `<out>/report-1.md`.

Do not change the reports' findings: combine and renumber only.

With several, write `<out>/report.md` combining them, the way the gate does:

- **Summary:** totals of blocking, should-fix and questions across parts;
  sensitive yes/no with the union of the parts' categories and triggers;
  and each part's coverage and not-assessed list.
- **Findings:** renumber across the whole change as `B1, B2…` (blocking),
  `S1…` (should-fix) and `Q1…` (questions), in that order, each with its
  check ID, title, `path:line` and part. Show each finding's full text from
  its part's report under its new ID. Keep nits, unnumbered, at the end.
- **For the human reviewer:** the parts' points, merged and deduplicated.

Show the user the combined report, and end with one line: the blocking,
should-fix and question counts, and the full path of `report.md` (or
`report-1.md`). Offer to fix the findings only after the review is complete;
fixing is a separate step.
