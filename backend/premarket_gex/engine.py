"""一次盘前扫描：抓取 → 计算 → 卡片 → 汇总（同步，跑在工作线程里）。

阶段（定时模式下由 service 按钟点推进；手动 / dry-run 连续跑）：
  A 09:12:00  正股快照（前收，决定 ±12% 链范围）+ 到期日（当日缓存）
  B 09:12:05  期权链，每只标的间隔 ≥ 3.1 s（与 8765 共享 opend_limit 限频）
  C 09:14:35  正股快照取盘前价（参考价）→ 期权快照（400 / 批）→ 重算 Gamma → 结构 / 卡片
"""
from __future__ import annotations

import json
import logging
import math
import statistics
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from app.engine.clock import is_trading_day

from premarket_gex import calculator as C
from premarket_gex import planner as P
from premarket_gex.fetcher import Fetcher, bar_close_at, fresh, prev_session, quote_ref, trading_days_between

log = logging.getLogger(__name__)
WATCHLIST = Path(__file__).with_name("watchlist.json")
RADAR_TOP = 5
SPX_BASIS_MIN = "15:55"   # 20:55 UTC（冬令时）= 15:55 ET


def node_gex(st) -> dict:
    """节点行权价的 GEX（美元 / 1%）：{"7200": {"net", "call", "put"}}，供 TV 配置 ZONE 描述。"""
    ks = {k for k in (st.nodes.get(x) for x in ("CALL", "PUT", "MAG", "RES", "SUP")) if k is not None}
    ks |= set(st.nodes.get("ACC") or [])
    return {f"{s.k:g}": {"net": round(s.net), "call": round(s.call_gex), "put": round(s.put_gex)} for s in st.strikes if s.k in ks}


def load_watchlist(path: Path = WATCHLIST) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["symbols"]


def chain_codes(settings, sym: str) -> list[str]:
    if sym == "SPXW":
        return list(dict.fromkeys(["US..SPXW", *settings.option_code_candidates("SPX")]))
    return settings.option_code_candidates(sym) or [f"US.{sym}"]


def quote_code(settings, sym: str) -> str | None:
    if sym == "SPXW":
        return None   # OpenD 没有 SPX 现金指数：用 SPY 换算
    return settings.moomoo_code(sym) or f"US.{sym}"


def _num(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def parse_contracts(rows: dict[str, dict], expiry: str) -> list[C.Contract]:
    out = []
    for code, r in rows.items():
        k = _num(r.get("option_strike_price"))
        typ = str(r.get("option_type") or "").upper()
        if k is None or typ[:1] not in ("C", "P"):
            continue
        iv = _num(r.get("option_implied_volatility"))
        out.append(C.Contract(code=code, strike=k, is_call=typ.startswith("C"), oi=_num(r.get("option_open_interest")) or 0.0,
                              iv=(iv or 0.0) / 100.0, bid=_num(r.get("bid_price")), ask=_num(r.get("ask_price")),
                              delta=_num(r.get("option_delta")), expiry=expiry))
    ivs = [c.iv for c in out if c.iv > 0]
    if ivs:   # IV 缺失的合约用同链 IV 中位数补，避免 Gamma 被当 0
        med = statistics.median(ivs)
        for c in out:
            if c.iv <= 0:
                c.iv = med
    return out


def plan_day(now: datetime) -> date:
    d = now.date()
    if is_trading_day(d) and now.hour < 16:
        return d
    d += timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


class Scan:
    """一次扫描的状态，分阶段推进。"""

    def __init__(self, fetcher: Fetcher, settings, *, bars_fn=None, watchlist: list[dict] | None = None,
                 expiry_cache: dict | None = None):
        self.f, self.s, self.bars_fn = fetcher, settings, bars_fn
        self.wl = watchlist or load_watchlist()
        self.expiry_cache = expiry_cache if expiry_cache is not None else {}
        self.now = fetcher.now_fn()
        self.today = plan_day(self.now)   # 规划日：收盘后 / 非交易日跑 → 下一交易日（到期日、基差都按它算）
        self.items: dict[str, dict] = {w["symbol"]: {"symbol": w["symbol"], "kind": w["kind"], "date": self.today.isoformat()}
                                       for w in self.wl}
        self.codes: dict[str, list[str]] = {}
        self.stage_times: dict[str, str] = {}
        self.basis: dict | None = None

    def _mark(self, name: str):
        self.stage_times[name] = self.f.now_fn().strftime("%H:%M:%S")

    # ---------- A：前收 + 到期日 ----------
    def stage_a(self):
        self._mark("A")
        qc = {w["symbol"]: c for w in self.wl if (c := quote_code(self.s, w["symbol"]))}
        if "SPY" not in qc:
            qc["SPY"] = "US.SPY"
        self.q0 = self.f.underlyings(qc)
        key = self.today.isoformat()
        cache = self.expiry_cache.setdefault(key, {})
        for w in self.wl:
            sym = w["symbol"]
            if sym not in cache:
                hit = self.f.expiry(sym, w["kind"], chain_codes(self.s, sym), self.today)
                if hit:
                    cache[sym] = (hit[0], hit[1].isoformat())
            if sym in cache:
                code, e = cache[sym]
                self.items[sym].update(chain_code=code, expiry=e,
                                       dte=(date.fromisoformat(e) - self.today).days,
                                       trading_days=trading_days_between(self.today, date.fromisoformat(e)))
            else:
                self.items[sym]["error"] = self.f.errors.get(sym, "没有到期日")

    def _ref0(self, sym: str) -> float | None:
        if sym == "SPXW":
            b = self.spx_basis()
            spy = (self.q0.get("SPY") or {})
            ref = spy.get("last") or spy.get("prev_close")
            return None if not b or not ref else ref * 10 + b["basis"]
        q = self.q0.get(sym) or {}
        return q.get("prev_close") or q.get("last")

    # ---------- B：期权链 ----------
    def stage_b(self):
        self._mark("B")
        for w in self.wl:
            it = self.items[w["symbol"]]
            if "expiry" not in it:
                continue
            ref = self._ref0(w["symbol"])
            if not ref:
                it["error"] = "没有前收价"
                continue
            codes = self.f.chain(w["symbol"], it["chain_code"], date.fromisoformat(it["expiry"]), ref,
                                 only="SPXW" if w["symbol"] == "SPXW" else None)
            if not codes and w["symbol"] == "SPXW":
                codes = self.f.chain("SPXW", it["chain_code"], date.fromisoformat(it["expiry"]), ref)
            self.codes[w["symbol"]] = codes
            if not codes:
                it["error"] = self.f.errors.get(w["symbol"], "期权链为空")

    # ---------- SPX 基差 ----------
    def spx_basis(self) -> dict | None:
        if self.basis is not None or self.bars_fn is None:
            return self.basis
        d = prev_session(self.today)
        spx = bar_close_at(self.bars_fn, "SPX", d.isoformat(), SPX_BASIS_MIN)
        spy = bar_close_at(self.bars_fn, "SPY", d.isoformat(), SPX_BASIS_MIN)
        if spx and spy:
            self.basis = {"basis": spx - spy * 10, "spx_close": spx, "spy_close": spy, "day": d.isoformat(), "at": SPX_BASIS_MIN}
        return self.basis

    # ---------- C：参考价 + 期权快照 + 计算 ----------
    def stage_c(self) -> dict:
        self._mark("C")
        now = self.f.now_fn()
        qc = {w["symbol"]: c for w in self.wl if (c := quote_code(self.s, w["symbol"]))}
        qc.setdefault("SPY", "US.SPY")
        q = self.f.underlyings(qc)
        refs: dict[str, tuple[float | None, str, float | None]] = {}
        for w in self.wl:
            sym = w["symbol"]
            if sym == "SPXW":
                refs[sym] = self._spxw_ref(q.get("SPY"), now)
            else:
                v, src = quote_ref(q.get(sym), now)
                refs[sym] = (v, src, (q.get(sym) or {}).get("prev_close"))
        all_codes = [c for cs in self.codes.values() for c in cs]
        snaps = self.f.option_snapshots(all_codes)
        for w in self.wl:
            sym = w["symbol"]
            it = self.items[sym]
            spot, src, pc = refs[sym]
            it.update(spot=_num(spot), quote_source=src, prev_close=_num(pc))
            codes = self.codes.get(sym) or []
            if not codes or not spot:
                it.setdefault("error", "没有参考价" if not spot else "期权链为空")
                continue
            cs = parse_contracts({c: snaps[c] for c in codes if c in snaps}, it["expiry"])
            self.build_item(it, cs)
        self.finalize()
        self._mark("done")
        return self.result()

    def _spxw_ref(self, spy: dict | None, now: datetime):
        b = self.spx_basis()
        pc = b["spx_close"] if b else None
        if not b or not spy:
            return pc, "FALLBACK", pc
        v, src = quote_ref(spy, now)
        if src == "PRE" and not fresh(spy, now):
            src = "FALLBACK"
        if src == "FALLBACK" or v is None:
            return pc, "FALLBACK", pc
        return v * 10 + b["basis"], src, pc

    def build_item(self, it: dict, cs: list[C.Contract]):
        """第一遍：只算结构（卡片要等全池雷达排名后在 finalize 里生成）。"""
        it["n_contracts"] = len(cs)
        st = C.analyze(cs, it["spot"], it.get("trading_days") or 0)
        if st is None or not st.nodes:
            it.setdefault("error", "合约不足，无法计算结构")
            return
        self._pending = getattr(self, "_pending", [])
        self._pending.append((it, st, cs))

    def finalize(self):
        """飞升 / 下坠雷达按得分全池各取 Top 5（同分按观察池顺序），其余不计入；A+ 须在 Top 5 内。"""
        pend = getattr(self, "_pending", [])
        raw = [P.radar(st, it["quote_source"]) for it, st, _ in pend]
        keep = {}
        for side in ("rocket", "drop"):
            ranked = sorted((i for i, r in enumerate(raw) if r[side]), key=lambda i: -raw[i][side]["score"])
            keep[side] = set(ranked[:RADAR_TOP])
        for i, (it, st, cs) in enumerate(pend):
            self._card(it, st, cs, {"rocket": i in keep["rocket"], "drop": i in keep["drop"]})
        self._pending = []

    def _card(self, it: dict, st, cs, allowed: dict):
        card = P.plan_card(st, it["quote_source"], allowed)
        T = C.year_frac(it.get("trading_days") or 0)
        con = P.pick_contract(cs, card["direction"], st.spot, T)
        lo, hi = st.spot - 15 * st.step, st.spot + 15 * st.step
        it.update(step=st.step, nodes=st.nodes, flags=st.flags, regime=st.regime, vol=st.vol, walls=st.walls,
                  distances={k: (None if v is None else round(v, 2)) for k, v in P.distances(st).items()},
                  card=card, opportunities=P.opportunities(st), contract=con,
                  contract_label=P.contract_label(it["symbol"], con), watch_low=P.watch_low(st),
                  branches=P.open_branches(st, card), node_gex=node_gex(st),
                  profile=[{"k": s.k, "net": round(s.net), "call": round(s.call_gex), "put": round(s.put_gex)}
                           for s in st.strikes if lo <= s.k <= hi])

    def result(self) -> dict:
        items = [self.items[w["symbol"]] for w in self.wl]
        return {"date": self.today.isoformat(), "generated_at": self.f.now_fn().isoformat(timespec="seconds"),
                "stage_times": self.stage_times, "calls": dict(self.f.calls), "errors": dict(self.f.errors),
                "spx_basis": self.basis, "items": items, "summary": summarize(items)}


def summarize(items: list[dict]) -> dict:
    ok = [i for i in items if i.get("card")]
    reg = {k: sum(1 for i in ok if (i.get("regime") or {}).get("label") == k) for k in ("POSITIVE", "MIXED", "NEGATIVE")}
    radar_up = [i for i in ok if i["card"]["radar"].get("rocket")]
    radar_dn = [i for i in ok if i["card"]["radar"].get("drop")]
    near = [{"symbol": i["symbol"], "wall": "CW" if i["walls"]["near_cw"] else "PW",
             "in_zone": bool(i["walls"]["in_zone_cw"] or i["walls"]["in_zone_pw"]),
             "dist": i["distances"]["d_up"] if i["walls"]["near_cw"] else i["distances"]["d_dn"]}
            for i in ok if i["walls"]["near_cw"] or i["walls"]["near_pw"]]
    moves = sorted((i for i in ok if (i.get("vol") or {}).get("move_pct")), key=lambda i: -i["vol"]["move_pct"])[:10]

    def pick(rows, key, n=3):
        return [r["symbol"] for r in sorted(rows, key=key)[:n]]
    longs = [i for i in ok if i["card"]["direction"] == "LONG" and not i["card"]["narrow_magnet"]]
    shorts = [i for i in ok if i["card"]["direction"] == "SHORT" and not i["card"]["narrow_magnet"]]
    gscore = {"A+": 0, "A": 1, "B": 2, "C": 3, None: 4}

    def rank(i, side):
        r = (i["card"]["radar"].get(side) or {}).get("score") or 0
        return (gscore.get(i["card"]["grade"], 4), -r, -(i["card"].get("rr_t2") or 0))
    mags = [i for i in ok if i["card"]["narrow_magnet"] or i["card"]["is_range_dominant"]]
    return {"total": len(items), "ok": len(ok), "failed": [i["symbol"] for i in items if not i.get("card")],
            "fallback": [i["symbol"] for i in items if i.get("quote_source") == "FALLBACK"],
            "regime": reg, "rocket": [i["symbol"] for i in radar_up], "drop": [i["symbol"] for i in radar_dn],
            "near_walls": near, "move_top": [{"symbol": i["symbol"], "move_pct": i["vol"]["move_pct"], "tier": i["vol"]["tier"]}
                                             for i in moves],
            "top_long": pick(longs, lambda i: rank(i, "rocket")), "top_short": pick(shorts, lambda i: rank(i, "drop")),
            "top_magnet": pick(mags, lambda i: -(i["card"]["bias"]["range"]))}


def run_once(fetcher: Fetcher, settings, *, bars_fn=None, watchlist=None, expiry_cache=None, waits=None) -> dict:
    """连续跑三个阶段。waits = {"C": datetime}：定时模式下阶段 C 之前等到该钟点。"""
    t0 = time.monotonic()
    sc = Scan(fetcher, settings, bars_fn=bars_fn, watchlist=watchlist, expiry_cache=expiry_cache)
    sc.stage_a()
    sc.stage_b()
    if waits and waits.get("C"):
        delay = (waits["C"] - fetcher.now_fn()).total_seconds()
        if delay > 0:
            fetcher.sleep(delay)
    out = sc.stage_c()
    out["elapsed_s"] = round(time.monotonic() - t0, 1)
    return out
