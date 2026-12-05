# High-level design

The [standalone sequence diagrams](sequence_diagrams.html) trace startup, user requests, local analytics, and dependency failures across these components.

## Architecture

Run one local FastAPI application with three versioned REST endpoints and a small server-rendered web page. Both interfaces call the same Python services. The importer creates a private SQLite snapshot and prepares local dashboard counts, the anomaly baseline and the reference timestamp. A provider-independent intent interface delegates language interpretation to an OpenRouter free-tier adapter. The spreadsheet, database, analytics and answer rendering stay local. [Requirements](requirements.md)

```mermaid
flowchart LR
    Source["Configured XLSX or UTF-8 CSV"]
    Browser["Browser"]
    Client["REST client"]
    OpenRouter["OpenRouter free-tier API"]

    subgraph App["One Python application on 127.0.0.1"]
        Import["Startup import and validation"]
        DB[("Private SQLite snapshot")]
        UI["Server-rendered UI"]
        API["Versioned REST API"]
        NL["Query orchestration and validation"]
        LLM["Intent provider interface"]
        Adapter["OpenRouter adapter and verified free routes"]
        Rules["Anomaly rules and evidence"]
        Repo["Read-only ticket repository"]
        Health["Dashboard and health"]
    end

    Source --> Import --> DB
    Import --> Rules
    Browser --> UI
    Client --> API
    UI --> NL
    API --> NL
    UI --> Rules
    API --> Rules
    UI --> Health
    API --> Health
    NL --> LLM --> Adapter
    Adapter <-->|"Minimal query context / candidate intent"| OpenRouter
    NL -->|"Validated intent to SQL"| Repo
    NL --> Rules
    Rules --> Repo
    Health --> Repo
    Health -->|"Cached readiness only"| Adapter
    Repo --> DB
```

| Component | Responsibility and boundary |
| --- | --- |
| Startup importer | Select one local input, normalize the documented header aliases, validate all rows, and publish a complete dataset snapshot. Report source fingerprint, coverage, and timing conflicts. Startup owns all database writes. |
| Ticket repository | Own fixed SQL and parameter binding. Return counts, selected ticket rows, aggregates, and prepared rule inputs from read-only connections. |
| Query service | Ask the model for a typed intent, validate applicability, resolve calendar terms, dispatch to a repository operation or a rule, and render a concise answer plus evidence from the result. |
| Intent provider interface and adapter | Keep prompts and typed intent semantics independent of HTTP and vendor settings. The OpenRouter adapter checks zero-price, schema-capable endpoints, selects one configured model, makes one bounded request, and maps failures to provider-neutral outcomes. |
| Anomaly service | Compute the global resolution fence once per snapshot. Apply versioned elapsed-time and data-quality rules and return evidence. Serve both direct filtering and NL anomaly questions. |
| Dashboard and health | Report deterministic snapshot counts and cached provider readiness. Loading dashboard statistics, filtering anomalies and polling health consume zero inference quota. |
| API and UI | Validate inputs and present the same results with the same semantics. REST returns JSON and OpenAPI. The browser uses Python-rendered forms and escaped HTML. |

## Data flow

1. **Startup.** Read the configured input from one immutable byte snapshot. Validate and insert canonical rows in a transaction in a private SQLite file. Calculate source coverage, the reference time, and the duration fence before making the snapshot available. A failed import exits with a diagnostic.
2. **Natural-language query.** Verify the sole enabled free primary before dispatch. Send one HTTPS completion request to OpenRouter with the question, compact logical schema and definitions. Verify the reported route and zero cost, validate the returned intent, resolve dates locally, and compile it to an application-owned SQL operation or anomaly lookup. Format the answer and evidence locally.
3. **Anomalies.** Evaluate resolution, overdue, and data-quality rules against the active snapshot. A time window filters candidate findings by their relevant event date. The resolution baseline is calculated over the whole snapshot and stays fixed when filters change.
4. **Health and failure.** Check configured model routes on startup and refresh their public metadata in the background. Health, dashboard statistics and anomalies use local data and cached provider state. A provider fault degrades the NL feature and leaves deterministic features available.

## Technology decisions

| Decision | Selected approach | Alternatives and trade-off |
| --- | --- | --- |
| Input | Standard-library CSV reader plus read-only openpyxl for workbook cells. Share one canonical validator and preserve typed dates and nulls. | Manual conversion creates another source to reconcile. Pandas is suitable for profiling and general analysis, while the application only needs row ingestion, so its runtime dependency brings little benefit here. [openpyxl read-only mode](https://openpyxl.readthedocs.io/en/stable/optimized.html) |
| Persistence | Python’s built-in `sqlite3`, private snapshot file per app process, short-lived read-only connections after import. | An in-memory Python table is viable at 500 rows but would require custom filtering and aggregation and offers fewer database safeguards. PostgreSQL becomes useful for shared concurrent writes or remote clients and adds setup for this demo. A private file keeps import atomic and allows separate read-only request connections. [Python sqlite3 documentation](https://docs.python.org/3.11/library/sqlite3.html) |
| API | FastAPI, Pydantic, and Uvicorn on Python 3.11 or later. Typed contracts, generated OpenAPI, and one app entry point simplify verification. | Flask can deliver the same endpoints with more manual request validation and API documentation. Django brings capabilities for a larger application with accounts and managed data. [FastAPI first steps](https://fastapi.tiangolo.com/tutorial/first-steps/) |
| UI | Jinja-rendered HTML and a small stylesheet. The Python app serves forms, results, status, and anomalies under the same origin. | Streamlit or Gradio are quick for an isolated UI. Pairing either with a separately served REST API generally adds startup or integration work. A frontend build and client state add little for a single local page. HTML form submission incurs a full page load. [FastAPI templates](https://fastapi.tiangolo.com/advanced/templates/) |
| LLM | Use the named Nemotron free route through an OpenRouter adapter, with strict JSON Schema and local validation. | A named model makes behavior and evaluation reproducible. A random free router introduces wider variation in behavior and data policies. Hosted inference reduces setup and requires internet connectivity and free capacity. [Free model catalog](https://openrouter.ai/collections/free-models/) · [OpenRouter structured outputs](https://openrouter.ai/docs/guides/features/structured-outputs) |
| NL data access | Constrain the LLM to a typed analytical intent. Use owned SQLite queries and deterministic answer templates with evidence. | Direct text-to-SQL offers wider question coverage and adds semantic, access-control, and test risk. Embedding-based retrieval is useful for semantic search but sampling retrieved rows cannot establish exact totals. The selected approach supports the assessed operations and gives explicit responses to requests beyond them. |
| Anomaly detection | Fixed overdue rule, global upper Tukey fence, and a data-quality rule. Expose thresholds and per-ticket reasons. | A universal resolution-hour SLA is easy to apply but the brief supplies no resolution SLA. Per-category IQR is a defensible follow-up when cohort-specific expectations are known. A learned detector would add dependencies and tuning without labels. The global fence can understate category differences. [Observed distributions and anomalies](dataset_analysis.md#inconsistencies-and-anomalies) |
| Packaging | One local app command after Python dependencies, dataset placement, and server-side OpenRouter key setup. | Native Python setup keeps the evaluator path short. A container could simplify OS parity later while adding packaging work. No model binaries or inference service are installed locally. |

## OpenRouter free model evaluation

The [LLM benchmark](llm_evaluation.html) compared two candidates in 20 attempts at $0.00 reported spend. `nvidia/nemotron-3.5-super-vl:free` returned 10 schema-valid replies and 9/9 valid locally compiled queries. It matched 7/8 analytical references and 8/10 outcomes overall. Its usable replies took 1.59 seconds p50 and 2.11 seconds p90. `baidu/ernie-5.5-flash-preview:free` returned HTTP 429 on all ten attempts, leaving its accuracy and successful latency unmeasured.

The runtime enables only Nemotron and rejects a nonblank fallback setting. Rate limits produce a wait time for manual resubmission. Anomalies and dashboard counts use the imported snapshot.

The [release verification](release_audit.md#live-integration) records the live REST and browser checks. Regression tests protect scalar category averages and clarification for unspecified ranking metrics.

### Pre-experiment catalog screening

On **December 4, 2026**, the public catalog and per-model endpoints returned the following free variants. Each listed candidate had one public endpoint with zero prompt and completion price. The table records OpenRouter’s trailing 72-hour availability during the catalog review. The endpoint metadata lacked recent latency or throughput metrics. The live PoC above provides the task-specific measurements for the two selected routes. [OpenRouter model catalog API](https://openrouter.ai/api/v1/models)

| Candidate | Text-to-SQL fit and accuracy evidence | Structured output on the free route | 72-hour availability and latency trade-off |
| --- | --- | --- | --- |
| **Initial primary** `baidu/ernie-5.5-flash-preview:free` | Baidu reports coding and agentic evaluations that motivated screening. Task execution accuracy remains unmeasured. | `response_format` and `structured_outputs` advertised by Baidu’s free endpoint. | **99.64%** at catalog review. Preview status adds retirement and behavior-change risk. [Baidu release](https://ernie.baidu.com/release/ernie-5-5-flash-preview) · [Free route and availability](https://openrouter.ai/baidu/ernie-5.5-flash-preview:free) · [Endpoint capabilities](https://openrouter.ai/api/v1/models/baidu/ernie-5.5-flash-preview:free/endpoints) |
| **Initial fallback** `nvidia/nemotron-3.5-super-vl:free` | NVIDIA documents coding and structured-output training. The separately hosted route supported the same typed intent in the live PoC. | Both schema parameters advertised by NVIDIA’s free endpoint. | **99.88%** at catalog review. The evaluated configuration disabled reasoning and capped completion tokens. [NVIDIA model card](https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4) · [Free route and availability](https://openrouter.ai/nvidia/nemotron-3.5-super-vl:free) · [Endpoint capabilities](https://openrouter.ai/api/v1/models/nvidia/nemotron-3.5-super-vl:free/endpoints) |
| `liquid/lfm-3-1.7b:free` | The small, structured-task model is plausible for basic filters. Compound predicates and date reasoning need stronger task-specific evidence. OpenRouter lists possible prompt and output use for training. | Both schema parameters advertised. | **96.10%**. Small model size suggests a potential speed advantage and does not account for shared queue time. [Free route and availability](https://openrouter.ai/liquid/lfm-3-1.7b:free) · [Endpoint capabilities](https://openrouter.ai/api/v1/models/liquid/lfm-3-1.7b:free/endpoints) |
| `particle-ai/particle-1:free` | Coding and data-engineering focus gives it a plausible semantic fit. Its token-efficiency claim needs task timing to establish an end-to-end benefit. | Both schema parameters advertised. | **38.35%**. The longer observation window makes this a poor default despite the endpoint being reachable at review. [Free route and availability](https://openrouter.ai/particle-ai/particle-1:free) · [Endpoint capabilities](https://openrouter.ai/api/v1/models/particle-ai/particle-1:free/endpoints) |
| `recursive/flint-v1.1:free` | Coding-oriented and a reasonable comparison for SQL semantics. The strict contract is the deciding constraint. | The endpoint advertises `response_format` alone, with no `structured_outputs` flag. | **99.57%**. A separate JSON mode or tool protocol would add testing and shape-repair work. [Free route and availability](https://openrouter.ai/recursive/flint-v1.1:free) · [Endpoint capabilities](https://openrouter.ai/api/v1/models/recursive/flint-v1.1:free/endpoints) |

The benchmark evaluates interpreted operations, filters and dates against reference answers through locally compiled SQL. It reports schema conformance, request failures and latency separately.

## Free-tier and egress trade-offs

- OpenRouter documents 20 free-variant requests per minute and 50 per day for accounts without purchased credits. Failed calls may consume the daily allowance, and upstream providers can impose additional limits. Failover can help a provider-specific outage but shares the OpenRouter account quota and gateway. [OpenRouter limits](https://openrouter.ai/docs/api/reference/limits#rate-limits) · [Pricing and usage FAQ](https://openrouter.ai/pricing)
- Fail closed if price or route eligibility cannot be verified. Every completion uses the approved `:free` model, a verified endpoint, and zero price ceilings. A successful envelope must identify the eligible provider and model and report zero cost. Only a new submission can initiate another attempt. The local HTTP boundary checks both the peer address and the Host header and enforces same-origin browser submissions.
- Send only the submitted question and a logical schema with static vocabulary, business definitions and generic examples. The app keeps workbooks, rows, summaries retrieved from the data, results, and dashboard statistics local. Users should enter analytical questions without sensitive ticket content. OpenRouter and upstream retention policies apply to submitted text, and the free plan offers no contractual SLA. [OpenRouter provider logging](https://openrouter.ai/docs/guides/privacy/provider-logging) · [OpenRouter pricing](https://openrouter.ai/pricing)

## Deployment, security, and scale

- The browser and API connect on `127.0.0.1:8000` by default. Outbound inference runs server-side over HTTPS to OpenRouter. Startup reads the project-root `.env` under explicit process overrides. The API key stays out of client requests, client responses and logs. The trusted local user chooses a dataset through configuration.
- One model generation runs at a time. Excess NL demand receives a bounded busy response. Direct health, dashboard and anomaly requests take independent local paths.
- Logs record request IDs, selected model, elapsed time, outcome and call count. Submitted text, source summaries, result rows, credentials and raw upstream responses stay out of standard logs.
- At 500 tickets, indexed lookups use the primary key. Scans for small aggregates and the in-memory resolution baseline fit comfortably into the proposed design. Measure query plans before adding indexes for date, status, or priority.
- The next scaling step is to add the indexes justified by measured date and filter workloads. Shared live data or multiple users would justify durable storage, ingestion versioning, authentication and isolated model capacity. The validated intent and rule contracts can stay stable across that change.

The [low-level design](LLD.md) defines schemas, request behavior and the free-route policy.
