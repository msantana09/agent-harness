"""fix-next's backlog and claims, driven through the gh and git command lines the script sends."""

import hashlib
import importlib.util
import itertools
import json
import re
import socket
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "skills/fix-next/scripts/issue_claim.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fix_next_issue_claim", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


issue_claim = load_script()

type Json = dict[str, Any]
type Runner = Callable[[list[str]], str]

OWNER = "ada"
OUTSIDER = "mallory"
PERMISSIONS = {OWNER: "admin", "grace": "write", OUTSIDER: "read", "helper[bot]": "none"}
OTHER_REPO = "ada/engine"
NOW = datetime(2099, 9, 23, 18, 0, tzinfo=UTC)
THREE_HOURS_AGO = NOW - timedelta(hours=3)
JOURNAL = "fix/issue-7-journal"


class FakeGitHub:
    """A repo with issue 7 (and any other number, opened by the owner), its comments, labels, refs
    and commits, answering the commands the script runs."""

    def __init__(
        self,
        labels: Iterable[str] = (),
        prs: Iterable[str] = (),
        branches: Iterable[str] = (),
        remote_branches: Iterable[str] = (),
        other_repos: dict[str, Json] | None = None,
        finished_prs: Iterable[str] = (),
        fork_prs: Iterable[str] = (),
        visibility: str = "private",
        opened_by: str = OWNER,
        labelled_by: dict[str, str] | None = None,
        is_pull_request: bool = False,
    ) -> None:
        self.labels = defaultdict[int, set[str]](set, {7: set(labels)})
        self.comments: list[Json] = []
        self.refs: dict[str, str] = {}
        self.commits: dict[str, str] = {}
        self.state = "open"
        self.prs = set(prs)
        self.finished_prs = set(finished_prs)
        self.fork_prs = set(fork_prs)
        self.visibility = visibility
        self.opened_by = opened_by
        self.labelled_by = labelled_by or {}
        self.is_pull_request = is_pull_request
        self.branches = set(branches)
        self.remote_branches = set(remote_branches)
        # Another repo's branches and PRs, by owner/name; a repo missing here answers 404.
        self.other_repos = other_repos or {}
        self.me = OWNER

    def comment(self, body: str, author: str = OWNER) -> None:
        self.comments.append(comment(len(self.comments) + 1, body, author))

    def commit(self, message: str) -> str:
        oid = hashlib.sha1(message.encode()).hexdigest()
        self.commits[oid] = message
        return oid

    def __call__(self, args: list[str]) -> str:
        match args:
            case ["gh", "api", "graphql", "-f", query, *_] if query.startswith("query=query"):
                tree = {"target": {"tree": {"oid": "f" * 40}}}
                return json.dumps({"data": {"repository": {"id": "R", "defaultBranchRef": tree}}})
            case ["gh", "api", "graphql", "-f", _, "-f", _, "-f", ref, "-f", old, "-f", new]:
                ref, old, new = (field.split("=", 1)[1] for field in (ref, old, new))
                return self._update_ref(ref, old, new)
            case ["gh", "api", "-X", "POST", path, "-f", message, *_] if path.endswith("/commits"):
                if PERMISSIONS[self.me] not in ("admin", "write"):
                    raise issue_claim.GhError("Resource not accessible (HTTP 403)")
                return f"{self.commit(message.removeprefix('message='))}\n"
            case ["gh", "api", "--paginate", path, "--jq", issue_claim.REF_FIELDS]:
                prefix = "refs/" + path.split("/git/matching-refs/")[1]
                found = [{"ref": r, "oid": o} for r, o in self.refs.items() if r.startswith(prefix)]
                return "\n".join(json.dumps(ref) for ref in found)
            case ["gh", "api", path, "--jq", ".message"]:
                return self.commits[path.rsplit("/", 1)[1]]
            case ["gh", "api", "--paginate", _, "--jq", issue_claim.COMMENT_FIELDS]:
                return "\n".join(json.dumps(c, ensure_ascii=False) for c in self.comments)
            case ["gh", "api", "--paginate", _, "--jq", issue_claim.LABEL_EVENT_FIELDS]:
                return label_events(self.labelled_by)
            case ["gh", "api", "repos/{owner}/{repo}", "--jq", ".visibility"]:
                return f"{self.visibility}\n"
            case ["gh", "api", path, "--jq", issue_claim.ONE_ISSUE_FIELDS]:
                n = int(path.rsplit("/", 1)[1])
                found = {"number": n, "author": self.opened_by, "labels": sorted(self.labels[n])}
                kind = {"state": self.state, "isPullRequest": self.is_pull_request}
                return json.dumps({**found, **kind})
            case ["gh", "api", path, "--jq", ".permission"]:
                return permission(path)
            case ["gh", "issue", "comment", _, "--body", body]:
                self.comment(body, self.me)
                return ""
            case ["gh", "issue", "edit", n, "--add-label", label]:
                self.labels[int(n)].add(label)
                return ""
            case ["gh", "issue", "edit", n, "--remove-label", label]:
                self.labels[int(n)].discard(label)
                return ""
            case ["gh", "issue", "list", *_]:
                found = [n for n, labels in self.labels.items() if issue_claim.LABEL in labels]
                return json.dumps([{"number": n} for n in found if self.state == "open"])
            case ["gh", "pr", "list", "-R", repo, *rest]:
                return self._other_repo_prs(repo, rest)
            case ["gh", "pr", "list", *rest]:
                head, state = rest[rest.index("--head") + 1], rest[rest.index("--state") + 1]
                found = [{"isCrossRepository": False}] if head in self.prs else []
                found += [{"isCrossRepository": True}] if head in self.fork_prs else []
                if state == "all" and head in self.finished_prs:
                    found += [{"isCrossRepository": False}]
                return json.dumps(found)
            case ["gh", "api", path, "--jq", ".[].ref"]:
                found = re.match(r"repos/([^/]+/[^/]+)/git/matching-refs/heads/(.+)", path)
                assert found
                # Like GitHub: every ref that starts with the prefix.
                branches = sorted(self._other(found[1])["branches"])
                return "".join(f"refs/heads/{b}\n" for b in branches if b.startswith(found[2]))
            case ["git", "branch", "--list", branch]:
                return branch if branch in self.branches else ""
            case ["git", "ls-remote", "--heads", "origin", pattern]:
                # Like git: a pattern matches a ref that equals it or ends in /<pattern>.
                refs = [f"refs/heads/{b}" for b in sorted(self.remote_branches)]
                hits = [r for r in refs if r == pattern or r.endswith(f"/{pattern}")]
                return "".join(f"abc123\t{r}\n" for r in hits)
        raise AssertionError(f"unexpected command: {args}")

    def _update_ref(self, ref: str, old: str, new: str) -> str:
        """Like updateRefs: applied only while the ref has the old value, and the refusal does not
        say so."""
        if self.refs.get(ref, issue_claim.NO_OID) != old:
            raise issue_claim.GhError("Something went wrong while executing your query")
        if new == issue_claim.NO_OID:
            self.refs.pop(ref, None)
        else:
            self.refs[ref] = new
        return "{}"

    def _other_repo_prs(self, repo: str, rest: list[str]) -> str:
        """ "prs" holds open PRs' heads, "done" heads merged after the claim, "records" any other
        PR in full. Like gh, the head filter is the branch name alone."""
        head, other = rest[rest.index("--head") + 1], self._other(repo)
        fields = rest[rest.index("--json") + 1].split(",")
        opened = {"state": "OPEN", "closedAt": None, "isCrossRepository": False}
        merged = {**opened, "state": "MERGED", "closedAt": "2099-09-23T17:00:00Z"}
        records = [{"headRefName": h, **opened} for h in other["prs"]]
        records += [{"headRefName": h, **merged} for h in other.get("done", ())]
        records += other.get("records", [])
        return json.dumps([{f: r[f] for f in fields} for r in records if r["headRefName"] == head])

    def _other(self, repo: str) -> Json:
        if repo not in self.other_repos:
            raise issue_claim.GhError(f"gh: Not Found (HTTP 404) for {repo}")
        return self.other_repos[repo]


def comment(id: int, body: str, author: str | None = OWNER) -> Json:
    return {"id": id, "body": body, "created_at": "2099-09-23T15:00:00Z", "author": author}


def label_events(labelled_by: dict[str, str]) -> str:
    return "\n".join(json.dumps({"label": n, "actor": a}) for n, a in labelled_by.items())


def permission(path: str) -> str:
    login = path.split("/collaborators/")[1].removesuffix("/permission")
    if login not in PERMISSIONS:
        raise issue_claim.GhError(f"gh: {login} is not a user (HTTP 404)")
    return f"{PERMISSIONS[login]}\n"


def claimed(branch: str, host: str = "here", **kept: Any) -> FakeGitHub:
    """Issue 7, labelled and claimed on `branch` three hours ago."""
    links = kept.pop("links", ())
    gh = FakeGitHub(labels=[issue_claim.LABEL], **kept)
    made = issue_claim.Claim("c1", branch, host, THREE_HOURS_AGO, THREE_HOURS_AGO, links)
    gh.refs["refs/fix-next/issue-7"] = gh.commit(made.message())
    return gh


def claim_id(gh: FakeGitHub, n: int = 7) -> str | None:
    held = issue_claim.holder(n, gh)
    return held.id if held else None


def linked_claim(**other_repo: Any) -> FakeGitHub:
    """Issue 7 claimed on a branch that never existed here, linked to fix/journal elsewhere."""
    other = {"prs": set(), "branches": set(), **other_repo}
    links = ((OTHER_REPO, "fix/journal"),)
    return claimed(JOURNAL, other_repos={OTHER_REPO: other}, links=links)


def backlog_repo(
    visibility: str,
    *issues: Json,
    labelled_by: dict[int, str] | None = None,
    claimed: Iterable[int] = (),
) -> Callable[[list[str]], str]:
    """A repo's open issues; `labelled_by` names who labelled an issue, the owner by default."""

    def runner(args: list[str]) -> str:
        match args:
            case ["gh", "api", "--paginate", path, "--jq", _] if "/events" in path:
                number = int(path.split("/")[-2])
                actor = (labelled_by or {}).get(number, OWNER)
                labels = next(i["labels"] for i in issues if i["number"] == number)
                return label_events(dict.fromkeys(labels, actor))
            case ["gh", "api", "--paginate", _, "--jq", issue_claim.REF_FIELDS]:
                refs = [{"ref": f"refs/fix-next/issue-{n}", "oid": "a" * 40} for n in claimed]
                return "\n".join(json.dumps(ref) for ref in refs)
            case ["gh", "api", "--paginate", _, "--jq", _]:
                return "\n".join(json.dumps(i, ensure_ascii=False) for i in issues)
            case ["gh", "api", "repos/{owner}/{repo}", "--jq", ".visibility"]:
                return f"{visibility}\n"
            case ["gh", "api", path, "--jq", ".permission"]:
                return permission(path)
        raise AssertionError(f"unexpected command: {args}")

    return runner


def issue(number: int, *labels: str, author: str | None = OWNER, day: int = 1) -> Json:
    created = f"2099-01-{day:02}T00:00:00Z"
    return {"number": number, "author": author, "labels": list(labels), "createdAt": created}


def numbers(issues: list[Json]) -> list[int]:
    return [i["number"] for i in issues]


def test_the_backlog_runs_by_priority_then_age_with_an_unlabelled_issue_as_medium() -> None:
    repo = backlog_repo(
        "private",
        issue(1, "priority:low", day=1),
        issue(2, day=4),
        issue(3, "priority:medium", day=3),
        issue(4, "priority:high", day=6),
        issue(5, "priority:high", day=5),
    )
    assert numbers(issue_claim.backlog(repo)[0]) == [5, 4, 3, 2, 1]


def test_the_backlog_splits_off_blocked_issues_and_leaves_out_claimed_and_parked_ones() -> None:
    repo = backlog_repo(
        "private",
        issue(1),
        issue(2, "needs-decision"),
        issue(3),
        issue(4, "parked", "needs-decision"),
        issue(5, "trigger-gated"),
        claimed=[3],
    )
    pickable, blocked, _ = issue_claim.backlog(repo)
    assert (numbers(pickable), numbers(blocked)) == ([1], [2])


def test_a_public_repos_backlog_leaves_out_an_outsiders_issue_until_a_writer_labels_it() -> None:
    repo = backlog_repo(
        "public",
        issue(1),
        issue(2, author="grace"),
        issue(3, author=OUTSIDER),
        issue(4, "bug", author=OUTSIDER),
        issue(5, "priority:low", author=OUTSIDER),
        issue(6, "needs-decision", author=OUTSIDER),
        issue(7, author="helper[bot]"),
        issue(8, author="deleted-account"),
        issue(9, author=None),
        # An issue template's label, or one from an account that can label but not write.
        issue(10, "priority:low", author=OUTSIDER),
        labelled_by={10: OUTSIDER},
    )
    pickable, blocked, outsiders = issue_claim.backlog(repo)
    assert numbers(pickable) == [1, 2, 4, 5]
    assert numbers(blocked) == [6]
    assert numbers(outsiders) == [3, 7, 8, 9, 10]


def test_a_claim_refuses_an_outsiders_issue_until_a_writer_labels_it() -> None:
    gh = FakeGitHub(["bug"], visibility="public", opened_by=OUTSIDER, labelled_by={"bug": OUTSIDER})
    with pytest.raises(issue_claim.GhError, match="label it"):
        issue_claim.claim(7, "fix-it", gh)
    assert gh.comments == []
    gh.labelled_by["bug"] = "grace"
    assert issue_claim.claim(7, "fix-it", gh) == (True, "fix/issue-7-fix-it")


def test_only_comments_by_people_who_can_write_are_shown_to_the_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub()
    gh.comment("Decision: drop the column", author=OUTSIDER)
    gh.comment("Decision: keep the column", author="grace")
    original = issue_claim.trusted_comments
    monkeypatch.setattr(issue_claim, "trusted_comments", lambda n: original(n, gh))
    assert issue_claim.main(["comments", "7"]) == 0
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(c["author"], c["body"]) for c in printed] == [("grace", "Decision: keep the column")]


def test_an_outsiders_odd_line_break_stops_neither_the_backlog_nor_the_comments() -> None:
    # gh prints U+0085 as it is inside a JSON string, and str.splitlines() breaks the line there.
    odd = {**issue(2, author=OUTSIDER), "body": "one\x85two"}
    assert numbers(issue_claim.backlog(backlog_repo("public", odd, issue(1)))[0]) == [1]
    gh = FakeGitHub()
    gh.comment("one\x85two", author=OUTSIDER)
    gh.comment("Decision: keep the column")
    assert [c["id"] for c in issue_claim.trusted_comments(7, gh)] == [2]


def test_a_private_repos_backlog_keeps_every_issue_whoever_opened_it() -> None:
    repo = backlog_repo("private", issue(1, author="helper[bot]"), issue(2, author=OUTSIDER))
    assert numbers(issue_claim.backlog(repo)[0]) == [1, 2]


def test_the_backlog_is_written_to_two_files_and_names_the_issues_it_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = backlog_repo("public", issue(1), issue(2, "needs-decision"), issue(3, author=OUTSIDER))
    issue_claim.write_backlog(tmp_path, repo)
    assert numbers(json.loads((tmp_path / "issues.json").read_text())) == [1]
    assert numbers(json.loads((tmp_path / "blocked.json").read_text())) == [2]
    printed = capsys.readouterr()
    assert printed.out == "1 pickable, 1 waiting on a decision\n"
    assert "#3" in printed.err


def test_a_failed_permission_lookup_stops_the_backlog_instead_of_dropping_issues() -> None:
    listing = backlog_repo("public", issue(1))

    def runner(args: list[str]) -> str:
        if args[-1] == ".permission":
            raise issue_claim.GhError("HTTP 502")
        return listing(args)

    with pytest.raises(issue_claim.GhError, match="502"):
        issue_claim.backlog(runner)


def test_a_claim_by_an_account_that_cannot_write_is_an_error_and_leaves_nothing() -> None:
    gh = FakeGitHub()
    gh.me = OUTSIDER
    with pytest.raises(issue_claim.GhError, match="403"):
        issue_claim.claim(7, "fix-it", gh)
    assert (gh.refs, gh.comments, gh.labels[7]) == ({}, [], set())


def test_a_claim_names_the_same_host_every_time_and_never_the_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "adas-desk.local")
    gh = FakeGitHub()
    issue_claim.claim(7, "fix-it", gh)
    assert "adas-desk" not in gh.comments[0]["body"] + "".join(gh.commits.values())
    assert issue_claim.holder(7, gh).host == issue_claim.this_host()


def test_a_won_claim_is_held_and_shown_on_the_issue() -> None:
    gh = FakeGitHub()
    assert issue_claim.claim(7, "fix-it", gh) == (True, "fix/issue-7-fix-it")
    assert issue_claim.holder(7, gh).branch == "fix/issue-7-fix-it"
    assert issue_claim.holder(70, gh) is None
    assert issue_claim.LABEL in gh.labels[7]
    assert "fix/issue-7-fix-it" in gh.comments[0]["body"]


def test_a_held_issue_refuses_every_other_claim_even_one_with_the_same_slug() -> None:
    # Two sessions that shorten one title the same way ask for the same branch.
    gh = claimed("fix/issue-7-first")
    assert issue_claim.claim(7, "second", gh) == (False, "fix/issue-7-first")
    assert issue_claim.claim(7, "first", gh) == (False, "fix/issue-7-first")
    assert (claim_id(gh), gh.comments) == ("c1", [])


def interruptions(
    start: Callable[[], FakeGitHub],
    first: Callable[[Runner], object],
    other: Callable[[FakeGitHub], object],
) -> Iterator[tuple[FakeGitHub, Any, Any, str]]:
    """Run `first` over and over, each time with the whole of `other` landing at the next point:
    before one of its requests reaches GitHub, or after GitHub acted and before `first` hears.
    Yields the repo, both results and the point."""
    for step in itertools.count():
        for late in (False, True):
            gh, sent, others = start(), list[list[str]](), list[object]()

            def runner(
                args: list[str],
                gh: FakeGitHub = gh,
                sent: list[list[str]] = sent,
                others: list[object] = others,
                step: int = step,
                late: bool = late,
            ) -> str:
                sent.append(args)
                here = len(sent) == step + 1
                if here and not late:
                    others.append(other(gh))
                try:
                    return gh(args)
                finally:
                    if here and late:
                        others.append(other(gh))

            result = first(runner)
            if not others:
                assert step > 3
                return
            point = f"{'after' if late else 'before'} {' '.join(sent[step])[:120]}"
            yield gh, result, others[0], point


def test_one_of_two_claims_wins_wherever_they_overlap() -> None:
    def claim(runner: Runner) -> tuple[bool, str | None]:
        won, _ = issue_claim.claim(7, "same", runner, now=NOW)
        return won, claim_id(runner) if won else None

    for gh, mine, theirs, point in interruptions(FakeGitHub, claim, claim):
        assert mine[0] != theirs[0], point
        assert claim_id(gh) == (mine if mine[0] else theirs)[1], point


OTHER = {OTHER_REPO: {"prs": set(), "branches": {"fix/journal"}}}
OWNER_STEPS: dict[str, Callable[[Runner], tuple[bool, str]]] = {
    "renew": lambda runner: issue_claim.renew(7, "c1", runner, NOW),
    "link": lambda runner: issue_claim.link(7, "c1", OTHER_REPO, "fix/journal", runner, NOW),
}


@pytest.mark.parametrize("step", OWNER_STEPS)
@pytest.mark.parametrize("sweep_first", [True, False])
def test_an_owner_told_the_claim_stands_keeps_it_wherever_a_sweep_overlaps(
    step: str, sweep_first: bool
) -> None:
    def sweep(runner: Runner) -> list[str]:
        return issue_claim.sweep(runner, NOW, host="here")

    def start() -> FakeGitHub:
        return claimed(JOURNAL, other_repos=OTHER)

    owner = OWNER_STEPS[step]
    outcomes = set()
    order = (sweep, owner) if sweep_first else (owner, sweep)
    for gh, one, two, point in interruptions(start, *order):
        stands, _ = two if sweep_first else one
        assert (claim_id(gh) == "c1") == stands, point
        outcomes.add(stands)
    assert outcomes == {True, False}


def test_a_sweep_never_frees_the_claim_that_replaced_the_one_it_judged() -> None:
    def replace_claim(gh: FakeGitHub) -> bool:
        issue_claim.sweep(gh, NOW, host="here")
        return issue_claim.claim(7, "next", gh, now=NOW)[0]

    def sweep(runner: Runner) -> list[str]:
        return issue_claim.sweep(runner, NOW, host="here")

    for gh, _, replaced, point in interruptions(lambda: claimed(JOURNAL), sweep, replace_claim):
        assert replaced, point
        assert issue_claim.holder(7, gh).branch == "fix/issue-7-next", point


def test_an_issue_its_holder_parks_and_releases_is_never_claimed_wherever_that_lands() -> None:
    def claim(runner: Runner) -> bool:
        try:
            return issue_claim.claim(7, "next", runner)[0]
        except issue_claim.SetAside:
            return False

    def park(gh: FakeGitHub) -> None:
        gh.labels[7].add("parked")
        issue_claim.release(7, "c1", "not now", gh)

    for step in range(12):
        gh, sent = claimed(JOURNAL), list[list[str]]()

        def runner(
            args: list[str],
            gh: FakeGitHub = gh,
            sent: list[list[str]] = sent,
            step: int = step,
        ) -> str:
            if len(sent) == step:
                park(gh)
            sent.append(args)
            return gh(args)

        assert not claim(runner), f"parked before {sent[step]}"


def test_a_claim_whose_answer_was_lost_is_still_a_win() -> None:
    gh = FakeGitHub()

    def runner(args: list[str]) -> str:
        out = gh(args)
        if f"query={issue_claim.SWAP_QUERY}" in args:
            raise issue_claim.GhError("no answer in 30 seconds")
        return out

    assert issue_claim.claim(7, "fix-it", runner) == (True, "fix/issue-7-fix-it")


def test_a_claim_github_could_not_make_is_an_error_not_a_loss() -> None:
    gh = FakeGitHub()

    def runner(args: list[str]) -> str:
        if f"query={issue_claim.SWAP_QUERY}" in args:
            raise issue_claim.GhError("HTTP 502")
        return gh(args)

    with pytest.raises(issue_claim.GhError, match="502"):
        issue_claim.claim(7, "fix-it", runner)


def test_a_claim_stands_when_the_issue_could_not_be_labelled_and_a_sweep_labels_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh = FakeGitHub()

    def runner(args: list[str]) -> str:
        if "--add-label" in args:
            raise issue_claim.GhError("HTTP 502")
        return gh(args)

    assert issue_claim.claim(7, "fix-it", runner) == (True, "fix/issue-7-fix-it")
    assert "could not edit" in capsys.readouterr().err
    assert issue_claim.sweep(gh) == []
    assert issue_claim.LABEL in gh.labels[7]


@pytest.mark.parametrize("visibility", ["private", "public"])
def test_a_pull_requests_number_is_refused_before_anything_is_written(visibility: str) -> None:
    # An outsider's, so the public repo has a second reason to refuse, which asks for a label.
    gh = FakeGitHub(visibility=visibility, opened_by=OUTSIDER, is_pull_request=True)
    with pytest.raises(issue_claim.GhError, match="#7 is a pull request"):
        issue_claim.claim(7, "fix-it", gh)
    assert (gh.refs, gh.comments, gh.labels[7]) == ({}, [], set())


@pytest.mark.parametrize("label", ["parked", "trigger-gated"])
def test_an_issue_set_aside_after_it_was_listed_is_skipped_not_claimed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], label: str
) -> None:
    gh = FakeGitHub([label])
    original = issue_claim.claim
    monkeypatch.setattr(issue_claim, "claim", lambda n, slug: original(n, slug, gh))
    assert issue_claim.main(["claim", "7", "fix-it"]) == 2
    assert label in capsys.readouterr().err
    assert gh.refs == {}


def test_join_claims_the_member_on_the_seed_branch_and_blocks_its_own_branch() -> None:
    gh = claimed("fix/issue-7-seed")
    assert issue_claim.join(8, 7, "c1", gh) == (True, "fix/issue-7-seed")
    assert issue_claim.holder(8, gh).branch == "fix/issue-7-seed"
    assert issue_claim.claim(8, "solo", gh) == (False, "fix/issue-7-seed")


def test_a_session_whose_claim_was_replaced_can_do_nothing_with_the_new_one() -> None:
    # The new session shortened the title the same way, so only the claim ids differ.
    gh = claimed(JOURNAL, other_repos=OTHER)
    issue_claim.sweep(gh, NOW, host="here")
    assert issue_claim.claim(7, "journal", gh) == (True, JOURNAL)
    before = issue_claim.holder(7, gh)
    assert issue_claim.renew(7, "c1", gh) == (False, JOURNAL)
    assert issue_claim.release(7, "c1", "giving up", gh) == (False, JOURNAL)
    assert issue_claim.link(7, "c1", OTHER_REPO, "fix/journal", gh) == (False, JOURNAL)
    with pytest.raises(issue_claim.GhError, match="claim c1 on #7 is gone"):
        issue_claim.join(8, 7, "c1", gh)
    assert issue_claim.holder(7, gh) == before
    assert issue_claim.holder(8, gh) is None


def test_release_frees_the_issue_for_the_next_claim() -> None:
    gh = claimed("fix/issue-7-first")
    assert issue_claim.release(7, "c1", "needs a decision", gh) == (True, "fix/issue-7-first")
    assert issue_claim.LABEL not in gh.labels[7]
    assert "needs a decision" in gh.comments[-1]["body"]
    assert issue_claim.claim(7, "second", gh) == (True, "fix/issue-7-second")


def test_a_won_claim_prints_its_id_beside_the_branch(capsys: pytest.CaptureFixture[str]) -> None:
    gh = FakeGitHub()
    issue_claim.claim(7, "fix-it", gh)
    assert capsys.readouterr().err == f"claim id: {claim_id(gh)}\n"


def test_sweep_releases_a_closed_issues_claim_without_a_comment() -> None:
    gh = claimed("fix/issue-7-a", branches=["fix/issue-7-a"])
    gh.state = "closed"
    assert issue_claim.sweep(gh, NOW, host="here") == ["#7: closed"]
    assert (gh.refs, gh.comments) == ({}, [])


def test_sweep_takes_the_label_off_an_issue_nobody_has_claimed() -> None:
    gh = FakeGitHub(labels=[issue_claim.LABEL])
    assert issue_claim.sweep(gh, NOW, host="here") == ["#7: label without a claim"]
    assert issue_claim.LABEL not in gh.labels[7]


@pytest.mark.parametrize("gone", ["finished_prs", "fork_prs"])
def test_sweep_releases_a_claim_whose_only_pr_is_finished_or_a_forks(gone: str) -> None:
    prs: Json = {gone: ["fix/issue-7-a"]}
    gh = claimed("fix/issue-7-a", **prs)
    assert issue_claim.sweep(gh, NOW, host="here") == ["#7: fix/issue-7-a"]


def test_sweep_releases_a_claim_with_no_branch_or_pr_after_two_hours_on_its_own_host() -> None:
    gh = claimed("fix/issue-7-a", host="here")
    assert issue_claim.sweep(gh, NOW, host="here") == ["#7: fix/issue-7-a"]
    assert issue_claim.LABEL not in gh.labels[7]
    # Another machine's branch may be unpushed, so its claim waits a day.
    assert issue_claim.sweep(claimed("fix/issue-7-a", "elsewhere"), NOW, host="here") == []


@pytest.mark.parametrize("kept", ["prs", "branches", "remote_branches"])
def test_sweep_keeps_a_claim_whose_branch_or_pr_exists(kept: str) -> None:
    lives: Json = {kept: ["work/ledger"]}
    gh = claimed("work/ledger", **lives)
    assert issue_claim.sweep(gh, NOW, host="here") == []


@pytest.mark.parametrize("kept", ["branches", "remote_branches"])
def test_claim_branch_records_the_existing_branch_local_or_on_origin(kept: str) -> None:
    lives: Json = {kept: ["work/ledger"]}
    gh = FakeGitHub(**lives)
    assert issue_claim.claim_branch(7, "work/ledger", gh) == (True, "work/ledger")
    assert issue_claim.holder(7, gh).branch == "work/ledger"


@pytest.mark.parametrize("branch", ["work/typo", "ledger"])
def test_claim_branch_refuses_a_branch_that_exists_nowhere(branch: str) -> None:
    # `ledger` is only the tail of origin's work/ledger, so it names no branch.
    gh = FakeGitHub(branches=["work/other"], remote_branches=["work/ledger"])
    with pytest.raises(issue_claim.GhError):
        issue_claim.claim_branch(7, branch, gh)
    assert gh.refs == {}


@pytest.mark.parametrize("branch", ["--all", "-r", "/work"])
def test_claim_branch_refuses_an_option_like_name_before_running_git(branch: str) -> None:
    calls: list[list[str]] = []

    def runner(args: list[str]) -> str:
        calls.append(args)
        return "x"

    with pytest.raises(ValueError):
        issue_claim.claim_branch(7, branch, runner)
    assert calls == []


@pytest.mark.parametrize(
    "gh, argv, code, out, err",
    [
        (
            FakeGitHub(branches=["work/ledger"]),
            ["claim", "7", "--branch", "work/ledger"],
            0,
            "work/ledger\n",
            "",
        ),
        (
            claimed("work/other", branches=["work/ledger", "work/other"]),
            ["claim", "7", "--branch", "work/ledger"],
            2,
            "",
            "#7 is already claimed on `work/other`",
        ),
        (
            FakeGitHub(branches=["work/ledger"]),
            ["claim", "7", "--branch", "work/typo"],
            3,
            "",
            "exists neither locally nor on origin",
        ),
        (
            FakeGitHub(branches=["work/ledger"]),
            ["claim", "7", "--branch"],
            3,
            "",
            "issue_claim.py claim <n> --branch <b>",
        ),
    ],
    ids=["won", "held", "no-such-branch", "usage"],
)
def test_the_command_line_prints_the_branch_and_exits_per_outcome(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: FakeGitHub,
    argv: list[str],
    code: int,
    out: str,
    err: str,
) -> None:
    original = issue_claim.claim_branch
    monkeypatch.setattr(issue_claim, "claim_branch", lambda n, b: original(n, b, gh))
    assert issue_claim.main(argv) == code
    captured = capsys.readouterr()
    assert captured.out == out
    assert err in captured.err


@pytest.mark.parametrize("kept", [{"prs": {"fix/journal"}}, {"branches": {"fix/journal"}}])
def test_sweep_keeps_a_claim_whose_linked_branch_or_pr_lives(kept: Json) -> None:
    gh = linked_claim(**kept)
    assert issue_claim.sweep(gh, NOW, host="here") == []
    assert issue_claim.LABEL in gh.labels[7]


def test_sweep_releases_a_linked_claim_once_its_pr_merged_even_with_the_branch_left() -> None:
    # No closing keyword crosses into the other repo, so the merge leaves the issue open; the
    # release puts it back in the pick list, where the next run finds the merged PR and closes it.
    gh = linked_claim(done={"fix/journal"}, branches={"fix/journal"})
    assert issue_claim.sweep(gh, NOW, host="here") == [f"#7: {JOURNAL}"]
    assert issue_claim.LABEL not in gh.labels[7]
    assert "linked fix" in gh.comments[-1]["body"]


@pytest.mark.parametrize(
    "other_pr",
    [
        {"closedAt": "2099-09-23T17:00:00Z", "isCrossRepository": True},
        {"closedAt": "2099-09-01T12:00:00Z", "isCrossRepository": False},
    ],
    ids=["fork-pr-same-branch-name", "pr-closed-before-the-claim"],
)
def test_sweep_keeps_a_linked_claim_whose_only_finished_pr_is_another_fixs(other_pr: Json) -> None:
    record = {"headRefName": "fix/journal", "state": "MERGED", **other_pr}
    gh = linked_claim(branches={"fix/journal"}, records=[record])
    assert issue_claim.sweep(gh, NOW, host="here") == []
    assert issue_claim.LABEL in gh.labels[7]


def test_sweep_releases_a_linked_claim_once_nothing_is_left_in_either_repo() -> None:
    # A same-named branch here keeps nothing alive; a prefix match there names no branch.
    gh = linked_claim(branches={"fix/journal-2"})
    gh.branches.add("fix/journal")
    assert issue_claim.sweep(gh, NOW, host="here") == [f"#7: {JOURNAL}"]


def test_sweep_keeps_a_linked_claim_when_its_repo_cannot_be_read() -> None:
    gh = linked_claim()

    def runner(args: list[str]) -> str:
        if "-R" in args:
            raise issue_claim.GhError("HTTP 404")
        return gh(args)

    assert issue_claim.sweep(runner, NOW, host="here") == []
    assert issue_claim.LABEL in gh.labels[7]


def test_a_link_keeps_the_claim_and_stays_on_the_issue_after_it() -> None:
    gh = claimed(JOURNAL, other_repos=OTHER)
    assert issue_claim.link(7, "c1", OTHER_REPO, "fix/journal", gh) == (True, "fix/journal")
    held = issue_claim.holder(7, gh)
    assert (held.id, held.branch, held.links) == ("c1", JOURNAL, ((OTHER_REPO, "fix/journal"),))
    assert issue_claim.sweep(gh, NOW + timedelta(days=2), host="here") == []
    assert "fix/journal" in gh.comments[-1]["body"]


def test_link_needs_the_pushed_branch() -> None:
    other = {"prs": set(), "branches": {"fix/journal-2"}}
    gh = claimed(JOURNAL, other_repos={OTHER_REPO: other})
    with pytest.raises(issue_claim.GhError, match=f"not on {OTHER_REPO}"):
        issue_claim.link(7, "c1", OTHER_REPO, "fix/journal", gh)


@pytest.mark.parametrize(
    "repo, branch",
    [
        ("-R", "fix/journal"),
        ("engine", "fix/journal"),
        ("a/b/c", "fix/journal"),
        (OTHER_REPO, "--all"),
    ],
)
def test_link_refuses_a_malformed_repo_or_branch_before_running_gh(repo: str, branch: str) -> None:
    calls: list[list[str]] = []

    def runner(args: list[str]) -> str:
        calls.append(args)
        return "x"

    with pytest.raises(ValueError):
        issue_claim.link(7, "c1", repo, branch, runner)
    assert calls == []
