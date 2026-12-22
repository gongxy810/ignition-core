"""Paper Bot 撮合与风控（单线程：PaperService 的专用线程池串行调用，无并发写）。

成交口径（2026-12-22 第一批修复）：
- 开仓、盯市、平仓一律用 ≤ 15 s 的实时买卖价（quotes.Quote）；期权链快照只用来「选合约」（最长 CHAIN_INTERVAL_S+60 秒前）。
  开仓要双边报价且点差 ≤ max_spread_pct；不回退 last_price。平仓价 = mid（买价为 0 时按 0），允许跳空滑点。
- 到期日收盘后仍未平仓：按收盘标的价的内在价值结算（无则最后一次盯市价），原因 expired——不会再永远挂着、封死该标的。
- 手动平仓：有实时报价按实时价，没有则按最后一次盯市价并标注 exit_quote_source=mark。

账户风控：
- current_equity = initial_equity + Σ 已实现盈亏（fills 表，含 TP1 部分平仓）。
- 单笔仓位（含加仓；本引擎不加仓，即开仓成本）≤ max_position_pct × current_equity，同时不超过 budget_per_trade。
- 单日熔断：当日已实现 + 持仓浮动 ≤ −daily_loss_limit_pct × 当日起始权益 → 当日不再开新仓（持仓风控照常）。
- 两段止盈：价格 ≥ entry×(1+tp_pct) → TP1 平 floor(qty_open×tp1_fraction) 张（qty ≥ 2 时至少留 1 张），止损上移到开仓价；
  之后尾仓在 max(峰值×(1−trail_pct), 开仓价) 触发 TP2（未设 trail_pct 时即保本价），按实时 mid 成交。
  TP1 之前只有硬止损 entry×(1−sl_pct)。
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.engine.clock import _session_close, is_trading_day
from app.timeutil import ET

from .quotes import QUOTE_MAX_AGE_S, Quote
from .selector import quantity, select
from .stats import SOURCES, money, summary

log = logging.getLogger(__name__)
SETTLE_GRACE = timedelta(minutes=2)   # 收盘后等最后一根 1m K 线落库，再按收盘价结算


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
    tp_pct: float = Field(50, gt=0, le=10000)        # TP1 触发：entry × (1 + tp_pct%)
    trail_pct: float | None = Field(None, gt=0, lt=100)  # TP1 之后尾仓的追踪止损（不低于开仓价）
    force_close_et: str = Field("15:55", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    fill_mode: Literal["mid"] = "mid"
    max_open_per_ticker: Literal[1] = 1
    cooldown_s: int = Field(300, ge=0, le=86400)
    signal_names: list[str] = Field(default_factory=list, max_length=32)  # 留空 = 全部；以 * 结尾为前缀匹配（如 FLOW_*）
    sources: list[Literal["module5", "flow_marker"]] = Field(default_factory=lambda: ["module5", "flow_marker"])
    initial_equity: float = Field(5000.0, gt=0, le=1e9)
    max_position_pct: float = Field(0.12, gt=0, le=1)
    daily_loss_limit_pct: float = Field(0.06, gt=0, lt=1)
    tp1_fraction: float = Field(0.80, gt=0, lt=1)
    max_spread_pct: float = Field(0.25, gt=0, le=2)  # 开仓点差上限：(ask − bid) / mid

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


def leg_pnl(entry, price, qty) -> float:
    return float((Decimal(str(price)) - Decimal(str(entry))) * int(qty) * 100)


def intrinsic(right: str, strike: float, spot: float) -> float:
    return max(0.0, spot - strike) if right == "CALL" else max(0.0, strike - spot)


def expiry_close(expiry: str) -> datetime:
    d = datetime.fromisoformat(expiry).date()
    return _session_close(d) if is_trading_day(d) else datetime.combine(d, time(16), ET)


def day_start(now: datetime) -> float:
    return datetime.combine(now.astimezone(ET).date(), time(0), ET).timestamp()


class Engine:
    def __init__(self, store, max_age_s, now=lambda: datetime.now(ET), quote_max_age_s=QUOTE_MAX_AGE_S):
        self.store, self.max_age_s, self.now, self.quote_max_age_s = store, max_age_s, now, quote_max_age_s
        self.fetch_quotes = None      # callable(list[code]) -> {code: Quote}；PaperService 注入（OpenD 现拉）
        self.underlying_close = None  # callable(ticker, day) -> float | None；到期结算用的收盘标的价
        self._noted: set[tuple] = set()  # 已记过日志的 (标的, 信号, ts)：每个信号帧的处理结果只记一次
        self._halt_logged: str | None = None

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

    # ---------------- 账户 ----------------
    def account(self, conn, cfg, now):
        """权益与当日盈亏（只读）。"""
        realized = conn.execute("SELECT COALESCE(SUM(pnl_usd), 0) FROM fills WHERE side='close'").fetchone()[0]
        t0 = day_start(now)
        today = conn.execute("SELECT COALESCE(SUM(pnl_usd), 0) FROM fills WHERE side='close' AND at>=?", (t0,)).fetchone()[0]
        unreal = sum(leg_pnl(r["entry_price"], r["mark"], r["qty_open"]) for r in conn.execute(
            "SELECT entry_price, mark, qty_open FROM trades WHERE closed_at IS NULL"))
        equity = cfg.initial_equity + realized
        start = equity - today
        day_pnl = today + unreal
        limit = -cfg.daily_loss_limit_pct * start
        return {"initial_equity": cfg.initial_equity, "realized_pnl_usd": realized, "current_equity": equity,
                "day_start_equity": start, "day_realized_usd": today, "unrealized_usd": unreal, "day_pnl_usd": day_pnl,
                "daily_loss_limit_usd": limit, "halted": day_pnl <= limit,
                "max_position_usd": cfg.max_position_pct * equity}

    # ---------------- 报价 ----------------
    def _live(self, symbol, quotes, now, *, fetch=False) -> Quote | None:
        ts = now.timestamp()
        q = (quotes or {}).get(symbol)
        if (q is None or not q.fresh(ts, self.quote_max_age_s)) and fetch and self.fetch_quotes is not None:
            q = self.fetch_quotes([symbol]).get(symbol)
        return q if q is not None and q.fresh(ts, self.quote_max_age_s) else None

    def _fresh_chain(self, snapshot, now):
        return (snapshot is not None and snapshot.at.astimezone(ET).date() == now.date()
                and 0 <= (now - snapshot.at).total_seconds() <= self.max_age_s)

    # ---------------- 开仓 ----------------
    def _open(self, conn, cfg, snapshots, right, signal, now, source="module5", quotes=None):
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
        acct = self.account(conn, cfg, now)
        if acct["halted"]:
            raise Rejected(f"单日亏损熔断：当日盈亏 {acct['day_pnl_usd']:.2f} ≤ {acct['daily_loss_limit_usd']:.2f}")
        budget = min(cfg.budget_per_trade, acct["max_position_usd"])
        snapshot = snapshots.get(cfg.ticker)
        if not self._fresh_chain(snapshot, now):
            raise Rejected("没有当日有效期权链快照（选合约用）")
        c = select(snapshot.rows, now.date(), right, cfg, budget)
        if c is None:
            raise Rejected("在 DTE、方向、选合约条件和单笔上限内找不到合约")
        q = self._live(c.symbol, quotes, now, fetch=True)
        if q is None:
            raise Rejected(f"{c.symbol} 无 ≤ {self.quote_max_age_s:.0f} s 的实时报价")
        if not q.two_sided():
            raise Rejected(f"{c.symbol} 无有效双边报价（bid={q.bid}, ask={q.ask}）")
        if q.spread_pct() > cfg.max_spread_pct:
            raise Rejected(f"{c.symbol} 点差过宽 {q.spread_pct():.0%} > {cfg.max_spread_pct:.0%}")
        price = q.mid
        qty = quantity(budget, price)
        if qty < 1:
            raise Rejected(f"实时价 {price} 下单笔上限 {budget:.2f} 买不到 1 张")
        cost = money(price, qty)
        if cost > acct["max_position_usd"] + 1e-6:
            raise Rejected("超过单笔仓位上限")
        order = conn.execute("""
            INSERT INTO trades(ticker,symbol,expiry,right,strike,signal,qty,entry_price,entry_at,cost,
                sl_pct,tp_pct,trail_pct,force_close_et,fill_mode,mark,marked_at,peak,planned_rr,source,
                qty_open,realized_usd,stop_price)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?) RETURNING *
        """, (cfg.ticker, c.symbol, c.expiry.isoformat(), c.right, c.strike, signal, qty, price, now.timestamp(),
              cost, cfg.sl_pct, cfg.tp_pct, cfg.trail_pct, cfg.force_close_et, cfg.fill_mode,
              price, q.at, price, cfg.tp_pct / cfg.sl_pct, source, qty, price * (1 - cfg.sl_pct / 100))).fetchone()
        conn.execute("INSERT INTO fills(trade_id,at,side,qty,price,pnl_usd,reason,quote_source) VALUES(?,?,?,?,?,0,'open',?)",
                     (order["id"], now.timestamp(), "open", qty, price, q.source))
        return dict(order)

    def test_order(self, snapshots, right, quotes=None):
        with self.store.connection(write=True) as conn:
            cfg, _, _ = self._settings(conn)
            return self._open(conn, cfg, snapshots, right, "manual_test", self.now().astimezone(ET), "manual", quotes)

    # ---------------- 平仓 ----------------
    def _fill_close(self, conn, row, n, price, quote_at, now, reason, quote_source):
        """平掉 n 张（部分或全部）。返回更新后的行。"""
        n = min(int(n), row["qty_open"])
        pnl = leg_pnl(row["entry_price"], price, n)
        conn.execute("INSERT INTO fills(trade_id,at,side,qty,price,pnl_usd,reason,quote_source) VALUES(?,?,?,?,?,?,?,?)",
                     (row["id"], now.timestamp(), "close", n, price, pnl, reason, quote_source))
        left, realized = row["qty_open"] - n, row["realized_usd"] + pnl
        if left > 0:
            return conn.execute("UPDATE trades SET qty_open=?, realized_usd=?, mark=?, marked_at=MAX(marked_at, ?) "
                                "WHERE id=? RETURNING *", (left, realized, price, quote_at, row["id"])).fetchone()
        exits = conn.execute("SELECT SUM(qty*price), SUM(qty) FROM fills WHERE trade_id=? AND side='close'",
                             (row["id"],)).fetchone()
        avg_exit = exits[0] / exits[1] if exits[1] else price
        cost = row["cost"]
        return conn.execute("""
            UPDATE trades SET closed_at=?, exit_quote_at=?, exit_price=?, exit_reason=?, exit_quote_source=?,
                pnl_usd=?, roi_pct=?, realized_r=?, mark=?, marked_at=MAX(marked_at, ?), qty_open=0, realized_usd=?
            WHERE id=? RETURNING *
        """, (now.timestamp(), quote_at, avg_exit, reason, quote_source, realized, 100 * realized / cost,
              realized / (cost * row["sl_pct"] / 100), price, quote_at, realized, row["id"])).fetchone()

    def _settle_expired(self, conn, row, now):
        """到期日收盘后仍未平仓：收盘标的价的内在价值；拿不到则最后一次盯市价。"""
        spot = self.underlying_close(row["ticker"], row["expiry"]) if self.underlying_close else None
        if spot is not None and math.isfinite(spot) and spot > 0:
            price, src = intrinsic(row["right"], row["strike"], spot), "intrinsic"
        else:
            price, src = row["mark"], "mark"
        out = self._fill_close(conn, row, row["qty_open"], price, now.timestamp(), now, "expired", src)
        log.warning("Paper Bot 到期结算 #%s %s ×%s @ %.4f（%s%s）", row["id"], row["symbol"], row["qty_open"], price, src,
                    f"，标的收盘 {spot}" if src == "intrinsic" else "，无收盘标的价")
        return out

    def manual_close(self, snapshots, trade_id, quotes=None):
        now = self.now().astimezone(ET)
        with self.store.connection(write=True) as conn:
            row = conn.execute("SELECT * FROM trades WHERE id=? AND closed_at IS NULL", (trade_id,)).fetchone()
            if row is None:
                raise Rejected("没有该笔未平仓持仓")
            q = self._live(row["symbol"], quotes, now, fetch=True)
            px = q.exit_price() if q is not None else None
            if px is not None:
                return dict(self._fill_close(conn, row, row["qty_open"], px, q.at, now, "manual", "live"))
            return dict(self._fill_close(conn, row, row["qty_open"], row["mark"], row["marked_at"], now, "manual", "mark"))

    def _manage(self, conn, row, quotes, now, tp1_fraction):
        if now >= expiry_close(row["expiry"]) + SETTLE_GRACE:
            return self._settle_expired(conn, row, now)
        expiry_today = row["expiry"] == now.date().isoformat()
        forced = expiry_today and session_end(now) and now >= cutoff(now, row["force_close_et"])
        q = self._live(row["symbol"], quotes, now)
        mark = q.exit_price() if q is not None else None
        if mark is None or q.at < row["marked_at"]:
            return None  # 没有新的实时报价：不动（到期日收盘后由上面的结算兜底）
        peak = max(row["peak"], mark)
        if forced:
            return self._fill_close(conn, row, row["qty_open"], mark, q.at, now, "eod", "live")
        entry = row["entry_price"]
        if row["tp1_at"] is None:
            if mark <= row["stop_price"]:
                return self._fill_close(conn, row, row["qty_open"], mark, q.at, now, "sl", "live")
            if threshold(mark, entry, row["tp_pct"], up=True):
                # floor(qty×0.8)，qty ≥ 2 时至少留 1 张；qty == 1 不卖，只把止损抬到保本
                n1 = min(math.floor(row["qty_open"] * tp1_fraction), row["qty_open"] - 1)
                if n1 > 0:
                    row = self._fill_close(conn, row, n1, mark, q.at, now, "tp1", "live")
                stop = max(entry, peak * (1 - row["trail_pct"] / 100)) if row["trail_pct"] else entry
                return conn.execute("UPDATE trades SET tp1_at=?, stop_price=?, peak=?, mark=?, marked_at=? WHERE id=? RETURNING *",
                                    (now.timestamp(), stop, peak, mark, q.at, row["id"])).fetchone()
        else:
            stop = max(entry, peak * (1 - row["trail_pct"] / 100)) if row["trail_pct"] else entry
            if mark <= stop:
                return self._fill_close(conn, row, row["qty_open"], mark, q.at, now, "tp2", "live")
            conn.execute("UPDATE trades SET stop_price=? WHERE id=?", (stop, row["id"]))
        conn.execute("UPDATE trades SET mark=?, marked_at=?, peak=? WHERE id=?", (mark, q.at, peak, row["id"]))
        return None

    def open_symbols(self):
        with self.store.connection() as conn:
            return [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM trades WHERE closed_at IS NULL")]

    def tick(self, snapshots, signals, quotes=None):
        now = self.now().astimezone(ET)
        with self.store.connection() as conn:
            cfg, enabled, _ = self._settings(conn)
            if not enabled and not conn.execute("SELECT 1 FROM trades WHERE closed_at IS NULL LIMIT 1").fetchone():
                return
        with self.store.connection(write=True) as conn:
            cfg, enabled, enabled_at = self._settings(conn)
            for row in conn.execute("SELECT * FROM trades WHERE closed_at IS NULL").fetchall():
                self._manage(conn, row, quotes, now, cfg.tp1_fraction)
            if not enabled:
                return
            acct = self.account(conn, cfg, now)
            if acct["halted"] and self._halt_logged != now.date().isoformat():
                self._halt_logged = now.date().isoformat()
                log.warning("Paper Bot 单日亏损熔断：当日盈亏 %.2f ≤ %.2f（起始权益 %.2f × %.0f%%），今日不再开新仓",
                            acct["day_pnl_usd"], acct["daily_loss_limit_usd"], acct["day_start_equity"],
                            cfg.daily_loss_limit_pct * 100)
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
                    order = self._open(conn, cfg, snapshots, right, name, now, source, quotes)
                    self._note(cfg.ticker, name, ts, f"开仓 {order['symbol']} ×{order['qty']} @ {order['entry_price']}（{source}）")
                except Rejected as exc:
                    self._note(cfg.ticker, name, ts, f"拒绝开仓（{source}）：{exc}")
                    continue

    def state(self, limit=100, offset=0, source=None):
        now = self.now().astimezone(ET)
        with self.store.connection() as conn:
            conn.execute("BEGIN")
            cfg, enabled, _ = self._settings(conn)
            positions = []
            for row in conn.execute("SELECT * FROM trades WHERE closed_at IS NULL ORDER BY id DESC"):
                p = dict(row)
                unreal = leg_pnl(p["entry_price"], p["mark"], p["qty_open"])
                p["unrealized_usd"] = unreal
                p["pnl_usd"] = p["realized_usd"] + unreal
                p["roi_pct"] = 100 * p["pnl_usd"] / p["cost"]
                p["realized_r"] = p["pnl_usd"] / (p["cost"] * p["sl_pct"] / 100)
                p["mark_stale"] = now.timestamp() - p["marked_at"] > self.quote_max_age_s
                positions.append(p)
            history = [dict(r) for r in conn.execute(
                "SELECT * FROM trades WHERE closed_at IS NOT NULL AND (? IS NULL OR source = ?) "
                "ORDER BY closed_at DESC,id DESC LIMIT ? OFFSET ?", (source, source, limit, offset))]
            return {"config": cfg.model_dump(), "enabled": enabled, "positions": positions,
                    "history": history, "stats": summary(conn, source),
                    "stats_by_source": {s: summary(conn, s) for s in SOURCES},
                    "account": self.account(conn, cfg, now)}
