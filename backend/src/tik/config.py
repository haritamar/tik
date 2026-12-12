"""Runtime configuration from environment variables.

TIK_DATA_DIR    data directory (DB, raw files, backups). Default: the repo checkout's data/.
TIK_DB_URL      SQLAlchemy URL. Default: SQLite at <data dir>/tik.db.
TIK_RAW_STORE   raw file store. Default: <data dir>/raw.
TIK_RAW_BUCKET  hosted: the Cloud Storage bucket for report files and other kept files. Unset:
                the local directories above.
TIK_ENCRYPTION_KEY  hosted: Fernet key (32 random bytes, URL-safe base64) that encrypts users'
                API keys in the database.
TIK_PUSH_KEY    hosted: the private key (32 random bytes, URL-safe base64) that signs notifications
                to devices (`tik.push`). Unset: there are none, and Settings doesn't offer them.
TIK_TASK_JOB    hosted: the Cloud Run Job that runs long tasks (refresh, rebuild, fetches) on the
                app's image (`tik.api.launch`). Unset (local): they run in the API process.
TIK_GCP_PROJECT, TIK_GCP_REGION   hosted: where that job is (the Cloud Run Admin API's address).
TIK_BACKUP_DB_URL, TIK_BACKUP_BUCKET   the nightly dump job (`tik backup`): the libpq URL of the
                database to dump (never shown) and the bucket the dumps go to.
TIK_DB_READ_ONLY  "1" opens the database read-only (on Postgres, every transaction is read-only in
                the server): `python -m tik.hosted_read` (old#581). Default: off.
TIK_AUTO_REFRESH  "0" turns off the market data refresh at app start. Default: on.
TIK_AUTH        "local" (default: the built-in user, no sign-in) or "google" (sign-in required).
                Cloud Run (K_SERVICE set) refuses to start unless it is "google".
Google sign-in (TIK_AUTH=google; all of these are required):
TIK_OAUTH_CLIENT_ID, TIK_OAUTH_CLIENT_SECRET   the Google OAuth web client.
TIK_SESSION_KEY    32+ random bytes, base64url: signs the session cookie.
TIK_PUBLIC_URL     the app's public address (https://...): builds the redirect URI, checks Origin.
TIK_ALLOWED_EMAILS, TIK_ADMIN_EMAILS   comma-separated; admins are allowed implicitly.
Optional, with TIK_AUTH=google only:
TIK_HOSTING_NOTE_EN, TIK_HOSTING_NOTE_HE   a sentence or two for the public privacy page, in
                   English and in Hebrew: who holds the database and the files, and where. Plain
                   text, at most 300 characters each; a page in the other language shows the one
                   that is set. Default: none.

Local mode:
TIK_ALLOWED_HOSTS  comma-separated host names (no port, no `*`) the app answers to besides
                   127.0.0.1, localhost and [::1], e.g. a name for the machine on a home network.
                   Any other `Host` is refused (a site that points its own name at 127.0.0.1
                   can't read the data). Default: none.

Relative paths in these variables resolve against the current directory, like any CLI path.
"""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.engine import URL

# Repo checkout root (backend/src/tik/config.py -> tik/). Defaults anchor here, not to the
# current directory, so data always lands in the gitignored, hook-protected top-level data/.
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DATA_DIR = REPO_ROOT / "data"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class AuthConfig:
    """How the app identifies people (see `tik.api.auth`). The default is the local mode."""

    mode: str = "local"
    client_id: str = ""
    client_secret: str = ""
    session_key: str = ""
    public_url: str = ""
    allowed_emails: frozenset[str] = frozenset()
    admin_emails: frozenset[str] = frozenset()

    @property
    def google(self) -> bool:
        return self.mode == "google"

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_url}/api/auth/callback"

    def is_admin(self, email: str) -> bool:
        return email.strip().lower() in self.admin_emails

    def allowed_by_settings(self, email: str) -> bool:
        """Whether the operator's settings let the email sign in (admins implicitly). The app's own
        list may allow it too: `tik.people.is_allowed` is the whole answer."""
        mail = email.strip().lower()
        return mail in self.allowed_emails or mail in self.admin_emails


def _emails(raw: str | None) -> frozenset[str]:
    return frozenset(e.strip().lower() for e in (raw or "").split(",") if e.strip())


MIN_KEY_BYTES = 32


def get_allowed_hosts(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """The extra host names the local app answers to (TIK_ALLOWED_HOSTS), lowercase. A wildcard
    or anything that isn't a plain host name is a ConfigError, never a silently open check."""
    from tik.api.local_guard import valid_host_name  # no import cycle at load time

    env = os.environ if env is None else env
    names = [n.strip().lower() for n in (env.get("TIK_ALLOWED_HOSTS") or "").split(",")]
    names = [n for n in names if n]
    for name in names:
        if not valid_host_name(name):
            raise ConfigError(
                f"TIK_ALLOWED_HOSTS lists host names only (no '*', port or path), not {name!r}"
            )
    return frozenset(names)


HOSTING_NOTE_MAX = 300


@dataclass(frozen=True)
class HostingNote:
    """What the operator says on the privacy page about where the data is kept: public."""

    en: str | None = None
    he: str | None = None


def get_hosting_note(auth: AuthConfig, env: Mapping[str, str] | None = None) -> HostingNote:
    """The operator's note (TIK_HOSTING_NOTE_EN, TIK_HOSTING_NOTE_HE), each on one line; none on a
    local install. A note that is too long is a ConfigError, never cut short."""
    if not auth.google:
        return HostingNote()
    env = os.environ if env is None else env

    def note(name: str) -> str | None:
        text = " ".join((env.get(name) or "").split())
        if len(text) > HOSTING_NOTE_MAX:
            raise ConfigError(f"{name} must be at most {HOSTING_NOTE_MAX} characters")
        return text or None

    return HostingNote(note("TIK_HOSTING_NOTE_EN"), note("TIK_HOSTING_NOTE_HE"))


def _key_length(key: str) -> int:
    """The key's size in bytes: decoded when it is base64url, else as written."""
    if re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", key):
        try:
            return len(base64.urlsafe_b64decode(key + "=" * (-len(key) % 4)))
        except ValueError:
            pass
    return len(key.encode())


def get_auth_config(env: Mapping[str, str] | None = None, *, strict: bool = True) -> AuthConfig:
    """The auth settings from the environment, or a ConfigError that stops the app starting: the
    local user can never be on in Cloud Run, and Google mode needs all of its settings. The app
    checks strictly at start; the CLI (a one-off job needs no OAuth settings) reads them as they
    are."""
    env = os.environ if env is None else env
    mode = (env.get("TIK_AUTH") or "local").strip().lower()
    if mode not in {"local", "google"}:
        raise ConfigError(f"TIK_AUTH must be 'local' or 'google', not {mode!r}")
    if mode == "local":
        if strict and env.get("K_SERVICE"):
            raise ConfigError(
                "running on Cloud Run without TIK_AUTH=google: the local user has no sign-in "
                "and can't be enabled on a hosted service"
            )
        return AuthConfig()
    config = AuthConfig(
        mode="google",
        client_id=env.get("TIK_OAUTH_CLIENT_ID", "").strip(),
        client_secret=env.get("TIK_OAUTH_CLIENT_SECRET", "").strip(),
        session_key=env.get("TIK_SESSION_KEY", "").strip(),
        public_url=env.get("TIK_PUBLIC_URL", "").strip().rstrip("/"),
        allowed_emails=_emails(env.get("TIK_ALLOWED_EMAILS")),
        admin_emails=_emails(env.get("TIK_ADMIN_EMAILS")),
    )
    names = {
        "TIK_OAUTH_CLIENT_ID": config.client_id,
        "TIK_OAUTH_CLIENT_SECRET": config.client_secret,
        "TIK_SESSION_KEY": config.session_key,
        "TIK_PUBLIC_URL": config.public_url,
    }
    missing = [n for n, v in names.items() if not v]
    if strict:
        if missing:
            raise ConfigError(f"TIK_AUTH=google needs {', '.join(missing)}")
        if _key_length(config.session_key) < MIN_KEY_BYTES:
            raise ConfigError(f"TIK_SESSION_KEY must be at least {MIN_KEY_BYTES} bytes")
        if env.get("K_SERVICE") and not config.public_url.startswith("https://"):
            raise ConfigError("TIK_PUBLIC_URL must be https on Cloud Run")
    return config


DIRECT_UPLOAD_MAX_BYTES = 30 * 1024 * 1024


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_url: str
    raw_store: Path
    # Refresh market data in the background when the app starts, if the last refresh is old.
    # Off for a Settings built by hand (tests); `get_settings` reads TIK_AUTO_REFRESH.
    auto_refresh: bool = False
    auth: AuthConfig = AuthConfig()
    # Hosted: the bucket that holds report files, and the key that encrypts users' API keys
    # (never shown, not even in a repr).
    raw_bucket: str | None = None
    encryption_key: str | None = field(default=None, repr=False)
    # Hosted: the key that signs notifications to devices. None: there are none.
    push_key: str | None = field(default=None, repr=False)
    # TIK_DB_READ_ONLY: open the database read-only (on Postgres, every transaction read-only in
    # the server), so no command can write: how sessions read the hosted data (old#581).
    db_read_only: bool = False

    @property
    def direct_upload_max_bytes(self) -> int | None:
        """Hosted, the most a file may be sent in a request itself (Cloud Run refuses bodies over
        32 MiB; room is left for the multipart framing): a bigger one goes to the bucket through
        a signed URL. Locally there is no such cap (only the report and track limits)."""
        return DIRECT_UPLOAD_MAX_BYTES if self.raw_bucket else None

    @property
    def lock_path(self) -> Path:
        return self.data_dir / ".lock"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"


def task_job() -> str | None:
    """Hosted: the Cloud Run Job that runs long tasks (TIK_TASK_JOB); None locally, where the
    API process runs them itself."""
    return os.environ.get("TIK_TASK_JOB", "").strip() or None


def sqlite_url(path: Path) -> str:
    """A SQLite URL for a file path, with ?, #, % and the like escaped."""
    return URL.create("sqlite", database=str(path)).render_as_string(hide_password=False)


def is_source_checkout(root: Path = REPO_ROOT) -> bool:
    return (root / "backend" / "pyproject.toml").is_file()


_OFF = {"0", "false", "no", "off"}


def get_settings() -> Settings:
    env_data_dir = os.environ.get("TIK_DATA_DIR")
    if env_data_dir:
        data_dir = Path(env_data_dir).resolve()
    elif is_source_checkout():
        data_dir = DEFAULT_DATA_DIR
    else:
        raise ConfigError(
            "tik is not running from a source checkout, so there is no default data directory. "
            "Set TIK_DATA_DIR."
        )
    db_url = os.environ.get("TIK_DB_URL") or sqlite_url(data_dir / "tik.db")
    raw_store = Path(os.environ.get("TIK_RAW_STORE", str(data_dir / "raw"))).resolve()
    auto = os.environ.get("TIK_AUTO_REFRESH", "1").strip().lower() not in _OFF
    return Settings(
        data_dir=data_dir,
        db_url=db_url,
        raw_store=raw_store,
        auto_refresh=auto,
        auth=get_auth_config(strict=False),
        raw_bucket=os.environ.get("TIK_RAW_BUCKET", "").strip() or None,
        encryption_key=os.environ.get("TIK_ENCRYPTION_KEY", "").strip() or None,
        push_key=os.environ.get("TIK_PUSH_KEY", "").strip() or None,
        db_read_only=os.environ.get("TIK_DB_READ_ONLY", "").strip().lower() not in {"", *_OFF},
    )
