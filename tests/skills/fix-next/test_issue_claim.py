"""fix-next's backlog and claims, driven through the gh and git command lines the script sends."""

import importlib.util
import itertools
import json
import re
import socket
import subprocess
import sys
from collections.abc import Callable, Iterable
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

OWNER = "ada"
OUTSIDER = "mallory"
PERMISSIONS = {OWNER: "admin", "grace": "write", OUTSIDER: "read", "helper[bot]": "none"}
OTHER_REPO = "ada/engine"
NOW = datetime(2099, 9, 23, 18, 0, tzinfo=UTC)
THREE_HOURS_AGO = (NOW - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
JUST_NOW = NOW.isoformat().replace("+00:00", "Z")
JOURNAL = "fix/issue-7-journal"


class FakeGitHub:
    """One issue's comments and labels, answering the commands the script runs."""

    def __init__(
        self,
        labels: Iterable[str] = (),
        comments: Iterable[Json] = (),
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
        self.labels = set(labels)
        self.comments = [dict(c) for c in comments]
        self.next_id = 1000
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
        self.on_post: Callable[[FakeGitHub], None] | None = None  # injects a racing claim

    def comment(self, body: str, created_at: str = THREE_HOURS_AGO, author: str = OWNER) -> int:
        self.next_id += 1
        self.comments.append(comment(self.next_id, body, created_at, author))
        return self.next_id

    def __call__(self, args: list[str]) -> str:
        match args:
            case ["gh", "issue", "view", _, "--json", _]:
                return json.dumps({"state": "OPEN", "labels": [{"name": n} for n in self.labels]})
            case ["gh", "api", "--paginate", path, "--jq", _] if path.endswith("/comments"):
                return "\n".join(json.dumps(c) for c in self.comments)
            case ["gh", "api", "--paginate", _, "--jq", _]:
                return label_events(self.labelled_by)
            case ["gh", "api", "repos/{owner}/{repo}", "--jq", ".visibility"]:
                return f"{self.visibility}\n"
            case ["gh", "api", path, "--jq", issue_claim.ONE_ISSUE_FIELDS]:
                found = {"number": 7, "author": self.opened_by, "labels": sorted(self.labels)}
                return json.dumps({**found, "isPullRequest": self.is_pull_request})
            case ["gh", "api", path, "--jq", ".permission"]:
                return permission(path)
            case ["gh", "api", "-X", "POST", _, "-f", body, "--jq", _]:
                new_id = self.comment(body.removeprefix("body="), JUST_NOW, self.me)
                if self.on_post:
                    self.on_post(self)
                    self.on_post = None
                return f"{new_id}\n"
            case ["gh", "api", "-X", "DELETE", path]:
                gone = int(path.rsplit("/", 1)[1])
                self.comments = [c for c in self.comments if c["id"] != gone]
                return ""
            case ["gh", "issue", "edit", _, "--add-label", label]:
                self.labels.add(label)
                return ""
            case ["gh", "issue", "edit", _, "--remove-label", label]:
                self.labels.discard(label)
                return ""
            case ["gh", "issue", "list", *_]:
                return json.dumps([{"number": 7}] if issue_claim.LABEL in self.labels else [])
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


def comment(
    id: int, body: str, created_at: str = THREE_HOURS_AGO, author: str | None = OWNER
) -> Json:
    return {"id": id, "body": body, "created_at": created_at, "author": author}


def label_events(labelled_by: dict[str, str]) -> str:
    return "\n".join(json.dumps({"label": n, "actor": a}) for n, a in labelled_by.items())


def permission(path: str) -> str:
    login = path.split("/collaborators/")[1].removesuffix("/permission")
    if login not in PERMISSIONS:
        raise issue_claim.GhError(f"gh: {login} is not a user (HTTP 404)")
    return f"{PERMISSIONS[login]}\n"


def route(issues: dict[int, FakeGitHub]) -> Callable[[list[str]], str]:
    """One runner over several fake issues, dispatched on the issue number in the command."""

    def runner(args: list[str]) -> str:
        if args[-1] == ".permission":
            return permission(args[2])
        if args[-1] == ".visibility":
            return "private\n"
        found = re.search(r"/issues/(\d+)", " ".join(args))
        return issues[int(found[1] if found else args[3])](args)

    return runner


def claim_body(branch: str, host: str = "here") -> str:
    return f"{issue_claim.CLAIM_PREFIX} Branch: `{branch}` Host: `{host}`"


def link_body(branch: str, claim_id: int) -> str:
    where = f"Repo: `{OTHER_REPO}` Branch: `{branch}` Claim: `{claim_id}`"
    return f"{issue_claim.LINK_PREFIX} {where}"


def claimed(branch: str, host: str = "here", **kept: Any) -> FakeGitHub:
    """Issue 7, labelled and claimed on `branch` three hours ago."""
    gh = FakeGitHub(labels=[issue_claim.LABEL], **kept)
    gh.comment(claim_body(branch, host))
    return gh


def claim_id(gh: FakeGitHub) -> int:
    return issue_claim.holder(7, gh).comment_id


def linked_claim(**other_repo: Any) -> FakeGitHub:
    """Issue 7 claimed on a branch that never existed here, linked to fix/journal elsewhere."""
    other = {"prs": set(), "branches": set(), **other_repo}
    gh = claimed(JOURNAL, other_repos={OTHER_REPO: other})
    gh.comment(link_body("fix/journal", gh.comments[-1]["id"]))
    return gh


def no_sleep(_: float) -> None:
    pass


def backlog_repo(
    visibility: str, *issues: Json, labelled_by: dict[int, str] | None = None
) -> Callable[[list[str]], str]:
    """A repo's open issues; `labelled_by` names who labelled an issue, the owner by default."""

    def runner(args: list[str]) -> str:
        match args:
            case ["gh", "api", "--paginate", path, "--jq", _] if "/events" in path:
                number = int(path.split("/")[-2])
                actor = (labelled_by or {}).get(number, OWNER)
                labels = next(i["labels"] for i in issues if i["number"] == number)
                return label_events(dict.fromkeys(labels, actor))
            case ["gh", "api", "--paginate", _, "--jq", _]:
                return "\n".join(json.dumps(i) for i in issues)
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
        issue(3, "in-progress"),
        issue(4, "parked", "needs-decision"),
        issue(5, "trigger-gated"),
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
        issue_claim.claim(7, "fix-it", gh, no_sleep)
    assert gh.comments == []
    gh.labelled_by["bug"] = "grace"
    assert issue_claim.claim(7, "fix-it", gh, no_sleep) == (True, "fix/issue-7-fix-it")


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


def test_an_outsiders_release_comment_does_not_free_a_claim() -> None:
    gh = claimed("fix/issue-7-first")
    gh.comment(f"{issue_claim.RELEASE_PREFIX} on `fix/issue-7-first`: mine now", author=OUTSIDER)
    assert issue_claim.holder(7, gh).branch == "fix/issue-7-first"


def test_an_outsiders_claim_comment_does_not_hold_an_issue() -> None:
    gh = FakeGitHub()
    gh.comment(claim_body("fix/issue-7-theirs"), author=OUTSIDER)
    assert issue_claim.claim(7, "ours", gh, no_sleep) == (True, "fix/issue-7-ours")


def test_an_outsiders_link_does_not_keep_a_dead_claim() -> None:
    gh = claimed(JOURNAL, other_repos={OTHER_REPO: {"prs": {"fix/journal"}, "branches": set()}})
    gh.comment(link_body("fix/journal", gh.comments[-1]["id"]), author=OUTSIDER)
    assert issue_claim.sweep(gh, NOW, host="here") == [f"#7: {JOURNAL}"]


def test_a_claim_by_an_account_that_cannot_write_is_an_error_and_leaves_no_comment() -> None:
    gh = FakeGitHub()
    gh.me = OUTSIDER
    with pytest.raises(issue_claim.GhError, match="cannot write"):
        issue_claim.claim(7, "fix-it", gh, no_sleep)
    assert gh.comments == []
    assert gh.labels == set()


def test_a_claim_names_the_same_host_every_time_and_never_the_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "adas-desk.local")
    gh = FakeGitHub()
    issue_claim.claim(7, "fix-it", gh, no_sleep)
    assert "adas-desk" not in gh.comments[0]["body"]
    assert issue_claim.holder(7, gh).host == issue_claim.this_host()


def test_claim_on_a_free_issue_wins_and_labels() -> None:
    gh = FakeGitHub()
    assert issue_claim.claim(7, "fix-it", gh, no_sleep) == (True, "fix/issue-7-fix-it")
    assert issue_claim.LABEL in gh.labels
    assert issue_claim.holder(7, gh).branch == "fix/issue-7-fix-it"


def test_losing_a_race_deletes_own_comment_and_leaves_label_alone() -> None:
    gh = FakeGitHub()
    # The racer's claim becomes visible only after our pre-check, with a lower id than ours.
    gh.on_post = lambda g: g.comments.insert(0, comment(1, claim_body("fix/issue-7-racer")))
    assert issue_claim.claim(7, "mine", gh, no_sleep) == (False, "fix/issue-7-racer")
    assert [c["id"] for c in gh.comments] == [1]
    assert issue_claim.LABEL not in gh.labels


def test_a_held_issue_refuses_every_other_claim_even_one_with_the_same_slug() -> None:
    # Two sessions that shorten one title the same way ask for the same branch.
    gh = claimed("fix/issue-7-first")
    assert issue_claim.claim(7, "second", gh, no_sleep) == (False, "fix/issue-7-first")
    assert issue_claim.claim(7, "first", gh, no_sleep) == (False, "fix/issue-7-first")
    assert len(gh.comments) == 1


def claim_with_a_rival_at(step: int, gh: FakeGitHub) -> tuple[list[bool], str] | None:
    """Claim issue 7 while a rival's whole claim, for the same branch, lands before command <step>.
    Each sees the other's claim as older than the grace period. Returns who won, as [first session,
    rival, rival's claim stands], and the command; None when <step> is past the last command."""
    later = NOW + timedelta(minutes=3)
    sent: list[list[str]] = []
    rival: list[tuple[bool, int]] = []

    def interrupted(args: list[str]) -> str:
        if len(sent) == step:
            won, _ = issue_claim.claim(7, "same", gh, no_sleep, now=later)
            rival.append((won, claim_id(gh)))
        sent.append(args)
        return gh(args)

    won, _ = issue_claim.claim(7, "same", interrupted, no_sleep, now=later)
    if not rival:
        return None
    rival_won, rival_id = rival[0]
    return [won, rival_won, claim_id(gh) == rival_id and rival_won], " ".join(sent[step])


@pytest.mark.parametrize("abandoned", [False, True], ids=["free", "abandoned-unlabelled"])
def test_one_session_wins_wherever_another_ones_whole_claim_lands_in_its_own(
    abandoned: bool,
) -> None:
    for step in itertools.count():
        gh = FakeGitHub()
        if abandoned:
            gh.comment(claim_body("fix/issue-7-died"))
        outcome = claim_with_a_rival_at(step, gh)
        if outcome is None:
            assert step > 5  # every command had its turn
            return
        (won, rival_won, rival_holds), command = outcome
        assert won != rival_won and rival_holds == rival_won, f"rival before: {command}"


@pytest.mark.parametrize("visibility", ["private", "public"])
def test_a_pull_requests_number_is_refused_before_anything_is_written(visibility: str) -> None:
    # An outsider's, so the public repo has a second reason to refuse, which asks for a label.
    gh = FakeGitHub(visibility=visibility, opened_by=OUTSIDER, is_pull_request=True)
    with pytest.raises(issue_claim.GhError, match="#7 is a pull request"):
        issue_claim.claim(7, "fix-it", gh, no_sleep)
    assert (gh.comments, gh.labels) == ([], set())


@pytest.mark.parametrize("label", ["parked", "trigger-gated"])
def test_an_issue_set_aside_after_it_was_listed_is_skipped_not_claimed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], label: str
) -> None:
    gh = FakeGitHub([label])
    original = issue_claim.claim
    monkeypatch.setattr(issue_claim, "claim", lambda n, slug: original(n, slug, gh, no_sleep))
    assert issue_claim.main(["claim", "7", "fix-it"]) == 2
    assert label in capsys.readouterr().err
    assert gh.comments == []


def test_a_claim_whose_session_died_before_labelling_it_is_replaced_later() -> None:
    gh = FakeGitHub()
    gh.comment(claim_body("fix/issue-7-died"))
    won = issue_claim.claim(7, "next", gh, no_sleep, now=NOW)
    assert won == (True, "fix/issue-7-next")
    assert issue_claim.holder(7, gh).branch == "fix/issue-7-next"


def test_join_claims_the_member_on_the_seed_branch_and_blocks_its_own_branch() -> None:
    seed = claimed("fix/issue-7-seed")
    gh = route({7: seed, 8: FakeGitHub()})
    assert issue_claim.join(8, 7, claim_id(seed), gh, no_sleep) == (True, "fix/issue-7-seed")
    assert issue_claim.holder(8, gh).branch == "fix/issue-7-seed"
    assert issue_claim.claim(8, "solo", gh, no_sleep) == (False, "fix/issue-7-seed")


def test_join_refuses_a_seed_that_another_session_has_claimed_since() -> None:
    # The new session shortened the seed's title the same way, so only the claim ids differ.
    seed, member = claimed("fix/issue-7-seed"), FakeGitHub()
    stale = claim_id(seed)
    issue_claim.sweep(seed, NOW, host="here")
    assert issue_claim.claim(7, "seed", seed, no_sleep) == (True, "fix/issue-7-seed")
    with pytest.raises(issue_claim.GhError, match=f"claim {stale} on #7 is gone"):
        issue_claim.join(8, 7, stale, route({7: seed, 8: member}), no_sleep)
    assert member.comments == []


def test_release_frees_the_issue_for_the_next_claim() -> None:
    gh = claimed("fix/issue-7-first")
    issue_claim.release(7, claim_id(gh), "verdict: needs-decision", gh)
    assert issue_claim.holder(7, gh) is None
    assert issue_claim.claim(7, "second", gh, no_sleep) == (True, "fix/issue-7-second")


def test_a_session_whose_claim_was_replaced_cannot_release_or_link_the_new_one() -> None:
    # The new session shortened the title the same way, so only the claim ids differ.
    other = {"prs": set(), "branches": {"fix/journal"}}
    gh = claimed(JOURNAL, other_repos={OTHER_REPO: other})
    stale = claim_id(gh)
    issue_claim.sweep(gh, NOW, host="here")
    assert issue_claim.claim(7, "journal", gh, no_sleep) == (True, JOURNAL)
    current = claim_id(gh)
    assert issue_claim.release(7, stale, "giving up", gh) == (False, JOURNAL)
    assert issue_claim.link(7, stale, OTHER_REPO, "fix/journal", gh) == (False, JOURNAL)
    assert claim_id(gh) == current != stale


def test_a_won_claim_prints_its_id_beside_the_branch(capsys: pytest.CaptureFixture[str]) -> None:
    gh = FakeGitHub()
    issue_claim.claim(7, "fix-it", gh, no_sleep)
    assert capsys.readouterr().err == f"claim id: {claim_id(gh)}\n"


def test_a_slow_sweep_does_not_free_the_claim_that_replaced_the_dead_one() -> None:
    gh = claimed("fix/issue-7-dead")
    replaced: list[tuple[bool, str]] = []

    def slow_sweep(args: list[str]) -> str:
        # It has judged the old claim dead; another sweep and a new claim land before it posts.
        if "POST" in args and not replaced:
            issue_claim.sweep(gh, NOW, host="here")
            replaced.append(issue_claim.claim(7, "next", gh, no_sleep))
        return gh(args)

    issue_claim.sweep(slow_sweep, NOW, host="here")
    assert replaced == [(True, "fix/issue-7-next")]
    assert issue_claim.holder(7, gh).branch == "fix/issue-7-next"


@pytest.mark.parametrize("gone", ["finished_prs", "fork_prs"])
def test_sweep_releases_a_claim_whose_only_pr_is_finished_or_a_forks(gone: str) -> None:
    prs: Json = {gone: ["fix/issue-7-a"]}
    gh = claimed("fix/issue-7-a", **prs)
    assert issue_claim.sweep(gh, NOW, host="here") == ["#7: fix/issue-7-a"]


def test_sweep_releases_a_claim_with_no_branch_or_pr_after_two_hours_on_its_own_host() -> None:
    gh = claimed("fix/issue-7-a", host="here")
    assert issue_claim.sweep(gh, NOW, host="here") == ["#7: fix/issue-7-a"]
    assert issue_claim.LABEL not in gh.labels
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
    assert issue_claim.claim_branch(7, "work/ledger", gh, no_sleep) == (True, "work/ledger")
    assert issue_claim.holder(7, gh).branch == "work/ledger"


@pytest.mark.parametrize("branch", ["work/typo", "ledger"])
def test_claim_branch_refuses_a_branch_that_exists_nowhere(branch: str) -> None:
    # `ledger` is only the tail of origin's work/ledger, so it names no branch.
    gh = FakeGitHub(branches=["work/other"], remote_branches=["work/ledger"])
    with pytest.raises(issue_claim.GhError):
        issue_claim.claim_branch(7, branch, gh, no_sleep)
    assert gh.comments == []
    assert issue_claim.LABEL not in gh.labels


@pytest.mark.parametrize("branch", ["--all", "-r", "/work"])
def test_claim_branch_refuses_an_option_like_name_before_running_git(branch: str) -> None:
    calls: list[list[str]] = []

    def runner(args: list[str]) -> str:
        calls.append(args)
        return "x"

    with pytest.raises(ValueError):
        issue_claim.claim_branch(7, branch, runner, no_sleep)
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
    monkeypatch.setattr(issue_claim, "claim_branch", lambda n, b: original(n, b, gh, no_sleep))
    assert issue_claim.main(argv) == code
    captured = capsys.readouterr()
    assert captured.out == out
    assert err in captured.err


@pytest.mark.parametrize("kept", [{"prs": {"fix/journal"}}, {"branches": {"fix/journal"}}])
def test_sweep_keeps_a_claim_whose_linked_branch_or_pr_lives(kept: Json) -> None:
    gh = linked_claim(**kept)
    assert issue_claim.sweep(gh, NOW, host="here") == []
    assert issue_claim.LABEL in gh.labels


def test_sweep_releases_a_linked_claim_once_its_pr_merged_even_with_the_branch_left() -> None:
    # No closing keyword crosses into the other repo, so the merge leaves the issue open; the
    # release puts it back in the pick list, where the next run finds the merged PR and closes it.
    gh = linked_claim(done={"fix/journal"}, branches={"fix/journal"})
    assert issue_claim.sweep(gh, NOW, host="here") == [f"#7: {JOURNAL}"]
    assert issue_claim.LABEL not in gh.labels
    assert "linked fix" in gh.comments[-1]["body"]


def test_sweep_releases_a_linked_claim_whose_pr_merged_before_the_link_was_posted() -> None:
    other = {"prs": set(), "branches": {"fix/journal"}, "done": {"fix/journal"}}
    gh = claimed(JOURNAL, other_repos={OTHER_REPO: other})
    gh.comment(link_body("fix/journal", gh.comments[-1]["id"]), "2099-09-23T17:30:00Z")
    assert issue_claim.sweep(gh, NOW, host="here") == [f"#7: {JOURNAL}"]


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
    assert issue_claim.LABEL in gh.labels


def test_sweep_releases_a_linked_claim_once_nothing_is_left_in_either_repo() -> None:
    # A same-named branch here keeps nothing alive; a prefix match there names no branch.
    gh = linked_claim(branches={"fix/journal-2"})
    gh.branches.add("fix/journal")
    assert issue_claim.sweep(gh, NOW, host="here") == [f"#7: {JOURNAL}"]


def test_a_link_written_for_a_claim_replaced_before_it_posted_fails_and_keeps_nothing() -> None:
    other = {"prs": set(), "branches": {"fix/journal"}}
    gh = FakeGitHub(
        labels=[issue_claim.LABEL],
        comments=[comment(1, claim_body(JOURNAL))],
        other_repos={OTHER_REPO: other},
    )

    def replace_claim(g: FakeGitHub) -> None:
        # A release and another claim land between link's holder read and its post.
        g.comments[1:1] = [
            comment(2, f"{issue_claim.RELEASE_PREFIX} on `{JOURNAL}`: stale"),
            comment(3, claim_body("fix/issue-7-other")),
        ]

    gh.on_post = replace_claim
    linked = issue_claim.link(7, 1, OTHER_REPO, "fix/journal", gh)
    assert linked == (False, "fix/issue-7-other")
    assert issue_claim.sweep(gh, NOW, host="here") == ["#7: fix/issue-7-other"]


def test_a_link_posted_before_a_release_does_not_keep_the_next_claim() -> None:
    gh = linked_claim(branches={"fix/journal"})
    issue_claim.release(7, claim_id(gh), "handed back", gh)
    gh.comment(claim_body("fix/issue-7-next"))
    gh.labels.add(issue_claim.LABEL)
    assert issue_claim.sweep(gh, NOW, host="here") == ["#7: fix/issue-7-next"]


@pytest.mark.parametrize(
    "error", [issue_claim.GhError("HTTP 404"), subprocess.TimeoutExpired("gh", 30)]
)
def test_sweep_keeps_a_linked_claim_when_its_repo_cannot_be_read(error: Exception) -> None:
    gh = linked_claim()

    def runner(args: list[str]) -> str:
        if "-R" in args:
            raise error
        return gh(args)

    assert issue_claim.sweep(runner, NOW, host="here") == []
    assert issue_claim.LABEL in gh.labels


def test_a_link_leaves_the_claim_as_it_was() -> None:
    other = {"prs": set(), "branches": {"fix/journal"}}
    gh = claimed(JOURNAL, other_repos={OTHER_REPO: other})
    before = issue_claim.holder(7, gh)
    linked = issue_claim.link(7, before.comment_id, OTHER_REPO, "fix/journal", gh)
    assert linked == (True, "fix/journal")
    assert issue_claim.holder(7, gh) == before
    # Another session still loses to the claim.
    assert issue_claim.claim(7, "racer", gh, no_sleep) == (False, JOURNAL)


def test_link_needs_the_claim_and_the_pushed_branch() -> None:
    theirs = "fix/issue-7-theirs"
    other = {"prs": set(), "branches": {"fix/journal-2"}}
    gh = claimed(theirs, other_repos={OTHER_REPO: other})
    with pytest.raises(issue_claim.GhError, match=f"not on {OTHER_REPO}"):
        issue_claim.link(7, claim_id(gh), OTHER_REPO, "fix/journal", gh)
    other["branches"].add("fix/journal")
    refused = issue_claim.link(7, 1, OTHER_REPO, "fix/journal", gh)
    assert refused == (False, theirs)
    assert len(gh.comments) == 1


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
        issue_claim.link(7, 1, repo, branch, runner)
    assert calls == []
