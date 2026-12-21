# Fix Next: Decision Mode (step 1b)

Reached when step 1 routes here, or on `--decide`. The point is to turn one blocked issue into a
fixed one in the same run, so the ask has to earn the user's interrupt: research first, ask second,
fix third. A bare "A or B?" with no codebase work behind it is the failure this step exists to
prevent.

Pick from `blocked.json` (step 1's `backlog` command writes it). First element (`--newest`: last
element of the top level present). **One issue per run**: never batch several issues into one round
of questions; cluster mode (step 1c) is the one exception. **Claim it first** (The Claim Rule): the
research and the question take long enough that an unclaimed issue is certain to be picked twice.
The claim holds through the ask.

1. **Verify it is still live.** Step 2's checks. A `needs-decision` issue rots like any other: close
   it as fixed, unverifiable or unreachable rather than asking about it, then take the next one
   from the file. Step 2's "needs a decision" verdict never releases it here: that decision is what
   this mode is for.
2. **Research the decision at the binding surface.** Read the producer, the callers, the schema,
   the migration, the route: whatever the decision actually binds on. Main loop, or one agent if
   the surface is wide. Budget this like the fix itself: it is what makes the options real. For
   each option you must be able to state what changes in the code, what it costs, and what it
   breaks. For customer-visible copy, list every site that produces the state and what each means
   to the reader before drafting the sentence: one message often covers causes it misdescribes.
   The issue body is a claim: re-measure each magnitude, count or UI state an option rests on
   first, with a command or query at the claim's scope, or the rendered page for a chart or
   screen. A claim that stored data is wrong has no options until its affected-row count is taken
   read-only (`rules/core-rules.md` § Discovery Protocol). With no environment reachable, record
   the unblock condition on the issue,
   `issue_claim.py release <n> $B "unsized: <unblock condition>"`, and take the next one instead of
   asking. In a cluster that member drops out the same way; the others keep their claims.
3. **Ask.** First create `$B`'s worktree (step 3 item 1): the sweep keeps the claim only while the
   branch exists, and the answer can take longer than its two hours. Write the background in two or
   three lines (what the issue is, what the research found, which figures were re-measured and
   which are still the issue's, what each option costs) and call `AskUserQuestion` in the same
   turn, loading it with `ToolSearch` when it is deferred. Options name what they do in plain
   speech, never artifact identifiers. Include a "leave it as is / close it" option whenever that
   is a real answer. Up to 4 questions per call when one issue genuinely needs several; a second
   round is allowed if the first answer opens a new fork. Before acting on the answer,
   `issue_claim.py holder <n>` must still name `$B`; if it does not, another session has the issue:
   stop and say so.
4. **Record the decision on the issue** before any edit. The claim stays on:

   ```bash
   gh issue comment <n> --body "Decision: <what was chosen>
   Instead of: <the alternative not taken>"
   gh issue edit <n> --remove-label needs-decision
   ```

5. **Fix it.** Steps 3-5 on the claimed branch, with the decision as the spec. If the answer was
   "don't", skip the fix, remove the worktree (a cluster keeps it for its other members) and close
   the issue:
   `gh issue close <n> --comment "Decision: <the call>. Instead of: <what was not done>."` The
   closed issue is the run's deliverable. If the answer keeps the issue open but not for now
   (deferred, or owned by other work that will close it), label it
   `gh issue edit <n> --add-label parked`, release the claim and remove the worktree; the Decision
   comment says why. An open, unlabelled decided issue sits at the front of every pick.

`--dry-run` stops after item 2, printing the pick, its liveness verdict, and the question it would
have asked. It never claims, asks, or labels.
