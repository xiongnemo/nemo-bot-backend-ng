"""
AgentRunner — The main loop that manages the LLM conversation and tool calls.
"""

from __future__ import annotations

import json
import logging
from typing import List, Callable

from core.message import Message
from core.types import Action
from nemollm import ChatMessage
from nemollm.base import BaseLLMClient
from nemollm.memory import ConversationMemory
from store.conversation_store import ConversationStore

from store.state_store import StateStore
from .prompts import build_prompt_parts, build_system_prompt
from .tool_executor import ToolExecutor
from .tool_registry import ToolRegistry

logger = logging.getLogger(__name__)


import re as _re

AFFINITY_CLAIM_RE = _re.compile(r"好感度?\s*(?:[+＋\-－]|加了?|减了?|扣了?)\s*\d")
AFFINITY_WRITE_TOOLS = {"adjust_affinity", "gift_affinity", "admin_affinity"}


SINGLE_TURN_TOOL_LIMITS = {
    "adjust_affinity": (1, "错误：在一轮对话中好感度微调工具只能调用一次，请勿重复调用！请停止工具调用并输出最终回复。"),
}


def affinity_claim_without_call(reply_text: str, turn_tool_names: list[str]) -> bool:
    """True when the reply claims an affinity change but no affinity-write tool ran this turn."""
    if not reply_text or not AFFINITY_CLAIM_RE.search(reply_text):
        return False
    return not any(t in AFFINITY_WRITE_TOOLS for t in turn_tool_names)


def _sanitize_messages(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Ensure tool calls and tool responses are properly paired and valid."""
    cleaned = []
    seen_tc_ids = set()
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.role == "tool":
            i += 1
            continue
        elif msg.role == "assistant" and msg.tool_calls:
            tool_msgs = []
            j = i + 1
            while j < len(messages) and messages[j].role == "tool":
                tool_msgs.append(messages[j])
                j += 1
            
            unique_tcs = []
            for tc in msg.tool_calls:
                if tc.id not in seen_tc_ids:
                    unique_tcs.append(tc)
                    seen_tc_ids.add(tc.id)
            msg.tool_calls = unique_tcs

            expected_ids = {tc.id for tc in msg.tool_calls if tc.id}
            found_ids = {tm.tool_call_id for tm in tool_msgs if tm.tool_call_id}
            
            if not msg.tool_calls:
                if msg.content:
                    cleaned.append(ChatMessage(role="assistant", content=msg.content))
            elif expected_ids and not expected_ids.issubset(found_ids):
                if msg.content:
                    cleaned.append(ChatMessage(role="assistant", content=msg.content))
            else:
                cleaned.append(msg)
                cleaned.extend([tm for tm in tool_msgs if tm.tool_call_id in expected_ids])
            i = j
        else:
            cleaned.append(msg)
            i += 1
            
    # Final pass: merge consecutive text-only messages to satisfy Gemini API strict alternation
    final = []
    for m in cleaned:
        if not final:
            final.append(m)
        else:
            last = final[-1]
            if last.role == m.role and last.role in ("user", "assistant"):
                if not getattr(last, "tool_calls", None) and not getattr(m, "tool_calls", None):
                    last.content = f"{last.content}\n\n{m.content}".strip()
                else:
                    final.append(m)
            else:
                final.append(m)
                
    return final


class AgentRunner:
    def __init__(
        self,
        memory: ConversationMemory,
        state_store: StateStore,
        tool_registry: ToolRegistry,
        tool_executor: ToolExecutor,
        max_steps: int = 8,
    ):
        self.memory = memory
        self.state_store = state_store
        self.tool_registry = tool_registry
        self.tool_executor = tool_executor
        self.max_steps = max_steps

    def run(self, message: Message, query: str, run_id: str = None, observer: Callable[[List[Action]], None] = None) -> List[Action]:
        """
        Execute the agent loop for a given query.
        Returns a list of Actions to be delivered to the user.
        """
        from config import get_platform
        # Resolve cross-platform user identity
        raw_uid = str(message.context.user_id or "")
        platform = get_platform(message.frontend)
        link_key = f"{platform}:{message.context.user_id}"
        primary_uid = self.state_store.get("user_link", "global", link_key, default=message.context.user_id)
        # Override the original ID so plugins (like core_memory) use the primary ID
        message.context.user_id = primary_uid

        gid = message.context.group_id
        uid = primary_uid

        # Scope key identifies the conversation thread
        if gid:
            scope_key = f"agent:{message.frontend}:group:{gid}"
        else:
            scope_key = f"agent:{message.frontend}:dm:{uid}"
            
        if run_id:
            self.state_store.set("agent", "latest_run_id", scope_key, run_id)
        
        # Tools eagerly sent on Step 1: compact core subset (identical across users/admins)
        # while deferred tools are discovered on demand via `tool_search`.
        if type(self.tool_registry) is ToolRegistry:
            active_tools = list(self.tool_registry.get_core_tools_for_user(message.frontend, uid))
            deferred_catalog = self.tool_registry.get_deferred_catalog_text()
        else:
            active_tools = list(self.tool_registry.get_tools_for_user(message.frontend, uid))
            deferred_catalog = ""
        active_tool_names = {t.name for t in active_tools}
        
        # We manually manage the loop here rather than just calling memory.chat() once,
        # because we need to handle multiple tool call steps within a single "turn".
        
        # 1. Load history (L2: speaker-weighted for group scopes)
        from agent.context_loader import load_weighted_history
        from config import get_context_config
        messages = load_weighted_history(
            self.memory.store, scope_key, uid, bool(gid),
            cfg=get_context_config().get("history", {}),
            state_store=self.state_store,
        )
        messages = _sanitize_messages(messages)
        
        all_imgs = list(message.request.imgs)
        reply_ctx = ""
        if getattr(message.request, "reply_to", None):
            reply_text = message.request.reply_to.get("text", "")
            reply_imgs = message.request.reply_to.get("imgs", [])
            reply_author = message.request.reply_to.get("user_name", "") or message.request.reply_to.get("user_id", "Unknown")
            if reply_imgs:
                all_imgs.extend(reply_imgs)
            reply_ctx = f"\n\n[引用回复提示：当前消息是针对群友 {reply_author} 此前发言的引用/回复]:\n>>> {reply_author} 的原话：{reply_text}".rstrip()

        img_str = ""
        recent_media_context = ""
        if all_imgs:
            img_parts = []
            for url in all_imgs:
                tag = self.state_store.get("img_tags", "global", url)
                if tag:
                    short_tag = tag[:400] + "…（完整细节可调用 vision_analyze 查看）" if len(tag) > 400 else tag
                    img_parts.append(f"[附图/Image Attached]: {url}\n<图像内容分析>: {short_tag}")
                else:
                    img_parts.append(
                        f"[附图/Image Attached]: {url}\n"
                        f"（系统提示：暂无预提取分析，如需看图请调用 `vision_analyze` 工具分析此 URL）"
                    )
            urls = "\n\n".join(img_parts)
            img_str = f"\n{urls}"

            # Check for overall summary
            summary = self.state_store.get("img_tags", "summary", message.context.message_id)
            if summary:
                short_summary = summary[:300] + "…" if len(summary) > 300 else summary
                img_str += f"\n\n<多图整体总结>: {short_summary}"
        else:
            # Ambient recent images (within 30 mins): inject ONLY into ephemeral <system-reminder>,
            # NEVER into `formatted_query` / persisted `conversations` history!
            try:
                import time as _time
                from runtime import context as rt_context
                if getattr(rt_context, "msg_store", None) is not None:
                    recent_img_msgs = rt_context.msg_store.recent_images(
                        group_id=gid, user_id="" if gid else uid, limit=3, max_age_seconds=1800.0
                    )
                    if recent_img_msgs:
                        recent_parts = []
                        for item in recent_img_msgs:
                            sender_name = item["user_name"] or item["user_id"] or "群友"
                            time_str = _time.strftime("%H:%M:%S", _time.localtime(item["timestamp"]))
                            for url in item["imgs"]:
                                if len(recent_parts) >= 3:
                                    break
                                tag = self.state_store.get("img_tags", "global", url)
                                if tag:
                                    preview = " ".join(tag.split())
                                    if len(preview) > 150:
                                        preview = preview[:150] + "…"
                                    recent_parts.append(
                                        f"- [{sender_name} {time_str}] [附图/Image Attached]: {url} | 摘要: {preview}"
                                    )
                                else:
                                    recent_parts.append(
                                        f"- [{sender_name} {time_str}] [附图/Image Attached]: {url} | 暂无分析（需看图请调 vision_analyze）"
                                    )
                            if len(recent_parts) >= 3:
                                break
                        if recent_parts:
                            recent_media_context = (
                                "【近期聊天图片参考（仅本轮可见，如需细看请调 vision_analyze）】\n"
                                + "\n".join(recent_parts)
                            )
            except Exception:
                logger.exception("Failed to load recent media context")
            
        # Files context injection
        from config import is_superuser
        is_su = is_superuser(message.frontend, message.context.user_id)

        files_str = ""
        current_files = list(getattr(message.request, "files", []))
        if getattr(message.request, "reply_to", None):
            reply_id = str(message.request.reply_to.get("message_id", ""))
            from runtime import context as rt_context
            fstore = getattr(rt_context, "file_store", None)
            if fstore and reply_id:
                current_files.extend(fstore.get_files_by_message(reply_id))

        if not current_files and is_su:
            from runtime import context as rt_context
            fstore = getattr(rt_context, "file_store", None)
            if fstore:
                recent_files = fstore.get_recent_files(
                    frontend=message.frontend,
                    group_id=gid,
                    user_id=uid if not gid else "",
                    limit=1,
                    max_age_seconds=1800.0,
                )
                current_files.extend(recent_files)

        if current_files:
            file_items = []
            for f in current_files:
                fname = f.get("file_name", "未知文件")
                fid = f.get("id") or f.get("file_id")
                fsize = f.get("file_size", 0)
                mtype = f.get("mime_type", "")
                size_kb = f"{fsize / 1024:.1f} KB" if fsize else "未知大小"

                def _is_img(item):
                    fn = (item.get("file_name") or "").lower()
                    mt = (item.get("mime_type") or "").lower()
                    return mt.startswith("image/") or fn.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"))

                if not is_su and not _is_img(f):
                    continue

                item_desc = f"- [文件: {fname}] (ID: {fid}, 大小: {size_kb}, 类型: {mtype})"
                if is_su and not _is_img(f):
                    item_desc += "\n  （系统提示：此文件已安全下载至本地。若需要阅读或分析此文件内容，请主动调用 `read_document` 工具，传入文件名或ID！）"
                file_items.append(item_desc)

            if file_items:
                files_str = "\n\n【消息附带或关联的文件列表】:\n" + "\n".join(file_items)

        # Bare @mention / wake-word in a group with empty text: pull the speaker's
        # immediately preceding message(s) (within 3 min) directly into the user turn.
        effective_query = query
        if gid and not (query or "").strip() and not reply_ctx and not all_imgs and not current_files:
            try:
                import time as _time
                from runtime import context as rt_context
                mstore = getattr(rt_context, "msg_store", None)
                if mstore is not None:
                    now_ts = _time.time()
                    recent = mstore.get_by_time_range(
                        start_time=now_ts - 180.0,
                        end_time=now_ts,
                        group_id=gid,
                        limit=15,
                        order="DESC",
                    )
                    cur_mid = str(message.context.message_id or "")
                    same_user_msgs = []
                    for r in recent:
                        rmid = str(r.get("message_id") or "")
                        if cur_mid and rmid == cur_mid:
                            continue
                        if str(r.get("user_id") or "") not in (raw_uid, str(uid)):
                            continue
                        rtxt = (r.get("text") or "").strip()
                        if not rtxt:
                            continue
                        ts_s = _time.strftime("%H:%M:%S", _time.localtime(float(r.get("timestamp") or now_ts)))
                        same_user_msgs.append(f"- [{ts_s}] {rtxt}")
                        if len(same_user_msgs) >= 3:
                            break
                    if same_user_msgs:
                        same_user_msgs.reverse()
                        effective_query = (
                            "（用户单独 @ 了你未附带文字，大概率是补充唤醒以回应其刚刚在群内发出的以下内容，请直接衔接处理）：\n"
                            + "\n".join(same_user_msgs)
                        )
            except Exception:
                logger.exception("Failed to load recent messages for bare @mention")

        # Extract non-self @mentioned group members (with exact IDs) from structured raw_message segments
        # so the Agent can directly pass exact user_ids to `search_chat_history` instead of guessing nicknames.
        mention_ctx = ""
        if gid:
            try:
                raw_msg = getattr(message.request, "raw_message", None)
                if isinstance(raw_msg, str) and raw_msg.startswith("["):
                    try:
                        raw_msg = json.loads(raw_msg)
                    except Exception:
                        raw_msg = None
                if isinstance(raw_msg, list):
                    self_id_str = str(getattr(message.context, "self_id", "") or "")
                    mentioned_parts = []
                    seen_mids = set()
                    for seg in raw_msg:
                        if not isinstance(seg, dict) or seg.get("type") != "at":
                            continue
                        seg_data = seg.get("data") or {}
                        m_uid = str(seg_data.get("qq") or seg_data.get("id") or "").strip()
                        if not m_uid or m_uid == "all" or (self_id_str and m_uid == self_id_str) or m_uid in seen_mids:
                            continue
                        seen_mids.add(m_uid)
                        m_name = str(seg_data.get("name") or "").strip()
                        mentioned_parts.append(f"{m_name} (ID: {m_uid})" if m_name else f"ID: {m_uid}")
                    if mentioned_parts:
                        mention_ctx = f"\n[本消息 @提及的群友: {', '.join(mentioned_parts)}]"
            except Exception:
                pass

        # Append new user message with speaker injection if in group.
        # `formatted_query` (without ephemeral `<system-reminder>`) is what gets persisted to history
        # so prior turns remain strictly append-only and cacheable across turns.
        if gid:
            group_info = f" (Group: {message.context.group_name})" if getattr(message.context, "group_name", "") else ""
            formatted_query = f"[{message.context.user_name} (ID: {uid}){group_info}]:\n{effective_query}{mention_ctx}{reply_ctx}{img_str}{files_str}"
        else:
            formatted_query = f"{effective_query}{reply_ctx}{img_str}{files_str}"

        # We'll collect new messages to save to history at the end
        new_messages_for_db = []
        
        # Track tool execution counts per turn for rate-limiting dangerous/duplicate tools
        turn_tool_counts: dict[str, int] = {}
        turn_sent_recipients: dict[str, str] = {}
        import threading
        turn_lock = threading.Lock()
        
        # Collect any media actions (photos, voices) generated by plugins
        media_actions = []
        
        from nemollm.registry import get_registry
        registry = get_registry()
        models = [m for _, m in registry.get_models()]
        primary_model = models[0] if models else ""
        
        # 2. Build static system prompt (KV-cacheable) + ephemeral per-turn <system-reminder>
        system_prompt, ephemeral_context = build_prompt_parts(
            message,
            self.state_store,
            model_name=primary_model,
            max_steps=self.max_steps,
            tools=active_tools,
            deferred_tools_catalog=deferred_catalog,
            recent_media_context=recent_media_context,
        )

        turn_user_content = (
            f"{ephemeral_context}\n\n{formatted_query}"
            if ephemeral_context
            else formatted_query
        )
        messages.append(ChatMessage(role="user", content=turn_user_content))
        
        verbose_level = self.state_store.get("agent", "verbose_level", scope_key, default=0)
        
        if observer and verbose_level >= 1:
            run_id_str = f" (Run ID: {run_id})" if run_id else ""
            observer([Action(kind="reply", text=f"[Nemo] 任务已收到，开始思考...{run_id_str}")])
        
        for step in range(self.max_steps):
            if run_id and self.state_store.get("sys", "cancel", run_id):
                self.state_store.set("sys", "cancel", run_id, False) # clear flag
                logger.info(f"Run {run_id} cancelled by user at step {step + 1}.")
                return [Action(kind="reply", text=f"[Nemo] 任务已强行中断 (Run ID: {run_id})")]

            resp = None
            last_err = None
            for client, actual_model in registry.get_models():
                logger.info("Agent Step %d: calling LLM (model: %s)...", step + 1, actual_model)
                try:
                    chat_kwargs = {}
                    if isinstance(client, BaseLLMClient):
                        chat_kwargs["cache_key"] = f"agent:{scope_key}"
                        chat_kwargs["cache_retention"] = "24h"
                    resp = client.chat(
                        model=actual_model,
                        messages=messages,
                        system=system_prompt,
                        tools=active_tools,
                        **chat_kwargs,
                    )
                    registry.report_success(client, actual_model)
                    break  # Success!
                except Exception as e:
                    logger.warning("Model %s failed: %s", actual_model, e)
                    last_err = e
                    continue
                    
            if not resp:
                raise RuntimeError(f"All fallback models failed. Last error: {last_err}")
            
            # Record assistant response
            msg_assistant = ChatMessage(
                role="assistant", 
                content=resp.text, 
                tool_calls=resp.tool_calls
            )
            messages.append(msg_assistant)
            new_messages_for_db.append(msg_assistant)
            
            if resp.tool_calls:
                logger.info("Agent Step %d: got %d tool calls", step + 1, len(resp.tool_calls))
                if observer and verbose_level >= 1:
                    tc_descriptions = []
                    for tc in resp.tool_calls:
                        args_str = ", ".join([f"{k}='{v}'" if isinstance(v, str) else f"{k}={v}" for k, v in (tc.arguments or {}).items()])
                        if verbose_level == 1 and len(args_str) > 80:
                            args_str = args_str[:77] + "..."
                        tc_descriptions.append(f"- {tc.name}({args_str})")
                    run_id_str = f"\n(Run ID: {run_id})" if run_id else ""
                    tools_list = "\n".join(tc_descriptions)
                    observer([Action(kind="reply", text=f"[Nemo] 正在调用:\n{tools_list}{run_id_str}")])

                # Execute all tool calls concurrently
                import concurrent.futures
                
                def execute_single_tool(tc):
                    t_name = tc.name

                    # Granular per-person rate limiting for send_message:
                    # In a single turn, at most 1 message can be sent to each person who appeared.
                    if t_name == "send_message":
                        args = tc.arguments
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except Exception:
                                args = {}
                        elif not isinstance(args, dict):
                            args = {}

                        target_mid = str(args.get("message_id") or args.get("target_id") or "").strip()
                        recipient_id = ""
                        recipient_name = ""

                        if target_mid:
                            try:
                                from runtime import context as rt_context
                                if getattr(rt_context, "msg_store", None) is not None:
                                    target_msg = rt_context.msg_store.get_by_message_id(target_mid)
                                    if target_msg:
                                        recipient_id = str(target_msg.get("user_id") or target_mid)
                                        recipient_name = str(target_msg.get("user_name") or recipient_id)
                            except Exception:
                                pass
                            if not recipient_id:
                                recipient_id = f"mid:{target_mid}"
                                recipient_name = f"消息ID {target_mid} 的发送者"
                        else:
                            recipient_id = str(message.context.user_id)
                            recipient_name = str(message.context.user_name or recipient_id)

                        with turn_lock:
                            if recipient_id in turn_sent_recipients:
                                logger.warning(
                                    "Tool send_message to %s (%s) exceeded per-person limit (1 per turn). Intercepted.",
                                    recipient_name, recipient_id,
                                )
                                return ChatMessage(
                                    role="tool",
                                    content=json.dumps({
                                        "error": f"错误：本轮对话中你已经向 {recipient_name} 发送过一条消息了！对话中出现的每个人每轮最多只能发送一条消息，请勿重复发送！请停止对其发送，直接给出最终回复。"
                                    }, ensure_ascii=False),
                                    tool_call_id=tc.id,
                                    name=t_name,
                                )
                            if len(turn_sent_recipients) >= 5:
                                logger.warning("Tool send_message exceeded max distinct recipients limit (5). Intercepted.")
                                return ChatMessage(
                                    role="tool",
                                    content=json.dumps({
                                        "error": "错误：本轮对话中已向 5 位不同的群友发送过顺带回复，达到单轮上限！请停止发送，直接在文本中给出最终回复。"
                                    }, ensure_ascii=False),
                                    tool_call_id=tc.id,
                                    name=t_name,
                                )
                            turn_sent_recipients[recipient_id] = recipient_name

                    limit_info = SINGLE_TURN_TOOL_LIMITS.get(t_name)
                    if limit_info:
                        max_cnt, err_msg = limit_info
                        with turn_lock:
                            current_cnt = turn_tool_counts.get(t_name, 0)
                            if current_cnt >= max_cnt:
                                logger.warning("Tool %s exceeded single-turn limit (%d). Intercepted.", t_name, max_cnt)
                                return ChatMessage(
                                    role="tool",
                                    content=json.dumps({"error": err_msg}, ensure_ascii=False),
                                    tool_call_id=tc.id,
                                    name=t_name,
                                )
                            turn_tool_counts[t_name] = current_cnt + 1

                    obs = self.tool_executor.execute(tc.name, tc.arguments, message)
                    if isinstance(obs, dict) and "_loaded_tool_names" in obs:
                        loaded_names = obs.pop("_loaded_tool_names") or []
                        with turn_lock:
                            for lname in loaded_names:
                                if lname not in active_tool_names:
                                    lentry = self.tool_registry.get_tool(lname)
                                    if lentry and (not lentry.requires_superuser or is_su):
                                        active_tools.append(lentry.definition)
                                        active_tool_names.add(lname)
                    if isinstance(obs, dict) and "_raw_actions" in obs:
                        raw = obs.pop("_raw_actions")
                        for a in raw:
                            if a.get("photo_url") or a.get("voice_url"):
                                media_actions.append(Action.from_dict(a))
                    return ChatMessage(
                        role="tool",
                        content=json.dumps(obs, ensure_ascii=False),
                        tool_call_id=tc.id,
                        name=tc.name,
                    )

                with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(resp.tool_calls), 10)) as executor:
                    # Submit all tools
                    future_to_tc = {executor.submit(execute_single_tool, tc): tc for tc in resp.tool_calls}
                    # Wait for all to complete in the original order
                    for tc in resp.tool_calls:
                        # Find the corresponding future
                        future = next(f for f, t in future_to_tc.items() if t == tc)
                        msg_tool = future.result()
                        messages.append(msg_tool)
                        new_messages_for_db.append(msg_tool)
                    
                # Continue loop to send tool results back to LLM
                continue
            else:
                # No tool calls, we're done
                logger.info("Agent loop finished at step %d", step + 1)
                break
        else:
            logger.warning("Agent loop reached max_steps (%d), aborting", self.max_steps)
            return [Action(kind="reply", text="[Nemo] 我想太久了，脑袋有点晕...")]
            
        # 4. Save to DB
        # Persist only clean (user, final_assistant) turns — never store raw tool outputs or
        # intermediate tool_call shells in long-term conversation history. Within the current turn,
        # full tool outputs remain in `messages` for multi-step reasoning and intra-turn KV cache;
        # across turns, omitting bulky stale tool dumps cuts token bloat by ~80%, prevents dry
        # report/JSON style contamination of the active persona, and keeps history append-only.
        active_persona = None
        try:
            from runtime import context as rt_context
            if getattr(rt_context, "persona_store", None) is not None:
                active_persona = rt_context.persona_store.get_active_persona(scope_key)
        except Exception:
            pass

        turn_tool_names = []
        for m in new_messages_for_db:
            for tc in (getattr(m, "tool_calls", None) or []):
                turn_tool_names.append(tc.name)

        self.memory.store.append(scope_key, role="user", content=formatted_query, metadata={"user_id": uid})

        final_assistant_text = (resp.text or "").strip() if resp else ""
        if final_assistant_text and final_assistant_text != "[NO_REPLY]" and "[NO_REPLY]" not in final_assistant_text:
            meta: dict = {}
            if active_persona:
                meta["persona_id"] = active_persona.id
                meta["persona_name"] = active_persona.name
            if turn_tool_names:
                meta["tools_used"] = list(dict.fromkeys(turn_tool_names))
            self.memory.store.append(
                scope_key,
                role="assistant",
                content=final_assistant_text,
                metadata=meta,
            )

        # L3: record this turn into the per-user thread and maybe compress
        try:
            from runtime import context as rt_context
            if rt_context.user_thread_store is not None:
                tool_names = turn_tool_names
                events = []
                if "adjust_affinity" in tool_names:
                    events.append("affinity")
                if "update_profile" in tool_names:
                    events.append("profile")
                scene = f"group:{gid}" if gid else "dm"
                answer_text = (resp.text or "") if resp else ""
                rt_context.user_thread_store.append_turn(
                    uid, scene, query, answer_text, tools=tool_names, events=events
                )
                if rt_context.user_thread_store.should_compress(uid) and rt_context.executor is not None:
                    rt_context.executor.submit_dispatch(rt_context.user_thread_store.compress, uid)
        except Exception:
            logger.exception("user_thread tracking failed")

        final_actions = []
        if resp and resp.text and resp.text.strip():
            final_text = resp.text.strip()
            is_duplicate = False
            for m in new_messages_for_db:
                if getattr(m, "tool_calls", None):
                    for tc in m.tool_calls:
                        if tc.name == "send_message":
                            try:
                                args = tc.arguments
                                if isinstance(args, str):
                                    args = json.loads(args)
                                if isinstance(args, dict) and "text" in args:
                                    sent_text = args["text"].strip()
                                    # If the agent already sent this text via tool, don't repeat it in the final reply
                                    if sent_text and (final_text in sent_text or sent_text in final_text):
                                        is_duplicate = True
                                        break
                            except Exception:
                                pass
            
            if not is_duplicate:
                if final_text == "[NO_REPLY]" or "[NO_REPLY]" in final_text:
                    logger.info("Agent returned [NO_REPLY], skipping final reply action.")
                else:
                    if affinity_claim_without_call(final_text, turn_tool_names):
                        logger.warning("[AffinityGuard] Reply claims an affinity change but no affinity-write tool was called this turn. scope=%s", scope_key)
                        final_text += "\n（系统提示：上面提到的好感度变动没有真正写入系统，实际分数请发送「好感度」查询为准）"
                    final_actions.append(Action(kind="reply", text=final_text))
        
        # Combine multiple images if present
        if media_actions:
            from utilities import combine_images_vertically
            image_urls = [a.photo_url for a in media_actions if a.photo_url]
            voice_actions = [a for a in media_actions if a.voice_url]
            
            if len(image_urls) > 1:
                combined_url = combine_images_vertically(image_urls)
                if combined_url:
                    final_actions.append(Action(kind="send", photo_url=combined_url))
                else:
                    # Fallback to separate images
                    for url in image_urls:
                        final_actions.append(Action(kind="send", photo_url=url))
            elif len(image_urls) == 1:
                final_actions.append(Action(kind="send", photo_url=image_urls[0]))
                
            final_actions.extend(voice_actions)
            
        return final_actions
