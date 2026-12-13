# tik's hosted image: the API and the built frontend in one container (Cloud Run), plus a
# Postgres 18 client (pg_dump, psql) for the nightly dump and the launch copy. Base images are
# pinned by digest (Dependabot's docker ecosystem bumps them, monthly, with the tag kept).
# The same image runs the service (`tik serve`, the default command) and the `tik-migrate` job
# (command `tik`, args `migrate --grant-app-role`). Build: `docker build -t tik .`

# Stage 1: the frontend. The Node version follows .nvmrc (a major, e.g. 22).
FROM node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS frontend
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# Stage 2: the Python environment, without dev tools. It stays at /app/backend, because tik
# finds the alembic config and the built frontend relative to its source tree.
FROM python:3.14-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS backend
COPY --from=ghcr.io/astral-sh/uv:0.11@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /app/backend
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY backend/ ./
RUN uv sync --locked --no-dev

# Stage 3: the runtime, as a user without rights.
FROM python:3.14-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604
# The PGDG signing key is checked against its published fingerprint
# (https://www.postgresql.org/download/linux/debian/) before apt trusts it, and the client is
# pinned to a minor release (any Debian rebuild of it, since PGDG drops old builds). Dependabot
# doesn't bump it: when PGDG drops 18.7 the build fails, and this line is bumped by hand.
ARG PGDG_KEY_FPR=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8
ARG PG_CLIENT_VERSION=18.7-*
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
        https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && test "$(gpg --show-keys --with-colons /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
        | awk -F: '$1 == "pub" { n++ } $1 == "fpr" && !f { f = $10 } END { if (n == 1) print f }')" \
        = "$PGDG_KEY_FPR" \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends "postgresql-client-18=$PG_CLIENT_VERSION" \
    && apt-get purge -y --auto-remove curl gnupg \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --system --uid 10001 --create-home --home-dir /home/tik tik
WORKDIR /app
COPY --from=backend /app/backend /app/backend
COPY --from=frontend /app/frontend/dist /app/frontend/dist
ENV PATH="/app/backend/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TIK_DATA_DIR=/tmp/tik \
    # The app below listens on every address, so it starts only with sign-in (TIK_AUTH=oidc or
    # google, and its settings) and an https TIK_PUBLIC_URL: tik/config.py.
    TIK_MODE=server \
    # psycopg's bundled libpq looks for OpenSSL's default CAs in its own build's paths, so
    # `sslrootcert=system` (verify-full against Neon) needs Debian's bundle named here.
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
USER tik
# The commit the image was built from, shown by /api/health (the deploy's smoke check reads it).
ARG TIK_COMMIT=
ENV TIK_COMMIT=$TIK_COMMIT
# Cloud Run sets PORT; 8080 otherwise.
CMD ["sh", "-c", "exec tik serve --host 0.0.0.0 --port ${PORT:-8080} --no-open"]
