import json

import httpx
import pytest

from app.anomalies import AnomalyService
from app.config import Settings
from app.contracts import ModelStatus
from app.ingest import load_snapshot
from app.repository import Repository


@pytest.fixture(autouse=True)
def prevent_live_http(monkeypatch):
    async def blocked(*args, **kwargs):
        raise AssertionError("Automated tests must use a mock or ASGI HTTP transport.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


@pytest.fixture(scope="session")
def real_data(tmp_path_factory):
    path = tmp_path_factory.mktemp("support") / "private.sqlite"
    snapshot = load_snapshot(Settings(), path)
    repository = Repository(path)
    return repository, snapshot, AnomalyService.build(repository, snapshot)


def intent(**changes):
    filters = {"statuses": [], "priorities": [], "categories": [], "agent_ids": [],
               "ticket_ids": [], "issue_contains": None}
    filters.update(changes.pop("filters", {}))
    return {
        "operation": "count", "metric": "tickets", "group_by": None, "filters": filters,
        "period": "all_time", "event": None, "start_date": None, "end_date_exclusive": None,
        "deadline_missed_hours": None, "unresolved_older_than_hours": None, "resolution_over_hours": None,
        "direction": None, "top_n": None, "rule": None, "reason": None, **changes,
    }


class FakeProvider:
    def __init__(self, answer=None, error=None):
        self.answer = intent() if answer is None else answer
        self.error = error
        self.calls = []

    def readiness(self):
        return ModelStatus(state="primary_ready", model_id="mock", message="Verified mock")

    async def complete(self, question, instructions, schema):
        self.calls.append((question, instructions, schema))
        if self.error:
            raise self.error
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
