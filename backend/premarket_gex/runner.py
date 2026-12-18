"""独立运行：python -m premarket_gex.runner --dry-run [--out DIR] [--symbols SPY,QQQ]

--dry-run：抓取 + 计算 + 写 json / md / txt，不推 Discord（默认就是 dry-run；要真推须显式 --push）。
独立进程自己连 OpenD（与 8765 不共享进程内限频器），所以只读 K 线库（SPX 基差），不写任何 data/ 正式库。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from app.config import get_settings
from app.timeutil import ET
from premarket_gex import discord_pusher, engine, report
from premarket_gex.fetcher import Fetcher
from premarket_gex.service import out_dir, persist


def ro_bars(db: Path):
    """只读打开 K 线库（mode=ro），返回 bars_fn(symbol, day)。"""
    if not db.exists():
        return lambda sym, day: []
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, check_same_thread=False)

    def bars(sym: str, day: str):
        rows = con.execute("SELECT payload FROM prices WHERE symbol=? AND day=? ORDER BY ts", (sym.upper(), day)).fetchall()
        return [json.loads(r[0]) for r in rows]
    return bars


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="premarket_gex.runner")
    ap.add_argument("--dry-run", action="store_true", help="不推 Discord（默认）")
    ap.add_argument("--push", action="store_true", help="真推 Discord（需要 .env 里的 Webhook）")
    ap.add_argument("--out", type=Path, default=None, help="输出目录（默认 data/premarket）")
    ap.add_argument("--symbols", default="", help="只跑这些标的，逗号分隔")
    ap.add_argument("--pace", type=float, default=3.1, help="期权链请求间隔秒")
    a = ap.parse_args(argv)
    s = get_settings()
    wl = engine.load_watchlist()
    if a.symbols:
        want = {x.strip().upper() for x in a.symbols.split(",") if x.strip()}
        wl = [w for w in wl if w["symbol"] in want]
    import moomoo as sdk
    from app.sources.moomoo_source import MoomooSource
    MoomooSource._quiet_sdk_log()
    ctx = sdk.OpenQuoteContext(host=s.OPEND_HOST, port=s.OPEND_PORT)
    try:
        f = Fetcher(ctx, sdk, s, now_fn=lambda: datetime.now(ET), pace_s=a.pace)
        res = engine.run_once(f, s, bars_fn=ro_bars(s.chart_prices_path), watchlist=wl)
    finally:
        ctx.close()
    res["mode"] = "dry-run" if not a.push else "cli"
    paths = persist(res, a.out or out_dir(s))
    sm = res["summary"]
    print(f"完成 {sm['ok']}/{sm['total']}，耗时 {res['elapsed_s']} s，OpenD 调用 {res['calls']}")
    print(f"失败：{sm['failed'] or '无'}；回退：{sm['fallback'] or '无'}；TV 配置校验：{res['tv_errors'] or '通过'}")
    for k, p in paths.items():
        print(f"  {k}: {p}")
    m1, m2 = report.discord_messages(res)
    print(f"Discord 消息长度：{len(m1)} / {len(m2)}")
    if a.push and not a.dry_run:
        r = discord_pusher.push(s.DISCORD_PREMARKET_WEBHOOK_URL, m1, m2, [paths["md"], paths["txt"]])
        print(f"Discord：{r}")
    return 0 if sm["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
