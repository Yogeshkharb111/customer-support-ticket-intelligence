"""SQLite snapshot storage and read-only analytical operations."""

from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
import logging
from pathlib import Path
import sqlite3
from time import monotonic

from .contracts import AppError, DateBounds, Event, Intent, QueryResult, Snapshot

LOGGER = logging.getLogger(__name__)

METRIC_FIELDS = {
    "customer_rating": ("customer_rating", 1),
    "response_time_hours": ("response_time_seconds", 3600),
    "resolution_time_hours": ("resolution_time_seconds", 3600),
}
GROUP_FIELDS = {"agent_id": "agent_id", "category": "category", "priority": "priority", "status": "status"}
FILTER_FIELDS = (
    ("statuses", "status"), ("priorities", "priority"), ("categories", "category"),
    ("agent_ids", "agent_id"), ("ticket_ids", "ticket_id"),
)
TIMING_CONFLICT = "resolution_time_seconds < response_time_seconds"
TICKET_COLUMNS = (
    "ticket_id", "category", "priority", "status", "created_at", "resolved_at",
    "agent_id", "response_time_hrs", "resolution_time_hrs", "customer_rating", "issue_summary",
)
TICKET_SELECT = """
    SELECT ticket_id, category, priority, status, created_at, resolved_at, agent_id,
           response_time_seconds / 3600.0 AS response_time_hrs,
           resolution_time_seconds / 3600.0 AS resolution_time_hrs, customer_rating, issue_summary
    FROM tickets
"""


def _seconds(hours: float) -> int:
    return int(Decimal(str(hours)) * 3600)


def _cutoff(anchor: str, hours: float) -> str:
    moment = datetime.fromisoformat(anchor)
    delta = min(timedelta(seconds=_seconds(hours)), moment - datetime.min)
    return (moment - delta).isoformat(timespec="seconds")


def _clause(conditions: list[str]) -> str:
    return " WHERE " + " AND ".join(conditions) if conditions else ""


def _base_conditions(intent: Intent, bounds: DateBounds | None, basis: Event | None) -> tuple[list[str], list[str | int]]:
    terms: list[str] = []
    values: list[str | int] = []
    for attribute, column in FILTER_FIELDS:
        selections = getattr(intent.filters, attribute)
        if selections:
            placeholders = ", ".join("?" for _ in selections)
            terms.append(f"{column} IN ({placeholders})")
            values.extend(selections)
    if intent.filters.issue_contains is not None:
        terms.append("instr(lower(issue_summary), lower(?)) > 0")
        values.append(intent.filters.issue_contains)
    if bounds:
        event_column = "resolved_at" if basis == "resolved_at" else "created_at"
        terms.append(f"{event_column} >= ?")
        values.append(bounds.start_inclusive)
        if bounds.end_exclusive is not None:
            terms.append(f"{event_column} < ?")
            values.append(bounds.end_exclusive)
    return terms, values

TABLE = """
CREATE TABLE tickets (
    ticket_id TEXT PRIMARY KEY NOT NULL CHECK(length(ticket_id) > 0),
    created_at TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('Billing','Technical','General')),
    priority TEXT NOT NULL CHECK(priority IN ('Low','Medium','High','Critical')),
    status TEXT NOT NULL CHECK(status IN ('Open','Escalated','Resolved')),
    response_time_seconds INTEGER NOT NULL CHECK(response_time_seconds >= 0),
    resolution_time_seconds INTEGER CHECK(resolution_time_seconds >= 0),
    agent_id TEXT NOT NULL CHECK(length(agent_id) > 0),
    customer_rating INTEGER CHECK(customer_rating BETWEEN 1 AND 5),
    issue_summary TEXT NOT NULL CHECK(length(issue_summary) > 0),
    resolved_at TEXT,
    CHECK (
        (status = 'Resolved' AND resolution_time_seconds IS NOT NULL)
        OR (status <> 'Resolved' AND resolution_time_seconds IS NULL AND customer_rating IS NULL)
    ),
    CHECK ((resolved_at IS NOT NULL) = (
        status = 'Resolved' AND resolution_time_seconds >= response_time_seconds
    ))
)
"""


def initialize_database(path: Path, rows: Sequence[tuple]) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN")
        db.execute(TABLE)
        db.executemany("INSERT INTO tickets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)


def _authorize(action: int, name: str | None, detail: str | None, schema: str | None, _: str | None) -> int:
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and name == "tickets" and schema in {None, "main"}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and detail in {"count", "sum", "lower", "instr"}:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class Repository:
    def __init__(self, path: Path) -> None:
        self._uri = path.resolve().as_uri() + "?mode=ro"

    @contextmanager
    def read(self, operation: str) -> Iterator[sqlite3.Connection]:
        deadline = monotonic() + 1
        try:
            with closing(sqlite3.connect(self._uri, uri=True, timeout=0.1)) as db:
                db.row_factory = sqlite3.Row
                db.set_authorizer(_authorize)
                db.set_progress_handler(lambda: int(monotonic() >= deadline), 500)
                yield db
        except sqlite3.Error as error:
            kind = getattr(error, "sqlite_errorcode", 0) & 255
            LOGGER.warning("sqlite_read_failed operation=%s sqlite_code=%s", operation, kind)
            if kind == sqlite3.SQLITE_INTERRUPT:
                raise AppError(504, "query_timeout", "The local query exceeded its time budget. Try a narrower question.") from None
            if kind in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
                        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise AppError(503, "data_unavailable", "The local dataset is unavailable. Restart the application.") from None
            raise AppError(500, "query_execution_failed", "The local query could not be completed. Refer to the request ID.") from None

    def probe(self) -> bool:
        try:
            with self.read("health") as db:
                return db.execute("SELECT 1 FROM tickets LIMIT 1").fetchone() is not None
        except AppError:
            return False

    def rule_rows(self) -> list[sqlite3.Row]:
        with self.read("anomaly_inputs") as db:
            return db.execute("""
                SELECT ticket_id, created_at, category, priority, status,
                       response_time_seconds, resolution_time_seconds, resolved_at
                FROM tickets
            """).fetchall()

    def analytics(
        self,
        intent: Intent,
        snapshot: Snapshot,
        bounds: DateBounds | None,
        basis: Event | None,
        limit: int,
    ) -> QueryResult:
        terms, values = _base_conditions(intent, bounds, basis)
        requires_completion = (
            basis == "resolved_at" or intent.metric == "resolution_time_hours"
            or intent.resolution_over_hours is not None
        )
        with self.read(intent.operation) as db:
            if intent.deadline_missed_hours is not None:
                return self._deadline(db, intent, terms, values, snapshot.as_of, limit)
            warnings: list[str] = []
            evidence: dict[str, int | str] = {}
            if requires_completion:
                conflicts = snapshot.timing_conflict_count if basis == "resolved_at" else db.execute(
                    "SELECT COUNT(*) FROM tickets" + _clause([*terms, TIMING_CONFLICT]), values,
                ).fetchone()[0]
                scope = "snapshot" if basis == "resolved_at" else "filtered_population"
                evidence.update(timing_conflict_count=conflicts, timing_conflict_scope=scope)
                if conflicts:
                    label = "the snapshot" if scope == "snapshot" else "the filtered population"
                    warnings.append(f"{conflicts} timing conflicts in {label} have no usable completion time.")
                terms.append("resolved_at IS NOT NULL")
            if intent.unresolved_older_than_hours is not None:
                terms.extend(("status IN ('Open', 'Escalated')", "created_at < ?"))
                values.append(_cutoff(snapshot.as_of, intent.unresolved_older_than_hours))
            if intent.resolution_over_hours is not None:
                terms.append("resolution_time_seconds > ?")
                values.append(_seconds(intent.resolution_over_hours))
            result = self._select(db, intent, _clause(terms), values, limit)
            result.warnings.extend(warnings)
            result.evidence.update(evidence)
            return result

    @staticmethod
    def _deadline(
        db: sqlite3.Connection, intent: Intent, terms: list[str], values: list[str | int], anchor: str, limit: int,
    ) -> QueryResult:
        hours = intent.deadline_missed_hours
        assert hours is not None
        threshold_values = [_seconds(hours), _cutoff(anchor, hours)]
        late = "resolved_at IS NOT NULL AND resolution_time_seconds > ?"
        overdue = "status IN ('Open', 'Escalated') AND created_at < ?"
        count_late, count_overdue, conflicts = db.execute(
            f"""SELECT COUNT(CASE WHEN {late} THEN 1 END),
                       COUNT(CASE WHEN {overdue} THEN 1 END),
                       COUNT(CASE WHEN {TIMING_CONFLICT} THEN 1 END)
                FROM tickets""" + _clause(terms), [*threshold_values, *values],
        ).fetchone()
        matched = count_late + count_overdue
        if intent.operation == "list":
            where = _clause([*terms, f"(({late}) OR ({overdue}))"])
            result = Repository._list(db, where, [*values, *threshold_values], matched, limit)
        else:
            result = QueryResult(value=matched, matched_count=matched)
        result.evidence = {
            "resolved_late_count": count_late, "unresolved_overdue_count": count_overdue,
            "timing_conflict_count": conflicts, "timing_conflict_scope": "filtered_population",
        }
        if conflicts:
            result.warnings.append(f"{conflicts} timing conflicts could not be evaluated against the deadline.")
        return result

    @staticmethod
    def _list(
        db: sqlite3.Connection, where: str, values: list[str | int], total: int, limit: int,
    ) -> QueryResult:
        rows = db.execute(TICKET_SELECT + where + " ORDER BY created_at DESC, ticket_id ASC LIMIT ?", [*values, limit])
        return QueryResult(columns=list(TICKET_COLUMNS), rows=[dict(row) for row in rows],
                           matched_count=total, truncated=total > limit)

    @staticmethod
    def _select(db: sqlite3.Connection, intent: Intent, where: str, values: list[str | int], limit: int) -> QueryResult:
        if intent.operation in {"count", "list"} and intent.group_by is None:
            count = db.execute("SELECT COUNT(*) FROM tickets" + where, values).fetchone()[0]
            if intent.operation == "list":
                return Repository._list(db, where, values, count, limit)
            return QueryResult(value=count, matched_count=count)
        is_count = intent.metric == "tickets"
        if is_count:
            aggregates, divisor = "COUNT(*), COUNT(*)", 1
        else:
            field, divisor = METRIC_FIELDS[intent.metric]
            aggregates = f"SUM({field}), COUNT({field})"
        if intent.group_by is None:
            total, samples = db.execute(f"SELECT {aggregates} FROM tickets" + where, values).fetchone()
            cohort = db.execute("SELECT COUNT(*) FROM tickets" + where, values).fetchone()[0]
            return QueryResult(value=_rounded(Fraction(total, samples * divisor)) if samples else None,
                               matched_count=cohort, sample_count=samples)
        group = GROUP_FIELDS[intent.group_by]
        selected = db.execute(
            f"SELECT {group}, {aggregates} FROM tickets{where} GROUP BY {group} ORDER BY {group}", values,
        )
        scored = [
            (label, Fraction(total, 1 if is_count else samples * divisor), samples)
            for label, total, samples in selected if samples
        ]
        matched = len(scored)
        first_place_count = None
        if intent.operation == "rank":
            scored.sort(key=lambda record: record[1], reverse=intent.direction == "desc")
            first_place_count = sum(row[1] == scored[0][1] for row in scored) if scored else 0
            position = intent.top_n or 1
            if matched > position:
                boundary = scored[position - 1][1]
                scored = scored[:position] + [row for row in scored[position:] if row[1] == boundary]
        return QueryResult(
            columns=[group, "value", "sample_count"],
            rows=[{group: label, "value": int(score) if is_count else _rounded(score), "sample_count": count}
                  for label, score, count in scored[:limit]],
            matched_count=matched, first_place_count=first_place_count, truncated=len(scored) > limit,
        )


def _rounded(value: Fraction) -> float:
    return float(round(value, 4))
