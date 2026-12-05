"""Tiered LLM router supporting OpenAI-compatible SSE/JSON API, Gemini, backoff retries, and deterministic fallback."""
import asyncio
import json
import logging
import os
import random
import re
import time
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple, Type, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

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


def _classify_error_reason(exc: Exception) -> str:
    """Map runtime exceptions into compact, searchable fallback reason codes."""
    if isinstance(exc, httpx.ReadTimeout) or isinstance(exc, TimeoutError):
        return "READ_TIMEOUT"
    if isinstance(exc, httpx.ConnectTimeout):
        return "CONNECT_TIMEOUT"
    if isinstance(exc, httpx.ConnectError):
        return "CONNECT_ERROR"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP_{exc.response.status_code}"
    if isinstance(exc, ValidationError):
        return "SCHEMA_VALIDATION_ERROR"
    msg = str(exc).lower()
    if "finish_reason=length" in msg or "structured_output_failed" in msg:
        return "LENGTH_TRUNCATED"
    if "stream error" in msg:
        return "STREAM_ERROR"
    return type(exc).__name__.upper()


def _is_retryable_exception(exc: Exception) -> bool:
    """Return True if an error warrants exponential backoff retry."""
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError, TimeoutError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code == 429 or code >= 500
    # Schema/parse/length retries are allowed on initial attempt too
    return True


def _compute_backoff_delay(exc: Exception, retry_index: int) -> float:
    """Compute retry delay respecting Retry-After on 429 or exponential backoff + jitter."""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        ra = exc.response.headers.get("Retry-After")
        if ra:
            try:
                return max(0.1, min(float(ra), 30.0))
            except ValueError:
                pass
    base = min(8.0, 0.8 * (2**retry_index))
    return round(base + random.uniform(0.05, 0.35), 2)


def _format_usage(usage: Optional[Dict[str, Any]]) -> str:
    if not isinstance(usage, dict) or not usage:
        return "-/-/-"
    p = usage.get("prompt_tokens", "-")
    c = usage.get("completion_tokens", "-")
    t = usage.get("total_tokens", "-")
    return f"{p}/{c}/{t}"


class LLMRouter:
    """Routes structured LLM calls with per-run call caps, concurrency control, backoff retries, and offline fallback."""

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
        max_retries: Optional[int] = None,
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

        self.max_retries = max(1, max_retries if max_retries is not None else int(os.getenv("LLM_MAX_RETRIES", "3") or 3))
        self.calls_used = 0
        self._lock = asyncio.Lock()
        self._semaphore = _shared_semaphore or asyncio.Semaphore(self.max_concurrent_requests)
        self._last_usage: Optional[Dict[str, Any]] = None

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
            max_retries=self.max_retries,
            _shared_semaphore=self._semaphore,
        )

    def for_provider(self, provider_override: Optional[str]) -> "LLMRouter":
        """Return a router pinned to an alternate configured provider sharing the concurrency semaphore."""
        if not provider_override or not provider_override.strip():
            return self
        norm = provider_override.strip().lower()
        if norm == self.provider:
            return self
        return LLMRouter(
            provider=norm,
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
            max_retries=self.max_retries,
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
        self._last_usage = None
        headers = {"Content-Type": "application/json"}
        if self.openai_api_key:
            headers["Authorization"] = f"Bearer {self.openai_api_key}"
        payload: Dict[str, Any] = {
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
                self._last_usage = data.get("usage")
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
                    self._last_usage = data.get("usage")
                    return data["choices"][0]["message"]["content"]

                parts = []
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    chunk = json.loads(data_str)
                    if chunk.get("usage"):
                        self._last_usage = chunk.get("usage")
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
        """Execute structured JSON generation with backoff retries and structured fallback diagnostics."""
        if not self.is_live_configured():
            logger.debug("LLM skipped (tier=%s, fallback_reason=NO_CONFIG)", tier.value)
            return fallback_fn(), "RULE_BASED_FALLBACK"

        async with self._lock:
            if self.calls_used >= self.max_calls_per_run:
                logger.warning(
                    "LLM fallback triggered (tier=%s, cap=%d, fallback_reason=CALL_CAP_REACHED)",
                    tier.value,
                    self.max_calls_per_run,
                )
                return fallback_fn(), "RULE_BASED_FALLBACK"
            self.calls_used += 1

        model = self._model_for_tier(tier)
        schema_hint = json.dumps(
            _compact_json_schema(schema_cls.model_json_schema()),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        full_system = f"{system_prompt}\n请保持思考简明扼要，并严格输出符合以下 JSON Schema 的纯 JSON：\n{schema_hint}"

        last_reason = "UNKNOWN"
        for attempt in range(self.max_retries):
            try:
                self._last_usage = None
                async with self._semaphore:
                    t0 = time.monotonic()
                    if self.provider == "openai":
                        raw = await self._call_openai(model, full_system, user_prompt)
                    elif self.provider == "gemini":
                        raw = await self._call_gemini(model, full_system, user_prompt)
                    else:
                        return fallback_fn(), "RULE_BASED_FALLBACK"
                    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)

                cleaned = _extract_json_text(raw)
                parsed = schema_cls.model_validate_json(cleaned)
                logger.info(
                    "LLM call completed (tier=%s, provider=%s, model=%s, attempt=%d, elapsed_ms=%.1f, tokens=%s)",
                    tier.value,
                    self.provider,
                    model,
                    attempt + 1,
                    elapsed_ms,
                    _format_usage(self._last_usage),
                )
                return parsed, "LIVE"
            except Exception as exc:
                last_reason = _classify_error_reason(exc)
                logger.warning(
                    "LLM call failed (tier=%s, attempt=%d/%d, provider=%s, model=%s, reason=%s): %r",
                    tier.value,
                    attempt + 1,
                    self.max_retries,
                    self.provider,
                    model,
                    last_reason,
                    exc,
                )
                if attempt + 1 >= self.max_retries or not _is_retryable_exception(exc):
                    break
                async with self._lock:
                    if self.calls_used >= self.max_calls_per_run:
                        last_reason = "CALL_CAP_REACHED"
                        break
                    self.calls_used += 1
                delay = _compute_backoff_delay(exc, attempt)
                await asyncio.sleep(delay)

        logger.warning(
            "LLM exhausted retries; falling back to rules (tier=%s, provider=%s, model=%s, fallback_reason=%s)",
            tier.value,
            self.provider,
            model,
            last_reason,
        )
        return fallback_fn(), "RULE_BASED_FALLBACK"

    async def _call_openai_messages(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools_payload: Optional[List[Dict[str, Any]]] = None,
        response_json: bool = False,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """Call OpenAI-compatible /chat/completions supporting full native tools in both SSE and JSON modes."""
        self._last_usage = None
        headers = {"Content-Type": "application/json"}
        if self.openai_api_key:
            headers["Authorization"] = f"Bearer {self.openai_api_key}"

        payload: Dict[str, Any] = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": self.max_tokens,
            "messages": messages,
        }
        if tools_payload:
            payload["tools"] = tools_payload
            payload["tool_choice"] = "auto"
        elif response_json:
            payload["response_format"] = {"type": "json_object"}
        if self.use_stream:
            payload["stream"] = True

        timeout = httpx.Timeout(self.timeout_seconds, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            if not self.use_stream:
                resp = await client.post(f"{self.openai_base_url}/chat/completions", headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                self._last_usage = data.get("usage")
                msg = data["choices"][0]["message"]
                return (msg.get("content") or ""), (msg.get("tool_calls") or [])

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
                    self._last_usage = data.get("usage")
                    msg = data["choices"][0]["message"]
                    return (msg.get("content") or ""), (msg.get("tool_calls") or [])

                content_parts: List[str] = []
                tc_acc: Dict[int, Dict[str, Any]] = {}
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    chunk = json.loads(data_str)
                    if chunk.get("usage"):
                        self._last_usage = chunk.get("usage")
                    if "error" in chunk:
                        raise RuntimeError(f"LLM stream error: {chunk['error']}")
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or choices[0].get("message") or {}
                    piece = delta.get("content")
                    if piece:
                        content_parts.append(piece)
                    for tc_delta in delta.get("tool_calls") or []:
                        idx = int(tc_delta.get("index", 0))
                        slot = tc_acc.setdefault(
                            idx,
                            {
                                "id": f"call_{idx}",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        if tc_delta.get("id"):
                            slot["id"] = tc_delta["id"]
                        if tc_delta.get("type"):
                            slot["type"] = tc_delta["type"]
                        fn_delta = tc_delta.get("function") or {}
                        if fn_delta.get("name"):
                            slot["function"]["name"] += fn_delta["name"]
                        if fn_delta.get("arguments"):
                            slot["function"]["arguments"] += fn_delta["arguments"]

                ordered_calls = [tc_acc[k] for k in sorted(tc_acc.keys())]
                content_str = "".join(content_parts).strip()
                if not content_str and not ordered_calls:
                    raise ValueError("LLM stream returned empty content and no tool_calls")
                return content_str, ordered_calls

    async def generate_with_tools(
        self,
        tier: ModelTier,
        system_prompt: str,
        user_prompt: str,
        schema_cls: Type[T],
        tools: List[Any],
        fallback_fn: Callable[[], T],
        max_tool_rounds: int = 2,
        state: Optional[Dict[str, Any]] = None,
    ) -> Tuple[T, str, List[Dict[str, Any]]]:
        """Run controlled read-only tool-calling loop followed by strict JSON Schema verification."""
        if not self.is_live_configured():
            return fallback_fn(), "RULE_BASED_FALLBACK", []
        if not tools or max_tool_rounds <= 0 or self.provider != "openai":
            parsed, mode = await self.generate_structured(
                tier=tier,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_cls=schema_cls,
                fallback_fn=fallback_fn,
            )
            return parsed, mode, []

        model = self._model_for_tier(tier)
        tool_map = {t.name: t for t in tools}
        tools_payload = [t.to_openai_schema() for t in tools]
        schema_hint = json.dumps(
            _compact_json_schema(schema_cls.model_json_schema()),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        full_system = (
            f"{system_prompt}\n你可以优先按需调用只读工具补充客观证据；完成工具检索或无需工具时，"
            f"请严格输出符合以下 JSON Schema 的纯 JSON（所有 evidence_refs 仅填纯 ID 字符串，勿附带 '=数值'）：\n{schema_hint}"
        )
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": full_system},
            {"role": "user", "content": user_prompt},
        ]
        collected_evidences: List[Dict[str, Any]] = []
        run_state = state or {}

        for round_idx in range(max_tool_rounds + 1):
            use_tools = round_idx < max_tool_rounds
            async with self._lock:
                if self.calls_used >= self.max_calls_per_run:
                    logger.warning(
                        "LLM tool loop budget reached (tier=%s, cap=%d, round=%d)",
                        tier.value,
                        self.max_calls_per_run,
                        round_idx,
                    )
                    return fallback_fn(), "RULE_BASED_FALLBACK", collected_evidences
                self.calls_used += 1

            raw_content = ""
            tool_calls: List[Dict[str, Any]] = []
            call_ok = False
            last_reason = "UNKNOWN"
            for attempt in range(self.max_retries):
                try:
                    t0 = time.monotonic()
                    async with self._semaphore:
                        raw_content, tool_calls = await self._call_openai_messages(
                            model=model,
                            messages=messages,
                            tools_payload=tools_payload if use_tools else None,
                            response_json=not use_tools,
                        )
                    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    logger.info(
                        "LLM tool-loop turn completed (tier=%s, round=%d, tool_calls=%d, elapsed_ms=%.1f, tokens=%s)",
                        tier.value,
                        round_idx,
                        len(tool_calls),
                        elapsed_ms,
                        _format_usage(self._last_usage),
                    )
                    call_ok = True
                    break
                except Exception as exc:
                    last_reason = _classify_error_reason(exc)
                    logger.warning(
                        "LLM tool-loop turn failed (tier=%s, round=%d, attempt=%d/%d, reason=%s): %r",
                        tier.value,
                        round_idx,
                        attempt + 1,
                        self.max_retries,
                        last_reason,
                        exc,
                    )
                    if attempt + 1 >= self.max_retries or not _is_retryable_exception(exc):
                        break
                    await asyncio.sleep(_compute_backoff_delay(exc, attempt))

            if not call_ok:
                return fallback_fn(), "RULE_BASED_FALLBACK", collected_evidences

            if use_tools and tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": raw_content or None,
                        "tool_calls": tool_calls,
                    }
                )
                for tc in tool_calls:
                    tc_id = tc.get("id") or "call_0"
                    fn_obj = tc.get("function") or {}
                    tc_name = str(fn_obj.get("name") or "").strip()
                    raw_args_str = str(fn_obj.get("arguments") or "{}")
                    tool = tool_map.get(tc_name)
                    if tool is None:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "name": tc_name,
                                "content": json.dumps({"error": f"工具 '{tc_name}' 不在当前工位白名单中"}, ensure_ascii=False),
                            }
                        )
                        continue
                    try:
                        parsed_args = json.loads(raw_args_str) if raw_args_str.strip() else {}
                        ev = await tool.execute_with_cache(parsed_args, run_state)
                        collected_evidences.append(ev.model_dump(mode="json"))
                        tool_msg = {
                            "doc_id": ev.doc_id,
                            "tool_name": ev.tool_name,
                            "summary": ev.summary,
                            "metrics": ev.metrics,
                            "cite_metric_keys": [f"{ev.doc_id}.{k}" for k in ev.metrics],
                        }
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "name": tc_name,
                                "content": json.dumps(tool_msg, ensure_ascii=False),
                            }
                        )
                    except Exception as tool_exc:
                        logger.warning("ReadOnlyTool '%s' failed cleanly: %r", tc_name, tool_exc)
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "name": tc_name,
                                "content": json.dumps({"error": f"{type(tool_exc).__name__}: {tool_exc}"}, ensure_ascii=False),
                            }
                        )
                continue

            # No tool calls on this turn (or final non-tool turn) -> parse structured JSON
            try:
                cleaned = _extract_json_text(raw_content)
                parsed = schema_cls.model_validate_json(cleaned)
                return parsed, "LIVE", collected_evidences
            except Exception as parse_exc:
                if use_tools:
                    # Model wrote prose before final structured prompt; continue to final JSON-enforced turn
                    messages.append({"role": "assistant", "content": raw_content})
                    messages.append({"role": "user", "content": "请立即按要求输出严格的纯 JSON 结果（禁止额外文本）。"})
                    continue
                logger.warning("LLM tool-loop final JSON parse failed: %r", parse_exc)
                return fallback_fn(), "RULE_BASED_FALLBACK", collected_evidences

        return fallback_fn(), "RULE_BASED_FALLBACK", collected_evidences
