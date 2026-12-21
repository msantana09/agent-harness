# Fix Next: A Fix That Lands in Another Repo

Reached from step 2 or 3 when the fix belongs in another repo: code this one links to or vendors,
or any file whose source of truth is a different checkout. The issue and its claim stay here; the
branch, the fix, the review and the PR move to that repo. Read this in full before the first edit
there, and again after a compaction.

1. **Cut the fix branch in that repo** from its fresh integration branch, through its own worktree
   script where it has one. Name it anything but `fix/issue-<n>-*`: there, `#<n>` is a different
   issue. Push it before writing the fix, so the next item can see it; it still points at the
   integration branch's head, so the push publishes no new commit.
2. **Link the claim to it, from this repo**, once per issue (a cluster links every member):

   ```bash
   issue_claim.py link <n> <id> <owner/name> <branch>
   ```

   The claim stays on `$B`, which is never created here. If step 3 item 1 already made it, remove
   its worktree, then the branch with `git branch -d $B`: while `$B` exists on this machine, the
   sweep keeps the claim here whatever happens to the linked fix. The sweep keeps the claim while
   `<branch>` has an open PR in `<owner/name>`, or is on that remote with no PR yet. A link counts
   only for the claim it names, so exit 2 means the claim is gone: stop and report who holds it.
3. **Steps 3 and 4 on that branch**: reproducing test first, that repo's quality gates and commit
   rules, then the review with `--path <that worktree>`. A cluster fixes its members there, one
   commit per issue (cluster-mode item 6).
4. **Step 5 in that repo**: its checks before a push, run in this fix branch's worktree; the draft
   PR under that repo's PR-body rules; then `Skill("wrapup")` with the PR number, from that repo's
   checkout. Name the issue in the body as plain text, not with a closing keyword: the merge does
   not close it. When that repo is public and this one is private, leave out what the issue says
   that is not public. From this repo, `gh issue comment <n> --body "PR: <url>"` for each issue.
5. **After the merge**, from this repo, close each issue:
   `gh issue close <n> --comment "Fixed in <owner/name>@<merge sha>: <one line>"`. An issue left
   open when no session gets here goes back to the pick list: the sweep releases a linked claim
   once its PR is merged or closed, and the next pick's step 2 finds that PR through the link
   comment. A merged PR that fixes the issue closes it as fixed; a PR closed unmerged leaves the
   issue to be fixed again.
