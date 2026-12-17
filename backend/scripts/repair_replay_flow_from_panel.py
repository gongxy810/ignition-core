"""用当日实盘归档（data/cache/flow_panel）补齐回放缓存里缺失的期权流分钟序列（2026-12-15 事故的修复命令）。

用法（在 backend 目录；先干跑，确认差异再 --apply；建议收盘后、重启服务前执行）：
    .\\.venv\\Scripts\\python.exe scripts\\repair_replay_flow_from_panel.py --day 2026-12-15              # 干跑：只读，打印对比
    .\\.venv\\Scripts\\python.exe scripts\\repair_replay_flow_from_panel.py --day 2026-12-15 --apply      # 写回（先备份）
    .\\.venv\\Scripts\\python.exe scripts\\repair_replay_flow_from_panel.py --day 2026-12-15 --tickers SPY QQQ SPX --data-root <临时副本>

安全：
- 只读 data/cache/flow_panel/{日}/{T}.json；只写 data/cache/replay/{日}/{T}.json（派生缓存，可随时删除重算），不碰 ignition.db / .env / 今日实盘数据。
- --apply 之前原文件先复制为 {T}.json.bak-prepatch（已有备份则不覆盖）；归档必须 complete=true，且开盘头几分钟的 NCP/NPP 与旧缓存一致、旧缓存的分钟基本都在归档里才写。
- 运行中的服务不会热加载：重启后（或下次回放加载）生效。signals 段仍是旧流算的，不重算。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.engine.flow_repair import RepairError, overlap_error, rebuild_flow  # noqa: E402

HEAD_TOL_USD = 1_000.0   # 开盘头几分钟 NCP / NPP 允许的最大偏差（两边同一权利金口径，仅舍入）


def repair_one(data_root: Path, day: str, t: str, apply: bool) -> dict:
    arch_p = data_root / "cache" / "flow_panel" / day / f"{t}.json"
    rp_p = data_root / "cache" / "replay" / day / f"{t}.json"
    if not arch_p.is_file() or not rp_p.is_file():
        return {"ticker": t, "ok": False, "why": "缺归档或回放缓存文件"}
    arch = json.loads(arch_p.read_text(encoding="utf-8"))
    if not arch.get("complete") or not arch.get("cols"):
        return {"ticker": t, "ok": False, "why": "归档不完整（complete=false），拒绝使用"}
    cache = json.loads(rp_p.read_text(encoding="utf-8"))
    old = cache.get("flow") or {}
    try:
        new = rebuild_flow(old, arch["cols"])
    except RepairError as e:
        return {"ticker": t, "ok": False, "why": str(e)}
    chk = overlap_error(old, new)
    rep = {"ticker": t, "ok": True, "old_points": len(old.get("series") or []), "new_points": len(new["series"]),
           "old_total_usd": (old.get("hiro") or {}).get("total_usd"), "new_total_usd": new["hiro"]["total_usd"], "overlap": chk, "applied": False}
    if chk["head_excess_diff_usd"] is None or chk["head_excess_diff_usd"] > HEAD_TOL_USD:
        return {**rep, "ok": False, "why": f"开盘头几分钟 NCP/NPP 与归档不一致（{chk['head_excess_diff_usd']}），映射可疑，不写"}
    if chk["old_minutes_missing_in_new"] > 5:
        return {**rep, "ok": False, "why": f"旧缓存有 {chk['old_minutes_missing_in_new']} 个分钟不在归档里，归档可能不是同一天 / 同一标的，不写"}
    if apply:
        bak = rp_p.with_name(rp_p.name + ".bak-prepatch")
        if not bak.exists():
            shutil.copy2(rp_p, bak)
        cache["flow"] = new
        tmp = rp_p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, default=float), encoding="utf-8")
        tmp.replace(rp_p)
        rep["applied"] = True
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--day", required=True)
    ap.add_argument("--tickers", nargs="+", default=["SPY", "QQQ", "SPX"])
    ap.add_argument("--data-root", type=Path, default=ROOT / "data")
    ap.add_argument("--apply", action="store_true", help="写回回放缓存（默认只干跑）")
    a = ap.parse_args(argv)
    bad = 0
    for t in a.tickers:
        r = repair_one(a.data_root, a.day, t.upper(), a.apply)
        bad += not r["ok"]
        print(json.dumps(r, ensure_ascii=False))
    print("完成：" + ("已写回（原文件备份为 *.bak-prepatch），重启服务后生效" if a.apply and not bad else "干跑，未写入任何文件"))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
