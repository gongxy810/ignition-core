"""数据链路加固：写重试 / 补录 / 非阻塞 checkpoint、合并发布、循环监控、看门狗、OpenD 自愈、每日自检。临时库，0 units。"""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import pickle
import sqlite3
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import app.services.orderflow_service as ofs
import app.sources.moomoo_source as mm
from app.bus import Hub
from app.db.flow_spill import FlowSpill
from app.db.sqlite_store import SqliteStore, is_lock_error
from app.engine.orderflow import TickerFlow
from app.feed.health import LeaderLease
from app.feed.supervisor import UpstreamSupervisor
from app.ops.logging_setup import setup as setup_logging
from app.ops.loop_monitor import GcKeeper, LoopMonitor
from app.services import session_health as sh
from app.services.feed_watchdog import Channel, FeedWatchdog, rth_elapsed
from app.services.orderflow_service import OrderflowService
from app.services.spx_gap_fill import session_minutes
from app.sources.moomoo_source import MoomooSource
from app.sources.router import SourceState
from app.timeutil import ET
from tests.conftest import FAKE_SDK, FakeCtx
from tests.test_warmup import DAY, _insert, _row


def _wait(pred, t=10.0):
    end = time.monotonic() + t
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _svc(path, **kw):
    db = SqliteStore(path, checkpoint_interval_s=3600).start()
    db.lock_backoff_s = 0.01
    return OrderflowService(Hub(), db, tickers=["SPY"], r=0.04, q_of=lambda t: 0.0, **kw), db


def _contracts(db, uid):
    return json.loads(db.query("SELECT payload FROM flow_live WHERE aggregate_id=?", (uid,))[0]["payload"])["contracts"]


# ---------------- ② 写库 ----------------
def _locker(path):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("BEGIN IMMEDIATE")
    return con


def test_real_lock_is_retried_without_losing_order(tmp_path):
    """另一连接真实持锁：整批保留、退避重试，释放后按原顺序入库。"""
    path = tmp_path / "t.db"
    st = SqliteStore(path, checkpoint_interval_s=3600)
    st.busy_timeout_ms, st.lock_backoff_s = 20, 0.02
    st.start()
    try:
        st.submit_sql("CREATE TABLE t(i INTEGER PRIMARY KEY, v)").result(5)
        lock = _locker(path)
        futs = [st.submit_sql("INSERT OR REPLACE INTO t VALUES(1,?)", (i,)) for i in range(50)]
        assert _wait(lambda: st.stats.lock_retries >= 2)
        assert not any(f.done() for f in futs)
        lock.execute("COMMIT")
        lock.close()
        for f in futs:
            f.result(5)
        assert st.query("SELECT v FROM t")[0]["v"] == 49
        assert st.stats.errors == 0 and st.stats.lock_exhausted == 0
    finally:
        st.close()


def test_lock_error_classification():
    assert is_lock_error(sqlite3.OperationalError("database is locked"))
    assert not is_lock_error(sqlite3.OperationalError("no such table: x"))
    assert not is_lock_error(sqlite3.IntegrityError("UNIQUE"))


def test_emergency_checkpoint_yields_to_pinned_reader_fast(tmp_path):
    path = tmp_path / "t.db"
    st = SqliteStore(path, checkpoint_interval_s=3600).start()
    try:
        st.submit(lambda c: (c.execute("CREATE TABLE t(x)"), c.execute("INSERT INTO t VALUES(1)"))).result(5)
        rd = sqlite3.connect(path, isolation_level=None)
        rd.execute("BEGIN")
        rd.execute("SELECT * FROM t").fetchall()               # 读者钉住 WAL
        st.submit_many("INSERT INTO t VALUES(?)", [(i,) for i in range(100)]).result(5)
        st.wal_emergency_bytes = 1
        t0 = time.monotonic()
        st.checkpoint_passive()
        st.submit_sql("INSERT INTO t VALUES(2)").result(5)
        assert time.monotonic() - t0 < 1.0                      # 旧实现此处最长占写锁 5 s
        assert st.stats.ckpt_yields == 1
        rd.execute("COMMIT")
        rd.close()
        st.checkpoint_passive()
        assert st.stats.ckpt_restarts == 1 and st.stats.wal_peak_bytes > 0
    finally:
        st.close()


def test_exhausted_batch_spills_then_refills_before_newer_revision(tmp_path):
    """旧批进补录文件后，同一成交的新修订先到：补录必须先写，最终保留新修订。"""
    path = tmp_path / "f.db"
    _insert(path, [])
    svc, db = _svc(path)
    db.lock_retries, db.busy_timeout_ms = 0, 5000
    good, fail = OrderflowService._write_flow, [True]

    def write(con, rows):
        if fail[0]:
            raise sqlite3.OperationalError("database is locked")
        return good(con, rows)
    svc._write_flow = write
    svc._process([_row(1, uid="A", n=100), _row(2, uid="B", n=7)], persist=True)
    assert _wait(lambda: svc.write_stats["rows_pending"] == 2)
    assert (tmp_path / "flow_spill" / "pending.jsonl").is_file()
    fail[0] = False
    svc._process([_row(1, uid="A", n=250)], persist=True)
    assert _wait(lambda: svc.write_stats["rows_refilled"] == 2)
    assert (_contracts(db, "A"), _contracts(db, "B")) == (250, 7)
    assert not svc.write_stats["alerting"] and not (tmp_path / "flow_spill" / "pending.jsonl").exists()
    assert (tmp_path / "flow_spill" / "pending.done.jsonl").is_file()
    db.close()


def test_refill_without_new_prints_and_after_restart(tmp_path, monkeypatch):
    path = tmp_path / "f.db"
    _insert(path, [_row(0)])
    svc, db = _svc(path)
    svc.spill.add([(f"S-{i}", DAY, "SPY", f"{DAY}T15:00:00+00:00", json.dumps(_row(i, uid=f"S-{i}"))) for i in range(3)])
    svc._refill_tick()
    assert _wait(lambda: svc.write_stats["rows_refilled"] == 3)
    svc.spill.add([("S-9", DAY, "SPY", f"{DAY}T15:00:00+00:00", json.dumps(_row(9, uid="S-9")))])
    db.close()                                                # 进程退出，补录文件留在盘上
    b, db = _svc(path)
    assert b.spill.pending == 1
    b._replay(["SPY"])                                        # 启动：先补录、再回放
    assert b.write_stats["rows_refilled"] == 1 and b.snap_stats["replayed_rows"] == 5
    assert "S-9" in b.engine.flows["SPY"].contrib
    db.close()


def test_boot_with_db_still_locked_feeds_engine(tmp_path, monkeypatch):
    path = tmp_path / "f.db"
    _insert(path, [_row(0)])
    svc, db = _svc(path)
    svc.spill.add([("S-1", DAY, "SPY", f"{DAY}T15:00:00+00:00", json.dumps(_row(1, uid="S-1")))])
    db.lock_retries = 0

    def locked(con, rows):
        raise sqlite3.OperationalError("database is locked")
    svc._write_flow = locked
    svc._replay(["SPY"])
    assert "S-1" in svc.engine.flows["SPY"].contrib and svc.spill.pending == 1
    db.close()


def test_write_after_store_closed_spills(tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [])
    svc, db = _svc(path)
    db.close()
    svc._process([_row(1)], persist=True)
    assert svc.spill.pending == 1


def test_spill_torn_line_disk_failure_and_tail(tmp_path, monkeypatch):
    d = tmp_path / "sp"
    sp = FlowSpill(d, mem_max=3)
    row = lambda i: (f"u{i}", DAY, "SPY", "t", "{}")  # noqa: E731
    sp.add([row(0)])
    with sp.path.open("ab") as f:
        f.write(b'["half')                                     # 进程被杀留下的半行
    sp = FlowSpill(d, mem_max=3)
    assert sp.pending == 1
    sp.add([row(1)])
    assert [r[0] for c in sp.rows() for r in c] == ["u0", "u1"]
    got = []
    mark = sp.refill(got.extend)
    sp.add([row(2)])                                           # 补录提交前又有新批失败
    assert sp.committed(mark) == 2 and [r[0] for c in sp.rows() for r in c] == ["u2"]
    real = sp._append

    def full(*a):
        raise OSError(28, "No space left")
    monkeypatch.setattr(sp, "_append", full)
    assert sp.add([row(3)]) == "memory"
    monkeypatch.setattr(sp, "_append", real)
    assert sp.add([row(4)]) == "memory"                        # 内存里还有更早的：保持顺序
    assert [r[0] for c in sp.rows() for r in c] == ["u2", "u3", "u4"]
    sp.add([row(5), row(6)])
    assert sp.lost == 1 and sp.pending == 4                    # 只有超过内存上限才丢
    mark = sp.refill(got.extend)
    sp.committed(mark)
    assert sp.pending == 0


def test_bad_rows_go_to_rejected_not_pending(tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [])
    svc, db = _svc(path)
    svc._submit_write([("x", DAY, None, "t", "{}")])           # NOT NULL 约束：重试没有意义
    assert _wait(lambda: svc.write_stats["rows_rejected"] == 1)
    assert svc.spill.pending == 0 and (tmp_path / "flow_spill" / "rejected.jsonl").is_file()
    db.close()


# ---------------- ① 事件循环 ----------------
def test_chunked_snapshot_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(ofs, "SNAP_CHUNK", 7)
    tf = TickerFlow("SPY")
    tf.contrib = {f"u{i}": i for i in range(50)}
    tf.last_diff_price = {f"c{i}": (i, i + 1) for i in range(9)}
    tf.tot["ncp"] = 5.0
    p = tmp_path / DAY / "SPY.pkl"
    p.parent.mkdir()
    with p.open("wb") as f:
        OrderflowService._dump_flow(f, {"sig": ofs._engine_sig(), "day": DAY, "ticker": "SPY", "cursor": 3}, tf)
    assert len(tf.contrib) == 50                               # 原对象不受影响
    svc = OrderflowService(Hub(), None, tickers=["SPY"], r=0.0, q_of=lambda t: 0.0, snapshot_dir=tmp_path)
    assert svc._load_snapshot(DAY, "SPY") == 3 and svc.engine.flows["SPY"] == tf
    assert list(svc.engine.flows["SPY"].contrib) == list(tf.contrib)
    p.write_bytes(pickle.dumps({"sig": ofs._engine_sig(), "day": DAY, "ticker": "SPY", "cursor": 4, "flow": tf}))
    assert svc._load_snapshot(DAY, "SPY") == 4                 # 旧格式仍可读
    blob = p.read_bytes()
    p.write_bytes(blob[:len(blob) // 2])
    assert svc._load_snapshot(DAY, "SPY") is None


async def test_publish_threadsafe_coalesces_but_keeps_every_event():
    hub = Hub()
    loop = asyncio.get_running_loop()
    calls = Counter()
    hub.bind_loop(SimpleNamespace(is_closed=lambda: False, call_soon=loop.call_soon,
                                  call_soon_threadsafe=lambda fn, *a: (calls.update(["n"]), loop.call_soon_threadsafe(fn, *a))))
    sub = hub.subscribe({"trade:*", "quote:*"})
    n = hub.FLUSH_MAX * 2 + 5

    def feed():
        for i in range(n):
            hub.publish_threadsafe("trade:SPY", {"i": i}, lossless=True)
            hub.publish_threadsafe("quote:SPY", {"q": i})
    th = threading.Thread(target=feed)
    th.start()
    th.join()                                                  # 期间循环未运行：只应排进一次回调
    assert calls["n"] == 1
    await asyncio.sleep(0.05)
    got = await sub.next_batch(1)
    assert [m["i"] for m in got if "i" in m] == list(range(n)) and got[-1] == {"q": n - 1}
    hub.publish_threadsafe("trade:SPY", {"i": -1}, lossless=True)   # 清空后能重新调度
    assert await sub.next_batch(1) == [{"i": -1}]


async def test_loop_stall_is_logged_with_context(caplog):
    mon = LoopMonitor(interval=0.02, warn_s=0.4)
    task = asyncio.create_task(mon.run())
    await asyncio.sleep(0.1)

    def blocking_hotspot():
        time.sleep(0.9)
    with caplog.at_level(logging.WARNING, logger="app.loop"):
        blocking_hotspot()
        await asyncio.sleep(0.1)
    msg = "".join(r.message for r in caplog.records)
    assert "事件循环卡顿" in msg and "blocking_hotspot" in msg
    peak, stalls = mon.drain()
    assert peak > 800 and len(stalls) == 1 and mon.drain() == (0.0, [])
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert mon._on_gc not in gc.callbacks


def test_full_gc_only_outside_session():
    k = GcKeeper()
    k.last = -1e9
    assert not k.due(datetime(2026, 12, 17, 9, 15)) and not k.due(datetime(2026, 12, 17, 15, 59))
    assert k.due(datetime(2026, 12, 17, 16, 30)) and k.due(datetime(2026, 12, 19, 12, 0))


def test_rotating_log_file(tmp_path):
    root, uv = logging.getLogger(), logging.getLogger("uvicorn")
    saved, level, uvh = root.handlers[:], root.level, uv.handlers[:]
    try:
        lis = setup_logging(tmp_path / "logs", console=False, max_bytes=2000, backups=2)
        for i in range(60):
            logging.getLogger("app.x").warning("第 %d 行日志", i)
        uv.info("server started")
        lis.stop()
        for h in lis.handlers:
            h.close()
        files = sorted(p.name for p in (tmp_path / "logs").iterdir())
        assert files == ["backend.log", "backend.log.1", "backend.log.2"]
        assert "第 59 行日志" in "".join((tmp_path / "logs" / f).read_text(encoding="utf-8") for f in files)
    finally:
        root.handlers[:], uv.handlers[:] = saved, uvh
        root.setLevel(level)


# ---------------- ③ 看门狗 ----------------
class _Clock:
    def __init__(self, at="2026-12-17 10:00:00"):
        self.m, self.t = 10_000.0, datetime.fromisoformat(at).replace(tzinfo=ET)

    def add(self, s):
        self.m += s
        self.t += timedelta(seconds=s)


def _wd(clk, last, ok=True, fill=True, limit=90.0):
    acts, fills = [], []
    ch = Channel("k", "SPY K 线", limit, lambda: last[0], lambda r: (acts.append(r), ok)[1], fills.append if fill else None)
    return FeedWatchdog([ch], now_fn=lambda: clk.t, mono=lambda: clk.m), ch, acts, fills


def test_watchdog_resubscribes_then_backfills():
    clk, last = _Clock(), [10_000.0]
    wd, ch, acts, fills = _wd(clk, last)
    wd.tick()
    assert ch.status == "ok" and wd.snapshot()["state"] == "ok"
    clk.add(91)
    wd.tick()
    assert len(acts) == 1 and ch.status == "reconnecting"
    assert "正在自动重连补洞" in wd.snapshot()["message"]
    clk.add(10)
    wd.tick()
    assert len(acts) == 1                                      # 冷却期内不重复打断
    clk.add(51)
    wd.tick()
    assert len(acts) == 2                                      # 60 s 后仍没数据 → 再来一次
    last[0] = clk.m + 1
    clk.add(2)
    wd.tick()
    assert ch.status == "backfilling" and fills == ["2026-12-17"] and wd.snapshot()["state"] == "recovering"
    for _ in range(40):
        clk.add(5)
        last[0] = clk.m
        wd.tick()
    assert ch.status == "ok" and len(fills) == 2               # 最后一分钟过了宽限期再补一次
    assert wd.events[0]["to"] and wd.events[0]["attempts"] == 2


def test_watchdog_idle_outside_session_and_grace_after_open():
    clk, last = _Clock("2026-12-17 09:29:00"), [None]
    wd, ch, acts, _ = _wd(clk, last)
    wd.started = 0.0
    wd.tick()
    assert ch.status == "idle"
    clk.add(120)                                               # 09:31，开盘才 60 s
    wd.tick()
    assert ch.status == "ok" and not acts
    clk.add(60)
    wd.tick()
    assert len(acts) == 1
    assert rth_elapsed(datetime(2026, 12, 19, 12, 0, tzinfo=ET)) is None
    assert rth_elapsed(datetime(2026, 12, 24, 13, 30, tzinfo=ET)) is None   # 半日市 13:00 收盘


def test_watchdog_refused_action_waits_for_own_reconnect():
    clk, last = _Clock(), [10_000.0]
    wd, ch, acts, _ = _wd(clk, last, ok=False, fill=False, limit=60.0)
    for _ in range(20):
        clk.add(5)
        wd.tick()
    assert ch.status == "reconnecting" and ch.fired == 0 and 1 <= len(acts) <= 4
    last[0] = clk.m
    clk.add(1)
    wd.tick()
    assert ch.status == "ok" and len(wd.events) == 1 and wd.events[0]["to"]


async def test_supervisor_force_reconnect_and_respects_circuit(tmp_path):
    opened = []

    @asynccontextmanager
    async def conn():
        opened.append(1)
        yield None

    async def session(ws, sup):
        await sup.resynced()
        await asyncio.sleep(3600)
    sup = UpstreamSupervisor("t", SourceState("t", True), LeaderLease(tmp_path), conn, session)
    sup.force_gap_s = 0.01
    task = asyncio.create_task(sup.run())
    for _ in range(200):
        if sup.fsm == "STREAMING":
            break
        await asyncio.sleep(0.01)
    assert sup.force_reconnect("没有新数据") and not sup.force_reconnect("重复")
    for _ in range(200):
        if len(opened) == 2 and sup.fsm == "STREAMING":
            break
        await asyncio.sleep(0.01)
    assert len(opened) == 2 and sup.forced == 1 and len(sup.gaps) == 1
    sup.fsm = "CONFLICT_4409"
    assert not sup.force_reconnect("熔断期间不得绕过")
    sup.stop()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    sup.lease.release()


# ---------------- ④ OpenD ----------------
@pytest.fixture
async def source(settings):
    srv = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    ctxs = []

    def factory(host, port):
        ctxs.append(FakeCtx())
        return ctxs[-1]
    s = settings.model_copy(update={"MOOMOO_ENABLED": True, "OPEND_PORT": srv.sockets[0].getsockname()[1]})
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    src = MoomooSource(s, hub, None, sdk=FAKE_SDK, ctx_factory=factory, health_interval_s=0.03)
    seen = []
    src.on_connected.append(seen.append)
    task = asyncio.create_task(src.run())
    await _until(lambda: src.state.status == "connected")
    yield src, ctxs, seen
    await src.stop()
    await asyncio.wait_for(task, 5)
    srv.close()


async def _until(pred, t=5.0):
    end = time.monotonic() + t
    while not pred():
        assert time.monotonic() < end, "超时"
        await asyncio.sleep(0.01)


def _bar_row(dt, c=700.0):
    return {"code": "US.SPY", "time_key": dt.strftime("%Y-%m-%d %H:%M:%S"), "open": c, "high": c, "low": c, "close": c,
            "volume": 1, "k_type": "K_1M"}


async def test_single_health_timeout_does_not_drop_connection(source, monkeypatch):
    src, ctxs, seen = source
    monkeypatch.setattr(mm, "HEALTH_FAILS_MAX", 10_000)
    src.last_push_at = time.monotonic()                        # 推送还在到达：健康请求超时不代表断线
    ctxs[0].healthy = False
    await asyncio.sleep(0.3)
    assert src.counters["health_fails"] >= 3 and src.counters["reconnects"] == 0 and len(ctxs) == 1
    src.last_push_at = time.monotonic() - 60                   # 同时也没有推送 → 才重连
    await _until(lambda: len(ctxs) == 2 and src.state.status == "connected")
    assert ctxs[0].closed and ctxs[1].subscribed[0] == ctxs[0].subscribed[0]   # 全部订阅重新注册
    assert seen == [False, True] and "健康检查" in src.reconnect_log[-1]["reason"]


async def test_force_resubscribe_and_old_context_pushes_dropped(source):
    src, ctxs, seen = source
    assert src.force_resubscribe("看门狗")
    await _until(lambda: len(ctxs) == 2 and src.state.status == "connected")
    n = src.counters["kline"]
    ctxs[0].push("kline", [_bar_row(datetime(2026, 12, 10, 10, 0))])
    assert src.counters["kline"] == n and src.counters["old_ctx_drops"] == 1
    ctxs[1].push("kline", [_bar_row(datetime(2026, 12, 10, 10, 0))])
    assert src.counters["kline"] == n + 1 and seen == [False, True]


async def test_backlog_triggers_rebuild(source, monkeypatch):
    src, ctxs, _ = source
    ctxs[0]._callback_executor = SimpleNamespace(queue=SimpleNamespace(qsize=lambda: 2_000_000))
    await _until(lambda: len(ctxs) == 2)
    assert "积压" in src.reconnect_log[-1]["reason"] and src.counters["backlog_peak"] == 2_000_000


def test_stale_bar_and_tick_dropped(settings, monkeypatch):
    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 17, 11, 45, 0, tzinfo=ET)
    monkeypatch.setattr(mm, "datetime", _Now)
    src = MoomooSource(settings, Hub(), None, sdk=FAKE_SDK)
    src.on_kline_rows([_bar_row(datetime(2026, 12, 17, 10, 2))])   # 积压了 1 小时 43 分的半成品
    assert src.counters["stale_bars"] == 1 and "SPY" not in src.live_bars and "SPY" not in src.last_bar_at
    src.on_kline_rows([_bar_row(datetime(2026, 12, 17, 11, 45))])
    assert src.live_bars["SPY"]["time_str"] == "11:45" and "SPY" in src.last_bar_at
    src.on_ticker_rows([{"code": "US.SPY", "time": "2026-12-17 10:02:00", "price": 1.0}])
    assert src.counters["stale_ticks"] == 1


# ---------------- ⑤ 每日自检 ----------------
D = "2026-12-17"


def _dbs(tmp_path, drop_k=(), drop_f=()):
    k, f = sqlite3.connect(tmp_path / "k.db"), sqlite3.connect(tmp_path / "f.db")
    k.execute("CREATE TABLE prices(symbol TEXT, day TEXT, ts INTEGER, payload TEXT)")
    f.execute("CREATE TABLE flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT, ticker TEXT, occurred_at TEXT, payload TEXT)")
    base = datetime(2026, 12, 17, 14, 29, 30)                  # UTC，对应首个分钟末 09:31 之前的 09:29:30 + 1 分钟
    for i, m in enumerate(session_minutes(D)):
        for t in sh.CORE:
            if i not in drop_k:
                k.execute("INSERT INTO prices VALUES(?,?,?,'')", (t, D, m))
            if i not in drop_f:
                at = (base + timedelta(minutes=i + 1)).isoformat() + "+00:00"
                f.execute("INSERT INTO flow_live VALUES(?,?,?,?,'')", (f"{t}{i}", D, t, at))
    return (lambda q, a=(): f.execute(q, a).fetchall()), (lambda q, a=(): k.execute(q, a).fetchall())


def _rec(**kw):
    lo = datetime(2026, 12, 17, 9, 0, tzinfo=ET).timestamp()
    run = {"started": lo, "last": lo + 8 * 3600, "sum": {}, "max": {}, "stalls": [], "flow_gaps": [], **kw}
    return {"day": D, "runs": {"1": run}}


AFTER = datetime(2026, 12, 17, 16, 10, tzinfo=ET)


def test_report_clean_day_is_qualified(tmp_path):
    r = sh.build_report(D, _rec(sum={"rows_failed": 9, "rows_refilled": 9}), *_dbs(tmp_path), now=AFTER)
    assert r["qualified"] is True and not r["fails"] and r["flow_rows"]["SPX"] == 390
    assert "已补回 9 行" in "".join(r["warns"]) and "可计入样本外" in sh.format_report(r)


def test_report_fail_reasons(tmp_path):
    q = _dbs(tmp_path, drop_k=(31, 32), drop_f=(60,))
    t = lambda h, m, s=0: datetime(2026, 12, 17, h, m, s, tzinfo=ET).timestamp()  # noqa: E731
    rec = _rec(pending=4, flow_gaps=[[t(11, 0), t(11, 2)], [t(12, 0), t(12, 0, 20)], [t(7, 0), t(8, 0)]])
    rec["runs"]["1"]["last"] = t(13, 0)
    rec["runs"]["2"] = {"started": t(13, 10), "last": t(17, 0), "sum": {}, "max": {}, "stalls": [], "pending": 4}
    r = sh.build_report(D, rec, *q, now=AFTER)
    txt = "\n".join(r["fails"])
    assert r["qualified"] is False
    for x in ("SPY K 线缺 2 分钟：10:02–10:03", "SPX 逐笔缺 1 分钟", "待补录 4", "停机 13:00:00–13:10:00", "逐笔流中断 11:00:00–11:02:00"):
        assert x in txt, x
    assert "12:00:00–12:00:20" in "".join(r["warns"]) and "07:00" not in txt


def test_report_without_metrics_or_before_close_is_undecided(tmp_path):
    q = _dbs(tmp_path)
    assert sh.build_report(D, None, *q, now=AFTER)["qualified"] is None
    assert sh.build_report(D, _rec(), *q, now=datetime(2026, 12, 17, 14, 0, tzinfo=ET))["qualified"] is None
    assert sh.build_report("2026-12-19", None, *q, now=AFTER)["status"] == "not_trading_day"


def test_health_record_survives_restart(tmp_path):
    clk = [datetime(2026, 12, 17, 10, 0, tzinfo=ET)]

    def make(failed):
        stats = lambda: SimpleNamespace(lock_retries=2, lock_exhausted=0, ckpt_yields=0, errors=0, wal_peak_bytes=5)  # noqa: E731
        db = lambda: SimpleNamespace(stats=stats(), wal_bytes=lambda: 3)  # noqa: E731
        mon = LoopMonitor()
        mon._record(0.0, 2.0)
        h = sh.SessionHealth(tmp_path, flow=SimpleNamespace(write_stats={"rows_failed": failed}), main_db=db(), kdb=db(),
                             moomoo=SimpleNamespace(reconnect_log=[], counters=Counter(reconnects=1)),
                             streams=SimpleNamespace(dropped_frames={}, flow=SimpleNamespace(gaps=[], _gap_start=None)),
                             loop=mon, watchdog=SimpleNamespace(fired=0, events=[]), now_fn=lambda: clk[0])
        return h
    a = make(10)
    a.tick()
    a.tick()                                                   # 同一进程重复写：不重复累计
    time.sleep(0.002)
    b = make(5)
    b.tick()
    m = sh.merge_runs(sh.load_record(tmp_path, D))
    assert (m["runs"], m["sum"]["rows_failed"], m["sum"]["opend_reconnects"], m["sum"]["lock_retries"]) == (2, 15, 2, 8)
    assert m["max"]["loop_rth_ms"] == 2000 and len(m["stalls"]) == 2
    clk[0] += timedelta(days=1)                                # 跨日：从零计
    b.tick()
    m = sh.merge_runs(sh.load_record(tmp_path, "2026-12-18"))
    assert m["sum"]["rows_failed"] == 0 and m["max"]["loop_rth_ms"] == 0


def test_endpoints(settings):
    from fastapi.testclient import TestClient
    from app.main import create_app
    with TestClient(create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False, replay_closed=False)) as c:
        w = c.get("/api/feed-health").json()["watchdog"]
        assert set(w["channels"]) == {"kline_spx", "kline_opend", "flow"} and w["state"] == "idle"
        r = c.get("/api/session-health", params={"day": "2026-12-10"}).json()
        assert r["missing_kline_minutes"]["SPY"] == 0 and r["qualified"] is False and r["missing_flow_minutes"]["SPY"] == 390
        assert c.get("/api/session-health", params={"day": "x"}).status_code == 422


def test_sdk_push_debug_log_is_off():
    """SDK 默认每条推送写 2 行 DEBUG（12-17 写了 1 GB，回调线程因此积压 201 万条）：加载 SDK 时必须调到 WARNING。"""
    ft = pytest.importorskip("moomoo.common.ft_logger")
    MoomooSource._quiet_sdk_log()
    lg = ft.logger
    assert lg.file_level >= logging.WARNING and lg.fileHandler.level >= logging.WARNING
    assert not lg.file_logger.isEnabledFor(logging.DEBUG) and not lg.file_logger.isEnabledFor(logging.INFO)
