"""4.1 只读曲面快照。查询和推送都在独立计算线程执行，不占用采集和 WS 线程。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from app.engine.rnd import distribution


class RndService:
    def __init__(self, vol):
        self.vol = vol
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='rnd')
        self.ready = {}
        self.pushed = 0
        self.errors = 0

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)

    def health(self):
        return {'ready': dict(self.ready), 'pushed': self.pushed, 'errors': self.errors}

    def evaluate(self, view, expiry='', dte=None, **params):
        head = {k: view.get(k) for k in ('ticker', 'at', 'day', 'live', 'replay', 'degraded_reason')}
        choices = [*view.get('slices', []), *(s for s in view.get('skipped', []) if len(s.get('observations') or []) >= 3)]
        if expiry:
            choices = [s for s in choices if s['expiry'] == expiry]
        if dte is not None:
            choices = [s for s in choices if s['dte'] == dte]
        if not choices:
            return {**head, 'status': view['status'] if view['status'] in ('warming', 'rebuilding', 'error') else 'unavailable',
                    'detail': view.get('detail') or '所选期限没有可用的远期或波动率样本', 'degraded_mode': True}
        sl = choices[0]
        result = distribution(sl, view.get('spot'), **params)
        return {**head, **result, 'degraded_reason': sl.get('degraded_reason') or head.get('degraded_reason')}

    async def query(self, ticker, at=None, **params):
        view = await asyncio.to_thread(self.vol.surface_view, ticker, at)
        result = await asyncio.get_running_loop().run_in_executor(self.pool, partial(self.evaluate, view, **params))
        if result['status'] == 'ok':
            self.ready[ticker] = True
        return result

    def update(self, ticker, view):
        self.pool.submit(self._broadcast, ticker, view)

    def _broadcast(self, ticker, view):
        try:
            hub = self.vol.hub
            base = f'rnd:{ticker}'
            subs = list(hub._subs)
            topics = [(base, '')]
            for sl in [*view['slices'], *view.get('skipped', [])]:
                topic = f"{base}:{sl['expiry']}"
                if any(sub.matches(topic) for sub in subs):
                    topics.append((topic, sl['expiry']))
            for topic, expiry in topics:
                result = self.evaluate({**view, 'live': True}, expiry)
                if not expiry:
                    self.ready[ticker] = result['status'] == 'ok'
                hub.publish_threadsafe(topic, {'type': 'rnd', 'ticker': ticker, 'distribution': result})
                self.pushed += 1
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            self.vol._fail('风险中性分布', exc)
