"""
SQLite connection manager.

Uses WAL journal mode for concurrent reads + a per-thread connection via
threading.local() so the same Database instance can be safely used from
Flask threads, dispatch threads, and the scheduler thread.

Worker processes (ProcessPoolExecutor) should create their own Database
instances — they run in separate address spaces anyway.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading

logger = logging.getLogger(__name__)


class Database:
    def __init__(self, db_path: str = "data/nemo.sqlite"):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._local = threading.local()
        # Run migrations on the first connection
        self._migrate()

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def get_conn(self) -> sqlite3.Connection:
        """Return a per-thread SQLite connection (created lazily)."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
        return conn

    def close(self):
        """Close the thread-local SQLite connection if open."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    # ------------------------------------------------------------------
    # Migrations
    # ------------------------------------------------------------------

    def _migrate(self):
        conn = self.get_conn()
        conn.executescript(_SCHEMA)
        
        # Incremental migration for existing databases
        cur = conn.execute("PRAGMA table_info(channels)")
        columns = [row["name"] for row in cur.fetchall()]
        if "enable_gatekeeper" not in columns:
            conn.execute("ALTER TABLE channels ADD COLUMN enable_gatekeeper INTEGER DEFAULT 1")
            
        cur = conn.execute("PRAGMA table_info(subscriptions)")
        columns = [row["name"] for row in cur.fetchall()]
        if "blacklist_keywords" not in columns:
            conn.execute("ALTER TABLE subscriptions ADD COLUMN blacklist_keywords TEXT DEFAULT ''")

        # Paper trading: remember the originating chat message so fills / TP / SL / liquidations
        # can be delivered as quoted replies to the exact message that created the order/position.
        for table, new_cols in (
            ("sim_orders", ("notify_message_id",)),
            ("sim_positions", ("notify_message_id", "tp_message_id", "sl_message_id")),
        ):
            cur = conn.execute(f"PRAGMA table_info({table})")
            existing = {row["name"] for row in cur.fetchall()}
            for col in new_cols:
                if col not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT DEFAULT ''")

        conn.commit()
        logger.info("Database migration complete: %s", self.db_path)


# ======================================================================
# Schema — all tables live here so we have a single source of truth.
# ======================================================================

_SCHEMA = """
-- Full message log (every message that enters /ingest)
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    frontend    TEXT    NOT NULL,
    group_id    TEXT    DEFAULT '',
    user_id     TEXT    NOT NULL,
    user_name   TEXT    DEFAULT '',
    text        TEXT    NOT NULL,
    message_id  TEXT    DEFAULT '',
    ated        INTEGER DEFAULT 0,
    imgs_json   TEXT    DEFAULT '[]',
    raw_json    TEXT    DEFAULT '',
    timestamp   REAL    NOT NULL,
    created_at  TEXT    DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_msg_group_ts  ON messages(group_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_msg_user_ts   ON messages(user_id, timestamp);

-- FTS5 full-text search on message text
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    content=messages,
    content_rowid=id,
    tokenize='unicode61'
);

-- Triggers to keep FTS in sync with the messages table
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;

-- Generic key-value state store
CREATE TABLE IF NOT EXISTS kv (
    namespace   TEXT NOT NULL,
    scope       TEXT NOT NULL DEFAULT 'global',
    key         TEXT NOT NULL,
    value_json  TEXT NOT NULL,
    updated_at  REAL NOT NULL,
    PRIMARY KEY (namespace, scope, key)
);

-- LLM conversation history
CREATE TABLE IF NOT EXISTS conversations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_key     TEXT NOT NULL,
    role          TEXT NOT NULL,
    content       TEXT NOT NULL,
    metadata_json TEXT DEFAULT '',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_scope ON conversations(scope_key, created_at);

-- Scheduler job cursors / state (for cron jobs like github-monitor)
-- Reuses the kv table with namespace='scheduler'.

-- ==========================================
-- Information Feed Hub Schema (Pub/Sub)
-- ==========================================

-- Information sources (Channels)
CREATE TABLE IF NOT EXISTS channels (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL UNIQUE,
    description       TEXT DEFAULT '',
    enable_gatekeeper INTEGER DEFAULT 1  -- 1: Enable LLM Gatekeeper, 0: Bypass Gatekeeper (Direct Broadcast)
);

-- Group Subscriptions to Channels
CREATE TABLE IF NOT EXISTS subscriptions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_name TEXT NOT NULL,
    target_group TEXT NOT NULL,
    keywords     TEXT DEFAULT '',
    blacklist_keywords TEXT DEFAULT '',
    FOREIGN KEY(channel_name) REFERENCES channels(name) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sub_channel ON subscriptions(channel_name);

-- Ingested Feeds
CREATE TABLE IF NOT EXISTS feeds (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_name  TEXT NOT NULL,
    title         TEXT NOT NULL,
    content       TEXT NOT NULL,
    original_time INTEGER NOT NULL,  -- Unix timestamp provided by external source
    created_at    REAL NOT NULL,     -- Ingestion timestamp
    is_duplicate  INTEGER DEFAULT 0, -- Set by Gatekeeper LLM
    meta_score    INTEGER DEFAULT 0, -- Set by Gatekeeper LLM
    meta_json     TEXT DEFAULT '{}', -- Extra info like source_link
    FOREIGN KEY(channel_name) REFERENCES channels(name) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_feeds_channel ON feeds(channel_name, original_time);

-- Mid-Term Memory: Topics
CREATE TABLE IF NOT EXISTS topics (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_key     TEXT NOT NULL,
    topic_summary TEXT NOT NULL,
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_topics_scope ON topics(scope_key, created_at);

-- Ingested & Received Files
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id     TEXT NOT NULL,
    file_name   TEXT NOT NULL,
    file_size   INTEGER DEFAULT 0,
    mime_type   TEXT DEFAULT '',
    frontend    TEXT NOT NULL,
    group_id    TEXT DEFAULT '',
    user_id     TEXT NOT NULL,
    message_id  TEXT NOT NULL,
    local_path  TEXT NOT NULL,
    url         TEXT DEFAULT '',
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_msg_id ON files(message_id);
CREATE INDEX IF NOT EXISTS idx_files_scope ON files(frontend, group_id, user_id, created_at);

-- ==========================================
-- Paper Trading (Simulated Futures) Schema
-- ==========================================

CREATE TABLE IF NOT EXISTS sim_accounts (
    user_id             TEXT PRIMARY KEY,
    display_name        TEXT DEFAULT '',
    default_margin_mode TEXT NOT NULL DEFAULT 'isolated',
    balance_usdt        REAL NOT NULL DEFAULT 10000.0,
    realized_pnl        REAL NOT NULL DEFAULT 0.0,
    total_fees          REAL NOT NULL DEFAULT 0.0,
    win_trades          INTEGER NOT NULL DEFAULT 0,
    loss_trades         INTEGER NOT NULL DEFAULT 0,
    liquidation_count   INTEGER NOT NULL DEFAULT 0,
    plan_b_count        INTEGER NOT NULL DEFAULT 0,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sim_orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT NOT NULL,
    exchange        TEXT NOT NULL DEFAULT 'gate',
    symbol          TEXT NOT NULL,
    side            TEXT NOT NULL,        -- 'long' | 'short'
    margin_mode     TEXT NOT NULL DEFAULT 'isolated', -- 'isolated' | 'cross'
    order_type      TEXT NOT NULL,        -- 'market' | 'limit'
    price           REAL NOT NULL,
    margin_usdt     REAL NOT NULL,
    reserved_fee    REAL NOT NULL DEFAULT 0.0,
    leverage        INTEGER NOT NULL,
    tp_price        REAL,
    sl_price        REAL,
    status          TEXT NOT NULL DEFAULT 'OPEN', -- 'OPEN' | 'FILLED' | 'CANCELLED'
    notify_frontend TEXT DEFAULT '',
    notify_group_id TEXT DEFAULT '',
    notify_message_id TEXT DEFAULT '',
    created_at      REAL NOT NULL,
    filled_at       REAL,
    fill_price      REAL
);
CREATE INDEX IF NOT EXISTS idx_sim_orders_status ON sim_orders(status, exchange, symbol);
CREATE INDEX IF NOT EXISTS idx_sim_orders_user   ON sim_orders(user_id, status);

CREATE TABLE IF NOT EXISTS sim_positions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT NOT NULL,
    exchange        TEXT NOT NULL DEFAULT 'gate',
    symbol          TEXT NOT NULL,
    side            TEXT NOT NULL,        -- 'long' | 'short'
    margin_mode     TEXT NOT NULL DEFAULT 'isolated', -- 'isolated' | 'cross'
    qty             REAL NOT NULL,
    entry_price     REAL NOT NULL,
    leverage        INTEGER NOT NULL,
    margin_usdt     REAL NOT NULL,
    mmr             REAL NOT NULL DEFAULT 0.005,
    liq_price       REAL NOT NULL,
    tp_price        REAL,
    sl_price        REAL,
    notify_frontend TEXT DEFAULT '',
    notify_group_id TEXT DEFAULT '',
    notify_message_id TEXT DEFAULT '',
    tp_message_id   TEXT DEFAULT '',
    sl_message_id   TEXT DEFAULT '',
    opened_at       REAL NOT NULL,
    updated_at      REAL NOT NULL,
    UNIQUE(user_id, exchange, symbol, side, margin_mode)
);
CREATE INDEX IF NOT EXISTS idx_sim_pos_market ON sim_positions(exchange, symbol);
CREATE INDEX IF NOT EXISTS idx_sim_pos_user   ON sim_positions(user_id, margin_mode);

CREATE TABLE IF NOT EXISTS sim_trades (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL,
    exchange     TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL,
    margin_mode  TEXT NOT NULL DEFAULT 'isolated',
    action       TEXT NOT NULL, -- 'OPEN' | 'ADD' | 'CLOSE' | 'TP' | 'SL' | 'LIQUIDATION' | 'PLAN_B'
    qty          REAL NOT NULL DEFAULT 0.0,
    price        REAL NOT NULL DEFAULT 0.0,
    fee_usdt     REAL NOT NULL DEFAULT 0.0,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    note         TEXT DEFAULT '',
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sim_trades_user ON sim_trades(user_id, created_at);

CREATE TABLE IF NOT EXISTS sim_symbol_cursors (
    exchange        TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    last_checked_ms INTEGER NOT NULL,
    updated_at      REAL NOT NULL,
    PRIMARY KEY (exchange, symbol)
);
"""

