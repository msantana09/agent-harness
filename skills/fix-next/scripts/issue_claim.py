#!/usr/bin/env python3
"""List the issues fix-next may pick, and claim, renew, release and inspect its claims on GitHub.

A claim on issue <n> is the ref `refs/fix-next/issue-<n>` in the issue's repo. It points at a
parentless commit whose message is the claim as JSON: id, branch, host, when it was made and last
renewed, and the linked fixes. The ref is the lock: every change to it goes through `updateRefs`,
which GitHub applies only while the ref still has the value the change was decided on. So one of
two sessions creates it, and a sweep that judged a claim since renewed, linked or replaced frees
nothing. Branch lists and clones do not show the ref, and only accounts that can write to the repo
can change it.

`claim` also comments on the issue and adds the `in-progress` label, and a release undoes the label
and says why. Those are for people: nothing here reads them to decide who holds an issue, and one
that cannot be written is a warning.

`claim` and `join` print the claim's id on stderr. `renew`, `link` and `release` take it: two
sessions can ask for the same branch name, so a branch does not say whose claim it is.

On a public repo anyone can open an issue or comment, so neither counts by itself. `backlog` lists
an issue there, and `claim` and `join` take one, only when someone who can write to the repo opened
it or put on a label it still has; `backlog` names the rest on stderr. `comments` prints only the
comments of people who can write, on private repos too.

A claim names its machine by a hash of the hostname and home folder, never by the hostname, and its
commit has no person as author.

Run from inside the repo checkout: `gh` resolves the repo from the working directory.

    issue_claim.py backlog <folder>        write issues.json (pickable) and blocked.json
                                           (needs-decision) there, highest priority then oldest
                                           first, and print the counts
    issue_claim.py comments <n>            print the comments whose authors can write to the repo,
                                           one JSON object a line: id, body, created_at, author
    issue_claim.py claim <n> <slug>        print the branch on a win, and "claim id: <id>" on
                                           stderr; a held issue is a loss even for the session that
                                           holds it, and so is one labelled parked or trigger-gated
    issue_claim.py claim <n> --branch <b>  same, on existing branch <b> (local or origin)
    issue_claim.py renew <n> <id>          print the branch when claim <id> is still yours, and
                                           restart the time the sweep gives it
    issue_claim.py link <n> <id> <owner/name> <b>
                                           renew, and record that the fix for your claim <id> is
                                           branch <b> of <owner/name> (pushed)
    issue_claim.py join <n> <seed> <id>    claim <n> on the branch of your claim <id> on <seed>
                                           (--cluster)
    issue_claim.py release <n> <id> <reason>
                                           release your claim <id>
    issue_claim.py holder <n>              print id<TAB>branch<TAB>host<TAB>claimed-at
    issue_claim.py sweep                   release dead claims, and those on closed issues

Exit codes: 0 ok, 1 unclaimed (holder), 2 the issue is not yours to work on, 3 usage or
gh error.
"""

import hashlib
import json
import re
import secrets
import socket
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LABEL = "in-progress"
BLOCKED_LABEL = "needs-decision"
SET_ASIDE_LABELS = {"parked", "trigger-gated"}
PRIORITY_RANK = {"priority:high": 0, "priority:low": 2}
UNRANKED = 1  # priority:medium, or no priority label
WRITE_PERMISSIONS = {"admin", "write"}
REF_PREFIX = "refs/fix-next/issue-"
NO_OID = "0" * 40  # what updateRefs calls a ref that does not exist
BRANCH_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
ISSUE_FIELDS = (
    ".[] | select(.pull_request | not) | {number, title, body, url: .html_url,"
    " createdAt: .created_at, author: .user.login, labels: [.labels[].name]}"
)
ONE_ISSUE_FIELDS = (
    "{number, state, author: .user.login, labels: [.labels[].name],"
    " isPullRequest: (.pull_request != null)}"
)
LABEL_EVENT_FIELDS = '.[] | select(.event == "labeled") | {label: .label.name, actor: .actor.login}'
COMMENT_FIELDS = ".[] | {id, body, created_at, author: .user.login}"
REF_FIELDS = ".[] | {ref, oid: .object.sha}"
REPO_QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    id defaultBranchRef { target { ... on Commit { tree { oid } } } }
  }
}"""
SWAP_QUERY = """mutation($repo: ID!, $ref: GitRefname!, $old: GitObjectID!, $new: GitObjectID!) {
  updateRefs(input: {
    repositoryId: $repo, refUpdates: [{name: $ref, beforeOid: $old, afterOid: $new, force: true}]
  }) { clientMutationId }
}"""
STALE_SAME_HOST_S = 2 * 3600
STALE_OTHER_HOST_S = 24 * 3600

type Json = dict[str, Any]
type Runner = Callable[[list[str]], str]


class GhError(RuntimeError):
    pass


class SetAside(RuntimeError):
    """The issue carries a label that says it is not being worked."""


def run(args: list[str]) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise GhError(f"{' '.join(args[:3])}: no answer in 30 seconds") from exc
    if result.returncode != 0:
        raise GhError(f"{' '.join(args[:3])}: {result.stderr.strip()}")
    return result.stdout


def records(out: str) -> list[Json]:
    """The JSON objects `gh --jq` printed, one a line. Not splitlines(), which also breaks at
    characters that gh leaves as they are inside a string, such as U+0085."""
    return [json.loads(line) for line in out.split("\n") if line.strip()]


def this_host() -> str:
    """This machine's name in a claim: stable here, and not the hostname on a public issue."""
    name = f"{socket.gethostname().split('.')[0]}:{Path.home()}"
    return hashlib.sha256(name.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Claim:
    id: str
    branch: str
    host: str
    claimed_at: datetime
    renewed_at: datetime
    links: tuple[tuple[str, str], ...] = ()  # (owner/name, branch) of a fix in another repo
    oid: str = NO_OID  # the commit this was read from, which a change to the claim must still find

    def message(self) -> str:
        fields = {"id": self.id, "branch": self.branch, "host": self.host}
        times = {"claimed_at": self.claimed_at, "renewed_at": self.renewed_at}
        stamps = {name: at.isoformat() for name, at in times.items()}
        return json.dumps({**fields, **stamps, "links": self.links})

    @classmethod
    def parse(cls, message: str, oid: str) -> Claim:
        raw = json.loads(message)
        return cls(
            raw["id"],
            raw["branch"],
            raw["host"],
            datetime.fromisoformat(raw["claimed_at"]),
            datetime.fromisoformat(raw["renewed_at"]),
            tuple((repo, branch) for repo, branch in raw["links"]),
            oid,
        )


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
    latest = {event["label"]: event["actor"] for event in records(out)}
    return {latest[label] for label in issue["labels"] if label in latest}


def backlog(runner: Runner = run) -> tuple[list[Json], list[Json], list[Json]]:
    """Open issues in pick order: (pickable, waiting on a decision, left out as an outsider's)."""
    listing = "repos/{owner}/{repo}/issues?state=open&per_page=100"
    out = runner(["gh", "api", "--paginate", listing, "--jq", ISSUE_FIELDS])
    issues = sorted(records(out), key=rank)
    outsiders = outsiders_among(issues, runner) if is_public(runner) else []
    claimed = claim_refs(runner)
    current = [
        issue
        for issue in issues
        if issue not in outsiders
        and issue["number"] not in claimed
        and SET_ASIDE_LABELS.isdisjoint(issue["labels"])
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


def trusted_comments(n: int, runner: Runner = run) -> list[Json]:
    """The issue's comments whose authors can write to the repo."""
    path = f"repos/{{owner}}/{{repo}}/issues/{n}/comments"
    out = runner(["gh", "api", "--paginate", path, "--jq", COMMENT_FIELDS])
    comments = records(out)
    trusted = writers((comment["author"] for comment in comments), runner)
    return [comment for comment in comments if comment["author"] in trusted]


def fetch_issue(n: int, runner: Runner) -> Json:
    path = f"repos/{{owner}}/{{repo}}/issues/{n}"
    return json.loads(runner(["gh", "api", path, "--jq", ONE_ISSUE_FIELDS]))


def claim_refs(runner: Runner, only: int | None = None) -> dict[int, str]:
    """Issue number to claim commit, for every claimed issue or for issue <only>."""
    # Matches by prefix, so the ref of #7 also finds #70's, and answers [] where there is none.
    path = f"repos/{{owner}}/{{repo}}/git/matching-{REF_PREFIX}{only or ''}"
    out = runner(["gh", "api", "--paginate", path, "--jq", REF_FIELDS])
    found = {int(ref["ref"].removeprefix(REF_PREFIX)): ref["oid"] for ref in records(out)}
    return found if only is None else {n: oid for n, oid in found.items() if n == only}


def read_claim(oid: str, runner: Runner) -> Claim:
    path = f"repos/{{owner}}/{{repo}}/git/commits/{oid}"
    return Claim.parse(runner(["gh", "api", path, "--jq", ".message"]), oid)


def holder(n: int, runner: Runner = run) -> Claim | None:
    oid = claim_refs(runner, n).get(n)
    return read_claim(oid, runner) if oid else None


def swap(n: int, old: Claim | None, new: Claim | None, runner: Runner) -> bool:
    """Change <n>'s claim from *old* to *new* (None: no claim), only if *old* is still what the ref
    has. False when it is not. Raises when GitHub failed and the claim is as it was."""
    fields = ["-F", "owner={owner}", "-F", "name={repo}"]
    repo = json.loads(runner(["gh", "api", "graphql", "-f", f"query={REPO_QUERY}", *fields]))
    repo = repo["data"]["repository"]
    before, after = old.oid if old else NO_OID, NO_OID
    if new:
        # A commit must have a tree, and the default branch's is at hand. Without an author, GitHub
        # would put in the account's own name and email.
        tree = repo["defaultBranchRef"]["target"]["tree"]["oid"]
        commit = ["-f", f"message={new.message()}", "-f", f"tree={tree}"]
        author = ["-f", "author[name]=fix-next", "-f", "author[email]=fix-next@localhost"]
        path = "repos/{owner}/{repo}/git/commits"
        after = runner(["gh", "api", "-X", "POST", path, *commit, *author, "--jq", ".sha"]).strip()
    change = ["-f", f"repo={repo['id']}", "-f", f"ref={REF_PREFIX}{n}"]
    change += ["-f", f"old={before}", "-f", f"new={after}"]
    try:
        runner(["gh", "api", "graphql", "-f", f"query={SWAP_QUERY}", *change])
    except GhError:
        # A refused change and an outage give the same error, and one that timed out may have gone
        # through, so the ref says which it was.
        now = claim_refs(runner, n).get(n, NO_OID)
        if now == before:
            raise
        return now == after
    return True


def note(n: int, args: list[str], runner: Runner) -> None:
    """Tell people about a claim, on issue <n>. The claim stands without it."""
    try:
        runner(["gh", "issue", args[0], str(n), *args[1:]])
    except GhError as exc:
        print(f"issue_claim: #{n}: could not {args[0]} the issue: {exc}", file=sys.stderr)


def free(n: int, claim: Claim, reason: str, runner: Runner) -> bool:
    """Release *claim* unless it changed since it was read."""
    if not swap(n, claim, None, runner):
        return False
    body = f"Released fix-next claim on `{claim.branch}`: {reason}"
    note(n, ["comment", "--body", body], runner)
    note(n, ["edit", "--remove-label", LABEL], runner)
    return True


def release(n: int, claim_id: str, reason: str, runner: Runner = run) -> tuple[bool, str]:
    """Release claim <claim_id>. Returns (False, holder's branch) when that is not the claim that
    stands, and then changes nothing."""
    current = holder(n, runner)
    if current is None or current.id != claim_id or not free(n, current, reason, runner):
        return False, _branch_held(n, runner)
    return True, current.branch


def claim(
    n: int, slug: str, runner: Runner = run, host: str | None = None, now: datetime | None = None
) -> tuple[bool, str]:
    """Return (won, branch). On a loss, branch is the holder's."""
    return _claim(n, branch_for(n, slug), runner, host, now)


def claim_branch(
    n: int, branch: str, runner: Runner = run, host: str | None = None
) -> tuple[bool, str]:
    """Claim <n> on an existing branch (an issue folded into other work), not a minted one."""
    _check_branch(branch)
    if not _branch_exists(branch, runner):
        raise GhError(f"branch {branch!r} exists neither locally nor on origin")
    return _claim(n, branch, runner, host)


def renew(
    n: int, claim_id: str, runner: Runner = run, now: datetime | None = None
) -> tuple[bool, str]:
    """Return (True, branch) when claim <claim_id> stands, with its age counted from *now*. A sweep
    that read it before this can no longer free it."""
    return _update(n, claim_id, (), runner, now)


def link(
    n: int,
    claim_id: str,
    repo: str,
    branch: str,
    runner: Runner = run,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Record that the fix for claim <claim_id> is <branch> of <repo>. Returns (False, holder's
    branch) when <claim_id> is not the claim that stands."""
    _check_branch(branch)
    if not REPO_RE.match(repo):
        raise ValueError(f"invalid repo, expected owner/name: {repo!r}")
    if not _branch_exists(branch, runner, repo):
        raise GhError(f"branch {branch!r} is not on {repo}; push it first")
    outcome = _update(n, claim_id, ((repo, branch),), runner, now)
    if not outcome[0]:
        return outcome
    # The claim goes when the fix merges; this stays, for whoever picks the issue next.
    body = f"The fix for this issue lands in another repo. Repo: `{repo}` Branch: `{branch}`"
    note(n, ["comment", "--body", body], runner)
    return True, branch


def _update(
    n: int,
    claim_id: str,
    links: tuple[tuple[str, str], ...],
    runner: Runner,
    now: datetime | None,
) -> tuple[bool, str]:
    current = holder(n, runner)
    if current is None or current.id != claim_id:
        return False, current.branch if current else "none"
    kept = tuple(dict.fromkeys(current.links + links))
    renewed = replace(current, renewed_at=now or datetime.now(UTC), links=kept)
    if not swap(n, current, renewed, runner):
        return False, _branch_held(n, runner)
    return True, current.branch


def join(
    n: int, seed: int, seed_claim_id: str, runner: Runner = run, host: str | None = None
) -> tuple[bool, str]:
    """Claim <n> on the branch of claim <seed_claim_id> on <seed>, so one cluster branch keeps
    every claim alive."""
    seed_claim = holder(seed, runner)
    if seed_claim is None or seed_claim.id != seed_claim_id:
        raise GhError(f"claim {seed_claim_id} on #{seed} is gone; nothing joined it")
    return _claim(n, seed_claim.branch, runner, host)


def _check_branch(branch: str) -> None:
    if not BRANCH_RE.match(branch):
        raise ValueError(f"invalid branch name: {branch!r}")


def _branch_held(n: int, runner: Runner) -> str:
    current = holder(n, runner)
    return current.branch if current else "none"


def _claim(
    n: int, branch: str, runner: Runner, host: str | None, now: datetime | None = None
) -> tuple[bool, str]:
    _check_branch(branch)
    if current := holder(n, runner):
        return False, current.branch
    # Read after the claim: a holder parks an issue before it releases it, so with no claim left the
    # label it put on is there to see.
    issue = fetch_issue(n, runner)
    if issue["isPullRequest"]:  # GitHub numbers both alike, and `gh issue` takes either
        raise GhError(f"#{n} is a pull request, not an issue")
    if issue["state"] != "open":
        raise GhError(f"issue #{n} is {issue['state']}, not open")
    if is_public(runner) and outsiders_among([issue], runner):
        raise GhError(
            f"nobody who can write to this repo opened or labelled #{n}; label it to let it in"
        )
    if aside := SET_ASIDE_LABELS.intersection(issue["labels"]):
        raise SetAside(f"#{n} is labelled {', '.join(sorted(aside))} - pick the next issue")
    host, now = host or this_host(), now or datetime.now(UTC)
    mine = Claim(secrets.token_hex(6), branch, host, now, now)
    if not swap(n, None, mine, runner):
        return False, _branch_held(n, runner)
    print(f"claim id: {mine.id}", file=sys.stderr)
    body = f"Claimed by a fix-next session. Branch: `{branch}` Host: `{host}`"
    note(n, ["comment", "--body", body], runner)
    note(n, ["edit", "--add-label", LABEL], runner)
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


def is_dead(claim: Claim, runner: Runner, now: datetime, host: str) -> bool:
    """Dead = not renewed for long enough, no open PR and no branch visible from here, and no linked
    fix in another repo still in progress (_linked_fix_open).

    Another machine's unpushed branch is invisible here, so a claim from another host waits the
    longer threshold. A link whose repo cannot be read raises, and the sweep keeps the claim.
    """
    age = (now - claim.renewed_at).total_seconds()
    threshold = STALE_SAME_HOST_S if claim.host == host else STALE_OTHER_HOST_S
    if age < threshold:
        return False
    if _has_open_pr(claim.branch, runner) or _branch_exists(claim.branch, runner):
        return False
    return not any(_linked_fix_open(b, runner, r, claim.claimed_at) for r, b in claim.links)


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
    # Labels first: a claim comes before its label, so a label read here with no claim read after
    # it belongs to no one.
    out = runner(
        ["gh", "issue", "list", "--state", "open", "--label", LABEL]
        + ["--limit", "200", "--json", "number"]
    )
    labelled = {issue["number"] for issue in json.loads(out)}
    claims = claim_refs(runner)
    released = []
    for n in sorted(labelled - claims.keys()):
        note(n, ["edit", "--remove-label", LABEL], runner)
        released.append(f"#{n}: label without a claim")
    for n, oid in sorted(claims.items()):
        claim = read_claim(oid, runner)
        issue = fetch_issue(n, runner)
        if issue["state"] != "open":
            if swap(n, claim, None, runner):
                released.append(f"#{n}: closed")
            continue
        try:
            dead = is_dead(claim, runner, now, host)
        except GhError as exc:
            if not claim.links:
                raise
            # A linked repo that cannot be read (deleted, no access) proves nothing about the claim.
            print(f"issue_claim: kept #{n}: cannot read its linked repo: {exc}", file=sys.stderr)
            continue
        reason = (
            "linked fix finished or gone - its PR merged or closed, or its branch is gone; "
            "the link comment names it"
            if claim.links
            else "stale - no open PR and no branch"
        )
        if dead and free(n, claim, reason, runner):
            released.append(f"#{n}: {claim.branch}")
        elif not dead and LABEL not in issue["labels"]:
            note(n, ["edit", "--add-label", LABEL], runner)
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
            case ["renew", n, claim_id]:
                lost = f"#{n}: claim {claim_id} is gone (holder: `{{branch}}`) - stop work on it"
                return _report(renew(int(n), claim_id), lost)
            case ["link", n, claim_id, repo, existing]:
                lost = f"#{n}: claim {claim_id} is gone (holder: `{{branch}}`) - nothing linked"
                return _report(link(int(n), claim_id, repo, existing), lost)
            case ["join", n, seed, seed_claim_id]:
                outcome = join(int(n), int(seed), seed_claim_id)
                return _report(outcome, leave_out.replace("{n}", n))
            case ["release", n, claim_id, *reason] if reason:
                lost = f"#{n}: claim {claim_id} is gone (holder: `{{branch}}`) - nothing released"
                return _report(release(int(n), claim_id, " ".join(reason)), lost)
            case ["holder", n]:
                c = holder(int(n))
                if c is None:
                    return 1
                print(f"{c.id}\t{c.branch}\t{c.host}\t{c.claimed_at.isoformat()}")
                return 0
            case ["sweep"]:
                for line in sweep():
                    print(f"released {line}")
                return 0
    except SetAside as exc:
        print(exc, file=sys.stderr)
        return 2
    except (GhError, OSError, ValueError) as exc:
        print(f"issue_claim: {exc}", file=sys.stderr)
        return 3
    print(__doc__, file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
