"""4.1 只读曲面快照。查询和推送都在独立计算线程执行，不占用采集和 WS 线程。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from app.engine.hgreeks import em_rails_1sd, resolve_walls, wall_probabilities
from app.engine.rnd import distribution


class RndService:
    def __init__(self, vol):
        self.vol = vol
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='rnd')
        self.ready = {}
        self.pushed = 0
        self.errors = 0
        self.walls_fn = None   # (ticker, expiry) -> {'strike_profile': [...]}，由 main 注入（与 /api/hgreeks 同一拆墙口径）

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
        if result.get('status') == 'ok':
            result['wall_prob'] = self._wall_prob(
                head.get('ticker'), sl, view.get('spot'), result, allow_live_walls=not bool(head.get('replay')),
            )
        return {**head, **result, 'degraded_reason': sl.get('degraded_reason') or head.get('degraded_reason')}

    def _wall_prob(self, ticker, sl, spot, result, *, allow_live_walls=True):
        """拆墙优先（strike_profile）→ ±1SD EM 兜底 → 都无则 source=None（前端 —）。"""
        try:
            # 锁定同一 expiry（与本切片一致）；profile 由同切片、同持仓约定计算
            profile = ((self.walls_fn(ticker, sl.get('expiry')) or {}).get('strike_profile')
                       if allow_live_walls and self.walls_fn else None)
        except Exception:  # noqa: BLE001
            profile = None
        em = em_rails_1sd(spot, (sl.get('skew') or {}).get('atm_iv'), sl.get('tau'))
        w = resolve_walls(spot, None, None, profile, em)
        return {'source': w['source'], 'put_wall': w['put_wall'], 'call_wall': w['call_wall'], 'zero_gamma': w['zero_gamma'],
                **wall_probabilities(result['K_grid'], result['rnd_cdf'], w)}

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
