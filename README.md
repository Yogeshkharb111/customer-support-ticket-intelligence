# Customer Support Ticket Intelligence

A local FastAPI and Jinja2 app for asking questions about a support-ticket snapshot, inspecting anomaly evidence, and checking readiness. The supplied workbook contains 500 tickets. Dashboard totals, anomaly rules, and health are available without an OpenRouter key.

![Dashboard showing ticket totals and anomaly evidence](docs/screenshots/dashboard-desktop.png)

## Features and stack

- Query ticket counts, ratings, rankings and dates in natural language. See the interpreted filters and the evidence behind each answer.
- Filter and page through anomaly findings in the browser or via REST. Dashboard totals, anomalies and data-health checks also work offline.
- Python 3.11+, FastAPI, Uvicorn, Pydantic, Jinja2 and SQLite. openpyxl reads Excel workbooks, and HTTPX connects to OpenRouter for structured intent generation.

## Local setup

Clone the repository after accepting the GitHub invitation. Obtain `support_tickets.xlsx` from the assessment materials and place it beside this README. The workbook and brief are distributed separately. The sole worksheet is selected automatically. The app also reads `support_tickets.csv` when the workbook is absent. Set `TICKETS_PATH` to override the location or `TICKETS_SHEET` to choose an Excel worksheet. Use comma-delimited UTF-8 for CSV.

Prerequisites are Python 3.11 or later with `venv` and `pip`, plus Internet access to install dependencies. Live questions also require a free OpenRouter account. Python 3.13 is the verified release environment. Use a fresh environment directory when switching Python versions to avoid reusing incompatible compiled packages.

For natural-language questions, [configure `.env` once](#enable-natural-language-questions) before starting the server.

### Windows PowerShell

~~~powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade "pip==26.3" "setuptools==84.1.0"
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
~~~

Start the application after setup.

~~~powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
~~~

### Linux and macOS

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade "pip==26.3" "setuptools==84.1.0"
.venv/bin/python -m pip install -r requirements.txt
~~~

~~~bash
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
~~~

Open the [dashboard](http://127.0.0.1:8000/), [interactive API reference](http://127.0.0.1:8000/docs), or [OpenAPI JSON](http://127.0.0.1:8000/openapi.json). The dashboard and JSON are served locally. The interactive reference loads Swagger UI assets from a CDN.

The input headers are `ticket_id`, `created_at`, `category`, `priority`, `status`, `response_time_hrs`, `resolution_time_hrs`, `agent_id`, `customer_rating`, and `issue_summary`. The preview names `resp_time_hrs`, `resol_time_hrs`, and `cust_rating` are accepted aliases. Invalid rows or schemas produce a startup diagnostic. [Dataset analysis](docs/dataset_analysis.md)

## Enable natural-language questions

Create a dedicated key in an OpenRouter free-tier account. If you already have a project-root `.env`, keep it. Otherwise copy [.env.example](.env.example) to `.env` beside this README and set `OPENROUTER_API_KEY` in the copy using a text editor. Save the file as UTF-8. [OpenRouter keys](https://openrouter.ai/settings/keys)

The app reads that `.env` automatically each time it starts, regardless of the current directory. Explicit process environment variables override matching file entries, including blank overrides. Restart the server after changing `.env`. The dashboard, anomalies and health endpoints work with an unset key.

The `.env` file stays local. Keep credentials out of logs, version control, and the question form. OpenRouter receives the question, the logical schema, and the interpretation instructions. Omit sensitive ticket details.

The sole allowed model is `nvidia/nemotron-3.5-super-vl:free`. Keep `OPENROUTER_FALLBACK_MODEL` blank. A question uses at most one completion. The adapter checks endpoint eligibility before dispatch and enforces numeric zero price caps for prompts, completions, and requests. Successful replies need verified origin and zero cost. Free capacity is subject to provider availability and account quota. [OpenRouter routing](https://openrouter.ai/docs/guides/routing/provider-selection) · [Free-tier limits](https://openrouter.ai/docs/api/reference/limits#rate-limits)

## Try the API

~~~powershell
$base = 'http://127.0.0.1:8000'
Invoke-RestMethod "$base/api/v1/health"
Invoke-RestMethod "$base/api/v1/anomalies?rule=long_resolution&limit=5"
Invoke-RestMethod "$base/api/v1/query" -Method Post -ContentType 'application/json' -Body (@{
    question = 'How many critical tickets are unresolved?'
    limit = 20
} | ConvertTo-Json)
~~~

| Method and path | What it returns |
|---|---|
| `GET /api/v1/health` | Snapshot and dependency status. Provider faults give HTTP 200 with `degraded`. If the running app cannot read its SQLite snapshot, it returns 503. |
| `GET /api/v1/anomalies` | Findings, baseline and rule evidence. Optional filters include `rule`, `priority`, `category`, paired `start_date` and `end_date_exclusive`, `limit` and `offset`. Use `next_offset` for pagination. |
| `POST /api/v1/query` | Send a `question` and optional `limit`. Returns `answered`, `clarify`, or `unsupported` with local results and interpretation when applicable. Error responses include a request ID and may include `Retry-After`. |

### Example outputs

The final smoke test verified representative REST and browser questions live against the workbook. Automated tests use controlled intents, and the screenshots show the offline audit.

| Question | Output |
|---|---|
| How many tickets are currently open? | 111 with literal status Open |
| How many critical tickets are unresolved? | 31 across Open and Escalated |
| What is the average customer rating for Technical category tickets? | 3.7404 from 104 ratings |
| Which agent has the lowest average customer rating? | AGT-08, 3.48 from 25 ratings |
| Which agent resolved the most tickets this month? | AGT-07, with one usable April completion through the reference |
| Which agent resolved the most tickets in March 2024? | AGT-01, with 16 usable March completions |
| Show me all Critical tickets not resolved within 12 hours. | 34 tickets, including 31 still overdue and three resolved late. Ten timing conflicts were excluded. |
| Are there any anomalies in resolution times this week? | One, TKT-108 at 119.7 hours against the 48.125-hour fence |
| Which agent is best? | Asks for a ranking metric before calling the model. |

[Browser result](docs/screenshots/question-result.png) · [Filtered anomalies](docs/screenshots/anomalies-filtered.png) · [Mobile dashboard](docs/screenshots/dashboard-mobile.png)

## Architecture

`XLSX or CSV → validated snapshot → read-only SQLite → query and anomaly services → REST and dashboard`

- [Ingest](app/ingest.py) validates the source and loads a private SQLite snapshot in one transaction. The data reference is **2024-04-04 12:23:00** from the latest observed creation or usable completion. The source timezone is unspecified.
- [The provider adapter](app/llm.py) requests structured intent. [Pydantic](app/contracts.py) validates the reply before [query orchestration](app/query.py) dispatches it to the [repository](app/repository.py) or anomaly service. The application compiles allowlisted operations into parameterized SQL and calculates results and explanations locally.
- [Anomaly rules](app/anomalies.py) flag usable resolution durations above `Q3 + 1.5 × IQR`, Open or Escalated High/Critical tickets older than 24 hours, and resolutions recorded before the first response. The workbook yields 21, 80, and 28 findings respectively. The 28 timing conflicts retain their source status and ratings and are excluded from completion calculations.
- FastAPI serves the versioned REST routes and the Jinja2 dashboard in one local process. Both interfaces share query, anomaly, and readiness services. Startup builds a fresh snapshot and normal shutdown removes the temporary database.

[High-level design](docs/HLD.md) · [Low-level design](docs/LLD.md) · [Sequence diagrams](docs/sequence_diagrams.html) · [LLM benchmark](docs/llm_evaluation.html) · [Release audit](docs/release_audit.md)

Open the HTML reports from a local checkout to use their browser features.

## Limitations and troubleshooting

| Situation | What to check |
|---|---|
| Startup fails | Check file placement, input path, worksheet name, or the row and field reported in the terminal. Restart after changing the input. |
| `pydantic_core` import fails after a Python upgrade | Create a fresh virtual environment and install the pinned dependencies. Reusing a directory across Python versions can retain incompatible binaries. |
| Query returns 503 and dashboard works | For `model_not_configured`, check the project-root `.env` and any explicit process override. For `model_unavailable`, wait for eligible route metadata or the cooldown. For `model_auth_failed`, replace the key and restart. |
| Query returns 429 or 504 | Honor `Retry-After` when present, then submit again. Each submission has its own single-call budget. |
| Query returns 502, clarification, or unsupported | Rephrase with an explicit metric or date period. The model can misinterpret new phrasing. Structured validation constrains the operations it can request. |
| Dates are historical | Relative phrases use the workbook reference. Weeks start on Monday. Status is a snapshot, completion times are inferred, and agent attribution uses the assigned agent. |
| Deployment scope | One trusted local dataset and one process. The final smoke test covered eight questions with seven free completions at $0 reported cost. Further paraphrases and provider availability can vary. |

## Tests

~~~powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -B -m pytest -q
~~~

Place the supplied workbook at the project root for the workbook integration tests. Automated tests use stubbed completions or mocked HTTP and block real inference. The [release audit](docs/release_audit.md) contains the live and offline results, requirements matrix, findings, and browser evidence.

The suite passed all **87 tests** on Windows with Python 3.11 and 3.13. On Linux or macOS, use `.venv/bin/python` in the test commands. The live acceptance run matched **8 of 8** expected outcomes using **7** free-model completions at **$0.00** reported cost.

## Future improvements

Evaluate more query paraphrases and adversarial inputs against the same reference answers. Measure larger workloads before adding indexes or moving to shared storage. Validate category-specific anomaly baselines if operational labels become available.
