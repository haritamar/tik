"""The retro's numbers and trigger (scripts/retro.py, scripts/orchestrate.py, #215), on invented
transcripts and a fake `gh`."""

import argparse
import json
import re
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import retro  # noqa: E402

orc = retro.orc  # the instance `retro` uses: other tests load their own copy
UTC = timezone.utc  # noqa: UP017
NOW = datetime.now(UTC).replace(
    microsecond=0
)  # when the tests were loaded: a long run is minutes past it
R = "repos/{owner}/{repo}"
OWNER = {"user": {"login": "boss", "type": "User"}, "author_association": "OWNER"}
HELPER = {"user": {"login": "helper", "type": "User"}, "author_association": "COLLABORATOR"}
STRANGER = {"user": {"login": "rando", "type": "User"}, "author_association": "NONE"}
DEPENDABOT = {"user": {"login": "dependabot[bot]", "type": "Bot"}, "author_association": "NONE"}


def ago(**kw: float) -> str:
    return (NOW - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%SZ")


def issue(
    n: int, *labels: str, body: str = "", created: str = "", who: Any = OWNER, **kw: Any
) -> dict[str, Any]:
    return {
        "number": n,
        "title": f"Issue {n}",
        "body": body,
        "labels": [{"name": name} for name in labels],
        "created_at": created or ago(days=20),
        "state": "closed" if kw.get("closed_at") else "open",
        **who,
        **kw,
    }


def pull(n: int, merged: str, body: str = "", who: Any = OWNER, **kw: Any) -> dict[str, Any]:
    return {
        "number": n,
        "title": f"PR {n}",
        "body": body,
        "created_at": kw.pop("created", ago(days=1)),
        "updated_at": merged,
        "merged_at": merged,
        **who,
        **kw,
    }


def event(name: str, when: str, label: str = "") -> dict[str, Any]:
    return {"event": name, "created_at": when} | ({"label": {"name": label}} if label else {})


def sections(touches: str, depends: str = "Nothing.") -> str:
    return f"## Touches\n{touches}\n\n## Depends on\n{depends}\n"


class FakeGh:
    def __init__(self, *issues: dict[str, Any], pulls: Any = (), created: str = "") -> None:
        self.issues = list(issues)
        self.pulls = list(pulls)
        self.created = created or ago(days=100)
        self.events: dict[int, list[dict[str, Any]]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.fail: set[str] = set()

    def __call__(self, path: str, *args: str) -> Any:
        base = re.sub(r"[?&]per_page=100&page=\d+$", "", path)
        first = not path.endswith(tuple(f"&page={k}" for k in range(2, 10)))
        if base in self.fail:
            raise orc.GhError(1, ["gh", "api", path], "", "gh: Server Error (HTTP 502)")
        if args:
            return self.write(base, [a for a in args if a not in {"-f", "-X", "PATCH"}])
        if base == R:
            return {"full_name": "acme/tik", "created_at": self.created}
        if base.startswith(f"{R}/pulls?state=closed"):
            return self.pulls if first else []
        if base.startswith(f"{R}/issues?state=all"):
            if not first:
                return []
            if "labels=retro" in base:
                return [i for i in self.issues if {"name": "retro"} in i["labels"]]
            return self.issues + [p | {"pull_request": {}, "state": "closed"} for p in self.pulls]
        if found := re.fullmatch(rf"{re.escape(R)}/issues/(\d+)/(events|comments)", base):
            store = self.events if found[2] == "events" else self.comments
            return store.get(int(found[1]), []) if first else []
        if re.fullmatch(rf"{re.escape(R)}/pulls/\d+", base):
            return {}
        raise AssertionError(path)

    def write(self, path: str, fields: list[str]) -> Any:
        sent: dict[str, Any] = {"labels[]": []}
        for text in fields:
            key, _, value = text.partition("=")
            if key == "labels[]":
                sent[key].append(value)
            else:
                sent[key] = value
        self.writes.append((path, sent))
        if path == f"{R}/issues":
            made = issue(
                900 + len(self.issues), *sent["labels[]"], body=sent["body"], created=ago()
            )
            self.issues.append(made)
            return made
        number = int(path.split("/")[4])
        if "state" in sent:
            [raw] = [i for i in self.issues if i["number"] == number]
            raw |= {"state": sent["state"], "labels": [{"name": n} for n in sent["labels[]"]]}
            return raw
        self.comments.setdefault(number, []).append(OWNER | {"body": sent["body"]})
        return {}


# --- When a retro is due --------------------------------------------------------------------


def merged_since(count: int, who: Any = OWNER, hours: float = 0.5) -> list[dict[str, Any]]:
    return [pull(n, ago(hours=hours), who=who) for n in range(100, 100 + count)]


def closed_retro(hours: float, n: int = 50, who: Any = OWNER) -> dict[str, Any]:
    return issue(n, "retro", created=ago(hours=hours), closed_at=ago(hours=0.1), who=who)


def test_the_first_retro_is_due_at_once() -> None:
    assert orc.retro_due(FakeGh(), NOW) == (True, "due now: there has been none yet")


@pytest.mark.parametrize(
    ("hours", "merged", "due", "says"),
    [
        (1, 25, True, "due now: 25 PR(s) merged since #50"),
        (1, 24, False, "due after 1 more merged PR(s), or at "),
        (1, 3, False, " if 2 more merge by then (3 PR(s) merged since #50)"),
        (25, 5, True, "due now: 5 PR(s) merged since #50, over 24 hours ago"),
        (25, 4, False, "due after 1 more merged PR(s) (4 PR(s) merged since #50)"),
        (23.9, 5, False, "due after 20 more merged PR(s), or at "),
    ],
)
def test_due_by_merges_or_by_time(hours: float, merged: int, due: bool, says: str) -> None:
    got = orc.retro_due(FakeGh(closed_retro(hours), pulls=merged_since(merged)), NOW)
    assert got[0] is due
    assert says in got[1]


def test_dependabots_and_earlier_merges_do_not_count() -> None:
    pulls = merged_since(24) + merged_since(5, DEPENDABOT) + merged_since(9, hours=3)
    assert orc.retro_due(FakeGh(closed_retro(2), pulls=pulls), NOW)[0] is False


def test_none_is_due_while_one_is_open() -> None:
    # Also an older one opened again.
    gh = FakeGh(issue(40, "retro", created=ago(days=9)), closed_retro(99), pulls=merged_since(30))
    assert orc.retro_due(gh, NOW) == (False, "none while #40 is open")


@pytest.mark.parametrize("who", [STRANGER, HELPER, DEPENDABOT])
def test_only_the_owners_issue_says_when_the_last_retro_ran(who: Any) -> None:
    gh = FakeGh(closed_retro(1, 60, who), closed_retro(30), pulls=merged_since(5))
    assert orc.retro_due(gh, NOW)[0] is True


# --- Running it -----------------------------------------------------------------------------


class FakeClaude:
    def __init__(self, *sessions: dict[str, Any]) -> None:
        self.sessions = list(sessions)
        self.calls: list[tuple[str, ...]] = []
        self.answer = "backgrounded · abc12345 · retro\n"
        self.fail: set[str] = set()

    def __call__(self, *cmd: str, cwd: Path | None = None, timeout: int = 120) -> str:
        self.calls.append(cmd[1:])
        if cmd[1] in self.fail:
            raise orc.ClaudeError("claude exited with 1")
        if cmd[1] == "agents":
            return json.dumps(self.sessions)
        if cmd[1] == "--bg":
            assert cwd == orc.REPO
            if "backgrounded" in self.answer:
                self.sessions.append(retro_session("abc12345"))
            return self.answer
        return ""

    def count(self, command: str) -> int:
        return sum(call[0] == command for call in self.calls)


def retro_session(
    sid: str, minutes: float = 0, status: str = "busy", pid: int | None = 1, **more: Any
) -> dict[str, Any]:
    return {
        "id": sid,
        "kind": "background",
        "name": "retro",
        "cwd": str(orc.REPO),
        "state": "working",
        "status": status,
        "startedAt": (datetime.now(UTC) - timedelta(minutes=minutes)).timestamp() * 1000,
        "pid": pid,
        **more,
    }


def runner(gh: FakeGh, claude: FakeClaude, **more: Any) -> Any:
    values = {"model": "opus", "claude": "claude", "dry_run": False, "max_workers": 4}
    values |= {"max_issues": None, "max_hours": 8, "watch": False, "interval": 0}
    return orc.Runner(argparse.Namespace(**(values | more)), gh, claude)


def step(run: Any) -> None:
    """One pass, as `run` does it, with no worker."""
    run.listed = run.sessions()
    run.check_retro()


def test_a_due_retro_starts_once_with_only_what_it_needs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    claude = FakeClaude()
    run = runner(FakeGh(), claude)
    step(run)
    step(run)
    assert claude.count("--bg") == 1
    launch = next(c for c in claude.calls if c[0] == "--bg")
    assert launch[launch.index("--permission-mode") + 1] == "dontAsk"
    allowed = next(a for a in launch if a.startswith("--allowed-tools="))
    assert re.findall(r"\(([^)]*)\)", allowed) == [
        "python3 scripts/retro.py:*",
        "python3 scripts/orchestrate.py show:*",
    ]
    denied = next(a for a in launch if a.startswith("--disallowed-tools="))
    assert "Read(./.env)" in denied
    assert "Read(./data/**)" in denied
    assert "gh issue view" in denied
    assert run.working() == []  # no worker slot
    assert "started a retro, due now" in capsys.readouterr().out


def test_nothing_starts_when_none_is_due() -> None:
    claude = FakeClaude()
    step(runner(FakeGh(closed_retro(1)), claude))
    assert claude.count("--bg") == 0


def test_a_retro_that_posted_is_stopped_and_reported(capsys: pytest.CaptureFixture[str]) -> None:
    gh, claude = FakeGh(), FakeClaude()
    run = runner(gh, claude)
    step(run)
    gh.issues.append(issue(77, "retro", "needs-maintainer", created=ago(hours=-1)))
    claude.sessions[0]["status"] = "idle"
    step(run)
    assert ("stop", "abc12345") in claude.calls
    assert "the retro is done: answer #77" in capsys.readouterr().out
    assert run.retro is None
    # Answered and closed, and 25 PRs later: the next one isn't held back by this one's start.
    gh.issues[0] |= {"state": "closed", "created_at": ago()}
    gh.pulls = merged_since(25, hours=-0.1)
    step(run)
    assert claude.count("--bg") == 2


def test_a_retro_with_nothing_to_answer_asks_for_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh, claude = FakeGh(), FakeClaude()
    run = runner(gh, claude)
    step(run)
    gh.issues.append(closed_retro(-1, 77))
    claude.sessions[0]["status"] = "idle"
    step(run)
    said = capsys.readouterr().out
    assert "the retro is done: #77, with nothing to answer" in said
    assert "just questions" not in said


def test_a_failed_retro_is_reported_once_and_not_tried_again(
    capsys: pytest.CaptureFixture[str],
) -> None:
    claude = FakeClaude()
    run = runner(FakeGh(), claude)
    step(run)
    claude.sessions[0] |= {"status": "idle", "pid": None}
    for _ in range(3):
        step(run)
    assert claude.count("--bg") == 1
    assert capsys.readouterr().out.count("the retro failed (ended)") == 1
    # A restarted orchestrator knows it from the list of sessions.
    again = runner(FakeGh(), claude)
    step(again)
    step(again)
    assert claude.count("--bg") == 1
    # A day later it is tried again.
    claude.sessions[0]["startedAt"] -= 25 * 3600 * 1000
    step(runner(FakeGh(), claude))
    assert claude.count("--bg") == 2


def test_a_retro_over_its_time_is_stopped(capsys: pytest.CaptureFixture[str]) -> None:
    claude = FakeClaude(retro_session("old1", minutes=61))
    run = runner(FakeGh(), claude)
    step(run)
    assert ("stop", "old1") in claude.calls
    assert "the retro failed (over 60 minutes)" in capsys.readouterr().out
    assert claude.count("--bg") == 0


def test_a_retro_that_cannot_be_stopped_is_tried_again() -> None:
    claude = FakeClaude(retro_session("old1", minutes=61))
    claude.fail = {"stop"}
    run = runner(FakeGh(), claude)
    step(run)
    assert run.retro == "old1"
    claude.fail = set()
    step(run)
    assert run.retro is None
    assert claude.count("stop") == 2


def test_a_running_retro_is_found_after_a_restart() -> None:
    claude = FakeClaude(retro_session("run1", minutes=5))
    run = runner(FakeGh(), claude)
    step(run)
    assert run.retro == "run1"
    assert claude.count("--bg") == 0


def test_an_idle_retro_has_time_to_be_written_to(monkeypatch: pytest.MonkeyPatch) -> None:
    claude = FakeClaude(retro_session("run1", minutes=5, status="idle"))
    run = runner(FakeGh(), claude)
    step(run)
    assert run.retro == "run1"
    assert claude.count("stop") == 0
    monkeypatch.setattr(orc, "GRACE", timedelta())
    step(run)
    assert claude.count("stop") == 1


def test_a_start_that_fails_is_not_tried_in_a_loop(capsys: pytest.CaptureFixture[str]) -> None:
    claude = FakeClaude()
    claude.fail = {"--bg"}
    run = runner(FakeGh(), claude)
    step(run)
    step(run)
    assert claude.count("--bg") == 1
    assert "can't look after the retro" in capsys.readouterr().out


def test_a_session_that_vanishes_is_reported(capsys: pytest.CaptureFixture[str]) -> None:
    claude = FakeClaude(retro_session("run1", minutes=5))
    run = runner(FakeGh(), claude)
    step(run)
    claude.sessions.clear()
    step(run)
    step(run)
    assert capsys.readouterr().out.count("run1 is gone") == 1
    assert claude.count("--bg") == 0


def test_another_folders_session_is_not_ours() -> None:
    claude = FakeClaude(retro_session("else1", cwd="/somewhere/else"))
    run = runner(FakeGh(), claude)
    step(run)
    assert claude.count("--bg") == 1


def test_a_retro_started_from_another_worktree_is_ours(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orc, "worktrees", lambda: {orc.REPO, Path("/work/tik")})
    claude = FakeClaude(retro_session("main1", cwd="/work/tik"))
    run = runner(FakeGh(), claude)
    step(run)
    assert run.retro == "main1"
    assert claude.count("--bg") == 0


def test_a_failed_retro_someone_opened_again_is_not_stopped_after_a_restart() -> None:
    claude = FakeClaude(retro_session("old1", minutes=90, status="idle"))
    run = runner(FakeGh(), claude)
    step(run)
    assert claude.count("stop") == 0
    assert claude.count("--bg") == 0


def test_an_answered_retro_keeps_its_label_until_it_is_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh()
    gh.comments[50] = [OWNER | {"body": BLOCK}]
    monkeypatch.setattr(
        orc, "fetch_issues", lambda *_: [orc.Issue.from_api(issue(50, "retro", orc.ASK))]
    )
    orc.questions(gh, lambda _: "a")
    assert [path for path, _ in gh.writes] == [f"{R}/issues/50/comments"]
    assert "answered #50. Now have a session open an issue" in capsys.readouterr().out
    orc.questions(gh, lambda _: pytest.fail("asked again"))
    assert "answered already" in capsys.readouterr().out
    # A question asked after the answer is asked.
    gh.comments[50].append(OWNER | {"body": BLOCK})
    orc.questions(gh, lambda _: "b")
    assert "answered #50." in capsys.readouterr().out
    assert len(gh.writes) == 2


def test_github_refusing_does_not_stop_the_run(capsys: pytest.CaptureFixture[str]) -> None:
    gh = FakeGh()
    gh.fail.add(f"{R}/issues?state=all&labels=retro&sort=created&direction=desc")
    step(runner(gh, FakeClaude()))
    assert "can't look after the retro" in capsys.readouterr().out


def test_a_run_without_watch_starts_it_and_waits_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    claude = FakeClaude()
    gh = FakeGh()
    run = runner(gh, claude)
    monkeypatch.setattr(run, "look", lambda: bool(setattr(run, "listed", run.sessions())) or True)
    monkeypatch.setattr(run, "plan", orc.Plan)
    monkeypatch.setattr(run, "find_stuck", lambda plan: [])

    def sleep(_: float) -> None:
        gh.issues.append(issue(77, "retro", created=ago(hours=-1)))
        claude.sessions[0]["status"] = "idle"

    monkeypatch.setattr(orc.time, "sleep", sleep)
    assert run.run() == 0
    assert claude.count("--bg") == 1
    assert claude.count("stop") == 1


@pytest.mark.parametrize(
    ("sessions", "issues", "says"),
    [
        ([], [], "retro  due now: there has been none yet"),
        ([], [issue(50, "retro")], "retro  none while #50 is open"),
        ([retro_session("a")], [], "retro  running since "),
        ([retro_session("a", 30, "idle", None)], [], "retro  the last one failed, next try after "),
        ([retro_session("a", 90, "idle", None)], [closed_retro(1.2)], "retro  due after 25 more"),
    ],
)
def test_a_dry_run_says_when_the_next_is_due(
    sessions: Any, issues: Any, says: str, capsys: pytest.CaptureFixture[str]
) -> None:
    claude = FakeClaude(*sessions)
    run = runner(FakeGh(*issues), claude, dry_run=True)
    run.listed = run.sessions()
    run.show_retro()
    assert capsys.readouterr().out.startswith(says)
    assert claude.count("--bg") == 0


# --- The transcripts ------------------------------------------------------------------------


def said(minute: float, text: Any = "ok", kind: str = "assistant", **more: Any) -> dict[str, Any]:
    """An entry `minute` minutes after the base time, 10 hours ago."""
    when = NOW - timedelta(hours=10) + timedelta(minutes=minute)
    content = [{"type": "text", "text": text}] if isinstance(text, str) else text
    return {
        "type": kind,
        "timestamp": when.isoformat().replace("+00:00", ".000Z"),
        "message": {"role": kind, "content": content},
        **more,
    }


def write(path: Path, *entries: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\nnot json\n")


def brief(number: int) -> str:
    return f"Work in /x.\n\n{orc.WORKER_LINE}{number}. Assume no one reads this chat."


def folder(root: Path, number: int) -> Path:
    return root / orc.folder_name(orc.worktree_of(number))


def worker(root: Path, number: int, *minutes: float, name: str = "s1") -> Path:
    path = folder(root, number) / f"{name}.jsonl"
    write(path, said(minutes[0], brief(number), "user"), *(said(m) for m in minutes[1:]))
    return path


def agent(lead: Path, name: str, about: str | None, *entries: dict[str, Any]) -> None:
    path = lead.with_suffix("") / "subagents" / f"agent-{name}.jsonl"
    write(path, *entries)
    if about is not None:
        path.with_suffix(".meta.json").write_text(json.dumps({"description": about}))


LONG_AGO = NOW - timedelta(days=100)


def test_busy_leaves_out_long_silences(tmp_path: Path) -> None:
    worker(tmp_path, 5, 0, 10, 20, 80, 85)  # an hour of CI in between
    work = retro.read_work(tmp_path, 5, "acme/tik", LONG_AGO)
    assert retro.total(work.busy) == timedelta(minutes=25)
    assert work.span[1] - work.span[0] == timedelta(minutes=85)


def test_an_agents_work_counts_while_its_lead_waits(tmp_path: Path) -> None:
    lead = worker(tmp_path, 5, 0, 5, 45)
    agent(lead, "a", "Build it", *(said(m, kind="assistant") for m in (5, 15, 25, 35, 45)))
    work = retro.read_work(tmp_path, 5, "acme/tik", LONG_AGO)
    assert retro.total(work.busy) == timedelta(minutes=45)


def test_only_workers_of_this_repository_are_read(tmp_path: Path) -> None:
    worker(tmp_path, 5, 0, 1)
    # Opened by hand in the same worktree; another issue's number; another repository's PR.
    write(folder(tmp_path, 6) / "hand.jsonl", said(0, "Fix this please", "user"), said(1))
    write(folder(tmp_path, 7) / "other.jsonl", said(0, brief(70), "user"), said(1))
    other = folder(tmp_path, 8) / "s.jsonl"
    link = {"type": "pr-link", "prRepository": "acme/elsewhere"}
    write(other, said(0, brief(8), "user"), link, said(1))
    write(folder(tmp_path, 9) / "s.jsonl", said(0, brief(9), "user"), said(1))
    (folder(tmp_path, 9).parent / (folder(tmp_path, 9).name + "-backend")).mkdir()
    assert sorted(retro.all_work(tmp_path, "acme/tik", LONG_AGO)) == [5, 9]
    # Nothing from before the period.
    assert retro.all_work(tmp_path, "acme/tik", NOW - timedelta(hours=1)) == {}


def test_review_rounds_are_the_leads_messages_to_its_reviewers(tmp_path: Path) -> None:
    lead = worker(tmp_path, 5, 0, 90)
    coordinator = {"origin": {"kind": "coordinator"}}
    agent(
        lead,
        "rev",
        "Independent review of PR 12",
        said(10, "Review /x", "user"),
        said(15),
        said(16, "<system-reminder>a notice</system-reminder>", "user"),
        said(17, [{"type": "tool_result", "content": "x"}], "user"),
        said(20),
        said(30, "The fix is pushed", "user", **coordinator),
        said(35),
        said(50, "<teammate-message>again</teammate-message>", "user"),
        said(55),
    )
    # A second reviewer at the same time as the first round, known by its brief alone.
    agent(lead, "two", None, said(12, "Use the review-pr skill", "user"), said(18))
    agent(lead, "fix", "Fix the review findings", said(40, "Fix", "user"), said(45))
    work = retro.read_work(tmp_path, 5, "acme/tik", LONG_AGO)
    assert work.rounds() == 3
    start = NOW - timedelta(hours=10)
    assert work.rounds(start + timedelta(minutes=25), start + timedelta(minutes=40)) == 1


def test_most_at_once() -> None:
    def span(a: int, b: int) -> Any:
        return (NOW + timedelta(minutes=a), NOW + timedelta(minutes=b))

    assert retro.most_at_once([span(0, 10), span(5, 15), span(10, 20)]) == 2
    assert retro.most_at_once([]) == 0
    assert retro.clip([span(0, 10), span(20, 30)], *span(5, 20)) == [span(5, 10)]


def test_the_session_command_shows_slow_steps_but_no_command_or_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lead = folder(tmp_path, 5) / "s1.jsonl"
    tool = {
        "type": "tool_use",
        "name": "Bash",
        "input": {"command": "SECRET-COMMAND", "description": "Run the whole suite"},
    }
    write(
        lead,
        said(0, brief(5), "user"),
        said(1, "Quick step"),
        said(1.5, [tool]),
        said(9, [{"type": "tool_result", "content": "SECRET-RESULT"}], "user"),
        said(12, "Now\nthe \x1b[31mreview"),
        said(14),
    )
    agent(lead, "rev", "Review PR 12", said(12, "Review", "user"), said(13.5))
    assert retro.show_session(5, FakeGh(), tmp_path) == 0
    out = capsys.readouterr().out
    assert "7m  Bash: Run the whole suite" in out
    assert "says: Now the  [31mreview" in out
    assert "agent (Review PR 12)" in out
    assert "Quick step" not in out
    assert "SECRET" not in out
    assert retro.show_session(6, FakeGh(), tmp_path) == 1


def test_the_transcripts_are_the_ones_of_the_setup_in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/setup")
    assert orc.transcripts_root() == Path("/setup/projects")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert orc.transcripts_root() == retro.pr_cost.TRANSCRIPTS


# --- Issues over time -----------------------------------------------------------------------


def history(raw: dict[str, Any], *events: dict[str, Any]) -> Any:
    return retro.History.build(raw, list(events))


def waited(*histories: Any, hours: float = 10) -> tuple[dict[str, float], dict[str, float]]:
    spent, paths = retro.waits(list(histories), NOW - timedelta(hours=hours), NOW)
    return (
        {k: v.total_seconds() / 3600 for k, v in spent.items() if v},
        {k: v / 3600 for k, v in paths.items()},
    )


def test_why_ready_issues_waited() -> None:
    ready = event("labeled", ago(hours=8), "ready")
    claimed = history(
        issue(1, body=sections("`backend/src/tik/cli.py`")),
        event("labeled", ago(hours=6), "in-progress"),
        event("closed", ago(hours=2)),
    )
    # A folder that `check` refuses now (#434) still counts as what it was: an overlap.
    overlapping = history(issue(2, body=sections("`backend/src/tik/`, `docs/x.md`")), ready)
    depending = history(issue(3, body=sections("`a.py`", "#1")), ready)
    asking = history(
        issue(4, body=sections("`b.py`")),
        ready,
        event("labeled", ago(hours=5), "on-hold"),
        event("unlabeled", ago(hours=4), "on-hold"),
        event("labeled", ago(hours=4), "in-progress"),
    )
    broken = history(issue(5), ready, event("closed", ago(hours=7)))
    spent, paths = waited(claimed, overlapping, depending, asking, broken)
    assert spent == pytest.approx(
        {
            "overlap": 4,  # #2, while #1 was in progress
            "free": 2 + 2 + 2 + 3,  # #2 before and after, #3 once #1 closed, #4 until on hold
            "depends": 6,  # #3, until #1 closed
            "label": 1,
            "check": 1,
        }
    )
    assert paths == pytest.approx({"backend/src/tik/": 4})


def test_waiting_for_a_worker_and_for_an_issue_without_touches() -> None:
    busy = event("labeled", ago(hours=1), "in-progress")
    ready = event("labeled", ago(hours=1), "ready")
    four = [history(issue(n, body=sections(f"`f{n}.py`")), busy) for n in range(1, 5)]
    free = history(issue(9, body=sections("`z.py`")), ready)
    assert waited(*four, free)[0] == pytest.approx({"full": 1})
    vague = history(issue(1, body="No sections"), busy)
    assert waited(vague, free) == (
        pytest.approx({"overlap": 1}),
        pytest.approx({"(an issue without Touches)": 1}),
    )


def test_additive_files_hold_back_no_issue() -> None:
    additive = "`backend/src/tik/db/models.py`, `backend/alembic/versions/`"
    claimed = history(
        issue(1, body=sections(f"{additive}, `a.py`")),
        event("labeled", ago(hours=1), "in-progress"),
    )
    ready = event("labeled", ago(hours=1), "ready")
    beside = history(issue(2, body=sections(f"{additive}, `b.py`")), ready)
    assert waited(claimed, beside) == (pytest.approx({"free": 1}), {})
    # Beside a real overlap, only that path is counted.
    behind = history(issue(3, body=sections(f"{additive}, `a.py`")), ready)
    assert waited(claimed, behind) == (
        pytest.approx({"overlap": 1}),
        pytest.approx({"a.py": 1}),
    )


def test_an_issue_is_not_open_before_it_was_made() -> None:
    made = history(issue(1, created=ago(hours=1)))
    assert made.at(NOW - timedelta(hours=2)) == (frozenset(), False)
    assert made.at(NOW) == (frozenset(), True)


# --- Follow-ups -----------------------------------------------------------------------------


def test_chains_of_follow_ups() -> None:
    def pr(n: int, body: str) -> dict[str, Any]:
        return pull(n, ago(hours=1), body) | {"pull_request": {}, "labels": []}

    raws = [
        issue(1),
        pr(10, "Follow-ups from the review: #2.\n\nCloses #1"),
        issue(2, "follow-up"),  # named by PR 10
        pr(11, "Closes #2"),
        issue(3, "follow-up", body="Found in the review of #11 (see old#10)."),
        pr(12, "Part of #3"),
        issue(4, "follow-up", body="From acme/other#11 and #12."),
        issue(5, "follow-up", body="On its own."),
        issue(6, "follow-up", title="Rare problems: imports", body="From #11."),
        issue(7, body="Not labelled, from #11."),
    ]
    assert retro.chain_lengths(raws) == {2: 1, 3: 2, 4: 3, 5: 1}


def test_a_circle_of_follow_ups_ends() -> None:
    raws = [
        issue(1, "follow-up", body="From #11"),
        issue(2, "follow-up", body="From #10"),
        pull(10, ago(), "Closes #1") | {"pull_request": {}, "labels": []},
        pull(11, ago(), "Closes #2") | {"pull_request": {}, "labels": []},
    ]
    assert retro.chain_lengths(raws) == {1: 2, 2: 2}


# --- The numbers, whole ---------------------------------------------------------------------


@pytest.fixture
def github() -> FakeGh:
    last = {"merged": 9, "workers": 2.5, "unheard_of": 3, "rounds": "x", "chain": True}
    gh = FakeGh(
        issue(
            50,
            "retro",
            created=ago(hours=12),
            closed_at=ago(hours=11),
            body=f"Text\n<!-- tik-retro-data {json.dumps(last)} -->",
        ),
        issue(5, created=ago(hours=30), closed_at=ago(hours=8), body=sections("`a.py`")),
        issue(6, "on-hold"),
        issue(7, "ready", body=sections("`b.py`", "#6")),
        issue(8, created=ago(hours=9)),
        issue(9, "follow-up", "on-hold", created=ago(hours=8.5), body="From #20"),
        issue(99, "ready", who=STRANGER, body=sections("`b.py`")),
        pulls=[
            pull(20, ago(hours=8), "Closes #5", created=ago(hours=9.5)),
            pull(21, ago(hours=7), "No draft", created=ago(hours=7.5)),
            pull(22, ago(hours=7), who=DEPENDABOT),
            pull(23, ago(hours=14), "Before the period"),
        ],
    )
    text = f"Claimed: branch issue-5 {retro.orc.HEADLESS}, clone 0123456789abcdef."
    gh.comments[5] = [OWNER | {"body": text, "created_at": ago(hours=10)}]
    gh.events[20] = [event("ready_for_review", ago(hours=8.5))]
    gh.events[7] = [event("labeled", ago(hours=2), "ready")]
    return gh


def test_the_numbers(github: FakeGh, tmp_path: Path) -> None:
    lead = worker(tmp_path, 5, 0, *range(10, 121, 10))  # two hours, from 10 hours ago
    agent(lead, "rev", "Review PR 20", said(40, "Review", "user"), said(50))
    worker(tmp_path, 6, 60, 70, 80, 90, 100, 110, 120)  # one hour, at the same time
    data = retro.collect(github, NOW, root=tmp_path)
    assert data["since"] == NOW - timedelta(hours=12)
    numbers = data["numbers"]
    assert numbers["merged"] == 2
    assert numbers["workers"] == 0.25  # 3 hours of work in 12
    assert numbers["workers_active"] == 1.5
    assert numbers["workers_peak"] == 2
    assert (numbers["to_pr"], numbers["in_review"], numbers["ci_merge"]) == (30, 60, 30)
    assert (numbers["rounds"], numbers["rounds_max"]) == (1, 1)
    assert (numbers["follow_ups"], numbers["follow_ups_per_pr"]) == (1, 0.5)
    assert (numbers["chained"], numbers["chain"]) == (0, 1)
    assert numbers["wait_depends"] == 0.17  # one issue, 2 hours of 12
    assert numbers["period"] == 12 * 60
    assert data["no_status"] == [8]
    assert data["ready_on_hold"] == {7: [6]}
    assert [(s["number"], s["open"]) for s in data["slowest"]] == [(5, False), (6, True)]
    assert data["last"] == {"merged": 9, "workers": 2.5}

    text = retro.render(data)
    assert "| PRs merged (Dependabot's not counted) | 2 | 9 |" in text
    assert "| Number | Now | #50 |" in text
    assert "| Median time in review (PR opened to ready) | 1h | - |" in text
    assert (
        "- #5: 2h of 2h, 1 review round(s)\n- #6: 1h of 1h, 0 review round(s), still open" in text
    )
    assert "Open without a status label: #8." in text
    assert "#7 (on #6)" in text
    assert "Issue 5" not in text  # no titles: numbers and references only
    # What the next retro reads back.
    again = retro.last_numbers([{"body": text}])
    assert again == {k: v for k, v in numbers.items() if v is not None}
    assert retro.recorded([{"body": text}])["until"] == NOW.isoformat()


def test_what_cannot_be_measured_is_unknown_not_zero(tmp_path: Path) -> None:
    gh = FakeGh(issue(1, "ready", body=sections("`a.py`")))
    gh.fail.add(f"{R}/issues/1/events")
    data = retro.collect(gh, NOW, root=tmp_path)
    assert data["since"] == NOW - timedelta(days=retro.FIRST_DAYS)
    text = retro.render(data)
    assert "| Busy workers on average, over the whole period | unknown | - |" in text
    assert "| Review rounds per PR | unknown | - |" in text
    assert "No worker's transcript was found" in text
    assert "1 issue(s) could not be read, so the waits are unknown" in text
    assert not any(key.startswith("wait_") for key in data["numbers"])
    assert "workers" not in json.loads(retro.DATA.findall(text)[0])


def test_the_period_never_starts_before_the_repository(tmp_path: Path) -> None:
    gh = FakeGh(created=ago(days=2))
    assert retro.collect(gh, NOW, root=tmp_path)["since"] == NOW - timedelta(days=2)
    assert retro.collect(gh, NOW, days=1, root=tmp_path)["since"] == NOW - timedelta(days=1)


def test_the_same_flow_gives_the_same_waits_whatever_the_period(tmp_path: Path) -> None:
    gh = FakeGh(issue(1, body=sections("`a.py`")), issue(2, body=sections("`a.py`")))
    gh.events[1] = [event("labeled", ago(days=15), "in-progress")]
    gh.events[2] = [event("labeled", ago(days=15), "ready")]
    for days in (1, 7):
        data = retro.collect(gh, NOW, days=days, root=tmp_path)
        assert data["numbers"]["wait_overlap"] == 1
        assert data["paths"] == [("a.py", 1)]


def test_events_refused_once_are_read_again(tmp_path: Path) -> None:
    gh = FakeGh(issue(1, "ready", body=sections("`a.py`")))
    gh.events[1] = [event("labeled", ago(days=15), "ready")]
    refused: list[str] = []

    def flaky(path: str, *args: str) -> Any:
        if "/events" in path and not refused:
            refused.append(path)
            raise orc.GhError(1, ["gh", "api", path], "", "gh: Forbidden (HTTP 403)")
        return gh(path, *args)

    data = retro.collect(flaky, NOW, root=tmp_path)
    assert (data["unread"], data["numbers"]["wait_free"]) == (0, 1)


@pytest.mark.parametrize(
    ("refused", "missing"),
    [
        ("issues/21/events", {"in_review": 60, "ci_merge": 30, "to_pr": 120}),  # its ready time
        ("issues/2/comments", {"in_review": 120, "ci_merge": 60, "to_pr": 60}),  # its claim
    ],
)
@pytest.mark.parametrize("always", [False, True])
def test_a_pr_refused_once_is_read_again_and_one_still_missing_is_counted(
    refused: str, missing: dict[str, float], always: bool, tmp_path: Path
) -> None:
    gh = FakeGh(issue(1), issue(2), created=ago(days=3))
    # PR 20: claim to PR 60 minutes, review 60, CI 30. PR 21: 180, 180 and 90.
    for n, scale in ((1, 1), (2, 3)):
        gh.pulls.append(
            pull(19 + n, ago(hours=1), f"Closes #{n}", created=ago(hours=1 + 1.5 * scale))
        )
        gh.events[19 + n] = [event("ready_for_review", ago(hours=1 + 0.5 * scale))]
        gh.comments[n] = [
            OWNER | {"body": "Claimed: branch x", "created_at": ago(hours=1 + 2.5 * scale)}
        ]
    calls: list[str] = []

    def flaky(path: str, *args: str) -> Any:
        if refused in path:
            calls.append(path)
            if always or len(calls) == 1:
                raise orc.GhError(1, ["gh", "api", path], "", "gh: Forbidden (HTTP 403)")
        return gh(path, *args)

    data = retro.collect(flaky, NOW, root=tmp_path)
    complete = {"in_review": 120, "ci_merge": 60, "to_pr": 120}
    got = {key: data["numbers"][key] for key in complete}
    assert got == (missing if always else complete)
    assert data["numbers"]["merged"] == 2
    assert data["unread_pulls"] == (1 if always else 0)
    says = "1 merged PR(s) could not be read in full, so they are missing from one or more"
    assert (says in retro.render(data)) == always


@pytest.mark.parametrize(
    ("until", "start"),
    [  # a number is hours ago: the time itself would be in the test's id, and differ per worker
        (12.5, 12.5),  # where the last numbers stopped
        (40, 12),  # not believable: when the issue was opened
        (1, 12),
        ("soon", 12),
        (None, 12),
    ],
    # Fixed ids: one made from the time differs between xdist's workers, which then run nothing.
    ids=["the last numbers", "too old", "after the issue", "unreadable", "none"],
)
def test_the_period_starts_where_the_last_numbers_stopped(until: Any, start: float) -> None:
    if isinstance(until, int | float):
        until = ago(hours=until)
    body = f"<!-- tik-retro-data {json.dumps({'until': until})} -->"
    last = issue(50, "retro", created=ago(hours=12), body=body)
    assert retro.period_start([last], NOW) == NOW - timedelta(hours=start)


@pytest.mark.parametrize("body", [None, "", "<!-- tik-retro-data {broken} -->"])
def test_a_last_retro_without_readable_numbers(body: str | None) -> None:
    assert retro.last_numbers([{"body": body}]) == {}
    assert retro.last_numbers([]) == {}


# --- Posting --------------------------------------------------------------------------------

BLOCK = """<!-- tik-question -->
**Question:** Which of these?

- **a.** All of them
- **b.** None

**Recommendation:** a, because it is cheap."""


def proposal(n: int, needs: str = "yes, because it costs money", **changed: str) -> str:
    """A proposal; `changed` replaces a field (`done_when`, ...), or leaves it out when empty."""
    fields = {
        "change": "in `scripts/dashboard.py`, show less.",
        "evidence": "#5 took long; the `review-pr` skill was fine.",
        "should_move": "review time, from 15 to 10 minutes.",
        "needs_the_maintainer": needs,
        "done_when": "The page is shorter:\n  - a test covers it.",
        "touches": "`scripts/dashboard.py`, `backend/tests/test_dashboard.py`",
    } | changed
    said = [f"- **{k.capitalize().replace('_', ' ')}:** {v}" for k, v in fields.items() if v]
    return f"### Proposal {n}: shorter briefs {n}\n\n" + "\n".join(said) + "\n\n"


INTRO = "## What stands out\n\nReviews got slower.\n\n"
NO = "no, because only the page changes"
TEXT = f"{INTRO}{proposal(1)}{BLOCK}\n"
QUIET = f"{INTRO}{proposal(1, NO)}{proposal(2, NO)}"


@pytest.fixture
def saved(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Iterator[Path]:
    path = tmp_path / "numbers.json"
    retro.show_numbers(FakeGh(), saved=path, now=NOW, root=tmp_path)
    assert "| Number | Now |" in capsys.readouterr().out
    yield path


def test_post_opens_one_issue_with_its_question_as_a_comment(saved: Path) -> None:
    gh = FakeGh()
    assert retro.post(TEXT, gh, saved, others=(), now=NOW) == 0
    (path, sent), (where, comment) = gh.writes
    assert path == f"{R}/issues"
    assert sent["labels[]"] == ["retro", "needs-maintainer"]
    assert "Reviews got slower." in sent["body"]
    assert "tik-question" not in sent["body"]
    assert retro.DATA.search(sent["body"])
    assert where == f"{R}/issues/900/comments"
    # `just questions` and the progress page find it.
    question = orc.latest_question([comment])
    assert question.recommended == "a"
    assert len(question.options) == 2
    # It is open now: a second post does nothing, whatever its text.
    assert retro.post(TEXT, gh, saved, others=(), now=NOW) == 0
    assert retro.post(QUIET, gh, saved, others=(), now=NOW) == 1
    assert len(gh.writes) == 2


def test_a_question_that_failed_to_post_is_posted_on_the_same_issue(saved: Path) -> None:
    gh = FakeGh()
    gh.fail.add(f"{R}/issues/900/comments")
    assert retro.post(TEXT, gh, saved, others=(), now=NOW) == 1
    gh.fail.clear()
    assert retro.post(TEXT, gh, saved, others=(), now=NOW) == 0
    assert [path for path, _ in gh.writes] == [f"{R}/issues", f"{R}/issues/900/comments"]


def test_post_needs_fresh_numbers(saved: Path, tmp_path: Path) -> None:
    gh = FakeGh()
    assert retro.post(TEXT, gh, tmp_path / "none.json", others=(), now=NOW) == 1
    assert retro.post(TEXT, gh, saved, others=(), now=NOW + timedelta(hours=4)) == 1
    assert gh.writes == []


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (TEXT.replace(BLOCK, ""), "no question block"),
        (TEXT.replace("- **b.** None\n", ""), "no question block"),
        (TEXT.replace("a, because", "All, because"), "recommendation"),
        (proposal(2) + proposal(3) + proposal(4) + TEXT, "4 proposals"),
        (proposal(1) + TEXT, "each with its own number"),
        (TEXT.replace("### Proposal 1:", "## Proposal 1:"), "heading"),
        (TEXT + proposal(2, NO), "above the question"),
        (INTRO + proposal(1, "") + BLOCK, "lacks Needs the maintainer"),
        (INTRO + proposal(1, "") + "\n", "lacks Needs the maintainer"),
        (INTRO + proposal(1, "perhaps, who knows") + BLOCK, "takes yes or no"),
        (INTRO + proposal(1, "no") + BLOCK, "takes yes or no"),
        (INTRO + proposal(1, f"{NO}\n- **Needs the maintainer:** yes, x"), "twice"),
        (INTRO + proposal(1, evidence="") + BLOCK, "lacks Evidence"),
        (INTRO + proposal(1, NO, touches=""), "lacks Touches"),
        (INTRO + proposal(1, NO, done_when=""), "lacks Done when"),
        (QUIET.replace("shorter briefs 1", "x" * 121), "a name of at most 120"),
        (INTRO + proposal(1, NO, touches="the page"), "only backticked paths"),
        (INTRO + proposal(1, NO, touches="`scripts/*`"), "only backticked paths"),
        (INTRO + proposal(1, NO, touches="`docs/../x.py`"), "only backticked paths"),
        (INTRO + proposal(1, NO, touches="`backend/tests/`"), "too wide a folder"),
        (INTRO + proposal(1, NO) + "<!-- tik-retro-proposal 1.1 -->", "only scripts write"),
        (INTRO + proposal(1, "no idea, ask them") + BLOCK, "takes yes or no"),
        (INTRO + proposal(1, NO, touches="`ci.yml`"), "not a path from the repository's root"),
        (INTRO + proposal(1, NO, depends_on="after #5 would be nicer"), "`## Depends on` has text"),
        (QUIET.replace("- **Change:**", "Also this.\n- **Change:**"), "before its first field"),
        # Nothing is lost silently: a proposal under another heading, or cut off by one.
        (QUIET.replace("### Proposal 2:", "### 2."), "no heading"),
        (QUIET.replace("### Proposal 2:", "### Second proposal:"), "no heading"),
        (INTRO + proposal(1, NO).replace("### Proposal 1:", "### First proposal:"), "outside one"),
        (INTRO + proposal(1, NO).replace("### Proposal 1:", "### 1."), "field outside one"),
        (INTRO + proposal(1, NO).replace("### Proposal 1:", "**Proposal 1:**"), "field outside"),
        (INTRO + "### 1. x\n\n**Change**: y\n\nNeeds the maintainer: yes, z\n", "field outside"),
        (INTRO + proposal(1, NO, touches="`docs/x.md`\n```\n# a comment\n```"), "no heading"),
        (QUIET + BLOCK, "though no proposal needs"),
        (INTRO + BLOCK, "though no proposal needs"),
        (QUIET + proposal(3), "no question block"),
        ("See acme/elsewhere#4.\n" + TEXT, "another repository"),
        ("See https://github.com/acme/elsewhere/pull/4.\n" + TEXT, "another repository"),
        ("As tik-neighbour does.\n" + TEXT, "another repository"),
        ("In /Users/someone/tik.\n" + TEXT, "a path on this machine"),
        ("In ~/notes.\n" + TEXT, "a path on this machine"),
        ("<!-- tik-answer -->\n" + TEXT, "a marker only scripts write"),
        ('<!-- tik-retro-data {"merged": 1} -->\n' + TEXT, "a marker only scripts write"),
    ],
)
def test_post_refuses(
    text: str, reason: str, saved: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh()
    assert retro.post(text, gh, saved, others={"tik-neighbour"}, now=NOW) == 1
    assert reason in capsys.readouterr().out
    assert gh.writes == []


@pytest.mark.parametrize(
    ("changed", "named"),
    [
        ({"touches": "`.agents/skills/review-pr/SKILL.md`"}, ".agents/skills/review-pr"),
        ({"touches": "`.github/workflows/ci.yml`"}, ".github"),
        ({"touches": "`./AGENTS.md`"}, "AGENTS.md"),
        ({"touches": "`.agents/skills/`"}, ".agents/skills/review-pr"),  # a folder that holds one
        ({"touches": "`scripts`"}, "scripts/check_privacy.py"),
        ({"touches": "`backend/src/tik/api/deps.py`"}, "backend/src"),
        ({"touches": "`scripts/retro.py`"}, "scripts/retro.py"),
        ({"change": "shorten the `review-pr` skill."}, ".agents/skills/review-pr"),
        ({"change": "one rule less in agents.md."}, "AGENTS.md"),
        ({"done_when": "`.github/workflows/ci.yml` runs less."}, ".github"),
        ({"should_move": "the size of AGENTS.md."}, "AGENTS.md"),
        ({"needs": "no, because it only drops a line of AGENTS.md"}, "AGENTS.md"),
        ({"change": "shorten the review-pr skill."}, ".agents/skills/review-pr"),
        ({"change": "shorten review-pr/SKILL.md."}, ".agents/skills/review-pr"),
        ({"change": "shorten the `retro` skill."}, ".agents/skills/retro"),
        ({"change": "skip e2e in ci.yml."}, ".github"),
        ({"change": "a new workflows/x.yml."}, ".github"),
        ({"change": "less in check_privacy.py."}, "scripts/check_privacy.py"),
        ({"touches": "`backend//src/tik/cli.py`"}, "backend/src"),
        ({"touches": "`scripts/unstick.py`"}, "scripts/unstick.py"),
    ],
)
def test_a_guarded_file_needs_the_maintainer(changed: dict[str, str], named: str) -> None:
    no = {"needs": NO} | changed
    [reason, *_] = retro.refuse(INTRO + proposal(1, **no), "acme/tik", ())
    assert f"`{named}`" in reason
    assert "not needing the maintainer" in reason
    yes = changed | {"needs": "yes, because of that file"}
    assert retro.refuse(INTRO + proposal(1, **yes) + BLOCK, "acme/tik", ()) == []


def test_ordinary_texts_are_not_refused() -> None:
    text = (
        "## What happened to the last retro's proposal\n\n- **Change 1** (#540): it moved.\n"
        "- **Evidence** is thin.\n\n"
    )
    new_skill = proposal(1, NO, touches="`.agents/skills/new-skill/SKILL.md`")
    assert retro.refuse(text + new_skill, "acme/tik", ()) == []


@pytest.mark.parametrize(
    "line",
    [
        "- **Depends on** #5",
        "- **Depends on**: #5",
        "- __Depends on:__ #5",
        "1. **Depends on:** #5",
        "  - **Depends on:** #5",
        "- *Depends on* #5",
        "- Depends on: #5",
        "- Depends on #5",
        "- Depends on **#5**",
        "- Depends on issue #5",
        "- `Depends on:` #5",
        "- **Depends on —** #5",
        "- [ ] **Depends on:** #5",
        "• **Depends on:** #5",
        "**Depends on.** #5",
        "#### Depends on\n\n#5",
    ],
)
@pytest.mark.parametrize("last", [True, False])
def test_a_miswritten_field_is_not_taken_for_text_of_the_one_above(line: str, last: bool) -> None:
    text = INTRO + proposal(1, NO)
    at = len(text.rstrip()) if last else text.index("\n- **Evidence:**")
    # After Touches it also breaks that field's own rule.
    [reason, *_] = retro.refuse(f"{text[:at]}\n{line}{text[at:]}", "acme/tik", ())
    assert "not written as `- **Change:** ...`: Depends on" in reason


@pytest.mark.parametrize(
    "form",
    [
        "- **{}** ",
        "1. **{}:** ",
        "2) **{}** ",
        "- __{}:__ ",
        "- __{}__ ",
        "- **{}**: ",
        "- *{}* ",
        "- {}: ",
        "#### {}\n\n",
    ],
)
@pytest.mark.parametrize("needs", [NO, "yes, because it costs money"])
def test_a_proposal_with_nothing_written_right_is_not_lost(form: str, needs: str) -> None:
    text = proposal(1, needs).replace("### Proposal 1:", "### First proposal:")
    text = retro.FIELD.sub(lambda m: form.format(m[1]).rstrip(" "), text)
    assert retro.proposals(INTRO + text) == []
    [reason] = retro.refuse(INTRO + text, "acme/tik", ())
    assert "field outside one" in reason
    assert "Needs the maintainer" in reason


@pytest.mark.parametrize("said", ["**Needs the maintainer** yes", "Needs the maintainer - yes"])
def test_a_need_for_the_maintainer_is_never_lost(said: str) -> None:
    [reason] = retro.refuse(f"{INTRO}### 1. x\n\n- {said}, z\n", "acme/tik", ())
    assert "field outside one" in reason


@pytest.mark.parametrize(
    "said",
    [
        "- **Change 1** (#5): it moved.\n- **Change 2** (#6): it didn't.",
        "- **Change** 1 (#5): it moved.\n- **Change** 2 (#6): it didn't.",
        "Changes: two.\nNothing here\nneeds the maintainer.",
        "The rest\ndepends on whether\nevidence grows.",
    ],
)
def test_prose_that_starts_with_a_fields_name_is_accepted(said: str) -> None:
    text = f"## The last retro's changes\n\n{said}\n\n"
    assert retro.refuse(text, "acme/tik", ()) == []
    assert retro.refuse(text + proposal(1, NO), "acme/tik", ()) == []


def test_a_long_line_of_marks_takes_no_time() -> None:
    started = time.process_time()
    retro.miswritten("*" * 50_000 + "\n" + "_" * 50_000)
    assert time.process_time() - started < 5  # it took minutes when it was quadratic


def test_files_that_hold_other_things_too_are_not_guarded() -> None:
    touches = "`.agents/skills/ship-pr/SKILL.md`, `scripts/orchestrate.py` and `docs/plan/`."
    assert retro.refuse(INTRO + proposal(1, NO, touches=touches), "acme/tik", ()) == []
    assert all((SCRIPTS.parent / item).exists() or "local" in item for item in retro.GUARDED)


def filed(gh: FakeGh) -> list[dict[str, Any]]:
    return [
        sent
        for path, sent in gh.writes
        if path == f"{R}/issues" and "retro" not in sent["labels[]"]
    ]


def test_a_retro_with_no_question_files_its_issues_and_is_closed(
    saved: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh()
    assert retro.post(QUIET, gh, saved, others=(), now=NOW) == 0
    assert "posted #900, and closed it" in capsys.readouterr().out
    first, second = filed(gh)
    assert first["labels[]"] == second["labels[]"] == ["ready", "enhancement"]
    assert first["title"] == "Shorter briefs 1"
    # A worker can start on it, and knows where it came from.
    made = orc.Issue.from_api(gh.issues[1])
    assert orc.check(made) == []
    assert made.touches == {"scripts/dashboard.py", "backend/tests/test_dashboard.py"}
    assert orc.section(made.body, "Done when").startswith("The page is shorter:\n  - a test")
    assert "Proposal 1 of the retro #900" in made.body
    assert "only the page changes" in made.body
    # The retro names them, asks nothing and is closed without the label.
    [comment] = gh.comments[900]
    assert "- Proposal 1: #901\n- Proposal 2: #902" in comment["body"]
    assert orc.latest_question([comment]) is None
    assert gh.issues[0]["state"] == "closed"
    assert gh.issues[0]["labels"] == [{"name": "retro"}]
    assert "Once answered" not in gh.issues[0]["body"]


def test_the_next_retro_finds_one_that_was_closed_at_once(saved: Path, tmp_path: Path) -> None:
    gh = FakeGh()
    assert retro.post(QUIET, gh, saved, others=(), now=NOW) == 0
    due, why = orc.retro_due(gh, NOW)
    assert (due, "since #900" in why) == (False, True)
    data = retro.collect(gh, NOW + timedelta(hours=1), root=tmp_path)
    assert data["last_number"] == 900
    assert "merged" in data["last"]


def test_a_proposal_can_wait_for_another_issue(saved: Path) -> None:
    gh = FakeGh()
    text = INTRO + proposal(1, NO, depends_on="#5")
    assert retro.post(text, gh, saved, others=(), now=NOW) == 0
    assert orc.Issue.from_api(gh.issues[1]).depends_on == [5]


def test_no_proposal_closes_the_retro(saved: Path) -> None:
    gh = FakeGh()
    assert retro.post(INTRO, gh, saved, others=(), now=NOW) == 0
    assert filed(gh) == []
    assert gh.issues[0]["state"] == "closed"


def test_only_the_proposals_that_need_the_maintainer_wait(saved: Path) -> None:
    gh = FakeGh()
    text = f"{INTRO}{proposal(1, NO)}{proposal(2)}{BLOCK}"
    assert retro.post(text, gh, saved, others=(), now=NOW) == 0
    assert [sent["title"] for sent in filed(gh)] == ["Shorter briefs 1"]
    [comment] = gh.comments[900]
    assert "Proposal 1: #901" in comment["body"]
    assert "Proposal 2: #" not in comment["body"]
    question = orc.latest_question([comment])
    assert (question.text, question.recommended) == ("Which of these?", "a")
    assert gh.issues[0]["state"] == "open"
    assert {"name": "needs-maintainer"} in gh.issues[0]["labels"]


@pytest.mark.parametrize("broken", ["second issue", "comment", "close"])
def test_a_post_cut_short_is_finished_without_opening_anything_twice(
    broken: str, saved: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh()

    def flaky(path: str, *args: str) -> Any:
        stop = {
            "second issue": path == f"{R}/issues" and len(gh.issues) == 2,
            "comment": bool(args) and path.endswith("/comments"),
            "close": "PATCH" in args,
        }
        if stop[broken]:
            raise orc.GhError(1, ["gh", "api", path], "", "HTTP 502")
        return gh(path, *args)

    assert retro.post(QUIET, flaky, saved, others=(), now=NOW) == 1
    assert "post the same text again" in capsys.readouterr().out
    assert {"name": "needs-maintainer"} in gh.issues[0]["labels"]  # not forgotten if it ends here
    other = QUIET.replace("Reviews got slower", "Something else")
    assert retro.post(other, gh, saved, others=(), now=NOW) == 1
    assert "another text" in capsys.readouterr().out
    assert retro.post(QUIET, gh, saved, others=(), now=NOW) == 0
    assert [i["number"] for i in gh.issues] == [900, 901, 902]
    assert len(gh.comments[900]) == 1
    assert "- Proposal 1: #901\n- Proposal 2: #902" in gh.comments[900][0]["body"]
    assert gh.issues[0]["state"] == "closed"


@pytest.mark.parametrize("lost", ["retro", "issue", "comment", "close"])
@pytest.mark.parametrize("mixed", [False, True])
def test_a_lost_reply_opens_nothing_twice(lost: str, mixed: bool, saved: Path) -> None:
    """GitHub did what was asked, but the answer never came."""
    gh = FakeGh()
    text = f"{INTRO}{proposal(1, NO)}{proposal(2)}{BLOCK}" if mixed else QUIET

    def flaky(path: str, *args: str) -> Any:
        before = len(gh.issues)
        made = gh(path, *args)
        done = {
            "retro": before == 0 and len(gh.issues) == 1,
            "issue": before == 1 and len(gh.issues) == 2,
            "comment": bool(args) and path.endswith("/comments"),
            "close": "PATCH" in args,
        }
        if done[lost]:
            raise orc.GhError(1, ["gh", "api", path], "", "HTTP 502")
        return made

    first = 0 if mixed and lost == "close" else 1  # a retro that asks isn't closed
    if lost == "retro":
        with pytest.raises(orc.GhError):
            retro.post(text, flaky, saved, others=(), now=NOW)
    else:
        assert retro.post(text, flaky, saved, others=(), now=NOW) == first
    assert retro.post(text, gh, saved, others=(), now=NOW) == 0
    assert [i["number"] for i in gh.issues] == ([900, 901] if mixed else [900, 901, 902])
    assert len(gh.comments[900]) == 1
    assert gh.issues[0]["state"] == ("open" if mixed else "closed")


def test_the_same_text_much_later_is_another_retro(saved: Path, tmp_path: Path) -> None:
    gh = FakeGh()
    assert retro.post(QUIET, gh, saved, others=(), now=NOW) == 0
    later = NOW + timedelta(hours=4)
    retro.show_numbers(FakeGh(), saved=saved, now=later, root=tmp_path)
    assert retro.post(QUIET, gh, saved, others=(), now=later) == 0
    assert gh.issues[3]["labels"] == [{"name": "retro"}]


def test_naming_this_repository_is_fine() -> None:
    text = "acme/tik#3, https://github.com/acme/tik/pull/4, #5, https://github.com/acme/tik.\n"
    text += TEXT
    assert retro.refuse(text, "acme/tik", {"tik-neighbour"}) == []


def test_neighbours_are_other_repositories_not_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(cwd: Path, *argv: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        orc.subprocess.run(["git", "-C", str(cwd), *identity, *argv], check=True)

    main = tmp_path / "tik"
    for repo in (main, tmp_path / "tik-neighbour"):
        repo.mkdir()
        git(repo, "init", "-q")
    git(main, "commit", "-q", "--allow-empty", "-m", "x")
    git(main, "worktree", "add", "-q", "-b", "issue-1", str(tmp_path / "tik-issue-1"))
    (tmp_path / "tik-notes").mkdir()
    monkeypatch.setattr(orc, "REPO", tmp_path / "tik-issue-1")
    assert retro.neighbours() == {"tik-neighbour"}


def test_the_command_line(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(retro, "show_numbers", lambda days: seen.append(days) or 0)
    monkeypatch.setattr(retro, "show_session", lambda n: seen.append(n) or 0)
    monkeypatch.setattr(retro, "post", lambda text: seen.append(text) or 0)
    monkeypatch.setattr(sys, "stdin", argparse.Namespace(read=lambda: "text"))
    for argv in (["numbers", "--days", "2"], ["session", "5"], ["post"]):
        assert retro.main(argv) == 0
    assert seen == [2, 5, "text"]


def test_the_skill_shows_a_text_that_post_takes() -> None:
    skill = (SCRIPTS.parent / ".agents" / "skills" / "retro" / "SKILL.md").read_text()
    example = re.search(r"post <<'EOF'\n(.*?)\nEOF", skill, re.DOTALL)
    assert example is not None
    assert retro.refuse(example[1], "acme/tik", ()) == []
    assert [p.waits for p in retro.proposals(example[1])] == [False, True]
