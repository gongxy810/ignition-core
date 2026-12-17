"""WAL 膨胀回归（2026-12-16 事故：-wal 涨到 33GB）。长游标不得钉住 WAL。"""
import sqlite3

from app.db.sqlite_store import SqliteStore


def _store(tmp_path, n=300):
    st = SqliteStore(tmp_path / "t.db", checkpoint_interval_s=3600).start()
    st.submit(lambda c: c.execute("CREATE TABLE flow_live(session_date TEXT, ticker TEXT, payload TEXT)")).result(5)
    st.submit(lambda c: c.executemany("INSERT INTO flow_live VALUES('d','SPX',?)", [(str(i),) for i in range(n)])).result(5)
    return st


def test_iter_query_paged_matches_full_and_order(tmp_path):
    st = _store(tmp_path)
    try:
        sql = "SELECT payload FROM flow_live WHERE session_date=? AND ticker=? ORDER BY rowid"
        got = [r["payload"] for r in st.iter_query(sql, ("d", "SPX"), chunk=64)]
        assert got == [str(i) for i in range(300)]
        got2 = [r["__rid"] for r in st.iter_query("SELECT rowid AS rid, payload FROM flow_live WHERE session_date=? AND ticker=? AND rowid>? ORDER BY rowid",
                                                    ("d", "SPX", 250), chunk=16)]
        assert got2 == list(range(251, 301))
    finally:
        st.close()


def test_midway_iterator_does_not_pin_wal(tmp_path):
    st = _store(tmp_path)
    try:
        it = st.iter_query("SELECT payload FROM flow_live WHERE session_date=? AND ticker=?", ("d", "SPX"), chunk=10)
        next(it)  # 迭代到一半就停住，等价于消费方 sleep / 卡住
        st.submit(lambda c: c.executemany("INSERT INTO flow_live VALUES('d','SPX',?)", [("x",)] * 50)).result(5)
        con = sqlite3.connect(st.path, isolation_level=None)
        busy, _, _ = con.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
        con.close()
        assert busy == 0, "半途的 iter_query 钉住了 WAL"
    finally:
        st.close()


def test_unpageable_sql_falls_back(tmp_path):
    st = _store(tmp_path, 20)
    try:
        rows = list(st.iter_query("SELECT payload FROM flow_live WHERE session_date=? ORDER BY rowid DESC", ("d",), chunk=7))
        assert len(rows) == 20 and rows[0]["payload"] == "19"
    finally:
        st.close()


def test_emergency_checkpoint_mode_and_snapshot(tmp_path):
    st = _store(tmp_path)
    try:
        st.wal_emergency_bytes = 1  # 任何非空 WAL 都算超线
        r = st.checkpoint_passive()
        assert r is not None and r[0] == 0
        assert "wal_bytes" in st.snapshot()
    finally:
        st.close()
