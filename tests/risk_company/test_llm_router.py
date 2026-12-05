"""Tests for tiered LLMRouter with offline deterministic fallback and call cap."""
import pytest
from pydantic import BaseModel

from app.risk_company.llm.router import LLMRouter, ModelTier


class SampleOut(BaseModel):
    summary: str
    score: int


@pytest.mark.asyncio
async def test_router_falls_back_when_no_api_key():
    router = LLMRouter(provider="none", openai_api_key="", gemini_api_key="")
    res, mode = await router.generate_structured(
        tier=ModelTier.FAST,
        system_prompt="test",
        user_prompt="test",
        schema_cls=SampleOut,
        fallback_fn=lambda: SampleOut(summary="offline-ok", score=50),
    )
    assert mode == "RULE_BASED_FALLBACK"
    assert res.summary == "offline-ok"
    assert res.score == 50


@pytest.mark.asyncio
async def test_router_enforces_call_cap_and_handles_network_error(monkeypatch):
    router = LLMRouter(provider="openai", openai_api_key="k", max_calls_per_run=1)

    async def broken_call(*args, **kwargs):
        raise TimeoutError("network down")

    monkeypatch.setattr(router, "_call_openai", broken_call)

    res1, mode1 = await router.generate_structured(
        tier=ModelTier.REASONING,
        system_prompt="s",
        user_prompt="u",
        schema_cls=SampleOut,
        fallback_fn=lambda: SampleOut(summary="safe-fallback", score=90),
    )
    assert mode1 == "RULE_BASED_FALLBACK"
    assert res1.summary == "safe-fallback"

    # Second call exceeds max_calls_per_run=1 and should immediately fall back without calling network
    called = False

    async def should_not_run(*args, **kwargs):
        nonlocal called
        called = True
        return '{"summary": "live", "score": 10}'

    monkeypatch.setattr(router, "_call_openai", should_not_run)
    res2, mode2 = await router.generate_structured(
        tier=ModelTier.FAST,
        system_prompt="s",
        user_prompt="u",
        schema_cls=SampleOut,
        fallback_fn=lambda: SampleOut(summary="capped-fallback", score=80),
    )
    assert called is False
    assert mode2 == "RULE_BASED_FALLBACK"
    assert res2.summary == "capped-fallback"


def test_router_allows_custom_local_base_url_without_api_key():
    from app.risk_company.llm.router import _extract_json_text

    local_router = LLMRouter(
        provider="openai",
        openai_base_url="http://192.168.1.208:8095/v1",
        openai_api_key="",
    )
    assert local_router.is_live_configured() is True

    cloud_router = LLMRouter(
        provider="openai",
        openai_base_url="https://api.openai.com/v1",
        openai_api_key="",
    )
    assert cloud_router.is_live_configured() is False

    cleaned = _extract_json_text('<think>draft {bad}</think>\n```json\n{"summary": "ok", "score": 7}\n```')
    assert cleaned == '{"summary": "ok", "score": 7}'


@pytest.mark.asyncio
async def test_router_serializes_local_concurrency_across_for_run_clones(monkeypatch):
    import asyncio
    from app.risk_company.llm.router import _compact_json_schema

    compact = _compact_json_schema(SampleOut.model_json_schema())
    assert "title" not in compact
    assert "title" not in compact["properties"]["summary"]

    base_router = LLMRouter(
        provider="openai",
        openai_base_url="http://192.168.1.208:8095/v1",
        openai_api_key="",
    )
    assert base_router.max_concurrent_requests == 1

    cloud_router = LLMRouter(
        provider="openai",
        openai_base_url="https://api.openai.com/v1",
        openai_api_key="sk-test",
    )
    assert cloud_router.max_concurrent_requests == 4

    run_a = base_router.for_run()
    run_b = base_router.for_run()
    active = 0
    peak = 0

    async def slow_call(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return '{"summary": "ok", "score": 9}'

    monkeypatch.setattr(run_a, "_call_openai", slow_call)
    monkeypatch.setattr(run_b, "_call_openai", slow_call)

    res_a, res_b = await asyncio.gather(
        run_a.generate_structured(ModelTier.REASONING, "s", "u", SampleOut, lambda: SampleOut(summary="fb", score=0)),
        run_b.generate_structured(ModelTier.REASONING, "s", "u", SampleOut, lambda: SampleOut(summary="fb", score=0)),
    )
    assert peak == 1
    assert res_a[1] == "LIVE" and res_b[1] == "LIVE"


@pytest.mark.asyncio
async def test_router_parses_sse_stream_with_keepalive_and_error_chunk(monkeypatch):
    import httpx

    sse_body = (
        ": keep-alive\n\n"
        'data: {"choices":[{"delta":{"reasoning_content":"thinking..."}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"{\\"summary\\":\\"stream"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"-ok\\",\\"score\\":88}"}}]}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    orig_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: orig_async_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    router = LLMRouter(
        provider="openai",
        openai_base_url="http://192.168.1.208:8095/v1",
        openai_api_key="",
    )
    assert router.use_stream is True
    assert router.max_tokens >= 4096

    res, mode = await router.generate_structured(
        ModelTier.REASONING,
        "sys",
        "usr",
        SampleOut,
        lambda: SampleOut(summary="fb", score=0),
    )
    assert mode == "LIVE"
    assert res == SampleOut(summary="stream-ok", score=88)

    err_body = (
        ": keep-alive\n\n"
        'data: {"error":{"type":"structured_output_failed","message":"increase budget"}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=err_body)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: orig_async_client(transport=httpx.MockTransport(err_handler), **kwargs),
    )
    res_fb, mode_fb = await router.generate_structured(
        ModelTier.REASONING,
        "sys",
        "usr",
        SampleOut,
        lambda: SampleOut(summary="fb-err", score=1),
    )
    assert mode_fb == "RULE_BASED_FALLBACK"
    assert res_fb.summary == "fb-err"


@pytest.mark.asyncio
async def test_router_exponential_backoff_and_structured_telemetry(monkeypatch, caplog):
    import asyncio
    import logging
    import httpx
    from app.risk_company.llm.router import _classify_error_reason

    assert _classify_error_reason(httpx.ReadTimeout("slow")) == "READ_TIMEOUT"
    assert _classify_error_reason(RuntimeError("finish_reason=length")) == "LENGTH_TRUNCATED"

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    attempts = 0
    sse_with_usage = (
        'data: {"choices":[{"delta":{"content":"{\\"summary\\":\\"recovered\\",\\"score\\":99}"}}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":120,"completion_tokens":35,"total_tokens":155}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0.5"}, json={"error": "rate limit"})
        if attempts == 2:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_with_usage)

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: orig_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    caplog.set_level(logging.INFO, logger="app.risk_company.llm.router")
    router = LLMRouter(
        provider="openai",
        openai_base_url="http://192.168.1.208:8095/v1",
        openai_api_key="",
        max_retries=3,
    )
    res, mode = await router.generate_structured(
        ModelTier.REASONING,
        "sys",
        "usr",
        SampleOut,
        lambda: SampleOut(summary="fb", score=0),
    )
    assert mode == "LIVE"
    assert res == SampleOut(summary="recovered", score=99)
    assert attempts == 3
    assert len(sleeps) == 2
    assert sleeps[0] == 0.5  # respected Retry-After
    assert any("tier=REASONING" in r.message and "tokens=120/35/155" in r.message for r in caplog.records)
