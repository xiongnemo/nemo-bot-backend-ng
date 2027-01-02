"""
Read Forwarded Messages Plugin (Frontend-Adapter Dispatched)
------------------------------------------------------------
Reads merged forwarded chat records (e.g. QQ OneBot `[合并转发聊天记录]`) on demand
via the active platform adapter (`adapters.<frontend>.get_forward_msg`).

Supports:
  - Explicit `forward_id` (from `[合并转发聊天记录 forward_id=xxx]`)
  - Explicit `message_id` (from `[msg_id: xxx]` or quoted reply)
  - Auto-discovery from quoted `reply_to`, current `raw_message`, or recent group/DM messages
  - Recursive nested forward expansion & image URL extraction (for follow-up `vision_analyze`)
  - Same-group / same-DM isolation for non-superusers (blocks cross-group message snooping)
"""

from __future__ import annotations

import importlib
import json
import logging
import re
import time

from config import is_superuser
from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_name = "合并转发聊天记录读取"
_command = ["read_forward", "读转发", "看转发", "转发内容"]
_require_space = True
_man = """读取当前聊天中的 QQ 合并转发聊天记录（支持嵌套转发与图片提取）。
用法:
  读转发 [forward_id 或 message_id]
  （也可直接引用一条合并转发消息后发「读转发」或直接 @bot 提问）
"""
_tool_description = (
    "读取 QQ/OneBot 合并转发的一组聊天记录（支持递归展开嵌套转发，并提取其中的图片 URL 供后续 vision_analyze 识图）。"
    "当群聊现场消息、引用回复中出现 `[合并转发聊天记录 forward_id=...]`，或群友让你查看/总结“刚才转发的聊天记录/合并转发”时调用。"
    "可传入 forward_id 或 message_id；若两者都不传，工具会自动从引用回复或最近 30 分钟群内消息中定位最新的合并转发消息。"
)
_enabled = 1

_parameters = {
    "type": "object",
    "properties": {
        "forward_id": {
            "type": "string",
            "description": "合并转发的唯一 ID（例如消息中标出的 forward_id=7726235682711374043）。可选。",
        },
        "message_id": {
            "type": "string",
            "description": "合并转发所在消息的 msg_id（例如 [msg_id: -578655808]）。可选。",
        },
        "max_depth": {
            "type": "integer",
            "description": "嵌套合并转发最大递归展开层数（默认 3，上限 4）。",
        },
        "max_messages": {
            "type": "integer",
            "description": "最多展开的文本/消息条目数（默认 50，上限 100）。",
        },
    },
}

_FORWARD_ID_RE = re.compile(r"forward_id\s*=\s*([A-Za-z0-9_\-]+)")
_CQ_FORWARD_RE = re.compile(r"\[CQ:forward,[^\]]*id=([^,\]]+)")


def _parse_args(raw_args: str) -> dict:
    raw = (raw_args or "").strip()
    if not raw:
        return {}
    if raw.startswith("{") and raw.endswith("}"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    # Plain command arg: `读转发 7726235682711374043` or `读转发 -578655808`
    tok = raw.split()[0].strip()
    m = _FORWARD_ID_RE.search(raw)
    if m:
        return {"forward_id": m.group(1)}
    if tok.startswith("-") or len(tok) <= 12:
        return {"message_id": tok}
    return {"forward_id": tok}


def _extract_fid_from_text_or_raw(text: str = "", raw_msg=None) -> str:
    if text:
        m = _FORWARD_ID_RE.search(text)
        if m:
            return m.group(1).strip()
        m2 = _CQ_FORWARD_RE.search(text)
        if m2:
            return m2.group(1).strip()
    if isinstance(raw_msg, str) and raw_msg.startswith("["):
        try:
            raw_msg = json.loads(raw_msg)
        except Exception:
            pass
    if isinstance(raw_msg, list):
        for seg in raw_msg:
            if isinstance(seg, dict) and seg.get("type") == "forward":
                fid = str((seg.get("data") or {}).get("id") or "").strip()
                if fid:
                    return fid
    return ""


def _resolve_target_ids(message: Message, args: dict, adapter) -> tuple[str, str]:
    """Locate `(forward_id, message_id)` from explicit args, quoted reply, raw_message, or recent chat history."""
    fid = str(args.get("forward_id") or "").strip()
    mid = str(args.get("message_id") or "").strip()
    if fid or mid:
        return fid, mid

    # 1. Check quoted reply_to
    reply_to = getattr(message.request, "reply_to", None)
    if isinstance(reply_to, dict):
        r_fid = _extract_fid_from_text_or_raw(text=str(reply_to.get("text") or ""))
        if r_fid:
            return r_fid, str(reply_to.get("message_id") or "")
        r_mid = str(reply_to.get("message_id") or "").strip()
        if r_mid:
            return "", r_mid

    # 2. Check current message raw segments
    cur_fid = _extract_fid_from_text_or_raw(
        text=str(getattr(message.request, "args", "") or ""),
        raw_msg=getattr(message.request, "raw_message", None),
    )
    if cur_fid:
        return cur_fid, ""

    # 3. Scan recent messages in current group/DM (last 30 mins) via MessageStore
    try:
        from runtime import context as rt_context
        mstore = getattr(rt_context, "msg_store", None)
        if mstore is None:
            from store.database import Database
            from store.message_store import MessageStore
            mstore = MessageStore(Database())
        now_ts = time.time()
        gid = str(message.context.group_id or "")
        uid = str(message.context.user_id or "")
        cur_mid = str(message.context.message_id or "")
        recent_raw = mstore.recent(
            group_id=gid,
            user_id="" if gid else uid,
            limit=30,
        )
        cutoff_ts = now_ts - 1800.0
        recent = [
            row for row in reversed(recent_raw)
            if float(row.get("timestamp") or 0.0) >= cutoff_ts
        ]
        # First pass: explicit [合并转发聊天记录 forward_id=...] markers
        for row in recent:
            rmid = str(row.get("message_id") or "")
            if cur_mid and rmid == cur_mid:
                continue
            rtxt = str(row.get("text") or "")
            found_fid = _extract_fid_from_text_or_raw(text=rtxt)
            if found_fid:
                return found_fid, rmid

        # Second pass: legacy empty-text messages (before frontend restart) probed via adapter.get_msg
        if hasattr(adapter, "get_msg"):
            probed = 0
            for row in recent:
                rmid = str(row.get("message_id") or "")
                if not rmid or (cur_mid and rmid == cur_mid):
                    continue
                rtxt = str(row.get("text") or "").strip()
                imgs_j = str(row.get("imgs_json") or "")
                if rtxt or (imgs_j and imgs_j != "[]"):
                    continue
                probed += 1
                try:
                    mdata = adapter.get_msg(message.context, rmid)
                    found_fid = _extract_fid_from_text_or_raw(raw_msg=mdata.get("message"))
                    if found_fid:
                        return found_fid, rmid
                except Exception:
                    pass
                if probed >= 5:
                    break
    except Exception as e:
        logger.debug("[read_forward] Recent message auto-scan failed: %s", e)

    return "", ""


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    args = _parse_args(message.request.args)
    frontend = message.frontend

    try:
        adapter = importlib.import_module(f"adapters.{frontend}")
    except ImportError:
        message.reply(f"501: nemo: 找不到前端平台 {frontend} 的适配器模块。")
        return

    if not hasattr(adapter, "get_forward_msg"):
        message.reply(f"501: nemo: 当前平台 ({frontend}) 暂不支持读取合并转发聊天记录。")
        return

    fid, mid = _resolve_target_ids(message, args, adapter)
    if not fid and not mid:
        message.reply(
            "404: nemo: 未在引用回复或近 30 分钟群聊记录中找到合并转发消息。"
            "请引用那条合并转发消息后再试，或直接传入 forward_id / message_id。"
        )
        return

    is_su = is_superuser(frontend, message.context.user_id)
    max_depth = int(args.get("max_depth") or 3)
    max_messages = int(args.get("max_messages") or 50)

    # Cross-group / cross-DM isolation check when a message_id is explicitly provided by a non-superuser
    if mid and not is_su and hasattr(adapter, "get_msg"):
        try:
            mdata = adapter.get_msg(message.context, mid)
            src_gid = str(mdata.get("group_id") or "")
            src_uid = str(mdata.get("user_id") or "")
            cur_gid = str(message.context.group_id or "")
            cur_uid = str(message.context.user_id or "")
            if cur_gid:
                if src_gid and src_gid != cur_gid:
                    message.reply("403: nemo: 权限拒绝：无法跨群读取其他群聊的转发消息。")
                    return
            else:
                if src_gid or (src_uid and src_uid != cur_uid):
                    message.reply("403: nemo: 权限拒绝：无法读取他人的私聊或群聊转发消息。")
                    return
            if not fid:
                fid = _extract_fid_from_text_or_raw(raw_msg=mdata.get("message"))
        except Exception as e:
            logger.warning("[read_forward] Pre-check get_msg(%s) failed: %s", mid, e)

    try:
        res = adapter.get_forward_msg(
            message.context,
            forward_id=fid,
            message_id=mid,
            max_depth=max_depth,
            max_messages=max_messages,
            max_images=8,
        )
    except Exception as e:
        logger.warning("[read_forward] Failed to fetch forward (fid=%s, mid=%s): %s", fid, mid, e)
        message.reply(f"502: nemo: 读取合并转发聊天记录失败: {e}")
        return

    if not res.get("ok"):
        message.reply(f"404: nemo: {res.get('error', '无法读取该合并转发聊天记录。')}")
        return

    transcript = (res.get("transcript") or "").strip()
    images = res.get("images") or []
    total_imgs = int(res.get("total_images") or 0)

    # Check if any extracted image already has a cached vision tag in StateStore
    cached_tags: dict[str, str] = {}
    if images:
        try:
            from runtime import context as rt_context
            st = getattr(rt_context, "state_store", None)
            if st is None:
                from store.database import Database
                from store.state_store import StateStore
                st = StateStore(Database())
            for img in images:
                t = st.get("img_tags", "global", img["url"])
                if t:
                    cached_tags[img["url"]] = " ".join(str(t).split())[:140]
        except Exception:
            pass

    header = f"📨【合并转发聊天记录】(forward_id: {res['forward_id']}，共提取 {res['total_lines']} 行 / {total_imgs} 张图"
    if res.get("truncated"):
        header += "，超长已截断"
    header += ")\n"

    body = transcript or "(该合并转发内无可读文本内容)"
    img_section = ""
    if images:
        img_lines = ["\n\n🖼️【转发内图片列表（如需查看图片细节，请调用 `vision_analyze` 工具分析对应 URL）】:"]
        for img in images:
            tag = cached_tags.get(img["url"])
            depth_tag = " [嵌套图]" if img.get("depth", 0) > 0 else ""
            if tag:
                img_lines.append(f"- [图片#{img['index']} · {img['sender']}{depth_tag}] {img['url']} | 已有分析: {tag}")
            else:
                img_lines.append(f"- [图片#{img['index']} · {img['sender']}{depth_tag}] {img['url']}")
        if total_imgs > len(images):
            img_lines.append(f"  （共 {total_imgs} 张图，已优先列出最外层与前 {len(images)} 张 URL）")
        img_section = "\n".join(img_lines)

    message.payload = {
        "forward_id": res["forward_id"],
        "total_lines": res["total_lines"],
        "total_images": total_imgs,
        "truncated": res.get("truncated", False),
        "images": images,
    }
    message.reply(header + body + img_section)
