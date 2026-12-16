"""夜航社 heatmap（metric=gex）本地存档 → 按行权价净 GEX 剖面（0 units，只读本地文件）。

原始结构（data/archive/raw/{day}/{T}/heatmap_live/*.json.gz）：
  body.data = {ticker, metric:"gex", session_date_et, spot_usd, expirations[E], strikes_usd[E][K], net_usd[E][K], generated_at}
单位：net_usd 为美元（与 dealer-gex snapshot 的 net_gex_usd 同口径，未做 K/M 缩放）。
接口只有每个到期日的净值，无 Call/Put 拆分字段；这里按行权价跨到期日求和，另给 0DTE（首个到期日 = 交易日）分量。
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path

_cache: dict[str, tuple[tuple[str, float], dict | None]] = {}


def latest_file(raw_dir: Path, ticker: str, max_days: int = 10) -> Path | None:
    if not raw_dir.is_dir():
        return None
    days = sorted((p for p in raw_dir.iterdir() if p.is_dir()), reverse=True)[:max_days]
    for d in days:
        hd = d / ticker / "heatmap_live"
        if hd.is_dir():
            files = sorted(hd.glob("*.json*"))
            if files:
                return files[-1]
    return None


def _load(p: Path) -> dict | None:
    raw = p.read_bytes()
    if p.suffix == ".gz":
        raw = gzip.decompress(raw)
    doc = json.loads(raw)
    body = doc.get("body", doc)
    return body.get("data", body) if isinstance(body, dict) else None


def profile_from_data(d: dict) -> dict | None:
    if not d or d.get("metric", "gex") != "gex":
        return None
    exps, ks, vs = d.get("expirations") or [], d.get("strikes_usd") or [], d.get("net_usd") or []
    tot: dict[float, float] = {}
    zero: dict[float, float] = {}
    sess = d.get("session_date_et")
    for i, (row_k, row_v) in enumerate(zip(ks, vs)):
        is0 = i < len(exps) and exps[i] == sess
        for k, v in zip(row_k or [], row_v or []):
            if v is None:
                continue
            k = float(k)
            tot[k] = tot.get(k, 0.0) + float(v)
            if is0:
                zero[k] = zero.get(k, 0.0) + float(v)
    if not tot:
        return None
    strikes = sorted(tot)
    return {"strike": strikes, "gex_usd_1pct": [tot[k] for k in strikes],
            "gex_0dte_usd": [zero.get(k) for k in strikes] if zero else None,
            "basis": "夜航社 heatmap 净 GEX（美元，全到期日求和，供应商口径）",
            "session_date": sess, "as_of": d.get("generated_at"), "spot": d.get("spot_usd"),
            "expirations": len(exps)}


def heatmap_profile(raw_dir: Path, ticker: str) -> dict | None:
    """最新本地 heatmap 存档的剖面；按文件 mtime 缓存。"""
    p = latest_file(raw_dir, ticker)
    if p is None:
        return None
    sig = (str(p), p.stat().st_mtime)
    hit = _cache.get(ticker)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        prof = profile_from_data(_load(p) or {})
    except (OSError, ValueError):
        prof = None
    _cache[ticker] = (sig, prof)
    return prof
