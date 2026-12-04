"""Tiered LLM router supporting OpenAI-compatible API, Gemini, and offline rule fallback."""
import asyncio
import json
import logging
import os
import re
import time
from enum import Enum
from typing import Any, Callable, Optional, Tuple, Type, TypeVar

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
    text = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.IGNORECASE).strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        return fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


def _compact_json_schema(node: Any) -> Any:
    """Recursively strip verbose 'title' keys from JSON schemas to reduce prompt tokens."""
    if isinstance(node, dict):
        return {k: _compact_json_schema(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_compact_json_schema(item) for item in node]
    return node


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
        max_concurrent_requests: Optional[int] = None,
        max_tokens: Optional[int] = None,
        use_stream: Optional[bool] = None,
        _shared_semaphore: Optional[asyncio.Semaphore] = None,
    ):
        self.provider = (settings.llm_provider if provider is None else provider).lower()
        self.openai_api_key = settings.openai_api_key if openai_api_key is None else openai_api_key
        self.openai_base_url = (settings.openai_base_url if openai_base_url is None else openai_base_url).rstrip("/")
        self.gemini_api_key = settings.gemini_api_key if gemini_api_key is None else gemini_api_key
        self.fast_model = settings.fast_model if fast_model is None else fast_model
        self.reasoning_model = settings.reasoning_model if reasoning_model is None else reasoning_model
        self.max_calls_per_run = max_calls_per_run
        self.timeout_seconds = settings.llm_timeout_seconds if timeout_seconds is None else timeout_seconds

        env_conc = int(os.getenv("LLM_MAX_CONCURRENCY", "0") or 0)
        is_custom_openai = self.provider == "openai" and self.openai_base_url != "https://api.openai.com/v1"
        resolved_conc = max_concurrent_requests if max_concurrent_requests is not None else (env_conc if env_conc > 0 else (1 if is_custom_openai else 4))
        self.max_concurrent_requests = max(1, resolved_conc)
        self.max_tokens = max_tokens if max_tokens is not None else int(os.getenv("LLM_MAX_TOKENS", "8192") or 8192)
        env_stream = os.getenv("LLM_STREAM", "").strip().lower()
        if use_stream is not None:
            self.use_stream = use_stream
        elif env_stream in ("1", "true", "yes"):
            self.use_stream = True
        elif env_stream in ("0", "false", "no"):
            self.use_stream = False
        else:
            self.use_stream = is_custom_openai

        self.calls_used = 0
        self._lock = asyncio.Lock()
        self._semaphore = _shared_semaphore or asyncio.Semaphore(self.max_concurrent_requests)

    def for_run(self) -> "LLMRouter":
        """Create an isolated per-run router sharing credentials and concurrency limiter with a fresh call counter."""
        return LLMRouter(
            provider=self.provider,
            openai_api_key=self.openai_api_key,
            openai_base_url=self.openai_base_url,
            gemini_api_key=self.gemini_api_key,
            fast_model=self.fast_model,
            reasoning_model=self.reasoning_model,
            max_calls_per_run=self.max_calls_per_run,
            timeout_seconds=self.timeout_seconds,
            max_concurrent_requests=self.max_concurrent_requests,
            max_tokens=self.max_tokens,
            use_stream=self.use_stream,
            _shared_semaphore=self._semaphore,
        )

    def is_live_configured(self) -> bool:
        if self.provider == "openai":
            if bool(self.openai_api_key):
                return True
            return self.openai_base_url.startswith(("http://", "https://")) and self.openai_base_url != "https://api.openai.com/v1"
        if self.provider == "gemini" and bool(self.gemini_api_key):
            return True
        return False

    def _model_for_tier(self, tier: ModelTier) -> str:
        return self.fast_model if tier == ModelTier.FAST else self.reasoning_model

    async def _call_openai(self, model: str, system_prompt: str, user_prompt: str) -> str:
        headers = {"Content-Type": "application/json"}
        if self.openai_api_key:
            headers["Authorization"] = f"Bearer {self.openai_api_key}"
        payload = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": self.max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.use_stream:
            payload["stream"] = True

        timeout = httpx.Timeout(self.timeout_seconds, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            if not self.use_stream:
                resp = await client.post(f"{self.openai_base_url}/chat/completions", headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                return data["choices"][0]["message"]["content"]

            async with client.stream(
                "POST",
                f"{self.openai_base_url}/chat/completions",
                headers=headers,
                json=payload,
            ) as resp:
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" not in ctype:
                    raw_body = await resp.aread()
                    data = json.loads(raw_body.decode("utf-8"))
                    return data["choices"][0]["message"]["content"]

                parts = []
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    chunk = json.loads(data_str)
                    if "error" in chunk:
                        raise RuntimeError(f"LLM stream error: {chunk['error']}")
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or choices[0].get("message") or {}
                    piece = delta.get("content")
                    if piece:
                        parts.append(piece)
                content = "".join(parts).strip()
                if not content:
                    raise ValueError("LLM stream returned empty content")
                return content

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
        schema_hint = json.dumps(
            _compact_json_schema(schema_cls.model_json_schema()),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        full_system = f"{system_prompt}\n请保持思考简明扼要，并严格输出符合以下 JSON Schema 的纯 JSON：\n{schema_hint}"

        for attempt in range(2):
            try:
                async with self._semaphore:
                    t0 = time.monotonic()
                    if self.provider == "openai":
                        raw = await self._call_openai(model, full_system, user_prompt)
                    elif self.provider == "gemini":
                        raw = await self._call_gemini(model, full_system, user_prompt)
                    else:
                        return fallback_fn(), "RULE_BASED_FALLBACK"
                    elapsed = time.monotonic() - t0

                cleaned = _extract_json_text(raw)
                parsed = schema_cls.model_validate_json(cleaned)
                logger.info(
                    "LLM call completed (provider=%s, model=%s, elapsed=%.2fs)",
                    self.provider,
                    model,
                    elapsed,
                )
                return parsed, "LIVE"
            except Exception as exc:
                logger.warning(
                    "LLM call failed (attempt %d, provider=%s, model=%s): %s: %r",
                    attempt + 1,
                    self.provider,
                    model,
                    type(exc).__name__,
                    exc,
                )
                if attempt == 0 and self.calls_used < self.max_calls_per_run:
                    async with self._lock:
                        if self.calls_used >= self.max_calls_per_run:
                            break
                        self.calls_used += 1
                    continue
                break

        return fallback_fn(), "RULE_BASED_FALLBACK"
