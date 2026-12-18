"""Markdown 报告 + Discord 文字消息（纯函数）。"""
from __future__ import annotations

DIR_CN = {"LONG": "多", "SHORT": "空"}
REG_CN = {"POSITIVE": "正 Gamma", "MIXED": "混合", "NEGATIVE": "负 Gamma"}
LIMIT = 1900


def _f(x, nd=2) -> str:
    if x is None:
        return "—"
    return f"{x:.{nd}f}".rstrip("0").rstrip(".")


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def _by(items):
    return {i["symbol"]: i for i in items}


def line(i: dict) -> str:
    c, n = i["card"], i["nodes"]
    return (f"{i['symbol']} {DIR_CN[c['direction']]} {c['grade'] or '-'} 入{_f(c['entry'])} 损{_f(c['sl'])} "
            f"目{_f(c['tp1'])}/{_f(c['tp2'])} · CW {_f(n.get('CALL'))} PW {_f(n.get('PUT'))}")


def markdown(res: dict) -> str:
    s, items = res["summary"], res["items"]
    out = [f"# 盘前 GEX 结构 · {res['date']}", "",
           f"生成 {res['generated_at']}｜成功 {s['ok']}/{s['total']}｜参考价回退（FALLBACK）：{', '.join(s['fallback']) or '无'}",
           f"Regime：正 {s['regime']['POSITIVE']} / 混合 {s['regime']['MIXED']} / 负 {s['regime']['NEGATIVE']}｜"
           f"🚀 {', '.join(s['rocket']) or '无'}｜🔻 {', '.join(s['drop']) or '无'}", ""]
    b = res.get("spx_basis")
    if b:
        out.append(f"SPXW 参考 = SPY×10 + 基差 {b['basis']:.2f}（{b['day']} {b['at']} SPX {b['spx_close']:.2f} / SPY {b['spy_close']:.2f}）")
        out.append("")
    out += ["| 标的 | 到期 | 参考价 | 来源 | Regime | 波动 | CW | PW | FLIP | MAG | 方向 | 评级 | 入场 | 止损 | TP1 | TP2 | 雷达 |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i in items:
        if not i.get("card"):
            out.append(f"| {i['symbol']} | {i.get('expiry') or '—'} | {_f(i.get('spot'))} | {i.get('quote_source') or '—'} | "
                       f"失败：{i.get('error') or '—'} |||||||||||||")
            continue
        c, n = i["card"], i["nodes"]
        rd = " ".join(x for x in (f"🚀{c['radar']['rocket']['score']}" if c["radar"].get("rocket") else "",
                                  f"🔻{c['radar']['drop']['score']}" if c["radar"].get("drop") else "") if x)
        out.append(f"| {i['symbol']} | {i['expiry']} | {_f(i['spot'])} | {i['quote_source']} | {REG_CN.get(i['regime']['label'], '—')} | "
                   f"{i['vol'].get('tier') or '—'} {_pct(i['vol'].get('move_pct'))} | {_f(n.get('CALL'))} | {_f(n.get('PUT'))} | "
                   f"{_f(n.get('FLIP'))} | {_f(n.get('MAG'))} | {DIR_CN[c['direction']]} | {c['grade'] or '—'} | {_f(c['entry'])} | "
                   f"{_f(c['sl'])} | {_f(c['tp1'])} | {_f(c['tp2'])} | {rd or '—'} |")
    out.append("")
    for i in items:
        if not i.get("card"):
            continue
        c, n, fl = i["card"], i["nodes"], i["flags"]
        tags = [k for k in ("pw_inverted", "no_reliable_flip", "above_cw") if fl.get(k)]
        out += [f"## {i['symbol']}（{i['expiry']}，{i.get('trading_days')} 个交易日）", "",
                f"- 参考价 {_f(i['spot'])}（{i['quote_source']}），步长 {_f(i['step'])}，{REG_CN.get(i['regime']['label'], '—')}"
                f"（pos_ratio {_f(i['regime'].get('pos_ratio'), 2)}），波动 {i['vol'].get('tier') or '—'} "
                f"±{_f(i['vol'].get('move_abs'))}" + (f"，标记：{', '.join(tags)}" if tags else ""),
                f"- 节点：CW {_f(n.get('CALL'))} / PW {_f(n.get('PUT'))} / FLIP {_f(n.get('FLIP'))} / "
                f"{fl.get('mag_label', 'MAG')} {_f(n.get('MAG'))} / RES {_f(n.get('RES'))} / SUP {_f(n.get('SUP'))} / "
                f"ACC {', '.join(_f(a) for a in n.get('ACC') or []) or '—'}",
                f"- 偏向：多 {c['bias']['bull']} / 区间 {c['bias']['range']} / 空 {c['bias']['bear']}；"
                f"Risk-on {_f(c.get('risk_on'))} / Risk-off {_f(c.get('risk_off'))}",
                f"- 计划：{line(i)}；RR {_f(c['rr_t1'])}/{_f(c['rr_t2'])}；{c.get('trigger_text') or ''}"
                + ("；⚠️ 磁吸狭窄" if c["narrow_magnet"] else ""),
                f"- 合约：{i.get('contract_label') or '无符合 Δ 0.35–0.55 的合约'}"
                + ("（盘前无报价，价差未校验）" if i.get("contract") and not i["contract"]["liquidity_checked"] else ""),
                "- 分支：" + "；".join(o["label"] + f" {_f(o['entry'])}→{_f(o['tp1'])}/{_f(o['tp2'])}"
                                       for o in i["opportunities"] if o["visible"]),
                "- 开盘：" + " / ".join(i["branches"]), ""]
    out.append("> 仅为结构参考，不构成投资建议。只做买方单腿。")
    return "\n".join(out) + "\n"


def _cap(text: str, limit: int = LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 2] + "…"


def discord_messages(res: dict) -> tuple[str, str]:
    s, by = res["summary"], _by(res["items"])
    idx = [by[k] for k in ("SPXW", "SPY", "QQQ") if k in by and by[k].get("card")]
    m1 = [f"**盘前 GEX · {res['date']}**　成功 {s['ok']}/{s['total']}"
          + (f"　回退 {', '.join(s['fallback'])}" if s["fallback"] else ""),
          f"Regime 正 {s['regime']['POSITIVE']} / 混合 {s['regime']['MIXED']} / 负 {s['regime']['NEGATIVE']}"]
    for i in idx:
        c, n = i["card"], i["nodes"]
        m1.append(f"`{i['symbol']}` {_f(i['spot'])} {REG_CN.get(i['regime']['label'], '—')} · CW {_f(n.get('CALL'))} "
                  f"PW {_f(n.get('PUT'))} FLIP {_f(n.get('FLIP'))} · 偏向 {c['bias']['bull']}/{c['bias']['range']}/{c['bias']['bear']}")
    if s["near_walls"]:
        m1.append("贴墙：" + "，".join(f"{w['symbol']}({w['wall']}{'·区内' if w['in_zone'] else ''})" for w in s["near_walls"][:12]))
    if s["move_top"]:
        m1.append("1DTE 波动前列：" + "，".join(f"{m['symbol']} {_pct(m['move_pct'])}" for m in s["move_top"][:6]))
    if s["failed"]:
        m1.append("失败：" + "，".join(s["failed"]))
    m2 = ["**Top 9**"]
    for title, key in (("🟢 多", "top_long"), ("🔴 空", "top_short"), ("🧲 磁吸", "top_magnet")):
        m2.append(title)
        m2 += [f"· {line(by[x])}" for x in s[key]] or ["· 无"]
    for i in idx:
        c = i["card"]
        m2.append(f"`{i['symbol']}` Risk-on {_f(c.get('risk_on'))} / Risk-off {_f(c.get('risk_off'))}")
    m2.append(f"🚀 {', '.join(s['rocket']) or '无'}　🔻 {', '.join(s['drop']) or '无'}")
    return _cap("\n".join(m1)), _cap("\n".join(m2))
