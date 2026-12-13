"""The per-PR token ledger (scripts/pr_cost.py), on invented transcripts."""

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pr_cost.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pr_cost", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


cost = load_script()
TREE = "/work/tik-demo"


def user(text: object) -> dict[str, object]:
    return {"type": "user", "message": {"role": "user", "content": text}}


def reply(key: str, model: str, i: int, o: int, r: int, w: int, agent: str | None = None):
    entry: dict[str, object] = {
        "type": "assistant",
        "message": {
            "id": key,
            "model": model,
            "usage": {
                "input_tokens": i,
                "output_tokens": o,
                "cache_read_input_tokens": r,
                "cache_creation_input_tokens": w,
            },
        },
    }
    if agent:
        entry["agentId"] = agent
    return entry


def write(path: Path, entries: list[object], extra: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n" + extra)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    # An implementer briefed with the worktree (its streamed message is written twice), a
    # reviewer briefed with it as a list of blocks, and an unrelated agent and session.
    write(
        tmp_path / "s1" / "subagents" / "agent-impl.jsonl",
        [
            user(f"Work only in {TREE}."),
            reply("m1", "sonnet", 1, 10, 100, 1000, "impl"),
            reply("m1", "sonnet", 1, 50, 100, 1000, "impl"),
            reply("m2", "sonnet", 2, 20, 200, 0, "impl"),
        ],
        extra="not json\n",
    )
    write(
        tmp_path / "s1" / "subagents" / "agent-rev.jsonl",
        [
            user([{"type": "text", "text": f"Review {TREE}"}, {"type": "image"}]),
            reply("m3", "opus", 3, 30, 300, 0, "rev"),
            {"type": "assistant", "message": {"id": "x", "model": "<synthetic>", "usage": {}}},
            {"type": "assistant", "message": "odd"},
            {"type": "attachment"},
        ],
    )
    write(
        tmp_path / "s1" / "subagents" / "agent-other.jsonl",
        [user("Work in /work/tik-other."), reply("m4", "sonnet", 9, 9, 9, 9, "other")],
    )
    write(tmp_path / "s2.jsonl", [{"type": "summary"}, user(5), reply("m5", "opus", 1, 1, 1, 1)])
    return tmp_path


def test_collects_only_the_agents_briefed_with_the_worktree(root: Path) -> None:
    found = cost.collect(root, Path(TREE))
    assert sorted(m.key for m in found) == ["m1", "m2", "m3"]
    by_agent = cost.totals(found, "agent")
    # The streamed message counts once, as its last copy.
    assert {k: by_agent["impl"][k] for k in cost.KINDS} == {
        "input": 3,
        "output": 70,
        "cache_read": 300,
        "cache_write": 1000,
    }
    assert by_agent["rev"]["output"] == 30
    assert cost.totals(found, "model")["opus"]["cache_read"] == 300
    # A worktree nobody was briefed with has nothing.
    assert cost.collect(root, Path("/work/tik-none")) == []


def test_a_session_without_an_agent_id_is_named_after_its_file(root: Path) -> None:
    write(root / "sess.jsonl", [user(f"Fresh session in {TREE}"), reply("m6", "opus", 1, 1, 1, 1)])
    found = cost.collect(root, Path(TREE))
    assert "sess" in cost.totals(found, "agent")


def test_cost_uses_the_price_table_and_names_the_unpriced(root: Path) -> None:
    per_model = cost.totals(cost.collect(root, Path(TREE)), "model")
    prices = {"sonnet": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75}}
    dollars, unpriced = cost.cost(per_model, prices)
    expected = (3 * 3.0 + 70 * 15.0 + 300 * 0.3 + 1000 * 3.75) / 1_000_000
    assert dollars == pytest.approx(expected)
    assert unpriced == ["opus"]
    assert cost.cost(per_model, {}) == (0.0, ["opus", "sonnet"])


def test_prices_file_ignores_notes_and_survives_garbage(tmp_path: Path) -> None:
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"_note": "x", "m": {"input": 1}, "bad": 3}))
    assert cost.load_prices(path) == {"m": {"input": 1}}
    path.write_text("{")
    assert cost.load_prices(path) == {}
    assert cost.load_prices(tmp_path / "missing.json") == {}


def test_summary_and_ledger_line(root: Path) -> None:
    found = cost.collect(root, Path(TREE))
    prices = {"sonnet": {"input": 1.0}}
    text = cost.summary(found, prices)
    assert "3 messages, 2 agents" in text and "no price for opus" in text
    line = cost.ledger_line("84", "Chart", found, prices, date(2026, 11, 20))
    assert line.startswith("| #84 | 2026-11-20 | Chart | 2 |")
    assert "sonnet: 3 / 70 / 300 / 1,000" in line and line.endswith("+ unpriced |\n")
    assert cost.ledger_line("1", "t", [], {}, date(2026, 1, 1)).endswith("none found | - |\n")


def test_append_creates_the_ledger_then_adds_lines(tmp_path: Path) -> None:
    ledger = tmp_path / "COSTS.md"
    cost.append("| #1 |\n", ledger)
    cost.append("| #2 |\n", ledger)
    text = ledger.read_text()
    assert text.startswith("# Claude token use per PR") and cost.HEADER in text
    assert text.endswith("| #1 |\n| #2 |\n")


def test_main_prints_and_appends(root: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cost, "LEDGER", tmp_path / "L.md")
    monkeypatch.setattr(cost, "PRICES_FILE", tmp_path / "none.json")
    args = [TREE, "--transcripts", str(root)]
    assert cost.main(args) == 0
    assert "3 messages" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cost.main([*args, "--append"])
    named = [*args, "--append", "--pr", "7", "--title", "Demo", "--ledger", str(tmp_path / "L.md")]
    assert cost.main(named) == 0
    assert "| #7 |" in (tmp_path / "L.md").read_text()
    # A ledger already there is the default.
    assert cost.main([*args, "--append", "--pr", "8", "--title", "Next"]) == 0
    assert "| #8 |" in (tmp_path / "L.md").read_text()


def test_the_ledger_is_optional(root: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    ledger = tmp_path / "none.md"
    monkeypatch.setattr(cost, "LEDGER", ledger)
    monkeypatch.setattr(cost, "PRICES_FILE", tmp_path / "none.json")
    assert cost.main([TREE, "--transcripts", str(root), "--append", "--pr", "7"]) == 0
    out = capsys.readouterr().out
    assert "3 messages" in out and "no ledger file here" in out and not ledger.exists()
    assert cost.overview({}, {}).endswith("older work is missing.")
    ledger.write_text("x")
    assert cost.overview({}, {}).endswith(f"older work is missing: see {ledger}.")


def test_a_sibling_worktree_with_a_longer_name_is_not_this_one(tmp_path: Path) -> None:
    write(tmp_path / "a.jsonl", [user(f"Work in {TREE}-v2 only."), reply("m", "opus", 1, 1, 1, 1)])
    write(tmp_path / "b.jsonl", [user(f"Work in {TREE}."), reply("n", "opus", 1, 1, 1, 1)])
    assert [m.key for m in cost.collect(tmp_path, Path(TREE))] == ["n"]
    assert [m.key for m in cost.collect(tmp_path, Path(TREE + "-v2"))] == ["m"]


def test_a_brief_naming_several_worktrees_counts_for_the_first_only(tmp_path: Path) -> None:
    brief = f"Repo /work/tik; the PR is {TREE}; compare with /work/tik-other."
    write(tmp_path / "a.jsonl", [user(brief), reply("m", "opus", 1, 1, 1, 1)])
    main = Path("/work/tik")
    assert [m.key for m in cost.collect(tmp_path, Path(TREE), main)] == ["m"]
    assert cost.collect(tmp_path, Path("/work/tik-other"), main) == []
    # Without knowing the main checkout, the repo path itself would be the first.
    assert cost.collect(tmp_path, Path(TREE)) == []


def test_five_minute_cache_writes_cost_less(tmp_path: Path) -> None:
    entry = reply("m", "opus", 0, 0, 0, 1_000_000)
    entry["message"]["usage"]["cache_creation"] = {  # type: ignore[index]
        "ephemeral_5m_input_tokens": 400_000,
        "ephemeral_1h_input_tokens": 600_000,
    }
    write(tmp_path / "a.jsonl", [user(f"In {TREE}"), entry])
    per_model = cost.totals(cost.collect(tmp_path, Path(TREE)), "model")
    dollars, _ = cost.cost(per_model, {"opus": {"input": 4.0, "cache_write": 8.0}})
    assert dollars == pytest.approx(0.6 * 8.0 + 0.4 * 4.0 * 1.25)


def test_odd_ids_and_titles_never_reach_the_output(tmp_path: Path) -> None:
    write(
        tmp_path / "a.jsonl", [user(f"In {TREE}"), reply("m", "a secret | text", 1, 1, 1, 1, "x y")]
    )
    found = cost.collect(tmp_path, Path(TREE))
    assert {m.model for m in found} == {"unknown"} and {m.agent for m in found} == {"unknown"}
    line = cost.ledger_line("9", "a | b", found, {}, date(2026, 1, 1))
    assert "a / b" in line and line.count("|") == 7


def test_the_same_pr_is_not_appended_twice(tmp_path: Path) -> None:
    ledger = tmp_path / "COSTS.md"
    cost.append("| #5 | x |\n", ledger)
    with pytest.raises(SystemExit):
        cost.append("| #5 | y |\n", ledger)


def test_the_committed_price_file_prices_the_current_models() -> None:
    prices = cost.load_prices()
    for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1"):
        assert set(prices[model]) == set(cost.KINDS)


def test_summary_groups_every_worktree_by_cost(tmp_path: Path) -> None:
    write(
        tmp_path / "a.jsonl",
        [user("Repo /work/tik; work in /work/tik-a."), reply("1", "opus", 0, 1_000_000, 0, 0)],
    )
    write(
        tmp_path / "b.jsonl", [user("Work in /work/tik-b."), reply("2", "opus", 0, 2_000_000, 0, 0)]
    )
    write(tmp_path / "c.jsonl", [user("No worktree here."), reply("3", "opus", 0, 9, 0, 0)])
    groups = cost.collect_all(tmp_path, Path("/work"), Path("/work/tik"))
    assert sorted(groups) == ["tik-a", "tik-b"]
    text = cost.overview(groups, {"opus": {"output": 1.0}})
    lines = text.splitlines()
    assert lines[1].startswith("tik-b") and lines[2].startswith("tik-a")
    assert "total: $3.00" in text


def test_main_summary_needs_no_worktree(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cost, "main_checkout", lambda: Path("/work/tik"))
    write(tmp_path / "a.jsonl", [user("In /work/tik-a."), reply("1", "opus", 1, 1, 1, 1)])
    assert cost.main(["--summary", "--transcripts", str(tmp_path)]) == 0
    assert "tik-a" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cost.main(["--transcripts", str(tmp_path)])


def test_comment_carries_the_totals_for_the_dashboard(root: Path) -> None:
    found = cost.collect(root, Path(TREE))
    body = cost.comment_body(found, {"sonnet": {"input": 1_000_000.0}})
    lines = body.splitlines()
    assert lines[0] == cost.COST_MARK
    data = json.loads(lines[1].removeprefix("<!-- tik-cost-data ").removesuffix(" -->"))
    assert data["cost"] == "3.00" and data["unpriced"] is True and data["agents"] == 2
    assert data["models"]["sonnet"] == {
        "input": 3,
        "output": 70,
        "cache_read": 300,
        "cache_write": 1000,
    }
    assert "2 agents, $3.00 + unpriced models" in body
    assert "- sonnet: 3 / 70 / 300 / 1,000" in body
    empty = cost.comment_body([], {})
    assert '"cost": null' in empty and "0 agents, none" in empty
    unpriced = cost.comment_body(found, {})
    assert '"cost": null' in unpriced and "no price for opus, sonnet" in unpriced


def test_main_comment_prints_only_the_comment(root: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cost, "PRICES_FILE", Path("/nonexistent.json"))
    assert cost.main([TREE, "--transcripts", str(root), "--comment"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(cost.COST_MARK + "\n") and "messages" not in out
    # No agent named this worktree: nothing to post, and a failing exit.
    assert cost.main(["/work/elsewhere", "--transcripts", str(root), "--comment"]) == 1
    assert capsys.readouterr().out == ""
