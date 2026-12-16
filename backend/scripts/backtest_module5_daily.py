"""每日盘后回测（只读）：模块 5 在「临时基线（2–19 天）」口径下的触发点位、后续价格表现与误报。

数据：本地 SQLite / 缓存 / 归档，只读（mode=ro），不读 .env、不联网、不请求夜航社。
口径：与线上默认一致 —— TOD Z / CHEX P80 / 噪音带都以 ≥ 2 个交易日为门槛（TOD_MIN_SAMPLES=2），
      同桶历史满 20 天（噪音带 14 天）后自动等同规格口径。逐分钟重放复用 replay_module5_offline.py 的引擎调用。

用法（在 backend 目录）：
    python scripts/backtest_module5_daily.py                    # 默认：库里最近一个有 K 线的交易日（盘后即当日）
    python scripts/backtest_module5_daily.py --day 2026-12-15 --tickers SPX,SPY,QQQ --horizons 5,15,30
    python scripts/backtest_module5_daily.py --out report.txt   # 同时落盘

指标（以触发当分钟收盘价为入场价，按信号方向取正负）：
    +Nm 方向收益 = (P(t+N) / P(t) − 1) × 方向（up=+1 / down=−1）
    MFE / MAE    = 触发后 30 分钟内最大顺势 / 最大逆势幅度
    误报         = 15 分钟方向收益 ≤ 0（无方向的 Pin 类信号：15 分钟后离 K_pin 反而更远）
注意：单日样本只用于「核对口径与误报」，不是统计显著的胜率。
"""
from __future__ import annotations

import argparse
import sqlite3  # noqa: F401  (保持与 replay 脚本相同的只读连接工具)
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay_module5_offline as rp  # noqa: E402

bl, rv = rp.bl, rp.rv


def latest_day(con_k) -> str:
    row = con_k.execute("SELECT MAX(time) FROM prices WHERE ticker='SPY'").fetchone()
    if not row or not row[0]:
        raise SystemExit("本地 K 线库为空")
    return datetime.utcfromtimestamp(int(row[0])).strftime("%Y-%m-%d")


def direction_of(sig: dict) -> int:
    d = sig.get("direction")
    name = str(sig.get("signal", ""))
    if d == "up" or "BULLISH" in name:
        return 1
    if d == "down" or "BEARISH" in name:
        return -1
    return 0


def judge(ev: dict, closes: dict[int, float], horizons: list[int]) -> dict:
    """单个触发的后续表现。"""
    sig, mod = ev["sig"], ev["mod"]
    p0 = closes.get(mod)
    d = direction_of(sig)
    out = {"p0": p0, "dir": d, "fwd": {}, "mfe": None, "mae": None, "false_pos": None}
    if not p0:
        return out
    for h in horizons:
        p = closes.get(mod + h) or next((closes[m] for m in range(mod + h, mod + h - 4, -1) if m in closes), None)
        if p and d:
            out["fwd"][h] = (p / p0 - 1) * d
        elif p:
            out["fwd"][h] = p / p0 - 1
    window = [closes[m] for m in range(mod + 1, mod + 31) if m in closes]
    if window and d:
        out["mfe"] = max((p / p0 - 1) * d for p in window)
        out["mae"] = min((p / p0 - 1) * d for p in window)
    h15 = 15 if 15 in horizons else horizons[0]
    if d and h15 in out["fwd"]:
        out["false_pos"] = out["fwd"][h15] <= 0
    elif not d and sig.get("k_pin") is not None:
        p15 = closes.get(mod + h15)
        if p15:
            out["false_pos"] = abs(p15 - sig["k_pin"]) >= abs(p0 - sig["k_pin"])
    return out


def pct(x) -> str:
    return "—" if x is None else f"{x * 100:+.3f}%"


def key_value(det: str, s: dict) -> str:
    for k in ("z_hiro_0dte", "vwap_z", "pin_score", "chex_15m_usd", "forced_buy_usd", "premium_usd", "tod_z"):
        v = s.get(k)
        if isinstance(v, (int, float)) and np.isfinite(v):
            return f"{k}={v:,.2f}" if abs(v) < 1e5 else f"{k}={v:,.3e}"
    return ""


def main() -> None:
    ap = argparse.ArgumentParser(description="模块 5 每日盘后回测（只读，临时基线口径）")
    ap.add_argument("--day", default=None, help="交易日 YYYY-MM-DD；默认库内最近一个交易日")
    ap.add_argument("--tickers", default="SPX,SPY,QQQ")
    ap.add_argument("--horizons", default="5,15,30", help="后续观察窗口（分钟）")
    ap.add_argument("--cancel-z", type=float, default=2.0, help="5.1 盘口 Z 门槛（规格 2.0；对应 .env SIG51_CANCEL_Z_MIN）")
    ap.add_argument("--chex-pct", type=float, default=80.0, help="5.3 CHEX 分位（规格 80；对应 .env SIG53_CHEX_PCT）")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    rp.CANCEL_Z, rp.CHEX_PCT = a.cancel_z, a.chex_pct
    horizons = sorted({int(x) for x in a.horizons.split(",") if x.strip()})
    tickers = [x.strip().upper() for x in a.tickers.split(",") if x.strip()]
    con_k, con_db = rp.ro(rp.DATA / "klines" / "chart-prices.sqlite"), rp.ro(rp.DATA / "db" / "ignition.db")
    day = a.day or latest_day(con_k)

    spy = [b for b in rv.rth_bars(rp.load_bars(con_k, "SPY", day)) if b.get("volume")]
    spy_dv = bl.bucket_values(spy, lambda b: b["close"] * b["volume"]) if spy else {}
    spy_avg = float(np.mean(list(spy_dv.values()))) if spy_dv else None

    L = [f"模块 5 每日盘后回测 · {day} · 临时基线（≥2 天）口径 · 只读", f"阈值：5.1 盘口 Z ≥ {a.cancel_z:g}（规格 2）；5.3 CHEX ≥ P{a.chex_pct:g}（规格 P80）", "=" * 64]
    tot, fps, rows = 0, 0, []
    for t in tickers:
        print(f"[{t}] 重放 …", file=sys.stderr)
        scan = rp.scan_flow(con_db, day, t)
        res = rp.replay_ticker(con_k, con_db, day, t, spy_avg, scan, modes=("spec", "prov"))
        rth = rv.rth_bars(rp.load_bars(con_k, t, day))
        closes = {bl.minute_of_day(b["time"] % 86400): b["close"] for b in rth}
        tb = {x["time"]: x["close"] for x in rth}

        def spot_at(ts, tb=tb):
            w = int(ts.astimezone(rp.ET).replace(tzinfo=rp.timezone.utc).timestamp()) // 60 * 60 + 60
            return tb.get(w) or tb.get(w - 60)
        wh = rp.replay_whales(day, t, scan, spot_at)

        rec_p, rec_s = res["prov"], res["spec"]
        L += ["", f"■ {t}"]
        # 1) 状态：临时基线 vs 规格口径，全天分钟数
        for det in ("5.1 γ挤压", "5.2 HIRO背离", "5.3 Charm钉住", "5.4 Vanna压降"):
            def tally(rec):
                c = Counter()
                for (d, _), cc in rec.status.items():
                    if d == det:
                        c.update(cc)
                return c
            cp, cs = tally(rec_p), tally(rec_s)
            fmt = lambda c: " ".join(f"{k}{c[k]}" for k in rp.LABELS if c.get(k))  # noqa: E731
            L.append(f"  {det:<10} 临时基线[{fmt(cp)}]  规格[{fmt(cs)}]")
        # 2) 触发
        evs = [(e["det"], e) for e in rec_p.events]
        evs += [("5.4 鲸鱼扫单(代理)", {"mod": w["mod"], "sig": w["sig"], "minutes": 1}) for w in wh["signals"]["relaxed"]]
        if not evs:
            L.append("  触发：全天无（见下方漏斗，可看卡在哪个条件）")
        else:
            L.append(f"  触发 {len(evs)} 个（时间 ET | 模块 | 信号 | 关键值 | " + " ".join(f"+{h}m" for h in horizons) + " | MFE/MAE30 | 误报）")
        for det, e in sorted(evs, key=lambda x: x[1]["mod"]):
            j = judge(e, closes, horizons)
            wall = 9 * 3600 + 30 * 60 + (e["mod"] + 1) * 60
            tot += 1
            fps += bool(j["false_pos"])
            L.append(f"   {rp.hhmm(wall)} | {det} | {e['sig']['signal']} | {key_value(det, e['sig'])} | "
                     + " ".join(pct(j['fwd'].get(h)) for h in horizons)
                     + f" | {pct(j['mfe'])}/{pct(j['mae'])} | " + ("是" if j["false_pos"] else "否" if j["false_pos"] is not None else "—")
                     + (" | 临时基线" if e["sig"].get("provisional_baseline") is not None else ""))
            rows.append((t, det, j))
        # 3) 漏斗
        for det, cnt in rec_p.funnel.items():
            L.append(f"  漏斗 {det}：" + "；".join(f"{k} {v}" for k, v in cnt.items()))
    L += ["", "-" * 64, f"合计触发 {tot} 个；按「15 分钟方向收益 ≤ 0」判定的误报 {fps} 个"
          + (f"（{fps / tot:.0%}）" if tot else ""),
          "说明：层级/墙/翻转位用供应商热力图近似（回放没有当日 dealer 链）；5.4 的 VEX 取自线上落库的 vex_history（本地 BS 公式；该表上线前的日期没有记录 → 5.4 无数据）；spex 本地无来源；"
          "鲸鱼扫单用 flow_live 的 has_sweep 做代理（无逐笔交易所/ISO）。单日结果仅供核对口径。"]
    text = "\n".join(L)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    sys.stdout.buffer.write((text + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
