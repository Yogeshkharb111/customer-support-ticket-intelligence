"""Provider boundary and one-call, fail-closed OpenRouter adapter."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
import json
import logging
from math import ceil, isfinite
import re
from time import monotonic, time
from typing import Protocol

import httpx

from .config import APPROVED_MODEL, Settings
from .contracts import AppError, ModelStatus

LOGGER = logging.getLogger(__name__)
ORIGIN = "https://openrouter.ai/api/v1/"
METADATA_PATH = "models/" + APPROVED_MODEL + "/endpoints"
REFRESH_SECONDS = 600
ELIGIBILITY_SECONDS = 900
MAX_UPSTREAM_BYTES = 256 * 1024
REQUIRED_PARAMETERS = {"structured_outputs", "response_format", "temperature", "max_tokens", "reasoning"}


class IntentProvider(Protocol):
    async def complete(self, question: str, instructions: str, schema: dict) -> str: ...

    def readiness(self) -> ModelStatus: ...


@dataclass(frozen=True)
class VerifiedRoute:
    tags: tuple[str, ...]
    names: tuple[str, ...]
    expires_at: float


def transport_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=ORIGIN, follow_redirects=False, trust_env=False, timeout=None,
        transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
    )


def _decimal(value: object) -> Decimal | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _verified_route(data: object, expiry: float) -> VerifiedRoute | None:
    if not isinstance(data, dict) or data.get("id") != APPROVED_MODEL or not isinstance(data.get("endpoints"), list):
        return None
    eligible: list[tuple[str, str]] = []
    for endpoint in data["endpoints"]:
        if not isinstance(endpoint, dict) or endpoint.get("model_id") != APPROVED_MODEL:
            continue
        pricing = endpoint.get("pricing")
        parameters = endpoint.get("supported_parameters")
        tag, name = endpoint.get("tag"), endpoint.get("provider_name")
        if (not isinstance(pricing, dict) or not {"prompt", "completion"} <= pricing.keys()
                or not isinstance(parameters, list) or not all(isinstance(item, str) for item in parameters)
                or not REQUIRED_PARAMETERS <= set(parameters)
                or not isinstance(tag, str) or not re.fullmatch(r"[a-z0-9/_-]{1,80}", tag)
                or not isinstance(name, str) or not name.strip()):
            continue
        if all(_decimal(price) == 0 for field, price in pricing.items() if field != "discount"):
            eligible.append((tag, name))
    if not eligible:
        return None
    return VerifiedRoute(tuple(sorted({tag for tag, _ in eligible})),
                         tuple(sorted({name.casefold() for _, name in eligible})), expiry)


def _wait_seconds(headers: httpx.Headers, wall_time: float) -> int:
    delays: list[float] = []
    hint = headers.get("Retry-After")
    if hint:
        try:
            delays.append(float(hint))
        except ValueError:
            try:
                delays.append(parsedate_to_datetime(hint).timestamp() - wall_time)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    reset = headers.get("X-RateLimit-Reset")
    if reset:
        try:
            delays.append(float(reset) / 1000 - wall_time)
        except ValueError:
            pass
    return ceil(max((delay for delay in delays if isfinite(delay) and delay > 0), default=60))


class _UnusableBody(ValueError):
    pass


async def _bounded_json(response: httpx.Response) -> dict:
    raw = bytearray()
    async for data in response.aiter_bytes():
        raw.extend(data)
        if len(raw) > MAX_UPSTREAM_BYTES:
            raise _UnusableBody
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise _UnusableBody from None
    if not isinstance(body, dict):
        raise _UnusableBody
    return body


class OpenRouter:
    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient,
        *,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], float] = time,
    ) -> None:
        self._settings = settings
        self._client = client
        self._clock = clock
        self._wall_clock = wall_clock
        self._route: VerifiedRoute | None = None
        self._checked = False
        self._inflight = False
        self._blocked: AppError | None = None
        self._cooldown: AppError | None = None
        self._wait_until = 0.0

    @property
    def configured(self) -> bool:
        return bool(self._settings.api_key and not self._settings.model_config_error)

    async def refresh_forever(self) -> None:
        if self.configured:
            while True:
                await self.refresh()
                await asyncio.sleep(REFRESH_SECONDS)

    async def refresh(self) -> None:
        if not self.configured:
            return
        try:
            async with asyncio.timeout(5), self._client.stream("GET", METADATA_PATH) as response:
                if response.status_code in {400, 404, 410}:
                    self._route = None
                elif response.status_code == 200:
                    try:
                        envelope = await _bounded_json(response)
                    except (httpx.DecodingError, _UnusableBody):
                        # A definitive but malformed inventory cannot attest pricing or capabilities.
                        self._route = None
                    else:
                        self._route = _verified_route(envelope.get("data"), self._clock() + ELIGIBILITY_SECONDS)
        except (httpx.HTTPError, TimeoutError):
            LOGGER.info("openrouter_inventory_unreachable model=%s", APPROVED_MODEL)
        finally:
            self._checked = True

    def readiness(self) -> ModelStatus:
        if self._settings.model_config_error:
            return ModelStatus(state="unconfigured", message=self._settings.model_config_error)
        if not self._settings.api_key:
            return ModelStatus(state="unconfigured", message="Set OPENROUTER_API_KEY in the server environment and restart to enable questions.")
        if self._blocked:
            return ModelStatus(state="unavailable", message=self._blocked.message)
        if self._cooldown and self._clock() < self._wait_until:
            state = "rate_limited" if self._cooldown.status == 429 else "unavailable"
            remaining = ceil(self._wait_until - self._clock())
            return ModelStatus(state=state, message=self._cooldown.message, retry_after=max(1, remaining))
        if not self._checked:
            return ModelStatus(state="checking", message="Checking free-route eligibility.")
        if self._route is None or self._route.expires_at <= self._clock():
            return ModelStatus(state="unavailable", message="A verified zero-price Nemotron route is unavailable.")
        return ModelStatus(state="primary_ready", model_id=APPROVED_MODEL,
                           message="Free route eligible for an inference attempt.")

    async def complete(self, question: str, instructions: str, schema: dict) -> str:
        state = self.readiness()
        if state.state == "unconfigured":
            raise AppError(503, "model_not_configured", state.message)
        if self._blocked:
            raise self._blocked
        if state.retry_after is not None and self._cooldown:
            raise AppError(self._cooldown.status, self._cooldown.code, state.message, state.retry_after)
        if state.state != "primary_ready" or self._route is None or self._settings.api_key is None:
            raise AppError(503, "model_unavailable", state.message)
        if self._inflight:
            raise AppError(429, "model_busy", "Another question is in progress. Submit again shortly.", 1)

        route = self._route
        body = {
            "model": APPROVED_MODEL,
            "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": question}],
            "stream": False,
            "usage": {"include": True},
            "temperature": 0,
            "reasoning": {"enabled": False},
            "max_tokens": self._settings.max_output_tokens,
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "ticket_intent", "strict": True, "schema": schema}},
            "provider": {"only": list(route.tags), "require_parameters": True, "allow_fallbacks": False,
                         "max_price": {"prompt": 0, "completion": 0, "request": 0}},
        }
        self._inflight = True
        started = self._clock()
        outcome = "ok"
        try:
            headers = {"Authorization": "Bearer " + self._settings.api_key.get_secret_value()}
            async with (
                asyncio.timeout(self._settings.timeout),
                self._client.stream("POST", "chat/completions", headers=headers, json=body) as response,
            ):
                try:
                    envelope = await _bounded_json(response)
                except (httpx.DecodingError, _UnusableBody):
                    envelope = {}
                if response.status_code != 200:
                    error = envelope.get("error")
                    self._raise_upstream(response.status_code, error, response.headers)
                return self._interpret(route, envelope, response.headers)
        except (httpx.TimeoutException, TimeoutError):
            outcome = "model_timeout"
            self._pause(AppError(504, outcome, "The model timed out. Submit again after the indicated wait.", 60))
        except httpx.RequestError:
            outcome = "model_unavailable"
            self._pause(AppError(503, outcome, "Could not reach OpenRouter. Submit again after the indicated wait.", 60))
        except AppError as error:
            outcome = error.code
            raise
        finally:
            self._inflight = False
            LOGGER.info("openrouter_completion model=%s milliseconds=%.0f outcome=%s",
                        APPROVED_MODEL, (self._clock() - started) * 1000, outcome)

    def _pause(self, error: AppError) -> None:
        self._cooldown = error
        self._wait_until = self._clock() + (error.retry_after or 60)
        raise error

    def _raise_upstream(self, status: int, error: object, headers: httpx.Headers) -> None:
        metadata = error.get("metadata") if isinstance(error, dict) else None
        kind = metadata.get("error_type") if isinstance(metadata, dict) else None
        if status == 429:
            scope = "free model" if (
                isinstance(metadata, dict) and (metadata.get("provider_name") or metadata.get("provider_code"))
                and not headers.get("X-RateLimit-Reset")
            ) else "shared free quota"
            self._pause(AppError(429, "model_rate_limited",
                                 f"The {scope} is rate-limited. Submit again after the indicated wait.",
                                 _wait_seconds(headers, self._wall_clock())))
        if status == 422 or kind in ("moderation_blocked", "content_policy_violation"):
            raise AppError(422, "model_rejected_input", "The provider declined the question. Try rephrasing it.")
        if status == 401:
            self._blocked = AppError(503, "model_auth_failed", "OpenRouter rejected the key. Update the server key and restart.")
            raise self._blocked
        if status in (402, 403):
            self._blocked = AppError(503, "free_access_unavailable", "OpenRouter denied free access. Check the account and restart.")
            raise self._blocked
        if status in (408, 504):
            self._pause(AppError(504, "model_timeout", "The model timed out. Submit again after the indicated wait.",
                                 _wait_seconds(headers, self._wall_clock())))
        if status in (404, 410, 500, 502, 503) or kind in ("provider_overloaded", "provider_unavailable"):
            self._pause(AppError(503, "model_unavailable", "The free model is unavailable. Submit again after the indicated wait.",
                                 _wait_seconds(headers, self._wall_clock())))
        raise AppError(502, "invalid_model_output", "The provider could not return a valid interpretation.")

    def _interpret(self, route: VerifiedRoute, envelope: dict, headers: httpx.Headers) -> str:
        if isinstance(envelope.get("error"), dict):
            error = envelope["error"]
            code = error.get("code")
            self._raise_upstream(code if isinstance(code, int) else 502, error, headers)
        choices = envelope.get("choices")
        choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
        if isinstance(choice, dict):
            error = choice.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                self._raise_upstream(code if isinstance(code, int) else 502, error, headers)
            message = choice.get("message")
            if choice.get("finish_reason") == "content_filter" or (isinstance(message, dict) and message.get("refusal")):
                self._raise_upstream(422, None, headers)
            if choice.get("finish_reason") == "stop" and isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    self._confirm_route(route, envelope)
                    return content
        raise AppError(502, "invalid_model_output", "The provider returned an incomplete or invalid interpretation.")

    def _confirm_route(self, route: VerifiedRoute, envelope: dict) -> None:
        usage = envelope.get("usage")
        model, provider = envelope.get("model"), envelope.get("provider")
        stem = re.escape(APPROVED_MODEL.removesuffix(":free"))
        if (not isinstance(usage, dict) or _decimal(usage.get("cost")) != 0 or usage.get("is_byok") is True
                or not isinstance(provider, str) or provider.casefold() not in route.names
                or not isinstance(model, str) or not re.fullmatch(stem + r"(?:-[0-9]{8})?(?::free)?", model)):
            self._blocked = AppError(503, "free_access_unavailable", "The free-route response could not be verified. Inference is paused until restart.")
            raise self._blocked
