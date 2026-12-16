"""阶段 1 底座测试：配置 / 数据根 / SQLite 锁隔离 / K 线读写 / Parquet 原子写 / 总线 / 数据源路由。"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time

import pyarrow as pa
import pytest

from app.bus import Hub
from app.config import DataRootError, PROJECT_ROOT, SENTINEL_NAME, Settings, check_data_root
from app.db.sqlite_store import SqliteStore
from app.sources.nightwatch import BudgetExhausted, ForbiddenEndpoint, NightwatchClient
from app.sources.router import CAPABILITIES, NIGHTWATCH, SourceRouter, SourceState
from app.storage.klines import KlineStore
from app.storage.parquet_io import atomic_write_table
from app.timeutil import wall_to_utc
from tests.conftest import LAKE_ONLY_DAY, SAMPLE_DAY


# ---------------- 配置 ----------------
def test_real_env_paths_point_to_new_layout():
    if not (PROJECT_ROOT / ".env").is_file() or not (PROJECT_ROOT / "data").is_dir():
        pytest.skip("本机没有 .env / data/（干净克隆或 CI），跳过对真实布局的检查")
    s = Settings()  # 读真实 .env，只读不写
    assert s.sqlite_path == (PROJECT_ROOT / "data/db/ignition.db").resolve()
    assert s.chart_prices_path == (PROJECT_ROOT / "data/klines/chart-prices.sqlite").resolve()
    assert s.lake_dir == (PROJECT_ROOT / "data/lake").resolve()
    assert s.OPEND_HOST == "127.0.0.1" and s.OPEND_PORT == 11111
    assert s.TICKERS[:3] == ["SPX", "SPY", "QQQ"]
    check_data_root(s)  # 正式数据根合格


def test_tickers_and_code_map(settings):
    assert settings.TICKERS == ["SPX", "SPY", "QQQ", "NVDA"]
    assert settings.moomoo_code("SPX") is None
    assert settings.moomoo_code("NVDA") == "US.NVDA"
    s2 = Settings(_env_file=None, MOOMOO_CODE_MAP="SPX:US..SPX")
    assert s2.moomoo_code("SPX") is None  # 指数代码一律不向 OpenD 请求


def test_data_root_requires_sentinel_and_never_mkdirs(settings, data_root):
    check_data_root(settings)
    (data_root / SENTINEL_NAME).unlink()
    with pytest.raises(DataRootError, match="哨兵"):
        check_data_root(settings)
    missing = data_root.parent / "nope"
    s = Settings(_env_file=None, DATA_ROOT=missing, SQLITE_PATH=missing / "db/x.db", LAKE_DIR=missing / "lake")
    with pytest.raises(DataRootError):
        check_data_root(s)
    assert not missing.exists()
    with pytest.raises(FileNotFoundError):
        SqliteStore(missing / "db" / "x.db").start()
    assert not missing.exists()


# ---------------- SQLite 锁隔离 ----------------
def test_store_pragmas_and_batching(tmp_path):
    st = SqliteStore(tmp_path / "t.db", checkpoint_interval_s=3600).start()
    try:
        st.submit_sql("CREATE TABLE t(i INTEGER)").result(5)
        futs = [st.submit_sql("INSERT INTO t VALUES(?)", (i,)) for i in range(2000)]
        for f in futs:
            f.result(10)
        assert st.query("SELECT count(*) n FROM t")[0]["n"] == 2000
        assert st.stats.batches < 2000 and st.stats.max_batch > 1  # 合批生效
        modes = st.submit(lambda c: (c.execute("PRAGMA journal_mode").fetchone()[0],
                                     c.execute("PRAGMA wal_autocheckpoint").fetchone()[0],
                                     c.execute("PRAGMA synchronous").fetchone()[0])).result(5)
        assert modes == ("wal", 0, 1)
        assert st.checkpoint_passive() is not None
    finally:
        st.close()
    assert st.stats.last_checkpoint is not None  # 关闭时 TRUNCATE
    assert (tmp_path / "t.db-wal").stat().st_size == 0


def test_failed_job_does_not_poison_batch(tmp_path):
    st = SqliteStore(tmp_path / "t.db", checkpoint_interval_s=3600, batch_window_ms=200).start()
    try:
        st.submit_sql("CREATE TABLE t(i INTEGER PRIMARY KEY)").result(5)
        a = st.submit_sql("INSERT INTO t VALUES(1)")
        b = st.submit_sql("INSERT INTO t VALUES(1)")  # 主键冲突
        c = st.submit_sql("INSERT INTO t VALUES(2)")
        a.result(5), c.result(5)
        with pytest.raises(sqlite3.IntegrityError):
            b.result(5)
        assert [r["i"] for r in st.query("SELECT i FROM t ORDER BY i")] == [1, 2]
    finally:
        st.close()


async def test_slow_write_never_blocks_loop_or_readers(tmp_path):
    st = SqliteStore(tmp_path / "t.db", checkpoint_interval_s=3600).start()
    try:
        await st.execute(lambda c: (c.execute("CREATE TABLE t(i)"), c.execute("INSERT INTO t VALUES(1)")))
        started = threading.Event()

        def slow(c):  # 在写事务里持锁 1.5 s
            c.execute("INSERT INTO t VALUES(2)")
            started.set()
            time.sleep(1.5)

        fut = st.submit(slow)
        await asyncio.to_thread(started.wait, 5)
        t0 = time.perf_counter()
        rows = await st.aquery("SELECT count(*) n FROM t")  # WAL：读不等写
        read_ms = (time.perf_counter() - t0) * 1000
        lags = []
        for _ in range(10):
            t1 = time.perf_counter()
            await asyncio.sleep(0.01)
            lags.append((time.perf_counter() - t1 - 0.01) * 1000)
        assert rows[0]["n"] == 1 and read_ms < 300, read_ms
        assert max(lags) < 50, lags
        await asyncio.wrap_future(fut)
        assert (await st.aquery("SELECT count(*) n FROM t"))[0]["n"] == 2
    finally:
        st.close()


# ---------------- K 线 ----------------
def _kstore(settings):
    st = SqliteStore(settings.chart_prices_path, checkpoint_interval_s=3600).start()
    return st, KlineStore(st, settings.lake_dir)


def test_klines_from_sqlite_and_volume_semantics(settings):
    st, ks = _kstore(settings)
    try:
        spy = ks.bars("SPY", SAMPLE_DAY)
        assert len(spy) > 300 and spy[0]["src"] == "sqlite"
        assert all(isinstance(b["volume"], int) for b in spy)
        assert any(b["volume"] > 0 for b in spy)
        assert [b["time"] for b in spy] == sorted(b["time"] for b in spy)
        assert spy[0]["ts_utc"] == wall_to_utc(spy[0]["time"])
        spx = ks.bars("SPX", SAMPLE_DAY)
        assert spx and all(b["volume"] is None for b in spx)  # SPX 无量：None，不是 0
        assert SAMPLE_DAY in ks.days("SPY") and LAKE_ONLY_DAY in ks.days("SPY")
    finally:
        st.close()


def test_klines_fall_back_to_lake(settings):
    st, ks = _kstore(settings)
    try:
        bars = ks.bars("SPY", LAKE_ONLY_DAY)
        if not bars:
            pytest.skip("正式 lake 缺 12-09 SPY spot_1m")
        assert bars[0]["src"] == "lake" and any((b["volume"] or 0) > 0 for b in bars)
        assert ks.bars("NVDA", SAMPLE_DAY) == []  # 无数据的标的：空，不报错
    finally:
        st.close()


def test_kline_upsert_roundtrip(settings):
    st, ks = _kstore(settings)
    try:
        bar = {"time": 1796918400, "time_str": "16:00", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": None,
               "price_source": "test"}
        ks.upsert("NVDA", "2026-12-10", bar).result(5)
        got = ks.bars("NVDA", "2026-12-10")
        assert len(got) == 1 and got[0]["volume"] is None and got[0]["close"] == 1.5
        ks.upsert("NVDA", "2026-12-10", {**bar, "volume": 42}).result(5)
        assert ks.bars("NVDA", "2026-12-10")[0]["volume"] == 42
    finally:
        st.close()


# ---------------- Parquet 原子写 ----------------
def test_parquet_atomic_write_retry_and_fallback(data_root):
    lake = data_root / "lake"
    tbl = pa.table({"a": [1, 2, 3]})
    target = lake / "session_date_et=2099-01-01" / "symbol=SPY" / "dataset=x" / "part-000.parquet"
    assert atomic_write_table(tbl, target, lake_root=lake) == target

    calls, sleeps = {"n": 0}, []

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(32, "locked")
        os.replace(src, dst)

    assert atomic_write_table(tbl, target, lake_root=lake, _replace=flaky, _sleep=sleeps.append) == target
    assert len(sleeps) == 2

    def locked(src, dst):
        if dst == target:
            raise PermissionError(5, "denied")
        os.replace(src, dst)

    out = atomic_write_table(tbl, target, lake_root=lake, _replace=locked, _sleep=lambda s: None)
    assert out.name == "part-001.parquet" and out.exists()  # 不丢数据
    assert not list(target.parent.glob("*.tmp"))
    with pytest.raises(ValueError):
        atomic_write_table(tbl, data_root / "elsewhere.parquet", lake_root=lake)


# ---------------- 总线 ----------------
async def test_hub_keep_latest_and_lossless():
    hub = Hub(max_events=3)
    sub = hub.subscribe({"quote:*", "trade:SPY"})
    for i in range(100):
        hub.publish("quote:SPY", i)
    hub.publish("quote:QQQ", "q")
    hub.publish("bar:SPY", "ignored")
    for i in range(5):
        hub.publish("trade:SPY", i, lossless=True)
    batch = await sub.next_batch(0.1)
    assert batch == [2, 3, 4, 99, "q"] and sub.dropped == 2
    late = hub.subscribe({"quote:SPY"})
    assert await late.next_batch(0.1) == [99]  # 新订阅者立刻拿到最新快照
    assert await sub.next_batch(0.05) == []


# ---------------- 数据源路由 / 夜航社守卫 ----------------
def test_router_priorities_and_moc():
    for cap in ("option_chain", "option_quote", "option_greeks"):
        assert NIGHTWATCH not in CAPABILITIES[cap]
    r = SourceRouter({"moomoo": SourceState("moomoo", True, "connected"),
                      "nightwatch": SourceState("nightwatch", True, "connected")})
    assert r.resolve("quote")["source"] == "moomoo"
    assert r.resolve("option_chain", ticker_has_moomoo=False)["status"] == "unavailable"
    assert r.resolve("kline_1m", ticker_has_moomoo=False)["source"] == "local"
    assert r.resolve("dealer_gex")["source"] == "nightwatch"
    assert r.resolve("moc_imbalance")["status"] == "no_source"
    r.states["moomoo"].status = "unreachable"
    assert r.resolve("quote")["status"] == "unavailable"


async def test_nightwatch_guard_and_budget(settings):
    import httpx
    hits = []
    transport = httpx.MockTransport(lambda req: (hits.append(req.url.path), httpx.Response(200, json={"ok": 1}))[1])
    s = settings.model_copy(update={"NIGHTWATCH_ENABLED": True, "DEALER_GEX_API_KEY": "x", "NIGHTWATCH_MAX_UNITS": 1})
    from datetime import datetime
    from app.timeutil import ET
    nw = NightwatchClient(s, transport=transport, now_fn=lambda: datetime(2026, 12, 10, 11, tzinfo=ET))
    try:
        for p in ("/option-chain/SPY", "/options/chain", "/contracts", "/option_quotes", "/greeks/SPY", "/expirations"):
            with pytest.raises(ForbiddenEndpoint):
                await nw.get(p)
        assert await nw.get("/dealer-gex/live", {"symbol": "SPX"}) == {"ok": 1}
        with pytest.raises(BudgetExhausted):
            await nw.get("/dealer-gex/live")
        assert hits == ["/v1/dealer-gex/live"]  # 被拒路径一次都没发出去
    finally:
        await nw.aclose()
