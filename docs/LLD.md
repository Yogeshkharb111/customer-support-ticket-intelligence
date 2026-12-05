# Low-level design

The [standalone sequence diagrams](sequence_diagrams.html) show module calls, request and response flows, and the validation and failure branches described here.

## Startup and data contract

Resolve `.env` relative to the application project root. At startup, python-dotenv reads its literal values and process environment variables override them before settings validation. A missing file uses process variables and defaults. The loader leaves the file and the process environment untouched.

1. Use `TICKETS_PATH` if set. Otherwise look for `support_tickets.xlsx` at the repository root and fall back to `support_tickets.csv` if the workbook is absent. An invalid configured file or workbook fails startup with its own diagnostic. For XLSX, use the sole worksheet or select one explicitly via `TICKETS_SHEET` when several exist.
2. Read one byte snapshot of the selected file and fingerprint it with SHA-256. Parse XLSX with openpyxl in read-only mode, with formulas visible to the validator and external links disabled. Parse comma-delimited CSV with quoted fields and UTF-8 with or without BOM. Strip header whitespace and map `resp_time_hrs`, `resol_time_hrs`, and `cust_rating` to their long names. Reject unknown, missing, or duplicate canonical headers.
3. Skip wholly empty rows. Validate nonblank rows for expected width, unique ticket IDs, required fields, known enums, valid dates, finite nonnegative durations, and ratings from 1 to 5. Accept native Excel datetimes and ISO-style CSV dates with a time and an optional seconds component. Preserve IDs as strings, including leading zeros. Normalize enum capitalization and trim outer whitespace. Formulas and Excel error values are rejected. Track row numbers and field names for actionable diagnostics.
4. Convert durations through decimal hours to exact whole seconds. The supplied durations all meet that precision. `Resolved` requires a resolution time and may have a missing rating. `Open` and `Escalated` require null resolution time and rating. Conflicting durations can be valid inputs for ingestion and are flagged separately.
5. Insert into a private temporary SQLite database in one transaction. Publish the repository and immutable metadata only after successful validation and commit. Refuse an empty input and avoid publishing partial data. On normal shutdown, close connections and clean up the temporary database. A restart constructs a new complete snapshot.

### SQLite table

The single `tickets` table stores the data and derived completion time. All exposed times use fixed-width ISO text `YYYY-MM-DDTHH:MM:SS` on the source wall clock. There is no UTC or timezone conversion.

| SQLite column | Type | Constraint or derivation |
| --- | --- | --- |
| `ticket_id` | TEXT | Primary key, required. Source ID. |
| `created_at` | TEXT | Required ISO datetime. |
| `category` | TEXT | Required. `Billing`, `Technical`, or `General`. |
| `priority` | TEXT | Required. `Low`, `Medium`, `High`, or `Critical`. |
| `status` | TEXT | Required. `Open`, `Resolved`, or `Escalated`. |
| `response_time_seconds` | INTEGER | Required, nonnegative. |
| `resolution_time_seconds` | INTEGER or NULL | Nonnegative if present. Required exactly when status is Resolved. Includes source values that fail the timing check. |
| `agent_id` | TEXT | Required. Assigned agent ID. |
| `customer_rating` | INTEGER or NULL | 1–5 if present. Null for unresolved tickets. |
| `issue_summary` | TEXT | Required, nonempty source text. |
| `resolved_at` | TEXT or NULL | Creation plus resolution seconds for Resolved rows whose resolution time is at least the response time. Null otherwise. |

Use database constraints for key, enum, range, null, and completion eligibility invariants. Validate date arithmetic and normalization before inserting. Each request opens a read-only connection to the private file and closes it within its repository operation. Immutable snapshot metadata holds the file hash, ticket count, literal status counts, creation and usable completion coverage, reference time, timing-conflict count and IQR rule status. Compute dashboard rule and status counts locally against this snapshot.

### Calendar and analytical semantics

- The reference time is the later of the latest creation and the latest usable completion. Source timezone is `unspecified`. The API returns the reference as `as_of` and labels it an inference. The duration and age rules use exact seconds internally.
- `this_week` begins Monday at 00:00 and `this_month` at the first day of the month. Both end one second after the reference as a half-open range. `last_week` and `last_month` select the preceding complete calendar intervals. Absolute periods use `start_date` and `end_date_exclusive` at midnight, with a strictly later end. Periods outside source coverage produce empty results where no events match and expose the coverage through snapshot metadata.
- Date-filtered ticket counts and lists default to creation, unless the question asks about when work resolved. Completion rankings use `resolved_at`. Rating questions with a period use the creation cohort by default because no rating timestamp exists. All-time counts of status Resolved include timing-conflict rows. `resolved_at` requests require an eligible completion.
- Current status always comes from the supplied snapshot. When creation filters and current status are combined, label the answer as snapshot status for that creation cohort. Reject requests for earlier state, live wall-clock status, or actual rating dates as unsupported.
- Rating and response averages use the eligible non-null field values. Resolution averages add the timing-valid predicate. Group comparisons use exact aggregate sums and counts before formatting and show up to four decimal places. Rank by the requested direction and include all groups tied with the group at position `top_n`. Order equal scores by group key for display. The public row cap still applies and reports truncation. For ranks, `matched_count` counts qualifying groups before display limits, including groups outside the requested rank range.
- For `deadline_missed_hours`, count usable resolved durations strictly over the threshold **or** unresolved tickets created strictly before the reference minus that threshold. A ticket exactly at the threshold is within the deadline. A date filter on this combined operation uses creation time. Report resolved and unresolved contributions plus the count of affected timing-conflict rows in scope. For completion-date results where excluded completion dates cannot be determined, disclose the exclusion count as snapshot-wide.

## Module responsibilities

| Module | Responsibility |
| --- | --- |
| `main.py` and `config.py` | Application lifespan, local settings, snapshot and service wiring, error mapping, and request IDs. |
| `ingest.py` | Format selection, typed input readers, validation, metadata, and transactional snapshot publication. |
| `contracts.py` | Public request and response models, strict model intent schema, enum vocabulary, and cross-field validation. |
| `repository.py` | Schema creation for ingestion, fixed queries, bound filters, read-only connection management, and query budgets. |
| `query.py` | Interpret and validate a question, resolve periods, choose an operation, and format results and evidence. |
| `llm.py` | Provider-neutral completion interface and typed failures. The OpenRouter adapter owns HTTP/auth, the free-model registry and selection, bounded completion calls, cached readiness and vendor error mapping. |
| `anomalies.py` | Compute the dataset baseline, evaluate flag types, and filter/order findings consistently. |
| `api.py` and `ui.py` | JSON and HTML adapters, sharing query, anomaly, and health behavior. |

## Natural-language integration

```mermaid
sequenceDiagram
    participant I as REST or browser
    participant Q as Query service
    participant A as Intent provider adapter
    participant M as OpenRouter free route
    participant R as Ticket repository or anomaly service
    I->>Q: Validated question and row cap
    Q->>A: Schema and bounded question context
    A->>A: Select one verified free model
    A->>M: One HTTPS chat request
    M-->>A: Candidate intent or upstream failure
    A-->>Q: Candidate intent or typed failure
    alt Supported intent passes validation
        Q->>R: Validated operation, filters, and resolved period
        R-->>Q: Rows or aggregates with evidence
        Q-->>I: Templated answer and interpretation
    else Clarification, unsupported request, or error
        Q-->>I: Typed outcome and user-facing message
    end
```

The query service calls an injected asynchronous intent provider with a bounded request containing the schema, static vocabulary, generic examples and the submitted question. It receives candidate content and a model label or a typed failure. The service owns intent validation, date resolution and local SQL selection. Provider-specific URLs, credentials, response envelopes and route decisions stay inside the OpenRouter adapter. A fake implementing the same interface drives automated tests. A future provider can implement the same interface.

The adapter sends one non-streaming `POST https://openrouter.ai/api/v1/chat/completions` with Bearer auth, exactly one `model`, and `response_format.type = json_schema` with `strict = true`. Use a compact schema compatible with both endpoints, closed object fields and explicit nulls for optional intent fields where required. Start with temperature 0 and a 768-token completion cap. Test reasoning disabled in the live gate when each endpoint accepts that setting. Include generic examples for literal Open versus unresolved, category averages, ranking by completion date, and the mixed deadline condition. Python resolves relative dates using local snapshot metadata. Prompt context excludes source rows and resolved values, source paths, sample records from the workbook, credentials, and prior query results. [OpenRouter authentication](https://openrouter.ai/docs/api/reference/authentication) · [Structured-output contract](https://openrouter.ai/docs/guides/features/structured-outputs)

| Intent field | Allowed values or shape |
| --- | --- |
| `operation` | `count`, `list`, `average`, `rank`, `anomalies`, `clarify`, or `unsupported`. |
| `metric` | `tickets`, `customer_rating`, `response_time_hours`, or `resolution_time_hours`, when applicable. |
| `group_by` | Optional `agent_id`, `category`, `priority`, or `status` for grouped counts/averages. Required for ranks. Rank by count for tickets, and by average for other metrics. |
| `filters` | Typed lists for statuses, priorities, categories, agent IDs, and ticket IDs. Up to 20 IDs per list. Optional literal `issue_contains` up to 80 characters. Filters across different fields combine with AND, while values within a field combine with OR. |
| Threshold filter | At most one of `deadline_missed_hours`, `unresolved_older_than_hours`, or `resolution_over_hours`. Finite positive number representable in whole seconds. These filters are for count and list. |
| `period` and `event` | `all_time`, `this_week`, `last_week`, `this_month`, `last_month`, or an absolute range. For ticket analytics, optional `created_at` or `resolved_at` determines the event basis. Anomalies have a basis per rule. |
| `direction` and `top_n` | Rank direction `asc` or `desc`, and 1–20 rank positions, default 1. The application owns the final row limit. |
| `rule` | Anomaly rule from the closed list below, or all by default. Anomaly queries support category and priority filters and a period. |
| `reason` | A closed reason code for a clarify or unsupported intent, such as `ambiguous_date`, `historical_status`, `unknown_field`, `multiple_questions`, or `out_of_scope`. Use app-owned messages keyed by code. |

Validate JSON strictly and enforce operation-specific options and compatible predicates. A parse failure, truncated/empty reply, raw SQL, or unexpected field such as `sql` yields a typed failure before repository access. Check for an upstream error inside the completion envelope even on HTTP 200. Valid clarify or unsupported outcomes render app-owned messages. Successful intent compiles into a deterministic SQL operation or rule dispatch. Each query uses a single completion at most. SQL repair, answer wording and statistics take zero extra model calls. [Pydantic strict validation](https://docs.pydantic.dev/latest/concepts/strict_mode/) · [OpenRouter error handling](https://openrouter.ai/docs/api/reference/errors-and-debugging)

Use a lifespan-owned HTTPX async client with TLS verification enabled. Disable redirects, transport retries and implicit environment proxies. Permit only the fixed OpenRouter HTTPS origin and attach the key only to authenticated inference. Bound the entire inference call with an outer asyncio deadline and hold one nonblocking model slot through completion. Release the slot on every outcome. Run synchronous SQLite work off the event loop, opening and closing the read connection in the same worker. [HTTPX async support](https://www.python-httpx.org/async/) · [Python asyncio timeouts](https://docs.python.org/3.11/library/asyncio-task.html#asyncio.timeout)

### Environment and free-only policy

The [model benchmark](llm_evaluation.html) supports the configuration below. All ten `baidu/ernie-5.5-flash-preview:free` attempts returned model-scoped rate limits. The application uses Nemotron with fallback disabled.

| Variable | Value or behavior |
| --- | --- |
| `LLM_PROVIDER` | `openrouter`. Tests inject fake providers in Python. |
| `OPENROUTER_API_KEY` | Required for inference. Set it in the project-root `.env` or in the process environment. An unset or blank effective value enables local analytics in degraded mode. |
| `OPENROUTER_PRIMARY_MODEL` | `nvidia/nemotron-3.5-super-vl:free`. |
| `OPENROUTER_FALLBACK_MODEL` | Blank. A nonblank value disables inference. |
| `OPENROUTER_TIMEOUT_SECONDS` | `45`, bounded to a positive value up to 45. |
| `OPENROUTER_MAX_OUTPUT_TOKENS` | `768`, bounded to 128–1,024. |
| `TICKETS_PATH`, `TICKETS_SHEET` | Optional local source and worksheet settings described under startup. |

1. Require an explicit OpenRouter chat model ID with the exact `:free` suffix. Reject moving aliases, the general auto router, the random free router, paid IDs and model inputs from API callers. A missing key or invalid model configuration affects NL readiness only. Environment settings cannot override the free-only checks or the fixed API host.
2. When a key is configured, fetch the public per-model endpoint inventory without credentials at startup, then refresh in the background every ten minutes. Admit a configured model only when the returned ID matches, the endpoint advertises `structured_outputs` and `response_format`, and pricing explicitly lists $0 for prompt/completion and zero for any other advertised request charge. Evaluate public routes only. Unexpected or missing pricing and capabilities invalidate that route. Expire last known eligibility after 15 minutes. A fresh missing, incompatible, or nonzero-price response immediately removes the route. Health reads cached state. [OpenRouter public models API](https://openrouter.ai/api/v1/models) · [Example endpoint inventory](https://openrouter.ai/api/v1/models/baidu/ernie-5.5-flash-preview:free/endpoints)
3. Pin each completion to the chosen explicit model and verified provider tags through `provider.only`. Send `provider.require_parameters = true`, `provider.allow_fallbacks = false`, and hard numeric zero ceilings for `provider.max_price.prompt`, `.completion`, and `.request`. Use text-only chat with no tools, paid plugins, BYOK or image/audio input. Keep the broker's automatic model chains disabled. If the provider cannot enforce the required mapping or a compliant route vanishes, stop that dispatch. [OpenRouter provider routing and pricing ceilings](https://openrouter.ai/docs/guides/routing/provider-selection)
4. The approved model allowlist has one entry and a nonblank fallback setting disables inference as a configuration error. Dispatch only when the primary is eligible and outside cooldown. A later explicit submission can attempt it after recovery. The replaceable provider interface preserves the extension point.
5. Honor valid upstream `Retry-After` or free quota reset headers before sending any affected request. Use the later applicable timestamp if both are present and a short 60-second cooldown when neither is usable. Use a model cooldown for clearly upstream model-specific faults and a shared cooldown when rate-limit scope is unclear. The operator may inspect the provider’s quota dashboard or key status out of band. [OpenRouter limits and response headers](https://openrouter.ai/docs/api/reference/limits) · [OpenRouter Retry-After](https://openrouter.ai/docs/api/reference/errors-and-debugging#retry-after-header)
6. Request usage accounting. Before releasing successful content, require the approved model family, a verified provider name and a reported cost of zero. Reject BYOK attribution and pause inference on route-integrity failure. For temporary outages, give the applicable wait time. A resubmission is an explicit user action. Dashboard, direct anomalies and health remain local.

### SQL safety

Before compiling a schema-valid rank, require an explicitly stated metric for vague comparative wording such as “Which agent did worst last month?”. Return a clarification when the metric is absent. Keep `group_by` tied to an explicit per-group breakdown. For a scalar question limited to a single named category, a model-selected grouping on that same category is redundant. Cover these two observed cases with separate regressions, one for a wrong result shape and one for a guessed metric.

- The executable SQL consists of application-owned SELECT templates and allowlisted fragments for known grouping, ordering and filter fields. Every caller-supplied or model-supplied value uses a bound parameter. Variable-size IN filters use bounded placeholder counts. Literal text matching uses a bound substring via `instr`, case-insensitive for ASCII, so wildcard characters remain literals.
- The query layer accepts only an already validated intent. It maps allowed enum options to known operations and column references. All request database access uses SQLite `mode=ro`. The application has no SQL text endpoint or extension-loading path.
- Set a monotonic query budget using SQLite’s progress handler, close the connection on every outcome, and cap list results and public anomaly pages. Run the count/evidence and result queries against the same immutable snapshot. [Python sqlite3 parameter binding, read-only URIs, and progress handler](https://docs.python.org/3.11/library/sqlite3.html)
- Treat a failed application-owned SQL statement as an internal query execution error. Return a generic message and request ID, log a sanitized error category and template identifier, and skip model-assisted repair. The runtime accepts typed intent exclusively.

## Anomaly rules

| Rule ID | Predicate and baseline | Evidence and time basis |
| --- | --- | --- |
| `long_resolution` | Use all timing-valid resolved durations in the dataset. With at least 20 samples and a positive IQR, use inclusive linear percentile quartiles and flag strictly above Q3 + 1.5 × (Q3 − Q1). For smaller or zero-IQR samples, report `insufficient_sample` or `degenerate_distribution` and leave this rule unevaluated. Default parameters are prototype policy. | Resolution hours, threshold hours, baseline size, and `resolved_at`. For this workbook, 21 flags, n = 299, and 48.125-hour threshold. |
| `overdue_urgent` | `Open` or `Escalated`, priority High or Critical, age strictly over 24 hours at `as_of`. | Age hours, threshold, status, and `created_at`. Return 80 flags. |
| `resolution_before_response` | Resolved and resolution time strictly less than response time. | Both recorded durations, the comparison, and `created_at`. Return 28 quality findings. |

Compute flags independently of user filters, then filter by rule, category, priority and the rule’s event date. Default order is rule order as above, then observed duration or age descending for the first two rules and timing shortfall descending for the third, then ticket ID ascending. Count findings before pagination. Distinct `(rule, ticket_id)` pairs are the unit of a finding. Zero flags and an unevaluated rule are represented separately. The [dataset analysis](dataset_analysis.md#inconsistencies-and-anomalies) records the expected outcomes and underlying distributions.

## REST API contracts

The prefix is `/api/v1`. All routes return JSON with a request ID in the `X-Request-ID` header. The common `snapshot` object includes `source_sha256`, `ticket_count`, `as_of`, `as_of_basis`, `timezone`, `created_coverage`, `resolved_coverage`, and `timing_conflict_count`. Coverage is an inclusive min/max pair per event or null when no such events are available.

| Method and route | Inputs | Success contract |
| --- | --- | --- |
| `POST /api/v1/query` | JSON `question` trimmed to 1–500 characters and optional integer `limit` from 1–500, default 100. | `status` of `answered`, `clarify`, or `unsupported`, a plain-text `answer`, `snapshot`, and nullable `interpretation` and `result`. For answered requests, interpretation exposes effective filters, date basis, and bounds. Result contains `value` for scalars, `columns` and `rows` for tables, `matched_count`, `sample_count` where applicable, `truncated`, `warnings`, and operation-specific evidence. Empty queries have normal success responses. Scalar empty averages use JSON null and zero samples. |
| `GET /api/v1/anomalies` | Optional `rule`, `priority`, `category`, paired `start_date` and `end_date_exclusive`, integer `limit` 1–100 default 50, and nonnegative integer `offset` default 0. | `snapshot`, normalized filters and date basis by rule, `total_findings`, counts per included rule, baseline or skip status, and a page of `findings` with `limit`, `offset`, and nullable `next_offset`. A finding includes rule, ticket ID, priority, category, status, event timestamp, observed measurement, threshold or comparison, and plain-text reason. Omitting both dates selects all events. |
| `GET /api/v1/health` | No input. Uses a bounded SQLite probe and cached configuration, route and cooldown state. | HTTP 200 with `status: ready` when data and the primary route are ready to attempt a request. HTTP 200 with `status: degraded` when the primary is unavailable. Includes `data.state`, `model.state` (`primary_ready`, `unconfigured`, `checking`, `rate_limited`, or `unavailable`), selected model ID when eligible, and `snapshot` when readable. Catalog presence indicates route eligibility, not successful inference. A data outage in a running app returns 503. |

For example, a query body of `{"question":"How many tickets are currently open?"}` produces an answered result with value **111**, interpretation `status = Open`, and the snapshot reference. A grouped or ranked table includes a group key, score and sample count per row. In a deadline result, evidence includes `resolved_late_count`, `unresolved_overdue_count`, and `timing_conflict_count`. Pagination applies to the deterministic direct anomaly endpoint. For ticket queries, `truncated: true` preserves the match count and signals that narrower filters or a higher limit can return more rows.

### Error handling and budgets

| Failure | Contract and recovery |
| --- | --- |
| Invalid user input or unknown fields/parameters | HTTP 422 `invalid_input` with a readable field-specific message. Limit REST and UI question submission bodies to 16 KiB before parsing and return 413 for a larger payload. |
| Supported request shape, ambiguous or out-of-scope question | HTTP 200 with the corresponding domain outcome and a short clarification or supported example. No SQL runs for that outcome. |
| Missing/rejected key, policy or billing-access error | HTTP 503 `model_not_configured`, `model_auth_failed` or `free_access_unavailable` as applicable. Explain the required configuration without echoing the upstream response. |
| Model missing, retired, no eligible route, or provider unreachable | HTTP 503 `model_unavailable`. Preserve dashboard, anomaly and data-health access. Subsequent user requests may attempt the same verified primary after recovery. |
| Upstream free limit or overload | HTTP 429 `model_rate_limited` or HTTP 503 `model_unavailable` for overload, with a safe `Retry-After` when known. Apply shared or per-model cooldown according to the policy above. |
| NL slot occupied | HTTP 429 `model_busy`, with a short retry suggestion. |
| LLM malformed response or incompatible plan | HTTP 502 `invalid_model_output`. Offer a simpler phrasing. Preserve only a failure code in normal logs. Explicit provider refusal of the question returns 422 `model_rejected_input`. |
| Inference budget exceeded or database request deadline exceeded | HTTP 504 with `model_timeout` or `query_timeout`. Use the configured inference deadline and roughly one second for cumulative SQLite work per operation. |
| Invalid application SQL | HTTP 500 `query_execution_failed` with a request ID. Keep SQL and bound values private. |
| Runtime data read failure or unexpected error | HTTP 503 `data_unavailable` or HTTP 500 `internal_error` as appropriate. Match a request ID to server-side diagnostics. |

Except for the health envelope, errors use `{"error":{"code":"…","message":"…","request_id":"…"}}`. For health 503, include the same `error` object with the unavailable status. The app uses loopback defaults and same-origin forms, validates the Host header and rejects explicitly cross-origin form submissions. Logs omit original questions, ticket text, and raw model content. Responses omit stack traces and local paths.

## Browser UI

`GET /` renders local status counts, dataset coverage, reference time, anomaly counts and cached model state. The same page contains a question form, a result area and an anomaly table. The question form identifies OpenRouter as the destination for submitted questions and asks users to omit secrets and sensitive ticket text. `POST /query` handles the form and renders the interpreted question, concise local answer, counts, relevant bounds and sample sizes, and evidence rows or a clear outcome. Its ticket result cap is 500. The anomaly view uses GET filter controls and Previous/Next links, with the shared filter semantics and rule explanations. Render workbook and model-facing text through escaped templates. Provide visible labels, keyboard navigation, and clear messages for empty results, errors, rate limits and unavailable model state. The page and REST API call the same query and anomaly services.
