"""
Chat History Plugin
-------------------
Allows the Agent to query recent raw messages from the database
or search for past messages via FTS5.
"""

import json
import logging
from typing import Any

from config import backend_config
from core.message import Message
from store.message_store import MessageStore
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_command = ["chat_history"]
_name = "聊天记录检索"
_man = "用法: chat_history <JSON参数>"
_tool_description = "检索当前聊天上下文（群组或私聊）的历史消息记录。你可以获取最近的 N 条消息、按发言人或关键词搜索，或按时间范围检索。"
_parameters = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["recent", "search", "time_range"],
            "description": "操作类型。recent: 获取最近的消息；search: 按发言人或关键词搜索过往消息；time_range: 按时间范围检索消息"
        },
        "query": {
            "type": "string",
            "description": "正文搜索关键词（仅 action=search 时可选；查某人发言时请留空不要填人名）"
        },
        "user": {
            "type": "string",
            "description": "可选。发言人账号ID或群名片/昵称（action=search 时生效，支持简繁与模糊匹配）"
        },
        "limit": {
            "type": "integer",
            "description": "返回的消息数量上限，默认 20，最大 50"
        },
        "start_time": {
            "type": "number",
            "description": "起始时间的时间戳（Unix 秒，支持小数）。仅当 action 为 time_range 时需要"
        },
        "end_time": {
            "type": "number",
            "description": "结束时间的时间戳（Unix 秒，支持小数）。仅当 action 为 time_range 时可选，不填默认为当前时间"
        }
    },
    "required": ["action"]
}
_enabled = 1


@generic_exception_handler
def bot_execute(message: Message, config: dict) -> None:
    from store.database import Database
    db = Database(backend_config.get("database", {}).get("path", "data/nemo.sqlite"))
    message_store = MessageStore(db)

    try:
        args = json.loads(message.request.args)
    except json.JSONDecodeError:
        message.reply("400: nemo: 解析参数失败，需要 JSON 格式的参数。")
        return

    action = args.get("action")
    query = (args.get("query") or "").strip()
    user = (args.get("user") or "").strip()
    limit = args.get("limit")
    if limit is None:
        limit = 20
    limit = min(int(limit), 50)
    
    gid = message.context.group_id
    uid = message.context.user_id if not gid else ""

    if action == "recent":
        rows = message_store.recent(group_id=gid, user_id=uid, limit=limit)
    elif action == "search":
        if not query and not user:
            message.reply("400: nemo: 搜索操作需要至少提供 query 或 user 参数。")
            return
        rows = message_store.search(query=query, user=user, group_id=gid, dm_user_id=uid, limit=limit)
    elif action == "time_range":
        start_time = args.get("start_time")
        end_time = args.get("end_time")
        if start_time is None:
            message.reply("400: nemo: 按时间范围检索需要提供 start_time 参数（Unix 时间戳）。")
            return
        rows = message_store.get_by_time_range(
            start_time=float(start_time),
            end_time=float(end_time) if end_time else None,
            group_id=gid,
            limit=limit
        )
    else:
        message.reply(f"400: nemo: 未知的 action: {action}")
        return

    if not rows:
        message.reply("没有找到任何相关消息。")
        return
        
    import datetime
    
    resp = "找到以下消息记录：\n"
    for r in rows:
        # timestamp to readable time
        dt = datetime.datetime.fromtimestamp(r["timestamp"]).strftime('%Y-%m-%d %H:%M:%S')
        sender = r["user_name"] or r["user_id"]
        uid_info = f"({r['user_id']})" if r.get("user_id") and r.get("user_name") else ""
        text = (r.get("text") or "").strip()
        has_imgs = bool(r.get("imgs_json") and r.get("imgs_json") != "[]")
        if not text and has_imgs:
            text = "[附图]"
        elif text and has_imgs:
            text = f"{text} [附图]"
        resp += f"[{dt}] {sender}{uid_info}: {text}\n"
        
    message.reply(resp.strip())
