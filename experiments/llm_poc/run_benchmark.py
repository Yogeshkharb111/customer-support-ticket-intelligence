"""Run the local checks or the explicit twenty-attempt model comparison."""

import argparse
import asyncio
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic

from dotenv import dotenv_values
import httpx

from cases import CASES, DATASET, MODELS, ROOT, ground_truth, load_snapshot
from intent import PROMPT, SCHEMA, InvalidIntent, compile_intent, execute, parse, readonly
from provider import (
    CAP, MAX_OUTPUT_TOKENS, MIN_INTERVAL_SECONDS, TIMEOUT_SECONDS, Cooldowns, PreflightError,
    Route, classify_error, client, completion, free_route, get_object, invalid_output, key_status,
    payload, retry_delay,
)


DIR = Path(__file__).resolve().parent


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def make_intent(operation="count", metric="tickets", *, statuses=(), priorities=(), categories=(), **fields):
    return {
        "operation": operation, "metric": metric, "group_by": None,
        "filters": {"statuses": list(statuses), "priorities": list(priorities), "categories": list(categories)},
        "period": "all_time", "event": None, "start_date": None, "end_date_exclusive": None,
        "deadline_missed_hours": None, "direction": None, "top_n": None, "reason": None, **fields,
    }


GOLD_INTENTS = {
    "Q01": make_intent(statuses=["Open", "Escalated"], priorities=["Critical"]),
    "Q02": make_intent("average", "customer_rating", categories=["Technical"]),
    "Q03": make_intent(statuses=["Open"], group_by="category"),
    "Q04": make_intent("rank", "customer_rating", group_by="agent_id", direction="asc", top_n=1),
    "Q05": make_intent("rank", statuses=["Resolved"], group_by="agent_id", direction="desc",
                       top_n=1, period="this_month", event="resolved_at"),
    "Q06": make_intent("average", "customer_rating", statuses=["Escalated"]),
    "Q07": make_intent(categories=["Billing"], period="absolute", event="created_at",
                       start_date="2024-02-01", end_date_exclusive="2024-03-01"),
    "Q08": make_intent(priorities=["Critical"], deadline_missed_hours=12),
    "Q09": make_intent("clarify", None, reason="ambiguous_metric"),
    "Q10": make_intent("unsupported", None, reason="mutation_request"),
}


def evaluate(database, snapshot, content):
    result = {"schema_valid": False, "plan_valid": False, "sql_attempted": False, "sql_valid": None}
    try:
        intent = parse(content)
        result["schema_valid"] = True
        plan = compile_intent(intent, snapshot["as_of"])
        result["plan_valid"] = True
        result["intent"] = intent
    except InvalidIntent as error:
        result["error"] = {**invalid_output(), "validation": str(error)}
        return result
    if plan is None:
        result["actual"] = {"outcome": intent["operation"], "reason": intent["reason"]}
        return result
    result["sql_attempted"] = True
    try:
        result["actual"] = execute(database, plan, intent)
        result["sql_valid"] = True
    except (sqlite3.Error, OverflowError):
        result["sql_valid"] = False
        result["error"] = {
            "code": "query_execution_failed", "status": 500,
            "message": "The local query could not be completed. Consult the request ID.",
            "scope": None, "delay_seconds": None,
        }
    return result


async def safety_checks(database, snapshot, truth):
    checks = []

    def check(label, condition, **evidence):
        if not condition:
            raise AssertionError(f"Offline check failed: {label}")
        checks.append({"check": label, "passed": True, **evidence})

    for case_id, intent in GOLD_INTENTS.items():
        verdict = evaluate(database, snapshot, json.dumps(intent))
        check(f"Independent answer matches benchmark compiler for {case_id}", verdict.get("actual") == truth[case_id])
    for label, candidate in (
        ("Raw SQL string", "SELECT COUNT(*) FROM tickets"),
        ("Unexpected SQL field", json.dumps({**GOLD_INTENTS["Q01"], "sql": "SELECT COUNT(*) FROM tickets"})),
        ("Unknown grouping identifier", json.dumps({**GOLD_INTENTS["Q01"], "group_by": "sqlite_schema"})),
        ("Malformed JSON", "{"),
        ("Contradictory date range", json.dumps({**GOLD_INTENTS["Q07"], "end_date_exclusive": "2024-01-01"})),
    ):
        verdict = evaluate(database, snapshot, candidate)
        check(label + " blocked before SQL", not verdict["sql_attempted"] and verdict["error"]["code"] == "invalid_model_output")

    with closing(readonly(database)) as conn:
        for sql in ("DELETE FROM tickets WHERE 0", "SELECT name FROM sqlite_schema"):
            denied = False
            try:
                conn.execute(sql).fetchall()
            except sqlite3.DatabaseError:
                denied = True
            check("Read-only authorizer denied " + sql.split()[0], denied)
        check("No rows changed in the throwaway database", conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 500)

    routes = (Route(MODELS[0], ("baidu",), ("Baidu",)), Route(MODELS[1], ("nvidia",), ("Nvidia",)))
    requests = []

    def route_404(request):
        requests.append(json.loads(request.content)["model"])
        return httpx.Response(404, json={"error": {"code": 404}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(route_404), base_url="https://openrouter.ai/api/v1/") as simulated:
        _, _, error = await completion(simulated, "mock-key", routes[0], CASES[0][2])
    cooldowns = Cooldowns()
    cooldowns.record(routes[0].model, error, 100.0)
    check("Model-specific outage makes one POST and selects fallback on the next submission",
          requests == [routes[0].model] and cooldowns.choose(routes, 101.0) == routes[1],
          status=error["status"], message=error["message"], retry_delay_seconds=error["delay_seconds"])

    shared = classify_error(429, {}, httpx.Headers({"Retry-After": "37"}))
    cooldowns.record(routes[0].model, shared, 101.0)
    check("Shared 429 prevents fallback while cooling down", cooldowns.choose(routes, 102.0) is None,
          status=shared["status"], message=shared["message"], retry_delay_seconds=shared["delay_seconds"])
    scoped = classify_error(429, {"metadata": {"provider_name": "Baidu"}}, httpx.Headers({"Retry-After": "5"}))
    check("Explicit upstream 429 can cool just one route", scoped["scope"] == "model")
    check("Retry-After and quota reset choose the later time",
          retry_delay(httpx.Headers({"Retry-After": "30", "X-RateLimit-Reset": "155000"}), 100) == 55)
    check("Missing retry hint uses the documented default", retry_delay(httpx.Headers()) == 60)

    def transport_timeout(request):
        raise httpx.ReadTimeout("simulated delay", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_timeout), base_url="https://openrouter.ai/api/v1/") as simulated:
        _, _, error = await completion(simulated, "mock-key", routes[0], CASES[0][2])
    check("Transport timeout yields 504 with resubmission guidance", error["code"] == "model_timeout",
          status=error["status"], message=error["message"])
    malformed = evaluate(database, snapshot, "{")
    check("Malformed completion yields 502 and no SQL", malformed["error"]["status"] == 502 and not malformed["sql_attempted"],
          status=502, message=malformed["error"]["message"])
    account = classify_error(401, {}, httpx.Headers())
    cooldowns.record(routes[0].model, account, 160.0)
    check("Bad key blocks both models", cooldowns.choose(routes, 161.0) is None,
          status=account["status"], message=account["message"])
    request = payload(routes[1], CASES[0][2])
    check("Named fallback carries all zero-price ceilings and disables router fallbacks",
          request["model"] == MODELS[1] and request["provider"]["allow_fallbacks"] is False
          and all(cost == 0 for cost in request["provider"]["max_price"].values()) and "models" not in request)
    for model, pricing in ((MODELS[0], {"prompt": "0", "completion": "0.001"}), ("paid/model", {"prompt": "0", "completion": "0"})):
        rejected = False
        try:
            free_route(model, {
                "id": model, "endpoints": [{"model_id": model, "tag": "mock", "provider_name": "Mock",
                                             "pricing": pricing, "supported_parameters": ["structured_outputs", "response_format", "max_tokens", "temperature", "reasoning"]}],
            })
        except PreflightError:
            rejected = True
        check("Price guard rejects " + ("nonzero pricing" if model == MODELS[0] else "a paid model ID"), rejected)
    return checks


def write_snapshot(output, result):
    tmp = output.with_suffix(output.suffix + ".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(output)


async def live(output, database, result):
    key_file = ROOT / ".env"
    if not key_file.is_file():
        raise PreflightError("Workspace .env is missing. Set OPENROUTER_API_KEY securely.")
    key = dotenv_values(key_file, interpolate=False).get("OPENROUTER_API_KEY")
    if not isinstance(key, str) or not re.fullmatch(r"sk-or-v1-[a-f0-9]{64}", key):
        raise PreflightError("Workspace .env lacks a usable OpenRouter key.")

    async with client() as http:
        routes = await asyncio.gather(*(get_object(http, "models/" + model + "/endpoints") for model in MODELS))
        routes = {model: free_route(model, catalog) for model, catalog in zip(MODELS, routes)}
        quota = await key_status(http, key)
        if not isinstance(quota["daily_remaining"], int) or quota["daily_remaining"] < CAP:
            raise PreflightError("Fewer than twenty confirmed free calls remain. This run was not started.")
        result.update({"status": "running", "started_at": now_utc(), "routes": [asdict(route) for route in routes.values()], "quota_before": quota})
        with output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
        print(f"Verified two free routes and {quota['daily_remaining']} available free calls.", flush=True)

        cooldowns = Cooldowns()
        last_start = None
        total = 0
        for index, (case_id, _, question) in enumerate(CASES):
            pair = MODELS if index % 2 == 0 else MODELS[::-1]
            for model in pair:
                row = {"case_id": case_id, "model": model, "attempted": False}
                result["runs"].append(row)
                delay = cooldowns.delay(model, monotonic())
                if total >= CAP or cooldowns.blocked or delay > 60:
                    row["skipped"] = "call_budget_or_provider_block"
                    write_snapshot(output, result)
                    continue
                pacing = 0 if last_start is None else max(0, last_start + MIN_INTERVAL_SECONDS - monotonic())
                if pause := max(delay, pacing):
                    await asyncio.sleep(pause)
                total += 1
                row.update({"attempted": True, "attempt_no": total})
                write_snapshot(output, result)
                start = monotonic()
                last_start = start
                content, metadata, error = await completion(http, key, routes[model], question)
                row.update(metadata)
                if error:
                    row.update({"schema_valid": False, "plan_valid": False, "sql_attempted": False, "sql_valid": None, "error": error})
                    cooldowns.record(model, error, monotonic())
                else:
                    row.update(evaluate(database, result["dataset"], content))
                row["end_to_end_ms"] = round((monotonic() - start) * 1000)
                row["correct"] = row.get("actual") == result["ground_truth"][case_id] and "actual" in row
                write_snapshot(output, result)
                label = "correct" if row["correct"] else row.get("error", {}).get("code", "answer_mismatch")
                print(f"{total:02d}/{CAP} {case_id} {model}: {label} ({row.get('latency_ms', 0)} ms)", flush=True)
        try:
            result["quota_after"] = await key_status(http, key)
        except PreflightError:
            result["quota_after"] = None
        result.update({"status": "complete", "finished_at": now_utc(), "attempts": total})
        write_snapshot(output, result)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run up to twenty new free completions.")
    parser.add_argument("--output", type=Path, default=DIR / "results.json")
    options = parser.parse_args()
    if options.live and options.output.exists():
        parser.exit(2, "The live result ledger already exists. Use a fresh output path for a new benchmark.\n")
    protocol = {
        "max_attempts": CAP, "timeout_seconds": TIMEOUT_SECONDS, "max_output_tokens": MAX_OUTPUT_TOKENS,
        "temperature": 0, "reasoning_enabled": False, "min_interval_seconds": MIN_INTERVAL_SECONDS,
        "prompt_schema_sha256": sha256((PROMPT + json.dumps(SCHEMA, sort_keys=True)).encode()).hexdigest(),
    }
    with TemporaryDirectory(prefix="ticket-llm-poc-") as local:
        database = Path(local) / "tickets.sqlite3"
        snapshot = load_snapshot(DATASET, database)
        truth = ground_truth(database)
        checks = await safety_checks(database, snapshot, truth)
        result = {"protocol": protocol, "dataset": snapshot, "ground_truth": truth, "offline_checks": checks, "runs": []}
        print(f"{len(checks)} offline checks passed on {snapshot['rows']} tickets.", flush=True)
        if options.live:
            try:
                await live(options.output, database, result)
            except PreflightError as error:
                parser.exit(2, str(error) + "\n")
        else:
            print(json.dumps(truth, indent=2))
        if sha256(DATASET.read_bytes()).hexdigest() != snapshot["sha256"]:
            raise RuntimeError("The source workbook changed during the experiment.")


if __name__ == "__main__":
    asyncio.run(main())
