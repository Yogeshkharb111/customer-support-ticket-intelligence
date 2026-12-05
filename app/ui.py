"""The local browser dashboard and same-origin question form."""

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from .config import ROOT
from .contracts import AnomalyFilters, AppError, CATEGORIES, PRIORITIES, QueryRequest, QueryResponse
from .web import form_validation_error, retry_headers, services

router = APIRouter()
templates = Jinja2Templates(env=Environment(loader=FileSystemLoader(ROOT / "app" / "templates"),
                                            autoescape=select_autoescape(("html",))))
RULE_LABELS = {
    "long_resolution": "Long resolution", "overdue_urgent": "Overdue urgent",
    "resolution_before_response": "Timing conflict",
}
MODEL_LABELS = {
    "primary_ready": "Free route verified", "unconfigured": "Model setup needed",
    "checking": "Checking model", "rate_limited": "Rate limited", "unavailable": "Model unavailable",
}
COLUMN_LABELS = {
    "created_at": "Created", "resolved_at": "Completed", "event_at": "Event date", "ticket_id": "Ticket",
    "agent_id": "Agent", "issue_summary": "Issue", "response_time_hrs": "Response (h)",
    "resolution_time_hrs": "Resolution (h)", "customer_rating": "Rating", "sample_count": "Samples",
    "observed_hours": "Observed (h)", "threshold_hours": "Threshold (h)", "value": "Value",
}


def display(value: object) -> object:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    return value


templates.env.filters["display"] = display


def _filters(request: Request) -> AnomalyFilters:
    raw = {
        key: value for key, value in request.query_params.items()
        if value or key not in {"rule", "priority", "category", "start_date", "end_date_exclusive"}
    }
    try:
        return AnomalyFilters.model_validate(raw)
    except ValidationError as error:
        raise form_validation_error(error) from None


def _query_string(filters: AnomalyFilters, offset: int | None = None) -> str:
    values = filters.model_dump(mode="json", exclude_none=True)
    if offset is not None:
        values["offset"] = offset
    return urlencode(values)


async def _page(
    request: Request,
    filters: AnomalyFilters,
    *,
    answer: QueryResponse | None = None,
    error: AppError | None = None,
    filter_error: bool = False,
    question: str = "",
) -> HTMLResponse:
    current = services(request)
    health = await current.health(request.state.request_id)
    anomalies = None
    overview = None
    if health.snapshot:
        anomalies = await run_in_threadpool(current.anomalies.page, filters)
        overview = await run_in_threadpool(current.anomalies.page, AnomalyFilters(limit=1))
    context = {
        "health": health, "snapshot": health.snapshot, "overview": overview, "anomalies": anomalies,
        "filters": filters, "answer": answer, "error": error, "filter_error": filter_error, "question": question,
        "rules": RULE_LABELS, "model_labels": MODEL_LABELS, "column_labels": COLUMN_LABELS,
        "categories": CATEGORIES, "priorities": PRIORITIES, "query_string": _query_string(filters),
        "previous": (_query_string(filters, max(0, filters.offset - filters.limit)) if filters.offset else None),
        "following": (_query_string(filters, anomalies.next_offset)
                      if anomalies and anomalies.next_offset is not None else None),
    }
    return templates.TemplateResponse(
        request=request, name="index.html", context=context,
        status_code=503 if health.status == "unavailable" else error.status if error else 200,
        headers=retry_headers(error) if error else {},
    )


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard(request: Request) -> HTMLResponse:
    try:
        filters = _filters(request)
    except AppError as error:
        return await _page(request, AnomalyFilters(), error=error, filter_error=True)
    return await _page(request, filters)


@router.post("/query", response_class=HTMLResponse, include_in_schema=False)
async def question(request: Request) -> HTMLResponse:
    try:
        filters = _filters(request)
    except AppError as error:
        return await _page(request, AnomalyFilters(), error=error)
    validated = None
    try:
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
            raise AppError(422, "invalid_input", "Submit a question using the dashboard form.")
        async with request.form(max_files=0, max_fields=2) as form:
            if len(form.multi_items()) != 1 or "question" not in form:
                raise AppError(422, "invalid_input", "Submit one question using the dashboard form.")
            validated = QueryRequest(question=form["question"], limit=500)
        result = await services(request).query.run(validated)
    except ValidationError as error:
        return await _page(request, filters, error=form_validation_error(error))
    except HTTPException:
        return await _page(request, filters, error=AppError(422, "invalid_input", "Could not parse the dashboard form."))
    except AppError as error:
        return await _page(request, filters, error=error, question=validated.question if validated else "")
    return await _page(request, filters, answer=result, question=validated.question)
