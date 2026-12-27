# tik: run `just --list` for recipes.

set shell := ["bash", "-euo", "pipefail", "-c"]

# Ports: TIK_PORT_BASE from the environment wins. Otherwise the main checkout keeps the classic
# ports (dev 8000/5173, e2e 8123-8127) and any other git worktree gets its own base, 20000-29990
# in steps of 10, from a hash of its path (offsets: frontend/ports.ts). Empty means classic.
export TIK_PORT_BASE := env("TIK_PORT_BASE", `if [ "$(git rev-parse --git-dir 2>/dev/null || true)" != "$(git rev-parse --git-common-dir 2>/dev/null || true)" ]; then echo $(( 20000 + $(pwd -P | cksum | cut -d' ' -f1) % 1000 * 10 )); fi`)

# Install backend and frontend dependencies and the git hooks
setup:
    cd backend && uv sync
    cd frontend && npm ci
    pre-commit install

# Create or upgrade the local DB (data/tik.db) and sync seed data
migrate:
    cd backend && uv run tik migrate

# Backend (:8000, or the worktree's own port) and Vite (:5173, likewise) with /api proxied
dev:
    @if [ -n "$TIK_PORT_BASE" ]; then echo "tik dev: API on :$TIK_PORT_BASE, UI on http://localhost:$((TIK_PORT_BASE + 1))"; else echo "tik dev: API on :8000, UI on http://localhost:5173"; fi
    trap 'kill 0' EXIT; \
    (cd backend && uv run uvicorn tik.api.main:create_app --factory --reload --port "${TIK_PORT_BASE:-8000}") & \
    (cd frontend && npm run dev) & \
    wait

# Lint, typecheck and unit tests on both sides (not in a headless worker's worktree: CI runs them, #548)
test:
    @python3 scripts/whole_suite.py test
    cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy
    cd backend && uv run pytest -n auto --cov --cov-report=term --cov-report=json
    python3 scripts/check_coverage.py backend/coverage.json
    cd frontend && npm run lint && npm run format:check && npm run typecheck && npm run test:coverage

# All backend tests on a throwaway Postgres 18 in Docker (the worktree's own container, a free port, data in memory): each test gets its own database. `-m postgres` runs only what CI does
test-pg *args:
    #!/usr/bin/env bash
    set -euo pipefail
    python3 scripts/whole_suite.py test-pg {{ args }}
    # The name is the worktree's, so a container left by a killed run is removed by the next one.
    # Everything else goes by the container's id, so a run only ever ends its own. -v: its data volume too.
    name="tik-test-pg-$(pwd -P | cksum | cut -d' ' -f1)"
    docker rm -fv "$name" >/dev/null 2>&1 || true
    id=$(docker create --name "$name" -p 127.0.0.1::5432 --tmpfs /var/lib/postgresql -e POSTGRES_PASSWORD=pg postgres:18 -c fsync=off -c max_connections=200)
    # A second signal (just forwards the one the terminal already sent) must not cut the removal short.
    trap 'trap "" HUP INT TERM; docker rm -fv "$id" >/dev/null' EXIT
    docker start "$id" >/dev/null
    addr=$(docker port "$id" 5432/tcp)
    echo "tik test-pg: container $name on $addr"
    for _ in $(seq 60); do docker exec "$id" pg_isready -h 127.0.0.1 -U postgres >/dev/null 2>&1 && break; sleep 1; done
    cd backend
    TIK_TEST_PG_URL="postgresql+psycopg://postgres:pg@$addr/postgres" uv run pytest -n auto {{ args }}

# Playwright smoke test against the built frontend, or only the specs named (e2e/x.spec.ts)
e2e *args: (_not-whole "e2e" args) build
    @if [ -n "$TIK_PORT_BASE" ]; then echo "tik e2e: ports $((TIK_PORT_BASE + 3))-$((TIK_PORT_BASE + 7))"; else echo "tik e2e: ports 8123-8127"; fi
    cd frontend && npx playwright test {{ args }}

# Stops a whole run in a headless worker's worktree
_not-whole recipe *args:
    @python3 scripts/whole_suite.py {{ recipe }} {{ args }}

# Build the frontend into frontend/dist
build:
    cd frontend && npm run build

# Serve the API and built frontend on one port (:8000, or the worktree's API port)
serve: build
    cd backend && uv run tik serve --port "${TIK_PORT_BASE:-8000}"

# Regenerate the OpenAPI schema and the typed TypeScript client
gen-client:
    cd backend && uv run tik openapi -o openapi.json
    cd frontend && npm run gen-client

# Start headless Claude workers on issues labelled `ready` (old#323): --dry-run shows the plan
orchestrate *args:
    uv run --no-project --python 3.14 scripts/orchestrate.py run {{ args }}

# Answer the questions headless workers stopped on (issues labelled `needs-maintainer`), one by one;
# the answer-questions skill does them in one pass with a session
questions:
    uv run --no-project --python 3.14 scripts/orchestrate.py questions

# How work flowed through the workers (#215; `orchestrate` starts a retro when one is due):
# numbers [--days N], or session N
retro *args:
    uv run --no-project --python 3.14 scripts/retro.py {{ args }}

# Build the progress page from GitHub (#229): --out FILE; sessions publish it as an artifact (ship-pr)
dashboard *args:
    uv run --no-project --python 3.14 scripts/dashboard.py {{ args }}
