"""数据源管理：当前生效源、运行时切换、连接探测、非 Moomoo 源的现价 / 1m K 线轮询 Worker。

- 切换（POST /api/provider/switch）：更新内存配置 → 探测（to_thread，带超时）→ 探测成功才切（force 可强切）。
  切换后：ChainService 下一轮按新源拉链；Moomoo 推送在非 Moomoo 源下静音（不往 quote/bar 话题写，避免混源）；
  轮询 Worker 只在非 Moomoo 源下工作。全程不阻塞事件循环。
- 夜航社不在候选里：本模块不导入、不调用夜航社任何接口。
"""
from __future__ import annotations

import asyncio
import logging
import time

from app.providers.base import ProviderError
from app.providers.ibkr import IbkrProvider
from app.providers.moomoo import MoomooProvider
from app.providers.webull import WebullProvider
from app.storage.klines import in_kline_session, normalize_bar
from app.timeutil import wall

log = logging.getLogger(__name__)
NAMES = ("moomoo", "ibkr", "webull")


class ProviderManager:
    def __init__(self, settings, hub, moomoo_source, *, klines=None, transports: dict | None = None):
        tr = transports or {}
        self.s, self.hub, self.moomoo_source, self.klines = settings, hub, moomoo_source, klines
        self.providers = {
            "moomoo": MoomooProvider(settings, moomoo_source),
            "ibkr": IbkrProvider(settings, transport=tr.get("ibkr")),
            "webull": WebullProvider(settings, transport=tr.get("webull")),
        }
        want = str(settings.MARKET_DATA_PROVIDER or "moomoo").lower()
        self.active_name = want if want in NAMES else "moomoo"
        self.last_probe: dict[str, dict] = {}
        self.last_switch: dict | None = None
        self.poll_state = {"runs": 0, "last_ok": None, "last_error": None}
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self.listeners: list = []  # callable(name)：切换后通知（如触发拉链）
        self._apply_mute()
        self.hub.bar_owner=lambda t: "nightwatch" if self.s.moomoo_code(t) is None else self.active_name

    @property
    def active(self):
        return self.providers[self.active_name]

    def _apply_mute(self) -> None:
        if self.moomoo_source is not None:
            self.moomoo_source.muted = self.active_name != "moomoo"

    async def probe(self, name: str | None = None) -> dict:
        n = name or self.active_name
        p = self.providers[n]
        t0 = time.monotonic()
        try:
            r = await asyncio.wait_for(asyncio.to_thread(p.probe_sync), self.s.PROVIDER_TIMEOUT_S + 2)
        except asyncio.TimeoutError:
            r = {"ok": False, "detail": "探测超时"}
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
        r = {**r, "provider": n, "at": time.time(), "latency_ms": round((time.monotonic() - t0) * 1000)}
        self.last_probe[n] = r
        return r

    async def switch(self, name: str, cfg: dict | None = None, *, force: bool = False) -> dict:
        n = str(name or "").lower()
        if n not in NAMES:
            raise ProviderError(f"未知数据源: {name}（可选 {', '.join(NAMES)}）")
        async with self._lock:
            prev = self.active_name
            changed = self.providers[n].apply_config(cfg or {})
            pr = await self.probe(n)
            ok = pr["ok"] or force
            if ok:
                self.active_name = n
                self._apply_mute()
                if n == "moomoo" and changed and self.moomoo_source is not None:
                    await self.moomoo_source.reconnect()  # OpenD 地址变了：断开，主循环按新地址重连
            self.last_switch = {"at": time.time(), "from": prev, "to": n, "ok": ok, "forced": force and not pr["ok"],
                                "config_changed": changed, "detail": pr["detail"] if ok else f"未切换：{pr['detail']}"}
        if ok:
            for cb in self.listeners:
                try:
                    cb(n)
                except Exception as e:  # noqa: BLE001
                    log.warning("数据源切换监听器失败: %s", e)
        return self.status()

    def status(self) -> dict:
        return {
            "active": self.active_name, "label": self.active.label,
            "providers": {n: {"label": p.label, "config": p.config(), "probe": self.last_probe.get(n)}
                          for n, p in self.providers.items()},
            "last_switch": self.last_switch, "poll": self.poll_state,
            "note": "期权链 / Greeks 只走所选数据源；夜航社仅负责 flow / index-price / dealer-gex",
        }

    # ---------------- 非 Moomoo 源：现价 + 1m K 线轮询 ----------------
    def _poll_once(self, name: str) -> int:
        p = self.providers[name]
        n = 0
        for t in self.s.TICKERS:
            if self.s.moomoo_code(t) is None:
                continue  # 指数（SPX 等）现价仍由夜航社 index-price 推送，不重复写
            if self.active_name != name:
                return n  # 中途切走
            q = p.quote(t)
            if self.active_name != name:
                return n
            if q and q.get("last_price"):
                self.hub.publish_threadsafe(f"quote:{t}", {"type": "quote", "ticker": t, "quote": {
                    **q, "ts": time.time(), "source": name}})
                n += 1
            for b in p.bars(t, "1m", limit=3):
                if self.active_name != name:
                    return n
                dt = b["dt"]
                bar = normalize_bar(t, {"time": wall(dt), "time_str": dt.strftime("%H:%M"), "open": b["open"],
                                        "high": b["high"], "low": b["low"], "close": b["close"],
                                        "volume": b["volume"], "price_source": p.label}, name)
                if not bar or not in_kline_session(t, bar["time"]):
                    continue
                recv_ms=round(time.time()*1000)
                bar.update(msg_type="ProviderKline",authoritative=True,recv_ts_ms=recv_ms,
                           event_ms=recv_ms,event_ts_ms=None)
                if self.klines is not None:
                    self.klines.upsert(t, dt.strftime("%Y-%m-%d"), bar)
                self.hub.publish_threadsafe(f"bar:{t}", {"type": "bar", "ticker": t, "bar": bar}, key="1m")
        return n

    async def run(self) -> None:
        while not self._stop.is_set():
            name = self.active_name
            if name != "moomoo":  # Moomoo 走 OpenD 推送，不轮询
                try:
                    await asyncio.to_thread(self._poll_once, name)
                    self.poll_state.update(runs=self.poll_state["runs"] + 1, last_ok=time.time(), last_error=None)
                except Exception as e:  # noqa: BLE001
                    self.poll_state["last_error"] = f"{type(e).__name__}: {e}"
            try:
                await asyncio.wait_for(self._stop.wait(), self.s.PROVIDER_POLL_S)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
        for p in self.providers.values():
            close = getattr(p, "close", None)
            if close:
                close()
