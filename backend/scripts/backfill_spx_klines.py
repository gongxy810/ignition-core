"""SPX 分钟缺口扫描与 Yahoo Finance 补齐。默认只扫描，--run 只插缺失行。"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402
from app.services.spx_gap_fill import SYMBOL, session_minutes, ranges, fetch_yahoo


def scan(prices: Path, since: str | None = None, days: list[str] | None = None) -> list[dict]:
    with closing(sqlite3.connect(f"file:{prices.as_posix()}?mode=ro", uri=True)) as db:
        have_days = [r[0] for r in db.execute("SELECT DISTINCT day FROM prices WHERE symbol=? ORDER BY day", (SYMBOL,))]
        targets = days or [d for d in have_days if not since or d >= since]
        out = []
        for d in targets:
            want = session_minutes(d)
            if not want:
                continue
            got = {r[0] for r in db.execute("SELECT ts FROM prices WHERE symbol=? AND day=?", (SYMBOL, d))}
            miss = [t for t in want if t not in got]
            out.append({"day": d, "expected": len(want), "have": len(want) - len(miss), "missing": len(miss),
                        "missing_ranges": ranges(miss)})
        return out


def write_missing(prices: Path, day: str, rows: list[dict]) -> int:
    """只插缺的分钟（INSERT OR IGNORE），已有的一律不动。返回新写入行数。"""
    for attempt in range(4):
        try:
            with closing(sqlite3.connect(prices, timeout=60)) as db:
                before = db.total_changes
                db.executemany("INSERT OR IGNORE INTO prices(symbol,day,ts,payload) VALUES (?,?,?,?)",
                               [(SYMBOL, day, r["time"], json.dumps(r)) for r in rows])
                db.commit()
                return db.total_changes - before
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or attempt == 3:
                raise
            time.sleep(3 + attempt * 5)
    return 0


def main(argv: list[str] | None = None) -> int:
    for f in (sys.stdout, sys.stderr):
        try:
            f.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scan", action="store_true", help="只扫描与估算，不发请求")
    ap.add_argument("--run", action="store_true", help="拉取并补写")
    ap.add_argument("--since", help="只看该日（含）之后")
    ap.add_argument("--days", help="逗号分隔的日子")
    ap.add_argument("--max-days", "--max-units", type=int, default=20)
    ap.add_argument("--prices", type=Path)
    ap.add_argument("--ledger", type=Path, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    s = get_settings()
    prices = a.prices or s.chart_prices_path
    days = a.days.split(",") if a.days else None

    rep = scan(prices, a.since, days)
    gaps = [r for r in rep if r["missing"]]
    print(f"SPX 常规时段缺口扫描（{prices}）：")
    for r in rep:
        flag = "" if not r["missing"] else f"  缺 {r['missing']} 分钟：{', '.join(r['missing_ranges'][:6])}" + \
            (" …" if len(r["missing_ranges"]) > 6 else "")
        print(f"  {r['day']}  应有 {r['expected']}  已有 {r['have']}{flag}")
    if not a.run or a.scan or not gaps:
        return 0
    if not s.SPX_YAHOO_ENABLED or len(gaps) > a.max_days:
        print("Yahoo 已关闭或缺口天数超过 --max-days")
        return 2
    failed = False
    for day in dict.fromkeys(r["day"] for r in gaps):
        try:
            rows = asyncio.run(fetch_yahoo(day, set(session_minutes(day)), datetime.now(timezone.utc)))
        except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError, AttributeError) as exc:
            print(day, type(exc).__name__)
            failed = True
            continue
        print(day, "新补", write_missing(prices, day, rows))
        time.sleep(1.2)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
