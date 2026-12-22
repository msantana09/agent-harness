# Fix Next: Verify the Pick (step 2)

One claimed issue, checked in the main loop, no agents. Two questions, in order: has someone
already fixed it, and is the defect still there.

## Has someone already fixed it

The `in-progress` claim only protects against sessions that follow this skill. Others fix issues
directly and name the number only in a PR title or a `Closes #<n>` line, never claiming it. Run
`git fetch origin <integration branch>`, then:

- `git log origin/<integration branch> --oneline --grep '#<n>'`
- `gh pr list --state all --search '<n> in:title'` (a bare `--search '<n>'` over-matches: it hits
  any PR body holding those digits)
- `gh issue view <n> --json closedByPullRequestsReferences`: the PRs whose body closes the issue,
  which a title search misses.
- `issue_claim.py comments <n>`: `PR:` or link comments naming a PR or branch in another repo.
  Check a link's branch with
  `gh pr list --state all --head <branch> --json url,state,isCrossRepository` from that repo's
  checkout, skipping fork PRs: the head filter matches the branch name alone.

Read what a hit points at before acting on it:

- **A merged PR or landed commit that fixes the issue** → close it as fixed (below).
- **A merged PR or commit that only mentions the number** (the issue was filed as its follow-up)
  is not a fix.
- **An open PR** is not a fixed verdict, since a PR can stall or be abandoned. Someone else is on
  it: release the claim, note it, and take the next issue.

After more than a few minutes on one pick, list the backlog again (step 1) before taking the next.

## Is the defect still there

Check against `origin/<integration branch>`, since the main tree may sit on a feature branch:
`git grep -n <pattern> origin/<integration branch> -- <path>` and
`git show origin/<integration branch>:<file>`. Does the cited file, function or route still exist,
and is the claimed defect still present (grep the pattern, `git log -S` the fix, read the lines)?
A reproduction that needs a worktree is fine: the issue is already claimed and `$B` is the branch
(never in a `--dry-run`, which claims nothing).

An issue's own "check first" or "needs a data check" step is part of this verdict. Run it read-only
on the environment holding the data before the fix, or
`issue_claim.py release <n> <id> "unsized: <unblock condition>"` with that check as the condition.
The old code's own assumption and a code reading of the same premise do not replace it.

## Verdicts

Renew the claim first (The Claim Rule): a verdict writes to the issue, and only its holder may.

- **Fixed**, with a concrete commit → `gh issue close <n> --comment "Fixed in <sha>: <one line>"`.
- **Unverifiable** (cited code gone with no fix commit, claim not reproducible) →
  `gh issue close <n> --comment "Closing: <reason>"`.
- **Unreachable** (the defect is real, but no UI flow, API caller or operator path in use today
  triggers it, or the issue itself rates the trigger unlikely at today's traffic) →
  `gh issue close <n> --comment "Closing: unreachable - <the traced path>"`. Trace the path before
  building a fix. `security`-tagged issues and cleanup (dead code, naming, doc drift, tests) stay
  Live.
- **Needs a never-decide-alone call** (schema shape, data migration, public API contract,
  customer-visible change, spend; minus the pre-revenue carve-out in `rules/core-rules.md`),
  judged on the shape of the root-cause fix, not the issue's title. A fix that leaves stale rows
  or an old contract in place and skips them at read time is a shim, and the migration it avoids
  is the decision. "Customer-visible" means a customer would see a different result in the
  product (UI behaviour, output values, exported data); internal refactors, logging, tests, dev
  tooling and admin-only scripts are not, and are fixed directly. → comment the one decision it
  needs, `gh issue edit <n> --add-label needs-decision`, and only then
  `issue_claim.py release <n> <id> "needs a decision"`: released first, it could be picked as an
  ordinary fix. A later run's decision mode picks it up. Decision mode and a cluster run keep the
  claim instead, and ask (steps 1b and 1c).
- **Carries `needs-decision` with no recorded decision**, whichever path picked it (`--issue`, a
  cluster's lone remaining seed) → step 1b from its research item before any fix. A cluster with
  other members left asks in its decision round instead.
- **Live** → proceed on `$B`.

After a closing or released verdict, take the next issue from the file, claim it, and start here
again.
