"""8765 内的盘前扫描调度 + 结果持久化 + 盘中实时状态。

- 交易日 09:12:00 自动开跑（阶段 A/B），09:14:35 取参考价（阶段 C），算完落盘；09:15 起按开关推 Discord。
- 复用 8765 的 OpenD 连接（moomoo.ctx）与共享限频器；全部 OpenD 调用在工作线程里，绝不阻塞事件循环。
- 同一时刻只允许一次扫描（锁）；手动 POST /api/premarket/run 撞锁直接返回「正在运行」。
- 盘中（04:00–20:00）每 30 s 一次正股快照（1 次请求，35 只）刷新现价 → 卡片状态（等待触发 / 已触发 / 已越首目标·不追）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from app.engine.clock import is_trading_day
from app.timeutil import ET
from premarket_gex import discord_pusher, engine, report, tvconfig
from premarket_gex.fetcher import Fetcher, quote_ref
from premarket_gex.planner import trigger_status

log = logging.getLogger(__name__)
START = (9, 12, 0)
STAGE_C = (9, 14, 35)
PUSH = (9, 15, 0)
LIVE_EVERY_S = 30.0


def _at(now: datetime, hms: tuple[int, int, int]) -> datetime:
    return now.replace(hour=hms[0], minute=hms[1], second=hms[2], microsecond=0)


def out_dir(settings) -> Path:
    return settings.data_root / "premarket"


def _atomic(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def persist(res: dict, root: Path) -> dict:
    """data/premarket/YYYY-MM-DD.json + reports/gex-YYYY-MM-DD.md + reports/tv-gex-config-YYYY-MM-DD.txt。"""
    d = res["date"]
    tv = tvconfig.build(res["items"], d)
    res["tv_errors"] = tvconfig.validate(tv)
    paths = {"json": root / f"{d}.json", "md": root / "reports" / f"gex-{d}.md",
             "txt": root / "reports" / f"tv-gex-config-{d}.txt"}
    _atomic(paths["md"], report.markdown(res))
    _atomic(paths["txt"], tv)
    _atomic(paths["json"], json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return paths


def load_latest(root: Path) -> dict | None:
    files = sorted(root.glob("????-??-??.json"))
    for f in reversed(files):
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None


def apply_live(res: dict, spots: dict[str, float]) -> dict:
    """把实时现价叠加到卡片上（返回浅拷贝，不改缓存的原始结果）。"""
    items = []
    for it in res.get("items") or []:
        live = spots.get(it["symbol"])
        x = dict(it, live_price=live)
        if it.get("card"):
            x["status"] = trigger_status(it["card"], live) if live else None
            c = it["card"]
            if live and c.get("risk_on") is not None and c.get("risk_off") is not None:
                x["risk_state"] = "ON" if live >= c["risk_on"] else "OFF" if live <= c["risk_off"] else "MID"
        items.append(x)
    return dict(res, items=items)


class PremarketService:
    def __init__(self, settings, moomoo, klines=None, *, now_fn=None, push_fn=None):
        self.s, self.moomoo, self.klines = settings, moomoo, klines
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.push_fn = push_fn or discord_pusher.push
        self.lock = threading.Lock()
        self.latest: dict | None = None
        self.state = {"running": False, "stage": None, "last_error": None, "last_run_at": None, "pushed": None}
        self.spots: dict[str, float] = {}
        self.spots_at: str | None = None
        self.expiry_cache: dict = {}
        self._ran_on: str | None = None
        self._stop = asyncio.Event()

    @property
    def root(self) -> Path:
        return out_dir(self.s)

    # ---------- 查询 ----------
    def snapshot(self) -> dict:
        res = self.latest or {}
        return {"state": dict(self.state), "live_at": self.spots_at,
                "result": apply_live(res, self.spots) if res else None}

    def tv_config(self, symbol: str = "ALL") -> str:
        if not self.latest:
            return ""
        return tvconfig.build(self.latest["items"], self.latest["date"], symbol)

    def report_md(self) -> tuple[str, str] | None:
        """最近一次结果的 Markdown 报告：(文件名, 内容)；没有 → None。"""
        if not self.latest:
            return None
        p = self.root / "reports" / f"gex-{self.latest['date']}.md"
        try:
            return p.name, p.read_text(encoding="utf-8")
        except OSError:
            return None

    # ---------- 运行 ----------
    def _bars(self, sym: str, day: str):
        return self.klines.bars(sym, day) if self.klines is not None else []

    def run_sync(self, *, scheduled: bool = False, push: bool = False) -> dict:
        """工作线程里跑。撞锁 → {"busy": True}。"""
        if not self.lock.acquire(blocking=False):
            return {"busy": True}
        try:
            ctx = getattr(self.moomoo, "ctx", None)
            if ctx is None:
                raise RuntimeError("OpenD 未连接")
            self.state.update(running=True, stage="fetch", last_error=None)
            f = Fetcher(ctx, self.moomoo.sdk, self.s, now_fn=self.now_fn)
            now = self.now_fn()
            waits = {"C": _at(now, STAGE_C)} if scheduled else None
            res = engine.run_once(f, self.s, bars_fn=self._bars, expiry_cache=self.expiry_cache, waits=waits)
            res["mode"] = "scheduled" if scheduled else "manual"
            paths = persist(res, self.root)
            self.latest = res
            self.state.update(last_run_at=res["generated_at"], stage="done")
            if push:
                delay = (_at(self.now_fn(), PUSH) - self.now_fn()).total_seconds()
                if delay > 0:
                    time.sleep(delay)
                m1, m2 = report.discord_messages(res)
                self.state["pushed"] = self.push_fn(self.s.DISCORD_PREMARKET_WEBHOOK_URL, m1, m2, [paths["md"], paths["txt"]])
            return {"ok": True, "generated_at": res["generated_at"], "summary": res["summary"]}
        except Exception as e:  # noqa: BLE001
            log.exception("盘前扫描失败")
            self.state.update(last_error=str(e), stage="error")
            return {"ok": False, "error": str(e)}
        finally:
            self.state["running"] = False
            self.lock.release()

    async def run_now(self) -> dict:
        if self.lock.locked():
            return {"busy": True}
        return await asyncio.to_thread(self.run_sync)

    # ---------- 实时现价 ----------
    def _live_sync(self):
        ctx = getattr(self.moomoo, "ctx", None)
        if ctx is None or not self.latest:
            return
        f = Fetcher(ctx, self.moomoo.sdk, self.s, now_fn=self.now_fn)
        codes = {it["symbol"]: c for it in self.latest["items"] if (c := engine.quote_code(self.s, it["symbol"]))}
        codes.setdefault("SPY", "US.SPY")
        q = f.underlyings(codes)
        now = self.now_fn()
        spots = {}
        for sym, row in q.items():
            v, src = quote_ref(row, now)
            if v and src != "FALLBACK":
                spots[sym] = v
        b = self.latest.get("spx_basis")
        if b and "SPY" in spots:
            spots["SPXW"] = spots["SPY"] * 10 + b["basis"]
        self.spots, self.spots_at = spots, now.isoformat(timespec="seconds")

    # ---------- 调度 ----------
    async def run(self):
        self.latest = await asyncio.to_thread(load_latest, self.root)
        last_live = 0.0
        while not self._stop.is_set():
            now = self.now_fn()
            today = now.date().isoformat()
            try:
                if (getattr(self.s, "PREMARKET_ENABLED", True) and is_trading_day(now.date()) and self._ran_on != today
                        and _at(now, START) <= now < _at(now, START) + timedelta(minutes=10)):
                    self._ran_on = today
                    push = bool(getattr(self.s, "PREMARKET_DISCORD_ENABLED", False))
                    await asyncio.to_thread(self.run_sync, scheduled=True, push=push)
                m = now.hour * 60 + now.minute
                if (is_trading_day(now.date()) and 240 <= m < 1200 and self.latest and self.latest.get("date") == today
                        and time.monotonic() - last_live >= LIVE_EVERY_S and not self.lock.locked()):
                    last_live = time.monotonic()
                    await asyncio.to_thread(self._live_sync)
            except Exception as e:  # noqa: BLE001
                log.warning("盘前调度异常：%s", e)
            try:
                await asyncio.wait_for(self._stop.wait(), 5)
            except asyncio.TimeoutError:
                pass

    def stop(self):
        self._stop.set()
