from asyncio import run
import json

import pytest

from app.anomalies import AnomalyService
from app.config import Settings
from app.contracts import AppError, QueryRequest, intent_schema, parse_intent
from app.ingest import load_snapshot
from app.query import QueryService
from app.repository import Repository
from conftest import FakeProvider, intent
from test_ingest import EXAMPLE_ROWS, make_csv


def ask(real_data, text, answer, limit=100):
    fake = FakeProvider(answer)
    response = run(QueryService(*real_data, fake).run(QueryRequest(question=text, limit=limit)))
    assert len(fake.calls) == 1
    return response


@pytest.mark.parametrize("question,filters,count", [
    ("How many tickets are currently open?", {"statuses": ["Open"]}, 111),
    ("How many critical tickets are unresolved?", {"statuses": ["Open", "Escalated"], "priorities": ["Critical"]}, 31),
    ("How many resolved tickets are there?", {"statuses": ["Resolved"]}, 327),
    ("How many tickets mention a percent sign?", {"issue_contains": "%"}, 0),
    ("How many tickets match an unknown ID?", {"ticket_ids": ["TKT-UNKNOWN"]}, 0),
])
def test_deterministic_counts(real_data, question, filters, count):
    response = ask(real_data, question, intent(filters=filters))
    assert response.result.value == response.result.matched_count == count


def test_grouped_average_regression_and_explicit_grouping(real_data):
    model = intent(operation="average", metric="customer_rating", group_by="category",
                   filters={"categories": ["Technical"]})
    scalar = ask(real_data, "What is the average customer rating for Technical category tickets?", model)
    assert scalar.interpretation.group_by is None
    assert scalar.result.value == 3.7404
    assert scalar.result.sample_count == 104
    assert scalar.result.rows == []
    grouped = ask(real_data, "Give me the average rating by category for Technical tickets.", model)
    assert grouped.interpretation.group_by == "category"
    assert grouped.result.rows == [{"category": "Technical", "value": 3.7404, "sample_count": 104}]


def test_ambiguous_rank_stops_before_model_or_sql(real_data):
    fake = FakeProvider(intent(operation="rank", group_by="agent_id", direction="desc",
                               period="last_month", event="resolved_at"))
    response = run(QueryService(*real_data, fake).run(QueryRequest(question="Which agent did worst last month?")))
    assert response.status == "clarify"
    assert response.result is None
    assert "metric" in response.answer
    assert not fake.calls


def test_hostile_intent_and_unsupported_mutation_are_not_executed(real_data):
    terminal = intent(operation="unsupported", metric=None, reason="mutation_request")
    response = ask(real_data, "Delete all tickets", terminal)
    assert response.status == "unsupported" and response.result is None
    with pytest.raises(AppError) as invalid:
        ask(real_data, "Read tickets", intent(sql="SELECT 1"))
    assert invalid.value.code == "invalid_model_output"
    with pytest.raises(AppError):
        parse_intent('{"operation":"count","operation":"list"}')


def test_rank_relative_and_absolute(real_data):
    ratings = ask(real_data, "Which agent has the lowest average customer rating?",
                  intent(operation="rank", group_by="agent_id", metric="customer_rating", direction="asc"))
    assert ratings.result.rows == [{"agent_id": "AGT-08", "value": 3.48, "sample_count": 25}]
    assert ratings.result.matched_count == 12
    april = ask(real_data, "Which agent resolved the most tickets this month?",
                intent(operation="rank", group_by="agent_id", direction="desc", period="this_month", event="resolved_at"))
    assert april.result.rows[0] == {"agent_id": "AGT-07", "value": 1, "sample_count": 1}
    assert april.interpretation.bounds.end_exclusive == "2024-04-04T12:23:01"
    assert april.interpretation.filters.statuses == ["Resolved"]
    assert april.result.evidence["timing_conflict_count"] == 28
    # Explicit historical ranking selects the real March completion leader.
    march = ask(real_data, "Who resolved the most tickets in March 2024?",
                intent(operation="rank", group_by="agent_id", direction="desc", period="absolute", event="resolved_at",
                       start_date="2024-03-01", end_date_exclusive="2024-04-01"))
    assert march.result.rows[0]["agent_id"] == "AGT-01"
    assert march.result.rows[0]["value"] == 16


def test_empty_average_group_counts_and_list_cap(real_data):
    average = ask(real_data, "Average rating for escalated tickets?",
                  intent(operation="average", metric="customer_rating", filters={"statuses": ["Escalated"]}))
    assert average.result.value is None and average.result.sample_count == 0
    duration = ask(real_data, "Average resolution time for open tickets?",
                   intent(operation="average", metric="resolution_time_hours", filters={"statuses": ["Open"]}))
    assert duration.result.value is None and duration.result.sample_count == 0
    counts = ask(real_data, "Count open tickets by category.",
                 intent(group_by="category", filters={"statuses": ["Open"]}))
    assert {row["category"]: row["value"] for row in counts.result.rows} == dict(Billing=42, General=39, Technical=30)
    listing = ask(real_data, "List open tickets.", intent(operation="list", filters={"statuses": ["Open"]}), limit=2)
    assert listing.result.matched_count == 111 and listing.result.truncated
    assert len(listing.result.rows) == 2
    assert listing.result.rows[0]["created_at"] >= listing.result.rows[1]["created_at"]


def test_combined_deadline_and_anomaly_rules(real_data):
    answer = ask(real_data, "Show all Critical tickets not resolved within 12 hours.",
                 intent(operation="list", filters={"priorities": ["Critical"]}, deadline_missed_hours=12), limit=100)
    assert answer.result.matched_count == len(answer.result.rows) == 34
    assert answer.result.evidence == {
        "resolved_late_count": 3, "unresolved_overdue_count": 31,
        "timing_conflict_count": 10, "timing_conflict_scope": "filtered_population",
    }
    anomaly = ask(real_data, "Are there anomalies in resolution times this week?",
                  intent(operation="anomalies", metric=None, period="this_week", rule="long_resolution"))
    assert anomaly.result.matched_count == 1
    assert anomaly.answer == "1 anomaly finding matches the selection."
    assert anomaly.result.rows[0]["ticket_id"] == "TKT-108"
    assert anomaly.interpretation.date_basis == "resolved_at"


def test_leap_day_exact_filter_and_rank_ties(tmp_path):
    csv = tmp_path / "tickets.csv"
    rows = [EXAMPLE_ROWS[0], EXAMPLE_ROWS[1], EXAMPLE_ROWS[2],
            ("TKT-0004", "2024-03-01T00:00:00", "Billing", "Low", "Resolved", "1", "2", "AGT-01", "4", "Invoice")]
    make_csv(csv, rows)
    db = tmp_path / "tickets.sqlite"
    snapshot = load_snapshot(Settings(source=csv), db)
    repo = Repository(db)
    services = (repo, snapshot, AnomalyService.build(repo, snapshot))
    february = ask(services, "How many tickets created on February 29?", intent(
        period="absolute", start_date="2024-02-29", end_date_exclusive="2024-03-01"))
    assert february.result.value == 3
    rank = intent(operation="rank", metric="customer_rating", direction="desc", group_by="agent_id", top_n=1)
    tied = ask(services, "Who has the highest rating among agents?", rank)
    assert [row["agent_id"] for row in tied.result.rows] == ["AGT-01", "AGT-02"]
    assert "2 groups tie for first" in tied.answer
    capped = ask(services, "Who has the highest rating among agents?", rank, limit=1)
    assert capped.result.matched_count == 2 and capped.result.truncated
    assert capped.result.first_place_count == 2


def test_schema_is_closed_and_all_required_and_validation_has_bounds():
    schema = intent_schema()
    for node in (schema, schema["properties"]["filters"]):
        assert node["additionalProperties"] is False
        assert set(node["required"]) == set(node["properties"])
    for invalid in [intent(period="absolute", start_date="2024-03-01", end_date_exclusive="2024-02-01"),
                    intent(filters={"agent_ids": [str(i) for i in range(21)]}),
                    intent(unresolved_older_than_hours=24, filters={"statuses": ["Resolved"]}),
                    intent(resolution_over_hours=0.00001), intent(operation="average")]:
        with pytest.raises(AppError):
            parse_intent(json.dumps(invalid))
