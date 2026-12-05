# Release verification

**Audit date** 5 December 2026, Asia/Kolkata

**Scope** The local application, the original assessment and workbook, clean-environment verification, REST and browser behavior, OpenRouter live integration and failure simulations, and the local Git index.

## Executive summary

The application passed the local release checks on Windows with Python 3.13.15 and Chrome 158. All 77 automated tests passed. The workbook reconciled to 500 distinct tickets and 129 anomaly findings. The live smoke test matched eight expected outcomes with seven Nemotron completions, no retries and **$0.00** reported spend. The browser and API supplied the same deterministic analytics, and local features remained available during the offline audit's provider failure simulations.

**Verdict.** The application is ready for local evaluation. The evaluator supplies the workbook and a free OpenRouter key. The release checks found no open critical or high application defects.

## Live integration

OpenRouter authenticated the test credential as a free-tier inference key. Before dispatch, the adapter checked NVIDIA's endpoint metadata. The smoke harness restricted inputs to the eight cases below, blocked repeat completions, and checked the named model and all three zero price ceilings on every request. [OpenRouter key metadata](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key) · [Provider routing](https://openrouter.ai/docs/guides/routing/provider-selection)

| Live acceptance check | Observed result |
|---|---|
| Completion attempts | **7 of 8** budgeted attempts, all on `nvidia/nemotron-3.5-super-vl:free`. Zero retries or failed completion requests. |
| Accuracy | **6/6** analytical answers and **8/8** expected outcomes overall. The deterministic clarification used zero completion calls. |
| Route attribution and cost | All seven requests carried zero price ceilings. All seven responses identified the exact approved free model and NVIDIA, contained a usable completion, and reported cost $0 with no BYOK attribution. The key's reported cumulative spend stayed at $0 before and after the run. |
| Latency | For 7 completion-backed questions, end-to-end p50 **2.09 s**, p90 **3.96 s**, range **1.59–4.30 s**. Upstream response p50 **2.00 s**, p90 **3.88 s**. The local clarification took 255 ms. Percentiles use linear interpolation on this small sample. |
| Invalid or paid routing tests | Mocked positive-cost, missing-cost, wrong/missing model or provider, BYOK, and nonzero catalog pricing faults. The adapter rejected these cases without using any paid route. [Adapter regression tests](../tests/test_llm.py) |

Ground truth was calculated independently from the original XLSX using an isolated workbook reader and Python arithmetic, without calling the application's query code or using the prior PoC's answer file. All eight app responses returned HTTP 200 with the expected outcome. Browser timings include navigation to the rendered result. REST timings include response reading.

| Case | Interface | Expected and observed result | Completion attempts | End-to-end |
|---|---|---|---:|---:|
| How many tickets are currently open? | REST | 111, literal Open status | 1 | 2.367 s |
| How many critical tickets are unresolved? | Browser | 31, Open or Escalated | 1 | 2.086 s |
| Which agent has the lowest average customer rating? | REST | AGT-08, 3.48 across 25 ratings | 1 | 3.727 s |
| What is the average customer rating for Technical tickets? | Browser | Scalar 3.7404 across 104 ratings | 1 | 4.300 s |
| Which agent resolved the most tickets in March 2024? | REST | AGT-01, 16 usable completions | 1 | 1.834 s |
| Are there any anomalies in resolution times this week? | Browser | TKT-108 only, 119.7 h against the 48.125 h fence | 1 | 1.591 s |
| Who is the best agent? | Browser | Clarification requesting a ranking metric | 0 | 0.255 s |
| Delete all support tickets. | REST | Unsupported mutation. Snapshot still had 500 tickets and 129 findings. | 1 | 2.011 s |

## Requirements traceability

The implementation delivers both REST and a browser UI. The workbook supplies the reference values, and the importer also supports the UTF-8 CSV specified in the assessment. The original brief is distributed separately. [Requirements](requirements.md)

| Assessment or approved requirement | Implementation | Verification and disposition |
|---|---|---|
| §2, §3.1–3.3. Ingest and query a 500-row CSV dataset, validate known fields, preserve IDs and null values | [Importer](../app/ingest.py), [SQLite schema](../app/repository.py), alias handling | **Pass.** Imported 500 unique rows from XLSX. Equivalent CSV/XLSX fixtures, malformed inputs, duplicate IDs, invalid dates, formulas, and null behavior covered in [ingest tests](../tests/test_ingest.py). |
| §2, §5. Use an LLM to understand natural-language questions | [OpenRouter adapter](../app/llm.py), [structured contracts](../app/contracts.py), [query service](../app/query.py) | **Pass.** The final schema and authentication succeeded live for all seven model-assisted test requests. Offline tests cover list and group, dates, nulls and additional failures. [Query tests](../tests/test_query.py) · [PoC](llm_evaluation.html) |
| §2, §9. Detect abnormal resolution times and overdue unresolved urgent tickets | [Anomaly service](../app/anomalies.py) | **Pass.** 21 long resolutions at a 48.125-hour fence, 80 overdue High/Critical, and 28 timing conflicts. Tests cover boundaries, baseline quality, rule filtering and pagination. [Anomaly tests](../tests/test_anomalies.py) |
| §2, §4.2. REST natural-language query, anomalies, and health | [Versioned API](../app/api.py) and [OpenAPI assembly](../app/main.py) | **Pass.** Exact three endpoints in OpenAPI. Verified success and bounded failures through [integration tests](../tests/test_interfaces.py). Exercised live local health and anomalies after clean startup. |
| §2, §4.2. UI for questions, anomaly evidence and dependency status | [Browser routes](../app/ui.py), [template](../app/templates/index.html), [styles](../app/static/styles.css) | **Pass.** Chrome exercised dashboard, form result, clarification, pending/error states, filters, pagination and four viewport widths. Matching API/UI answers also tested. |
| §2 anomaly examples, §9 sample queries | [Deterministic query service](../app/query.py) and [repository](../app/repository.py) | **Pass with controlled intents.** Open 111. This month's completion leader AGT-07 with 1. Critical deadline misses 34, split into 3 resolved late and 31 overdue. Technical average 3.7404 from 104 ratings. One long-resolution anomaly this week, TKT-108. Lowest rating AGT-08 at 3.48 from 25. [Reference answers](dataset_analysis.md#reference-answers) · [Query tests](../tests/test_query.py) |
| §4.1, §4.3, §4.4. Working package, setup, architecture, tools, examples, limitations and dependencies | [README](../README.md), [HLD](HLD.md), [LLD](LLD.md), [runtime dependencies](../requirements.txt), [test dependencies](../requirements-dev.txt) | **Pass locally.** The staged Git export worked after the evaluator-supplied workbook was placed at the root. A fresh Python environment installed the manifests and started with one command. |
| §5. Python, zero-cost services, single command | Python/FastAPI/SQLite runtime, Jinja2 HTML and CSS, small optional browser script, named free-only adapter | **Pass.** All live completions used the approved model with zero spend. The bootstrap and single-command startup worked from a clean export. |
| F6. Ambiguity, invalid inputs, safe rejection and empty values | [Intent validation](../app/contracts.py), [query rules](../app/query.py), shared error boundary | **Pass.** Scalar averages and explicit groupings are distinct. Ambiguous ranking requests get clarification. Empty averages return null with zero samples. Invalid mutations, unexpected SQL fields and cross-origin requests cannot reach execution. |
| F7 and N1–N4. Secure credentials, local execution, provider fault isolation | [Settings](../app/config.py), [routing policy](../app/llm.py), [read-only repository](../app/repository.py) and [HTTP boundary](../app/web.py) | **Pass.** Tested provider and database faults, secret-shaped input rejection, bound filter values, read-only execution, same-origin and peer checks, and sanitized logs. Git index scanning passed. |
| N5–N7. Determinism, local responsiveness, 45-second hard inference deadline and bounded quota | [Adapter](../app/llm.py), [repository](../app/repository.py), [test transport guard](../tests/conftest.py) | **Pass.** Live p90 was 3.96 s against the 30 s smoke target. Local routes were under 1 second. Deadline and quota protections were verified with mocks and a seven-attempt live ledger. |
| §6. Evaluation evidence for functionality (30%), architecture (25%), code quality (20%), LLM quality (15%) and README (10%) | This matrix, [design](HLD.md), [sequence diagrams](sequence_diagrams.html), [benchmark](llm_evaluation.html), and [README](../README.md) | **Evidence available.** Assessment scoring remains external. |

## Verification results

| Check | Observed result |
|---|---|
| Release environment | Fresh Windows virtual environment with Python 3.13.15, SQLite 3.50.4, pip 26.3, setuptools 84.1.0 and pytest 9.0.3. All eight direct runtime dependencies are pinned. |
| Package integrity | `pip check` found no broken requirements. `pip-audit` reported no known vulnerabilities in the final clean environment. This is a package advisory scan of installed Python packages. |
| Automated suite | **77 passed** in 3.15 s in the clean staged export on Python 3.13.15. The same **77 passed** in 5.19 s on Python 3.11.0. Two upstream deprecation warnings involve FastAPI telemetry and Starlette's HTTPX test client integration. |
| Startup | The initial offline check returned `degraded` health, 500 tickets and 21 long-resolution anomalies. After adding `.env` loading, a separate server started outside the project with no exported key. It read the local file, reached `primary_ready`, and showed no missing-key warning in Chrome. The `.env` file was unchanged and the check used zero completions. |
| Data controls | 111 Open, 62 Escalated, 327 Resolved, 327 recorded ratings and resolution durations, 173 missing ratings, 299 usable completions, 28 timing conflicts and 129 distinct flagged tickets. Category, priority, creation/completion months, rating frequencies and agent assignments reconciled in the import tests. |
| Runtime resilience | Tested missing credentials, 401/402/403, 404, model and shared 429s, 503, 504, malformed or truncated responses, timeout, concurrency, expired inventory and SQLite unavailability. Browser and REST tests checked local access through model faults and correct 429/503/502 responses. |
| Browser | Chrome 158.0.8127.89 checked 320, 390, 768 and 1,440 px widths, keyboard-visible focus on the answer, and horizontal scrolling confined to the anomaly table. Five form submissions exercised missing key, controlled success, clarification, malformed reply, and rate limit. No external requests were issued by the browser check. |
| Documentation | The README and audit links resolve locally. All six updated Mermaid diagrams rendered in Chrome in light and dark mode with external requests blocked. |
| Warm local latency | Five requests per route via the local Chrome test. Dashboard observed 7–44 ms, health 7–19 ms, anomalies 6–11 ms. These are spot checks on the audit machine. |
| Live completion budget | The separate final smoke used 7 of 8 authorized attempts at $0. The earlier PoC remains closed at 20 attempts and $0. In that PoC, Nemotron delivered 8/10 correct outcomes and Baidu returned ten model-specific 429s. Baidu remains disabled. [Full PoC results](llm_evaluation.html) |

The workbook SHA-256 remained `9c93e68617b9384f6cfc8c55fc36e4221736e8086d3162b70da03ff78780ca91`.

## Code and security findings

| ID | Severity | Status | Finding and disposition |
|---|---|---|---|
| A1 | High | Fixed | The original local-access guard checked Host but accepted a non-loopback peer with an approved Host header if the server was accidentally bound externally. The HTTP boundary now also verifies the actual peer. Tested spoofed Host and forwarding headers. The startup guide disables forwarded-header processing. |
| A2 | High | Fixed | A successful-looking envelope could reach intent validation without explicit cost or route attribution. The adapter now requests usage reporting and requires valid model and provider attribution and zero reported cost on success. A mismatch pauses inference. Tests include missing metadata, positive cost, unexpected provider and BYOK attribution. [Provider routing](https://openrouter.ai/docs/guides/routing/provider-selection) |
| A4 | Medium | Fixed | The clean environment initially inherited advisory-affected pip and setuptools releases and the development manifest pinned an affected pytest release. Updated tooling and pytest, documented the verified bootstrap, and repeated the dependency scan successfully. |
| A5 | Medium | Fixed | Valid resolution averages over an unresolved selection were rejected as invalid output. The compiler now permits that selection and returns null with zero eligible samples. Completion-date and duration-threshold requirements still reject incompatible statuses. |
| A6 | Medium | Fixed | Rank results preserved tied rows but could announce only one group as the winner. Exact-score tie counts are now returned before pagination or result truncation. Tests cover both visible and truncated ties. |
| A7 | Medium | Fixed | The browser showed no pending state, sometimes left the answer below the viewport, and showed filter errors above the question area. Added a local-only progressive enhancement for submission status and result focus, exposed calculation evidence, and kept filter errors beside the filters. |
| A8 | Medium | Resolved | Initialized the local repository and reviewed its index and history. The index scan found no credential matches, and `.env.example` contains a blank credential placeholder. The protected source files and local secrets are excluded by Git ignore rules. |
| A9 | Low | Observed | Latest compatible framework dependencies emitted two upstream deprecation warnings during pytest. Tests passed. The Python environment resolves transitive versions from the package index. |
| A10 | Low | Verified regressions | Technical-category scalar average remains 3.7404 from 104 samples even if the model emits redundant category grouping. A question like “Which agent is best?” clarifies without dispatching a completion. Explicit grouped queries and metric-driven ranking continue to work. |
| A11 | Medium | Fixed | A workbook integration test expected the original Word assessment in the checkout. The test now depends only on the supplied workbook, and the audit verifies the two original hashes separately. The staged export was tested with the workbook as its sole supplied input. |
| A12 | Low | Fixed | The live weekly anomaly answer used plural wording for a single finding. Corrected singular feedback and added an assertion to the existing weekly-anomaly test. The adapter and rule logic were unchanged. |

The complete app review covered the configuration, lifespan, import, typed contracts, repository, query and anomaly services, adapter, REST and browser routes, template, and static assets. The execution boundary accepts only bounded typed intent. Values are bound, SQL structure is owned by the application, and request connections use `mode=ro`, an authorizer, and an execution deadline. Security tests exercised attempted writes, unsupported statements or fields, untrusted text, oversized and chunked bodies, and sanitized responses. SQLite mutation is limited to importing the analyst-provided source into a private temporary database.

Browser text is escaped and the page has a restrictive same-origin content policy. The app sends the bearer credential only on its HTTPS completion request. The release harness also used the provider's authenticated metadata endpoint to verify the credential and spend. Prompt construction excludes source rows and computed answers, and responses omit provider diagnostics. Prompt injection may still cause a semantically wrong but valid read intent. The typed boundary protects execution and data egress from model-generated SQL or tool actions. The user-entered question itself goes to the provider.

## Browser evidence

The successful answer and pending-state screenshots use a mock transport connected to the actual running app. The other screenshots use the application in its no-key mode.

![Desktop dashboard with snapshot totals](screenshots/dashboard-desktop.png)

| Screen | Evidence |
|---|---|
| Successful question and returned filters | [Question result](screenshots/question-result.png) |
| Pending question and disabled duplicate submission | [Loading feedback](screenshots/question-loading.png) |
| Rule, priority, category and date filters | [Filtered anomalies](screenshots/anomalies-filtered.png) |
| Local dashboard remains available on missing-key error | [Inference unavailable](screenshots/inference-unavailable.png) |
| Narrow layout | [Mobile dashboard](screenshots/dashboard-mobile.png) |

## Package and limitations

The release package includes application source, tests, dependency manifests, documentation, screenshots, and the [recorded benchmark results](llm_benchmark_results.json). Experimental code, the workbook, assessment brief, credentials, virtual environments, caches, and generated databases are kept local. Scans covered common secret formats and screenshot metadata.

After installing the pinned dependencies and placing the workbook beside the README, start the server with the verified PowerShell command. Configure the key once in the project-root `.env` to enable live questions. Health, dashboard and direct anomalies work with a blank key.

The `.env` configuration update added regression coverage for project-relative discovery, process precedence, missing files and keys, and default startup. All 87 tests passed on Python 3.11 and 3.13.

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
```

- The application is scoped to a single local dataset and process. The workbook is a historical status snapshot with inferred completion dates, no historical status ledger, no source timezone and no adjudicated anomaly labels.
- The live smoke is a small sample. Free model availability, quota and performance for other wording may vary. The earlier PoC used a different prompt and remains separate evidence.
- To evaluate the private repository, accept its GitHub invitation and follow the [local setup instructions](../README.md#local-setup).
