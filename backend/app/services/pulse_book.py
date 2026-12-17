"""Flow Pulse 的「标的 × 交易日」账本：从 flow_live 增量并入成交 → 10 秒帧 → 固定 30 秒网格因果评估。

为什么不再「请求时取最后 20000 行」：SPX / SPY 一天 70–100 万行，20000 行只够覆盖很短一段，其余时段的信号全丢；
且信号只在有人请求的瞬间才算。账本从 09:30 起逐格补算，实时与回放走同一条路径，结果不随打开页面的时间变化。

- 大段历史用 SQL 聚合；最近一段按 aggregate_id 去重（库里是 INSERT OR REPLACE）。
- 每批只让 SQLite 返回**一行** JSON 数组，不逐行 fetch：sqlite3 每取一行都要重新抢一次 GIL，只要有别的线程在满负荷算
  （重启后 orderflow 回放当日成交），每行就等约 5ms。实测同一批 9253 行：逐行 125 秒，单行 JSON 0.27 秒。
- 全部只读，结果只留内存，不写 data/。
- 断流护栏：全标的 ≥ 180 秒没有任何成交 = 数据断流；恢复后 8 分钟内（5m 窗口 + 3m 拐点）报 WARMING(tape_gap)，
  否则空窗口会把占比变化与量能加速算成假爆发。
"""
from __future__ import annotations

import io
import json
import math
import time as _time
from datetime import date, datetime, time
from pathlib import Path

import numpy as np

from app.engine.clock import annual_minutes
from app.engine.flow_pulse import (SIDE_MAP, FlowEventTracker, calculate_flow_pulse, otm_wing_telemetry, pt_scale,
                                   turns_from_minutes)
from app.timeutil import ET

FRAME_S = 10
STEP_S = 30
LOOKBACK_FRAMES = 72            # 12 分钟
SETTLE_S = 3.0                  # 网格时刻过后再等几秒，让推送落库
GAP_FRAMES = 18                 # 180 秒全无成交 = 断流
REWARM_FRAMES = 48              # 断流恢复后 8 分钟
GEX_MAX_AGE_S = 1800.0
CHUNK_ROWIDS = 150_000
TAIL_ROWIDS = 60_000            # 末段逐行读（去重需要 aggregate_id）
SIGNALS = ("TREND_IGNITION", "REVERSAL_CONFIRMED")
WING_KINDS = (("rally_otm_confirm", "C_UP_UP"), ("bottom_mid_otm_accum", "C_DOWN_OTM"),
              ("selloff_neg_gex", "P_DOWN_NEG_GEX"), ("put_panic_warning", "P_PANIC"))

_COLS = ("json_extract(payload,'$.right') AS r, json_extract(payload,'$.side') AS sd, "
         "json_extract(payload,'$.min_strike_usd') AS k, COALESCE(json_extract(payload,'$.has_sweep'),0) AS sw, "
         "COALESCE(json_extract(payload,'$.min_dte'),0)<=? AS near")
_WHERE = ("session_date=? AND ticker=? AND rowid>? AND rowid<=? AND COALESCE(json_extract(payload,'$.asset_class'),'option')='option' "
          "AND COALESCE(json_extract(payload,'$.leg_count'),0)<=1 AND json_extract(payload,'$.strategy') IS NULL")
_SEC = "CAST(strftime('%s',occurred_at) AS INTEGER)"
BULK_SQL = (f"SELECT ({_SEC}-?)/{FRAME_S}+1 AS f, {_COLS}, SUM(COALESCE(json_extract(payload,'$.premium_usd'),0)) AS p, "
            f"SUM(COALESCE(json_extract(payload,'$.contracts'),0)) AS n FROM flow_live "
            f"WHERE {_WHERE} AND {_SEC}>=? AND {_SEC}<? GROUP BY f, r, sd, k, sw, near")
ROW_SQL = (f"SELECT rowid AS rid, aggregate_id AS id, ({_SEC}-?)/{FRAME_S}+1 AS f, {_COLS}, "
           f"COALESCE(json_extract(payload,'$.premium_usd'),0) AS p, COALESCE(json_extract(payload,'$.contracts'),0) AS n "
           f"FROM flow_live WHERE {_WHERE} AND {_SEC}>=? AND {_SEC}<? ORDER BY rowid")

BULK_JSON = f"SELECT json_group_array(json_array(f,r,sd,k,sw,near,p,n)) FROM ({BULK_SQL})"
ROW_JSON = f"SELECT json_group_array(json_array(id,f,r,sd,k,sw,near,p,n)) FROM ({ROW_SQL})"
READ_SHARE, GEX_SHARE = 0.4, 0.1   # 进度条：读成交 40%、读 GEX 快照 10%、评估 50%


def session_bounds(day: str) -> tuple[int, int]:
    d = date.fromisoformat(day)
    return (int(datetime.combine(d, time(9, 30), ET).timestamp()), int(datetime.combine(d, time(16, 0), ET).timestamp()))


class GexHistory:
    """当日各分钟的 0DTE 净 GEX 与 Top-3 节点：只读热力图归档快照（cache/heatmap_v2/{T}/{日}/NNN.npz，idx = 09:30 起第几分钟）。"""

    def __init__(self, root: Path | None, ticker: str, day: str, r: float, q: float):
        self.dir = root / "cache" / "heatmap_v2" / ticker / day if root else None
        self.t0, _ = session_bounds(day)
        self.r, self.q, self.ypm = r, q, annual_minutes(ticker)
        self.rows: dict[int, tuple[float, list[float]]] = {}
        self._idx: list[int] = []
        self._bad: set[int] = set()

    def refresh(self, on_progress=None) -> None:
        if self.dir is None or not self.dir.is_dir():
            return
        files = sorted(self.dir.glob("[0-9][0-9][0-9].npz"))
        for n, f in enumerate(files):
            if on_progress:
                on_progress(n / len(files))
            i = int(f.stem)
            if i in self.rows or i in self._bad:
                continue
            try:                                                   # 整文件一次读入内存：零碎读盘每次都要重抢 GIL
                with np.load(io.BytesIO(f.read_bytes()), allow_pickle=False) as z:
                    got = self._net(z["head"], z["strike"], z["iv"], z["rem"], z["Q"])
            except Exception:  # noqa: BLE001 — 正在写或损坏：跳过这一分钟
                self._bad.add(i)
                continue
            if got:
                self.rows[i] = got
            else:
                self._bad.add(i)
        self._idx = sorted(self.rows)

    def _net(self, head, K, iv, rem, Q):
        S, q = float(head[1]), Q[:, 3 if head[2] else 1]        # 订单流 0DTE 口径优先，没有则静态 OI
        m = (q != 0) & (iv > 0)
        if not m.any():
            return None
        K, iv, q, tau = K[m], iv[m], q[m], np.maximum(rem[m], 1.0) / self.ypm
        sd = iv * np.sqrt(tau)
        d1 = (np.log(S / K) + (self.r - self.q + iv * iv / 2) * tau) / sd
        gex = q * np.exp(-self.q * tau - d1 * d1 / 2) / math.sqrt(2 * math.pi) / (S * sd) * S * S   # ×100 股 ×1%
        ks, inv = np.unique(K, return_inverse=True)
        by = np.bincount(inv, weights=gex)
        return float(by.sum()), [float(ks[i]) for i in np.argsort(-np.abs(by))[:3]]

    def at(self, ts: float) -> tuple[float, list[float]] | None:
        i = int(np.searchsorted(self._idx, (ts - self.t0) // 60, side="right")) - 1
        if i < 0 or ts - self.t0 - self._idx[i] * 60 > GEX_MAX_AGE_S:
            return None
        return self.rows[self._idx[i]]


class PulseBook:
    def __init__(self, ticker: str, day: str, *, max_dte: int, gex: GexHistory):
        self.t, self.day, self.max_dte, self.gex = ticker, day, max_dte, gex
        self.t0, self.t1 = session_bounds(day)
        self.frames: dict[int, dict[tuple, list[float]]] = {}     # 帧号 → {(right, side, strike, sweep): [权利金, 张数]}
        self.seen: set[int] = set()                                # 有任何成交（不限到期）的帧
        self.minutes: dict[str, dict[int, float]] = {"C": {}, "P": {}}
        self.ids: dict[str, tuple] = {}                            # 末段逐行：aggregate_id → 已计入的贡献
        self.cursor = -1
        self.done = 0                                              # 已评估到的帧号
        self.tracker = FlowEventTracker()
        self.wing: dict[tuple, dict] = {}
        self.last: dict | None = None
        self.last_wing: dict = {"state": "WARMING", "safety": "OBSERVATION_ONLY"}
        self.states: dict[str, int] = {}
        self.no_gex = 0
        self._spm: dict[int, float | None] = {}                   # 第 k 分钟末现货（09:30 + k 分），只缓存已走完的分钟
        self.final = False
        self.target = 0
        self.read = 0.0                                            # 首次读取进度 0–1
        self.gex_read = 0.0
        self.stage = "queued"                                      # queued | read | gex | eval | done

    # ---------------- 并入成交 ----------------
    def _add(self, f, r, sd, k, sw, near, p, n, sign=1.0) -> None:
        if r not in ("C", "P") or k is None:
            return
        side = SIDE_MAP.get(sd)
        if near:
            e = self.frames.setdefault(f, {}).setdefault((r, side, float(k), bool(sw)), [0.0, 0.0])
            e[0] += sign * float(p)
            e[1] += sign * float(n)
        if side:
            m = (self.t0 + (f - 1) * FRAME_S) // 60
            b = self.minutes[r]
            b[m] = b.get(m, 0.0) + sign * float(p) * (1.0 if side == "ask" else -1.0)

    def ingest(self, store, *, pause: float = 0.0) -> None:
        self.stage = "read"
        top = store.query("SELECT MAX(rowid) FROM flow_live")[0][0]
        if top is None or top <= self.cursor:
            return
        if self.cursor < 0:
            lo = store.query("SELECT MIN(rowid) FROM flow_live WHERE session_date=? AND ticker=?", (self.day, self.t))[0][0]
            if lo is None:
                return
            self.cursor = lo - 1
        # 历史段（含上次读到一半出错后的续读、很久没人看的当日账本）：分批聚合，每批推进一次进度
        if top - self.cursor > TAIL_ROWIDS:
            hi_day = store.query("SELECT MAX(rowid) FROM flow_live WHERE session_date=? AND ticker=?", (self.day, self.t))[0][0]
            start, stop = self.cursor, min(top - TAIL_ROWIDS, hi_day if hi_day is not None else -1)
            while self.cursor < stop:
                hi = min(self.cursor + CHUNK_ROWIDS, stop)
                for x in self._rows(store, BULK_JSON, hi):
                    self.seen.add(x[0])
                    self._add(*x)
                self.cursor = hi
                self.read = max(self.read, (hi - start) / (stop - start))
                if pause:
                    _time.sleep(pause)
        for rid, *row in self._rows(store, ROW_JSON, top):
            old = self.ids.pop(rid, None)                      # 同一聚合单被更新：先撤销旧贡献
            if old:
                self._add(*old, sign=-1.0)
            self.seen.add(row[0])
            self._add(*row)
            self.ids[rid] = row
        self.cursor = top

    def _rows(self, store, sql: str, hi: int) -> list[list]:
        got = store.query(sql, (self.t0, self.max_dte, self.day, self.t, self.cursor, hi, self.t0, self.t1))
        return json.loads(got[0][0]) if got and got[0][0] else []

    def load_gex(self) -> None:
        self.stage, self.read = "gex", 1.0

        def step(x: float) -> None:
            self.gex_read = max(self.gex_read, x)
        self.gex.refresh(step)

    # ---------------- 评估 ----------------
    def _tape_ok(self, i: int) -> bool:
        """近 8 分钟加一段断流门槛内，是否存在 ≥ 180 秒的空洞（开盘前不算）。"""
        run = 0
        for j in range(max(1, i - REWARM_FRAMES - GAP_FRAMES + 1), i + 1):
            run = 0 if j in self.seen else run + 1
            if run >= GAP_FRAMES:
                return False
        return True

    def gens(self, i: int, spot_at) -> list[dict]:
        out = []
        for j in range(max(1, i - LOOKBACK_FRAMES + 1), i + 1):
            ts = float(self.t0 + j * FRAME_S)
            s = spot_at(ts)
            if s:
                out.append({"ts": ts, "spot": float(s), "events": [
                    {"ts": ts, "right": k[0], "side": k[1], "strike": k[2], "sweep": k[3], "premium": v[0], "contracts": v[1]}
                    for k, v in self.frames.get(j, {}).items() if v[1] > 0 or v[0] > 0]})
        return out

    def advance(self, now: float, spot_at, live_gex=None, micro_fn=None, *, pause: float = 0.0) -> None:
        """补算到 now 为止的每个 30 秒网格点。live_gex() → 最新曝光帧 (net, nodes)，只供最近 2 分钟的格点在没有归档快照时使用。"""
        self.stage, self.read, self.gex_read = "eval", 1.0, 1.0
        step = STEP_S // FRAME_S
        last = int((min(now - SETTLE_S, self.t1) - self.t0) // FRAME_S)
        self.target = last = last - last % step
        for i in range(self.done + step, last + 1, step):
            self._eval(i, now, spot_at, live_gex, micro_fn)
            self.done = i
            if pause:
                _time.sleep(pause)
        self._trim(step)
        if now > self.t1 + 1200:                                  # 收盘 20 分钟后定稿
            self.final = True
        self.stage = "done"

    def _trend_ctx(self, ts: float, spot_at) -> dict:
        """单边上涨日判定的日内上下文：09:30 起每分钟现货 + 累计 Call−Put 净主动权利金。只含 ts 及之前。"""
        k_end = int((ts - self.t0) // 60)
        for k in range(1, k_end + 1):
            if k not in self._spm:
                self._spm[k] = spot_at(float(self.t0 + 60 * k))
        series = [(float(self.t0 + 60 * k), self._spm[k]) for k in range(1, k_end + 1) if self._spm.get(k)]
        cut, net_day = int(ts // 60), 0.0
        for m in set(self.minutes["C"]) | set(self.minutes["P"]):
            if m >= cut:
                continue
            net_day += self.minutes["C"].get(m, 0.0) - self.minutes["P"].get(m, 0.0)
        return {"series": series, "net_day": net_day}

    def _eval(self, i, now, spot_at, live_gex, micro_fn) -> None:
        ts = float(self.t0 + i * FRAME_S)
        gens = self.gens(i, spot_at)
        if not self._tape_ok(i):
            res = {"state": "WARMING", "reason": "tape_gap", "safety": "OBSERVATION_ONLY",
                   "detail": "逐笔断流 ≥180 秒，恢复后需重新热身 8 分钟"}
            self.last_wing = {"state": "WARMING", "reason": "tape_gap", "safety": "OBSERVATION_ONLY"}
        else:
            g = self.gex.at(ts) or (live_gex() if live_gex and now - ts <= 120 else None)
            a = {"full_tape_active": True, "mins_to_close": (self.t1 - ts) / 60.0, "et_minute_of_day": (ts - self.t0) / 60.0,
                 "pt_scale": pt_scale(self.t, gens[-1]["spot"] if gens else None)}
            a["trend_ctx"] = self._trend_ctx(ts, spot_at)
            if g:
                a["net_gex"], a["top_nodes"] = g
            else:
                self.no_gex += 1
            res = calculate_flow_pulse(gens, a)
            if micro_fn and res["state"] in SIGNALS:
                a["micro"] = micro_fn(ts, res["direction"])
                res = calculate_flow_pulse(gens, a)
            res["net_gex"] = a.get("net_gex")
            self.last_wing = otm_wing_telemetry(gens, a)
            for flag, kind in WING_KINDS:
                if self.last_wing.get(flag):
                    self.wing.setdefault((int(ts // 300), kind), {"ts_ms": int(ts * 1000), "kind": kind})
        res["ts_ms"] = int(ts * 1000)
        self.states[res["state"]] = self.states.get(res["state"], 0) + 1
        self.tracker.offer(res["ts_ms"], res)
        self.last = res

    def _trim(self, step: int) -> None:
        keep = self.done - LOOKBACK_FRAMES - step
        for j in [j for j in self.frames if j < keep]:
            del self.frames[j]
        if len(self.ids) > 20_000:
            self.ids = {k: v for k, v in self.ids.items() if v[0] >= keep}

    def turns(self) -> list[dict]:
        end = self.t0 + self.done * FRAME_S
        return turns_from_minutes(self.minutes, end // 60 - 1)

    @property
    def progress(self) -> float:
        if self.stage == "done":
            return 1.0
        ev = min(1.0, self.done / self.target) if self.target > 0 else 0.0
        return READ_SHARE * self.read + GEX_SHARE * self.gex_read + (1 - READ_SHARE - GEX_SHARE) * ev


