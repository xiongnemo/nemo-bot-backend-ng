"""
AvatarCache — Persistent local caching of user avatars across platforms (QQ / Telegram / Discord).

Stores normalized JPEG/PNG avatars under `data/avatars/{platform}_{user_id}.jpg`
and tracks metadata (local_path, file_url, sha256, dimensions, fetched_at) in StateStore.
Provides:
  - O(1) non-blocking `maybe_cache_async()` hook for message ingest (fetches at most once per TTL)
  - On-demand `ensure_cached()` with optional `force_refresh=True`
  - Safe `file:///` URI compatible with both `vision_analyze` and `image_gen`
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from config import backend_config, get_platform
from store.state_store import StateStore

logger = logging.getLogger(__name__)

DEFAULT_AVATAR_DIR = os.path.join("data", "avatars")
DEFAULT_PASSIVE_TTL_SECONDS = 1800.0  # 30 min passive background conditional revalidation (304 = 0 bytes)
DEFAULT_ONDEMAND_TTL_SECONDS = 60.0   # 60s soft skip on explicit get_avatar, then conditional 304 check
AVATAR_NS = "avatar_cache"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "image/*,*/*;q=0.8",
}


def _safe_id(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-]", "_", str(raw or "").strip())


def _path_to_file_url(abs_path: str) -> str:
    return Path(abs_path).resolve().as_uri()


def _normalize_avatar_bytes(raw_bytes: bytes, max_dim: int = 640) -> tuple[bytes, int, int, str]:
    """Validate and normalize avatar image into clean RGB JPEG (or PNG if transparent) bytes."""
    with Image.open(io.BytesIO(raw_bytes)) as im:
        # Take first frame if animated GIF/WEBP
        if getattr(im, "is_animated", False):
            try:
                im.seek(0)
            except Exception:
                pass
        im.load()
        if max(im.width, im.height) > max_dim:
            im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        w, h = im.size
        buf = io.BytesIO()
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            out_im = im.convert("RGBA")
            bg = Image.new("RGB", out_im.size, (255, 255, 255))
            bg.paste(out_im, mask=out_im.split()[-1])
            bg.save(buf, format="JPEG", quality=92, optimize=True)
        else:
            im.convert("RGB").save(buf, format="JPEG", quality=92, optimize=True)
        return buf.getvalue(), w, h, "JPEG"


class _NotModified(Exception):
    """Internal signal that upstream avatar has not changed (HTTP 304 or matching remote ID)."""


def _fetch_qq_avatar(
    user_id: str,
    *,
    last_modified: str = "",
    etag: str = "",
    timeout: float = 8.0,
) -> tuple[bytes, str, dict[str, str]]:
    """Fetch QQ 640x640 avatar with conditional `If-Modified-Since`/`If-None-Match` (`304` = 0 bytes)."""
    uid = str(user_id).strip()
    if not uid or not uid.isdigit():
        raise ValueError(f"无效的 QQ 号: {user_id}")
    urls = [
        f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=640",
        f"http://q.qlogo.cn/headimg_dl?dst_uin={uid}&spec=640&img_type=jpg",
    ]
    req_headers = dict(_HEADERS)
    if last_modified:
        req_headers["If-Modified-Since"] = last_modified
    if etag:
        req_headers["If-None-Match"] = etag

    last_err: Exception | None = None
    for idx, url in enumerate(urls):
        try:
            r = requests.get(url, headers=req_headers if idx == 0 else _HEADERS, timeout=timeout)
            if r.status_code == 304:
                raise _NotModified()
            if r.status_code == 200 and len(r.content) > 200:
                meta = {
                    "last_modified": str(r.headers.get("Last-Modified") or ""),
                    "etag": str(r.headers.get("ETag") or ""),
                }
                return r.content, url, meta
        except _NotModified:
            raise
        except Exception as e:
            last_err = e
    raise RuntimeError(f"获取 QQ 头像失败 ({uid}): {last_err or 'empty response'}")


def _fetch_telegram_avatar(
    user_id: str,
    *,
    prev_remote_id: str = "",
    timeout: float = 10.0,
) -> tuple[bytes, str, dict[str, str]]:
    tg_cfg = (backend_config.get("message_backend") or {}).get("telegram") or {}
    endpoint = str(tg_cfg.get("endpoint") or "https://api.telegram.org/bot").rstrip("/")
    token = str(tg_cfg.get("token") or "").strip()
    if not token:
        raise RuntimeError("Telegram bot token 未配置，无法拉取头像")
    uid = str(user_id).strip()
    uid_val: int | str = int(uid) if uid.lstrip("-").isdigit() else uid

    r = requests.get(
        f"{endpoint}{token}/getUserProfilePhotos",
        params={"user_id": uid_val, "limit": 1},
        timeout=timeout,
    )
    data = r.json()
    photos = (data.get("result") or {}).get("photos") or []
    if not photos or not photos[0]:
        raise FileNotFoundError(f"Telegram 用户 {uid} 未设置公开头像")
    best_photo = photos[0][-1]
    file_id = best_photo.get("file_id")
    remote_id = str(best_photo.get("file_unique_id") or file_id or "")
    if prev_remote_id and remote_id and remote_id == prev_remote_id:
        raise _NotModified()

    rf = requests.get(f"{endpoint}{token}/getFile", params={"file_id": file_id}, timeout=timeout).json()
    file_path = (rf.get("result") or {}).get("file_path")
    if not file_path:
        raise RuntimeError(f"Telegram getFile 未返回路径: {rf}")

    if endpoint.endswith("/bot"):
        file_base = endpoint[:-4] + "/file/bot"
    else:
        file_base = "https://api.telegram.org/file/bot"
    dl_url = f"{file_base}{token}/{file_path}"
    img_r = requests.get(dl_url, timeout=timeout)
    img_r.raise_for_status()
    return img_r.content, f"telegram://user/{uid}/{file_path}", {"remote_id": remote_id}


def _fetch_discord_avatar(
    user_id: str,
    *,
    prev_remote_id: str = "",
    timeout: float = 10.0,
) -> tuple[bytes, str, dict[str, str]]:
    dc_cfg = (backend_config.get("message_backend") or {}).get("discord") or {}
    endpoint = str(dc_cfg.get("endpoint") or "https://discord.com/api/v10").rstrip("/")
    token = str(dc_cfg.get("token") or "").strip()
    proxy = str(dc_cfg.get("proxy") or "").strip()
    if not token:
        raise RuntimeError("Discord bot token 未配置，无法拉取头像")
    proxies = {"http": proxy, "https": proxy} if proxy else None
    headers = {"Authorization": f"Bot {token}", "User-Agent": "NemoBot (1.0)"}

    r = requests.get(f"{endpoint}/users/{user_id}", headers=headers, proxies=proxies, timeout=timeout)
    r.raise_for_status()
    u = r.json()
    avatar_hash = str(u.get("avatar") or "")
    remote_id = avatar_hash or f"default:{(int(user_id) >> 22) % 6 if str(user_id).isdigit() else 0}"
    if prev_remote_id and remote_id == prev_remote_id:
        raise _NotModified()

    if avatar_hash:
        ext = "gif" if avatar_hash.startswith("a_") else "png"
        url = f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=512"
    else:
        idx = (int(user_id) >> 22) % 6 if str(user_id).isdigit() else 0
        url = f"https://cdn.discordapp.com/embed/avatars/{idx}.png"

    img_r = requests.get(url, headers=_HEADERS, proxies=proxies, timeout=timeout)
    img_r.raise_for_status()
    return img_r.content, url, {"remote_id": remote_id}


class AvatarCache:
    """Thread-safe persistent user avatar cache with passive ingest hooks."""

    def __init__(self, state_store: StateStore, cache_dir: str = DEFAULT_AVATAR_DIR):
        self.state_store = state_store
        self.cache_dir = os.path.abspath(cache_dir)
        os.makedirs(self.cache_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._inflight: set[tuple[str, str]] = set()
        self._recent_checked: dict[tuple[str, str], float] = {}

    def _avatar_path(self, platform: str, user_id: str) -> str:
        return os.path.join(self.cache_dir, f"{_safe_id(platform)}_{_safe_id(user_id)}.jpg")

    def get_cached(self, frontend: str, user_id: str) -> dict[str, Any] | None:
        platform = get_platform(frontend)
        uid = str(user_id or "").strip()
        if not uid:
            return None
        rec = self.state_store.get(AVATAR_NS, platform, uid)
        if isinstance(rec, dict) and rec.get("local_path") and os.path.exists(rec["local_path"]):
            return rec
        return None

    def ensure_cached(
        self,
        frontend: str,
        user_id: str,
        user_name: str = "",
        *,
        force_refresh: bool = False,
        ttl_seconds: float = DEFAULT_ONDEMAND_TTL_SECONDS,
    ) -> dict[str, Any]:
        """Return fresh avatar metadata, using zero-body conditional revalidation (`304 Not Modified` / remote ID)
        when past `ttl_seconds`, and automatically invalidating stale vision tags if the avatar changed."""
        platform = get_platform(frontend)
        uid = str(user_id or "").strip()
        if not uid:
            raise ValueError("user_id 不能为空")

        now = time.time()
        existing = self.get_cached(frontend, uid)
        if existing and not force_refresh:
            age = now - float(existing.get("fetched_at") or 0.0)
            if age < ttl_seconds:
                if user_name and existing.get("user_name") != user_name:
                    existing = {**existing, "user_name": user_name}
                    self.state_store.set(AVATAR_NS, platform, uid, existing)
                return {**existing, "cache_hit": True, "revalidated": False, "avatar_changed": False}

        # Conditional headers / remote IDs from existing cache (skipped only on force_refresh=True)
        prev_lm = "" if force_refresh else str((existing or {}).get("last_modified") or "")
        prev_etag = "" if force_refresh else str((existing or {}).get("etag") or "")
        prev_rid = "" if force_refresh else str((existing or {}).get("remote_id") or "")

        try:
            if platform == "qq":
                raw_bytes, src_url, up_meta = _fetch_qq_avatar(uid, last_modified=prev_lm, etag=prev_etag)
            elif platform == "telegram":
                raw_bytes, src_url, up_meta = _fetch_telegram_avatar(uid, prev_remote_id=prev_rid)
            elif platform == "discord":
                raw_bytes, src_url, up_meta = _fetch_discord_avatar(uid, prev_remote_id=prev_rid)
            else:
                raise ValueError(f"当前平台 ({platform}) 暂不支持自动拉取头像")
        except _NotModified:
            # Zero-byte 304 / unchanged remote avatar ID: bump timestamp & reuse local file + vision tag!
            updated = {
                **(existing or {}),
                "user_name": user_name or (existing.get("user_name", "") if existing else ""),
                "fetched_at": now,
            }
            self.state_store.set(AVATAR_NS, platform, uid, updated)
            with self._lock:
                self._recent_checked[(platform, uid)] = now
            return {**updated, "cache_hit": True, "revalidated": True, "avatar_changed": False}
        except Exception as e:
            # Transient upstream hiccup during passive/on-demand revalidation: degrade gracefully to local file
            if existing and not force_refresh:
                logger.warning(
                    "[AvatarCache] Revalidation failed for %s:%s (%s); serving cached local avatar",
                    platform,
                    uid,
                    e,
                )
                return {
                    **existing,
                    "cache_hit": True,
                    "revalidated": False,
                    "avatar_changed": False,
                    "stale_fallback": True,
                }
            raise

        norm_bytes, w, h, fmt = _normalize_avatar_bytes(raw_bytes)
        sha256 = hashlib.sha256(norm_bytes).hexdigest()
        local_path = self._avatar_path(platform, uid)
        file_url = _path_to_file_url(local_path)

        prev_sha = str((existing or {}).get("sha256") or "")
        avatar_changed = bool(prev_sha and prev_sha != sha256)

        # Avoid unnecessary disk rewrite when image bytes are identical
        if not (prev_sha == sha256 and os.path.exists(local_path)):
            os.makedirs(self.cache_dir, exist_ok=True)
            tmp_path = f"{local_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp_path, "wb") as f:
                f.write(norm_bytes)
            os.replace(tmp_path, local_path)

        # If the user changed their avatar, invalidate any stale file_url-keyed vision tag immediately!
        if avatar_changed:
            try:
                self.state_store.delete("img_tags", "global", file_url)
            except Exception:
                pass
            logger.info("[AvatarCache] Detected updated avatar for %s:%s (%s -> %s)", platform, uid, prev_sha[:8], sha256[:8])

        record = {
            "platform": platform,
            "user_id": uid,
            "user_name": user_name or (existing.get("user_name", "") if existing else ""),
            "local_path": local_path,
            "file_url": file_url,
            "source_url": src_url,
            "sha256": sha256,
            "prev_sha256": prev_sha if avatar_changed else (existing or {}).get("prev_sha256", ""),
            "last_modified": up_meta.get("last_modified", ""),
            "etag": up_meta.get("etag", ""),
            "remote_id": up_meta.get("remote_id", ""),
            "width": w,
            "height": h,
            "format": fmt,
            "fetched_at": now,
            "changed_at": now if avatar_changed else (existing or {}).get("changed_at", 0.0),
        }
        self.state_store.set(AVATAR_NS, platform, uid, record)
        with self._lock:
            self._recent_checked[(platform, uid)] = now
        return {**record, "cache_hit": (prev_sha == sha256), "revalidated": bool(existing), "avatar_changed": avatar_changed}

    def maybe_cache_async(
        self,
        executor,
        frontend: str,
        user_id: str,
        user_name: str = "",
        ttl_seconds: float = DEFAULT_PASSIVE_TTL_SECONDS,
    ) -> bool:
        """Non-blocking O(1) ingest hook: queues a background avatar download only if stale/uncached."""
        platform = get_platform(frontend)
        if platform not in ("qq", "telegram", "discord"):
            return False
        uid = str(user_id or "").strip()
        if not uid or uid in ("0", "all", "unknown", "None"):
            return False
        if platform == "qq" and not uid.isdigit():
            return False

        key = (platform, uid)
        now = time.time()
        with self._lock:
            last_checked = self._recent_checked.get(key, 0.0)
            if now - last_checked < ttl_seconds or key in self._inflight:
                return False
            self._inflight.add(key)

        def _worker():
            try:
                self.ensure_cached(frontend, uid, user_name=user_name, ttl_seconds=ttl_seconds)
            except Exception as e:
                logger.debug("[AvatarCache] Background cache failed for %s:%s: %s", platform, uid, e)
                with self._lock:
                    # Back off on failure to avoid spamming upstream
                    self._recent_checked[key] = time.time() - ttl_seconds + min(ttl_seconds, 1800.0)
            finally:
                with self._lock:
                    self._inflight.discard(key)

        if executor is not None and hasattr(executor, "submit_dispatch"):
            executor.submit_dispatch(_worker)
        else:
            threading.Thread(target=_worker, daemon=True).start()
        return True

    def list_cached(self, frontend: str | None = None) -> list[dict[str, Any]]:
        """List all currently cached avatar records (optionally filtered by frontend/platform)."""
        platforms = [get_platform(frontend)] if frontend else ["qq", "telegram", "discord"]
        out: list[dict[str, Any]] = []
        for plat in platforms:
            items = self.state_store.list_all(AVATAR_NS, plat)
            for rec in items.values():
                if isinstance(rec, dict) and rec.get("local_path") and os.path.exists(rec["local_path"]):
                    out.append(rec)
        out.sort(key=lambda r: float(r.get("fetched_at") or 0.0), reverse=True)
        return out
