"""埋伏结构标尺服务：后台调度 + 缓存，接口只读缓存（不阻塞事件循环）。

调度（用户 12/11 批准；与主图共用配额桶 dealer_gex，当日上限默认 4000）：
- 核心三标的（DEALER_GEX_TICKERS = SPX/SPY/QQQ）：不在这里请求，直接读 DealerGexService 的 60 s 缓存（主图共享）。
- 其余扫描标的：交易日 09:30–16:00 ET 每 SCANNER_GEX_INTERVAL_SEC（180 s）请求一次 `GET /derived/dealer-gex/{T}/live`
  （1 unit），首轮按 interval/N 错峰；08:30–09:30 ET 预热：每标的当日 1 次。休市 / 周末一律不请求。
  只走 NightwatchClient（期权链 / 合约 / Greeks 路径被 check_path 拒绝）。
- Moomoo OpenD（0 units）：扫描池报价一次批量快照；5m K 线 request_history_kline；5–14 DTE 期权链快照
  （到期日 → 链 → 近价 ±8% 合约快照，SCANNER_CHAIN_TTL_SEC 缓存，接口间隔 ≥ 3.1 s 防限频）。
- 卡片每 SCANNER_REFRESH_SEC 秒在线程里重算（Moomoo 快照 / K 线 / 本地链，0 夜航社 units）。
- 每次成功拉到的 dealer-gex 结果与 Moomoo 快照写 DATA_ROOT/cache/scanner/state.json；
  休市时从这里读最近一个交易日的收盘结构，SPX 另可用回放的 dealer_frames 最后一帧。不返回空数组：
  没有结构的标的也返回卡片（status_code = no_structure，数值为 null）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timedelta

from app.engine.labels import levels_from_dealer_gex
from app.scanner.ambush import build_card, pick_contract, resample
from app.providers.opend_limit import option_chain
from app.services.dealer_gex_service import in_session, in_warmup
from app.sources.nightwatch import BudgetExhausted
from app.timeutil import ET, parse_time_key, wall

log = logging.getLogger(__name__)


_GRADE = {"A+": 3, "A": 2, "B": 1}


def sort_cards(cards: list[dict]) -> list[dict]:
    """完整 dealer-gex 结构的卡片在前；其后按综合评级、R:R 降序。"""
    return sorted(cards, key=lambda c: (c.get("status_code") != "ok", -_GRADE.get(c.get("grade") or "", 0),
                                        -(c.get("rr") or -1)))


class ScannerService:
    def __init__(self, settings, hub, client, *, klines=None, moomoo=None, dealer=None, flow=None, analytics=None,
                 replay=None, now_fn=None, quote_fn=None, bars_fn=None):
        self.s, self.hub, self.client = settings, hub, client
        self.klines, self.moomoo, self.dealer, self.flow, self.analytics, self.replay = (
            klines, moomoo, dealer, flow, analytics, replay)
        self.chain = None
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.quote_fn, self.bars_fn = quote_fn, bars_fn  # 测试注入：ticker -> dict / list[5m bar]
        self._gex: dict[str, dict] = {}       # T -> {"levels": ..., "fetched_at": iso}
        self._snap: dict[str, dict] = {}      # T -> {"spot", "prev_close"}
        self._bars5: dict[str, list] = {}
        self._last_fetch: dict[str, float] = {}
        self._warmed: dict[str, str] = {}
        self._chains: dict[str, tuple[float, list[dict]]] = {}  # T -> (monotonic, 5–14 DTE 合约行)
        self._batch_quotes: dict[str, dict] = {}
        self._result: dict | None = None
        self._lock = threading.Lock()
        self._stop = asyncio.Event()
        self._dirty = True
        self._last_compute = -1e18
        self.requests = 0
        self.req_gap_s = 0.5
        self.last_error: dict[str, str] = {}
        self._computing = threading.Lock()
        self._load_state()
        self._load_snapshot()

    # ---------------- 持久化（派生缓存，可删）----------------
    @property
    def _state_path(self):
        return self.s.data_root / "cache" / "scanner" / "state.json"

    def _load_state(self) -> None:
        try:
            d = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self._gex, self._snap, self._bars5 = d.get("gex") or {}, d.get("snap") or {}, d.get("bars5") or {}

    def _save_state(self) -> None:
        p = self._state_path
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            with self._lock:
                tmp.write_text(json.dumps({"gex": self._gex, "snap": self._snap, "bars5": self._bars5}, default=str),
                               encoding="utf-8")
            tmp.replace(p)
        except OSError as e:
            log.warning("scanner 状态写入失败: %s", e)

    @property
    def _snapshot_path(self):
        return self.s.data_root / "cache" / "scanner_snapshot.json"

    def _load_snapshot(self) -> None:
        """启动预热：内存为空时从上次落盘的卡片快照恢复（盘后打开也能立刻看到上个交易日收盘的卡片）。"""
        try:
            d = json.loads(self._snapshot_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(d, dict) and d.get("cards"):
            d["from_snapshot"] = True
            d["snapshot_at"] = d.get("computed_at")
            with self._lock:
                if self._result is None:
                    self._result = d

    def _save_snapshot(self) -> None:
        with self._lock:
            r = self._result
        if not r or r.get("partial") or r.get("from_snapshot"):
            return
        p = self._snapshot_path
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(r, default=str, ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except OSError as e:
            log.warning("scanner 快照写入失败: %s", e)

    def kick(self) -> None:
        """接口层用：没有在算就起一个后台线程算一轮（不等待）。"""
        if self._computing.locked():
            return
        threading.Thread(target=self.compute, name="scanner-compute", daemon=True).start()

    def snapshot(self) -> dict:
        """纯内存读，秒回。还没有任何结果 → 全部标的骨架（pending）。"""
        with self._lock:
            r = self._result
        if r is not None:
            return r
        return {"status": "warming", "computed_at": None, "live": False, "partial": True,
                "cards": [{"symbol": t, "pending": True, "status_code": "pending", "direction": None}
                          for t in self.s.scanner_tickers()],
                "detail": "后台扫描中，结果逐只到达"}

    # ---------------- 夜航社 dealer-gex 调度 ----------------
    def _own_tickers(self) -> list[str]:
        core = set(self.s.dealer_gex_tickers())
        return [t for t in self.s.scanner_tickers() if t not in core]

    async def tick(self, loop_time: float) -> None:
        now = self.now_fn()
        if not self.s.SCANNER_PAID_GEX or not self.client.state.enabled:
            return
        warm = in_warmup(now)
        if not warm and not in_session(now):
            return
        today = now.astimezone(ET).date().isoformat()
        own = self._own_tickers()
        iv = self.s.SCANNER_GEX_INTERVAL_SEC
        got = False
        for i, t in enumerate(own):
            if warm:
                if self._warmed.get(t) == today:
                    continue
                self._warmed[t] = today  # 预热：当日 1 次，成败都不重试
            else:
                if t not in self._last_fetch:  # 首轮错峰：第 i 个标的推迟 i·interval/N
                    self._last_fetch[t] = loop_time - iv + i * iv / max(1, len(own))
                if loop_time - self._last_fetch[t] < iv:
                    continue
                self._last_fetch[t] = loop_time
            try:
                lv = levels_from_dealer_gex(
                    await self.client.get(f"/derived/dealer-gex/{t}/live", units=1, bucket="dealer_gex"))
                self.requests += 1
            except BudgetExhausted as e:
                self.last_error[t] = str(e)
                continue
            except Exception as e:  # noqa: BLE001
                self.last_error[t] = f"{type(e).__name__}: {e}"
                log.warning("scanner dealer-gex %s 失败: %s", t, e)
                continue
            self.last_error.pop(t, None)
            with self._lock:
                self._gex[t] = {"levels": lv, "fetched_at": now.isoformat()}
            got = True
            await asyncio.sleep(self.req_gap_s)  # 扫描池串行 + 小间隔（全局并发另由客户端信号量限制 ≤ 3）
        if got:
            self._dirty = True

    def _fresh(self, lv: dict) -> bool:
        try:
            at = datetime.fromisoformat(str(lv.get("fetched_at")))
            return (self.now_fn() - at).total_seconds() < self.s.SCANNER_GEX_INTERVAL_SEC
        except (TypeError, ValueError):
            return False

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            try:
                await self.tick(loop.time())
                if self._dirty or loop.time() - self._last_compute >= self.s.SCANNER_REFRESH_SEC:
                    self._last_compute = loop.time()
                    self._dirty = False
                    await asyncio.to_thread(self.compute)
                    await asyncio.to_thread(self._save_state)
                    await asyncio.to_thread(self._save_snapshot)
            except Exception as e:  # noqa: BLE001
                log.warning("scanner 循环失败: %s", e)
            try:
                await asyncio.wait_for(self._stop.wait(), 5.0)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()

    # ---------------- 输入采集（线程）----------------
    def _levels(self, t: str, spot=None) -> dict | None:
        if t not in ('SPX', 'NDX'):
            local = self.chain.levels(t) if self.chain is not None else None
            if local and local.get('status') == 'ok':
                return local
            if spot and self.moomoo is not None and in_session(self.now_fn()):
                from app.engine.clock import annual_minutes
                from app.engine.exposures import compute_levels
                from app.engine.labels import labels_from_chain
                from app.services.chain_service import chain_from_snapshot_rows
                rows = self._moomoo_chain(t, spot)
                if rows and self._chains.get(t) and time.monotonic() - self._chains[t][0] < self.s.SCANNER_CHAIN_TTL_SEC:
                    ch = chain_from_snapshot_rows([r['snapshot'] for r in rows if 'snapshot' in r])
                    if len(ch):
                        lv = compute_levels(ch, spot, self.now_fn(), r=self.s.RATE_R, q=self.s.div_yield(t), mins_per_year=annual_minutes(t))
                        if lv.get('status') == 'ok':
                            lv.update(source='OpenD 本地估算 · 5–14 DTE 近价样本', computed_at=self.now_fn().isoformat(), labels=labels_from_chain(lv))
                            return lv
            if not self.s.SCANNER_PAID_GEX:
                return None
        if self.dealer is not None and (lv := self.dealer.levels(t)) is not None and lv.get("status") == "ok":
            return lv  # 核心三标的：主图 60 s 缓存
        with self._lock:
            g = self._gex.get(t)
        if g and (g.get("levels") or {}).get("status") == "ok":
            return {**g["levels"], "fetched_at": g.get("fetched_at")}
        if t == "SPX" and self.replay is not None:  # 回放：dealer_frames 最后一帧（已落盘，0 units）
            rp = self.replay.get(t)
            if rp and (rp.get("levels") or {}).get("status") == "ok":
                return rp["levels"]
        return None

    def _quote(self, t: str) -> tuple[float | None, float | None]:
        if self.quote_fn is not None:
            q = self.quote_fn(t) or {}
            return q.get("spot"), q.get("prev_close")
        q = self.hub.latest(f"quote:{t}") if self.hub is not None else None
        spot = prev = None
        if q:
            spot, prev = q["quote"].get("last_price"), q["quote"].get("prev_close_price")
        if not spot and t in self._batch_quotes:
            spot, prev = self._batch_quotes[t].get("spot"), self._batch_quotes[t].get("prev_close")
        if spot:
            with self._lock:
                self._snap[t] = {"spot": spot, "prev_close": prev}
            return spot, prev
        if self.klines is not None:  # 本地 1m（含 SPX 夜航社指数 K 线）
            days = self.klines.days(t)
            if days:
                last = self.klines.session_close(t, days[-1])
                if last:
                    return last, (self.klines.session_close(t, days[-2]) if len(days) > 1 else None)
        with self._lock:
            c = self._snap.get(t) or {}
        return c.get("spot"), c.get("prev_close")

    def _bars(self, t: str) -> tuple[list[dict], list[dict]]:
        if self.bars_fn is not None:
            b5 = self.bars_fn(t) or []
            return b5, resample(b5, 15)
        one: list[dict] = []
        if self.klines is not None:
            for d in self.klines.days(t)[-2:]:
                one += self.klines.bars(t, d)
        if one:
            b5 = resample(one, 5)
            return b5, resample(one, 15)
        b5 = self._moomoo_5m(t)
        return b5, resample(b5, 15)

    def _moomoo_5m(self, t: str) -> list[dict]:
        ctx = getattr(self.moomoo, "ctx", None)
        code = self.s.moomoo_code(t)
        if ctx is not None and code:
            try:
                end = self.now_fn().date()
                ret, df, _ = ctx.request_history_kline(code, start=(end - timedelta(days=5)).isoformat(),
                                                       end=end.isoformat(), ktype=self.moomoo.sdk.KLType.K_5M,
                                                       max_count=400)
                if ret == self.moomoo.sdk.RET_OK and len(df):
                    rows = [{"time": wall(parse_time_key(r["time_key"])), "open": float(r["open"]),
                             "high": float(r["high"]), "low": float(r["low"]), "close": float(r["close"])}
                            for r in df.to_dict("records")]
                    with self._lock:
                        self._bars5[t] = rows[-120:]
            except Exception as e:  # noqa: BLE001
                log.debug("scanner 5m %s 失败: %s", t, e)
        with self._lock:
            return list(self._bars5.get(t) or [])

    def _refresh_quotes(self) -> None:
        """扫描池一次批量 Moomoo 快照（0 units）；SPX 等无现价代码的标的跳过（用夜航社指数推送）。"""
        ctx = getattr(self.moomoo, "ctx", None)
        codes = {c: t for t in self.s.scanner_tickers() if (c := self.s.moomoo_code(t))}
        self._batch_quotes = {}
        if ctx is None or not codes:
            return
        try:
            ret, df = ctx.get_market_snapshot(list(codes))
            if ret == self.moomoo.sdk.RET_OK:
                for r in df.to_dict("records"):
                    t = codes.get(r.get("code"))
                    if t and r.get("last_price"):
                        self._batch_quotes[t] = {"spot": float(r["last_price"]), "prev_close": float(r.get("prev_close_price") or 0) or None}
        except Exception as e:  # noqa: BLE001
            log.debug("scanner 批量快照失败: %s", e)

    def _moomoo_chain(self, t: str, spot: float | None) -> list[dict]:
        """扫描池（非主图）标的的 5–14 DTE 链：到期日 → 链 → 近价 ±8% 合约快照。TTL 缓存；失败返回旧缓存。"""
        hit = self._chains.get(t)
        if hit and time.monotonic() - hit[0] < self.s.SCANNER_CHAIN_TTL_SEC:
            return hit[1]
        ctx = getattr(self.moomoo, "ctx", None)
        cands = self.s.option_code_candidates(t)
        if ctx is None or not cands or not spot:
            return hit[1] if hit else []
        sdk = self.moomoo.sdk
        today = self.now_fn().date()
        rows: list[dict] = []
        try:
            for code in cands:
                ret, exp = ctx.get_option_expiration_date(code)
                if ret == sdk.RET_OK and len(exp):
                    break
            else:
                return hit[1] if hit else []
            exps = [e for e in exp["strike_time"].astype(str) if 5 <= (datetime.fromisoformat(e[:10]).date() - today).days <= 14]
            codes: list[str] = []
            for e in exps[:2]:
                ret, ch = option_chain(ctx, sdk.RET_OK, code, e)  # 与主图共享限频（每 30 s 10 次）+ 当日缓存
                if ret == sdk.RET_OK:
                    near = ch[(ch["strike_price"] >= spot * 0.92) & (ch["strike_price"] <= spot * 1.08)]
                    codes += list(near["code"])
            for i in range(0, len(codes), 300):
                ret, snap = ctx.get_market_snapshot(codes[i:i + 300])
                if ret != sdk.RET_OK:
                    continue
                for r in snap.to_dict("records"):
                    try:
                        rows.append({"snapshot": r, "expiry": datetime.fromisoformat(str(r["strike_time"])[:10]).date(),
                                     "strike": float(r["option_strike_price"]),
                                     "right": "C" if str(r["option_type"]).upper().startswith("C") else "P",
                                     "delta": r.get("option_delta"), "bid": r.get("bid_price"), "ask": r.get("ask_price"),
                                     "volume": r.get("volume"), "oi": r.get("option_open_interest")})
                    except (KeyError, TypeError, ValueError):
                        continue
        except Exception as e:  # noqa: BLE001
            log.debug("scanner 链 %s 失败: %s", t, e)
            return hit[1] if hit else []
        self._chains[t] = (time.monotonic(), rows)
        return rows

    def _em1d(self, t: str) -> float | None:
        em = (self.analytics.em.get(t) if self.analytics is not None else None) or {}
        h = (em.get("horizons") or {}).get("today_close") or {}
        return h.get("em_1sd") if h.get("status") == "ok" else None

    def _flow_bias(self, t: str) -> float | None:
        snap = self.flow.snapshot(t) if self.flow is not None else None
        if not snap or snap.get("status") != "ok":
            rp = self.replay.get(t) if self.replay is not None else None
            snap = (rp or {}).get("flow")
        if not snap or snap.get("status") != "ok":
            return None
        return ((snap.get("hiro") or {}).get("windows_usd") or {}).get("15m")

    def _contract(self, t: str, direction: str | None, spot: float | None = None):
        if direction is None or not self.s.has_option_chain(t):
            return None
        if t not in self.s.TICKERS:  # 扫描池标的：扫描器自己拉 5–14 DTE 链
            rows = self._moomoo_chain(t, spot)
            return pick_contract(rows, direction, self.now_fn().date()) if rows else None
        ch = None
        surf = (self.analytics.surface.get(t) if self.analytics is not None else None) or {}
        if surf.get("chain") is not None:
            ch = surf["chain"]
        elif self.replay is not None and (got := self.replay.last_chain(t)) is not None:
            ch = got[0]
        if ch is None:
            return None
        rows = [{"expiry": e, "strike": float(k), "right": "C" if c else "P", "delta": float(d), "bid": float(b),
                 "ask": float(a), "volume": float(v), "oi": float(o)}
                for k, c, e, d, b, a, v, o in zip(ch.strike, ch.is_call, ch.expiry, ch.delta_vendor, ch.bid, ch.ask,
                                                  ch.volume, ch.oi)]
        return pick_contract(rows, direction, self.now_fn().date())

    # ---------------- 计算 ----------------
    def compute(self) -> dict:
        if not self._computing.acquire(blocking=False):  # 已有一轮在算：返回当前快照
            return self.snapshot()
        try:
            return self._compute()
        finally:
            self._computing.release()

    def _publish(self, cards: list[dict], todo: list[str], prev: dict | None) -> dict:
        """增量快照：已算完的卡片 + 未算完的标的（沿用上一轮卡片并标 pending，没有则骨架）。"""
        old = {c.get("symbol"): c for c in (prev or {}).get("cards") or []}
        rest = [{**old[t], "pending": True} if t in old else
                {"symbol": t, "pending": True, "status_code": "pending", "direction": None} for t in todo]
        res = {"status": "ok", "computed_at": self.now_fn().isoformat(), "live": in_session(self.now_fn()),
               "partial": bool(todo), "cards": sort_cards(cards) + rest,
               "gex_quota": {"used": self.client.units_by_bucket.get("dealer_gex", 0),
                             "cap": self.client.cap("dealer_gex"), "interval_s": self.s.SCANNER_GEX_INTERVAL_SEC},
               "dark_pool": "夜航社文档 / 接口未提供暗池数据，标签隐藏"}
        with self._lock:
            self._result = res
        if self.hub is not None:  # 本地 /ws 推送：前端收到即重取内存快照（逐只到达）
            try:
                self.hub.publish_threadsafe("scanner:ALL", {"type": "scanner", "ticker": "ALL", "partial": bool(todo),
                                                           "done": len(cards), "total": len(cards) + len(todo),
                                                           "symbol": cards[-1].get("symbol") if cards else None})
            except Exception as e:  # noqa: BLE001
                log.debug("scanner 推送失败: %s", e)
        return res

    def _compute(self) -> dict:
        cards: list[dict] = []
        with self._lock:
            prev = self._result
        tickers = self.s.scanner_tickers()
        try:
            self._refresh_quotes()
        except Exception as e:  # noqa: BLE001
            log.warning("scanner 报价批量刷新失败: %s", e)
        res = None
        for i, t in enumerate(tickers):
            try:
                spot, prev_close = self._quote(t)
                b5, b15 = self._bars(t)
                kw = dict(spot=spot, change_pct=(spot / prev_close - 1) * 100 if spot and prev_close else None,
                          levels=self._levels(t, spot), em1d=self._em1d(t), flow_bias=self._flow_bias(t),
                          bars_5m=b5, bars_15m=b15, today=self.now_fn().date())
                card = build_card(t, **kw)
                if card["direction"] is not None:
                    contract = self._contract(t, card["direction"], spot)
                    if contract is not None:
                        card = build_card(t, **kw, contract=contract)
                card["in_tickers"] = t in self.s.TICKERS
                cards.append(card)
            except Exception as e:  # noqa: BLE001
                log.warning("scanner %s 计算失败: %s", t, e)
                cards.append({"symbol": t, "status_code": "error", "detail": str(e), "direction": None})
            res = self._publish(cards, tickers[i + 1:], prev)   # 每算完 1 只就更新内存快照
        return res if res is not None else self._publish([], [], None)

    def result(self) -> dict | None:
        with self._lock:
            return self._result
