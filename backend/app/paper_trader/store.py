import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL,
                                    enabled INTEGER NOT NULL, enabled_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, symbol TEXT NOT NULL, expiry TEXT NOT NULL,
    right TEXT NOT NULL, strike REAL NOT NULL, signal TEXT NOT NULL, qty INTEGER NOT NULL,
    entry_price REAL NOT NULL, entry_at REAL NOT NULL, cost REAL NOT NULL,
    sl_pct REAL NOT NULL, tp_pct REAL NOT NULL, trail_pct REAL,
    force_close_et TEXT NOT NULL, fill_mode TEXT NOT NULL,
    mark REAL NOT NULL, marked_at REAL NOT NULL, peak REAL NOT NULL, planned_rr REAL NOT NULL,
    closed_at REAL, exit_quote_at REAL, exit_price REAL, exit_reason TEXT,
    pnl_usd REAL, roi_pct REAL, realized_r REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS trades_one_open ON trades(ticker) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS trades_history ON trades(closed_at DESC, id DESC) WHERE closed_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS trades_cooldown ON trades(ticker, signal, entry_at DESC);
CREATE TABLE IF NOT EXISTS signal_receipts (ticker TEXT NOT NULL, signal TEXT NOT NULL, ts INTEGER NOT NULL,
                                            PRIMARY KEY(ticker,signal,ts));
"""


class Store:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def connection(self, write=False):
        conn = sqlite3.connect(self.path, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self, config):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.execute("INSERT OR IGNORE INTO settings VALUES(1, ?, 0, 0)", (config,))
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(trades)")}
            if "source" not in cols:  # 信号来源：module5（模块 5 检测器）| flow_marker（主图流向事件 FLOW_*）| manual
                conn.execute("ALTER TABLE trades ADD COLUMN source TEXT NOT NULL DEFAULT 'module5'")
                conn.execute("UPDATE trades SET source='manual' WHERE signal='manual_test'")
            conn.execute("CREATE INDEX IF NOT EXISTS trades_source ON trades(source, closed_at)")
