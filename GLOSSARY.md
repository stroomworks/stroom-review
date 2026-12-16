# Review gate glossary

Terms used in the Stroomworks review process, as they appear in the
workflows, `scripts/gate.py`, the rulesets and
`review-checks-claude.md`.

## Repositories and branches

| Term | Meaning |
| --- | --- |
| **Upstream** | The original repository that Stroomworks contributes to. It's set by the org variable `UPSTREAM_REPO`. |
| **Fork** | `stroomworks/stroom`, the Stroomworks copy of upstream, where the work happens. |
| **stroom-review** | This repo. It holds the gate's workflows, script, rulesets and review prompt. |
| **Mirror branches** | `master` and the release branches (e.g. `7.13`) in the fork. `sync-upstream` keeps them identical to upstream every day, and only the bot may change them. |
| **Staging branch** | `staging/<target>/gh-<issue>-<slug>`, e.g. `staging/master/gh-5092-pathways`, one per piece of work, created from the target mirror branch. `sync-upstream` merges the target into it every night. Work PRs merge into it, and when the work is finished someone opens the PR from it to upstream. |
| **Work branch** | Any branch an author works on and opens a PR from into a staging branch. There's no naming rule, and commits don't need to be signed. |
| **Target** | The upstream branch a piece of work is aimed at: `master` or a release branch. It's part of the staging branch name, so the staging branch says which mirror branch it follows and where its final PR goes. |
| **Slug** | The short name in the staging branch name, e.g. `quarantine-store`. |

## People and roles

| Term | Meaning |
| --- | --- |
| **Author** | The person doing the work. They open work PRs into the staging branch. |
| **Contributor** | Anyone who opened, authored or committed any part of a PR. A contributor can't override that PR's blocking findings. |
| **Reviewer** | Anyone with write access who approves a PR. One approval is needed, and GitHub stops the author and the last pusher from giving it. |
| **Integrators** | The `@stroomworks/integrators` team. They're code owners of stroom-review itself. |
| **stroomworks-bot** | The GitHub App that alone can create or delete staging branches and update mirror branches. It can also merge into staging branches without a PR, which only the nightly sync does. |
| **Automated reviewer** | The Claude review run in CI. It reports findings but never approves anything, because only human approvals count. |

## Workflows and gate steps

| Term | Meaning |
| --- | --- |
| **start-work** | A workflow you start by hand. It syncs the target from upstream and creates the staging branch from it. Its **sync nightly** option, on by default, puts the target in the branch name so `sync-upstream` keeps it up to date; turned off, the branch is named `staging/gh-<issue>-<slug>` and is never synced. |
| **sync-upstream** | Runs every night. It syncs the mirror branches from upstream, then merges each one into the staging branches named after it (`staging/<target>/…`) with one merge commit. Staging branches with no target in their name are left alone. If a merge conflicts, it leaves the branch as it is and opens a `Staging sync conflict: 7.14 into the pathways (7.14) staging branch` issue in stroomworks/stroom, which closes itself after the next sync that succeeds. The issue is assigned to whoever ran `start-work` for the branch (each run is named after its branch), or, for older branches, to the authors of the open PRs into it. |
| **review-gate** | The required workflow that runs on PRs into `staging/*`. The `staging-protection` ruleset pins it to a commit of stroom-review, so a PR can't change the gate that's checking it. |
| **Mechanical check** | Gate step 1: checks for known-vulnerable or disallowed dependencies. |
| **Plan** | Gate step 2: decides between a full review and a re-review, and splits the files into parts. |
| **Full review** | A PR's first review, covering every changed file. |
| **Re-review** | A review after a later push. It covers only the author's changes since the last verdict and re-checks the findings that verdict left open. Upstream changes brought in by merging or rebasing onto staging are left out, because the gate compares the head with the last reviewed commit carried onto the current base. If that commit no longer applies cleanly, the gate reviews everything again but keeps the earlier findings. |
| **Re-check after replies** | A run of the review again at the commit the last verdict was for, usually after replies. Start it with **Re-run all jobs** on the review-gate run, or by closing and reopening the PR, which always starts a new run with the current gate. For a PR whose last run is from before replies existed, close and reopen it: a re-run of that run may use the old gate, which would do a full review. It has no diff and raises nothing new: it only re-checks the open findings, with their replies. |
| **Part** | A chunk of about 3,000 changed lines, each reviewed in its own Claude run, 3 at a time. Parts stay that size however large the PR is, so each can be read in full. A review that would need more than 100 parts stops, in case the PR is against the wrong base, unless the PR has the `ai-review:large` label. |
| **Post verdict / report** | Gate step 4: combines the parts, posts the full reports, writes the summary into the PR description and updates the verdict comment. It hides earlier reports as outdated, and sets the `sensitive` and `in-review` labels, changing them only when the result changes. |
| **follow-ups** | A workflow that runs every 15 minutes. For each PR merged into a staging branch, it adds the findings the PR left open to that branch's follow-ups issue, and ticks the follow-ups the PR fixed. |
| **Check verdict** | Gate step 5: fails while blocking findings are unresolved and not overridden. Together with one approval, this is all a PR needs to merge. |

## Verdicts and findings

| Term | Meaning |
| --- | --- |
| **Verdict** | The result of a review: the number of open blockers, whether the change is sensitive, and the register. It's stored in the verdict comment. |
| **Signed verdict / OIDC token** | Each verdict carries a GitHub OIDC token whose audience is a hash of the verdict. Only verdicts issued to the pinned review-gate workflow are accepted, so a comment someone else posts can't fake a verdict. |
| **Marker** | The hidden `<!-- review-gate:verdict ... -->` text in the verdict comment that holds the signed verdict. |
| **Summary** | The gate's section of the PR description, between `<!-- review-gate:summary -->` markers: a status line, the open findings, then folded sections for resolved findings, the review history and coverage. The `ai-verdict` job's page shows it too. If the description can't be written, the verdict comment carries the summary instead. |
| **Summary comment** | The single PR comment that lists every finding with a PR-wide number. Each review edits it in place. |
| **Full reports** | Each part's complete report, in separate comments. Each part is folded under a line listing its finding IDs, and each finding inside it is folded under its ID and title. |
| **Register** | The PR-wide list of every finding and its status, carried from one review to the next. |
| **Finding IDs** | `B1, B2…` for blocking findings, `S1…` for should-fix and `Q1…` for questions. The numbers are unique across the whole PR. Inside a single report, Claude uses `F-1`, `F-2` and so on, which the gate renumbers. The summary table's Report column links to the full reports and names the part each finding is in. |
| **Blocking** | A security, access-control, data-safety or correctness defect, a missing security test (G3), or an attempt to steer the reviewer (P3). It must be fixed or overridden before merge. |
| **Should-fix** | A problem with maintainability, a non-security test or documentation. It doesn't block merging. |
| **Question** | The reviewer needs more information to decide. Questions are for the PR's human reviewer: they're never re-checked, and approving the PR means the reviewer is satisfied, so they aren't carried into follow-ups. |
| **Nit** | A trivial point. It isn't counted in the verdict. |
| **Status** | `open`, `fixed in <sha>`, `answered`, or `accepted`. Questions show `for the reviewer` instead of `open`. |
| **Reply** | A PR comment, review or review comment with a line that starts with a finding's ID, such as `B1: ...`, from the PR's author or anyone the repository lists as an owner, member or collaborator. It answers that finding without changing code; then run the review again (see **Re-check after replies**) to have it read without a push. Each review shows Claude the replies to the open findings, and Claude marks a finding `answered` only when the code bears the reply out, noting it for the human reviewer. |
| **Override** | Someone who hasn't contributed to the PR adds the `ai-review:accepted` label after the verdict, then re-runs the failed job. The blockers it accepts stay accepted in later re-reviews. |
| **Review reset** | New commits pushed while a PR is `in-review` dismiss approvals (GitHub shows this in the timeline) and remove the override label. `in-review` stays until the new review finds a blocker. |
| **Follow-up** | A blocking or should-fix finding that was still open, or accepted, when its PR merged into a staging branch. It's named with its PR, like `#140 B1`. Questions and nits aren't carried over. |
| **Follow-ups issue** | One issue per staging branch, titled like `Follow-ups: pathways (7.14) staging branch`, written by the bot. Titles use the branch's short name, because GitHub would read its `gh-<issue>` part as a reference to the upstream issue. It lists every follow-up as a checkbox. Reviews of later PRs into the branch check the open follow-ups in the files they change, and a follow-up is ticked when the PR that fixed it merges. Anyone can tick one by hand if it's dealt with another way, or untick it to reopen it. The issue closes when every box is ticked, so an open one means the epic still has loose ends before its upstream PR. |
| **Coverage** | For each part, the share of changed lines the reviewer actually opened. |
| **Not assessed** | The checks or files the reviewer didn't reach, left for a human to read. |
| **Budget** | The reviewer's step limit. It stops reading after about 120 tool calls and writes its report. |

## Review content

| Term | Meaning |
| --- | --- |
| **Sensitive** | A change that touches one of the sensitive categories below. It gets the `sensitive` label and one `sensitive:<category>` label per category, so the reviewer knows where to look harder. The summary lists the triggers under each category, folded. It needs no extra approval. Once a PR is sensitive, it stays sensitive, and categories are only ever added. |
| **Sensitive triggers** | Short notes from Claude on what in the change hit each category. |
| **File classes** | Each file is classed as Sensitive, Core, Tests, Mechanical or Docs, which decides how closely the reviewer reads it. Mechanical files are only sampled. |
| **Intent** | What the upstream issue asks for, written from the issue rather than the PR description. |
| **Check IDs** | P = pull request, A = access control, B = destructive operations, C = input handling, D = secrets and data exposure, E = supply chain, F = correctness, G = tests, H = maintainability and documentation. See `review-checks-claude.md` for each check. |

## Labels

| Label | Meaning |
| --- | --- |
| `in-review` | No open blockers, so the PR is ready for human review. |
| `sensitive` | The change touches at least one sensitive category and deserves a closer human review. Filter on it to list every sensitive PR. |
| `sensitive:auth` | Authentication, sessions, tokens, permissions or the security context. |
| `sensitive:endpoint` | REST resources or a new endpoint reachable from outside. |
| `sensitive:data-change` | Deleting, purging, reprocessing, bulk-updating or migrating data, including retention and database migrations. |
| `sensitive:query` | Query construction: SQL, search expressions, dashboard queries. |
| `sensitive:untrusted-input` | Parsing untrusted input: XML, XSLT, JSON, user-supplied regex, uploads, content-pack import or export. |
| `sensitive:system` | File-system paths, running processes, outbound HTTP. |
| `sensitive:crypto` | Cryptography or secrets. |
| `sensitive:serialisation` | Serialisation or deserialisation. |
| `sensitive:ai` | Sending data to an AI/LLM service, or acting on its output. |
| `sensitive:dependencies` | Dependencies, build scripts, `verification-metadata.xml`. |
| `sensitive:ci` | CI workflows under `.github/`, or repository configuration. |
| `ai-review:large` | Lets a review run when it needs more than 100 parts. Add it only after checking the PR's base branch is right, then re-run the failed `ai-plan` job. |
| `follow-ups` | Marks the follow-ups issues, one per staging branch. |
| `follow-ups:recorded` | On a merged PR, says its findings are in the follow-ups issue. Remove it to have them recorded again. |
| `ai-review:accepted` | An override of the blocking findings, by someone who hasn't contributed to the PR. |

## Rulesets

| Ruleset | What it does |
| --- | --- |
| **mirror** | Locks the mirror branches against creation, update, deletion and force-push. |
| **staging-lifecycle** | Only the bot can create or delete `staging/**` branches. |
| **staging-protection** | Merges into `staging/**` need a PR with 1 approval, except the bot's nightly sync from the mirror branch. New pushes dismiss earlier approvals, and the last push must be approved. All review threads must be resolved. PRs merge with a merge commit, so the author's commits are kept as they are on staging. Squashing, if any, happens when upstream merges the final PR, which is outside this process. It also requires the review-gate workflow and CodeQL. |
| **stroom-review-main** | Changes to this repo need 2 approvals, including a code-owner review. |
