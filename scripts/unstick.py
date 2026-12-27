#!/usr/bin/env python3
"""What a session that looks into stuck work may do (#519), and nothing else.

  unstick.py facts N                                      # what holds issue N, in one place
  unstick.py sections N [--touches PATHS] [--depends NUMBERS]
  unstick.py cause N --title TITLE < BODY                 # an issue for a fault in the tooling
  unstick.py end N requeue|leave|hand-over < TEXT         # always last: what was found

`scripts/orchestrate.py` notices the stuck issue, marks it with a comment (STUCK_MARK) and starts
the session, which may run no other command that writes. Every command here acts only on an issue
whose attempt is open: marked, not ended, and no older than the session's time limit. `end` closes
it, so an issue is looked into once, and a second `end`, or anything after it, is refused.

- `sections` rewrites `## Touches` and `## Depends on` from plain lists, refuses what the check
  would, and says on the issue what they were.
- `cause` opens one issue at most per attempt, labelled `needs-maintainer`: only the maintainer
  makes it `ready`.
- `end requeue` releases the issue's claim if it is dead, takes `needs-maintainer` off and labels it
  `ready`, so the orchestrator starts a worker again. It refuses while a question on the issue is
  open, while it is on hold, and while a session or a claim may be live.

Texts are public, so one that names another repository or a path on this machine is refused.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import orchestrate as orc
import retro

R = "repos/{owner}/{repo}"
TEXT_LIMIT = 4000  # characters
PATH = re.compile(r"[\w.@-][\w.@/-]*")
CAUSE_SECTIONS = ("What and why", "Done when", "Touches", "Depends on")
DEAD = "the session looking into this issue found no one behind the claim."
ENDS = {
    "requeue": "Back in the queue: a new worker can start on it.",
    "leave": "Left as it is: it waits for a good reason.",
    "hand-over": "For the maintainer to look at.",
}


class RefusedError(Exception):
    """An action that isn't allowed here, and why."""


def replace_section(body: str, heading: str, text: str) -> str:
    """The body with `## heading` holding `text`, all else as it was. A missing section goes
    before `## Depends on`, or at the end."""
    match = orc.find_section(body, heading)
    if match:
        rest = body[match.end(1) :]
        return f"{body[: match.start(1)]}\n{text}\n" + (f"\n{rest}" if rest else "")
    new = f"## {heading}\n{text}\n"
    if after := re.search(r"^##\s+Depends on\s*$", body, re.MULTILINE | re.IGNORECASE):
        return f"{body[: after.start()]}{new}\n{body[after.start() :]}"
    return f"{body.rstrip()}\n\n{new}"


class Unstick:
    def __init__(
        self,
        number: int,
        gh: orc.Gh = orc.gh_api,
        runner: orc.Runner | None = None,
        others: Iterable[str] = (),
    ) -> None:
        self.number = number
        self.gh = gh
        self.runner = runner or orc.Runner(argparse.Namespace(claude="claude"), gh)
        self.others = list(others)  # other repositories' names, never to be written
        self.path = f"{R}/issues/{number}"

    def read(self) -> tuple[orc.Issue, list[dict[str, Any]]]:
        """The issue and its comments, if this session may act on it."""
        raw = self.gh(self.path)
        issue = orc.Issue.from_api(raw)
        comments = orc.trusted_comments(self.gh, self.path)
        if not issue.trusted:
            raise RefusedError(f"#{self.number} was {orc.OUTSIDER}")
        if orc.attempt(comments) != "open":
            raise RefusedError(f"#{self.number} is not being looked into, or that has ended")
        begun = [c for c in comments if orc.marked(c.get("body") or "", orc.STUCK_MARK)][-1]
        if datetime.now(orc.UTC) - orc.stamp(begun["created_at"]) > orc.STUCK_LIMIT + orc.GRACE:
            raise RefusedError(f"the time to look into #{self.number} is over")
        if raw["state"] == "closed":
            raise RefusedError(f"#{self.number} is closed: there is nothing to do")
        return issue, comments

    def dead_claim(self, issue: orc.Issue, comments: list[dict[str, Any]]) -> bool:
        """Whether the issue is claimed and nobody can be behind the claim: this clone posted it, or
        nothing has happened on it for two days. RefusedError when it, or a session, may be live."""
        if any(s.live for s in orc.sessions_of(self.number, self.runner.sessions())):
            raise RefusedError(f"a session of #{self.number} is running")
        if orc.CLAIMED not in issue.labels:
            return False
        if self.runner.standing_claim(comments) is None:
            last = orc.last_activity(self.gh, self.number)
            if last is not None and datetime.now(orc.UTC) - last < orc.CLAIM_LIFE:
                raise RefusedError(f"#{self.number} is claimed, and the claim may be live")
        return True

    def public(self, text: str, *, limit: int = TEXT_LIMIT) -> str:
        """A text as it may be posted."""
        text = text.strip()
        if not text:
            raise RefusedError("the text is empty")
        if len(text) > limit:
            raise RefusedError(f"the text is over {limit} characters")
        if "<!--" in text:
            raise RefusedError("it holds an HTML comment: only scripts write those")
        if found := retro.leaks(text, self.gh(R)["full_name"], self.others):
            raise RefusedError("; ".join(found))
        return text

    def sections(self, touches: str | None, depends: str | None) -> str:
        issue, comments = self.read()
        self.dead_claim(issue, comments)
        body = issue.body
        new: dict[str, str] = {}
        if touches is not None:
            paths = [p.strip(" `") for p in touches.split(",")]
            if bad := [p for p in paths if ".." in p or not PATH.fullmatch(p)]:
                raise RefusedError(f"not a path in this repository: {', '.join(bad)}")
            new["Touches"] = ", ".join(f"`{p}`" for p in dict.fromkeys(paths))
        if depends is not None:
            numbers = re.split(r"[\s,]+", depends.strip().lower())
            if numbers == ["nothing"]:
                new["Depends on"] = "Nothing."
            elif all(re.fullmatch(r"#?[1-9]\d*", n) for n in numbers):
                new["Depends on"] = ", ".join(f"#{n.lstrip('#')}" for n in dict.fromkeys(numbers))
            else:
                raise RefusedError("--depends takes issue numbers, or `nothing`")
            if f"#{self.number}" in new["Depends on"].split(", "):
                raise RefusedError(f"#{self.number} can't depend on itself")
        if not new:
            raise RefusedError("give --touches or --depends")
        self.public("; ".join(new.values()))
        said = [orc.STUCK_NOTE, "The session looking into this issue corrected its sections."]
        for heading, text in new.items():
            before = orc.section(body, heading)
            body = replace_section(body, heading, text)
            said += [f"\n**{heading}**, before:\n", before or "(missing)", f"\nafter:\n\n{text}"]
        changed = orc.Issue(issue.number, issue.title, body, issue.labels, trusted=True)
        if reasons := orc.check(changed):
            raise RefusedError(f"it would still fail the check: {'; '.join(reasons)}")
        if body == issue.body:
            raise RefusedError("the sections already say that")
        self.gh(self.path, "-X", "PATCH", "-f", f"body={body}")
        self.gh(f"{self.path}/comments", "-f", "body=" + "\n".join(said))
        return f"#{self.number}: sections corrected, and the check passes"

    def open_issues(self) -> list[orc.Issue]:
        raws = orc.gh_pages(self.gh, f"{R}/issues?state=open")
        found = [orc.Issue.from_api(raw) for raw in raws if "pull_request" not in raw]
        return [issue for issue in found if issue.trusted]

    def cause(self, title: str, text: str) -> str:
        self.read()
        title, text = self.public(orc.clean(title), limit=120), self.public(text)
        if missing := [h for h in CAUSE_SECTIONS if not orc.section(text, h)]:
            raise RefusedError(f"missing: {', '.join(f'`## {h}`' for h in missing)}")
        if reasons := orc.check(orc.Issue(0, title, text, set())):
            raise RefusedError("; ".join(reasons))
        mark = f"<!-- tik-cause {self.number} -->"
        if made := [i.number for i in self.open_issues() if orc.marked(i.body, mark)]:
            raise RefusedError(f"#{made[0]} was opened for it already: one issue per cause")
        footer = (
            f"\n\n---\n_Opened by the session that looked into #{self.number}, which was stuck"
            f" because of this. For a worker to take it, replace `{orc.ASK}` with `{orc.READY}`._"
        )
        fields = [f"title={title}", f"body={text}{footer}\n\n{mark}"]
        fields += [f"labels[]={label}" for label in ("bug", orc.ASK)]
        opened = self.gh(f"{R}/issues", *(arg for value in fields for arg in ("-f", value)))
        return f"opened #{opened['number']}: name it when you end"

    def end(self, outcome: str, text: str) -> str:
        issue, comments = self.read()
        said = f"**{ENDS[outcome]}**\n\n{self.public(text)}"
        if outcome == "hand-over":
            with contextlib.suppress(RefusedError):  # a live claim or session keeps the issue
                if self.dead_claim(issue, comments):
                    held = bool(issue.labels & {orc.ASK, orc.HOLD})
                    self.runner.release(self.number, DEAD, unready=True, ask=not held)
            self.runner.hand_over(self.number, said)
            return f"#{self.number}: handed to the maintainer"
        if outcome == "leave":
            if orc.ASK in issue.labels or not issue.labels & {orc.READY, orc.CLAIMED}:
                raise RefusedError("nothing would go on with it by itself: use hand-over")
            self.gh(f"{self.path}/comments", "-f", f"body={orc.STUCK_END}\n{said}")
            return f"#{self.number}: left as it is"
        if orc.HOLD in issue.labels:
            raise RefusedError(f"it is labelled `{orc.HOLD}`: only the maintainer lifts that")
        if orc.latest_question(comments) is not None:
            raise RefusedError("it has an open question: only the maintainer answers those")
        if reasons := orc.check(issue):
            raise RefusedError(f"it fails the check: {'; '.join(reasons)}")
        dead = self.dead_claim(issue, comments)
        # The comment that ends the attempt goes last, so a refused call can be tried again; `ready`
        # goes on first, so the issue always has a status label.
        self.gh(f"{self.path}/labels", "-f", f"labels[]={orc.READY}")
        if dead:
            self.runner.release(self.number, DEAD, unready=False)
        if orc.ASK in issue.labels:
            self.runner.drop_label(self.number, orc.ASK)
        self.gh(f"{self.path}/comments", "-f", f"body={orc.STUCK_END}\n{said}")
        return f"#{self.number}: back in the queue"

    def facts(self) -> str:
        """What the orchestrator sees of the issue. Titles only of trusted issues; a check's name is
        text from a workflow file, made one line."""
        raw = self.gh(self.path)
        issue = orc.Issue.from_api(raw)
        comments = orc.trusted_comments(self.gh, self.path)
        lines = [f"#{self.number}: {raw['state']}, labels: {', '.join(sorted(issue.labels))}"]
        lines.append("check: " + ("; ".join(orc.check(issue)) or "ok"))
        for n in issue.depends_on:
            other = self.gh(f"{R}/issues/{n}")
            labels = ", ".join(orc.clean(label["name"]) for label in other["labels"]) or "none"
            lines.append(f"depends on #{n}: {other['state']}, labels: {labels}")
        claims = orc.open_claims(comments)
        lines.append(f"open claims: {', '.join(c['created_at'] for c in claims) or 'none'}")
        for s in orc.sessions_of(self.number, self.runner.sessions()):
            state = "running" if s.live else "ended"
            lines.append(f"session {s.id}: {state}, started {s.started:%Y-%m-%dT%H:%MZ}")
        lines.append(f"branch issue-{self.number}: " + self.pushed())
        for claimed in self.open_issues():
            if orc.CLAIMED in claimed.labels and claimed.number != self.number:
                both = orc.overlap(issue.touches, claimed.touches)
                lines.append(f"in progress: #{claimed.number}" + (", overlaps it" if both else ""))
        lines += self.pull_facts()
        lines.append("open issues about the tooling:")
        for other_issue in sorted(self.open_issues(), key=lambda i: i.number):
            touches = other_issue.touches or frozenset()
            if any(p.startswith(("scripts", ".agents", ".github", "agents.md")) for p in touches):
                lines.append(f"  #{other_issue.number} {other_issue.title}")
        return "\n".join(lines)

    def pushed(self) -> str:
        return "on GitHub" if self.runner.has_branch(self.number) else "not on GitHub"

    def pull_facts(self) -> list[str]:
        lines = []
        for pull in orc.gh_pages(self.gh, f"{R}/pulls?state=open"):
            trusted = orc.trusted(pull) and orc.from_this_repo(pull)
            if not trusted or orc.issue_of(pull) != self.number:
                continue
            full = self.gh(f"{R}/pulls/{pull['number']}")  # only this says whether it can merge
            lines.append(
                f"PR #{pull['number']}: {'draft' if pull['draft'] else 'ready'}, merge state"
                f" {full.get('mergeable_state')}, merge queued: {bool(full.get('auto_merge'))}"
            )
            runs = self.gh(f"{R}/commits/{pull['head']['sha']}/check-runs?per_page=100")
            for run in runs["check_runs"]:
                result = run.get("conclusion") or run["status"]
                lines.append(f"  check {orc.clean(run['name'])}: {result}")
        return lines or ["PR: none open"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("facts", "sections", "cause", "end"):
        sub.add_parser(name).add_argument("number", type=int)
    sub.choices["sections"].add_argument("--touches", help="paths, comma-separated")
    sub.choices["sections"].add_argument("--depends", help="issue numbers, or `nothing`")
    sub.choices["cause"].add_argument("--title", required=True)
    sub.choices["end"].add_argument("outcome", choices=sorted(ENDS))
    args = parser.parse_args(argv)
    try:
        if setup := orc.configured_setup():
            os.environ["CLAUDE_CONFIG_DIR"] = str(setup)
        unstick = Unstick(args.number, others=retro.neighbours())
        unstick.runner.clone = orc.clone_id(create=False)
        if args.command == "facts":
            print(unstick.facts())
        elif args.command == "sections":
            print(unstick.sections(args.touches, args.depends))
        elif args.command == "cause":
            print(unstick.cause(args.title, sys.stdin.read()))
        else:
            print(unstick.end(args.outcome, sys.stdin.read()))
    except RefusedError as error:
        print(f"refused: {error}")
        return 1
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"failed: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
