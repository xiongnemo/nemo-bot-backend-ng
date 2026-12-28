"""Gemini Native API client (streamGenerateContent / generateContent)."""

from __future__ import annotations

import json
import logging
from typing import Any

import requests

from .base import BaseLLMClient, map_effort_to_gemini_budget, parse_model_and_effort
from .types import ChatMessage, LLMResponse, ToolCall, ToolDefinition

logger = logging.getLogger(__name__)


class GeminiClient(BaseLLMClient):
    """Client for Google Gemini API."""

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
        # Pop provider-specific prompt cache hints cleanly so fallback calls don't fail
        kwargs.pop("cache_key", None)
        kwargs.pop("cache_retention", None)
        kwargs.pop("prompt_cache_key", None)
        kwargs.pop("prompt_cache_retention", None)
        kwargs.pop("enable_prompt_cache", None)

        # 1. Translate messages
        contents: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "tool":
                is_coalesced = False
                if contents and contents[-1]["role"] == "user":
                    if any("functionResponse" in p for p in contents[-1]["parts"]):
                        contents[-1]["parts"].append({
                            "functionResponse": {
                                "name": msg.name or "unknown",
                                "response": {"result": str(msg.content)},
                            }
                        })
                        is_coalesced = True
                
                if not is_coalesced:
                    contents.append({
                        "role": "user",
                        "parts": [{
                            "functionResponse": {
                                "name": msg.name or "unknown",
                                "response": {"result": str(msg.content)},
                            }
                        }]
                    })
            else:
                contents.append(self._to_gemini_content(msg))

        # 2. Build payload
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {},
        }
        
        final_temp = temperature if temperature is not None else self.default_temperature
        if final_temp is not None:
            payload["generationConfig"]["temperature"] = final_temp
        if kwargs.get("response_format") == "json":
            payload["generationConfig"]["responseMimeType"] = "application/json"
        
        # Remove response_format from kwargs before updating payload
        kwargs.pop("response_format", None)
        if max_tokens:
            payload["generationConfig"]["maxOutputTokens"] = max_tokens
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}

        if effort:
            effort_str = str(effort).lower()
            if effort_str in ("none", "off", "disabled"):
                payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
            else:
                budget = map_effort_to_gemini_budget(effort_str)
                payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": budget}

        if tools:
            # Gemini nests function declarations
            payload["tools"] = [{"functionDeclarations": [
                {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                } for t in tools
            ]}]

        payload.update(kwargs)

        # 3. Execute
        # Note: model name usually includes prefix "models/" in Gemini API,
        # but if the user just passes "gemini-1.5-pro", we append it.
        is_stream = self.default_stream if explicit_stream is None else bool(explicit_stream)
        model_path = clean_model if "/" in clean_model else f"models/{clean_model}"
        if is_stream:
            url = f"{self.base_url}/v1beta/{model_path}:streamGenerateContent"
            params = {"key": self.api_key, "alt": "sse"}
        else:
            url = f"{self.base_url}/v1beta/{model_path}:generateContent"
            params = {"key": self.api_key}

        req_timeout = self._request_timeout()
        logger.debug("POST %s (model=%s, tools=%d, stream=%s)", url, clean_model, len(tools or []), is_stream)
        resp = requests.post(url, params=params, json=payload, timeout=req_timeout, stream=is_stream)
        if resp.status_code != 200:
            err_preview = resp.text[:500]
            logger.error("Gemini API error: %d %s", resp.status_code, err_preview)
            resp.close()
            resp.raise_for_status()

        if is_stream and not self._is_json_response(resp):
            return self._consume_stream(resp, clean_model)
        return self._consume_json(resp, clean_model)

    # ------------------------------------------------------------------
    # Response Parsing (Non-Streaming & SSE Streaming)
    # ------------------------------------------------------------------

    @staticmethod
    def _accumulate_chunk(
        chunk: dict[str, Any],
        text_parts: list[str],
        thinking_parts: list[str],
        tool_calls: list[ToolCall],
        state: dict[str, Any],
    ) -> None:
        if not isinstance(chunk, dict):
            return
        if "error" in chunk and chunk["error"]:
            raise RuntimeError(f"Gemini stream error: {chunk['error']}")
        if isinstance(chunk.get("usageMetadata"), dict) and chunk["usageMetadata"]:
            state["usage"] = chunk["usageMetadata"]

        candidates = chunk.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return
        candidate = candidates[0]
        if not isinstance(candidate, dict):
            return

        if candidate.get("finishReason"):
            state["finish_reason"] = str(candidate["finishReason"])

        content = candidate.get("content")
        if not isinstance(content, dict):
            return
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("thought"):
                t = part.get("text")
                if isinstance(t, str) and t:
                    thinking_parts.append(t)
            elif "text" in part:
                t = part.get("text")
                if isinstance(t, str) and t:
                    text_parts.append(t)
            elif "functionCall" in part and isinstance(part["functionCall"], dict):
                fc = part["functionCall"]
                tool_calls.append(ToolCall(
                    id="call_gemini_" + str(fc.get("name", "")),
                    name=str(fc.get("name", "")),
                    arguments=fc.get("args", {}) if isinstance(fc.get("args"), dict) else {},
                ))

    @staticmethod
    def _log_gemini_cache_usage(clean_model: str, usage: dict[str, Any] | None) -> None:
        if not isinstance(usage, dict):
            return
        pt = int(usage.get("promptTokenCount") or 0)
        cached = int(usage.get("cachedContentTokenCount") or 0)
        out = int(usage.get("candidatesTokenCount") or 0)
        if cached > 0 and pt > 0:
            pct = cached / pt * 100.0
            logger.info("[Gemini Cache] model=%s prompt=%d cached=%d (%.1f%%) out=%d", clean_model, pt, cached, pct, out)

    def _consume_json(self, resp: requests.Response, clean_model: str) -> LLMResponse:
        try:
            data = resp.json()
        finally:
            resp.close()

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        state: dict[str, Any] = {"usage": None, "finish_reason": ""}

        if isinstance(data, list):
            for item in data:
                self._accumulate_chunk(item, text_parts, thinking_parts, tool_calls, state)
        elif isinstance(data, dict):
            self._accumulate_chunk(data, text_parts, thinking_parts, tool_calls, state)

        self._log_gemini_cache_usage(clean_model, state["usage"])
        thinking_str = "".join(thinking_parts).strip()
        return LLMResponse(
            text="".join(text_parts).strip(),
            tool_calls=tool_calls if tool_calls else None,
            usage=state["usage"],
            finish_reason=state["finish_reason"],
            thinking=thinking_str if thinking_str else None,
            raw=data if isinstance(data, dict) else {"chunks": data},
        )

    def _consume_stream(self, resp: requests.Response, clean_model: str) -> LLMResponse:
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        state: dict[str, Any] = {"usage": None, "finish_reason": ""}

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
                self._accumulate_chunk(chunk, text_parts, thinking_parts, tool_calls, state)
        finally:
            resp.close()

        self._log_gemini_cache_usage(clean_model, state["usage"])
        thinking_str = "".join(thinking_parts).strip()
        return LLMResponse(
            text="".join(text_parts).strip(),
            tool_calls=tool_calls if tool_calls else None,
            usage=state["usage"],
            finish_reason=state["finish_reason"],
            thinking=thinking_str if thinking_str else None,
            raw={"stream_consumed": True, "usageMetadata": state["usage"], "finishReason": state["finish_reason"]},
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _to_gemini_content(self, msg: ChatMessage) -> dict[str, Any]:
        """Convert unified ChatMessage to Gemini Content Object."""
        # Gemini roles: "user" or "model"
        role = "model" if msg.role == "assistant" else "user"
        parts = []

        if msg.role == "tool":
            # Function response
            parts.append({
                "functionResponse": {
                    "name": msg.name or "unknown",
                    "response": {"result": str(msg.content)},
                }
            })
        else:
            if isinstance(msg.content, list):
                for part in msg.content:
                    if part.get("type") == "text":
                        parts.append({"text": part.get("text", "")})
                    elif part.get("type") == "image_url":
                        url = part.get("image_url", {}).get("url", "")
                        if url.startswith("data:"):
                            mime_type = url.split(";")[0][5:]
                            b64_data = url.split(",", 1)[1]
                            parts.append({
                                "inlineData": {
                                    "mimeType": mime_type,
                                    "data": b64_data
                                }
                            })
            elif msg.content:
                parts.append({"text": str(msg.content)})
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    parts.append({
                        "functionCall": {
                            "name": tc.name,
                            "args": tc.arguments,
                        }
                    })

        return {"role": role, "parts": parts}
