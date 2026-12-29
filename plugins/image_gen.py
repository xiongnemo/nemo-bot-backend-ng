"""
AI Image Generation & Editing Plugin (plugins/image_gen.py)
-----------------------------------------------------------
Calls AxonHub's OpenAI-compatible native image endpoints
(`/v1/images/generations` for text-to-image and `/v1/images/edits` for
image-to-image editing) using the non-API relay provider
(`nemo-axonhub-openai:gpt-image-2.5-sunburst` by default, with optional
`gpt-image-2.5-flare` fallback).

Note: AxonHub does NOT support SSE streaming on `/v1/images/*`; all requests
are explicitly non-streaming.

Usage via CLI:
    画图 一只戴眼镜看K线的橘猫
    draw --size 1536x1024 --quality high cyberpunk tokyo rain
    改图 把背景换成雪山  (attach or reply with an image)

Usage via Agent:
    {"prompt": "...", "image_urls": [...], "size": "auto", "quality": "medium"}
"""

from __future__ import annotations

import base64
import datetime
import io
import json
import logging
import os
import re
import uuid
from typing import Any

import requests

from agent.vision_tagger import (
    UnsupportedMediaError,
    _fetch_image_bytes,
    _prepare_image,
    _resolve_local_path,
)
from config import backend_config
from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_name = "AI 生图 / 改图"
_command = ["draw", "imagine", "imgen", "画图", "生图", "改图"]
_require_space = True
_man = """使用 AI 生图模型（默认 gpt-image-2.5-sunburst，兼容 2.6）进行文生图或带参考图改图。
用法: {0} [--size auto|1024x1024|1536x1024|1024x1536|宽x高] [--quality low|medium|high|xhigh|max] [--complexity low|medium|high] [--bg transparent] [--format png|jpeg|webp|gif] [--flare] <画面描述>
例如: {0} 一只戴眼镜盯盘看K线的橘猫，赛博朋克风格
例如: 改图 把背景换成富士山樱花（随消息附带图片即可自动进入图生图编辑模式）
"""
_tool_description = (
    "使用 AI 生图模型（默认 gpt-image-2.5-sunburst，兼容 2.6）根据文字描述生成图片（文生图），"
    "或基于用户/上下文中的参考图片进行二次创作与局部修改（图生图/改图）。"
    "当遇到复杂排版、含精确中文字体的海报、信息图、UI原型、商业摄影、多格分镜或精准多图参考改图时，"
    "强烈建议先调用 `skill_gpt_image_prompting` 加载 GPT-Image 2.5/2.6 提示词与参数工程规范，再调用本工具出图。"
    "调用成功后，底层系统会自动把生成的图片随你的最终回复一同发送给用户。"
)
_parameters = {
    "type": "object",
    "properties": {
        "prompt": {
            "type": "string",
            "description": "规格化、具体的画面描述或改图指令（先定用途与画幅，再写场景/机位/光线、主体与具象细节，图中精确文字用双引号包裹，改图需显式声明保持不变的元素）。",
        },
        "image_urls": {
            "type": "array",
            "items": {"type": "string"},
            "description": "可选。图生图/改图时传入的参考图片 URL 或本地 file:/// 路径列表（可从上下文 `[附图/Image Attached]: URL` 获取，最多 4 张）。纯文生图时留空或不传。",
        },
        "size": {
            "type": "string",
            "description": "可选。画幅与分辨率：auto（默认自适应）、1024x1024（方图）、1536x1024（横图）、1024x1536（竖图），或自定义 WIDTHxHEIGHT（宽高为 16 的正倍数）。",
        },
        "quality": {
            "type": "string",
            "enum": ["auto", "low", "medium", "high", "xhigh", "max"],
            "description": "可选。渲染画质：low（快）、medium（默认均衡）、high（精细文字/海报推荐）、xhigh/max（极致细节）、auto。",
        },
        "complexity": {
            "type": "string",
            "enum": ["low", "medium", "high"],
            "description": "可选（GPT-Image 2.6 规划深度，独立于画质）：low（轻量改图/快速迭代）、medium（常规复杂构图）、high（密集信息图/多约束排版）。若底层模型不支持将自动省略。",
        },
        "background": {
            "type": "string",
            "enum": ["auto", "transparent", "opaque"],
            "description": "可选。背景类型：auto（默认）、transparent（透明底 PNG/WebP，适合贴纸/Logo）、opaque（不透明）。",
        },
        "output_format": {
            "type": "string",
            "enum": ["png", "jpeg", "webp", "gif"],
            "description": "可选。输出格式：png（默认）、jpeg、webp，或 gif（2.6 原生动画）。透明底时只能用 png 或 webp。",
        },
        "fast": {
            "type": "boolean",
            "description": "可选。设为 true 时优先使用快速模型（flare），默认 false 使用高画质 sunburst。",
        },
    },
    "required": ["prompt"],
}
_enabled = 1

DEFAULT_PROVIDER = "nemo-axonhub-openai"
DEFAULT_MODEL = "gpt-image-2.5-sunburst"
DEFAULT_FALLBACK_MODEL = "gpt-image-2.5-flare"

VALID_SIZES = {"auto", "1024x1024", "1536x1024", "1024x1536"}
CUSTOM_SIZE_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")
VALID_QUALITIES = {"auto", "low", "medium", "high", "xhigh", "max"}
VALID_COMPLEXITIES = {"low", "medium", "high"}
VALID_BACKGROUNDS = {"auto", "transparent", "opaque"}
VALID_OUTPUT_FORMATS = {"png", "jpeg", "webp", "gif"}
MAX_REF_IMAGES = 4
MAX_CACHED_IMAGES = 200
REF_IMAGE_MAX_DIM = 1536


def _normalize_size(raw: str) -> str:
    val = (raw or "auto").strip().lower()
    if val in VALID_SIZES:
        return val
    m = CUSTOM_SIZE_RE.match(val)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if 256 <= w <= 3840 and 256 <= h <= 3840 and w % 16 == 0 and h % 16 == 0:
            return f"{w}x{h}"
    return "auto"


def _pick_default_provider(providers: dict[str, Any]) -> str:
    """Resolve default OpenAI-compatible relay provider, explicitly avoiding *-api providers."""
    if DEFAULT_PROVIDER in providers:
        return DEFAULT_PROVIDER
    for pname, pdata in providers.items():
        if isinstance(pdata, dict) and pdata.get("type") == "openai" and "api" not in pname.lower():
            return pname
    for pname, pdata in providers.items():
        if isinstance(pdata, dict) and pdata.get("type") == "openai":
            return pname
    return ""


def _split_provider_model(spec: str, default_provider: str, providers: dict[str, Any]) -> tuple[str, str]:
    clean = (spec or "").strip()
    if not clean:
        return "", ""
    if ":" in clean:
        head, tail = clean.split(":", 1)
        if head in providers:
            return head, tail.strip()
    return default_provider, clean


def _resolve_targets(config: dict | None = None, *, fast: bool = False) -> list[tuple[str, str, str, str]]:
    """Return ordered list of `(provider_name, base_url, api_key, model_name)` candidates."""
    cfg = config or {}
    llm_cfg = backend_config.get("llm", {}) or {}
    providers = llm_cfg.get("providers", {}) or {}

    default_provider = str(cfg.get("provider") or _pick_default_provider(providers)).strip()

    primary_spec = str(
        cfg.get("model")
        or llm_cfg.get("image_gen_model")
        or DEFAULT_MODEL
    ).strip()

    if "fallback_model" in cfg:
        fallback_spec = str(cfg.get("fallback_model") or "").strip()
    elif "image_gen_fallback_model" in llm_cfg:
        fallback_spec = str(llm_cfg.get("image_gen_fallback_model") or "").strip()
    else:
        fallback_spec = DEFAULT_FALLBACK_MODEL

    specs = [primary_spec]
    if fallback_spec and fallback_spec != primary_spec:
        specs.append(fallback_spec)

    if fast and len(specs) > 1:
        specs = [specs[1], specs[0]]
    elif fast and "sunburst" in primary_spec.lower():
        flare_spec = re.sub(r"sunburst", "flare", primary_spec, flags=re.IGNORECASE)
        specs = [flare_spec, primary_spec]

    targets: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for spec in specs:
        pname, mname = _split_provider_model(spec, default_provider, providers)
        if not pname or not mname or (pname, mname) in seen:
            continue
        pdata = providers.get(pname)
        if not isinstance(pdata, dict):
            continue
        base_url = str(pdata.get("base_url") or "").strip().rstrip("/")
        api_key = str(pdata.get("api_key") or "").strip()
        if not base_url or not api_key:
            continue
        seen.add((pname, mname))
        targets.append((pname, base_url, api_key, mname))
    return targets


def _parse_args(raw_args: str, attached_imgs: list[str] | None = None) -> dict[str, Any]:
    """Parse structured JSON (Agent) or CLI text with optional flags into normalized params."""
    text = (raw_args or "").strip()
    params: dict[str, Any] = {
        "prompt": "",
        "image_urls": [],
        "size": "auto",
        "quality": "medium",
        "complexity": "",
        "background": "auto",
        "output_format": "",
        "fast": False,
    }

    if text.startswith("{") and text.endswith("}"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                params["prompt"] = str(data.get("prompt") or data.get("query") or "").strip()
                raw_urls = data.get("image_urls")
                if isinstance(raw_urls, str) and raw_urls.strip():
                    params["image_urls"] = [raw_urls.strip()]
                elif isinstance(raw_urls, list):
                    params["image_urls"] = [str(u).strip() for u in raw_urls if str(u).strip()]
                elif data.get("image_url"):
                    params["image_urls"] = [str(data["image_url"]).strip()]
                params["size"] = _normalize_size(str(data.get("size") or "auto"))
                quality = str(data.get("quality") or "medium").strip().lower()
                if quality in VALID_QUALITIES:
                    params["quality"] = quality
                comp = str(data.get("complexity") or "").strip().lower()
                if comp in VALID_COMPLEXITIES:
                    params["complexity"] = comp
                bg = str(data.get("background") or "auto").strip().lower()
                if bg in VALID_BACKGROUNDS:
                    params["background"] = bg
                fmt = str(data.get("output_format") or "").strip().lower()
                if fmt in VALID_OUTPUT_FORMATS:
                    params["output_format"] = fmt
                if params["background"] == "transparent" and params["output_format"] == "jpeg":
                    params["output_format"] = "png"
                params["fast"] = bool(data.get("fast", False))
                return params
        except json.JSONDecodeError:
            pass

    # CLI flag extraction: --size / --quality / --complexity / --bg / --format / --flare / --fast
    remaining = text
    m_size = re.search(r"--size(?:=|\s+)(auto|\d{3,4}x\d{3,4})\b", remaining, re.IGNORECASE)
    if m_size:
        params["size"] = _normalize_size(m_size.group(1))
        remaining = remaining[:m_size.start()] + " " + remaining[m_size.end():]

    m_qual = re.search(r"--quality(?:=|\s+)(auto|low|medium|high|xhigh|max)\b", remaining, re.IGNORECASE)
    if m_qual:
        params["quality"] = m_qual.group(1).lower()
        remaining = remaining[:m_qual.start()] + " " + remaining[m_qual.end():]

    m_comp = re.search(r"--complexity(?:=|\s+)(low|medium|high)\b", remaining, re.IGNORECASE)
    if m_comp:
        params["complexity"] = m_comp.group(1).lower()
        remaining = remaining[:m_comp.start()] + " " + remaining[m_comp.end():]

    m_bg = re.search(r"--(?:bg|background)(?:=|\s+)(auto|transparent|opaque)\b", remaining, re.IGNORECASE)
    if m_bg:
        params["background"] = m_bg.group(1).lower()
        remaining = remaining[:m_bg.start()] + " " + remaining[m_bg.end():]

    m_fmt = re.search(r"--(?:format|output_format)(?:=|\s+)(png|jpeg|webp|gif)\b", remaining, re.IGNORECASE)
    if m_fmt:
        params["output_format"] = m_fmt.group(1).lower()
        remaining = remaining[:m_fmt.start()] + " " + remaining[m_fmt.end():]

    if params["background"] == "transparent" and params["output_format"] == "jpeg":
        params["output_format"] = "png"

    m_fast = re.search(r"--(?:flare|fast)\b", remaining, re.IGNORECASE)
    if m_fast:
        params["fast"] = True
        remaining = remaining[:m_fast.start()] + " " + remaining[m_fast.end():]

    params["prompt"] = re.sub(r"\s+", " ", remaining).strip()
    if attached_imgs:
        params["image_urls"] = [str(u).strip() for u in attached_imgs if str(u).strip()][:MAX_REF_IMAGES]
    return params


def _prepare_reference_images(urls: list[str]) -> list[tuple[str, bytes, str]]:
    """Fetch and strictly normalize reference images into verified PNG/JPEG bytes for `/images/edits`."""
    prepared: list[tuple[str, bytes, str]] = []
    for idx, url in enumerate(urls[:MAX_REF_IMAGES]):
        raw = _fetch_image_bytes(url)
        b64_jpeg, _, _, _ = _prepare_image(
            raw,
            max_dim=REF_IMAGE_MAX_DIM,
            url_hint=url,
            local_path=_resolve_local_path(url),
        )
        img_bytes = base64.b64decode(b64_jpeg)
        prepared.append((f"ref_{idx}.jpg", img_bytes, "image/jpeg"))
    return prepared


def _is_retryable_error(exc: Exception) -> bool:
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else 502
        return status == 429 or status >= 500
    return False


def _format_http_error(exc: Exception) -> str:
    if isinstance(exc, requests.Timeout):
        return "504: nemo: AI 生图请求超时，请稍后再试或尝试 `--flare` / `--quality low`。"
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else 502
        detail = (exc.response.text or "")[:240] if exc.response is not None else ""
        if status == 429:
            return "429: nemo: AI 生图接口触发频率限制，请稍后再试。"
        if status == 400:
            return f"400: nemo: 生图请求被拒绝（可能包含敏感词或参数无效）: {detail or exc}"
        if status in (401, 403):
            return f"{status}: nemo: AI 生图鉴权或权限失败: {detail or exc}"
        return f"502: nemo: AI 生图上游服务异常 (HTTP {status}): {detail or exc}"
    return f"502: nemo: AI 生图网关出现异常: {exc}"


def _extract_image_bytes(resp_json: dict[str, Any], timeout: float = 30.0) -> tuple[bytes, str]:
    """Decode generated image bytes from `b64_json` or download from `url`, returning `(bytes, ext)`."""
    items = resp_json.get("data") or []
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ValueError("生图接口返回中缺少有效图像数据 (data 为空)")

    item = items[0]
    raw_bytes: bytes
    if item.get("b64_json"):
        raw_bytes = base64.b64decode(item["b64_json"])
    elif item.get("url"):
        r = requests.get(item["url"], timeout=timeout)
        r.raise_for_status()
        raw_bytes = r.content
    else:
        raise ValueError(f"生图接口返回既无 b64_json 也无 url: {list(item.keys())}")

    if not raw_bytes:
        raise ValueError("生图接口返回的图像为空 (0 bytes)")

    ext = ".png"
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw_bytes)) as im:
            fmt = (im.format or "PNG").upper()
            ext = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp", "GIF": ".gif"}.get(fmt, ".png")
    except Exception:
        pass
    return raw_bytes, ext


def _save_generated_image(raw_bytes: bytes, ext: str = ".png") -> str:
    """Persist generated image under `data/generated_images/` and opportunistically prune old files."""
    out_dir = os.path.join(os.getcwd(), "data", "generated_images")
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = f"img_{ts}_{uuid.uuid4().hex[:8]}{ext}"
    fpath = os.path.abspath(os.path.join(out_dir, fname))
    with open(fpath, "wb") as f:
        f.write(raw_bytes)

    # Opportunistic retention cleanup so disk doesn't grow unbounded
    try:
        entries = [
            os.path.join(out_dir, n)
            for n in os.listdir(out_dir)
            if os.path.isfile(os.path.join(out_dir, n))
        ]
        if len(entries) > MAX_CACHED_IMAGES:
            entries.sort(key=lambda p: os.path.getmtime(p))
            for stale in entries[: len(entries) - MAX_CACHED_IMAGES]:
                try:
                    os.unlink(stale)
                except OSError:
                    pass
    except Exception:
        pass

    return fpath


def generate_or_edit_image(
    prompt: str,
    *,
    image_urls: list[str] | None = None,
    size: str = "auto",
    quality: str = "medium",
    complexity: str = "",
    background: str = "auto",
    output_format: str = "",
    fast: bool = False,
    config: dict | None = None,
) -> dict[str, Any]:
    """Execute a non-streaming image generation or edit request via AxonHub.

    Returns a dict with keys: `path`, `model`, `provider`, `mode`, `size`, `quality`, `usage`.
    """
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        raise ValueError("400: nemo: 请提供生图或改图描述，例如：画图 一只戴眼镜看K线的橘猫")

    targets = _resolve_targets(config, fast=fast)
    if not targets:
        raise RuntimeError("500: nemo: 未找到可用的生图模型 Provider 配置（默认期望 nemo-axonhub-openai）。")

    ref_files: list[tuple[str, bytes, str]] = []
    if image_urls:
        try:
            ref_files = _prepare_reference_images(image_urls)
        except UnsupportedMediaError as e:
            raise ValueError(f"400: nemo: 参考图片格式不支持或无法解析：{e}") from e
        except FileNotFoundError as e:
            raise ValueError(f"404: nemo: 参考图片不存在：{e}") from e
        except Exception as e:
            raise RuntimeError(f"502: nemo: 下载参考图片失败：{e}") from e

    mode = "edit" if ref_files else "generate"
    llm_timeout = float((backend_config.get("llm", {}) or {}).get("timeout", 300))
    req_timeout = (min(30.0, llm_timeout), max(180.0, llm_timeout))
    effective_fmt = output_format
    if background == "transparent" and effective_fmt == "jpeg":
        effective_fmt = "png"

    last_exc: Exception | None = None
    for idx, (pname, base_url, api_key, model_name) in enumerate(targets):
        endpoint_base = base_url if base_url.endswith("/v1") else f"{base_url}/v1"
        headers = {"Authorization": f"Bearer {api_key}"}

        logger.info(
            "Executing image_gen (%s) via %s:%s (size=%s, quality=%s, complexity=%s, refs=%d) prompt=%r",
            mode, pname, model_name, size, quality, complexity or "-", len(ref_files), clean_prompt[:120],
        )

        try:
            if mode == "generate":
                url = f"{endpoint_base}/images/generations"
                payload: dict[str, Any] = {
                    "model": model_name,
                    "prompt": clean_prompt,
                    "n": 1,
                    "quality": quality,
                }
                if size != "auto":
                    payload["size"] = size
                if complexity:
                    payload["complexity"] = complexity
                if background != "auto":
                    payload["background"] = background
                if effective_fmt:
                    payload["output_format"] = effective_fmt
                resp = requests.post(
                    url,
                    headers={**headers, "Content-Type": "application/json"},
                    json=payload,
                    timeout=req_timeout,
                )
                # Auto-retry without 2.6-only `complexity` if a 2.5 upstream rejects it with 400
                if resp.status_code == 400 and "complexity" in resp.text.lower() and "complexity" in payload:
                    logger.warning("complexity unsupported for %s, retrying without complexity.", model_name)
                    retry_payload = {k: v for k, v in payload.items() if k != "complexity"}
                    resp = requests.post(
                        url,
                        headers={**headers, "Content-Type": "application/json"},
                        json=retry_payload,
                        timeout=req_timeout,
                    )
            else:
                url = f"{endpoint_base}/images/edits"
                form_data: dict[str, str] = {
                    "model": model_name,
                    "prompt": clean_prompt,
                    "n": "1",
                    "quality": quality,
                }
                if size != "auto":
                    form_data["size"] = size
                if complexity:
                    form_data["complexity"] = complexity
                if background != "auto":
                    form_data["background"] = background
                if effective_fmt:
                    form_data["output_format"] = effective_fmt
                field_name = "image" if len(ref_files) == 1 else "image[]"
                files_param = [(field_name, f_tuple) for f_tuple in ref_files]
                resp = requests.post(
                    url,
                    headers=headers,
                    data=form_data,
                    files=files_param,
                    timeout=req_timeout,
                )
                if resp.status_code == 400 and "complexity" in resp.text.lower() and "complexity" in form_data:
                    logger.warning("complexity unsupported for %s edit, retrying without complexity.", model_name)
                    retry_form = {k: v for k, v in form_data.items() if k != "complexity"}
                    resp = requests.post(
                        url,
                        headers=headers,
                        data=retry_form,
                        files=files_param,
                        timeout=req_timeout,
                    )

            if resp.status_code != 200:
                logger.warning("Image API error (%s:%s): HTTP %d %s", pname, model_name, resp.status_code, resp.text[:300])
            resp.raise_for_status()

            resp_json = resp.json()
            raw_bytes, ext = _extract_image_bytes(resp_json)
            saved_path = _save_generated_image(raw_bytes, ext=ext)

            actual_size = str((resp_json.get("data") or [{}])[0].get("size") or resp_json.get("size") or size)
            return {
                "path": saved_path,
                "model": model_name,
                "provider": pname,
                "mode": mode,
                "size": actual_size,
                "quality": quality,
                "usage": resp_json.get("usage"),
            }
        except Exception as e:
            last_exc = e
            has_next = idx + 1 < len(targets)
            if has_next and _is_retryable_error(e):
                logger.warning(
                    "image_gen model %s failed (%s), falling back to %s...",
                    model_name, e, targets[idx + 1][3],
                )
                continue
            raise

    raise last_exc if last_exc else RuntimeError("502: nemo: 生图失败，未收到上游响应。")


@generic_exception_handler
def bot_execute(message: Message, config: dict) -> None:
    is_agent = bool(getattr(message.request, "is_agent", False))
    attached_imgs = list(getattr(message.request, "imgs", None) or [])
    parsed = _parse_args(message.request.args or "", attached_imgs=None if is_agent else attached_imgs)

    prompt = parsed["prompt"]
    if not prompt:
        message.reply("400: nemo: 请提供画面描述，例如：画图 一只戴眼镜看K线的橘猫")
        return

    image_urls = parsed["image_urls"]
    # If direct command is "改图" with no attached image, let the user know clearly
    cmd = (getattr(message.request, "command", "") or "").strip().lower()
    if cmd == "改图" and not image_urls and not is_agent:
        message.reply("400: nemo: 使用「改图」指令时请随消息附带至少一张参考图，或直接 @我 引用图片说明修改要求。")
        return

    try:
        res = generate_or_edit_image(
            prompt,
            image_urls=image_urls,
            size=parsed["size"],
            quality=parsed["quality"],
            complexity=parsed["complexity"],
            background=parsed["background"],
            output_format=parsed["output_format"],
            fast=parsed["fast"],
            config=config,
        )
    except ValueError as e:
        msg_str = str(e)
        if re.match(r"^\d{3}: nemo: ", msg_str):
            message.reply(msg_str)
        else:
            message.reply(f"400: nemo: {msg_str}")
        return
    except RuntimeError as e:
        msg_str = str(e)
        if re.match(r"^\d{3}: nemo: ", msg_str):
            message.reply(msg_str)
        else:
            message.reply(f"502: nemo: {msg_str}")
        return
    except Exception as e:
        logger.warning("image_gen execution failed: %s", e)
        message.reply(_format_http_error(e))
        return

    mode_label = "图生图编辑" if res["mode"] == "edit" else "文生图"
    summary = f"已完成{mode_label}（模型: {res['model']}，尺寸: {res['size']}，画质: {res['quality']}）"

    message.payload = {
        "prompt": prompt,
        "mode": res["mode"],
        "model": res["model"],
        "provider": res["provider"],
        "size": res["size"],
        "quality": res["quality"],
        "image_local_path": res["path"],
        "usage": res.get("usage"),
    }
    message.reply(summary, photo_url=res["path"])


if __name__ == "__main__":
    pass
