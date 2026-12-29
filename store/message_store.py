"""
MessageStore — full-message ingest + FTS5 search.

Every message that enters /ingest gets stored here so the agent can
explore chat context (recent messages, keyword search).
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import time
from typing import Any

from .database import Database

logger = logging.getLogger(__name__)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_NORM_STRIP_RE = re.compile(r"[\s@＠()（）\[\]【】\"'“”‘’]+")

# Lightweight Traditional -> Simplified table for zero-dependency nickname/handle normalization
_TRAD_CHARS = (
    "憂鬱愛國學書語時機無夢風雲龍魚鳥貓開關樂歡華東車長門問間點電會來見說話請謝對錯號嗎這"
    "個為與從後裡體實際經濟銀錢買賣漲虧賺幣網線圖畫視頻聲聽寫讀記錄發現場處總結給讓幫過還"
    "進運動轉變數據術業産產紅藍綠黃歲萬億極樣覺親寶貝靈顏頭臉淚氣態惡戀驚願戲戰師帥廣應廢"
    "強彈當歸滅燈燒熱獨環聖聯腦舊舉藝節葉衛裝補製複規觀覽討論評識證議護豐財貧貨費貼貴貿"
    "資質賭賴賽贊贏趕趙躍軍軒軟輕輪輯輸辦達違遠適選遺鄧鄭鄰醫醬釀釋釣鈴鐵銘銳錦錫鍵鍾鎮"
    "鏡鏈閃閉閒閩閥閣閱隊陽陰陳陸險隨隱難霧靜響頁頂項順須預頑領顆題額類顧顯飄飛飯飲飾飽"
    "餅養館馬馳驅驕驗驟髮鬧魯鮮鯨鳴鴨鴻鵝鶴鷹鹹麥麵黨齊齒齡龜"
)
_SIMP_CHARS = (
    "忧郁爱国学书语时机无梦风云龙鱼鸟猫开关乐欢华东车长门问间点电会来见说话请谢对错号吗这"
    "个为与从后里体实际经济银钱买卖涨亏赚币网线图画视频声听写读记录发现场处总结给让帮过还"
    "进运动转变数据术业产产红蓝绿黄岁万亿极样觉亲宝贝灵颜头脸泪气态恶恋惊愿戏战师帅广应废"
    "强弹当归灭灯烧热独环圣联脑旧举艺节叶卫装补制复规观览讨论评识证议护丰财贫货费贴贵贸"
    "资质赌赖赛赞赢赶赵跃军轩软轻轮辑输办达违远适选遗邓郑邻医酱酿释钓铃铁铭锐锦锡键钟镇"
    "镜链闪闭闲闽阀阁阅队阳阴陈陆险随隐难雾静响页顶项顺须预顽领颗题额类顾显飘飞饭饮饰饱"
    "饼养馆马驰驱骄验骤发闹鲁鲜鲸鸣鸭鸿鹅鹤鹰咸麦面党齐齿龄龟"
)
_TRAD_TO_SIMP_TRANS = str.maketrans(_TRAD_CHARS, _SIMP_CHARS)


def _normalize_handle(val: str) -> str:
    cleaned = _NORM_STRIP_RE.sub("", (val or "").strip()).lower()
    return cleaned.translate(_TRAD_TO_SIMP_TRANS)


def _escape_like(val: str) -> str:
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class MessageStore:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def ingest(
        self,
        *,
        frontend: str,
        group_id: str,
        user_id: str,
        user_name: str = "",
        text: str,
        message_id: str = "",
        ated: bool = False,
        imgs: list[str] | None = None,
        raw_message: Any = "",
        timestamp: float | None = None,
    ) -> int:
        """Store a message and return its row id."""
        conn = self.db.get_conn()
        ts = timestamp or time.time()
        created_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        cur = conn.execute(
            """INSERT INTO messages
               (frontend, group_id, user_id, user_name, text,
                message_id, ated, imgs_json, raw_json, timestamp, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                frontend,
                group_id,
                user_id,
                user_name,
                text,
                message_id,
                int(ated),
                json.dumps(imgs or [], ensure_ascii=False),
                json.dumps(raw_message, ensure_ascii=False, default=str)
                    if raw_message else "",
                ts,
                created_at,
            ),
        )
        conn.commit()
        return cur.lastrowid  # type: ignore[return-value]

    def exists(self, message_id: str) -> bool:
        if not message_id:
            return False
        conn = self.db.get_conn()
        row = conn.execute(
            "SELECT 1 FROM messages WHERE message_id = ? LIMIT 1", (message_id,)
        ).fetchone()
        return row is not None

    def get_by_message_id(self, message_id: str) -> dict | None:
        """Fetch a single message by its message_id."""
        if not message_id:
            return None
        conn = self.db.get_conn()
        row = conn.execute(
            "SELECT * FROM messages WHERE message_id = ? LIMIT 1", (str(message_id),)
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def recent(
        self,
        group_id: str = "",
        user_id: str = "",
        limit: int = 50,
    ) -> list[dict]:
        """Get the most recent messages for a group or user."""
        conn = self.db.get_conn()
        if group_id:
            rows = conn.execute(
                """SELECT * FROM messages
                   WHERE group_id = ?
                   ORDER BY timestamp DESC LIMIT ?""",
                (group_id, limit),
            ).fetchall()
        elif user_id:
            rows = conn.execute(
                """SELECT * FROM messages
                   WHERE user_id = ? AND group_id = ''
                   ORDER BY timestamp DESC LIMIT ?""",
                (user_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages ORDER BY timestamp DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]  # oldest-first

    def recent_images(
        self,
        group_id: str = "",
        user_id: str = "",
        limit: int = 5,
        max_age_seconds: float = 1800.0,
    ) -> list[dict]:
        """Fetch recent messages that contain image attachments."""
        conn = self.db.get_conn()
        cutoff = time.time() - max_age_seconds
        if group_id:
            rows = conn.execute(
                """SELECT user_name, user_id, imgs_json, timestamp, text FROM messages
                   WHERE group_id = ? AND imgs_json != '[]' AND timestamp >= ?
                   ORDER BY timestamp DESC LIMIT ?""",
                (group_id, cutoff, limit),
            ).fetchall()
        elif user_id:
            rows = conn.execute(
                """SELECT user_name, user_id, imgs_json, timestamp, text FROM messages
                   WHERE group_id = '' AND user_id = ? AND imgs_json != '[]' AND timestamp >= ?
                   ORDER BY timestamp DESC LIMIT ?""",
                (user_id, cutoff, limit),
            ).fetchall()
        else:
            return []

        results = []
        for r in rows:
            try:
                imgs = json.loads(r["imgs_json"]) if r["imgs_json"] else []
                if imgs:
                    results.append({
                        "user_name": r["user_name"],
                        "user_id": r["user_id"],
                        "imgs": imgs,
                        "timestamp": r["timestamp"],
                        "text": r["text"],
                    })
            except Exception:
                pass
        return results

    def _resolve_matching_user_ids(
        self,
        conn,
        user: str,
        *,
        group_id: str = "",
        dm_user_id: str = "",
        matching_frontends: list[str] | None = None,
    ) -> list[str]:
        """Resolve a user ID or fuzzy/partial/Trad-Simp nickname into matching `user_id`s in scope.

        Returning `user_id`s (instead of only filtering `user_name LIKE ...`) ensures that a user's
        earlier messages from before a group-card rename or with blank `user_name` are still found.
        """
        clean_user = (user or "").strip().lstrip("@＠").strip()
        if not clean_user:
            return []

        scope_conds = []
        scope_params: list[Any] = []
        if group_id:
            scope_conds.append("group_id = ?")
            scope_params.append(group_id)
        elif dm_user_id:
            scope_conds.append("group_id = '' AND user_id = ?")
            scope_params.append(dm_user_id)
        if matching_frontends:
            ph = ",".join("?" for _ in matching_frontends)
            scope_conds.append(f"frontend IN ({ph})")
            scope_params.extend(matching_frontends)
        scope_sql = " AND ".join(scope_conds) if scope_conds else "1=1"

        # 1. Exact user_id or direct substring match on user_name
        esc = _escape_like(clean_user)
        rows = conn.execute(
            f"SELECT DISTINCT user_id FROM messages WHERE {scope_sql} "
            f"AND (user_id = ? OR LOWER(user_name) LIKE LOWER(?) ESCAPE '\\')",
            tuple(scope_params + [clean_user, f"%{esc}%"]),
        ).fetchall()
        if rows:
            return [str(r[0]) for r in rows if r[0]]

        # 2. Multi-token match (e.g. "Python 思维" -> "Python 3.16.0a1 on darwin 思维")
        tokens = [t for t in re.split(r"[\s\-_/]+", clean_user) if t]
        if len(tokens) >= 2:
            tok_conds = " AND ".join("LOWER(user_name) LIKE LOWER(?) ESCAPE '\\'" for _ in tokens)
            tok_params = [f"%{ _escape_like(t) }%" for t in tokens]
            rows = conn.execute(
                f"SELECT DISTINCT user_id FROM messages WHERE {scope_sql} AND {tok_conds}",
                tuple(scope_params + tok_params),
            ).fetchall()
            if rows:
                return [str(r[0]) for r in rows if r[0]]

        # 3. Fuzzy / Simplified-Traditional match over distinct (user_id, user_name) in scope
        target_norm = _normalize_handle(clean_user)
        if len(target_norm) < 2:
            return []

        cand_rows = conn.execute(
            f"SELECT DISTINCT user_id, user_name FROM messages "
            f"WHERE {scope_sql} AND user_name IS NOT NULL AND user_name != ''",
            tuple(scope_params),
        ).fetchall()

        scored: list[tuple[float, str]] = []
        for uid, uname in cand_rows:
            uname_norm = _normalize_handle(str(uname or ""))
            if not uname_norm:
                continue
            if target_norm in uname_norm or uname_norm in target_norm:
                scored.append((1.0, str(uid)))
                continue
            # Check SequenceMatcher ratio + longest contiguous block (handles Trad/Simp like 忧郁 vs 憂鬱)
            sm = difflib.SequenceMatcher(None, target_norm, uname_norm)
            ratio = sm.ratio()
            longest = sm.find_longest_match(0, len(target_norm), 0, len(uname_norm)).size
            common_chars = sum(min(target_norm.count(c), uname_norm.count(c)) for c in set(target_norm))
            overlap = common_chars / max(len(target_norm), 1)
            if ratio >= 0.58 or (longest >= 2 and overlap >= 0.55):
                scored.append((max(ratio, overlap), str(uid)))

        if not scored:
            return []
        scored.sort(key=lambda x: x[0], reverse=True)
        best_score = scored[0][0]
        matched_ids = list(dict.fromkeys(uid for sc, uid in scored if sc >= best_score - 0.12))
        return matched_ids

    def search(
        self,
        query: str = "",
        user: str = "",
        group_id: str = "",
        dm_user_id: str = "",
        limit: int = 20,
        raw_fts: bool = False,
    ) -> list[dict]:
        """Search messages with optional FTS5/CJK substring search, smart user resolution, and group/DM scoping."""
        conn = self.db.get_conn()
        
        query = (query or "").strip()
        raw_user_arg = (user or "").strip().lstrip("@＠").strip()
        
        # Guard against a common LLM mistake: putting the target user's nickname in BOTH `user` and `query`
        # (e.g. search_chat_history(user="最憂鬱的嘉欣", query="最憂鬱的嘉欣")), which would otherwise require
        # that person to have typed their own nickname inside their own message body.
        if raw_user_arg and query and query != "*" and not raw_fts:
            if _normalize_handle(query) == _normalize_handle(raw_user_arg):
                query = ""

        conditions: list[str] = []
        params: list[Any] = []
        
        # Privacy & Scoping: Group vs DM
        if group_id:
            conditions.append("m.group_id = ?")
            params.append(group_id)
        elif dm_user_id:
            conditions.append("m.group_id = '' AND m.user_id = ?")
            params.append(dm_user_id)
            
        # User filter: resolve matching user_ids first (supports @-prefix, platform prefix,
        # nickname renames, multi-token nicknames, and Simplified/Traditional Chinese variants).
        if raw_user_arg:
            matching_frontends: list[str] | None = None
            lookup_user = raw_user_arg
            if ":" in raw_user_arg:
                prefix, rest = raw_user_arg.split(":", 1)
                prefix_lower = prefix.lower()
                platform_map = {
                    "qq": ["onebot", "cqhttp", "cqhttp_ws", "botpy", "satori_http"],
                    "wechat": ["ntchat"],
                    "telegram": ["telegram"],
                    "console": ["console"],
                    "discord": ["discord"],
                }
                if prefix_lower in platform_map or prefix_lower in ("onebot", "cqhttp", "cqhttp_ws", "botpy", "satori_http", "ntchat"):
                    matching_frontends = platform_map.get(prefix_lower, [prefix_lower])
                    lookup_user = rest.strip().lstrip("@＠").strip()

            if matching_frontends:
                ph = ",".join("?" for _ in matching_frontends)
                conditions.append(f"m.frontend IN ({ph})")
                params.extend(matching_frontends)

            matched_uids = self._resolve_matching_user_ids(
                conn,
                lookup_user,
                group_id=group_id,
                dm_user_id=dm_user_id,
                matching_frontends=matching_frontends,
            )
            if matched_uids:
                ph = ",".join("?" for _ in matched_uids)
                conditions.append(f"m.user_id IN ({ph})")
                params.extend(matched_uids)
            else:
                # No user matched in scope -> return empty cleanly
                return []
            
        where_clause = " AND ".join(conditions) if conditions else "1=1"
        
        # Text search (FTS5 + CJK substring LIKE fallback since FTS5 unicode61 does not segment CJK)
        if query and query != "*":
            if raw_fts:
                fts_query = query
            else:
                escaped_query = query.replace('"', '""')
                fts_query = f'"{escaped_query}"'
            
            fts_rows = []
            try:
                sql = f"""SELECT m.* FROM messages m
                          JOIN messages_fts f ON m.id = f.rowid
                          WHERE messages_fts MATCH ? AND {where_clause}
                          ORDER BY m.timestamp DESC LIMIT ?"""
                fts_rows = conn.execute(sql, tuple([fts_query] + params + [limit])).fetchall()
            except Exception as e:
                logger.debug("FTS5 match failed for %r (%s); falling back to LIKE", query, e)

            results_by_id: dict[int, dict] = {int(r["id"]): dict(r) for r in fts_rows}

            if not raw_fts and len(results_by_id) < limit:
                like_sql = f"""SELECT m.* FROM messages m
                               WHERE {where_clause} AND LOWER(m.text) LIKE LOWER(?) ESCAPE '\\'
                               ORDER BY m.timestamp DESC LIMIT ?"""
                like_rows = conn.execute(
                    like_sql,
                    tuple(params + [f"%{_escape_like(query)}%", limit]),
                ).fetchall()
                for r in like_rows:
                    rid = int(r["id"])
                    if rid not in results_by_id:
                        results_by_id[rid] = dict(r)

            merged = sorted(results_by_id.values(), key=lambda x: x.get("timestamp") or 0, reverse=True)
            return merged[:limit]
        else:
            sql = f"""SELECT m.* FROM messages m
                      WHERE {where_clause}
                      ORDER BY m.timestamp DESC LIMIT ?"""
            rows = conn.execute(sql, tuple(params + [limit])).fetchall()
            return [dict(r) for r in rows]

    def get_by_time_range(
        self,
        start_time: float,
        end_time: float | None = None,
        group_id: str = "",
        limit: int = 100,
        order: str = "ASC",
    ) -> list[dict]:
        """Get messages within a specific time range."""
        conn = self.db.get_conn()
        
        # If end_time is not provided, default to current time
        if end_time is None:
            end_time = time.time()
            
        sort_dir = "DESC" if str(order).upper() == "DESC" else "ASC"

        if group_id:
            rows = conn.execute(
                f"""SELECT * FROM messages
                   WHERE group_id = ? AND timestamp >= ? AND timestamp <= ?
                   ORDER BY timestamp {sort_dir} LIMIT ?""",
                (group_id, start_time, end_time, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""SELECT * FROM messages
                   WHERE timestamp >= ? AND timestamp <= ?
                   ORDER BY timestamp {sort_dir} LIMIT ?""",
                (start_time, end_time, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def count(self, group_id: str = "") -> int:
        conn = self.db.get_conn()
        if group_id:
            row = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        return row[0] if row else 0
