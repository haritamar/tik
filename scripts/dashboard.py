#!/usr/bin/env python3
"""A single self-contained HTML progress page for this repository, built from GitHub (#229).

  dashboard.py --out FILE [--days 30]

Shows what waits for the maintainer, what is in progress, what is next and what finished, with
durations and the cost sessions recorded on their PRs (`pr_cost.py --comment`). Plain code, no LLM;
GitHub is reached through `gh api` (REST only), like `orchestrate.py`, which this reuses for the
rules about whose text counts (old#638): an issue or PR opened by someone without write access is
counted, never shown, and no issue or PR body appears on the page except the question block of a
trusted comment. A refused lookup for one issue or PR leaves its detail out; only the lists
themselves (open issues and PRs, merged PRs, milestones) are needed. What was read of a merged PR
is kept in the clone's git directory and read again only once the PR changes (#580). Every value
goes through `html.escape`; the data is rendered here, not in the page's script (which only rewrites
times into the viewer's zone).
"""

from __future__ import annotations

import argparse
import contextlib
import html
import json
import os
import re
import statistics
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import orchestrate as orc

Gh = orc.Gh
UTC = orc.UTC
R = "repos/{owner}/{repo}"
COST_MARK = "<!-- tik-cost -->"
COST_DATA = re.compile(r"^\s*<!-- tik-cost-data (.*) -->\s*$")
CLOSES = re.compile(r"\b(closes|fixes|part of)\s+#(\d+)", re.IGNORECASE)
CLAIM_BRANCH = re.compile(r"\s*Claimed: branch `?([^\s,`]+)")
SAMPLE = "needs-sample"
STATUS_LABELS = {orc.READY, orc.CLAIMED, orc.ASK, SAMPLE, orc.HOLD}
ACTIVE = timedelta(hours=12)
WEEKS = 8
MAX_COST = Decimal(1_000_000)  # a recorded cost beyond this is a broken comment, not a cost
PARALLEL = 8  # `gh api` calls at once for the merged PRs (one by one took minutes)
SIZE = ("additions", "deletions", "changed_files", "commits")
KEPT = "dashboard-finished.json"  # in the clone's git directory
KEPT_FORMAT = 1  # raise it when `read_facts` gives something else


def attempt(fn: Callable[..., Any], *args: Any) -> Any:
    """A lookup the page can do without: None when GitHub refuses it."""
    try:
        return fn(*args)
    except subprocess.CalledProcessError:
        return None


# --- Collecting -----------------------------------------------------------------------------


def label_since(gh: Gh, number: int, label: str, fallback: datetime) -> datetime:
    """When `label` was last put on an issue (by someone with triage rights), else `fallback`."""
    events = attempt(gh_pages, gh, f"{R}/issues/{number}/events") or []
    times = [
        orc.stamp(e["created_at"])
        for e in events
        if e.get("event") == "labeled" and (e.get("label") or {}).get("name") == label
    ]
    return max(times, default=fallback)


def gh_pages(gh: Gh, path: str) -> list[dict[str, Any]]:
    return orc.gh_pages(gh, path)


def ci_result(gh: Gh, sha: str | None) -> str:
    """The newest `ci-ok` run on a commit: passed, failed, running or not run."""
    if not sha:
        return "not run"
    found = attempt(gh, f"{R}/commits/{sha}/check-runs?check_name=ci-ok") or {}
    runs = found.get("check_runs") or []
    if not runs:
        return "not run"
    run = max(runs, key=lambda r: (r.get("started_at") or "", r.get("id") or 0))
    if run.get("status") != "completed":
        return "running"
    return "passed" if run.get("conclusion") == "success" else "failed"


def parse_cost(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The cost the newest trusted cost comment records; None when there is none or its data
    can't be read (then a person fixes the comment, not this page)."""
    for comment in reversed(comments):
        lines = (comment.get("body") or "").splitlines()
        if not any(line.strip() == COST_MARK for line in lines):
            continue
        for line in lines:
            if not (m := COST_DATA.match(line)):
                continue
            try:
                data = json.loads(m.group(1))
                raw = data.get("cost")
                cost = None if raw is None else Decimal(str(raw))
                if cost is not None and not (cost.is_finite() and 0 <= cost <= MAX_COST):
                    return None
                tokens = sum(
                    int(n)
                    for usage in (data.get("models") or {}).values()
                    for n in usage.values()
                    if isinstance(n, int) and not isinstance(n, bool)
                )
                return {
                    "cost": cost,
                    "unpriced": bool(data.get("unpriced")),
                    "agents": int(data.get("agents") or 0),
                    "tokens": tokens,
                }
            except (ValueError, TypeError, AttributeError, InvalidOperation):
                return None
        return None
    return None


def closed_issues(body: str | None) -> list[tuple[int, bool]]:
    """(issue number, only part of it) for each `Closes #N`, `Fixes #N`, `Part of #N`."""
    found: list[tuple[int, bool]] = []
    for word, n in CLOSES.findall(body or ""):
        item = (int(n), word.lower() == "part of")
        if item not in found:
            found.append(item)
    return found


def week_start(when: datetime) -> datetime:
    day = when.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


def read_facts(gh: Gh, pull: dict[str, Any], in_window: bool) -> dict[str, Any]:
    """What `finished` needs of a merged PR beyond the list of PRs, as plain JSON. A part whose
    request was refused is None, unlike one that is empty."""
    number = pull["number"]
    comments = attempt(orc.trusted_comments, gh, f"{R}/issues/{number}")
    facts: dict[str, Any] = {
        "cost": None
        if comments is None
        else [{"body": c["body"]} for c in comments if COST_MARK in (c.get("body") or "")]
    }
    if not in_window:
        return facts
    detail = attempt(gh, f"{R}/pulls/{number}")
    events = attempt(gh_pages, gh, f"{R}/issues/{number}/events")
    closes = closed_issues(pull.get("body"))
    said = attempt(orc.trusted_comments, gh, f"{R}/issues/{closes[0][0]}") if closes else []
    return facts | {
        "size": None if detail is None else {name: detail.get(name) for name in SIZE},
        "ready": None
        if events is None
        else [e["created_at"] for e in events if e.get("event") == "ready_for_review"],
        "claims": None
        if said is None
        else [
            orc.said_at(c) for c in said if (c.get("body") or "").lstrip().startswith("Claimed:")
        ],
    }


def finished_item(pull: dict[str, Any], facts: dict[str, Any], in_window: bool) -> dict[str, Any]:
    merged = orc.stamp(pull["merged_at"])
    opened = orc.stamp(pull["created_at"])
    item: dict[str, Any] = {
        "number": pull["number"],
        "title": orc.clean(pull["title"]),
        "merged": merged,
        "opened": opened,
        "cost": parse_cost(facts["cost"] or []),
    }
    if not in_window:
        return item
    size = facts["size"] or dict.fromkeys(SIZE)
    ready = [orc.stamp(t) for t in facts["ready"] or []]
    claims = [orc.stamp(t) for t in facts["claims"] or []]
    # The claim this PR came from: the latest before it opened (an issue can be released
    # and claimed again, or take several PRs), else the first one.
    before = [c for c in claims if c <= opened]
    claimed = max(before) if before else min(claims, default=None)
    item |= {
        "additions": size["additions"],
        "deletions": size["deletions"],
        "files": size["changed_files"],
        "commits": size["commits"],
        "closes": closed_issues(pull.get("body")),
        "to_merge": merged - opened,
        "ready_to_merge": merged - (max(ready) if ready else opened),
        "claim_to_merge": merged - claimed if claimed else None,
        # What tells when it was claimed or marked ready was refused, so a time above is missing.
        "unread": facts["ready"] is None or facts["claims"] is None,
    }
    return item


def finished(gh: Gh, pull: dict[str, Any], in_window: bool) -> dict[str, Any]:
    """A merged PR as the page shows it, read from GitHub now (`scripts/retro.py` uses it too)."""
    return finished_item(pull, read_facts(gh, pull, in_window), in_window)


class Kept:
    """What earlier builds read of the merged PRs, in one file for all the clone's worktrees
    (#580), so that a build asks GitHub only about PRs that changed since (a later comment moves
    `updated_at`). Without a usable file everything is read from GitHub."""

    def __init__(self, path: Path | None, repo: str) -> None:
        self.path = path
        # What the kept facts depend on, besides the PR: another of these, and none are used.
        self.header = {
            "format": KEPT_FORMAT,
            "repo": repo,
            "trusted": sorted(orc.TRUSTED) + sorted(orc.TRUSTED_BOTS),
        }
        self.old: dict[str, Any] = {}
        self.new: dict[str, Any] = {}  # only what this build used: PRs no longer listed drop out
        if path is None:
            return
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if {name: saved[name] for name in self.header} == self.header:
                self.old = dict(saved["pulls"])
        except (OSError, ValueError, KeyError, TypeError):
            pass  # none yet, broken, or not ours

    def finished(self, gh: Gh, pull: dict[str, Any], in_window: bool) -> dict[str, Any]:
        key = f"{pull['number']} {'full' if in_window else 'cost'}"
        try:
            entry = self.old[key]
            if entry["updated_at"] == pull["updated_at"] and None not in entry["facts"].values():
                item = finished_item(pull, entry["facts"], in_window)
                self.new[key] = entry
                return item
        except (KeyError, ValueError, TypeError, AttributeError):
            pass  # not kept, or broken
        facts = read_facts(gh, pull, in_window)
        if None not in facts.values():  # nothing was refused
            self.new[key] = {"updated_at": pull["updated_at"], "facts": facts}
        return finished_item(pull, facts, in_window)

    def save(self) -> None:
        """Through a rename, as several workers may build the page at once."""
        if self.path is None or self.new == self.old:
            return
        text = json.dumps(self.header | {"pulls": self.new})
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(self.path)
        except OSError as error:
            print(f"can't keep what was read of the merged PRs: {error}", file=sys.stderr)
            with contextlib.suppress(OSError):
                temporary.unlink()


def kept_path() -> Path | None:
    try:
        return orc.git_dir() / KEPT
    except (OSError, subprocess.CalledProcessError):
        return None


def collect(
    gh: Gh = orc.gh_api,
    now: datetime | None = None,
    days: int = 30,
    kept_file: Path | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    full_name = gh(R)["full_name"]
    raw_issues = [i for i in gh_pages(gh, f"{R}/issues?state=open") if "pull_request" not in i]
    issues = [(orc.Issue.from_api(i), i) for i in raw_issues if orc.trusted(i)]
    hidden_issues = len(raw_issues) - len(issues)
    labels = {i.number: i.labels for i, _ in issues}
    created = {i.number: orc.stamp(r["created_at"]) for i, r in issues}

    def has(i: orc.Issue, label: str) -> bool:
        return label in i.labels

    needs: list[dict[str, Any]] = []
    answered: list[dict[str, Any]] = []
    hold: list[dict[str, Any]] = []
    progress: list[dict[str, Any]] = []
    linked: set[int] = set()
    for i, _ in sorted(issues, key=lambda p: p[0].number):
        n = i.number
        if has(i, orc.ASK):
            comments = attempt(orc.trusted_comments, gh, f"{R}/issues/{n}") or []
            question = orc.latest_question(comments)
            answers = [c for c in comments if orc.marked(c.get("body") or "", orc.ANSWER_MARK)]
            if has(i, orc.RETRO) and question is None and answers:
                # It keeps the label until its approved changes are filed (answer-questions).
                since = orc.stamp(answers[-1]["created_at"])
                answered.append({"number": n, "title": i.title, "since": since})
                continue
            needs.append(
                {
                    "number": n,
                    "title": i.title,
                    "since": label_since(gh, n, orc.ASK, created[n]),
                    "question": question,
                }
            )
        elif has(i, orc.HOLD):
            hold.append(
                {"number": n, "title": i.title, "since": label_since(gh, n, orc.HOLD, created[n])}
            )
        elif has(i, orc.CLAIMED):
            item = in_progress(gh, now, i, created[n])
            if item["pr"]:
                linked.add(item["pr"]["number"])
            progress.append(item)
    needs.sort(key=lambda x: (x["since"], x["number"]))
    hold.sort(key=lambda x: (x["since"], x["number"]))

    busy = {orc.ASK, orc.CLAIMED, orc.HOLD}
    ready_issues = sorted(
        (i for i, _ in issues if has(i, orc.READY) and not labels[i.number] & busy),
        key=lambda i: i.rank,
    )
    known: dict[int, str | None] = {}

    def state_of(number: int) -> str | None:
        if number not in known:
            found = attempt(gh, f"{R}/issues/{number}")
            known[number] = found.get("state") if found else None
        return known[number]

    ready = [
        {
            "number": i.number,
            "title": i.title,
            "priority": "high" if orc.HIGH in i.labels else "low" if orc.LOW in i.labels else None,
            "waits": [n for n in i.depends_on if state_of(n) == "open"],
        }
        for i in ready_issues
    ]
    sample = [
        {"number": i.number, "title": i.title}
        for i, _ in issues
        if has(i, SAMPLE) and not labels[i.number] & busy
    ]
    no_status = [
        {"number": i.number, "title": i.title}
        for i, _ in issues
        if not labels[i.number] & STATUS_LABELS
    ]

    pulls = gh_pages(gh, f"{R}/pulls?state=open")
    open_prs = []
    hidden_prs = dependency_prs = 0
    for p in pulls:
        if not orc.trusted(p):
            hidden_prs += 1
            dependency_prs += (p.get("user") or {}).get("login") == orc.DEPENDABOT
        elif p["number"] not in linked:
            open_prs.append(
                {
                    "number": p["number"],
                    "title": orc.clean(p["title"]),
                    "draft": bool(p.get("draft")),
                    "ci": ci_result(gh, (p.get("head") or {}).get("sha")),
                    "dependency": (p.get("user") or {}).get("login") == orc.DEPENDABOT,
                }
            )

    window_start = now - timedelta(days=days)
    weeks_from = week_start(now) - timedelta(weeks=WEEKS - 1)
    merged = orc.merged_pulls(gh, min(window_start, weeks_from))
    hidden_merged = 0
    shown = []
    for p in merged:
        if orc.trusted(p):
            shown.append(p)
        elif orc.stamp(p["merged_at"]) >= window_start:
            hidden_merged += 1
    kept = Kept(kept_file, full_name)
    with ThreadPoolExecutor(PARALLEL) as pool:
        done = list(
            pool.map(
                lambda p: kept.finished(gh, p, orc.stamp(p["merged_at"]) >= window_start), shown
            )
        )
    kept.save()
    recent = [d for d in done if d["merged"] >= window_start]

    weekly = []
    for k in range(WEEKS):
        start = weeks_from + timedelta(weeks=k)
        inside = [d for d in done if start <= d["merged"] < start + timedelta(weeks=1)]
        costs = [d["cost"]["cost"] for d in inside if d["cost"] and d["cost"]["cost"] is not None]
        weekly.append({"start": start, "merged": len(inside), "cost": sum(costs, Decimal(0))})

    priced = [d["cost"] for d in recent if d["cost"] and d["cost"]["cost"] is not None]

    def median(key: str) -> timedelta | None:
        values = [d[key].total_seconds() for d in recent if d.get(key) is not None]
        return timedelta(seconds=statistics.median(values)) if values else None

    milestones = [
        {
            "number": m["number"],
            "title": orc.clean(m["title"]),
            "open": m["open_issues"],
            "closed": m["closed_issues"],
        }
        for m in gh_pages(gh, f"{R}/milestones?state=open")
    ]
    return {
        "repo": full_name,
        "now": now,
        "days": days,
        "needs": needs,
        "answered": answered,
        "hold": hold,
        "progress": progress,
        "ready": ready,
        "sample": sample,
        "no_status": no_status,
        "prs": open_prs,
        "hidden_issues": hidden_issues,
        "hidden_prs": hidden_prs,
        "dependency_prs": dependency_prs,
        "hidden_merged": hidden_merged,
        "finished": recent,
        "weekly": weekly,
        "milestones": milestones,
        "summary": {
            "needs": len(needs),
            "progress": len(progress),
            "ready": len(ready),
            "merged": len(recent),
            "cost": sum((c["cost"] for c in priced), Decimal(0)),
            "priced": len(priced),
            "claim_median": median("claim_to_merge"),
            "to_merge_median": median("to_merge"),
        },
    }


def in_progress(gh: Gh, now: datetime, issue: orc.Issue, created: datetime) -> dict[str, Any]:
    n = issue.number
    comments = attempt(orc.trusted_comments, gh, f"{R}/issues/{n}") or []
    claims = orc.open_claims(comments)
    claim = claims[-1] if claims else None
    body = (claim or {}).get("body") or ""
    m = CLAIM_BRANCH.match(body)
    branch = m[1].rstrip(".") if m else None
    last = attempt(orc.last_activity, gh, n)
    claimed = orc.stamp(orc.said_at(claim)) if claim else None
    seen = last or claimed or created
    age = now - seen
    state = "active" if age < ACTIVE else "quiet" if age < orc.CLAIM_LIFE else "stale"
    pr = None
    if branch:
        pulls = attempt(gh, f"{R}/pulls?head={{owner}}:{quote(branch, safe='')}&state=open") or []
        for p in pulls:
            if orc.trusted(p):
                sha = (p.get("head") or {}).get("sha")
                pr = {
                    "number": p["number"],
                    "draft": bool(p.get("draft")),
                    "ci": ci_result(gh, sha),
                }
                break
    return {
        "number": n,
        "title": issue.title,
        "branch": branch,
        "headless": orc.HEADLESS in body,
        "claimed": claimed,
        "last": last,
        "state": state,
        "pr": pr,
    }


# --- Rendering ------------------------------------------------------------------------------


def e(value: object) -> str:
    return html.escape(str(value), quote=True)


def duration(delta: timedelta | None) -> str:
    if delta is None:
        return "none"
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "under 1m"
    if minutes < 60:
        return f"{minutes}m"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def money(value: Decimal) -> str:
    return f"${value.quantize(Decimal('0.01'))}"


def time_tag(when: datetime | None) -> str:
    if when is None:
        return "never"
    utc = when.astimezone(UTC)
    return f'<time datetime="{e(utc.isoformat())}">{e(utc.strftime("%Y-%m-%d %H:%M"))} UTC</time>'


class Page:
    def __init__(self, repo: str):
        self.repo = repo

    def link(self, number: int, title: str | None = None) -> str:
        url = f"https://github.com/{self.repo}/issues/{int(number)}"
        text = f"#{int(number)}" + (f" {title}" if title else "")
        return f'<a href="{e(url)}">{e(text)}</a>'

    def refs(self, numbers: list[int]) -> str:
        return ", ".join(self.link(n) for n in numbers)


def badge(text: str, kind: str = "") -> str:
    return f'<span class="badge {e(kind)}">{e(text)}</span>'


def ci_badge(ci: str) -> str:
    return badge(f"ci-ok {ci}", "warn" if ci == "failed" else "")


def waiting(count: int) -> str:
    """The headline for the questions: "1 question waits", "2 questions wait"."""
    if not count:
        return "Nothing waits for you"
    return f"{count} question waits for you" if count == 1 else f"{count} questions wait for you"


def cut(text: str, limit: int) -> str:
    """At most `limit` characters, ending at a word with an ellipsis when shortened."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(None, 1)[0].rstrip(" ,;:") + "…"


def section(title: str, body: str, note: str = "") -> str:
    extra = f'<p class="muted">{note}</p>' if note else ""
    return f"<section><h2>{e(title)}</h2>{extra}{body}</section>"


def empty(text: str) -> str:
    return f'<p class="muted">{e(text)}</p>'


def hidden_note(count: int, what: str) -> str:
    return f"{count} {what} opened by others, hidden." if count else ""


def render_needs(page: Page, data: dict[str, Any]) -> str:
    cards = []
    for item in data["needs"]:
        q = item["question"]
        parts = [
            f"<h3>{page.link(item['number'], item['title'])}</h3>",
            f'<p class="meta">Waiting since {time_tag(item["since"])}</p>',
        ]
        if q is not None:
            parts.append(f'<p class="question">{e(cut(q.text, 1500))}</p>')
            if q.options:
                rows = []
                for letter, text in q.options.items():
                    mark = " " + badge("recommended", "pick") if letter == q.recommended else ""
                    rows.append(f"<li><b>{e(letter)}.</b> {e(text)}{mark}</li>")
                parts.append(f'<ul class="options">{"".join(rows)}</ul>')
            if q.recommendation:
                parts.append(f'<p class="meta">Recommendation: {e(cut(q.recommendation, 600))}</p>')
        cards.append(f'<article class="card">{"".join(parts)}</article>')
    body = f'<div class="grid">{"".join(cards)}</div>' if cards else empty("Nothing waits for you.")
    if data["answered"]:
        rows = "".join(
            f"<li>{page.link(a['number'], a['title'])}"
            f' <span class="meta">answered {time_tag(a["since"])}; waits for its approved changes'
            " to be filed as issues, then it is closed</span></li>"
            for a in data["answered"]
        )
        body += (
            f'<div class="sub"><h3>Answered, not filed yet</h3><ul class="list">{rows}</ul></div>'
        )
    if data["hold"]:
        held = "".join(
            f"<li>{page.link(h['number'], h['title'])}"
            f' <span class="meta">on hold since {time_tag(h["since"])}</span></li>'
            for h in data["hold"]
        )
        body += (
            f'<details class="sub"><summary>On hold ({len(data["hold"])})</summary>'
            f'<ul class="list">{held}</ul></details>'
        )
    return section(waiting(len(data["needs"])), body)


def render_progress(page: Page, data: dict[str, Any]) -> str:
    cards = []
    for item in data["progress"]:
        badges = [badge(item["state"], "warn" if item["state"] == "stale" else "")]
        if item["headless"]:
            badges.append(badge("headless"))
        pr = item["pr"]
        if pr:
            badges.append(badge(f"PR #{pr['number']}" + (" draft" if pr["draft"] else "")))
            badges.append(ci_badge(pr["ci"]))
        meta = [f"Claimed {time_tag(item['claimed'])}", f"last activity {time_tag(item['last'])}"]
        if item["branch"]:
            meta.insert(0, f"<code>{e(item['branch'])}</code>")
        cards.append(
            f'<article class="card"><h3>{page.link(item["number"], item["title"])}</h3>'
            f'<p class="badges">{"".join(badges)}</p>'
            f'<p class="meta">{" · ".join(meta)}</p></article>'
        )
    body = (
        f'<div class="grid">{"".join(cards)}</div>' if cards else empty("Nothing is in progress.")
    )
    count = len(data["progress"])
    title = "Nothing is in progress" if not count else f"{count} in progress"
    return section(title, body)


def render_ready(page: Page, data: dict[str, Any]) -> str:
    rows = []
    for item in data["ready"]:
        extras = []
        if item["priority"]:
            extras.append(badge(f"priority {item['priority']}"))
        if item["waits"]:
            extras.append(badge("waits for " + ", ".join(f"#{n}" for n in item["waits"]), "warn"))
        rows.append(f"<li>{page.link(item['number'], item['title'])} {''.join(extras)}</li>")
    body = f'<ol class="list">{"".join(rows)}</ol>' if rows else empty("No issue is ready.")
    count = len(data["ready"])
    title = "No issue is ready" if not count else f"{count} ready, in the order workers take them"
    return section(title, body)


def render_finished(page: Page, data: dict[str, Any]) -> str:
    cards = []
    for d in data["finished"]:
        chips = [
            f"opened to merged {duration(d['to_merge'])}",
            f"ready to merged {duration(d['ready_to_merge'])}",
        ]
        if d["claim_to_merge"] is not None:
            chips.insert(0, f"claim to merged {duration(d['claim_to_merge'])}")
        size = ""
        if d["additions"] is not None:
            size = (
                f"+{int(d['additions'])} -{int(d['deletions'] or 0)} · "
                f"{int(d['files'] or 0)} files · {int(d['commits'] or 0)} commits"
            )
        closes = ""
        if d["closes"]:
            closes = " · ".join(
                ("part of " if part else "closes ") + page.link(n) for n, part in d["closes"]
            )
        cost = d["cost"]
        if cost:
            text = money(cost["cost"]) if cost["cost"] is not None else "no price"
            if cost["unpriced"]:
                text += " + unpriced"
            cost_line = f"Cost {e(text)} · {cost['agents']} agents · {cost['tokens']:,} tokens"
        else:
            cost_line = "No cost recorded"
        lines = [
            f"Merged {time_tag(d['merged'])}",
            e(" · ".join(chips)),
            e(size) if size else "",
            closes,
            cost_line,
        ]
        meta = "".join(f'<p class="meta">{x}</p>' for x in lines if x)
        cards.append(
            f'<article class="card"><h3>{page.link(d["number"], d["title"])}</h3>{meta}</article>'
        )
    body = f'<div class="grid">{"".join(cards)}</div>' if cards else empty("Nothing merged yet.")
    note = hidden_note(
        data["hidden_merged"], "merged PR" if data["hidden_merged"] == 1 else "merged PRs"
    )
    count = len(data["finished"])
    title = (
        f"Nothing merged in the last {data['days']} days"
        if not count
        else f"{count} merged in the last {data['days']} days"
    )
    return section(title, body, e(note) if note else "")


def render_weekly(data: dict[str, Any]) -> str:
    weeks = data["weekly"]
    top = max([w["merged"] for w in weeks] + [1])
    top_cost = max([w["cost"] for w in weeks] + [Decimal(1)])
    rows = []
    for w in weeks:
        width = round(100 * w["merged"] / top)
        cost_width = round(100 * w["cost"] / top_cost)
        label = w["start"].strftime("%d %b")
        rows.append(
            f'<div class="week"><span class="wk">Week of {e(label)}</span>'
            f'<span class="bars"><span class="bar" style="width:{width}%"></span>'
            f'<span class="bar cost" style="width:{cost_width}%"></span></span>'
            f'<span class="meta">{w["merged"]} merged · {e(money(w["cost"]))}</span></div>'
        )
    total = sum(w["merged"] for w in weeks)
    title = f"{total} merged over the last {len(weeks)} weeks"
    note = "Top bar: merged PRs. Lower bar: recorded cost."
    return section(title, "".join(rows), e(note))


def render_milestones(page: Page, data: dict[str, Any]) -> str:
    rows = []
    for m in data["milestones"]:
        total = m["open"] + m["closed"]
        pct = round(100 * m["closed"] / total) if total else 0
        url = f"https://github.com/{page.repo}/milestone/{int(m['number'])}"
        rows.append(
            f'<div class="week"><a href="{e(url)}">{e(m["title"])}</a>'
            f'<span class="bars"><span class="bar" style="width:{pct}%"></span></span>'
            f'<span class="meta">{m["closed"]} of {total} issues closed</span></div>'
        )
    body = "".join(rows) if rows else empty("No open milestone.")
    count = len(data["milestones"])
    return section(
        "No open milestone" if not count else f"{count} open milestone{'s' if count != 1 else ''}",
        body,
    )


def render_small(page: Page, data: dict[str, Any]) -> str:
    out = []
    rows = []
    for p in data["prs"]:
        badges = []
        if p["dependency"]:
            badges.append(badge("dependency update"))
        if p["draft"]:
            badges.append(badge("draft"))
        badges.append(ci_badge(p["ci"]))
        rows.append(f"<li>{page.link(p['number'], p['title'])} {''.join(badges)}</li>")
    body = f'<ul class="list">{"".join(rows)}</ul>' if rows else empty("No other PR is open.")
    hidden = data["hidden_prs"]
    note = ""
    if hidden:
        note = f"{hidden} opened by others, hidden"
        if data["dependency_prs"]:
            note += f" ({data['dependency_prs']} dependency updates)"
        note += "."
    count = len(data["prs"])
    title = (
        "No other PR is open" if not count else f"{count} more PR{'s' if count != 1 else ''} open"
    )
    out.append(section(title, body, e(note) if note else ""))

    rows = [f"<li>{page.link(s['number'], s['title'])}</li>" for s in data["sample"]]
    out.append(
        section(
            f"{len(rows)} waiting for a real report" if rows else "Nothing waits for a sample",
            f'<ul class="list">{"".join(rows)}</ul>' if rows else empty("None."),
        )
    )

    rows = [f"<li>{page.link(s['number'], s['title'])}</li>" for s in data["no_status"]]
    hidden = data["hidden_issues"]
    note = hidden_note(hidden, "issue" if hidden == 1 else "issues")
    out.append(
        section(
            f"{len(rows)} open issues have no status label"
            if rows
            else "Every open issue has a status",
            f'<ul class="list">{"".join(rows)}</ul>' if rows else empty("None."),
            e(note) if note else "",
        )
    )
    return "".join(out)


def figure(value: str, label: str, key: bool = False) -> str:
    return (
        f'<div class="fig{" key" if key else ""}"><span class="num">{e(value)}</span>'
        f'<span class="lab">{e(label)}</span></div>'
    )


CSS = """
:root{color-scheme:light dark;--bg:light-dark(#fff,#101418);--ink:light-dark(#101418,#eef0f3);
--muted:light-dark(#5b6573,#9aa4b2);--line:light-dark(#e3e6ea,#262c34);
--warn:light-dark(#b42318,#ff8a7a);--card:light-dark(#f6f7f9,#171c22)}
:root[data-theme=light]{color-scheme:light}
:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);overflow-x:clip;font-size:16px;line-height:1.45;
font-family:Manrope,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;font-weight:400}
main{max-width:1240px;margin:0 auto;padding:32px max(5vw,16px) 48px}
a{color:var(--ink);text-decoration-thickness:1px;text-underline-offset:3px;font-weight:500}
h1{font-size:clamp(32px,6vw,44px);line-height:1.05;margin:0 0 8px;font-weight:700;
letter-spacing:-.01em}
h2{font-size:clamp(24px,4vw,32px);line-height:1.1;margin:0 0 12px;font-weight:700}
h3{font-size:17px;line-height:1.3;margin:0 0 6px;font-weight:700;overflow-wrap:anywhere}
.sub{margin-top:20px}summary{cursor:pointer;font-weight:700;min-height:44px;display:flex;align-items:center}
section{margin-top:48px}
p{margin:0 0 8px}
.muted,.meta{color:var(--muted)}
.meta{font-size:14px;margin:0 0 4px;overflow-wrap:anywhere}
code{font-size:14px;overflow-wrap:anywhere}
.figs{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,150px),1fr));gap:0;
margin-top:24px;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.fig{padding:16px 12px;display:flex;flex-direction:column;gap:4px}
.fig.key{background:#ffd84a;color:#101418}
.fig .num{font-size:clamp(32px,6vw,44px);line-height:1.05;font-weight:700}
.fig .lab{font-size:14px}
.fig:not(.key) .lab{color:var(--muted)}
.fig.key .lab{color:#101418}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));gap:12px}
.card{background:var(--card);border-radius:8px;padding:14px 16px}
.question{white-space:pre-line;overflow-wrap:anywhere}
.options{margin:0 0 8px;padding-left:20px}
.options li{margin-bottom:4px;overflow-wrap:anywhere}
.list{margin:0;padding-left:22px}
.list li{margin-bottom:8px;overflow-wrap:anywhere}
.badges{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 6px}
.badge{display:inline-block;font-size:13px;line-height:1.3;padding:1px 8px;border-radius:999px;
border:1px solid var(--line);color:var(--muted)}
.badge.warn{color:var(--warn);border-color:var(--warn)}
.badge.pick{color:var(--ink);border-color:var(--ink)}
.week{display:grid;grid-template-columns:minmax(0,9em) 1fr;gap:2px 12px;margin-bottom:10px;
align-items:center}
.week .meta{grid-column:2;margin:0}
.bars{display:flex;flex-direction:column;gap:3px}
.bar{display:block;height:10px;background:var(--ink);border-radius:2px;min-width:2px}
.bar.cost{background:var(--muted);height:6px}
footer{margin-top:56px;color:var(--muted);font-size:14px}
"""

SCRIPT = """
{try{
var pad=function(n){return(n<10?"0":"")+n};
var ago=function(ms){var m=Math.round(ms/60000);if(m<1)return"just now";if(m<60)return m+"m ago";
var h=Math.floor(m/60);if(h<48)return h+"h ago";return Math.floor(h/24)+"d ago"};
document.querySelectorAll("time[datetime]").forEach(function(t){
var d=new Date(t.getAttribute("datetime"));if(isNaN(d))return;
t.textContent=d.getFullYear()+"-"+pad(d.getMonth()+1)+"-"+pad(d.getDate())+" "+
pad(d.getHours())+":"+pad(d.getMinutes())+" ("+ago(Date.now()-d.getTime())+")"});
}catch(e){}}
"""

META = (
    "A project progress board for a software project. It shows work in progress, blocked items "
    "and questions waiting for the maintainer, upcoming tasks, and recently finished tasks with "
    "how long each took and what it cost. Like a kanban or status dashboard."
)
FOOTER = (
    "Generated from GitHub by scripts/dashboard.py. Costs are what each session recorded on its "
    "PR (scripts/pr_cost.py --comment); the lead session's own turns are not counted."
)


def render(data: dict[str, Any]) -> str:
    page = Page(data["repo"])
    s = data["summary"]
    needs, progress = s["needs"], s["progress"]
    head = f"{waiting(needs)} · {progress} in progress"
    cost = f"{money(s['cost'])}" if s["priced"] else "none"
    cost_label = f"recorded cost on {s['priced']} of {s['merged']} merged"
    figs = "".join(
        [
            figure(str(needs), "needs you", key=True),
            figure(str(progress), "in progress"),
            figure(str(s["ready"]), "ready"),
            figure(str(s["merged"]), f"merged in {data['days']} days"),
            figure(cost, cost_label),
            figure(duration(s["claim_median"]), "median claim to merge"),
            figure(duration(s["to_merge_median"]), "median opened to merge"),
        ]
    )
    sections = [
        render_needs(page, data),
        render_progress(page, data),
        render_ready(page, data),
        render_finished(page, data),
        render_weekly(data),
        render_milestones(page, data),
        render_small(page, data),
    ]
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8"><title>tik progress</title>\n'
        f'<meta name="claude:search" content="{e(META)}">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<link rel="preconnect" href="https://fonts.googleapis.com">\n'
        '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?'
        'family=Manrope:wght@400;500;700&amp;display=swap">\n'
        f"<style>{CSS}</style></head><body><main>\n"
        f"<h1>{e(head)}</h1>\n"
        f'<p class="muted">Generated {time_tag(data["now"])} · {e(data["repo"])}</p>\n'
        f'<div class="figs">{figs}</div>\n'
        f"{''.join(sections)}\n"
        f"<footer>{e(FOOTER)}</footer>\n"
        f"</main><script>{SCRIPT}</script></body></html>\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the progress page from GitHub.")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--days", type=int, default=30, help="window for finished work")
    args = parser.parse_args(argv)
    page = render(collect(orc.gh_api, datetime.now(UTC), args.days, kept_path()))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
