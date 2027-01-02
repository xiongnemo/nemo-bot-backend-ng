"""
User Avatar Lookup & Cache Plugin (`get_avatar`)
------------------------------------------------
Resolves any user (current speaker, bot itself, @mentioned member, QQ/TG/Discord ID,
or fuzzy nickname/group card) to their locally cached avatar image (`data/avatars/`),
refreshing on demand when uncached or requested, and returns its `file:///` URI so
the Agent can pass it directly to `vision_analyze` (inspect/compare avatars) or
`image_gen` (edit/draw impression art from someone's avatar).
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from config import get_platform
from core.avatar_cache import AvatarCache
from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_name = "用户头像缓存与读取"
_command = ["头像", "avatar", "get_avatar", "查头像"]
_require_space = True
_man = """查询并读取群友或 Bot 自己的高清缓存头像（自动条件校验更新，支持昵称、@提及、QQ号、'我'、'bot'）。
用法:
  头像 我             (查看自己的头像)
  头像 bot            (查看 Bot 自己的头像)
  头像 嘉欣           (按群昵称查找头像)
  头像 @某人 刷新     (强制跳过缓存立即重新拉取对方最新头像)
"""

_tool_description = (
    "获取并读取指定用户（当前发言者、群内某位群友、或 Bot 自己）的本地缓存头像图片路径（file:/// URI）。"
    "当用户让你看头像、评价/吐槽/对比头像、用某人或你的头像改图/画印象图，或者查询某人头像时调用。"
    "返回本地缓存文件路径 `file_url`（以及如已缓存的视觉分析摘要）；如需观看头像画面细节，请将返回的 `file_url` 传给 `vision_analyze`；"
    "如需基于头像改图或二创，请将 `file_url` 传给 `image_gen` 的 `image_urls` 参数。"
)
_enabled = 1

_parameters = {
    "type": "object",
    "properties": {
        "target": {
            "type": "string",
            "description": "目标用户：填 'me'/'我' 表示当前发言者（默认），填 'bot'/'self'/'你' 表示 Bot 自己，或直接填群昵称、名片、QQ号/用户ID。",
        },
        "refresh": {
            "type": "boolean",
            "description": "是否强制跳过本地缓存与 304 校验、立即重新下载最新头像（默认 60 秒后已会自动做 304 轻量校验；仅在用户明确说“刚换了头像立刻刷新”时设为 true）。默认 false。",
        },
        "send_photo": {
            "type": "boolean",
            "description": "是否直接把头像原图发到群里/私聊中（仅当用户明确要求把头像发出来看时设为 true，默认 false）。",
        },
    },
}

_SELF_ME_TOKENS = frozenset({"", "me", "my", "我", "我的", "自己", "本人"})
_BOT_TOKENS = frozenset({"bot", "self", "you", "nemo", "nemonemo", "你", "你的", "机器人", "自己头像", "bot头像"})
_REFRESH_TOKENS = frozenset({"刷新", "refresh", "reload", "最新", "更新", "-r", "--refresh"})


def _get_stores():
    from runtime import context as rt_context
    state_store = getattr(rt_context, "state_store", None)
    msg_store = getattr(rt_context, "msg_store", None)
    avatar_cache = getattr(rt_context, "avatar_cache", None)
    db = getattr(rt_context, "db", None)
    if state_store is None or msg_store is None:
        if db is None:
            from store.database import Database
            db = Database()
        if state_store is None:
            from store.state_store import StateStore
            state_store = StateStore(db)
        if msg_store is None:
            from store.message_store import MessageStore
            msg_store = MessageStore(db)
    if avatar_cache is None:
        avatar_cache = AvatarCache(state_store)
    return state_store, msg_store, avatar_cache


def _parse_args(raw_args: str, is_agent: bool) -> dict:
    raw = (raw_args or "").strip()
    if raw.startswith("{") and raw.endswith("}"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return {
                    "target": str(d.get("target") or d.get("user") or d.get("query") or "").strip(),
                    "refresh": bool(d.get("refresh", False)),
                    "send_photo": bool(d.get("send_photo", not is_agent)),
                }
        except Exception:
            pass

    tokens = raw.split()
    refresh = False
    kept = []
    for t in tokens:
        if t.lower() in _REFRESH_TOKENS:
            refresh = True
        else:
            kept.append(t)
    return {
        "target": " ".join(kept).strip(),
        "refresh": refresh,
        "send_photo": not is_agent,
    }


def _extract_first_non_self_at(message: Message) -> tuple[str, str]:
    """Return `(user_id, name)` of the first non-bot @mention in `raw_message` if present."""
    raw_msg = getattr(message.request, "raw_message", None)
    if isinstance(raw_msg, str) and raw_msg.startswith("["):
        try:
            raw_msg = json.loads(raw_msg)
        except Exception:
            raw_msg = None
    if not isinstance(raw_msg, list):
        return "", ""
    self_id = str(getattr(message.context, "self_id", "") or "")
    for seg in raw_msg:
        if not isinstance(seg, dict) or seg.get("type") != "at":
            continue
        data = seg.get("data") or {}
        uid = str(data.get("qq") or data.get("id") or "").strip()
        if not uid or uid == "all" or (self_id and uid == self_id):
            continue
        return uid, str(data.get("name") or "").strip()
    return "", ""


def _resolve_platform_uid(state_store, frontend: str, primary_uid: str) -> str:
    """If `primary_uid` is a cross-platform linked ID, resolve native ID for `frontend` if mapped."""
    plat = get_platform(frontend)
    uid = str(primary_uid or "").strip()
    if not uid:
        return ""
    all_links = state_store.list_all("user_link", "global") or {}
    # If `plat:X -> uid` exists, X is the native platform user_id
    prefix = f"{plat}:"
    for k, v in all_links.items():
        if str(k).startswith(prefix) and str(v) == uid:
            return str(k)[len(prefix):]
    return uid


def _resolve_target_user(
    message: Message,
    target: str,
    state_store,
    msg_store,
) -> tuple[str, str, bool]:
    """Resolve `(user_id, display_name, is_bot)` from `target`."""
    t = (target or "").strip()
    t_clean = t.lstrip("@＠").strip()
    t_low = t_clean.lower()

    # 1. Explicit bot avatar request
    if t_low in _BOT_TOKENS:
        self_id = str(getattr(message.context, "self_id", "") or "").strip()
        return self_id, "Bot (Nemo)", True

    # 2. Empty or "me"/"我": check if user @mentioned someone in CLI `头像 @某人`
    if t_low in _SELF_ME_TOKENS:
        if not t_low:
            at_uid, at_name = _extract_first_non_self_at(message)
            if at_uid:
                return at_uid, at_name or at_uid, False
        native_uid = _resolve_platform_uid(state_store, message.frontend, str(message.context.user_id or ""))
        return native_uid, str(message.context.user_name or native_uid), False

    # 3. Direct numeric user_id
    if t_clean.isdigit() and len(t_clean) >= 5:
        return t_clean, t_clean, False

    # 4. If user wrote `@昵称`, check raw_message @segments first for exact QQ ID
    if t.startswith(("@", "＠")):
        at_uid, at_name = _extract_first_non_self_at(message)
        if at_uid:
            return at_uid, at_name or t_clean, False

    # 5. Fuzzy / Traditional-Simplified nickname lookup in current group (or globally) via MessageStore
    gid = str(message.context.group_id or "")
    conn = msg_store.db.get_conn()
    if hasattr(msg_store, "_resolve_matching_user_ids"):
        matched_ids = msg_store._resolve_matching_user_ids(
            conn, t_clean, group_id=gid, dm_user_id="" if gid else str(message.context.user_id or "")
        )
        if matched_ids:
            # Pick the most recently active matching user_id
            ph = ",".join("?" for _ in matched_ids)
            if gid:
                row = conn.execute(
                    f"SELECT user_id, user_name FROM messages WHERE group_id = ? AND user_id IN ({ph}) ORDER BY timestamp DESC LIMIT 1",
                    [gid, *matched_ids],
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT user_id, user_name FROM messages WHERE user_id IN ({ph}) ORDER BY timestamp DESC LIMIT 1",
                    list(matched_ids),
                ).fetchone()
            if row:
                return str(row["user_id"]), str(row["user_name"] or row["user_id"]), False

    # 6. Check cached avatar records by user_name fallback
    plat = get_platform(message.frontend)
    all_cached = state_store.list_all("avatar_cache", plat) or {}
    for uid, rec in all_cached.items():
        if isinstance(rec, dict) and t_low in str(rec.get("user_name") or "").lower():
            return str(uid), str(rec.get("user_name") or uid), False

    return "", "", False


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    is_agent = bool(getattr(message.request, "is_agent", False))
    parsed = _parse_args(message.request.args, is_agent=is_agent)
    target = parsed["target"]
    refresh = parsed["refresh"]
    send_photo = parsed["send_photo"]

    state_store, msg_store, avatar_cache = _get_stores()
    uid, display_name, is_bot = _resolve_target_user(message, target, state_store, msg_store)

    if not uid and is_bot:
        # Fallback to static local avatar asset if self_id isn't available
        static_avatar = os.path.abspath(os.path.join("assets", "qq_avatar.jpg"))
        if os.path.exists(static_avatar):
            file_url = Path(static_avatar).resolve().as_uri()
            message.payload = {
                "user_id": "",
                "user_name": "Bot (Nemo)",
                "local_path": static_avatar,
                "file_url": file_url,
                "cache_hit": True,
            }
            if send_photo:
                message.reply(f"🖼️ Bot 当前本地头像: {file_url}", photo_url=static_avatar)
            else:
                message.reply(f"🖼️ Bot 当前本地头像已就绪: {file_url}")
            return

    if not uid:
        message.reply(f"404: nemo: 未在当前聊天中找到用户「{target}」，请尝试直接 @对方 或提供对方的 QQ 号/ID。")
        return

    try:
        rec = avatar_cache.ensure_cached(
            message.frontend,
            uid,
            user_name=display_name,
            force_refresh=refresh,
        )
    except FileNotFoundError as e:
        message.reply(f"404: nemo: {e}")
        return
    except Exception as e:
        logger.warning("[get_avatar] Failed to fetch avatar for %s (%s): %s", uid, message.frontend, e)
        message.reply(f"502: nemo: 获取「{display_name}」(ID: {uid}) 的头像失败: {e}")
        return

    # Look up Vision description strictly by content sha256 (never stale after an avatar change!)
    vision_tag = state_store.get("img_tags", "sha256", rec["sha256"]) or ""

    cached_time = datetime.fromtimestamp(float(rec["fetched_at"])).strftime("%m-%d %H:%M")
    if rec.get("avatar_changed"):
        status_lbl = "✨ 检测到新头像并已更新缓存"
    elif rec.get("revalidated"):
        status_lbl = "已校验未变更(304) · 命中本地缓存"
    elif rec.get("cache_hit"):
        status_lbl = "命中本地缓存"
    else:
        status_lbl = "已拉取并缓存"

    label_name = rec.get("user_name") or display_name or uid
    lines = [
        f"🖼️【用户头像】{label_name} (ID: {uid}) | {rec['width']}x{rec['height']} ({status_lbl} @ {cached_time})",
        f"[附图/Image Attached]: {rec['file_url']}",
    ]
    if vision_tag:
        lines.append(f"<图像内容分析>: {vision_tag}")
    elif is_agent:
        lines.append("（提示：如需查看头像画面细节请调 `vision_analyze` 传入上方 file_url；如需基于该头像改图/画印象图，可将其传入 `image_gen` 的 `image_urls`。）")

    message.payload = {
        "platform": rec["platform"],
        "user_id": uid,
        "user_name": label_name,
        "local_path": rec["local_path"],
        "file_url": rec["file_url"],
        "source_url": rec.get("source_url", ""),
        "sha256": rec["sha256"],
        "width": rec["width"],
        "height": rec["height"],
        "cache_hit": rec.get("cache_hit", False),
        "revalidated": rec.get("revalidated", False),
        "avatar_changed": rec.get("avatar_changed", False),
        "vision_tag": vision_tag,
    }

    if send_photo:
        message.reply("\n".join(lines), photo_url=rec["local_path"])
    else:
        message.reply("\n".join(lines))
