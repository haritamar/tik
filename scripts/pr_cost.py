#!/usr/bin/env python3
"""Token use of the Claude Code work done in one worktree (one PR), from the local transcripts.

Reads ~/.claude/projects/*/**.jsonl (sessions and their subagents), keeps the transcripts whose
first message names the worktree's path (the agents briefed to work in it: implementer, reviewers,
fix rounds), de-duplicates their messages, and totals tokens per model and per agent. Prints
counts only, never message content. Cost is shown for the models listed in
scripts/model_prices.json (USD per million tokens, filled in by the maintainer); others show tokens only.

Usage:
  pr_cost.py --summary                         # every worktree (PR or task) found, by cost
  pr_cost.py ../tik-name                       # one worktree in detail
  pr_cost.py ../tik-name --pr 84 --title "Home chart zoom" --append   # add a line to the ledger
  pr_cost.py ../tik-name --comment             # a comment for the PR (ship-pr, step 6)

--comment prints only a PR comment (nothing, and exit 1, when no agent was found): a
`<!-- tik-cost -->` marker, a line of machine-readable totals (`<!-- tik-cost-data {...} -->`, which
scripts/dashboard.py reads) and the summary. The session that merges posts it on its PR, so the
cost outlives the machine (or cloud container) that did the work.

The ledger is an optional Markdown file with a line per PR: docs/COSTS.md where a checkout has one,
or any file named with --ledger (created when missing).

So brief every agent with the worktree's absolute path. Covers this machine's Claude Code sessions
only; the lead's own turns (it isn't briefed with a path) are not counted.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LEDGER = REPO / "docs" / "COSTS.md"  # optional
PRICES_FILE = REPO / "scripts" / "model_prices.json"
TRANSCRIPTS = Path.home() / ".claude" / "projects"
KINDS = ("input", "output", "cache_read", "cache_write")
# Ids and model names reach the output; anything else from a transcript never does.
SAFE = re.compile(r"[\w.\-]{1,80}")
CACHE_5M = 1.25  # a 5-minute cache write costs 1.25x input; the price file's cache_write is 1-hour

HEADER = (
    "| PR | Date | Title | Agents | Models (tokens: in / out / cache read / cache write) | Cost |\n"
    "| --- | --- | --- | --- | --- | --- |\n"
)


@dataclass(frozen=True)
class Message:
    key: str  # the message id: a streamed message is written several times
    agent: str  # a subagent's id, else the transcript file's name
    model: str
    input: int
    output: int
    cache_read: int
    cache_write: int
    cache_write_5m: int = 0  # the part of cache_write written with the 5-minute TTL


def first_prompt(lines: list[str]) -> str:
    """The text of a transcript's first user message: for a subagent, the brief it was given."""
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") != "user":
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                str(block.get("text", "")) for block in content if isinstance(block, dict)
            )
        return ""
    return ""


def messages(lines: Iterable[str], agent: str) -> Iterator[Message]:
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            continue
        usage = message.get("usage")
        model = message.get("model")
        if not isinstance(usage, dict) or not isinstance(model, str) or model.startswith("<"):
            continue
        breakdown = usage.get("cache_creation")
        five = breakdown.get("ephemeral_5m_input_tokens") if isinstance(breakdown, dict) else 0
        yield Message(
            key=str(message.get("id") or entry.get("uuid")),
            agent=safe(str(entry.get("agentId") or agent)),
            model=safe(model),
            input=int(usage.get("input_tokens") or 0),
            output=int(usage.get("output_tokens") or 0),
            cache_read=int(usage.get("cache_read_input_tokens") or 0),
            cache_write=int(usage.get("cache_creation_input_tokens") or 0),
            cache_write_5m=int(five or 0),
        )


def safe(text: str) -> str:
    return text if SAFE.fullmatch(text) else "unknown"


def main_checkout() -> Path | None:
    """The repository's main checkout (its brief paths name it too, but it isn't a PR)."""
    try:
        common = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return Path(common).parent.resolve()


def first_worktree(prompt: str, parent: Path, skip: Path | None) -> str | None:
    """The first sibling worktree path a brief names (`<parent>/<name>`, whole names only), the
    main checkout aside: a brief that names several is counted once, for the first."""
    pattern = re.escape(str(parent)) + r"/([\w\-]+(?:\.[\w\-]+)*)(?![\w\-])"
    for found in re.finditer(pattern, prompt):
        path = str(parent / found.group(1))
        if skip is None or path != str(skip):
            return path
    return None


def collect(root: Path, worktree: Path, skip: Path | None = None) -> list[Message]:
    """Every distinct message of the transcripts (sessions and subagents) whose first message
    names the worktree's path first among the sibling worktrees, i.e. the agents briefed to
    work in it. `skip`: the main checkout, which briefs name as the repo.

    Not by working directory: Claude Code records the directory a session started in, and an
    agent that `cd`s into a worktree is still recorded in the main checkout."""
    target = worktree.resolve()
    seen: dict[str, Message] = {}
    for path in sorted(root.glob("**/*.jsonl")):
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if first_worktree(first_prompt(lines), target.parent, skip) != str(target):
            continue
        for found in messages(lines, path.stem):
            seen[found.key] = found  # the last copy of a streamed message is the full one
    return list(seen.values())


def collect_all(root: Path, parent: Path, skip: Path | None = None) -> dict[str, list[Message]]:
    """Every transcript grouped by the worktree its brief names first (as `collect`), whatever
    the task: a PR, a phase, or a one-off. Transcripts naming none are left out."""
    groups: dict[str, dict[str, Message]] = defaultdict(dict)
    for path in sorted(root.glob("**/*.jsonl")):
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        found = first_worktree(first_prompt(lines), parent, skip)
        if found is None:
            continue
        name = safe(Path(found).name)
        for m in messages(lines, path.stem):
            groups[name][m.key] = m
    return {name: list(seen.values()) for name, seen in groups.items()}


def overview(groups: dict[str, list[Message]], prices: dict[str, dict[str, float]]) -> str:
    """One line per worktree, most expensive first, then the total and the total per model."""
    rows = []
    for name, found in groups.items():
        per_model = totals(found, "model")
        dollars, unpriced = cost(per_model, prices)
        out = sum(t["output"] for t in per_model.values())
        read = sum(t["cache_read"] for t in per_model.values())
        rows.append((dollars, name, len(totals(found, "agent")), out, read, bool(unpriced)))
    rows.sort(key=lambda r: (-r[0], r[1]))
    lines = [f"{'worktree':<28} {'agents':>6} {'output':>11} {'cache read':>13} {'cost':>9}"]
    for dollars, name, agents, out, read, unpriced in rows:
        mark = "+" if unpriced else ""
        lines.append(f"{name:<28} {agents:>6} {out:>11,} {read:>13,} {f'${dollars:,.2f}':>9}{mark}")
    everything = [m for found in groups.values() for m in found]
    per_model = totals(everything, "model")
    dollars, unpriced = cost(per_model, prices)
    lines.append(
        f"total: ${dollars:,.2f}" + (f" (no price for {', '.join(unpriced)})" if unpriced else "")
    )
    lines += [f"  {m}: {fmt(t)}" for m, t in sorted(per_model.items())]
    lines.append(
        "Agents briefed with a worktree only (lead sessions and other transcripts aren't counted), "
        "list prices, unpriced models as $0 (+) (on a subscription: an "
        "API-equivalent estimate). Transcripts expire, so older work is missing"
        + (f": see {LEDGER}." if LEDGER.is_file() else ".")
    )
    return "\n".join(lines)


def totals(found: Iterable[Message], by: str) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = defaultdict(lambda: dict.fromkeys(KINDS, 0))
    for m in found:
        row = out[m.model if by == "model" else m.agent]
        for kind in KINDS:
            row[kind] += getattr(m, kind)
        row["cache_write_5m"] = row.get("cache_write_5m", 0) + m.cache_write_5m
    return dict(out)


def load_prices(path: Path | None = None) -> dict[str, dict[str, float]]:
    try:
        raw = json.loads((path or PRICES_FILE).read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, dict) and not k.startswith("_")}


def cost(
    per_model: dict[str, dict[str, int]], prices: dict[str, dict[str, float]]
) -> tuple[float, list[str]]:
    """Dollars for the priced models, and the models that have no price."""
    total, unpriced = 0.0, []
    for model, tokens in per_model.items():
        price = prices.get(model)
        if price is None:
            unpriced.append(model)
            continue
        total += sum(tokens[k] * float(price.get(k, 0)) for k in KINDS) / 1_000_000
        # 5-minute writes are cheaper than the 1-hour rate the table lists.
        five = tokens.get("cache_write_5m", 0)
        total -= (
            five
            * (float(price.get("cache_write", 0)) - CACHE_5M * float(price.get("input", 0)))
            / 1_000_000
        )
    return total, sorted(unpriced)


def fmt(tokens: dict[str, int]) -> str:
    return " / ".join(f"{tokens[k]:,}" for k in KINDS)


def summary(found: list[Message], prices: dict[str, dict[str, float]]) -> str:
    per_model = totals(found, "model")
    lines = [f"{len(found)} messages, {len(totals(found, 'agent'))} agents"]
    lines.append("by model (in / out / cache read / cache write):")
    lines += [f"  {m}: {fmt(t)}" for m, t in sorted(per_model.items())]
    lines.append("by agent:")
    lines += [f"  {a}: {fmt(t)}" for a, t in sorted(totals(found, "agent").items())]
    dollars, unpriced = cost(per_model, prices)
    lines.append(
        f"cost: ${dollars:,.2f}" + (f" (no price for {', '.join(unpriced)})" if unpriced else "")
    )
    return "\n".join(lines)


def ledger_line(
    pr: str, title: str, found: list[Message], prices: dict[str, dict[str, float]], today: date
) -> str:
    per_model = totals(found, "model")
    dollars, unpriced = cost(per_model, prices)
    models = "<br>".join(f"{m}: {fmt(t)}" for m, t in sorted(per_model.items())) or "none found"
    shown = f"${dollars:,.2f}" + (" + unpriced" if unpriced else "") if per_model else "-"
    agents = len(totals(found, "agent"))
    title = title.replace("|", "/").replace("\n", " ")
    return f"| #{pr} | {today.isoformat()} | {title} | {agents} | {models} | {shown} |\n"


COST_MARK = "<!-- tik-cost -->"


def comment_body(found: list[Message], prices: dict[str, dict[str, float]]) -> str:
    """The PR comment: the marker, the totals as JSON in an HTML comment (not shown on GitHub),
    then the summary for people. Counts and model names only, like every other output here."""
    per_model = totals(found, "model")
    dollars, unpriced = cost(per_model, prices)
    data = {
        "cost": f"{dollars:.2f}" if len(unpriced) < len(per_model) else None,  # None: no price
        "unpriced": bool(unpriced),
        "agents": len(totals(found, "agent")),
        "models": {m: {k: t[k] for k in KINDS} for m, t in sorted(per_model.items())},
    }
    shown = f"${dollars:,.2f}" + (" + unpriced models" if unpriced else "")
    if data["cost"] is None:
        shown = "no price for " + ", ".join(unpriced) if unpriced else "none"
    lines = [
        COST_MARK,
        f"<!-- tik-cost-data {json.dumps(data, sort_keys=True)} -->",
        f"**Claude token use:** {data['agents']} agents, {shown} (scripts/pr_cost.py; the lead's"
        " own turns are not counted)",
        "",
        *(
            f"- {m}: {fmt(t)} (in / out / cache read / cache write)"
            for m, t in data["models"].items()
        ),
    ]
    return "\n".join(lines).rstrip() + "\n"


def append(line: str, ledger: Path) -> None:
    if not ledger.exists():
        ledger.write_text(f"# Claude token use per PR\n\nSee scripts/pr_cost.py.\n\n{HEADER}")
    if line.split("|")[1] in {
        row.split("|")[1] for row in ledger.read_text().splitlines() if row.startswith("| #")
    }:
        raise SystemExit(f"{line.split('|')[1].strip()} is already in {ledger}")
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(line)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("worktree", type=Path, nargs="?")
    parser.add_argument("--summary", action="store_true", help="every worktree found, by cost")
    parser.add_argument("--pr")
    parser.add_argument("--title", default="")
    parser.add_argument("--append", action="store_true", help="add a line to the ledger")
    parser.add_argument("--comment", action="store_true", help="print only a comment for the PR")
    parser.add_argument(
        "--ledger", type=Path, help="the ledger file (default: docs/COSTS.md, where it exists)"
    )
    parser.add_argument("--transcripts", type=Path, default=TRANSCRIPTS)
    args = parser.parse_args(argv)
    prices = load_prices()
    checkout = main_checkout()
    if args.summary:
        parent = (checkout or REPO).parent
        print(overview(collect_all(args.transcripts, parent, checkout), prices))
        return 0
    if args.worktree is None:
        parser.error("name a worktree, or use --summary")
    found = collect(args.transcripts, args.worktree, checkout)
    if not found:
        print("warning: no agent named this worktree's absolute path in its brief", file=sys.stderr)
    if args.comment:
        if not found:
            return 1  # nothing to post: an empty record would hide an earlier one
        print(comment_body(found, prices), end="")
        return 0
    print(summary(found, prices))
    if args.append:
        if not args.pr:
            parser.error("--append needs --pr")
        ledger = args.ledger or (LEDGER if LEDGER.is_file() else None)
        if ledger is None:
            print("no ledger file here, so no line was added: name one with --ledger")
            return 0
        append(ledger_line(args.pr, args.title, found, prices, date.today()), ledger)
        print(f"added to {ledger}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
