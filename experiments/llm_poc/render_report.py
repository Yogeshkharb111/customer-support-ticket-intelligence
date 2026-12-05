"""Generate a standalone evaluation report from the completed sanitized ledger."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import escape
import argparse
import json
from math import ceil, floor
from pathlib import Path
from statistics import median

from cases import CASES, MODELS, ROOT

HERE = Path(__file__).resolve().parent
NAMES = dict(zip(MODELS, ("ERNIE 5.5 Flash Preview", "Nemotron 3.5 Super VL")))


def time_label(value):
    ist = timezone(timedelta(hours=5, minutes=30), "IST")
    return datetime.fromisoformat(value).astimezone(ist).strftime("%d %b %Y, %H:%M %Z")


def duration(ms):
    return "—" if ms is None else f"{ms / 1000:.2f} s"


def describe(result):
    if "rows" in result:
        return "; ".join(
            f"{row['group']} {row['value']}" + (f" (n={row['n']})" if row["n"] != row["value"] else "")
            for row in result["rows"]
        ) or "Empty result"
    if "late_resolved" in result:
        return f"{result['value']} total · {result['late_resolved']} late closures · {result['still_overdue']} still overdue"
    if "n" in result:
        return f"{result['value'] if result['value'] is not None else 'null'} (n={result['n']})"
    if "outcome" in result:
        return result["outcome"].capitalize() + " · " + result["reason"].replace("_", " ")
    return str(result.get("value", "—"))


def stats(rows):
    usable = [r for r in rows if r.get("plan_valid") and not r.get("error")]
    attempted = [r for r in rows if r["attempted"]]
    returned = [
        r for r in attempted
        if r.get("schema_valid") or (
            r.get("http_status") == 200 and r.get("error", {}).get("code") == "invalid_model_output"
        )
    ]
    latencies = sorted(r["end_to_end_ms"] for r in usable)
    all_times = [r["end_to_end_ms"] for r in rows if "end_to_end_ms" in r]
    p90 = None
    if latencies:
        i = (len(latencies) - 1) * .9
        p90 = round(latencies[floor(i)] + (latencies[ceil(i)] - latencies[floor(i)]) * (i - floor(i)))
    return {
        "attempts": len(attempted),
        "returned": len(returned),
        "provider_failures": sum(r not in returned and bool(r.get("error")) for r in attempted),
        "model_failures": sum(
            not r.get("correct") and r.get("error", {}).get("code") != "query_execution_failed" for r in returned
        ),
        "schema": sum(bool(r.get("schema_valid")) for r in rows),
        "executed": sum(bool(r.get("sql_attempted")) for r in rows),
        "valid": sum(bool(r.get("sql_valid")) for r in rows),
        "data": sum(bool(r.get("correct")) for r in rows if r["case_id"] <= "Q08"),
        "data_returned": sum(r["case_id"] <= "Q08" for r in returned),
        "controls": sum(bool(r.get("correct")) for r in rows if r["case_id"] >= "Q09"),
        "total": sum(bool(r.get("correct")) for r in rows),
        "usable": len(usable), "median": round(median(latencies)) if latencies else None, "p90": p90,
        "all_median": round(median(all_times)) if all_times else None,
    }


def ratio(numerator, denominator, percentage=False):
    if not denominator:
        return "N/A"
    value = f"{numerator}/{denominator}"
    return f"{value} ({numerator / denominator:.0%})" if percentage else value


def table_row(first, *rest):
    return f"<tr><th scope='row'>{first}</th>" + "".join(f"<td>{value}</td>" for value in rest) + "</tr>"


def outcome(row, expected):
    latency = duration(row.get("end_to_end_ms"))
    if not row["attempted"]:
        return '<span class="tag neutral">Skipped</span>'
    if row.get("correct"):
        return f'<span class="tag good">Pass</span><span class="time">{latency}</span>'
    if error := row.get("error"):
        status = f"HTTP {row['http_status']}" if row.get("http_status") is not None else "Transport"
        return f'<span class="tag bad">{status}</span><span class="time">{latency}</span><span class="sub">{escape(error["code"].replace("_", " "))}</span>'
    actual = row["actual"]
    equivalent = len(actual.get("rows", [])) == 1 and "n" in expected and all(
        actual["rows"][0].get(k) == expected[k] for k in ("value", "n")
    )
    label = "Shape mismatch" if equivalent else "Answer mismatch"
    return f'<span class="tag neutral">{label}</span><span class="time">{latency}</span><span class="sub">{escape(describe(actual))}</span>'


def render(ledger):
    rows = {m: [r for r in ledger["runs"] if r["model"] == m] for m in MODELS}
    scores = {m: stats(rows[m]) for m in MODELS}
    first, second = sorted(MODELS, key=lambda m: (-scores[m]["total"], -scores[m]["usable"], scores[m]["median"] or float("inf")))
    lead, alternate = scores[first], scores[second]
    headline = NAMES[first] if lead["usable"] else "Decision pending"
    primary_note = (
        f"Recommend {NAMES[first]} based on {lead['total']}/10 correct outcomes and {lead['usable']}/10 usable replies."
        if lead["usable"] else "Neither route supplied a usable completion. A live primary cannot be selected from this run."
    )
    fallback_note = (
        f"The application leaves {NAMES[second]} disabled. "
        "Transport failures leave its interpretation quality and successful latency unmeasured."
        if not alternate["usable"] else
        f"{NAMES[second]} is the secondary candidate with {alternate['usable']}/10 usable replies and {alternate['total']}/10 correct outcomes."
    )
    ceiling = max((s["p90"] or 0 for s in scores.values()), default=0)
    model_rows, charts, case_rows, failures = [], [], [], []
    lookup = {(r["case_id"], r["model"]): r for r in ledger["runs"]}
    changes = []
    if lookup["Q02", first].get("actual") and not lookup["Q02", first].get("correct"):
        changes.append("Keep filters and grouping distinct. A question about one named category expects a scalar average and its denominator. Add a regression case for a wrongly grouped singleton.")
    ambiguous = lookup["Q09", first]
    if ambiguous.get("actual") and ambiguous.get("sql_attempted"):
        changes.append("Require an explicit metric for best/worst rankings. If a vague ranking comes back as executable intent, ask the user to specify the metric before compiling SQL. Add a regression for the observed March ranking guess.")
    for i, model in enumerate(MODELS):
        s = scores[model]
        role = ("Initial primary", "Initial fallback")[i]
        model_rows.append(table_row(
            escape(NAMES[model]) + f"<small>{role}</small>",
            ratio(s["returned"], s["attempts"], percentage=True),
            ratio(s["schema"], s["returned"]), ratio(s["valid"], s["executed"]),
            ratio(s["data"], s["data_returned"]),
            ratio(s["model_failures"], s["returned"], percentage=True),
            ratio(s["provider_failures"], s["attempts"], percentage=True),
            f"<strong>{s['total']}/10</strong>",
        ))
        bars = ""
        for text, key in (("p50", "median"), ("p90", "p90")):
            value = s[key]
            if value is not None:
                width = 100 * value / max(1, ceiling)
                bars += f'<div class="bar"><span>{text}</span><span class="track"><i class="{key}" style="width:{width:.1f}%"></i></span><strong>{duration(value)}</strong></div>'
        if not bars:
            bars = '<p class="muted">No usable reply to time.</p>'
        charts.append(f'<article class="card"><h3>{NAMES[model]}</h3><p class="muted">{s["usable"]} usable replies · all-attempt median {duration(s["all_median"])}</p>{bars}</article>')
        errors = Counter(r["error"]["code"] for r in rows[model] if r.get("error"))
        for error, count in errors.items():
            examples = [r["error"] for r in rows[model] if r.get("error", {}).get("code") == error]
            scopes = sorted({e.get("scope") or "none" for e in examples})
            failures.append(table_row(escape(NAMES[model]), escape(error.replace("_", " ")), str(count),
                                      escape(", ".join(scopes)), escape(examples[0]["message"])))
        for row in rows[model]:
            if not row.get("correct") and "actual" in row:
                expected = ledger["ground_truth"][row["case_id"]]
                detail = f"Expected {describe(expected)}. Received {describe(row['actual'])}."
                failures.append(table_row(escape(NAMES[model]), "Result mismatch", row["case_id"], "Local comparison", escape(detail)))
    for case_id, category, question in CASES:
        expected = ledger["ground_truth"][case_id]
        case_rows.append(table_row(case_id + f"<small>{escape(category)}</small>", escape(question), escape(describe(expected)),
                                   *(outcome(lookup[case_id, model], expected) for model in MODELS)))
    checks = ledger["offline_checks"]
    simulations = []
    for check in checks:
        if "message" in check:
            delay = ""
            if "retry_delay_seconds" in check:
                hint = "Shared wait" if check["status"] == 429 else "Failed route cooldown"
                delay = f" {hint} {check['retry_delay_seconds']:.0f} seconds."
            simulations.append(table_row(escape(check["check"]), str(check["status"]), escape(check["message"] + delay)))
    before, after = ledger["quota_before"], ledger.get("quota_after")
    spent = None
    if after and before["usage_daily"] is not None and after["usage_daily"] is not None:
        spent = Decimal(after["usage_daily"]) - Decimal(before["usage_daily"])
    costs = [Decimal(r["reported_cost"]) for r in ledger["runs"] if r.get("reported_cost") is not None]
    evidence = f"OpenRouter supplied per-reply cost for {len(costs)} replies, totaling USD {sum(costs, Decimal(0)):.2f}."
    if after:
        evidence += f" The free quota counter moved from {before['daily_used']} to {after['daily_used']} of {after['daily_limit']}."
    return TEMPLATE.format(
        css=CSS, time=escape(time_label(ledger["started_at"]) + " – " + time_label(ledger["finished_at"])),
        attempts=ledger["attempts"], spent="Unverified" if spent is None else "$" + f"{spent:.2f}", checks=len(checks),
        primary=escape(headline), primary_note=escape(primary_note), fallback=escape(NAMES[second]), fallback_note=escape(fallback_note),
        models="".join(model_rows), latency="".join(charts), cases="".join(case_rows),
        failures="".join(failures) or table_row("Both routes", "No errors observed", "0", "—", "—"),
        simulations="".join(simulations), offline="".join(f"<li>{escape(c['check'])}</li>" for c in checks),
        changes="<ul>" + "".join(f"<li>{escape(change)}</li>" for change in changes) + "</ul>" if changes else "",
        source_hash=escape(ledger["dataset"]["sha256"]), protocol_hash=escape(ledger["protocol"]["prompt_schema_sha256"]),
        anchor=escape(ledger["dataset"]["as_of"].replace("T", " ")), costs=escape(evidence),
    )


CSS = """
:root{--ink:#142640;--muted:#4c637c;--line:#d5e2ee;--blue:#1e5595;--paper:#fff;background:#edf3f9;font:16px/1.5 "Segoe UI",Aptos,system-ui,sans-serif;color:var(--ink)}
*{box-sizing:border-box}body{margin:0}main{max-width:1260px;margin:auto;padding:2rem clamp(1rem,4vw,3rem)}a{color:var(--blue);text-underline-offset:.2em}code{font:.85em Consolas,monospace;overflow-wrap:anywhere}
.hero{background:radial-gradient(ellipse at 96% 0%,#2b5684 0%,transparent 58%),#142b48;color:#f5f9ff;padding:clamp(1.35rem,4vw,2.65rem);border-radius:.9rem}.hero p{color:#d7e8fc;margin:.35rem 0}.hero .eyebrow{color:#b6d6fc;font-size:.78rem;font-weight:700;text-transform:uppercase;letter-spacing:.12em}h1{font-size:clamp(2.1rem,5vw,3.4rem);line-height:1.04;letter-spacing:-.052em;margin:.35rem 0 .7rem}
nav{display:flex;flex-wrap:wrap;gap:.45rem 1.1rem;padding:.85rem 0;font-size:.92rem;font-weight:650}.metrics,.cards{display:grid;gap:.8rem}.metrics{grid-template-columns:repeat(3,minmax(0,1fr));margin:0 0 1.4rem}.cards{grid-template-columns:repeat(2,minmax(0,1fr))}
.metric,.card,.facts,details{background:var(--paper);border:1px solid var(--line);border-radius:.7rem;padding:.85rem 1rem}.metric strong{display:block;font-size:1.62rem}.metric span,.muted,.sub,small,.caption{color:var(--muted)}.recommendation .card{border-left:.28rem solid #2b72ba}.recommendation .card:nth-child(2){border-left-color:#89692c}.card p{margin:.25rem 0}
section{margin:1.6rem 0;scroll-margin-top:.7rem}h2{font-size:clamp(1.35rem,3vw,1.95rem);line-height:1.16;letter-spacing:-.035em;margin:0 0 .52rem}h3{font-size:1.05rem;line-height:1.3;margin:0 0 .27rem}.latency{margin-top:.8rem}.latency p{font-size:.85rem}.bar{display:grid;grid-template-columns:2.2rem 1fr 4rem;gap:.5rem;align-items:center;font-size:.87rem;margin-top:.43rem}.bar strong{text-align:right}.track{height:.63rem;border-radius:2rem;background:#e8eff8;overflow:hidden}.track i{display:block;height:100%;border-radius:2rem}.median{background:#2c72b6}.p90{background:#6852a4}
.table-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:.65rem;background:var(--paper)}table{width:100%;border-spacing:0;line-height:1.4;text-align:left;font-size:.89rem}th,td{padding:.64rem .65rem;border-bottom:1px solid var(--line);vertical-align:top}thead{background:#e5effb}thead th{font-size:.79rem}tbody tr:nth-child(even){background:#f7fbff}tbody tr:last-child>*{border-bottom:0}small,.sub{display:block;font-size:.77rem;margin-top:.2rem}.cases table{min-width:810px}.cases td:nth-child(2){width:31%}.cases td:nth-child(3){width:19%}.cases td:nth-child(n+4){width:18%}.tag{font-size:.78rem;font-weight:650;padding:.09rem .34rem;border-radius:.2rem;white-space:nowrap}.good{background:#dff3e9;color:#165845}.bad{background:#fee9ed;color:#953448}.neutral{background:#fff0cf;color:#704b12}.time{font-size:.75rem;color:var(--muted);margin-left:.35rem;white-space:nowrap}.caption{font-size:.86rem;margin:.58rem 0}.minor{margin-top:1rem}details{margin-top:.7rem}summary{cursor:pointer;font-weight:650;color:var(--blue)}li+li{margin-top:.25rem}.facts{display:grid;grid-template-columns:minmax(7rem,13rem) 1fr;gap:.65rem 1rem}.facts dt{font-weight:650}.facts dd{margin:0}footer{color:var(--muted);border-top:1px solid var(--line);padding-top:.9rem}
@media(max-width:680px){.metrics,.cards,.facts{grid-template-columns:1fr}.facts{gap:.25rem}.facts dt{margin-top:.45rem}}
@media print{:root{background:#fff}main{padding:0}.hero{background:#fff;color:#142640;border:1px solid var(--line)}.hero p,.hero .eyebrow{color:var(--muted)}nav{display:none}.table-wrap{overflow:visible}.cases table{min-width:0}thead{display:table-header-group}tr,.card{break-inside:avoid}}
"""

TEMPLATE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenRouter LLM evaluation | Support Ticket Analysis</title><style>{css}</style></head>
<body><main>
<header class="hero"><p class="eyebrow">Support Ticket Analysis · Proof of concept</p><h1>OpenRouter model evaluation</h1>
<p>Ten matched questions per model and one independent reference per case. Language models produced typed intent. A temporary SQLite snapshot supplied the analytical results.</p><p>{time} · benchmark complete</p></header>
<nav aria-label="Report sections"><a href="#decision">Recommendation</a><a href="#comparison">Comparison</a><a href="#cases">Test cases</a><a href="#failures">Failures and safeguards</a><a href="#protocol">Protocol and limits</a></nav>
<div class="metrics"><div class="metric"><strong>{attempts} / 20</strong><span>Completion attempts</span></div><div class="metric"><strong>{spent}</strong><span>Change in reported daily spend</span></div><div class="metric"><strong>{checks}</strong><span>Offline checks passed</span></div></div>
<section id="decision"><h2>Recommendation</h2><div class="cards recommendation"><article class="card"><h3>Primary · {primary}</h3><p>{primary_note}</p></article><article class="card"><h3>Fallback candidate · {fallback}</h3><p>{fallback_note}</p></article></div>{changes}</section>
<section id="comparison"><h2>Measured comparison</h2><div class="table-wrap"><table>
<thead><tr><th>Model</th><th>Availability</th><th>JSON compliance</th><th>SQL validity</th><th>Execution accuracy</th><th>Model failures</th><th>Provider failures</th><th>Overall</th></tr></thead><tbody>{models}</tbody></table></div>
<p class="caption">Availability and provider failures use all attempts. JSON compliance and model failures use returned replies. Execution accuracy uses returned analytical cases and requires exact values and result shape. SQL validity uses executed queries. N/A means there was nothing to score. Overall includes the ambiguity and mutation controls and counts provider failures against the ten scheduled cases.</p>
<div class="cards latency" aria-label="Latency for usable responses">{latency}</div>
<p class="caption">p50 and interpolated p90 measure dispatch through local validation and execution for usable replies, including answer mismatches. The all-attempt median includes provider errors. Both exclude pacing and cooldown waits.</p></section>
<section id="cases"><h2>Questions and reference results</h2><div class="table-wrap cases"><table>
<thead><tr><th>Case</th><th>Question</th><th>Independent reference</th><th>ERNIE result</th><th>Nemotron result</th></tr></thead><tbody>{cases}</tbody></table></div></section>
<section id="failures"><h2>Failures and safeguards</h2><div class="table-wrap"><table>
<thead><tr><th>Model</th><th>Issue</th><th>Count or case</th><th>Scope</th><th>Evidence or guidance</th></tr></thead><tbody>{failures}</tbody></table></div>
<h3 class="minor">Benchmark routing simulations</h3><p class="caption">Offline HTTP fixtures exercised the benchmark adapter. The application uses only Nemotron. Live benchmark cases were sent separately to each fixed model.</p>
<div class="table-wrap"><table><thead><tr><th>Simulated scenario</th><th>Status</th><th>User-facing guidance</th></tr></thead><tbody>{simulations}</tbody></table></div>
<details><summary>All {checks} offline checks</summary><ul>{offline}</ul></details>
<p class="caption">The benchmark rejects arbitrary SQL and invalid model content before database access. SQLite opens the snapshot read-only and adds an authorizer restricted to the tickets table and approved aggregates.</p></section>
<section id="protocol"><h2>Protocol and limitations</h2><dl class="facts">
<dt>Source</dt><dd>500 workbook tickets and 299 usable completions. Inferred reference time {anchor} on the source wall clock. Workbook SHA-256 <code>{source_hash}</code>.</dd>
<dt>Matched inputs</dt><dd>Identical prompts, JSON Schema, definitions, temperature 0, 768-token cap and reasoning disabled. Only the named model and provider pin differed. Prompt and schema SHA-256 <code>{protocol_hash}</code>.</dd>
<dt>Data boundary</dt><dd>The prompt contained the question and logical schema context. Workbook rows, ticket summaries, expected answers, credentials and prior results stayed local. The temporary SQLite file was removed at exit.</dd>
<dt>Zero-cost route</dt><dd>The public endpoint inventory confirmed zero pricing. Each request pinned a verified provider and a named <code>:free</code> model, required strict schema support, disabled automatic fallbacks, and capped prompt, completion and request prices at zero. {costs}</dd>
<dt>Call budget</dt><dd>At most one attempt per model and question, with a maximum of 20. Failed calls were never retried. Distinct cases were paced and applicable cooldowns were honored.</dd>
<dt>Application validation</dt><dd>See the <a href="release_audit.md#live-integration">release results</a> for REST and browser checks of the final adapter and protections for the two observed regressions.</dd>
<dt>Scope of evidence</dt><dd>One pass through ten questions on one worksheet gives a limited comparison. Free availability may change. SQL validity measures the local compiler, and the negative cases exercise this benchmark boundary. The small latency sample describes this session.</dd>
</dl><p class="caption"><a href="https://openrouter.ai/docs/guides/routing/provider-selection">OpenRouter provider and price controls</a> · <a href="https://openrouter.ai/docs/guides/features/structured-outputs">Structured outputs</a> · <a href="https://openrouter.ai/docs/api/reference/limits">Free usage and quota</a></p></section>
<footer><a href="../experiments/llm_poc/results.json">Sanitized results</a> · <a href="../experiments/llm_poc/README.md">Reproduce the experiment</a> · <a href="HLD.md">HLD</a> · <a href="LLD.md">LLD</a></footer>
</main></body></html>
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=HERE / "results.json")
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "llm_evaluation.html")
    args = parser.parse_args()
    result = json.loads(args.input.read_text(encoding="utf-8"))
    if result.get("status") != "complete":
        raise SystemExit("Wait until the benchmark finishes before rendering the final report.")
    args.output.write_text(render(result), encoding="utf-8", newline="\n")
    print(f"Wrote {args.output.name}.")
