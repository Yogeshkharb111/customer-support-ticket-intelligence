"""Import one immutable snapshot of a CSV file or workbook into SQLite."""

from collections import Counter
from collections.abc import Iterator
from contextlib import closing
import csv
from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from defusedxml.common import DefusedXmlException
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .config import ROOT, Settings
from .contracts import CATEGORIES, PRIORITIES, STATUSES, Coverage, Snapshot, StatusCounts
from .repository import initialize_database

HEADERS = (
    "ticket_id", "created_at", "category", "priority", "status", "response_time_hrs",
    "resolution_time_hrs", "agent_id", "customer_rating", "issue_summary",
)
ALIASES = {
    "resp_time_hrs": "response_time_hrs",
    "resol_time_hrs": "resolution_time_hrs",
    "cust_rating": "customer_rating",
}
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(:[0-9]{2})?")
MAX_DURATION_SECONDS = (datetime.max - datetime.min).days * 86400


class IngestError(ValueError):
    """A startup diagnostic that identifies a field or source problem."""


class TicketRow(NamedTuple):
    ticket_id: str
    created_at: str
    category: str
    priority: str
    status: str
    response_time_seconds: int
    resolution_time_seconds: int | None
    agent_id: str
    customer_rating: int | None
    issue_summary: str
    resolved_at: str | None


def source_path(settings: Settings) -> Path:
    if settings.source is not None:
        path = settings.source
    else:
        workbook = ROOT / "support_tickets.xlsx"
        path = workbook if workbook.exists() else ROOT / "support_tickets.csv"
    if path.suffix.lower() not in {".csv", ".xlsx"}:
        raise IngestError("Use an .xlsx or .csv source file in TICKETS_PATH.")
    if not path.is_file():
        raise IngestError("The ticket source is missing. Place support_tickets.xlsx at the project root or set TICKETS_PATH.")
    return path


def _source_rows(raw: bytes, suffix: str, sheet: str | None) -> Iterator[tuple[int, tuple[object, ...]]]:
    if suffix.lower() == ".csv":
        reader = csv.reader(StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        for values in reader:
            yield reader.line_num, tuple(values)
        return
    workbook = load_workbook(BytesIO(raw), read_only=True, keep_links=False, data_only=False)
    try:
        name = sheet or (workbook.sheetnames[0] if len(workbook.sheetnames) == 1 else None)
        if name not in workbook.sheetnames:
            raise IngestError("Choose an existing worksheet with TICKETS_SHEET.")
        worksheet = workbook[name]
        # Recompute the streamed range from actual cells, including cells past a stale dimension.
        worksheet.reset_dimensions()
        for number, cells in enumerate(worksheet.iter_rows(), 1):
            if any(cell.data_type in {"f", "e"} for cell in cells):
                raise IngestError(f"Row {number}: formula and Excel error cells are unsupported.")
            yield number, tuple(cell.value for cell in cells)
    finally:
        workbook.close()


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IngestError(f"{field} must be nonempty text.")
    return value.strip()


def _enum(value: object, field: str, choices: tuple[str, ...]) -> str:
    folded = _text(value, field).casefold()
    for choice in choices:
        if folded == choice.casefold():
            return choice
    raise IngestError(f"{field} must be one of {', '.join(choices)}.")


def _created(value: object) -> datetime:
    if isinstance(value, str) and TIMESTAMP.fullmatch(value.strip()):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            pass
    if not isinstance(value, datetime) or value.tzinfo is not None or value.microsecond:
        raise IngestError("created_at must be an ISO wall-clock datetime to whole seconds.")
    return value


def _duration(value: object, field: str) -> int:
    try:
        seconds = Decimal(str(value)) * 3600
        if (seconds.is_finite() and 0 <= seconds <= MAX_DURATION_SECONDS
                and seconds == seconds.to_integral_value()):
            return int(seconds)
    except DecimalException:
        pass
    raise IngestError(f"{field} must be nonnegative hours representable in whole seconds.")


def _rating(value: object) -> int | None:
    if _blank(value):
        return None
    try:
        rating = Decimal(str(value))
        if rating.is_finite() and 1 <= rating <= 5 and rating == rating.to_integral_value():
            return int(rating)
    except DecimalException:
        pass
    raise IngestError("customer_rating must be an integer between 1 and 5.")


def _ticket(record: dict[str, object]) -> TicketRow:
    ticket = _text(record["ticket_id"], "ticket_id")
    created = _created(record["created_at"])
    category = _enum(record["category"], "category", CATEGORIES)
    priority = _enum(record["priority"], "priority", PRIORITIES)
    status = _enum(record["status"], "status", STATUSES)
    response = _duration(record["response_time_hrs"], "response_time_hrs")
    resolution_value = record["resolution_time_hrs"]
    resolution = None if _blank(resolution_value) else _duration(resolution_value, "resolution_time_hrs")
    agent = _text(record["agent_id"], "agent_id")
    rating = _rating(record["customer_rating"])
    summary = _text(record["issue_summary"], "issue_summary")
    if status != "Resolved" and (resolution is not None or rating is not None):
        raise IngestError("Unresolved tickets require blank resolution_time_hrs and customer_rating.")
    if status == "Resolved" and resolution is None:
        raise IngestError("Resolved tickets require resolution_time_hrs.")
    completed = None
    if resolution is not None and resolution >= response:
        try:
            completed = (created + timedelta(seconds=resolution)).isoformat(timespec="seconds")
        except OverflowError:
            raise IngestError("The computed resolution timestamp is out of range.") from None
    return TicketRow(ticket, created.isoformat(timespec="seconds"), category, priority, status, response,
                     resolution, agent, rating, summary, completed)


def _read_tickets(raw: bytes, path: Path, sheet: str | None) -> list[TicketRow]:
    records: list[TicketRow] = []
    ids: set[str] = set()
    try:
        with closing(_source_rows(raw, path.suffix, sheet)) as rows:
            first = next(rows, None)
            if first is None:
                raise IngestError("The ticket source is empty.")
            headers = tuple(ALIASES.get(value.strip(), value.strip()) if isinstance(value, str) else "" for value in first[1])
            if len(headers) != len(HEADERS) or set(headers) != set(HEADERS):
                raise IngestError("The header contains missing, unknown or duplicate columns. See the README for the schema.")
            for number, values in rows:
                if all(_blank(value) for value in values):
                    continue
                # XLSX streaming omits trailing blank cells while CSV has explicit field separators.
                if path.suffix.lower() == ".xlsx" and len(values) < len(headers):
                    values += (None,) * (len(headers) - len(values))
                if len(values) != len(headers):
                    raise IngestError(f"Row {number}: expected {len(headers)} fields.")
                try:
                    record = _ticket(dict(zip(headers, values, strict=True)))
                    if record.ticket_id in ids:
                        raise IngestError("ticket_id must be unique.")
                except IngestError as error:
                    raise IngestError(f"Row {number}: {error}") from None
                ids.add(record.ticket_id)
                records.append(record)
    except (BadZipFile, InvalidFileException, ParseError, DefusedXmlException, UnicodeError, csv.Error, KeyError, OSError):
        raise IngestError("The ticket source could not be parsed as a valid XLSX or UTF-8 CSV.") from None
    if not records:
        raise IngestError("The ticket source contains headers but no ticket records.")
    return records


def load_snapshot(settings: Settings, database: Path) -> Snapshot:
    path = source_path(settings)
    try:
        raw = path.read_bytes()
    except OSError:
        raise IngestError("The ticket source could not be read. Check its path and permissions.") from None
    rows = _read_tickets(raw, path, settings.sheet)
    created = [row.created_at for row in rows]
    resolved = [row.resolved_at for row in rows if row.resolved_at is not None]
    totals = Counter(row.status for row in rows)
    snapshot = Snapshot(
        source_sha256=sha256(raw).hexdigest(),
        ticket_count=len(rows),
        as_of=max(max(created), max(resolved, default="")),
        created_coverage=Coverage(minimum=min(created), maximum=max(created)),
        resolved_coverage=Coverage(minimum=min(resolved), maximum=max(resolved)) if resolved else None,
        timing_conflict_count=totals["Resolved"] - len(resolved),
        usable_completion_count=len(resolved),
        status_counts=StatusCounts(Open=totals["Open"], Escalated=totals["Escalated"], Resolved=totals["Resolved"]),
    )
    try:
        initialize_database(database, rows)
    except sqlite3.Error:
        raise IngestError("Could not initialize the private ticket snapshot.") from None
    return snapshot
