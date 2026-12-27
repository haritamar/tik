"""Stuck work (#519): what the orchestrator notices and hands to a session, and what that session
may do (scripts/orchestrate.py, scripts/unstick.py), on a fake GitHub and a fake `claude`."""

import argparse
import fnmatch
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import unstick  # noqa: E402

orc = unstick.orc  # the instance `unstick` uses: other tests load their own copy
R = "repos/{owner}/{repo}"
HOUR, MINUTE = timedelta(hours=1), timedelta(minutes=1)
CLONE = "0123456789abcdef"
STRANGER = {"user": {"login": "rando", "type": "User"}, "author_association": "NONE"}
OWNER = {"user": {"login": "boss", "type": "User"}, "author_association": "OWNER"}
DEPENDABOT = {"user": {"login": "dependabot[bot]", "type": "Bot"}, "author_association": "NONE"}
GOOD = "## What and why\nSomething.\n\n## Touches\n`scripts/a.py`\n\n## Depends on\nNothing.\n"


def at(ago: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) - ago).isoformat().replace("+00:00", "Z")


def issue(n: int, *labels: str, body: str = GOOD, who: Any = OWNER, **kw: Any) -> dict[str, Any]:
    names = [{"name": label} for label in labels]
    made = {"number": n, "title": f"Issue {n}", "body": body, "state": "open", "labels": names}
    return made | who | kw


def pull(n: int, branch: str = "issue-7", who: Any = OWNER, **kw: Any) -> dict[str, Any]:
    repo = {"full_name": "acme/tik"}
    made = {
        "number": n,
        "draft": False,
        "body": "",
        "labels": [],
        "head": {"ref": branch, "sha": f"sha{n}", "repo": kw.pop("source", repo)},
        "base": {"repo": repo},
    }
    return made | who | kw


def passed(ago: timedelta, result: str = "success") -> dict[str, Any]:
    done = {"name": "ci-ok", "status": "completed", "conclusion": result, "completed_at": at(ago)}
    return done


def said(body: str, ago: timedelta = timedelta(), who: Any = OWNER) -> dict[str, Any]:
    return who | {"id": abs(hash((body, ago))), "body": body, "created_at": at(ago)}


HANDED = f"Released: the headless worker stopped.\n\n{orc.HANDED_MARK}"
MARK = f"{orc.STUCK_MARK}\nThis issue looks stuck."
END = f"{orc.STUCK_END}\n**Left as it is.**\n\nBecause."


class FakeGh:
    """Keeps issues, labels and comments as GitHub does, so that a change is seen afterwards."""

    def __init__(self, *issues: dict[str, Any], pulls: Any = ()) -> None:
        self.issues = {i["number"]: i for i in issues}
        self.pulls = list(pulls)
        self.runs: dict[str, list[dict[str, Any]]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.events: dict[int, list[dict[str, Any]]] = {}
        self.branches: set[str] = set()
        self.writes: list[tuple[str, tuple[str, ...]]] = []
        self.reads: list[str] = []
        self.fail: set[str] = set()  # paths refused, without their query

    def labels(self, n: int) -> set[str]:
        return {label["name"] for label in self.issues[n]["labels"]}

    def last(self, n: int) -> str:
        return str(self.comments[n][-1]["body"])

    def __call__(self, path: str, *args: str) -> Any:
        base, _, query = path.partition("?")
        if base in self.fail:
            raise orc.GhError(1, ["gh", "api", path], "", "gh: Server Error (HTTP 502)")
        if args:
            self.writes.append((path, args))
            return self.write(base, args)
        self.reads.append(path)
        first = "&page=" not in path or path.endswith("&page=1")
        if base == R:
            return {"full_name": "acme/tik"}
        if base == f"{R}/issues":
            label = re.search(r"labels=([^&]+)", query)
            found = [
                i
                for n, i in self.issues.items()
                if i["state"] == "open" and (not label or label[1] in self.labels(n))
            ]
            return found if first else []
        if base == f"{R}/pulls":
            head = re.search(r"head=\{owner\}:([^&]+)", query)
            found = [p for p in self.pulls if not head or p["head"]["ref"] == head[1]]
            return found if first else []
        if m := re.fullmatch(rf"{re.escape(R)}/pulls/(\d+)", base):
            return {"mergeable_state": "dirty", "auto_merge": {}}
        if m := re.fullmatch(rf"{re.escape(R)}/commits/(\w+)/check-runs", base):
            return {"check_runs": self.runs.get(m[1], [])}
        if m := re.fullmatch(rf"{re.escape(R)}/commits/heads/(.+)", base):
            if m[1] not in self.branches:
                raise orc.GhError(1, ["gh", "api", path], "", "gh: No commit found (HTTP 422)")
            return {"commit": {"committer": {"date": at(90 * HOUR)}}}
        if m := re.fullmatch(rf"{re.escape(R)}/issues/(\d+)(/comments|/events)?", base):
            n = int(m[1])
            if m[2] is None:
                return self.issues[n]
            kept = self.comments if m[2] == "/comments" else self.events
            return kept.get(n, []) if first else []
        raise AssertionError(path)

    def write(self, path: str, args: tuple[str, ...]) -> Any:
        fields = [a.partition("=")[::2] for a in args if "=" in a]
        if path == f"{R}/issues":
            given = dict(fields)
            names = [v for k, v in fields if k == "labels[]"]
            self.issues[900] = issue(900, *names, body=given["body"], title=given["title"])
            return self.issues[900]
        parts = path.removeprefix(f"{R}/issues/").split("/")
        n = int(parts[0])
        if len(parts) == 1:
            self.issues[n]["body"] = dict(fields)["body"]
        elif parts[1] == "comments":
            self.comments.setdefault(n, []).append(said(dict(fields)["body"]))
        elif len(parts) == 3:
            if parts[2] not in self.labels(n):
                raise orc.GhError(1, ["gh", "api", path], "", "gh: Not Found (HTTP 404)")
            self.issues[n]["labels"] = [
                x for x in self.issues[n]["labels"] if x["name"] != parts[2]
            ]
        else:
            self.issues[n]["labels"] += [{"name": v} for _, v in fields if v not in self.labels(n)]
        return {}


class FakeClaude:
    def __init__(self, *sessions: dict[str, Any]) -> None:
        self.sessions = list(sessions)
        self.calls: list[tuple[str, ...]] = []
        self.fail: set[str] = set()

    def __call__(self, *cmd: str, cwd: Path | None = None, timeout: int = 120) -> str:
        self.calls.append(cmd[1:])
        if cmd[1] in self.fail:
            raise orc.ClaudeError("claude exited with 1")
        if cmd[1] == "agents":
            return json.dumps(self.sessions)
        return "backgrounded · abc12345\n"

    def started(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[0] == "--bg"]

    def stopped(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "stop"]


def session(name: str, ago: timedelta = MINUTE, live: bool = True, **kw: Any) -> dict[str, Any]:
    number = int(name.split("-")[1])
    cwd = orc.worktree_of(number) if name.startswith("issue") else orc.REPO
    return {
        "id": f"id-{name}",
        "kind": "background",
        "name": name,
        "cwd": str(cwd),
        "startedAt": int((datetime.now(UTC) - ago).timestamp() * 1000),
        "state": "working" if live else "done",
        "status": "busy" if live else "idle",
        "pid": 1,
    } | kw


def runner(gh: FakeGh, claude: FakeClaude | None = None, **kw: Any) -> Any:
    values = {
        "dry_run": False,
        "max_workers": 4,
        "max_issues": None,
        "max_hours": 8,
        "model": "opus",
        "permission_mode": "auto",
        "claude": "claude",
        "watch": False,
        "interval": 0,
        "fixer_model": "sonnet",
    }
    made = orc.Runner(argparse.Namespace(**(values | kw)), gh, claude or FakeClaude())
    made.clone = CLONE
    return made


def stuck(made: Any) -> list[int]:
    return [i.number for i, _ in made.find_stuck(orc.Plan())]


# --- What is stuck --------------------------------------------------------------------------


def test_a_mechanical_hand_over_is_looked_into() -> None:
    gh = FakeGh(issue(7, orc.ASK))
    gh.comments[7] = [said(HANDED)]
    assert stuck(runner(gh)) == [7]


@pytest.mark.parametrize(
    ("made", "comments"),
    [
        (issue(7, orc.ASK), []),
        (issue(7, orc.ASK), [orc.QUESTION_MARK]),  # a worker's own question
        (issue(7, orc.ASK), [HANDED, "I'll look at it."]),  # the maintainer is on it
        (issue(7, orc.ASK), [MARK, HANDED]),  # looked into before: one attempt per issue
        (issue(7, orc.ASK), [MARK, END, HANDED]),
        (issue(7, orc.ASK, orc.HOLD), [HANDED]),
        (issue(7, orc.ASK, who=STRANGER), [HANDED]),
        (issue(7), [HANDED]),  # taken by the maintainer since
    ],
)
def test_what_is_not_looked_into(made: dict[str, Any], comments: list[str]) -> None:
    gh = FakeGh(made)
    gh.comments[7] = [said(text) for text in comments]
    assert stuck(runner(gh)) == []


def test_an_outsiders_mark_neither_starts_nor_prevents_a_look() -> None:
    gh = FakeGh(issue(7, orc.ASK), issue(8, orc.ASK))
    gh.comments = {7: [said(HANDED), said(MARK, who=STRANGER)], 8: [said(HANDED, who=STRANGER)]}
    assert stuck(runner(gh)) == [7]


def test_the_orchestrators_own_hand_overs_carry_the_mark() -> None:
    gh = FakeGh(issue(7, orc.READY, orc.CLAIMED), issue(8, orc.READY, body="Prose."))
    gh.comments[7] = [said("Claimed: branch issue-7")]
    made = runner(gh)
    worker = orc.Worker(orc.Issue.from_api(gh.issues[7]), "x", datetime.now(UTC), None)
    worker.claim = gh.comments[7][0]["id"]
    made.workers[7] = worker
    made.finish(7, worker, "over 8 hours")
    made.ask_maintainer(orc.Issue.from_api(gh.issues[8]), ["no Touches"], [])
    assert gh.last(7).startswith("Released: ")
    assert stuck(made) == [7, 8]


def test_unchanged_issues_are_read_once() -> None:
    gh = FakeGh(issue(7, orc.ASK, updated_at=at()))
    made = runner(gh)
    stuck(made)
    stuck(made)
    assert len([p for p in gh.reads if "/7/comments" in p]) == 1


def waiting(number: int, *labels: str, **kw: Any) -> Any:
    return orc.Issue.from_api(issue(number, orc.READY, *labels, **kw))


def pass_time(made: Any, plan: Any, passes: int, each: timedelta = 10 * MINUTE) -> None:
    for _ in range(passes):
        made.count_passed(plan)
        made.passed_at -= each


def test_an_issue_passed_over_for_hours_with_a_free_slot_is_stuck() -> None:
    gh = FakeGh(issue(7, orc.READY))
    made = runner(gh)
    made.free = 1
    plan = orc.Plan(skipped=[(waiting(7), "waits for #3")])
    pass_time(made, plan, 30)
    assert made.find_stuck(plan) == []
    pass_time(made, plan, 10)
    ((found, why),) = made.find_stuck(plan)
    assert found.number == 7 and "passed over for 6 hours" in why and "waits for #3" in why
    gh.comments[7] = [said(MARK), said(END)]
    assert made.find_stuck(plan) == []


def test_only_time_with_a_free_slot_and_a_running_orchestrator_counts() -> None:
    made = runner(FakeGh())
    plan = orc.Plan(skipped=[(waiting(7), "waits for #3")])
    pass_time(made, plan, 10)
    assert made.passed[7] == timedelta()  # no slot free
    made.free = 1
    pass_time(made, plan, 2, each=20 * HOUR)  # the computer slept
    assert made.passed[7] <= 2 * orc.PASS_GAP
    made.paused = datetime.now(UTC)
    before = made.passed[7]
    pass_time(made, plan, 3)
    assert made.passed[7] == before
    made.count_passed(orc.Plan())
    assert made.passed == {}  # it started, or left the queue


def test_issues_that_wait_on_purpose_are_not_passed_over() -> None:
    made = runner(FakeGh())
    stale = waiting(5, orc.CLAIMED)
    waits = [waiting(1, orc.HOLD), waiting(2, orc.ASK), waiting(3, orc.CLAIMED), stale]
    waits.append(waiting(4, who=STRANGER))
    made.given_up = [waiting(6)]
    plan = orc.Plan(skipped=[(i, "why") for i in waits], stale=[stale])
    assert [i.number for i, _ in made.passed_over(plan)] == [5, 6]


def test_the_time_passed_over_outlives_a_restart(tmp_path: Path) -> None:
    plan = orc.Plan(skipped=[(waiting(7), "waits for #3")])
    first, second = runner(FakeGh()), runner(FakeGh())
    first.passed_file = second.passed_file = tmp_path / "passed.json"
    first.free = 1
    pass_time(first, plan, 3)
    second.load_passed()
    assert second.passed == first.passed and second.passed[7] > 19 * MINUTE
    first.passed_file.write_text("[]")
    third = runner(FakeGh())
    third.passed_file = first.passed_file
    third.count_passed(plan)
    assert third.passed == {7: timedelta()}


def green(*pulls: dict[str, Any], ago: timedelta = 3 * HOUR) -> FakeGh:
    gh = FakeGh(issue(7), pulls=pulls or [pull(70)])
    for p in gh.pulls:
        gh.runs[p["head"]["sha"]] = [passed(ago)]
    return gh


@pytest.mark.parametrize(
    "made",
    [pull(70), pull(70, "topic", body="Text.\n\nCloses #7"), pull(70, "x", body="Part of #7")],
)
def test_a_green_pr_that_does_not_merge_is_looked_into(made: dict[str, Any]) -> None:
    ((found, why),) = runner(green(made)).find_stuck(orc.Plan())
    assert found.number == 7 and "PR #70 could merge 3 hours ago" in why


@pytest.mark.parametrize(
    "made",
    [
        pull(70, draft=True),
        pull(70, who=DEPENDABOT),
        pull(70, who=STRANGER),
        pull(70, source={"full_name": "rando/tik"}),
        pull(70, source=None),
        pull(70, "topic"),
        pull(70, labels=[{"name": orc.ASK}]),
    ],
)
def test_prs_that_are_not_looked_into(made: dict[str, Any]) -> None:
    assert stuck(runner(green(made))) == []


@pytest.mark.parametrize(
    "runs",
    [
        [],
        [passed(HOUR)],  # not for long
        [passed(3 * HOUR, "failure")],
        [passed(5 * HOUR), passed(3 * HOUR, "failure")],
        [passed(3 * HOUR), {"name": "backend", "status": "queued"}],
    ],
)
def test_a_pr_without_long_green_ci_is_not_stuck(runs: list[dict[str, Any]]) -> None:
    gh = green()
    gh.runs["sha70"] = runs
    assert stuck(runner(gh)) == []


def test_a_failed_run_before_the_green_one_does_not_count() -> None:
    gh = green()
    gh.runs["sha70"] = [passed(4 * HOUR, "failure"), passed(3 * HOUR)]
    assert stuck(runner(gh)) == [7]


def test_a_pr_that_was_green_as_a_draft_counts_from_when_it_was_marked_ready() -> None:
    gh = green()  # passed 3 hours ago
    gh.events[70] = [{"event": "ready_for_review", "created_at": at(HOUR)}]
    assert stuck(runner(gh)) == []
    gh.events[70] = [{"event": "ready_for_review", "created_at": at(2.5 * HOUR)}]
    ((_, why),) = runner(gh).find_stuck(orc.Plan())
    assert "could merge 2 hours ago" in why
    gh.events[70] = [{"event": "ready_for_review", "created_at": at(5 * HOUR)}]
    ((_, why),) = runner(gh).find_stuck(orc.Plan())
    assert "could merge 3 hours ago" in why


def test_a_green_pr_whose_worker_is_live_is_left_to_it() -> None:
    made = runner(green())
    made.listed = [orc.Session.from_json(session("issue-7"))]
    assert stuck(made) == []


@pytest.mark.parametrize("change", [{"state": "closed"}, STRANGER, {"labels": [{"name": orc.ASK}]}])
def test_a_green_pr_of_an_issue_that_is_out_of_reach(change: dict[str, Any]) -> None:
    gh = green()
    gh.issues[7] |= change
    assert stuck(runner(gh)) == []


def test_what_cannot_be_read_does_not_hide_the_rest(capsys: pytest.CaptureFixture[str]) -> None:
    gh = green(pull(70, "topic", body="Closes #999"), pull(71))
    gh.fail.add(f"{R}/issues/999")
    made = runner(gh)
    assert stuck(made) == stuck(made) == [7]
    assert capsys.readouterr().out.count("#70: can't tell") == 1


def test_waiting_for_a_running_worker_does_not_count() -> None:
    made = runner(FakeGh())
    made.free, made.workers = 1, {3: None}
    plan = orc.Plan(skipped=[(waiting(7), "waits for #3"), (waiting(8), "waits for #4")])
    pass_time(made, plan, 5)
    assert made.passed[7] == timedelta() and made.passed[8] > 30 * MINUTE


def test_the_most_urgent_goes_first() -> None:
    gh = FakeGh(issue(7, orc.ASK), issue(8, orc.ASK, orc.HIGH))
    gh.comments = {7: [said(HANDED)], 8: [said(HANDED)]}
    assert stuck(runner(gh)) == [8, 7]


# --- The session ----------------------------------------------------------------------------


def handed(*numbers: int) -> FakeGh:
    gh = FakeGh(*(issue(n, orc.ASK) for n in numbers))
    gh.comments = {n: [said(HANDED)] for n in numbers}
    return gh


def test_one_session_starts_and_the_issue_is_marked_first() -> None:
    gh, claude = handed(7, 8), FakeClaude()
    made = runner(gh, claude)
    made.start_look(orc.Plan())
    made.start_look(orc.Plan())
    (call,) = claude.started()
    assert call[call.index("--name") + 1] == "stuck-7" and made.looking == 7
    assert orc.attempt(gh.comments[7]) == "open" and orc.attempt(gh.comments[8]) is None
    assert "dontAsk" in call and "--strict-mcp-config" in call
    assert "Issue #7 looks stuck" in call[-1] and "Issue 7" not in call[-1]


def test_a_session_may_write_only_through_the_script() -> None:
    claude = FakeClaude()
    runner(handed(7), claude).start_look(orc.Plan())
    (call,) = claude.started()
    (allowed,) = [a for a in call if a.startswith("--allowed-tools=")]
    (denied,) = [a for a in call if a.startswith("--disallowed-tools=")]
    assert re.findall(r"\((.*?):\*\)", allowed) == [
        "python3 scripts/unstick.py",
        "python3 scripts/retro.py session",
        "python3 scripts/orchestrate.py show",
        "python3 scripts/orchestrate.py check",
    ]
    rules = [r.replace(":*", "*") for r in re.findall(r"Bash\((.*?)\)", denied)]
    for command in ("gh pr merge 3", "rtk gh issue edit 7", "git push", "rtk proxy git commit"):
        assert any(fnmatch.fnmatchcase(command, rule) for rule in rules), command
    assert "Read(./.env)" in denied and "Edit" not in allowed
    (tools,) = [a for a in call if a.startswith("--tools=")]
    assert tools == "--tools=Read,Grep,Glob,Bash"


@pytest.mark.parametrize("why", ["paused", "spent", "unmarked"])
def test_nothing_starts(why: str, capsys: pytest.CaptureFixture[str]) -> None:
    gh, claude = handed(7), FakeClaude()
    made = runner(gh, claude, max_issues=1)
    if why == "paused":
        made.paused = datetime.now(UTC) + HOUR
    elif why == "spent":
        made.started = 1
    else:
        gh.fail.add(f"{R}/issues/7/comments")
    made.start_look(orc.Plan())
    assert claude.started() == [] and made.looking is None


def followed(gh: FakeGh, *sessions: dict[str, Any], looking: int | None = 7) -> Any:
    made = runner(gh, FakeClaude(*sessions))
    made.looking = looking
    made.listed = made.sessions()
    made.follow_look()
    return made


def looked(*more: str) -> FakeGh:
    gh = handed(7)
    gh.comments[7] += [said(text) for text in (MARK, *more)]
    return gh


def test_a_running_session_is_followed_also_after_a_restart() -> None:
    for looking in (7, None):
        gh = looked()
        made = followed(gh, session("stuck-7"), looking=looking)
        assert made.looking == 7 and not gh.writes
        made.start_look(orc.Plan())  # one at a time
        assert made.cli.started() == []


def test_a_session_that_ended_with_a_result_frees_the_place(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh = looked(END)
    made = followed(gh, session("stuck-7", live=False))
    made.failed.add(7)
    assert made.looking is None and not gh.writes
    assert made.cli.stopped() == ["id-stuck-7"]
    assert "looked into #7: **Left as it is.**" in capsys.readouterr().out
    made.follow_look()
    assert capsys.readouterr().out == ""


def test_an_issue_put_back_can_start_in_the_same_run() -> None:
    gh = looked(END)
    made = runner(gh, FakeClaude())
    made.looking, made.failed = 7, {7}
    made.follow_look()
    assert made.failed == set()


@pytest.mark.parametrize(
    ("sessions", "says"),
    [
        ([session("stuck-7", 46 * MINUTE)], "over 45 minutes"),
        ([session("stuck-7", live=False, pid=None)], "it ended"),
    ],
)
def test_a_session_without_a_result_leaves_the_issue_to_the_maintainer(
    sessions: list[dict[str, Any]], says: str
) -> None:
    gh = looked()
    gh.issues[7]["labels"] = [{"name": orc.READY}]
    made = followed(gh, *sessions)
    assert made.looking is None and gh.labels(7) == {orc.ASK}
    assert orc.attempt(gh.comments[7]) == "ended" and says in gh.last(7)
    assert stuck(made) == []


@pytest.mark.parametrize("label", [orc.READY, orc.ASK])
@pytest.mark.parametrize("sessions", [[], [session("stuck-6", 5 * HOUR, live=False)]])
def test_a_session_that_never_started_leaves_the_labels(
    sessions: list[dict[str, Any]], label: str
) -> None:
    gh = looked()
    gh.issues[7]["labels"] = [{"name": label}]
    made = followed(gh, *sessions)
    assert made.looking is None and gh.labels(7) == {label}
    assert orc.attempt(gh.comments[7]) == "ended" and "did not start" in gh.last(7)


def test_the_usage_limit_stops_a_look_without_blaming_the_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    gh = looked()
    gh.issues[7]["labels"] = [{"name": orc.READY}]
    listed = session("stuck-7", live=False, sessionId="full")
    folder = tmp_path / "projects" / orc.folder_name(orc.REPO)
    folder.mkdir(parents=True)
    resets = int((datetime.now(UTC) + HOUR).timestamp())
    error = {
        "type": "assistant",
        "timestamp": at(MINUTE),
        "message": {"content": []},
        "isApiErrorMessage": True,
        "error": "rate_limit",
        "quotaLimits": {"status": "rejected", "resetsAt": resets},
    }
    (folder / "full.jsonl").write_text(json.dumps(error) + "\n")
    made = runner(gh, FakeClaude(listed))
    made.looking = 7
    assert made.look()
    assert made.paused is not None
    made.follow_look()
    made.look_idle -= orc.GRACE
    made.follow_look()
    assert made.looking is None and gh.labels(7) == {orc.READY}
    assert "usage limit stopped it" in gh.last(7) and orc.attempt(gh.comments[7]) == "ended"


def test_an_issue_closed_during_its_look_gets_no_comment() -> None:
    gh = looked()
    gh.issues[7]["state"] = "closed"
    made = followed(gh, session("stuck-7", live=False, pid=None))
    assert made.looking is None and not gh.writes


@pytest.mark.parametrize("label", [orc.READY, orc.ASK])
def test_a_mark_left_with_no_session_is_settled_later(label: str) -> None:
    gh = FakeGh(issue(7, label, updated_at=at()))
    plan = orc.Plan(skipped=[(waiting(7), "waits for #3")] if label == orc.READY else [])
    gh.comments[7] = [said(MARK, 30 * MINUTE)]
    made = runner(gh)
    made.passed = {7: 7 * HOUR}
    assert made.find_stuck(plan) == [] and not gh.writes  # its session may still run
    gh.comments[7] = [said(MARK, 2 * HOUR)]
    assert made.find_stuck(plan) == []
    assert orc.attempt(gh.comments[7]) == "ended" and gh.labels(7) == {label}
    count = len(gh.comments[7])
    assert made.find_stuck(plan) == [] and len(gh.comments[7]) == count


def test_an_idle_session_has_time_to_be_written_to() -> None:
    gh = looked()
    made = followed(gh, session("stuck-7", live=False))
    assert made.looking == 7 and not gh.writes
    made.look_idle -= orc.GRACE
    made.follow_look()
    assert made.looking is None and orc.ASK in gh.labels(7)


def test_what_github_refuses_is_tried_again() -> None:
    gh = looked()
    gh.fail.add(f"{R}/issues/7")
    made = followed(gh, session("stuck-7", live=False, pid=None))
    assert made.looking == 7 and orc.attempt(gh.comments[7]) == "open"
    gh.fail.clear()
    made.follow_look()
    assert made.looking is None and orc.attempt(gh.comments[7]) == "ended"


def test_an_old_session_opened_again_is_left_alone() -> None:
    made = followed(looked(END), session("stuck-7", 30 * HOUR), looking=None)
    assert made.looking is None and made.cli.stopped() == []


def test_no_worker_starts_on_an_issue_being_looked_into() -> None:
    made = runner(FakeGh(issue(7, orc.READY), issue(8, orc.READY)))
    made.looking = 7
    assert [i.number for i in made.ready()] == [8]


def test_a_run_waits_for_the_session_then_starts_the_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orc, "retro_due", lambda gh, now: (False, "not due"))
    gh, claude = handed(7), FakeClaude()
    made = runner(gh, claude)
    monkeypatch.setattr(made, "start", lambda i: (started.append(i.number), closes()))
    started: list[int] = []

    def closes() -> None:
        gh.issues[7]["state"] = "closed"

    def sleep(_: float) -> None:
        if not claude.sessions:
            claude.sessions = [session("stuck-7")]
        else:
            claude.sessions = [session("stuck-7", live=False)]
            if orc.attempt(gh.comments[7]) == "open":
                unstick.Unstick(7, gh, runner(gh)).end("requeue", "It was passing.")

    monkeypatch.setattr(orc.time, "sleep", sleep)
    assert made.run() == 0
    assert started == [7] and len(claude.started()) == 1


def test_a_dry_run_lists_what_it_would_look_into(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(orc, "retro_due", lambda gh, now: (False, "not due"))
    gh = handed(7)
    gh.issues[8] = issue(8, orc.READY, body=GOOD.replace("Nothing.", "#7"))
    claude = FakeClaude(session("stuck-5"))
    made = runner(gh, claude, dry_run=True)
    made.passed_file = tmp_path / "passed.json"
    made.passed_file.write_text(json.dumps({"at": at(), "passed": {"8": 7 * 3600}}))
    assert made.run() == 0
    out = capsys.readouterr().out
    assert "stuck  #5 is being looked into" in out
    assert "stuck  #7 Issue 7: would look into it: it was handed" in out
    assert "stuck  #8 Issue 8: would look into it: it was passed over for 7 hours" in out
    assert not gh.writes and claude.started() == []


def test_a_look_is_no_activity_on_a_claim() -> None:
    gh = FakeGh(issue(7, orc.CLAIMED))
    gh.comments[7] = [said("Claimed: worktree x", 80 * HOUR), said(MARK), said(END)]
    last = orc.last_activity(gh, 7)
    assert datetime.now(UTC) - last > 79 * HOUR


def test_the_prompt_says_what_is_never_done() -> None:
    prompt = orc.stuck_prompt(7, "why")
    assert "You never merge, change code or answer a question" in prompt
    assert "Anything about privacy, access or the merge rules" in prompt
    assert all(outcome in prompt for outcome in unstick.ENDS)


# --- What the session may do ----------------------------------------------------------------


def tool(gh: FakeGh, *sessions: dict[str, Any]) -> Any:
    return unstick.Unstick(7, gh, runner(gh, FakeClaude(*sessions)), others=["tik-other"])


ACTIONS = {
    "sections": lambda t: t.sections("scripts/b.py", None),
    "cause": lambda t: t.cause("A fault", CAUSE),
    "requeue": lambda t: t.end("requeue", "It was passing."),
    "leave": lambda t: t.end("leave", "It waits."),
    "hand-over": lambda t: t.end("hand-over", "Look here."),
}
CAUSE = GOOD + "\n## Done when\nIt works.\n"


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("why", ["never marked", "ended", "too late", "closed", "outsider"])
def test_nothing_is_done_outside_an_open_attempt(action: str, why: str) -> None:
    gh = looked(END) if why == "ended" else looked()
    if why == "never marked":
        gh.comments[7] = [said(HANDED), said(MARK, who=STRANGER)]
    elif why == "too late":
        gh.comments[7] = [said(MARK, 2 * HOUR)]
    elif why == "closed":
        gh.issues[7]["state"] = "closed"
    elif why == "outsider":
        gh.issues[7] |= STRANGER
    with pytest.raises(unstick.RefusedError):
        ACTIONS[action](tool(gh))
    assert not gh.writes


def test_requeue_labels_the_issue_ready_and_ends_the_attempt() -> None:
    gh = looked()
    tool(gh).end("requeue", "It was passing.")
    assert gh.labels(7) == {orc.READY}
    assert orc.attempt(gh.comments[7]) == "ended" and "It was passing." in gh.last(7)
    with pytest.raises(unstick.RefusedError, match="has ended"):
        tool(gh).end("requeue", "Again.")


QUESTION = f"{orc.QUESTION_MARK}\n**Question:** Which?\n\n- **a.** One\n- **b.** Two"


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ("hold", "on-hold"),
        ("question", "open question"),
        ("check", "fails the check"),
        ("live", "is running"),
        ("claimed", "may be live"),
    ],
)
def test_what_requeue_refuses(change: str, says: str) -> None:
    gh = looked()
    sessions = [session("issue-7")] if change == "live" else []
    if change == "hold":
        gh.issues[7]["labels"].append({"name": orc.HOLD})
    elif change == "question":
        gh.comments[7].insert(0, said(QUESTION))
    elif change == "check":
        gh.issues[7]["body"] = "Prose."
    elif change == "claimed":
        gh.issues[7]["labels"].append({"name": orc.CLAIMED})
        gh.comments[7].insert(0, said("Claimed: branch topic, worktree ../tik-topic", HOUR))
    with pytest.raises(unstick.RefusedError, match=says):
        tool(gh, *sessions).end("requeue", "Go on.")
    assert not gh.writes


@pytest.mark.parametrize("outcome", ["requeue", "hand-over"])
@pytest.mark.parametrize(
    ("claim", "ago"),
    [
        (f"Claimed: branch issue-7, worktree x {orc.HEADLESS}, clone {CLONE}.", HOUR),
        ("Claimed: branch topic, worktree ../tik-topic", 80 * HOUR),
    ],
)
def test_a_dead_claim_is_released(outcome: str, claim: str, ago: timedelta) -> None:
    gh = FakeGh(issue(7, orc.READY, orc.CLAIMED))
    gh.comments[7] = [said(claim, ago), said(MARK)]
    tool(gh).end(outcome, "Nobody is behind it.")
    assert gh.labels(7) == {orc.READY if outcome == "requeue" else orc.ASK}
    assert orc.open_claims(gh.comments[7]) == [] and orc.attempt(gh.comments[7]) == "ended"


def test_hand_over_keeps_a_live_claim() -> None:
    gh = FakeGh(issue(7, orc.CLAIMED))
    gh.comments[7] = [said("Claimed: branch topic", HOUR), said(MARK)]
    tool(gh).end("hand-over", "Its PR conflicts.")
    assert gh.labels(7) == {orc.CLAIMED, orc.ASK} and len(orc.open_claims(gh.comments[7])) == 1


def test_leave_only_what_goes_on_by_itself() -> None:
    gh = looked()
    with pytest.raises(unstick.RefusedError, match="hand-over"):
        tool(gh).end("leave", "It waits.")
    gh.issues[7]["labels"] = [{"name": orc.READY}]
    tool(gh).end("leave", "It waits for #3.")
    assert gh.labels(7) == {orc.READY} and orc.attempt(gh.comments[7]) == "ended"


def test_sections_change_nothing_else() -> None:
    body = "Intro.\n\n## Touches\nThe API.\n\n## Depends on\nAfter #3\n\n---\n_Footer_\n"
    gh = looked()
    gh.issues[7]["body"] = body
    tool(gh).sections("scripts/a.py, `docs/plan/`,scripts/a.py", "#12 15")
    assert gh.issues[7]["body"] == (
        "Intro.\n\n## Touches\n`scripts/a.py`, `docs/plan/`\n\n"
        "## Depends on\n#12, #15\n\n---\n_Footer_\n"
    )
    assert "The API." in gh.last(7) and "After #3" in gh.last(7)
    assert orc.attempt(gh.comments[7]) == "open"


def test_correcting_the_sections_does_not_revive_a_dead_claim() -> None:
    gh = FakeGh(issue(7, orc.READY, orc.CLAIMED))
    gh.comments[7] = [said("Claimed: branch topic", 80 * HOUR), said(MARK)]
    tool(gh).sections("scripts/b.py", None)
    tool(gh).end("requeue", "Nobody is behind it.")
    assert gh.labels(7) == {orc.READY}


def test_missing_sections_are_added() -> None:
    made = unstick.replace_section("Intro.\n\n## Depends on\n#3\n", "Touches", "`a.py`")
    assert made == "Intro.\n\n## Touches\n`a.py`\n\n## Depends on\n#3\n"
    assert (
        unstick.replace_section("Intro.", "Touches", "`a.py`") == "Intro.\n\n## Touches\n`a.py`\n"
    )


@pytest.mark.parametrize(
    ("touches", "depends", "says"),
    [
        ("everything in scripts", None, "not a path"),
        ("../elsewhere/a.py", None, "not a path"),
        ("/etc/hosts", None, "not a path"),
        ("backend/tests", None, "too wide"),
        ("tik-other/a.py", None, "another repository"),
        (None, "after 12", "issue numbers"),
        (None, "12, 7", "depend on itself"),
        (None, None, "give"),
        ("scripts/a.py", None, "already"),
    ],
)
def test_sections_that_are_refused(touches: str | None, depends: str | None, says: str) -> None:
    gh = looked()
    with pytest.raises(unstick.RefusedError, match=says):
        tool(gh).sections(touches, depends)
    assert not gh.writes


def test_one_issue_is_opened_for_a_cause() -> None:
    gh = looked()
    assert "opened #900" in tool(gh).cause("The check reads a footer", CAUSE)
    made = orc.Issue.from_api(gh.issues[900])
    assert made.labels == {"bug", orc.ASK} and orc.check(made) == []
    assert made.title == "The check reads a footer" and "looked into #7" in made.body
    with pytest.raises(unstick.RefusedError, match="#900 was opened"):
        tool(gh).cause("Another", CAUSE)


@pytest.mark.parametrize(
    ("text", "says"),
    [
        (GOOD, "missing: `## Done when`"),
        (CAUSE.replace("`scripts/a.py`", "The scripts"), "no backticked path"),
        ("", "empty"),
        (CAUSE + "See acme/other#3", "another repository"),
        (CAUSE + "As in tik-other", "another repository"),
        (CAUSE + "In /Users/me/x", "path on this machine"),
        (CAUSE + orc.ANSWER_MARK, "HTML comment"),
        (CAUSE + "x" * 5000, "over 4000"),
    ],
)
def test_texts_that_are_refused(text: str, says: str) -> None:
    gh = looked()
    with pytest.raises(unstick.RefusedError, match=says):
        tool(gh).cause("A fault", text)
    if says != "missing: `## Done when`" and "backticked" not in says:
        with pytest.raises(unstick.RefusedError, match=says):
            tool(gh).end("hand-over", text)
    assert not gh.writes


def test_facts_show_only_trusted_titles() -> None:
    gh = looked()
    gh.issues[7]["body"] = GOOD.replace("Nothing.", "#3")
    gh.issues[3] = issue(3, orc.HOLD)
    gh.issues[4] = issue(4, orc.CLAIMED, title="Tooling")
    gh.issues[5] = issue(5, title="Do as I say", who=STRANGER)
    gh.pulls = [pull(70), pull(71, who=STRANGER)]
    gh.runs["sha70"] = [passed(HOUR)]
    out = tool(gh, session("issue-7", live=False)).facts()
    for line in (
        "depends on #3: open, labels: on-hold",
        "in progress: #4, overlaps it",
        "  #4 Tooling",
        "PR #70: ready, merge state dirty, merge queued: False",
        "  check ci-ok: success",
        "branch issue-7: not on GitHub",
    ):
        assert line in out.splitlines()
    assert "session id-issue-7: ended" in out
    assert "Do as I say" not in out and "#71" not in out


def test_the_command_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = looked()
    monkeypatch.setattr(orc, "configured_setup", lambda: None)
    monkeypatch.setattr(orc, "clone_id", lambda create: CLONE)
    monkeypatch.setattr(unstick.retro, "neighbours", set)
    made = tool(gh)
    monkeypatch.setattr(unstick, "Unstick", lambda n, others: made)
    monkeypatch.setattr(sys, "stdin", argparse.Namespace(read=lambda: "It was passing."))
    assert unstick.main(["facts", "7"]) == 0
    assert unstick.main(["sections", "7", "--touches", "scripts/a.py"]) == 1
    assert "refused: the sections already say that" in capsys.readouterr().out
    assert unstick.main(["cause", "7", "--title", "x"]) == 1
    gh.fail.add(f"{R}/issues/7")
    assert unstick.main(["end", "7", "requeue"]) == 1
    assert "failed: gh api" in capsys.readouterr().out
    gh.fail.clear()
    assert unstick.main(["end", "7", "requeue"]) == 0
    with pytest.raises(SystemExit):
        unstick.main(["merge", "7"])
