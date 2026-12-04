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
