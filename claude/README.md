# Claude Code: stroom review

`/stroom-review` runs the review gate's automated Claude review on your local
work branch before you open a PR, using this repo's `review-checks-claude.md`
and `scripts/gate.py`, so it reviews exactly what CI will.

- `skills/stroom-review/`: the skill. `gather.py` collects the inputs (the
  diff against the staging branch you started from, the upstream issue) and
  splits them into CI's parts; `SKILL.md` runs the review and combines the
  parts' reports.
- `agents/stroom-reviewer.md`: the agent each part runs in. It has only Read,
  Grep and Glob, as in CI.

## Install

Symlink both into your Claude Code config, from the root of this repo, so a
`git pull` keeps them, the prompt and `gate.py` in step:

```
mkdir -p ~/.claude/skills ~/.claude/agents
ln -s "$PWD/claude/skills/stroom-review" ~/.claude/skills/stroom-review
ln -s "$PWD/claude/agents/stroom-reviewer.md" ~/.claude/agents/stroom-reviewer.md
```

Restart Claude Code to pick up the agent.

## Use

In your stroom checkout, on your work branch:

```
/stroom-review                       # base: the staging branch you started from
/stroom-review staging/7.14/gh-5092-pathways
/stroom-review --uncommitted         # only what you haven't committed yet
/stroom-review --untracked           # also review untracked files
```

By default the whole branch is reviewed: committed and uncommitted changes to
tracked files, and staged new files, are
reviewed. `--uncommitted` narrows that to the changes since your last commit.
Untracked files are left out unless you pass `--untracked`. Nothing
is posted to GitHub. The report is written to a scratch folder and shown in
the session. Set `UPSTREAM_REPO` if upstream isn't `gchq/stroom`.

The reviewer agents only have read tools, but the skill itself runs in your
normal session.
