"""The progress page (scripts/dashboard.py), on invented GitHub data and a fake `gh`."""

import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import orchestrate as orc  # noqa: E402


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("dashboard", SCRIPTS / "dashboard.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


dash = load_script()
UTC = timezone.utc  # noqa: UP017
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)  # a Monday
R = "repos/{owner}/{repo}"
OWNER = {"user": {"login": "boss", "type": "User"}, "author_association": "OWNER"}
STRANGER = {"user": {"login": "rando", "type": "User"}, "author_association": "NONE"}
DEPENDABOT = {"user": {"login": "dependabot[bot]", "type": "Bot"}, "author_association": "NONE"}


def iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(**kw: float) -> str:
    return iso(NOW - timedelta(**kw))


def issue(
    n: int, *labels: str, title: str = "", who: dict[str, Any] = OWNER, body: str = "", **kw: Any
) -> dict[str, Any]:
    return {
        "number": n,
        "title": title or f"Issue {n}",
        "body": body,
        "labels": [{"name": name} for name in labels],
        "created_at": ago(days=20),
        "updated_at": ago(days=1),
        "state": "open",
        **who,
        **kw,
    }


def comment(body: str, when: str, who: dict[str, Any] = OWNER, cid: int = 1) -> dict[str, Any]:
    return {"id": cid, "body": body, "created_at": when, **who}


def pull(n: int, *, who: dict[str, Any] = OWNER, **kw: Any) -> dict[str, Any]:
    return {
        "number": n,
        "title": f"PR {n}",
        "body": "",
        "draft": False,
        "created_at": ago(days=3),
        "updated_at": ago(days=1),
        "merged_at": None,
        "head": {"sha": f"sha{n}"},
        **who,
        **kw,
    }


def cost_comment(cost: str | None, unpriced: bool = False, agents: int = 2) -> str:
    data = {
        "cost": cost,
        "unpriced": unpriced,
        "agents": agents,
        "models": {"m": {"input": 100, "output": 20, "cache_read": 1000, "cache_write": 5}},
    }
    return f"{dash.COST_MARK}\nSession cost\n<!-- tik-cost-data {json.dumps(data)} -->\n"


class FakeGh:
    """Maps request paths (without the paging parameters) to invented answers."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.routes: dict[str, Any] = {
            R: {"full_name": "acme/tik"},
            f"{R}/pulls?state=open": [],
            f"{R}/pulls?state=closed&sort=updated&direction=desc": [],
            f"{R}/milestones?state=open": [],
        }
        self.calls: list[str] = []

    def set(self, tail: str, value: Any) -> None:
        self.routes[f"{R}/{tail}"] = value

    def __call__(self, path: str, *args: str) -> Any:
        self.calls.append(path)
        page = re.search(r"[?&]per_page=100&page=(\d+)$", path)
        base = path[: page.start()] if page else path
        if base == f"{R}/issues?state=open":
            return self.issues if not page or page[1] == "1" else []
        single = re.fullmatch(rf"{re.escape(R)}/issues/(\d+)", base)
        if single and f"{R}/issues/{single[1]}" not in self.routes:
            found = [i for i in self.issues if i["number"] == int(single[1])]
            if found:
                return found[0]
        if base in self.routes:
            value = self.routes[base]
            if isinstance(value, list) and page and page[1] != "1":
                return []
            return value
        if "/comments" in base or "/events" in base:
            return []
        if "/commits/heads/" in base:
            raise orc.GhError(1, ["gh", "api", path], "", "gh: No commit found (HTTP 422)")
        if "/pulls?head=" in base:
            return []
        if "/check-runs" in base:
            return {"check_runs": []}
        raise orc.GhError(1, ["gh", "api", path], "", "gh: Not Found (HTTP 404)")


def build(fake: FakeGh, days: int = 30) -> tuple[dict[str, Any], str]:
    data = dash.collect(fake, NOW, days)
    return data, dash.render(data)


def claim(branch: str, when: str, extra: str = "") -> dict[str, Any]:
    return comment(f"Claimed: branch `{branch}`{extra}", when)


# --- Needs you ------------------------------------------------------------------------------

QUESTION = """<!-- tik-question -->
**Question:** Which CPI base should we use?

- **a.** The monthly index
- **b.** The yearly average

**Recommendation:** b, it matches the reports.
"""


def test_needs_you_shows_question_with_recommended_option_and_since():
    fake = FakeGh()
    fake.issues = [issue(5, "needs-maintainer", title="Pick a base")]
    fake.set("issues/5/comments", [comment(QUESTION, ago(days=2))])
    fake.set(
        "issues/5/events",
        [
            {"event": "labeled", "label": {"name": "needs-maintainer"}, "created_at": ago(days=5)},
            {"event": "labeled", "label": {"name": "needs-maintainer"}, "created_at": ago(days=2)},
            {"event": "labeled", "label": {"name": "bug"}, "created_at": ago(hours=1)},
        ],
    )
    data, page = build(fake)
    [item] = data["needs"]
    assert item["since"] == NOW - timedelta(days=2)
    assert item["question"].recommended == "b"
    assert "Which CPI base should we use?" in page
    assert "The yearly average</li>" not in page.split("The monthly index")[0]
    after_b = page.split("<b>b.</b>")[1].split("</li>")[0]
    assert "recommended" in after_b
    assert "recommended" not in page.split("<b>a.</b>")[1].split("</li>")[0]
    assert "it matches the reports." in page
    assert "1 question waits for you" in page  # headline: the count leads
    assert 'class="fig key"><span class="num">1</span>' in page


def test_answered_question_is_not_shown_and_since_falls_back_to_created():
    fake = FakeGh()
    fake.issues = [issue(5, "needs-maintainer")]
    fake.set(
        "issues/5/comments",
        [comment(QUESTION, ago(days=2)), comment("<!-- tik-answer -->\nb", ago(days=1), cid=2)],
    )
    data, page = build(fake)
    assert data["needs"][0]["question"] is None
    assert data["needs"][0]["since"] == NOW - timedelta(days=20)
    assert "Which CPI base" not in page


def test_an_answered_retro_waits_for_its_changes_not_for_an_answer():
    fake = FakeGh()
    fake.issues = [issue(5, "retro", "needs-maintainer", title="Retro, 14/12/2026")]
    answer = comment("<!-- tik-answer -->\nb", ago(days=1), cid=2)
    fake.set("issues/5/comments", [comment(QUESTION, ago(days=2)), answer])
    data, page = build(fake)
    assert (data["needs"], data["summary"]["needs"]) == ([], 0)
    [item] = data["answered"]
    assert (item["number"], item["since"]) == (5, NOW - timedelta(days=1))
    shown = page.split("Answered, not filed yet")[1].split("</ul>")[0]
    assert "#5 Retro, 14/12/2026" in shown
    assert "waits for its approved changes to be filed" in shown


@pytest.mark.parametrize(
    "comments",
    [
        [comment(QUESTION, ago(days=2))],  # not answered
        [comment("<!-- tik-answer -->\nb", ago(days=3)), comment(QUESTION, ago(days=2))],  # again
        [
            comment(QUESTION, ago(days=2)),
            comment("<!-- tik-answer -->\nb", ago(days=1), who=STRANGER),
        ],
        [],  # its question was not posted (or could not be read)
    ],
)
def test_a_retro_without_an_answer_still_needs_the_maintainer(comments):
    fake = FakeGh()
    fake.issues = [issue(5, "retro", "needs-maintainer")]
    fake.set("issues/5/comments", comments)
    data, page = build(fake)
    assert [n["number"] for n in data["needs"]] == [5]
    assert data["answered"] == []
    assert "Answered, not filed yet" not in page


def test_question_from_a_stranger_is_ignored():
    fake = FakeGh()
    fake.issues = [issue(5, "needs-maintainer")]
    fake.set("issues/5/comments", [comment(QUESTION, ago(days=2), who=STRANGER)])
    data, page = build(fake)
    assert data["needs"][0]["question"] is None
    assert "Which CPI base" not in page


def test_on_hold_sorted_oldest_first_after_needs():
    fake = FakeGh()
    fake.issues = [
        issue(7, "on-hold", title="Later hold"),
        issue(8, "on-hold", title="Earlier hold"),
    ]
    fake.set(
        "issues/7/events",
        [{"event": "labeled", "label": {"name": "on-hold"}, "created_at": ago(days=1)}],
    )
    fake.set(
        "issues/8/events",
        [{"event": "labeled", "label": {"name": "on-hold"}, "created_at": ago(days=9)}],
    )
    data, page = build(fake)
    assert [h["number"] for h in data["hold"]] == [8, 7]
    assert page.index("Earlier hold") < page.index("Later hold")
    assert "Nothing waits for you" in page


# --- In progress ----------------------------------------------------------------------------


def progress_fake(claim_age: timedelta, extra: str = "") -> FakeGh:
    fake = FakeGh()
    fake.issues = [issue(11, "in-progress", title="Build it")]
    when = iso(NOW - claim_age)
    fake.set("issues/11/comments", [claim("issue-11", when, extra)])
    return fake


@pytest.mark.parametrize(
    ("age", "state"),
    [
        (timedelta(hours=11), "active"),
        (timedelta(hours=13), "quiet"),
        (timedelta(days=1, hours=23), "quiet"),
        (timedelta(days=2, hours=1), "stale"),
    ],
)
def test_progress_state_follows_last_activity(age, state):
    data, page = build(progress_fake(age))
    [item] = data["progress"]
    assert item["state"] == state
    assert item["branch"] == "issue-11"
    assert item["claimed"] == NOW - age
    assert (f'<span class="badge warn">{state}</span>' in page) == (state == "stale")


@pytest.mark.parametrize("clone", ["", ", clone 0123456789abcdef"])
def test_progress_headless_and_trailing_dot_in_branch(clone: str):
    fake = FakeGh()
    fake.issues = [issue(11, "in-progress")]
    fake.set(
        "issues/11/comments",
        [comment(f"Claimed: branch `issue-11.` {orc.HEADLESS}{clone}.", ago(hours=1))],
    )
    data, page = build(fake)
    assert data["progress"][0]["headless"] is True
    assert data["progress"][0]["branch"] == "issue-11"
    assert ">headless<" in page


def test_progress_released_claim_has_no_branch():
    fake = FakeGh()
    fake.issues = [issue(11, "in-progress")]
    fake.set(
        "issues/11/comments",
        [claim("issue-11", ago(days=4)), comment("Released: stopping", ago(days=3), cid=2)],
    )
    [item] = build(fake)[0]["progress"]
    assert item["branch"] is None
    assert item["state"] == "stale"


def test_progress_linked_pr_with_newest_ci_ok_and_not_listed_twice():
    fake = progress_fake(timedelta(hours=1))
    fake.set(
        "pulls?head={owner}:issue-11&state=open",
        [pull(40, draft=True, head={"sha": "abc"})],
    )
    fake.set(
        "commits/abc/check-runs?check_name=ci-ok",
        {
            "check_runs": [
                {
                    "id": 1,
                    "status": "completed",
                    "conclusion": "failure",
                    "started_at": ago(hours=3),
                },
                {
                    "id": 2,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": ago(hours=1),
                },
            ]
        },
    )
    fake.set("pulls?state=open", [pull(40, head={"sha": "abc"}), pull(41)])
    data, page = build(fake)
    assert data["progress"][0]["pr"] == {"number": 40, "draft": True, "ci": "passed"}
    assert [p["number"] for p in data["prs"]] == [41]
    assert "PR #40 draft" in page


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], "not run"),
        ([{"id": 1, "status": "in_progress", "started_at": ago(hours=1)}], "running"),
        (
            [{"id": 1, "status": "completed", "conclusion": "failure", "started_at": ago(hours=1)}],
            "failed",
        ),
    ],
)
def test_ci_result(runs, expected):
    fake = FakeGh()
    fake.set("commits/z/check-runs?check_name=ci-ok", {"check_runs": runs})
    assert dash.ci_result(fake, "z") == expected
    assert dash.ci_result(fake, None) == "not run"


def test_ci_failed_is_flagged_in_warn_color():
    fake = progress_fake(timedelta(hours=1))
    fake.set("pulls?head={owner}:issue-11&state=open", [pull(40, head={"sha": "abc"})])
    fake.set(
        "commits/abc/check-runs?check_name=ci-ok",
        {"check_runs": [{"id": 1, "status": "completed", "conclusion": "failure"}]},
    )
    page = build(fake)[1]
    assert '<span class="badge warn">ci-ok failed</span>' in page


# --- Up next, samples, no status ------------------------------------------------------------


def test_up_next_order_priority_and_waits_for_open_dependencies():
    fake = FakeGh()
    fake.issues = [
        issue(
            30, "ready", title="Low one", **{}, labels=[{"name": "ready"}, {"name": "priority:low"}]
        ),
        issue(21, "ready", title="Normal newer"),
        issue(20, "ready", title="Normal older", body="## Depends on\n#3 and #4\n"),
        issue(25, "ready", "priority:high", title="Urgent"),
        issue(26, "ready", "in-progress", title="Already claimed"),
        issue(27, "ready", "needs-maintainer", title="Asking"),
        issue(28, "ready", "on-hold", title="Held"),
        issue(29, "ready", title="Stranger's", who=STRANGER),
    ]
    fake.set("issues/3", {"number": 3, "state": "open"})
    fake.set("issues/4", {"number": 4, "state": "closed"})
    fake.set("issues/26/comments", [claim("issue-26", ago(hours=1))])
    data, page = build(fake)
    assert [r["number"] for r in data["ready"]] == [25, 20, 21, 30]
    by = {r["number"]: r for r in data["ready"]}
    assert (
        by[25]["priority"] == "high" and by[30]["priority"] == "low" and by[21]["priority"] is None
    )
    assert by[20]["waits"] == [3]
    assert "waits for #3" in page and "waits for #4" not in page
    assert "Stranger's" not in page
    assert data["hidden_issues"] == 1


def test_sample_and_no_status_lists_and_hidden_count():
    fake = FakeGh()
    fake.issues = [
        issue(50, "needs-sample", title="Wants a report"),
        issue(51, "enhancement", title="Forgot a status"),
        issue(52, "bug", title="Stranger without status", who=STRANGER),
        issue(53, "ready", title="Fine"),
    ]
    data, page = build(fake)
    assert [s["number"] for s in data["sample"]] == [50]
    assert [s["number"] for s in data["no_status"]] == [51]
    assert "Stranger without status" not in page
    assert "1 issue opened by others, hidden." in page


def test_pull_requests_in_issue_list_are_dropped():
    fake = FakeGh()
    fake.issues = [issue(60, "ready", title="A real issue"), issue(61, "ready", pull_request={})]
    assert [r["number"] for r in build(fake)[0]["ready"]] == [60]


# --- Open PRs -------------------------------------------------------------------------------


def test_open_prs_trusted_shown_others_counted_dependabot_separately():
    fake = FakeGh()
    fake.set(
        "pulls?state=open",
        [
            pull(70, title="Mine", draft=True),
            pull(71, who=STRANGER, title="Stranger PR title"),
            pull(72, who=DEPENDABOT, title="Bump a dependency"),
        ],
    )
    data, page = build(fake)
    assert [p["number"] for p in data["prs"]] == [70]
    assert data["hidden_prs"] == 2 and data["dependency_prs"] == 1
    assert "Stranger PR title" not in page and "Bump a dependency" not in page
    assert "2 opened by others, hidden (1 dependency updates)." in page
    assert "ci-ok not run" in page


# --- Finished -------------------------------------------------------------------------------


def merged_fake() -> FakeGh:
    fake = FakeGh()
    pr = pull(
        80,
        title="Add the thing",
        body="Closes #5\nPart of #6. closes #5",
        created_at="2026-12-12T08:00:00Z",
        merged_at="2026-12-12T20:30:00Z",
        updated_at="2026-12-12T20:30:00Z",
    )
    fake.set("pulls?state=closed&sort=updated&direction=desc", [pr])
    fake.set(
        "pulls/80",
        {"additions": 120, "deletions": 30, "changed_files": 7, "commits": 4},
    )
    fake.set(
        "issues/80/events",
        [
            {"event": "ready_for_review", "created_at": "2026-12-12T14:00:00Z"},
            {"event": "ready_for_review", "created_at": "2026-12-12T17:10:00Z"},
        ],
    )
    fake.set(
        "issues/5/comments",
        [
            comment("Claimed: branch `x`", "2026-12-10T02:30:00Z", cid=2),
            comment("Claimed: branch `x`", "2026-12-09T20:30:00Z", cid=1),
            comment("Claimed: spoof", "2026-12-01T00:00:00Z", who=STRANGER, cid=3),
        ],
    )
    return fake


def test_finished_durations_size_closes_and_cost():
    fake = merged_fake()
    fake.set(
        "issues/80/comments",
        [comment(cost_comment("12.345", unpriced=True, agents=3), ago(days=1))],
    )
    data, page = build(fake)
    [d] = data["finished"]
    assert d["to_merge"] == timedelta(hours=12, minutes=30)
    assert d["ready_to_merge"] == timedelta(hours=3, minutes=20)
    # The latest claim before the PR opened (released and claimed again), not the first.
    assert d["claim_to_merge"] == timedelta(days=2, hours=18)
    assert (d["additions"], d["deletions"], d["files"], d["commits"]) == (120, 30, 7, 4)
    assert d["closes"] == [(5, False), (6, True)]
    assert d["cost"]["cost"] == Decimal("12.345")
    assert d["cost"]["tokens"] == 1125
    assert "3h 20m" in page and "12h 30m" in page and "claim to merged 2d 18h" in page
    assert "$12.34" in page or "$12.35" in page
    assert "+ unpriced" in page and "3 agents" in page and "1,125 tokens" in page
    assert "closes <a" in page and "part of <a" in page
    assert "+120 -30 · 7 files · 4 commits" in page
    s = data["summary"]
    assert s["merged"] == 1 and s["priced"] == 1
    assert s["claim_median"] == timedelta(days=2, hours=18)
    assert s["to_merge_median"] == timedelta(hours=12, minutes=30)


def test_ready_falls_back_to_opened_and_no_claim():
    fake = merged_fake()
    fake.set("issues/80/events", [])
    fake.set(
        "pulls?state=closed&sort=updated&direction=desc",
        [
            pull(
                80,
                body="no links",
                created_at="2026-12-12T08:00:00Z",
                merged_at="2026-12-12T09:00:00Z",
                updated_at="2026-12-12T09:00:00Z",
            )
        ],
    )
    data, page = build(fake)
    d = data["finished"][0]
    assert d["ready_to_merge"] == timedelta(hours=1) == d["to_merge"]
    assert d["claim_to_merge"] is None and d["closes"] == []
    assert "No cost recorded" in page
    assert data["summary"]["claim_median"] is None


def test_cost_comment_newest_trusted_wins_bad_json_ignored():
    older = comment(cost_comment("1.00"), ago(days=3), cid=1)
    newer = comment(cost_comment("2.50"), ago(days=2), cid=2)
    assert dash.parse_cost([older, newer])["cost"] == Decimal("2.50")
    bad = comment(f"{dash.COST_MARK}\n<!-- tik-cost-data {{not json -->\n", ago(days=1), cid=3)
    assert dash.parse_cost([older, newer, bad]) is None
    other = comment("a thanks\nno marker here", ago(days=1), cid=4)
    assert dash.parse_cost([older, other])["cost"] == Decimal("1.00")
    quoted = comment(f"see {dash.COST_MARK} inline\n", ago(days=1), cid=5)
    assert dash.parse_cost([quoted]) is None
    nulls = comment(cost_comment(None), ago(days=1), cid=6)
    assert dash.parse_cost([nulls])["cost"] is None
    wrong = comment(f"{dash.COST_MARK}\n<!-- tik-cost-data [1,2] -->\n", ago(days=1), cid=7)
    assert dash.parse_cost([wrong]) is None
    weird = comment(cost_comment("abc"), ago(days=1), cid=8)
    assert dash.parse_cost([weird]) is None
    assert dash.parse_cost([]) is None


def test_cost_comment_from_stranger_is_not_used():
    fake = merged_fake()
    fake.set("issues/80/comments", [comment(cost_comment("99.00"), ago(days=1), who=STRANGER)])
    d = build(fake)[0]["finished"][0]
    assert d["cost"] is None


def test_cost_comment_with_null_cost_renders_no_price():
    fake = merged_fake()
    fake.set("issues/80/comments", [comment(cost_comment(None), ago(days=1))])
    data, page = build(fake)
    assert "no price" in page
    assert data["summary"]["priced"] == 0
    assert data["summary"]["cost"] == Decimal(0)


def test_untrusted_merged_pr_is_counted_not_shown_and_window_cut():
    fake = FakeGh()
    fake.set(
        "pulls?state=closed&sort=updated&direction=desc",
        [
            pull(
                90, who=STRANGER, title="Sneaky PR", merged_at=ago(days=2), updated_at=ago(days=2)
            ),
            pull(91, title="Too old", merged_at=ago(days=40), updated_at=ago(days=40)),
            pull(92, title="Closed unmerged", updated_at=ago(days=3)),
        ],
    )
    fake.set("pulls/91", {})
    data, page = build(fake, days=30)
    assert data["finished"] == []
    assert data["hidden_merged"] == 1
    assert "Sneaky PR" not in page and "Too old" not in page
    assert "1 merged PR opened by others, hidden." in page
    assert "Nothing merged in the last 30 days" in page


def test_window_includes_boundary_and_pages_stop_when_old():
    fake = FakeGh()
    inside = pull(
        93,
        merged_at=iso(NOW - timedelta(days=30)),
        created_at=iso(NOW - timedelta(days=31)),
        updated_at=ago(days=30),
    )
    fake.set("pulls?state=closed&sort=updated&direction=desc", [inside])
    fake.set("pulls/93", {"additions": 1, "deletions": 0, "changed_files": 1, "commits": 1})
    assert [d["number"] for d in build(fake)[0]["finished"]] == [93]
    # 100 entries, the last one older than the window: no second page is asked for
    fake = FakeGh()
    many = [pull(1000 + i, merged_at=ago(days=60), updated_at=ago(days=60)) for i in range(100)]
    fake.set("pulls?state=closed&sort=updated&direction=desc", many)
    build(fake)
    assert not [c for c in fake.calls if c.endswith("page=2") and "closed" in c]


def test_finished_newest_first():
    fake = FakeGh()
    a = pull(94, merged_at=ago(days=5), updated_at=ago(days=5), created_at=ago(days=6))
    b = pull(95, merged_at=ago(days=1), updated_at=ago(days=1), created_at=ago(days=2))
    fake.set("pulls?state=closed&sort=updated&direction=desc", [a, b])
    for n in (94, 95):
        fake.set(f"pulls/{n}", {"additions": 1, "deletions": 1, "changed_files": 1, "commits": 1})
    assert [d["number"] for d in build(fake)[0]["finished"]] == [95, 94]


# --- Weekly, milestones, summary ------------------------------------------------------------


def test_weekly_buckets_are_iso_weeks_with_cost():
    fake = FakeGh()
    this_week = pull(100, merged_at="2026-12-14T01:00:00Z", updated_at="2026-12-14T01:00:00Z")
    sunday = pull(101, merged_at="2026-12-13T23:00:00Z", updated_at="2026-12-13T23:00:00Z")
    monday = pull(102, merged_at="2026-12-07T00:00:00Z", updated_at="2026-12-07T00:00:00Z")
    old = pull(103, merged_at="2026-10-30T12:00:00Z", updated_at="2026-10-30T12:00:00Z")
    fake.set("pulls?state=closed&sort=updated&direction=desc", [this_week, sunday, monday, old])
    for n in (100, 101, 102):
        fake.set(f"pulls/{n}", {"additions": 1, "deletions": 1, "changed_files": 1, "commits": 1})
    fake.set("issues/101/comments", [comment(cost_comment("3.00"), ago(hours=5))])
    fake.set("issues/100/comments", [comment(cost_comment("1.50"), ago(hours=5))])
    fake.set("issues/102/comments", [comment(cost_comment("4.00"), ago(hours=5))])
    data, page = build(fake)
    weeks = data["weekly"]
    assert len(weeks) == 8
    assert weeks[-1]["start"] == datetime(2026, 12, 14, tzinfo=UTC)
    assert weeks[0]["start"] == datetime(2026, 10, 26, tzinfo=UTC)
    assert [w["merged"] for w in weeks] == [1, 0, 0, 0, 0, 0, 2, 1]
    assert weeks[-1]["cost"] == Decimal("1.50")
    assert weeks[-2]["cost"] == Decimal("7.00")
    assert "Week of 07 Dec" in page and "$7.00" in page
    assert 'style="width:100%"' in page
    # only the 30-day window is in the finished list; the October one is only in the weekly buckets
    assert sorted(d["number"] for d in data["finished"]) == [100, 101, 102]


def test_milestones_bar():
    fake = FakeGh()
    fake.set(
        "milestones?state=open",
        [{"number": 4, "title": "Phase <4>", "open_issues": 3, "closed_issues": 1}],
    )
    page = build(fake)[1]
    assert "1 of 4 issues closed" in page
    assert 'style="width:25%"' in page
    assert "https://github.com/acme/tik/milestone/4" in page
    assert "Phase &lt;4&gt;" in page


def test_summary_figures_and_medians():
    fake = FakeGh()
    prs = [
        pull(
            110,
            created_at="2026-12-12T00:00:00Z",
            merged_at="2026-12-12T02:00:00Z",
            updated_at=ago(days=2),
        ),
        pull(
            111,
            created_at="2026-12-11T00:00:00Z",
            merged_at="2026-12-11T06:00:00Z",
            updated_at=ago(days=3),
        ),
        pull(
            112,
            created_at="2026-12-10T00:00:00Z",
            merged_at="2026-12-10T10:00:00Z",
            updated_at=ago(days=4),
        ),
    ]
    fake.set("pulls?state=closed&sort=updated&direction=desc", prs)
    for n in (110, 111, 112):
        fake.set(f"pulls/{n}", {"additions": 1, "deletions": 1, "changed_files": 1, "commits": 1})
    fake.set("issues/110/comments", [comment(cost_comment("2.00"), ago(days=1))])
    fake.set("issues/111/comments", [comment(cost_comment("3.25"), ago(days=1))])
    fake.issues = [issue(1, "ready"), issue(2, "ready"), issue(3, "needs-maintainer")]
    data, page = build(fake)
    s = data["summary"]
    assert (s["needs"], s["ready"], s["merged"], s["priced"]) == (1, 2, 3, 2)
    assert s["cost"] == Decimal("5.25")
    assert s["to_merge_median"] == timedelta(hours=6)
    assert "$5.25" in page and "recorded cost on 2 of 3 merged" in page


# --- Safety and shape -----------------------------------------------------------------------


def test_html_escaping_of_every_value():
    nasty = '<script>alert("x")</script> & "q"'
    fake = FakeGh()
    fake.issues = [
        issue(1, "needs-maintainer", title=nasty),
        issue(2, "in-progress", title=nasty),
        issue(3, "ready", title=nasty),
        issue(4, "on-hold", title=nasty),
        issue(5, "needs-sample", title=nasty),
        issue(6, "bug", title=nasty),
    ]
    fake.set(
        "issues/1/comments",
        [
            comment(
                '<!-- tik-question -->\n**Question:** <b>hi</b> "yo"\n- **a.** <i>opt</i>\n'
                "**Recommendation:** a, <u>why</u>\n",
                ago(days=1),
            )
        ],
    )
    fake.set("issues/2/comments", [claim('x"><script>1</script>', ago(hours=1))])
    fake.set("pulls?state=open", [pull(7, title=nasty)])
    fake.set(
        "pulls?state=closed&sort=updated&direction=desc",
        [pull(8, title=nasty, merged_at=ago(days=1), updated_at=ago(days=1))],
    )
    fake.set("pulls/8", {"additions": 1, "deletions": 1, "changed_files": 1, "commits": 1})
    fake.set(
        "milestones?state=open",
        [{"number": 1, "title": nasty, "open_issues": 1, "closed_issues": 0}],
    )
    page = build(fake)[1]
    body = page.split("<main>")[1].split("<script>")[0]
    assert "<script>alert" not in body and "<b>hi</b>" not in body and "<i>opt</i>" not in body
    assert "<script>1" not in body and "<u>why" not in body
    assert body.count("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; &quot;q&quot;") >= 8
    assert page.count("<script>") == 1  # only the page's own time script


def test_hostile_branch_cannot_break_out_of_the_url():
    fake = progress_fake(timedelta(hours=1))
    fake.routes[f"{R}/pulls?head={{owner}}:issue-11&state=open"] = []
    page = build(fake)[1]
    assert 'href="https://github.com/acme/tik/issues/11"' in page
    assert set(re.findall(r'href="([^"]+)"', page)) <= {
        "https://github.com/acme/tik/issues/11",
        "https://fonts.googleapis.com",
        "https://fonts.googleapis.com/css2?family=Manrope:wght@400;500;700&amp;display=swap",
    }


def test_render_with_everything_empty_and_page_shape():
    data, page = build(FakeGh())
    assert page.startswith("<!DOCTYPE html>")
    assert '<title>tik progress</title>\n<meta name="claude:search" content="' in page
    assert 'name="viewport" content="width=device-width' in page
    assert "Nothing waits for you · 0 in progress" in page
    for line in (
        "Nothing waits for you.",
        "Nothing is in progress.",
        "No issue is ready.",
        "Nothing merged yet.",
        "No open milestone.",
        "No other PR is open.",
    ):
        assert line in page
    assert "Generated from GitHub by scripts/dashboard.py." in page
    assert "the lead session&#x27;s own turns are not counted." in page
    assert "light-dark(" in page and "data-theme=dark" in page
    assert "#ffd84a" in page
    assert "<time datetime=" in page
    assert data["summary"]["cost"] == Decimal(0)


def test_headline_pluralises():
    fake = FakeGh()
    fake.issues = [issue(1, "needs-maintainer"), issue(2, "needs-maintainer")]
    page = build(fake)[1]
    assert "2 questions wait for you · 0 in progress" in page


@pytest.mark.parametrize(
    ("delta", "text"),
    [
        (None, "none"),
        (timedelta(seconds=20), "under 1m"),
        (timedelta(minutes=45), "45m"),
        (timedelta(hours=3, minutes=20), "3h 20m"),
        (timedelta(hours=5), "5h"),
        (timedelta(days=2, hours=4), "2d 4h"),
        (timedelta(days=3), "3d"),
    ],
)
def test_duration_text(delta, text):
    assert dash.duration(delta) == text


def test_main_writes_the_page(tmp_path, monkeypatch):
    fake = FakeGh()
    fake.routes |= merged_fake().routes
    monkeypatch.setattr(orc, "gh_api", fake)
    monkeypatch.setattr(orc, "git_dir", lambda: tmp_path)
    out = tmp_path / "sub" / "index.html"
    assert dash.main(["--out", str(out), "--days", "7"]) == 0
    assert out.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    assert (tmp_path / dash.KEPT).exists()


@pytest.mark.parametrize("error", [OSError("no git"), subprocess.CalledProcessError(128, ["git"])])
def test_main_writes_the_page_without_a_git_directory(tmp_path, monkeypatch, error):
    def git_dir() -> Path:
        raise error

    monkeypatch.setattr(orc, "gh_api", merged_fake())
    monkeypatch.setattr(orc, "git_dir", git_dir)
    out = tmp_path / "index.html"
    assert dash.main(["--out", str(out)]) == 0
    assert [f.name for f in tmp_path.iterdir()] == ["index.html"]


# --- Finished PRs read once (#580) ----------------------------------------------------------

MERGED = "pulls?state=closed&sort=updated&direction=desc"


def two_merged() -> FakeGh:
    """#80, inside the window, and #81, merged before it (only its cost is read)."""
    fake = merged_fake()
    old = pull(81, merged_at=ago(days=40), created_at=ago(days=41), updated_at=ago(days=40))
    fake.set(MERGED, [*fake.routes[f"{R}/{MERGED}"], old])
    fake.set("issues/80/comments", [comment(cost_comment("1.50"), ago(days=1))])
    fake.set("issues/81/comments", [comment(cost_comment("2.50"), ago(days=40))])
    return fake


def about_merged(fake: FakeGh, path: Path | None, days: int = 30) -> tuple[list[str], str]:
    """The requests about single PRs and their issues in one build, and its page."""
    fake.calls.clear()
    page = dash.render(dash.collect(fake, NOW, days, path))
    single = re.compile(rf"{re.escape(R)}/(?:issues|pulls)/\d+")
    return sorted(
        c.split("?")[0].removeprefix(f"{R}/") for c in fake.calls if single.match(c)
    ), page


ALL_80 = ["issues/5/comments", "issues/80/comments", "issues/80/events", "pulls/80"]


def test_an_unchanged_finished_pr_is_read_once_and_the_page_is_the_same(tmp_path):
    fake, path = two_merged(), tmp_path / dash.KEPT
    plain = about_merged(fake, None)[1]
    first, page = about_merged(fake, path)
    assert first == sorted([*ALL_80, "issues/81/comments"])
    again, page_again = about_merged(fake, path)
    assert again == []
    assert plain == page == page_again
    assert "$1.50" in plain and "+120 -30" in plain
    assert [f.name for f in tmp_path.iterdir()] == [dash.KEPT]  # no temporary file is left


def test_a_changed_pr_is_read_again_and_shows_its_new_cost(tmp_path):
    fake, path = two_merged(), tmp_path / dash.KEPT
    about_merged(fake, path)
    fake.routes[f"{R}/{MERGED}"][0]["updated_at"] = ago(hours=1)
    fake.set("issues/80/comments", [comment(cost_comment("9.75"), ago(hours=1))])
    calls, page = about_merged(fake, path)
    assert calls == ALL_80
    assert "$9.75" in page and "$1.50" not in page
    assert about_merged(fake, path) == ([], page)


def test_what_was_read_without_the_details_does_not_stand_in_for_them(tmp_path):
    fake, path = two_merged(), tmp_path / dash.KEPT
    about_merged(fake, path)
    calls, page = about_merged(fake, path, days=45)  # now #81 is inside the window
    assert calls == ["issues/81/comments", "issues/81/events", "pulls/81"]
    assert page == about_merged(fake, None, days=45)[1]


@pytest.mark.parametrize("refused", ALL_80)
def test_a_result_with_a_refused_request_is_not_kept(tmp_path, refused):
    class Refusing(FakeGh):
        refuse = True

        def __call__(self, path: str, *args: str) -> Any:
            if self.refuse and path.split("?")[0] == f"{R}/{refused}":
                self.calls.append(path)
                raise orc.GhError(1, ["gh", "api", path], "", "gh: rate limit (HTTP 403)")
            return super().__call__(path, *args)

    fake, path = Refusing(), tmp_path / dash.KEPT
    fake.routes |= two_merged().routes
    about_merged(fake, path)
    fake.refuse = False
    calls, page = about_merged(fake, path)
    assert calls == ALL_80
    assert page == about_merged(fake, None)[1]
    assert about_merged(fake, path)[0] == []


def test_a_pr_without_a_cost_is_kept(tmp_path):
    fake, path = two_merged(), tmp_path / dash.KEPT
    fake.set("issues/80/comments", [comment("Nice", ago(days=1))])
    about_merged(fake, path)
    calls, page = about_merged(fake, path)
    assert calls == [] and "No cost recorded" in page


def broken(change: Any) -> Any:
    def apply(text: str) -> str:
        saved = json.loads(text)
        change(saved)
        return json.dumps(saved)

    return apply


@pytest.mark.parametrize(
    "spoil",
    [
        lambda text: "",
        lambda text: text[:-20],
        lambda text: "[]",
        broken(lambda s: s.update(format=0)),
        broken(lambda s: s.pop("format")),
        broken(lambda s: s.update(repo="acme/other")),
        broken(lambda s: s.update(pulls=[1])),
        broken(lambda s: s.update(pulls=dict.fromkeys(s["pulls"]))),
        broken(lambda s: [e.update(facts={}) for e in s["pulls"].values()]),
        broken(lambda s: [e.update(facts={"cost": "x"}) for e in s["pulls"].values()]),
        broken(lambda s: [e["facts"].update(cost=None) for e in s["pulls"].values()]),
    ],
)
def test_a_broken_or_foreign_file_is_ignored_and_replaced(tmp_path, spoil):
    fake, path = two_merged(), tmp_path / dash.KEPT
    first, page = about_merged(fake, path)
    path.write_text(spoil(path.read_text()))
    assert about_merged(fake, path) == (first, page)
    assert about_merged(fake, path) == ([], page)


def test_a_change_to_whose_text_counts_reads_everything_again(tmp_path, monkeypatch):
    fake, path = two_merged(), tmp_path / dash.KEPT
    fake.routes[f"{R}/issues/80/comments"][0]["author_association"] = "MEMBER"
    first, page = about_merged(fake, path)
    assert "$1.50" in page
    monkeypatch.setattr(orc, "TRUSTED", {"OWNER"})
    calls, page = about_merged(fake, path)
    assert calls == first and "$1.50" not in page


def test_a_file_that_is_not_text_is_ignored(tmp_path):
    fake, path = two_merged(), tmp_path / dash.KEPT
    path.write_bytes(b"\xff\xfe\x00")
    assert len(about_merged(fake, path)[0]) == 5
    assert about_merged(fake, path)[0] == []


def test_a_file_that_cannot_be_written_only_costs_the_requests(tmp_path, capsys):
    fake, path = two_merged(), tmp_path / "missing" / dash.KEPT
    first, page = about_merged(fake, path)
    assert page == about_merged(fake, None)[1]
    assert about_merged(fake, path)[0] == first
    assert "can't keep what was read" in capsys.readouterr().err


def test_a_failed_rename_leaves_no_temporary_file(tmp_path):
    path = tmp_path / dash.KEPT
    path.mkdir()  # a file can't replace a folder
    about_merged(two_merged(), path)
    assert [f.name for f in tmp_path.iterdir()] == [dash.KEPT]


def test_a_pr_no_longer_listed_is_dropped(tmp_path):
    fake, path = two_merged(), tmp_path / dash.KEPT
    about_merged(fake, path)
    assert set(json.loads(path.read_text())["pulls"]) == {"80 full", "81 cost"}
    fake.routes[f"{R}/{MERGED}"].pop()
    about_merged(fake, path)
    assert set(json.loads(path.read_text())["pulls"]) == {"80 full"}


def test_long_text_is_cut_at_a_word() -> None:
    assert dash.cut("short", 10) == "short"
    assert dash.cut("one two three four", 12) == "one two…"
    assert dash.waiting(0) == "Nothing waits for you"
    assert dash.waiting(1) == "1 question waits for you"
    assert dash.waiting(3) == "3 questions wait for you"


def test_a_refused_lookup_leaves_out_its_detail_not_the_page():
    class Flaky(FakeGh):
        def __call__(self, path: str, *args: str) -> Any:
            if path.startswith((f"{R}/pulls/80", f"{R}/issues/80/comments", f"{R}/issues/7/")):
                raise orc.GhError(1, ["gh", "api", path], "", "gh: Server Error (HTTP 502)")
            return super().__call__(path, *args)

    fake = Flaky()
    base = merged_fake()
    fake.routes |= base.routes
    fake.issues = [issue(7, "in-progress"), issue(8, "needs-maintainer")]
    data, page = build(fake)
    [d] = data["finished"]
    assert d["cost"] is None and d["additions"] is None
    assert d["to_merge"] == timedelta(hours=12, minutes=30)
    [p] = data["progress"]
    assert p["branch"] is None and p["last"] is None
    assert "Issue 7" in page and "Issue 8" in page


@pytest.mark.parametrize("raw", ["1e999999", "-5", "NaN", "Infinity"])
def test_a_cost_out_of_range_is_ignored(raw):
    body = cost_comment(raw)
    assert dash.parse_cost([comment(body, ago(days=1))]) is None


def test_reads_what_pr_cost_writes():
    cost_spec = importlib.util.spec_from_file_location("pr_cost_rt", SCRIPTS / "pr_cost.py")
    assert cost_spec is not None and cost_spec.loader is not None
    pr_cost = importlib.util.module_from_spec(cost_spec)
    sys.modules[cost_spec.name] = pr_cost
    cost_spec.loader.exec_module(pr_cost)
    found = [
        pr_cost.Message("a", "agent-1", "sonnet", 10, 20, 30, 40),
        pr_cost.Message("b", "agent-2", "opus", 1, 2, 3, 4),
    ]
    priced = pr_cost.comment_body(found, {"sonnet": {"input": 1_000_000.0}})
    got = dash.parse_cost([comment(priced, ago(days=1))])
    assert got == {"cost": Decimal("10.00"), "unpriced": True, "agents": 2, "tokens": 110}
    # No model priced: no cost, so the PR isn't counted as costing $0.
    none = pr_cost.comment_body(found, {})
    assert dash.parse_cost([comment(none, ago(days=1))])["cost"] is None
