"""
Feed Service - Information Feed Hub Logic (Pub/Sub)
Handles parsing external feeds, keyword matching, and LLM Gatekeeper duplicate/importance checks.
"""
from __future__ import annotations

import logging
import json
import time
import re
from typing import Any
from threading import Thread

from core.message import Message
from nemollm.types import ChatMessage
from nemollm.registry import get_client
from runtime.sender import Sender
from store.database import Database
import config as app_config

logger = logging.getLogger(__name__)

# Static Gatekeeper system prompt placed in the `system` role so OpenAI / Anthropic
# automatic prompt caching can reuse the entire instruction prefix across calls.
GATEKEEPER_SYSTEM_PROMPT = """You are a smart news gateway (Gatekeeper).
You evaluate a new incoming news piece against channel context, audience subscriptions, recent news history, and recent chat context.

### Evaluation Rules
1. Advertisements, self-promotion, or low-value clickbait:
   Look out for phrases like "点击查看" (Click to view), "马上参与" (Participate now), "正在直播中" (Live broadcasting), "一图看懂" (Understand with one picture), "一文看懂" (Understand with one article), ">>", or meaningless placeholders. ALSO reject "teasing" messages (吊胃口的消息) that ask a question without providing the actual answer in the text (e.g. "what is the outlook? Read this article."). If it falls into this category, you MUST set should_forward to false, regardless of how important the topic seems.
2. Deduplication:
   Is it a duplicate or just a minor update of the events in the recent news history? Set is_duplicate to true if yes.
3. Periodic digests:
   Is it a periodic digest, morning/evening brief, or multi-topic recap (e.g. 早餐, 早报, 晚报, 每日汇总, 观点梳理)? If yes, set should_forward to false. Users only want breaking real-time single-event news.
4. Geographic & Market Relevance (Strict Noise Filter for Trading/Macro/Crypto Groups):
   - For groups focused on Gold, BTC, and US macro, REJECT routine domestic economic prints from secondary economies (e.g. routine domestic CPI/PMI/retail/trade data from Spain, UK, France, Germany, Italy, India, Australia, etc.). These do NOT move global Gold or BTC and cause severe notification fatigue.
   - ONLY forward:
     a) United States core macro (US CPI, Core PCE, Non-Farm Payrolls/NFP, ADP, Fed FOMC rate decisions, Powell speeches, US GDP).
     b) Direct breaking news about Gold/Precious Metals (XAU, COMEX, major central bank reserves change) and Crypto/Bitcoin (major regulatory actions, sovereign adoption, catastrophic exchange/whale moves).
     c) Major systemic global black swans (e.g. outbreak of war, direct major power military conflict, systemic banking collapse).
5. High Conviction Bar:
   - Only forward news that has genuine market-moving impact. When in doubt, do NOT forward.

Return your evaluation as a strict JSON object with this exact format:
{
  "is_duplicate": boolean,
  "should_forward": boolean,
  "reason": "short explanation in Chinese (必须用中文写评语，说明为何转发或为何拒绝)"
}"""

class FeedService:
    @staticmethod
    def _is_roundup_or_digest(title: str, content: str = "") -> bool:
        """
        Detect if incoming news is a multi-topic daily roundup/recap/digest/summary
        (e.g. 金十数据整理, 每日行业动态汇总, 观点梳理, 财经早餐) rather than real-time breaking news.
        """
        if not title:
            return False
            
        digest_markers = (
            "金十数据整理",
            "金十整理",
            "财经早餐",
            "要闻速递",
            "动态汇总",
            "观点梳理",
            "新闻汇总",
            "走势回顾",
            "每日复盘",
            "盘前市场要闻",
            "昨日今晨",
            "局势跟踪",
            "24小时都忙了什么",
            "事件回顾",
            "早报",
            "晚报",
            "每日总结"
        )
        return any(marker in title for marker in digest_markers)

    @staticmethod
    def _match_keyword(pattern: str, text: str) -> bool:
        r"""Check if a whitelist/blacklist keyword pattern matches inside text.

        Supports:
        - Global match: '*', 'all', '全部', '所有' (matches any text)
        - Substring match with wildcards:
          '*' matches 0-100 arbitrary characters ([\s\S]{0,100}?)
          '?' matches 1 arbitrary character ([\s\S])
          e.g. '技术*Pro' matches '技术刘Pro', '技术面分析Pro'
        - Plain substring match: if no wildcards, checks `pattern in text`.
        """
        p = pattern.strip().lower()
        if not p:
            return False
        if p in ("*", "all", "全部", "所有"):
            return True

        text_lower = text.lower()
        # Fast path: exact literal substring match
        if p in text_lower:
            return True

        # Wildcard matching
        if "*" in p or "?" in p:
            # Collapse multiple consecutive asterisks e.g. '***' -> '*'
            p_collapsed = re.sub(r"\*+", "*", p)
            regex_parts = []
            for char in p_collapsed:
                if char == "*":
                    regex_parts.append(r"[\s\S]{0,100}?")
                elif char == "?":
                    regex_parts.append(r"[\s\S]")
                else:
                    regex_parts.append(re.escape(char))
            pattern_regex = "".join(regex_parts)
            try:
                return bool(re.search(pattern_regex, text_lower))
            except re.error:
                return False

        return False

    def __init__(self, db: Database, sender: Sender):
        self.db = db
        self.sender = sender

    def handle_incoming_feed(self, payload: dict[str, Any]) -> tuple[bool, str, int]:
        """
        Process an incoming webhook feed.
        Returns: (success, message, http_status_code)
        """
        channel_name = payload.get("channel_name")
        title = payload.get("title") or ""
        content = payload.get("content")
        original_time = payload.get("original_time")
        if not original_time:
            original_time = int(time.time())
            
        meta = payload.get("meta", {})

        if not channel_name:
            return False, "Missing required field: channel_name.", 400
            
        if not content:
            # Silently filter out feeds with empty content to avoid 400 spam
            logger.info(f"Feed from channel '{channel_name}' has empty content. Ignored.")
            return True, "Ignored empty content.", 200

        conn = self.db.get_conn()

        # Check if feed is a multi-topic periodic digest/roundup (e.g. 金十数据整理, 财经早餐)
        # We save it into DB so it can be queried, but skip real-time group broadcast
        if self._is_roundup_or_digest(title, content):
            try:
                conn.execute(
                    """
                    INSERT INTO feeds (channel_name, title, content, original_time, created_at, meta_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (channel_name, title, content, original_time, time.time(), json.dumps(meta, ensure_ascii=False))
                )
                conn.commit()
            except Exception as e:
                conn.rollback()
                logger.error("Failed to insert digest feed %s: %s", channel_name, e)
            logger.info("Feed '%s' is a periodic digest/roundup. Saved to DB but skipped broadcast.", title)
            return True, "Feed accepted and saved (digest/roundup skipped for broadcast).", 200
        
        # 1. Check if channel exists, if not, auto-create it
        cur = conn.execute("SELECT id, enable_gatekeeper FROM channels WHERE name = ?", (channel_name,))
        channel_row = cur.fetchone()
        if not channel_row:
            try:
                conn.execute("INSERT INTO channels (name, description, enable_gatekeeper) VALUES (?, ?, 1)", (channel_name, "Auto-created channel"))
                conn.commit()
                logger.info("Auto-created missing channel: %s", channel_name)
                enable_gk = 1
            except Exception as e:
                logger.error("Failed to auto-create channel %s: %s", channel_name, e)
                return False, f"Channel not found and failed to create: {channel_name}", 500
        else:
            enable_gk = channel_row["enable_gatekeeper"] if "enable_gatekeeper" in channel_row.keys() else 1

        # Explicit override from payload if provided
        if payload.get("bypass_gatekeeper") is True or payload.get("skip_gatekeeper") is True:
            enable_gk = 0

        # 2. Find subscriptions for this channel
        cur = conn.execute("PRAGMA table_info(subscriptions)")
        sub_cols = {row["name"] for row in cur.fetchall()}
        if "blacklist_keywords" in sub_cols:
            cur = conn.execute("SELECT target_group, keywords, blacklist_keywords FROM subscriptions WHERE channel_name = ?", (channel_name,))
        else:
            cur = conn.execute("SELECT target_group, keywords FROM subscriptions WHERE channel_name = ?", (channel_name,))
        subs = cur.fetchall()

        # If no one subscribes, we still save it, but don't do any processing.
        matched_subs = []
        for sub in subs:
            target_group = sub["target_group"]
            keywords_str = sub["keywords"]
            blacklist_str = sub["blacklist_keywords"] if "blacklist_keywords" in sub.keys() else ""
            
            if not keywords_str:
                continue
                
            # Keyword matching (Whitelist with wildcard support)
            keywords = [k.strip() for k in keywords_str.split(",") if k.strip()]
            full_text = f"{title}\n{content}"
            
            matched_keywords = [k for k in keywords if self._match_keyword(k, full_text)]
            if matched_keywords:
                # Blacklist filtering (with wildcard support): if any blacklist pattern matches, reject the feed for this group
                if blacklist_str:
                    blacklist = [b.strip() for b in blacklist_str.split(",") if b.strip()]
                    hit_blacklist = [b for b in blacklist if self._match_keyword(b, full_text)]
                    if hit_blacklist:
                        logger.info(
                            "Feed '%s' matched whitelist %s but rejected by blacklist: %s for group %s",
                            title, matched_keywords, hit_blacklist, target_group
                        )
                        continue

                logger.info(f"Feed '{title}' matched keywords: {matched_keywords} for group {target_group}")
                matched_subs.append(target_group)

        # 3. If we have matches, invoke Gatekeeper or direct broadcast asynchronously
        # We will save to DB first, then let the async task update it and broadcast.
        
        # Insert into feeds
        try:
            cur = conn.execute(
                """
                INSERT INTO feeds (channel_name, title, content, original_time, created_at, meta_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (channel_name, title, content, original_time, time.time(), json.dumps(meta, ensure_ascii=False))
            )
            conn.commit()
            feed_id = cur.lastrowid
        except Exception as e:
            conn.rollback()
            logger.error("Failed to insert feed %s: %s", channel_name, e)
            return False, f"Database error during insert: {e}", 500
        
        if matched_subs:
            # Deduplicate target groups to avoid sending multiple identical messages
            unique_subs = list(set(matched_subs))
            # Check if Gatekeeper & broadcast are suspended during system maintenance
            from runtime import context
            sys_ctrl = getattr(context, "system_control", None)
            if sys_ctrl:
                is_gk_enabled = getattr(sys_ctrl, "is_gatekeeper_enabled", None)
                if callable(is_gk_enabled):
                    if not is_gk_enabled():
                        logger.info(
                            "[FeedService] Gatekeeper & feed broadcast skipped for feed '%s' (channel %s) - disabled by system_control / maintenance.",
                            title, channel_name
                        )
                        return True, "Feed accepted and saved (broadcast/gatekeeper suspended by maintenance).", 200
                elif hasattr(sys_ctrl, "is_master_agent_enabled") and not sys_ctrl.is_master_agent_enabled():
                    logger.info(
                        "[FeedService] Gatekeeper & feed broadcast skipped for feed '%s' (channel %s) - master agent disabled by maintenance.",
                        title, channel_name
                    )
                    return True, "Feed accepted and saved (broadcast/gatekeeper suspended by maintenance).", 200

            if enable_gk == 0:
                # Direct broadcast: bypass Gatekeeper
                conn.execute("UPDATE feeds SET is_duplicate = 0, meta_score = 100 WHERE id = ?", (feed_id,))
                conn.commit()
                msg_text = f"📢 【{channel_name} 动态更新】\n{title}\n\n{content}"
                Thread(
                    target=self._broadcast,
                    args=(unique_subs, msg_text),
                    daemon=True
                ).start()
                logger.info("Feed '%s' (channel %s) bypassed Gatekeeper and queued for direct broadcast.", title, channel_name)
                return True, "Feed accepted and queued for direct broadcast (Gatekeeper bypassed).", 200
            else:
                # Dispatch to Gatekeeper background thread
                Thread(
                    target=self._run_gatekeeper,
                    args=(feed_id, channel_name, title, content, unique_subs),
                    daemon=True
                ).start()
                return True, "Feed accepted and queued for gatekeeper evaluation.", 200
        else:
            logger.info(f"Feed '{title}' matched 0 subscriptions, skipping broadcast.")
            return True, "Feed accepted and saved (no matching subscriptions).", 200

    def _run_gatekeeper(self, feed_id: int, channel_name: str, title: str, content: str, target_groups: list[str]):
        """Runs the LLM gatekeeper and forwards to matched groups if valuable."""
        try:
            from runtime import context
            sys_ctrl = getattr(context, "system_control", None)
            if sys_ctrl:
                is_gk_enabled = getattr(sys_ctrl, "is_gatekeeper_enabled", None)
                if callable(is_gk_enabled) and not is_gk_enabled():
                    logger.info(
                        "[Gatekeeper] Skipped evaluation for feed %d (%s) (disabled by system_control / maintenance).",
                        feed_id, title
                    )
                    return
                elif hasattr(sys_ctrl, "is_master_agent_enabled") and not sys_ctrl.is_master_agent_enabled():
                    logger.info(
                        "[Gatekeeper] Skipped evaluation for feed %d (%s) (master agent disabled by maintenance).",
                        feed_id, title
                    )
                    return

            gatekeeper_models = app_config.get_gatekeeper_model()
            if not gatekeeper_models:
                logger.warning("No gatekeeper_model configured. Skipping LLM eval.")
                return

            # Context 1: Current System Time (minute precision; placed at end of user prompt for cache prefix stability)
            current_time_str = time.strftime('%Y-%m-%d %H:%M')

            from runtime import context
            conn = context.db.get_conn()

            # Context 2: Channel Description
            cur = conn.execute("SELECT description FROM channels WHERE name = ?", (channel_name,))
            channel_desc_row = cur.fetchone()
            channel_desc = channel_desc_row['description'] if channel_desc_row else "Unknown channel"

            # Context 3: Audience Subscriptions (sorted deterministically for KV cache stability)
            sorted_groups = sorted(set(target_groups))
            group_ph = ','.join(['?'] * len(sorted_groups))
            cur = conn.execute("PRAGMA table_info(subscriptions)")
            gk_sub_cols = {row["name"] for row in cur.fetchall()}
            if "blacklist_keywords" in gk_sub_cols:
                cur = conn.execute(
                    f"SELECT target_group, keywords, blacklist_keywords FROM subscriptions WHERE channel_name = ? AND target_group IN ({group_ph}) ORDER BY target_group ASC",
                    [channel_name] + sorted_groups
                )
            else:
                cur = conn.execute(
                    f"SELECT target_group, keywords FROM subscriptions WHERE channel_name = ? AND target_group IN ({group_ph}) ORDER BY target_group ASC",
                    [channel_name] + sorted_groups
                )
            subs = cur.fetchall()
            subs_lines = []
            for row in subs:
                bl = row['blacklist_keywords'] if ('blacklist_keywords' in row.keys() and row['blacklist_keywords']) else ""
                bl_text = f"，屏蔽黑名单 [{bl}]" if bl else ""
                subs_lines.append(f"- 受众 {row['target_group']}: 关注白名单 [{row['keywords']}]{bl_text}")
            subs_text = "\n".join(subs_lines) if subs_lines else "No specific keywords."

            # Context 4: Recent News History (last 3 hours, rendered chronologically ASC without shifting indices)
            cutoff = time.time() - 3 * 3600
            cur = conn.execute(
                "SELECT title, content, created_at FROM feeds WHERE channel_name = ? AND created_at > ? AND id != ? ORDER BY created_at DESC LIMIT 10",
                (channel_name, cutoff, feed_id)
            )
            history = list(reversed(cur.fetchall()))
            
            history_text = "No recent history."
            if history:
                hist_parts = []
                for row in history:
                    ts_lbl = time.strftime('%m-%d %H:%M', time.localtime(row['created_at'])) if row['created_at'] else ""
                    body_snip = (row['content'] or '').strip()[:300]
                    hist_parts.append(f"[{ts_lbl}] {row['title']}\n{body_snip}".strip())
                history_text = "\n\n".join(hist_parts)

            # Context 5: Recent Chat History (truncated per message to avoid chat-spam token burn)
            cur = conn.execute(
                f"SELECT group_id, user_name, text FROM messages WHERE group_id IN ({group_ph}) ORDER BY timestamp DESC LIMIT 15",
                sorted_groups
            )
            msgs = cur.fetchall()
            chat_hist = (
                "\n".join(
                    f"[{row['group_id']}] {row['user_name']}: {(row['text'] or '').strip()[:120]}"
                    for row in reversed(msgs)
                )
                if msgs else "No recent chat history."
            )

            # Split into two user messages so OpenAI / Anthropic KV-cache locks onto the
            # stable channel/subscriptions/news-history message (~90%+ cache hit verified live),
            # while volatile chat + current news live cleanly in the final turn message.
            stable_context_msg = f"""### Channel & Audience Subscriptions
- Channel Name: {channel_name}
- Channel Description: {channel_desc}
{subs_text}

### Recent News History (for deduplication)
{history_text}"""

            volatile_news_msg = f"""### Recent Chat History (from target groups)
{chat_hist}

### Current News to Evaluate
- Current Time: {current_time_str}
Title: {title}
Content: {content}"""

            # Request JSON mode natively with static system prompt + 24h cache affinity
            from nemollm.base import BaseLLMClient
            response = None
            last_err = None
            
            for gk_model_str in gatekeeper_models:
                try:
                    client, actual_model = get_client(gk_model_str)
                except Exception as e:
                    logger.warning(f"Could not load client for gatekeeper_model: {gk_model_str} ({e})")
                    continue
                    
                try:
                    chat_kwargs = {
                        "temperature": 0.1,
                        "response_format": "json",
                    }
                    if isinstance(client, BaseLLMClient):
                        chat_kwargs["cache_key"] = f"gatekeeper:{channel_name}"
                        chat_kwargs["cache_retention"] = "24h"
                    response = client.chat(
                        model=actual_model,
                        messages=[
                            ChatMessage(role="user", content=stable_context_msg, name=""),
                            ChatMessage(role="user", content=volatile_news_msg, name=""),
                        ],
                        system=GATEKEEPER_SYSTEM_PROMPT,
                        **chat_kwargs,
                    )
                    break
                except Exception as e:
                    logger.warning(f"Gatekeeper model {actual_model} failed: {e}")
                    last_err = e
                    continue
                    
            if not response:
                logger.error(f"All gatekeeper fallback models failed. Last error: {last_err}")
                return
            
            try:
                result = json.loads(response.text)
            except json.JSONDecodeError:
                logger.error(f"Gatekeeper returned invalid JSON: {response.text}")
                return

            is_duplicate = bool(result.get("is_duplicate", False))
            should_forward = bool(result.get("should_forward", False))
            meta_score = 100 if should_forward else 50
            if is_duplicate:
                meta_score = 0

            # Update DB
            conn.execute(
                "UPDATE feeds SET is_duplicate = ?, meta_score = ? WHERE id = ?",
                (1 if is_duplicate else 0, meta_score, feed_id)
            )
            conn.commit()

            # Broadcast
            if not is_duplicate and should_forward:
                msg_text = f"📰 【{channel_name} 最新资讯】\n{title}\n\n{content}\n(Gatekeeper 评语: {result.get('reason', '')})"
                self._broadcast(target_groups, msg_text)
                    
        except Exception as e:
            logger.exception("Gatekeeper execution failed")

    def _broadcast(self, target_groups: list[str], msg_text: str) -> None:
        """Broadcasts a formatted message to all matched target groups."""
        for group in target_groups:
            if ":" in group:
                frontend, gid = group.split(":", 1)
                dummy_dict = {
                    "frontend": frontend,
                    "context": {"group_id": gid}
                }
            else:
                dummy_dict = {
                    "frontend": "ntchat",
                    "context": {"group_id": group}
                }
            try:
                self.sender.send_text(dummy_dict, msg_text)
            except Exception as e:
                logger.error("Failed to broadcast feed message to %s: %s", group, e)

