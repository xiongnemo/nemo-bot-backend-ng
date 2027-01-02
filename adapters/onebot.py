import logging
logger = logging.getLogger(__name__)

import json
from typing import List
import requests

from pathlib import Path
from config import backend_config
from classes.message_context import MessageContext

CQHTTP_ENDPOINT = backend_config["message_backend"]["onebot"]["endpoint"]

import re

def _parse_cq_to_segments(text: str) -> list:
    segments = []
    pattern = r'(\[CQ:[^\]]+\])'
    parts = re.split(pattern, text)
    for part in parts:
        if not part: continue
        if part.startswith('[CQ:') and part.endswith(']'):
            cq_parts = part[4:-1].split(',')
            data = {}
            for kv in cq_parts[1:]:
                if '=' in kv:
                    k, v = kv.split('=', 1)
                    data[k] = v.replace('&amp;', '&').replace('&#91;', '[').replace('&#93;', ']')
            segments.append({'type': cq_parts[0], 'data': data})
        else:
            part = part.replace('&amp;', '&').replace('&#91;', '[').replace('&#93;', ']')
            segments.append({'type': 'text', 'data': {'text': part}})
    return segments


def send_msg(context: MessageContext, message: str | list = "Hello from nemo-bot-ng-backend", auto_escape: bool = False, reply: bool = False):
    '''
    https://whitechi73.github.io/OpenShamrock/api/message.html#发送消息
    '''
    endpoint = f"{CQHTTP_ENDPOINT}/send_msg"
    if isinstance(message, str):
        if not auto_escape:
            message = _parse_cq_to_segments(message)
        else:
            message = [{
                "type": "text",
                "data": {
                    "text": message
                }
            }]
    if reply and context.message_id:
            message.insert(0, {
                "type": "reply",
                "data": {
                    "id": context.message_id
                }
            }
        )
    params = {
        "message": message,
        "auto_escape": auto_escape
    }
    if context.group_id:
        params["message_type"] = "group"
        params["group_id"] = context.group_id
    else:
        params["message_type"] = "private"
        params["user_id"] = context.user_id
    logger.debug("params: %s", params)
    r = requests.post(endpoint, json=params)
    logger.debug("response: %s", r.json())
    if r.json().get('status') != 'ok':
        # Fallback: Render text to image if sending failed (likely QQ risk control)
        original_text = ""
        # The 'message' parameter here might have been modified to a list earlier in the function
        # Let's extract all text segments
        if isinstance(message, str):
            original_text = message
        elif isinstance(message, list):
            for item in message:
                if item.get("type") == "text":
                    original_text += item.get("data", {}).get("text", "") + "\n"
                    
        if original_text.strip():
            logger.warning(f"OneBot message failed (Risk control? {r.json().get('message')}). Falling back to image rendering.")
            try:
                from core.md2img import markdown_to_image
                img_url = markdown_to_image(original_text.strip())
                # call send_photo
                send_photo(context, message="", photo=img_url, reply=reply)
                return r.json()
            except Exception as e:
                logger.error(f"Failed to render fallback image: {e}")
        
        # If all else fails, send the standard 502 error
        params['message'] = [
            {
                "type": "reply",
                "data": {
                    "id": context.message_id
                }
            } if context.message_id else None,
            {
            "type": "text",
            "data": {
                "text": f"502: nemo: 发送的时候爆了 ({r.json().get('message')})"
            }
        }
        ]
        params['message'] = [m for m in params['message'] if m]
        requests.post(endpoint, json=params)
    return r.json()


def send_group_forward_msg(context: MessageContext, messages: List[str | list] = ["rua"]):
    endpoint = f"{CQHTTP_ENDPOINT}/send_group_forward_msg"
    # construct nodes
    message_nodes = list({"type": "node", "data": {"name": "光光要杀我", "uin": "114514",
                         "content": "\n".join(grouped_message).strip()}} for grouped_message in messages)
    params = {
        "messages": json.dumps(message_nodes),
    }
    if context.group_id:
        params["group_id"] = context.group_id
    else:
        return
    logger.debug("params: %s", params)
    r = requests.post(endpoint, json=params)
    logger.debug("response: %s", r.json())
    return r.json()


def get_group_info(context: MessageContext, group_id: int = 114514):
    endpoint = f"{CQHTTP_ENDPOINT}/get_group_info"
    params = {
        "group_id": group_id,
    }
    r = requests.get(endpoint, params=params)
    logger.debug("response: %s", r.json())
    return r.json()


def send_voice(context: MessageContext, message: str | Path = "子供たちに渡すプレゼントでお悩みですか？私と一緒に考えましょうか。ふふっ。", voice: str = 'https://cdnimg.gamekee.com/wiki2.0/images/w_0/h_0/829/223205/2022/11/14/450314.ogg', reply: bool = False, *args, **kwargs):
    '''wrapper'''
    if message:
        send_msg(context, {
            "type": "text",
            "data": {
                "text": message
            }
        })

    url_mode = isinstance(voice, str)
    if not url_mode:
        with open(voice, 'rb') as f:
            voice = f.read()
    else:
        r = requests.get(voice)
        voice = r.content
    import base64
    voice = base64.b64encode(voice).decode('utf-8')
    send_msg(context, {
        "type": "record",
        "data": {
            "file": f"base64://{voice}"
        }
    })


def send_photo(context: MessageContext, message: str = "", photo: str = '', reply: bool = False, *args, **kwargs):
    '''wrapper'''
    messages = []
    if message:
        messages.append({
            "type": "text",
            "data": {
                "text": message
            }
        })
    url_mode = isinstance(photo, str)
    if not url_mode:
        photo: Path
        with open(photo, 'rb') as f:
            photo_b = f.read()
            # if len(photo_b) > 200 * 1024:
            #     import cv2
            #     import numpy as np
            #     print('大')
            #     img = cv2.imdecode(np.fromstring(photo_b, np.uint8), cv2.IMREAD_COLOR)
            #     img = cv2.resize(img, (0, 0), fx=0.5, fy=0.5)
            #     encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), 70]
            #     result, encimg = cv2.imencode('.jpg', img, encode_param)
            #     if not result:
            #         send_msg(context, "编码爆炸了", auto_escape=True)
            #         return
            #     photo_b = encimg.tobytes()
            import base64
            photo_b = base64.b64encode(photo_b).decode('utf-8')
            messages.append({
                "type": "image",
                "data": {
                    "file": f"base64://{photo_b}"
                }
            })
    else:
        messages.append({
            "type": "image",
            "data": {
                "file": photo
            }
        })
    send_msg(context, messages, reply=reply)


def withdraw(context: MessageContext, target_id: str):
    endpoint = f"{CQHTTP_ENDPOINT}/delete_msg"
    params = {"message_id": int(target_id)}
    r = requests.post(endpoint, json=params)
    resp = r.json()
    if resp.get("status") != "ok":
        raise Exception(f"API Error: {resp}")
    return "撤回成功"

def pin(context: MessageContext, target_id: str):
    endpoint = f"{CQHTTP_ENDPOINT}/set_essence_msg"
    params = {"message_id": int(target_id)}
    r = requests.post(endpoint, json=params)
    resp = r.json()
    if resp.get("status") != "ok":
        raise Exception(f"API Error: {resp}")
    return "置顶精华成功"

def unpin(context: MessageContext, target_id: str):
    endpoint = f"{CQHTTP_ENDPOINT}/delete_essence_msg"
    params = {"message_id": int(target_id)}
    r = requests.post(endpoint, json=params)
    resp = r.json()
    if resp.get("status") != "ok":
        raise Exception(f"API Error: {resp}")
    return "取消置顶精华成功"


def _normalize_qq_img_url(url: str) -> str:
    return (
        (url or "")
        .strip()
        .replace("https://multimedia.nt.qq.com.cn", "http://multimedia.nt.qq.com.cn")
        .replace("https://gchat.qpic.cn", "http://gchat.qpic.cn")
    )


def get_msg(context: MessageContext, message_id: str) -> dict:
    """Fetch a single message by message_id from OneBot/LLOneBot (`POST /get_msg`)."""
    endpoint = f"{CQHTTP_ENDPOINT}/get_msg"
    mid_str = str(message_id).strip()
    mid_val: int | str = int(mid_str) if mid_str.lstrip("-").isdigit() else mid_str
    r = requests.post(endpoint, json={"message_id": mid_val}, timeout=8)
    resp = r.json()
    if resp.get("status") != "ok":
        raise Exception(f"get_msg error: {resp.get('message') or resp}")
    return resp.get("data") or {}


def _fetch_raw_forward_nodes(forward_id: str) -> list[dict]:
    """Call OneBot `POST /get_forward_msg` with `id` (fallback to `message_id`)."""
    endpoint = f"{CQHTTP_ENDPOINT}/get_forward_msg"
    fid = str(forward_id).strip()
    r = requests.post(endpoint, json={"id": fid}, timeout=12)
    resp = r.json()
    if resp.get("status") != "ok":
        r = requests.post(endpoint, json={"message_id": fid}, timeout=12)
        resp = r.json()
    if resp.get("status") != "ok":
        raise Exception(f"get_forward_msg error: {resp.get('message') or resp}")
    data = resp.get("data") or {}
    msgs = data.get("messages") or data.get("message") or []
    return msgs if isinstance(msgs, list) else []


def _extract_forward_id_from_segments(segments) -> str:
    if isinstance(segments, str):
        m = re.search(r"\[CQ:forward,[^\]]*id=([^,\]]+)", segments)
        return m.group(1).strip() if m else ""
    if isinstance(segments, list):
        for seg in segments:
            if isinstance(seg, dict) and seg.get("type") == "forward":
                fid = str((seg.get("data") or {}).get("id") or "").strip()
                if fid:
                    return fid
    return ""


def get_forward_msg(
    context: MessageContext,
    forward_id: str = "",
    message_id: str = "",
    max_depth: int = 3,
    max_messages: int = 60,
    max_images: int = 10,
) -> dict:
    """Recursively fetch and format a QQ OneBot merged forwarded message (`get_forward_msg`).

    Accepts either a direct `forward_id` or a `message_id` (resolved via `/get_msg`).
    Expands nested forwards up to `max_depth`, collapses consecutive image-only bursts,
    and prioritizes outer-level image URLs so punchline screenshots aren't buried by nested albums.
    """
    from datetime import datetime, timezone, timedelta
    tz_bj = timezone(timedelta(hours=8))

    source_group_id = ""
    source_user_id = ""
    resolved_fid = str(forward_id or "").strip()

    if not resolved_fid and message_id:
        msg_data = get_msg(context, message_id)
        source_group_id = str(msg_data.get("group_id") or "")
        source_user_id = str(msg_data.get("user_id") or "")
        resolved_fid = _extract_forward_id_from_segments(msg_data.get("message"))
        if not resolved_fid:
            resolved_fid = _extract_forward_id_from_segments(msg_data.get("raw_message"))
        if not resolved_fid:
            return {
                "ok": False,
                "error": f"消息 {message_id} 中不包含合并转发聊天记录 (forward)。",
                "source_group_id": source_group_id,
                "source_user_id": source_user_id,
            }

    if not resolved_fid:
        return {"ok": False, "error": "缺少 forward_id 或 message_id 参数。"}

    max_depth = max(1, min(int(max_depth or 3), 4))
    max_messages = max(5, min(int(max_messages or 60), 120))
    max_images = max(1, min(int(max_images or 10), 20))

    visited: set[str] = set()
    lines: list[str] = []
    # Collect `(depth, img_idx, sender, url)` so we can prioritize outer-level images first
    collected_images: list[tuple[int, int, str, str]] = []
    img_counter = 0
    node_count = 0
    truncated = False

    def _walk(fid: str, depth: int):
        nonlocal img_counter, node_count, truncated
        if fid in visited or depth >= max_depth:
            return
        visited.add(fid)

        nodes = _fetch_raw_forward_nodes(fid)
        indent = "  " * depth
        if depth > 0:
            lines.append(f"{indent}↳ [嵌套合并转发 id={fid}，共 {len(nodes)} 条]")

        # Track consecutive image-only bursts from the same sender to keep transcript compact
        burst_sender = None
        burst_time = ""
        burst_start_idx = 0
        burst_count = 0

        def _flush_img_burst():
            nonlocal burst_sender, burst_time, burst_start_idx, burst_count
            if burst_count > 0:
                if burst_count == 1:
                    lines.append(f"{indent}[{burst_time}] {burst_sender}: [图片#{burst_start_idx}]")
                else:
                    end_idx = burst_start_idx + burst_count - 1
                    lines.append(f"{indent}[{burst_time}] {burst_sender}: [图片#{burst_start_idx}..#{end_idx} 共{burst_count}张]")
            burst_sender = None
            burst_time = ""
            burst_start_idx = 0
            burst_count = 0

        for node in nodes:
            if node_count >= max_messages:
                truncated = True
                break
            if not isinstance(node, dict):
                continue

            sender_obj = node.get("sender") or {}
            sender_name = str(
                sender_obj.get("card")
                or sender_obj.get("nickname")
                or node.get("nickname")
                or sender_obj.get("user_id")
                or node.get("user_id")
                or "未知用户"
            )
            ts = node.get("time") or 0
            try:
                ts_str = datetime.fromtimestamp(int(ts), tz=tz_bj).strftime("%m-%d %H:%M") if ts else "--:--"
            except Exception:
                ts_str = "--:--"

            content = node.get("content")
            if content is None:
                content = node.get("message")
            if isinstance(content, dict):
                content = [content]

            if isinstance(content, str):
                _flush_img_burst()
                clean_s = " ".join(content.split())
                if clean_s:
                    lines.append(f"{indent}[{ts_str}] {sender_name}: {clean_s[:300]}")
                    node_count += 1
                continue

            if not isinstance(content, list):
                continue

            seg_parts: list[str] = []
            nested_fids: list[str] = []
            node_img_indices: list[int] = []
            has_non_image = False

            for seg in content:
                if not isinstance(seg, dict):
                    continue
                stype = seg.get("type")
                sdata = seg.get("data") or {}
                if stype == "text":
                    t = str(sdata.get("text") or "")
                    if t.strip():
                        has_non_image = True
                    seg_parts.append(t)
                elif stype == "at":
                    has_non_image = True
                    at_name = sdata.get("name") or sdata.get("qq") or ""
                    seg_parts.append(f"@{at_name} ")
                elif stype == "face":
                    has_non_image = True
                    seg_parts.append("[表情]")
                elif stype == "image":
                    url = _normalize_qq_img_url(str(sdata.get("url") or sdata.get("file") or ""))
                    img_counter += 1
                    node_img_indices.append(img_counter)
                    if url.startswith(("http://", "https://")):
                        collected_images.append((depth, img_counter, sender_name, url))
                    seg_parts.append(f"[图片#{img_counter}]")
                elif stype == "forward":
                    has_non_image = True
                    nfid = str(sdata.get("id") or "").strip()
                    if nfid:
                        nested_fids.append(nfid)
                elif stype == "json":
                    has_non_image = True
                    try:
                        raw_j = sdata.get("data", "")
                        jd = json.loads(raw_j) if isinstance(raw_j, str) else (raw_j or {})
                        prompt = str(jd.get("prompt") or "").strip()
                        seg_parts.append(prompt or "[卡片分享]")
                    except Exception:
                        seg_parts.append("[卡片分享]")
                elif stype == "xml":
                    has_non_image = True
                    seg_parts.append("[XML卡片]")
                elif stype in ("video", "record", "file"):
                    has_non_image = True
                    fname = sdata.get("file_name") or sdata.get("name") or sdata.get("file") or ""
                    seg_parts.append(f"[{stype}:{str(fname)[:40]}]" if fname else f"[{stype}]")

            # Collapse consecutive pure-image messages by the same sender
            if node_img_indices and not has_non_image and not nested_fids:
                if burst_sender == sender_name and burst_count > 0:
                    burst_count += len(node_img_indices)
                else:
                    _flush_img_burst()
                    burst_sender = sender_name
                    burst_time = ts_str
                    burst_start_idx = node_img_indices[0]
                    burst_count = len(node_img_indices)
                continue

            _flush_img_burst()

            joined = " ".join("".join(seg_parts).split()).strip()
            if joined:
                lines.append(f"{indent}[{ts_str}] {sender_name}: {joined[:320]}")
                node_count += 1

            for nfid in nested_fids:
                if depth + 1 < max_depth:
                    if not joined:
                        lines.append(f"{indent}[{ts_str}] {sender_name} 转发了嵌套聊天记录:")
                        node_count += 1
                    try:
                        _walk(nfid, depth + 1)
                    except Exception as e:
                        lines.append(f"{indent}  ↳ [嵌套转发 id={nfid} 读取失败: {e}]")
                else:
                    lines.append(f"{indent}  ↳ [嵌套转发 id={nfid}，已达最大展开深度]")

        _flush_img_burst()

    _walk(resolved_fid, 0)

    # Sort collected images so outer-level (depth 0) images come first, then nested images
    collected_images.sort(key=lambda item: (item[0], item[1]))
    top_images = [
        {"index": idx, "depth": d, "sender": sname, "url": url}
        for d, idx, sname, url in collected_images[:max_images]
    ]

    return {
        "ok": True,
        "forward_id": resolved_fid,
        "source_group_id": source_group_id,
        "source_user_id": source_user_id,
        "total_lines": len(lines),
        "total_images": img_counter,
        "truncated": truncated,
        "transcript": "\n".join(lines),
        "images": top_images,
    }
