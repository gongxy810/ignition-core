"""STRIKE LADDER / FEED / IV SKEW 的数据服务（全部在线程里算，接口层 asyncio.to_thread 调用）。

- 当日逐笔：ignition.db flow_live（实时落盘的夜航社 flow 推送原文，0 额外 units）；
  当日没有且处于休市 / 盘前 → 回放日（ReplayService.day）的 flow_live → lake flow_events。
- OI 阶梯：Moomoo 链快照（AnalyticsService.surface[T]["chain"]）；休市 → 回放日最后一帧本地链快照。SPX 无链 → unavailable。
- IV SKEW 的 OTM 表：同一条链的最近到期日原始 IV（module3-5 §3.2 口径的 ATM IV 取 eSSVI 曲面值）。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import pickle
import shutil
import threading
from collections import deque
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from app.engine.aggressor import stat_key
from app.engine.orderflow import Print, print_from_nightwatch
from app.engine.tape import BIG_USD, M, add_print, feed_row, ladder, pick_rows, side_step
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
WAIT_S = 1.5        # 请求最多等预热 1.5 s，之后返回 warming（不挂起）
REFRESH_S = 2.0     # 当日簿增量刷新间隔
RECENT_MAX = 60_000
TAIL_MAX = 1_000
YIELD_EVERY = 500    # 预热 / 增量读每 500 行让出一次 GIL
SNAP_S = 600.0       # 当日簿每 10 分钟存一次快照（另：停止时存；回放日簿载入完成即存）
SNAP_KEEP_DAYS = 2   # 快照目录保留最近 2 个交易日
SNAP_CHUNK = 50_000  # by_uid 每块条数（块间让出 GIL）


def _tape_sig() -> str:
    """逐笔簿快照口径签名：方向分类 / 统计 / 簿结构源码一变，旧快照作废（全量重建）。"""
    import app.engine.aggressor as ag
    import app.engine.orderflow as of
    import app.engine.tape as tp
    h = hashlib.sha1()
    for m in (ag, of, tp):
        h.update(Path(m.__file__).read_bytes())
    h.update(Path(__file__).read_bytes())
    return h.hexdigest()[:12]


def _empty(t: str, warming: bool, extra: dict) -> dict:
    if warming:
        return {"ticker": t, "status": "warming", "detail": "正在从本地 ignition.db / lake 预热当日逐笔", **extra}
    return {"ticker": t, "status": "unavailable", "detail": "当日与最近交易日均无本地期权逐笔", **extra}


class _Book:
    """一个 (标的, 交易日) 的逐笔内存簿：当日累计分桶 + 最近成交 + FEED 尾部（方向在入簿时按时间顺序算好）。"""

    def __init__(self, t: str, day: str, is_rp: bool):
        self.t, self.day, self.is_rp = t, day, is_rp
        self.cursor = 0
        self.n = 0
        self.agg: dict[float, dict] = {}
        self.recent: deque = deque(maxlen=RECENT_MAX)
        self.tags: deque = deque(maxlen=RECENT_MAX)   # 与 recent 一一对应的 (side, tag)
        self.tag_stats: dict[tuple, list] = {}        # 全日 (标签, d_full) → [笔数, 张数, 权利金]
        self.contract_stats: dict[str, dict[tuple, list]] = {}  # 同上，按合约
        self.tail: deque = deque(maxlen=TAIL_MAX)
        self.big: deque = deque(maxlen=TAIL_MAX)
        self.last: dict = {}
        self.by_uid: dict[str, tuple] = {}   # aggregate_id → (strike, is_call, price, size, seq, 统计键, 合约代码) 当前有效行
        self.seqs: dict[int, int] = {}        # id(Print) → seq（仅窗口内对象）
        self.seq = 0
        self.replaced = 0
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.loading = threading.Event()
        self._refresh = threading.Lock()
        self.refreshed = 0.0
        self.error: str | None = None

    def claim(self) -> bool:
        with self.lock:
            if self.loading.is_set():
                return False
            self.loading.set()
            return True

    def claim_refresh(self) -> bool:
        return self._refresh.acquire(blocking=False)

    def release_refresh(self) -> None:
        self._refresh.release()

    def add(self, row: dict) -> None:
        p = print_from_nightwatch(row)
        if p is None or p.ticker != self.t:
            return
        side, tag = side_step(self.last, p)
        x = (p, side, tag)
        with self.lock:
            old = self.by_uid.get(p.uid)
            if old is not None:  # 同一 aggregate_id 修订：整行替换，累计按差值（先减旧行再加新行）
                _undo(self.agg, old)
                for st in (self.tag_stats, self.contract_stats.setdefault(old[6], {})):
                    _stat(st, old[5], old[2], old[3], -1)
                self.replaced += 1
            else:
                self.n += 1
            self.seq += 1
            key = stat_key(p, side, tag)
            cst = self.contract_stats.setdefault(p.contract, {})
            _stat(self.tag_stats, key, p.price, p.size, 1)
            _stat(cst, key, p.price, p.size, 1)
            self.by_uid[p.uid] = (p.strike, p.is_call, p.price, p.size, self.seq, key, p.contract)  # 紧凑：只留撤销所需
            self.seqs[id(p)] = self.seq
            add_print(self.agg, p)
            self.recent.append(p)
            self.tags.append((side, tag))
            self.tail.append(x)
            if p.price * p.size * M >= BIG_USD:
                self.big.append(x)
            if len(self.seqs) > 4 * (RECENT_MAX + 2 * TAIL_MAX):  # 清理已滑出窗口的对象（摊销）
                live = {id(q) for q in self.recent} | {id(y[0]) for y in self.tail} | {id(y[0]) for y in self.big}
                self.seqs = {k: v for k, v in self.seqs.items() if k in live}

    # ---------------- 快照（重启只补游标之后的增量） ----------------
    def dump(self, f, sig: str) -> None:
        """调用方持 _refresh（无并发增量）。锁内只做浅拷贝，序列化在锁外分块进行。"""
        with self.lock:
            head = {"sig": sig, "t": self.t, "day": self.day, "is_rp": self.is_rp, "cursor": self.cursor, "n": self.n,
                    "seq": self.seq, "replaced": self.replaced, "agg": {k: dict(v) for k, v in self.agg.items()},
                    "recent": list(self.recent), "tags": list(self.tags), "tail": list(self.tail), "big": list(self.big),
                    "last": dict(self.last), "tag_stats": {k: list(v) for k, v in self.tag_stats.items()},
                    "contract_stats": {c: {k: list(v) for k, v in d.items()} for c, d in self.contract_stats.items()}}
            seqs = self.seqs
            head["seq_recent"] = [seqs.get(id(p)) for p in head["recent"]]
            head["seq_tail"] = [seqs.get(id(x[0])) for x in head["tail"]]
            head["seq_big"] = [seqs.get(id(x[0])) for x in head["big"]]
            by_uid = dict(self.by_uid)
        items = list(by_uid.items())
        head["chunks"] = -(-len(items) // SNAP_CHUNK)
        pickle.dump(head, f, protocol=5)
        for i in range(0, len(items), SNAP_CHUNK):
            f.write(pickle.dumps(items[i:i + SNAP_CHUNK], protocol=5))
            time.sleep(0.001)

    def restore(self, f, sig: str) -> bool:
        head = pickle.load(f)
        if head.get("sig") != sig or head.get("t") != self.t or head.get("day") != self.day:
            return False
        by_uid: dict = {}
        for _ in range(int(head["chunks"])):
            by_uid.update(pickle.load(f))
            time.sleep(0)
        seqs: dict[int, int] = {}
        for objs, sq, get in ((head["recent"], head["seq_recent"], lambda o: o), (head["tail"], head["seq_tail"], lambda o: o[0]),
                              (head["big"], head["seq_big"], lambda o: o[0])):
            for o, v in zip(objs, sq):
                if v is not None:
                    seqs[id(get(o))] = v
        with self.lock:
            self.cursor, self.n, self.seq, self.replaced = int(head["cursor"]), head["n"], head["seq"], head["replaced"]
            self.agg, self.last, self.tag_stats, self.contract_stats = head["agg"], head["last"], head["tag_stats"], head["contract_stats"]
            self.recent = deque(head["recent"], maxlen=RECENT_MAX)
            self.tags = deque(head["tags"], maxlen=RECENT_MAX)
            self.tail = deque(head["tail"], maxlen=TAIL_MAX)
            self.big = deque(head["big"], maxlen=TAIL_MAX)
            self.by_uid, self.seqs = by_uid, seqs
        return True

    def restore_from(self, o: "_Book") -> None:
        with self.lock:
            for k in ("cursor", "n", "seq", "replaced", "agg", "last", "tag_stats", "contract_stats", "recent", "tags", "tail",
                      "big", "by_uid", "seqs"):
                setattr(self, k, getattr(o, k))

    def snap(self, name: str) -> list:
        """只返回仍有效的行（被同 aggregate_id 新行替换掉的旧行剔除）。"""
        with self.lock:
            items = list(getattr(self, name))
            ok = lambda p: self.by_uid.get(p.uid, (0, 0, 0, 0, -1))[4] == self.seqs.get(id(p))  # noqa: E731
            out = [p for p in items if ok(p)] if name == "recent" else [x for x in items if ok(x[0])]
            return out

    # ---------------- 规格 2.1 Time & Sales ----------------
    WINDOW_TEXT = f"合约明细取最近 {RECENT_MAX:,} 笔内的成交；统计为全日"

    def _live_seq(self, p: Print) -> int | None:
        """仍有效（未被同 aggregate_id 新行替换）→ seq，否则 None。调用方持锁。"""
        sq = self.seqs.get(id(p))
        cur = self.by_uid.get(p.uid)
        return sq if cur is not None and cur[4] == sq else None

    def time_sales(self, contract: str | None, limit: int, min_usd: float) -> tuple[list[tuple], dict]:
        """(最近 limit 笔 [(Print, d_full, tag, seq)]，按成交时间新 → 旧；全日统计)。contract 不带 O: 前缀。"""
        with self.lock:
            # 锁内只做浅拷贝（毫秒级），筛选与排序在锁外
            items, tags = list(self.recent), list(self.tags)
            if contract:
                src = self.contract_stats.get(contract) or self.contract_stats.get(f"O:{contract}") or {}
            else:
                src = self.tag_stats
            stats = {k: list(v) for k, v in src.items()}
        names = {contract, f"O:{contract}"} if contract else None
        out: list[tuple] = []
        # 到达顺序与成交时间只有小幅错位：多取一些再按成交时间排序
        need = limit + 500
        for p, (sd, tg) in zip(reversed(items), reversed(tags)):
            if names is not None and p.contract not in names:
                continue
            if p.price * p.size * M < min_usd:
                continue
            sq = self._live_seq(p)
            if sq is None:
                continue
            out.append((p, sd, tg, sq))
            if len(out) >= need:
                break
        out.sort(key=lambda x: (x[0].ts, x[3]), reverse=True)
        return out[:limit], stats

    def since(self, seq: int, limit: int) -> tuple[list[tuple], int, int]:
        """seq 之后的新行（旧 → 新，最多 limit 笔）、当前 seq、因超限未返回的笔数。"""
        with self.lock:
            out: list[tuple] = []
            for p, (sd, tg) in zip(reversed(self.recent), reversed(self.tags)):
                sq = self.seqs.get(id(p), 0)
                if sq <= seq or len(out) >= limit:
                    break
                if self._live_seq(p) is not None:
                    out.append((p, sd, tg, sq))
            lowest = out[-1][3] if out else self.seq
            return out[::-1], self.seq, max(0, lowest - seq - 1) if len(out) >= limit else 0


def _stat(st: dict, key: tuple, price: float, size: float, sign: int) -> None:
    b = st.get(key)
    if b is None:
        b = st[key] = [0, 0.0, 0.0]
    b[0] += sign
    b[1] += sign * size
    b[2] += sign * price * size * M


def _undo(agg: dict[float, dict], old: tuple) -> None:
    strike, is_call, price, size = old[:4]
    b = agg.get(strike)
    if b is None:
        return
    prem = price * size * M
    k = "call" if is_call else "put"
    b[f"{k}_prem"] -= prem
    b[f"{k}_vol"] -= size
    if prem >= BIG_USD:
        b[f"{k}_big"] -= 1


class TapeService:
    def __init__(self, settings, replay, analytics, hub=None, chain=None, *, now_fn=None):
        self.warmed = threading.Event()  # 核心标的逐笔簿预热完成（更低优先级的后台任务等它）
        self.s, self.replay, self.analytics, self.hub, self.chain = settings, replay, analytics, hub, chain
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self._lock = threading.Lock()
        self._books: dict[tuple, _Book] = {}
        self._surf_cache: dict[tuple, dict] = {}
        self._sig: str | None = None
        self._saved: dict[tuple, int] = {}      # (t, day) → 最近一次快照的游标
        self._fed: set[tuple] = set()           # 由订单流启动回放旁路喂数的簿
        self._stop = threading.Event()
        self.snap_stats = {"loaded": [], "saved": 0, "last_save_s": None, "fed": []}

    # ---------------- 逐笔来源：增量内存簿（启动预热，之后只读 rowid 游标之后的新行） ----------------
    def _book(self, t: str, day: str, is_rp: bool, wait: float | None = None) -> "_Book":
        key = (t, day)
        with self._lock:
            bk = self._books.get(key)
            if bk is None:
                bk = self._books[key] = _Book(t, day, is_rp)
        if not bk.loading.is_set() and bk.claim():
            threading.Thread(target=self._load, args=(bk,), name=f"tape-warm-{t}-{day}", daemon=True).start()
        if not bk.ready.is_set():
            bk.ready.wait(WAIT_S if wait is None else wait)
        elif not is_rp and time.monotonic() - bk.refreshed > REFRESH_S and bk.claim_refresh():
            try:
                self._ingest_sql(bk)
            finally:
                bk.release_refresh()
        return bk

    def live_book(self, t: str, day: str) -> "_Book | None":
        """当日簿并立即增量刷新（逐笔推送线程用，不等预热）；未就绪 → None。"""
        bk = self._book(t, day, False, wait=0)
        if not bk.ready.is_set():
            return None
        if bk.claim_refresh():
            try:
                self._ingest_sql(bk)
            finally:
                bk.release_refresh()
        return bk

    # ---------------- 快照 ----------------
    def sig(self) -> str:
        if self._sig is None:
            self._sig = _tape_sig()
        return self._sig

    def _snap_dir(self) -> Path | None:
        root = getattr(self.s, "data_root", None)
        return Path(root) / "cache" / "tape" if root else None

    def _snap_path(self, t: str, day: str) -> Path | None:
        d = self._snap_dir()
        return d / day / f"{t}.pkl" if d else None

    def _restore(self, bk: "_Book") -> bool:
        p = self._snap_path(bk.t, bk.day)
        if p is None or not p.is_file():
            return False
        try:
            with p.open("rb") as f:
                fresh = _Book(bk.t, bk.day, bk.is_rp)
                if not fresh.restore(f, self.sig()):
                    return False
            top = self.replay.db.query("SELECT MAX(rowid) AS m FROM flow_live")[0]["m"] or 0
            if fresh.cursor > top:       # 库被替换 / 回退：游标无效
                return False
            bk.restore_from(fresh)
            self._saved[(bk.t, bk.day)] = bk.cursor
            self.snap_stats["loaded"].append(f"{bk.t}@{bk.day}")
            return True
        except Exception as e:  # noqa: BLE001  （损坏 / 旧格式）
            log.info("逐笔簿快照不可用 %s %s: %s", bk.t, bk.day, e)
            return False

    def save_book(self, bk: "_Book", *, force: bool = False) -> bool:
        p = self._snap_path(bk.t, bk.day)
        if p is None or not bk.ready.is_set() or bk.error or bk.n == 0:
            return False
        if not force and self._saved.get((bk.t, bk.day)) == bk.cursor:
            return False
        if not bk._refresh.acquire(timeout=30):
            return False
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            t0 = time.monotonic()
            with tmp.open("wb") as f:
                bk.dump(f, self.sig())
            tmp.replace(p)
            self._saved[(bk.t, bk.day)] = bk.cursor
            self.snap_stats["saved"] += 1
            self.snap_stats["last_save_s"] = round(time.monotonic() - t0, 2)
            self._prune(bk.day)
            return True
        except OSError as e:
            log.warning("逐笔簿快照写入失败 %s %s: %s", bk.t, bk.day, e)
            return False
        finally:
            bk._refresh.release()

    def _prune(self, day: str) -> None:
        d = self._snap_dir()
        with contextlib.suppress(OSError):
            olds = sorted((x for x in d.iterdir() if x.is_dir() and x.name < day), reverse=True)
            for old in olds[SNAP_KEEP_DAYS - 1:]:
                shutil.rmtree(old, ignore_errors=True)

    def save_all(self) -> int:
        with self._lock:
            books = list(self._books.values())
        return sum(self.save_book(bk) for bk in books)

    def _saver(self) -> None:
        while not self._stop.wait(SNAP_S):
            try:
                self.save_all()
            except Exception as e:  # noqa: BLE001
                log.warning("逐笔簿定时快照失败: %s", e)

    def stop(self) -> None:
        self._stop.set()
        self.save_all()

    # ---------------- 订单流启动回放旁路（同一次 json.loads） ----------------
    def replay_begin(self, day: str, t: str) -> int | None:
        """只接当日核心标的：认领簿（之后的请求不再另起预热线程），先载快照，返回游标；已被认领 → None。"""
        today = self.now_fn().astimezone(ET).date().isoformat()
        if day != today or t not in self.s.WARM_TICKERS:
            return None
        key = (t, day)
        with self._lock:
            bk = self._books.get(key)
            if bk is None:
                bk = self._books[key] = _Book(t, day, False)
        if not bk.claim():
            return None
        self._restore(bk)
        self._fed.add(key)
        return bk.cursor

    def replay_page(self, day: str, t: str, rows) -> None:
        bk = self._books.get((t, day))
        if bk is None or (t, day) not in self._fed:
            return
        for i, (rid, row) in enumerate(rows, 1):
            bk.add(row)
            bk.cursor = rid
            if i % YIELD_EVERY == 0:
                time.sleep(0)

    def replay_end(self, day: str, t: str) -> None:
        bk = self._books.get((t, day))
        if bk is None or (t, day) not in self._fed:
            return
        self._fed.discard((t, day))
        bk.refreshed = 0.0                 # 下次访问立刻补读旁路结束后的增量
        bk.ready.set()
        self.snap_stats["fed"].append(f"{t}@{day}")
        threading.Thread(target=self.save_book, args=(bk,), name=f"tape-snap-{t}", daemon=True).start()

    def _load(self, bk: "_Book") -> None:
        try:
            self._restore(bk)
            n = self._ingest_sql(bk) + bk.n
            if n == 0:  # flow_live 没有这一天 → lake flow_events（回放日）
                for r in self.replay._flow_rows(bk.t, bk.day):
                    bk.add(r)
        except Exception as e:  # noqa: BLE001
            bk.error = str(e)
            log.warning("tape 预热 %s %s 失败: %s", bk.t, bk.day, e)
        finally:
            bk.refreshed = time.monotonic()
            bk.ready.set()
        if bk.is_rp and not bk.error:          # 回放日簿不会再变：载入完成即存
            self.save_book(bk)

    def _ingest_sql(self, bk: "_Book") -> int:
        db = self.replay.db
        n = 0
        try:
            it = db.iter_query("SELECT rowid AS rid, payload FROM flow_live WHERE session_date=? AND ticker=? AND rowid>? "
                               "ORDER BY rowid", (bk.day, bk.t, bk.cursor))
            for row in it:
                bk.cursor = row["rid"]
                try:
                    bk.add(json.loads(row["payload"]))
                except (TypeError, ValueError):
                    continue
                n += 1
                if n % YIELD_EVERY == 0:
                    time.sleep(0)  # 低优先级：让出 GIL，接口 / 事件循环不被预热卡住
        except Exception as e:  # noqa: BLE001  （表不存在等）
            log.debug("flow_live 读取失败 %s %s: %s", bk.t, bk.day, e)
        bk.refreshed = time.monotonic()
        return n

    def warm(self, tickers, after=None) -> None:
        """后台低优先级预热：只预热核心标的（WARM_TICKERS，默认 SPX/SPY/QQQ），其余标的首次请求时按需加载。
        回放日的簿只在回放生效（休市 / 盘前）时预热；实盘中只预热当日。"""
        self.warmed.clear()
        core = [t for t in self.s.WARM_TICKERS if t in tickers]

        def run():
            if after is not None:
                after.wait(900)  # 冷启动核心回放可达数分钟； 先让 HIRO 核心回放跑完（两路同时解析会互抢 GIL，谁都慢）
            end = time.monotonic() + 900
            # 只等回放「日期」确定（回放服务先定日期、再建核心标的；不必等全部标的算完）
            while getattr(self.replay, "day", None) is None and getattr(self.replay, "status", "") == "loading" \
                    and time.monotonic() < end:
                time.sleep(0.25)  # 回放日还没定下来就预热 = 什么都没预热（首次打开面板才现场加载）
            today = self.now_fn().astimezone(ET).date().isoformat()
            days = [(today, False)]
            if self.replay.day and self.replay.day != today and self.replay.active():
                days.insert(0, (self.replay.day, True))  # 休市 / 盘前首屏读的是回放日
            t0 = time.monotonic()
            for t in core:
                for day, is_rp in days:
                    with contextlib.suppress(Exception):
                        self._book(t, day, is_rp, wait=600)
            log.info("逐笔簿预热完成 %s（%.1f s）；其余标的按需加载", ",".join(core), time.monotonic() - t0)
            self.warmed.set()
        threading.Thread(target=run, name="tape-warm", daemon=True).start()
        threading.Thread(target=self._saver, name="tape-snap", daemon=True).start()

    def prints(self, t: str):
        """(day, book | None, is_replay, warming)。"""
        today = self.now_fn().astimezone(ET).date().isoformat()
        # 回放生效期间（盘前待命 / 首笔实盘未到）优先上日快照，切换后只看当日；当日没有 → 最近交易日
        order = ((self.replay.day, True), (today, False)) if self.replay.active() else ((today, False), (self.replay.day, True))
        warming = False
        for day, is_rp in order:
            if not day:
                continue
            bk = self._book(t, day, is_rp)
            if not bk.ready.is_set():
                warming = True
                continue
            if bk.n:
                return day, bk, is_rp, False
        return None, None, False, warming

    def _spot(self, t: str, day: str | None, is_rp: bool) -> float | None:
        if not is_rp and self.hub is not None:
            q = self.hub.latest(f"quote:{t}")
            try:
                v = float(q["quote"]["last_price"]) if q else None
                if v and v > 0:
                    return v
            except (KeyError, TypeError, ValueError):
                pass
        if day:
            return self.replay.klines.session_close(t, day)
        return None

    def _meta(self, t: str, day, is_rp) -> dict | None:
        return self.replay.meta(t) if is_rp else None

    # ---------------- STRIKE LADDER ----------------
    def strike_ladder(self, t: str, mode: str = "realtime", rows: int = 10) -> dict:
        if mode == "oi":
            return self._oi_ladder(t, rows)
        day, bk, is_rp, warming = self.prints(t)
        if bk is None:
            return _empty(t, warming, {"mode": mode, "rows": [], "totals": None})
        spot = self._spot(t, day, is_rp)
        if mode == "realtime":  # 最近 5 分钟（以最后一笔为准，回放时即收盘前 5 分钟）
            ps = bk.snap("recent")
            since = max(p.ts for p in ps) - timedelta(minutes=5)
            lad = ladder(ps, spot, since=since, rows=rows)
        else:
            with bk.lock:
                lad = pick_rows(bk.agg, spot, rows)
        return {"ticker": t, "mode": mode, "status": "ok", "day": day, "spot": spot,
                "window": "最近 5 分钟" if mode == "realtime" else "当日累计", "total_prints": bk.n,
                "basis": "module2 §2.1/§2.3：成交按行权价分桶；权利金=价×张×100",
                **lad, "replay": self._meta(t, day, is_rp)}

    def _chain(self, t: str):
        """(Chain, spot, at, is_replay)；无 → None。"""
        surf = (self.analytics.surface.get(t) if self.analytics is not None else None) or {}
        if surf.get("chain") is not None and surf.get("chain_spot"):
            return surf["chain"], float(surf["chain_spot"]), self.now_fn(), False
        got = self.replay.last_chain(t)
        if got is not None:
            return (*got, True)
        return None

    def _oi_ladder(self, t: str, rows: int) -> dict:
        if not self.s.has_option_chain(t):
            return {"ticker": t, "mode": "oi", "status": "unavailable", "rows": [], "totals": None,
                    "detail": "未配置 OpenD 期权链代码（按总纲不经夜航社轮询期权链）"}
        got = self._chain(t)
        if got is None:
            return {"ticker": t, "mode": "oi", "status": "pending", "rows": [], "totals": None, "detail": "等待 Moomoo 链快照"}
        ch, spot, at, is_rp = got
        agg: dict[float, dict] = {}
        for k, c, oi in zip(ch.strike, ch.is_call, ch.oi):
            b = agg.setdefault(float(k), {"strike": float(k), "call_oi": 0.0, "put_oi": 0.0})
            b["call_oi" if c else "put_oi"] += float(oi)
        ks = sorted(agg)
        pick = [k for k in ks if k <= spot][-rows:] + [k for k in ks if k > spot][:rows]
        return {"ticker": t, "mode": "oi", "status": "ok", "spot": spot, "asof": at.isoformat(),
                "atm": min(ks, key=lambda k: abs(k - spot)) if ks else None,
                "rows": [agg[k] for k in sorted(pick, reverse=True)],
                "totals": {"call_oi": float(sum(b["call_oi"] for b in agg.values())),
                           "put_oi": float(sum(b["put_oi"] for b in agg.values()))},
                "basis": f"Moomoo 链快照 OI（{len({e for e in ch.expiry})} 个到期日合计）",
                "replay": self.replay.meta(t) if is_rp else None}

    # ---------------- FEED ----------------
    def feed(self, t: str, limit: int = 100, min_usd: float = 0.0) -> dict:
        day, bk, is_rp, warming = self.prints(t)
        if bk is None:
            return _empty(t, warming, {"rows": []})
        bars = {b["time"]: b["close"] for b in self.replay.klines.bars(t, day)} if day else {}

        def spot_at(_t, ts):
            m = (wall(ts.astimezone(ET)) // 60 + 1) * 60
            return bars.get(m) or bars.get(m - 60)

        delta_lookup = None if is_rp or self.chain is None else self.chain.delta_lookup
        src = bk.snap("big" if min_usd >= BIG_USD else "tail")
        keep = [x for x in src if x[0].price * x[0].size * M >= min_usd][-limit:][::-1]
        rows = [feed_row(p, sd, tg, spot_at=spot_at, r=self.s.RATE_R, q=self.s.div_yield(t), delta_lookup=delta_lookup)
                for p, sd, tg in keep]
        return {"ticker": t, "status": "ok", "day": day, "rows": rows, "total_prints": bk.n,
                "basis": "规格 2.1 §3 四级分类器 d_full；Δ 链优先否则 BSM（成交行 IV）",
                "replay": self._meta(t, day, is_rp)}

    # ---------------- IV SKEW 回放与 OTM 表 ----------------
    def surface(self, t: str, live: dict) -> dict:
        """live = analytics.surface_view(t)。live ok → 附 OTM 表；否则休市回放日最后一帧链重算曲面（同一公式）。"""
        got = self._chain(t) if self.s.has_option_chain(t) else None
        if live.get("status") == "ok":
            out = dict(live)
            if got is not None:
                out["otm"] = otm_table(got[0], got[1], _near_atm(live), got[2])
            return out
        if got is None or not got[3]:
            return live
        ch, spot, at, _ = got
        key = (t, at.isoformat())
        if key not in self._surf_cache:
            from app.engine.surface import compute_surface
            surf = compute_surface(ch, spot, at, r=self.s.RATE_R, events=self.s.event_dates())
            surf = {**surf, "ticker": t, "chain_spot": spot}
            surf["otm"] = otm_table(ch, spot, _near_atm(surf), at)
            surf["replay"] = self.replay.meta(t)
            self._surf_cache[key] = surf
        return self._surf_cache[key]


def _near_atm(surf: dict) -> tuple[str | None, float | None]:
    for sl in surf.get("slices") or []:
        if sl.get("status") == "ok":
            return sl["expiry"], (sl.get("skew") or {}).get("atm_iv")
    return None, None


def otm_table(ch, spot: float, near: tuple[str | None, float | None], at: datetime, n: int = 8) -> dict:
    """最近到期日（曲面第一条 ok 切片）的虚值合约（Call K>S，Put K<S，IV>0），按 |IV − ATM IV| 取前 n。
    ATM IV 为该切片 eSSVI 曲面值（module3-5 §3.2）；没有可用切片 → 用最近到期日、最近行权价原始 IV 的均值，并标注。"""
    exp, atm = near
    exps = sorted({e for e in ch.expiry if e >= at.date()})
    if exp is None and exps:
        exp = exps[0].isoformat()
    if exp is None:
        return {"status": "unavailable", "rows": []}
    m = np.array([e.isoformat() == exp for e in ch.expiry])
    K, C, IV = ch.strike[m], ch.is_call[m], ch.iv[m]
    basis = "eSSVI ATM"
    if atm is None:
        ok = IV > 0
        if not ok.any():
            return {"status": "unavailable", "rows": []}
        kk = K[ok][np.argmin(np.abs(K[ok] - spot))]
        atm = float(np.mean(IV[ok & (K == kk)]))
        basis = "最近行权价原始 IV（无 eSSVI 切片）"
    otm = (IV > 0) & ((C & (K > spot)) | (~C & (K < spot)))
    rows = [{"right": "C" if c else "P", "strike": float(k), "dist": float(k - spot), "iv": float(v),
             "vs_atm": float(v - atm)} for k, c, v in zip(K[otm], C[otm], IV[otm])]
    rows.sort(key=lambda r: -abs(r["vs_atm"]))
    return {"status": "ok", "expiry": exp, "atm_iv": atm, "atm_basis": basis, "rows": rows[:n]}
