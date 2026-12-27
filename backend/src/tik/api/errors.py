"""One error shape for every failure: `{code, message, details}`. `code` is a stable key the
frontend translates; `message` is English for logs and the CLI-minded."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import DataError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from tik.api.security_headers import headers_for, with_headers
from tik.db.base import ValueTooLong
from tik.file_codes import FileCode

HTTP_CODES = {404: "not_found", 405: "method_not_allowed"}


class ErrorOut(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = {}


class FileErrorOut(ErrorOut):
    """A file's own answer: every place that builds one uses this, so mypy refuses a bare string as
    its code. `strict` is what makes it do so (pydantic's plugin leaves other fields unchecked)."""

    code: FileCode = Field(strict=True)


class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.details = details or {}


class FileApiError(ApiError):
    """A request refused with a file's code (`tik.file_codes`), typed so that mypy checks it."""

    def __init__(
        self, status: int, code: FileCode, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(status, code, message, details)


def not_found(what: str, ident: object) -> ApiError:
    return ApiError(404, f"{what}_not_found", f"no {what} {ident}")


def _response(status: int, error: ErrorOut) -> JSONResponse:
    return JSONResponse(status_code=status, content=error.model_dump())


async def _api_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return _response(exc.status, ErrorOut(code=exc.code, message=exc.message, details=exc.details))


async def _validation_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = jsonable_encoder(exc.errors(), exclude={"input", "ctx", "url"})
    return _response(
        422, ErrorOut(code="invalid_request", message="invalid request", details={"errors": errors})
    )


async def _data_error(request: Request, exc: Exception) -> JSONResponse:
    # The database refused a value (a number out of range, a text too long or with a NUL): the
    # request named something no row can hold. Never echoed: it may be report or user text. Kept
    # in the error log (masked), since it can also be a tik bug.
    await run_in_threadpool(_capture, request, exc)
    return _response(422, ErrorOut(code="invalid_request", message="invalid request"))


async def _value_too_long(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ValueTooLong)
    return _response(
        422,
        ErrorOut(
            code=FileCode.VALUE_TOO_LONG,
            message=f"a value is too long for {exc.column}",
            details={"field": exc.column},
        ),
    )


async def _http_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    code = HTTP_CODES.get(exc.status_code, f"http_{exc.status_code}")
    return _response(exc.status_code, ErrorOut(code=code, message=str(exc.detail)))


def route_template(request: Request) -> str | None:
    """The matched route's template (`/api/imports/{import_id}`): the request's path with each
    path parameter's segment named, never a concrete id. None when a parameter's value can't be
    found in the path, so a concrete value is never kept."""
    if request.scope.get("route") is None:
        return None
    segments = request.scope["path"].split("/")
    for name, value in request.scope.get("path_params", {}).items():
        try:
            segments[len(segments) - 1 - segments[::-1].index(str(value))] = "{" + name + "}"
        except ValueError:
            return None
    return "/".join(segments)


def _capture(request: Request, exc: Exception) -> None:
    """Record an unexpected error: the route template (never the path or query), and the user and
    portfolio when they can be found without failing. Never raises."""
    from tik.db.enums import ErrorKind
    from tik.errorlog import enabled, record_error, was_logged

    try:
        db = request.app.state.database
        if db is None or not enabled() or was_logged(exc):
            return
        route = route_template(request)
        user_id = portfolio_id = None
        try:
            from tik.api.deps import PORTFOLIO_HEADER, _portfolio, identify

            with db.sessions() as session:
                user_id = identify(session, request).id
                header = request.headers.get(PORTFOLIO_HEADER, "")
                portfolio_id = _portfolio(
                    session, request,
                    int(header) if header.isdigit() and len(header) < 10 else None,
                    change=False,
                ).id  # fmt: skip
        except Exception:  # an unknown user or portfolio: recorded without
            pass
        record_error(
            db, kind=ErrorKind.SERVER_ERROR, stage="request", exc=exc, route=route,
            user_id=user_id, portfolio_id=portfolio_id,
        )  # fmt: skip
    except Exception:  # a capture never changes the answer
        pass


async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    # Starlette re-raises after this response, so the server logs the traceback (once).
    await run_in_threadpool(_capture, request, exc)
    # Starlette's outermost layer answers this, outside the middleware that adds the headers.
    response = _response(
        500, ErrorOut(code=FileCode.INTERNAL_ERROR, message="something went wrong")
    )
    response.raw_headers = with_headers(response.raw_headers, headers_for(request.url.path))
    return response


def install(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(DataError, _data_error)
    app.add_exception_handler(ValueTooLong, _value_too_long)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(Exception, _unexpected)
