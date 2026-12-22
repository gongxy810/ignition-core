from __future__ import annotations

from dataclasses import dataclass
import logging
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.engine.clock import _session_close, is_trading_day
from app.timeutil import ET

from .selector import contract, quantity, select
from .stats import SOURCES, money, outcome, summary


log = logging.getLogger(__name__)


class Strategy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    ticker: str = Field("SPY", pattern=r"^[A-Z0-9][A-Z0-9.=-]{0,15}$")
    right: Literal["AUTO", "CALL", "PUT"] = "AUTO"
    dte: int = Field(0, ge=0, le=365)
    selection: Literal["delta", "price"] = "delta"
    target_delta: float = Field(0.30, gt=0, le=1)
    target_price_min: float = Field(0.25, gt=0, le=100000)
    target_price_max: float = Field(2, gt=0, le=100000)
    budget_per_trade: float = Field(500, gt=0, le=10000000)
    sl_pct: float = Field(25, gt=0, lt=100)
    tp_pct: float = Field(50, gt=0, le=10000)
    trail_pct: float | None = Field(None, gt=0, lt=100)
    force_close_et: str = Field("15:55", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    fill_mode: Literal["mid"] = "mid"
    max_open_per_ticker: Literal[1] = 1
    cooldown_s: int = Field(300, ge=0, le=86400)
    signal_names: list[str] = Field(default_factory=list, max_length=32)  # 留空 = 全部；以 * 结尾为前缀匹配（如 FLOW_*）
    sources: list[Literal["module5", "flow_marker"]] = Field(default_factory=lambda: ["module5", "flow_marker"])

    @model_validator(mode="after")
    def check_ranges(self):
        if self.target_price_min > self.target_price_max:
            raise ValueError("target_price_min must be <= target_price_max")
        if self.force_close_et < "09:30":
            raise ValueError("force_close_et must be at or after 09:30 ET")
        return self


def name_allowed(name, patterns):
    """signal_names 过滤：空 = 全部；'FLOW_*' 这类以 * 结尾的条目按前缀匹配，其余精确匹配。"""
    if not patterns:
        return True
    return any(name.startswith(p[:-1]) if p.endswith("*") else name == p for p in patterns)


class Rejected(ValueError):
    pass


@dataclass(frozen=True)
class Snapshot:
    rows: list[dict]
    at: datetime


def session_end(now):
    return _session_close(now.date()) if is_trading_day(now.date()) else None


def cutoff(now, configured):
    end = _session_close(now.date())
    limit = end - timedelta(minutes=5) if end.time() < time(16) else end
    return min(datetime.combine(now.date(), time.fromisoformat(configured), ET), limit)


def threshold(price, base, pct, *, up=False):
    p, b, delta = (Decimal(str(x)) for x in (price, base, pct))
    level = b * (1 + delta / 100 if up else 1 - delta / 100)
    return p >= level if up else p <= level


class Engine:
    def __init__(self, store, max_age_s, now=lambda: datetime.now(ET)):
        self.store, self.max_age_s, self.now = store, max_age_s, now
        self._noted: set[tuple] = set()  # 已记过日志的 (标的, 信号, ts)：每个信号帧的处理结果只记一次

    def _note(self, ticker, name, ts, outcome):
        key = (ticker, name, ts)
        if key in self._noted:
            return
        if len(self._noted) > 4096:
            self._noted.clear()
        self._noted.add(key)
        log.info("Paper Bot 信号 %s %s @%s：%s", ticker, name, ts, outcome)

    @staticmethod
    def _settings(conn):
        row = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
        return Strategy.model_validate_json(row["config"]), bool(row["enabled"]), row["enabled_at"]

    def configure(self, config=None, enabled=None):
        if config is not None or enabled is not None:
            with self.store.connection(write=True) as conn:
                if config is not None:
                    conn.execute("UPDATE settings SET config=?, enabled_at=? WHERE id=1",
                                 (config.model_dump_json(), self.now().timestamp()))
                if enabled is not None:
                    _, was_enabled, at = self._settings(conn)
                    conn.execute("UPDATE settings SET enabled=?, enabled_at=? WHERE id=1",
                                 (enabled, self.now().timestamp() if enabled and not was_enabled else at))
        with self.store.connection() as conn:
            cfg, enabled, _ = self._settings(conn)
            return {"config": cfg.model_dump(), "enabled": enabled}

    def _fresh(self, snapshot, now):
        return (snapshot is not None and snapshot.at.astimezone(ET).date() == now.date()
                and 0 <= (now - snapshot.at).total_seconds() <= self.max_age_s)

    def _open(self, conn, cfg, snapshots, right, signal, now, source="module5"):
        end = session_end(now)
        if not end or now.time() < time(9, 30) or now >= end:
            raise Rejected("当前不在美股常规交易时段")
        if cfg.dte == 0 and now >= cutoff(now, cfg.force_close_et):
            raise Rejected("已到 0DTE 强平时点")
        if conn.execute("SELECT 1 FROM trades WHERE ticker=? AND closed_at IS NULL", (cfg.ticker,)).fetchone():
            raise Rejected("该标的已有持仓")
        if conn.execute("SELECT 1 FROM trades WHERE ticker=? AND signal=? AND entry_at>?",
                        (cfg.ticker, signal, now.timestamp() - cfg.cooldown_s)).fetchone():
            raise Rejected("同信号仍在冷却期")
        snapshot = snapshots.get(cfg.ticker)
        if not self._fresh(snapshot, now):
            raise Rejected("没有当日有效期权链快照")
        c = select(snapshot.rows, now.date(), right, cfg)
        if c is None:
            raise Rejected("在 DTE、方向、选合约条件和预算内找不到合约")
        qty = quantity(cfg.budget_per_trade, c.price)
        order = conn.execute("""
            INSERT INTO trades(ticker,symbol,expiry,right,strike,signal,qty,entry_price,entry_at,cost,
                sl_pct,tp_pct,trail_pct,force_close_et,fill_mode,mark,marked_at,peak,planned_rr,source)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *
        """, (cfg.ticker, c.symbol, c.expiry.isoformat(), c.right, c.strike, signal, qty, c.price, now.timestamp(),
              money(c.price, qty), cfg.sl_pct, cfg.tp_pct, cfg.trail_pct, cfg.force_close_et, cfg.fill_mode,
              c.price, snapshot.at.timestamp(), c.price, cfg.tp_pct / cfg.sl_pct, source)).fetchone()
        return dict(order)

    def test_order(self, snapshots, right):
        with self.store.connection(write=True) as conn:
            cfg, _, _ = self._settings(conn)
            return self._open(conn, cfg, snapshots, right, "manual_test", self.now().astimezone(ET), "manual")

    def _quote(self, row, snapshot, now):
        if not self._fresh(snapshot, now):
            return None
        if snapshot.at.timestamp() < row["marked_at"] or snapshot.at.date().isoformat() > row["expiry"]:
            return None
        if snapshot.at.time() < time(9, 30) or snapshot.at > _session_close(snapshot.at.date()):
            return None
        for raw in snapshot.rows:
            if raw.get("code") and str(raw["code"]) != row["symbol"]:
                continue
            c = contract(raw)
            if c and (c.expiry.isoformat(), c.right, c.strike) == (row["expiry"], row["right"], row["strike"]):
                return c.price, snapshot.at.timestamp()
        return None

    @staticmethod
    def _close(conn, row, mark, quote_at, now, reason):
        result = outcome(row["entry_price"], mark, row["qty"], row["sl_pct"], row["tp_pct"])
        return dict(conn.execute("""
            UPDATE trades SET closed_at=?, exit_quote_at=?, exit_price=?, exit_reason=?,
                pnl_usd=?, roi_pct=?, realized_r=?, mark=?, marked_at=? WHERE id=? RETURNING *
        """, (now.timestamp(), quote_at, mark, reason, result["pnl_usd"], result["roi_pct"], result["realized_r"],
              mark, quote_at, row["id"])).fetchone())

    def manual_close(self, snapshots, trade_id):
        now = self.now().astimezone(ET)
        with self.store.connection(write=True) as conn:
            row = conn.execute("SELECT * FROM trades WHERE id=? AND closed_at IS NULL", (trade_id,)).fetchone()
            if row is None:
                raise Rejected("没有该笔未平仓持仓")
            quote = self._quote(row, snapshots.get(row["ticker"]), now)
            if not quote:
                raise Rejected("缺少有效报价，未生成模拟成交")
            return self._close(conn, row, *quote, now, "manual")

    def tick(self, snapshots, signals):
        now = self.now().astimezone(ET)
        with self.store.connection() as conn:
            cfg, enabled, _ = self._settings(conn)
            if not enabled and not conn.execute("SELECT 1 FROM trades WHERE closed_at IS NULL LIMIT 1").fetchone():
                return
        with self.store.connection(write=True) as conn:
            cfg, enabled, enabled_at = self._settings(conn)
            for row in conn.execute("SELECT * FROM trades WHERE closed_at IS NULL").fetchall():
                snap = snapshots.get(row["ticker"])
                expiry_today = row["expiry"] == now.date().isoformat()
                forced = expiry_today and session_end(now) and now >= cutoff(now, row["force_close_et"])
                if not forced and (snap is None or snap.at.timestamp() <= row["marked_at"]):
                    continue
                quote = self._quote(row, snap, now)
                if forced and not quote and now.timestamp() - row["marked_at"] <= self.max_age_s:
                    marked = datetime.fromtimestamp(row["marked_at"], ET)
                    if marked.date() == now.date() and marked <= _session_close(now.date()):
                        quote = (row["mark"], row["marked_at"])
                if not quote:
                    continue
                mark, quote_at = quote
                peak = max(row["peak"], mark)
                if forced:
                    reason = "eod"
                elif threshold(mark, row["entry_price"], row["sl_pct"]):
                    reason = "sl"
                elif threshold(mark, row["entry_price"], row["tp_pct"], up=True):
                    reason = "tp"
                elif row["trail_pct"] and threshold(mark, peak, row["trail_pct"]):
                    reason = "trail"
                else:
                    if quote_at > row["marked_at"]:
                        conn.execute("UPDATE trades SET mark=?,marked_at=?,peak=? WHERE id=?", (mark, quote_at, peak, row["id"]))
                    continue
                self._close(conn, row, mark, quote_at, now, reason)
            if not enabled:
                return
            for event in signals.get(cfg.ticker, ()):
                ts, name = event.get("ts"), event.get("signal")
                source = event.get("source") or "module5"
                direction = (event.get("payload") or {}).get("direction")
                if source not in cfg.sources:
                    continue
                if not isinstance(ts, int) or not name or direction not in ("up", "down"):
                    self._note(cfg.ticker, name, ts, f"跳过：无方向（direction={direction!r}）")
                    continue
                if not name_allowed(name, cfg.signal_names):
                    continue
                # 开启时刻与新鲜度都按「确认时刻」算：流向事件标在分钟起点，分钟走完才能确认
                confirmed = event.get("confirmed_ts") or ts
                if confirmed < enabled_at:
                    continue
                age = now.timestamp() - confirmed
                if not 0 <= age <= 90:
                    self._note(cfg.ticker, name, ts, f"跳过：信号已过时 {age:.0f} s（> 90 s）")
                    continue
                right = "CALL" if direction == "up" else "PUT"
                if cfg.right != "AUTO" and cfg.right != right:
                    self._note(cfg.ticker, name, ts, f"跳过：方向 {right} 与设置 {cfg.right} 不符（{source}）")
                    continue
                receipt = conn.execute("INSERT OR IGNORE INTO signal_receipts VALUES(?,?,?)", (cfg.ticker, name, ts))
                if not receipt.rowcount:
                    continue
                try:
                    order = self._open(conn, cfg, snapshots, right, name, now, source)
                    self._note(cfg.ticker, name, ts, f"开仓 {order['symbol']} ×{order['qty']} @ {order['entry_price']}（{source}）")
                except Rejected as exc:
                    self._note(cfg.ticker, name, ts, f"拒绝开仓（{source}）：{exc}")
                    continue

    def state(self, limit=100, offset=0, source=None):
        now = self.now().timestamp()
        with self.store.connection() as conn:
            conn.execute("BEGIN")
            cfg, enabled, _ = self._settings(conn)
            positions = []
            for row in conn.execute("SELECT * FROM trades WHERE closed_at IS NULL ORDER BY id DESC"):
                p = dict(row)
                p.update(outcome(p["entry_price"], p["mark"], p["qty"], p["sl_pct"], p["tp_pct"]))
                p["mark_stale"] = now - p["marked_at"] > self.max_age_s
                positions.append(p)
            history = [dict(r) for r in conn.execute(
                "SELECT * FROM trades WHERE closed_at IS NOT NULL AND (? IS NULL OR source = ?) "
                "ORDER BY closed_at DESC,id DESC LIMIT ? OFFSET ?", (source, source, limit, offset))]
            return {"config": cfg.model_dump(), "enabled": enabled, "positions": positions,
                    "history": history, "stats": summary(conn, source),
                    "stats_by_source": {s: summary(conn, s) for s in SOURCES}}
