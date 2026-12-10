# Review gate glossary

Terms used in the Stroomworks review process, as they appear in the
workflows, `scripts/gate.py`, `roster.json`, the rulesets and
`review-checks-claude.md`.

## Repositories and branches

| Term | Meaning |
| --- | --- |
| **Upstream** | The original repository that Stroomworks contributes to. It's set by the org variable `UPSTREAM_REPO`. |
| **Fork** | `stroomworks/stroom`, the Stroomworks copy of upstream, where the work happens. |
| **stroom-review** | This repo. It holds the gate's workflows, script, roster, rulesets and review prompt. |
| **Mirror branches** | `master` and the release branches (e.g. `7.13`) in the fork. `sync-upstream` keeps them identical to upstream every day, and only the bot may change them. |
| **Staging branch** | `staging/gh-<issue>-<slug>`, one per piece of work, created from a mirror branch. Work PRs merge into it, and when the work is finished the gatekeeper opens the PR from it to upstream. |
| **Work branch** | `work/<author>/...`, where an author's commits go. Commits there must be signed. |
| **Target** | The upstream branch a piece of work is aimed at: `master` or a release branch. |
| **Slug** | The short name in the staging branch name, e.g. `quarantine-store`. |

## People and roles

| Term | Meaning |
| --- | --- |
| **Author** | The person doing the work. They open work PRs into the staging branch. |
| **Contributor** | Anyone who opened, authored or committed any part of a PR. A contributor can't be the gatekeeper for that PR. |
| **Gatekeeper** | The person who must approve every work PR into a staging branch. They're assigned to the work item, and the gate never picks the author. They can also override blocking findings and manage follow-ups. |
| **Roster** | `roster.json`, which lists the people eligible to be gatekeepers. |
| **Rota / pick-gatekeeper** | How a gatekeeper is chosen: the person on the roster with the fewest open work items, never the author. Ties go to whoever comes first in the roster. |
| **Integrators** | The `@stroomworks/integrators` team. They're code owners of stroom-review itself. |
| **stroomworks-bot** | The GitHub App that alone can create or delete staging branches and update mirror branches. It also opens work items. |
| **Automated reviewer** | The Claude review run in CI. It reports findings but never approves anything, because only human approvals count. |

## Workflows and gate steps

| Term | Meaning |
| --- | --- |
| **start-work** | A workflow you start by hand. It syncs the target, creates the staging branch, picks a gatekeeper and opens the work item. |
| **Work item** | A tracking issue in stroom-review, labelled `work-item` and titled with the staging branch name. It records the upstream issue, branches, author, gatekeeper (as assignee) and follow-ups. |
| **Follow-ups** | A checklist in the work item of should-fix findings deferred from merged PRs. All of them must be done, or struck through with a reason, before the PR to upstream is opened. |
| **review-gate** | The required workflow that runs on PRs into `staging/*`. The `staging-protection` ruleset pins it to a commit of stroom-review, so a PR can't change the gate that's checking it. |
| **Mechanical check** | Gate step 1: checks for known-vulnerable or disallowed dependencies. |
| **Plan** | Gate step 2: decides between a full review and a re-review, and splits the files into parts. |
| **Full review** | A PR's first review, covering every changed file. |
| **Re-review** | A review after a later push. It covers only the author's changes since the last verdict and re-checks the findings that verdict left open. Upstream changes brought in by merging or rebasing onto staging are left out, because the gate compares the head with the last reviewed commit carried onto the current base. If that commit no longer applies cleanly, the gate reviews everything again but keeps the earlier findings. |
| **Part** | A chunk of about 6,000 changed lines (at most 10 parts per review), each reviewed in its own Claude run. |
| **Post verdict / report** | Gate step 4: combines the parts, posts the full reports and updates the summary comment. It also sets the `sensitive` and `in-review` labels. |
| **Check verdict** | Gate step 5: fails while blocking findings are unresolved and not overridden. |
| **Final gate** | Gate step 6, run in the merge queue. It checks that the gatekeeper approved the exact head commit and that the verdict is clean or overridden. |
| **Merge queue** | The required route for merging into staging branches (squash, one PR at a time). This is where the final gate runs. |

## Verdicts and findings

| Term | Meaning |
| --- | --- |
| **Verdict** | The result of a review: the number of open blockers, whether the change is sensitive, and the register. It's stored in the summary comment. |
| **Signed verdict / OIDC token** | Each verdict carries a GitHub OIDC token whose audience is a hash of the verdict. Only verdicts issued to the pinned review-gate workflow are accepted, so a comment someone else posts can't fake a verdict. |
| **Marker** | The hidden `<!-- review-gate:verdict ... -->` text in the summary comment that holds the signed verdict. |
| **Summary comment** | The single PR comment that lists every finding with a PR-wide number. Each review edits it in place. |
| **Full reports** | Each part's complete report, in separate comments. Each part is folded under a line listing its finding IDs, and each finding inside it is folded under its ID and title. |
| **Register** | The PR-wide list of every finding and its status, carried from one review to the next. |
| **Finding IDs** | `B1, B2…` for blocking findings, `S1…` for should-fix and `Q1…` for questions. The numbers are unique across the whole PR. Inside a single report, Claude uses `F-1`, `F-2` and so on, which the gate renumbers. The summary table's Report column links to the full reports and names the part each finding is in. |
| **Blocking** | A security, access-control, data-safety or correctness defect, a missing security test (G3), or an attempt to steer the reviewer (P3). It must be fixed or overridden before merge. |
| **Should-fix** | A problem with maintainability, a non-security test or documentation. It can be deferred to a follow-up. |
| **Question** | The reviewer needs more information to decide. |
| **Nit** | A trivial point. It isn't counted in the verdict. |
| **Status** | `open`, `fixed in <sha>`, or `accepted by the gatekeeper`. |
| **Override** | The gatekeeper adds the `ai-review:accepted` label after the verdict, then re-runs the failed job. The blockers it accepts stay accepted in later re-reviews. |
| **Review reset** | New commits pushed while a PR is `in-review` dismiss approvals and remove the `in-review` and override labels. |
| **Coverage** | For each part, the share of changed lines the reviewer actually opened. |
| **Not assessed** | The checks or files the reviewer didn't reach, left for a human to read. |
| **Budget** | The reviewer's step limit. It stops reading after about 120 tool calls and writes its report. |

## Review content

| Term | Meaning |
| --- | --- |
| **Sensitive** | A change that touches one of the sensitive categories below. It gets the `sensitive` label and one `sensitive:<category>` label per category, so the gatekeeper knows where to look harder. The summary comment lists the triggers under each category. It needs no extra approval. Once a PR is sensitive, it stays sensitive, and categories are only ever added. |
| **Sensitive triggers** | Short notes from Claude on what in the change hit each category. |
| **File classes** | Each file is classed as Sensitive, Core, Tests, Mechanical or Docs, which decides how closely the reviewer reads it. Mechanical files are only sampled. |
| **Intent** | What the upstream issue asks for, written from the issue rather than the PR description. |
| **Check IDs** | P = pull request, A = access control, B = destructive operations, C = input handling, D = secrets and data exposure, E = supply chain, F = correctness, G = tests, H = maintainability and documentation. See `review-checks-claude.md` for each check. |

## Labels

| Label | Meaning |
| --- | --- |
| `work-item` | Marks a work-item issue. |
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
| `ai-review:accepted` | The gatekeeper's override of the blocking findings. |

## Rulesets

| Ruleset | What it does |
| --- | --- |
| **mirror** | Locks the mirror branches against creation, update, deletion and force-push. |
| **staging-lifecycle** | Only the bot can create or delete `staging/**` branches. |
| **staging-protection** | Merges into `staging/**` need a PR with 1 approval. New pushes dismiss earlier approvals, and the last push must be approved. All review threads must be resolved and only squash merges are allowed. It also requires the merge queue, the pinned review-gate workflow and CodeQL. |
| **work-branches** | Commits on `work/**` must be signed. |
| **stroom-review-main** | Changes to this repo need 2 approvals, including a code-owner review. |
