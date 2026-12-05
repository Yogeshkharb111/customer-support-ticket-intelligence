import asyncio
from dataclasses import replace
import json

import httpx
from pydantic import SecretStr
import pytest

from app.config import APPROVED_MODEL, Settings
from app.contracts import AppError, intent_schema
from app.llm import ELIGIBILITY_SECONDS, ORIGIN, REQUIRED_PARAMETERS, OpenRouter
from app.query import INSTRUCTIONS
from conftest import intent


def catalog(pricing=None, parameters=None, model=APPROVED_MODEL):
    return {"data": {"id": model, "endpoints": [
        {"model_id": model, "tag": "nvidia", "provider_name": "Nvidia",
         "pricing": {"prompt": "0", "completion": "0", "discount": 0} if pricing is None else pricing,
         "supported_parameters": sorted(REQUIRED_PARAMETERS) if parameters is None else parameters}
    ]}}


def reply(**changes):
    return {
        "model": APPROVED_MODEL, "provider": "Nvidia", "usage": {"cost": 0},
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(intent())}}],
        **changes,
    }


def route_test(case):
    credential = Settings(api_key=SecretStr("test-key"))

    async def run_case():
        time = [100.0]
        requests = []
        fixture = {"get": httpx.Response(200, json=catalog()), "post": httpx.Response(200, json=reply())}

        async def handler(request):
            requests.append(request)
            value = fixture[request.method.lower()]
            if callable(value):
                return await value(request)
            return value

        async with httpx.AsyncClient(base_url=ORIGIN, transport=httpx.MockTransport(handler)) as http:
            await case(http, credential, fixture, requests, time)

    asyncio.run(run_case())


async def ask(provider):
    return await provider.complete("How many tickets are open?", INSTRUCTIONS, intent_schema())


def test_single_verified_free_post_and_zero_credential_leak_on_inventory():
    async def case(http, settings, _, requests, time):
        provider = OpenRouter(settings, http, clock=lambda: time[0])
        assert provider.readiness().state == "checking"
        await provider.refresh()
        assert provider.readiness().model_id == APPROVED_MODEL
        assert json.loads(await ask(provider))["operation"] == "count"
        assert [request.method for request in requests] == ["GET", "POST"]
        assert "authorization" not in requests[0].headers
        body = json.loads(requests[1].content)
        assert body["model"] == APPROVED_MODEL
        assert body["provider"] == {
            "only": ["nvidia"], "require_parameters": True, "allow_fallbacks": False,
            "max_price": {"prompt": 0, "completion": 0, "request": 0},
        }
        assert body["response_format"]["json_schema"]["strict"]
        assert body["usage"] == {"include": True}
        assert not {"models", "tools", "plugins"} & body.keys()
        assert body["messages"][1]["content"] == "How many tickets are open?"
        assert "test-key" not in requests[1].content.decode()

    route_test(case)


@pytest.mark.parametrize("override", [
    {"OPENROUTER_PRIMARY_MODEL": "some/paid-model"},
    {"OPENROUTER_PRIMARY_MODEL": "openrouter/free"},
    {"OPENROUTER_FALLBACK_MODEL": "baidu/ernie-5.5-flash-preview:free"},
    {"OPENROUTER_TIMEOUT_SECONDS": "NaN"},
])
def test_config_rejects_unapproved_model_fallback_or_invalid_budget(override):
    settings = Settings.from_env({"OPENROUTER_API_KEY": "sk-or-v1-" + "0" * 64, **override})
    assert settings.model_config_error


@pytest.mark.parametrize("inventory", [
    catalog(pricing={"prompt": "0", "completion": "0.001"}),
    catalog(pricing={"prompt": "0", "completion": "0", "request": "0.01"}),
    catalog(pricing={"prompt": "0"}),
    catalog(pricing={"prompt": "0", "completion": "0", "request": None}),
    catalog(parameters=["response_format"]),
    catalog(model="openrouter/free"),
])
def test_unverified_free_route_never_posts(inventory):
    async def case(http, settings, fixture, requests, _):
        provider = OpenRouter(settings, http)
        fixture["get"] = httpx.Response(200, json=inventory)
        await provider.refresh()
        assert provider.readiness().state == "unavailable"
        with pytest.raises(AppError) as error:
            await ask(provider)
        assert error.value.code == "model_unavailable"
        assert [r.method for r in requests] == ["GET"]

    route_test(case)


def test_route_metadata_expiry_and_positive_invalidation():
    async def case(http, settings, fixture, requests, time):
        provider = OpenRouter(settings, http, clock=lambda: time[0])
        await provider.refresh()
        fixture["get"] = httpx.Response(503)
        await provider.refresh()
        assert provider.readiness().state == "primary_ready"
        time[0] += ELIGIBILITY_SECONDS
        assert provider.readiness().state == "unavailable"
        fixture["get"] = httpx.Response(200, json=catalog())
        await provider.refresh()
        assert provider.readiness().state == "primary_ready"
        fixture["get"] = httpx.Response(404)
        await provider.refresh()
        assert provider.readiness().state == "unavailable"
        assert all(request.method == "GET" for request in requests)

    route_test(case)


@pytest.mark.parametrize("shared", [False, True])
def test_429_cooldown_requires_new_submission_and_never_uses_fallback(shared):
    async def case(http, settings, fixture, requests, time):
        provider = OpenRouter(settings, http, clock=lambda: time[0], wall_clock=lambda: 100)
        await provider.refresh()
        headers = {"Retry-After": "12"}
        if shared:
            headers["X-RateLimit-Reset"] = "133000"
        fixture["post"] = httpx.Response(
            429, headers=headers, json={"error": {"metadata": {"provider_name": "Nvidia"}}}
        )
        with pytest.raises(AppError) as first:
            await ask(provider)
        assert first.value.retry_after == (33 if shared else 12)
        assert provider.readiness().state == "rate_limited"
        assert ("shared free quota" in first.value.message) is shared
        with pytest.raises(AppError) as second:
            await ask(provider)
        assert second.value.status == 429
        assert sum(request.method == "POST" for request in requests) == 1
        time[0] += first.value.retry_after
        fixture["post"] = httpx.Response(200, json=reply())
        await ask(provider)
        posts = [request for request in requests if request.method == "POST"]
        assert len(posts) == 2 and {json.loads(r.content)["model"] for r in posts} == {APPROVED_MODEL}

    route_test(case)


@pytest.mark.parametrize("status,code", [(401, "model_auth_failed"), (402, "free_access_unavailable"),
                                         (403, "free_access_unavailable"), (404, "model_unavailable"),
                                         (503, "model_unavailable"), (504, "model_timeout")])
def test_typed_failures_surface_once_without_automatic_retry(status, code):
    async def case(http, settings, fixture, requests, _):
        provider = OpenRouter(settings, http)
        await provider.refresh()
        fixture["post"] = httpx.Response(status, json={"error": {"message": "upstream detail"}})
        with pytest.raises(AppError) as first:
            await ask(provider)
        assert first.value.code == code
        assert "upstream detail" not in first.value.message
        assert sum(request.method == "POST" for request in requests) == 1

    route_test(case)


@pytest.mark.parametrize("body,code", [
    (reply(choices=[]), "invalid_model_output"),
    (reply(choices=[{"finish_reason": "length", "message": {"content": "{}"}}]), "invalid_model_output"),
    (reply(choices=[{"finish_reason": "content_filter"}]), "model_rejected_input"),
    ({"error": {"code": 429, "metadata": {"provider_name": "Nvidia"}}}, "model_rate_limited"),
    (reply(usage={"cost": 0.01}), "free_access_unavailable"),
    (reply(usage={}), "free_access_unavailable"),
    (reply(usage={"cost": 0, "is_byok": True}), "free_access_unavailable"),
    (reply(model=None), "free_access_unavailable"),
    (reply(provider=None), "free_access_unavailable"),
    (reply(provider="Unexpected"), "free_access_unavailable"),
    (reply(model="other/model:free"), "free_access_unavailable"),
])
def test_200_envelope_checks(body, code):
    async def case(http, settings, fixture, requests, _):
        provider = OpenRouter(settings, http)
        await provider.refresh()
        fixture["post"] = httpx.Response(200, json=body)
        with pytest.raises(AppError) as error:
            await ask(provider)
        assert error.value.code == code
        if code == "free_access_unavailable":
            assert provider.readiness().state == "unavailable"
            with pytest.raises(AppError):
                await ask(provider)
        assert len(requests) == 2

    route_test(case)


def test_bound_timeout_and_nonblocking_inference_slot():
    async def case(http, settings, fixture, requests, _):
        provider = OpenRouter(replace(settings, timeout=0.03), http)
        await provider.refresh()
        entered = asyncio.Event()

        async def stalled(_):
            entered.set()
            await asyncio.sleep(1)
            return httpx.Response(200, json=reply())

        fixture["post"] = stalled
        active = asyncio.create_task(ask(provider))
        await entered.wait()
        with pytest.raises(AppError) as busy:
            await ask(provider)
        assert busy.value.code == "model_busy"
        with pytest.raises(AppError) as timeout:
            await active
        assert timeout.value.code == "model_timeout"
        assert [request.method for request in requests] == ["GET", "POST"]

    route_test(case)
