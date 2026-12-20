"""模块 5（5.1–5.4）离线分钟级复盘 —— 严格只读、不联网。

数据来源（全部本地、只读）：
  - data/klines/chart-prices.sqlite   1m K 线（mode=ro）
  - data/db/ignition.db               flow_live 逐笔期权流、signal_iv（ATM IV 历史）、tod_bucket（分时段基线）
  - data/cache/replay/{day}/{T}.json  由 flow_live 经同一引擎算出的 HIRO / Tide 累计序列（只读文件）
  - data/archive/raw/{day}/{T}/heatmap_live/*.json.gz  供应商 GEX 底图（点位代理：当日没有 dealer / chain 点位帧）
不写任何库、不起 SqliteStore 写线程、不读 .env、不碰夜航社。

两种门控：
  spec     默认规格：TOD 基线必须满 20 日、5.3 CHEX P80 满 20 日、鲸鱼 Z 必须有历史 → 与线上完全同口径
  relaxed  临时放宽：只用已有的前几日，按 ±2 个 5 分钟桶汇集样本（≥3 个即可）；鲸鱼 Z 用当日已完成桶自参照

用法：python scripts/replay_module5_offline.py [--day 2026-12-15] [--tickers SPX,SPY,QQQ] [--out report.md]
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import re
import sqlite3
import sys
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.engine import baseline as bl          # noqa: E402
from app.engine import realized as rv          # noqa: E402
from app.engine import signal_inputs as si     # noqa: E402
from app.engine import signals as sg           # noqa: E402
from app.engine.sweep_proxy import sweep_proxy_fills, _bs_delta  # noqa: E402,F401
from app.engine.clock import tau_years         # noqa: E402
from app.engine.heatmap_profile import profile_from_data  # noqa: E402
from app.timeutil import ET, wall, wall_to_utc       # noqa: E402

DATA = ROOT / "data"
PERIODS = [(0, 30, "09:30-10:00"), (30, 150, "10:00-12:00"), (150, 270, "12:00-14:00"),
           (270, 330, "14:00-15:00"), (330, 390, "15:00-16:00")]
CANCEL_Z = 2.0      # 5.1 盘口 Z 门槛（对应 .env SIG51_CANCEL_Z_MIN；回测脚本 --cancel-z 可改）
HIRO_Z = 2.5        # 5.1 HIRO Z 门槛（规格 2.5；仅预览脚本放宽）
FORCE_GAMMA = False  # 仅预览：忽略「Gamma 结构 / 净 GEX」闸门（回放里这些位是供应商热力图近似，不是真实 dealer 链）
CHEX_PCT = 80.0     # 5.3 CHEX 分位（对应 SIG53_CHEX_PCT；--chex-pct 可改）
LABELS = ["运行", "降级", "挂起", "样本不足", "无数据"]


def ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=60)
    con.execute("PRAGMA query_only=ON")
    return con


def hhmm(wall: int) -> str:
    return datetime.fromtimestamp(wall, timezone.utc).strftime("%H:%M")


# ------------------------------------------------------------------ 载入
def load_bars(con, t: str, day: str) -> list[dict]:
    out = []
    for ts, p in con.execute("SELECT ts,payload FROM prices WHERE symbol=? AND day=? ORDER BY ts", (t, day)):
        b = json.loads(p)
        b["time"] = ts
        out.append(b)
    return out


def prior_days(con, t: str, day: str, n: int = 25) -> list[str]:
    return [r[0] for r in con.execute(
        "SELECT DISTINCT day FROM prices WHERE symbol=? AND day<? ORDER BY day DESC LIMIT ?", (t, day, n))][::-1]


def load_flow(day: str, t: str) -> list[dict]:
    p = DATA / "cache" / "replay" / day / f"{t}.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    return (d.get("flow") or {}).get("series") or []


def load_levels(day: str, t: str) -> list[tuple[int, dict, float | None]]:
    """[(挂钟秒, 剖面, spot)]，按时间升序。"""
    out = []
    base = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())
    for f in sorted((DATA / "archive" / "raw" / day / t / "heatmap_live").glob("*.json*")):
        m = re.match(r"(\d{2})(\d{2})(\d{2})", f.name)
        if not m:
            continue
        raw = f.read_bytes()
        doc = json.loads(gzip.decompress(raw) if f.suffix == ".gz" else raw)
        body = doc.get("body", doc)
        data = body.get("data", body)
        prof = profile_from_data(data)
        if prof:
            out.append((base + int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]), prof, data.get("spot_usd")))
    return out


def derive_levels(prof: dict, spot: float) -> dict:
    """供应商剖面 → 点位代理（无 dealer / chain 帧时的回退，标明是代理口径）。"""
    k = np.array(prof["strike"], float)
    g = np.array(prof["gex_usd_1pct"], float)
    z0 = prof.get("gex_0dte_usd")
    cum = np.cumsum(g)
    flip = None
    cross = np.flatnonzero(np.sign(cum[:-1]) * np.sign(cum[1:]) < 0)
    if len(cross):
        flip = float(k[cross[np.argmin(np.abs(k[cross] - spot))]])
    near = np.abs(k / spot - 1) <= 0.01
    out = {"total_net_gex": float(g.sum()), "call_wall": float(k[int(np.argmax(g))]), "put_wall": float(k[int(np.argmin(g))]),
           "vol_trigger": flip, "local_gex": float(g[near].sum()) if near.any() else None, "k": k, "g": g}
    if z0 and any(v is not None for v in z0):
        z = np.array([0.0 if v is None else v for v in z0], float)
        out["call_wall_0dte"] = float(k[int(np.argmax(z))])
        out["g0"] = z
    return out


def load_tod(con, t: str, day: str) -> tuple[dict, dict]:
    """(prior[metric][bucket]=[各前日值…], today[metric][bucket]=值)"""
    prior: dict = defaultdict(lambda: defaultdict(list))
    today: dict = defaultdict(dict)
    for d, m, b, v in con.execute("SELECT day,metric,bucket,value FROM tod_bucket WHERE ticker=? ORDER BY day", (t,)):
        if v is None:
            continue
        if d == day:
            today[m][b] = v
        elif d < day:
            prior[m][b].append(v)
    return prior, today


def load_vex(con, t: str, day: str) -> tuple[list[int], list[float]]:
    """线上每次链刷新写入的本地 BS VEX$,1vol 历史（vex_history）；旧库没有该表或当日无记录 → 空。"""
    try:
        rows = con.execute("SELECT ts, vex_1vol_usd FROM vex_history WHERE ticker=? AND day=? ORDER BY ts", (t, day)).fetchall()
    except sqlite3.Error:
        return [], []
    return [int(r[0]) for r in rows], [float(r[1]) for r in rows]


def load_iv(con, t: str, day: str) -> list[dict]:
    return [dict(ts=r[0], source=r[1], atm_0dte=r[2], atm_ref=r[3], atm_ref_label=r[4]) for r in con.execute(
        "SELECT ts,source,atm_0dte,atm_ref,atm_ref_label FROM signal_iv WHERE ticker=? AND day=? ORDER BY ts", (t, day))]


# ------------------------------------------------------------------ 逐笔期权流扫描（OI + 扫单代理）
def scan_flow(con, day: str, t: str) -> dict:
    """单遍扫描 flow_live：0DTE 逐合约 OI（5.3 Pin 的 r_top3_oi）+ has_sweep 行 → 扫单 fills 代理。"""
    oi: dict[str, float] = {}
    fills, n_rows, n_sweep = [], 0, 0
    cur = con.execute("SELECT payload FROM flow_live WHERE session_date=? AND ticker=? ORDER BY rowid", (day, t))
    while True:
        rows = cur.fetchmany(20000)
        if not rows:
            break
        for (s,) in rows:
            n_rows += 1
            sweep = '"has_sweep": true' in s
            zero = f'"expiration": "{day}"' in s
            if not (sweep or zero):
                continue
            r = json.loads(s)
            if r.get("asset_class") not in (None, "option"):
                continue
            if zero and r.get("open_interest") is not None:
                oi[r["contract_symbol"]] = float(r["open_interest"])
            if sweep:
                n_sweep += 1
                fills.append(r)
    return {"oi": oi, "sweeps": fills, "rows": n_rows, "n_sweep_rows": n_sweep}


# ------------------------------------------------------------------ 主回放
class Rec:
    def __init__(self):
        self.status = defaultdict(Counter)      # (detector, period) → Counter(label)
        self.missing = defaultdict(Counter)     # detector → Counter(字段)
        self.events: list[dict] = []
        self._active: dict = {}
        self.funnel = defaultdict(Counter)      # 检测器 → 各条件满足的分钟数（诊断为什么没触发）

    def add(self, det: str, mod: int, r: dict):
        st = r.get("status")
        if st == "suspended":
            lab = "挂起"
        elif st == "insufficient_sample":
            lab = "样本不足"
        elif st == "unavailable":
            lab = "无数据"
        else:
            lab = "降级" if r.get("degraded") else "运行"
        for a, b, name in PERIODS:
            if a <= mod < b:
                self.status[det, name][lab] += 1
        for k in (r.get("degraded") or []) + (r.get("missing") or []):
            self.missing[det][k] += 1
        for s in r.get("signals") or ([r["signal"]] if r.get("signal") else []):
            key = (det, s["signal"], s.get("p2"), s.get("cluster_id"))
            last = self._active.get(key)
            if last is not None and mod - last[0] <= 1:          # 同一信号连续分钟只算一次，累计持续分钟
                last[1]["minutes"] += 1
                self._active[key] = (mod, last[1])
                continue
            ev = {"key": key, "mod": mod, "det": det, "sig": s, "minutes": 1}
            self._active[key] = (mod, ev)
            self.events.append(ev)


def tod_z(v, hist_by_bucket, b, mode, log, sparse=False):
    if mode == "prov":      # 线上现行：同桶、满 2 天即用临时基线（TOD_MIN_SAMPLES=2）
        same = hist_by_bucket.get(b) or []
        if sparse and len(same) < 2:      # 与线上 _hist_for 一致：链口径稀疏指标并入相邻 ±1 桶
            same = [x for bb in (b - 1, b, b + 1) for x in hist_by_bucket.get(bb, [])]
        return bl.tod_z(v, same, log_transform=log, min_samples=2)
    if mode == "spec":
        return bl.tod_z(v, hist_by_bucket.get(b), log_transform=log)
    pooled = [x for bb in range(max(0, b - 2), b + 3) for x in hist_by_bucket.get(bb, [])]
    return bl.tod_z(v, pooled, log_transform=log, w=max(len(pooled), 1), min_samples=3)


def completed_spot_lookup(bars):
    prices = {bar["time"]: bar["close"] for bar in bars if bar.get("close")}
    times = sorted(prices)

    def spot_at(ts):
        cutoff = wall(ts) // 60 * 60
        i = bisect_right(times, cutoff) - 1
        return prices[times[i]] if i >= 0 else None

    return spot_at


def completed_dollar_average(buckets, minute_end):
    completed = (minute_end % 86400 - bl.RTH_OPEN_SOD) // 300
    values = [value for bucket, value in buckets.items() if bucket < completed]
    return float(np.mean(values)) if values else None


def replay_ticker(con_k, con_db, day: str, t: str, spy_dollar: dict[int, float], flow_scan: dict | None,
                  modes: tuple = ("spec", "relaxed")) -> dict:
    bars = load_bars(con_k, t, day)
    rth = rv.rth_bars(bars)
    pdays = prior_days(con_k, t, day)
    prev_bars = [rv.rth_bars(load_bars(con_k, t, d)) for d in pdays]
    prev_bars = [b for b in prev_bars if b]
    prev_close = prev_bars[-1][-1]["close"] if prev_bars else None
    noise = bl.noise_area(rth, prev_bars, prev_close)
    curve = {c["sod"]: c for c in noise.get("curve", [])}
    curve_prov = {c["sod"]: c for c in bl.noise_area(rth, prev_bars, prev_close, min_days=2).get("curve", [])}
    series = load_flow(day, t)
    times = [s["time"] for s in series]
    levels = load_levels(day, t)
    prior, today = load_tod(con_db, t, day)
    ivh = load_iv(con_db, t, day)
    vex_ts, vex_val = load_vex(con_db, t, day)
    day_d = date.fromisoformat(day)
    oi = (flow_scan or {}).get("oi") or {}
    top3 = sum(sorted(oi.values(), reverse=True)[:3]) / sum(oi.values()) if oi and sum(oi.values()) else None

    def cum(key, tt):
        i = bisect_right(times, tt)
        return key(series[i - 1]) if i else 0.0

    hiro_f = lambda s: s["hiro_usd"]                                  # noqa: E731
    hiro0_f = lambda s: s["hiro_0dte_usd"]                            # noqa: E731
    tide_f = lambda s: s["ncp_otm"] - s["npp_otm"]                    # noqa: E731
    # 正股 5m 成交量基线（真实可得：K 线有 20+ 日成交量）
    vol_today = bl.bucket_values(rth, lambda b: b.get("volume")) if t != "SPX" else {}
    vol_hist: dict[int, list] = defaultdict(list)
    if t != "SPX":
        for d in prev_bars[-bl.W_DAYS:]:
            for k, v in bl.bucket_values(d, lambda b: b.get("volume")).items():
                vol_hist[k].append(v)
    dollar = bl.bucket_values(rth, lambda b: None if b.get("volume") is None else b["close"] * b["volume"])
    out = {}
    for mode in modes:
        rec = Rec()
        cv = curve_prov if mode == "prov" else curve
        cooldown: dict = {}
        for i in range(12, len(rth)):
            bar = rth[i]
            now_t = bar["time"]
            mod = bl.minute_of_day(now_t % 86400)
            if not 0 <= mod < 390:
                continue
            b = bl.bucket_of(mod)
            now_dt = datetime.fromtimestamp(wall_to_utc(now_t), ET)
            upto = rth[: i + 1]
            spot = bar["close"]
            vw = rv.vwap(upto, time_weighted_fallback=True)
            lv_raw = next(((p, s) for ts, p, s in reversed(levels) if ts <= now_t), None)
            lv = derive_levels(lv_raw[0], spot) if lv_raw else {}
            locked = bl.quarantine(mod)
            noise_now = cv.get((9 * 3600 + 30 * 60) + (mod + 1) * 60)
            if noise_now is None and cv:
                near = min(cv.values(), key=lambda c: abs(c["sod"] - ((9 * 3600 + 30 * 60) + (mod + 1) * 60)))
                noise_now = near if abs(near["sod"] - ((9 * 3600 + 30 * 60) + (mod + 1) * 60)) <= 180 else None
            h0 = cum(hiro0_f, now_t) - cum(hiro0_f, now_t - 300) if series else None
            h5 = cum(hiro_f, now_t) - cum(hiro_f, now_t - 300) if series else None
            tide5 = cum(tide_f, now_t) - cum(tide_f, now_t - 300) if series else None
            z_h = tod_z(h0, prior["hiro_0dte_5m"], b, mode, False)
            z_c = tod_z(today["liq_otm_call"].get(b), prior["liq_otm_call"], b, mode, True, True)
            z_p = tod_z(today["liq_otm_put"].get(b), prior["liq_otm_put"], b, mode, True, True)
            # ---- 5.1
            s51 = {"spot": spot, "upper_noise": noise_now and noise_now["upper"], "lower_noise": noise_now and noise_now["lower"],
                   "vwap": vw.get("vwap"), "tide_5m_diff": tide5, "local_gex": lv.get("local_gex"),
                   "call_wall_0dte": lv.get("call_wall_0dte"), "local_spex": None, "spex_p85": None,
                   "vol_trigger": lv.get("vol_trigger"), "total_net_gex": lv.get("total_net_gex")}
            if FORCE_GAMMA:   # 预览用：令上行结构 local_gex<0、下行结构 spot<VT 且净 GEX<0 恒成立
                s51 = {**s51, "local_gex": -1.0, "vol_trigger": spot + 1.0, "total_net_gex": -1.0}
            r51 = sg.detect_0dte_gamma_squeeze(s51, z_h, z_c, z_p, mod, cancel_z_min=CANCEL_Z, hiro_z_min=HIRO_Z)
            if 10 <= mod < 380 and s51["vwap"]:
                f, up = rec.funnel["5.1"], spot >= s51["vwap"]
                zh, zb = z_h.get("z"), (z_c if up else z_p).get("z")
                f["评估分钟"] += 1
                f["z_hiro 可算"] += zh is not None
                f["HIRO Z 达标(≥2.5 同向)"] += zh is not None and ((up and zh >= 2.5) or (not up and zh <= -2.5))
                f["Tide 5m 同向"] += tide5 is not None and ((up and tide5 > 0) or (not up and tide5 < 0))
                f["价格突破噪音带"] += bool(noise_now) and ((up and spot > s51["upper_noise"]) or (not up and spot < s51["lower_noise"]))
                f["盘口 Z 可算"] += zb is not None
                f["盘口 Z 最大值×100"] = max(f["盘口 Z 最大值×100"], int(round(zb * 100))) if zb is not None else f["盘口 Z 最大值×100"]
                f[f"盘口 Z≥{CANCEL_Z:g}"] += zb is not None and zb >= CANCEL_Z
                f["Gamma 结构满足"] += (up and (s51["local_gex"] or 0) < 0) or (not up and s51["vol_trigger"] is not None
                                       and spot < s51["vol_trigger"] and (s51["total_net_gex"] or 0) < 0)
            if r51.get("signal"):
                key = r51["signal"]["direction"]
                if locked or now_t - cooldown.get(key, -1e18) < sg.COOLDOWN_MIN * 60:
                    r51 = {**r51, "signal": None}
                else:
                    cooldown[key] = now_t
                    r51["signal"]["provisional_baseline"] = z_h.get("samples") if z_h.get("provisional") else None
            rec.add("5.1 γ挤压", mod, r51)
            # ---- 5.2
            hp, lp = sg.find_pivots(upto, lambda tt: cum(hiro_f, tt), lambda tt: cum(tide_f, tt)) if series else ([], [])
            ok_p = lambda ps: ps and ps[-1].min_idx == len(upto) - 3          # noqa: E731
            hp, lp = (ps if ok_p(ps) else [] for ps in (hp, lp))
            vz = None
            if hp or lp:
                pv = rv.vwap(upto[:-2], time_weighted_fallback=True)
                if pv.get("std"):
                    vz = ((hp or lp)[-1].price - pv["vwap"]) / pv["std"]
            last60 = [s["hiro_usd"] for s in series if now_t - 3600 < s["time"] <= now_t]
            fb = defaultdict(float)
            prevc = 0.0
            for s in series:
                if s["time"] > now_t:
                    break
                bb = bl.bucket_of(bl.minute_of_day(s["time"] % 86400)) if s["time"] % 86400 > bl.RTH_OPEN_SOD else -1
                if bb >= 0:
                    fb[bb] = s["hiro_usd"]
            incs = [abs(fb[k] - (fb[k - 1] if k - 1 in fb else 0.0)) for k in sorted(fb) if k < b]
            vb = b
            zvol = ({"status": "unavailable", "z": None} if t == "SPX" else tod_z(vol_today.get(vb), vol_hist, vb, "spec", True))
            s52 = {"total_net_gex": lv.get("total_net_gex"), "spot": spot, "vol_trigger": lv.get("vol_trigger"),
                   "call_wall": lv.get("call_wall"), "put_wall": lv.get("put_wall"), "vwap_z": vz,
                   "hiro_std_60m": float(np.std(last60)) if len(last60) >= 2 else None, "hiro_5m": h5,
                   "mean_abs_hiro_5m": float(np.mean(incs)) if incs else None,
                   "suppress_top": zvol.get("status") == "ok" and zvol["z"] > 3.0}
            r52 = sg.detect_hiro_wall_divergence(hp, lp, s52)
            f = rec.funnel["5.2"]
            f["评估分钟"] += 1
            f["出现有效摆动点(2 个以上)"] += bool(len(hp) >= 2 or len(lp) >= 2)
            f["Gamma 闸门开(净GEX>0 且 现价≥VT)"] += bool(s52["total_net_gex"] is not None and s52["vol_trigger"] is not None
                                                      and s52["total_net_gex"] > 0 and spot >= s52["vol_trigger"])
            for ps, wall, sgn in ((hp, "call_wall", 1), (lp, "put_wall", -1)):
                if len(ps) >= 2 and s52.get(wall):
                    f["摆动点距墙≤0.25%"] += abs(ps[-1].price - s52[wall]) / spot <= 0.0025
                    f["|VWAP Z|≥2 同向"] += vz is not None and sgn * vz >= 2.0
            rec.add("5.2 HIRO背离", mod, r52)
            # ---- 5.3
            hist_c = prior["chex_15m"]
            if mode in ("spec", "prov"):
                ch = hist_c.get(b) or []
                if mode == "prov" and len(ch) < bl.MIN_DAYS_FLOOR:
                    ch = [x for bb in (b - 1, b, b + 1) for x in hist_c.get(bb, [])]
                p80 = float(np.percentile(ch[-bl.W_DAYS:], CHEX_PCT)) if len(ch) >= (bl.W_DAYS if mode == "spec" else bl.MIN_DAYS_FLOOR) else None
            else:
                ch = [x for bb in range(max(0, b - 2), b + 3) for x in hist_c.get(bb, [])]
                p80 = float(np.percentile(ch, CHEX_PCT)) if len(ch) >= 3 else None
            iv_now, iv_30, _ = si.iv_pair(ivh, now_dt, "atm_0dte", 1800, 360)
            s53 = {"has_pm_catalyst": False, "chex_15m_usd": today["chex_15m"].get(b), "chex_p80": p80,
                   "total_net_gex": 1.0 if FORCE_GAMMA else lv.get("total_net_gex"),
                   "iv_30m_diff": (iv_now - iv_30) if iv_now is not None and iv_30 is not None else None,
                   "spot": spot, "vwap": vw.get("vwap"), "charm_zero_strike": None, "max_pain": None,
                   "k_pin": None, "k_pin_gex": None, "pin_score": None}
            if lv.get("g0") is not None and top3 is not None and iv_now and 300 <= mod <= 380:
                em1 = spot * iv_now * math.sqrt(tau_years(day_d, now_dt))
                k, g0 = lv["k"], lv["g0"]
                cand = (np.abs(k - spot) <= em1) & (g0 > 0)
                if cand.any():
                    j = int(np.flatnonzero(cand)[np.argmax(g0[cand])])
                    s53.update(k_pin=float(k[j]), k_pin_gex=float(g0[j]), pin_score=sg.pin_score(top3, spot, float(k[j]), em1, mod)["score"])
            r53 = sg.detect_charm_bid_and_eod_pin(s53, mod)
            if 240 <= mod <= 360:
                f = rec.funnel["5.3"]
                f["评估分钟(13:30-16:00)"] += 1
                c = s53["chex_15m_usd"]
                f["CHEX 有值"] += c is not None
                f["CHEX>0"] += c is not None and c > 0
                f["P 门槛可算"] += p80 is not None
                f[f"CHEX>0 且 ≥P{CHEX_PCT:g}"] += c is not None and p80 is not None and c > 0 and c >= p80
                f["净GEX≥0"] += (s53["total_net_gex"] or -1) >= 0
                f["IV 30m 不升"] += s53["iv_30m_diff"] is not None and s53["iv_30m_diff"] <= 0
                f["现价≥VWAP"] += bool(s53["vwap"]) and spot >= s53["vwap"]
            rec.add("5.3 Charm钉住", mod, r53)
            # ---- 5.4 Vanna（vex_1vol_usd 无本地来源）
            ref_now, ref_15, _ = si.iv_pair(ivh, now_dt, "atm_ref", 900, 360)
            avg_dv = completed_dollar_average(dollar, now_t)
            if avg_dv is None and t == "SPX":
                avg_dv = completed_dollar_average(spy_dollar, now_t)
            vex_at = lambda ts_: (vex_val[bisect_right(vex_ts, ts_) - 1]                       # noqa: E731
                                  if vex_ts and bisect_right(vex_ts, ts_) and ts_ - vex_ts[bisect_right(vex_ts, ts_) - 1] <= 900 else None)
            s54 = {"iv_15m_diff_pts": round((ref_now - ref_15) * 100, 10) if ref_now and ref_15 else None,
                   "vex_1vol_usd": vex_at(now_dt.timestamp()), "avg_5m_stock_dollar_vol": avg_dv, "spot": spot, "vwap": vw.get("vwap")}
            rec.add("5.4 Vanna压降", mod, sg.detect_vanna_crush(s54))
        out[mode] = rec
    return out


def replay_whales(day: str, t: str, scan: dict, spot_at=None) -> dict:
    """鲸鱼扫单：线上管线 vs 本地代理。"""
    fills, lacking = sweep_proxy_fills(scan["sweeps"], spot_at)
    base = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())
    parents, errors = [], Counter()
    good = []
    for f in fills:
        try:
            sg.cluster_sweeps([f], f["ts_ms"] + 10_000)
            good.append(f)
        except ValueError as e:
            errors[str(e)] += 1
    parents = sg.cluster_sweeps(good, int(datetime.fromisoformat(day + "T23:59:59+00:00").timestamp() * 1000))
    res = {"rows": scan["rows"], "sweep_rows": scan["n_sweep_rows"], "fills": len(good), "clusters": len(parents),
           "lacking": lacking, "errors": errors, "detect": {"spec": Counter(), "relaxed": Counter()}, "signals": {"spec": [], "relaxed": []},
           "dte_hist": Counter(), "missing": Counter(), "funnel": Counter()}
    et0 = datetime.fromisoformat(day + "T00:00:00").replace(tzinfo=ET)
    # 5m 桶权利金（按 call/put）：relaxed 用「当日已完成桶」自参照
    def mod_of(ts_ms):
        dt = datetime.fromtimestamp(ts_ms / 1000, ET)
        return int((dt - dt.replace(hour=9, minute=30, second=0, microsecond=0)).total_seconds() // 60)
    bucket_prem: dict = defaultdict(float)
    for c in parents:
        bucket_prem[c["is_call"], bl.bucket_of(max(mod_of(c["ts_ms"]), 0))] += c["premium"]
    for c in parents:
        m = mod_of(c["ts_ms"])
        b = bl.bucket_of(max(m, 0))
        res["dte_hist"]["0-4" if (c.get("dte") or 0) < 5 else "5-60" if (c.get("dte") or 0) <= 60 else ">60"] += 1
        for mode in ("spec", "relaxed"):
            if mode == "spec":
                zp = {"status": "unavailable", "z": None}          # 没有任何历史扫单权利金基线可用
            else:
                prev = [v for (side, bb), v in bucket_prem.items() if side == c["is_call"] and bb < b]
                zp = bl.tod_z(bucket_prem[c["is_call"], b], prev, log_transform=True, w=max(len(prev), 1), min_samples=6)
            r = sg.detect_whale_opening_sweep(c, zp, m)
            if mode == "relaxed" and 5 <= m < 380 and r["status"] == "ok":
                f = res["funnel"]
                existing = (c["oi_t1"] or 0) + (c["prior_vol"] or 0)
                f["母单(盘中)"] += 1
                f["非多腿 且 d_strict=1"] += (not c["is_multileg"]) and c["d_strict"] == 1
                f["|Δ| 0.15–0.45"] += c["delta"] is not None and 0.15 <= abs(c["delta"]) <= 0.45
                f["DTE 5–60"] += c["dte"] is not None and 5 <= c["dte"] <= 60
                f["张数>1.2×(OI+当日量)"] += c["total_size"] * 5 > 6 * existing
                f["权利金≥10 万美元"] += c["premium"] >= 100000
                f["richness>0"] += (c["richness"] or 0) > 0
                f["Z≥3.5"] += bool(zp.get("z") is not None and zp["z"] >= 3.5)
                f["前 6 项同时满足"] += ((not c["is_multileg"]) and c["d_strict"] == 1 and c["delta"] is not None and 0.15 <= abs(c["delta"]) <= 0.45
                                      and c["dte"] is not None and 5 <= c["dte"] <= 60 and c["total_size"] * 5 > 6 * existing
                                      and c["premium"] >= 100000 and (c["richness"] or 0) > 0)
            res["detect"][mode][r["status"]] += 1
            for k in r.get("missing") or []:
                res["missing"][k] += 1
            if r.get("signal"):
                res["signals"][mode].append({"mod": m, "sig": r["signal"]})
    return res


# ------------------------------------------------------------------ 报告
def fmt_signal(det: str, t: str, e: dict, day: str) -> str:
    s = e["sig"]
    wall = 9 * 3600 + 30 * 60 + (e["mod"] + 1) * 60
    keys = {k: s[k] for k in ("direction", "entry_ref", "wall", "z_hiro_0dte", "z_book_withdrawal", "vwap_z",
                              "dealer_passive_buy_15m_usd", "pin_strike", "pin_score", "iv_crush_pts",
                              "est_dealer_buyback_usd", "provisional_baseline") if k in s and s[k] is not None}
    return f"| {hhmm(wall)} | {t} | {det} | {s['signal']} | {json.dumps(keys, ensure_ascii=False)} | {e['minutes']} |"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default="2026-12-15")
    ap.add_argument("--tickers", default="SPX,SPY,QQQ")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    tickers = [x.strip().upper() for x in a.tickers.split(",") if x.strip()]
    con_k, con_db = ro(DATA / "klines" / "chart-prices.sqlite"), ro(DATA / "db" / "ignition.db")
    spy = [b for b in rv.rth_bars(load_bars(con_k, "SPY", a.day)) if b.get("volume")]
    spy_dv = bl.bucket_values(spy, lambda b: b["close"] * b["volume"]) if spy else {}
    L = [f"# 模块 5 离线复盘 · {a.day}（只读、不联网）", ""]
    results, whales = {}, {}
    for t in tickers:
        print(f"[{t}] 扫描逐笔期权流 …", file=sys.stderr)
        scan = scan_flow(con_db, a.day, t)
        print(f"[{t}] 分钟级重放 …", file=sys.stderr)
        results[t] = replay_ticker(con_k, con_db, a.day, t, spy_dv, scan)
        spot_at = completed_spot_lookup(rv.rth_bars(load_bars(con_k, t, a.day)))
        whales[t] = replay_whales(a.day, t, scan, spot_at)
    for mode, title in (("spec", "默认规格门控"), ("relaxed", "临时放宽冷启动门控")):
        L += [f"## 一、状态分布 · {title}", ""]
        for t in tickers:
            rec: Rec = results[t][mode]
            L += [f"### {t}", "", "| 检测器 | 时段 | " + " | ".join(LABELS) + " |", "|---|---|" + "---|" * len(LABELS)]
            for det in ("5.1 γ挤压", "5.2 HIRO背离", "5.3 Charm钉住", "5.4 Vanna压降"):
                for _, _, name in PERIODS:
                    c = rec.status.get((det, name), Counter())
                    L.append(f"| {det} | {name} | " + " | ".join(str(c.get(x, 0)) for x in LABELS) + " |")
            L += ["", "缺字段 / 降级项（分钟数）：" + "；".join(
                f"{d}: " + ", ".join(f"{k}×{v}" for k, v in c.most_common(6)) for d, c in rec.missing.items()), ""]
    L += ["## 二、5.4 鲸鱼扫单：为什么盘中显示「无数据」", ""]
    L += ["**线上管线**：`det[\"5.4_whale_sweep\"]` 的输入 `sweep_fills` 来自 ① `DATA_ROOT/module5/{day}/{T}.json` 快照，"
          "② OrderflowEngine 快照里的 `sweep_fills`。本机 `data/module5/` 目录不存在、引擎快照也不产出该键，"
          "所以整个盘中都是 `unavailable · missing=[sweep_fills]`（整份逐笔扫单输入缺失，而不是某一个字段）。", ""]
    for t in tickers:
        w = whales[t]
        L += [f"### {t}（flow_live {w['rows']:,} 行，has_sweep 行 {w['sweep_rows']:,}，可用代理 fill {w['fills']:,}，聚合母单 {w['clusters']:,}）", ""]
        L += [f"- 母单 DTE 分布：{dict(w['dte_hist'])}（规则要求 5–60 DTE）"]
        L += [f"- 代理 fill 时被剔除原因：{dict(w['lacking'])}；校验失败：{dict(w['errors'])}"]
        for mode, name in (("spec", "默认规格"), ("relaxed", "放宽（Z 用当日已完成桶自参照）")):
            L += [f"- {name}：检测状态 {dict(w['detect'][mode])}，触发 {len(w['signals'][mode])} 个；缺项 {dict(w['missing']) if mode == 'spec' else '—'}"]
        L += [""]
    L += ["**能否用已有字段替代**（flow_live 行里已有 → 可推导）：", "",
          "| 扫单需要的字段 | 本地来源 | 结论 |", "|---|---|---|",
          "| symbol / id / size / premium / is_call / dte / oi_t1 | contract_symbol / aggregate_id / contracts / premium_usd / right / min_dte / open_interest | 直接可用 |",
          "| prior_vol | session_volume − contracts | 可近似 |",
          "| delta | 用 min_iv_pct、行权价、标的价做 Black-Scholes | 可推导 |",
          "| d_full / d_strict / is_multileg | side(at_ask/at_bid)、leg_count、strategy | 可推导 |",
          "| richness | (avg_fill − NBBO 中价) × 方向 | 可近似 |",
          "| has_iso | has_sweep（桶级标记，非逐笔 ISO） | 只能粗代理 |",
          "| **exch_count（成交场所数）/ 逐笔 exchange / condition** | **夜航社 flow 推送无此字段** | **无法替代；只能靠 has_sweep 代理，规则 ≥3 家场所不可验证** |",
          "| lambda（主动成交占比加权） | 无逐笔拆分，只能取 1.0 | 粗代理 |",
          "| sweep_prem_5m 的 20 日 ToD 基线 | tod_bucket 无该指标；回算前几日需再扫 flow_live | 默认规格下永远 unavailable；放宽只能自参照 |", ""]
    L += ["## 三、为什么没触发：条件漏斗（临时放宽门控，单位：分钟 / 母单数）", ""]
    for t in tickers:
        L += [f"### {t}", ""]
        for det, cnt in results[t]["relaxed"].funnel.items():
            L.append(f"- **{det}**：" + "；".join(f"{k} {v}" for k, v in cnt.items()))
        if whales[t]["funnel"]:
            L.append("- **5.4 鲸鱼（代理）**：" + "；".join(f"{k} {v}" for k, v in whales[t]["funnel"].items()))
        L.append("")
    L += ["## 四、触发信号（全天）", ""]
    for mode, title in (("spec", "默认规格门控"), ("relaxed", "临时放宽冷启动门控")):
        L += [f"### {title}", "", "| 时间(ET) | 标的 | 模块 | 信号 | 关键数值 | 持续分钟 |", "|---|---|---|---|---|---|"]
        n = 0
        for t in tickers:
            for e in results[t][mode].events:
                L.append(fmt_signal(e["det"], t, e, a.day))
                n += 1
            for w in whales[t]["signals"][mode]:
                wall = 9 * 3600 + 30 * 60 + (w["mod"] + 1) * 60
                s = w["sig"]
                L.append(f"| {hhmm(wall)} | {t} | 5.4 鲸鱼扫单（代理） | {s['signal']} | "
                         f"{json.dumps({k: s[k] for k in ('contract', 'premium_usd', 'size', 'tod_z') if k in s}, ensure_ascii=False)} | 1 |")
                n += 1
        if not n:
            L.append("| — | — | — | 全天无触发 | — | — |")
        L.append("")
    text = "\n".join(L)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    sys.stdout.buffer.write((text + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
