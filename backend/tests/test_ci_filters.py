"""Which CI jobs a pull request runs: the `paths` step and `ci-ok`'s check, as ci.yml has them."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
# BaseLoader: every value as its text, and the key `on` not read as "true".
WORKFLOW: dict[str, Any] = yaml.load(
    (ROOT / ".github" / "workflows" / "ci.yml").read_text(), Loader=yaml.BaseLoader
)
JOBS: dict[str, Any] = WORKFLOW["jobs"]
GATE = "ci-ok"
FILTERED = sorted(set(JOBS) - {"changes", GATE})
BACKEND = {"backend-lint", "backend", "coverage"}
BACKEND_SRC = BACKEND | {"postgres", "migrations", "contract", "e2e"}
ALL = BACKEND_SRC | {"frontend"}

needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq isn't installed")


def filter_of(job: str) -> str:
    """The output of `changes` that a job's `if` reads."""
    match = re.fullmatch(r"needs\.changes\.outputs\.(\w+) == 'true'", JOBS[job]["if"])
    assert match is not None, job
    return match[1]


def run_paths(tmp_path: Path, files: list[str] | None) -> dict[str, str]:
    """The outputs of `changes` for a pull request with these files; None: a push to main."""
    (step,) = [s for s in JOBS["changes"]["steps"] if s.get("id") == "paths"]
    # A stand-in for git: it answers the step's one `git diff -z` with the files given.
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\ncat "$FAKE_DIFF"\n')
    fake.chmod(0o755)
    diff = tmp_path / "diff"
    diff.write_text("".join(f"{name}\0" for name in files or []))
    output = tmp_path / "output"
    env = {
        "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}",
        "FAKE_DIFF": str(diff),
        "BASE": "" if files is None else "base",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
    }
    # `bash -e`, as GitHub runs a step.
    subprocess.run(["bash", "-e", "-c", step["run"]], env=env, check=True, capture_output=True)
    lines = output.read_text().splitlines()
    outputs = dict(line.split("=", 1) for line in lines)
    assert len(outputs) == len(lines)
    assert set(outputs) == set(JOBS["changes"]["outputs"])
    return outputs


def gate_passes(results: dict[str, str], outputs: dict[str, str]) -> bool:
    (step,) = JOBS[GATE]["steps"]
    needs = {job: {"result": result, "outputs": {}} for job, result in results.items()}
    needs["changes"]["outputs"] = outputs
    env = {"PATH": os.environ["PATH"], "RESULTS": json.dumps(needs)}
    done = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, capture_output=True)
    assert done.returncode in (0, 1), done.stderr
    return done.returncode == 0


@pytest.mark.parametrize(
    ("files", "jobs"),
    [
        (["backend/tests/test_api.py"], BACKEND | {"postgres"}),
        (["backend/tests/analytics/test_x.py", "README.md"], BACKEND | {"postgres"}),
        (["scripts/pr_cost.py"], BACKEND),
        (["scripts/pr_cost.py", "backend/tests/test_pr_cost.py"], BACKEND | {"postgres"}),
        # The e2e servers import the synthetic files.
        (["backend/tests/synthetic/otsar.xls"], BACKEND_SRC),
        (["backend/src/tik/cli.py"], BACKEND_SRC),
        (["backend/src/tik/cli.py", "backend/tests/test_cli.py"], BACKEND_SRC),
        (["backend/alembic/versions/a.py"], BACKEND_SRC),
        (["backend/pyproject.toml"], BACKEND_SRC),
        (["backend/uv.lock"], BACKEND_SRC),
        (["backend/openapi.json"], BACKEND_SRC),
        # Backend tests read the app's source and its page.
        (["frontend/src/i18n/he.json"], ALL),
        (["frontend/index.html"], ALL),
        (["frontend/package.json"], {"frontend", "contract", "e2e"}),
        (["frontend/package.json", "scripts/pr_cost.py"], ALL - {"postgres", "migrations"}),
        ([".github/workflows/ci.yml"], ALL),
        (["justfile"], ALL),
        (["Dockerfile"], ALL),
        (["docs/plan/05-parsers/00-overview.md"], BACKEND | {"postgres"}),
        (["firebase.json"], BACKEND | {"postgres"}),
        (["docs/plan/10-analytics.md", "README.md"], set()),
        (None, ALL),
    ],
)
@needs_jq
def test_jobs_a_change_runs(tmp_path: Path, files: list[str] | None, jobs: set[str]) -> None:
    outputs = run_paths(tmp_path, files)
    ran = {job for job in FILTERED if outputs[filter_of(job)] == "true"}
    assert ran == jobs | {"pre-commit"}

    results = {"changes": "success"}
    results |= {job: "success" if job in ran else "skipped" for job in FILTERED}
    assert gate_passes(results, outputs)
    # A job that had to run and was skipped (a cancelled run) is no pass.
    for job in ran:
        assert not gate_passes(results | {job: "skipped"}, outputs), job


def test_a_draft_runs_ci_and_marking_it_ready_starts_nothing() -> None:
    """Each push to a pull request starts one run, whether it is a draft or not (#548)."""
    assert WORKFLOW["on"]["pull_request"] == {"types": ["opened", "synchronize", "reopened"]}
    assert "if" not in JOBS["changes"]
    assert "draft" not in json.dumps(WORKFLOW)
    # A newer push cancels the older run: one group for each pull request.
    assert WORKFLOW["concurrency"] == {
        "group": "ci-${{ github.event_name }}-${{ github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_only_a_pull_requests_own_run_is_called_ci_ok() -> None:
    """The ruleset on main reads the check by its name, whichever run it is from."""
    by_hand = "github.event_name == 'workflow_dispatch' && 'ci-ok (by hand)'"
    assert JOBS[GATE]["name"] == f"${{{{ {by_hand} || 'ci-ok' }}}}"
    assert all("name" not in job for name, job in JOBS.items() if name != GATE)


@needs_jq
@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_the_gate_fails_when_a_job_did_not_pass(result: str) -> None:
    outputs = dict.fromkeys(JOBS["changes"]["outputs"], "true")
    results = dict.fromkeys(["changes", *FILTERED], "success")
    assert gate_passes(results, outputs)
    for job in FILTERED:
        assert not gate_passes(results | {job: result}, outputs), job


@needs_jq
def test_the_gate_fails_when_changes_did_not_run() -> None:
    skipped = dict.fromkeys(["changes", *FILTERED], "skipped")
    assert not gate_passes(skipped, {})


def test_the_gate_needs_every_job() -> None:
    assert set(JOBS[GATE]["needs"]) == set(JOBS) - {GATE}
