# Requirements and data semantics

The project implements a local Python prototype with workbook ingestion, natural-language queries, anomaly detection, and both REST and browser interfaces. The original assessment brief is distributed separately.

## Input and scope

The assessment preview describes UTF-8 CSV, while the supplied data is a 500-ticket workbook. Both formats use the same canonical schema and validator. The workbook supplies the reference values. The app accepts the three older aliases `resp_time_hrs`, `resol_time_hrs` and `cust_rating`. [Dataset analysis](dataset_analysis.md)

| ID | Requirement | Acceptance evidence |
| --- | --- | --- |
| F1 | Ingest XLSX and UTF-8 CSV with typed validation. | The workbook loads 500 unique tickets. Equivalent CSV and XLSX inputs use the same schema. Invalid inputs fail before a snapshot is published. |
| F2 | Use an LLM to interpret analytical questions. | A free-tier OpenRouter adapter returns typed intent for counts, lists, averages, rankings, date filters, deadlines, and anomaly queries. Results match local reference calculations. |
| F3 | Detect delayed resolutions, overdue High/Critical tickets, and inconsistent timings. | Each rule returns a reason and threshold or comparison. The workbook produces 21, 80, and 28 findings respectively. |
| F4 | Provide REST query, anomaly and health interfaces. | OpenAPI exposes the three routes. Tests cover outcomes, pagination, validation errors and dependency faults. |
| F5 | Provide a browser dashboard. | The UI displays counts, results, rule evidence, filters, pagination and dependency state using the same services as REST. |
| F6 | Handle ambiguity and bounded input explicitly. | Ambiguous ranking asks the user for a metric. Unsupported requests return a reason. Empty averages return null with zero measured samples. |
| F7 | Run locally with a secure, reproducible setup. | The README documents prerequisites, source file placement, configuration, and a single startup command after setup. The example environment file contains placeholders. |

## Operational requirements

| ID | Requirement |
| --- | --- |
| N1 | Use only the named free Nemotron route at verified zero cost, with at most one attempt per submission and no automatic retry. |
| N2 | Compute analytics, anomaly rules and explanations deterministically over the imported snapshot. |
| N3 | Use allowlisted, parameterized read-only SQL. Send only the question and logical schema to the model and keep credentials server-side. |
| N4 | Preserve dashboard, anomaly and data-health access during model faults. Fail startup cleanly when import fails. |
| N5 | Target local route latency below one second and serial live p90 below 30 seconds. Bound inference to at most 45 seconds. |
| N6 | Identify the snapshot, state data-quality exclusions, and keep ordering stable. |
| N7 | Use mocked inference for automated regression tests and enforce an explicit budget for live checks. |

## Business semantics

- `Open` means the literal status. Unresolved tickets include Open and Escalated. High-priority tickets include High and Critical unless the question specifies only High.
- A usable completion time is creation plus the recorded resolution duration. A resolution before first response is flagged and excluded from completion-date and resolution-duration calculations. The original status and recorded rating stay usable.
- Relative dates use the latest creation or usable completion. The workbook reference is **2024-04-04 12:23:00** in the source's unspecified timezone. Weeks start Monday. Explicit intervals include the start and exclude the end.
- Ticket activity defaults to creation dates. Completed-work counts and long-resolution anomalies use derived completion dates. The API and UI disclose the date basis.
- Rating averages count recorded ratings only. Rankings compare full-precision values and report ties and group sample sizes.
- “Not resolved within 12 hours” includes valid completed durations over 12 hours and tickets still unresolved more than 12 hours after creation, relative to the snapshot. A duration of exactly 12 hours meets the deadline.

The [design](HLD.md), [contracts](LLD.md), and [release verification](release_audit.md) contain implementation detail and evidence.
