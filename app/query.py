"""Validated natural-language orchestration and deterministic result text."""

from asyncio import to_thread
from datetime import datetime, timedelta
import re

from .anomalies import EVENT_BY_RULE, AnomalyService
from .contracts import (
    RULES, UNRESOLVED, AppError, DateBounds, Event, Intent, Interpretation,
    QueryRequest, QueryResponse, QueryResult, Reason, Snapshot, intent_schema, parse_intent,
)
from .llm import IntentProvider
from .repository import Repository

MODEL_SCHEMA = intent_schema()
INSTRUCTIONS = """Interpret a support-ticket analytics question and return the required JSON intent.
Use every required key. Set unused scalars to null and unused arrays to [].
The logical tickets data has ticket_id, created_at, category, priority, status, response_time_hours,
resolution_time_hours, agent_id, customer_rating, issue_summary and derived resolved_at.
Do not return SQL, a numeric answer or free-form prose.

- Use metric=tickets for count and list. Average uses a numeric metric. A rating average uses
  customer_rating; the application counts rated samples and ignores missing ratings.
- Use group_by only for explicit grouped breakdowns or rankings. “Average rating for Billing”
  uses categories=["Billing"] and group_by=null. “Count tickets by status” groups by status.
- A rank needs a grouping dimension and a direction. Use top_n=1 for a single winner. If “best”
  or “worst” supplies no metric, clarify with reason=ambiguous_metric and do not guess.
- Literal Open means status Open. Unresolved means both Open and Escalated. For urgent or
  high-priority tickets use High and Critical unless the user specifies only the literal High.
- Use created_at for creation cohorts and resolved_at when the question asks when work finished.
  For completions during a period, select Resolved. Choose this_month, last_month, this_week or
  last_week for those relative words. Python resolves relative dates. For named dates or months,
  use an absolute range, YYYY-MM-DD start and exclusive end. Keep dates null for relative periods.
  Ratings have no event date of their own. Current ticket status means status in the snapshot.
- “Not resolved within N hours” uses deadline_missed_hours for both resolved late and still overdue.
  Leave status unrestricted unless the question explicitly requests just one population.
  “Unresolved older than N hours” uses unresolved_older_than_hours. Completed tickets over a
  duration use resolution_over_hours. Use at most one threshold and only for count or list.
- For resolution-time anomalies use operation=anomalies and rule=long_resolution. Urgent
  overdue anomalies use overdue_urgent. Timing conflicts use resolution_before_response.
  Anomalies accept category and priority filters and a period; metric, group_by and event are null.
- For requests to change data, use unsupported and reason=mutation_request. Prior status or live
  status is unsupported with historical_status. Clarify missing metrics, ambiguous periods or
  multiple questions. Terminal intents have all_time, null analytics options and empty filters.
"""
TERMINAL: dict[Reason, str] = {
    "ambiguous_date": "Which dates should I use? You can give a month or a start and end date.",
    "ambiguous_metric": "Which metric should I rank by? For example, ticket count, average customer rating, or average resolution time.",
    "historical_status": "The source records status at the snapshot. Ask about a creation cohort or a completion period.",
    "unknown_field": "That field is unavailable. Try ticket counts, response or resolution hours, ratings, or anomalies.",
    "multiple_questions": "Ask one analytical question at a time.",
    "out_of_scope": "This service answers read-only questions about the support ticket snapshot.",
    "mutation_request": "This is a read-only ticket snapshot. Ask for a count, a list, an average, or anomalies.",
}
RANK_WORD = re.compile(
    r"\b(?:best|worst|top|bottom|rank(?:ed|ing)?|highest|lowest|most|fewest|least)\b", re.I,
)
RANK_TARGET = re.compile(r"\b(?:agent(?:s)?|categor(?:y|ies)|priorit(?:y|ies)|status(?:es)?)\b", re.I)
RANK_METRIC = re.compile(
    r"\b(?:rat(?:e|es|ed|ing|ings)|satisfaction|scores?|response|resolution|resolved|closed|completed|handled|"
    r"ticket count|ticket volume|(?:most|fewest|least|number of) tickets|by tickets|(?:total|count) tickets)\b",
    re.I,
)
GROUP_SIGNAL = re.compile(
    r"\b(?:per|each|every|breakdown|compare|across|group(?:ed)? by|"
    r"by (?:category|categories|agent|priority|status))\b",
    re.I,
)
GROUP_FILTERS = {"category": "categories", "priority": "priorities", "status": "statuses", "agent_id": "agent_ids"}
MODEL_METRICS = {
    "customer_rating": "customer rating",
    "response_time_hours": "response time in hours",
    "resolution_time_hours": "resolution time in hours",
}
ANOMALY_COLUMNS = [
    "rule", "ticket_id", "priority", "category", "status", "event_at",
    "observed_hours", "threshold_hours", "comparison", "reason",
]


def period_bounds(intent: Intent, snapshot: Snapshot) -> DateBounds | None:
    if intent.period == "all_time":
        return None
    if intent.period == "absolute":
        return DateBounds(start_inclusive=f"{intent.start_date}T00:00:00",
                          end_exclusive=f"{intent.end_date_exclusive}T00:00:00")
    anchor = datetime.fromisoformat(snapshot.as_of)
    midnight = anchor.replace(hour=0, minute=0, second=0)
    if intent.period.endswith("week"):
        start = midnight - timedelta(days=anchor.weekday())
        previous = start - min(timedelta(days=7), start - datetime.min)
    else:
        start = midnight.replace(day=1)
        previous = (start - timedelta(days=1)).replace(day=1) if start > datetime.min else start
    if intent.period.startswith("last_"):
        return DateBounds(start_inclusive=previous.isoformat(timespec="seconds"),
                          end_exclusive=start.isoformat(timespec="seconds"))
    after = anchor + timedelta(seconds=1) if anchor < datetime.max.replace(microsecond=0) else None
    return DateBounds(start_inclusive=start.isoformat(timespec="seconds"),
                      end_exclusive=after.isoformat(timespec="seconds") if after else None)


def _normalize(intent: Intent, question: str) -> Intent:
    field = GROUP_FILTERS.get(intent.group_by)
    if (intent.operation in {"count", "average"} and field and len(getattr(intent.filters, field)) == 1
            and not GROUP_SIGNAL.search(question)):
        # A singleton input filter does not make a scalar question a grouped result.
        intent = intent.model_copy(update={"group_by": None})
    filters = intent.filters
    if not filters.statuses:
        if intent.unresolved_older_than_hours is not None:
            filters = filters.model_copy(update={"statuses": list(UNRESOLVED)})
        elif intent.event == "resolved_at" or intent.metric == "resolution_time_hours" or intent.resolution_over_hours is not None:
            filters = filters.model_copy(update={"statuses": ["Resolved"]})
    return intent.model_copy(update={"filters": filters})


def _number(value: int | float) -> str:
    return f"{value:,.4f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"


def result_text(intent: Intent, result: QueryResult) -> str:
    if intent.operation == "anomalies":
        label = "anomaly finding matches" if result.matched_count == 1 else "anomaly findings match"
        return f"{result.matched_count:,} {label} the selection."
    if intent.deadline_missed_hours is not None:
        return (
            f"{result.matched_count:,} tickets missed the {_number(intent.deadline_missed_hours)}-hour deadline. "
            f"{result.evidence['resolved_late_count']:,} resolved late and "
            f"{result.evidence['unresolved_overdue_count']:,} are still overdue in this snapshot."
        )
    if intent.operation == "list" or intent.operation == "count" and intent.group_by is None:
        word = "ticket matches" if result.matched_count == 1 else "tickets match"
        return f"{result.matched_count:,} {word} the selection."
    if intent.operation == "rank" and result.rows:
        first = result.rows[0]
        if result.first_place_count and result.first_place_count > 1:
            return (f"{result.first_place_count:,} groups tie for first at {_number(first['value'])}. "
                    "See the table for group names and sample counts.")
        return (f"{first[intent.group_by]} ranks first at {_number(first['value'])}, "
                f"from {first['sample_count']:,} {'tickets' if intent.metric == 'tickets' else 'measurements'}.")
    if intent.group_by:
        return f"{result.matched_count:,} groups have a qualifying result."
    if result.value is None:
        return "The selection has no recorded measurements for this average."
    return (f"The average {MODEL_METRICS[intent.metric]} is {_number(result.value)} "
            f"across {result.sample_count:,} recorded measurements.")


class QueryService:
    def __init__(self, repository: Repository, snapshot: Snapshot, anomalies: AnomalyService, provider: IntentProvider) -> None:
        self.repository = repository
        self.snapshot = snapshot
        self.anomalies = anomalies
        self.provider = provider

    async def run(self, request: QueryRequest) -> QueryResponse:
        question = request.question
        if not await to_thread(self.repository.probe):
            raise AppError(503, "data_unavailable", "The local snapshot is unavailable. Restart the application.")
        has_rank_metric = bool(RANK_METRIC.search(question))
        if RANK_WORD.search(question) and RANK_TARGET.search(question) and not has_rank_metric:
            return self._clarify_rank()
        intent = parse_intent(await self.provider.complete(question, INSTRUCTIONS, MODEL_SCHEMA))
        if intent.operation == "rank" and not has_rank_metric:
            return self._clarify_rank()
        if intent.operation in {"clarify", "unsupported"}:
            return QueryResponse(status=intent.operation, snapshot=self.snapshot,
                                 answer=TERMINAL[intent.reason or "out_of_scope"])
        intent = _normalize(intent, question)
        bounds = period_bounds(intent, self.snapshot)
        basis: Event | None = intent.event or ("created_at" if bounds or intent.deadline_missed_hours else None)
        interpretation = self._interpretation(intent, bounds, basis)
        if intent.operation == "anomalies":
            result = self._anomaly_result(intent, bounds, request.limit)
        else:
            result = await to_thread(self.repository.analytics, intent, self.snapshot, bounds, basis, request.limit)
        return QueryResponse(status="answered", answer=result_text(intent, result), snapshot=self.snapshot,
                             interpretation=interpretation, result=result)

    def _clarify_rank(self) -> QueryResponse:
        return QueryResponse(status="clarify", answer=TERMINAL["ambiguous_metric"], snapshot=self.snapshot)

    @staticmethod
    def _interpretation(intent: Intent, bounds: DateBounds | None, basis: Event | None) -> Interpretation:
        date_basis = basis
        if intent.operation == "anomalies":
            date_basis = EVENT_BY_RULE[intent.rule] if intent.rule else "by_rule"
        return Interpretation(
            operation=intent.operation, metric=intent.metric, group_by=intent.group_by, filters=intent.filters,
            period=intent.period, bounds=bounds, date_basis=date_basis, direction=intent.direction,
            top_n=(intent.top_n or 1) if intent.operation == "rank" else None, rule=intent.rule,
            deadline_missed_hours=intent.deadline_missed_hours,
            unresolved_older_than_hours=intent.unresolved_older_than_hours,
            resolution_over_hours=intent.resolution_over_hours,
        )

    def _anomaly_result(self, intent: Intent, bounds: DateBounds | None, limit: int) -> QueryResult:
        rules = (intent.rule,) if intent.rule else RULES
        records = self.anomalies.select(rules, tuple(intent.filters.categories), tuple(intent.filters.priorities), bounds)
        baseline = self.anomalies.baseline
        evidence, warnings = {}, []
        if "long_resolution" in rules:
            evidence = {"baseline_status": baseline.status, "baseline_sample_count": baseline.sample_count,
                        "upper_fence_hours": baseline.threshold_hours}
            if baseline.status != "evaluated":
                warnings.append("The long-resolution rule was not evaluated because the baseline is too small or has no spread.")
        return QueryResult(columns=ANOMALY_COLUMNS, rows=[record.model_dump() for record in records[:limit]],
                           matched_count=len(records), truncated=len(records) > limit, evidence=evidence, warnings=warnings)
