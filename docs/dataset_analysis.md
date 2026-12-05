# Support ticket workbook analysis

## Source and method

The separately supplied `support_tickets.xlsx` contains one worksheet, `in`, spanning `A1:J501`. Row 1 is the header and rows 2–501 hold 500 tickets. Its SHA-256 is `9c93e68617b9384f6cfc8c55fc36e4221736e8086d3162b70da03ff78780ca91`.

The profile used a typed, read-only workbook scan, direct worksheet XML inspection, and independent calculations of counts, dates, and thresholds. The data range contains neither formulas nor Excel error cells. The brief describes a UTF-8 CSV with abbreviated headers and illustrative records. Tests use the workbook's headers and values.

## Schema and completeness

| Column | Observed type and domain | Missing | Notes |
| --- | --- | ---: | --- |
| `ticket_id` | Text, 500 unique values | 0 | `TKT-001` through `TKT-500`, sequential in the source. Use as the primary key. |
| `created_at` | Native Excel datetime, local time with no offset | 0 | 495 distinct minute timestamps. Five distinct times each appear twice. Rows are out of time order. |
| `category` | Text, 3 values | 0 | Billing, Technical, General. |
| `priority` | Text, 4 values | 0 | Low, Medium, High, Critical. |
| `status` | Text, 3 values | 0 | Open, Resolved, Escalated. |
| `response_time_hrs` | Numeric hours, 49 distinct values | 0 | Positive throughout. Short preview alias `resp_time_hrs`. |
| `resolution_time_hrs` | Numeric hours, 217 distinct non-null values | 173 (34.6%) | Positive where present. Short alias `resol_time_hrs`. |
| `agent_id` | Text, 12 values | 0 | `AGT-01` through `AGT-12`. The brief describes this as the assigned agent. |
| `customer_rating` | Whole number, 1 through 5 | 173 (34.6%) | Post-resolution ratings. Short alias `cust_rating`. |
| `issue_summary` | Text, 26 distinct values | 0 | 18–40 characters. Each repeated phrase is associated with one category in this file. Keep all 500 tickets. |

No empty-string or whitespace-padded text, exact duplicate rows, duplicate ticket IDs, unrecognized enum values, out-of-range ratings, zero durations, or negative durations were observed. Both duration columns are recorded to at most one decimal place in hours. All non-resolved rows are missing both resolution time and rating, and all resolved rows have both. Keep missing values as null. An overall rating average uses 327 rated tickets.

| Status | Tickets | Resolution present | Rating present |
| --- | ---: | ---: | ---: |
| Resolved | 327 | 327 | 327 |
| Open | 111 | 0 | 0 |
| Escalated | 62 | 0 | 0 |

## Distributions

| Category | Total | Resolved | Open | Escalated | Mean rating (rated tickets) |
| --- | ---: | ---: | ---: | ---: | --- |
| General | 189 (37.8%) | 122 | 39 | 28 | 3.7787 (122) |
| Billing | 159 (31.8%) | 101 | 42 | 16 | 3.7228 (101) |
| Technical | 152 (30.4%) | 104 | 30 | 18 | 3.7404 (104) |

| Priority | Total | Resolved | Open | Escalated |
| --- | ---: | ---: | ---: | ---: |
| Medium | 169 (33.8%) | 117 | 43 | 9 |
| Low | 142 (28.4%) | 101 | 28 | 13 |
| High | 134 (26.8%) | 85 | 31 | 18 |
| Critical | 55 (11.0%) | 24 | 9 | 22 |

| Metric | n | Min | Q1 | Median | Q3 | P90 | P95 | Max | Mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Response hours | 500 | 0.2 | 1.4 | 2.6 | 3.9 | 4.51 | 4.8 | 5.0 | 2.6206 |
| Recorded resolution hours | 327 | 1.2 | 6.15 | 12.0 | 22.95 | 43.18 | 60.12 | 119.7 | 19.1584 |
| Usable resolution hours | 299 | 1.2 | 7.75 | 13.4 | 23.9 | 44.0 | 66.15 | 119.7 | 20.6880 |
| Customer rating | 327 | 1 | 3 | 4 | 5 | 5 | 5 | 5 | 3.7492 |

The rating frequencies for 1 through 5 are **14, 33, 69, 116, and 95**. Each agent has 27–50 assigned tickets and 17–37 recorded ratings. The exact lowest two rating means are close. `AGT-08` has 3.4800 from 25 ratings, and `AGT-11` has about 3.4828 from 29. Use unrounded scores for ranking.

| Agent | Assigned | Rated | Mean rating |
| --- | ---: | ---: | ---: |
| AGT-01 | 46 | 31 | 3.8710 |
| AGT-02 | 40 | 23 | 3.5217 |
| AGT-03 | 34 | 24 | 3.8750 |
| AGT-04 | 37 | 21 | 3.9048 |
| AGT-05 | 27 | 17 | 3.8235 |
| AGT-06 | 46 | 34 | 3.6176 |
| AGT-07 | 47 | 27 | 3.9259 |
| AGT-08 | 42 | 25 | 3.4800 |
| AGT-09 | 50 | 37 | 3.8108 |
| AGT-10 | 35 | 22 | 3.9091 |
| AGT-11 | 47 | 29 | 3.4828 |
| AGT-12 | 49 | 37 | 3.8108 |

The most frequent summary occurs on 35 tickets. Two phrases occur on 27 tickets each. The least frequent summary occurs on 8 tickets. There are 8 distinct summaries each for Billing and General and 10 for Technical.

| Month of creation | Created | Resolved status | Open | Escalated | Usable completions occurring in month |
| --- | ---: | ---: | ---: | ---: | ---: |
| January 2024 | 165 | 109 | 38 | 18 | 95 |
| February 2024 | 147 | 97 | 33 | 17 | 92 |
| March 2024 | 188 | 121 | 40 | 27 | 111 |
| April 2024 | 0 | 0 | 0 | 0 | 1 |
| Total | 500 | 327 | 111 | 62 | 299 |

The status columns group tickets by creation month. The last column uses the derived completion month. Creation spans **2024-01-01 08:54:00 to 2024-03-30 18:06:00**. Usable completions span **2024-01-01 11:36:00 to 2024-04-04 12:23:00**. Six usable completions land after the last creation timestamp. The latest is `TKT-108`, created March 30 at 12:41 with a 119.7-hour resolution time. The export timestamp and timezone are unspecified.

## Inconsistencies and anomalies

| Finding | Observed evidence | Proposed handling |
| --- | --- | --- |
| Resolution precedes first response | 28 of 327 resolved tickets (8.6%, 5.6% of all tickets). By category, Billing 11, Technical 9, General 8. By priority, High 13, Critical 10, Medium 5, Low 0. For `TKT-292`, response is 4.6 hours and resolution is 1.6 hours. Six other resolved rows have equal response and resolution times. | Preserve source status, durations, and ratings. Mark the strict less-than cases as `resolution_before_response` and withhold derived completion timestamps. Equality is valid. |
| Long resolution tail | Across 299 usable durations, linear inclusive Q1 = 7.75 hours and Q3 = 23.9 hours. The global upper Tukey fence is **48.125 hours**. It flags **21** records with durations of 51.9–119.7 hours. | Use the fixed dataset fence before filtering. It describes statistical outliers. Several long tickets are Low or Medium priority, so priority alone is an incomplete outlier proxy. |
| Old unresolved urgent tickets | All **80** unresolved High/Critical tickets exceed 24 hours at the proposed reference. This includes 31 Critical and 49 High, split into 40 Open and 40 Escalated. Age ranges from about 141.05 to 2,232.85 hours. The same 80 flags occur at the last creation time. | Treat flags as findings in a historical snapshot and show the measured age, status and reference. The source does not provide closure updates after export. |
| Thin recent reference period | The latest observed usable completion falls in the week and month starting April 1. Those periods contain one usable completion and zero new tickets through the reference. | Return the small denominators and date range. Provide explicit March examples for a more representative demo. |
| Repeated summaries and timestamp collisions | 26 summaries cover 500 rows, and five creation minutes hold two distinct ticket IDs each. | Dedupe on ticket ID only. Sort time-based results with ticket ID as a stable tie-breaker. |

The three proposed rules flag 129 distinct tickets on this snapshot. These are rule outputs. The workbook contains no adjudicated anomaly labels.

## Reference answers

These are workbook-derived expected outcomes for future tests. They use the proposed reference **2024-04-04 12:23:00**, an unspecified source timezone, Monday-start weeks, and the quality policy above.

| Question | Expected result |
| --- | --- |
| How many tickets are currently open? | **111**, using literal `Open`. |
| How many critical tickets are unresolved? | **31**, comprising 9 Open and 22 Escalated. |
| Which agent has the lowest average customer rating? | **AGT-08**, 3.48 across 25 ratings. |
| Which agent resolved the most tickets this month? | **AGT-07**, with 1 usable completion in April through the reference. The result uses the assigned agent and the derived completion date. |
| Show me all Critical tickets not resolved within 12 hours. | **34**, comprising 31 still unresolved past the threshold and 3 usable resolved durations over 12 hours. There are 10 Critical resolved rows with inconsistent timings that cannot be assessed for this deadline. |
| What is the average customer rating for Technical category tickets? | **3.7404** across 104 ratings. |
| Are there any anomalies in resolution times this week? | **1**, `TKT-108`, at 119.7 hours above the 48.125-hour fence. Its completion date is April 4. |
| Which agent resolved the most tickets in March 2024? | **AGT-01**, with 16 of the 111 usable March completions. |
| How many long-resolution anomalies were there in March 2024? | **9**, using derived completion date and the same global fence. |

## Limits of inference

The workbook is a status snapshot with no history, SLA policy, timezone, customer identifiers, actual completion timestamps, or anomaly ground truth. Completion dates and overdue ages are reconstructed from the available fields. The assigned agent is the only attribution field and is a proxy for the person who completed a ticket. Recent-period counts are partial through the reference, and ratings cover resolved tickets only. The observed outlier counts and rating rankings describe this sample. [Business semantics](requirements.md#business-semantics)
