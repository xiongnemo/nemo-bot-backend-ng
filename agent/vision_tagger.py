"""
Asynchronous Vision Tagger

Runs in the background to automatically fetch and describe images using the configured vision model.
Results are cached in StateStore with multi-layer deduplication (URL -> SHA256 -> perceptual dHash)
and local image resizing (max 1024px) to minimize token consumption on repeated memes/stickers and
high-resolution screenshots.

All media payloads are strictly normalized and validated into verified JPEG bytes before being sent
to any Vision LLM. Video / animation formats (e.g. Telegram MP4 GIFs, WebM video stickers) have a
representative keyframe extracted via ffmpeg; unreadable or non-visual payloads (HTML error pages,
TGS Lottie archives, PDFs, corrupt bytes) are rejected pre-flight so upstream APIs never receive
invalid_image_format / Unable to process input image 400 errors.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import shutil
import subprocess
import tempfile
from urllib.parse import urlparse
from urllib.request import url2pathname

import requests

from config import backend_config
from nemollm.registry import get_registry
from nemollm.types import ChatMessage

logger = logging.getLogger(__name__)

DEFAULT_MAX_IMAGE_DIM = 1024
LOW_DETAIL_MAX_DIM = 256
_TRIVIAL_DHASHES = {"", "0000000000000000", "ffffffffffffffff"}
_FFMPEG_TIMEOUT_SECONDS = 15

_NON_VISUAL_EXTENSIONS = {
    ".tgs", ".pdf", ".zip", ".apk", ".rar", ".7z", ".tar", ".gz",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".json", ".xml", ".html", ".htm", ".csv", ".md", ".log",
    ".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac", ".aac", ".mid", ".midi",
}
_FFMPEG_MEDIA_EXTENSIONS = {
    ".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v", ".gifv", ".3gp", ".flv", ".wmv",
    ".heic", ".heif", ".avif", ".jxl",
}


class UnsupportedMediaError(ValueError):
    """Raised when fetched bytes cannot be decoded into a Vision-API-compatible image."""


VISION_TAG_PROMPT = (
    "请准确、简明地分析这张图片：\n"
    "1. 如果图片中有清晰可读的文字/截图内容（如聊天记录、数据图表、新闻、代码、报错、账单等），请完整准确地提取文字与关键数值；\n"
    "2. 用不超过 150 字的简洁中文概括主要画面内容、主体人物/物体、场景与风格，不要过度发散或凑字数。"
)


def _resolve_local_path(url: str) -> str | None:
    """Resolve a file:// URI or plain filesystem path, returning None for remote/data URIs."""
    if url.startswith(("http://", "https://", "base64://", "data:")):
        return None
    if url.startswith("file://"):
        p = urlparse(url)
        return url2pathname(p.path)
    return url


def _extract_url_ext(url_hint: str) -> str:
    """Return the lower-cased file extension from a URL or path hint, ignoring query/fragment."""
    if not url_hint or url_hint.startswith(("base64://", "data:")):
        return ""
    parsed_path = urlparse(url_hint).path if "://" in url_hint else url_hint
    return os.path.splitext(parsed_path)[1].lower()


def _detect_non_visual_reason(raw_bytes: bytes, url_hint: str = "") -> str | None:
    """Fast-reject payloads that are definitely not visual images/videos."""
    if not raw_bytes:
        return "空文件 (0 bytes)"

    head = raw_bytes[:64]
    stripped = head.lstrip()
    lower_stripped = stripped.lower()

    if lower_stripped.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<?xml", b"<error")):
        return "HTML/XML 文本响应（非图片）"
    if stripped.startswith((b"{", b"[")) and all(b >= 9 for b in stripped[:32]):
        return "JSON/文本响应（非图片）"
    if head.startswith(b"%PDF-"):
        return "PDF 文档"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "ZIP/APK/Office 压缩包"
    if head.startswith(b"\x1f\x8b"):
        return "GZIP/TGS 矢量贴纸（Vision API 不支持）"
    if head.startswith((b"ID3", b"fLaC", b"MThd")) or (
        len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    ):
        return "纯音频文件"

    ext = _extract_url_ext(url_hint)
    if ext in _NON_VISUAL_EXTENSIONS:
        return f"非视觉文件类型 ({ext})"
    return None


def _looks_like_video_or_ffmpeg_media(raw_bytes: bytes, url_hint: str = "") -> bool:
    """Return True when raw_bytes or url_hint indicates a video/animation/exotic visual format."""
    if len(raw_bytes) >= 12 and raw_bytes[4:8] == b"ftyp":
        # ISO-BMFF container: MP4, M4V, MOV, 3GP, HEIC, HEIF, AVIF
        brand = raw_bytes[8:12]
        if brand in (b"M4A ", b"M4B ", b"M4P "):
            return False
        return True
    if raw_bytes.startswith(b"\x1a\x45\xdf\xa3"):
        # Matroska / WebM (e.g., Telegram video stickers)
        return True
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"AVI ":
        return True
    if raw_bytes.startswith(b"FLV\x01"):
        return True
    if raw_bytes.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"):
        return True

    return _extract_url_ext(url_hint) in _FFMPEG_MEDIA_EXTENSIONS


def _extract_video_frame_png(
    raw_bytes: bytes,
    local_path: str | None = None,
    url_hint: str = "",
) -> bytes:
    """Extract a single representative PNG frame from a video/animation using ffmpeg."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise UnsupportedMediaError("无法解析视频/动图：系统未安装 ffmpeg")

    tmp_path: str | None = None
    input_path: str
    if local_path and os.path.isfile(local_path) and os.path.getsize(local_path) == len(raw_bytes):
        input_path = local_path
    else:
        ext = _extract_url_ext(url_hint)
        if not ext or len(ext) > 10:
            ext = ".mp4"
        fd, tmp_path = tempfile.mkstemp(prefix="nemo_vision_", suffix=ext)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw_bytes)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        input_path = tmp_path

    try:
        # First try ffmpeg's thumbnail filter (picks the most visually informative frame out of the
        # first 24 frames, avoiding black/blank fade-in frames); fall back to the first decoded frame.
        attempts = (
            [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-i", input_path,
             "-vf", "thumbnail=24", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
            [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-i", input_path,
             "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
        )
        last_err = ""
        for cmd in attempts:
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    timeout=_FFMPEG_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise UnsupportedMediaError(f"ffmpeg 抽帧超时 (>{_FFMPEG_TIMEOUT_SECONDS}s)") from exc
            except OSError as exc:
                raise UnsupportedMediaError(f"调用 ffmpeg 失败: {exc}") from exc

            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
            last_err = proc.stderr.decode("utf-8", errors="ignore").strip()[:200]

        raise UnsupportedMediaError(f"ffmpeg 未能提取有效视频帧 ({last_err or '无视频流'})")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _fetch_image_bytes(url: str) -> bytes:
    """Download or read raw image bytes from HTTP(S), data URI, base64://, or local file."""
    if url.startswith("base64://"):
        raw = base64.b64decode(url[9:])
    elif url.startswith("data:") and ";base64," in url:
        raw = base64.b64decode(url.split(";base64,", 1)[1])
    elif url.startswith("http://") or url.startswith("https://"):
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        r = requests.get(url, headers=headers, timeout=15)
        r.raise_for_status()
        raw = r.content
    else:
        local_path = _resolve_local_path(url) or url

        if not os.path.exists(local_path):
            raise FileNotFoundError(f"本地文件不存在: {local_path}")

        with open(local_path, "rb") as f:
            raw = f.read()

    if len(raw) == 0:
        raise UnsupportedMediaError("图片/媒体文件为 0 字节")
    return raw


def _compute_dhash(img) -> str:
    """Compute a 64-bit difference hash (dHash) via Pillow for re-encoded meme/sticker dedup."""
    from PIL import Image
    gray = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = list(gray.get_flattened_data()) if hasattr(gray, "get_flattened_data") else list(gray.getdata())
    bits = 0
    for row in range(8):
        row_start = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return f"{bits:016x}"


def _flatten_to_rgb(img):
    """Convert any Pillow image mode (RGBA/LA/P+transparency/CMYK/I;16/etc.) cleanly to RGB."""
    from PIL import Image

    if img.mode in ("RGBA", "LA", "RGBa") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _select_best_pil_frame(img):
    """Select a representative frame from an animated GIF/WebP (avoiding blank frame 0 when possible)."""
    n_frames = getattr(img, "n_frames", 1)
    if not getattr(img, "is_animated", False) or n_frames <= 1:
        img.load()
        return img

    first_frame = None
    max_probe = min(n_frames, 8)
    for idx in range(max_probe):
        try:
            img.seek(idx)
            frame_rgb = _flatten_to_rgb(img.copy())
            if first_frame is None:
                first_frame = frame_rgb
            if _compute_dhash(frame_rgb) not in _TRIVIAL_DHASHES:
                return frame_rgb
        except EOFError:
            break
        except Exception:
            break

    if first_frame is not None:
        return first_frame
    img.seek(0)
    img.load()
    return img


def _encode_pil_image(img, max_dim: int = DEFAULT_MAX_IMAGE_DIM) -> tuple[str, str, str]:
    """Normalize a decoded Pillow Image into verified base64 JPEG + dHash + detail tier."""
    from PIL import Image, ImageOps

    selected = _select_best_pil_frame(img)
    try:
        selected = ImageOps.exif_transpose(selected)
    except Exception:
        pass

    if selected.width <= 0 or selected.height <= 0:
        raise UnsupportedMediaError(f"图片尺寸无效: {selected.size}")

    orig_max = max(selected.width, selected.height)
    detail = "low" if orig_max <= LOW_DETAIL_MAX_DIM else "auto"

    rgb = _flatten_to_rgb(selected)
    dhash_hex = _compute_dhash(rgb)

    if orig_max > max_dim:
        rgb = rgb.copy()
        rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=85, optimize=True)
    jpeg_bytes = buf.getvalue()
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        raise UnsupportedMediaError("JPEG 编码输出校验失败")

    b64_jpeg = base64.b64encode(jpeg_bytes).decode("utf-8")
    return b64_jpeg, dhash_hex, detail


def _prepare_image(
    raw_bytes: bytes,
    max_dim: int = DEFAULT_MAX_IMAGE_DIM,
    *,
    url_hint: str = "",
    local_path: str | None = None,
) -> tuple[str, str, str, str]:
    """Normalize and strictly validate media bytes into a Vision-API-safe JPEG.

    Supports standard static/animated images via Pillow as well as video/animation
    formats (e.g. Telegram MP4 GIFs, WebM video stickers, HEIC/AVIF) via ffmpeg
    keyframe extraction. Never falls back to raw unverified bytes.

    Returns:
        `(b64_jpeg, sha256_hex, dhash_hex, detail)` where `detail` is `"low"` for
        tiny stickers/icons (<=256px) and `"auto"` otherwise.

    Raises:
        UnsupportedMediaError: if the payload cannot be decoded into a valid image.
    """
    if not raw_bytes:
        raise UnsupportedMediaError("图片/媒体文件为 0 字节")

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()

    from PIL import Image

    pil_err: Exception | None = None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            b64_jpeg, dhash_hex, detail = _encode_pil_image(img, max_dim=max_dim)
            return b64_jpeg, sha256_hex, dhash_hex, detail
    except UnsupportedMediaError:
        raise
    except Exception as exc:
        pil_err = exc

    # Fast-reject guaranteed non-visual payloads (HTML error pages, PDFs, ZIPs, TGS, audio)
    non_visual = _detect_non_visual_reason(raw_bytes, url_hint=url_hint)
    if non_visual:
        raise UnsupportedMediaError(non_visual) from pil_err

    # Fallback: extract representative frame from video/animation/exotic media via ffmpeg
    if _looks_like_video_or_ffmpeg_media(raw_bytes, url_hint=url_hint):
        frame_png = _extract_video_frame_png(raw_bytes, local_path=local_path, url_hint=url_hint)
        try:
            with Image.open(io.BytesIO(frame_png)) as frame_img:
                b64_jpeg, dhash_hex, detail = _encode_pil_image(frame_img, max_dim=max_dim)
                logger.info(
                    "[VisionTagger] Extracted keyframe via ffmpeg for %s (%dx%d, detail=%s)",
                    url_hint or "<bytes>",
                    frame_img.width,
                    frame_img.height,
                    detail,
                )
                return b64_jpeg, sha256_hex, dhash_hex, detail
        except UnsupportedMediaError:
            raise
        except Exception as exc:
            raise UnsupportedMediaError(f"ffmpeg 抽帧结果无法解析为有效图片: {exc}") from exc

    raise UnsupportedMediaError(f"不支持或已损坏的图片格式 ({pil_err})") from pil_err


def prepare_media_for_vision(
    url: str,
    max_dim: int = DEFAULT_MAX_IMAGE_DIM,
) -> tuple[str, str]:
    """Fetch, validate, and normalize a media URL into `(data_uri, detail)` for Vision LLMs."""
    raw = _fetch_image_bytes(url)
    b64_jpeg, _, _, detail = _prepare_image(
        raw,
        max_dim=max_dim,
        url_hint=url,
        local_path=_resolve_local_path(url),
    )
    return f"data:image/jpeg;base64,{b64_jpeg}", detail


def _fetch_image_as_base64(url: str, max_dim: int = DEFAULT_MAX_IMAGE_DIM) -> str:
    """Download or read media and return its strictly validated, JPEG-normalized base64 string."""
    raw = _fetch_image_bytes(url)
    b64_img, _, _, _ = _prepare_image(
        raw,
        max_dim=max_dim,
        url_hint=url,
        local_path=_resolve_local_path(url),
    )
    return b64_img


def async_tag_images(urls: list[str], message_id: str, state_store):
    """
    Background job to tag multiple images with URL + SHA256 + perceptual dHash dedup.
    """
    if not urls:
        return

    from runtime import context
    sys_ctrl = getattr(context, "system_control", None)
    if sys_ctrl and not sys_ctrl.is_tagging_enabled():
        logger.info("[VisionTagger] Background image tagging is disabled by system_control. Silently skipping.")
        return

    llm_cfg = backend_config.get("llm", {})
    vision_model_str = llm_cfg.get("vision_model")
    if not vision_model_str:
        return

    try:
        registry = get_registry()
    except RuntimeError:
        return

    # Deduplicate identical URLs while preserving order (e.g. duplicate thumbnails from Telegram GIFs)
    unique_urls = list(dict.fromkeys(u for u in urls if u))
    if not unique_urls:
        return

    vision_models = vision_model_str if isinstance(vision_model_str, list) else [vision_model_str]
    prepared_cache: dict[str, tuple[str, str, str]] = {}  # url -> (b64_img, sha256_hex, detail)

    for url in unique_urls:
        # Layer 1 cache: exact URL hit (skips download completely)
        existing = state_store.get("img_tags", "global", url)
        if existing:
            continue

        logger.info(f"Background tagging started for {url}")

        try:
            raw_bytes = _fetch_image_bytes(url)
        except Exception as e:
            logger.warning(f"Failed to fetch image for background tagging: {e}")
            continue

        # Layer 2 cache: exact content SHA256 hit BEFORE decoding/ffmpeg (catches QQ rkey rotation & repeated MP4 GIFs)
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        cached_tag = state_store.get("img_tags", "sha256", sha256_hex)
        if cached_tag:
            state_store.set("img_tags", "global", url, cached_tag)
            logger.info("[VisionTagger] SHA256 cache hit for %s (%s); skipped Vision LLM.", url, sha256_hex[:12])
            continue

        try:
            b64_img, sha256_hex, dhash_hex, detail = _prepare_image(
                raw_bytes,
                url_hint=url,
                local_path=_resolve_local_path(url),
            )
            prepared_cache[url] = (b64_img, sha256_hex, detail)
        except UnsupportedMediaError as e:
            logger.info("[VisionTagger] Skipping unsupported media %s: %s", url, e)
            continue
        except Exception as e:
            logger.warning(f"Failed to prepare image for background tagging ({url}): {e}")
            continue

        # Layer 3 cache: perceptual dHash hit (catches re-compressed memes/stickers/keyframes)
        if dhash_hex and dhash_hex not in _TRIVIAL_DHASHES:
            dhash_tag = state_store.get("img_tags", "dhash", dhash_hex)
            if dhash_tag:
                state_store.set("img_tags", "global", url, dhash_tag)
                state_store.set("img_tags", "sha256", sha256_hex, dhash_tag)
                logger.info("[VisionTagger] dHash cache hit for %s (%s); skipped Vision LLM.", url, dhash_hex)
                continue

        data_uri = f"data:image/jpeg;base64,{b64_img}"
        img_part = {"type": "image_url", "image_url": {"url": data_uri, "detail": detail}}
        chat_msg = ChatMessage(
            role="user",
            content=[
                {"type": "text", "text": VISION_TAG_PROMPT},
                img_part,
            ],
        )

        tagged = False
        for v_model_str in vision_models:
            parts = v_model_str.split(":", 1)
            provider_name, actual_model = parts if len(parts) == 2 else ("openai", v_model_str)

            client = registry.providers.get(provider_name)
            if not client:
                continue

            try:
                response = client.chat(
                    model=actual_model,
                    messages=[chat_msg],
                    temperature=0.3,
                )
                if response and response.text:
                    tag_result = response.text.strip()
                    state_store.set("img_tags", "global", url, tag_result)
                    state_store.set("img_tags", "sha256", sha256_hex, tag_result)
                    if dhash_hex and dhash_hex not in _TRIVIAL_DHASHES:
                        state_store.set("img_tags", "dhash", dhash_hex, tag_result)
                    logger.info(f"Successfully tagged {url} using {v_model_str} (detail={detail}). Content:\n{tag_result}")
                    tagged = True
                    break
            except Exception as e:
                logger.warning(f"Failed to tag {url} using {v_model_str}: {e}")

        if not tagged:
            logger.warning(f"All vision models failed to tag {url}")

    # If there are multiple distinct images, generate an overall summary
    if len(unique_urls) > 1 and message_id:
        existing_summary = state_store.get("img_tags", "summary", message_id)
        if existing_summary:
            return

        summary_prompt = "以下是同一条消息中的多张图片。请结合所有的图片内容，用简洁中文（200字以内）给出这组图片的整体总结，指出它们之间的联系和核心主题。"
        content_parts = [{"type": "text", "text": summary_prompt}]

        seen_shas: set[str] = set()
        valid_count = 0
        for url in unique_urls:
            try:
                if url in prepared_cache:
                    b64_img, sha_hex, detail = prepared_cache[url]
                else:
                    b64_img, sha_hex, _, detail = _prepare_image(
                        _fetch_image_bytes(url),
                        url_hint=url,
                        local_path=_resolve_local_path(url),
                    )
                if sha_hex in seen_shas:
                    continue
                seen_shas.add(sha_hex)
                data_uri = f"data:image/jpeg;base64,{b64_img}"
                content_parts.append({"type": "image_url", "image_url": {"url": data_uri, "detail": detail}})
                valid_count += 1
            except UnsupportedMediaError as e:
                logger.info("[VisionTagger] Skipping unsupported media in summary (%s): %s", url, e)
                continue
            except Exception:
                continue

        if valid_count < 2:
            return

        logger.info(f"Background summarizing {valid_count} images for message {message_id}")
        summary_msg = ChatMessage(role="user", content=content_parts)

        for v_model_str in vision_models:
            parts = v_model_str.split(":", 1)
            provider_name, actual_model = parts if len(parts) == 2 else ("openai", v_model_str)
            client = registry.providers.get(provider_name)
            if not client:
                continue

            try:
                response = client.chat(
                    model=actual_model,
                    messages=[summary_msg],
                    temperature=0.3,
                )
                if response and response.text:
                    summary_result = response.text.strip()
                    state_store.set("img_tags", "summary", message_id, summary_result)
                    logger.info(f"Successfully summarized message {message_id} using {v_model_str}")
                    break
            except Exception as e:
                logger.warning(f"Failed to summarize message {message_id} using {v_model_str}: {e}")
