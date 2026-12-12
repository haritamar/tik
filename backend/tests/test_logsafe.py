"""Logs never carry report contents (old#148): types and frames only; no access-log query."""

import io
import logging

import pytest

from tik.logsafe import (
    AccessQueryFilter,
    SafeFormatter,
    _excepthook,
    configure_logging,
    safe_exception_text,
)

SECRETS = ("Dana Example", "123-456789", "98765.43")


class _ParseFailure(Exception):
    pass


def _parse_invented_report() -> None:
    try:
        raise KeyError("Dana Example")  # the chained one
    except KeyError as inner:
        raise _ParseFailure(
            f"row 7: holder Dana Example, account 123-456789, amount 98765.43 ({inner})"
        ) from inner


def _logger(caplog: pytest.LogCaptureFixture) -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(SafeFormatter("%(levelname)s: %(name)s: %(message)s"))
    log = logging.getLogger("tik.test_logsafe")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    caplog.set_level(logging.INFO, logger="tik.test_logsafe")
    return log, stream


def test_exception_logs_type_and_frames_only(caplog: pytest.LogCaptureFixture) -> None:
    log, stream = _logger(caplog)
    try:
        _parse_invented_report()
    except _ParseFailure as e:
        log.exception("unexpected error reading an upload")
        log.warning("failed (%s)", e)
    text = stream.getvalue()
    assert "_ParseFailure" in text
    assert "_parse_invented_report" in text
    assert "caused by KeyError" in text
    for secret in SECRETS:
        assert secret not in text
        # caplog's own handler formats the record too, with its default formatter: what the
        # app formats is what `stream` holds, so check the record's exc_info is the only source.
    assert all(s not in text for s in SECRETS)


def test_formatter_does_not_change_the_record(caplog: pytest.LogCaptureFixture) -> None:
    record = logging.LogRecord(
        "x", logging.WARNING, __file__, 1, "bad %s", (ValueError("a"),), None
    )
    assert "ValueError" in SafeFormatter("%(message)s").format(record)
    assert isinstance(record.args, tuple) and isinstance(record.args[0], ValueError)


def test_access_log_query_is_cut() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/api/auth/callback?code=SECRET&state=X", "1.1", 302),
        None,
    )
    assert AccessQueryFilter().filter(record)
    line = record.getMessage()
    assert "SECRET" not in line and "state=X" not in line
    assert "/api/auth/callback" in line and "302" in line


def test_access_log_without_query_is_unchanged() -> None:
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, "%s %s", ("GET", "/api/health"), None
    )
    AccessQueryFilter().filter(record)
    assert record.getMessage() == "GET /api/health"


def test_configure_logging_is_idempotent() -> None:
    root = logging.getLogger()
    saved = list(root.handlers)
    root.handlers[:] = [h for h in saved if not getattr(h, "_tik_logsafe", False)]
    try:
        configure_logging()
        configure_logging()
        added = [h for h in root.handlers if h not in saved]
        assert len(added) == 1 and isinstance(added[0].formatter, SafeFormatter)
        access = logging.getLogger("uvicorn.access")
        assert sum(isinstance(f, AccessQueryFilter) for f in access.filters) == 1
    finally:
        root.handlers[:] = saved


def _format(record: logging.LogRecord) -> str:
    return SafeFormatter("%(message)s").format(record)


def _record(msg: object, args: object = (), exc: BaseException | None = None) -> logging.LogRecord:
    info = (type(exc), exc, exc.__traceback__) if exc is not None else None
    return logging.LogRecord("x", logging.ERROR, __file__, 1, msg, args, info)  # type: ignore[arg-type]


def _raise_in_handler() -> None:
    try:
        raise KeyError("Dana Example")
    except KeyError:
        raise ValueError("account 123-456789")  # implicit context, no `from`  # noqa: B904


def test_implicit_context_is_a_type_only() -> None:
    with pytest.raises(ValueError) as caught:
        _raise_in_handler()
    text = safe_exception_text(caught.value)
    assert "during handling of KeyError" in text
    assert not any(s in text for s in SECRETS)


def test_a_cycle_ends() -> None:
    a, b = ValueError("Dana Example"), KeyError("123-456789")
    a.__context__, b.__context__ = b, a
    text = safe_exception_text(a)
    assert "KeyError" in text and not any(s in text for s in SECRETS)


def test_format_exception_without_an_exception() -> None:
    assert SafeFormatter().formatException((None, None, None)) == "unknown exception"  # type: ignore[arg-type]


def test_exception_groups_and_notes_leave_messages_out() -> None:
    err = ExceptionGroup("98765.43 Dana Example", [ValueError("123-456789"), KeyError("x")])
    err.add_note("holder Dana Example")
    try:
        raise err
    except ExceptionGroup as e:
        text = safe_exception_text(e)
    assert "ExceptionGroup" in text and "group of ValueError, KeyError" in text
    assert not any(s in text for s in SECRETS) and "holder" not in text


def test_an_exception_in_a_dict_arg_or_as_the_message_is_a_type() -> None:
    boom = ValueError("Dana Example 123-456789")
    assert "ValueError" in _format(_record("failed: %(why)s", ({"why": boom},)))
    assert "Dana" not in _format(_record("failed: %(why)s", ({"why": boom},)))
    assert "Dana" not in _format(_record("failed: %s %s", ([boom], {"k": (boom,)})))
    line = _format(_record(boom))
    assert line == "ValueError"


def test_an_uncaught_exception_prints_type_and_frames_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    try:
        _parse_invented_report()
    except _ParseFailure as e:
        _excepthook(type(e), e, e.__traceback__)
    err = capsys.readouterr().err
    assert "_ParseFailure" in err and "_parse_invented_report" in err
    assert not any(s in err for s in SECRETS)


def test_migrations_keep_the_safe_logging(tmp_path: pytest.TempPathFactory) -> None:
    from tik.config import get_settings
    from tik.db.migrate import migrate

    root = logging.getLogger()
    saved = list(root.handlers)
    root.handlers[:] = [h for h in saved if not getattr(h, "_tik_logsafe", False)]
    try:
        configure_logging()
        mine = [h for h in root.handlers if getattr(h, "_tik_logsafe", False)]
        migrate(get_settings())
        assert [h for h in root.handlers if getattr(h, "_tik_logsafe", False)] == mine
    finally:
        root.handlers[:] = saved
