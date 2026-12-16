"""回放预览：把某日模块 5 的离线回放信号写入 signal_triggers（带 replay_preview 标记），让看板雷达时间线能看到样式。

!!! 仅供预览测试：用放宽后的测试门槛 + 供应商热力图近似的层级位，产生的是「如果门槛这么低会怎样」，不是实盘信号 !!!

用法（在 backend 目录）：
    python scripts/replay_preview_to_board.py --day 2026-12-15                 # 干跑：只打印摘要，不写库
    python scripts/replay_preview_to_board.py --day 2026-12-15 --write         # 写入 signal_triggers + 通知服务重载
    python scripts/replay_preview_to_board.py --clean-preview                  # 一键清理：只删带标记的预览行 + 通知服务重载

标记：uid 以 `replay_preview:` 开头（主键的一部分，清理只按它删），payload 里 replay_preview=true / label="[回放测试]"。
清理只执行 `DELETE FROM signal_triggers WHERE uid LIKE 'replay_preview:%'`，不碰其他表、其他行。
读数据与回放逻辑复用 replay_module5_offline.py（K 线 / flow_live / tod_bucket 只读）；写库只有 signal_triggers 这一张表。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay_module5_offline as rp  # noqa: E402
from app.services.analytics_service import AnalyticsService  # noqa: E402
from app.timeutil import wall_to_utc  # noqa: E402

PREFIX = "replay_preview:"
LABEL = "[回放测试]"
DET = {"5.1 γ挤压": "5.1_gamma_squeeze", "5.2 HIRO背离": "5.2_hiro_divergence", "5.3 Charm钉住": "5.3_charm_pin",
       "5.4 Vanna压降": "5.4_vanna_crush"}
DB = rp.DATA / "db" / "ignition.db"


def notify_reload(url: str) -> str:
    """通知正在运行的服务从 SQLite 重载触发时间线（仅本机；服务没开则忽略）。"""
    try:
        req = urllib.request.Request(url.rstrip("/") + "/api/admin/reload-triggers", method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return f"（服务未响应，重启后会自动按库重载：{type(e).__name__}）"


def clean(url: str, db: Path = DB) -> None:
    con = sqlite3.connect(Path(db).as_posix(), timeout=30)
    try:
        n = con.execute("SELECT COUNT(*) FROM signal_triggers WHERE uid LIKE ?", (PREFIX + "%",)).fetchone()[0]
        con.execute("DELETE FROM signal_triggers WHERE uid LIKE ?", (PREFIX + "%",))
        con.commit()
    finally:
        con.close()
    print(f"已删除 {n} 条回放测试触发（uid 以 {PREFIX} 开头）；其他表与记录未动。")
    print("服务重载：", notify_reload(url))


def build_rows(a) -> tuple[list[tuple], Counter, list[str]]:
    rp.CANCEL_Z, rp.CHEX_PCT, rp.HIRO_Z, rp.FORCE_GAMMA = a.cancel_z, a.chex_pct, a.hiro_z, a.force_gamma
    con_k, con_db = rp.ro(rp.DATA / "klines" / "chart-prices.sqlite"), rp.ro(DB)
    spy = [b for b in rp.rv.rth_bars(rp.load_bars(con_k, "SPY", a.day)) if b.get("volume")]
    dv = rp.bl.bucket_values(spy, lambda b: b["close"] * b["volume"]) if spy else {}
    spy_avg = sum(dv.values()) / len(dv) if dv else None
    rows, cnt, notes = [], Counter(), []
    day0 = int(datetime.fromisoformat(a.day).replace(tzinfo=timezone.utc).timestamp())   # 当日 00:00（wall 标签按 UTC 计）
    for t in [x.strip().upper() for x in a.tickers.split(",") if x.strip()]:
        print(f"[{t}] 回放 …", file=sys.stderr)
        scan = rp.scan_flow(con_db, a.day, t)
        res = rp.replay_ticker(con_k, con_db, a.day, t, spy_avg, scan, modes=("prov",))["prov"]
        evs = [(DET[e["det"]], e["mod"], e["sig"]) for e in res.events]
        tb = {x["time"]: x["close"] for x in rp.rv.rth_bars(rp.load_bars(con_k, t, a.day))}
        def spot_at(ts, tb=tb):
            w = int(ts.astimezone(rp.ET).replace(tzinfo=rp.timezone.utc).timestamp()) // 60 * 60 + 60
            return tb.get(w) or tb.get(w - 60)
        wh = rp.replay_whales(a.day, t, scan, spot_at)
        evs += [("5.4_whale_sweep", w["mod"], w["sig"]) for w in wh["signals"]["relaxed"]]
        for det, mod, s in evs:
            wall = 9 * 3600 + 30 * 60 + (mod + 1) * 60
            ts = int(wall_to_utc(day0 + wall))
            label, value = AnalyticsService._key_of(det, s)
            price = next((s[k] for k in ("entry_ref", "wall", "pin_strike") if isinstance(s.get(k), (int, float))), None)
            payload = dict(s, replay_preview=True, label=LABEL, preview_thresholds={
                "TOD_MIN_SAMPLES": 2, "cancel_z_min": a.cancel_z, "chex_pct": a.chex_pct, "hiro_z_min": a.hiro_z,
                "ignore_gamma_gate": a.force_gamma}, _last_ts=ts, _hits=1)
            module = det.split("_", 1)[0]
            uid = f"{PREFIX}{det}:{mod}"
            rows.append((t, a.day, ts, uid, module, det, s["signal"], s.get("direction"), label, value, price,
                         json.dumps(payload, default=float, ensure_ascii=False)))
            cnt[(t, module if det != "5.4_whale_sweep" else "5.4 鲸鱼")] += 1
            notes.append(f"  {rp.hhmm(wall)} ET  {t}  {module}  {s['signal']}  {label} {value if value is not None else '—'}  @{price}")
    return rows, cnt, notes


def main() -> None:
    ap = argparse.ArgumentParser(description="模块 5 回放预览信号 → signal_triggers（带 replay_preview 标记）")
    ap.add_argument("--day", default="2026-12-15")
    ap.add_argument("--tickers", default="SPX,SPY,QQQ")
    ap.add_argument("--cancel-z", type=float, default=-9.0, help="5.1 盘口 Z 门槛（预览默认 -9 ≈ 不设限；规格 2.0）")
    ap.add_argument("--chex-pct", type=float, default=0.0, help="5.3 CHEX 分位（预览默认 0；规格 80）")
    ap.add_argument("--hiro-z", type=float, default=1.5, help="5.1 HIRO Z 门槛（预览默认 1.5；规格 2.5）")
    ap.add_argument("--force-gamma", dest="force_gamma", action="store_true", default=True,
                    help="预览：忽略 Gamma 结构闸门（默认开；--no-force-gamma 关闭）")
    ap.add_argument("--no-force-gamma", dest="force_gamma", action="store_false")
    ap.add_argument("--write", action="store_true", help="真正写入 signal_triggers（默认干跑）")
    ap.add_argument("--clean-preview", action="store_true", help="只删除带 replay_preview 标记的触发行，然后退出")
    ap.add_argument("--url", default="http://127.0.0.1:8765")
    ap.add_argument("--db", default=str(DB), help="signal_triggers 所在库（默认正式库；测试时指向临时副本）")
    a = ap.parse_args()
    if a.clean_preview:
        return clean(a.url, Path(a.db))
    rows, cnt, notes = build_rows(a)
    print(f"回放预览 {a.day} · 测试门槛：TOD_MIN_SAMPLES=2，5.1 盘口 Z≥{a.cancel_z:g}、HIRO Z≥{a.hiro_z:g}，"
          f"5.3 CHEX≥P{a.chex_pct:g}，忽略 Gamma 结构闸门={a.force_gamma}")
    print(f"应触发信号 {len(rows)} 条：" + ("；".join(f"{t} {m} ×{n}" for (t, m), n in sorted(cnt.items())) or "无"))
    print("\n".join(notes))
    if not a.write:
        print("（干跑：未写库。加 --write 写入；清理用 --clean-preview）")
        return
    con = sqlite3.connect(Path(a.db).as_posix(), timeout=30)
    try:
        con.executemany("INSERT OR IGNORE INTO signal_triggers(ticker,day,ts,uid,module,detector,signal,direction,"
                        "key_label,key_value,price,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
    finally:
        con.close()
    print(f"已写入 {len(rows)} 条（uid 前缀 {PREFIX}）。服务重载：", notify_reload(a.url))


if __name__ == "__main__":
    main()
