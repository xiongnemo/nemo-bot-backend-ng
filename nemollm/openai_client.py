"""OpenAI-compatible client (also used for most relays/middle-layers)."""

from __future__ import annotations

import json
import logging
from typing import Any

import requests

from .base import BaseLLMClient, parse_model_and_effort
from .types import ChatMessage, LLMResponse, ToolCall, ToolDefinition

logger = logging.getLogger(__name__)


def _uses_max_completion_tokens(model_name: str) -> bool:
    """Return True for OpenAI reasoning/GPT-5+ models that require max_completion_tokens."""
    m = (model_name or "").strip().lower()
    return m.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))


def _supports_openai_prompt_cache_params(model_name: str) -> bool:
    """Return True for OpenAI GPT/reasoning models that accept prompt_cache_key / retention."""
    m = (model_name or "").strip().lower()
    return m.startswith(("gpt-4o", "gpt-4.1", "gpt-5", "gpt-6", "o1", "o3", "o4"))


def _log_openai_cache_usage(label: str, model_name: str, usage: dict[str, Any] | None) -> None:
    if not isinstance(usage, dict):
        return
    pt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    if pt <= 0:
        return
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    comp = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    pct = (cached / pt * 100.0) if pt > 0 else 0.0
    if cached > 0 or pt >= 1024:
        logger.info("[%s Cache] model=%s prompt=%d cached=%d (%.1f%%) out=%d", label, model_name, pt, cached, pct, comp)
    else:
        logger.debug("[%s Cache] model=%s prompt=%d cached=%d (%.1f%%) out=%d", label, model_name, pt, cached, pct, comp)


class OpenAIClient(BaseLLMClient):
    """Client for OpenAI and OpenAI-compatible endpoints."""

    def chat(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        system: str = "",
        tools: list[ToolDefinition] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        # 0. Parse model & thinking effort
        clean_model, effort = parse_model_and_effort(model)
        effort = kwargs.pop("reasoning_effort", kwargs.pop("thinking_effort", effort))
        explicit_stream = kwargs.pop("stream", None)
        cache_key = kwargs.pop("cache_key", None) or kwargs.pop("prompt_cache_key", None)
        cache_retention = kwargs.pop("cache_retention", None) or kwargs.pop("prompt_cache_retention", None)

        # 1. Build messages array (system goes first if present)
        wire_messages: list[dict[str, Any]] = []
        if system:
            wire_messages.append({"role": "system", "content": system})

        for msg in messages:
            wire_messages.append(self._to_wire_message(msg))

        # 2. Build payload
        payload: dict[str, Any] = {
            "model": clean_model,
            "messages": wire_messages,
        }

        # Thinking / reasoning_effort configuration
        is_glm = "glm" in clean_model.lower() or "zhipu" in clean_model.lower()
        if effort:
            effort_str = str(effort).lower()
            if effort_str in ("none", "off", "disabled"):
                if is_glm:
                    payload["thinking"] = {"type": "disabled"}
            else:
                payload["reasoning_effort"] = effort_str
                if is_glm:
                    payload["thinking"] = {"type": "enabled"}
        elif is_glm:
            payload["thinking"] = {"type": "enabled"}
            if "glm-5" in clean_model.lower():
                payload["reasoning_effort"] = "high"
        
        final_temp = temperature if temperature is not None else self.default_temperature
        if final_temp is not None:
            payload["temperature"] = final_temp
        if kwargs.get("response_format") == "json":
            payload["response_format"] = {"type": "json_object"}
            
        kwargs.pop("response_format", None)
        if max_tokens is not None:
            if _uses_max_completion_tokens(clean_model):
                payload["max_completion_tokens"] = max_tokens
            else:
                payload["max_tokens"] = max_tokens

        if tools:
            payload["tools"] = [t.to_openai_tool() for t in tools]
            # If we pass tools, tell the model it can auto-select
            payload["tool_choice"] = "auto"

        if _supports_openai_prompt_cache_params(clean_model):
            if cache_key:
                payload["prompt_cache_key"] = str(cache_key)[:64]
            if cache_retention:
                payload["prompt_cache_retention"] = str(cache_retention)

        is_stream = self.default_stream if explicit_stream is None else bool(explicit_stream)
        if is_stream:
            payload["stream"] = True
            payload.setdefault("stream_options", {"include_usage": True})
        elif explicit_stream is not None:
            payload["stream"] = False

        payload.update(kwargs)

        # 3. Execute request
        base = self.base_url.rstrip("/")
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        req_timeout = self._request_timeout()

        logger.debug("POST %s (model=%s, tools=%d, stream=%s)", url, clean_model, len(tools or []), is_stream)
        resp = requests.post(url, json=payload, headers=headers, timeout=req_timeout, stream=is_stream)

        # Handle models/relays that reject temperature, prompt_cache_*, or stream_options
        if resp.status_code == 400:
            err_low = resp.text.lower()
            retried_changes = False
            if "temperature" in err_low and "temperature" in payload:
                logger.warning("Temperature is unsupported for model %s (OpenAI), retrying without temperature.", clean_model)
                payload.pop("temperature", None)
                retried_changes = True
            if ("prompt_cache_key" in err_low or "prompt_cache_retention" in err_low) and (
                "prompt_cache_key" in payload or "prompt_cache_retention" in payload
            ):
                logger.warning("prompt_cache_* params unsupported for model %s, retrying without them.", clean_model)
                payload.pop("prompt_cache_key", None)
                payload.pop("prompt_cache_retention", None)
                retried_changes = True
            if "stream_options" in err_low and "stream_options" in payload:
                logger.warning("stream_options unsupported for model %s, retrying without stream_options.", clean_model)
                payload.pop("stream_options", None)
                retried_changes = True
            if "max_completion_tokens" in err_low and "max_tokens" in payload:
                logger.warning("max_tokens unsupported for model %s, retrying with max_completion_tokens.", clean_model)
                payload["max_completion_tokens"] = payload.pop("max_tokens")
                retried_changes = True
            if retried_changes:
                resp.close()
                resp = requests.post(url, json=payload, headers=headers, timeout=req_timeout, stream=is_stream)

        if resp.status_code != 200:
            err_preview = resp.text[:500]
            logger.error("OpenAI API error: %d %s", resp.status_code, err_preview)
            resp.close()
            resp.raise_for_status()

        if is_stream and not self._is_json_response(resp):
            result = self._consume_stream(resp)
        else:
            result = self._consume_json(resp)

        _log_openai_cache_usage("OpenAI", clean_model, result.usage)
        return result

    # ------------------------------------------------------------------
    # Response Parsing (Non-Streaming & SSE Streaming)
    # ------------------------------------------------------------------

    def _consume_json(self, resp: requests.Response) -> LLMResponse:
        try:
            data = resp.json()
        finally:
            resp.close()

        choice = (data.get("choices") or [{}])[0]
        msg_out = choice.get("message", {})
        reasoning = msg_out.get("reasoning_content") or msg_out.get("reasoning")

        return LLMResponse(
            text=msg_out.get("content") or "",
            tool_calls=self._parse_tool_calls(msg_out.get("tool_calls")),
            usage=data.get("usage"),
            finish_reason=choice.get("finish_reason") or "",
            thinking=reasoning if reasoning else None,
            raw=data,
        )

    def _consume_stream(self, resp: requests.Response) -> LLMResponse:
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        acc_tool_calls: dict[int, dict[str, Any]] = {}
        fallback_tool_calls: list[dict[str, Any]] = []
        usage_data: dict[str, Any] | None = None
        finish_reason = ""

        try:
            for raw_line in resp.iter_lines():
                if not raw_line:
                    continue
                line_str = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
                if not line_str.startswith("data:"):
                    continue
                data_str = line_str[5:].strip()
                if not data_str:
                    continue
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                if not isinstance(chunk, dict):
                    continue
                if "error" in chunk and chunk["error"]:
                    raise RuntimeError(f"OpenAI stream error: {chunk['error']}")

                if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                    usage_data = chunk["usage"]

                choices = chunk.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                choice = choices[0]
                if not isinstance(choice, dict):
                    continue

                delta = choice.get("delta")
                if isinstance(delta, dict):
                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        text_parts.append(content)
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(reasoning, str) and reasoning:
                        thinking_parts.append(reasoning)

                    tc_deltas = delta.get("tool_calls")
                    if isinstance(tc_deltas, list):
                        for tc in tc_deltas:
                            if not isinstance(tc, dict):
                                continue
                            raw_idx = tc.get("index")
                            idx = raw_idx if isinstance(raw_idx, int) else len(acc_tool_calls)
                            entry = acc_tool_calls.setdefault(
                                idx,
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if tc.get("id"):
                                entry["id"] = str(tc["id"])
                            if tc.get("type"):
                                entry["type"] = str(tc["type"])
                            func = tc.get("function")
                            if isinstance(func, dict):
                                if func.get("name"):
                                    entry["function"]["name"] += str(func["name"])
                                if func.get("arguments"):
                                    entry["function"]["arguments"] += str(func["arguments"])
                elif isinstance(choice.get("message"), dict):
                    msg_out = choice["message"]
                    if isinstance(msg_out.get("content"), str) and msg_out["content"]:
                        text_parts.append(msg_out["content"])
                    reasoning = msg_out.get("reasoning_content") or msg_out.get("reasoning")
                    if isinstance(reasoning, str) and reasoning:
                        thinking_parts.append(reasoning)
                    if isinstance(msg_out.get("tool_calls"), list):
                        fallback_tool_calls.extend(msg_out["tool_calls"])

                fr = choice.get("finish_reason")
                if fr:
                    finish_reason = str(fr)
        finally:
            resp.close()

        wire_tool_calls = (
            [acc_tool_calls[k] for k in sorted(acc_tool_calls.keys())]
            if acc_tool_calls
            else fallback_tool_calls
        )
        parsed_calls = self._parse_tool_calls(wire_tool_calls)
        if parsed_calls and not finish_reason:
            finish_reason = "tool_calls"

        thinking_str = "".join(thinking_parts)
        return LLMResponse(
            text="".join(text_parts),
            tool_calls=parsed_calls,
            usage=usage_data,
            finish_reason=finish_reason,
            thinking=thinking_str if thinking_str else None,
            raw={"stream_consumed": True, "usage": usage_data, "finish_reason": finish_reason},
        )

    # ------------------------------------------------------------------
    # Internal Translation Helpers
    # ------------------------------------------------------------------

    def _get_safe_id(self, original_id: str) -> str:
        if not original_id:
            return "call_000000000000000000000000"
        if original_id.startswith("call_") and len(original_id) == 29 and original_id[5:].isalnum():
            return original_id
        import hashlib
        h = hashlib.md5(original_id.encode()).hexdigest()[:24]
        return f"call_{h}"

    def _to_wire_message(self, msg: ChatMessage) -> dict[str, Any]:
        """Convert a unified ChatMessage to OpenAI format."""
        m: dict[str, Any] = {"role": msg.role, "content": msg.content}
        if msg.name:
            m["name"] = msg.name
        if msg.tool_call_id:
            m["tool_call_id"] = self._get_safe_id(msg.tool_call_id)

        if msg.tool_calls:
            m["tool_calls"] = [
                {
                    "id": self._get_safe_id(tc.id),
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                    },
                }
                for tc in msg.tool_calls
            ]
        return m

    def _parse_tool_calls(self, wire_tool_calls: list[dict] | None) -> list[ToolCall] | None:
        """Parse OpenAI tool_calls into unified ToolCall objects."""
        if not wire_tool_calls:
            return None
        result = []
        for wtc in wire_tool_calls:
            if wtc.get("type") != "function":
                continue
            func = wtc.get("function", {})
            try:
                args = json.loads(func.get("arguments", "{}"))
            except json.JSONDecodeError:
                args = {}  # fallback if model returned bad JSON
            result.append(ToolCall(
                id=wtc.get("id", ""),
                name=func.get("name", ""),
                arguments=args,
            ))
        return result
