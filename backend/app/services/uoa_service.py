"""规格 2.2 异动扫描服务：只读本地 flow_live / lake，0 units。全部计算在独立线程，接口只读内存。

- 启动：排在逐笔簿预热之后，按标的回放当日（休市为回放日）成交；回放日结果落 cache/uoa，重启秒开。
- 实盘：每 UOA_TICK_MS（50 ms）按 rowid 读新行一次（一条 SQL 覆盖全部标的），关闭已完整的 50 ms 窗口并推 `uoa:{T}`。
  没有订阅者时降为每秒一次。Step 3（5 s 宽窗）每秒检查一次，配上后撤回孤腿卡片、推送组合卡片。
- 水位：上游行最多乱序约 250 ms（12-11 实测），窗口按「已见最大成交时间 − UOA_LATE_MS」关闭；UOA_LATE_MS 内没有新行则按空闲关闭。
"""
from __future__ import annotations

import hashlib
import json
import logging
import pickle
import shutil
import threading
import time
from datetime import date, datetime, time as dtime
from pathlib import Path

from app.engine import uoa
from app.engine.orderflow import print_from_nightwatch
from app.engine.tape import _delta, side_step
from app.engine.uoa import CAPS, MS, NOTES, UoaEngine, trade_from_row, upstream_strategy_card
from app.services.dealer_gex_service import in_session
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
CHUNK = 2000
YIELD_EVERY = 500    # 装载每 500 行让出一次 GIL
SNAP_S = 600.0       # 实盘日每 10 分钟存一次引擎状态快照（另：停止时存）


def _sig() -> str:
    import app.engine.orderflow as of
    h = hashlib.sha1()
    for m in (uoa, of):
        h.update(Path(m.__file__).read_bytes())
    return h.hexdigest()[:12]


class _State:
    def __init__(self, t: str, min_prem: float, delta_of):
        self.t = t
        self.eng = UoaEngine(min_prem=min_prem, delta_of=delta_of)
        self.last: dict = {}        # side_step 状态（与 TAPE 同一方向口径）
        self.max_ns = 0
        self.seen_at = 0.0
        self.rows = 0

    def ingest(self, row: dict) -> None:
        self.rows += 1
        card = upstream_strategy_card(row)
        if card is not None:
            self.eng.add_card(card)
            return
        p = print_from_nightwatch(row)
        if p is None or p.ticker != self.t:
            return
        side, _ = side_step(self.last, p)
        tr = trade_from_row(p, side, row)
        self.max_ns = max(self.max_ns, tr.ts_ns)
        self.eng.add(tr)


class UoaService:
    def __init__(self, settings, hub, db, replay, tickers: list[str], chain=None, *, now_fn=None):
        self.s, self.hub, self.db, self.replay, self.chain = settings, hub, db, replay, chain
        self.tickers = list(tickers)
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.tick_s = max(0.02, settings.UOA_TICK_MS / 1000)
        self.late_ns = int(settings.UOA_LATE_MS) * MS
        self._stop = threading.Event()
        self._th: threading.Thread | None = None
        self._lock = threading.Lock()                       # 只保护 _view 的整体替换 / 读取
        self._view: dict[str, dict[str, dict]] = {}         # 标的 → {id: 卡片}
        self._counts: dict[str, dict] = {}
        self._st: dict[str, _State] = {}
        self._bars: dict[str, dict] = {}
        self._cursor = 0
        self.day: str | None = None
        self.is_rp = False
        self.ready: set[str] = set()
        self.stats = {"pushed_batches": 0, "pushed_cards": 0, "retracted": 0, "errors": 0, "last_error": None, "max_tick_ms": 0.0,
                      "load_s": None, "snap_loaded": [], "fed": [], "snap_saved_at": None}
        self._rp_todo: list[str] = []
        self._rp_want: set[str] = set()
        self._pre: dict[tuple, dict] = {}   # 订单流启动回放旁路预先喂好的状态：(day, t) → {st, cursor, done}
        self._snap_at = time.monotonic()

    # ---------------- 生命周期 ----------------
    def start(self, after: threading.Event | None = None) -> None:
        self._th = threading.Thread(target=self._loop, args=(after,), name="uoa", daemon=True)
        self._th.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        if self._th:
            self._th.join(timeout)
            if not self._th.is_alive():
                self._save_states()

    def _loop(self, after) -> None:
        end = time.monotonic() + 900
        while after is not None and not after.is_set() and time.monotonic() < end and not self._stop.wait(0.2):
            pass
        next3 = 0.0
        while not self._stop.is_set():
            try:
                tgt = self._target()
                if tgt and tgt != (self.day, self.is_rp):
                    self._load(*tgt)
                elif self.is_rp and self._rp_todo:
                    self._bg_step()
                if self.day and not self.is_rp:
                    t0 = time.perf_counter()
                    self.tick(step3=time.monotonic() >= next3)
                    if time.monotonic() >= next3:
                        next3 = time.monotonic() + 1.0
                    self.stats["max_tick_ms"] = max(self.stats["max_tick_ms"], round((time.perf_counter() - t0) * 1000, 1))
                    if time.monotonic() - self._snap_at >= SNAP_S:
                        self._save_states()
            except Exception as e:  # noqa: BLE001
                self.stats["errors"] += 1
                self.stats["last_error"] = str(e)[:200]
                log.warning("异动扫描失败: %s", e)
                self._stop.wait(2.0)
            self._stop.wait(self.tick_s if not self.is_rp and self._watched() else 1.0)

    def _watched(self) -> bool:
        return any(p.startswith(("uoa:", "*")) for sub in list(self.hub._subs) for p in tuple(sub.patterns))

    def _target(self) -> tuple[str, bool] | None:
        if not self.replay.active():
            return self.now_fn().astimezone(ET).date().isoformat(), False
        if not self.replay.day:   # 回放日一确定就开始（不等回放服务把全部标的算完）
            return None
        return self.replay.day, True

    # ---------------- Δ（与 FEED 同一口径：链 Δ 优先，其次 BSM） ----------------
    def _spot(self, t: str, ts_ns: int) -> float | None:
        if not self.is_rp:
            q = self.hub.latest(f"quote:{t}")
            try:
                v = float(q["quote"]["last_price"]) if q else 0.0
                if v > 0:
                    return v
            except (KeyError, TypeError, ValueError):
                pass
        if t not in self._bars:
            self._bars[t] = {b["time"]: b["close"] for b in self.replay.klines.bars(t, self.day)}
        m = (wall(datetime.fromtimestamp(ts_ns / 1e9, ET)) // 60 + 1) * 60
        return self._bars[t].get(m) or self._bars[t].get(m - 60)

    def _delta_of(self, tr) -> float | None:
        from types import SimpleNamespace
        p = SimpleNamespace(ticker=tr.root, expiry=tr.expiry, is_call=tr.is_call, strike=tr.strike, spot=tr.spot, iv=tr.iv,
                            ts=datetime.fromtimestamp(tr.ts_ns / 1e9, ET))
        lookup = None if self.is_rp or self.chain is None else self.chain.delta_lookup
        return _delta(p, tr.spot or self._spot(tr.root, tr.ts_ns), self.s.RATE_R, self.s.div_yield(tr.root), lookup)

    def _live_delta(self, tr) -> float | None:
        """旁路预喂（当日实盘）用：不依赖 self.day（装载前尚未设定），现价取 hub 报价。"""
        from types import SimpleNamespace
        p = SimpleNamespace(ticker=tr.root, expiry=tr.expiry, is_call=tr.is_call, strike=tr.strike, spot=tr.spot, iv=tr.iv,
                            ts=datetime.fromtimestamp(tr.ts_ns / 1e9, ET))
        spot = tr.spot
        if not spot:
            q = self.hub.latest(f"quote:{tr.root}")
            try:
                spot = float(q["quote"]["last_price"]) if q else None
            except (KeyError, TypeError, ValueError):
                spot = None
        lookup = self.chain.delta_lookup if self.chain is not None else None
        return _delta(p, spot, self.s.RATE_R, self.s.div_yield(tr.root), lookup)

    # ---------------- 引擎状态快照（实盘日：重启只补游标之后的增量） ----------------
    def _snap_path(self, day: str, t: str) -> Path:
        return self.s.data_root / "cache" / "uoa_state" / day / f"{t}.pkl"

    def _snap_sig(self) -> str:
        return f"{_sig()}:{self.s.UOA_MIN_PREMIUM}:{hashlib.sha1(Path(__file__).read_bytes()).hexdigest()[:8]}"

    def _save_states(self) -> int:
        self._snap_at = time.monotonic()
        if not self.day or self.is_rp or not self._st:
            return 0
        day, cur, sig, n = self.day, self._cursor, self._snap_sig(), 0
        root = self._snap_path(day, "x").parent
        try:
            root.mkdir(parents=True, exist_ok=True)
            for old in sorted((x for x in root.parent.iterdir() if x.is_dir() and x.name < day), reverse=True)[1:]:
                shutil.rmtree(old, ignore_errors=True)
        except OSError as e:
            log.warning("异动状态快照目录不可写: %s", e)
            return 0
        for t, st in list(self._st.items()):
            fn, st.eng.delta_of = st.eng.delta_of, None
            p = self._snap_path(day, t)
            try:
                with p.with_suffix(".tmp").open("wb") as f:
                    pickle.dump({"sig": sig, "day": day, "t": t, "cursor": cur, "st": st}, f, protocol=5)
                p.with_suffix(".tmp").replace(p)
                n += 1
            except (OSError, pickle.PicklingError, TypeError, AttributeError) as e:
                log.warning("异动状态快照写入失败 %s: %s", t, e)
            finally:
                st.eng.delta_of = fn
            time.sleep(0.001)
        self.stats["snap_saved_at"] = time.time()
        return n

    def _load_state(self, day: str, t: str) -> tuple["_State", int] | None:
        p = self._snap_path(day, t)
        if not p.is_file():
            return None
        try:
            with p.open("rb") as f:
                d = pickle.load(f)
            if d.get("sig") != self._snap_sig() or d.get("day") != day or d.get("t") != t:
                return None
            top = int(self.db.query("SELECT MAX(rowid) AS m FROM flow_live")[0]["m"] or 0)
            if int(d["cursor"]) > top:
                return None
            return d["st"], int(d["cursor"])
        except Exception as e:  # noqa: BLE001
            log.info("异动状态快照不可用 %s %s: %s", day, t, e)
            return None

    # ---------------- 订单流启动回放旁路 ----------------
    def replay_begin(self, day: str, t: str) -> int | None:
        """只在盘中预喂当日实盘状态：盘后 / 盘前异动扫描看的是回放日（另有结果缓存），预喂的状态不会被采用、白占内存。"""
        now = self.now_fn()
        if day != now.astimezone(ET).date().isoformat() or t not in self.tickers or not in_session(now):
            return None
        if (self.day == day and t in self._st) or (day, t) in self._pre:
            return None
        got = self._load_state(day, t)
        st, cur = got if got else (_State(t, self.s.UOA_MIN_PREMIUM, None), 0)
        st.eng.delta_of = self._live_delta
        self._pre[(day, t)] = {"st": st, "cursor": cur, "done": threading.Event(), "n": 0}
        return cur

    def replay_page(self, day: str, t: str, rows) -> None:
        pre = self._pre.get((day, t))
        if pre is None:
            return
        st = pre["st"]
        for rid, row in rows:
            st.ingest(row)
            pre["cursor"] = rid
            pre["n"] += 1
            if pre["n"] % CHUNK == 0:
                st.eng.step(st.max_ns - 1_000 * MS)
                st.eng.step3(st.max_ns - 1_000 * MS)
            if pre["n"] % YIELD_EVERY == 0:
                time.sleep(0)

    def replay_end(self, day: str, t: str) -> None:
        pre = self._pre.get((day, t))
        if pre is not None:
            pre["done"].set()
            self.stats["fed"].append(t)

    def _adopt(self, day: str, is_rp: bool, t: str) -> tuple["_State", int]:
        """(状态, 已含游标)：旁路预喂 > 当日快照 > 从零。"""
        if not is_rp:
            pre = self._pre.pop((day, t), None)
            if pre is not None:
                pre["done"].wait(900)
                pre["st"].eng.delta_of = self._delta_of
                return pre["st"], pre["cursor"]
            got = self._load_state(day, t)
            if got is not None:
                got[0].eng.delta_of = self._delta_of
                self.stats["snap_loaded"].append(t)
                return got
        return _State(t, self.s.UOA_MIN_PREMIUM, self._delta_of), 0

    # ---------------- 装载一天 ----------------
    def _cache_path(self, day: str, t: str) -> Path:
        return self.s.data_root / "cache" / "uoa" / day / f"{t}.json"

    def _rows_sig(self, day: str, t: str) -> str:
        try:
            r = self.db.query("SELECT COUNT(*) AS n, MAX(rowid) AS m FROM flow_live WHERE session_date=? AND ticker=?", (day, t))[0]
            return f"{_sig()}:{self.s.UOA_MIN_PREMIUM}:{r['n']}:{r['m']}"
        except Exception:  # noqa: BLE001
            return f"{_sig()}:{self.s.UOA_MIN_PREMIUM}:0"

    def _load(self, day: str, is_rp: bool) -> None:
        t0 = time.monotonic()
        with self._lock:
            self._view, self._counts = {}, {}
        self.day, self.is_rp, self.ready = day, is_rp, set()
        self._st, self._bars = {}, {}
        try:
            self._cursor = int(self.db.query("SELECT MAX(rowid) AS m FROM flow_live")[0]["m"] or 0)
        except Exception:  # noqa: BLE001
            self._cursor = 0
        if is_rp:       # 回放日不用实盘预喂：释放
            self._pre = {k: v for k, v in self._pre.items() if k[0] != day}
        if not is_rp:   # 旁路预喂的状态可能已读到更新的行：游标取最大，避免实盘 tick 重复计入
            for (d, _t), pre in list(self._pre.items()):
                if d == day:
                    pre["done"].wait(900)
                    self._cursor = max(self._cursor, pre["cursor"])
        final = is_rp and datetime.combine(date.fromisoformat(day), dtime(16, 20), ET) <= self.now_fn()
        order = self.s.warm_order(self.tickers)
        if is_rp:       # 回放日：核心标的同步建，其余进后台队列（_loop 每轮建一个，被请求的插队）
            core = [t for t in order if t in self.s.WARM_TICKERS] or order
            self._rp_todo, self._rp_want = [t for t in order if t not in core], set()
            order = core
        else:
            self._rp_todo, self._rp_want = [], set()
        for t in order:
            if not self._load_one(day, is_rp, t, final):
                return
        self.stats["load_s"] = round(time.monotonic() - t0, 1)
        log.info("异动扫描就绪 %s：%d 张卡片（%.1f s%s）", day, sum(len(v) for v in self._view.values()), self.stats["load_s"],
                 f"；后台待建 {len(self._rp_todo)} 个" if self._rp_todo else "")

    def _bg_step(self) -> None:
        """回放日非核心标的：每轮建一个（被 view 请求的先建），写结果缓存。"""
        if not self._rp_todo or not self.is_rp or not self.day:
            return
        want = [t for t in self._rp_todo if t in self._rp_want]
        t = (want or self._rp_todo)[0]
        self._rp_todo.remove(t)
        self._rp_want.discard(t)
        final = datetime.combine(date.fromisoformat(self.day), dtime(16, 20), ET) <= self.now_fn()
        self._load_one(self.day, True, t, final)
        if not self._rp_todo:
            log.info("异动扫描回放后台补建完成 %s", self.day)

    def _load_one(self, day: str, is_rp: bool, t: str, final: bool) -> bool:
        """装载一个标的；被 stop 打断返回 False。"""
        if self._stop.is_set():
            return False
        sig = self._rows_sig(day, t) if final else None
        if sig and (c := self._read_cache(day, t, sig)) is not None:
            self._set(t, c["cards"], c["counts"])
            return True
        st, lo = self._adopt(day, is_rp, t)
        self._st[t] = st
        for i, row in enumerate(self._rows(day, t, self._cursor, is_rp, lo), 1):
            st.ingest(row)
            if i % CHUNK == 0:
                st.eng.step(st.max_ns - 1_000 * MS)  # 回放按 1 s 水位，乱序余量更大
                st.eng.step3(st.max_ns - 1_000 * MS)
            if i % YIELD_EVERY == 0:
                time.sleep(0.001)  # 让出 GIL
                if self._stop.is_set():
                    return False
        if is_rp:
            st.eng.flush()
        else:
            st.eng.step(st.max_ns - self.late_ns)
        self._set(t, list(st.eng.cards.values()), dict(st.eng.counts))
        if sig and st.rows:
            self._write_cache(day, t, {"sig": sig, "cards": list(st.eng.cards.values()), "counts": dict(st.eng.counts)})
        if is_rp:
            self._st.pop(t, None)  # 回放日不会再有新行，释放状态
        return True

    def _rows(self, day: str, t: str, cursor: int, is_rp: bool, lo: int = 0):
        n = 0
        try:
            for r in self.db.iter_query("SELECT payload FROM flow_live WHERE session_date=? AND ticker=? AND rowid>? AND rowid<=? "
                                        "ORDER BY rowid", (day, t, lo, cursor)):
                n += 1
                try:
                    yield json.loads(r["payload"])
                except (TypeError, ValueError):
                    continue
        except Exception as e:  # noqa: BLE001  （表不存在等）
            log.debug("flow_live 读取失败 %s %s: %s", t, day, e)
        if n == 0 and is_rp and lo == 0:
            yield from self.replay._flow_rows(t, day)

    def _read_cache(self, day: str, t: str, sig: str) -> dict | None:
        try:
            d = json.loads(self._cache_path(day, t).read_text(encoding="utf-8"))
            return d if d.get("sig") == sig else None
        except (OSError, ValueError):
            return None

    def _write_cache(self, day: str, t: str, d: dict) -> None:
        p = self._cache_path(day, t)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(d), encoding="utf-8")
            tmp.replace(p)
        except OSError as e:
            log.warning("异动缓存写入失败 %s: %s", p, e)

    def _set(self, t: str, cards: list[dict], counts: dict) -> None:
        with self._lock:
            self._view[t] = {c["id"]: c for c in cards}
            self._counts[t] = counts
        self.ready.add(t)

    # ---------------- 实盘 ----------------
    def tick(self, step3: bool = False) -> int:
        now = time.monotonic()
        try:
            rows = self.db.query("SELECT rowid AS rid, ticker, session_date AS d, payload FROM flow_live WHERE rowid>? ORDER BY rowid LIMIT 20000",
                                 (self._cursor,))
        except Exception:  # noqa: BLE001  表还没建
            rows = []
        for r in rows:
            self._cursor = r["rid"]
            st = self._st.get(r["ticker"])
            if st is None or r["d"] != self.day:
                continue
            try:
                st.ingest(json.loads(r["payload"]))
            except (TypeError, ValueError):
                continue
            st.seen_at = now
        n = 0
        for t, st in self._st.items():
            idle = now - st.seen_at > self.late_ns / 1e9
            wm = st.max_ns + 10_000 * MS if idle else st.max_ns - self.late_ns
            eng = st.eng
            if not (eng._single or eng._multi or eng._new or eng._removed or (step3 and eng._resid)):
                continue
            new, gone = eng.step(wm)
            if step3 and eng._resid:
                wm3 = st.max_ns + int((now - st.seen_at) * 1e9) - self.late_ns
                n3, g3 = eng.step3(wm3)
                new, gone = [c for c in new if c["id"] not in g3] + n3, gone + g3
            if not new and not gone:
                continue
            with self._lock:
                v = self._view.setdefault(t, {})
                for cid in gone:
                    v.pop(cid, None)
                v.update({c["id"]: c for c in new})
                self._counts[t] = dict(eng.counts)
            self.hub.publish_threadsafe(f"uoa:{t}", {"type": "uoa", "ticker": t, "day": self.day, "cards": new, "removed": gone}, lossless=True)
            self.stats["pushed_batches"] += 1
            self.stats["pushed_cards"] += len(new)
            self.stats["retracted"] += len(gone)
            n += len(new)
        return n

    # ---------------- 查询 ----------------
    def view(self, ticker: str = "", types: list[str] | None = None, limit: int = 300, min_usd: float = 0.0) -> dict:
        if ticker and ticker in self._rp_todo:      # 回放日非核心：插队
            self._rp_want.add(ticker)
        with self._lock:
            cards = [c for t, v in self._view.items() if not ticker or t == ticker for c in v.values()]
            counts: dict[str, int] = {}
            for t, cn in self._counts.items():
                if not ticker or t == ticker:
                    for k, n in cn.items():
                        counts[k] = counts.get(k, 0) + n
        cards = [c for c in cards if c["prem"] >= min_usd and (not types or c["type"] in types)]
        shown: dict[str, int] = {}
        for c in cards:
            shown[c["type"]] = shown.get(c["type"], 0) + 1
        total = len(cards)
        cards.sort(key=lambda c: (c["ts"], c["id"]), reverse=True)
        want = [ticker] if ticker else self.tickers
        loading = self.day is None or any(t not in self.ready for t in want)
        status = "ok" if cards or not loading else "warming"
        return {"status": status, "detail": "正在从本地成交重构异动" if status == "warming" else None, "loading": loading, "day": self.day,
                "replay": {"day": self.day} if self.is_rp else None, "min_premium": self.s.UOA_MIN_PREMIUM, "total": total,
                "by_type": shown, "all_clusters": counts, "cards": cards[:limit], "caps": CAPS, "notes": NOTES}

    def health(self) -> dict:
        with self._lock:
            n = sum(len(v) for v in self._view.values())
        return {**self.stats, "day": self.day, "replay": self.is_rp, "ready": len(self.ready), "tickers": len(self.tickers), "cards": n,
                "caps": CAPS}
