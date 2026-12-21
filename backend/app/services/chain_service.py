"""期权链与关键点位服务：module1-implementation.md 0 节（SPY/QQQ 链 = MooMoo，0 夜航社额度）、E 节、G 节「刷新」。

- 只对 OpenD 有代码的标的拉链（SPX 无 Moomoo 链；按总纲严禁用夜航社轮询期权链 → SPX 点位为 no_source）。
- 每 CHAIN_INTERVAL_S 秒：get_option_expiration_date → 最近 N 个到期日 get_option_chain → get_market_snapshot（≤400/批），
  全部在 asyncio.to_thread；计算 compute_levels 也在 to_thread。结果缓存 + publish `levels:{T}`。
- 同合约 delta 写入 delta 表，供 HIRO 优先取用（规格 2.3：链快照同合约 delta 优先）。
"""
from __future__ import annotations

from app.engine.clock import annual_minutes

import asyncio
import logging
import threading
import time
from datetime import date, datetime

import numpy as np

from app.providers.opend_limit import option_chain
from app.bus import Hub
from app.config import Settings
from app.engine.exposures import Chain, compute_levels
from app.engine.greeks import iv_to_fraction
from app.timeutil import ET

log = logging.getLogger(__name__)
SNAPSHOT_BATCH = 400
FETCH_TIMEOUT_S = 150.0     # 一个标的整轮拉链（限频等待 + 多到期日 + 快照）上限；超时放弃本轮，不拖住其余标的
WORK_TIMEOUT_S = 60.0


def chain_from_snapshot_rows(rows: list[dict]) -> Chain:
    """MooMoo get_market_snapshot 行 → Chain。IV 百分数 → 小数（D16）。"""
    ok = [r for r in rows if r.get("option_type") in ("CALL", "PUT") and r.get("option_strike_price")]
    f = lambda k: np.array([float(r.get(k) or 0.0) for r in ok])  # noqa: E731
    return Chain(
        strike=f("option_strike_price"), is_call=np.array([r["option_type"] == "CALL" for r in ok]),
        expiry=[date.fromisoformat(str(r["strike_time"])[:10]) for r in ok],
        iv=iv_to_fraction(f("option_implied_volatility"), "moomoo"), oi=f("option_open_interest"),
        volume=f("volume"), bid=f("bid_price"), ask=f("ask_price"),
        delta_vendor=np.array([np.nan if r.get("option_delta") is None else float(r["option_delta"]) for r in ok]),
        meta={"source": "moomoo", "update_time": max((str(r.get("update_time") or "") for r in ok), default="")},
        bid_sz=_opt(ok, "bid_vol"), ask_sz=_opt(ok, "ask_vol"),
    )


def _opt(rows: list[dict], key: str):
    """可选列：任一行缺失即整列视为无（不拿 0 冒充挂单量）。"""
    if not rows or any(r.get(key) is None for r in rows):
        return None
    try:
        return np.array([float(r[key]) for r in rows])
    except (TypeError, ValueError):
        return None


def chain_date(now: datetime) -> date:
    """选到期日的起点：当日 16:15 结算后，当日到期合约已失效，从次日起选。"""
    from datetime import timedelta
    return now.date() + timedelta(days=1) if (now.hour, now.minute) >= (16, 15) else now.date()


def select_expiries(all_exps: list[str], today: date, nearest: int, targets_d: list[int]) -> list[str]:
    """最近 N 个到期日 + 紧邻每个目标天数两侧的到期日（module3-5 §1.6，曲面恒定期限插值用）。"""
    from datetime import timedelta
    fut = sorted({e for e in all_exps if e >= today.isoformat()})
    out = set(fut[:nearest])
    for d in targets_d:
        tgt = (today + timedelta(days=d)).isoformat()
        le = [e for e in fut if e <= tgt]
        ge = [e for e in fut if e >= tgt]
        if le:
            out.add(le[-1])
        if ge:
            out.add(ge[0])
    return sorted(out)


class ChainService:
    def __init__(self, settings: Settings, hub: Hub, moomoo, *, fetch=None):
        self.s, self.hub, self.moomoo = settings, hub, moomoo
        self._fetch = fetch  # 测试注入：ticker -> (spot, rows)
        self._levels: dict[str, dict] = {}
        self._delta: dict[tuple, float] = {}
        self._dlock = threading.Lock()
        self._stop = asyncio.Event()
        self.runs = 0
        self.last_error: dict[str, str] = {}
        self.spot_fallback = None  # callable(ticker)：休市时指数无推送 → 最近交易日本地收盘
        self.option_code: dict[str, str] = {}  # 探测成功的期权链底层代码
        self.listeners: list = []  # callable(ticker, chain, spot, levels, now)：链刷新后通知（分析服务）
        self.snapshot_listener = None
        self.providers = None  # ProviderManager：当前数据源（moomoo / ibkr / webull）；None = 只用 OpenD
        self._kick = asyncio.Event()  # 数据源切换后立即拉一轮
        self.fetch_timeout_s = FETCH_TIMEOUT_S
        self.last_ok: dict[str, float] = {}      # T -> 最近一次成功刷新的 monotonic
        self._busy: set[str] = set()             # 上一轮拉取线程仍未返回的标的（超时后线程无法强杀）
        self.timeouts = 0
        self.restarts = 0

    # ---- HIRO 用的 delta 查询（工作线程调用，读字典）----
    def delta_lookup(self, ticker: str, expiry: date, is_call: bool, strike: float) -> float | None:
        with self._dlock:
            return self._delta.get((ticker, expiry, is_call, round(strike, 3)))

    def _source(self) -> str:
        return self.providers.active_name if self.providers is not None else "moomoo"

    def _has_chain(self, ticker: str) -> bool:
        if self.providers is not None and self._source() != "moomoo":
            return self.providers.active.has_chain(ticker)
        return self.s.has_option_chain(ticker)

    def kick(self, *_a) -> None:
        self._kick.set()

    def levels(self, ticker: str) -> dict:
        if not self._has_chain(ticker):
            return {"ticker": ticker, "status": "no_source",
                    "detail": "OpenD 不提供该标的期权链；按总纲不使用夜航社轮询期权链"}
        return self._levels.get(ticker) or {"ticker": ticker, "status": "pending"}

    # ---- MooMoo 拉链（线程）----
    def _fetch_moomoo(self, ticker: str) -> tuple[float | None, list[dict]]:
        ctx, sdk = self.moomoo.ctx, self.moomoo.sdk
        if ctx is None:
            raise RuntimeError("OpenD 未连接")
        spot = None
        und_code = self.s.moomoo_code(ticker)
        if und_code is not None:
            ret, und = ctx.get_market_snapshot([und_code])
            spot = float(und.iloc[0]["last_price"]) if ret == sdk.RET_OK and len(und) else None
        else:  # SPX：OpenD 无现货指数现价 → 夜航社 index-price 推送（hub quote:SPX）
            spot = self.index_spot(ticker)
        code, exp = self.resolve_option_code(ticker)
        exps = select_expiries(list(exp["strike_time"].astype(str)), chain_date(datetime.now(ET)),
                               self.s.CHAIN_MAX_EXPIRIES, self.s.term_targets())
        codes: list[str] = []
        err = None
        for e in exps:
            ret, ch = option_chain(ctx, sdk.RET_OK, code, e)
            if ret == sdk.RET_OK:
                codes += list(ch["code"])
            else:
                err = ch
        if not codes and err is not None:
            raise RuntimeError(f"期权链拉取失败: {err}")  # 明确报错（如限频），不再当成「链为空」
        rows: list[dict] = []
        for i in range(0, len(codes), SNAPSHOT_BATCH):
            ret, snap = ctx.get_market_snapshot(codes[i:i + SNAPSHOT_BATCH])
            if ret == sdk.RET_OK:
                rows += snap.to_dict("records")
        return spot, rows

    def index_spot(self, ticker: str) -> float | None:
        q = self.hub.latest(f"quote:{ticker}") if self.hub is not None else None
        try:
            v = float(q["quote"]["last_price"]) if q else None
        except (KeyError, TypeError, ValueError):
            v = None
        if v and v > 0:
            return v
        return self.spot_fallback(ticker) if self.spot_fallback is not None else None

    def resolve_option_code(self, ticker: str):
        """按 MOOMOO_OPTION_CODE_MAP 候选顺序探测期权链底层代码（到期日接口成功者胜出并缓存）。返回 (code, 到期日 df)。"""
        ctx, sdk = self.moomoo.ctx, self.moomoo.sdk
        cands = self.s.option_code_candidates(ticker)
        known = self.option_code.get(ticker)
        if known in cands:
            cands = [known] + [c for c in cands if c != known]
        errs = []
        for c in cands:
            ret, exp = ctx.get_option_expiration_date(c)
            if ret == sdk.RET_OK and len(exp):
                if self.option_code.get(ticker) != c:
                    log.info("期权链底层代码 %s → %s", ticker, c)
                self.option_code[ticker] = c
                return c, exp
            errs.append(f"{c}: {exp}")
        raise RuntimeError(f"到期日（候选均失败）: {'; '.join(errs)}")

    async def refresh(self, ticker: str) -> dict:
        src = self._source()
        fetch = self._fetch or (self._fetch_moomoo if src == "moomoo" else self.providers.active.option_chain)
        if ticker in self._busy:
            raise RuntimeError("上一轮拉链线程仍未返回，本轮跳过")
        self._busy.add(ticker)

        def guarded():
            try:
                return fetch(ticker)
            finally:
                self._busy.discard(ticker)
        try:
            spot, rows = await asyncio.wait_for(asyncio.to_thread(guarded), self.fetch_timeout_s)
        except asyncio.TimeoutError:
            self.timeouts += 1
            raise TimeoutError(f"拉链超过 {self.fetch_timeout_s:.0f} s 无响应") from None
        if src != "moomoo" and not spot:  # 指数（SPX）：现价仍取夜航社 index-price 推送
            spot = self.index_spot(ticker)
        if not rows or not spot:
            prev = self._levels.get(ticker)
            if prev and prev.get("status") == "ok":
                return prev  # 本轮没拿到：保留上一份，不清空
            res = {"ticker": ticker, "status": "unavailable", "detail": "链或现价为空"}
            self._levels[ticker] = res
            return res
        now = datetime.now(ET)
        if self.snapshot_listener is not None:
            self.snapshot_listener(ticker, rows, now)

        def work():
            chain = chain_from_snapshot_rows(rows)
            chain.meta["source"] = src
            lv = compute_levels(chain, spot, now, mins_per_year=annual_minutes(ticker), pm_0dte=ticker.upper() in {"SPX", "SPXW"}, mode="naive", r=self.s.RATE_R, q=self.s.div_yield(ticker))
            deltas = {(ticker, e, bool(c), round(float(k), 3)): float(d)
                      for k, c, e, d in zip(chain.strike, chain.is_call, chain.expiry, chain.delta_vendor)
                      if d == d}
            return chain, lv, deltas

        chain, lv, deltas = await asyncio.wait_for(asyncio.to_thread(work), WORK_TIMEOUT_S)
        with self._dlock:
            self._delta = {k: v for k, v in self._delta.items() if k[0] != ticker} | deltas
        lv.update({"ticker": ticker, "computed_at": now.isoformat(), "chain_update_time": chain.meta.get("update_time"),
                   "contracts": len(chain), "source": src,
                   "option_code": self.option_code.get(ticker) if src == "moomoo" else None,
                   "spot_source": src if self.s.moomoo_code(ticker) else "nightwatch_index"})
        from app.engine.labels import labels_from_chain
        lv["labels"] = labels_from_chain(lv)
        self._levels[ticker] = lv
        slim = {k: v for k, v in lv.items() if k != "by_strike"}
        self.hub.publish(f"levels:{ticker}", {"type": "levels", "ticker": ticker, "levels": slim})
        for cb in self.listeners:
            try:
                await cb(ticker, chain, spot, lv, now)
            except Exception as e:  # noqa: BLE001
                log.warning("链监听器失败 %s: %s", ticker, e)
        return lv

    async def run(self) -> None:
        """监督：内层循环任何意外异常都记录后退避重启，刷新任务不会悄悄死掉。"""
        backoff = 2.0
        while not self._stop.is_set():
            try:
                await self._run()
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.restarts += 1
                self.last_error["_loop"] = f"{type(e).__name__}: {e}"
                log.error("链刷新循环异常，%.0f s 后重启: %s", backoff, e, exc_info=True)
                await asyncio.sleep(backoff)
                backoff = min(60.0, backoff * 2)

    async def _run(self) -> None:
        while not self._stop.is_set():
            self._kick.clear()
            ready = self._fetch is not None or self._source() != "moomoo" or (
                self.moomoo.ctx is not None and self.moomoo.state.status == "connected")
            if ready:
                for t in self.s.TICKERS:
                    if not self._has_chain(t):
                        continue
                    try:
                        await self.refresh(t)
                        self.last_error.pop(t, None)
                        self.last_ok[t] = time.monotonic()
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        self.last_error[t] = f"{type(e).__name__}: {e}"
                        log.warning("链刷新失败 %s: %s", t, e)
                self.runs += 1
                # 有标的失败（多为 30 s 限频）→ 过一个限频窗口就重试，不等整个间隔
                wait = min(35.0, self.s.CHAIN_INTERVAL_S) if self.last_error else self.s.CHAIN_INTERVAL_S
            else:
                wait = 5.0
            stop, kick = asyncio.ensure_future(self._stop.wait()), asyncio.ensure_future(self._kick.wait())
            await asyncio.wait({stop, kick}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
            for f in (stop, kick):
                f.cancel()

    def stop(self) -> None:
        self._stop.set()
