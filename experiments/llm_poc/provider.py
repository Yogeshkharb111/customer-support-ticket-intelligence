"""Free-only OpenRouter transport and the PoC's fallback policy checks."""

import asyncio
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
import re
from time import perf_counter, time

import httpx

from cases import MODELS
from intent import PROMPT, SCHEMA


ORIGIN = "https://openrouter.ai/api/v1/"
TIMEOUT_SECONDS = 45
MIN_INTERVAL_SECONDS = 3.25
MAX_OUTPUT_TOKENS = 768
CAP = 20
KNOWN_ERROR_TYPES = {
    "rate_limit_exceeded", "provider_overloaded", "provider_unavailable", "model_not_found",
    "authentication_error", "moderation_blocked", "content_policy_violation", "invalid_request",
}


@dataclass(frozen=True)
class Route:
    model: str
    tags: tuple
    providers: tuple


class PreflightError(RuntimeError):
    pass


def decimal_or_none(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() else None
    except InvalidOperation:
        return None


def free_route(model, catalog):
    if model not in MODELS or not model.endswith(":free") or catalog.get("id") != model:
        raise PreflightError("Requested model is outside the named free routes.")
    endpoints = []
    for endpoint in catalog.get("endpoints", []):
        pricing = endpoint.get("pricing") or {}
        parameters = set(endpoint.get("supported_parameters", []))
        costs = [decimal_or_none(value) for key, value in pricing.items() if key != "discount"]
        tag, name = endpoint.get("tag"), endpoint.get("provider_name")
        if (
            endpoint.get("model_id") == model and tag and name
            and {"structured_outputs", "response_format", "max_tokens", "temperature", "reasoning"} <= parameters
            and {"prompt", "completion"} <= pricing.keys() and all(value == 0 for value in costs)
        ):
            endpoints.append((tag, name))
    if not endpoints:
        raise PreflightError("The named model has no verified zero-price schema-capable route.")
    return Route(model, tuple(sorted({tag for tag, _ in endpoints})), tuple(sorted({name for _, name in endpoints})))


def payload(route, question):
    if route.model not in MODELS or not route.tags:
        raise PreflightError("A verified, named free route is required.")
    return {
        "model": route.model,
        "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": question}],
        "temperature": 0,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "stream": False,
        "reasoning": {"enabled": False},
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "ticket_intent_poc", "strict": True, "schema": SCHEMA},
        },
        "provider": {
            "only": list(route.tags), "allow_fallbacks": False, "require_parameters": True,
            "max_price": {"prompt": 0, "completion": 0, "request": 0},
        },
    }


def client():
    return httpx.AsyncClient(
        base_url=ORIGIN, timeout=TIMEOUT_SECONDS, trust_env=False, follow_redirects=False,
        transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
    )


async def get_object(http, path, key=None):
    try:
        arguments = {"headers": {"Authorization": "Bearer " + key}} if key else {}
        response = await http.get(path, **arguments)
        if response.status_code != 200:
            raise PreflightError(f"OpenRouter metadata request returned HTTP {response.status_code}.")
        value = response.json().get("data")
    except (httpx.HTTPError, ValueError, AttributeError) as error:
        raise PreflightError("OpenRouter metadata request failed.") from error
    if not isinstance(value, dict):
        raise PreflightError("OpenRouter metadata was incomplete.")
    return value


async def key_status(http, key):
    data = await get_object(http, "key", key)
    quota = data.get("free_model_daily_requests") or {}
    spent = decimal_or_none(data.get("usage_daily"))
    return {
        "is_free_tier": data.get("is_free_tier") is True,
        "daily_used": quota.get("used"),
        "daily_limit": quota.get("limit"),
        "daily_remaining": quota.get("remaining"),
        "usage_daily": str(spent) if spent is not None else None,
    }


def retry_delay(headers, now=None):
    now = time() if now is None else now
    delays = []
    if hint := headers.get("Retry-After"):
        try:
            delays.append(float(hint))
        except ValueError:
            try:
                delays.append(parsedate_to_datetime(hint).timestamp() - now)
            except (TypeError, ValueError, OverflowError):
                pass
    if reset := headers.get("X-RateLimit-Reset"):
        try:
            delays.append(float(reset) / 1000 - now)
        except ValueError:
            pass
    valid = [delay for delay in delays if 0 < delay < float("inf")]
    return max(valid, default=60.0)


def failure(code, status, message, *, scope=None, wait=None):
    return {"code": code, "status": status, "message": message, "scope": scope, "delay_seconds": wait}


def classify_error(status, error, headers):
    metadata = error.get("metadata") or {}
    metadata = metadata if isinstance(metadata, dict) else {}
    kind = metadata.get("error_type")
    if not isinstance(kind, str) or kind not in KNOWN_ERROR_TYPES:
        kind = None
    delay = retry_delay(headers)
    if status == 429:
        scoped = not headers.get("X-RateLimit-Reset") and bool(metadata.get("provider_name") or metadata.get("provider_code"))
        text = ("This model is rate-limited. Submit again to use the other free model if it is ready."
                if scoped else "The shared free quota is rate-limited. Try again after the indicated wait.")
        return failure("model_rate_limited", 429, text, scope="model" if scoped else "shared", wait=delay)
    if status == 422 or kind in {"moderation_blocked", "content_policy_violation"}:
        return failure("model_rejected_input", 422, "The provider declined this question. Rephrase the request.")
    if status in (401, 402, 403):
        code = "model_auth_failed" if status == 401 else "free_access_unavailable"
        return failure(code, 503, "Free inference is unavailable. Check the OpenRouter key or account access.", scope="blocked")
    if status in (408, 504):
        return failure("model_timeout", 504, "The model timed out. Submit the question again when ready.", scope="model", wait=60)
    if status in (404, 410) or kind in {"provider_overloaded", "provider_unavailable", "model_not_found"}:
        return failure("model_unavailable", 503, "This free route is unavailable. Submit again to try the eligible fallback.", scope="model", wait=delay)
    if status in (500, 502, 503):
        return failure("model_unavailable", 503, "OpenRouter is temporarily unavailable. Please wait and submit again.", scope="shared", wait=delay)
    return failure("provider_rejected_request", 502, "OpenRouter rejected the benchmark request. Check the supported request format.")


def interpret_response(route, response):
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.status_code != 200:
        error = body.get("error") if isinstance(body, dict) else None
        return None, {}, classify_error(response.status_code, error if isinstance(error, dict) else {}, response.headers)
    if not isinstance(body, dict):
        return None, {}, invalid_output()

    provider = body.get("provider")
    model = body.get("model")
    usage = body.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    cost = decimal_or_none(usage.get("cost"))
    matching_provider = isinstance(provider, str) and provider.casefold() in {name.casefold() for name in route.providers}
    canonical_model = isinstance(model, str) and (
        model == route.model or bool(re.fullmatch(re.escape(route.model[:-5]) + r"-[0-9]{8}:free", model))
        or (matching_provider and cost == 0 and bool(re.fullmatch(re.escape(route.model[:-5]) + r"(-[0-9]{8})?", model)))
    )
    evidence = {
        "response_model": model if canonical_model else None,
        "response_provider": provider if matching_provider else None,
        "reported_cost": str(cost) if cost is not None else None,
    }
    if ((model is not None and not canonical_model) or (provider is not None and not matching_provider)
            or (cost is not None and cost != 0) or usage.get("is_byok") is True):
        return None, evidence, failure(
            "route_or_cost_mismatch", 503, "The free route could not be confirmed. Benchmark dispatch stopped.", scope="blocked"
        )
    if isinstance(body.get("error"), dict):
        error = body["error"]
        return None, evidence, classify_error(error.get("code"), error, response.headers)
    choices = body.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else {}
    first = first if isinstance(first, dict) else {}
    if isinstance(first.get("error"), dict):
        error = first["error"]
        return None, evidence, classify_error(error.get("code"), error, response.headers)
    if first.get("finish_reason") == "content_filter":
        return None, evidence, classify_error(422, {}, response.headers)
    message = first.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if first.get("finish_reason") == "length" or not isinstance(content, str) or not content.strip():
        return None, evidence, invalid_output()
    return content, evidence, None


def invalid_output():
    return failure("invalid_model_output", 502, "The model did not return a usable interpretation. Try a more specific question.")


async def completion(http, key, route, question):
    started = perf_counter()
    request = payload(route, question)
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            response = await http.post("chat/completions", headers={"Authorization": "Bearer " + key}, json=request)
        elapsed = round((perf_counter() - started) * 1000)
        content, route_evidence, error = interpret_response(route, response)
        return content, {"latency_ms": elapsed, "http_status": response.status_code, **route_evidence}, error
    except (TimeoutError, httpx.TimeoutException):
        return None, {"latency_ms": round((perf_counter() - started) * 1000)}, classify_error(504, {}, {})
    except httpx.RequestError:
        return None, {"latency_ms": round((perf_counter() - started) * 1000)}, classify_error(503, {}, {})


class Cooldowns:
    """Used in failure simulations and to honor cooldowns between distinct benchmark cases."""

    def __init__(self):
        self.shared_until = 0.0
        self.until = {}
        self.blocked = False

    def record(self, model, error, now):
        until = now + (error["delay_seconds"] or 0)
        if error["scope"] == "model":
            self.until[model] = max(self.until.get(model, 0), until)
        elif error["scope"] == "shared":
            self.shared_until = max(self.shared_until, until)
        elif error["scope"] == "blocked":
            self.blocked = True

    def delay(self, model, now):
        return max(0, self.shared_until - now, self.until.get(model, 0) - now)

    def choose(self, routes, now):
        if self.blocked:
            return None
        return next((route for route in routes if self.delay(route.model, now) == 0), None)
