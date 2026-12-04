"""Tiered LLM router supporting OpenAI-compatible API, Gemini, and offline rule fallback."""
import asyncio
import json
import logging
import re
from enum import Enum
from typing import Callable, Optional, Tuple, Type, TypeVar

import httpx
from pydantic import BaseModel

from app.core.config import settings

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class ModelTier(str, Enum):
    """Model cost/capability routing tiers."""

    FAST = "FAST"
    REASONING = "REASONING"


def _extract_json_text(raw: str) -> str:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        return fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


class LLMRouter:
    """Routes structured LLM calls with per-run call caps, timeouts, and offline fallback."""

    def __init__(
        self,
        provider: Optional[str] = None,
        openai_api_key: Optional[str] = None,
        openai_base_url: Optional[str] = None,
        gemini_api_key: Optional[str] = None,
        fast_model: Optional[str] = None,
        reasoning_model: Optional[str] = None,
        max_calls_per_run: int = 14,
        timeout_seconds: Optional[float] = None,
    ):
        self.provider = (settings.llm_provider if provider is None else provider).lower()
        self.openai_api_key = settings.openai_api_key if openai_api_key is None else openai_api_key
        self.openai_base_url = (settings.openai_base_url if openai_base_url is None else openai_base_url).rstrip("/")
        self.gemini_api_key = settings.gemini_api_key if gemini_api_key is None else gemini_api_key
        self.fast_model = settings.fast_model if fast_model is None else fast_model
        self.reasoning_model = settings.reasoning_model if reasoning_model is None else reasoning_model
        self.max_calls_per_run = max_calls_per_run
        self.timeout_seconds = settings.llm_timeout_seconds if timeout_seconds is None else timeout_seconds
        self.calls_used = 0
        self._lock = asyncio.Lock()

    def for_run(self) -> "LLMRouter":
        """Create an isolated per-run router sharing credentials but with a fresh call counter."""
        return LLMRouter(
            provider=self.provider,
            openai_api_key=self.openai_api_key,
            openai_base_url=self.openai_base_url,
            gemini_api_key=self.gemini_api_key,
            fast_model=self.fast_model,
            reasoning_model=self.reasoning_model,
            max_calls_per_run=self.max_calls_per_run,
            timeout_seconds=self.timeout_seconds,
        )

    def is_live_configured(self) -> bool:
        if self.provider == "openai" and bool(self.openai_api_key):
            return True
        if self.provider == "gemini" and bool(self.gemini_api_key):
            return True
        return False

    def _model_for_tier(self, tier: ModelTier) -> str:
        return self.fast_model if tier == ModelTier.FAST else self.reasoning_model

    async def _call_openai(self, model: str, system_prompt: str, user_prompt: str) -> str:
        headers = {
            "Authorization": f"Bearer {self.openai_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.post(f"{self.openai_base_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]

    async def _call_gemini(self, model: str, system_prompt: str, user_prompt: str) -> str:
        import google.generativeai as genai

        genai.configure(api_key=self.gemini_api_key)
        gmodel = genai.GenerativeModel(
            model_name=model,
            system_instruction=system_prompt,
            generation_config={"response_mime_type": "application/json", "temperature": 0.1},
        )
        res = await asyncio.wait_for(
            asyncio.to_thread(gmodel.generate_content, user_prompt),
            timeout=self.timeout_seconds,
        )
        return res.text

    async def generate_structured(
        self,
        tier: ModelTier,
        system_prompt: str,
        user_prompt: str,
        schema_cls: Type[T],
        fallback_fn: Callable[[], T],
    ) -> Tuple[T, str]:
        """Execute structured JSON generation with single parse retry and safe deterministic fallback."""
        if not self.is_live_configured():
            return fallback_fn(), "RULE_BASED_FALLBACK"

        async with self._lock:
            if self.calls_used >= self.max_calls_per_run:
                logger.warning("LLM call cap (%d) reached; falling back to deterministic rules", self.max_calls_per_run)
                return fallback_fn(), "RULE_BASED_FALLBACK"
            self.calls_used += 1

        model = self._model_for_tier(tier)
        schema_hint = json.dumps(schema_cls.model_json_schema(), ensure_ascii=False)
        full_system = f"{system_prompt}\n必须严格输出符合以下 JSON Schema 的纯 JSON：\n{schema_hint}"

        for attempt in range(2):
            try:
                if self.provider == "openai":
                    raw = await self._call_openai(model, full_system, user_prompt)
                elif self.provider == "gemini":
                    raw = await self._call_gemini(model, full_system, user_prompt)
                else:
                    return fallback_fn(), "RULE_BASED_FALLBACK"

                cleaned = _extract_json_text(raw)
                parsed = schema_cls.model_validate_json(cleaned)
                return parsed, "LIVE"
            except Exception as exc:
                logger.warning("LLM call failed (attempt %d, provider=%s): %s", attempt + 1, self.provider, exc)
                if attempt == 0 and self.calls_used < self.max_calls_per_run:
                    async with self._lock:
                        if self.calls_used >= self.max_calls_per_run:
                            break
                        self.calls_used += 1
                    continue
                break

        return fallback_fn(), "RULE_BASED_FALLBACK"
