"""Versioned REST interface for the shared services."""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .contracts import AnomalyFilters, AnomalyResponse, AppError, ErrorResponse, HealthResponse, QueryRequest, QueryResponse
from .web import services

router = APIRouter(prefix="/api/v1")
QUERY_ERRORS = {code: {"model": ErrorResponse} for code in (400, 403, 413, 422, 429, 500, 502, 503, 504)}


@router.post("/query", response_model=QueryResponse, responses=QUERY_ERRORS)
async def question(request: Request, data: QueryRequest) -> QueryResponse:
    return await services(request).query.run(data)


@router.get("/anomalies", response_model=AnomalyResponse, responses={422: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
async def anomalies(request: Request, filters: Annotated[AnomalyFilters, Query()]) -> AnomalyResponse:
    current = services(request)
    if not await run_in_threadpool(current.repository.probe):
        raise AppError(503, "data_unavailable", "The local dataset is unavailable. Restart the application.")
    return await run_in_threadpool(current.anomalies.page, filters)


@router.get("/health", response_model=HealthResponse, responses={503: {"model": HealthResponse}})
async def health(request: Request) -> HealthResponse | JSONResponse:
    out = await services(request).health(request.state.request_id)
    if out.status == "unavailable":
        return JSONResponse(out.model_dump(mode="json"), status_code=503)
    return out
