"""Runtime configuration from environment variables.

TIK_DATA_DIR    data directory (DB, raw files, backups). Default: the repo checkout's data/.
TIK_DB_URL      SQLAlchemy URL. Default: SQLite at <data dir>/tik.db.
TIK_RAW_STORE   raw file store. Default: <data dir>/raw.
TIK_STORAGE     where kept files go (report files, waiting uploads, fetched reports; `tik.objects`):
                "local" (the directories above) or "gcs" (a Google Cloud Storage bucket; needs
                TIK_RAW_BUCKET). Unset: "gcs" when TIK_RAW_BUCKET is set, else "local".
TIK_RAW_BUCKET  hosted: that bucket.
TIK_ENCRYPTION_KEY  hosted: Fernet key (32 random bytes, URL-safe base64) that encrypts users'
                API keys in the database.
TIK_PUSH_KEY    hosted: the private key (32 random bytes, URL-safe base64) that signs notifications
                to devices (`tik.push`). Unset: there are none, and Settings doesn't offer them.
TIK_TASK_RUNNER what runs long tasks (refresh, rebuild, fetches, reading uploaded files;
                `tik.api.launch`): "in_process" (the API's own process) or "cloud_run_job" (needs
                TIK_TASK_JOB). Unset: "cloud_run_job" when TIK_TASK_JOB is set, else "in_process".
                On a server, "in_process" is only for a host that doesn't throttle the CPU or stop
                the app once a response is sent, with one process serving (`tik serve --workers 1`);
                a long task then shares that process with the pages, and one cut off by a
                restart or a crash counts as running for up to 4 minutes, when uploads wait or
                changes are refused (docs/plan/13, "What runs long tasks").
TIK_TASK_JOB    hosted on Cloud Run: the Cloud Run Job that runs them, on the app's image.
TIK_GCP_PROJECT, TIK_GCP_REGION   where that job is (the Cloud Run Admin API's address).
TIK_BACKUP_DB_URL, TIK_BACKUP_BUCKET   the nightly dump job (`tik backup`): the libpq URL of the
                database to dump (never shown) and the Cloud Storage bucket the dumps go to
                (TIK_STORAGE is about the app's own files only).
TIK_DB_READ_ONLY  "1" opens the database read-only (on Postgres, every transaction is read-only in
                the server): `python -m tik.hosted_read` (old#581). Default: off.
TIK_AUTO_REFRESH  "0" turns off the market data refresh at app start. Default: on.
TIK_ADDRESS_LOOKUP  "0" turns off looking up a property's address at OpenStreetMap or the US
                Census Bureau after it is saved. Default: on.
TIK_MODE        "local" (default: the app on one's own computer) or "server" (an app other people
                can reach; the image sets it). Server mode refuses to start unless TIK_AUTH asks
                for sign-in and TIK_PUBLIC_URL is https. In local mode `tik serve` refuses to listen
                on an address other computers can reach (TIK_ALLOW_NETWORK). Unset on Cloud Run
                (K_SERVICE set), it is "server", so an older deployment keeps these checks.
TIK_AUTH        "local" (default: the built-in user, no sign-in), "oidc" (sign-in required, with the
                OpenID Connect provider TIK_OIDC_ISSUER names) or "google" (the same, with Google).
Sign-in (TIK_AUTH=oidc or google; all of these are required):
TIK_OIDC_ISSUER    the provider's issuer address, e.g. https://id.example.com/realms/home: its
                   endpoints and keys are read from <issuer>/.well-known/openid-configuration.
                   https, except for a provider on this computer. TIK_AUTH=google implies Google's
                   (https://accounts.google.com).
TIK_OAUTH_CLIENT_ID, TIK_OAUTH_CLIENT_SECRET   the web client registered with the provider, with
                   the redirect address <TIK_PUBLIC_URL>/api/auth/callback.
TIK_SESSION_KEY    32+ random bytes, base64url: signs the session cookie.
TIK_PUBLIC_URL     the app's public address (https://...): builds the redirect URI, checks Origin.
TIK_ALLOWED_EMAILS, TIK_ADMIN_EMAILS   comma-separated; admins are allowed implicitly.
Optional, with sign-in only:
TIK_OIDC_NAME      what the sign-in page calls the provider ("Sign in with ..."), at most 40
                   characters. Default: "Google" for Google; none for another, and the page then
                   names none.
TIK_HOSTING_NOTE_EN, TIK_HOSTING_NOTE_HE   a sentence or two for the public privacy page, in
                   English and in Hebrew: who holds the database and the files, and where. Plain
                   text, at most 300 characters each; a page in the other language shows the one
                   that is set. Default: none.

TIK_CONNECTOR      "0" (or "false", "no", "off") turns off the connector, through which people may
                   connect their AI assistant to tik, at <TIK_PUBLIC_URL>/api/connector/mcp
                   (docs/plan/21-connector-for-ai-assistants.md): its addresses then answer 404.
                   Default: on, on a server with sign-in and an https address. Anywhere else it is
                   off, whatever this says.

Local mode:
TIK_ALLOWED_HOSTS  comma-separated host names (no port, no `*`) the app answers to besides
                   127.0.0.1, localhost and [::1], e.g. a name for the machine on a home network.
                   Any other `Host` is refused (a site that points its own name at 127.0.0.1
                   can't read the data). Default: none.
TIK_ALLOW_NETWORK  "1" lets `tik serve` listen on an address other computers can reach (--host).
                   With no sign-in, anyone who reaches it can read and change everything.
                   Default: off, and `tik serve` refuses such an address.

Relative paths in these variables resolve against the current directory, like any CLI path.
"""

from __future__ import annotations

import base64
import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy.engine import URL

# Repo checkout root (backend/src/tik/config.py -> tik/). Defaults anchor here, not to the
# current directory, so data always lands in the gitignored, hook-protected top-level data/.
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DATA_DIR = REPO_ROOT / "data"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class AuthConfig:
    """How the app identifies people (see `tik.api.oidc`). The default is the local mode."""

    mode: str = "local"  # or "oidc"; TIK_AUTH=google is "oidc" with Google's issuer
    issuer: str = ""
    provider_name: str | None = None
    client_id: str = ""
    client_secret: str = ""
    session_key: str = ""
    public_url: str = ""
    allowed_emails: frozenset[str] = frozenset()
    admin_emails: frozenset[str] = frozenset()

    @property
    def sign_in(self) -> bool:
        """Whether people sign in (with the OpenID Connect provider); else the local user."""
        return self.mode == "oidc"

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

# Google's issuer, as its discovery document has it. Rows of `users` hold it too.
GOOGLE_ISSUER = "https://accounts.google.com"
ISSUER_MAX = 255  # what `users.oidc_issuer` holds
PROVIDER_NAME_MAX = 40


def is_google(issuer: str) -> bool:
    return issuer.rstrip("/") == GOOGLE_ISSUER


def provider_url_ok(url: str, *, like: str = "https://") -> bool:
    """Whether the address may be one of the sign-in provider's: https, or http on this computer
    where the issuer (`like`) is http itself."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if not host or parts.fragment:
        return False
    return parts.scheme == "https" or (
        parts.scheme == "http" and like.startswith("http://") and is_loopback(host)
    )


def _check_issuer(issuer: str, *, server: bool) -> None:
    if not provider_url_ok(issuer, like=issuer) or "?" in issuer or len(issuer) > ISSUER_MAX:
        raise ConfigError(
            "TIK_OIDC_ISSUER must be the provider's https address (http only for a provider on "
            f"this computer), with no query, of at most {ISSUER_MAX} characters"
        )
    if server and not issuer.startswith("https://"):
        raise ConfigError("TIK_OIDC_ISSUER must be https on a server (TIK_MODE=server)")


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
    if not auth.sign_in:
        return HostingNote()
    env = os.environ if env is None else env

    def note(name: str) -> str | None:
        text = " ".join((env.get(name) or "").split())
        if len(text) > HOSTING_NOTE_MAX:
            raise ConfigError(f"{name} must be at most {HOSTING_NOTE_MAX} characters")
        return text or None

    return HostingNote(note("TIK_HOSTING_NOTE_EN"), note("TIK_HOSTING_NOTE_HE"))


_ON = {"1", "true", "yes", "on"}
_OFF = {"0", "false", "no", "off"}


def is_server(env: Mapping[str, str] | None = None) -> bool:
    """Whether the app runs on a server other people can reach (TIK_MODE=server). Cloud Run's own
    K_SERVICE counts only while TIK_MODE is unset: a deployment from before the setting keeps its
    checks. The one place that looks at it."""
    env = os.environ if env is None else env
    mode = (env.get("TIK_MODE") or "").strip().lower()
    if not mode:
        return bool(env.get("K_SERVICE"))
    if mode not in {"local", "server"}:
        raise ConfigError(f"TIK_MODE must be 'local' or 'server', not {mode!r}")
    return mode == "server"


def connector_enabled(auth: AuthConfig, env: Mapping[str, str] | None = None) -> bool:
    """Whether AI assistants may be connected: on a server with sign-in and an https address, unless
    TIK_CONNECTOR turns it off. A value tik doesn't know is a ConfigError, never silently on or
    off."""
    env = os.environ if env is None else env
    value = (env.get("TIK_CONNECTOR") or "").strip().lower()
    if value and value not in _ON | _OFF:
        raise ConfigError(f"TIK_CONNECTOR must be '1' (on) or '0' (off), not {value!r}")
    return value not in _OFF and auth.sign_in and is_server(env) and auth.secure_cookies


def is_loopback(host: str) -> bool:
    """Whether only this computer can reach an app listening on `host`. An empty host is every
    address; any name but `localhost` may be anywhere, so it isn't loopback."""
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def check_listen_address(host: str, env: Mapping[str, str] | None = None) -> None:
    """A ConfigError when the local mode would listen where other computers can reach it, unless
    TIK_ALLOW_NETWORK says so. In server mode the start-up checks (`get_auth_config`) stand in."""
    env = os.environ if env is None else env
    if is_server(env) or is_loopback(host):
        return
    if (env.get("TIK_ALLOW_NETWORK") or "").strip().lower() in _ON:
        return
    raise ConfigError(
        f"refusing to listen on {host or 'every address'}: other computers could reach the app, "
        "and the local mode has no sign-in. On a server set TIK_MODE=server (it needs "
        "sign-in: TIK_AUTH=oidc or google); on a network where everyone may read and change the "
        "data, set TIK_ALLOW_NETWORK=1"
    )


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
    local user can never be on in server mode, and sign-in needs all of its settings. The app
    checks strictly at start; the CLI (a one-off job needs no OAuth settings) reads them as they
    are."""
    env = os.environ if env is None else env
    server = is_server(env)
    mode = (env.get("TIK_AUTH") or "local").strip().lower()
    if mode not in {"local", "oidc", "google"}:
        raise ConfigError(f"TIK_AUTH must be 'local', 'oidc' or 'google', not {mode!r}")
    if mode == "local":
        if strict and server:
            raise ConfigError(
                "running on a server (TIK_MODE=server, or Cloud Run) needs sign-in "
                "(TIK_AUTH=oidc or google): the local user has none and can't be enabled there"
            )
        return AuthConfig()
    issuer = (env.get("TIK_OIDC_ISSUER") or "").strip()
    if mode == "google":
        if strict and issuer and not is_google(issuer):
            raise ConfigError("TIK_AUTH=google and another TIK_OIDC_ISSUER: use TIK_AUTH=oidc")
        issuer = GOOGLE_ISSUER
    name = " ".join((env.get("TIK_OIDC_NAME") or "").split())
    config = AuthConfig(
        mode="oidc",
        issuer=issuer,
        provider_name=name or ("Google" if is_google(issuer) else None),
        client_id=env.get("TIK_OAUTH_CLIENT_ID", "").strip(),
        client_secret=env.get("TIK_OAUTH_CLIENT_SECRET", "").strip(),
        session_key=env.get("TIK_SESSION_KEY", "").strip(),
        public_url=env.get("TIK_PUBLIC_URL", "").strip().rstrip("/"),
        allowed_emails=_emails(env.get("TIK_ALLOWED_EMAILS")),
        admin_emails=_emails(env.get("TIK_ADMIN_EMAILS")),
    )
    names = {
        "TIK_OIDC_ISSUER": config.issuer,
        "TIK_OAUTH_CLIENT_ID": config.client_id,
        "TIK_OAUTH_CLIENT_SECRET": config.client_secret,
        "TIK_SESSION_KEY": config.session_key,
        "TIK_PUBLIC_URL": config.public_url,
    }
    missing = [n for n, v in names.items() if not v]
    if strict:
        if missing:
            raise ConfigError(f"TIK_AUTH={mode} needs {', '.join(missing)}")
        _check_issuer(config.issuer, server=server)
        if len(name) > PROVIDER_NAME_MAX:
            raise ConfigError(f"TIK_OIDC_NAME must be at most {PROVIDER_NAME_MAX} characters")
        if _key_length(config.session_key) < MIN_KEY_BYTES:
            raise ConfigError(f"TIK_SESSION_KEY must be at least {MIN_KEY_BYTES} bytes")
        if server and not config.public_url.startswith("https://"):
            raise ConfigError("TIK_PUBLIC_URL must be https on a server (TIK_MODE=server)")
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
    # Look up a property's address outside tik. Off as `auto_refresh` is.
    address_lookup: bool = False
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


LOCAL = "local"
GCS = "gcs"


def storage_backend(env: Mapping[str, str] | None = None) -> str:
    """Where kept files go: LOCAL or GCS (TIK_STORAGE, else whether TIK_RAW_BUCKET is set).
    Settings that contradict each other are a ConfigError: the app refuses to start rather than
    keep files somewhere nobody expects. So `Settings.raw_bucket` alone says which one it is."""
    env = os.environ if env is None else env
    backend = (env.get("TIK_STORAGE") or "").strip().lower()
    bucket = (env.get("TIK_RAW_BUCKET") or "").strip()
    if not backend:
        return GCS if bucket else LOCAL
    if backend not in {LOCAL, GCS}:
        raise ConfigError(f"TIK_STORAGE must be '{LOCAL}' or '{GCS}', not {backend!r}")
    if backend == LOCAL and bucket:
        raise ConfigError("TIK_STORAGE=local and TIK_RAW_BUCKET are both set: keep one")
    if backend == GCS and not bucket:
        raise ConfigError("TIK_STORAGE=gcs needs TIK_RAW_BUCKET, the bucket's name")
    return backend


IN_PROCESS = "in_process"
CLOUD_RUN_JOB = "cloud_run_job"


def task_job(env: Mapping[str, str] | None = None) -> str | None:
    """The name of the Cloud Run Job that runs long tasks (TIK_TASK_JOB), if one is set. What runs
    them is `task_runner`'s answer."""
    env = os.environ if env is None else env
    return (env.get("TIK_TASK_JOB") or "").strip() or None


def task_runner(env: Mapping[str, str] | None = None) -> str:
    """What runs long tasks: IN_PROCESS or CLOUD_RUN_JOB (TIK_TASK_RUNNER, else whether
    TIK_TASK_JOB is set). Settings that contradict each other are a ConfigError: the app refuses
    to start rather than pick one."""
    env = os.environ if env is None else env
    runner = (env.get("TIK_TASK_RUNNER") or "").strip().lower()
    job = task_job(env)
    if not runner:
        return CLOUD_RUN_JOB if job else IN_PROCESS
    if runner not in {IN_PROCESS, CLOUD_RUN_JOB}:
        raise ConfigError(
            f"TIK_TASK_RUNNER must be '{IN_PROCESS}' or '{CLOUD_RUN_JOB}', not {runner!r}"
        )
    if runner == IN_PROCESS and job:
        raise ConfigError("TIK_TASK_RUNNER=in_process and TIK_TASK_JOB are both set: keep one")
    if runner == CLOUD_RUN_JOB and not job:
        raise ConfigError("TIK_TASK_RUNNER=cloud_run_job needs TIK_TASK_JOB, the job's name")
    return runner


def tasks_in_process(env: Mapping[str, str] | None = None) -> bool:
    """Whether the API's process runs the long tasks it starts."""
    return task_runner(env) == IN_PROCESS


def jobs_elsewhere(env: Mapping[str, str] | None = None) -> bool:
    """Whether a process other than this one may be running a job in this database: always on a
    server, whatever the runner (the scheduled `tik job ...` commands, another instance during a
    deploy). Then a job this process doesn't run isn't taken for dead: the clock judges it. On
    one's own computer the app's process runs them all."""
    return not tasks_in_process(env) or is_server(env)


def sqlite_url(path: Path) -> str:
    """A SQLite URL for a file path, with ?, #, % and the like escaped."""
    return URL.create("sqlite", database=str(path)).render_as_string(hide_password=False)


def is_source_checkout(root: Path = REPO_ROOT) -> bool:
    return (root / "backend" / "pyproject.toml").is_file()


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
    storage_backend()  # refuses settings that contradict each other
    db_url = os.environ.get("TIK_DB_URL") or sqlite_url(data_dir / "tik.db")
    raw_store = Path(os.environ.get("TIK_RAW_STORE", str(data_dir / "raw"))).resolve()
    auto = os.environ.get("TIK_AUTO_REFRESH", "1").strip().lower() not in _OFF
    lookup = os.environ.get("TIK_ADDRESS_LOOKUP", "1").strip().lower() not in _OFF
    return Settings(
        address_lookup=lookup,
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
