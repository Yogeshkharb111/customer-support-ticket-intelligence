from collections import Counter
from contextlib import closing
import csv
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from openpyxl import Workbook
import pytest

from app.config import ROOT, Settings
from app.contracts import AppError
from app.ingest import HEADERS, IngestError, load_snapshot
from app.repository import Repository


EXAMPLE_ROWS = [
    ("TKT-0001", "2024-02-29 01:30", " technical ", "critical", "open", "0", "", "AGT-01", "", "Login"),
    ("TKT-0002", "2024-02-29T03:00:00", "Billing", "High", "Resolved", "2", "1.5", "AGT-02", "4", "Refund"),
    ("TKT-0003", "2024-02-29T03:00:00", "Billing", "Low", "Resolved", "1", "2", "AGT-02", "", "Invoice"),
]


def make_csv(path, rows, headers=HEADERS):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(headers)
        writer.writerows(rows)


def test_actual_workbook(tmp_path):
    source = ROOT / "support_tickets.xlsx"
    expected = "9c93e68617b9384f6cfc8c55fc36e4221736e8086d3162b70da03ff78780ca91"
    snapshot = load_snapshot(Settings(), tmp_path / "actual.sqlite")
    assert snapshot.ticket_count == 500
    assert snapshot.status_counts.model_dump() == dict(Open=111, Escalated=62, Resolved=327)
    assert snapshot.usable_completion_count == 299
    assert snapshot.timing_conflict_count == 28
    assert snapshot.as_of == "2024-04-04T12:23:00"
    assert snapshot.created_coverage.minimum == "2024-01-01T08:54:00"
    assert snapshot.created_coverage.maximum == "2024-03-30T18:06:00"
    assert snapshot.resolved_coverage.minimum == "2024-01-01T11:36:00"
    assert snapshot.resolved_coverage.maximum == snapshot.as_of
    assert snapshot.source_sha256 == sha256(source.read_bytes()).hexdigest() == expected
    repo = Repository(tmp_path / "actual.sqlite")
    with repo.read("test_totals") as db:
        rows = db.execute("SELECT * FROM tickets").fetchall()
    assert len({r["ticket_id"] for r in rows}) == 500
    assert Counter(r["category"] for r in rows) == {"Billing": 159, "Technical": 152, "General": 189}
    assert Counter(r["priority"] for r in rows) == {"Low": 142, "Medium": 169, "High": 134, "Critical": 55}
    assert Counter(r["customer_rating"] for r in rows) == {1: 14, 2: 33, 3: 69, 4: 116, 5: 95, None: 173}
    assert Counter(r["created_at"][:7] for r in rows) == {"2024-01": 165, "2024-02": 147, "2024-03": 188}
    assert Counter(r["resolved_at"][:7] for r in rows if r["resolved_at"]) == {
        "2024-01": 95, "2024-02": 92, "2024-03": 111, "2024-04": 1,
    }
    agents = Counter(r["agent_id"] for r in rows)
    assert [agents[f"AGT-{number:02}"] for number in range(1, 13)] == [46, 40, 34, 37, 27, 46, 47, 42, 50, 35, 47, 49]
    assert sum(r["resolution_time_seconds"] is not None for r in rows) == 327


def test_csv_workbook_equivalence_and_blank_resolved_rating(tmp_path):
    aliases = tuple({"response_time_hrs":"resp_time_hrs", "resolution_time_hrs":"resol_time_hrs",
                     "customer_rating":"cust_rating"}.get(header, header) for header in HEADERS)
    csv_path = tmp_path / "sample.csv"
    make_csv(csv_path, [EXAMPLE_ROWS[0], [""] * 10, *EXAMPLE_ROWS[1:]], aliases)
    xlsx_path = tmp_path / "sample.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(HEADERS)
    for id_, created, *fields in EXAMPLE_ROWS:
        sheet.append([id_, datetime.fromisoformat(created), *fields])
    book.save(xlsx_path)
    book.close()
    snapshots = []
    db_rows = []
    for i, path in enumerate((csv_path, xlsx_path)):
        db_path = tmp_path / f"sample{i}.sqlite"
        snapshots.append(load_snapshot(Settings(source=path), db_path))
        with Repository(db_path).read("test_equivalence") as db:
            db_rows.append([tuple(row) for row in db.execute("SELECT * FROM tickets ORDER BY ticket_id")])
    assert db_rows[0] == db_rows[1]
    assert db_rows[0][0][0] == "TKT-0001"
    assert db_rows[0][1][-1] is None
    assert db_rows[0][2][-1] == "2024-02-29T05:00:00"
    assert snapshots[0].model_dump(exclude={"source_sha256"}) == snapshots[1].model_dump(exclude={"source_sha256"})


@pytest.mark.parametrize("rows,match", [
    ([EXAMPLE_ROWS[0]] * 2, "unique"),
    ([EXAMPLE_ROWS[0][:-1]], "expected 10"),
    ([], "no ticket records"),
    ([(EXAMPLE_ROWS[0][:5] + ("NaN",) + EXAMPLE_ROWS[0][6:])], "whole seconds"),
    ([(EXAMPLE_ROWS[0][:2] + ("Other",) + EXAMPLE_ROWS[0][3:])], "category"),
    ([(EXAMPLE_ROWS[1][:8] + ("6",) + EXAMPLE_ROWS[1][9:])], "customer_rating"),
])
def test_invalid_source_never_writes_snapshot(tmp_path, rows, match):
    source = tmp_path / "test.csv"
    database = tmp_path / "tickets.sqlite"
    make_csv(source, rows)
    with pytest.raises(IngestError, match=match):
        load_snapshot(Settings(source=source), database)
    assert not database.exists()


def test_duplicate_aliases_and_missing_file(tmp_path):
    source = tmp_path / "test.csv"
    make_csv(source, EXAMPLE_ROWS, (*HEADERS[:6], "resp_time_hrs", *HEADERS[7:]))
    with pytest.raises(IngestError, match="duplicate columns"):
        load_snapshot(Settings(source=source), tmp_path / "bad.sqlite")
    with pytest.raises(IngestError, match="source is missing"):
        load_snapshot(Settings(source=tmp_path / "absent.xlsx"), tmp_path / "bad.sqlite")


def test_worksheet_config_and_formula_rejection(tmp_path):
    source = tmp_path / "test.xlsx"
    with closing(Workbook()) as book:
        book.active.title = "tickets"
        book.create_sheet("other")
        book["tickets"].append(HEADERS)
        book["tickets"].append((*EXAMPLE_ROWS[0][:-1], "=1+1"))
        book.save(source)
    with pytest.raises(IngestError, match="TICKETS_SHEET"):
        load_snapshot(Settings(source=source), tmp_path / "bad.sqlite")
    with pytest.raises(IngestError, match="formula"):
        load_snapshot(Settings(source=source, sheet="tickets"), tmp_path / "bad.sqlite")


def test_read_connection_cannot_change_rows_or_read_schema(tmp_path):
    source = tmp_path / "test.csv"
    make_csv(source, EXAMPLE_ROWS)
    db = tmp_path / "test.sqlite"
    load_snapshot(Settings(source=source), db)
    repository = Repository(db)
    assert repository.probe()
    for statement in ("UPDATE tickets SET status = 'Open' WHERE 0", "SELECT name FROM sqlite_schema"):
        with pytest.raises(AppError, match="local query"):
            with repository.read("test_read_only") as conn:
                conn.execute(statement)
    with repository.read("test_unchanged") as conn:
        assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 3
