"""
Vision Analyze Plugin
---------------------
Takes a prompt and an image/media URL, downloads and normalizes it into a
Vision-API-safe JPEG (with ffmpeg keyframe extraction for videos/GIFs), and
sends it to the configured vision_model for multimodal analysis.

Usage via Agent:
    {"query": "{\"prompt\": \"Analyze this chart\", \"url\": \"http://...\"}"}

Usage via CLI:
    vision_analyze <url> <prompt...>
"""

import json
import logging
import traceback

from agent.vision_tagger import (
    UnsupportedMediaError,
    _fetch_image_as_base64 as _shared_fetch_image_as_base64,
    prepare_media_for_vision,
)
from config import backend_config
from core.message import Message
from nemollm.registry import get_registry
from nemollm.types import ChatMessage
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_command = ["vision", "vision_analyze"]
_name = "多模态视觉分析"
_man = "用法: vision_analyze <url> <prompt>。例如: vision_analyze http://example.com/img.jpg 请分析这张图片。"
_tool_description = "对给定的图片或动图/视频 URL 进行多模态视觉分析。支持 http(s):// 网络链接以及 file:/// 本地绝对路径。参数(query)建议以 JSON 格式提供，包含 prompt 和 url 两个字段。"
_enabled = 1

VISION_ANALYZE_MAX_DIM = 1536


def _fetch_image_as_base64(url: str) -> str:
    """Download/read media and return a strictly validated, JPEG-normalized base64 string."""
    return _shared_fetch_image_as_base64(url, max_dim=VISION_ANALYZE_MAX_DIM)


@generic_exception_handler
def bot_execute(message: Message, config: dict) -> None:
    query = message.request.args.strip()
    if not query:
        message.reply("400: nemo: 缺少参数，必须提供 prompt 和 url。")
        return

    # 1. Parse Arguments (JSON or Space-separated)
    prompt = "请简要分析这张图片"
    url = ""

    if query.startswith("{") and query.endswith("}"):
        try:
            data = json.loads(query)
            prompt = data.get("prompt", prompt)
            url = data.get("url", "")
        except json.JSONDecodeError:
            message.reply("400: nemo: 传入的 JSON 参数格式不正确。")
            return
    else:
        # CLI fallback: first part is URL, rest is prompt
        parts = query.split(" ", 1)
        url = parts[0]
        if len(parts) > 1:
            prompt = parts[1].strip()

    if not url:
        message.reply("400: nemo: 未提供图片 URL 或路径。")
        return

    # 2. Get Vision Model Config
    llm_cfg = backend_config.get("llm", {})
    vision_model_str = llm_cfg.get("vision_model")
    if not vision_model_str:
        message.reply("503: nemo: 配置中未找到 llm.vision_model，无法进行视觉分析。")
        return

    try:
        registry = get_registry()
    except RuntimeError:
        message.reply("503: nemo: 模型注册表尚未初始化。")
        return

    vision_models = vision_model_str if isinstance(vision_model_str, list) else [vision_model_str]

    # 3. Download, Validate, and Normalize Media to Verified JPEG
    message.reply("正在拉取图片并召唤视觉模型进行分析...")
    try:
        data_uri, detail = prepare_media_for_vision(url, max_dim=VISION_ANALYZE_MAX_DIM)
    except UnsupportedMediaError as e:
        logger.warning("Unsupported media rejected before Vision LLM (%s): %s", url, e)
        message.reply(f"400: nemo: 不支持或无法解析的媒体格式（仅支持常见图片及可抽帧的动图/视频）：{e}")
        return
    except FileNotFoundError as e:
        logger.warning("Local image file not found (%s): %s", url, e)
        message.reply(f"404: nemo: 拉取图片失败：{e}")
        return
    except Exception as e:
        logger.error("Failed to fetch image %s: %s", url, e)
        message.reply(f"502: nemo: 拉取图片失败: {e}")
        return

    # 4. Construct Multimodal ChatMessage
    content_parts = [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": data_uri, "detail": detail}},
    ]

    chat_msg = ChatMessage(
        role="user",
        content=content_parts,
    )

    # 5. Execute Analysis with Fallback
    response = None
    last_err = None

    for v_model_str in vision_models:
        parts = v_model_str.split(":", 1)
        provider_name, actual_model = parts if len(parts) == 2 else ("openai", v_model_str)

        client = registry.providers.get(provider_name)
        if not client:
            last_err = Exception(f"未找到对应的模型供应商: {provider_name}")
            continue

        try:
            res = client.chat(
                model=actual_model,
                messages=[chat_msg],
                temperature=0.3,
            )
            if res and res.text:
                response = res
                break
            last_err = Exception(f"Vision model {actual_model} returned empty text")
        except Exception as e:
            logger.warning("Vision model %s failed: %s", actual_model, e)
            last_err = e
            continue

    if not response:
        traceback.print_exc()
        message.reply(f"502: nemo: 视觉分析失败: 所有后备模型均不可用。最后错误: {last_err}")
        return

    # Save to payload for the agentic loop
    message.payload = {
        "prompt": prompt,
        "url": url,
        "analysis": response.text,
    }

    # Reply for human user
    message.reply(response.text)


if __name__ == "__main__":
    pass
