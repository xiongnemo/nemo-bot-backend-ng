"""
Builtin Tools — Context exploration functions for the agent.
"""

from __future__ import annotations

from core.message import Message
from nemollm.types import ToolDefinition
from store.message_store import MessageStore
from store.state_store import StateStore
from runtime.sender import Sender
import json
import logging
logger = logging.getLogger(__name__)


# 1. Search Chat History
SEARCH_HISTORY_DEF = ToolDefinition(
    name="search_chat_history",
    description=(
        "在当前群聊或私聊的历史消息中搜索。支持按发言人（昵称/名片/账号ID）查某人最近的发言，或按正文关键词检索。"
        "【重要用法】要查某位群友最近的发言记录时，只传 user 参数（优先传其账号ID，或群名片/昵称），query 务必留空不要填！"
        "严禁把发言人昵称填进 query（除非你想搜正文里包含该词的消息）。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "消息正文搜索关键词（可选，如 '烤肉' 或 '开会'）。查某人最近说了什么时必须留空或填 '*'，不要把发言人名字填在这里！",
            },
            "user": {
                "type": "string",
                "description": "发言人的账号ID或群名片/昵称（可选，支持模糊与简繁匹配；优先传纯账号ID如 '512065954'，或昵称如 '嘉欣'，无需带 '@'。不填则搜全群）。",
            },
            "limit": {"type": "integer", "description": "返回最多结果条数", "default": 15},
        },
        "required": [],
    },
)

def _format_msg_time(r: dict) -> str:
    ts = r.get("timestamp")
    if ts:
        import time
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    return str(r.get("created_at") or "")

def search_history_executor(args: dict, msg: Message, store: MessageStore) -> dict:
    query = (args.get("query") or "").strip()
    user = (args.get("user") or "").strip()
    limit = int(args.get("limit") or 15)
    group_id = msg.context.group_id
    dm_user_id = msg.context.user_id if not group_id else ""

    results = store.search(query=query, user=user, group_id=group_id, dm_user_id=dm_user_id, limit=limit)

    note_prefix = ""
    # Graceful fallback: if both `user` and `query` were passed and yielded 0 hits,
    # check if `query` looked like a variant of the user's name and fall back to their recent messages.
    if not results and user and query and query != "*":
        user_only = store.search(query="", user=user, group_id=group_id, dm_user_id=dm_user_id, limit=limit)
        if user_only:
            from store.message_store import _normalize_handle
            qn = _normalize_handle(query)
            un = _normalize_handle(user)
            sample_names = {_normalize_handle(r.get("user_name") or "") for r in user_only}
            looks_like_name = (
                qn == un
                or (len(qn) >= 2 and (qn in un or un in qn))
                or any(qn and (qn in sn or sn in qn) for sn in sample_names if sn)
            )
            if looks_like_name:
                results = user_only
                note_prefix = f"（已自动按发言人 '{user}' 返回其最近发言）\n"
            else:
                return {
                    "result": (
                        f"未找到发言人匹配 '{user}' 且正文包含 '{query}' 的消息。"
                        f"（注：该发言人在本群有历史消息，如需查看其全部最近发言，请将 query 留空仅传 user='{user}'）"
                    )
                }

    if not results:
        target_desc = f"发言人匹配 '{user}' 的" if user else "全群"
        kw_desc = f"包含 '{query}' 的" if query and query != "*" else ""
        return {"result": f"未找到{target_desc}{kw_desc}消息。"}

    formatted = []
    for r in results:
        sender = r.get("user_name") or r.get("user_id") or "Unknown"
        sender_id_info = f"({r.get('user_id')})" if r.get('user_id') and r.get('user_name') else ""
        body = (r.get("text") or "").strip()
        imgs_raw = r.get("imgs_json") or ""
        has_imgs = bool(imgs_raw and imgs_raw != "[]")
        if not body and has_imgs:
            body = "[附图]"
        elif body and has_imgs:
            body = f"{body} [附图]"
        elif not body:
            continue
        formatted.append(f"[{_format_msg_time(r)}] {sender}{sender_id_info}: {body}")

    if not formatted:
        return {"result": "找到的记录均为空消息（无文本或图片）。"}
    return {"result": note_prefix + "\n".join(formatted)}


# 2. Get Recent Messages
RECENT_MESSAGES_DEF = ToolDefinition(
    name="get_recent_messages",
    description="获取当前群聊或私聊最近的聊天记录。用于了解当前的对话上下文、刚才是谁在说话。",
    parameters={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "description": "返回多少条最新消息", "default": 20},
        },
    },
)

def recent_messages_executor(args: dict, msg: Message, store: MessageStore) -> dict:
    limit = args.get("limit", 20)
    
    results = store.recent(group_id=msg.context.group_id, user_id=msg.context.user_id, limit=limit)
    
    if not results:
        return {"result": "暂无近期消息。"}
        
    formatted = []
    for r in results:
        sender = r.get("user_name") or r.get("user_id") or "Unknown"
        msg_id_info = f" [msg_id: {r.get('message_id')}]" if r.get('message_id') else ""
        formatted.append(f"[{_format_msg_time(r)}]{msg_id_info} {sender}: {r.get('text')}")
        
    return {"result": "\n".join(formatted)}



# 3. Memory Tools
REMEMBER_FACT_DEF = ToolDefinition(
    name="remember_fact",
    description="主动将关于当前用户或当前群组的重要事实写入长期记忆。当你认为某个信息对未来的对话有长期价值时（例如用户的名字、喜好、群组规则等），务必调用此工具进行保存。",
    parameters={
        "type": "object",
        "properties": {
            "scope": {"type": "string", "enum": ["user", "group"], "description": "记忆的生效范围。如果是用户的个人信息选 user，如果是群组的公共规则选 group。"},
            "fact": {"type": "string", "description": "需要记住的具体事实，尽量精简准确。"}
        },
        "required": ["scope", "fact"]
    }
)

def remember_fact_executor(args: dict, msg: Message, store: StateStore) -> dict:
    scope_type = args.get("scope", "user")
    fact = args.get("fact", "").strip()
    
    if not fact:
        return {"result": "记录失败：事实内容不能为空。"}

    from store.affinity_store import is_affinity_stat_text
    if is_affinity_stat_text(fact):
        return {"result": "拒绝记录：好感度/亲密度分数是实时变化的动态数据，不允许写入长期记忆（会造成陈旧数字污染）。需要分数时请调用 query_affinity 工具实时获取。"}
        
    if scope_type == "group" and msg.context.group_id:
        scope_key = f"group_{msg.context.group_id}"
    else:
        scope_key = f"user_{msg.context.user_id}"
        
    facts = store.get("memory", scope_key, "facts", default=[])
    if fact not in facts:
        facts.append(fact)
        store.set("memory", scope_key, "facts", facts)
        return {"result": f"已成功记入长期记忆 ({scope_type}): {fact}"}
    return {"result": f"该事实已存在于长期记忆中 ({scope_type})。"}

FORGET_FACT_DEF = ToolDefinition(
    name="forget_fact",
    description="从长期记忆中删除不再准确或用户要求遗忘的事实。",
    parameters={
        "type": "object",
        "properties": {
            "scope": {"type": "string", "enum": ["user", "group"], "description": "记忆的作用域"},
            "fact": {"type": "string", "description": "需要被删除的具体事实（需要精确匹配）"}
        },
        "required": ["scope", "fact"]
    }
)

# 5. Think / Brainstorm
THINK_DEF = ToolDefinition(
    name="think",
    description="用于分段思考。当你需要进行复杂推理、长篇规划或避免超时崩溃时，请将你的中间思考过程写在这里。每次思考不要输出过长，可以分多次调用。",
    parameters={
        "type": "object",
        "properties": {
            "thought": {"type": "string", "description": "你当前的思考过程或计划的一小部分。"}
        },
        "required": ["thought"]
    }
)

def forget_fact_executor(args: dict, msg: Message, store: StateStore) -> dict:
    scope_type = args.get("scope", "user")
    fact = args.get("fact", "").strip()
    
    if scope_type == "group" and msg.context.group_id:
        scope_key = f"group_{msg.context.group_id}"
    else:
        scope_key = f"user_{msg.context.user_id}"
        
    facts = store.get("memory", scope_key, "facts", default=[])
    if fact in facts:
        facts.remove(fact)
        store.set("memory", scope_key, "facts", facts)
        return {"result": f"已成功从长期记忆 ({scope_type}) 中删除: {fact}"}
    return {"result": f"找不到该事实，无法删除 ({scope_type})。请确保精确匹配。"}


# 6. User Profile & Affinity
UPDATE_PROFILE_DEF = ToolDefinition(
    name="update_profile",
    description="更新当前用户的结构化画像档案。当你在对话中感知到用户的称呼偏好、职业、生日、爱好、性格特点或其他值得备注的信息时，主动调用此工具记录。画像严格按用户隔离，只影响当前对话用户。",
    parameters={
        "type": "object",
        "properties": {
            "field": {
                "type": "string",
                "enum": ["nickname", "occupation", "birthday", "hobbies", "personality", "notes"],
                "description": "画像字段：nickname 称呼偏好 / occupation 职业 / birthday 生日 / hobbies 爱好 / personality 性格 / notes 备注",
            },
            "action": {
                "type": "string",
                "enum": ["set", "append", "remove"],
                "description": "set: 覆盖设置；append: 向列表字段追加；remove: 删除某项或清除字段",
            },
            "value": {"type": "string", "description": "字段内容，精简准确。"},
        },
        "required": ["field", "action", "value"],
    },
)

def update_profile_executor(args: dict, msg: Message) -> dict:
    from runtime import context
    if context.profile_store is None:
        return {"error": "画像系统未启用。"}
    field = args.get("field", "")
    action = args.get("action", "append")
    result = context.profile_store.apply(
        msg.context.user_id, field, action, args.get("value", ""),
    )
    # Sharing personal info is a rewarded affinity event (once per field, ever)
    if action in ("set", "append") and result.startswith("已更新") and context.affinity_store is not None:
        try:
            bonus = context.affinity_store.grant_profile_share(msg.context.user_id, field)
            if bonus:
                result += f"（好感度 +{bonus:.0f}：感谢分享！）"
        except Exception:
            logger.exception("profile share bonus failed")
    return {"result": result}


QUERY_AFFINITY_DEF = ToolDefinition(
    name="query_affinity",
    description="查询你对当前用户的实时好感度：分数、关系等级、连续互动天数、今日加分明细。当用户询问好感度/分数/关系/今天赚了多少好感度时，必须调用此工具获取实时数据后再回答，严禁凭记忆或历史对话里的旧数字作答。",
    parameters={"type": "object", "properties": {}},
)

def query_affinity_executor(args: dict, msg: Message) -> dict:
    from runtime import context
    if context.affinity_store is None:
        return {"error": "好感度系统未启用。"}
    st = context.affinity_store.get_state(msg.context.user_id)
    daily = st.get("daily", {})
    events = [f"{e.get('note', '')} +{e.get('pts', 0)}" for e in daily.get("events", [])]
    chat_gain = float(daily.get("chat_gain", 0.0))
    if chat_gain:
        events.append(f"聊天互动 +{chat_gain:.1f}")
    llm_delta = float(daily.get("llm_delta", 0.0))
    if llm_delta:
        events.append(f"情绪调整 {llm_delta:+.1f}")
    result = {
        "score": round(st["score"], 1),
        "level": f"{st['level']} Lv.{st['lv']}",
        "streak_days": (st.get("streak") or {}).get("days", 0),
        "total_interactions": st.get("total_interactions", 0),
        "today_total": st.get("today_total", 0),
        "today_breakdown": events or ["今日暂无收获"],
    }
    nxt = st.get("next_level")
    if nxt:
        result["next_level"] = f"距离「{nxt['name']}」还差 {nxt['need']} 分"
    if st.get("titles"):
        result["titles"] = st["titles"]
    weekly = st.get("weekly") or {}
    ch = weekly.get("challenge")
    if ch:
        progress = weekly.get(ch["metric"], 0)
        status = "✅ 已达成" if weekly.get("done") else f"{progress}/{ch['target']}"
        result["weekly_challenge"] = f"{ch['name']}（{status}，奖励 +{ch['reward']:.0f}）"
    return {"result": result}


QUERY_AFFINITY_HISTORY_DEF = ToolDefinition(
    name="query_affinity_history",
    description="查询当前用户好感度的变动历史：近几天的分数趋势图、每一笔加减分流水（时间/原因/来源）、按当前速度的升级预测。当用户想知道好感度是怎么变的、为什么涨/掉了、要多久升级时调用。",
    parameters={
        "type": "object",
        "properties": {
            "days": {"type": "integer", "description": "回看天数，1-30，默认 7"},
        },
    },
)

def query_affinity_history_executor(args: dict, msg: Message) -> dict:
    from runtime import context
    if context.affinity_store is None:
        return {"error": "好感度系统未启用。"}
    from datetime import datetime
    from store.affinity_store import render_sparkline
    days = max(1, min(int(args.get("days") or 7), 30))
    store = context.affinity_store
    uid = msg.context.user_id
    st = store.get_state(uid)
    timeline = store.get_timeline(uid, days=days)

    result: dict = {"current_score": round(st["score"], 1), "level": f"{st['level']} Lv.{st['lv']}"}

    scores = [t["end_score"] for t in timeline] + [round(st["score"], 1)]
    if len(scores) >= 2:
        result["trend"] = f"{render_sparkline(scores)} （{scores[0]} → {scores[-1]}，近{len(scores)}个数据点）"
    daily_rollups = [
        f"{t['date']}: 收盘 {t['end_score']}（聊天+{t['chat']} 事件+{t['event']} 情绪{t['llm']:+} 反思{t['refl']:+}）"
        for t in timeline
    ]
    if daily_rollups:
        result["daily_rollups"] = daily_rollups

    history = st.get("history") or []
    records = []
    for h in history[-15:]:
        ts_str = datetime.fromtimestamp(h.get("ts", 0)).strftime("%m-%d %H:%M")
        src_map = {"llm": "情绪", "reflection": "夜间反思", "admin": "管理员", "event": "事件"}
        records.append(f"[{ts_str}] {h.get('delta', 0):+.1f} {h.get('reason', '')}（{src_map.get(h.get('source'), h.get('source'))}）")
    result["recent_records"] = records or ["暂无变动流水"]

    nxt = st.get("next_level")
    if nxt and timeline:
        gains = [t["chat"] + t["event"] + t["llm"] + t["refl"] for t in timeline]
        avg = sum(gains) / len(gains)
        if avg > 0.1:
            import math
            result["upgrade_eta"] = f"按最近 {len(gains)} 天的平均速度（每天 {avg:+.1f}），约 {math.ceil(nxt['need'] / avg)} 天后升到「{nxt['name']}」"
        else:
            result["upgrade_eta"] = f"最近几天几乎没有净增长，距离「{nxt['name']}」还差 {nxt['need']} 分，多来互动吧"
    return {"result": result}


GIFT_AFFINITY_DEF = ToolDefinition(
    name="gift_affinity",
    description="替当前用户向另一位用户赠送好感度（对方 +2，赠送者因暖心 +1）。当用户明确表达想把好感度送给某人/请某人喝奶茶之类的赠礼意图时调用。限制：赠送者需达到「熟悉」等级，每天只能送一次。",
    parameters={
        "type": "object",
        "properties": {
            "target_user_id": {"type": "string", "description": "接收方用户 ID（QQ号）。群聊里可以从发言前缀 (ID: xxx) 获取。"},
        },
        "required": ["target_user_id"],
    },
)

def gift_affinity_executor(args: dict, msg: Message) -> dict:
    from runtime import context
    if context.affinity_store is None:
        return {"error": "好感度系统未启用。"}
    target = str(args.get("target_user_id") or "").strip()
    if not target:
        return {"error": "缺少 target_user_id。"}
    r = context.affinity_store.gift(msg.context.user_id, target)
    if not r.get("ok"):
        return {"result": f"赠礼失败：{r.get('reason', '未知原因')}"}
    return {"result": f"赠礼成功 🎁 对方好感度 +{r['received']:.0f}（现 {r['target_score']}），你也因为暖心 +1（现 {r['giver_score']}）。"}


ADJUST_AFFINITY_DEF = ToolDefinition(
    name="adjust_affinity",
    description="微调你对当前用户的好感度。仅当用户的言行让你产生明显情绪波动时调用：温暖/贴心/有趣的举动加分（正数），无礼/冒犯/恶意的言行扣分（负数）。单次幅度 ±5 以内，每日总额受限。平淡的日常对话不要调用。",
    parameters={
        "type": "object",
        "properties": {
            "delta": {"type": "number", "description": "好感度变化量，范围 -5 到 +5。"},
            "reason": {"type": "string", "description": "调整原因，简短一句话。"},
        },
        "required": ["delta", "reason"],
    },
)

def adjust_affinity_executor(args: dict, msg: Message) -> dict:
    from runtime import context
    if context.affinity_store is None:
        return {"error": "好感度系统未启用。"}
    try:
        delta = float(args.get("delta", 0))
    except (TypeError, ValueError):
        return {"error": "delta 必须是数字。"}
    reason = (args.get("reason") or "").strip() or "未说明"
    r = context.affinity_store.adjust(msg.context.user_id, delta, reason, source="llm")
    if delta != 0 and r.get("applied_delta", 0) == 0:
        return {
            "result": f"好感度今日模型微调额度已达上限（每日上限10分）。实际调整 +0.0（原因：{reason}）。当前 {r['score']:.1f}/100，关系等级：{r['level']}。今日请勿再尝试调用 adjust_affinity 工具。"
        }
    return {
        "result": f"好感度已调整 {r['applied_delta']:+.1f}（原因：{reason}）。当前 {r['score']:.1f}/100，关系等级：{r['level']}。"
    }

def think_executor(args: dict, msg: Message, sender: Sender = None, state_store: StateStore = None) -> dict:
    thought = args.get("thought", "")
    if sender and state_store:
        try:
            gid = msg.context.group_id
            uid = msg.context.user_id
            scope_key = f"agent:{msg.frontend}:group:{gid}" if gid else f"agent:{msg.frontend}:dm:{uid}"
            verbose_level = state_store.get("agent", "verbose_level", scope_key, default=0)
            if verbose_level >= 1:
                sender.send_text(msg.to_dict(), f"202: nemo: {thought}", reply=True)
        except Exception:
            pass
    return {"result": f"思考已记录 (Length: {len(thought)} chars)。"}

SEND_MESSAGE_DEF = ToolDefinition(
    name="send_message",
    description="向用户或群聊发送文本消息。可用于长任务进度播报、或顺便回复上下文中的其他群友历史发言。系统严格限制：在一轮对话中，对出现过的每个人最多只能发送 1 条消息（严禁向同一人多次发送刷屏）。如果指定了 message_id，则会直接引用回复该特定历史消息；若不指定则默认回复当前触发消息（当 is_reply 为 true 时）。注意：如果当前思考已结束且只想回答当前用户，请直接在文本中自然回复即可，严禁多此一举调用此工具。",
    parameters={
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "要发送的消息内容"},
            "is_reply": {"type": "boolean", "description": "是否以引用回复的形式发送，默认为 true", "default": True},
            "message_id": {"type": "string", "description": "可选。指定要引用回复的具体消息 ID（例如在【两次交互之间的群聊现场发言】中看到的 [msg_id: xxx]）。若传入此项且 is_reply 为 true，将直接针对该条历史消息发起引用回复；若不传则默认回复当前触发你的消息。"},
        },
        "required": ["text"],
    },
)

def send_message_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    text = args.get("text", "")
    is_reply = args.get("is_reply", True)
    target_id = args.get("message_id") or args.get("target_id")
    if sender:
        sender.send_text(msg.to_dict(), text, reply=is_reply, target_id=str(target_id).strip() if target_id else None)
    return {"result": f"消息已发送（已引用回复 message_id={target_id}）" if target_id else "消息已发送。"}

ADD_REMINDER_DEF = ToolDefinition(
    name="send_delayed_message",
    description="设置一个一次性定时提醒。经过指定的时间后，系统会直接把消息发送给用户。（警告：这个工具仅仅是当复读机给用户发消息，绝对不会唤醒你！如果你需要在未来执行查询或任何操作，必须使用 schedule_agent_delay_job，否则任务会失败！）",
    parameters={
        "type": "object",
        "properties": {
            "days": {"type": "integer", "description": "多久之后触发（天数，必须大于等于0）", "default": 0, "minimum": 0},
            "hours": {"type": "integer", "description": "多久之后触发（小时数，必须大于等于0）", "default": 0, "minimum": 0},
            "minutes": {"type": "integer", "description": "多久之后触发（分钟数，必须大于等于0）", "default": 0, "minimum": 0},
            "message": {"type": "string", "description": "提醒时发送的内容"}
        },
        "required": ["message"]
    }
)

def add_reminder_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    if not scheduler: return {"error": "Scheduler not available"}
    from datetime import datetime, timedelta
    import uuid
    from scheduler.jobs import user_notification_job
    try:
        days = int(args.get("days", 0))
        hours = int(args.get("hours", 0))
        minutes = int(args.get("minutes", 0))
        if days < 0 or hours < 0 or minutes < 0:
            return {"error": "时间间隔不能为负数 (days, hours, or minutes)"}
        if days == 0 and hours == 0 and minutes == 0:
            return {"error": "必须设置一个大于0的时间间隔 (days, hours, or minutes)"}
        run_time = datetime.now() + timedelta(days=days, hours=hours, minutes=minutes)
    except Exception as e:
        return {"error": f"Invalid delay_minutes format: {e}"}
    
    job_id = f"reminder_{uuid.uuid4().hex[:8]}"
    scheduler.add_date_job(job_id, user_notification_job, run_time, message_dict=msg.to_dict(), text=args.get("message", ""), is_reply=True)
    return {"result": f"已成功设置提醒，将于 {run_time.strftime('%Y-%m-%d %H:%M:%S')} 触发。任务ID: {job_id}"}

ADD_CRON_DEF = ToolDefinition(
    name="send_recurring_message",
    description="设置一个周期性的定时任务。触发时会自动发送消息给用户。（警告：这仅仅是复读机发消息，绝对不会唤醒你！如果你需要在未来循环执行查询等操作，必须使用 schedule_agent_cron_job，否则任务会失败！）",
    parameters={
        "type": "object",
        "properties": {
            "cron_expr": {"type": "string", "description": "标准 Cron 表达式，如 '0 16 * * *'"},
            "message": {"type": "string", "description": "提醒时发送的内容"}
        },
        "required": ["cron_expr", "message"]
    }
)

def add_cron_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    if not scheduler: return {"error": "Scheduler not available"}
    import uuid
    from scheduler.jobs import user_notification_job
    cron_expr = args.get("cron_expr", "")
    
    job_id = f"cron_{uuid.uuid4().hex[:8]}"
    try:
        scheduler.add_cron_job(job_id, user_notification_job, cron_expr, message_dict=msg.to_dict(), text=args.get("message", ""), is_reply=False)
    except Exception as e:
        return {"error": f"Invalid cron expression: {e}"}
    return {"result": f"已成功设置周期任务。Cron: {cron_expr}。任务ID: {job_id}"}

LIST_JOBS_DEF = ToolDefinition(
    name="list_jobs",
    description="列出当前用户/群聊的所有已设定的定时提醒和周期任务。",
    parameters={"type": "object", "properties": {}}
)
def list_jobs_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    if not scheduler: return {"error": "Scheduler not available"}
    jobs = scheduler.scheduler.get_jobs()
    if not jobs:
        return {"result": "当前没有任何定时任务。"}
    
    lines = []
    for j in jobs:
        lines.append(f"- ID: {j.id} | Trigger: {j.trigger} | Next Run: {j.next_run_time}")
    return {"result": "当前任务列表：\n" + "\n".join(lines)}

DELETE_JOB_DEF = ToolDefinition(
    name="delete_job",
    description="删除/取消一个指定的定时任务。",
    parameters={
        "type": "object",
        "properties": {
            "job_id": {"type": "string", "description": "要删除的任务 ID"}
        },
        "required": ["job_id"]
    }
)
def delete_job_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    if not scheduler: return {"error": "Scheduler not available"}
    job_id = args.get("job_id")
    if not job_id:
        return {"error": "Missing job_id"}
        
    if str(job_id).startswith("system:"):
        return {"result": "拒绝访问：这是一个内置的系统级守护进程。若要修改或停止，请联系超级管理员修改底层代码或配置。"}
    
    job = scheduler.scheduler.get_job(job_id)
    if not job:
        return {"error": f"找不到任务ID: {job_id}"}
        
    scheduler.scheduler.remove_job(job_id)
    return {"result": f"成功删除任务: {job_id}"}

# ======================================================================
# Agent Autonomy Tools (Self-Scheduling)
# ======================================================================

def trigger_agent_task(frontend: str, context: dict, prompt: str, task_id: str):
    """Called by APScheduler to trigger the agent automatically."""
    try:
        from runtime import context as rt_context
        sys_ctrl = getattr(rt_context, "system_control", None)
        if sys_ctrl and not sys_ctrl.is_jobs_enabled():
            logger.info("[Scheduler] trigger_agent_task %s skipped (disabled by system_control).", task_id)
            return
        agent_runner = rt_context.agent_runner
        executor = rt_context.executor
        from core.message import Message
        import time
        
        # Inject the task_id into the prompt so the agent has context
        enriched_prompt = f"[定时任务/Cron Job 触发: {task_id}]\n{prompt}"
        
        msg_dict = {
            "frontend": frontend,
            "context": context,
            "request": {"command": "agent_chat", "args": enriched_prompt},
            # Dummy fields required by Message/Sender
            "message_id": f"trigger_{task_id}",
            "time": int(time.time()),
            "type": "group" if context.get("group_id") else "private",
        }
        
        def run_and_send():
            msg = Message(msg_dict)
            msg.role = "user"
            msg.text = enriched_prompt
            msg.timestamp = time.time()
            
            actions = agent_runner.run(msg, enriched_prompt)
            rt_context.sender.deliver_actions(msg_dict, actions)
            
        executor.submit_dispatch(run_and_send)
    except Exception as e:
        logger.error(f"Failed to trigger agent task {task_id}: {e}")

SCHEDULE_AGENT_CRON_DEF = ToolDefinition(
    name="schedule_agent_cron_job",
    description="给自己（Agent）设定一个基于 Cron 表达式的定时任务。时间到了之后，系统会自动用设定的 Prompt 唤醒你，并将你处理后的结果发送回当前群聊。",
    parameters={
        "type": "object",
        "properties": {
            "job_id": {"type": "string", "description": "定时任务的唯一ID"},
            "cron_expr": {"type": "string", "description": "Cron表达式，如 '0 9 * * *' (每天早上9点)"},
            "prompt": {"type": "string", "description": "唤醒你时系统会向你发送的指令内容。如: '请去搜索昨晚的美股新闻并总结发出来'"}
        },
        "required": ["job_id", "cron_expr", "prompt"]
    }
)
def schedule_agent_cron_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    if not scheduler: return {"error": "Scheduler not available"}
    job_id = args.get("job_id")
    cron_expr = args.get("cron_expr")
    prompt = args.get("prompt")
    
    if not job_id or not cron_expr or not prompt:
        return {"error": "Missing parameters"}
        
    context = {"group_id": msg.context.group_id, "user_id": msg.context.user_id}
    
    try:
        scheduler.add_cron_job(
            job_id,
            trigger_agent_task,
            cron_expr,
            frontend=msg.frontend,
            context=context,
            prompt=prompt,
            task_id=job_id
        )
        return {"result": f"成功为你设定 Cron 任务 [{job_id}]，计划时间 [{cron_expr}]。"}
    except Exception as e:
        return {"error": str(e)}

SCHEDULE_AGENT_INTERVAL_DEF = ToolDefinition(
    name="schedule_agent_interval_job",
    description="给自己（Agent）设定一个间隔执行的任务。时间到了之后，系统会自动用设定的 Prompt 唤醒你，并将你处理后的结果发送回当前群聊。",
    parameters={
        "type": "object",
        "properties": {
            "job_id": {"type": "string", "description": "定时任务的唯一ID"},
            "minutes": {"type": "integer", "description": "间隔的分钟数", "default": 0},
            "hours": {"type": "integer", "description": "间隔的小时数", "default": 0},
            "prompt": {"type": "string", "description": "唤醒你时系统会向你发送的指令内容。"}
        },
        "required": ["job_id", "prompt"]
    }
)
def schedule_agent_interval_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    if not scheduler: return {"error": "Scheduler not available"}
    job_id = args.get("job_id")
    minutes = args.get("minutes", 0)
    hours = args.get("hours", 0)
    prompt = args.get("prompt")
    
    if not job_id or not prompt or (minutes == 0 and hours == 0):
        return {"error": "Missing parameters or invalid interval"}
        
    context = {"group_id": msg.context.group_id, "user_id": msg.context.user_id, "message_id": msg.context.message_id}
    
    try:
        scheduler.add_interval_job(
            job_id,
            trigger_agent_task,
            minutes=minutes,
            hours=hours,
            frontend=msg.frontend,
            context=context,
            prompt=prompt,
            task_id=job_id
        )
        return {"result": f"成功为你设定间隔任务 [{job_id}]，间隔 {hours}小时 {minutes}分钟。"}
    except Exception as e:
        return {"error": str(e)}


SPAWN_SUBAGENT_DEF = ToolDefinition(
    name="spawn_subagent",
    description="立刻派发一个后台子代理(Subagent)去执行耗时或复杂的研究任务。它会在后台静默运行，不会阻塞当前群聊/私聊的对话。当它运行完毕后，会自动将结果总结并发送回当前聊天上下文。用于应对'帮我搜集一份报告'等需要大量时间和步骤的任务。",
    parameters={
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "你给这个子代理派发的详尽任务指令（相当于你对它说的 prompt）"}
        },
        "required": ["prompt"]
    }
)

def spawn_subagent_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    prompt = args.get("prompt")
    if not prompt:
        return {"error": "Missing prompt"}
        
    try:
        from runtime import context as rt_context
        agent_runner = rt_context.agent_runner
        executor = rt_context.executor
        import time
        from core.message import Message
        import uuid
        
        task_id = f"subagent_{uuid.uuid4().hex[:8]}"
        enriched_prompt = f"[后台子代理任务: {task_id}]\n{prompt}"
        
        msg_dict = {
            "frontend": msg.frontend,
            "context": {
                "group_id": msg.context.group_id,
                "user_id": msg.context.user_id,
                "message_id": msg.context.message_id
            },
            "request": {"command": "agent_chat", "args": enriched_prompt},
            "message_id": f"trigger_{task_id}",
            "time": int(time.time()),
            "type": "group" if msg.context.group_id else "private",
        }
        
        def run_and_send():
            m = Message(msg_dict)
            m.role = "user"
            m.text = enriched_prompt
            m.timestamp = time.time()
            
            actions = agent_runner.run(m, enriched_prompt)
            rt_context.sender.deliver_actions(msg_dict, actions)
            
        executor.submit_dispatch(run_and_send)
        return {"result": f"已成功启动后台子代理 (ID: {task_id})。它将在后台执行任务并自动把结果发回这里。"}
    except Exception as e:
        return {"error": str(e)}

SCHEDULE_AGENT_DELAY_DEF = ToolDefinition(
    name="schedule_agent_delay_job",
    description="给自己（Agent）设定一个一次性的延时任务。经过指定时间后，系统会自动用设定的 Prompt 唤醒你，并将你处理后的结果发送回当前群聊。用于“X分钟/小时后帮我做某事”。",
    parameters={
        "type": "object",
        "properties": {
            "job_id": {"type": "string", "description": "定时任务的唯一ID"},
            "days": {"type": "integer", "description": "多久之后触发（天数）", "default": 0, "minimum": 0},
            "hours": {"type": "integer", "description": "多久之后触发（小时数）", "default": 0, "minimum": 0},
            "minutes": {"type": "integer", "description": "多久之后触发（分钟数）", "default": 0, "minimum": 0},
            "prompt": {"type": "string", "description": "唤醒你时系统会向你发送的指令内容。"}
        },
        "required": ["job_id", "prompt"]
    }
)
def schedule_agent_delay_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    if not scheduler: return {"error": "Scheduler not available"}
    from datetime import datetime, timedelta
    job_id = args.get("job_id")
    days = int(args.get("days", 0))
    hours = int(args.get("hours", 0))
    minutes = int(args.get("minutes", 0))
    prompt = args.get("prompt")
    
    if not job_id or not prompt:
        return {"error": "Missing job_id or prompt"}
    if days < 0 or hours < 0 or minutes < 0:
        return {"error": "时间间隔不能为负数"}
    if days == 0 and hours == 0 and minutes == 0:
        return {"error": "必须设置一个大于0的时间间隔"}
        
    run_time = datetime.now() + timedelta(days=days, hours=hours, minutes=minutes)
    context = {"group_id": msg.context.group_id, "user_id": msg.context.user_id, "message_id": msg.context.message_id}
    
    try:
        scheduler.add_date_job(
            job_id,
            trigger_agent_task,
            run_time,
            frontend=msg.frontend,
            context=context,
            prompt=prompt,
            task_id=job_id
        )
        return {"result": f"成功为你设定一次性延时任务 [{job_id}]，将于 {run_time.strftime('%Y-%m-%d %H:%M:%S')} 触发。"}
    except Exception as e:
        logger.error(f"Error in schedule_agent_delay_executor: {e}", exc_info=True)
        return {"error": str(e)}

SCHEDULE_AGENT_AT_TIME_DEF = ToolDefinition(
    name="schedule_agent_at_time_job",
    description="给自己（Agent）设定一个指定绝对时间的定时任务。时间到了之后，系统会自动用设定的 Prompt 唤醒你，并将你处理后的结果发送回当前群聊。用于“在今天下午2点帮我做某事”等指定时刻的任务。注意：你必须严格将时间格式化为 'YYYY-MM-DD HH:MM:SS'。绝对不要使用口语化时间！",
    parameters={
        "type": "object",
        "properties": {
            "job_id": {"type": "string", "description": "定时任务的唯一ID"},
            "target_time": {"type": "string", "description": "任务触发的绝对时间，必须严格采用格式：YYYY-MM-DD HH:MM:SS (例如：2026-07-03 14:00:00)"},
            "prompt": {"type": "string", "description": "唤醒你时系统会向你发送的指令内容。"}
        },
        "required": ["job_id", "target_time", "prompt"]
    }
)
def schedule_agent_at_time_executor(args: dict, msg: Message, sender: Sender = None, scheduler=None) -> dict:
    if not scheduler: return {"error": "Scheduler not available"}
    from datetime import datetime
    job_id = args.get("job_id")
    target_time_str = args.get("target_time")
    prompt = args.get("prompt")
    
    if not job_id or not prompt or not target_time_str:
        return {"error": "Missing job_id, target_time or prompt"}
        
    try:
        run_time = datetime.strptime(target_time_str, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return {"error": f"target_time 格式错误。收到了 '{target_time_str}'，但必须严格为 'YYYY-MM-DD HH:MM:SS'"}
        
    if run_time < datetime.now():
        return {"error": "设定的时间不能早于当前时间！"}
        
    context = {"group_id": msg.context.group_id, "user_id": msg.context.user_id, "message_id": msg.context.message_id}
    
    try:
        scheduler.add_date_job(
            job_id,
            trigger_agent_task,
            run_time,
            frontend=msg.frontend,
            context=context,
            prompt=prompt,
            task_id=job_id
        )
        return {"result": f"成功为你设定绝对时间任务 [{job_id}]，将于 {run_time.strftime('%Y-%m-%d %H:%M:%S')} 准时触发。"}
    except Exception as e:
        logger.error(f"Error in schedule_agent_at_time_executor: {e}", exc_info=True)
        return {"error": str(e)}

# ======================================================================
# Feed Hub Tools
# ======================================================================

ADD_CHANNEL_DEF = ToolDefinition(
    name="add_channel",
    description="在系统中新增一个资讯频道。用于后续接收外部脚本的新闻推送。",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "频道唯一名称（如 jinshi, cctv）"},
            "description": {"type": "string", "description": "该频道的详细描述"},
            "enable_gatekeeper": {"type": "boolean", "description": "是否开启 Gatekeeper 大模型审核，默认为 true。若为 false 则该频道新消息免审直通广播。"}
        },
        "required": ["name"]
    }
)

def add_channel_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    name = args.get("name")
    description = args.get("description", "")
    enable_gk = 1 if args.get("enable_gatekeeper", True) else 0
    if not name:
        return {"error": "Missing channel name"}

    from config import is_superuser
    if not is_superuser(msg.frontend, msg.context.user_id):
        return {"error": "权限不足：仅管理员/超级用户可以创建新的资讯频道。"}

    try:
        from runtime import context
        conn = context.db.get_conn()
        conn.execute("INSERT INTO channels (name, description, enable_gatekeeper) VALUES (?, ?, ?)", (name, description, enable_gk))
        conn.commit()
        gk_desc = "已开启 Gatekeeper 审核" if enable_gk == 1 else "已关闭 Gatekeeper (免审直通)"
        return {"result": f"频道 {name} 创建成功 ({gk_desc})。"}
    except Exception as e:
        return {"error": str(e)}


LIST_CHANNELS_DEF = ToolDefinition(
    name="list_channels",
    description="列出系统中所有已注册的资讯频道及其描述与 Gatekeeper 审核状态。",
    parameters={
        "type": "object",
        "properties": {},
        "required": []
    }
)

def list_channels_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    try:
        from runtime import context
        conn = context.db.get_conn()
        cur = conn.execute("SELECT name, description, enable_gatekeeper FROM channels")
        channels = cur.fetchall()
        if not channels:
            return {"result": "当前没有注册任何频道。"}
        result = "当前系统中的资讯频道如下：\n"
        for c in channels:
            desc = c['description'] or "无描述"
            gk_flag = c['enable_gatekeeper'] if 'enable_gatekeeper' in c.keys() else 1
            gk_desc = "已开启" if gk_flag == 1 else "已关闭(免审直通)"
            result += f"- {c['name']}: {desc} [Gatekeeper: {gk_desc}]\n"
        return {"result": result.strip()}
    except Exception as e:
        return {"error": str(e)}

UPDATE_CHANNEL_DEF = ToolDefinition(
    name="update_channel",
    description="更新一个已有频道的描述信息或 Gatekeeper 审核状态。",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "要更新的频道名称"},
            "description": {"type": "string", "description": "新的频道描述，可选"},
            "enable_gatekeeper": {"type": "boolean", "description": "是否开启 Gatekeeper 审核，可选"}
        },
        "required": ["name"]
    }
)

def update_channel_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    name = args.get("name")
    description = args.get("description")
    enable_gatekeeper = args.get("enable_gatekeeper")
    if not name:
        return {"error": "Missing name"}

    from config import is_superuser
    if not is_superuser(msg.frontend, msg.context.user_id):
        return {"error": "权限不足：仅管理员/超级用户可以更新资讯频道。"}

    try:
        from runtime import context
        conn = context.db.get_conn()
        cur = conn.execute("SELECT id, description, enable_gatekeeper FROM channels WHERE name = ?", (name,))
        row = cur.fetchone()
        if not row:
            return {"error": f"频道 {name} 不存在"}

        updates = []
        params = []
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        if enable_gatekeeper is not None:
            updates.append("enable_gatekeeper = ?")
            params.append(1 if enable_gatekeeper else 0)

        if not updates:
            return {"result": f"频道 {name} 无需更新。"}

        params.append(name)
        conn.execute(f"UPDATE channels SET {', '.join(updates)} WHERE name = ?", tuple(params))
        conn.commit()
        return {"result": f"频道 {name} 更新成功。"}
    except Exception as e:
        return {"error": str(e)}


SET_CHANNEL_GATEKEEPER_DEF = ToolDefinition(
    name="set_channel_gatekeeper",
    description="开启、关闭或查询资讯频道的 AI 守门员 (Gatekeeper) 审核状态。关闭后该频道的新动态将跳过大模型审核直接免审广播（适用于交易员/博主等低频关键动态源）；开启后恢复大模型评估去重。当 enable 参数未传时，执行查询操作。",
    parameters={
        "type": "object",
        "properties": {
            "channel_name": {
                "type": "string",
                "description": "频道名称（如 'gate_streamer', 'odaily_news'），支持 'all' 表示操作所有频道"
            },
            "enable": {
                "type": "boolean",
                "description": "可选。true: 开启 Gatekeeper 审核；false: 关闭 Gatekeeper（免审直通广播）。如果不传，则查询当前 Gatekeeper 状态。"
            }
        },
        "required": ["channel_name"]
    }
)

def set_channel_gatekeeper_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    channel_name = args.get("channel_name")
    enable = args.get("enable")
    if not channel_name:
        return {"error": "缺少必要参数: channel_name"}

    try:
        from runtime import context
        conn = context.db.get_conn()

        # If enable is not specified, treat as query (READ)
        if enable is None:
            if channel_name.lower() == "all":
                cur = conn.execute("SELECT name, description, enable_gatekeeper FROM channels")
                rows = cur.fetchall()
                if not rows:
                    return {"result": "系统中目前没有任何频道。"}
                res = "各频道 Gatekeeper 状态如下：\n"
                for r in rows:
                    gk_flag = r['enable_gatekeeper'] if 'enable_gatekeeper' in r.keys() else 1
                    st = "已开启" if gk_flag == 1 else "已关闭(免审直通)"
                    res += f"- {r['name']}: {st}\n"
                return {"result": res.strip()}
            else:
                cur = conn.execute("SELECT name, description, enable_gatekeeper FROM channels WHERE name = ?", (channel_name,))
                row = cur.fetchone()
                if not row:
                    return {"error": f"频道 '{channel_name}' 不存在"}
                gk_flag = row['enable_gatekeeper'] if 'enable_gatekeeper' in row.keys() else 1
                st = "已开启" if gk_flag == 1 else "已关闭(免审直通)"
                return {"result": f"频道 '{channel_name}' 的 Gatekeeper 当前状态为: {st}"}

        # Security check: verify superuser permission for write/update
        from config import is_superuser
        if not is_superuser(msg.frontend, msg.context.user_id):
            return {"error": "权限不足：仅管理员/超级用户可以更改频道的 Gatekeeper 状态。"}

        flag = 1 if enable else 0
        status_desc = "已开启 (正常大模型审核评估)" if flag == 1 else "已关闭 (免审直通，新消息直接广播)"

        if channel_name.lower() == "all":
            conn.execute("UPDATE channels SET enable_gatekeeper = ?", (flag,))
            conn.commit()
            return {"result": f"已成功为所有频道更新 Gatekeeper 状态为: {status_desc}"}
        else:
            cur = conn.execute("SELECT id FROM channels WHERE name = ?", (channel_name,))
            if not cur.fetchone():
                return {"error": f"频道 '{channel_name}' 不存在"}
            conn.execute("UPDATE channels SET enable_gatekeeper = ? WHERE name = ?", (flag, channel_name))
            conn.commit()
            return {"result": f"频道 '{channel_name}' 的 Gatekeeper 状态更新成功: {status_desc}"}
    except Exception as e:
        return {"error": str(e)}


SEARCH_FEEDS_DEF = ToolDefinition(
    name="search_feeds",
    description="内部 7×24 小时实时金融快讯与资讯库（核心涵盖金十数据 jinshi_finance、Odaily 星球日报 odaily_news 等秒级财经快讯与行业突发）。当用户询问资产行情异动（如‘为什么暴跌/暴涨’、‘发生什么了’、‘有什么最新消息/快讯’、‘突发利空利好’）时，必须优先使用本工具进行事件归因！支持关键词逻辑：空格表示 AND（同时包含），竖线 | 表示 OR（或者包含），建议中英双语（如 '黄金 | 金价 | 美联储 | Gold'）。如果想直接获取最近发布的最新突发快讯，可留空或传 '*'。",
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词，支持空格(AND)与竖线|(OR)，如 '黄金 | 金价'。若想获取最新发布的全部快讯，可留空或传 '*'。"},
            "channel_name": {"type": "string", "description": "限制搜索某个特定频道 (如 'jinshi_finance', 'odaily_news')，可选"},
            "limit": {"type": "integer", "description": "返回条数", "default": 5}
        },
        "required": []
    }
)

def search_feeds_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    query = (args.get("query") or "").strip()
    channel_name = (args.get("channel_name") or "").strip()
    limit = args.get("limit", 5)
    
    generic_keywords = {"最新", "热点", "所有", "全部", "all", "latest", "news", "新闻", "快讯", "消息", "今日", "*", "最新热点", "最新消息"}

    try:
        from runtime import context
        conn = context.db.get_conn()
        sql = "SELECT id, channel_name, title, content, created_at FROM feeds WHERE 1=1"
        params = []
        
        is_generic_query = not query or query.lower() in generic_keywords

        if not is_generic_query:
            or_groups = [g.strip() for g in query.split('|') if g.strip()]
            if not or_groups:
                or_groups = [query]
            
            group_sqls = []
            for group in or_groups:
                keywords = group.split()
                if not keywords: continue
                kw_sqls = []
                for kw in keywords:
                    kw_sqls.append("(title LIKE ? OR content LIKE ?)")
                    params.extend([f"%{kw}%", f"%{kw}%"])
                group_sqls.append("(" + " AND ".join(kw_sqls) + ")")
                
            if group_sqls:
                sql += " AND (" + " OR ".join(group_sqls) + ")"
            
        if channel_name:
            sql += " AND channel_name = ?"
            params.append(channel_name)
        sql += " ORDER BY original_time DESC LIMIT ?"
        params.append(limit)
        
        cur = conn.execute(sql, tuple(params))
        rows = cur.fetchall()
        if not rows:
            # Fallback to latest breaking news so the agent still gets real-time market pulse
            cur_fb = conn.execute(
                "SELECT id, channel_name, title, content, created_at FROM feeds ORDER BY original_time DESC LIMIT ?",
                (min(limit, 5),)
            )
            fb_rows = cur_fb.fetchall()
            if fb_rows:
                results = [f"（未检索到包含 '{query}' 的专属快讯，为你展示最近发布的最新实时资讯）:"]
                for r in fb_rows:
                    results.append(f"ID: {r['id']} | [{r['channel_name']}] {r['title']}\n正文: {r['content']}")
                return {"result": "\n\n".join(results), "_is_feed_search": True, "_feed_results": results}
            return {"result": "没有找到相关资讯。"}
            
        results = []
        for r in rows:
            results.append(f"ID: {r['id']} | [{r['channel_name']}] {r['title']}\n正文: {r['content']}")
        
        # We add a hidden flag _is_feed_search so runner.py can intercept this specific tool
        return {"result": "\n\n".join(results), "_is_feed_search": True, "_feed_results": results}
    except Exception as e:
        return {"error": str(e)}

GET_FEED_BY_ID_DEF = ToolDefinition(
    name="get_feed_by_id",
    description="通过新闻的唯一 ID 获取该条资讯的完整正文内容。当 search_feeds 仅返回标题时，可使用此工具获取详情。",
    parameters={
        "type": "object",
        "properties": {
            "feed_id": {"type": "integer", "description": "要查询的新闻 ID"}
        },
        "required": ["feed_id"]
    }
)

MERGE_CHANNELS_DEF = ToolDefinition(
    name="merge_channels",
    description="将源频道(source)合并到目标频道(target)。这会将源频道的所有新闻和订阅转移到目标频道，然后删除源频道。",
    parameters={
        "type": "object",
        "properties": {
            "source": {"type": "string", "description": "要被合并并删除的频道"},
            "target": {"type": "string", "description": "保留下来的目标频道"}
        },
        "required": ["source", "target"]
    }
)

def merge_channels_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    source = args.get("source")
    target = args.get("target")
    if not source or not target:
        return {"error": "Missing source or target"}
    if source == target:
        return {"error": "Source and target must be different"}

    from config import is_superuser
    if not is_superuser(msg.frontend, msg.context.user_id):
        return {"error": "权限不足：仅管理员/超级用户可以合并或删除资讯频道。"}

    try:
        from runtime import context
        conn = context.db.get_conn()
        cur = conn.execute("SELECT id FROM channels WHERE name = ?", (source,))
        if not cur.fetchone():
            return {"error": f"源频道 {source} 不存在"}
            
        cur = conn.execute("SELECT id FROM channels WHERE name = ?", (target,))
        if not cur.fetchone():
            return {"error": f"目标频道 {target} 不存在"}
            
        # Update feeds
        conn.execute("UPDATE feeds SET channel_name = ? WHERE channel_name = ?", (target, source))
        # Update subscriptions
        conn.execute("UPDATE subscriptions SET channel_name = ? WHERE channel_name = ?", (target, source))
        # Delete source channel
        conn.execute("DELETE FROM channels WHERE name = ?", (source,))
        conn.commit()
        return {"result": f"成功将频道 {source} 合并至 {target}。"}
    except Exception as e:
        return {"error": str(e)}

DELETE_CHANNEL_DEF = ToolDefinition(
    name="delete_channel",
    description="删除指定的资讯频道及其关联的订阅和历史资讯（仅管理员/超级用户可用）。",
    parameters={
        "type": "object",
        "properties": {
            "channel_name": {"type": "string", "description": "要删除的频道唯一名称（如 'bojicoin'）"}
        },
        "required": ["channel_name"]
    }
)

def delete_channel_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    channel_name = args.get("channel_name")
    if not channel_name:
        return {"error": "缺少必要参数: channel_name"}

    from config import is_superuser
    if not is_superuser(msg.frontend, msg.context.user_id):
        return {"error": "权限不足：仅管理员/超级用户可以删除资讯频道。"}

    try:
        from runtime import context
        conn = context.db.get_conn()
        cur = conn.execute("SELECT id FROM channels WHERE name = ?", (channel_name,))
        if not cur.fetchone():
            return {"error": f"频道 '{channel_name}' 不存在"}

        conn.execute("DELETE FROM channels WHERE name = ?", (channel_name,))
        conn.commit()
        return {"result": f"已成功删除频道 '{channel_name}' 及其关联数据。"}
    except Exception as e:
        return {"error": str(e)}


SUBSCRIBE_CHANNEL_DEF = ToolDefinition(
    name="subscribe_channel",
    description="让当前群聊订阅某个资讯频道，并设置关注关键词（白名单），可选设置过滤词（黑名单）。命中白名单且不包含黑名单的新闻将会被推送到当前群聊。支持通配符（* 匹配任意多个字符，? 匹配单个字符，如 '技术*Pro'）。",
    parameters={
        "type": "object",
        "properties": {
            "channel_name": {"type": "string", "description": "要订阅的频道名称。如果需要订阅所有频道，请传入 'all'。"},
            "keywords": {"type": "string", "description": "关注关键词列表（白名单），多个用逗号分隔。只有命中关键词的新闻才会推送。支持传入 'all' 或 '*' 接收全部，支持通配符（如 '黄金*突破'）。"},
            "blacklist_keywords": {"type": "string", "description": "可选。黑名单过滤词列表，多个用逗号分隔。即使命中了白名单，只要内容包含黑名单词汇也会被过滤丢弃。支持通配符（如 '技术*Pro'）。"}
        },
        "required": ["channel_name", "keywords"]
    }
)

def subscribe_channel_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    channel_name = args.get("channel_name")
    keywords = args.get("keywords")
    blacklist_keywords = args.get("blacklist_keywords", "")
    if blacklist_keywords is None:
        blacklist_keywords = ""
    blacklist_keywords = blacklist_keywords.strip()

    if not channel_name or not keywords:
        return {"error": "Missing parameters"}
        
    target_group = f"{msg.frontend}:{msg.context.group_id}" if msg.context.group_id else f"{msg.frontend}:{msg.context.user_id}"
    
    try:
        from runtime import context
        conn = context.db.get_conn()
        if channel_name.lower() == "all":
            cur = conn.execute("SELECT name FROM channels")
            channels = [row["name"] for row in cur.fetchall()]
            if not channels:
                return {"error": "系统内当前没有任何频道。"}
            for ch in channels:
                conn.execute("DELETE FROM subscriptions WHERE channel_name = ? AND target_group = ?", (ch, target_group))
                conn.execute(
                    "INSERT INTO subscriptions (channel_name, target_group, keywords, blacklist_keywords) VALUES (?, ?, ?, ?)",
                    (ch, target_group, keywords, blacklist_keywords)
                )
            conn.commit()
            extra = f"，黑名单过滤词: [{blacklist_keywords}]" if blacklist_keywords else ""
            return {"result": f"成功在所有 {len(channels)} 个频道上更新了订阅关注关键词: [{keywords}]{extra}"}
        else:
            # Check single channel
            cur = conn.execute("SELECT id FROM channels WHERE name = ?", (channel_name,))
            if not cur.fetchone():
                return {"error": f"频道 {channel_name} 不存在"}
                
            conn.execute("DELETE FROM subscriptions WHERE channel_name = ? AND target_group = ?", (channel_name, target_group))
            conn.execute(
                "INSERT INTO subscriptions (channel_name, target_group, keywords, blacklist_keywords) VALUES (?, ?, ?, ?)",
                (channel_name, target_group, keywords, blacklist_keywords)
            )
            conn.commit()
            extra = f"，黑名单过滤词: [{blacklist_keywords}]" if blacklist_keywords else ""
            return {"result": f"成功订阅(并覆盖)频道 {channel_name}，当前关注关键词: [{keywords}]{extra}"}
    except Exception as e:
        return {"error": str(e)}



UNSUBSCRIBE_CHANNEL_DEF = ToolDefinition(
    name="unsubscribe_channel",
    description="让当前群聊退订（取消订阅）某个资讯频道，停止接收其推送。",
    parameters={
        "type": "object",
        "properties": {
            "channel_name": {"type": "string", "description": "要退订的频道名称。如果需要退订所有频道，请传入 'all'。"}
        },
        "required": ["channel_name"]
    }
)

def unsubscribe_channel_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    channel_name = args.get("channel_name")
    if not channel_name:
        return {"error": "Missing channel_name"}
        
    target_group = f"{msg.frontend}:{msg.context.group_id}" if msg.context.group_id else f"{msg.frontend}:{msg.context.user_id}"
    
    try:
        from runtime import context
        conn = context.db.get_conn()
        
        if channel_name.lower() == "all":
            conn.execute("DELETE FROM subscriptions WHERE target_group = ?", (target_group,))
            conn.commit()
            return {"result": "已成功退订当前群聊的所有资讯频道。"}
        else:
            cur = conn.execute("SELECT id FROM subscriptions WHERE channel_name = ? AND target_group = ?", (channel_name, target_group))
            if not cur.fetchone():
                return {"result": f"当前群聊尚未订阅频道 {channel_name}，无需退订。"}
                
            conn.execute("DELETE FROM subscriptions WHERE channel_name = ? AND target_group = ?", (channel_name, target_group))
            conn.commit()
            return {"result": f"已成功退订频道 {channel_name}。"}
    except Exception as e:
        return {"error": str(e)}


SET_SUBSCRIPTION_BLACKLIST_DEF = ToolDefinition(
    name="set_subscription_blacklist",
    description="设置或修改当前群聊/私聊已订阅频道的黑名单过滤词。包含黑名单词汇的新闻会被直接过滤拦截，不予推送给当前群聊。支持通配符（* 匹配任意多个字符，? 匹配单个字符，如 '技术*Pro'）。",
    parameters={
        "type": "object",
        "properties": {
            "channel_name": {"type": "string", "description": "要设置黑名单的频道名称。如果要对当前群聊所有已订阅频道统一设置，请传入 'all'。"},
            "blacklist_keywords": {"type": "string", "description": "黑名单关键词列表，多个用逗号分隔。支持通配符（如 '技术*Pro'）。传入 'clear' 或空字符串可清空黑名单。"}
        },
        "required": ["channel_name", "blacklist_keywords"]
    }
)

def set_subscription_blacklist_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    channel_name = args.get("channel_name")
    blacklist_keywords = args.get("blacklist_keywords", "")
    if not channel_name or blacklist_keywords is None:
        return {"error": "缺少必要参数: channel_name 或 blacklist_keywords"}
        
    if str(blacklist_keywords).strip().lower() in ("clear", "none", "清空", "清除"):
        blacklist_keywords = ""
    else:
        blacklist_keywords = str(blacklist_keywords).strip()

    target_group = f"{msg.frontend}:{msg.context.group_id}" if msg.context.group_id else f"{msg.frontend}:{msg.context.user_id}"

    try:
        from runtime import context
        conn = context.db.get_conn()
        if channel_name.lower() == "all":
            cur = conn.execute("SELECT id FROM subscriptions WHERE target_group = ?", (target_group,))
            if not cur.fetchall():
                return {"error": "当前群聊尚未订阅任何频道，请先订阅频道。"}
            conn.execute("UPDATE subscriptions SET blacklist_keywords = ? WHERE target_group = ?", (blacklist_keywords, target_group))
            conn.commit()
            return {"result": f"已成功为所有已订阅频道更新黑名单过滤词: [{blacklist_keywords}]" if blacklist_keywords else "已成功清空所有已订阅频道的黑名单过滤词。"}
        else:
            cur = conn.execute("SELECT id FROM subscriptions WHERE channel_name = ? AND target_group = ?", (channel_name, target_group))
            if not cur.fetchone():
                return {"error": f"当前群聊尚未订阅频道 {channel_name}，无法设置黑名单。请先订阅该频道。"}
            conn.execute("UPDATE subscriptions SET blacklist_keywords = ? WHERE channel_name = ? AND target_group = ?", (blacklist_keywords, channel_name, target_group))
            conn.commit()
            return {"result": f"已成功为频道 {channel_name} 更新黑名单过滤词: [{blacklist_keywords}]" if blacklist_keywords else f"已成功清空频道 {channel_name} 的黑名单过滤词。"}
    except Exception as e:
        return {"error": str(e)}


LIST_MY_SUBSCRIPTIONS_DEF = ToolDefinition(
    name="list_my_subscriptions",
    description="查询当前群聊或私聊已经订阅的所有资讯频道及其关注关键词（白名单）与过滤词（黑名单）。",
    parameters={"type": "object", "properties": {}}
)

def list_my_subscriptions_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    target_group = f"{msg.frontend}:{msg.context.group_id}" if msg.context.group_id else f"{msg.frontend}:{msg.context.user_id}"
    
    try:
        from runtime import context
        conn = context.db.get_conn()
        cur = conn.execute("SELECT channel_name, keywords, blacklist_keywords FROM subscriptions WHERE target_group = ?", (target_group,))
        rows = cur.fetchall()
        
        if not rows:
            return {"result": "当前尚未订阅任何资讯频道。"}
            
        result = "当前群聊/私聊的订阅列表如下：\n"
        for r in rows:
            bl = r['blacklist_keywords'] if ('blacklist_keywords' in r.keys() and r['blacklist_keywords']) else "无"
            result += f"- 频道 [{r['channel_name']}], 白名单关键词: [{r['keywords']}], 黑名单过滤词: [{bl}]\n"
        return {"result": result.strip()}
    except Exception as e:
        return {"error": str(e)}

def get_feed_by_id_executor(args: dict, msg: Message, sender: Sender = None) -> dict:
    feed_id = args.get("feed_id")
    if not feed_id:
        return {"error": "缺少 feed_id 参数"}
        
    try:
        from runtime import context
        conn = context.db.get_conn()
        cur = conn.execute("SELECT channel_name, title, content, original_time FROM feeds WHERE id = ?", (feed_id,))
        row = cur.fetchone()
        if not row:
            return {"error": f"找不到 ID 为 {feed_id} 的新闻。"}
            
        import time
        date_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(row["original_time"]))
        return {
            "result": f"标题: [{row['channel_name']}] {row['title']}\n时间: {date_str}\n\n{row['content']}"
        }
    except Exception as e:
        return {"error": str(e)}

TOOL_SEARCH_DEF = ToolDefinition(
    name="tool_search",
    description=(
        "按需加载【扩展工具目录】中延迟工具的完整参数 Schema。"
        "当你需要使用尚未在当前工具列表中的工具（如生图、股票、汇率、天气、好感查询、订阅管理、定时任务、管理员运维等）时，"
        "请先调用本工具加载，下一回合即可直接调用。"
        "支持：1) 精确加载 'select:工具1,工具2'（推荐，一次可加载多个）；2) 关键词搜索如 '汇率'、'生图 提示词'、'定时提醒'。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "精确加载用 'select:工具名1,工具名2'，或输入中英文关键词检索相关工具。",
            },
            "max_results": {
                "type": "integer",
                "description": "关键词检索最多返回的工具数量（默认 5，上限 8）。",
            },
        },
        "required": ["query"],
    },
)


def tool_search_executor(args: dict, msg: Message, registry) -> dict:
    query = str(args.get("query") or "").strip()
    max_results = int(args.get("max_results") or 5)
    if not query:
        return {"error": "请提供 query 参数（例如 'select:image_gen,skill_gpt_image_prompting' 或关键词 '汇率'）。"}

    matched, denied = registry.search_deferred_tools_with_meta(
        query=query,
        frontend=msg.frontend,
        user_id=msg.context.user_id,
        max_results=max_results,
    )

    loaded_summary = []
    loaded_names = []
    for defn in matched:
        loaded_names.append(defn.name)
        first_line = (defn.description or "").strip().splitlines()[0] if defn.description else ""
        loaded_summary.append({
            "name": defn.name,
            "summary": first_line[:140],
            "required": (defn.parameters or {}).get("required", []),
        })

    result: dict = {
        "loaded": loaded_summary,
        "_loaded_tool_names": loaded_names,
    }
    if loaded_names:
        result["hint"] = "以上工具的完整参数 Schema 已加载至当前会话工具列表，下一轮可直接调用。"
    else:
        result["hint"] = "未找到匹配的可加载工具，请核对【扩展工具目录】中的工具名或换个关键词重试。"
    if denied:
        result["denied_superuser_only"] = denied
        result["permission_note"] = "部分请求的工具仅限超级管理员使用，当前用户无权加载。"
    return result


def register_builtin_tools(registry, message_store: MessageStore, state_store: StateStore, scheduler=None):
    """Register all builtin tools with injected dependencies."""

    registry.register_builtin(
        TOOL_SEARCH_DEF,
        lambda args, msg, sender: tool_search_executor(args, msg, registry),
    )

    registry.register_builtin(
        SPAWN_SUBAGENT_DEF,
        lambda args, msg, sender: spawn_subagent_executor(args, msg, sender, scheduler),
    )
    registry.register_builtin(
        SEARCH_HISTORY_DEF,
        lambda args, msg, sender: search_history_executor(args, msg, message_store),
    )
    
    registry.register_builtin(
        RECENT_MESSAGES_DEF,
        lambda args, msg, sender: recent_messages_executor(args, msg, message_store),
    )

    registry.register_builtin(
        REMEMBER_FACT_DEF,
        lambda args, msg, sender: remember_fact_executor(args, msg, state_store),
    )

    registry.register_builtin(
        FORGET_FACT_DEF,
        lambda args, msg, sender: forget_fact_executor(args, msg, state_store),
    )

    registry.register_builtin(
        UPDATE_PROFILE_DEF,
        lambda args, msg, sender: update_profile_executor(args, msg),
    )

    registry.register_builtin(
        ADJUST_AFFINITY_DEF,
        lambda args, msg, sender: adjust_affinity_executor(args, msg),
    )

    registry.register_builtin(
        QUERY_AFFINITY_DEF,
        lambda args, msg, sender: query_affinity_executor(args, msg),
    )

    registry.register_builtin(
        QUERY_AFFINITY_HISTORY_DEF,
        lambda args, msg, sender: query_affinity_history_executor(args, msg),
    )

    registry.register_builtin(
        GIFT_AFFINITY_DEF,
        lambda args, msg, sender: gift_affinity_executor(args, msg),
    )
    
    from config import backend_config
    if not backend_config.get("agent", {}).get("disable_think_tool", False):
        registry.register_builtin(
            THINK_DEF,
            lambda args, msg, sender: think_executor(args, msg, sender, state_store),
        )
    
    registry.register_builtin(
        SEND_MESSAGE_DEF,
        lambda args, msg, sender: send_message_executor(args, msg, sender),
    )
    registry.register_builtin(
        ADD_REMINDER_DEF,
        lambda args, msg, sender: add_reminder_executor(args, msg, sender, scheduler),
    )
    registry.register_builtin(
        ADD_CRON_DEF,
        lambda args, msg, sender: add_cron_executor(args, msg, sender, scheduler),
    )
    registry.register_builtin(
        LIST_JOBS_DEF,
        lambda args, msg, sender: list_jobs_executor(args, msg, sender, scheduler),
    )
    registry.register_builtin(
        DELETE_JOB_DEF,
        lambda args, msg, sender: delete_job_executor(args, msg, sender, scheduler),
    )
    
    # Agent Autonomy Tools
    registry.register_builtin(
        SCHEDULE_AGENT_CRON_DEF,
        lambda args, msg, sender: schedule_agent_cron_executor(args, msg, sender, scheduler),
    )
    registry.register_builtin(
        SCHEDULE_AGENT_INTERVAL_DEF,
        lambda args, msg, sender: schedule_agent_interval_executor(args, msg, sender, scheduler),
    )
    registry.register_builtin(
        SCHEDULE_AGENT_DELAY_DEF,
        lambda args, msg, sender: schedule_agent_delay_executor(args, msg, sender, scheduler),
    )
    registry.register_builtin(
        SCHEDULE_AGENT_AT_TIME_DEF,
        lambda args, msg, sender: schedule_agent_at_time_executor(args, msg, sender, scheduler),
    )
    
    # Feed Hub Tools
    registry.register_builtin(ADD_CHANNEL_DEF, add_channel_executor)
    registry.register_builtin(LIST_CHANNELS_DEF, list_channels_executor)
    registry.register_builtin(UPDATE_CHANNEL_DEF, update_channel_executor)
    registry.register_builtin(DELETE_CHANNEL_DEF, delete_channel_executor)
    registry.register_builtin(SET_CHANNEL_GATEKEEPER_DEF, set_channel_gatekeeper_executor)
    registry.register_builtin(MERGE_CHANNELS_DEF, merge_channels_executor)
    registry.register_builtin(SUBSCRIBE_CHANNEL_DEF, subscribe_channel_executor)
    registry.register_builtin(UNSUBSCRIBE_CHANNEL_DEF, unsubscribe_channel_executor)
    registry.register_builtin(SET_SUBSCRIPTION_BLACKLIST_DEF, set_subscription_blacklist_executor)
    registry.register_builtin(LIST_MY_SUBSCRIPTIONS_DEF, list_my_subscriptions_executor)
    registry.register_builtin(SEARCH_FEEDS_DEF, search_feeds_executor)
    registry.register_builtin(GET_FEED_BY_ID_DEF, get_feed_by_id_executor)
    
    from agent.skills import register_skills
    register_skills(registry)
