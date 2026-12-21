# Fix Next: Labels

Once per repo, before the first claim. `gh label list --limit 200` shows which exist; create only
the missing ones:

```bash
gh label create in-progress --color FBCA04 -d "Claimed by a running fix-next session"
gh label create needs-decision --color D93F0B -d "Blocked on a decision only the user can make"
gh label create parked --color EEEEEE -d "Not being worked; see the latest Decision comment"
gh label create trigger-gated --color EEEEEE -d "Waits for an event its Decision comment names"
gh label create priority:high --color B60205 -d "Wrong output, data or security, or a named loss"
gh label create priority:medium --color FBCA04 -d "Operator or dev pain, or a plausible hazard"
gh label create priority:low --color C2E0C6 -d "Cleanup, cosmetics, dead code"
```
