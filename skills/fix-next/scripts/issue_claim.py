#!/usr/bin/env python3
"""List the issues fix-next may pick, and claim, release and inspect its claims on GitHub.

A claim is a comment on the issue plus the `in-progress` label. Adding a label is not a lock (two
sessions can both add it), so the comments decide: the earliest claim comment not yet released
wins. `claim` posts its comment, waits, reads the comments back, and deletes its own if an earlier
claim beat it. Only the winner adds the label, then checks that its claim still stands. A claim
comment with no label is one still being made, and holds the issue for two minutes; after that its
session is taken for dead. Whether a claim still stands is read after the last write that depends
on it, never only before.

A claim's id is its comment's id. `claim` and `join` print it on stderr, and `release` and `link`
take it: two sessions can ask for the same branch name, so a branch does not say whose claim it is.

On a public repo anyone can open an issue or comment, so neither counts by itself:

* `backlog` lists an issue there, and `claim` and `join` take one, only when someone who can write
  to the repo opened it or put on a label it still has. `backlog` names the rest on stderr.
* A claim, link or release comment counts only when its author can write to the repo, on private
  repos too. `comments` prints an issue's comments under the same rule.

A claim names its machine by a hash of the hostname and home folder, never by the hostname.

Run from inside the repo checkout: `gh` resolves the repo from the working directory. A fix that
lands in another repo leaves the claim as it is and adds a link comment naming that repo's branch,
which the sweep also checks while the claim stays active.

    issue_claim.py backlog <folder>        write issues.json (pickable) and blocked.json
                                           (needs-decision) there, highest priority then oldest
                                           first, and print the counts
    issue_claim.py comments <n>            print the comments whose authors can write to the repo,
                                           one JSON object a line: id, body, created_at, author
    issue_claim.py claim <n> <slug>        print the branch on a win, and "claim id: <id>" on
                                           stderr; a held issue is a loss even for the session that
                                           holds it, and so is one labelled parked or trigger-gated
    issue_claim.py claim <n> --branch <b>  same, on existing branch <b> (local or origin)
    issue_claim.py link <n> <id> <owner/name> <b>
                                           record that the fix for your claim <id> is branch <b> of
                                           <owner/name> (pushed)
    issue_claim.py join <n> <seed> <id>    claim <n> on the branch of your claim <id> on <seed>
                                           (--cluster)
    issue_claim.py release <n> <id> <reason>
                                           release your claim <id>: a release comment, and the
                                           label comes off
    issue_claim.py holder <n>              print id<TAB>branch<TAB>host<TAB>claimed-at
    issue_claim.py sweep                   release dead claims on open issues

Exit codes: 0 ok, 1 unclaimed (holder), 2 the issue is not yours to work on, 3 usage or
gh error.
"""

import hashlib
import json
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LABEL = "in-progress"
BLOCKED_LABEL = "needs-decision"
SET_ASIDE_LABELS = {"parked", "trigger-gated"}
PRIORITY_RANK = {"priority:high": 0, "priority:low": 2}
UNRANKED = 1  # priority:medium, or no priority label
WRITE_PERMISSIONS = {"admin", "write"}
CLAIM_PREFIX = "Claimed by a fix-next session."
RELEASE_PREFIX = "Released fix-next claim"
RELEASED_ID_RE = re.compile(r"^Released fix-next claim on `[^`]+` \(claim (\d+)\)")
LINK_PREFIX = "Fix-next claim's fix lands in another repo."
CLAIM_RE = re.compile(
    r"^Claimed by a fix-next session\. Branch: `([^`]+)`(?:.*?Host: `([^`]+)`)?", re.S
)
LINK_RE = re.compile(
    r"^Fix-next claim's fix lands in another repo\."
    r" Repo: `([^`]+)` Branch: `([^`]+)` Claim: `(\d+)`"
)
BRANCH_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
ISSUE_FIELDS = (
    ".[] | select(.pull_request | not) | {number, title, body, url: .html_url,"
    " createdAt: .created_at, author: .user.login, labels: [.labels[].name]}"
)
ONE_ISSUE_FIELDS = (
    "{number, author: .user.login, labels: [.labels[].name],"
    " isPullRequest: (.pull_request != null)}"
)
LABEL_EVENT_FIELDS = '.[] | select(.event == "labeled") | {label: .label.name, actor: .actor.login}'
COMMENT_FIELDS = ".[] | {id, body, created_at, author: .user.login}"
READBACK_DELAY_S = 3
UNLABELLED_GRACE_S = 120
STALE_SAME_HOST_S = 2 * 3600
STALE_OTHER_HOST_S = 24 * 3600

type Json = dict[str, Any]
type Runner = Callable[[list[str]], str]
type Sleep = Callable[[float], None]


class GhError(RuntimeError):
    pass


class SetAside(RuntimeError):
    """The issue carries a label that says it is not being worked."""


def run(args: list[str]) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise GhError(f"{' '.join(args[:3])}: {result.stderr.strip()}")
    return result.stdout


def this_host() -> str:
    """This machine's name in a claim: stable here, and not the hostname on a public issue."""
    name = f"{socket.gethostname().split('.')[0]}:{Path.home()}"
    return hashlib.sha256(name.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Claim:
    comment_id: int
    branch: str
    host: str | None
    created_at: datetime


def branch_for(number: int, slug: str) -> str:
    return f"fix/issue-{number}-{slug}"


def writers(logins: Iterable[str | None], runner: Runner) -> set[str]:
    """The logins that can write to the repo. GitHub answers `read` for a passer-by on a public
    repo, `none` for an app, and 404 for an account that is gone (whose login can be null)."""
    found = set()
    for login in {login for login in logins if login}:
        path = f"repos/{{owner}}/{{repo}}/collaborators/{login}/permission"
        try:
            permission = runner(["gh", "api", path, "--jq", ".permission"]).strip()
        except GhError as exc:
            if "HTTP 404" not in str(exc):
                raise
            continue
        if permission in WRITE_PERMISSIONS:
            found.add(login)
    return found


def rank(issue: Json) -> tuple[int, str]:
    """Priority level, then age."""
    levels = [PRIORITY_RANK[label] for label in issue["labels"] if label in PRIORITY_RANK]
    return min(levels, default=UNRANKED), issue["createdAt"]


def is_public(runner: Runner) -> bool:
    out = runner(["gh", "api", "repos/{owner}/{repo}", "--jq", ".visibility"])
    return out.strip() == "public"


def outsiders_among(issues: list[Json], runner: Runner) -> list[Json]:
    """The issues that nobody who can write to the repo opened or labelled. Who put a label on
    decides, not its name: an issue template labels in its author's name, and some accounts can
    label but not write."""
    trusted = writers((issue["author"] for issue in issues), runner)
    unknown = [issue for issue in issues if issue["author"] not in trusted]
    return [issue for issue in unknown if not writers(labellers(issue, runner), runner)]


def labellers(issue: Json, runner: Runner) -> set[str | None]:
    """Who last put on each label the issue has now."""
    if not issue["labels"]:
        return set()
    path = f"repos/{{owner}}/{{repo}}/issues/{issue['number']}/events?per_page=100"
    out = runner(["gh", "api", "--paginate", path, "--jq", LABEL_EVENT_FIELDS])
    events = [json.loads(line) for line in out.splitlines() if line.strip()]
    latest = {event["label"]: event["actor"] for event in events}
    return {latest[label] for label in issue["labels"] if label in latest}


def backlog(runner: Runner = run) -> tuple[list[Json], list[Json], list[Json]]:
    """Open issues in pick order: (pickable, waiting on a decision, left out as an outsider's)."""
    listing = "repos/{owner}/{repo}/issues?state=open&per_page=100"
    out = runner(["gh", "api", "--paginate", listing, "--jq", ISSUE_FIELDS])
    issues = sorted((json.loads(line) for line in out.splitlines() if line.strip()), key=rank)
    outsiders = outsiders_among(issues, runner) if is_public(runner) else []
    current = [
        issue
        for issue in issues
        if issue not in outsiders and (SET_ASIDE_LABELS | {LABEL}).isdisjoint(issue["labels"])
    ]
    pickable = [issue for issue in current if BLOCKED_LABEL not in issue["labels"]]
    blocked = [issue for issue in current if BLOCKED_LABEL in issue["labels"]]
    return pickable, blocked, outsiders


def write_backlog(folder: Path, runner: Runner = run) -> None:
    pickable, blocked, outsiders = backlog(runner)
    (folder / "issues.json").write_text(json.dumps(pickable, indent=1))
    (folder / "blocked.json").write_text(json.dumps(blocked, indent=1))
    print(f"{len(pickable)} pickable, {len(blocked)} waiting on a decision")
    if outsiders:
        numbers = " ".join(f"#{issue['number']}" for issue in outsiders)
        print(
            f"left out {len(outsiders)} opened by people who cannot write to this repo: {numbers}"
            " (a label from someone who can write lets one in)",
            file=sys.stderr,
        )


def active_claim(comments: list[Json]) -> Claim | None:
    """The earliest claim comment not yet released, ignoring labels. A release that names no claim
    comment frees whichever claim stands."""
    active: Claim | None = None
    for comment in sorted(comments, key=lambda comment: comment["id"]):
        body = comment["body"]
        if body.startswith(RELEASE_PREFIX):
            named = RELEASED_ID_RE.match(body)
            if named is None or (active and active.comment_id == int(named[1])):
                active = None
        elif active is None and (m := CLAIM_RE.match(body)):
            created = datetime.fromisoformat(comment["created_at"])
            active = Claim(comment["id"], m.group(1), m.group(2), created)
    return active


def links(comments: list[Json], claim: Claim) -> list[tuple[str, str]]:
    """(repo, branch) of every link comment that names *claim*'s comment: one written for a claim
    that was replaced before it posted counts for none."""
    return [
        (m.group(1), m.group(2))
        for comment in comments
        if (m := LINK_RE.match(comment["body"])) and int(m.group(3)) == claim.comment_id
    ]


def trusted_comments(
    n: int, runner: Runner = run, prefixes: str | tuple[str, ...] = ""
) -> list[Json]:
    """The issue's comments that start with one of *prefixes* and whose authors can write here."""
    path = f"repos/{{owner}}/{{repo}}/issues/{n}/comments"
    out = runner(["gh", "api", "--paginate", path, "--jq", COMMENT_FIELDS])
    comments = [json.loads(line) for line in out.splitlines() if line.strip()]
    found = [comment for comment in comments if comment["body"].startswith(prefixes)]
    trusted = writers((comment["author"] for comment in found), runner)
    return [comment for comment in found if comment["author"] in trusted]


def fetch_comments(n: int, runner: Runner) -> list[Json]:
    """The claim, link and release comments."""
    return trusted_comments(n, runner, (CLAIM_PREFIX, LINK_PREFIX, RELEASE_PREFIX))


def fetch_issue(n: int, runner: Runner) -> Json:
    return json.loads(runner(["gh", "issue", "view", str(n), "--json", "state,labels"]))


def has_label(issue: Json) -> bool:
    return any(label["name"] == LABEL for label in issue["labels"])


def holder(n: int, runner: Runner = run) -> Claim | None:
    """The live claim: the comment state, counted only while the label is on."""
    if not has_label(fetch_issue(n, runner)):
        return None
    return active_claim(fetch_comments(n, runner))


def post_comment(n: int, body: str, runner: Runner) -> int:
    path = f"repos/{{owner}}/{{repo}}/issues/{n}/comments"
    out = runner(["gh", "api", "-X", "POST", path, "-f", f"body={body}", "--jq", ".id"])
    return int(out.strip())


def release(n: int, claim_id: int, reason: str, runner: Runner = run) -> tuple[bool, str]:
    """Release claim <claim_id>. Returns (False, holder's branch) when that is not the claim that
    stands, and then changes nothing."""
    current = active_claim(fetch_comments(n, runner))
    if current is None or current.comment_id != claim_id:
        return False, current.branch if current else "none"
    free(n, current, reason, runner)
    return True, current.branch


def free(n: int, c: Claim | None, reason: str, runner: Runner) -> None:
    """Release claim *c* and take the label off. The label carries no owner, so a claim that landed
    in between gets it back."""
    if c:
        post_release(n, c, reason, runner)
    runner(["gh", "issue", "edit", str(n), "--remove-label", LABEL])
    if active_claim(fetch_comments(n, runner)):
        runner(["gh", "issue", "edit", str(n), "--add-label", LABEL])


def post_release(n: int, c: Claim, reason: str, runner: Runner) -> None:
    post_comment(n, f"{RELEASE_PREFIX} on `{c.branch}` (claim {c.comment_id}): {reason}", runner)


def claim(
    n: int,
    slug: str,
    runner: Runner = run,
    sleep: Sleep = time.sleep,
    host: str | None = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return (won, branch). On a loss, branch is the holder's."""
    return _claim(n, branch_for(n, slug), runner, sleep, host, now)


def claim_branch(
    n: int, branch: str, runner: Runner = run, sleep: Sleep = time.sleep, host: str | None = None
) -> tuple[bool, str]:
    """Claim <n> on an existing branch (an issue folded into other work), not a minted one."""
    _check_branch(branch)
    if not _branch_exists(branch, runner):
        raise GhError(f"branch {branch!r} exists neither locally nor on origin")
    return _claim(n, branch, runner, sleep, host)


def link(n: int, claim_id: int, repo: str, branch: str, runner: Runner = run) -> tuple[bool, str]:
    """Record that the fix for live claim <claim_id> is <branch> of <repo>. The claim itself is
    untouched. Returns (False, holder's branch) when <claim_id> is not the live claim, or stopped
    being it before the link landed."""
    _check_branch(branch)
    if not REPO_RE.match(repo):
        raise ValueError(f"invalid repo, expected owner/name: {repo!r}")
    if not _branch_exists(branch, runner, repo):
        raise GhError(f"branch {branch!r} is not on {repo}; push it first")
    current = holder(n, runner)
    if current is None or current.comment_id != claim_id:
        return False, current.branch if current else "none"
    where = f"Repo: `{repo}` Branch: `{branch}` Claim: `{current.comment_id}`"
    post_comment(n, f"{LINK_PREFIX} {where}", runner)
    # A linked claim outlives the sweep, so one that stands now stays.
    current = holder(n, runner)
    if current is None or current.comment_id != claim_id:
        return False, current.branch if current else "none"
    return True, branch


def join(
    n: int,
    seed: int,
    seed_claim_id: int,
    runner: Runner = run,
    sleep: Sleep = time.sleep,
    host: str | None = None,
) -> tuple[bool, str]:
    """Claim <n> on the branch of live claim <seed_claim_id> on <seed>, so one cluster branch keeps
    every claim alive."""
    seed_claim = holder(seed, runner)
    if seed_claim is None or seed_claim.comment_id != seed_claim_id:
        raise GhError(f"claim {seed_claim_id} on #{seed} is gone; nothing joined it")
    return _claim(n, seed_claim.branch, runner, sleep, host)


def _check_branch(branch: str) -> None:
    if not BRANCH_RE.match(branch):
        raise ValueError(f"invalid branch name: {branch!r}")


def _claim(
    n: int,
    branch: str,
    runner: Runner,
    sleep: Sleep,
    host: str | None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    _check_branch(branch)
    path = f"repos/{{owner}}/{{repo}}/issues/{n}"
    opened = json.loads(runner(["gh", "api", path, "--jq", ONE_ISSUE_FIELDS]))
    if opened["isPullRequest"]:  # GitHub numbers both alike, and `gh issue` takes either
        raise GhError(f"#{n} is a pull request, not an issue")
    if is_public(runner) and outsiders_among([opened], runner):
        raise GhError(
            f"nobody who can write to this repo opened or labelled #{n}; label it to let it in"
        )
    # The label goes on after its claim comment, so it is read after it too: read first, it would
    # miss a claim finished between the two reads.
    current = active_claim(fetch_comments(n, runner))
    issue = fetch_issue(n, runner)
    if issue["state"] != "OPEN":
        raise GhError(f"issue #{n} is {issue['state']}, not open")
    if aside := SET_ASIDE_LABELS & {label["name"] for label in issue["labels"]}:
        raise SetAside(f"#{n} is labelled {', '.join(sorted(aside))} - pick the next issue")
    if current:
        age = ((now or datetime.now(UTC)) - current.created_at).total_seconds()
        if has_label(issue) or age < UNLABELLED_GRACE_S:
            return False, current.branch
        post_release(n, current, "its session never labelled it", runner)
    host = host or this_host()
    mine = post_comment(n, f"{CLAIM_PREFIX} Branch: `{branch}` Host: `{host}`", runner)
    sleep(READBACK_DELAY_S)
    winner = active_claim(fetch_comments(n, runner))
    if winner is None or winner.comment_id != mine:
        runner(["gh", "api", "-X", "DELETE", f"repos/{{owner}}/{{repo}}/issues/comments/{mine}"])
        if winner is None:
            raise GhError(
                f"the claim on #{n} did not count: this account cannot write to the repo, or a"
                " release landed on top of it"
            )
        return False, winner.branch
    runner(["gh", "issue", "edit", str(n), "--add-label", LABEL])
    # A session that stalled past the grace period may have been replaced before it labelled.
    standing = active_claim(fetch_comments(n, runner))
    if standing is None:
        raise GhError(f"the claim on #{n} was released while it was being made")
    if standing.comment_id != mine:
        return False, standing.branch
    print(f"claim id: {mine}", file=sys.stderr)
    return True, branch


def _branch_exists(branch: str, runner: Runner, repo: str | None = None) -> bool:
    if repo:
        # No checkout of <repo> is known here, so only its GitHub remote counts. matching-refs
        # answers [] for a missing branch, and also lists every branch the name prefixes.
        path = f"repos/{repo}/git/matching-refs/heads/{branch}"
        refs = runner(["gh", "api", path, "--jq", ".[].ref"])
        return f"refs/heads/{branch}" in refs.splitlines()
    if runner(["git", "branch", "--list", branch]).strip():
        return True
    # The full ref: ls-remote also matches a bare `ledger` against refs/heads/ws/ledger.
    return bool(runner(["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"]).strip())


def _has_open_pr(branch: str, runner: Runner) -> bool:
    """Whether this repo's own <branch> has an open PR: `--head` also finds a fork's."""
    out = runner(
        ["gh", "pr", "list", "--state", "open", "--head", branch, "--json", "isCrossRepository"]
    )
    return any(not pr["isCrossRepository"] for pr in json.loads(out))


def is_dead(
    c: Claim, runner: Runner, now: datetime, host: str, linked: Sequence[tuple[str, str]] = ()
) -> bool:
    """Dead = old enough, no open PR and no branch visible from here, and no linked fix in another
    repo still in progress (_linked_fix_open).

    Another machine's unpushed branch is invisible here, so a claim from another host waits the
    longer threshold. A link whose repo cannot be read raises, and the sweep keeps the claim.
    """
    age = (now - c.created_at).total_seconds()
    threshold = STALE_SAME_HOST_S if c.host == host else STALE_OTHER_HOST_S
    if age < threshold:
        return False
    if _has_open_pr(c.branch, runner) or _branch_exists(c.branch, runner):
        return False
    return not any(_linked_fix_open(b, runner, r, c.created_at) for r, b in linked)


def _linked_fix_open(branch: str, runner: Runner, repo: str, claimed_at: datetime) -> bool:
    """Whether a linked fix is still in progress: an open PR, or a branch with no PR yet.

    A merged or closed PR ends it, branch left or not: the other repo's merge cannot close the
    issue here, so the claim is released and the issue goes back to the pick list. `--head` matches
    the branch name alone, so a fork's PR and a PR that finished before the claim (an earlier use
    of the name) are another fix's and count for nothing.
    """
    out = runner(
        ["gh", "pr", "list", "-R", repo, "--state", "all", "--head", branch]
        + ["--json", "state,closedAt,isCrossRepository"]
    )
    states = {
        pr["state"]
        for pr in json.loads(out)
        if not pr["isCrossRepository"]
        and (pr["state"] == "OPEN" or datetime.fromisoformat(pr["closedAt"]) >= claimed_at)
    }
    return "OPEN" in states if states else _branch_exists(branch, runner, repo)


def sweep(runner: Runner = run, now: datetime | None = None, host: str | None = None) -> list[str]:
    now = now or datetime.now(UTC)
    host = host or this_host()
    out = runner(
        ["gh", "issue", "list", "--state", "open", "--label", LABEL]
        + ["--limit", "200", "--json", "number"]
    )
    released = []
    for n in (issue["number"] for issue in json.loads(out)):
        comments = fetch_comments(n, runner)
        c = active_claim(comments)
        if c is None:
            free(n, None, "", runner)
            released.append(f"#{n}: label without a claim comment")
            continue
        linked = links(comments, c)
        try:
            dead = is_dead(c, runner, now, host, linked)
        except (GhError, subprocess.TimeoutExpired) as exc:
            if not linked:
                raise
            # A linked repo that cannot be read (deleted, no access) proves nothing about the claim.
            print(f"issue_claim: kept #{n}: cannot read its linked repo: {exc}", file=sys.stderr)
            continue
        if dead:
            reason = (
                "linked fix finished or gone - its PR merged or closed, or its branch is gone; "
                "the link comment names it"
                if linked
                else "stale - no open PR and no branch"
            )
            free(n, c, reason, runner)
            released.append(f"#{n}: {c.branch}")
    return released


def _report(outcome: tuple[bool, str], lost: str) -> int:
    """Print the branch of a won claim, or *lost* with the holder's branch filled in."""
    won, branch = outcome
    if won:
        print(branch)
        return 0
    print(lost.format(branch=branch), file=sys.stderr)
    return 2


def main(argv: list[str]) -> int:
    pick_another = "#{n} is already claimed on `{branch}` - pick the next issue"
    leave_out = "#{n} is already claimed on `{branch}` - leave it out of the cluster"
    try:
        match argv:
            case ["backlog", folder]:
                write_backlog(Path(folder))
                return 0
            case ["comments", n]:
                for comment in trusted_comments(int(n)):
                    print(json.dumps(comment))
                return 0
            case ["claim", n, "--branch", existing]:
                return _report(claim_branch(int(n), existing), pick_another.replace("{n}", n))
            case ["claim", n, slug] if not slug.startswith("-"):
                return _report(claim(int(n), slug), pick_another.replace("{n}", n))
            case ["link", n, claim_id, repo, existing]:
                lost = f"#{n}: claim {claim_id} is gone (holder: `{{branch}}`) - nothing linked"
                return _report(link(int(n), int(claim_id), repo, existing), lost)
            case ["join", n, seed, seed_claim_id]:
                outcome = join(int(n), int(seed), int(seed_claim_id))
                return _report(outcome, leave_out.replace("{n}", n))
            case ["release", n, claim_id, *reason] if reason:
                lost = f"#{n}: claim {claim_id} is gone (holder: `{{branch}}`) - nothing released"
                return _report(release(int(n), int(claim_id), " ".join(reason)), lost)
            case ["holder", n]:
                c = holder(int(n))
                if c is None:
                    return 1
                host = c.host or "unknown-host"
                print(f"{c.comment_id}\t{c.branch}\t{host}\t{c.created_at.isoformat()}")
                return 0
            case ["sweep"]:
                for line in sweep():
                    print(f"released {line}")
                return 0
    except SetAside as exc:
        print(exc, file=sys.stderr)
        return 2
    except (GhError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"issue_claim: {exc}", file=sys.stderr)
        return 3
    print(__doc__, file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
