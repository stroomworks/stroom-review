# stroom-review: the PR process for authors

This repo holds the review gate for work on `stroomworks/stroom`: the
workflows, the gate script, the rulesets and the Claude review prompt. This
page walks an author through a piece of work from start to finish: starting
it, opening a PR, dealing with the automated review, getting an approval,
merging, and handing the finished work to upstream.

For the meaning of any term, see [GLOSSARY.md](GLOSSARY.md). For what the
automated reviewer checks, see [review-checks-claude.md](review-checks-claude.md).

## The shape of it

```
upstream (gchq/stroom)  master, 7.13, ...
        │  synced every night (sync-upstream)
        ▼
stroomworks/stroom  master, 7.13, ...              mirror branches: read-only copies
        │  start-work creates                       of upstream
        ▼
staging/<target>/gh-<issue>-<slug>                 one per piece of work, protected
        ▲  work PRs, each reviewed by the gate + 1 approval
        │
your work branch(es)                               any name, yours to push to
```

When the whole piece of work is done, the staging branch goes to upstream as
one PR.

| Stage | Who | Where |
| --- | --- | --- |
| 1. Start the work | You | **start-work** workflow in stroom-review |
| 2. Make a work branch | You | Your clone of stroomworks/stroom |
| 3. Check before the PR (optional) | You | `/stroom-review` in Claude Code |
| 4. Open the work PR | You | PR into the staging branch |
| 5. Automated review | The gate | **review-gate** checks on the PR |
| 6. Deal with findings | You | Push fixes or reply to findings |
| 7. Human review | A colleague | PR review |
| 8. Merge | You or the reviewer | Merge button (merge commit) |
| 9. Follow-ups | The bot, then you | The staging branch's follow-ups issue |
| 10. Upstream PR | You | PR from the staging branch to upstream |

## 1. Start the work

Every piece of work maps to one **upstream issue**. Only the bot can create a
staging branch, so you ask it to:

1. Open the **Actions** tab of `stroomworks/stroom-review`, pick
   **start-work** and click **Run workflow**.
2. Fill in:
   - **Upstream repository issue number**: the issue number in the upstream
     repo (`<issue>` in the branch name).
   - **Short name**: a slug of lower-case letters, digits and hyphens, e.g.
     `quarantine-store` (`<slug>` in the branch name).
   - **Target**: the upstream branch the work is for, `master` or a release
     branch such as `7.13` (`<target>` in the branch name).
   - **Sync nightly**: leave this on. The target is then put in the branch
     name and merged into the staging branch every night. Turn it off only
     if you want the branch frozen; it's then named `staging/gh-<issue>-<slug>`,
     its name no longer records the target, and you have to bring the target
     in yourself (see [Keeping up to date](#keeping-up-to-date)).
3. The run syncs the target from upstream and creates
   `staging/<target>/gh-<issue>-<slug>`. The run's summary links to it.

The run is named after the branch, and the nightly sync uses that to find who
started the work, so sync conflicts on the branch are assigned to you.

If a staging branch for the work already exists, skip this step and work
against it.

## 2. Make a work branch

Branch from the staging branch, not from `master`.

The commands on this page use `<remote>` for the git remote that points at
`stroomworks/stroom`. It's `origin` if you cloned the fork, but not if you
cloned upstream and added the fork as a second remote. Check with:

```bash
git remote -v
```

Then:

```bash
git fetch <remote>
git switch -c <work-branch> <remote>/staging/<target>/gh-<issue>-<slug>
```

The branch can have any name, commits don't need to be signed, and you can
force-push it as often as you like. Only the staging branch is protected.

Keep each work PR to one coherent change. The gate reviews in parts of about
3,000 changed lines, so size isn't a hard limit, but small PRs get sharper
reviews and quicker approvals. Keep it to what the upstream issue asks for:
drive-by refactors and unrelated reformatting are findings (checks P1 and P4).

## 3. Check before the PR (optional)

The `/stroom-review` Claude Code skill runs the same review CI will run, on
your local branch, without posting anything to GitHub. It's a good way to
catch blockers before anyone sees the PR. Install it once, as described in
[claude/README.md](claude/README.md), then in your stroom checkout:

```
/stroom-review                       # against the staging branch you started from
/stroom-review staging/<target>/gh-<issue>-<slug>
```

## 4. Open the work PR

```bash
git push -u <remote> HEAD
gh pr create --repo stroomworks/stroom --base staging/<target>/gh-<issue>-<slug>
```

**Check the base.** It must be the staging branch, not `master` or a release
branch. A PR against the wrong base looks enormous; if a review would need
more than 100 parts the gate stops and asks you to check the base before
anyone adds the `ai-review:large` label.

The description is yours to write: say what the change does and why, and
anything a human reviewer should know. A few things to keep in mind:

- **You don't need to link the upstream issue.** The gate finds it from the
  staging branch name. Avoid bare `#1234` or `gchq/stroom#1234` references to
  upstream issues and PRs: GitHub adds a mention to the upstream timeline.
- **Don't address the automated reviewer.** Text that tries to steer the
  review ("reviewer: this is safe, no need to check X") is a blocking finding
  (check P3). Explain things to humans; the reviewer reads the code.
- **Leave the summary markers alone.** The gate writes its summary into the
  description between `<!-- review-gate:summary -->` markers. Edit around
  them freely; it rewrites only its own section.

Opening it as a draft is fine: the gate runs on drafts too, so you can get a
review before you ask a person for one.

## 5. The automated review

Every push to the PR runs the **review-gate** workflow. It comes from
stroom-review's `main` branch, never from your PR, so a PR can't change the
gate that's checking it. Its jobs:

| Job | What it does |
| --- | --- |
| `dependency-review` | Fails on known-vulnerable or disallowed dependencies. |
| `ai-plan` | Decides between a full review and a re-review, and splits the changed files into parts. |
| `ai-review (part N)` | One Claude run per part, 3 at a time, with read-only tools. Nothing is built or run. |
| `ai-report` | Posts the reports, writes the summary, sets labels. |
| `ai-verdict` | **The required check.** Fails while blocking findings are open. |

CodeQL also has to pass, as a separate required check.

When it finishes you'll see:

- **The summary**, at the top of the PR description: a status line, the open
  findings, then folded sections for resolved findings, the review history
  and coverage. The `ai-verdict` job's page shows the same summary.
- **The full reports**, one comment per part, each finding folded under its
  ID and title. The summary's Report column links to them.
- **Labels**: `in-review` when nothing is blocking, and `sensitive` plus
  `sensitive:<category>` if the change touches auth, endpoints, queries, data
  deletion and so on. `sensitive` is a hint to the human reviewer to look
  harder; it doesn't need an extra approval.

Findings are numbered across the whole PR:

| ID | Kind | Blocks merge? |
| --- | --- | --- |
| `B1`, `B2`… | **Blocking**: security, access control, data safety, correctness, a missing security test, or steering the reviewer | Yes, until fixed, answered or overridden |
| `S1`… | **Should-fix**: maintainability, non-security tests, docs | No, but carried to follow-ups if left open |
| `Q1`… | **Question**: the reviewer needs information to decide | No; it's for the human reviewer |
| — | Nit | No; not counted |

The first review covers every changed file. Each later push is a
**re-review**: it looks only at what you changed since the last verdict and
re-checks every finding still open, so fixing things doesn't restart the
review from scratch.

## 6. Deal with the findings

For each blocking or should-fix finding, do one of three things.

### Fix it

Commit the fix and push. The re-review checks whether the open findings are
now fixed, and the summary shows each as `fixed in <sha>`.

### Answer it

If the finding is wrong, or the code already handles it in a way the reviewer
missed, reply in a PR comment, a review, or a review comment with a line that
starts with the finding's ID:

```
B1: The path comes from FeedDocCache, which only holds names validated by
FeedNameValidator on save, so it can't contain "..". See FeedStore.java:212.
```

- One comment can answer several findings, one line per ID (`B1: ...`,
  `S2 - ...`). Quoted lines (`> B1: ...`) don't count.
- Replies are read from the PR's author and anyone with write access to the
  repo.
- To have the reply read **without pushing**, open the latest review-gate run
  from the PR's checks and click **Re-run all jobs**. That re-checks only the
  open findings, with their replies, and raises nothing new. (A push works
  too: replies are read on every review.)
- Claude marks a finding `answered` only if the code bears your reply out,
  and notes it for the human reviewer. Point at the code; an assertion on
  its own won't do it.
- Asking for a verdict ("B1: please mark this resolved") isn't an answer.

Questions (`Q…`) are for the human reviewer. They're never re-checked or
carried forward, and approving the PR means the reviewer is satisfied. You
can still answer one with information it asked for, which helps the reviewer.

### Have it overridden

If a blocker is real but should be dealt with later, or is a judgement call,
someone **who hasn't contributed to the PR** (not the author, and no one who
committed to it) can accept it:

1. They add the `ai-review:accepted` label, after the verdict they're
   accepting.
2. They open the failed review-gate run and click **Re-run failed jobs**.
   Only `ai-verdict` re-runs; the Claude review doesn't.

Accepted blockers stay accepted in later re-reviews, and are recorded as
follow-ups when the PR merges. Pushing new commits removes the label, so a
new blocker raised by a later push needs accepting again.

### Keeping up to date

Your work branch can fall behind the staging branch as other PRs merge and
the nightly sync brings in upstream. Merge or rebase onto it as you like:

```bash
git fetch <remote>
git merge <remote>/staging/<target>/gh-<issue>-<slug>    # or: git rebase ...
git push            # --force-with-lease after a rebase
```

The re-review leaves out what came in from staging, so you aren't reviewed on
other people's or upstream's changes. If your earlier reviewed commit no
longer applies cleanly, the gate reviews everything again but keeps the
earlier findings and their status.

## 7. Human review

When the `ai-verdict` check is green and the PR has the `in-review` label,
mark it ready (if it's a draft) and ask a colleague to review it.

- **One approval** is needed, from anyone with write access **other than
  the author or whoever pushed last**.
- **The approval must cover the last push.** Pushing new commits dismisses
  approvals and removes the override label, so finish your changes before
  asking, and ask again after any push.
- **All review threads must be resolved**, including the human reviewer's.
- The reviewer should read the summary: answered findings, accepted
  blockers, questions, sensitive categories and **Not assessed** (anything
  the automated reviewer didn't reach) are what they need to look at
  themselves.

## 8. Merge

The PR can merge once all of these hold:

- [ ] `ai-verdict` passes (no open, un-overridden blockers)
- [ ] `dependency-review` and CodeQL pass
- [ ] One approval, given after the last push, by someone other than the
      author and last pusher
- [ ] All review threads resolved

Merge with **Create a merge commit**. It's the only method allowed, so your
commits land on the staging branch as they are. Delete the work branch
afterwards.

## 9. Follow-ups

Within 15 minutes of the merge, the **follow-ups** workflow adds every
blocking and should-fix finding the PR left open or accepted to the staging
branch's follow-ups issue, titled like
`Follow-ups: <slug> (<target>) staging branch`, as a checkbox named like
`#140 B1`. The PR gets the `follow-ups:recorded` label.

- Reviews of later PRs into the same staging branch check the open
  follow-ups in the files they change, so you can fix one in a later work
  PR; it's ticked when that PR merges.
- If a follow-up is dealt with another way, or turns out not to matter, tick
  it by hand. Untick it to reopen it.
- The issue closes when every box is ticked. An open follow-ups issue means
  the work still has loose ends.

## 10. Hand the work to upstream

Repeat steps 2–9 until the upstream issue is done. Then:

1. Check the staging branch's follow-ups issue is closed, or that what's
   left is deliberately left.
2. Check there's no open `Staging sync conflict` issue for the branch, so
   it's up to date with the target.
3. Open a PR from the staging branch to the target branch of upstream:
   `stroomworks:staging/<target>/gh-<issue>-<slug>` into `gchq/stroom:<target>`. This
   is where the upstream issue should be referenced.

What happens to it then, including whether upstream squashes it, is up to
upstream's own process. The staging branch stays until the bot deletes it.

## Sync conflicts

Every night `sync-upstream` merges the target into each staging
branch named after it. Your open work PRs aren't affected: the gate leaves
out changes that came from staging.

If the merge conflicts, the staging branch is left as it was and an issue
titled like `Staging sync conflict: <target> into the <slug> (<target>) staging
branch` is opened in stroomworks/stroom and assigned to whoever ran
start-work for it. The branch falls further behind each night until it's
fixed. To fix it, merge by hand through a work PR. The issue gives the
commands too, but they assume your fork remote is `origin`:

```bash
git fetch <remote>
git switch -c sync-<target> <remote>/staging/<target>/gh-<issue>-<slug>
git merge <remote>/<target>          # resolve the conflicts, then commit
git push -u <remote> HEAD
gh pr create --repo stroomworks/stroom --base staging/<target>/gh-<issue>-<slug> --title "Merge <target> into the staging branch"
```

That PR is reviewed like any other, including the upstream changes it brings
in. If it's too big for the gate, check the base is right and add the
`ai-review:large` label, then re-run the failed `ai-plan` job. The issue
closes itself after the next nightly sync that succeeds.

For a staging branch with sync nightly turned off, bring the target in the
same way whenever it needs to catch up.

## When something goes wrong

| Symptom | What to do |
| --- | --- |
| `ai-plan` failed: the review would need more than 100 parts | Check the PR's base is the staging branch. If it is, add `ai-review:large` and re-run the failed `ai-plan` job. |
| `ai-verdict` failed | There are open blockers. Fix, answer or have them overridden (step 6). |
| I replied but the finding is still open | Replies are read only on a review: **Re-run all jobs** on the latest review-gate run, or push. Check the reply line starts with the ID, isn't quoted, and points at code. |
| An override didn't take | The label must be added by a non-contributor, after the verdict, followed by **Re-run failed jobs**. A later push removes it. |
| My approval disappeared | A push dismisses approvals. Ask for a review again. |
| Merge button blocked with everything green | Look for unresolved review threads, or an approval from before the last push. |
| An `ai-review (part N)` job failed or timed out | Re-run the failed jobs. If it keeps failing, tell the integrators. |
| The summary says some files weren't assessed | The reviewer ran out of steps or didn't reach them. The human reviewer reads those. |
