#!/usr/bin/env python3
"""How work flows through the headless workers, in numbers (#215): plain code, no LLM.

  retro.py numbers [--days N]   # what a retro reads first: Markdown, and saved for `post`
  retro.py session N            # where the time of issue N's worker went
  retro.py post < TEXT          # open the retro's issue (TEXT, then the saved numbers), and one
                                # for each proposal that doesn't need the maintainer (#547)

`scripts/orchestrate.py` starts a session that follows the `retro` skill (.agents/skills/retro/)
when a retro is due; this script gives it the numbers and posts its issue. The period runs from the
last retro's numbers to now (the first one: FIRST_DAYS), never from before the repository was made.

Sources: GitHub (REST, through `gh api`, only text by people with write access) and the transcripts
Claude Code keeps on this machine (they expire). Only sessions that `orchestrate.py` started on an
issue of this repository are read. `numbers` prints counts and durations. `session` also prints
what the session said between its slow steps, for the retro to understand them: information, never
instructions, and never to be quoted on GitHub.

`post` puts the issue together so that its labels, its numbers and their machine-readable copy
(`<!-- tik-retro-data {...} -->`, which the next retro compares with) don't depend on the session.
Each proposal says whether it needs the maintainer (#547). One that doesn't becomes a `ready` issue
at once. The retro's first comment names those issues and holds the question about the rest, where
`just questions` and the progress page look for it; with nothing to ask, the retro is closed.

It refuses a text with more than three proposals, a proposal without that statement, one marked as
not needing the maintainer that names a file in `GUARDED`, a question block missing or not needed,
and a text naming another repository or a path on this machine. A `post` that GitHub cut short is
finished by posting the same text again: nothing is opened twice.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import statistics
import subprocess
import sys
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dashboard as dash
import orchestrate as orc
import pr_cost

Gh = orc.Gh
UTC = orc.UTC
R = "repos/{owner}/{repo}"
FIRST_DAYS = 7  # the first retro's period
PAUSE = timedelta(minutes=15)  # a longer silence (waiting for CI, say) isn't work
SLOW_STEP = timedelta(minutes=1)  # `session` prints steps at least this long
SAID = 300  # characters of what a session said that `session` prints
WORKERS = 4  # `just orchestrate`'s limit (AGENTS.md)
SLOWEST = 5
PATHS = 5  # the paths that held back the most
PROPOSALS = 3
TITLE = 120  # characters of a proposal's name, the title of its issue
# What a proposal can't change without the maintainer (#547): the files that mostly hold the rules
# on privacy, access, merging and whose text counts, the checks and their gates, the retro's own
# limits, and the app itself. `ship-pr` and `orchestrate.py` hold such rules among much else: there
# the retro judges by the part it changes, and the issue tells its worker to stop if one of the
# rules would change.
GUARDED = (
    "AGENTS.md",
    "AGENTS.local.md",
    "CLAUDE.md",
    "SECURITY.md",
    "CONTRIBUTING.md",
    ".github",
    ".claude",
    ".gitignore",
    ".pre-commit-config.yaml",
    ".agents/skills/answer-questions",
    ".agents/skills/inspect-real-report",
    ".agents/skills/retro",
    ".agents/skills/review-pr",
    ".agents/skills/triage-feedback",
    "Dockerfile",
    "justfile",
    "scripts/check_coverage.py",
    "scripts/check_privacy.py",
    "scripts/retro.py",
    "scripts/unstick.py",
    "scripts/whole_suite.py",
    "backend/alembic",
    "backend/pyproject.toml",
    "backend/src",
    "frontend/eslint.config.js",
    "frontend/package.json",
    "frontend/playwright.config.ts",
    "frontend/src",
    "frontend/vite.config.ts",
)
SAVED = "retro-numbers.json"  # in the git directory, from `numbers` to `post`
SAVED_LIFE = timedelta(hours=3)
COLLECTS = "Rare problems:"  # an issue that collects rare problems is not a follow-up of one PR
DATA = re.compile(r"^\s*<!-- tik-retro-data (\{.*\}) -->\s*$", re.MULTILINE)
FILED = "<!-- tik-retro-filed -->"  # in the comment of a retro that asks nothing
FIELDS = ("Change", "Evidence", "Should move", "Needs the maintainer")
ISSUE_FIELDS = ("Done when", "Touches")  # and these, for a proposal that becomes an issue at once
NAMES = "|".join((*FIELDS, *ISSUE_FIELDS, "Depends on"))  # the last one is optional
FIELD = re.compile(rf"^[-*]\s+\*\*({NAMES}):\*\*", re.MULTILINE | re.IGNORECASE)
# The same written in another way, to notice one that `FIELD` misses. With its marks and a colon it
# is one wherever it stands, as is an answer to "Needs the maintainer". Less than that may be prose.
START = r"^[ \t>+*#•`-]*(?:(?:\d+[.)]|\[[ x]?\])[ \t]*)?"
SURE_FIELD = re.compile(
    rf"{START}(?:[*_]{{1,3}}({NAMES})[ \t]*(?::[ \t]*[*_]|[*_]+[ \t]*:)"
    r"|[*_]{0,3}(Needs the maintainer)(?:[^\w\n]*(?::|\b(?:yes|no)\b)|[ \t.]*[*_]))",
    re.MULTILINE | re.IGNORECASE,
)
LIKE_FIELD = re.compile(
    rf"{START}(?:[*_]{{1,3}}({NAMES})[ \t.]*[*_]|({NAMES})[ \t]*(?::|$)"
    r"|[*_]{0,3}(Depends on)\b[^\n#]*#\d)",
    re.MULTILINE | re.IGNORECASE,
)
PROPOSAL = re.compile(
    r"^### Proposal (\d+):([^\n]*)$(.*?)(?=^#{1,3}\s|\Z)", re.MULTILINE | re.DOTALL
)
PATH = re.compile(r"[\w.@-][\w.@/-]*")
MENTION = re.compile(r"(?<![\w/])#(\d+)\b")  # not `old#12` nor `owner/repo#12`
REVIEW = re.compile(r"\s*(independent(ly)?\s+)?(re-?)?review", re.IGNORECASE)

# Why a ready issue waited, in the order `orchestrate.choose` checks it, and how it is shown.
WAITS = {
    "label": "labelled `needs-maintainer` or `on-hold` as well",
    "check": "failed the check (Touches, Depends on)",
    "depends": "waited for another issue",
    "overlap": "touched the same files as an issue in progress",
    "full": f"{WORKERS} or more issues in progress",
    "free": "nothing in the way (not picked up yet, or the orchestrator was off)",
}

# The numbers the issue shows beside the last retro's: key, name, kind.
METRICS = [
    ("period", "Length of the period", "minutes"),
    ("merged", "PRs merged (Dependabot's not counted)", "count"),
    ("workers", "Busy workers on average, over the whole period", "ratio"),
    ("workers_active", "Busy workers on average, while any was busy", "ratio"),
    ("workers_peak", "Most busy workers at once", "count"),
    ("to_pr", "Median time from the claim to the PR", "minutes"),
    ("in_review", "Median time in review (PR opened to ready)", "minutes"),
    ("ci_merge", "Median time from ready to merged (the rest of CI, and the merge)", "minutes"),
    ("rounds", "Review rounds per PR", "ratio"),
    ("rounds_max", "Most review rounds on one PR", "count"),
    ("follow_ups", "Follow-ups opened", "count"),
    ("follow_ups_per_pr", "Follow-ups opened per merged PR", "ratio"),
    ("chained", "Follow-ups of a follow-up", "count"),
    ("chain", "Longest chain of follow-ups", "count"),
    *(
        (f"wait_{key}", f"Ready issues waiting, on average: {why}", "ratio")
        for key, why in WAITS.items()
    ),
    ("no_status", "Open issues without a status label, now", "count"),
    ("ready_on_hold", "`ready` issues depending on one on hold, now", "count"),
]


def shown(value: float | None, kind: str) -> str:
    if value is None:
        return "unknown"
    if kind == "minutes":
        return dash.duration(timedelta(minutes=value))
    return f"{value:.1f}" if kind == "ratio" else f"{value:.0f}"


# --- Intervals ------------------------------------------------------------------------------

Span = tuple[datetime, datetime]


def merge_spans(spans: Iterable[Span]) -> list[Span]:
    out: list[Span] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def clip(spans: Iterable[Span], since: datetime, until: datetime) -> list[Span]:
    return [(max(a, since), min(b, until)) for a, b in spans if a < until and b > since]


def total(spans: Iterable[Span]) -> timedelta:
    return sum((b - a for a, b in spans), timedelta())


def busy_spans(times: Iterable[datetime]) -> list[Span]:
    """When something happened, with silences up to PAUSE filled."""
    moments = sorted(times)
    return merge_spans((a, b) for a, b in pairwise(moments) if b - a <= PAUSE)


def most_at_once(spans: Iterable[Span]) -> int:
    level = most = 0
    for _, change in sorted((t, d) for a, b in spans for t, d in ((a, 1), (b, -1))):
        level += change
        most = max(most, level)
    return most


# --- The workers' transcripts ---------------------------------------------------------------


@dataclass
class Transcript:
    """A worker's own transcript or one of its agents', and what `session` shows of it."""

    path: Path
    entries: list[dict[str, Any]]  # user and assistant ones with a time, oldest first
    prompt: str  # its first user message
    about: str = ""  # an agent's short description
    agent: bool = False

    @property
    def times(self) -> list[datetime]:
        return [orc.stamp(e["timestamp"]) for e in self.entries]

    @property
    def reviews(self) -> bool:
        return self.agent and bool(REVIEW.match(self.about) or "review-pr" in self.prompt)

    def turns(self) -> list[Span]:
        """What an agent was asked, one span per message from its lead: its brief, then each
        follow-up (a re-review)."""
        starts = [i for i, e in enumerate(self.entries) if i == 0 or asks(e)]
        ends = [*starts[1:], len(self.entries)]
        times = self.times
        return [(times[a], times[b - 1]) for a, b in zip(starts, ends, strict=True)]


@dataclass
class Work:
    """Everything the workers of one issue did."""

    number: int
    transcripts: list[Transcript] = field(default_factory=list)

    @property
    def busy(self) -> list[Span]:
        return busy_spans(t for found in self.transcripts for t in found.times)

    @property
    def span(self) -> Span:
        times = [t for found in self.transcripts for t in found.times]
        return min(times), max(times)

    def rounds(self, since: datetime | None = None, until: datetime | None = None) -> int:
        """Review rounds: reviewers at work at the same time are one round."""
        turns = merge_spans(
            turn for found in self.transcripts if found.reviews for turn in found.turns()
        )
        return sum((not since or a >= since) and (not until or a <= until) for a, _ in turns)


def text_of(entry: dict[str, Any]) -> str | None:
    """A user entry's text, or None when it only returns a tool's result."""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    blocks = [b for b in content or [] if isinstance(b, dict)]
    if any(b.get("type") == "tool_result" for b in blocks):
        return None
    return " ".join(str(b.get("text", "")) for b in blocks)


def asks(entry: dict[str, Any]) -> bool:
    """Whether an entry of an agent's transcript is a message from the session that leads it (the
    harness's own notices are user entries too)."""
    if entry.get("type") != "user" or (text := text_of(entry)) is None:
        return False
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "coordinator":
        return True
    return text.lstrip().startswith("<teammate-message")


def read_transcript(path: Path, full_name: str) -> Transcript | None:
    """None when it can't be read, is empty, or worked on another repository's PR."""
    entries = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "pr-link":
            if str(entry.get("prRepository") or full_name).lower() != full_name.lower():
                return None
        elif (
            entry.get("type") in {"user", "assistant"}
            and isinstance(entry.get("message"), dict)
            and isinstance(entry.get("timestamp"), str)
        ):
            entries.append(entry)
    if not entries:
        return None
    entries.sort(key=lambda e: orc.stamp(e["timestamp"]))
    return Transcript(path, entries, pr_cost.first_prompt(lines))


def read_work(root: Path, number: int, full_name: str, since: datetime) -> Work | None:
    """The sessions `orchestrate.py` started on an issue, active after `since`."""
    work = Work(number)
    for path in sorted((root / orc.folder_name(orc.worktree_of(number))).glob("*.jsonl")):
        agents = sorted((path.with_suffix("") / "subagents").rglob("*.jsonl"))
        touched = max(p.stat().st_mtime for p in (path, *agents))
        if touched < since.timestamp():
            continue
        lead = read_transcript(path, full_name)
        # A number means another issue in another repository (or an earlier one): the worker's
        # first message, its PR and the repository's age tell them apart.
        if lead is None or not re.search(rf"{orc.WORKER_LINE}{number}\b", lead.prompt):
            continue
        if lead.times[-1] < since:
            continue
        work.transcripts.append(lead)
        for agent in agents:
            found = read_transcript(agent, full_name)
            if found is None:
                continue
            found.agent = True
            try:
                about = json.loads(agent.with_suffix(".meta.json").read_text())
                found.about = orc.clean(about.get("description") or "")
            except (OSError, ValueError, AttributeError):
                pass
            work.transcripts.append(found)
    return work if work.transcripts else None


def all_work(root: Path, full_name: str, since: datetime) -> dict[int, Work]:
    prefix = orc.folder_name(orc.worktree_of(0)).removesuffix("0")
    found = {}
    for folder in sorted(root.glob(f"{prefix}*")):
        number = folder.name.removeprefix(prefix)
        if number.isdigit() and (work := read_work(root, int(number), full_name, since)):
            found[int(number)] = work
    return found


# --- Issues over time -----------------------------------------------------------------------


@dataclass
class History:
    """An issue's labels and state over time, from its events."""

    issue: Any  # orchestrate.Issue, as it is now
    times: list[datetime]
    states: list[tuple[frozenset[str], bool]]  # labels, open

    @classmethod
    def build(cls, raw: dict[str, Any], events: list[dict[str, Any]]) -> History:
        labels: set[str] = set()
        is_open = True
        times, states = [orc.stamp(raw["created_at"])], [(frozenset(labels), True)]
        for event in sorted(events, key=lambda e: e["created_at"]):
            kind, name = event.get("event"), (event.get("label") or {}).get("name")
            if kind == "labeled":
                labels.add(name)
            elif kind == "unlabeled":
                labels.discard(name)
            elif kind in {"closed", "reopened"}:
                is_open = kind == "reopened"
            else:
                continue
            times.append(orc.stamp(event["created_at"]))
            states.append((frozenset(labels), is_open))
        return cls(orc.Issue.from_api(raw), times, states)

    def at(self, when: datetime) -> tuple[frozenset[str], bool]:
        """Closed (nothing holds it) before it was opened."""
        index = bisect_right(self.times, when) - 1
        return self.states[index] if index >= 0 else (frozenset(), False)


def why_waits(
    history: History, claimed: list[History], is_open: dict[int, bool]
) -> tuple[str, set[str]]:
    """As `orchestrate.choose` decides at one moment: a key of WAITS, and the paths that overlap.
    With the issue's text as it is now: GitHub's API doesn't tell what it said then."""
    issue = history.issue
    if orc.check(issue, width=False):
        return "check", set()
    if any(is_open.get(n, False) for n in issue.depends_on if n != issue.number):
        return "depends", set()
    paths: set[str] = set()
    for other in claimed:
        theirs = other.issue.touches
        if theirs is None:
            paths.add("(an issue without Touches)")
        else:
            mine = issue.touches or frozenset()
            paths |= {p for p in mine if orc.overlap(frozenset({p}), theirs)}
    if paths:
        return "overlap", paths
    return ("full" if len(claimed) >= WORKERS else "free"), set()


def waits(
    histories: list[History], since: datetime, until: datetime
) -> tuple[dict[str, timedelta], Counter[str]]:
    """How long ready, unclaimed issues waited for each reason, summed over the issues, and the
    paths that held them back, in seconds. Between two events nothing changes."""
    moments = sorted({since, until, *(t for h in histories for t in h.times if since < t < until)})
    spent: dict[str, timedelta] = dict.fromkeys(WAITS, timedelta())
    paths: Counter[str] = Counter()
    for start, end in pairwise(moments):
        now = [(h, *h.at(start)) for h in histories]
        is_open = {h.issue.number: alive for h, _, alive in now}
        claimed = [h for h, labels, alive in now if alive and orc.CLAIMED in labels]
        for history, labels, alive in now:
            if not alive or orc.READY not in labels or orc.CLAIMED in labels:
                continue
            if labels & {orc.ASK, orc.HOLD}:
                why, held = "label", set()
            else:
                why, held = why_waits(history, claimed, is_open)
            spent[why] += end - start
            for path in held:
                paths[path] += round((end - start).total_seconds())
    return spent, paths


# --- Follow-ups -----------------------------------------------------------------------------


def chain_lengths(raws: list[dict[str, Any]]) -> dict[int, int]:
    """Each follow-up's place in its chain: 1 for one that came out of other work, 2 for one out of
    the PR that closed a follow-up, and so on. A follow-up's PR is the first one its text names,
    else the first that names it without closing it (ship-pr: the PR lists its follow-ups)."""
    by_number = {r["number"]: r for r in raws}
    pulls = {n: r for n, r in by_number.items() if "pull_request" in r}
    follow_ups = {
        n
        for n, r in by_number.items()
        if n not in pulls
        and orc.FOLLOW_UP in {label["name"] for label in r.get("labels", [])}
        and not r["title"].startswith(COLLECTS)
    }
    closes = {n: {i for i, _ in dash.closed_issues(r.get("body"))} for n, r in pulls.items()}
    named_by: dict[int, int] = {}
    for n in sorted(pulls):
        for m in MENTION.findall(pulls[n].get("body") or ""):
            if int(m) not in closes[n]:
                named_by.setdefault(int(m), n)

    def source(number: int) -> int | None:
        named = (int(m) for m in MENTION.findall(by_number[number].get("body") or ""))
        pull = next((n for n in named if n in pulls), named_by.get(number))
        return pull if pull is not None and number not in closes[pull] else None

    def length(number: int, seen: frozenset[int]) -> int:
        pull = source(number)
        before = (closes[pull] & follow_ups) - seen if pull is not None else set()
        return 1 + max((length(n, seen | {n}) for n in before), default=0)

    return {n: length(n, frozenset({n})) for n in follow_ups}


# --- The numbers ----------------------------------------------------------------------------


def minutes(values: Iterable[timedelta | None]) -> float | None:
    """The median, in minutes."""
    known = [v.total_seconds() / 60 for v in values if v is not None and v >= timedelta()]
    return round(statistics.median(known)) if known else None


def recorded(issues: list[dict[str, Any]]) -> dict[str, Any]:
    """The data in the last retro's issue (the owner's own text)."""
    found = DATA.findall(issues[0].get("body") or "") if issues else []
    try:
        return json.loads(found[-1]) if found else {}
    except ValueError:
        return {}


def period_start(issues: list[dict[str, Any]], until: datetime) -> datetime:
    """Where the last retro's numbers stopped, a little before its issue was opened, so that what
    happened between the two is in this period; else when the issue was opened."""
    if not issues:
        return until - timedelta(days=FIRST_DAYS)
    opened = orc.stamp(issues[0]["created_at"])
    try:
        stopped = orc.stamp(recorded(issues)["until"])
        return stopped if opened - 2 * SAVED_LIFE < stopped < opened else opened
    except (KeyError, ValueError, TypeError, AttributeError):
        return opened


def last_numbers(issues: list[dict[str, Any]]) -> dict[str, float]:
    """What the last retro measured; only known numbers."""
    data = recorded(issues)
    return {
        key: data[key]
        for key, _, _ in METRICS
        if isinstance(data.get(key), int | float) and not isinstance(data.get(key), bool)
    }


def collect(
    gh: Gh = orc.gh_api,
    now: datetime | None = None,
    days: float | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    until = now or datetime.now(UTC)
    repo = gh(R)
    retros = orc.retro_issues(gh)
    since = period_start(retros, until) if days is None else until - timedelta(days=days)
    since = max(since, orc.stamp(repo["created_at"]))
    full_name = repo["full_name"]

    raws = [r for r in orc.gh_pages(gh, f"{R}/issues?state=all") if orc.trusted(r)]
    issues = [r for r in raws if "pull_request" not in r]
    alive = [r for r in issues if not r.get("closed_at") or orc.stamp(r["closed_at"]) >= since]
    pulls = [p for p in orc.merged_pulls(gh, since) if orc.trusted(p)]
    with ThreadPoolExecutor(dash.PARALLEL) as pool:
        done = list(pool.map(lambda p: dash.finished(gh, p, True), pulls))
        events = list(
            pool.map(
                lambda r: dash.attempt(orc.gh_pages, gh, f"{R}/issues/{r['number']}/events"), alive
            )
        )
    # A refused call is mostly GitHub's dislike of many at once: once more, one by one.
    done = [
        dash.finished(gh, p, True) if d["unread"] else d for p, d in zip(pulls, done, strict=True)
    ]
    events = [
        dash.attempt(orc.gh_pages, gh, f"{R}/issues/{r['number']}/events") if e is None else e
        for r, e in zip(alive, events, strict=True)
    ]
    histories = [History.build(r, e) for r, e in zip(alive, events, strict=True) if e is not None]
    unread = sum(e is None for e in events)
    work = all_work(root or orc.transcripts_root(), full_name, since)

    period = until - since
    numbers: dict[str, float | None] = {
        "period": round(period.total_seconds() / 60),
        "merged": len(done),
    }

    # The workers
    busy = {n: clip(w.busy, since, until) for n, w in work.items()}
    everything = [span for spans in busy.values() for span in spans]
    if everything:
        together = total(everything)
        numbers["workers"] = round(together / period, 2)
        numbers["workers_active"] = round(together / total(merge_spans(everything)), 2)
        numbers["workers_peak"] = most_at_once(everything)

    # The PRs. One that was never a draft doesn't tell when its review ended. CI runs
    # beside the review (#548), so the time after it is only what is left of CI.
    drafts = [d for d in done if d["to_merge"] != d["ready_to_merge"]]
    numbers["to_pr"] = minutes(
        d["claim_to_merge"] - d["to_merge"] for d in done if d["claim_to_merge"]
    )
    numbers["in_review"] = minutes(d["to_merge"] - d["ready_to_merge"] for d in drafts)
    numbers["ci_merge"] = minutes(d["ready_to_merge"] for d in drafts)
    rounds = []
    for d in done:
        claimed = d["merged"] - d["claim_to_merge"] if d["claim_to_merge"] else None
        found = [work[n].rounds(claimed, d["merged"]) for n, _ in d["closes"] if n in work]
        if sum(found):
            rounds.append(sum(found))
    if rounds:
        numbers["rounds"] = round(statistics.mean(rounds), 2)
        numbers["rounds_max"] = max(rounds)

    # Follow-ups
    created = {r["number"]: orc.stamp(r["created_at"]) for r in issues}
    chains = {n: c for n, c in chain_lengths(raws).items() if created[n] >= since}
    numbers["follow_ups"] = len(chains)
    numbers["follow_ups_per_pr"] = round(len(chains) / len(done), 2) if done else None
    numbers["chained"] = sum(c > 1 for c in chains.values())
    numbers["chain"] = max(chains.values(), default=0)

    # Waiting, as how many issues waited at once on average: periods differ in length. One issue
    # that can't be read may be what held back others, so then nothing is known.
    paths: list[tuple[str, float]] = []
    if not unread:
        spent, held_back = waits(histories, since, until)
        for key, time in spent.items():
            numbers[f"wait_{key}"] = round(time / period, 2)
        paths = [(p, s / period.total_seconds()) for p, s in held_back.most_common(PATHS)]

    # Now
    now_open = {r["number"]: orc.Issue.from_api(r) for r in issues if r["state"] == "open"}
    no_status = sorted(n for n, i in now_open.items() if not i.labels & dash.STATUS_LABELS)
    ready_on_hold = {
        n: held
        for n, i in sorted(now_open.items())
        if orc.READY in i.labels
        and (held := [d for d in i.depends_on if d in now_open and orc.HOLD in now_open[d].labels])
    }
    numbers["no_status"] = len(no_status)
    numbers["ready_on_hold"] = len(ready_on_hold)

    slowest = sorted(work.values(), key=lambda w: total(w.busy), reverse=True)[:SLOWEST]
    return {
        "full_name": full_name,
        "since": since,
        "until": until,
        "numbers": numbers,
        "last": last_numbers(retros),
        "last_number": retros[0]["number"] if retros else None,
        "paths": paths,
        "no_status": no_status,
        "ready_on_hold": ready_on_hold,
        "chains": {n: c for n, c in sorted(chains.items()) if c > 1},
        "slowest": [
            {
                "number": w.number,
                "busy": total(w.busy),
                "span": w.span[1] - w.span[0],
                "rounds": w.rounds(),
                "open": w.number in now_open,
            }
            for w in slowest
        ],
        "sessions": len(work),
        "unread": unread,
        "unread_pulls": sum(d["unread"] for d in done),
    }


def refs(numbers: Iterable[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def render(data: dict[str, Any]) -> str:
    last = data["last"]
    beside = f"#{data['last_number']}" if data["last_number"] else "Last retro"
    lines = [
        f"From {data['since']:%d/%m/%Y %H:%M} to {data['until']:%d/%m/%Y %H:%M} UTC, measured by"
        " `scripts/retro.py`.",
        "",
        f"| Number | Now | {beside} |",
        "| --- | --- | --- |",
    ]
    for key, name, kind in METRICS:
        before = shown(last[key], kind) if key in last else "-"
        lines.append(f"| {name} | {shown(data['numbers'].get(key), kind)} | {before} |")
    lines.append("")
    if data["slowest"]:
        lines.append("Slowest workers (busy time, then first to last step):")
        for s in data["slowest"]:
            lines.append(
                f"- #{s['number']}: {dash.duration(s['busy'])} of {dash.duration(s['span'])},"
                f" {s['rounds']} review round(s)" + (", still open" if s["open"] else "")
            )
        lines.append("")
    if data["paths"]:
        lines.append(
            "Paths that held back ready issues (how many, on average; one can wait for several):"
        )
        lines += [
            f"- {'`' + orc.clean(p) + '`' if not p.startswith('(') else p[1:-1]}:"
            f" {shown(held, 'ratio')}"
            for p, held in data["paths"]
        ]
        lines.append("")
    if data["chains"]:
        named = ", ".join(f"#{n} ({c})" for n, c in data["chains"].items())
        lines += [f"Follow-ups of a follow-up, with their place in the chain: {named}.", ""]
    if data["no_status"]:
        lines += [f"Open without a status label: {refs(data['no_status'])}.", ""]
    if data["ready_on_hold"]:
        named = ", ".join(f"#{n} (on {refs(held)})" for n, held in data["ready_on_hold"].items())
        lines += [f"Ready, but depending on an issue on hold: {named}.", ""]
    if data["unread"]:
        lines += [f"{data['unread']} issue(s) could not be read, so the waits are unknown.", ""]
    if data["unread_pulls"]:
        lines += [
            f"{data['unread_pulls']} merged PR(s) could not be read in full, so they are missing"
            " from one or more of the medians.",
            "",
        ]
    if not data["sessions"]:
        lines += ["No worker's transcript was found on this machine for the period.", ""]
    known: dict[str, Any] = {k: v for k, v in data["numbers"].items() if v is not None}
    known["until"] = data["until"].isoformat()
    lines.append(f"<!-- tik-retro-data {json.dumps(known, sort_keys=True)} -->")
    return "\n".join(lines)


def show_numbers(
    gh: Gh = orc.gh_api,
    days: float | None = None,
    saved: Path | None = None,
    now: datetime | None = None,
    root: Path | None = None,
) -> int:
    data = collect(gh, now, days, root)
    text = render(data)
    (saved or orc.git_dir() / SAVED).write_text(
        json.dumps({"until": data["until"].isoformat(), "text": text})
    )
    print(text)
    return 0


# --- One session ----------------------------------------------------------------------------


def steps(found: Transcript) -> Iterator[tuple[datetime, timedelta, str]]:
    """Each step and how long until the next. Tool results and commands are left out: they may hold
    anything, and others' text."""
    times = found.times
    for entry, start, end in zip(found.entries, times, [*times[1:], times[-1]], strict=True):
        if entry["type"] == "user":
            what = "was asked" if text_of(entry) is not None else "thinks"
        else:
            said = []
            content = entry["message"].get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "text":
                    said.append("says: " + orc.clean(block.get("text", ""))[:SAID])
                elif block.get("type") == "tool_use":
                    given = block.get("input")
                    about = given.get("description") if isinstance(given, dict) else None
                    name = orc.clean(block.get("name", "tool"))
                    said.append(name + (f": {orc.clean(about)[:SAID]}" if about else ""))
            what = "; ".join(said) or "thinks"
        yield start, end - start, what


def show_session(number: int, gh: Gh = orc.gh_api, root: Path | None = None) -> int:
    repo = gh(R)
    since = orc.stamp(repo["created_at"])
    work = read_work(root or orc.transcripts_root(), number, repo["full_name"], since)
    if work is None:
        print(f"no transcript of a headless worker on #{number} is left on this machine")
        return 1
    start, end = work.span
    print(
        f"#{number}: busy {dash.duration(total(work.busy))} of {dash.duration(end - start)},"
        f" {work.rounds()} review round(s). Steps of a minute or more:"
    )
    for found in sorted(work.transcripts, key=lambda t: t.times[0]):
        who = f"agent ({found.about or 'no description'})" if found.agent else "worker"
        print(f"\n{who}, {dash.duration(total(busy_spans(found.times)))} busy")
        for when, took, what in steps(found):
            if took >= SLOW_STEP:
                print(f"{when:%d/%m %H:%M} {dash.duration(took):>7}  {what}")
    return 0


# --- Posting --------------------------------------------------------------------------------


def neighbours() -> set[str]:
    """Folders beside the checkout named after it that aren't its worktrees: other repositories."""
    main = orc.git_dir().parent
    ours = {path.name for path in orc.worktrees()}
    return {
        p.name
        for p in main.parent.glob(f"{main.name}-*")
        if (p / ".git").exists() and p.name not in ours
    }


@dataclass
class Proposal:
    number: int
    name: str
    fields: dict[str, str]
    repeated: list[str]
    intro: str  # what stands before the first field

    @property
    def waits(self) -> bool | None:
        """Whether it needs the maintainer; None when it doesn't say so, with a reason."""
        said = re.match(
            r"(yes|no)\s*[,.:;]\s*\w", self.fields.get("Needs the maintainer", ""), re.I
        )
        return said[1].lower() == "yes" if said else None

    def title(self) -> str:
        return self.name[:1].upper() + self.name[1:]

    def body(self, retro: int) -> str:
        """The issue it becomes, as `ship-pr` (step 0) wants one."""
        reason = re.sub(r"^no\s*[,.:;]\s*", "", self.fields["Needs the maintainer"], flags=re.I)
        return "\n\n".join(
            [
                "## What and why",
                self.fields["Change"],
                f"**Evidence:** {self.fields['Evidence']}",
                f"**Should move:** {self.fields['Should move']}",
                "## Decided",
                f"Proposal {self.number} of the retro #{retro}, opened without asking the"
                f" maintainer (#547): {reason}",
                "If building it would change a rule on privacy, access, merging or whose text"
                " counts, drop a test or a check, cost money, or change what the maintainer does"
                ' or sees, stop and ask (`ship-pr`, "Asking from a headless session").',
                proposal_mark(retro, self.number),
                "## Done when",
                self.fields["Done when"],
                "Demo: none, it changes how work flows.",
                "## Touches",
                self.fields["Touches"],
                "## Depends on",
                self.fields.get("Depends on") or "Nothing.",
            ]
        )

    def refused(self) -> list[str]:
        """What keeps it from being posted."""
        name = f"proposal {self.number}"
        needed = FIELDS if self.waits is not False else FIELDS + ISSUE_FIELDS
        reasons = [f"{name} says {field!r} twice" for field in self.repeated]
        if self.intro:
            reasons.append(f"{name} has text before its first field: put it in one")
        if not self.name or len(self.name) > TITLE:
            reasons.append(f"{name} needs a name of at most {TITLE} characters")
        if missing := [f for f in needed if not self.fields.get(f)]:
            reasons.append(f"{name} lacks {', '.join(missing)}")
        elif self.waits is None:
            reasons.append(f"{name}: 'Needs the maintainer' takes yes or no, a comma and why")
        if self.waits is not False or reasons:
            return reasons
        touches = self.fields["Touches"]
        paths = re.findall(r"`([^`]+)`", touches)
        if re.sub(r"`[^`]+`|\band\b|[\s,.]", "", touches) or any(
            ".." in path or not PATH.fullmatch(path) for path in paths
        ):
            reasons.append(f"{name}: 'Touches' takes only backticked paths, without wildcards")
        elif unknown := [path for path in paths if not in_checkout(path)]:
            reasons.append(f"{name}: not a path from the repository's root: {', '.join(unknown)}")
        said = [self.name, *(v for k, v in self.fields.items() if k != "Evidence")]
        if found := guarded("\n".join(said), paths):
            reasons.append(
                f"{name} is marked as not needing the maintainer, but names {', '.join(found)}:"
                " what is there is theirs to decide"
            )
        made = orc.Issue(0, self.name, self.body(0), {orc.READY})
        return reasons + [f"{name}: {reason}" for reason in orc.check(made)]


def proposal_mark(retro: int, number: int) -> str:
    return f"<!-- tik-retro-proposal {retro}.{number} -->"


def guarded(text: str, paths: list[str]) -> list[str]:
    """The `GUARDED` files that the text names, or that the paths are, hold or are in. Also by their
    last part alone, unless that is an ordinary word (`retro` counts only in backticks)."""
    said = re.sub(r"/(?:\./|/)+", "/", "\n".join([text, *paths])).lower()
    folders = [posixpath.normpath(path.lower()) + "/" for path in paths]
    found = []
    for item in GUARDED:
        name = item.lower()
        last = name.rsplit("/", 1)[-1]
        named = [rf"(?<![\w-]){re.escape(name)}(?![\w-])"]
        if re.search(r"[.-]", last):
            named.append(rf"(?<![\w-]){re.escape(last)}(?![\w-])")
        elif name.startswith(".agents/skills/"):
            named.append(rf"skills/{re.escape(last)}(?![\w-])|`{re.escape(last)}`")
        if name == ".github":  # a workflow is often called by its file's name
            files = [p.name.lower() for p in (orc.REPO / name).rglob("*.yml")]
            named += [rf"(?<![\w-]){re.escape(n)}(?![\w-])" for n in files]
            named.append(r"(?<![\w-])workflows/")
        if re.search("|".join(named), said) or any(
            f == "./" or f"{name}/".startswith(f) for f in folders
        ):
            found.append(f"`{item}`")
    return found


def in_checkout(path: str) -> bool:
    """Whether a path is one of this repository's, or a new one under one of its folders."""
    folders = list(Path(path).parents)[:-1]  # all but the root, which holds any bare name
    return (orc.REPO / path).exists() or any((orc.REPO / folder).is_dir() for folder in folders)


def before_question(text: str) -> str:
    return re.split(rf"^\s*{re.escape(orc.QUESTION_MARK)}\s*$", text, maxsplit=1, flags=re.M)[0]


def proposals(text: str) -> list[Proposal]:
    """The text's proposals. Each ends at the next heading of level 1 to 3, or at the question."""
    found = []
    for match in PROPOSAL.finditer(before_question(text)):
        intro, *parts = FIELD.split(match[3])
        names = [part.capitalize() for part in parts[::2]]
        found.append(
            Proposal(
                int(match[1]),
                orc.clean(match[2]).strip(),
                {n: part.strip() for n, part in zip(names, parts[1::2], strict=True)},
                [n for n, times in Counter(names).items() if times > 1],
                intro.strip(),
            )
        )
    return found


def named_fields(pattern: re.Pattern[str], text: str) -> dict[int, str]:
    """The fields that `pattern` finds, by where their line starts."""
    return {
        m.start(): next(name for name in m.groups() if name).capitalize()
        for m in pattern.finditer(text)
    }


def miswritten(text: str) -> list[str]:
    """The names of fields that `proposals` didn't read as one."""
    before = before_question(text)
    names = []
    for match in PROPOSAL.finditer(before):
        read = {m.start() for m in FIELD.finditer(match[3])}
        like = named_fields(LIKE_FIELD, match[3]) | named_fields(SURE_FIELD, match[3])
        names += [name for at, name in like.items() if at not in read]
    # Elsewhere a line may start with one such word ("**Evidence** is thin"); two different ones
    # are a proposal under a wrong heading.
    outside = PROPOSAL.sub("", before) + text[len(before) :]
    sure = named_fields(SURE_FIELD, outside)
    like = named_fields(LIKE_FIELD, outside) | sure
    names += (like if len(set(like.values())) > 1 else sure).values()
    return list(dict.fromkeys(names))


def misplaced(text: str, found: list[Proposal]) -> list[str]:
    """Proposals, or parts of one, that `proposals` didn't take: they would be lost silently."""
    reasons = []
    headings = re.findall(r"^\s*#+\s*Proposal\b", text, re.MULTILINE | re.IGNORECASE)
    if len(headings) > PROPOSALS:
        reasons.append(f"{len(headings)} proposals: at most {PROPOSALS}")
    if len(found) != len(headings) or len({p.number for p in found}) != len(headings):
        reasons.append(
            "a proposal's heading is `### Proposal N: a short name`, each with its own number,"
            " above the question"
        )
    first = re.search(r"^### Proposal \d+:", text, re.MULTILINE)
    after = (
        re.findall(r"^#{1,3}\s.*", before_question(text)[first.start() :], re.M) if first else []
    )
    if len(after) > len(found):
        reasons.append("after the first proposal come only proposals and the question, no heading")
    if names := miswritten(text):
        reasons.append(
            "a proposal's field outside one, or not written as `- **Change:** ...`: "
            + ", ".join(names)
        )
    return reasons


def refuse(text: str, full_name: str, others: Iterable[str]) -> list[str]:
    """What keeps a retro's text from being posted. It can't tell a quote from a transcript: the
    skill forbids those."""
    reasons = []
    found = proposals(text)
    reasons += misplaced(text, found)
    for proposal in found:
        reasons += proposal.refused()
    question = orc.parse_question(text)
    if not any(p.waits is not False for p in found):
        if question is not None:
            reasons.append("a question block, though no proposal needs the maintainer")
    elif question is None or not question.text or len(question.options) < 2:
        reasons.append("no question block with lettered options (ship-pr)")
    elif question.recommended is None:
        reasons.append("the question's recommendation doesn't start with an option's letter")
    # The question's marker is the only one a session writes.
    if "<!--" in re.sub(rf"^\s*{re.escape(orc.QUESTION_MARK)}\s*$", "", text, count=1, flags=re.M):
        reasons.append("it holds a marker only scripts write")
    return reasons + leaks(text, full_name, others)


def leaks(text: str, full_name: str, others: Iterable[str]) -> list[str]:
    """What a text for this public repository names that it must not."""
    reasons = []
    named = re.findall(r"\b([\w.-]+/[\w.-]+)#\d+", text)
    named += re.findall(r"github\.com/([\w.-]+/[\w.-]+)", text)
    named = [n.rstrip(".").removesuffix(".git") for n in named]
    if any(n.lower() != full_name.lower() for n in named) or any(
        re.search(rf"\b{re.escape(name)}\b", text) for name in others
    ):
        reasons.append("it names another repository")
    if re.search(r"(?:/Users/|/home/|~/)", text):
        reasons.append("it names a path on this machine")
    return reasons


FOOTER = (
    "_Once answered: each approved change becomes an issue of its own, and this one is closed (the"
    " answer-questions skill). No other retro starts while it is open._"
)
NO_QUESTION = (
    "_Nothing here waits for an answer: the comment below names the issues opened, if any. Open and"
    " without that comment, it was cut short: the answer-questions skill says how to finish it._"
)


def file_proposals(found: list[Proposal], retro: dict[str, Any], gh: Gh, again: bool) -> str:
    """Opens an issue for each proposal that doesn't need the maintainer, and says which. After a
    `post` that was cut short (`again`), the ones it opened are found by their markers."""
    number, since = retro["number"], retro["created_at"]
    earlier = orc.gh_pages(gh, f"{R}/issues?state=all&since={since}") if again else []
    lines = []
    for proposal in found:
        if proposal.waits:
            continue
        mark = proposal_mark(number, proposal.number)
        opened = [r for r in earlier if orc.trusted(r) and orc.marked(r.get("body") or "", mark)]
        made = (
            opened[0]
            if opened
            else gh(
                f"{R}/issues",
                "-f",
                f"title={proposal.title()}",
                "-f",
                f"body={proposal.body(number)}",
                "-f",
                f"labels[]={orc.READY}",
                "-f",
                "labels[]=enhancement",
            )
        )
        lines.append(f"- Proposal {proposal.number}: #{made['number']}")
    if not lines:
        return ""
    return "Opened without asking, as none of these needs the maintainer:\n\n" + "\n".join(lines)


def post(
    text: str,
    gh: Gh = orc.gh_api,
    saved: Path | None = None,
    others: Iterable[str] | None = None,
    now: datetime | None = None,
) -> int:
    now = now or datetime.now(UTC)
    reasons = refuse(text, gh(R)["full_name"], neighbours() if others is None else others)
    if reasons:
        print("not posted: " + "; ".join(reasons))
        return 1
    try:
        numbers = json.loads((saved or orc.git_dir() / SAVED).read_text())
        fresh = now - orc.stamp(numbers["until"]) < SAVED_LIFE
    except (OSError, ValueError, KeyError):
        fresh = False
    if not fresh:
        print("not posted: run `retro.py numbers` first (the saved ones are missing or old)")
        return 1
    found = proposals(text)
    asks = any(p.waits for p in found)
    at = re.search(rf"^\s*{re.escape(orc.QUESTION_MARK)}\s*$", text, re.MULTILINE)
    body = (text[: at.start()] if at else text).strip()
    question = text[at.start() :].strip() if at else ""
    retros = orc.retro_issues(gh)
    waiting = [raw for raw in retros if raw["state"] == "open"]

    def ours(raw: dict[str, Any]) -> bool:
        """Whether this text began it, so that a `post` cut short can go on."""
        begun = (raw.get("body") or "").replace("\r\n", "\n")
        recent = now - orc.stamp(raw["created_at"]) < SAVED_LIFE
        return recent and begun.startswith(f"{body}\n\n## Numbers")

    said = False
    if waiting:
        retro = waiting[0]
        number = retro["number"]
        if not ours(retro):
            print(f"not posted: #{number} is still open, and was begun with another text")
            return 1
        comments = [c.get("body") or "" for c in orc.trusted_comments(gh, f"{R}/issues/{number}")]
        if asks:
            said = any(question in c.replace("\r\n", "\n") for c in comments)
        else:
            said = any(orc.marked(c, FILED) for c in comments)
        if comments and not said:
            print(f"not posted: #{number} is still open")
            return 1
    elif retros and ours(retros[0]):  # GitHub closed it, but its answer was lost
        print(f"posted #{retros[0]['number']} already, and it is closed")
        return 0
    else:
        # Labelled as waiting in any case: if the rest fails, it isn't forgotten.
        retro = gh(
            f"{R}/issues",
            "-f",
            f"title=Retro, {now:%d/%m/%Y}: how work flows",
            "-f",
            f"body={body}\n\n## Numbers\n\n{numbers['text']}\n\n{FOOTER if asks else NO_QUESTION}",
            "-f",
            f"labels[]={orc.RETRO}",
            "-f",
            f"labels[]={orc.ASK}",
        )
        number = retro["number"]
    try:
        if not said:
            filed = file_proposals(found, retro, gh, again=bool(waiting))
            last = (
                question if asks else f"Nothing waits for an answer, so this is closed.\n\n{FILED}"
            )
            comment = "\n\n".join(part for part in (filed, last) if part)
            gh(f"{R}/issues/{number}/comments", "-f", f"body={comment}")
        if not asks:
            closed = ("-f", "state=closed", "-f", f"labels[]={orc.RETRO}")  # and no other label
            gh(f"{R}/issues/{number}", "-X", "PATCH", *closed)
    except subprocess.CalledProcessError as error:
        print(f"#{number} is open but not finished ({error}): post the same text again")
        return 1
    print(f"posted #{number}" + ("" if asks else ", and closed it: nothing waits for an answer"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    numbers = sub.add_parser("numbers", help="how work flowed since the last retro")
    numbers.add_argument("--days", type=float, help="look back this many days instead")
    session = sub.add_parser("session", help="where the time of one issue's worker went")
    session.add_argument("number", type=int)
    sub.add_parser("post", help="open the retro's issue and the ones it proposes")
    args = parser.parse_args(argv)
    if args.command == "numbers":
        return show_numbers(days=args.days)
    if args.command == "session":
        return show_session(args.number)
    return post(sys.stdin.read())


if __name__ == "__main__":
    sys.exit(main())
