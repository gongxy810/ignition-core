"""Read-only event-time-final replay. Production source files are never written."""
from __future__ import annotations
import argparse
import bisect
import csv
import inspect
from functools import lru_cache
import json
import math
import sys
import types
import gzip
from collections import Counter, defaultdict
from collections import deque
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from statistics import mean, median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay_module5_offline as rp
from app.engine.clock import is_trading_day
from app.services.pulse_book import PulseBook, GexHistory, SIGNALS, WING_KINDS, SETTLE_S, BULK_JSON, session_bounds
from app.timeutil import ET, wall_to_utc

WARNING = "本地归档缺少接收时间与修订版本，采用 event_time_final 口径，存在事后修订偏差风险"
TICKERS = ("SPX", "SPY", "QQQ")
M5 = ("BULLISH_0DTE_GAMMA_SQUEEZE", "BEARISH_GAMMA_AIR_POCKET",
      "BEARISH_CALL_WALL_DIVERGENCE", "BULLISH_PUT_WALL_DIVERGENCE",
      "BULLISH_AFTERNOON_CHARM_BID", "EOD_HIGH_CONVICTION_PIN",
      "BULLISH_VANNA_CRUSH_RALLY", "BULLISH_WHALE_OPENING_SWEEP", "BEARISH_WHALE_OPENING_SWEEP")
EVENTS, COVERAGE, DIAGNOSTICS = [], [], []
FRAMES = []
RUN_CONTEXT = None
from app.engine import flow_pulse as fp
from app.services import pulse_book as pb
ORIGINAL_PULSE = fp.calculate_flow_pulse
ABLATIONS = ("open5", "cooldown5", "exclude_saturated_or_missing_accel",
             "fast_pivot_only", "g4_cap10", "g4_sweep_only")
PULSE_TRACKERS = {}
PULSE_COOLDOWNS = {}



def safe(value):
    if isinstance(value, dict):
        return {str(k): safe(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [safe(v) for v in value]
    if hasattr(value, "item"):
        return safe(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def evaluation(bars, ts, direction, pin=None):
    times = [wall_to_utc(b["time"]) for b in bars]
    # A signal is observed at ts. Its entry reference is the latest completed bar.
    idx = bisect.bisect_right(times, ts) - 1
    out = {"entry": None, "false_positive": None}
    for h in (5, 15, 30):
        out[f"return_{h}m"] = None
    out.update(mfe=None, mae=None, mfe_mae=None)
    if idx < 0 or ts - times[idx] >= 60:
        return out
    p = bars[idx]["close"]
    if not p or p <= 0:
        return out
    out["entry"] = p
    for h in (5, 15, 30):
        j = bisect.bisect_right(times, ts + h * 60) - 1
        if j < 0 or ts + h * 60 - times[j] >= 60 or ts + h * 60 > times[-1]:
            continue
        value = bars[j]["close"]
        if direction:
            out[f"return_{h}m"] = (value / p - 1) * direction
        if h == 15:
            out["false_positive"] = ((value / p - 1) * direction <= 0 if direction
                                     else abs(value - pin) >= abs(p - pin) if pin is not None else None)
    end = bisect.bisect_right(times, ts + 1800)
    window = [b for b in bars[idx + 1:end] if wall_to_utc(b["time"]) - 60 >= ts]
    expected = 30 if ts % 60 == 0 else 29
    full = times and ts + 1800 <= times[-1] and len(window) == expected
    if direction and full:
        favorable = [(b["high"] / p - 1) if direction > 0 else (1 - b["low"] / p) for b in window]
        adverse = [(b["low"] / p - 1) if direction > 0 else (1 - b["high"] / p) for b in window]
        out["mfe"], out["mae"] = max(0., max(favorable)), min(0., min(adverse))
        out["mfe_mae"] = out["mfe"] / abs(out["mae"]) if out["mae"] < 0 else None
    return out


def record(ticker, day, family, name, ts, direction, factors, bars, cohort, variant="baseline", pin=None):
    local = datetime.fromtimestamp(ts, ET)
    minute = local.hour * 60 + local.minute
    period = "09:30–09:45" if minute < 585 else "15:00–16:00" if minute >= 900 else "盘中"
    e = dict(ticker=ticker, day=day, family=family, signal=name, ts=ts, time_et=local.isoformat(),
             direction=direction, period=period, cohort=cohort, variant=variant, factors=safe(factors))
    cover=next((c for c in COVERAGE if c["ticker"]==ticker and c["day"]==day),{})
    e["source_quality"]="module5_proxy" if family=="Module5" else "sqlite_full" if cover.get("flow_rows",0) else "parquet_reduced"
    e.update(evaluation(bars, ts, direction, pin))
    EVENTS.append(e)


def causal_module5():
    # The existing offline helper contains final-day bucket values and OI.
    # Compile a private copy with completed-bucket visibility and timestamped OI.
    class AuditRec:
        def __init__(self):
            self.raw_events=[]
            self.events=[]
            self.status=defaultdict(Counter)
            self.missing=defaultdict(Counter)
            self.funnel=defaultdict(Counter)
            self.child_status=defaultdict(Counter)
            self.seen=set()
        def add(self,det,mod,result):
            key=(det,mod)
            if key in self.seen:
                raise AssertionError("Duplicate detector/minute: "+str(key))
            self.seen.add(key)
            active=det!="5.3 Charm钉住" or 240<=mod<=380
            missing=set(result.get("missing") or [])|set(result.get("degraded") or [])
            if not active:
                label="非评估窗口"
                missing=set()
            elif result.get("status")=="suspended":
                label="挂起"
            elif result.get("status")=="insufficient_sample":
                label="样本不足"
            elif result.get("status")=="unavailable":
                label="无数据"
            else:
                label="降级" if result.get("degraded") else "运行"
            for lo,hi,period in rp.PERIODS:
                if lo<=mod<hi:
                    self.status[det,period][label]+=1
            self.missing[det].update(missing)
            if det=="5.3 Charm钉住":
                for child,lo,hi,fields in (
                    ("Charm 13:30–15:30 bar-open",240,360,{"chex_15m_usd","chex_p80","total_net_gex","iv_30m_diff","spot","vwap"}),
                    ("Pin 14:30–15:50 bar-open",300,380,{"k_pin","k_pin_gex","pin_score"}),
                ):
                    state="非评估窗口" if not lo<=mod<=hi else "缺少输入" if fields&missing else "可评估"
                    self.child_status[child][state]+=1
            if active:
                for signal in result.get("signals") or ([result["signal"]] if result.get("signal") else []):
                    self.raw_events.append({"mod":mod,"det":det,"sig":dict(signal),"minutes":1})
    rp.Rec=AuditRec
    rp.completed_bucket=lambda mod:(mod+1)//5-1
    rp.closed_value=lambda values,mod:values.get((mod+1)//5-1)
    source = inspect.getsource(rp.replay_ticker)
    replacements = {
        'for mode in modes:': 'for mode_key in modes:\n        mode = "prov" if mode_key.startswith("pivot") else mode_key',
        'out[mode] = rec': 'out[mode_key] = rec',
        'ok_p = lambda ps:': '''if mode_key.startswith("pivot"):
                age = int(mode_key[5:]) * 60
                hp, lp = ([p for p in pivots if 34260<=p.time%86400<=57600 and 0<=now_t-p.time<=age] for pivots in (hp, lp))
            ok_p = lambda ps:''',

        'prior["liq_otm_call"], b, mode': 'prior["liq_otm_call"], completed_bucket(mod), mode',
        'prior["liq_otm_put"], b, mode': 'prior["liq_otm_put"], completed_bucket(mod), mode',
        'vb = b': 'vb = completed_bucket(mod)',
        'hist_c.get(b)': 'hist_c.get(completed_bucket(mod))',
        'for bb in (b - 1, b, b + 1)': 'for bb in (completed_bucket(mod)-1, completed_bucket(mod), completed_bucket(mod)+1)',
        '评估分钟(13:30-16:00)': 'Charm评估分钟(13:30–15:30 bar-open / 13:31–15:31 bar-close)',
        'for i in range(12, len(rth)):': 'for i in range(len(rth)):',
        'top3 = sum(sorted(oi.values(), reverse=True)[:3]) / sum(oi.values()) if oi and sum(oi.values()) else None':
        '_oi_history = (flow_scan or {}).get("oi_history", [])',
        'cooldown: dict = {}': '''cooldown: dict = {}
        oi_index = 0
        oi = {}''',
        'bar = rth[i]': '''bar = rth[i]
            current_cutoff = wall_to_utc(bar["time"])
            while oi_index < len(_oi_history):
                oi_ts, symbol, value = _oi_history[oi_index]
                if oi_ts > current_cutoff:
                    break
                oi[symbol] = value
                oi_index += 1
            top3 = sum(sorted(oi.values(), reverse=True)[:3]) / sum(oi.values()) if oi and sum(oi.values()) else None''',
        'today["liq_otm_call"].get(b)': 'closed_value(today["liq_otm_call"],mod)',
        'today["liq_otm_put"].get(b)': 'closed_value(today["liq_otm_put"],mod)',
        'vol_today.get(vb)': 'closed_value(vol_today,mod)',
        'today["chex_15m"].get(b)': 'closed_value(today["chex_15m"],mod)',
    }
    # Parenthesize replacements used as call arguments.
    for old, new in replacements.items():
        if old not in source:
            raise RuntimeError("Offline helper changed: " + old)
        source = source.replace(old, "(" + new + ")" if old.endswith(".get(b)") or old.endswith(".get(vb)") else new)
    exec(compile(source, "<private-causal-module5>", "exec"), rp.__dict__)
    return replacements


def oi_history(conn, ticker, day):
    query = """SELECT CAST(strftime('%s',occurred_at) AS INTEGER),
               json_extract(payload,'$.contract_symbol'),json_extract(payload,'$.open_interest') FROM flow_live
               WHERE ticker=? AND session_date=? AND json_extract(payload,'$.open_interest') IS NOT NULL
               AND json_extract(payload,'$.expiration')=? ORDER BY occurred_at,aggregate_id"""
    out = []
    latest = {}
    for ts, symbol, oi in conn.execute(query, (ticker, day, day)):
        if symbol and oi is not None and ts is not None and latest.get(symbol) != oi:
            out.append((ts, symbol, float(oi)))
            latest[symbol] = oi
    return out


def run_day(kdb, db, ticker, day, skip_pulse=False):
    bars = rp.rv.rth_bars(rp.load_bars(kdb, ticker, day))
    prior = rp.prior_days(kdb, ticker, day, 100)
    valid_prior = [d for d in prior if is_trading_day(date.fromisoformat(d)) and
                   len(rp.rv.rth_bars(rp.load_bars(kdb, ticker, d))) >= 200]
    baseline_days = db.execute("SELECT count(DISTINCT day) FROM tod_bucket WHERE ticker=? AND day<?", (ticker, day)).fetchone()[0]
    cohort = "normal" if min(len(valid_prior), baseline_days) >= 20 else "cold_start"
    rows = db.execute("SELECT count(*) FROM flow_live WHERE ticker=? AND session_date=?", (ticker, day)).fetchone()[0]
    coverage = dict(ticker=ticker, day=day, bars=len(bars), flow_rows=rows, prior_price_days=len(valid_prior),
                    prior_baseline_days=baseline_days, cohort=cohort, pulse="skipped", module5="skipped", reason=[])
    COVERAGE.append(coverage)
    if not is_trading_day(date.fromisoformat(day)):
        coverage["reason"].append("非交易日")
        return
    now=datetime.now(ET)
    if day==now.date().isoformat() and now.timestamp()<session_bounds(day)[1]:
        coverage["reason"].append("当日交易时段尚未结束，排除未完成交易日")
        return
    if not bars:
        coverage["reason"].append("缺少 RTH K线")
        return
    times = [wall_to_utc(b["time"]) for b in bars]
    def spot_at(ts):
        idx = bisect.bisect_right(times, ts) - 1
        return bars[idx]["close"] if idx >= 0 and ts - times[idx] < 120 else None
    archive_rows = []
    archive_ids = set()
    archive_dir = rp.DATA / "lake" / f"session_date_et={day}" / f"symbol={ticker}" / "dataset=flow_events"
    for path in ([] if skip_pulse else sorted(archive_dir.glob("*.parquet"))):
        import pyarrow.parquet as pq
        for raw in pq.read_table(path).to_pylist():
            aid = raw.get("aggregate_id")
            if aid and aid not in archive_ids and (not rows or not db.execute(
                    "SELECT 1 FROM flow_live WHERE aggregate_id=?", (aid,)).fetchone()):
                archive_rows.append(raw)
                archive_ids.add(aid)
    coverage["archive_only_flow_rows"] = len(archive_rows)
    if (rows or archive_rows) and not skip_pulse:
        gex = GexHistory(rp.DATA, ticker, day, .045, 0.)
        book = PulseBook(ticker, day, max_dte=0 if ticker=="SPX" else 1, gex=gex)
        # Immutable final-event snapshot requires one grouped scan, without the
        # live service's repeated rowid chunks and correction-tail reconciliation.
        top = db.execute("SELECT MAX(rowid) FROM flow_live").fetchone()[0]
        if rows and top is not None:
            packed = db.execute(BULK_JSON, (book.t0, book.max_dte,day,ticker,-1,top,book.t0,book.t1)).fetchone()[0]
            for group in json.loads(packed or "[]"):
                book.seen.add(group[0])
                book._add(*group)
        for raw in archive_rows:
            ts = datetime.fromisoformat(raw["occurred_at"].replace("Z", "+00:00")).timestamp()
            if not book.t0 <= ts < book.t1:
                continue
            dte = (date.fromisoformat(str(raw["expiration"])[:10]) - date.fromisoformat(day)).days
            frame = int((ts - book.t0) // 10) + 1
            book.seen.add(frame)
            book._add(frame, raw["right"], raw.get("side"), raw["strike"], False,
                      0 <= dte <= book.max_dte, dte, raw.get("premium_usd") or 0, raw.get("contracts") or 0)
        book.load_gex()
        # Capture the tracker return before its presentation-only 400-marker cap.
        offer = book.tracker.offer
        def capture(ts_ms, result):
            event = offer(ts_ms, result)
            if event:
                record(ticker, day, "Flow Pulse", event["state"], ts_ms / 1000,
                       1 if event["direction"] == "up" else -1, result, bars, cohort)
            return event
        book.tracker.offer = capture
        global RUN_CONTEXT
        RUN_CONTEXT=(ticker,day,bars,cohort)
        pb.calculate_flow_pulse=audited_pulse
        for ts in range(book.t0 + 30, book.t1 + 1, 30):
            book.advance(ts + SETTLE_S, spot_at)
        coverage["pulse"] = "evaluated"
        coverage["warming"]=book.states.get("WARMING",0)
        RUN_CONTEXT=None
        DIAGNOSTICS.append(dict(ticker=ticker, day=day, family="Flow Pulse",
                                states=book.states, gex_missing_steps=book.no_gex,
                                gex_verified=sum(bool(v["verified"]) for v in gex.rows.values())))
        for event in book.wing.values():
            record(ticker, day, "Flow Pulse wing", event["kind"], event["ts_ms"] / 1000,
                   -1 if event["kind"] in ("P_DOWN_NEG_GEX", "P_PANIC") else 1,
                   event, bars, cohort)
    else:
        coverage["reason"].append("缺少逐笔 flow_live")
    flowpath = rp.DATA / "cache" / "replay" / day / f"{ticker}.json"
    if not flowpath.is_file():
        coverage["reason"].append("模块5缺少累计流缓存")
        return
    spy = rp.rv.rth_bars(rp.load_bars(kdb, "SPY", day))
    spy_dollar = rp.bl.bucket_values(spy, lambda b: b["close"] * b["volume"] if b.get("volume") else None)
    result = rp.replay_ticker(kdb, db, day, ticker, spy_dollar,
                              {"oi_history": oi_history(db, ticker, day)}, modes=("spec", "prov", "pivot60", "pivot120"))
    coverage["module5"] = "evaluated"
    for mode, rec in result.items():
        DIAGNOSTICS.append(dict(ticker=ticker, day=day, family="Module5", mode=mode,
                                funnel=rec.funnel, missing=rec.missing, child_status=rec.child_status,
                                statuses={str(k): dict(v) for k,v in rec.status.items()}))
        for ev in rec.raw_events:
            if mode.startswith("pivot") and ev["det"]!="5.2 HIRO背离":
                continue
            s = dict(ev["sig"])
            for pivot in ("p1","p2"):
                if pivot in s:
                    s[pivot+"_wall"]=s[pivot]
                    s[pivot+"_utc"]=wall_to_utc(s[pivot])
                    s[pivot+"_et"]=datetime.fromtimestamp(s[pivot+"_utc"],ET).isoformat()
                    s[pivot+"_age_min"]=(34200+(ev["mod"]+1)*60-s[pivot]%86400)/60
            direction = 1 if s.get("direction") == "up" else -1 if s.get("direction") == "down" else 0
            # minute_of_day is zero-based, bar labels denote completed-minute ends.
            ts = wall_to_utc(int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())
                             + 34200 + (ev["mod"] + 1) * 60)
            record(ticker, day, "Module5", s["signal"], ts, direction, s, bars, cohort,
                   variant="baseline" if mode == "prov" else "strict20" if mode=="spec" else mode, pin=s.get("pin_strike", s.get("k_pin")))
def variants(events):
    # Pulse ablations have independent frame-level trackers in audited_pulse.
    return []


def score_bands(factors):
    side=factors.get("lead_side")
    gates=(factors.get("gates") or {}).get(side) or {}
    if not gates:
        return "not_applicable","not_applicable"
    core=sum(gates.get(k,0) for k in ("g1","g2","g3"))
    g4=gates.get("g4",0)
    return ("<40" if core<40 else "40-59" if core<60 else ">=60",
            "0" if g4<=0 else "1-9" if g4<10 else "10-19" if g4<20 else "20")


def counterfactual_pulse(gens,analytics,base,variant):
    parts=base.get("gates")
    if not parts:
        return base
    sample=parts["C"]
    fast={key:sample[key] for key in ("fast_net_60s","fast_ratio","vol_accel","fast_span_s")}
    namespace=dict(ORIGINAL_PULSE.__globals__)
    namespace.update(
        _fast=lambda *a:fast,
        _ratio_at=lambda *a:sample["ratio_5m"],
        _ratio_hist=lambda *a:None if sample["signed_ratio_delta_3m"] is None else sample["ratio_5m"]-sample["signed_ratio_delta_3m"],
        _band_imb=lambda *a:sample["band_imb"],
        _sweeps=lambda *a:(parts["C"]["sweeps"],parts["P"]["sweeps"]),
        _bid_telemetry=lambda *a:base["bid_telemetry"],
    )
    original_gate=fp._gate4
    namespace["_gate4"]=(lambda *a:min(10,original_gate(*a))) if variant=="g4_cap10" else (lambda n,*a:fp._sweep_pts(n))
    engine=types.FunctionType(ORIGINAL_PULSE.__code__,namespace,ORIGINAL_PULSE.__name__,ORIGINAL_PULSE.__defaults__)
    return engine(gens,analytics)


def audited_pulse(gens,analytics):
    base=ORIGINAL_PULSE(gens,analytics)
    if RUN_CONTEXT is None or not gens:
        return base
    ticker,day,bars,cohort=RUN_CONTEXT
    ts=gens[-1]["ts"]
    if base.get("gates"):
        FRAMES.append(dict(ticker=ticker,day=day,ts=ts,state=base["state"],
                           gates=safe(base["gates"]),bid_telemetry=safe(base["bid_telemetry"]),
                           lead_side=base["lead_side"],spot=base["spot"]))
    for variant in ABLATIONS:
        result=counterfactual_pulse(gens,analytics,base,variant) if variant.startswith("g4_") else base
        if result.get("state") not in SIGNALS:
            continue
        selected=(result.get("gates") or {}).get(result.get("lead_side")) or {}
        if variant=="open5" and datetime.fromtimestamp(ts,ET).time()<datetime.strptime("09:35","%H:%M").time():
            continue
        if variant=="exclude_saturated_or_missing_accel" and (abs(selected.get("fast_ratio",0))>=.999 or selected.get("vol_accel") is None):
            continue
        if variant=="fast_pivot_only" and result["state"]=="REVERSAL_CONFIRMED" and not result.get("fast_pivot_reversal"):
            continue
        key=(ticker,day,variant,result["state"],result["direction"])
        if variant=="cooldown5" and ts-PULSE_COOLDOWNS.get(key,-1e30)<300:
            continue
        tracker=PULSE_TRACKERS.setdefault((ticker,day,variant),fp.FlowEventTracker())
        event=tracker.offer(round(ts*1000),result)
        if event:
            PULSE_COOLDOWNS[key]=ts
            record(ticker,day,"Flow Pulse",event["state"],ts,
                   1 if event["direction"]=="up" else -1,result,bars,cohort,variant=variant)
    return base


def whales(db, kdb, c):
    ticker, day = c["ticker"], c["day"]
    bars = rp.rv.rth_bars(rp.load_bars(kdb, ticker, day))
    if not bars or not c["flow_rows"]:
        return
    times = [wall_to_utc(b["time"]) for b in bars]
    def spot_at(at):
        ts = at.timestamp()
        i = bisect.bisect_right(times, ts) - 1
        return bars[i]["close"] if i >= 0 and ts-times[i] < 120 else None
    raw = [json.loads(r[0]) for r in db.execute(
        "SELECT payload FROM flow_live WHERE session_date=? AND ticker=? AND has_sweep=1", (day,ticker))]
    fills, lacking = rp.sweep_proxy_fills(raw, spot_at)
    good, errors = [], Counter()
    for fill in fills:
        try:
            rp.sg.cluster_sweeps([fill], fill["ts_ms"]+50)
            good.append(fill)
        except ValueError as exc:
            errors[str(exc)] += 1
    parents = rp.sg.cluster_sweeps(good, int(datetime.fromisoformat(day+"T23:59:59").replace(tzinfo=ET).timestamp()*1000))
    hist, _ = rp.load_tod(db,ticker,day)
    start,end = __import__("app.services.pulse_book",fromlist=["session_bounds"]).session_bounds(day)
    counts = Counter()
    funnel=Counter()
    for mode, minimum in (("baseline",2),("strict20",20)):
        windows = {True:deque(),False:deque()}
        for parent in parents:
            # Fifty-ms grouping is complete before this minute-end evaluation.
            ts = math.ceil((parent["ts_ms"]+50)/60000)*60
            if not start <= ts <= end:
                continue
            minute = int((ts-start)//60)-1
            window = windows[parent["is_call"]]
            while window and window[0]["ts_ms"] <= parent["ts_ms"]-300000:
                window.popleft()
            window.append(parent)
            metric = "sweep_prem_call" if parent["is_call"] else "sweep_prem_put"
            z = rp.bl.tod_z(sum(p["premium"] for p in window),hist[metric].get(rp.bl.bucket_of(minute)),
                           log_transform=True,min_samples=minimum)
            result = rp.sg.detect_whale_opening_sweep(parent,z,minute)
            counts[mode+":"+result["status"]] += 1
            if mode=="baseline":
                funnel["completed_clusters"]+=1
                for name, passed in (
                    ("dte_5_to_60",parent.get("dte") is not None and 5<=parent["dte"]<=60),
                    ("delta_015_to_045",parent.get("delta") is not None and .15<=abs(parent["delta"])<=.45),
                    ("premium_at_least_100k",parent["premium"]>=100000),
                    ("baseline_z_available",z.get("z") is not None),
                    ("baseline_z_at_least_35",z.get("z") is not None and z["z"]>=3.5),
                    ("positive_richness",parent.get("richness") is not None and parent["richness"]>0),
                ):
                    funnel[name]+=bool(passed)
            signal=result.get("signal")
            if signal and not rp.bl.quarantine(minute) and end-start == 390*60:
                record(ticker,day,"Module5",signal["signal"],ts,1 if parent["is_call"] else -1,
                       signal,bars,c["cohort"],variant=mode)
    DIAGNOSTICS.append(dict(ticker=ticker,day=day,family="Module5 whale",states=counts,
                            funnel=funnel,missing=lacking,errors=errors,proxy_mode=True,clusters=len(parents)))


def quality_for(c):
    source="sqlite_full" if int(c.get("flow_rows") or 0)>0 else "parquet_reduced"
    warm=int(c.get("warming") or 0)
    sparse=source=="parquet_reduced" and c["day"] in ("2026-12-03","2026-12-04")
    completeness="excluded_sparse" if sparse else "partial" if warm>60 else "complete"
    if c["pulse"]!="evaluated":
        completeness="unavailable"
    return source,completeness


def metrics(rows):
    out={"count":len(rows)}
    for h in (5,15,30):
        values=[e[f"return_{h}m"] for e in rows if e[f"return_{h}m"] is not None]
        out.update({f"n_{h}m":len(values),f"mean_{h}m":mean(values) if values else None,
                    f"median_{h}m":median(values) if values else None,
                    f"win_{h}m":mean(v>0 for v in values) if values else None})
    pairs=[(e["mfe"],abs(e["mae"])) for e in rows if e["mfe"] is not None and e["mae"] is not None]
    ratios=[m/a for m,a in pairs if a>0]
    total_mae=sum(a for _,a in pairs)
    out.update(mfe=mean(m for m,a in pairs) if pairs else None,
               mae=-mean(a for m,a in pairs) if pairs else None,
               excursion_n=len(pairs),agg_mfe_mae=sum(m for m,a in pairs)/total_mae if total_mae else None,
               median_mfe_mae=median(ratios) if ratios else None,
               mae_zero_count=sum(a==0 for m,a in pairs),
               mae_lt_1bp_count=sum(a<.0001 for m,a in pairs),
               mae_nonzero_lt_1bp_count=sum(0<a<.0001 for m,a in pairs))
    judged=[e["false_positive"] for e in rows if e["false_positive"] is not None]
    out.update(judged=len(judged),false_positive_rate=mean(judged) if judged else None)
    for period in ("09:30–09:45","盘中","15:00–16:00"):
        out[period]=sum(e["period"]==period for e in rows)
    return out


def write_csv(path,rows):
    columns=list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w",newline="",encoding="utf-8-sig") as f:
        if not columns:
            return
        writer=csv.DictWriter(f,fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({k:json.dumps(safe(v),ensure_ascii=False) if isinstance(v,(list,dict)) else v for k,v in row.items()})


def grouped_stats(detailed):
    fields=("ticker","family","signal","source_quality","completeness","audit_period","cohort","direction","variant")
    if detailed:
        fields+=("g123_band","g4_band")
    groups=defaultdict(list)
    for e in EVENTS:
        groups[tuple(e[k] for k in fields)].append(e)
    if not detailed:
        known={"Flow Pulse":SIGNALS,"Flow Pulse wing":[k for _,k in WING_KINDS],"Module5":M5}
        for c in COVERAGE:
            quality,complete=quality_for(c)
            for family,names in known.items():
                if c["pulse" if family.startswith("Flow Pulse") else "module5"]!="evaluated":
                    continue
                for name in names:
                    if name.endswith("WHALE_OPENING_SWEEP") and not int(c.get("flow_rows") or 0):
                        continue
                    directions=(-1,1) if family=="Flow Pulse" else (0,) if "PIN" in name else (-1,) if name.startswith("BEARISH") or name.startswith("P_") else (1,)
                    variants=("baseline",)+ABLATIONS if family=="Flow Pulse" else ("baseline","strict20","pivot60","pivot120") if family=="Module5" else ("baseline",)
                    for direction in directions:
                        for variant in variants:
                            if variant.startswith("pivot") and "WALL_DIVERGENCE" not in name:
                                continue
                            period="through_2026-12-18" if c["day"]<="2026-12-18" else "newly_available"
                            key=(c["ticker"],family,name,quality,complete,period,c["cohort"],direction,variant)
                            groups.setdefault(key,[])
    output=[]
    for key,rows in sorted(groups.items(),key=str):
        group=dict(zip(fields,key))
        days=[c for c in COVERAGE if c["ticker"]==group["ticker"] and c["cohort"]==group["cohort"]
              and quality_for(c)==(group["source_quality"],group["completeness"])
              and ("through_2026-12-18" if c["day"]<="2026-12-18" else "newly_available")==group["audit_period"]
              and c["pulse" if group["family"].startswith("Flow Pulse") else "module5"]=="evaluated"]
        group.update(metrics(rows))
        group["valid_days"]=len(days)
        group["daily_count"]=len(rows)/len(days) if days else None
        output.append(group)
    return output


def telemetry_tables():
    groups=defaultdict(list)
    for frame in FRAMES:
        groups[frame["ticker"],frame["source_quality"],frame["completeness"],frame["audit_period"],frame["lead_side"]].append(frame)
    output=[]
    for (t,q,c,period,lead),frames in sorted(groups.items()):
        n=len(frames)
        both_cap=sum(f["bid_telemetry"].get("call_bid_cap",False) and f["bid_telemetry"].get("put_bid_floor",False) for f in frames)
        both_direction=sum(f["bid_telemetry"].get("bear_bid_ask_confirm",False) and f["bid_telemetry"].get("bull_bid_safe",False) for f in frames)
        loser,bonus=Counter(),Counter()
        core_loser,core_loser_bonus=Counter(),Counter()
        flips,ties=0,0
        for f in frames:
            p=f["gates"]["P" if f["lead_side"]=="C" else "C"]
            loser[p["g4"]]+=1
            bonus[p["g4"]-fp._sweep_pts(p["sweeps"])]+=1
            core={side:sum(f["gates"][side][k] for k in ("g1","g2","g3")) for side in ("C","P")}
            if core["C"]==core["P"]:
                ties+=1
            else:
                lower="C" if core["C"]<core["P"] else "P"
                gate=f["gates"][lower]
                core_loser[gate["g4"]]+=1
                core_loser_bonus[gate["g4"]-fp._sweep_pts(gate["sweeps"])]+=1
                flips+=f["lead_side"]==lower
        trades=[e for e in EVENTS if e["ticker"]==t and e["source_quality"]==q and e["completeness"]==c
                and e["audit_period"]==period
                and e["family"]=="Flow Pulse" and e["variant"]=="baseline" and e["return_15m"] is not None and e["return_15m"]<0
                and e["factors"].get("lead_side")==lead]
        losing_trades=Counter((e["factors"]["gates"][e["factors"]["lead_side"]]["g4"]) for e in trades)
        output.append(dict(ticker=t,source_quality=q,completeness=c,audit_period=period,direction=1 if lead=="C" else -1,frames_with_bid=n,
                           both_cap_floor=both_cap,both_cap_floor_share=both_cap/n,
                           both_bear_bull=both_direction,both_bear_bull_share=both_direction/n,
                           score_loser_g4=dict(loser),score_loser_g4_bonus=dict(bonus),
                           pre_g4_loser_g4=dict(core_loser),pre_g4_loser_bonus=dict(core_loser_bonus),
                           pre_g4_ties=ties,g4_lead_flip_count=flips,
                           negative_15m_trade_g4=dict(losing_trades),negative_15m_trade_n=len(trades)))
    return output


def write_outputs(folder,days,changes):
    covers={(c["ticker"],c["day"]):c for c in COVERAGE}
    for e in EVENTS:
        quality,complete=quality_for(covers[e["ticker"],e["day"]])
        e.update(source_quality=quality,completeness=complete)
        e["audit_period"]="through_2026-12-18" if e["day"]<="2026-12-18" else "newly_available"
        e["input_model"]="module5_proxy" if e["family"]=="Module5" else "pulse"
        e["g123_band"],e["g4_band"]=score_bands(e["factors"])
    for frame in FRAMES:
        q,c=quality_for(covers[frame["ticker"],frame["day"]])
        frame.update(source_quality=q,completeness=c)
        frame["audit_period"]="through_2026-12-18" if frame["day"]<="2026-12-18" else "newly_available"
    detailed=grouped_stats(True)
    rollup=grouped_stats(False)
    write_csv(folder/"summary.csv",[s for s in detailed if s["completeness"]=="complete"])
    write_csv(folder/"partial_summary.csv",[s for s in detailed if s["completeness"]!="complete"])
    write_csv(folder/"signal_summary.csv",rollup)
    write_csv(folder/"coverage.csv",COVERAGE)
    write_csv(folder/"events.csv",EVENTS)
    write_csv(folder/"bid_telemetry.csv",telemetry_tables())
    status_rows=[]
    for diagnostic in DIAGNOSTICS:
        if diagnostic["family"]!="Module5":
            continue
        child=diagnostic.get("child_status") or {}
        charm=next((value for key,value in child.items() if key.startswith("Charm ")),{})
        pin=next((value for key,value in child.items() if key.startswith("Pin ")),{})
        missing=(diagnostic.get("missing") or {}).get("5.3 Charm钉住",{})
        n_charm=charm.get("可评估",0)+charm.get("缺少输入",0)
        assert missing.get("chex_15m_usd",0)<=n_charm
        assert missing.get("chex_p80",0)<=n_charm
        status_rows.append(dict(ticker=diagnostic["ticker"],day=diagnostic["day"],mode=diagnostic["mode"],
                                charm_window_minutes=n_charm,pin_window_minutes=pin.get("可评估",0)+pin.get("缺少输入",0),
                                chex_15m_missing=missing.get("chex_15m_usd",0),chex_p80_missing=missing.get("chex_p80",0),
                                charm_non_window=charm.get("非评估窗口",0),pin_non_window=pin.get("非评估窗口",0)))
    write_csv(folder/"module5_status.csv",status_rows)
    pivots=[]
    for event in EVENTS:
        factors=event["factors"]
        if "p1" not in factors or "p2" not in factors:
            continue
        row={key:event[key] for key in ("ticker","day","time_et","signal","variant","source_quality","completeness")}
        row.update({key:value for key,value in factors.items() if key.startswith(("p1","p2"))})
        pivots.append(row)
    write_csv(folder/"pivot_audit.csv",pivots)
    fields=("ticker","family","signal","source_quality","completeness","audit_period","cohort","direction")
    lookup={tuple(s[k] for k in fields)+(s["variant"],):s for s in rollup}
    comparisons=[]
    for before in rollup:
        if before["variant"]!="baseline":
            continue
        candidates=ABLATIONS if before["family"]=="Flow Pulse" else ("strict20","pivot60","pivot120") if before["family"]=="Module5" else ()
        for candidate in candidates:
            after=lookup.get(tuple(before[k] for k in fields)+(candidate,))
            if after is None:
                continue
            row={k:before[k] for k in fields}
            row["candidate"]=candidate
            for metric in ("count","valid_days","daily_count","mean_5m","mean_15m","mean_30m","median_15m","win_15m",
                           "agg_mfe_mae","median_mfe_mae","mae_zero_count","mae_lt_1bp_count","false_positive_rate","judged"):
                row[metric+"_before"],row[metric+"_after"]=before[metric],after[metric]
            comparisons.append(row)
    write_csv(folder/"comparison.csv",comparisons)
    (folder/"diagnostics.json").write_text(json.dumps(safe(DIAGNOSTICS),ensure_ascii=False,indent=2),encoding="utf-8")
    with (folder/"frames.jsonl").open("w",encoding="utf-8") as f:
        for frame in FRAMES:f.write(json.dumps(safe(frame),ensure_ascii=False)+"\n")
    report=[WARNING,"",
      "生产触发源码只读。收益和胜率为小数。summary.csv仅含完整日，按来源、方向和评分档拆分，残缺日见partial_summary.csv，零触发见signal_summary.csv。",
      "sqlite_full以WARMING>60判为残缺，核验完整12-11/14/17/18与残缺12-15/16。parquet_reduced独立统计并排除12-03/04薄归档，不混算不同数据质量。",
      "audit_period另行隔离原审核截至12-18样本与新增12-21样本（newly_available），新增日期不混入原四个完整日的对照。",
      "g123分档<40、40–59、>=60，g4分档0、1–9、10–19、20。固定分档未根据收益优化，comparison.csv逐来源、完整性和方向对照。",
      "agg_mfe_mae=sum(MFE)/sum(|MAE|)，分母0留空。median_mfe_mae排除MAE=0的无定义比值，单列MAE=0、|MAE|<1bp及非零<1bp数量，移除比值算术均值。",
      "完成5m桶索引=(mod+1)//5-1。09:35起使用0号桶，09:36–09:39继续沿用，到09:40才使用1号桶。历史TOD也匹配该完成桶，缺桶不无限前填。",
      "5.2案例p1/p2为美东挂钟秒，按UTC直接转ET会误减5小时。SPY 2026-12-16 15:07的摆动点实际为14:26、15:05，年龄41、2分钟，均在RTH。events.csv单列wall/utc/et及年龄。生产find_pivots不限制绝对时效，调用者限定RTH和右侧确认，pivot60/pivot120仅用于独立回测。",
      "5.3生产Charm窗口mod=240..360，共121分钟，bar-open为13:30–15:30，bar-close为13:31–15:31。Pin窗口mod=300..380，共81分钟。missing与degraded按每检测器/分钟/字段去重，非窗口记为非评估窗口，Charm字段每模式每天最多121次。",
      "独立消融open5、cooldown5、exclude_saturated_or_missing_accel及fast_pivot_only。饱和过滤剔除|fast_ratio|>=.999或vol_accel缺失，fast_pivot仅约束反转。各自独立帧级去重，不捆绑过滤。",
      "g4_cap10仅把g4上限改为10，g4_sweep_only仅保留扫单基础分。反转分支额外Bid bonus保持原公式。两项重算双方得分、领先方、分差、aligned_gates及触发分支。",
      "bid_telemetry.csv统计两组布尔条件同时为真的比例，分别给出当时评分落后方g4/加分分布，以及15m负收益交易g4分布。后验收益不参与触发。",
      "生产源码位置",
      "- backend/app/engine/flow_pulse.py 的 _gate4、calculate_flow_pulse 计分与fast_pivot分支。",
      "- backend/app/engine/signals.py 的 find_pivots、detect_hiro_wall_divergence。",
      "- backend/app/services/analytics_service.py 的RTH截断和摆动点调用。",
      "",
      "完整性覆盖","|日期|标的|来源|状态|WARMING|","|---|---|---|---|---:|"]
    for c in COVERAGE:
        if c["pulse"]=="evaluated":
            q,status=quality_for(c)
            report.append(f'|{c["day"]}|{c["ticker"]}|{q}|{status}|{c.get("warming",0)}|')
    report+=["","完整日单项消融摘要","|标的|来源|样本期|方向|信号|候选|次数前→后|15m胜率前→后|15m均值前→后|","|---|---|---|---:|---|---|---:|---:|---:|"]
    fmt=lambda x:"—" if x is None else f"{x:.6f}"
    for r in comparisons:
        if r["completeness"]=="complete" and r["count_before"]>0:
            report.append("|"+"|".join(str(r[k]) for k in ("ticker","source_quality","audit_period","direction","signal","candidate"))+
                          f'|{r["count_before"]}→{r["count_after"]}|{fmt(r["win_15m_before"])}→{fmt(r["win_15m_after"])}|{fmt(r["mean_15m_before"])}→{fmt(r["mean_15m_after"])}|')
    report+=["","生产计分与摆动过滤的精确位置"]
    for function in (fp._gate4,ORIGINAL_PULSE,rp.sg.find_pivots,rp.sg.detect_hiro_wall_divergence):
        source=Path(inspect.getsourcefile(function))
        line=inspect.getsourcelines(function)[1]
        report.append(f"- {source.relative_to(rp.ROOT)}:{line}，{function.__name__}")
    analytics=rp.ROOT/"backend/app/services/analytics_service.py"
    for line,text in enumerate(analytics.read_text(encoding="utf-8").splitlines(),1):
        if "rth = [bar for bar in rv.rth_bars(bars)" in text:
            report.append(f"- backend/app/services/analytics_service.py:{line}，RTH及当前时刻截断")
        if "A pivot is actionable only" in text:
            report.append(f"- backend/app/services/analytics_service.py:{line+1}，第二根确认柱的新鲜度过滤")
    report+=["","Gamma按归档代理重建，固定r=.045、q=0。Parquet缺少多腿/策略/扫单字段，单列降级来源。模块5缺Gamma/IV/VEX时标缺失，尚无20日TOD正常样本，不据此调整生产阈值。"]
    report+=["","12-18的5.3去重计数","|标的|模式|Charm窗口分钟|CHEX缺失|P80缺失|Pin窗口分钟|",
             "|---|---|---:|---:|---:|---:|"]
    for row in status_rows:
        if row["day"]=="2026-12-18" and row["mode"] in ("prov","spec"):
            report.append("|"+"|".join(str(row[key]) for key in
                          ("ticker","mode","charm_window_minutes","chex_15m_missing","chex_p80_missing","pin_window_minutes"))+"|")
    report+=["","两个Bid布尔对并非互斥定义，同时为真本身不构成逻辑错误。需结合原始成交方向、领先方与消融结果判断重复加分。",
             "bid_telemetry.csv另列g1+g2+g3落后方的g4/额外分，以及加g4后领先方翻转次数，避免仅按最终输家定义漏掉翻转。"]
    report += ["", "覆盖与边界", f"扫描{len(days)}个日期；逐标的可用/跳过原因见coverage.csv，完整逐事件因子见events.csv。",
               "完整SQLite Pulse日期：" + ", ".join(sorted({c["day"] for c in COVERAGE if quality_for(c) == ("sqlite_full", "complete")})),
               "完整SQLite模块5日期：" + ", ".join(sorted({c["day"] for c in COVERAGE if quality_for(c) == ("sqlite_full", "complete") and c["module5"] == "evaluated"})),
               "模块5按cohort区分冷启动和正常组；strict20的零触发表示严格门控未通过，不能解释为有效信号胜率提高。",
               "事件仅使用评估时刻以前的归档与已完成分钟柱。30m MFE/MAE只纳入完整后续窗口；非整分钟触发排除横跨触发时刻的第一根柱。",
               "完整日基线误报Top 3（逐来源、标的、信号、方向排名，至少5个可判定样本）",
               "|来源|标的|信号|方向|可判定数|误报率|", "|---|---|---|---:|---:|---:|"]
    ranked = sorted((r for r in rollup if r["variant"] == "baseline" and r["completeness"] == "complete"
                     and r["audit_period"] == "through_2026-12-18" and r["judged"] >= 5), key=lambda r: r["false_positive_rate"], reverse=True)
    for quality in ("sqlite_full", "parquet_reduced"):
        for row in [r for r in ranked if r["source_quality"] == quality][:3]:
            report.append("|" + "|".join(str(row[k]) for k in
                          ("source_quality", "ticker", "signal", "direction", "judged")) +
                          f'|{row["false_positive_rate"]:.2%}|')
            cases = [e for e in EVENTS if e["variant"] == "baseline" and e["completeness"] == "complete"
                     and e["false_positive"] is True and all(e[k] == row[k] for k in
                         ("source_quality", "audit_period", "ticker", "signal", "direction"))]
            if cases:
                case = min(cases, key=lambda e: e["return_15m"] if e["return_15m"] is not None else 0)
                factors = case["factors"]
                keys = ("lead_side", "scores", "fast_ratio", "vol_accel", "fast_pivot_reversal", "gates")
                report.append(f'- 典型失败：{case["ticker"]} {case["time_et"]}，15m={case["return_15m"]}；因子`' +
                              json.dumps({k: factors[k] for k in keys if k in factors}, ensure_ascii=False) + '`')
    report += ["", "候选方案判断（均未修改生产触发逻辑）",
               "- 结构性：已在回测输入修复已完成5m桶前填、时间戳展示、5.3缺失去重，不能把这些统计修复当作生产策略收益改善。",
               "- 结构性候选：open5用于排除开盘价格发现噪声；cooldown5用于减少同向重复暴露。逐项对照结果见上表，不与其他过滤捆绑。",
               "- 结构性候选：饱和fast_ratio/缺vol_accel过滤用于排除单边或不完整流量样本；fast_pivot_only要求反转有价格结构确认。没有一致跨方向改善时保留原规则。",
               "- 计分阈值候选：g4_cap10限制扫单与Bid遥测共同挤占总分，g4_sweep_only排除Bid派生分；两者在本样本可能得到相同触发集，仍是分别运行的实验。",
               "- 5.2的RTH+60/120m时效限制未剔除所列15:07案例，不能把时区误读作为修改生产摆动过滤的依据。",
               "- 当前样本不足以批准生产阈值调整；胜率变化须同时看次数、收益均值和数据来源。零触发及状态漏斗分别见signal_summary.csv和diagnostics.json。",
               "", "Bid遥测完整日摘要", "|标的|来源|样本期|领先方向|帧数|cap与floor同时真|bear与bull同时真|g4翻转领先方次数|",
               "|---|---|---|---:|---:|---:|---:|---:|"]
    for row in telemetry_tables():
        if row["completeness"] == "complete":
            report.append(f'|{row["ticker"]}|{row["source_quality"]}|{row["audit_period"]}|{row["direction"]}|{row["frames_with_bid"]}|'
                          f'{row["both_cap_floor_share"]:.2%}|{row["both_bear_bull_share"]:.2%}|{row["g4_lead_flip_count"]}|')
    (folder/"report.md").write_text("\n".join(report)+"\n",encoding="utf-8")
    (folder/"manifest.json").write_text(json.dumps(dict(warning=WARNING,dates=sorted(days),causal_adjustments=changes,
                                        events=len(EVENTS),frame_records=len(FRAMES)),ensure_ascii=False,indent=2),encoding="utf-8")


def main():
    parser=argparse.ArgumentParser(__doc__)
    parser.add_argument("--data",type=Path,default=rp.DATA)
    parser.add_argument("--out",type=Path,default=rp.ROOT/"scratch"/"flow_m5_backtest_v2")
    parser.add_argument("--resume",action="store_true")
    parser.add_argument("--refresh-module5",action="store_true")
    parser.add_argument("--days",help="Optional comma-separated date subset")
    parser.add_argument("--tickers",default="SPX,SPY,QQQ")
    parser.add_argument("--skip-whales",action="store_true",help="Defer sweep evaluation to final merged pass")
    parser.add_argument("--finalize-only",action="store_true")
    args=parser.parse_args()
    rp.DATA=args.data.resolve()
    original_load_bars = rp.load_bars
    @lru_cache(maxsize=512)
    def session_bars(conn,ticker,day):
        if not is_trading_day(date.fromisoformat(day)):
            return []
        start,end=session_bounds(day)
        return [b for b in original_load_bars(conn,ticker,day) if start < wall_to_utc(b["time"]) <= end]
    rp.load_bars = session_bars
    args.out.mkdir(parents=True,exist_ok=True)
    if args.resume and (args.out/"coverage.csv").exists():
        for c in csv.DictReader((args.out/"coverage.csv").open(encoding="utf-8-sig")):
            for key in ("bars","flow_rows","prior_price_days","prior_baseline_days"):
                c[key]=int(c[key])
            COVERAGE.append(c)
        for line in (args.out/"events.jsonl").read_text(encoding="utf-8").splitlines():
            EVENTS.append(json.loads(line))
        if (args.out/"diagnostics.json").exists():
            DIAGNOSTICS.extend(json.loads((args.out/"diagnostics.json").read_text(encoding="utf-8")))
    if args.resume and (args.out/"frames.jsonl").exists():
        FRAMES.extend(json.loads(line) for line in (args.out/"frames.jsonl").read_text(encoding="utf-8").splitlines())
    completed={(c["day"],c["ticker"]) for c in COVERAGE}
    today=datetime.now(ET)
    if is_trading_day(today.date()) and today.timestamp()<session_bounds(today.date().isoformat())[1]:
        for c in COVERAGE:
            if c["day"]==today.date().isoformat():
                c.update(pulse="skipped",module5="skipped",reason=["当日交易时段尚未结束"])
        EVENTS[:]=[e for e in EVENTS if e["day"]!=today.date().isoformat()]
    changes=causal_module5()
    kdb=rp.ro(rp.DATA/"klines"/"chart-prices.sqlite")
    db=rp.ro(rp.DATA/"db"/"ignition.db")
    # Historical event-time-final inputs are loaded into memory per query.
    # Do not pin a multi-hour read transaction against the live WAL.
    for event in EVENTS:
        bars=rp.rv.rth_bars(rp.load_bars(kdb,event["ticker"],event["day"]))
        factors=event["factors"]
        cover=next(c for c in COVERAGE if c["ticker"]==event["ticker"] and c["day"]==event["day"])
        event["source_quality"]="module5_proxy" if event["family"]=="Module5" else "sqlite_full" if cover["flow_rows"] else "parquet_reduced"
        event.update(evaluation(bars,event["ts"],event["direction"],
                                factors.get("pin_strike",factors.get("k_pin"))))
    days=set(r[0] for r in kdb.execute("SELECT DISTINCT day FROM prices WHERE symbol IN ('SPX','SPY','QQQ')"))
    days.update(r[0] for r in db.execute("SELECT DISTINCT session_date,ticker FROM flow_live INDEXED BY ix_flow_live_day") if r[1] in TICKERS)
    for base in (rp.DATA/"cache"/"replay",rp.DATA/"archive"/"raw"):
        if base.is_dir():
            days.update(p.name for p in base.iterdir() if p.is_dir() and len(p.name)==10)
    if (rp.DATA/"lake").is_dir():
        days.update(p.name.removeprefix("session_date_et=") for p in (rp.DATA/"lake").glob("session_date_et=*"))
    if days:
        cursor,last=date.fromisoformat(min(days)),date.fromisoformat(max(days))
        while cursor<=last:
            if is_trading_day(cursor):
                days.add(cursor.isoformat())
            cursor+=timedelta(days=1)
    if args.days:
        days.intersection_update(args.days.split(","))
    selected_tickers=tuple(t for t in args.tickers.split(",") if t in TICKERS)
    if not selected_tickers:
        parser.error("No supported ticker selected")
    for day in sorted(days):
        if args.finalize_only:
            break
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        for ticker in selected_tickers:
            if (day,ticker) in completed:
                continue
            print(day,ticker,flush=True)
            run_day(kdb,db,ticker,day)
        write_csv(args.out/"coverage.csv",COVERAGE)
        if FRAMES:
            with (args.out/"frames.jsonl").open("w",encoding="utf-8") as frame_file:
                for frame in FRAMES:
                    frame_file.write(json.dumps(frame,ensure_ascii=False)+"\n")
        (args.out/"diagnostics.json").write_text(json.dumps(safe(DIAGNOSTICS),ensure_ascii=False,indent=2),encoding="utf-8")
        with (args.out/"events.jsonl").open("w",encoding="utf-8") as f:
            for e in EVENTS:
                f.write(json.dumps(safe(e),ensure_ascii=False)+"\n")
    if args.refresh_module5:
        for c in list(COVERAGE):
            if c["module5"] != "evaluated":
                continue
            print("Refresh Module5",c["day"],c["ticker"],flush=True)
            EVENTS[:]=[e for e in EVENTS if not (e["family"]=="Module5" and e["ticker"]==c["ticker"] and e["day"]==c["day"])]
            DIAGNOSTICS[:]=[d for d in DIAGNOSTICS if not (d["family"].startswith("Module5") and d["ticker"]==c["ticker"] and d["day"]==c["day"])]
            COVERAGE.remove(c)
            run_day(kdb,db,c["ticker"],c["day"],skip_pulse=True)
            COVERAGE[-1]["pulse"]=c["pulse"]
            COVERAGE[-1]["archive_only_flow_rows"]=c.get("archive_only_flow_rows",0)
    DIAGNOSTICS[:]=[d for d in DIAGNOSTICS if d["family"]!="Module5 whale"]
    for c in COVERAGE:
        if c["module5"]=="evaluated" and not args.skip_whales:
            print("Whale",c["day"],c["ticker"],flush=True)
            whales(db,kdb,c)
    write_csv(args.out/"coverage.csv",COVERAGE)
    write_outputs(args.out,days,changes)
    db.close()
    kdb.close()
    print("OUTPUT",args.out,flush=True)


if __name__=="__main__":
    main()
