"""OpenAI Responses API client adapter (/v1/responses)."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from .base import BaseLLMClient, parse_model_and_effort
from .openai_client import _log_openai_cache_usage, _supports_openai_prompt_cache_params
from .types import ChatMessage, LLMResponse, ToolCall, ToolDefinition

logger = logging.getLogger(__name__)


def _clean_citation_url(url: str) -> str:
    """Strip OpenAI tracking param (?utm_source=openai) while preserving other params."""
    if not url or "utm_source=openai" not in url:
        return url
    try:
        parts = urlsplit(url)
        filtered = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not (k.lower() == "utm_source" and v.lower() == "openai")
        ]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered), parts.fragment))
    except Exception:
        return url


class OpenAIResponsesClient(BaseLLMClient):
    """Client for OpenAI's Responses API (/v1/responses).

    Supports:
    - Standard Responses API non-streaming and SSE streaming (`response.output_text.delta`,
      `response.reasoning_summary_text.delta`, `response.function_call_arguments.delta`,
      `response.output_item.done`, `response.completed`).
    - Native flat function tool definitions (`ToolDefinition.to_openai_responses_tool`) and
      built-in server tools passed as raw dicts (e.g. `{"type": "web_search"}`).
    - Multi-turn `function_call` / `function_call_output` items and multimodal content parts.
    - Automatic extraction of `url_citation` annotations and `web_search_call.action.sources`.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: int = 120,
        default_temperature: float | None = None,
        default_stream: bool = True,
    ):
        super().__init__(base_url, api_key, timeout, default_temperature, default_stream=default_stream)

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
        cache_key = kwargs.pop("cache_key", None) or kwargs.pop("prompt_cache_key", None)
        cache_retention = kwargs.pop("cache_retention", None) or kwargs.pop("prompt_cache_retention", None)

        # 1. Build Responses API input items
        wire_items: list[dict[str, Any]] = []
        if system:
            wire_items.append({"role": "system", "content": system})

        for msg in messages:
            wire_items.extend(self._to_wire_items(msg))

        # 2. Build payload
        payload: dict[str, Any] = {
            "model": clean_model,
            "input": wire_items,
        }

        # Reasoning effort / thinking configuration
        is_glm = "glm" in clean_model.lower() or "zhipu" in clean_model.lower()
        if effort:
            effort_str = str(effort).lower()
            if effort_str not in ("none", "off", "disabled"):
                payload["reasoning"] = {"effort": effort_str}
                if is_glm:
                    payload["thinking"] = {"type": "enabled"}
            elif is_glm:
                payload["thinking"] = {"type": "disabled"}
        elif is_glm:
            payload["thinking"] = {"type": "enabled"}
            if "glm-5" in clean_model.lower():
                payload["reasoning"] = {"effort": "high"}

        final_temp = temperature if temperature is not None else self.default_temperature
        if final_temp is not None:
            payload["temperature"] = final_temp

        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens

        # Serialize function ToolDefinitions + raw built-in tools (e.g. {"type": "web_search"})
        wire_tools: list[dict[str, Any]] = []
        if tools:
            for t in tools:
                if isinstance(t, dict):
                    wire_tools.append(t)
                else:
                    wire_tools.append(t.to_openai_responses_tool())
        if extra_tools:
            for t in extra_tools:
                wire_tools.append(t if isinstance(t, dict) else t.to_openai_responses_tool())

        if wire_tools:
            payload["tools"] = wire_tools
            if "tool_choice" not in kwargs:
                payload["tool_choice"] = "auto"

        is_stream = self.default_stream if explicit_stream is None else bool(explicit_stream)
        if explicit_stream is not None or is_stream:
            payload["stream"] = is_stream

        if _supports_openai_prompt_cache_params(clean_model):
            if cache_key:
                payload["prompt_cache_key"] = str(cache_key)[:64]
            if cache_retention:
                payload["prompt_cache_retention"] = str(cache_retention)

        payload.update(kwargs)

        # 3. Execute request
        base = self.base_url.rstrip("/")
        url = f"{base}/responses" if base.endswith("/v1") else f"{base}/v1/responses"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        logger.debug(
            "POST %s (model=%s, tools=%d, stream=%s)",
            url, clean_model, len(wire_tools), is_stream,
        )
        req_timeout = self._request_timeout()
        resp = requests.post(url, json=payload, headers=headers, timeout=req_timeout, stream=is_stream)

        # Handle models that do not support temperature or prompt_cache_* params
        if resp.status_code == 400:
            err_low = resp.text.lower()
            retried = False
            if "temperature" in err_low and "temperature" in payload:
                logger.warning("Temperature is unsupported for model %s, retrying without temperature.", clean_model)
                payload.pop("temperature", None)
                retried = True
            if ("prompt_cache_key" in err_low or "prompt_cache_retention" in err_low) and (
                "prompt_cache_key" in payload or "prompt_cache_retention" in payload
            ):
                logger.warning("prompt_cache_* params unsupported for model %s, retrying without them.", clean_model)
                payload.pop("prompt_cache_key", None)
                payload.pop("prompt_cache_retention", None)
                retried = True
            if retried:
                resp.close()
                resp = requests.post(url, json=payload, headers=headers, timeout=req_timeout, stream=is_stream)

        if resp.status_code != 200:
            err_preview = resp.text[:500]
            logger.error("OpenAI Responses API error: %d %s", resp.status_code, err_preview)
            resp.close()
            resp.raise_for_status()

        if is_stream and not self._is_json_response(resp):
            result = self._consume_stream(resp)
        else:
            result = self._consume_json(resp)
        _log_openai_cache_usage("OpenAI Responses", clean_model, result.usage)
        return result

    # ------------------------------------------------------------------
    # Response Parsing (Non-Streaming & SSE Streaming)
    # ------------------------------------------------------------------

    def _consume_json(self, resp: requests.Response) -> LLMResponse:
        data = resp.json()
        usage_data = data.get("usage")
        out_text = ""
        thinking_text = ""
        wire_tool_calls: list[dict[str, Any]] = []
        citations: list[dict[str, str]] = []
        finish_reason = "stop"

        if "output" in data and isinstance(data["output"], list):
            out_text, thinking_text, wire_tool_calls, citations = self._parse_output_items(data["output"])
            if data.get("status") == "incomplete":
                reason = (data.get("incomplete_details") or {}).get("reason")
                if reason == "max_output_tokens":
                    finish_reason = "length"
        elif "choices" in data:
            choice = data.get("choices", [{}])[0]
            msg_out = choice.get("message", {})
            out_text = msg_out.get("content") or ""
            reasoning = msg_out.get("reasoning_content") or msg_out.get("reasoning")
            if reasoning and isinstance(reasoning, str):
                thinking_text += reasoning
            wire_tool_calls = msg_out.get("tool_calls") or []
            finish_reason = choice.get("finish_reason") or "stop"
        else:
            logger.warning("Unexpected response format from Responses API: %s", data)

        parsed_calls = self._parse_tool_calls(wire_tool_calls)
        if parsed_calls:
            finish_reason = "tool_calls"

        return LLMResponse(
            text=out_text,
            tool_calls=parsed_calls,
            usage=usage_data,
            finish_reason=finish_reason,
            thinking=thinking_text if thinking_text else None,
            raw=data,
            citations=citations if citations else None,
        )

    def _consume_stream(self, resp: requests.Response) -> LLMResponse:
        delta_text = ""
        delta_thinking = ""
        streamed_fc: dict[int, dict[str, Any]] = {}
        streamed_annotations: list[dict[str, Any]] = []
        legacy_tool_calls: dict[Any, dict[str, Any]] = {}
        done_items: list[dict[str, Any]] = []
        completed_response: dict[str, Any] | None = None
        usage_data: dict[str, Any] | None = None
        finish_reason = "stop"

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

                ev_type = chunk.get("type", "")

                # 1. Native OpenAI Responses API SSE events
                if ev_type == "response.output_text.delta":
                    d = chunk.get("delta")
                    if isinstance(d, str):
                        delta_text += d
                elif ev_type in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                    d = chunk.get("delta")
                    if isinstance(d, str):
                        delta_thinking += d
                elif ev_type == "response.output_item.added":
                    item = chunk.get("item")
                    idx = chunk.get("output_index", len(streamed_fc))
                    if isinstance(item, dict) and item.get("type") == "function_call":
                        streamed_fc[idx] = {
                            "type": "function_call",
                            "call_id": item.get("call_id") or item.get("id") or "",
                            "name": item.get("name") or "",
                            "arguments": item.get("arguments") or "",
                        }
                elif ev_type == "response.function_call_arguments.delta":
                    idx = chunk.get("output_index", 0)
                    d = chunk.get("delta")
                    if isinstance(d, str):
                        entry = streamed_fc.setdefault(
                            idx,
                            {"type": "function_call", "call_id": "", "name": "", "arguments": ""},
                        )
                        entry["arguments"] += d
                elif ev_type == "response.function_call_arguments.done":
                    idx = chunk.get("output_index", 0)
                    args_str = chunk.get("arguments")
                    if isinstance(args_str, str):
                        entry = streamed_fc.setdefault(
                            idx,
                            {"type": "function_call", "call_id": "", "name": "", "arguments": ""},
                        )
                        entry["arguments"] = args_str
                elif ev_type == "response.output_text.annotation.added":
                    ann = chunk.get("annotation")
                    if isinstance(ann, dict):
                        streamed_annotations.append(ann)
                elif ev_type == "response.output_item.done":
                    item = chunk.get("item")
                    if isinstance(item, dict):
                        done_items.append(item)
                elif ev_type in ("response.completed", "response.incomplete"):
                    res_obj = chunk.get("response")
                    if isinstance(res_obj, dict):
                        completed_response = res_obj
                        if res_obj.get("usage"):
                            usage_data = res_obj["usage"]
                        if ev_type == "response.incomplete":
                            reason = (res_obj.get("incomplete_details") or {}).get("reason")
                            if reason == "max_output_tokens":
                                finish_reason = "length"
                elif ev_type in ("response.failed", "error"):
                    err_obj = chunk.get("error") or (chunk.get("response") or {}).get("error") or chunk
                    raise RuntimeError(f"OpenAI Responses API stream failed: {err_obj}")

                # 2. Fallback: Chat Completions SSE chunks
                elif "choices" in chunk and isinstance(chunk["choices"], list) and chunk["choices"]:
                    delta = chunk["choices"][0].get("delta", {})
                    if isinstance(delta.get("content"), str):
                        delta_text += delta["content"]
                    if isinstance(delta.get("reasoning_content"), str):
                        delta_thinking += delta["reasoning_content"]
                    elif isinstance(delta.get("reasoning"), str):
                        delta_thinking += delta["reasoning"]
                    if "tool_calls" in delta:
                        for tc in delta["tool_calls"]:
                            idx = tc.get("index", tc.get("id", len(legacy_tool_calls)))
                            if idx not in legacy_tool_calls:
                                legacy_tool_calls[idx] = {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                }
                            if tc.get("id"):
                                legacy_tool_calls[idx]["id"] = tc["id"]
                            func = tc.get("function", {})
                            if func.get("name"):
                                legacy_tool_calls[idx]["function"]["name"] += func["name"]
                            if func.get("arguments"):
                                legacy_tool_calls[idx]["function"]["arguments"] += func["arguments"]
                    fr = chunk["choices"][0].get("finish_reason")
                    if fr:
                        finish_reason = fr

                # 3. Legacy fallback: raw output array chunk
                elif "output" in chunk and isinstance(chunk["output"], list):
                    t_part, th_part, _, _ = self._parse_output_items(chunk["output"])
                    delta_text += t_part
                    delta_thinking += th_part

                if "usage" in chunk and chunk["usage"]:
                    usage_data = chunk["usage"]
        finally:
            resp.close()

        # Reconcile authoritative completed payload vs incremental deltas
        out_text = ""
        thinking_text = ""
        wire_tool_calls: list[dict[str, Any]] = []
        citations: list[dict[str, str]] = []
        raw_data: dict[str, Any] = {"stream_consumed": True}

        completed_output = (
            completed_response.get("output")
            if isinstance(completed_response, dict) and isinstance(completed_response.get("output"), list)
            else None
        )
        if completed_output:
            out_text, thinking_text, wire_tool_calls, citations = self._parse_output_items(completed_output)
            raw_data = completed_response
        elif done_items:
            out_text, thinking_text, wire_tool_calls, citations = self._parse_output_items(done_items)
            if completed_response:
                raw_data = {**completed_response, "output": done_items}
            else:
                raw_data = {"stream_consumed": True, "output": done_items}
        elif completed_response:
            raw_data = completed_response

        if not citations and streamed_annotations:
            seen_urls: set[str] = set()
            for ann in streamed_annotations:
                if ann.get("type") == "url_citation":
                    clean_url = _clean_citation_url((ann.get("url") or "").strip())
                    if clean_url and clean_url not in seen_urls:
                        seen_urls.add(clean_url)
                        citations.append({
                            "title": (ann.get("title") or "").strip(),
                            "url": clean_url,
                            "kind": "citation",
                        })

        if not out_text and delta_text:
            out_text = delta_text
        if not thinking_text and delta_thinking:
            thinking_text = delta_thinking
        if not wire_tool_calls:
            if streamed_fc:
                wire_tool_calls = [streamed_fc[k] for k in sorted(streamed_fc.keys())]
            elif legacy_tool_calls:
                wire_tool_calls = list(legacy_tool_calls.values())

        parsed_calls = self._parse_tool_calls(wire_tool_calls)
        if parsed_calls:
            finish_reason = "tool_calls"

        return LLMResponse(
            text=out_text,
            tool_calls=parsed_calls,
            usage=usage_data,
            finish_reason=finish_reason,
            thinking=thinking_text if thinking_text else None,
            raw=raw_data,
            citations=citations if citations else None,
        )

    def _parse_output_items(
        self, output: list[dict[str, Any]]
    ) -> tuple[str, str, list[dict[str, Any]], list[dict[str, str]]]:
        """Parse a Responses API `output` array into (text, thinking, tool_calls, citations)."""
        out_text_parts: list[str] = []
        thinking_parts: list[str] = []
        wire_tool_calls: list[dict[str, Any]] = []
        cited_refs: list[dict[str, str]] = []
        cited_urls: set[str] = set()
        source_refs: list[dict[str, str]] = []
        source_urls: set[str] = set()

        for item in output:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")

            if itype == "message":
                content = item.get("content")
                if isinstance(content, str):
                    out_text_parts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype in ("output_text", "text"):
                            txt = block.get("text", "")
                            if txt:
                                out_text_parts.append(txt)
                            for ann in block.get("annotations") or []:
                                if not isinstance(ann, dict):
                                    continue
                                if ann.get("type") == "url_citation":
                                    raw_url = (ann.get("url") or "").strip()
                                    clean_url = _clean_citation_url(raw_url)
                                    if clean_url and clean_url not in cited_urls:
                                        cited_urls.add(clean_url)
                                        cited_refs.append({
                                            "title": (ann.get("title") or "").strip(),
                                            "url": clean_url,
                                            "kind": "citation",
                                        })
                        elif btype in ("reasoning", "thought"):
                            th = block.get("text") or block.get("thought") or ""
                            if th:
                                thinking_parts.append(th)
                if "tool_calls" in item and isinstance(item["tool_calls"], list):
                    wire_tool_calls.extend(item["tool_calls"])

            elif itype in ("reasoning", "thought"):
                if isinstance(item.get("summary"), list):
                    for s_item in item["summary"]:
                        if isinstance(s_item, dict) and s_item.get("text"):
                            thinking_parts.append(str(s_item["text"]))
                if isinstance(item.get("content"), str) and item["content"]:
                    thinking_parts.append(item["content"])
                elif isinstance(item.get("content"), list):
                    for c_item in item["content"]:
                        if isinstance(c_item, dict) and c_item.get("text"):
                            thinking_parts.append(str(c_item["text"]))
                if isinstance(item.get("text"), str) and item["text"]:
                    thinking_parts.append(item["text"])

            elif itype in ("function_call", "tool_call"):
                wire_tool_calls.append(item)

            elif itype == "web_search_call":
                action = item.get("action")
                if isinstance(action, dict):
                    for src in action.get("sources") or []:
                        if not isinstance(src, dict):
                            continue
                        raw_url = (src.get("url") or "").strip()
                        clean_url = _clean_citation_url(raw_url)
                        if clean_url and clean_url not in source_urls:
                            source_urls.add(clean_url)
                            source_refs.append({
                                "title": (src.get("title") or "").strip(),
                                "url": clean_url,
                                "kind": "source",
                            })

            elif "delta" in item and isinstance(item["delta"], dict):
                delta = item["delta"]
                if isinstance(delta.get("content"), str):
                    out_text_parts.append(delta["content"])
                if isinstance(delta.get("reasoning_content"), str):
                    thinking_parts.append(delta["reasoning_content"])
                elif isinstance(delta.get("reasoning"), str):
                    thinking_parts.append(delta["reasoning"])

        citations = cited_refs if cited_refs else source_refs
        return "".join(out_text_parts), "".join(thinking_parts), wire_tool_calls, citations

    # ------------------------------------------------------------------
    # Internal Translation Helpers
    # ------------------------------------------------------------------

    def _get_safe_id(self, original_id: str) -> str:
        if not original_id:
            return "call_000000000000000000000000"
        if (
            original_id.startswith("call_")
            and 8 <= len(original_id) <= 64
            and all(c.isalnum() or c in "_-" for c in original_id[5:])
        ):
            return original_id
        h = hashlib.md5(original_id.encode()).hexdigest()[:24]
        return f"call_{h}"

    def _convert_content_parts(self, role: str, content: str | list[dict[str, Any]]) -> str | list[dict[str, Any]]:
        if not isinstance(content, list):
            return content
        text_type = "output_text" if role == "assistant" else "input_text"
        converted: list[dict[str, Any]] = []
        for part in content:
            if not isinstance(part, dict):
                converted.append({"type": text_type, "text": str(part)})
                continue
            ptype = part.get("type")
            if ptype == "text":
                converted.append({"type": text_type, "text": part.get("text", "")})
            elif ptype == "image_url":
                img_val = part.get("image_url")
                if isinstance(img_val, dict):
                    item: dict[str, Any] = {"type": "input_image", "image_url": img_val.get("url", "")}
                    if img_val.get("detail"):
                        item["detail"] = img_val["detail"]
                    converted.append(item)
                else:
                    converted.append({"type": "input_image", "image_url": str(img_val or "")})
            else:
                converted.append(part)
        return converted

    def _to_wire_items(self, msg: ChatMessage) -> list[dict[str, Any]]:
        """Convert a unified ChatMessage into one or more OpenAI Responses API input items."""
        if msg.role == "tool":
            output_str = (
                msg.content
                if isinstance(msg.content, str)
                else json.dumps(msg.content, ensure_ascii=False)
            )
            return [{
                "type": "function_call_output",
                "call_id": self._get_safe_id(msg.tool_call_id or ""),
                "output": output_str,
            }]

        items: list[dict[str, Any]] = []
        if msg.role == "assistant" and msg.tool_calls:
            if msg.content:
                items.append({
                    "role": "assistant",
                    "content": self._convert_content_parts("assistant", msg.content),
                })
            for tc in msg.tool_calls:
                items.append({
                    "type": "function_call",
                    "call_id": self._get_safe_id(tc.id),
                    "name": tc.name,
                    "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                })
            return items

        item: dict[str, Any] = {
            "role": msg.role,
            "content": self._convert_content_parts(msg.role, msg.content),
        }
        return [item]

    def _to_wire_message(self, msg: ChatMessage) -> dict[str, Any]:
        """Backward-compatible single-item wrapper."""
        items = self._to_wire_items(msg)
        return items[0] if items else {"role": msg.role, "content": ""}

    def _parse_tool_calls(self, wire_tool_calls: list[dict] | None) -> list[ToolCall] | None:
        """Parse both Responses API (`function_call`) and Chat Completions (`function`) tool calls."""
        if not wire_tool_calls:
            return None
        result: list[ToolCall] = []
        for wtc in wire_tool_calls:
            if not isinstance(wtc, dict):
                continue
            wtype = wtc.get("type")
            if wtype in ("function_call", "tool_call"):
                raw_args = wtc.get("arguments", "{}")
                if isinstance(raw_args, dict):
                    args = raw_args
                else:
                    try:
                        args = json.loads(raw_args or "{}")
                    except (json.JSONDecodeError, TypeError):
                        args = {}
                result.append(ToolCall(
                    id=wtc.get("call_id") or wtc.get("id") or "",
                    name=wtc.get("name") or "",
                    arguments=args,
                ))
            elif wtype == "function":
                func = wtc.get("function", {})
                raw_args = func.get("arguments", "{}")
                if isinstance(raw_args, dict):
                    args = raw_args
                else:
                    try:
                        args = json.loads(raw_args or "{}")
                    except (json.JSONDecodeError, TypeError):
                        args = {}
                result.append(ToolCall(
                    id=wtc.get("id") or "",
                    name=func.get("name") or "",
                    arguments=args,
                ))
        return result if result else None
