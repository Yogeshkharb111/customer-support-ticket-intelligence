"""Shared request boundary, service state and HTTP error handling."""

from dataclasses import dataclass
from html import escape
from ipaddress import ip_address
import logging
import re
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .anomalies import AnomalyService
from .contracts import AppError, DataStatus, ErrorDetail, ErrorResponse, HealthResponse, Snapshot
from .llm import IntentProvider
from .query import QueryService
from .repository import Repository

LOGGER = logging.getLogger(__name__)
MAX_BODY = 16 * 1024
HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", re.I)
QUERY_ROUTES = {"/query", "/api/v1/query"}
LOGGED_ROUTES = QUERY_ROUTES | {"/", "/api/v1/anomalies", "/api/v1/health"}
PUBLIC_FIELDS = {
    "question": "Question", "limit": "Limit", "offset": "Offset", "rule": "Rule",
    "priority": "Priority", "category": "Category", "start_date": "Start date",
    "end_date_exclusive": "Exclusive end date",
}


@dataclass(frozen=True)
class Services:
    snapshot: Snapshot
    repository: Repository
    anomalies: AnomalyService
    provider: IntentProvider
    query: QueryService

    async def health(self, request_id: str) -> HealthResponse:
        data_ready = await run_in_threadpool(self.repository.probe)
        model = self.provider.readiness()
        if not data_ready:
            return HealthResponse(
                status="unavailable", data=DataStatus(state="unavailable"), model=model, snapshot=None,
                error=ErrorDetail(code="data_unavailable", message="The local dataset is unavailable. Restart the application.",
                                  request_id=request_id),
            )
        return HealthResponse(status="ready" if model.state == "primary_ready" else "degraded",
                              data=DataStatus(state="ready"), model=model, snapshot=self.snapshot)


def services(request: Request) -> Services:
    return request.app.state.services


def retry_headers(error: AppError) -> dict[str, str]:
    return {"Retry-After": str(error.retry_after)} if error.retry_after is not None else {}


def error_response(error: AppError, request_id: str, *, html: bool = False) -> Response:
    headers = retry_headers(error)
    if html:
        document = (
            '<!doctype html><html lang="en"><meta charset="utf-8"><title>Request unavailable</title>'
            f'<h1>Request unavailable</h1><p>{escape(error.message)}</p>'
            f'<p>Request ID <code>{escape(request_id)}</code></p><a href="/">Return to the dashboard</a></html>'
        )
        return HTMLResponse(document, status_code=error.status, headers=headers)
    detail = ErrorResponse(error=ErrorDetail(code=error.code, message=error.message, request_id=request_id))
    return JSONResponse(detail.model_dump(), status_code=error.status, headers=headers)


def validation_error(errors: list[dict]) -> AppError:
    first = errors[0] if errors else {}
    field = next((PUBLIC_FIELDS[part] for part in reversed(first.get("loc", ())) if part in PUBLIC_FIELDS), None)
    kind = first.get("type", "")
    if kind == "extra_forbidden":
        message = "The request contains an unsupported field or parameter."
    elif field == "Question":
        message = "Enter a question of 1–500 characters and omit credentials."
    elif kind == "json_invalid":
        message = "Send a valid JSON request body."
    elif field:
        message = f"{field} is missing or invalid."
    else:
        message = "Check the provided fields and use both dates in increasing order for a date range."
    return AppError(422, "invalid_input", message)


def form_validation_error(error: ValidationError) -> AppError:
    return validation_error(error.errors(include_url=False, include_context=False, include_input=False))


def _valid_origin(scope: Scope, host: str, headers: dict[bytes, bytes]) -> bool:
    if headers.get(b"sec-fetch-site") in {b"cross-site", b"same-site"}:
        return False
    if b"origin" not in headers:
        return True
    try:
        origin = urlsplit(headers[b"origin"].decode("ascii"))
        app = urlsplit(f"{scope.get('scheme', 'http')}://{host}")
        default_port = 443 if app.scheme == "https" else 80
        return (origin.scheme == app.scheme and origin.hostname == app.hostname
                and (origin.port or default_port) == (app.port or default_port)
                and not any((origin.username, origin.password, origin.path, origin.query, origin.fragment)))
    except (ValueError, UnicodeError):
        return False


def _local_peer(scope: Scope) -> bool:
    peer = scope.get("client")
    try:
        return peer is not None and ip_address(peer[0]).is_loopback
    except ValueError:
        return False


class RequestBoundary:
    """Local-host and same-origin validation, bounded POST bodies, and correlation IDs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        request_id = uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        started = perf_counter()
        status: int | None = None

        async def correlate(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = list(message.get("headers", ()))
                headers.extend(((b"x-request-id", request_id.encode()), (b"x-content-type-options", b"nosniff")))
                if path.startswith("/api/") or path in {"/", "/query"}:
                    headers.append((b"cache-control", b"no-store"))
                if path in {"/", "/query"}:
                    headers.append((b"content-security-policy",
                                    b"default-src 'none'; style-src 'self'; script-src 'self'; form-action 'self'; "
                                    b"frame-ancestors 'none'; base-uri 'none'"))
                message = {**message, "headers": headers}
            await send(message)

        headers = dict(scope["headers"])
        host = headers.get(b"host", b"").decode("latin-1")
        html = path in {"/", "/query"}
        try:
            if not _local_peer(scope):
                raise AppError(403, "local_access_only", "Connect to this application from the same machine.")
            if not HOST.fullmatch(host) or (":" in host.rsplit("]", 1)[-1]
                                            and int(host.rsplit(":", 1)[1]) > 65535):
                raise AppError(400, "invalid_host", "Use localhost or a loopback address to open this application.")
            if scope["method"] == "POST" and path in QUERY_ROUTES:
                if not _valid_origin(scope, host, headers):
                    raise AppError(403, "invalid_origin", "Submit questions from the local application or a same-origin client.")
                bounded = await self._read_body(receive, headers)
                if bounded is None:
                    return
                original_receive = receive

                async def replay() -> Message:
                    nonlocal bounded
                    if bounded is not None:
                        supplied, bounded = bounded, None
                        return {"type": "http.request", "body": supplied, "more_body": False}
                    return await original_receive()

                receive = replay
            await self.app(scope, receive, correlate)
        except AppError as error:
            await error_response(error, request_id, html=html)(scope, receive, correlate)
        except Exception as error:
            if status is not None:
                raise
            LOGGER.error("unhandled_request type=%s request_id=%s", type(error).__name__, request_id)
            detail = AppError(500, "internal_error", "The request could not be completed. Refer to the request ID.")
            await error_response(detail, request_id, html=html)(scope, receive, correlate)
        finally:
            if status is not None and path in LOGGED_ROUTES:
                LOGGER.info("request method=%s path=%s status=%s elapsed_ms=%.1f request_id=%s", scope["method"],
                            path, status, (perf_counter() - started) * 1000, request_id)

    @staticmethod
    async def _read_body(receive: Receive, headers: dict[bytes, bytes]) -> bytes | None:
        length = headers.get(b"content-length", b"")
        if length and (not length.isdigit() or len(length) > 8 or int(length) > MAX_BODY):
            raise AppError(413, "request_too_large", "Question submissions are limited to 16 KiB.")
        body = bytearray()
        while True:
            chunk = await receive()
            if chunk["type"] == "http.disconnect":
                return None
            body_bytes = chunk.get("body", b"")
            if len(body) + len(body_bytes) > MAX_BODY:
                raise AppError(413, "request_too_large", "Question submissions are limited to 16 KiB.")
            body.extend(body_bytes)
            if not chunk.get("more_body", False):
                return bytes(body)
