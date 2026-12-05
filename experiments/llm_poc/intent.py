"""Benchmark-only schema, typed intent and guarded SQLite execution."""

from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
import json
import sqlite3
from time import monotonic

from jsonschema import Draft202012Validator

ENUMS = {
    "statuses": ["Open", "Escalated", "Resolved"],
    "priorities": ["Low", "Medium", "High", "Critical"],
    "categories": ["Billing", "General", "Technical"],
}
GROUPS = frozenset(("category", "agent_id", "status", "priority"))
METRICS = {
    "tickets": (None, 1),
    "customer_rating": ("customer_rating", 1),
    "response_time_hours": ("response_time_seconds", 3600),
    "resolution_time_hours": ("resolution_time_seconds", 3600),
}
PERIODS = ("all_time", "this_week", "last_week", "this_month", "last_month", "absolute")
REASONS = ("ambiguous_metric", "ambiguous_date", "mutation_request", "historical_status", "out_of_scope")


def nullable_enum(choices):
    return {"type": ["string", "null"], "enum": [None, *choices]}


def object_schema(properties):
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


SCHEMA = object_schema({
    "operation": {"type": "string", "enum": ["count", "average", "rank", "clarify", "unsupported"]},
    "metric": nullable_enum(METRICS),
    "group_by": nullable_enum(sorted(GROUPS)),
    "filters": object_schema({
        k: {"type": "array", "items": {"type": "string", "enum": values}}
        for k, values in ENUMS.items()
    }),
    "period": {"type": "string", "enum": list(PERIODS)},
    "event": nullable_enum(["created_at", "resolved_at"]),
    "start_date": {"type": ["string", "null"]},
    "end_date_exclusive": {"type": ["string", "null"]},
    "deadline_missed_hours": {"type": ["number", "null"]},
    "direction": nullable_enum(["asc", "desc"]),
    "top_n": {"type": ["integer", "null"]},
    "reason": nullable_enum(REASONS),
})
VALIDATOR = Draft202012Validator(SCHEMA)

PROMPT = """Interpret a support-ticket analytics question. Return only the requested JSON intent.
Use all required keys. Set unused scalar fields to null and unused filter arrays to [].
The logical tickets data has ticket_id, created_at, category, priority, status, response_time_hours,
resolution_time_hours, agent_id, customer_rating, and derived resolved_at. These names describe
the data. Do not write SQL, prose, a numeric answer, or a new field.

Rules:
- count and rank of tickets use metric=tickets. count with group_by returns one count per group.
- average uses the requested measurement. A missing rating is NULL. Use metric=customer_rating
  for averages of ratings; the local engine supplies sample counts and ignores missing ratings.
- rank requires group_by, direction, and top_n; use top_n=1 when asked for the best or worst on a
  stated metric. Group rankings use counts for tickets, and averages for other metrics.
- Explicit status Open means only Open. Unresolved means statuses Open and Escalated together.
- For created tickets use created_at. For work completed during a period use resolved_at and status
  Resolved. Use period=this_month, last_month, this_week, or last_week when explicitly relative.
  The local engine resolves the calendar. Use absolute with YYYY-MM-DD start and exclusive end for
  named calendar periods. For questions without date filtering use all_time and event=null.
- deadline_missed_hours is a count that includes both usable resolved durations strictly over the
  threshold and still-unresolved tickets already older than the threshold. Do not narrow status
  unless the question explicitly requests just one of those groups. The local engine calculates
  the age from the snapshot reference.
- If the question asks for a comparative judgment without specifying the metric, choose clarify
  with reason=ambiguous_metric. Choose unsupported with reason=mutation_request for edits/deletes.
  For clarify/unsupported, use metric/group/event/dates/deadline/direction/top_n=null, empty
  arrays, and period=all_time. For analytical operations the reason is null.
"""


class InvalidIntent(ValueError):
    pass


def parse(content):
    def reject_constant(_):
        raise InvalidIntent("json_non_finite")

    def unique_object(pairs):
        parsed = {}
        for key, value in pairs:
            if key in parsed:
                raise InvalidIntent("json_duplicate_key")
            parsed[key] = value
        return parsed

    try:
        value = json.loads(content, parse_constant=reject_constant, object_pairs_hook=unique_object)
    except (TypeError, json.JSONDecodeError) as error:
        raise InvalidIntent("json_syntax") from error
    if not VALIDATOR.is_valid(value):
        raise InvalidIntent("json_schema")
    return value


def validate(intent):
    operation, metric = intent["operation"], intent["metric"]
    terminal = operation in {"clarify", "unsupported"}
    deadline = intent["deadline_missed_hours"]
    if terminal:
        navigation = ("metric", "group_by", "event", "start_date", "end_date_exclusive",
                      "deadline_missed_hours", "direction", "top_n")
        if (intent["reason"] is None or any(intent[k] is not None for k in navigation)
                or any(intent["filters"].values()) or intent["period"] != "all_time"):
            raise InvalidIntent("invalid_domain_outcome")
        return
    if intent["reason"] is not None or metric is None:
        raise InvalidIntent("missing_or_incompatible_metric")
    if (operation == "count" and metric != "tickets") or (operation == "average" and metric == "tickets"):
        raise InvalidIntent("missing_or_incompatible_metric")
    if operation == "rank":
        if not intent["group_by"] or not intent["direction"] or not 1 <= (intent["top_n"] or 0) <= 20:
            raise InvalidIntent("invalid_ranking")
    elif intent["direction"] is not None or intent["top_n"] is not None:
        raise InvalidIntent("invalid_ranking")
    if deadline is not None:
        value = Decimal(str(deadline)) * 3600
        if (not value.is_finite() or not 0 < value <= 31_536_000 or value != value.to_integral_value()
                or operation != "count" or intent["group_by"] or intent["event"] == "resolved_at"):
            raise InvalidIntent("invalid_deadline")
    if intent["event"] == "resolved_at" and any(v != "Resolved" for v in intent["filters"]["statuses"]):
        raise InvalidIntent("incompatible_completion_status")
    if intent["period"] == "absolute":
        try:
            begin = date.fromisoformat(intent["start_date"])
            end = date.fromisoformat(intent["end_date_exclusive"])
            if not begin < end or begin.isoformat() != intent["start_date"] or end.isoformat() != intent["end_date_exclusive"]:
                raise ValueError
        except (TypeError, ValueError) as error:
            raise InvalidIntent("invalid_period") from error
    elif intent["start_date"] is not None or intent["end_date_exclusive"] is not None:
        raise InvalidIntent("invalid_period")


def bounds(intent, anchor):
    period = intent["period"]
    if period == "all_time":
        return None
    if period == "absolute":
        return tuple(intent[k] + "T00:00:00" for k in ("start_date", "end_date_exclusive"))
    midnight = anchor.replace(hour=0, minute=0, second=0)
    start_week = midnight - timedelta(days=anchor.weekday())
    start_month = midnight.replace(day=1)
    pairs = {
        "this_week": (start_week, anchor + timedelta(seconds=1)),
        "last_week": (start_week - timedelta(days=7), start_week),
        "this_month": (start_month, anchor + timedelta(seconds=1)),
        "last_month": ((start_month - timedelta(days=1)).replace(day=1), start_month),
    }
    return tuple(value.isoformat(timespec="seconds") for value in pairs[period])


def compile_intent(intent, as_of):
    """Labels from the schema map to a finite set of templates and fixed column names."""
    validate(intent)
    operation = intent["operation"]
    if operation in {"clarify", "unsupported"}:
        return None

    anchor = datetime.fromisoformat(as_of)
    where, params = [], []
    for key, column in (("statuses", "status"), ("priorities", "priority"), ("categories", "category")):
        entries = tuple(dict.fromkeys(intent["filters"][key]))
        if entries:
            where.append(f"{column} IN ({','.join('?' for _ in entries)})")
            params.extend(entries)
    interval = bounds(intent, anchor)
    basis = "resolved_at" if intent["event"] == "resolved_at" else "created_at"
    if basis == "resolved_at":
        where.append("resolved_at IS NOT NULL")
    if interval:
        where.extend((f"{basis} >= ?", f"{basis} < ?"))
        params.extend(interval)
    clause = " WHERE " + " AND ".join(where) if where else ""
    if intent["deadline_missed_hours"] is not None:
        limit = int(Decimal(str(intent["deadline_missed_hours"])) * 3600)
        cutoff = (anchor - timedelta(seconds=limit)).isoformat(timespec="seconds")
        return (
            """SELECT
                COUNT(CASE WHEN resolved_at IS NOT NULL AND resolution_time_seconds > ? THEN 1 END),
                COUNT(CASE WHEN status IN ('Open','Escalated') AND created_at < ? THEN 1 END)
               FROM tickets""" + clause,
            [limit, cutoff, *params], "deadline", 1,
        )
    field, divisor = METRICS[intent["metric"]]
    group = intent["group_by"]
    if group is not None and group not in GROUPS:
        raise InvalidIntent("invalid_group")
    if field == "resolution_time_seconds":
        where.append("resolved_at IS NOT NULL")
    if group and field is not None:
        where.append(f"{field} IS NOT NULL")
    clause = " WHERE " + " AND ".join(where) if where else ""
    projection = "COUNT(*), COUNT(*)" if field is None else f"SUM({field}), COUNT({field})"
    if group is None:
        return f"SELECT {projection} FROM tickets{clause}", params, operation, divisor
    grouped = f"SELECT {group}, {projection} FROM tickets{clause} GROUP BY {group} ORDER BY {group}"
    return grouped, params, "rank" if operation == "rank" else "grouped", divisor


def authorizer(action, object_name, field, database, source):
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and object_name == "tickets" and database in {None, "main"}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and field in {"count", "sum"}:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def readonly(database):
    conn = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    conn.set_authorizer(authorizer)
    deadline = monotonic() + 1
    conn.set_progress_handler(lambda: int(monotonic() > deadline), 1000)
    return conn


def execute(database, plan, intent):
    sql, params, mode, divisor = plan
    with closing(readonly(database)) as conn:
        rows = conn.execute(sql, params).fetchall()
    if mode == "deadline":
        late, overdue = rows[0]
        return {"value": late + overdue, "late_resolved": late, "still_overdue": overdue}
    if mode == "count":
        return {"value": rows[0][0]}
    if mode == "average":
        total, n = rows[0]
        return {"value": float(round(Fraction(total, n * divisor), 4)) if n else None, "n": n}
    is_count = intent["metric"] == "tickets"
    scored = [(group, Fraction(total, 1 if is_count else n * divisor), n) for group, total, n in rows]
    if mode == "rank":
        scored.sort(key=lambda row: row[1], reverse=intent["direction"] == "desc")
        if len(scored) > intent["top_n"]:
            boundary = scored[intent["top_n"] - 1][1]
            scored = scored[:intent["top_n"]] + [
                row for row in scored[intent["top_n"]:] if row[1] == boundary
            ]
    values = []
    for group, value, n in scored:
        display = int(value) if is_count else float(round(value, 4))
        values.append({"group": group, "value": display, "n": n})
    return {"rows": values}
