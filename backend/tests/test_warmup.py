"""启动预热提速：flow 回放按 rowid 流式 + 核心标的引擎快照（只补增量）+ 逐笔簿只预热核心标的。临时库，0 units。"""
from __future__ import annotations

import json
import pickle
import sqlite3
import threading
import time
from datetime import datetime

import pytest

from app.bus import Hub
from app.db.sqlite_store import SqliteStore
from app.services.orderflow_service import OrderflowService
from app.services.tape_service import TapeService
from app.timeutil import ET

DAY = datetime.now(ET).date().isoformat()  # _replay 回放「今天」


def _row(i, t="SPY", right="C", px=1.2, n=100, uid=None):
    return {"aggregate_id": uid or f"{t}-{i}", "kind": "order", "occurred_at": f"{DAY}T15:{i % 60:02d}:{i % 50:02d}Z",
            "ticker": t, "contract_symbol": f"O:{t}261218{right}00700000", "expiration": "2026-12-18", "right": right,
            "strike": 700.0, "contracts": n, "avg_fill_usd": px, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 1.2,
            "underlying_price_usd": 700.0, "min_iv_pct": 0.18, "max_iv_pct": 0.18}


def _insert(path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, "
                "ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_flow_live_day ON flow_live(session_date, ticker)")
    con.executemany("INSERT OR REPLACE INTO flow_live VALUES(?,?,?,?,?)",
                    [(r["aggregate_id"], DAY, r["ticker"], r["occurred_at"], json.dumps(r)) for r in rows])
    con.commit()
    con.close()


def _svc(path, snap_dir, tickers=("SPY", "QQQ")):
    db = SqliteStore(path).start()
    svc = OrderflowService(Hub(), db, tickers=list(tickers), r=0.04, q_of=lambda t: 0.0, persist=False,
                           snapshot_dir=snap_dir)
    svc._core = ["SPY"]
    return svc, db


def _hiro(svc, t="SPY"):
    return svc.engine.snapshot(t)["hiro"]


def test_snapshot_then_increment_equals_full_replay(tmp_path):
    path, snap = tmp_path / "f.db", tmp_path / "cache"
    _insert(path, [_row(i, right="C" if i % 3 else "P", px=1.0 + (i % 7) * 0.05) for i in range(300)]
            + [_row(i, t="QQQ") for i in range(20)])
    a, db = _svc(path, snap)
    a._replay(["SPY"])
    assert a.core_ready.is_set() and a.snap_stats["replayed_rows"] == 320
    assert a.save_snapshots() == 1 and (snap / DAY / "SPY.pkl").is_file()
    db.close()
    # 之后：新成交 + 一条旧单修订（REPLACE 换新 rowid）
    _insert(path, [_row(i, px=1.15) for i in range(300, 340)] + [_row(5, px=1.19, n=250, uid="SPY-5")])
    b, db = _svc(path, snap)
    b._replay(["SPY"])
    assert b.snap_stats["loaded"] == ["SPY"]
    assert b.snap_stats["replayed_rows"] == 41 + 20  # SPY 只补增量 41 行；非核心 QQQ 全量
    db.close()
    c, db = _svc(path, None)  # 对照：无快照全量回放
    c._replay(["SPY"])
    db.close()
    hb, hc = _hiro(b), _hiro(c)
    for k, v in hc.items():
        if isinstance(v, (int, float)):
            assert hb[k] == pytest.approx(v), k
    assert _hiro(b, "QQQ") == _hiro(c, "QQQ")


def test_snapshot_invalidated_on_engine_change(tmp_path):
    path, snap = tmp_path / "f.db", tmp_path / "cache"
    _insert(path, [_row(i) for i in range(50)])
    a, db = _svc(path, snap)
    a._replay(["SPY"])
    a.save_snapshots()
    db.close()
    p = snap / DAY / "SPY.pkl"
    d = pickle.loads(p.read_bytes())
    d["sig"] = "old-formula"
    p.write_bytes(pickle.dumps(d))
    b, db = _svc(path, snap)
    b._replay(["SPY"])
    db.close()
    assert b.snap_stats["loaded"] == [] and b.snap_stats["replayed_rows"] == 50  # 口径变了 → 全量


def test_snapshots_keep_today_and_previous_day(tmp_path):
    """当日 + 最近 1 个更早的日期目录保留（12-15 事故：收盘后第一次保存就把前一日快照清光），更早的清理。"""
    path, snap = tmp_path / "f.db", tmp_path / "cache"
    for d in ("2000-01-01", "2000-01-02", "2000-01-03"):
        (snap / d).mkdir(parents=True)
    _insert(path, [_row(i) for i in range(5)])
    a, db = _svc(path, snap)
    a._replay(["SPY"])
    a.save_snapshots()
    db.close()
    assert sorted(p.name for p in snap.iterdir()) == ["2000-01-03", DAY]


def test_previous_day_snapshot_is_never_loaded_today(tmp_path):
    path, snap = tmp_path / "f.db", tmp_path / "cache"
    _insert(path, [_row(i) for i in range(30)])
    a, db = _svc(path, snap)
    a._replay(["SPY"])
    a.save_snapshots()
    db.close()
    prev = snap / "2000-01-03"
    prev.mkdir()
    (prev / "SPY.pkl").write_bytes((snap / DAY / "SPY.pkl").read_bytes())   # 内容是今天的、日期目录是旧的
    b, db = _svc(path, snap)
    b._replay(["SPY"])
    db.close()
    assert b.snap_stats["loaded"] == ["SPY"] and (prev / "SPY.pkl").is_file()   # 只读当日目录；旧目录原样保留


def test_flow_live_write_failure_is_counted_and_alerts(tmp_path, monkeypatch, caplog):
    path = tmp_path / "f.db"
    _insert(path, [_row(0)])
    db = SqliteStore(path).start()
    db.lock_retries, db.lock_backoff_s = 1, 0.01
    svc = OrderflowService(Hub(), db, tickers=["SPY"], r=0.04, q_of=lambda t: 0.0, persist=True)

    def boom(con, rows):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(OrderflowService, "_write_flow", staticmethod(boom))
    with caplog.at_level("ERROR", logger="app.services.orderflow_service"):
        svc._process([_row(i + 10) for i in range(3)], persist=True)
        svc._process([_row(i + 20) for i in range(2)], persist=True)
        deadline = time.time() + 5
        while svc.write_stats["batches_failed"] < 2 and time.time() < deadline:
            time.sleep(0.02)
    w = svc.write_stats
    assert (w["batches_failed"], w["rows_failed"], w["consecutive_failures"], w["alerting"]) == (2, 5, 2, True)
    assert (w["rows_pending"], w["rows_lost"]) == (5, 0)   # 重试用尽 → 进补录文件，不丢
    assert "database is locked" in w["last_error"] and w["last_error_at"]
    assert sum("flow_live 写库失败" in r.message for r in caplog.records) == 1   # 限频：30 s 内只报第一条
    monkeypatch.undo()   # 恢复正常写 → 告警解除、计数保留
    svc._process([_row(99)], persist=True)
    deadline = time.time() + 5
    while not svc.write_stats["batches_ok"] and time.time() < deadline:
        time.sleep(0.02)
    n = db.query("SELECT COUNT(*) n FROM flow_live")[0]["n"]
    db.close()
    assert n == 1 + 5 + 1 and (w["rows_refilled"], w["rows_pending"]) == (5, 0)   # 锁释放后的第一批带着补录一起入库
    assert (w["batches_ok"], w["alerting"], w["consecutive_failures"], w["rows_failed"]) == (1, False, 0, 5)


def test_feed_health_exposes_write_stats():
    import inspect
    from app import main
    assert '"write": a.flow.write_stats' in inspect.getsource(main)


class _Klines:
    def bars(self, t, day):
        return []


class _Replay:
    def __init__(self, db):
        self.db, self.day, self.klines = db, "2026-12-10", _Klines()

    def active(self):
        return False

    def _flow_rows(self, t, day):
        return []

    def meta(self, t):
        return None


def test_tape_warm_only_core_tickers_after_flow(settings, tmp_path):
    path = tmp_path / "f.db"
    _insert(path, [_row(i) for i in range(10)])
    db = SqliteStore(path).start()
    tape = TapeService(settings, _Replay(db), None)
    gate = threading.Event()
    tape.warm(["SPX", "SPY", "QQQ", "NVDA", "AAPL"], after=gate)
    time.sleep(0.2)
    assert tape._books == {}  # 等 HIRO 核心回放先跑完
    gate.set()
    for _ in range(100):
        if len(tape._books) >= 3 and all(b.ready.is_set() for b in tape._books.values()):
            break
        time.sleep(0.05)
    assert {k[0] for k in tape._books} == {"SPX", "SPY", "QQQ"}  # NVDA / AAPL 按需
    assert all(k[1] == datetime.now(ET).date().isoformat() for k in tape._books)  # 回放未生效 → 不预热回放日
    assert tape._books[("SPY", DAY)].n == 10
    bk = tape._book("NVDA", DAY, False, wait=2)  # 按需加载
    assert bk.ready.is_set()
    db.close()


def test_tape_warm_waits_for_replay_day(settings, tmp_path):
    """休市启动：回放日确定之前不预热，确定后要预热到回放日（否则首屏 STRIKE LADDER / FEED 现场加载）。"""
    path = tmp_path / "f.db"
    _insert(path, [_row(i) for i in range(3)])
    db = SqliteStore(path).start()
    rp = _Replay(db)
    rp.day, rp.status, rp.active = None, "loading", lambda: True
    tape = TapeService(settings, rp, None)
    tape.warm(["SPY"])
    time.sleep(0.4)
    assert tape._books == {} and not tape.warmed.is_set()
    rp.day, rp.status = "2026-12-10", "ready"
    assert tape.warmed.wait(5)
    assert ("SPY", "2026-12-10") in tape._books
    db.close()
