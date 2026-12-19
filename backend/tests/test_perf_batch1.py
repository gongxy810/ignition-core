"""性能第一批回归：WAL 读闸门、has_sweep 列迁移、订单流非核心按需加载、启动回放旁路、逐笔簿 / 异动扫描快照。临时库，0 units。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.bus import Hub
from app.db.sqlite_store import SqliteStore
from app.services import orderflow_service as of
from app.services.orderflow_service import OrderflowService, ensure_flow_schema, migrate_has_sweep, sweep_ready_from
from app.services.tape_service import TapeService
from app.services.uoa_service import UoaService
from app.timeutil import ET
from tests.test_warmup import DAY, _Replay, _insert, _row


# ---------------- WAL：读闸门让紧急 checkpoint 能复位 ----------------
def test_emergency_checkpoint_resets_wal_while_store_readers_hammer(tmp_path):
    st = SqliteStore(tmp_path / "t.db", checkpoint_interval_s=3600).start()
    stop = threading.Event()
    try:
        st.submit(lambda c: c.execute("CREATE TABLE t(x)")).result(5)
        st.submit_many("INSERT INTO t VALUES(?)", [(i,) for i in range(2000)]).result(5)

        def reader():
            while not stop.is_set():
                st.query("SELECT COUNT(*) AS n FROM t")
        ths = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
        for th in ths:
            th.start()
        st.wal_emergency_bytes = 1
        ok = False
        for _ in range(5):
            st.submit_many("INSERT INTO t VALUES(?)", [(i,) for i in range(200)]).result(5)
            st.checkpoint_passive()
            if st.stats.ckpt_restarts:
                ok = True
                break
        assert ok, "本库读者背靠背时紧急 checkpoint 应能复位 WAL"
        st.submit_sql("INSERT INTO t VALUES(1)").result(5)      # 闸门已放开，读写照常
        assert st.query("SELECT COUNT(*) AS n FROM t")[0]["n"] >= 2201
    finally:
        stop.set()
        st.close()


def test_read_gate_nested_reads_do_not_deadlock(tmp_path):
    st = SqliteStore(tmp_path / "t.db", checkpoint_interval_s=3600).start()
    try:
        st.submit(lambda c: (c.execute("CREATE TABLE t(x)"), c.executemany("INSERT INTO t VALUES(?)", [(i,) for i in range(50)]))).result(5)
        it = st.iter_query("SELECT x FROM t WHERE x>=0 ORDER BY x DESC", ())   # 不可分页 → 单游标，持闸门
        next(it)
        t0 = time.monotonic()
        assert st._gate.drain(0.1) is False                                    # 有读者：放弃，不卡
        assert st.query("SELECT 1 AS v")[0]["v"] == 1                          # 同线程嵌套读不排队
        assert time.monotonic() - t0 < 1.0
        list(it)
    finally:
        st.close()


# ---------------- D：has_sweep 列 + 部分索引 ----------------
def test_has_sweep_migration_backfill_index_and_write_path(tmp_path):
    path = tmp_path / "f.db"
    rows = [_row(i) for i in range(10)]
    for r in rows[::3]:
        r["has_sweep"] = True
    _insert(path, rows)                                  # 旧表：5 列
    db = SqliteStore(path).start()
    try:
        db.submit(ensure_flow_schema).result(5)
        assert "has_sweep" in {r[1] for r in db.query("PRAGMA table_info(flow_live)")}
        db.submit(ensure_flow_schema).result(5)          # 幂等
        assert sweep_ready_from(db) is None              # 未回填：调用方退回 LIKE
        migrate_has_sweep(db, build_index=True)
        assert sweep_ready_from(db) == DAY
        got = {r["aggregate_id"] for r in db.query("SELECT aggregate_id FROM flow_live WHERE has_sweep=1")}
        assert got == {r["aggregate_id"] for r in rows[::3]}
        idx = db.query("SELECT sql FROM sqlite_master WHERE name='ix_flow_live_sweep'")
        assert idx and "WHERE has_sweep=1" in idx[0]["sql"]
        plan = " ".join(str(tuple(r)) for r in db.query(
            "EXPLAIN QUERY PLAN SELECT rowid, payload FROM flow_live WHERE session_date=? AND ticker=? AND has_sweep=1 AND rowid>? "
            "ORDER BY rowid LIMIT 5000", (DAY, "SPY", 0)))
        assert "ix_flow_live_sweep" in plan
        new = {**_row(50), "has_sweep": True}
        db.submit(lambda c: OrderflowService._write_flow(c, [(new["aggregate_id"], DAY, "SPY", "x", json.dumps(new)),
                                                             ("plain", DAY, "SPY", "x", json.dumps(_row(51)))])).result(5)
        flags = {r["aggregate_id"]: r["has_sweep"] for r in db.query("SELECT aggregate_id, has_sweep FROM flow_live WHERE aggregate_id IN ('SPY-50','plain')")}
        assert flags == {"SPY-50": 1, "plain": 0}
    finally:
        db.close()


def test_write_flow_self_migrates_unmigrated_table(tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [])
    db = SqliteStore(path).start()
    try:
        r = {**_row(1), "has_sweep": True}
        db.submit(lambda c: OrderflowService._write_flow(c, [("a", DAY, "SPY", "x", json.dumps(r))])).result(5)
        assert db.query("SELECT has_sweep FROM flow_live")[0]["has_sweep"] == 1
    finally:
        db.close()


def test_sweep_proxy_uses_indexed_column_after_migration():
    from app.services.analytics_service import AnalyticsService
    seen = []

    class Store:
        meta = None

        def query(self, sql, params=()):
            seen.append(sql)
            if "flow_live_meta" in sql:
                return [{"v": self.meta}] if self.meta else []
            return []
    stub = SimpleNamespace(_proxy_state={}, store=Store(), s=SimpleNamespace(RATE_R=0.04), errors={})
    AnalyticsService._scan_sweeps_proxy(stub, "SPY", datetime.now(ET), {"day": DAY}, 700.0, True)
    assert "LIKE" in seen[-1] and "has_sweep=1" not in seen[-1]           # 迁移未完成：旧判据
    stub.store.meta, stub._proxy_state = DAY, {}
    AnalyticsService._scan_sweeps_proxy(stub, "SPY", datetime.now(ET), {"day": DAY}, 700.0, True)
    assert "has_sweep=1" in seen[-1] and "LIKE" not in seen[-1]           # 迁移完成：走部分索引，干掉全表 LIKE


# ---------------- C：订单流非核心按需加载 ----------------
def _flow_svc(path, tickers=("SPY", "QQQ"), persist=False):
    db = SqliteStore(path).start()
    svc = OrderflowService(Hub(), db, tickers=list(tickers), r=0.04, q_of=lambda t: 0.0, persist=persist)
    return svc, db


def test_lazy_noncore_cold_rows_persist_then_warm_on_demand_equals_full(tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [_row(i) for i in range(40)] + [_row(i, t="QQQ", px=1.0 + i * 0.01) for i in range(30)])
    a, db = _flow_svc(path, persist=True)
    a._core, a.lazy, a._hot = ["SPY"], True, {"SPY"}
    a._replay(["SPY"])
    assert "QQQ" not in a.engine.flows and a.snap_stats["replayed_rows"] == 40   # 启动只回放核心
    a._process([_row(i, t="QQQ", px=1.5) for i in range(30, 45)], persist=True)  # 冷标的实时行：只入库
    assert "QQQ" not in a.engine.flows
    assert a.snapshot("QQQ") is None and a._want == {"QQQ"}
    for _ in range(200):
        if not a._warm_step() and "QQQ" in a._hot:
            break
    assert a.is_hot("QQQ")
    a._process([_row(i, t="QQQ", px=1.6) for i in range(45, 50)], persist=True)  # 预热后：实时累计
    db.submit(lambda c: None).result(5)
    b, db2 = _flow_svc(path)                                     # 对照：同一库全量回放
    b._replay(None)
    ha, hb = a.engine.snapshot("QQQ")["hiro"], b.engine.snapshot("QQQ")["hiro"]
    for k, v in hb.items():
        if isinstance(v, (int, float)):
            assert ha[k] == pytest.approx(v), k
    assert a.snapshot("QQQ") is not None
    db.close()
    db2.close()


def test_lazy_rows_during_warm_are_queued_not_lost(tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [_row(i, t="QQQ") for i in range(2500)])
    a, db = _flow_svc(path, persist=True)
    a._core, a.lazy, a._hot = ["SPY"], True, {"SPY"}
    a.ensure("QQQ")
    assert a._warm_step()                                       # 第一页
    a._process([_row(9000, t="QQQ", px=2.0)], persist=True)     # 预热中途到达
    assert a._warming["QQQ"]["pending"]
    while a._warm_step():
        pass
    assert a.is_hot("QQQ") and not a._warming and a.rows_processed == 2501      # 排队行在追平后处理（非交易日不计入 contrib，故按处理计数）
    db.submit(lambda c: None).result(5)
    assert db.query("SELECT COUNT(*) AS n FROM flow_live WHERE aggregate_id='QQQ-9000'")[0]["n"] == 1   # 也已入库
    db.close()


# ---------------- B：启动回放旁路（一次 json.loads 喂逐笔簿） ----------------
def _tape(settings, db):
    return TapeService(settings, _Replay(db), None)


def _same_book(x, y):
    assert (x.n, x.cursor) == (y.n, y.cursor)            # replaced 不比：增量读到的修订会计数，全量只见最终行
    assert x.agg == y.agg and x.tag_stats == y.tag_stats and x.contract_stats == y.contract_stats
    assert [p.uid for p in x.snap("recent")] == [p.uid for p in y.snap("recent")]


def test_replay_listener_feeds_tape_book_identical_to_own_load(settings, tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [_row(i, right="C" if i % 3 else "P", px=1.0 + (i % 7) * 0.05) for i in range(1200)]
            + [_row(5, px=1.33, n=300, uid="SPY-5")])
    svc, db = _flow_svc(path)
    tape = _tape(settings, db)
    svc.replay_listeners.append(tape)
    svc._replay(["SPY"])
    fed = tape._books[("SPY", DAY)]
    assert fed.ready.is_set() and f"SPY@{DAY}" in tape.snap_stats["fed"]
    own = _tape(settings, db)._book("SPY", DAY, False, wait=10)
    _same_book(fed, own)
    db.close()


# ---------------- A：逐笔簿快照 ----------------
def test_tape_snapshot_restore_then_increment_equals_full(settings, tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [_row(i, right="C" if i % 2 else "P", px=1.0 + (i % 5) * 0.1) for i in range(800)])
    db = SqliteStore(path).start()
    a = _tape(settings, db)
    bk = a._book("SPY", DAY, False, wait=10)
    assert a.save_book(bk) and (settings.data_root / "cache" / "tape" / DAY / "SPY.pkl").is_file()
    assert not a.save_book(bk)                                  # 游标未动：不重复写
    _insert(path, [_row(i, px=1.25) for i in range(800, 900)] + [_row(7, px=1.9, n=500, uid="SPY-7")])
    b = _tape(settings, db)
    got = b._book("SPY", DAY, False, wait=10)
    assert b.snap_stats["loaded"] == [f"SPY@{DAY}"]
    full = TapeService(settings, _Replay(db), None)
    full._restore = lambda bk: False                            # 对照：不用快照
    _same_book(got, full._book("SPY", DAY, False, wait=10))
    ts_a, _ = got.time_sales(None, 50, 0.0)
    ts_b, _ = full._books[("SPY", DAY)].time_sales(None, 50, 0.0)
    assert [(p.uid, s, t) for p, s, t, _ in ts_a] == [(p.uid, s, t) for p, s, t, _ in ts_b]
    db.close()


def test_tape_snapshot_rejected_on_sig_change_or_rewound_db(settings, tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [_row(i) for i in range(30)])
    db = SqliteStore(path).start()
    a = _tape(settings, db)
    a.save_book(a._book("SPY", DAY, False, wait=10))
    b = _tape(settings, db)
    b._sig = "other"
    assert b._book("SPY", DAY, False, wait=10).n == 30 and b.snap_stats["loaded"] == []
    db.close()
    path2 = tmp_path / "g.db"
    _insert(path2, [_row(i) for i in range(3)])                 # 换了一个更小的库：游标越界
    db2 = SqliteStore(path2).start()
    c = _tape(settings, db2)
    assert c._book("SPY", DAY, False, wait=10).n == 3 and c.snap_stats["loaded"] == []
    db2.close()


# ---------------- A + B：异动扫描状态快照 / 旁路预喂 ----------------
def _uoa_rows(n, now):
    from tests.test_uoa import _row as urow
    return [urow(i, now, size=200 + i, sweep=i % 4 == 0, fills=1 + i % 3, ms=i * 7) for i in range(n)]


def _uoa_insert(path, rows, day):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, "
                "ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")
    con.executemany("INSERT OR REPLACE INTO flow_live(aggregate_id,session_date,ticker,occurred_at,payload) VALUES(?,?,?,?,?)",
                    [(r["aggregate_id"], day, r["ticker"], r["occurred_at"], json.dumps(r)) for r in rows])
    con.commit()
    con.close()


def _uoa(settings, db):
    return UoaService(settings, Hub(), db, _Replay(db), ["SPY"])


def _cards(svc):
    return sorted((c["id"], c["type"], c["prem"]) for c in svc.view("SPY", limit=10_000)["cards"])


def test_uoa_state_snapshot_then_increment_equals_full(settings, tmp_path):
    now = datetime.now(ET).replace(hour=11, minute=0, second=0, microsecond=0)
    today = now.date().isoformat()
    path = tmp_path / "f.db"
    _uoa_insert(path, _uoa_rows(60, now), today)
    db = SqliteStore(path).start()
    a = _uoa(settings, db)
    a._load(today, False)
    assert a._save_states() == 1
    from tests.test_uoa import _row as urow
    _uoa_insert(path, [urow(100 + i, now + timedelta(minutes=5), size=300, ms=i) for i in range(5)], today)
    b = _uoa(settings, db)
    b._load(today, False)
    assert b.stats["snap_loaded"] == ["SPY"]
    c = _uoa(settings, db)
    c._load_state = lambda day, t: None                         # 对照：从零全量
    c._load(today, False)
    assert _cards(b) == _cards(c) and _cards(b)
    db.close()


def test_uoa_prefeed_skipped_outside_session(settings, tmp_path, monkeypatch):
    import app.services.uoa_service as us
    monkeypatch.setattr(us, "in_session", lambda now: False)
    path = tmp_path / "f.db"
    _uoa_insert(path, [], DAY)
    db = SqliteStore(path).start()
    u = _uoa(settings, db)
    assert u.replay_begin(datetime.now(ET).date().isoformat(), "SPY") is None and not u._pre   # 盘后：异动看回放日，不预喂
    db.close()


def test_uoa_prefed_by_flow_replay_equals_own_load(settings, tmp_path, monkeypatch):
    import app.services.uoa_service as us
    monkeypatch.setattr(us, "in_session", lambda now: True)
    now = datetime.now(ET).replace(hour=11, minute=0, second=0, microsecond=0)
    today = now.date().isoformat()
    path = tmp_path / "f.db"
    _uoa_insert(path, _uoa_rows(80, now), today)
    db = SqliteStore(path).start()
    u = _uoa(settings, db)
    svc = OrderflowService(Hub(), db, tickers=["SPY"], r=0.04, q_of=lambda t: 0.0, persist=False)
    svc.replay_listeners.append(u)
    svc._replay(["SPY"])
    assert u.stats["fed"] == ["SPY"] and u._pre[(today, "SPY")]["done"].is_set()
    u._rows = lambda day, t, cur, is_rp, lo=0: (_ for _ in ()).throw(AssertionError("不应重读")) if lo == 0 else iter(())
    u._load(today, False)
    own = _uoa(settings, db)
    own._load_state = lambda day, t: None
    own._load(today, False)
    assert _cards(u) == _cards(own) and _cards(u)
    db.close()


def test_spot_lookup_uses_bisect_and_stays_causal():
    import inspect
    from app.services import micro_service
    assert "bisect.bisect_right(times, wall)" in inspect.getsource(micro_service.MicroService._spot_at_fn)
    assert of.SWEEP_LIKE == '%"has_sweep": true%'


# ---------------- 回放日首次构建：核心先建、日期一定即放行下游、非核心后台 / 按需 ----------------
def _replay_svc(settings, built):
    from app.services.replay_service import ReplayService
    rp = ReplayService(settings, None, None, now_fn=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=ET))
    rp._candidates = lambda: ["2026-12-18"]
    rp._load_cache = lambda t: None
    rp._compute = lambda t: (built.append(t), {"ticker": t, "day": rp.day})[1]
    rp.bg_gap_s = 0.0
    return rp


def test_replay_builds_core_first_then_background_with_priority(settings):
    built: list[str] = []
    rp = _replay_svc(settings, built)
    rp._load_day()
    assert rp.status == "ready" and rp.day == "2026-12-18"
    assert built == ["SPX", "SPY", "QQQ"] and rp.pending == ["NVDA"]     # 非核心不阻塞就绪
    assert rp.get("NVDA") is None and "NVDA" in rp._want                 # 被请求：插队
    rp._bg_step()
    assert built[-1] == "NVDA" and rp.get("NVDA")["ticker"] == "NVDA" and not rp.pending


def test_downstream_released_once_replay_day_known(settings, tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [])
    db = SqliteStore(path).start()
    rp = _Replay(db)
    rp.day, rp.status, rp.active = "2026-12-10", "loading", lambda: True    # 日期已定、标的还在算
    tape = TapeService(settings, rp, None)
    tape.warm(["SPY"])
    assert tape.warmed.wait(5)                                             # 不再等满 15 分钟
    u = UoaService(settings, Hub(), db, rp, ["SPY"])
    assert u._target() == ("2026-12-10", True)
    db.close()


def test_uoa_replay_day_core_first_then_background(settings, tmp_path):
    now = datetime(2026, 12, 10, 11, 0, tzinfo=ET)
    path = tmp_path / "f.db"
    from tests.test_uoa import _row as urow
    _uoa_insert(path, [urow(i, now, tick=t) for i, t in enumerate(["SPY", "NVDA", "SPY"])], "2026-12-10")
    db = SqliteStore(path).start()
    u = UoaService(settings, Hub(), db, _Replay(db), ["SPY", "NVDA"])
    u.now_fn = lambda: datetime(2026, 12, 12, 11, 0, tzinfo=ET)
    u._load("2026-12-10", True)
    assert u.ready == {"SPY"} and u._rp_todo == ["NVDA"]
    assert u.view("NVDA")["loading"] and "NVDA" in u._rp_want               # 请求即插队
    u._bg_step()
    assert u.ready == {"SPY", "NVDA"} and not u._rp_todo
    assert (settings.data_root / "cache" / "uoa" / "2026-12-10" / "NVDA.json").is_file()   # 写缓存
    db.close()
