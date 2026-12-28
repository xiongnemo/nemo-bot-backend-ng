"""Anthropic Messages API client."""

from __future__ import annotations

import json
import logging
from typing import Any

import requests

from .base import BaseLLMClient, map_effort_to_anthropic_budget, parse_model_and_effort
from .types import ChatMessage, LLMResponse, ToolCall, ToolDefinition

logger = logging.getLogger(__name__)


class AnthropicClient(BaseLLMClient):
    """Client for Anthropic API (Claude)."""

    def chat(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        system: str = "",
        tools: list[ToolDefinition | dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs,
    ) -> LLMResponse:
        # 0. Parse model & thinking effort
        clean_model, effort = parse_model_and_effort(model)
        effort = kwargs.pop("reasoning_effort", kwargs.pop("thinking_effort", effort))
        extra_tools = kwargs.pop("extra_tools", None)
        explicit_stream = kwargs.pop("stream", None)
        # Pop OpenAI-only cache hints cleanly so callers can pass uniform kwargs across providers
        kwargs.pop("cache_key", None)
        kwargs.pop("cache_retention", None)
        kwargs.pop("prompt_cache_key", None)
        kwargs.pop("prompt_cache_retention", None)
        enable_prompt_cache = bool(kwargs.pop("enable_prompt_cache", True))

        # 1. Translate messages
        wire_messages: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "tool":
                safe_id = self._get_safe_id(msg.tool_call_id)
                is_coalesced = False
                if wire_messages and wire_messages[-1]["role"] == "user":
                    if any(b.get("type") == "tool_result" for b in wire_messages[-1].get("content", [])):
                        wire_messages[-1]["content"].append({
                            "type": "tool_result",
                            "tool_use_id": safe_id,
                            "content": str(msg.content),
                        })
                        is_coalesced = True
                        
                if not is_coalesced:
                    wire_messages.append({
                        "role": "user",
                        "content": [{
                            "type": "tool_result",
                            "tool_use_id": safe_id,
                            "content": str(msg.content),
                        }]
                    })
            else:
                wire_messages.append(self._to_wire_message(msg))

        # 2. Build payload
        payload: dict[str, Any] = {
            "model": clean_model,
            "messages": wire_messages,
            "max_tokens": max_tokens or 8192,
        }
        
        final_temp = temperature if temperature is not None else self.default_temperature
        if final_temp is not None:
            payload["temperature"] = final_temp
        if system:
            if enable_prompt_cache and len(system) >= 400:
                payload["system"] = [{
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }]
            else:
                payload["system"] = system

        if effort:
            effort_str = str(effort).lower()
            if effort_str in ("none", "off", "disabled"):
                payload["thinking"] = {"type": "disabled"}
            else:
                budget = map_effort_to_anthropic_budget(effort_str)
                if budget > 0:
                    payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
                    if payload["max_tokens"] <= budget:
                        payload["max_tokens"] = budget + 4096
                    payload.pop("temperature", None)

        wire_tools: list[dict[str, Any]] = []
        if tools:
            for t in tools:
                if isinstance(t, dict):
                    wire_tools.append(t)
                else:
                    # Anthropic tools omit the {"type": "function", "function": {...}} nesting
                    wire_tools.append({
                        "name": t.name,
                        "description": t.description,
                        "input_schema": t.parameters,
                    })
        if extra_tools:
            for t in extra_tools:
                if isinstance(t, dict):
                    wire_tools.append(t)
                else:
                    wire_tools.append({
                        "name": t.name,
                        "description": t.description,
                        "input_schema": t.parameters,
                    })
        if wire_tools:
            if enable_prompt_cache:
                # Attach ephemeral cache breakpoint to the last standard function tool
                for t_item in reversed(wire_tools):
                    if isinstance(t_item, dict) and "input_schema" in t_item and "cache_control" not in t_item:
                        t_item["cache_control"] = {"type": "ephemeral"}
                        break
            payload["tools"] = wire_tools

        # Claude Code / CyberGroupmate pattern: mark the penultimate message (end of immutable history)
        # with an ephemeral cache breakpoint so multi-turn and multi-step loops reuse the entire history prefix.
        if enable_prompt_cache and len(wire_messages) >= 2:
            self._attach_cache_breakpoint(wire_messages[-2])

        is_stream = self.default_stream if explicit_stream is None else bool(explicit_stream)
        if is_stream:
            payload["stream"] = True
        elif explicit_stream is not None:
            payload["stream"] = False

        payload.update(kwargs)

        # 3. Execute
        url = f"{self.base_url}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        req_timeout = self._request_timeout()

        logger.debug("POST %s (model=%s, tools=%d, stream=%s)", url, clean_model, len(wire_tools), is_stream)
        resp = requests.post(url, json=payload, headers=headers, timeout=req_timeout, stream=is_stream)
        if resp.status_code == 400 and "temperature" in resp.text.lower() and ("deprecated" in resp.text.lower() or "not supported" in resp.text.lower()):
            logger.warning("Temperature is unsupported/deprecated for this model, retrying without temperature.")
            if "temperature" in payload:
                del payload["temperature"]
            resp.close()
            resp = requests.post(url, json=payload, headers=headers, timeout=req_timeout, stream=is_stream)

        # Auto-retry for dot vs hyphen model names (e.g. claude-sonnet-5.5 -> claude-sonnet-5-5)
        if resp.status_code == 422 and "model not found" in resp.text and "." in payload["model"]:
            normalized_model = payload["model"].replace(".", "-")
            logger.warning("Model '%s' not found, retrying with normalized model name '%s'...", payload["model"], normalized_model)
            payload["model"] = normalized_model
            resp.close()
            resp = requests.post(url, json=payload, headers=headers, timeout=req_timeout, stream=is_stream)

        if resp.status_code != 200:
            err_preview = resp.text[:500]
            logger.error("Anthropic API error: %d %s", resp.status_code, err_preview)
            resp.close()
            resp.raise_for_status()

        if is_stream and not self._is_json_response(resp):
            data = self._consume_stream(resp)
        else:
            try:
                data = resp.json()
            finally:
                resp.close()

        return self._parse_response_data(data, clean_model)

    # ------------------------------------------------------------------
    # Response Parsing (Non-Streaming & SSE Streaming)
    # ------------------------------------------------------------------

    def _consume_stream(self, resp: requests.Response) -> dict[str, Any]:
        """Consume Anthropic Messages API SSE stream into a standard message payload dict."""
        blocks: dict[int, dict[str, Any]] = {}
        usage_data: dict[str, Any] = {}
        stop_reason = ""

        def _finalize_block(blk: dict[str, Any]) -> None:
            parts = blk.pop("_input_json_parts", None)
            if parts is None:
                return
            joined = "".join(parts).strip()
            if joined:
                try:
                    blk["input"] = json.loads(joined)
                except json.JSONDecodeError:
                    blk.setdefault("input", {})
            elif not isinstance(blk.get("input"), dict):
                blk["input"] = {}

        try:
            for raw_line in resp.iter_lines():
                if not raw_line:
                    continue
                line_str = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
                if not line_str.startswith("data:"):
                    continue
                data_str = line_str[5:].strip()
                if not data_str or data_str == "[DONE]":
                    if data_str == "[DONE]":
                        break
                    continue
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                if not isinstance(chunk, dict):
                    continue

                ev_type = chunk.get("type", "")
                if ev_type == "message_start":
                    msg_obj = chunk.get("message")
                    if isinstance(msg_obj, dict):
                        u = msg_obj.get("usage")
                        if isinstance(u, dict):
                            for k, v in u.items():
                                if v is not None:
                                    usage_data[k] = v
                elif ev_type == "content_block_start":
                    idx = chunk.get("index", len(blocks))
                    cblk = chunk.get("content_block")
                    if isinstance(cblk, dict):
                        blk = dict(cblk)
                        if blk.get("type") in ("tool_use", "server_tool_use"):
                            blk["_input_json_parts"] = []
                            if not isinstance(blk.get("input"), dict):
                                blk["input"] = {}
                        elif blk.get("type") == "text":
                            blk["text"] = blk.get("text") or ""
                            if "citations" in blk and isinstance(blk["citations"], list):
                                blk["citations"] = list(blk["citations"])
                        elif blk.get("type") == "thinking":
                            blk["thinking"] = blk.get("thinking") or ""
                        blocks[idx] = blk
                elif ev_type == "content_block_delta":
                    idx = chunk.get("index", 0)
                    delta = chunk.get("delta")
                    if not isinstance(delta, dict):
                        continue
                    dtype = delta.get("type", "")
                    blk = blocks.get(idx)
                    if blk is None:
                        if dtype == "text_delta":
                            blk = {"type": "text", "text": ""}
                        elif dtype == "thinking_delta":
                            blk = {"type": "thinking", "thinking": ""}
                        elif dtype == "input_json_delta":
                            blk = {"type": "tool_use", "id": "", "name": "", "input": {}, "_input_json_parts": []}
                        else:
                            blk = {"type": "text", "text": ""}
                        blocks[idx] = blk

                    if dtype == "text_delta":
                        blk["text"] = (blk.get("text") or "") + str(delta.get("text") or "")
                    elif dtype == "thinking_delta":
                        blk["thinking"] = (blk.get("thinking") or "") + str(delta.get("thinking") or "")
                    elif dtype == "signature_delta":
                        blk["signature"] = (blk.get("signature") or "") + str(delta.get("signature") or "")
                    elif dtype == "input_json_delta":
                        partial = delta.get("partial_json")
                        if isinstance(partial, str):
                            blk.setdefault("_input_json_parts", []).append(partial)
                    elif dtype == "citations_delta":
                        cit = delta.get("citation")
                        if isinstance(cit, dict):
                            blk.setdefault("citations", []).append(cit)
                elif ev_type == "content_block_stop":
                    idx = chunk.get("index")
                    if idx in blocks:
                        _finalize_block(blocks[idx])
                elif ev_type == "message_delta":
                    delta = chunk.get("delta")
                    if isinstance(delta, dict) and delta.get("stop_reason"):
                        stop_reason = str(delta["stop_reason"])
                    u = chunk.get("usage")
                    if isinstance(u, dict):
                        for k, v in u.items():
                            if v is not None:
                                usage_data[k] = v
                elif ev_type == "message_stop":
                    break
                elif ev_type == "error":
                    raise RuntimeError(f"Anthropic stream error: {chunk.get('error') or chunk}")
        finally:
            resp.close()

        ordered_content: list[dict[str, Any]] = []
        for idx in sorted(blocks.keys()):
            blk = blocks[idx]
            _finalize_block(blk)
            ordered_content.append(blk)

        return {
            "content": ordered_content,
            "stop_reason": stop_reason,
            "usage": usage_data if usage_data else None,
            "stream_consumed": True,
        }

    def _parse_response_data(self, data: dict[str, Any], clean_model: str) -> LLMResponse:
        # 4. Parse content blocks
        text = ""
        tool_calls = []
        thinking = ""
        cited_refs: list[dict[str, str]] = []
        cited_urls: set[str] = set()
        source_refs: list[dict[str, str]] = []
        source_urls: set[str] = set()
        
        for block in data.get("content", []):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text += block.get("text", "")
                for cit in block.get("citations") or []:
                    if not isinstance(cit, dict):
                        continue
                    url_val = (cit.get("url") or "").strip()
                    if url_val and url_val not in cited_urls:
                        cited_urls.add(url_val)
                        cited_refs.append({
                            "title": (cit.get("title") or "").strip(),
                            "url": url_val,
                            "kind": "citation",
                        })
            elif btype == "tool_use":
                tool_calls.append(ToolCall(
                    id=block.get("id", ""),
                    name=block.get("name", ""),
                    arguments=block.get("input", {}),
                ))
            elif btype == "thinking":
                thinking += block.get("thinking", "")
            elif btype == "web_search_tool_result":
                res_items = block.get("content")
                if isinstance(res_items, list):
                    for item in res_items:
                        if not isinstance(item, dict) or item.get("type") != "web_search_result":
                            continue
                        url_val = (item.get("url") or "").strip()
                        if url_val and url_val not in source_urls:
                            source_urls.add(url_val)
                            source_refs.append({
                                "title": (item.get("title") or "").strip(),
                                "url": url_val,
                                "kind": "source",
                            })

        citations = cited_refs if cited_refs else source_refs
        usage_data = data.get("usage")
        if isinstance(usage_data, dict):
            c_read = int(usage_data.get("cache_read_input_tokens") or 0)
            c_create = int(usage_data.get("cache_creation_input_tokens") or 0)
            in_tok = int(usage_data.get("input_tokens") or 0)
            total_in = in_tok + c_read + c_create
            if c_read > 0 or c_create > 0 or total_in >= 1024:
                pct = (c_read / total_in * 100.0) if total_in > 0 else 0.0
                logger.info(
                    "[Anthropic Cache] model=%s total_in=%d cache_read=%d (%.1f%%) cache_create=%d out=%d",
                    clean_model, total_in, c_read, pct, c_create, int(usage_data.get("output_tokens") or 0),
                )

        return LLMResponse(
            text=text.strip(),
            tool_calls=tool_calls if tool_calls else None,
            usage=usage_data,
            finish_reason=data.get("stop_reason", ""),
            thinking=thinking if thinking else None,
            raw=data,
            citations=citations if citations else None,
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    @staticmethod
    def _attach_cache_breakpoint(wire_msg: dict[str, Any]) -> None:
        """Mark the last content block of a wire message with Anthropic cache_control=ephemeral."""
        content = wire_msg.get("content")
        if isinstance(content, str):
            if content:
                wire_msg["content"] = [{
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }]
        elif isinstance(content, list) and content:
            last_blk = content[-1]
            if isinstance(last_blk, dict) and last_blk.get("type") != "thinking":
                last_blk["cache_control"] = {"type": "ephemeral"}

    def _get_safe_id(self, original_id: str) -> str:
        if not original_id:
            return "toolu_000000000000000000000000"
        if original_id.startswith("toolu_") and len(original_id) == 30 and original_id[6:].isalnum():
            return original_id
        import hashlib
        h = hashlib.md5(original_id.encode()).hexdigest()[:24]
        return f"toolu_{h}"

    def _to_wire_message(self, msg: ChatMessage) -> dict[str, Any]:
        if msg.role == "tool":
            # Anthropic expects tool results as 'user' role with content type 'tool_result'
            return {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": self._get_safe_id(msg.tool_call_id),
                        "content": str(msg.content),
                    }
                ]
            }

        if msg.tool_calls:
            # Assistant returning tool calls
            content_blocks = []
            if isinstance(msg.content, list):
                for part in msg.content:
                    if part.get("type") == "text":
                        content_blocks.append({"type": "text", "text": part.get("text", "")})
            elif msg.content:
                content_blocks.append({"type": "text", "text": str(msg.content)})
            for tc in msg.tool_calls:
                content_blocks.append({
                    "type": "tool_use",
                    "id": self._get_safe_id(tc.id),
                    "name": tc.name,
                    "input": tc.arguments,
                })
            return {"role": "assistant", "content": content_blocks}

        content_blocks = []
        if isinstance(msg.content, list):
            for part in msg.content:
                if part.get("type") == "text":
                    content_blocks.append({"type": "text", "text": part.get("text", "")})
                elif part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    if url.startswith("data:"):
                        mime_type = url.split(";")[0][5:]
                        b64_data = url.split(",", 1)[1]
                        content_blocks.append({
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": mime_type,
                                "data": b64_data
                            }
                        })
            return {"role": msg.role, "content": content_blocks}

        return {"role": msg.role, "content": str(msg.content)}
