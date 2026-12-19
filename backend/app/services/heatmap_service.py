"""规格 1.3 时空热力图服务：公式全部在 engine/pressure_heatmap.py，这里只做归档、调度、缓存。

一个低优先级后台线程；事件循环 / HTTP 线程只读内存结果。不请求夜航社任何接口：
- 归档：盘中每分钟把敞口服务最新一帧（清洗后的链 + 两种 Q̂ + eSSVI 参数）存成一个节点快照，
  落盘 data/cache/heatmap/{T}/{日}/NNN.npz，重启后直接续；历史列由快照精算，不用后来的数据改写。
- 推进：每来一个新节点就重算前瞻区，经 /ws `pressure:{T}` 通知前端重取。
- 缺口（服务当时没开）：用本机已落盘的逐笔成交在整 10 分钟处重建快照，标 rebuilt；仍没有的列留空。
- 回放：view(at=HH:MM) 未命中缓存时只排队，由后台线程算好后再通知。
- 20 日基准：每天留一份每分钟峰值 data/cache/heatmap/{T}/peaks/{日}.npy；不足 20 日用当期截面并标注。
"""
from __future__ import annotations

from app.engine.clock import annual_minutes

import base64
import json
import itertools
import logging
import queue
import re
import shutil
import threading
import time
from collections import OrderedDict, deque
from datetime import date, datetime, timedelta

import numpy as np

from app.config import Settings
from app.engine import pressure_heatmap as ph
from app.engine.clock import last_session_day, remaining_minutes
from app.engine.exposures import METRICS
from app.engine.structure_levels import atm_iv
from app.services.dealer_gex_service import in_session
from app.services.spx_gap_fill import session_minutes
from app.timeutil import ET

log = logging.getLogger(__name__)
POLL_S = 2.0
SAVE_S = 300.0
CANDLE_S = 15.0
HOLD = ph.NODE_STEP            # 节点缺快照时沿用不超过 10 分钟前的最近快照
PEAK_KEEP = 40
REPLAY_KEEP = 12
STALE_S = 180.0
MISSING, ARCHIVED, REBUILT, FORWARD, BRIDGED = 0, 1, 2, 3, 4
BRIDGE_MAX = 60               # 历史列缺口 ≤ 60 分钟：两侧插值 / 末尾沿用最近有效列，不留黑洞
LIVE_IDLE_S = 10.0            # 非活跃标的的最新列刷新间隔（活跃标的每 POLL_S）
IDLE_BUILD_S = 20.0           # 非活跃标的整图重算的最小间隔（归档不受影响，仍在分钟内完成）
ACTIVE_S = 180.0              # 最近有人取过 /api/pressure-map 的标的视为活跃
WATCHDOG_S = 150.0            # 当日实时帧停止推进超过该时长 → 唤醒线程并强制重算最新节点
LIMITATION = ("前瞻区（当前时刻右侧）假设持仓与波动率曲面冻结在当前值，只表示没有新增大单时的惯性对冲路径。"
              "快市、消息冲击或 0DTE 扫单会在半小时内改写它；须配合实时订单流使用，不可据此预埋远端限价单。")
DEFINITIONS = {
    "intraday_sigma": "日内隐含标准差 = 开盘价 × ATM IV × √(1/252)；规格未给公式，本项目定义",
    "sigma_surface": "IV 随价格平移取 eSSVI 微笑；该到期日没有合格曲面时按行权价固定",
    "contour": "等高线 = Gamma 场沿价格轴的梯度（Speed）；规格未给公式，本项目定义",
    "vanna_marker": "三角 = 该格 VEX 相对 10 分钟前增 / 减；规格未给公式，本项目定义",
    "charm_dt": "Charm 时间步 10 分钟",
    "baseline": "色阶基准：满 20 个交易日用同一时刻峰值均值，不足时只用当期截面",
}
_AT = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DAY = re.compile(r"\d{4}-\d\d-\d\d")


def _b64(a: np.ndarray, dtype: str) -> str:
    return base64.b64encode(np.ascontiguousarray(a, dtype=dtype).tobytes()).decode("ascii")


def hhmm(idx: int) -> str:
    m = 570 + idx
    return f"{m // 60:02d}:{m % 60:02d}"


class _Day:
    """某标的某交易日的归档状态，只由工作线程改写。"""

    def __init__(self, day: str):
        self.day = day
        self.open_dt = datetime.combine(date.fromisoformat(day), datetime.min.time(), ET) + timedelta(hours=9, minutes=30)
        self.last = min(ph.N_COLS - 1, len(session_minutes(day)))   # 半日市 < 390
        self.books: dict[int, ph.Book] = {}
        self.grid: np.ndarray | None = None
        self.meta: dict = {}
        self.H: np.ndarray | None = None                            # (F, 价格, 4, 391)
        self.peaks = np.full((len(ph.PEAKS), 4, ph.N_COLS), np.nan)
        self.filled = 0                                             # 已尝试重建到第几分钟

    def at(self, idx: int) -> datetime:
        return self.open_dt + timedelta(minutes=idx)

    def book_at(self, idx: int) -> ph.Book | None:
        """idx 时刻可用的快照：当分钟的，或 10 分钟内最近一份更早的。"""
        for i in range(idx, max(-1, idx - HOLD), -1):
            b = self.books.get(i)
            if b is not None:
                return b
        return None

    def upto(self, idx: int) -> int:
        return sum(1 for i in list(self.books) if i <= idx)


class HeatmapService:
    def __init__(self, settings: Settings, hub, exposures, klines, *, surface=None, busy=None, now_fn=None):
        self.s, self.hub, self.expo, self.klines = settings, hub, exposures, klines
        self.surface = surface or (lambda t: None)
        self.busy = busy
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.dir = settings.data_root / "cache" / "heatmap_v2"
        self.steps = self._parse_steps(settings.HEATMAP_STEP_MAP)
        self._lock = threading.Lock()
        self._days: dict[str, _Day] = {}
        self._live: dict[str, dict] = {}                       # T -> 最新结果
        self._replays: OrderedDict[tuple, dict] = OrderedDict()
        self._queue: deque[tuple] = deque(maxlen=4)            # 拖动滑块时只保留最近几个请求
        self._running: tuple | None = None
        self._zbar: dict[str, tuple] = {}                      # T -> (day, 均值 | None, 天数)
        self._candles: dict[str, tuple] = {}                   # T -> (monotonic, day, rows)
        self._rebuilding: set[str] = set()
        self._fill_done: set[tuple] = set()
        self.errors: dict[str, str] = {}
        self.compute_ms: dict[str, float] = {}
        self.version = 0
        self._wake, self._stop = threading.Event(), threading.Event()
        self._th: threading.Thread | None = None
        self._fth: threading.Thread | None = None
        self._day_lock = threading.RLock()
        self._arch_lock = threading.RLock()                    # 实时线程与补历史线程都会 _archive / _ensure_grid
        self._beat: dict[str, float] = {}                      # T -> 最近一次成功 tick 的 monotonic
        self.restarts = 0
        # —— 实时最新列（方案 A）与增量协议（方案 C）——
        self._livecol: dict[str, dict] = {}                    # T -> 当前分钟列（内存，不落盘）
        self._base_ver: dict[str, int] = {}                    # T -> 最近一次整图重算时的 version；since ≥ 它才能走增量
        self._seen: dict[str, float] = {}                      # T -> 最近被查询的 monotonic
        self._last_build: dict[str, float] = {}
        self._last_live: dict[str, float] = {}
        self.live_ms: dict[str, float] = {}
        self._io: queue.Queue | None = None                    # 落盘队列（start 后才有；否则同步写）
        self._io_th: threading.Thread | None = None
        self._jobs: queue.PriorityQueue | None = None          # 整图重算 / 归档作业（单工作线程）
        self._queued: set[str] = set()
        self._wth: threading.Thread | None = None
        self._seq = itertools.count()

    @staticmethod
    def _parse_steps(spec: str) -> dict[str, float]:
        out = {}
        for item in spec.split(","):
            k, _, v = item.partition(":")
            try:
                if k.strip() and 0 < float(v) < 1e4:
                    out[k.strip().upper()] = float(v)
            except ValueError:
                log.warning("忽略无效的价格轴步长: %s", item)
        return out

    # ---------------- 生命周期 ----------------
    def start(self, after: threading.Event | None = None) -> None:
        self._after = after
        self._io, self._jobs = queue.Queue(), queue.PriorityQueue()
        self._io_th = threading.Thread(target=self._io_loop, name="pressure-map-io", daemon=True)
        self._io_th.start()
        self._wth = threading.Thread(target=self._work_loop, name="pressure-map-build", daemon=True)
        self._wth.start()
        self._th = threading.Thread(target=self._loop, args=(after,), name="pressure-map", daemon=True)
        self._th.start()
        self._fth = threading.Thread(target=self._fill_loop, args=(after,), name="pressure-map-fill", daemon=True)
        self._fth.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._fth:
            self._fth.join(timeout)
        if self._th:
            self._th.join(timeout)
        if self._wth:
            self._wth.join(timeout)
        if self._io is not None:                               # 先把待写的快照落完
            self._io.put(None)
            if self._io_th:
                self._io_th.join(timeout)
        if self._th:
            self.save()

    def _loop(self, after) -> None:
        """快车道线程：每 POLL_S 只做毫秒级的事——刷新当前分钟的实时列、把归档 / 整图重算作业丢给工作线程。
        外层兜底：任何异常记录后退避重启，线程不会悄悄死掉。"""
        saved = time.monotonic()
        backoff = 1.0
        while not self._stop.is_set():
            try:
                if self._queue:
                    self._submit("__replay__", -1)
                for t in self._ordered():
                    if self._stop.is_set():
                        return
                    self._guard(t, self.live_refresh, t)
                    self._submit(t, 0 if self.is_active(t) else 1)
                if time.monotonic() - saved >= SAVE_S:
                    saved = time.monotonic()
                    self.save()
                backoff = 1.0
                self._wake.wait(POLL_S)
                self._wake.clear()
            except Exception as e:  # noqa: BLE001
                self.restarts += 1
                self.errors["loop"] = f"{type(e).__name__}: {e}"
                log.error("热力图主循环异常，%.0f s 后继续: %s", backoff, e, exc_info=True)
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 2)

    # ---------------- 作业调度 / 落盘线程 ----------------
    def touch(self, t: str) -> None:
        self._seen[t] = time.monotonic()

    def is_active(self, t: str) -> bool:
        return time.monotonic() - self._seen.get(t, -1e9) < ACTIVE_S

    def _ordered(self) -> list[str]:
        return sorted(self.s.TICKERS, key=lambda t: 0 if self.is_active(t) else 1)

    def _submit(self, key: str, pri: int) -> None:
        if self._jobs is None:
            return
        with self._lock:
            if key in self._queued:
                return
            self._queued.add(key)
        self._jobs.put((pri, next(self._seq), key))

    def _work_loop(self) -> None:
        """整图重算 + 归档只在这一条线程里串行跑（活跃标的优先），不占用快车道，也不并发争 GIL。"""
        while not self._stop.is_set():
            try:
                _, _, key = self._jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if key == "__replay__":
                    self._guard("replay", self.run_replays)
                else:
                    self._guard(key, self.tick, key)
            finally:
                with self._lock:
                    self._queued.discard(key)

    def _io_loop(self) -> None:
        while True:
            job = self._io.get()
            if job is None:
                return
            try:
                self._write_npz(*job)
            except OSError as e:
                self.errors["io"] = f"{type(e).__name__}: {e}"
                log.warning("热力图快照落盘失败: %s", e)

    @staticmethod
    def _write_npz(tmp, final, arrays: dict) -> None:
        with tmp.open("wb") as f:
            np.savez_compressed(f, **arrays)
        tmp.replace(final)

    def _yield_cancel(self) -> bool:
        """前瞻推演每个分块之间让出 GIL，避免长时间占住事件循环；同时响应停机。"""
        if self._wth is not None:
            time.sleep(0.002)
        return self._stop.is_set()

    def _fill_loop(self, after) -> None:
        while not self._stop.is_set():
            warm = (after is None or after.is_set()) and not (self.busy is not None and self.busy())
            if warm:
                for t in self.s.TICKERS:
                    if self._stop.is_set():
                        return
                    self._guard(t, self.fill, t)
            self._stop.wait(POLL_S)

    def watchdog(self, t: str) -> bool:
        """盘中当日列迟迟不推进（> WATCHDOG_S）→ 清缓存强制重算一次最新节点。返回是否触发。"""
        last = self._beat.setdefault(t, time.monotonic())
        if time.monotonic() - last < WATCHDOG_S or not in_session(self.now_fn()):
            return False
        with self._lock:
            self._live.pop(t, None)
        self._beat[t] = time.monotonic()
        log.warning("热力图 %s 超过 %.0f s 未推进，强制重算", t, WATCHDOG_S)
        return True

    def _guard(self, key: str, fn, *a) -> None:
        try:
            fn(*a)
            self.errors.pop(f"{key}:{fn.__name__}", None)
        except Exception as e:  # noqa: BLE001 — 单标的失败不影响其他
            self.errors[f"{key}:{fn.__name__}"] = f"{type(e).__name__}: {e}"
            log.warning("热力图 %s %s 失败: %s", key, fn.__name__, e, exc_info=True)

    # ---------------- 归档 ----------------
    def _rq(self, t: str) -> tuple[float, float]:
        return self.s.RATE_R, self.s.div_yield(t)

    def _day_dir(self, t: str, day: str):
        return self.dir / t / day

    def day(self, t: str) -> _Day:
        with self._day_lock:
            return self._day(t)

    def _day(self, t: str) -> _Day:
        """当前应展示的交易日（休市 = 最近交易日）；换日时保存旧日并从磁盘恢复新日。"""
        want = last_session_day(self.now_fn())
        d = self._days.get(t)
        if d is not None and d.day == want:
            return d
        if d is not None:
            self._save_peaks(t, d)
        d = _Day(want)
        self._restore(t, d)
        with self._lock:
            self._days[t] = d
            self._live.pop(t, None)
            for k in [k for k in self._replays if k[0] == t]:
                del self._replays[k]
        self._load_baseline(t, want)
        self._prune(t, want)
        return d

    def _restore(self, t: str, d: _Day) -> None:
        p = self._day_dir(t, d.day)
        try:
            d.meta = json.loads((p / "meta.json").read_text(encoding="utf-8"))
            self._set_grid(d, d.meta["s_open"], d.meta["sigma"], d.meta["step"], d.meta["n_sigma"])
            d.filled = int(d.meta.pop("filled", 0))
        except (OSError, ValueError, KeyError, TypeError):
            d.meta, d.filled, d.grid = {}, 0, None
            return
        for f in sorted(p.glob("[0-9][0-9][0-9].npz")):
            if self._stop.is_set():
                return
            try:
                with np.load(f, allow_pickle=False) as z:
                    h = z["head"]
                    b = ph.Book(int(h[0]), float(h[1]), z["strike"], z["is_call"], z["iv"], z["rem"], z["Q"],
                                bool(h[2]), bool(h[3]), z["surf"], z["surf_i"], annual_minutes(t), 10.0)
            except Exception as e:  # noqa: BLE001 — 写到一半断电等：跳过这一分钟
                log.warning("跳过损坏的热力图快照 %s: %s", f.name, e)
                continue
            d.books[b.idx] = b
            self._column(t, d, b)

    def _write_meta(self, t: str, d: _Day) -> None:
        p = self._day_dir(t, d.day)
        p.mkdir(parents=True, exist_ok=True)
        tmp = p / "meta.tmp"
        tmp.write_text(json.dumps({**d.meta, "filled": d.filled}), encoding="utf-8")
        tmp.replace(p / "meta.json")

    @staticmethod
    def _set_grid(d: _Day, s_open, sigma, step, n_sigma) -> None:
        d.grid = ph.price_grid(s_open, sigma, step, n_sigma)
        d.H = np.full((len(ph.FIELDS), len(d.grid), 4, ph.N_COLS), np.nan)

    def _ensure_grid(self, t: str, d: _Day, chain, spot: float) -> bool:
        """当日第一份快照定网格，全天不变：开盘价取首根 1m K 线的开盘，没有则用首份快照现价并标明。"""
        if d.grid is not None:
            return True
        iv = atm_iv(chain, spot, date.fromisoformat(d.day))
        step = self.steps.get(t) or ph.strike_step(chain.strike, spot)
        if iv is None or step is None:
            return False
        bars = self._bars(t, d.day, force=True)
        first = bars[0] if bars and bars[0][0] % 86400 <= 34200 + 300 else None
        d.meta = {"s_open": float(first[1] if first else spot), "open_source": "bar" if first else "first_snapshot",
                  "sigma": float(iv[1]), "sigma_expiry": iv[0].isoformat(), "step": float(step),
                  "n_sigma": float(self.s.HEATMAP_SIGMAS)}
        self._set_grid(d, d.meta["s_open"], d.meta["sigma"], d.meta["step"], d.meta["n_sigma"])
        self._write_meta(t, d)
        return True

    def _archive(self, t: str, d: _Day, idx: int, frame: dict, *, rebuilt: bool) -> bool:
        with self._arch_lock:
            return self._archive_locked(t, d, idx, frame, rebuilt=rebuilt)

    def _archive_locked(self, t: str, d: _Day, idx: int, frame: dict, *, rebuilt: bool) -> bool:
        inp = frame.get("inputs")
        if inp is None or not 0 <= idx <= d.last or not self._ensure_grid(t, d, inp["clean"], frame["spot"]):
            return False
        b = self._book_of(t, d, idx, frame, frame["spot"], rebuilt=rebuilt)
        if b is None:
            return False
        d.books[idx] = b
        self._column(t, d, b)
        p = self._day_dir(t, d.day)
        job = (p / f"{idx:03d}.tmp", p / f"{idx:03d}.npz",
               dict(head=np.array([idx, b.spot, b.has_orderflow, b.rebuilt, float(frame.get("ts") or np.nan)], dtype=float),  # [4]=来源时刻
                    strike=b.strike, is_call=b.is_call, iv=b.iv, rem=b.rem, Q=b.Q, surf=b.surf, surf_i=b.surf_i))
        if self._io is not None:
            self._io.put(job)                                   # 压缩落盘交给 IO 线程；内存里的 Book 已可用
        else:
            self._write_npz(*job)
        return True

    def _column(self, t: str, d: _Day, b: ph.Book) -> None:
        """快照自身时刻的一列；峰值基准里的 Delta Pressure 以该时刻自己的现价为基准。"""
        r, q = self._rq(t)
        f = ph.fields(b, d.grid, 0.0, r, q)[..., 0]
        if not b.has_orderflow:
            f[:, :, 2:] = np.nan
        d.H[..., b.idx] = f
        dp = ph.delta_pressure(f[2], ph.standing_delta(b, b.spot, 0.0, r, q), d.grid)
        for i, z in enumerate((f[0], f[1], dp, f[3])):
            d.peaks[i, :, b.idx] = ph.column_peak(z)

    # ---------------- 20 日基准 ----------------
    def _save_peaks(self, t: str, d: _Day) -> None:
        if not np.isfinite(d.peaks).any():
            return
        p = self.dir / t / "peaks"
        p.mkdir(parents=True, exist_ok=True)
        tmp = p / f"{d.day}.tmp"
        with tmp.open("wb") as f:
            np.save(f, d.peaks.astype(np.float32))
        tmp.replace(p / f"{d.day}.npy")

    def _load_baseline(self, t: str, day: str) -> None:
        rows = []
        for f in [f for f in sorted((self.dir / t / "peaks").glob("*.npy")) if f.stem < day][-ph.BASELINE_DAYS:]:
            try:
                a = np.load(f, allow_pickle=False)
            except (OSError, ValueError, EOFError):
                continue
            if a.shape == (len(ph.PEAKS), 4, ph.N_COLS):
                rows.append(a.astype(float))
        self._zbar[t] = (day, ph.baseline_mean(rows), len(rows))

    def _prune(self, t: str, day: str) -> None:
        root = self.dir / t
        if not root.is_dir():
            return
        old = sorted(p for p in root.iterdir() if p.is_dir() and _DAY.fullmatch(p.name) and p.name <= day)
        for p in old[:-max(1, self.s.HEATMAP_KEEP_DAYS)]:
            shutil.rmtree(p, ignore_errors=True)
        for f in sorted((root / "peaks").glob("*.npy"))[:-PEAK_KEEP]:
            f.unlink(missing_ok=True)

    def save(self) -> None:
        for t, d in list(self._days.items()):
            try:
                self._save_peaks(t, d)
            except OSError as e:
                self.errors[f"{t}:save"] = str(e)

    # ---------------- 推进 ----------------
    def _bars(self, t: str, day: str, *, force: bool = False) -> list[list]:
        c = self._candles.get(t)
        if not force and c is not None and c[1] == day and time.monotonic() - c[0] < CANDLE_S:
            return c[2]
        rows = [[b["time"], b["open"], b["high"], b["low"], b["close"]] for b in self.klines.bars(t, day)
                if 34200 < b["time"] % 86400 <= 57600] if self.klines is not None else []
        self._candles[t] = (time.monotonic(), day, rows)
        return rows

    def tick(self, t: str) -> bool:
        """有新节点才重算。返回是否产生了新结果。"""
        now, d = self.now_fn(), self.day(t)
        changed = False
        f = self.expo.latest_frame(t)
        if f and f.get("live") and f["day"] == d.day and now.timestamp() - f["ts"] < WATCHDOG_S:
            self._beat[t] = time.monotonic()
        elif self.watchdog(t):
            ensure = getattr(self.expo, "ensure_alive", None)
            if ensure is not None:
                ensure()
        if f and f.get("live") and not f.get("rebuilt") and f["day"] == d.day and f.get("inputs"):
            idx = int((f["ts"] - d.open_dt.timestamp()) // 60)
            old = d.books.get(idx)
            if old is None or old.rebuilt or (not old.has_orderflow and f["inputs"]["Q"].get("orderflow") is not None):
                changed = self._archive(t, d, idx, f, rebuilt=False)
        if not d.books:
            return False
        self._bars(t, d.day)
        live = in_session(now) and now.astimezone(ET).date().isoformat() == d.day and now < d.at(d.last + 1)
        with self._lock:
            cur = self._live.get(t)
        if cur is not None and not changed and cur["live"] == live and cur["n_books"] == len(d.books):
            return False
        if cur is not None and not changed and not self.is_active(t) and self._wth is not None \
                and time.monotonic() - self._last_build.get(t, 0.0) < IDLE_BUILD_S:
            return False                                        # 非活跃标的降频重算（归档已完成，n_books 不一致，下轮会补上）
        res = self.build(t, d, max(d.books) if live or d.book_at(d.last) is None else d.last)
        if res is None:
            return False
        res["live"] = live
        with self._lock:
            self._live[t] = res
            self.version += 1
            self._base_ver[t] = self.version
        self._last_build[t] = time.monotonic()
        self._publish(t, None)
        return True

    def _live_spot(self, t: str, f: dict) -> float:
        """实时 Spot：与敞口服务同一取法（hub 行情优先，没有则用帧内现价）。"""
        fn = getattr(self.expo, "_spot", None)
        if fn is not None:
            try:
                v = float(fn(t, f["spot"], self.now_fn()))
                if np.isfinite(v) and v > 0:
                    return v
            except (TypeError, ValueError):
                pass
        return float(f["spot"])

    def live_refresh(self, t: str) -> bool:
        """方案 A：只重算「当前分钟」这一列（敞口服务最新帧的链 / Q̂ + 实时 Spot），放内存、不落盘，
        /api/pressure-map 直接拼在最右侧。公式与整图的历史列完全一致（同 Book → fields → Delta Pressure 基准）。"""
        mono = time.monotonic()
        if mono - self._last_live.get(t, 0.0) < (POLL_S * 0.9 if self.is_active(t) else LIVE_IDLE_S):
            return False
        self._last_live[t] = mono
        with self._lock:
            cur, d = self._live.get(t), self._days.get(t)
        if cur is None or not cur.get("live") or d is None or d.grid is None or d.day != cur["day"]:
            return False
        f = self.expo.latest_frame(t)
        if not (f and f.get("live") and not f.get("rebuilt") and f.get("day") == d.day and f.get("inputs")):
            return False
        if self.now_fn().timestamp() - f["ts"] > 30.0:
            return False                                        # 敞口帧停更：不拿旧帧冒充实时
        idx = int((f["ts"] - d.open_dt.timestamp()) // 60)
        if idx != cur["now"] or idx not in d.books:
            return False                                        # 跨分钟：交给 tick 归档并整图重算
        t0 = time.perf_counter()
        spot = self._live_spot(t, f)
        b = self._book_of(t, d, idx, f, spot, rebuilt=False)
        if b is None:
            return False
        r, q = self._rq(t)
        col = ph.fields(b, d.grid, 0.0, r, q)[..., 0]
        if not b.has_orderflow:
            col[:, :, 2:] = np.nan
        col[2] = -(col[2] - ph.standing_delta(b, b.spot, 0.0, r, q)[None, :]) * d.grid[:, None]
        with self._lock:
            if self._live.get(t) is not cur:
                return False                                    # 期间整图已换新，这一列作废
            self._livecol[t] = {"idx": idx, "col": col.astype(np.float32), "spot": float(b.spot), "ts": f["ts"]}
            self.version += 1
        self.live_ms[t] = round((time.perf_counter() - t0) * 1000, 1)
        self._publish(t, None)
        return True

    def _book_of(self, t: str, d: _Day, idx: int, frame: dict, spot: float, *, rebuilt: bool):
        inp = frame["inputs"]
        clean, at = inp["clean"], d.at(idx)
        rem = {e: remaining_minutes(e, at, annual_minutes(t) // 252) for e in set(clean.expiry)}
        surf = None if rebuilt else self.surface(t)            # 重建列没有当时的曲面；实时列只用当日曲面
        if not surf or surf.get("status") != "ok" or str(surf.get("computed_at") or "")[:10] != d.day:
            surf = None
        return ph.make_book(idx, spot, clean, [rem[e] for e in clean.expiry], inp["Q"].get("naive"),
                            inp["Q"].get("orderflow"), date.fromisoformat(d.day), surface=surf, rebuilt=rebuilt,
                            mins_per_year=annual_minutes(t), charm_dt_mins=10.0)

    def _publish(self, t: str, at: str | None) -> None:
        if self.hub is not None:
            self.hub.publish_threadsafe(f"pressure:{t}", {"type": "pressure", "ticker": t, "version": self.version, "at": at})

    def build(self, t: str, d: _Day, now_idx: int) -> dict | None:
        """以 now_idx 为当前时刻组装整张图：历史列（快照精算）+ 前瞻列（冻结头寸与曲面）。"""
        t0 = time.perf_counter()
        b = d.book_at(now_idx)
        if b is None or d.grid is None:
            return None
        r, q = self._rq(t)
        src = np.zeros(ph.N_COLS, dtype=np.int8)
        pick = np.full(ph.N_COLS, -1)
        base = np.full((4, ph.N_COLS), np.nan)
        for i in range(now_idx + 1):
            x = d.book_at(i)
            if x is None:
                continue
            pick[i] = x.idx
            src[i] = ARCHIVED if x.idx == i and not x.rebuilt else REBUILT
            base[:, i] = base[:, i - 1] if i and pick[i - 1] == x.idx else \
                ph.standing_delta(x, b.spot, now_idx - x.idx, r, q)
        out = np.full(d.H.shape, np.nan)
        have = np.flatnonzero(pick >= 0)
        out[..., have] = d.H[..., pick[have]]
        self._bridge(out, base, src, have, now_idx)
        if now_idx < d.last:
            fwd = ph.project(b, d.grid, d.last, r, q, cancelled=self._yield_cancel)
            if fwd is None:
                return None
            if not b.has_orderflow:
                fwd[:, :, 2:] = np.nan
            out[..., now_idx + 1:d.last + 1] = fwd[..., now_idx - b.idx:]
            src[now_idx + 1:d.last + 1] = FORWARD
            base[:, now_idx + 1:d.last + 1] = ph.standing_delta(b, b.spot, now_idx - b.idx, r, q)[:, None]
        out[2] = -(out[2] - base[None]) * d.grid[:, None, None]      # 累计 Δ → Delta Pressure（美元）
        self.compute_ms[t] = round((time.perf_counter() - t0) * 1000, 1)
        return {"day": d.day, "now": now_idx, "last": d.last, "spot": b.spot, "Z": out.astype(np.float32), "src": src,
                "grid": d.grid, "meta": dict(d.meta), "bars": ph.strike_bars(b, d.grid, now_idx - b.idx, r, q),
                "has_orderflow": b.has_orderflow, "surface": [len(np.unique(b.surf_i[b.surf_i >= 0])) if b.surf_i is not None else 0, len(np.unique(b.rem))],
                "n_books": len(d.books), "n_hist": d.upto(now_idx), "live": False,
                "points": [hhmm(i) for i in range(0, d.last + 1, ph.NODE_STEP) if d.book_at(i) is not None]}

    @staticmethod
    def _bridge(out: np.ndarray, base: np.ndarray, src: np.ndarray, have: np.ndarray, now_idx: int) -> None:
        """历史列缺口兜底（原地）：两侧都有有效列 → 线性插值；缺口在末尾（链 / 敞口停更）→ 沿用最近有效列。
        只补 ≤ BRIDGE_MAX 分钟的短缺口，标 BRIDGED；更长的缺口仍如实留空。"""
        if not len(have):
            return
        have = have[have <= now_idx]
        if not len(have):
            return
        for a, b in zip(have[:-1], have[1:]):
            n = int(b - a - 1)
            if 0 < n <= BRIDGE_MAX:
                w = (np.arange(1, n + 1) / (n + 1)).astype(float)
                out[..., a + 1:b] = out[..., a:a + 1] * (1 - w) + out[..., b:b + 1] * w
                base[:, a + 1:b] = base[:, a:a + 1] * (1 - w) + base[:, b:b + 1] * w
                src[a + 1:b] = BRIDGED
        a = int(have[-1])
        n = now_idx - a
        if 0 < n <= BRIDGE_MAX:
            out[..., a + 1:now_idx + 1] = out[..., a:a + 1]
            base[:, a + 1:now_idx + 1] = base[:, a:a + 1]
            src[a + 1:now_idx + 1] = BRIDGED

    # ---------------- 缺口重建 ----------------
    def fill(self, t: str) -> int:
        """缺快照的整 10 分钟节点：读一遍本机成交重建（每个进程每日一次）。返回补了几个节点。"""
        d = self.day(t)
        if (t, d.day) in self._fill_done or not self.expo.positions_ready(t):
            return 0
        upto = min(d.last, int((self.now_fn().timestamp() - d.open_dt.timestamp()) // 60) - 1)
        marks = [i for i in range(ph.NODE_STEP, upto + 1, ph.NODE_STEP) if i > d.filled and d.book_at(i) is None]
        if not marks:
            self._fill_done.add((t, d.day))
            return 0
        self._rebuilding.add(t)
        n, t0 = 0, time.monotonic()

        def on_frame(at: datetime, f: dict) -> None:
            nonlocal n
            idx = round((at.timestamp() - d.open_dt.timestamp()) / 60)
            if idx not in d.books:
                n += self._archive(t, d, idx, f, rebuilt=True)
            self.run_replays()
        try:
            if not self.expo.replay_marks(t, date.fromisoformat(d.day), [d.at(i) for i in marks], on_frame, self._stop):
                return n
        finally:
            self._rebuilding.discard(t)
        self._fill_done.add((t, d.day))
        if d.grid is not None:
            d.filled = marks[-1]
            self._write_meta(t, d)
            self._save_peaks(t, d)
        log.info("热力图 %s %s 重建 %d / %d 个历史节点（%.1f s）", t, d.day, n, len(marks), time.monotonic() - t0)
        if n:
            self.tick(t)
        return n

    # ---------------- 回放 ----------------
    def run_replays(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                if not self._queue:
                    return
                t, day, idx = key = self._running = self._queue.pop()
            try:
                d = self._days.get(t)
                res = self.build(t, d, idx) if d is not None and d.day == day else None
                with self._lock:
                    self._replays[key] = res or {"missing": True}
                    self._replays.move_to_end(key)
                    while len(self._replays) > REPLAY_KEEP:
                        self._replays.popitem(last=False)
                    self.version += 1
            finally:
                self._running = None
            self._publish(t, hhmm(idx))

    def _replay_of(self, t: str, d: _Day, cur: dict, at: str) -> dict | str:
        """锁内。返回该时刻的结果；没有 → 状态字符串（未算好时已排队）。"""
        idx = int(at[:2]) * 60 + int(at[3:]) - 570
        if not 0 <= idx < ph.N_COLS or idx % ph.NODE_STEP:
            raise ValueError("at 必须是 09:30–16:00 内的整 10 分钟")
        if idx > cur["now"] or at not in cur["points"]:
            return "no_snapshot"
        if idx == cur["now"]:
            return cur
        key = (t, cur["day"], idx)
        rp = self._replays.get(key)
        if rp is None or (not rp.get("missing") and rp["n_hist"] != d.upto(idx)):   # 之前又补进了历史列 → 重算
            if key not in self._queue and key != self._running:
                self._queue.append(key)
            self._wake.set()
        if rp is None:
            return "computing"
        self._replays.move_to_end(key)
        return "no_snapshot" if rp.get("missing") else rp

    # ---------------- 查询（HTTP 线程，只读内存）----------------
    def view(self, t: str, *, lens: str = "gamma", scope: str = "all", mode: str = "continuous_chain",
             model: str = "orderflow", granularity: int = 1, at: str | None = None, since: int | None = None) -> dict:
        """since=<version>：客户端已持有同参数的整图（version ≥ 上次整图重算），只返回当前分钟列的变化（delta=true）；
        其余情况（带 at 回放、整图已重算、version 不识别）一律返回整图。整图与增量使用同一份数据与公式。"""
        if lens not in ph.LENSES or scope not in ph.SCOPES or mode not in ph.STRIKE_MODES or model not in ph.MODELS \
                or granularity not in (1, 10):
            raise ValueError("lens ∈ gamma|delta_pressure|charm；scope ∈ all|0dte；mode ∈ discrete_strike|continuous_chain；"
                             "model ∈ naive|orderflow；granularity ∈ 1|10")
        if at is not None and not _AT.match(at):
            raise ValueError("at 格式为 HH:MM（美东）")
        self.touch(t)
        applied = mode if lens == "gamma" else "continuous_chain"   # 离散行权价块只对 Gamma 透镜有定义
        head = {"ticker": t, "status": "pending", "lens": lens, "scope": scope, "mode": mode, "mode_applied": applied,
                "model": model, "granularity": granularity, "at": at, "definitions": DEFINITIONS, "limitation": LIMITATION,
                "rebuilding": t in self._rebuilding}
        with self._lock:
            cur, d = self._live.get(t), self._days.get(t)
            res = self._replay_of(t, d, cur, at) if cur is not None and at is not None else cur
            lc, ver, base = self._livecol.get(t), self.version, self._base_ver.get(t, 0)
        if cur is None:
            return {**head, "status": "rebuilding" if head["rebuilding"] else "pending", "day": d.day if d else None}
        head |= {"day": cur["day"], "replay_points": cur["points"]}
        if isinstance(res, str):
            return {**head, "status": res}
        if model == "orderflow" and not res["has_orderflow"]:
            return {**head, "status": "warming"}
        v = ph.variant(model, scope)
        k = {"gamma": 1 if applied == "discrete_strike" else 0, "delta_pressure": 2, "charm": 3}[lens]
        cols = np.arange(0, res["last"] + 1, granularity)
        replay = at is not None and res is not cur
        # 实时最新列：只在「就是当前整图的当前分钟」时叠加，回放 / 非实时不动
        lpos = None
        if lc is not None and not replay and cur["live"] and lc["idx"] == cur["now"] and lc["idx"] % granularity == 0 \
                and lc["idx"] <= res["last"]:
            lpos = lc["idx"] // granularity
        zday, zbar, zdays = self._zbar.get(t) or (None, None, 0)
        zb = zbar if zbar is not None and zday == res["day"] else None
        day0 = datetime.combine(date.fromisoformat(res["day"]), datetime.min.time(), ET)
        as_of = day0 + timedelta(minutes=570 + res["now"])
        stale = cur["live"] and (self.now_fn() - day0).total_seconds() - (570 + cur["now"]) * 60 > STALE_S
        candles, meta = self._candles.get(t), res["meta"]
        spot = lc["spot"] if lc is not None and not replay and lc["idx"] == cur["now"] else res["spot"]
        common = {
            "live": bool(cur["live"]) and not stale and not replay, "stale": bool(stale), "replay": replay,
            "as_of": as_of.isoformat(), "now_idx": res["now"], "last_idx": res["last"], "spot": spot, "version": ver,
            "base": base, "strikes": self._bars_view(t, res, lens, model, scope, replay),
            "candles": [c for c in candles[2] if c[0] % 86400 // 60 - 570 <= res["now"] + (0 if replay else 1)]
            if candles and candles[1] == res["day"] else [],
        }
        if since is not None and at is None and not replay and base <= since <= ver:
            out = {**head, "status": "ok", "delta": True, **common, "pos": [], "src": []}
            if lpos is not None:
                z = lc["col"][k][:, v][:, None]
                ci = lc["idx"]
                C, _ = ph.normalize(z, zb[k, v][[ci]] if zb is not None else None)
                vd = self._live_vex(res, lc, v, cols, lpos, ph.NODE_STEP // granularity)
                src = res["src"][ci] if np.isfinite(z).any() else MISSING
                out |= {"pos": [lpos], "src": [int(src)], "Z": _b64(z, "<f4"), "C": _b64(C, "<f4"),
                        "speed": _b64(lc["col"][4][:, v][:, None], "<f4"), "vex_dir": _b64(vd, "i1")}
            return out
        Z = res["Z"][k][:, v][:, cols]
        SP = res["Z"][4][:, v][:, cols]
        VX = res["Z"][5][:, v][:, cols]
        if lpos is not None:
            Z[:, lpos], SP[:, lpos] = lc["col"][k][:, v], lc["col"][4][:, v]
        C, used = ph.normalize(Z, zb[k, v][cols] if zb is not None else None)
        lag = ph.NODE_STEP // granularity
        vd = ph.vex_direction(VX, lag)                          # 对照列一律取整图里的值；实时列自己单独与 10 分钟前比
        if lpos is not None:
            vd[:, lpos] = self._live_vex(res, lc, v, cols, lpos, lag)[:, 0]
        src = np.where(np.isfinite(Z).any(axis=0), res["src"][cols], MISSING)
        empty = scope == "0dte" and not np.nan_to_num(res["Z"][0][:, v]).any()
        return {
            **head, "status": "no_0dte" if empty else "ok", **common,
            "grid": {"lo": float(res["grid"][0]), "step": meta["step"], "n": len(res["grid"]), "open": meta["s_open"],
                     "open_source": meta["open_source"], "sigma_atm": meta["sigma"], "sigmas": meta["n_sigma"]},
            "cols": cols.tolist(), "src": src.tolist(), "Z": _b64(Z, "<f4"), "C": _b64(C, "<f4"),
            "speed": _b64(SP, "<f4"),
            "vex_dir": _b64(vd, "i1"),
            "baseline": {"days": zdays, "need": ph.BASELINE_DAYS, "used": bool(used.any())},
            "vol": {"essvi_expiries": res["surface"][0], "expiries": res["surface"][1]},
            "params": {"r": self.s.RATE_R, "q": self.s.div_yield(t), "M": 100, "mins_per_year": annual_minutes(t), "charm_dt_mins": 10.0},
            "quality": {"archived": int((src == ARCHIVED).sum()), "rebuilt": int((src == REBUILT).sum()),
                        "missing": int((src[cols <= res["now"]] == MISSING).sum())},
        }

    @staticmethod
    def _live_vex(res: dict, lc: dict, v: int, cols: np.ndarray, lpos: int, lag: int) -> np.ndarray:
        """实时列的 Vanna 方向：与 lag 列之前（整图里的值）比，规则同 ph.vex_direction。→ (价格, 1) int8"""
        cur = lc["col"][5][:, v][:, None]
        if lpos < lag:
            return np.zeros(cur.shape, dtype=np.int8)
        prev = res["Z"][5][:, v][:, [cols[lpos - lag]]]
        return ph.vex_direction(np.concatenate([prev, cur], axis=1), 1)[:, 1:]

    def _bars_view(self, t: str, res: dict, lens: str, model: str, scope: str, replay: bool) -> dict:
        """左栏柱：实时时用敞口服务 5 秒刷新的最新一帧，其余用该节点快照。"""
        metric = {"gamma": "gex_usd_1pct", "delta_pressure": "dex_usd", "charm": "chex_15m_usd"}[lens]
        if res["live"] and not replay:
            f = self.expo.latest_frame(t)
            sc = (f or {}).get("scopes", {}).get(scope) or {}
            data = (sc.get("data") or {}).get("orderflow" if model == "orderflow" else "naive:oi")
            if f and f["day"] == res["day"] and data is not None:
                ks = sc["strikes"]
                m = (ks >= res["grid"][0]) & (ks <= res["grid"][-1])
                scale = 10.0 / 15.0 if lens == "charm" else 1.0       # 与透镜同为 10 分钟
                return {"strike": ks[m].tolist(), "values": (data[METRICS.index(metric)][m] * scale).tolist(), "spot": f["spot"]}
        ks, vals = res["bars"]
        return {"strike": ks.tolist(), "values": vals[ph.LENSES.index(lens), :, ph.variant(model, scope)].tolist(),
                "spot": res["spot"]}

    def signal_profile(self, t, day):
        """Current naive/all local GEX only. Grid coverage is not the entire chain."""
        with self._lock:
            view = self._live.get(t)
        if not view or view["day"] != day or not view.get("live"):
            return None
        strikes, bars = view["bars"]
        return {"strike": strikes, "gex_usd_1pct": bars[0, :, 0]}

    def health(self) -> dict:
        with self._lock:
            live, days = dict(self._live), dict(self._days)
        per = {}
        for t in self.s.TICKERS:
            r, d, z = live.get(t), days.get(t), self._zbar.get(t)
            books = list(d.books.values()) if d else []
            per[t] = {"ready": r is not None, "day": d.day if d else None, "now": hhmm(r["now"]) if r else None,
                      "archived": sum(not b.rebuilt for b in books), "rebuilt": sum(b.rebuilt for b in books),
                      "rebuilding": t in self._rebuilding, "baseline_days": z[2] if z else 0,
                      "compute_ms": self.compute_ms.get(t), "live_ms": self.live_ms.get(t),
                      "active": self.is_active(t), "live_col": (self._livecol.get(t) or {}).get("idx")}
        return {"tickers": per, "replay_cache": len(self._replays), "errors": dict(self.errors),
                "io_pending": self._io.qsize() if self._io is not None else 0,
                "jobs_pending": self._jobs.qsize() if self._jobs is not None else 0, "version": self.version}
