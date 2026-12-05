from datetime import date

from app.anomalies import AnomalyService
from app.config import Settings
from app.contracts import AnomalyFilters
from app.ingest import load_snapshot
from app.repository import Repository
from test_ingest import make_csv


def test_real_counts_global_baseline_and_complete_pagination(real_data):
    _, _, service = real_data
    page = service.page(AnomalyFilters(limit=50))
    assert page.total_findings == 129
    assert page.counts_by_rule == {"long_resolution": 21, "overdue_urgent": 80, "resolution_before_response": 28}
    assert page.baseline.sample_count == 299
    assert page.baseline.threshold_hours == 48.125
    all_findings = list(page.findings)
    while page.next_offset is not None:
        page = service.page(AnomalyFilters(limit=50, offset=page.next_offset))
        all_findings.extend(page.findings)
    assert len({(f.rule, f.ticket_id) for f in all_findings}) == len(all_findings) == 129
    assert all_findings[0].ticket_id == "TKT-108"


def test_anomaly_filter_uses_rule_event_dates(real_data):
    _, _, service = real_data
    march = service.page(AnomalyFilters(rule="long_resolution", start_date=date(2024, 3, 1),
                                      end_date_exclusive=date(2024, 4, 1)))
    assert march.total_findings == 9
    assert march.date_basis_by_rule == {"long_resolution": "resolved_at"}
    assert march.baseline.threshold_hours == 48.125
    no_match = service.page(AnomalyFilters(start_date=date(2025, 1, 1), end_date_exclusive=date(2025, 2, 1)))
    assert no_match.total_findings == 0
    assert no_match.baseline.status == "evaluated"


def test_strict_boundaries_and_zero_spread(tmp_path):
    def build(label, durations):
        rows = [
            (f"TKT-{i:03}", "2024-04-01T00:00:00", "Billing", "High", "Resolved", "1", str(duration),
             "AGT-01", "", "Resolved example") for i, duration in enumerate(durations)
        ]
        rows += [
            ("ANCHOR", "2024-04-02T12:00:00", "Billing", "High", "Open", "0", "", "AGT-01", "", "Anchor"),
            ("EQUAL", "2024-04-01T12:00:00", "Billing", "High", "Escalated", "0", "", "AGT-01", "", "Equal"),
            ("OLDER", "2024-04-01T11:59:59", "Billing", "Critical", "Open", "0", "", "AGT-01", "", "Older"),
        ]
        source, db = tmp_path / f"{label}.csv", tmp_path / f"{label}.sqlite"
        make_csv(source, rows)
        snapshot = load_snapshot(Settings(source=source), db)
        return AnomalyService.build(Repository(db), snapshot)

    service = build("bounds", [1] * 6 + [2] * 12 + [3.5, 3.6])
    assert service.baseline.threshold_hours == 3.5
    assert [(f.rule, f.ticket_id) for f in service.findings] == [
        ("long_resolution", "TKT-019"), ("overdue_urgent", "OLDER"),
    ]
    assert build("flat", [2] * 20).baseline.status == "degenerate_distribution"
    assert build("few", [2] * 19).baseline.status == "insufficient_sample"
