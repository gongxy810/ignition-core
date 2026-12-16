"""供应商 GEX 底图：单一异步调度器，不替代规格 1.3 本地前瞻矩阵。"""
from __future__ import annotations

import asyncio
import gzip
import json
from collections import defaultdict
from datetime import datetime, time
from pathlib import Path

from app.engine.heatmap_profile import profile_from_data
from app.engine.vol_surface import day_minutes
from app.timeutil import ET


def decode(data: dict, full: bool):
    if full:
        return profile_from_data(data)
    # snapshot 只给重点节点。保留原始到期日，不能加总为全链净值。
    cells = [x for x in data.get('cells') or [] if x.get('strike_usd') and x.get('net_dealer_gex_usd') is not None]
    if cells:
        return {'cells': cells, 'spot': data.get('spot_usd'), 'as_of': data.get('generated_at'),
                'session_date': data.get('session_date_et'), 'basis': 'Heatmap 重点节点，非全链', 'partial': True}
    return None


def archive(root: Path, t: str, at: datetime, payload: dict, full: bool):
    data = payload.get('data') or {}
    if data.get('ticker', t) != t:
        raise ValueError('Heatmap 标的不符')
    profile = decode(data, full)
    if profile is None:
        raise ValueError('Heatmap 无有效节点')
    day = at.date().isoformat()
    path = root / day / t / ('heatmap_live' if full else 'heatmap_snapshot')
    path.mkdir(parents=True, exist_ok=True)
    file = path / (at.strftime('%H%M%S%f') + '.json.gz')
    tmp = file.with_suffix('.tmp')
    with gzip.open(tmp, 'wt', encoding='utf8') as stream:
        json.dump({'at': at.timestamp(), 'body': payload}, stream, ensure_ascii=False)
    tmp.replace(file)
    return profile


class VendorHeatmap:
    TICK_TIMEOUT_S = 150.0

    def __init__(self, settings, hub, client, *, now_fn=None):
        self.s, self.hub, self.client = settings, hub, client
        self.now = now_fn or (lambda: datetime.now(ET))
        self.core, self.watch = self.s.heatmap_tiers()
        self.profiles = {}
        self._last, self._success, self._errors = {}, {}, {}
        self._pending, self._once, self._warm = set(), set(), set()
        self._day = None
        self._stop = asyncio.Event()
        self.calls = 0
        self.writes = 0

    def focused(self):
        # 只识别明确查看的标的；通配、全部报价和 ICT 对照订阅不触发付费提速。
        topics = {p for sub in list(self.hub._subs) for p in tuple(sub.patterns)}
        return {t for t in self.watch if any(f'{key}:{t}' in topics for key in ('levels', 'volsurf', 'heatmap', 'focus'))}

    def signal(self, t: str, detectors: dict):
        """事件循环只登记意图，采集由 tick 合并。每类触发每交易日每标的最多一次。"""
        if not self.s.HEATMAP_ENABLED or t not in self.core + self.watch:
            return
        n = self.now().astimezone(ET)
        minute = n.hour * 60 + n.minute - 570
        if not 0 <= minute < day_minutes(n.date(), 390):
            return
        if not self._success.get(t) or n.timestamp() - self._success[t] <= 300:
            return
        squeeze = (detectors.get('5.1_gamma_squeeze') or {}).get('signal')
        pin = detectors.get('5.3_charm_pin') or {}
        pin_alert = any(s.get('signal') == 'EOD_HIGH_CONVICTION_PIN'
                        for s in pin.get('signals') or [pin.get('signal') or {}])
        for key, active in [('5.1', squeeze), ('5.3', 300 <= minute <= 380 and pin_alert and pin.get('status') != 'suspended')]:
            k = (t, key)
            if active and k not in self._once:
                self._once.add(k)
                self._pending.add(t)

    async def _fetch(self, t, at):
        full = t in self.core or self.s.HEATMAP_WATCH_FULL
        path = f"/derived/heatmap/{t}/{'live' if full else 'snapshot'}"
        try:
            payload = await self.client.get(path, {'metric': 'gex'} if full else None,
                                            units=10 if full else 1, bucket='heatmap')
            self.calls += 1
            data = payload.get('data') or {}
            old = self.profiles.get(t)
            if not old or not data.get('generated_at') or old.get('as_of') != data['generated_at']:
                profile = await asyncio.to_thread(archive, self.s.raw_dir, t, at, payload, full)
                self.profiles[t] = profile
                self.writes += 1
                self.hub.publish(f'heatmap:{t}', {'type': 'heatmap', 'ticker': t, 'profile': profile})
            self._success[t] = at.timestamp()
            self._errors.pop(t, None)
        except Exception as e:  # noqa: BLE001
            self._errors[t] = f'{type(e).__name__}: {e}'[:160]

    async def tick(self):
        if not self.s.HEATMAP_ENABLED or not self.client.state.enabled:
            return
        now = self.now().astimezone(ET)
        if self._day != now.date():
            self._day = now.date()
            self._last.clear(); self._success.clear(); self._warm.clear(); self._pending.clear(); self._once.clear()
        minute = now.hour * 60 + now.minute - 570
        duration = day_minutes(now.date(), 390)
        if not duration or not -5 <= minute < duration:
            return
        focus = self.focused()
        for t in self.core + self.watch:
            if self._stop.is_set():
                return
            at = self.now().astimezone(ET)
            if at.date() != self._day or at.hour * 60 + at.minute >= 570 + duration:
                break
            if minute < 0:
                if t in self.core or t in self._warm:
                    continue
                self._warm.add(t)
            else:
                cadence = (self.s.HEATMAP_CORE_INTERVAL_S if t in self.core else
                           self.s.HEATMAP_FOCUS_INTERVAL_S if t in focus else self.s.HEATMAP_WATCH_INTERVAL_S)
                age = at.timestamp() - self._last.get(t, 0)
                if age < cadence and (t not in self._pending or age < 300):
                    continue
                self._last[t] = at.timestamp()
                self._pending.discard(t)
            await self._fetch(t, at)

    async def run(self):
        while not self._stop.is_set():
            # 任何一次 tick 异常 / 卡死都不能让调度循环永久退出（否则供应商底图从此停更且无人察觉）
            try:
                await asyncio.wait_for(self.tick(), self.TICK_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                self._errors['_tick'] = f'tick 超过 {self.TICK_TIMEOUT_S:.0f}s 未返回，已放弃本轮'
            except Exception as e:  # noqa: BLE001
                self._errors['_tick'] = f'{type(e).__name__}: {e}'[:160]
            else:
                self._errors.pop('_tick', None)
            try:
                await asyncio.wait_for(self._stop.wait(), 5)
            except asyncio.TimeoutError:
                pass

    def stop(self):
        self._stop.set()

    def health(self):
        return {'enabled': self.s.HEATMAP_ENABLED, 'core': self.core, 'watch': self.watch, 'focused': sorted(self.focused()),
                'calls': self.calls, 'archived': self.writes, 'errors': dict(self._errors), 'latest': dict(self._success)}
