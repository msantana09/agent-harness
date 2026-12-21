# Fix Next: Cluster Mode (step 1c)

Reached on `--cluster`. Up to N issues (default 3) that one change fixes together: one branch, one
PR, every decision asked in one round before any fix. The pool is both files from step 1: needing
a decision does not disqualify an issue here, and step 1's count routing does not apply.

The "step 1b item N" citations below are the numbered items in `decision-mode.md`: read that file
before the decision round (item 5).

1. **Pick the cluster.** Read-only. Walk the pool in pick order (priority then age; `--newest`:
   newest in the top level; `--issue <n>`: that issue); the first issue that shares a file, a
   module, or a root cause with another pool issue is the seed, and up to N-1 of those related
   issues are its members. A shared title prefix alone is not a cluster. Read titles and cited
   paths first, bodies only for candidates. No issue has a partner → say so and route on step 1's
   counts as if `--cluster` had not been passed; the other flags still apply.
2. **Claim and verify the seed** (The Claim Rule, step 2). A dead seed is closed as step 2 says;
   pick the cluster again. The seed's branch `$B` is the cluster's branch.
3. **Join each member to `$B`**, then verify it (step 2):

   ```bash
   issue_claim.py join <n> <seed> <id>  # <id>: your claim on the seed. Claims <n> on $B
   ```

   Exit 2 → another session holds it: drop it. Exit 3 naming your seed claim as gone → release
   every member joined so far and pick again. A fixed, unverifiable or unreachable member is closed
   as step 2 says and drops out; so does one with another session's open PR, after
   `issue_claim.py release <n> <id> "<why>"`. A member that needs a never-decide-alone call stays
   in: it goes to the decision round, not to the `needs-decision` label. If only the seed is left,
   finish as a single-issue run.
4. **Create `$B`'s worktree now** (step 3 item 1). The sweep keeps every claim on `$B` alive only
   while the branch exists, and the decision round can outlast its two hours. Then check the seed's
   claim and every member's (The Claim Rule). A member that is gone drops out. A seed that is gone
   means `$B` is another session's branch name: release every member, remove the worktree and `$B`,
   and pick again.
5. **Decision round**, when a member needs a decision, or on `--confirm`. Research each decision at
   the binding surface (step 1b item 2). Write the roster (one line per member: number, what its fix
   changes) and two or three lines of background per decision, then call `AskUserQuestion` in the
   same turn: one question per decision, up to 4 per call, another call for the rest. `--confirm`
   adds "work this cluster?". Once the answers are in, check that every member's own claim still
   stands (The Claim Rule) and drop any that does not. Record each decision on its issue (step 1b
   item 4); a "don't" or "not now" answer closes or parks that member (step 1b item 5). A "no" to
   the cluster releases every claim and removes the worktree.
6. **Fix and review.** A fix that lands in another repo follows `cross-repo.md` from here on. On
   `$B`, one member at a time: step 3 items 2-4, reproducing test first, one commit per issue.
   Then step 4 once over the whole branch diff. Parallel agents for a large cluster work in `$B`'s
   worktree itself, never in per-lane worktrees they cannot reach.
7. **Open the PR** (step 5) with every member's number in the title, since another session's step 2
   title search is what keeps it off them, and one `Closes #<n>` per member above the divider.
   Comment the PR URL on each member.

`--dry-run` stops after item 1 plus step 2's read-only searches on each member, printing the
cluster, each verdict, and the questions it would ask. No claims.
