"""
Context loader — L2 speaker-weighted history + FTS retrieval + prompt budget.

- load_weighted_history: for group scopes, keep the current speaker's turns
  intact, keep other speakers' most recent turns verbatim, and collapse older
  other-speaker turns into a one-message rule-based recap. DM scopes load as
  before. Turn ownership comes from metadata.user_id (new rows) with a regex
  fallback on the speaker prefix (legacy rows).
- retrieve_related: FTS5 keyword lookup over the raw messages table.
- trim_memory_blocks: priority-based character budget for system prompt blocks.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from typing import Any

from nemollm import ChatMessage

logger = logging.getLogger(__name__)

SPEAKER_RE = re.compile(r"^\[(.+?) \(ID: ([^)]+)\)")

DEFAULTS = {
    "mode": "chronological",
    "raw_turns": 60,
    # Chronological strided window (KV-cache friendly across speakers)
    "group_min_turns": 5,
    "group_stride": 5,
    "dm_min_turns": 6,
    "dm_stride": 6,
    "max_hist_msg_chars": 1200,
    # Legacy speaker-weighted knobs (used only when mode="speaker_weighted" or explicitly passed)
    "own_turns": 15,
    "other_turns_verbatim": 5,
    "collapse_max_items": 8,
    "collapse_head_chars": 40,
}

_SPEAKER_WEIGHTED_KEYS = frozenset({
    "own_turns", "other_turns_verbatim", "collapse_max_items", "collapse_head_chars"
})


def _strided_keep_count(total_turns: int, min_turns: int, stride: int) -> int:
    """Compute a chunk-anchored window length in `[min_turns + 1, min_turns + stride]`.

    Keeping the starting turn fixed across `stride` consecutive turns preserves a
    byte-identical append-only KV-cache prefix across speakers for (stride-1)/stride
    of all turns while keeping history tightly bounded.
    """
    if total_turns <= 0:
        return 0
    max_window = min_turns + max(1, stride)
    if total_turns <= max_window:
        return total_turns
    return min_turns + ((total_turns - min_turns - 1) % max(1, stride)) + 1


def _count_total_user_turns(conv_store, scope_key: str, fallback: int) -> int:
    try:
        db = getattr(conv_store, "db", None)
        if db is not None:
            row = db.get_conn().execute(
                "SELECT COUNT(*) FROM conversations WHERE scope_key = ? AND role = 'user'",
                (scope_key,),
            ).fetchone()
            if row and row[0] is not None:
                return int(row[0])
    except Exception:
        pass
    return fallback


def _to_chat_message(
    d: dict,
    current_persona: Any | None = None,
    switched_at: float = 0.0,
    max_chars: int = 0,
) -> ChatMessage:
    meta = d.get("metadata") or {}
    tc_data = meta.get("tool_calls")
    tcs = None
    if tc_data:
        from nemollm.types import ToolCall
        tcs = [ToolCall(**tc) for tc in tc_data]

    content = d.get("content") or ""
    role = d.get("role")

    if max_chars and len(content) > max_chars:
        omitted = len(content) - max_chars
        content = content[:max_chars].rstrip() + f"…[历史消息已省略 {omitted} 字]"

    # If this is an assistant message, check if it belongs to a past/different persona
    if role == "assistant" and current_persona and content:
        msg_pid = str(meta.get("persona_id") or "").strip().lower()
        msg_pname = str(meta.get("persona_name") or "").strip()
        created_at = float(d.get("created_at") or 0.0)

        is_other_persona = False
        other_name = ""

        if msg_pid:
            if msg_pid != current_persona.id.lower():
                is_other_persona = True
                other_name = msg_pname or msg_pid
        elif switched_at > 0.0 and created_at and created_at < switched_at:
            is_other_persona = True
            other_name = "前序助理"

        if is_other_persona and other_name:
            if not content.startswith("[") or "此前回复" not in content[:30]:
                content = f"[{other_name} (此前回复)]: {content}"

    return ChatMessage(
        role=role,
        content=content,
        tool_calls=tcs,
        tool_call_id=meta.get("tool_call_id"),
        name=meta.get("name"),
    )


def _turn_owner(user_row: dict) -> tuple[str, str]:
    """Return (uid, display_name) of the user turn; ('', '') if unknown."""
    meta = user_row.get("metadata") or {}
    uid = str(meta.get("user_id") or "")
    content = user_row.get("content") or ""
    m = SPEAKER_RE.match(content)
    name = m.group(1) if m else ""
    if not uid and m:
        uid = m.group(2)
    return uid, name


def _split_turns(history: list[dict]) -> list[list[dict]]:
    """Group rows into turns: each turn starts at a role=user row."""
    turns: list[list[dict]] = []
    current: list[dict] = []
    for row in history:
        if row["role"] == "user":
            if current:
                turns.append(current)
            current = [row]
        else:
            if not current:
                current = [row]  # orphan leading assistant/tool rows form a pseudo-turn
            else:
                current.append(row)
    if current:
        turns.append(current)
    return turns


def _filter_historical_tool_rows(history: list[dict]) -> list[dict]:
    """Drop historical raw `tool` rows and empty `assistant(tool_calls)` shells.

    Strips legacy `tool_calls` metadata from historical assistant messages so prior
    turns never leak bulky raw tool dumps or orphaned tool calls into future prompts.
    """
    cleaned: list[dict] = []
    for row in history:
        role = row.get("role")
        if role == "tool":
            continue
        if role == "assistant":
            content = (row.get("content") or "").strip()
            meta = row.get("metadata") or {}
            if not content and meta.get("tool_calls"):
                continue
            if meta.get("tool_calls"):
                new_meta = {k: v for k, v in meta.items() if k != "tool_calls"}
                row = {**row, "metadata": new_meta}
        cleaned.append(row)
    return cleaned


def load_weighted_history(conv_store, scope_key: str, current_uid: str,
                          is_group: bool, cfg: dict | None = None,
                          state_store: Any | None = None) -> list[ChatMessage]:
    c = dict(DEFAULTS)
    explicit_weighted = False
    if cfg:
        c.update({k: v for k, v in cfg.items() if k in DEFAULTS})
        if cfg.get("mode") == "speaker_weighted" or (
            "mode" not in cfg and any(k in cfg for k in _SPEAKER_WEIGHTED_KEYS)
        ):
            explicit_weighted = True

    max_msg_chars = int(c.get("max_hist_msg_chars", 1200))

    current_persona = None
    switched_at = 0.0
    try:
        from runtime import context as rt_context
        if getattr(rt_context, "persona_store", None) is not None:
            current_persona = rt_context.persona_store.get_active_persona(scope_key)
        if state_store is not None:
            switched_at = float(state_store.get("persona", scope_key, "switched_at", default=0.0) or 0.0)
            if not switched_at:
                switched_at = float(state_store.get("persona", "global", "switched_at", default=0.0) or 0.0)
    except Exception:
        pass

    if not is_group:
        dm_min = int(c["dm_min_turns"])
        dm_stride = int(c["dm_stride"])
        dm_max_rows = (dm_min + dm_stride) * 2 + 8
        history = _filter_historical_tool_rows(conv_store.get_history(scope_key, max_turns=dm_max_rows))
        turns = _split_turns(history)
        total_turns = _count_total_user_turns(conv_store, scope_key, fallback=len(turns))
        keep_n = _strided_keep_count(total_turns, dm_min, dm_stride)
        selected_turns = turns[-keep_n:] if keep_n > 0 else []
        return [
            _to_chat_message(row, current_persona, switched_at, max_chars=max_msg_chars)
            for turn in selected_turns
            for row in turn
        ]

    # Default group mode: speaker-independent strided chronological window for cross-speaker KV-cache hits
    if not explicit_weighted:
        g_min = int(c["group_min_turns"])
        g_stride = int(c["group_stride"])
        g_max_rows = (g_min + g_stride) * 2 + 12
        history = _filter_historical_tool_rows(conv_store.get_history(scope_key, max_turns=g_max_rows))
        turns = _split_turns(history)
        total_turns = _count_total_user_turns(conv_store, scope_key, fallback=len(turns))
        keep_n = _strided_keep_count(total_turns, g_min, g_stride)
        selected_turns = turns[-keep_n:] if keep_n > 0 else []
        return [
            _to_chat_message(row, current_persona, switched_at, max_chars=max_msg_chars)
            for turn in selected_turns
            for row in turn
        ]

    # Legacy speaker-weighted mode (opt-in via cfg)
    history = _filter_historical_tool_rows(conv_store.get_history(scope_key, max_turns=int(c["raw_turns"])))
    turns = _split_turns(history)

    own_indices = []
    other_indices = []
    for i, turn in enumerate(turns):
        if turn[0]["role"] != "user":
            own_indices.append(i)  # orphan pseudo-turns: keep with own to preserve flow
            continue
        uid, _ = _turn_owner(turn[0])
        if uid and str(uid) == str(current_uid):
            own_indices.append(i)
        else:
            other_indices.append(i)

    keep = set(own_indices[-int(c["own_turns"]):])
    keep.update(other_indices[-int(c["other_turns_verbatim"]):])

    # Collapse the older other-speaker turns into a rule-based recap
    collapsed_items = []
    head = int(c["collapse_head_chars"])
    for i in other_indices:
        if i in keep:
            continue
        user_row = turns[i][0]
        uid, name = _turn_owner(user_row)
        content = user_row.get("content") or ""
        m = SPEAKER_RE.match(content)
        body = content[m.end():].lstrip(":]").strip() if m else content
        body = body.split("\n")[0][:head]
        if body:
            collapsed_items.append(f"{name or uid or '某人'}: {body}")
    collapsed_items = collapsed_items[-int(c["collapse_max_items"]):]

    messages: list[ChatMessage] = []
    if collapsed_items:
        recap = "[前情提要·其他群友早前的零散发言（已折叠归档，非当前发言用户）]\n" + "\n".join(f"- {it}" for it in collapsed_items)
        messages.append(ChatMessage(role="user", content=recap))
        messages.append(ChatMessage(role="assistant", content="（已了解群内早前前情，清楚上述发言非当前对话者。）"))

    for i, turn in enumerate(turns):
        if i in keep:
            for row in turn:
                messages.append(_to_chat_message(row, current_persona, switched_at, max_chars=max_msg_chars))
    return messages


def retrieve_related(msg_store, group_id: str, query: str,
                     top_k: int = 3, exclude_recent_seconds: float = 1800.0) -> list[str]:
    """FTS5 keyword retrieval of related history snippets (best-effort)."""
    q = (query or "").strip()
    if len(q) < 6 or not msg_store:
        return []
    # Sanitize for FTS5 MATCH syntax: strip operators/punctuation, join terms with OR
    terms = re.findall(r"[\w\u4e00-\u9fff]{2,}", q)
    if not terms:
        return []
    match_expr = " OR ".join(f'"{t}"' for t in terms[:6])
    try:
        rows = msg_store.search(match_expr, group_id=group_id, limit=top_k + 10, raw_fts=True)
    except Exception:
        return []
    cutoff = time.time() - exclude_recent_seconds
    out = []
    for r in rows:
        if r.get("timestamp", 0) > cutoff:
            continue  # recent messages are already visible via ambient/thread layers
        text = (r.get("text") or "").strip()
        if not text:
            continue
        day = datetime.fromtimestamp(r.get("timestamp", 0)).strftime("%m-%d")
        name = r.get("user_name") or r.get("user_id") or "?"
        out.append(f"[{day}] {name}: {text[:80]}")
        if len(out) >= top_k:
            break
    return out


def load_interturn_chatter(
    msg_store: Any,
    db: Any,
    group_id: str,
    scope_key: str,
    current_msg_id: str = "",
    current_ts: float | None = None,
    max_messages: int = 15,
    max_lookback_seconds: float = 7200.0,
) -> list[str]:
    """Retrieve raw group messages between the previous agent interaction and current message.

    This provides ambient situational context (e.g. legacy command executions,
    chatter among users, subject context) that occurred while the agent was silent.
    """
    if not group_id or not msg_store or not db:
        return []

    now = current_ts or time.time()

    try:
        conn = db.get_conn()
        row = conn.execute(
            "SELECT created_at FROM conversations WHERE scope_key = ? AND created_at < ? ORDER BY created_at DESC LIMIT 1",
            (scope_key, now),
        ).fetchone()

        if row and row[0]:
            last_agent_ts = float(row[0])
        else:
            last_agent_ts = now - 1800.0
    except Exception as e:
        logger.warning(f"Failed to query last agent turn for interturn chatter: {e}")
        last_agent_ts = now - 1800.0

    earliest_allowed_ts = now - max_lookback_seconds
    start_ts = max(last_agent_ts, earliest_allowed_ts)

    try:
        raw_msgs = msg_store.get_by_time_range(
            start_time=start_ts,
            end_time=now,
            group_id=group_id,
            limit=max_messages + 10,
            order="DESC",
        )
    except Exception as e:
        logger.warning(f"Failed to load raw messages for interturn chatter: {e}")
        return []

    if not raw_msgs:
        return []

    raw_msgs.reverse()

    lines = []
    for m in raw_msgs:
        mid = str(m.get("message_id") or "")
        if current_msg_id and mid == current_msg_id:
            continue

        txt = (m.get("text") or "").strip()
        imgs = m.get("imgs_json")
        if isinstance(imgs, str):
            try:
                imgs = json.loads(imgs)
            except Exception:
                imgs = []
        elif not isinstance(imgs, list):
            imgs = []

        if imgs and not txt:
            txt = "[发送了图片]"
        elif imgs and txt:
            txt = f"{txt} [附图]"

        if not txt:
            continue

        single_line = " ".join(txt.split())
        if len(single_line) > 80:
            single_line = single_line[:77] + "..."

        sender = m.get("user_name") or m.get("user_id") or "群友"
        ts = m.get("timestamp") or 0.0
        time_str = datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else ""

        prefix = f"[{time_str}] " if time_str else ""
        mid_tag = f"[msg_id: {mid}] " if mid else ""
        lines.append(f"{prefix}{mid_tag}{sender}: {single_line}")

    if not lines:
        return []

    if len(lines) > max_messages:
        lines = lines[-max_messages:]

    return lines


def trim_memory_blocks(blocks: list[tuple[int, str]], budget_chars: int = 3500) -> list[str]:
    """Keep blocks under a total char budget; lower priority number = kept first.

    Original relative order is preserved in the output. When the budget runs
    out mid-block, the block is truncated with an ellipsis if it is high
    priority (<=2), otherwise dropped entirely.
    """
    if budget_chars <= 0:
        return [text for _, text in blocks]
    indexed = sorted(range(len(blocks)), key=lambda i: (blocks[i][0], i))
    kept: dict[int, str] = {}
    remaining = budget_chars
    for i in indexed:
        prio, text = blocks[i]
        if not text:
            continue
        if len(text) <= remaining:
            kept[i] = text
            remaining -= len(text)
        elif prio <= 2 and remaining > 200:
            kept[i] = text[: remaining - 1] + "…"
            remaining = 0
        # else: dropped
    return [kept[i] for i in range(len(blocks)) if i in kept]
