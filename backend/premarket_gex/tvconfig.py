"""TradingView 画线配置（与原样本一致的无空格竖线格式，现有 TV 指标直接解析）。

每个标的一个块，块之间空一行；# 开头为注释：

  META|<SYMBOL>|<MM/DD/YY>|<参考价>|GEX
  REF|<参考价>|<SYMBOL> <来源说明>
  ZONE|<下沿>|<上沿>|<CALL|PUT|FLIP|MAG|NODE|RES|SUP|ACC>|<标签>|<描述>
  PATH|<多头接受|空头接受>|<参考价>><触发>><首目标>|<BULL|BEAR>|<触发说明>

ZONE 宽度：行权价节点 ±0.24·step，FLIP ±0.2·step；描述为该行权价 净 / Call / Put GEX（美元每 1%，M 为百万）。
文本字段里不会出现「|」。
"""
from __future__ import annotations

import math
import re
from datetime import date

KINDS = ("CALL", "PUT", "FLIP", "MAG", "NODE", "RES", "SUP", "ACC")
LABEL = {"CALL": "Call Wall", "PUT": "Put Wall", "FLIP": "Gamma Flip", "MAG": "Magnet", "NODE": "Node",
         "RES": "Resistance", "SUP": "Support", "ACC": "Accel"}
SRC = {"PRE": "盘前报价", "LIVE": "实时报价", "CLOSE": "收盘后报价", "FALLBACK": "前收（无盘前成交）"}
_DATE = re.compile(r"^\d{2}/\d{2}/\d{2}$")


def _n(x) -> str:
    return f"{float(x):.2f}".rstrip("0").rstrip(".")


def _ok(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)


def _m(v) -> str:
    return f"{v / 1e6:+.1f}M"


def _clean(t: str) -> str:
    return str(t).replace("|", "/")


def _desc(item: dict, k: float) -> str:
    g = (item.get("node_gex") or {}).get(f"{k:g}")
    return f"净 {_m(g['net'])}，Call {_m(g['call'])}，Put {_m(-abs(g['put']))}" if g else "—"


def symbol_block(item: dict) -> str:
    if not item.get("nodes") or not _ok(item.get("spot")):
        return ""
    sym, n, card, S, step = item["symbol"], item["nodes"], item.get("card") or {}, item["spot"], item["step"]
    d = date.fromisoformat(item["date"]).strftime("%m/%d/%y")
    lines = [f"META|{sym}|{d}|{_n(S)}|GEX", f"REF|{_n(S)}|{sym} {SRC.get(item.get('quote_source'), '参考价')}"]
    mag_kind = (item.get("flags") or {}).get("mag_label") or "MAG"
    zones = []
    for key in ("CALL", "PUT", "MAG", "RES", "SUP"):
        k = n.get(key)
        if _ok(k):
            kind = mag_kind if key == "MAG" else key
            zones.append((k, kind, f"{_n(k)} {LABEL[kind]}", _desc(item, k), 0.24))
    if _ok(n.get("FLIP")):
        zones.append((n["FLIP"], "FLIP", f"{_n(n['FLIP'])} {LABEL['FLIP']}", "净 GEX 由负转正", 0.2))
    for a in n.get("ACC") or []:
        if _ok(a):
            zones.append((a, "ACC", f"{_n(a)} {LABEL['ACC']}", _desc(item, a), 0.24))
    for k, kind, lab, desc, w in sorted(zones, key=lambda z: -z[0]):
        lines.append(f"ZONE|{_n(k - w * step)}|{_n(k + w * step)}|{kind}|{_clean(lab)}|{_clean(desc)}")
    up, dn = card.get("grid_up"), card.get("grid_dn")
    if _ok(up):
        lines.append(f"PATH|多头接受|{_n(S)}>{_n(up)}>{_n(up + step)}|BULL|5分钟收于 {_n(up)} 上方且回踩守住，先看 {_n(up + step)}")
    if _ok(dn):
        lines.append(f"PATH|空头接受|{_n(S)}>{_n(dn)}>{_n(dn - step)}|BEAR|5分钟收于 {_n(dn)} 下方且反抽不过，先看 {_n(dn - step)}")
    return "\n".join(lines)


def build(items: list[dict], day: str, symbol: str = "ALL") -> str:
    want = symbol.upper()
    blocks = [b for it in items if want in ("ALL", it["symbol"].upper()) and (b := symbol_block(it))]
    return f"# Ignition Core 盘前 GEX · TV 画线配置 · {day} · {len(blocks)} 个标的\n\n" + "\n\n".join(blocks) + "\n"


def validate(text: str) -> list[str]:
    """返回错误列表（空 = 通过）。"""
    errs, cur = [], None
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        f = line.split("|")
        try:
            tag = f[0]
            if tag == "META":
                assert len(f) == 5 and f[1] and _DATE.match(f[2]) and math.isfinite(float(f[3])) and f[4] == "GEX", "META"
                cur = f[1]
            else:
                assert cur, f"{tag} 前没有 META"
                if tag == "REF":
                    assert len(f) == 3 and math.isfinite(float(f[1])) and f[2], "REF"
                elif tag == "ZONE":
                    assert len(f) == 6 and f[3] in KINDS and f[4] and f[5], "ZONE"
                    lo, hi = float(f[1]), float(f[2])
                    assert math.isfinite(lo) and math.isfinite(hi) and lo < hi, "ZONE 区间"
                elif tag == "PATH":
                    assert len(f) == 5 and f[3] in ("BULL", "BEAR") and f[4], "PATH"
                    ps = [float(x) for x in f[2].split(">")]
                    assert len(ps) == 3 and all(map(math.isfinite, ps)), "PATH 价位"
                    sg = 1 if f[3] == "BULL" else -1
                    assert sg * (ps[1] - ps[0]) > 0 and sg * (ps[2] - ps[1]) > 0, "PATH 价位顺序"
                else:
                    raise AssertionError(f"未知行类型 {tag}")
        except (AssertionError, ValueError, IndexError) as e:
            errs.append(f"第 {i} 行：{e}：{line}")
    return errs
