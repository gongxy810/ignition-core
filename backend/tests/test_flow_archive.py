import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest

from app.db.sqlite_store import SqliteStore
from app.services import flow_archive as fa
from app.services.flow_archive import FILE_NAME, FlowArchiver, in_window
from app.services.orderflow_service import FLOW_DDL
from app.timeutil import ET

DAYS = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]  # 周一–周五
AFTER_CLOSE = datetime(2026, 12, 18, 17, 0, tzinfo=ET)


@pytest.fixture
def env(tmp_path):
    db = SqliteStore(tmp_path / "ignition.db", checkpoint_interval_s=3600).start()

    def ddl(c):
        for s in FLOW_DDL:
            c.execute(s)
        c.execute("ALTER TABLE flow_live ADD COLUMN has_sweep INTEGER DEFAULT 0")
    db.submit(ddl).result()
    rows = []
    for d in DAYS:
        for t, n in (("SPY", 120), ("QQQ", 7)):
            for i in range(n):
                payload = {"aggregate_id": f"{d}-{t}-{i}", "ticker": t, "occurred_at": f"{d}T15:{i % 60:02d}:00Z", "i": i}
                rows.append((payload["aggregate_id"], d, t, payload["occurred_at"], json.dumps(payload), i % 2))
    db.submit_many("INSERT INTO flow_live(aggregate_id,session_date,ticker,occurred_at,payload,has_sweep) "
                   "VALUES(?,?,?,?,?,?)", rows).result()
    lake = tmp_path / "lake"
    lake.mkdir()
    now = [AFTER_CLOSE]
    arch = FlowArchiver(SimpleNamespace(lake_dir=lake), db, keep_days=3, delete_batch=50, now_fn=lambda: now[0])
    yield arch, db, lake, now
    db.close()


def counts(db):
    return {(r[0], r[1]): r[2] for r in db.query("SELECT session_date, ticker, COUNT(*) FROM flow_live GROUP BY 1, 2")}


def test_archives_days_beyond_keep_window_and_verifies_counts(env):
    arch, db, lake, _ = env
    assert arch.days_to_archive() == ["2026-12-14", "2026-12-15"]
    st = arch.run_once()
    left = counts(db)
    assert all(d >= "2026-12-16" for d, _ in left) and len(left) == 6  # 保留最近 3 个交易日，一行没动
    for d in ("2026-12-14", "2026-12-15"):
        f = lake / f"session_date_et={d}" / "symbol=SPY" / "dataset=flow_events" / FILE_NAME
        t = pq.read_table(f)
        assert t.num_rows == 120
        raw = [json.loads(x) for x in t.column("raw").to_pylist()]  # replay / flow_panel 读 raw 列
        assert {r["aggregate_id"] for r in raw} == {f"{d}-SPY-{i}" for i in range(120)}
        assert sum(t.column("has_sweep").to_pylist()) == 60
    assert st["rows_deleted"] == 2 * 127 and st["pending_days"] == [] and not st["errors"]
    assert st["last_checkpoint"]["result"][0] == 0 and st["last_checkpoint"]["wal_bytes"] == 0  # TRUNCATE 后 -wal 为 0
    assert not list(lake.rglob("*.tmp"))


def test_replay_reader_reads_archived_day(env, tmp_path):
    arch, db, lake, _ = env
    arch.run_once()
    from app.services.replay_service import ReplayService
    rp = ReplayService.__new__(ReplayService)
    rp.db, rp.s = db, SimpleNamespace(lake_dir=lake)
    rows = rp._flow_rows("QQQ", "2026-12-14")  # 库里已删 → 回落 lake raw
    assert len(rows) == 7 and rows[0]["ticker"] == "QQQ"


def test_foreign_parquet_is_never_overwritten_or_deleted(env):
    arch, db, lake, _ = env
    d = lake / "session_date_et=2026-12-14" / "symbol=SPY" / "dataset=flow_events"
    d.mkdir(parents=True)
    (d / "part-000.parquet").write_bytes(b"legacy")
    st = arch.run_once()
    assert "2026-12-14 SPY" in st["skipped"]
    assert counts(db)[("2026-12-14", "SPY")] == 120  # 没删
    assert (d / "part-000.parquet").read_bytes() == b"legacy"
    assert ("2026-12-14", "QQQ") not in counts(db)  # 同日其他标的照常归档


def test_count_mismatch_blocks_delete(env, monkeypatch):
    arch, db, lake, _ = env
    real = arch._count
    calls = {"n": 0}

    def drifting(day, t):  # 导出期间库内多出一行（模拟迟到写入）
        calls["n"] += 1
        return real(day, t) + (1 if calls["n"] == 2 else 0)
    monkeypatch.setattr(arch, "_count", drifting)
    with pytest.raises(fa.ArchiveError, match="行数校验失败"):
        arch.export("2026-12-14", "SPY")
    assert counts(db)[("2026-12-14", "SPY")] == 120
    assert not (lake / "session_date_et=2026-12-14" / "symbol=SPY" / "dataset=flow_events" / FILE_NAME).exists()


def test_resumes_after_interrupted_delete(env):
    arch, db, lake, _ = env
    n = arch.export("2026-12-14", "SPY")
    db.submit(lambda c: c.execute("DELETE FROM flow_live WHERE rowid IN (SELECT rowid FROM flow_live "
                                  "WHERE session_date='2026-12-14' AND ticker='SPY' LIMIT 70)")).result()
    assert n == 120 and arch.export("2026-12-14", "SPY") == 50  # 剩下的都在文件里 → 续删
    arch.run_once()
    assert ("2026-12-14", "SPY") not in counts(db) and not arch.state["errors"]


def test_window_and_paper_guard(env, tmp_path):
    arch, db, _, now = env
    assert in_window(datetime(2026, 12, 18, 16, 31, tzinfo=ET)) and in_window(datetime(2026, 12, 18, 8, 0, tzinfo=ET))
    assert not in_window(datetime(2026, 12, 18, 12, 0, tzinfo=ET))
    assert in_window(datetime(2026, 12, 19, 12, 0, tzinfo=ET))  # 周六
    now[0] = datetime(2026, 12, 18, 12, 0, tzinfo=ET)
    arch.run_once()
    assert len(counts(db)) == 10  # 盘中不动
    with pytest.raises(ValueError, match="paper_trades"):
        FlowArchiver(SimpleNamespace(lake_dir=tmp_path), SimpleNamespace(path=tmp_path / "paper_trades.db"))
    assert "paper" not in open(fa.__file__, encoding="utf8").read().split('"""', 2)[2].replace("paper_trades.db", "")


def test_checkpoint_truncate_resets_wal(tmp_path):
    db = SqliteStore(tmp_path / "x.db", checkpoint_interval_s=3600).start()
    try:
        db.submit(lambda c: c.execute("CREATE TABLE t(x)")).result()
        db.submit_many("INSERT INTO t VALUES(?)", [(i,) for i in range(5000)]).result()
        assert db.wal_bytes() > 0
        assert db.checkpoint_truncate()[0] == 0 and db.wal_bytes() == 0
        assert sqlite3.connect(tmp_path / "x.db").execute("SELECT COUNT(*) FROM t").fetchone()[0] == 5000
    finally:
        db.close()
