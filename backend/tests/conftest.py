"""测试隔离：总纲「一.5」。所有测试用临时目录里的小型数据副本 + 随机端口，0 units，不碰正式 data/。

副本来源：以只读方式（mode=ro）从正式 chart-prices.sqlite 抽取少量行、复制少量 spot_1m parquet。
会话级守卫：测试前后对正式 data/ 下所有文件的 (大小, mtime) 做快照，有任何变化即判失败。
"""
from __future__ import annotations

import shutil
import sqlite3
import threading
import types
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT, SENTINEL_NAME, Settings

REAL_DATA = PROJECT_ROOT / "data"
SAMPLE_DAY = "2026-12-10"
LAKE_ONLY_DAY = "2026-12-09"  # 构造副本时故意不放进 sqlite，用来测 lake 回退


# ---------------- 合成数据（仓库克隆 / CI 里没有真实 data/ 时使用）----------------


def _day_epoch(day: str) -> int:
    """当日 00:00 的 epoch（ET 挂钟，以 UTC 标注）。"""
    import calendar
    import datetime as _dt
    return calendar.timegm(_dt.date.fromisoformat(day).timetuple())


def _history_days(n: int = 40) -> list[str]:
    """SAMPLE_DAY 之前的 n 个工作日（跳过 LAKE_ONLY_DAY：它必须只存在于 lake 里）。感恩节不是交易日，也跳过。"""
    import datetime as _dt
    d, out = _dt.date.fromisoformat(SAMPLE_DAY), []
    while len(out) < n:
        d -= _dt.timedelta(days=1)
        if d.weekday() < 5 and d.isoformat() not in (LAKE_ONLY_DAY, "2026-11-26"):
            out.append(d.isoformat())
    return out


def _synthetic_bars(sym: str, day: str) -> list[dict]:
    """确定性的 09:31–16:00 分钟线（390 根，分钟末标注）。SPX 无成交量（None），其余有量。"""
    import math
    base = {"SPY": 720.0, "QQQ": 620.0, "SPX": 7200.0}[sym]
    t0, out, px = _day_epoch(day), [], base
    for i, m in enumerate(range(9 * 60 + 31, 16 * 60 + 1)):
        o = px
        c = round(o + base * 0.0004 * math.sin(i / 17.0) + base * 0.00005 * ((i * 7919) % 13 - 6) / 6, 4)
        out.append({"time": t0 + m * 60, "time_str": f"{m // 60:02d}:{m % 60:02d}",
                    "price_source": "Nightwatch SPX cash" if sym == "SPX" else "Moomoo OpenD",
                    "volume": None if sym == "SPX" else 1000 + (i * 37) % 900,
                    "open": round(o, 4), "high": round(max(o, c) + base * 0.0001, 4), "low": round(min(o, c) - base * 0.0001, 4), "close": c})
        px = c
    return out


def _synthetic_sample_rows() -> list[tuple]:
    import json
    rows = [(sym, SAMPLE_DAY, b["time"], json.dumps(b)) for sym in ("SPY", "SPX", "QQQ") for b in _synthetic_bars(sym, SAMPLE_DAY)]
    for day in _history_days():  # 波动率锥 / 基线等需要较长的日线历史
        rows += [(sym, day, b["time"], json.dumps(b)) for sym in ("SPY", "SPX") for b in _synthetic_bars(sym, day)]
    return rows


def _write_synthetic_lake(root: Path, sym: str) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq
    bars = _synthetic_bars(sym, LAKE_ONLY_DAY)
    d = root / "lake" / f"session_date_et={LAKE_ONLY_DAY}" / f"symbol={sym}" / "dataset=spot_1m"
    d.mkdir(parents=True)
    rows = [{**b, "vwap": b["close"]} for b in bars]
    pq.write_table(pa.Table.from_pylist(rows), d / "part-000.parquet")


def _fingerprint(root: Path) -> dict:
    return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


@pytest.fixture(scope="session", autouse=True)
def real_data_untouched():
    before = _fingerprint(REAL_DATA) if REAL_DATA.is_dir() else {}
    yield
    after = _fingerprint(REAL_DATA) if REAL_DATA.is_dir() else {}
    assert before == after, "测试改动了正式 data/ 目录！"


@pytest.fixture(scope="session")
def chart_copy(tmp_path_factory) -> Path:
    """先把正式库文件（连同 -wal，若有）复制到临时目录，之后只从副本读：
    直接只读打开正式 WAL 库也会让 SQLite 在 data/ 里建 -wal/-shm，违反隔离。"""
    src = REAL_DATA / "klines" / "chart-prices.sqlite"
    if not src.exists():  # 没有真实数据（CI / 干净克隆）：落一份合成库，测试逻辑不变
        synth = tmp_path_factory.mktemp("synthetic") / src.name
        con = sqlite3.connect(synth)
        con.execute("CREATE TABLE prices(symbol TEXT, day TEXT, ts INTEGER, payload TEXT, PRIMARY KEY(symbol,ts))")
        con.executemany("INSERT INTO prices VALUES(?,?,?,?)", _synthetic_sample_rows())
        con.commit()
        con.close()
        return synth
    tmp = tmp_path_factory.mktemp("src_copy") / src.name
    shutil.copy2(src, tmp)
    wal = src.with_name(src.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        shutil.copy2(wal, tmp.with_name(tmp.name + "-wal"))
    return tmp


@pytest.fixture(scope="session")
def sample_rows(chart_copy) -> list[tuple]:
    con = sqlite3.connect(chart_copy)
    try:
        return con.execute("SELECT symbol,day,ts,payload FROM prices WHERE day=? AND symbol IN ('SPY','SPX','QQQ')",
                           (SAMPLE_DAY,)).fetchall()
    finally:
        con.close()


@pytest.fixture
def data_root(tmp_path: Path, sample_rows) -> Path:
    root = tmp_path / "data"
    for d in ("db", "klines", "lake", "archive/raw"):
        (root / d).mkdir(parents=True)
    (root / SENTINEL_NAME).touch()
    con = sqlite3.connect(root / "klines" / "chart-prices.sqlite")
    con.execute("CREATE TABLE prices(symbol TEXT, day TEXT, ts INTEGER, payload TEXT, PRIMARY KEY(symbol,ts))")
    con.executemany("INSERT INTO prices VALUES(?,?,?,?)", sample_rows)
    con.commit()
    con.close()
    sqlite3.connect(root / "db" / "ignition.db").close()
    for sym in ("SPY", "SPX"):
        rel = Path(f"session_date_et={LAKE_ONLY_DAY}") / f"symbol={sym}" / "dataset=spot_1m"
        src = REAL_DATA / "lake" / rel
        if src.is_dir():
            shutil.copytree(src, root / "lake" / rel)
        elif not REAL_DATA.is_dir():
            _write_synthetic_lake(root, sym)
    return root


@pytest.fixture
def settings(data_root: Path) -> Settings:
    return Settings(_env_file=None, DATA_ROOT=data_root, SQLITE_PATH=data_root / "db" / "ignition.db",
                    CHART_PRICES_PATH=data_root / "klines" / "chart-prices.sqlite", LAKE_DIR=data_root / "lake",
                    RAW_DIR=data_root / "archive" / "raw", TICKERS="SPX,SPY,QQQ,NVDA", MOOMOO_CODE_MAP="SPX:-",
                    MOOMOO_ENABLED=False, NIGHTWATCH_ENABLED=False, DEALER_GEX_API_KEY="",
                    OPEND_HOST="127.0.0.1", OPEND_PORT=1, SQLITE_CHECKPOINT_INTERVAL_S=3600,
                    # 0 units 保险：测试默认不调度 dealer-gex，且 REST 基址指向本机不可达端口（绝不打真实夜航社）
                    DEALER_GEX_TICKERS="", DEALER_GEX_API_URL="http://127.0.0.1:9/v1", EVENT_DATES="",
                    # 扫描池默认为空：端到端测试在真实盘中时间运行时也不会调度扫描器的 dealer-gex
                    SCANNER_TICKERS="", SPX_YAHOO_ENABLED=False, HEATMAP_ENABLED=False, HEATMAP_WATCHLIST_TICKERS="", STREAM_OPTION_QUOTES_ENABLED=False)


# ---------------- 假 Moomoo SDK（不连任何真实服务）----------------
class _HandlerBase:
    def on_recv_rsp(self, rsp):
        return 0, rsp


class FakeCtx:
    def __init__(self):
        self.handlers, self.subscribed, self.closed, self.healthy = [], None, False, True

    def set_handler(self, h):
        self.handlers.append(h)

    def subscribe(self, codes, types_, subscribe_push=False, extended_time=False):
        self.subscribed = (list(codes), list(types_), subscribe_push)
        return 0, None

    def get_global_state(self):
        return (0, {}) if self.healthy else (-1, "down")

    def close(self):
        self.closed = True

    def push(self, kind: str, rows: list[dict]):
        """在独立线程里触发回调，模拟 SDK 推送线程。"""
        base = {"kline": FAKE_SDK.CurKlineHandlerBase, "quote": FAKE_SDK.StockQuoteHandlerBase,
                "ticker": FAKE_SDK.TickerHandlerBase}[kind]
        h = next(h for h in self.handlers if isinstance(h, base))
        th = threading.Thread(target=h.on_recv_rsp, args=(rows,))
        th.start()
        th.join()


FAKE_SDK = types.SimpleNamespace(
    RET_OK=0,
    SubType=types.SimpleNamespace(QUOTE="QUOTE", K_1M="K_1M", TICKER="TICKER"),
    KLType=types.SimpleNamespace(K_1M="K_1M"),
    CurKlineHandlerBase=type("CurKlineHandlerBase", (_HandlerBase,), {}),
    StockQuoteHandlerBase=type("StockQuoteHandlerBase", (_HandlerBase,), {}),
    TickerHandlerBase=type("TickerHandlerBase", (_HandlerBase,), {}),
)
