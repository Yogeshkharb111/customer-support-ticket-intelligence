"""Domain vocabulary and validated contracts for both application interfaces."""

from datetime import date
from decimal import Decimal
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import KEY_PATTERN

Status = Literal["Open", "Escalated", "Resolved"]
Category = Literal["Billing", "Technical", "General"]
Priority = Literal["Low", "Medium", "High", "Critical"]
Rule = Literal["long_resolution", "overdue_urgent", "resolution_before_response"]
Period = Literal["all_time", "this_week", "last_week", "this_month", "last_month", "absolute"]
Event = Literal["created_at", "resolved_at"]
Operation = Literal["count", "list", "average", "rank", "anomalies", "clarify", "unsupported"]
Metric = Literal["tickets", "customer_rating", "response_time_hours", "resolution_time_hours"]
Group = Literal["agent_id", "category", "priority", "status"]
Reason = Literal[
    "ambiguous_date", "ambiguous_metric", "historical_status", "unknown_field",
    "multiple_questions", "out_of_scope", "mutation_request",
]

STATUSES = ("Open", "Escalated", "Resolved")
CATEGORIES = ("Billing", "Technical", "General")
PRIORITIES = ("Low", "Medium", "High", "Critical")
RULES: tuple[Rule, ...] = ("long_resolution", "overdue_urgent", "resolution_before_response")
UNRESOLVED = ("Open", "Escalated")
URGENT = ("High", "Critical")
ISO_DATE = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Identifier = Annotated[str, Field(min_length=1, max_length=80)]
Hours = Annotated[float, Field(gt=0, le=87_649_392, allow_inf_nan=False)]


class AppError(Exception):
    """Expected failure with a safe public message and optional retry hint."""

    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class QueryRequest(StrictModel):
    question: Annotated[str, Field(min_length=1, max_length=500)]
    limit: Annotated[int, Field(ge=1, le=500)] = 100

    @field_validator("question")
    @classmethod
    def reject_credentials(cls, question: str) -> str:
        if KEY_PATTERN.search(question):
            raise ValueError("Remove the API key from the question.")
        return question


class IntentFilters(StrictModel):
    statuses: Annotated[list[Status], Field(max_length=3)]
    priorities: Annotated[list[Priority], Field(max_length=4)]
    categories: Annotated[list[Category], Field(max_length=3)]
    agent_ids: Annotated[list[Identifier], Field(max_length=20)]
    ticket_ids: Annotated[list[Identifier], Field(max_length=20)]
    issue_contains: Annotated[str, Field(min_length=1, max_length=80)] | None

    @field_validator("statuses", "priorities", "categories", "agent_ids", "ticket_ids")
    @classmethod
    def unique_values(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(values))


class Intent(StrictModel):
    operation: Operation
    metric: Metric | None
    group_by: Group | None
    filters: IntentFilters
    period: Period
    event: Event | None
    start_date: ISO_DATE | None
    end_date_exclusive: ISO_DATE | None
    deadline_missed_hours: Hours | None
    unresolved_older_than_hours: Hours | None
    resolution_over_hours: Hours | None
    direction: Literal["asc", "desc"] | None
    top_n: Annotated[int, Field(ge=1, le=20)] | None
    rule: Rule | None
    reason: Reason | None

    @field_validator("deadline_missed_hours", "unresolved_older_than_hours", "resolution_over_hours")
    @classmethod
    def whole_seconds(cls, value: float | None) -> float | None:
        if value is not None:
            exact = Decimal(str(value)) * 3600
            if exact != exact.to_integral_value():
                raise ValueError("Threshold must resolve to whole seconds.")
        return value

    @model_validator(mode="after")
    def compatible(self) -> "Intent":
        thresholds = [
            value for value in (self.deadline_missed_hours, self.unresolved_older_than_hours,
                                self.resolution_over_hours) if value is not None
        ]
        if self.operation in {"clarify", "unsupported"}:
            if (self.reason is None or self.period != "all_time" or thresholds
                    or any(self.filters.model_dump().values())
                    or any(value is not None for value in (self.metric, self.group_by, self.event, self.rule,
                                                           self.start_date, self.end_date_exclusive,
                                                           self.direction, self.top_n))):
                raise ValueError("Terminal intent cannot carry analytics options.")
            return self
        if self.reason is not None:
            raise ValueError("An analytical intent has no terminal reason.")
        if self.period == "absolute":
            if (not self.start_date or not self.end_date_exclusive
                    or date.fromisoformat(self.start_date) >= date.fromisoformat(self.end_date_exclusive)):
                raise ValueError("Use an increasing absolute date range.")
        elif self.start_date is not None or self.end_date_exclusive is not None:
            raise ValueError("Explicit dates require an absolute period.")
        if self.operation == "anomalies":
            if (self.group_by or self.event or self.metric or self.direction or self.top_n or thresholds
                    or self.filters.statuses or self.filters.agent_ids or self.filters.ticket_ids
                    or self.filters.issue_contains):
                raise ValueError("Anomaly selection uses category, priority, rule and period.")
            return self
        if self.rule is not None or self.metric is None:
            raise ValueError("Ticket queries require a metric and no anomaly rule.")
        if self.operation == "rank":
            if self.group_by is None or self.direction is None:
                raise ValueError("Rank requires a group and sort direction.")
        elif self.top_n is not None or self.direction is not None:
            raise ValueError("Rank options require a rank operation.")
        if self.operation in {"count", "list"} and self.metric != "tickets":
            raise ValueError("Count and list use the tickets metric.")
        if self.operation == "list" and self.group_by is not None:
            raise ValueError("A ticket list cannot be grouped.")
        if self.operation == "average" and self.metric == "tickets":
            raise ValueError("An average needs a numeric metric.")
        if thresholds and (len(thresholds) != 1 or self.operation not in {"count", "list"} or self.group_by):
            raise ValueError("A threshold applies to a scalar count or ticket list.")
        statuses = set(self.filters.statuses)
        if self.unresolved_older_than_hours is not None and (
            self.event == "resolved_at" or statuses.difference(UNRESOLVED)
        ):
            raise ValueError("Age only applies to unresolved tickets.")
        if self.deadline_missed_hours is not None and self.event == "resolved_at":
            raise ValueError("A combined deadline uses creation dates.")
        if (self.event == "resolved_at" or self.resolution_over_hours is not None) and statuses.difference({"Resolved"}):
            raise ValueError("Completion events and duration thresholds require resolved tickets.")
        return self


def parse_intent(raw: str) -> Intent:
    """Reject duplicate keys and non-JSON numbers before strict Pydantic validation."""
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        values: dict[str, object] = {}
        for key, value in pairs:
            if key in values:
                raise ValueError("Duplicate field")
            values[key] = value
        return values

    def invalid_constant(_: str) -> None:
        raise ValueError("Non-JSON constant")

    try:
        data = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)
        return Intent.model_validate(data)
    except (ValueError, RecursionError):
        raise AppError(502, "invalid_model_output", "The model returned an invalid interpretation. Try rephrasing the question.") from None


def intent_schema() -> dict:
    """Use the small strict-JSON subset exercised in the PoC. Enforce bounds locally."""
    raw = Intent.model_json_schema()
    definitions = raw.get("$defs", {})

    def simplify(node: dict) -> dict:
        if "$ref" in node:
            return simplify(definitions[node["$ref"].rsplit("/", 1)[-1]])
        if "anyOf" in node:
            choices = [simplify(part) for part in node["anyOf"]]
            schema = {"type": [choice["type"] for choice in choices]}
            enumerated = next((choice["enum"] for choice in choices if "enum" in choice), None)
            if enumerated is not None:
                schema["enum"] = [*enumerated, None]
            return schema
        schema = {key: node[key] for key in ("type", "enum", "required", "additionalProperties") if key in node}
        if "properties" in node:
            schema["properties"] = {key: simplify(value) for key, value in node["properties"].items()}
        if "items" in node:
            schema["items"] = simplify(node["items"])
        return schema

    return simplify(raw)


class AnomalyFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule: Rule | None = None
    priority: Priority | None = None
    category: Category | None = None
    start_date: date | None = None
    end_date_exclusive: date | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 50
    offset: Annotated[int, Field(ge=0)] = 0

    @field_validator("start_date", "end_date_exclusive", mode="before")
    @classmethod
    def calendar_date(cls, value: object) -> object:
        if isinstance(value, str) and not (len(value) == 10 and date.fromisoformat(value).isoformat() == value):
            raise ValueError("Use YYYY-MM-DD.")
        return value

    @model_validator(mode="after")
    def paired_dates(self) -> "AnomalyFilters":
        if (self.start_date is None) != (self.end_date_exclusive is None):
            raise ValueError("Supply both dates to filter an event range.")
        if self.start_date and self.end_date_exclusive and self.start_date >= self.end_date_exclusive:
            raise ValueError("Exclusive end date must be after start date.")
        return self


class Coverage(BaseModel, frozen=True):
    minimum: str
    maximum: str


class StatusCounts(BaseModel, frozen=True):
    Open: int
    Escalated: int
    Resolved: int


class Snapshot(BaseModel, frozen=True):
    source_sha256: str
    ticket_count: int
    as_of: str
    as_of_basis: Literal["latest_creation_or_usable_completion"] = "latest_creation_or_usable_completion"
    timezone: Literal["unspecified"] = "unspecified"
    created_coverage: Coverage
    resolved_coverage: Coverage | None
    timing_conflict_count: int
    usable_completion_count: int
    status_counts: StatusCounts


class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


class ModelStatus(BaseModel, frozen=True):
    state: Literal["primary_ready", "unconfigured", "checking", "rate_limited", "unavailable"]
    model_id: str | None = None
    message: str
    retry_after: int | None = None


class DataStatus(BaseModel, frozen=True):
    state: Literal["ready", "unavailable"]


class HealthResponse(BaseModel, frozen=True):
    status: Literal["ready", "degraded", "unavailable"]
    data: DataStatus
    model: ModelStatus
    snapshot: Snapshot | None
    error: ErrorDetail | None = None


Cell = str | int | float | bool | None


class QueryResult(BaseModel):
    value: int | float | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Cell]] = Field(default_factory=list)
    matched_count: int = 0
    sample_count: int | None = None
    first_place_count: int | None = None
    truncated: bool = False
    warnings: list[str] = Field(default_factory=list)
    evidence: dict[str, Cell] = Field(default_factory=dict)


class DateBounds(BaseModel, frozen=True):
    start_inclusive: str
    end_exclusive: str | None


class Interpretation(BaseModel):
    operation: Operation
    metric: Metric | None
    group_by: Group | None
    filters: IntentFilters
    period: Period
    date_basis: Event | Literal["by_rule"] | None
    bounds: DateBounds | None
    deadline_missed_hours: float | None
    unresolved_older_than_hours: float | None
    resolution_over_hours: float | None
    rule: Rule | None
    direction: Literal["asc", "desc"] | None
    top_n: int | None


class QueryResponse(BaseModel):
    status: Literal["answered", "clarify", "unsupported"]
    answer: str
    snapshot: Snapshot
    interpretation: Interpretation | None = None
    result: QueryResult | None = None


class RuleBaseline(BaseModel, frozen=True):
    status: Literal["evaluated", "insufficient_sample", "degenerate_distribution"]
    sample_count: int
    threshold_hours: float | None = None


class Finding(BaseModel, frozen=True):
    rule: Rule
    ticket_id: str
    priority: Priority
    category: Category
    status: Status
    event_at: str
    observed_hours: float
    threshold_hours: float | None = None
    comparison: str
    reason: str


class AnomalyResponse(BaseModel):
    snapshot: Snapshot
    filters: AnomalyFilters
    date_basis_by_rule: dict[Rule, Event]
    total_findings: int
    counts_by_rule: dict[Rule, int]
    baseline: RuleBaseline
    findings: list[Finding]
    limit: int
    offset: int
    next_offset: int | None
