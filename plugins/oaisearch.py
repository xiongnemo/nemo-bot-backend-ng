"""
OpenAI Web Search Plugin (plugins/oaisearch.py)
-----------------------------------------------
Wraps OpenAI Responses API's built-in `web_search` tool (defaulting to
`nemo-axonhub-openai-responses:gpt-6.2-sol`, fallback `gpt-6-luna`) via
`nemollm` so both chat users and the Agent can query real-time internet
information with structured citations.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import requests

from config import backend_config
from core.message import Message
from nemollm.registry import get_client
from nemollm.types import ChatMessage
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_name = "OpenAI 联网搜索"
_command = ["oaisearch"]
_require_space = True
_man = """使用 OpenAI Responses 联网搜索（默认 gpt-6-luna）检索实时互联网信息。
用法: {0} <搜索词或问题>
例如: {0} 苹果发布会最新消息
例如: {0} 今天墨尔本天气如何
"""
_tool_description = (
    "使用 OpenAI 原生联网搜索（Responses API web_search，默认 gpt-6-luna）实时检索互联网信息。"
    "当需要查询最新新闻、时事热点、科技动态、产品发布、政策变动或事实核查时，应优先调用此工具。"
    "参数(query)传入自然语言问题或搜索关键词，返回模型综合整理的答案与去重后的参考来源链接。"
)
_enabled = 1

DEFAULT_PROVIDER = "nemo-axonhub-openai-responses"
DEFAULT_MODEL = "gpt-6-luna"
# DEFAULT_FALLBACK_MODEL = "gpt-6.2-sol"
DEFAULT_FALLBACK_MODEL = ""
MAX_CITATIONS = 8

_SYSTEM_PROMPT = (
    "你是一个精准、高效的实时联网搜索助手。请使用 web_search 工具检索最新、权威的互联网来源，"
    "用简洁、客观、结构化的语言直接回答用户问题，给出关键事实、时间、数据与结论；"
    "不要编造信息，不要输出多余寒暄。"
)

_UTM_PARAM_RE = re.compile(r"([?&])utm_source=openai(&?)")


def _strip_openai_utm(text: str) -> str:
    """Clean `?utm_source=openai` / `&utm_source=openai` tracking params from inline links."""
    def _repl(m: re.Match) -> str:
        prefix, suffix = m.group(1), m.group(2)
        if prefix == "?" and suffix == "&":
            return "?"
        if prefix == "&" and suffix == "&":
            return "&"
        return ""
    return _UTM_PARAM_RE.sub(_repl, text)


def _resolve_provider_and_models(config: dict | None = None) -> tuple[str, str, str]:
    """Resolve OpenAI Responses provider name, primary model, and optional fallback model."""
    cfg = config or {}
    llm_cfg = backend_config.get("llm", {}) or {}
    providers = llm_cfg.get("providers", {}) or {}

    provider_name = cfg.get("provider")
    if not provider_name:
        if DEFAULT_PROVIDER in providers:
            provider_name = DEFAULT_PROVIDER
        else:
            for pname, pdata in providers.items():
                if isinstance(pdata, dict) and pdata.get("type") == "openai-responses":
                    provider_name = pname
                    break

    model_name = str(cfg.get("model") or llm_cfg.get("oaisearch_model") or llm_cfg.get("web_search_model") or DEFAULT_MODEL).strip()
    if "fallback_model" in cfg:
        fallback_model = str(cfg.get("fallback_model") or "").strip()
    elif "oaisearch_fallback_model" in llm_cfg:
        fallback_model = str(llm_cfg.get("oaisearch_fallback_model") or "").strip()
    elif "web_search_fallback_model" in llm_cfg:
        fallback_model = str(llm_cfg.get("web_search_fallback_model") or "").strip()
    else:
        fallback_model = DEFAULT_FALLBACK_MODEL

    if fallback_model == model_name:
        fallback_model = ""
    return provider_name or "", model_name, fallback_model


def _is_retryable_error(exc: Exception) -> bool:
    """Retry on rate limits, timeouts, connection errors, stream failures, or 5xx upstream errors."""
    if isinstance(exc, (requests.Timeout, requests.ConnectionError, RuntimeError)):
        return True
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else 502
        return status == 429 or status >= 500
    return False


def _format_error(exc: Exception) -> str:
    if isinstance(exc, requests.Timeout):
        return "504: nemo: OpenAI 联网搜索超时，请稍后再试。"
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else 502
        detail = (exc.response.text or "")[:240] if exc.response is not None else ""
        if status == 429:
            return "429: nemo: OpenAI 联网搜索触发频率限制，请稍后再试。"
        if status == 400:
            return f"400: nemo: 搜索请求参数无效: {detail or exc}"
        if status in (401, 403):
            return f"{status}: nemo: OpenAI 联网搜索鉴权或权限失败: {detail or exc}"
        return f"502: nemo: OpenAI 联网搜索上游服务异常 (HTTP {status}): {detail or exc}"
    return f"502: nemo: OpenAI 联网搜索网关出现异常: {exc}"


def run_oai_search(query: str, config: dict | None = None) -> str:
    """Execute a live web search via nemollm's OpenAIResponsesClient and format the reply."""
    clean_query = (query or "").strip()
    if not clean_query:
        return "400: nemo: 请提供搜索关键词，例如：oaisearch 苹果发布会最新消息"

    provider_name, primary_model, fallback_model = _resolve_provider_and_models(config)
    if not provider_name:
        return "500: nemo: 系统未配置 OpenAI Responses Provider，无法使用 oaisearch 功能。"

    cfg = config or {}
    search_tool: dict[str, Any] = {"type": "web_search"}
    context_size = cfg.get("search_context_size")
    if context_size in ("low", "medium", "high"):
        search_tool["search_context_size"] = context_size

    chat_kwargs: dict[str, Any] = {
        "include": ["web_search_call.action.sources"],
    }
    if "stream" in cfg:
        chat_kwargs["stream"] = bool(cfg["stream"])

    models_to_try = [primary_model] + ([fallback_model] if fallback_model else [])
    resp = None
    last_exc: Exception | None = None

    for idx, model_name in enumerate(models_to_try):
        try:
            client, actual_model = get_client(f"{provider_name}:{model_name}")
        except Exception as e:
            logger.error("Failed to resolve LLM client for oaisearch (%s:%s): %s", provider_name, model_name, e)
            return f"500: nemo: 无法初始化 OpenAI 联网搜索模型客户端 ({provider_name}:{model_name}): {e}"

        logger.info("Executing oaisearch via %s:%s for query=%r", provider_name, actual_model, clean_query[:120])
        try:
            resp = client.chat(
                model=actual_model,
                messages=[ChatMessage(role="user", content=clean_query)],
                system=_SYSTEM_PROMPT,
                tools=[search_tool],
                **chat_kwargs,
            )
            last_exc = None
            break
        except Exception as e:
            last_exc = e
            has_next = idx + 1 < len(models_to_try)
            if has_next and _is_retryable_error(e):
                logger.warning(
                    "oaisearch model %s failed (%s), falling back to %s...",
                    actual_model, e, models_to_try[idx + 1],
                )
                continue
            if not isinstance(e, (requests.Timeout, requests.HTTPError)):
                logger.exception("Unexpected error during oaisearch")
            return _format_error(e)

    if last_exc is not None or resp is None:
        return _format_error(last_exc) if last_exc else "404: nemo: 搜索引擎未能返回有效结果。"

    answer_text = _strip_openai_utm((resp.text or "").strip())
    if not answer_text:
        return "404: nemo: 搜索引擎未能返回有效结果。"

    refs: list[str] = []
    for idx, cit in enumerate((resp.citations or [])[:MAX_CITATIONS], start=1):
        url = (cit.get("url") or "").strip()
        title = (cit.get("title") or "").strip()
        if not url:
            continue
        if title:
            refs.append(f"[{idx}] {title}: {url}")
        else:
            refs.append(f"[{idx}] {url}")

    if refs:
        return f"【OpenAI 联网搜索结果】\n{answer_text}\n\n【参考来源】\n" + "\n".join(refs)
    return f"【OpenAI 联网搜索结果】\n{answer_text}"


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    query = (message.request.args or "").strip()
    result = run_oai_search(query, config)
    message.reply(result)
