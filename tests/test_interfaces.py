import json
import re

from fastapi.testclient import TestClient
import httpx
import pytest

from app import config
from app.config import Settings
from app.contracts import AppError
from app.llm import ORIGIN
from app.main import create_app
from conftest import FakeProvider, intent
from test_ingest import EXAMPLE_ROWS, make_csv
from test_llm import catalog, reply


BASE = "http://127.0.0.1:8000"


def client(provider=None, settings=None, peer="127.0.0.1"):
    return TestClient(create_app(settings or Settings(), provider), base_url=BASE, client=(peer, 50123))


def test_unconfigured_startup_dashboard_health_and_anomalies_are_local():
    with client() as c:
        health = c.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["status"] == "degraded"
        assert health.json()["data"]["state"] == "ready"
        assert health.json()["model"]["state"] == "unconfigured"
        assert health.json()["snapshot"]["ticket_count"] == 500
        assert re.fullmatch(r"[0-9a-f]{32}", health.headers["x-request-id"])
        dashboard = c.get("/")
        assert dashboard.status_code == 200
        for text in ("Support Ticket Analysis", "129 findings", "28 timing conflicts", "48.125 h", "OPENROUTER_API_KEY"):
            assert text in dashboard.text
        assert dashboard.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in dashboard.headers["content-security-policy"]
        assert "script-src 'self'" in dashboard.headers["content-security-policy"]
        assert c.get("/static/styles.css").status_code == 200
        assert c.get("/static/dashboard.js").status_code == 200
        page = c.get("/api/v1/anomalies?limit=20&offset=20").json()
        assert (page["total_findings"], len(page["findings"]), page["next_offset"]) == (129, 20, 40)
        post = c.post("/api/v1/query", json={"question": "How many tickets are open?"})
        assert post.status_code == 503
        assert post.json()["error"]["code"] == "model_not_configured"
        assert post.json()["error"]["request_id"] == post.headers["x-request-id"]
        assert c.get("/api/v1/anomalies").status_code == 200


def test_default_startup_loads_dotenv_without_missing_key_warning(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("OPENROUTER_API_KEY=sk-or-v1-" + "3" * 64 + "\n", encoding="utf-8")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    for name in ("OPENROUTER_API_KEY", "OPENROUTER_PRIMARY_MODEL", "OPENROUTER_FALLBACK_MODEL", "LLM_PROVIDER",
                 "OPENROUTER_TIMEOUT_SECONDS", "OPENROUTER_MAX_OUTPUT_TOKENS", "TICKETS_PATH", "TICKETS_SHEET"):
        monkeypatch.delenv(name, raising=False)

    async def mock_catalog(request):
        assert request.method == "GET"
        assert "authorization" not in request.headers
        return httpx.Response(200, json=catalog())

    monkeypatch.setattr("app.main.transport_client", lambda: httpx.AsyncClient(
        base_url=ORIGIN, transport=httpx.MockTransport(mock_catalog),
    ))

    with TestClient(create_app(), base_url=BASE, client=("127.0.0.1", 50123)) as c:
        page = c.get("/")
        assert page.status_code == 200 and "Model setup needed" not in page.text
        state = c.get("/api/v1/health").json()["model"]["state"]
        assert state in {"checking", "primary_ready"}


def test_openapi_and_shared_query_behavior():
    fake = FakeProvider(intent(operation="average", metric="customer_rating", group_by="category",
                               filters={"categories": ["Technical"]}))
    question = "What is the average customer rating for Technical category tickets?"
    with client(fake) as c:
        spec = c.get("/openapi.json").json()
        assert set(spec["paths"]) == {"/api/v1/query", "/api/v1/anomalies", "/api/v1/health"}
        assert "429" in spec["paths"]["/api/v1/query"]["post"]["responses"]
        data = c.post("/api/v1/query", json={"question": question}).json()
        assert data["status"] == "answered"
        assert data["result"]["value"] == 3.7404
        assert data["result"]["sample_count"] == 104
        browser = c.post("/query", data={"question": question})
        assert browser.status_code == 200 and data["answer"] in browser.text
        assert "Questions go to OpenRouter" in browser.text
        assert len(fake.calls) == 2
        assert c.get("/api/v1/health").json()["status"] == "ready"
        page = c.get("/?rule=overdue_urgent&priority=Critical&limit=5&offset=5")
        assert page.status_code == 200
        assert "31 matching" in page.text and "Showing 6–10 of 31" in page.text
        assert "Previous" in page.text and "Next" in page.text
        assert len(fake.calls) == 2


@pytest.mark.parametrize("url", [
    "/api/v1/anomalies?rule=bogus",
    "/api/v1/anomalies?priority=Private",
    "/api/v1/anomalies?limit=0",
    "/api/v1/anomalies?offset=-1",
    "/api/v1/anomalies?start_date=2024-01-01",
    "/api/v1/anomalies?start_date=1700000000&end_date_exclusive=2024-02-01",
    "/api/v1/anomalies?start_date=2024-03-01&end_date_exclusive=2024-02-01",
    "/api/v1/anomalies?unknown=1",
])
def test_filters_are_validated(url):
    with client(FakeProvider()) as c:
        response = c.get(url)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid_input"


def test_browser_filter_pairs_and_blank_controls():
    with client(FakeProvider()) as c:
        assert c.get("/?rule=&priority=&category=&start_date=&end_date_exclusive=").status_code == 200
        invalid = c.get("/?start_date=2024-01-01")
        assert invalid.status_code == 422 and "increasing order" in invalid.text
        assert invalid.text.index('id="anomalies"') < invalid.text.index('role="alert"')
        empty = c.get("/?rule=long_resolution&start_date=2025-01-01&end_date_exclusive=2025-02-01")
        assert empty.status_code == 200 and "No findings match these filters" in empty.text


def test_no_model_calls_for_bad_body_host_origin_or_credential(caplog):
    fake = FakeProvider()
    with client(fake) as c:
        assert c.post("/api/v1/query", json={"question": " ", "limit": 0}).status_code == 422
        assert c.post("/api/v1/query", content="{", headers={"content-type": "application/json"}).status_code == 422
        assert c.post("/api/v1/query", json={"question": "Count", "model": "paid"}).status_code == 422
        assert c.post("/api/v1/query", json={"question": "X" * 17000}).status_code == 413
        assert c.post("/query", content=iter((b"question=", b"x" * 17000)),
                      headers={"content-type": "application/x-www-form-urlencoded"}).status_code == 413
        assert c.post("/query", headers={"Origin": "https://other.example"}, data={"question": "Count"}).status_code == 403
        assert c.post("/query", headers={"Sec-Fetch-Site": "cross-site"}, data={"question": "Count"}).status_code == 403
        assert c.get("/", headers={"Host": "elsewhere.example"}).status_code == 400
        secret_shaped = "sk-or-v1-" + "a" * 64
        refused = c.post("/query", data={"question": secret_shaped})
        assert refused.status_code == 422
        assert secret_shaped not in refused.text and secret_shaped not in caplog.text
        assert not fake.calls


def test_loopback_host_header_does_not_bypass_peer_restriction():
    fake = FakeProvider()
    with client(fake, peer="192.0.2.1") as c:
        assert c.get("/").status_code == 403
        request = c.post("/api/v1/query", json={"question": "Count tickets"},
                         headers={"X-Forwarded-For": "127.0.0.1"})
        assert request.status_code == 403 and request.json()["error"]["code"] == "local_access_only"
        assert not fake.calls


def test_reason_response_and_health_when_snapshot_disappears(monkeypatch):
    fake = FakeProvider(error=AppError(429, "model_rate_limited", "Retry later.", 37))
    with client(fake) as c:
        result = c.post("/api/v1/query", json={"question": "Count open tickets"})
        assert result.status_code == 429 and result.headers["Retry-After"] == "37"
        assert result.json()["error"]["code"] == "model_rate_limited"
        browser = c.post("/query", data={"question": "Count open tickets"})
        assert browser.status_code == 429 and "Retry after 37 s" in browser.text
        current = c.app.state.services
        monkeypatch.setattr(current.repository, "probe", lambda: False)
        health = c.get("/api/v1/health")
        assert health.status_code == 503
        assert health.json()["status"] == "unavailable"
        assert health.json()["error"]["request_id"] == health.headers["X-Request-ID"]
        assert c.get("/api/v1/anomalies").status_code == 503
        query = c.post("/api/v1/query", json={"question": "Which agent is best?"})
        assert query.status_code == 503 and query.json()["error"]["code"] == "data_unavailable"
        assert len(fake.calls) == 2
        assert c.get("/").status_code == 503


@pytest.mark.parametrize("upstream, expected, code, counted", [
    (429, 429, "model_rate_limited", 1),
    (503, 503, "model_unavailable", 1),
    (200, 502, "invalid_model_output", 2),
])
def test_full_adapter_faults_preserve_dashboard(monkeypatch, upstream, expected, code, counted):
    from threading import Event

    checks_done = Event()
    posts = []

    async def handler(request):
        if request.method == "GET":
            response = httpx.Response(200, json=catalog())
            checks_done.set()
            return response
        posts.append(request)
        if upstream == 200:
            body = reply(choices=[{"finish_reason": "stop", "message": {"content": "not JSON"}}])
            return httpx.Response(200, json=body)
        return httpx.Response(upstream, headers={"Retry-After": "60"}, json={"error": {"message": "private detail"}})

    monkeypatch.setattr("app.main.transport_client", lambda: httpx.AsyncClient(
        base_url=ORIGIN, transport=httpx.MockTransport(handler),
    ))
    settings = Settings.from_env({"OPENROUTER_API_KEY": "sk-or-v1-" + "0" * 64})
    with client(settings=settings) as c:
        assert checks_done.wait(2)
        assert c.get("/api/v1/health").json()["model"]["state"] == "primary_ready"
        question = "How many tickets are currently open?"
        error = c.post("/api/v1/query", json={"question": question})
        assert error.status_code == expected and error.json()["error"]["code"] == code
        assert "private detail" not in error.text
        browser = c.post("/query", data={"question": question})
        assert browser.status_code == expected and 'role="alert"' in browser.text
        assert "private detail" not in browser.text and "129 findings" in browser.text
        if upstream != 200:
            assert 0 < int(browser.headers["Retry-After"]) <= 60
            assert c.get("/api/v1/health").json()["status"] == "degraded"
        assert c.get("/api/v1/anomalies").json()["total_findings"] == 129
        assert len(posts) == counted


def test_template_escapes_question_and_source_summaries(tmp_path):
    source = tmp_path / "example.csv"
    text = "<script>alert('test')</script>"
    make_csv(source, [(*EXAMPLE_ROWS[0][:-1], text)])
    fake = FakeProvider(intent(operation="list"))
    with client(fake, Settings(source=source)) as c:
        page = c.post("/query", headers={"Origin": BASE}, data={"question": "List " + text})
        assert page.status_code == 200
        assert text not in page.text
        assert "&lt;script&gt;" in page.text
        result = c.post("/api/v1/query", json={"question": "List tickets"}).json()
        assert result["result"]["rows"][0]["issue_summary"] == text
