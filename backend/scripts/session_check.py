"""收盘自检：python scripts/session_check.py [YYYY-MM-DD] [--json]
核对当日 K 线 / 逐笔缺失分钟与运行指标，判定能否计入样本外。只读打开数据库，0 units。退出码：0 合格，1 不合格，2 未定 / 非交易日。"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402
from app.services.session_health import format_report, last_trading_day, offline_report  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("day", nargs="?", default=None, help="默认最近一个交易日")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    r = offline_report(get_settings(), a.day or last_trading_day())
    print(json.dumps(r, ensure_ascii=False, indent=1) if a.json else format_report(r))
    sys.exit({True: 0, False: 1, None: 2}[r["qualified"]])
