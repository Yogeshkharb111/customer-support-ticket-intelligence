"""FastAPI assembly and snapshot lifespan."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from . import api, ui
from .anomalies import AnomalyService
from .config import ROOT, Settings
from .contracts import AppError
from .ingest import IngestError, load_snapshot
from .llm import IntentProvider, OpenRouter, transport_client
from .query import QueryService
from .repository import Repository
from .web import RequestBoundary, Services, error_response, validation_error

LOGGER = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, provider: IntentProvider | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
        options = Settings.from_env() if settings is None else settings
        with TemporaryDirectory(prefix="ticket-snapshot-") as directory:
            database = Path(directory) / "tickets.sqlite"
            try:
                snapshot = await run_in_threadpool(load_snapshot, options, database)
                repository = Repository(database)
                anomalies = await run_in_threadpool(AnomalyService.build, repository, snapshot)
            except IngestError as error:
                LOGGER.error("startup_data_failed reason=%s", error)
                raise RuntimeError(str(error)) from None
            LOGGER.info("snapshot_loaded tickets=%s usable_completions=%s timing_conflicts=%s",
                        snapshot.ticket_count, snapshot.usable_completion_count, snapshot.timing_conflict_count)
            async with AsyncExitStack() as stack:
                task = None
                active = provider
                if active is None:
                    client = await stack.enter_async_context(transport_client())
                    active = OpenRouter(options, client)
                    if active.configured:
                        task = asyncio.create_task(active.refresh_forever())
                application.state.services = Services(
                    snapshot, repository, anomalies, active, QueryService(repository, snapshot, anomalies, active),
                )
                try:
                    yield
                finally:
                    if task:
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task

    app = FastAPI(title="Support Ticket Analysis", version="1.0.0", lifespan=lifespan, redoc_url=None)
    app.add_middleware(RequestBoundary)

    @app.exception_handler(AppError)
    async def handle_expected(request: Request, error: AppError) -> Response:
        LOGGER.info("request_failed code=%s request_id=%s", error.code, request.state.request_id)
        return error_response(error, request.state.request_id, html=request.url.path in {"/", "/query"})

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, error: RequestValidationError) -> Response:
        return error_response(validation_error(error.errors()), request.state.request_id)

    app.include_router(api.router)
    app.include_router(ui.router)
    app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
    return app


app = create_app()
