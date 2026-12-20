"""回放与 4.1：仅本地合成链、临时库、随机端口。"""
import asyncio
from datetime import datetime, timedelta
import json
import math
import threading
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
import uvicorn
from scipy.special import ndtr
from websockets.asyncio.client import connect

from app.engine import rnd, vol_surface as vs
from app.main import create_app
from app.services.vol_surface_service import VolSurfaceService
from app.timeutil import ET, wall
from tests.synth import make_chain

NOW = datetime(2026, 12, 10, 11, tzinfo=ET)
EXP = NOW.date() + timedelta(days=8)
SL = {'expiry': EXP.isoformat(), 'F': 100., 'tau': 0.5, 'r': 0.03,
      'essvi': {'theta': 0.04, 'psi': 0., 'rho': 0.}}


def test_kernel_derivatives_and_positive_pdf():
    k = np.linspace(-.5, .5, 101)
    def kernel(x):
        return rnd.kernel(x, .04, -.6, .1)
    w, wp, wpp, g = kernel(k)
    h = 1e-5
    assert w[50] == pytest.approx(.04)
    assert wp == pytest.approx((kernel(k+h)[0] - kernel(k-h)[0]) / (2*h), abs=1e-8)
    assert wpp == pytest.approx((kernel(k+h)[1] - kernel(k-h)[1]) / (2*h), abs=1e-8)
    assert g[50] == pytest.approx(1 - .25 * wp[50]**2 * (25 + .25) + wpp[50]/2)
    assert min(g) >= 0
    K = np.geomspace(25, 250, 1000)
    pdf, cdf = rnd.compute_closed_form_rnd(K, 100., .04, -.6, .1)
    assert min(pdf) >= 0 and rnd.integrate(pdf, K) == pytest.approx(1)
    assert np.all(np.diff(cdf) >= 0) and 0 <= cdf[0] < cdf[-1] <= 1
    assert cdf[500] == pytest.approx(rnd.integrate(pdf[:501], K[:501]), abs=.001)


def test_closed_form_moments_and_tails():
    v = rnd.distribution(SL, 98., n=4000, high=6, left=-.05)
    m = v['moments']
    a = math.exp(.04)
    assert m['mean'] == pytest.approx(100, abs=1e-6)
    assert m['variance'] == pytest.approx(10000 * (a - 1))
    assert m['sigma']**2 == pytest.approx(m['variance'])
    assert m['skew'] == pytest.approx((a + 2) * math.sqrt(a - 1))
    assert m['ex_kurt'] == pytest.approx(a**4 + 2*a**3 + 3*a**2 - 6)
    for key, x in [('p_left_10', .9), ('p_left', .95), ('p_right', 1.1)]:
        c = ndtr((math.log(x * .98) + .02) / .2)
        assert v['tails'][key] == pytest.approx(1-c if key == 'p_right' else c)
    assert len(v['K_grid']) == 4000 and v['K_grid'][0] == 25 and v['K_grid'][-1] == 600


def test_narrow_rnd_grid_reports_mass_without_changing_pdf_or_cdf():
    flat_iv = math.sqrt(SL["essvi"]["theta"] / SL["tau"])
    models = [SL, {**SL, "essvi": None, "observations": [{"strike": k, "iv": flat_iv} for k in (90, 100, 110)]}]
    expected_mass = ndtr((math.log(1.05) + .02) / .2) - ndtr((math.log(.95) + .02) / .2)
    for model in models:
        v = rnd.distribution(model, 100, low=.95, high=1.05)
        assert v["grid_mass"] == pytest.approx(expected_mass, abs=1e-6)
        assert rnd.integrate(v["rnd_pdf"], v["K_grid"]) == pytest.approx(1)
        if v["mode"] == "essvi":
            assert v["rnd_cdf"][-1] - v["rnd_cdf"][0] == pytest.approx(expected_mass)


def test_malz_flat_wings_and_guards():
    samples = [{'strike': k, 'iv': iv} for k, iv in [(85, .29), (95, .23), (100, .22), (110, .24)]]
    assert rnd.flat_spline(samples)([50, 130]) == pytest.approx([.29, .24])
    v = rnd.distribution({**SL, 'essvi': None, 'observations': samples}, 100.)
    assert v['mode'] == 'malz' and v['degraded_mode'] and min(v['rnd_pdf']) >= 0
    assert rnd.integrate(v['rnd_pdf'], v['K_grid']) == pytest.approx(1)
    assert min(np.diff(v['rnd_cdf'])) >= 0 and v['rnd_cdf'][-1] == pytest.approx(1)
    for overrides in [{'F': None}, {'tau': 0}, {'essvi': {}}, {'essvi': {'rho': 1, 'theta': 0, 'psi': 0}}]:
        assert rnd.distribution({**SL, **overrides}, 100.)['status'] == 'unavailable'


def test_strict_unchanged_no_counterfeit_nbbo():
    ch, _ = make_chain(NOW, [EXP])
    ch.meta['price'] = (ch.bid + ch.ask) / 2
    ch.bid[:] = ch.ask[:] = 0
    assert vs.calibrate(ch, 700, NOW, vs.Ctx())['status'] == 'insufficient_sample'
    r = vs.calibrate_replay(ch, 700, NOW, vs.Ctx())
    sl = r['slices'][0]
    assert r['degraded_mode'] and sl['degraded_reason'] == 'no_nbbo_quotes'
    assert sl['quotes'] == [] and sl['forward']['q_htb'] is None and len(sl['observations']) >= 5
    assert sl['liquidity']['status'] == 'unavailable'
    ch.meta.clear(); ch.iv[:] = np.nan
    assert vs.calibrate_replay(ch, 700, NOW, vs.Ctx())['status'] == 'insufficient_sample'


def test_day_timeout_and_no_spx_mapping(settings, monkeypatch):
    from app.services import vol_surface_service as module
    monkeypatch.setattr(module, 'DAILY_TIMEOUT', .02)
    days = [(NOW.date() - timedelta(days=i)).isoformat() for i in range(9, 0, -1)]
    bars = [{'time': (571 + i)*60, 'open': 100, 'high': 101, 'low': 99, 'close': 100} for i in range(150)]
    mm = SimpleNamespace(ctx=object(), state=SimpleNamespace(status='connected'))
    klines = SimpleNamespace(days=lambda t: days, bars=lambda t, day: bars)
    v = VolSurfaceService(settings, None, klines, None, mm, None, now_fn=lambda: NOW)
    release = threading.Event()
    calls = []
    def stall(t, day):
        calls.append(t)
        release.wait(3)
        return []
    monkeypatch.setattr(v, '_daily_opend', stall)
    try:
        for t in ['SPY', 'SPX']:
            v.load_daily(t)
            cone = v.cone_view(t)
            assert cone['days'] == 9 and cone['sample_status'] == 'insufficient_sample'
            assert cone['windows']['5d']['samples'] == 4 and cone['windows']['10d']['yz'] is None
        assert calls == ['SPY'] and v.stats['errors'] == 1
    finally:
        release.set()
        v.stop()


async def test_rewind_api_and_rnd_push(settings):
    app = create_app(settings, start_sources=False, replay_closed=False, scanner_loop=False, analytics_loop=False, replay_flow=False)
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0, log_level='warning'))
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            await task
        await asyncio.sleep(.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    v = app.state.vol
    ch, _ = make_chain(NOW, [EXP])
    rows = []
    for hour in (10, 11):
        for j, k in enumerate(ch.strike):
            if 675 <= k <= 725 and bool(ch.is_call[j]) == (k >= 700):
                rows.append({'aggregate_id': f'{hour}:{j}', 'ticker': 'SPY', 'occurred_at': NOW.replace(hour=hour, minute=4).isoformat(),
                             'right': 'C' if k >= 700 else 'P', 'strike': k, 'contracts': 10, 'avg_fill_usd': float((ch.bid[j]+ch.ask[j])/2),
                             'underlying_price_usd': 700, 'expiration': EXP.isoformat()})
    v.replay = SimpleNamespace(_flow_rows=lambda *args: rows, _snap_files=lambda *args: [])
    try:
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}', timeout=10) as c:
            async def query(kind, at, **extra):
                params = {'ticker':'SPY', 'day': '2026-12-10', 'at': at, **extra}
                for _ in range(100):
                    response = await c.get('/api/vol/'+kind, params=params)
                    assert response.status_code == 200, response.text
                    d = response.json()
                    if d['status'] not in ('rebuilding', 'warming'):
                        return d
                    await asyncio.sleep(.02)
                pytest.fail('回放未就绪')
            assert (await query('surface', '09:35'))['status'] == 'unavailable'
            assert len((await query('micro', '12:00'))['points']) == 2
            early = await query('micro', '10:30')
            assert len(early['points']) == 1 and early['points'][0]['time'] < wall(NOW)
            assert early['points'][0]['front']['flex'] is not None
            assert early['points'][0]['front']['richness_put'] is None and early['degraded_mode']
            surf = await query('surface', '10:30')
            assert surf['at'][11:16] == '10:04' and not surf['live']
            assert (await query('cone', '10:30'))['asof'] < '2026-12-10'
            dist = await query('rnd', '10:30', dte=8, n=512, left=-.05)
            assert dist['degraded_mode'] and dist['at'] == surf['at'] and len(dist['K_grid']) == 512
            assert (await query('rnd', '10:30', dte=30))['status'] == 'unavailable'
            assert (await c.get('/api/vol/rnd?ticker=SPY&n=20')).status_code == 422
            assert (await c.get('/api/vol/micro?ticker=SPY&day=2026-12-10&at=24:00')).status_code == 400
            async with connect(f'ws://127.0.0.1:{port}/ws') as ws:
                await ws.send(json.dumps({'op': 'subscribe', 'topics': [f'rnd:SPY:{EXP}']}))
                assert json.loads(await ws.recv())['type'] == 'subscribed'
                v.now_fn = lambda: NOW
                v.submit('SPY', ch, 700, NOW, 'test')
                await asyncio.to_thread(v.tick)
                item = json.loads(await asyncio.wait_for(ws.recv(), 5))['items'][0]
                assert item['type'] == 'rnd' and len(item['distribution']['rnd_pdf']) == 1000
                health = (await c.get('/api/health')).json()
                assert health['rnd']['ready']['SPY'] and health['nightwatch_units']['used'] == 0
    finally:
        server.should_exit = True
        await task


def test_sparse_replay_can_supply_malz_but_not_a_fake_surface():
    c, _ = make_chain(NOW, [EXP], strikes=[690, 695, 700, 705])
    c.bid[:] = c.ask[:] = 0
    r = vs.calibrate_replay(c, 700., NOW, vs.Ctx())
    assert not r['slices']
    d = rnd.distribution(r['skipped'][0], 700.)
    assert d['mode'] == 'malz' and d['model_forward'] and d['degraded_mode']


def test_replay_prefers_otm_mids_to_mixed_deep_wing_iv():
    c, _ = make_chain(NOW, [EXP], strikes=np.arange(670., 731., 5.))
    mids = (c.bid + c.ask)/2
    c.meta['mid'] = np.where(c.strike < 680, np.nan, mids)
    c.bid[:] = c.ask[:] = 0
    c.iv[c.strike < 680] = 1.5
    sl = vs.calibrate_replay(c, 700., NOW, vs.Ctx())['slices'][0]
    assert sl['method'] == ['mid'] and min(x['strike'] for x in sl['observations']) >= 680


def test_preview_while_building_does_not_leak_to_earlier_cursor(settings):
    from app.services.vol_replay import VolReplay
    from app.db.sqlite_store import SqliteStore
    import sqlite3
    import time
    day = NOW.date().isoformat()
    chain, _ = make_chain(NOW, [EXP])
    con = sqlite3.connect(settings.sqlite_path)
    con.execute('CREATE TABLE flow_live(session_date TEXT, ticker TEXT, occurred_at TEXT, payload TEXT)')
    for j, k in enumerate(chain.strike):
        if 675 <= k <= 725 and bool(chain.is_call[j]) == (k >= 700):
            row = {'aggregate_id': str(j), 'ticker':'SPY', 'occurred_at': NOW.isoformat(), 'right':'C' if k >= 700 else 'P',
                   'strike': k, 'contracts': 1, 'avg_fill_usd': float((chain.bid[j]+chain.ask[j])/2),
                   'expiration': EXP.isoformat(), 'underlying_price_usd':700}
            con.execute('INSERT INTO flow_live VALUES (?,?,?,?)', (day, 'SPY', NOW.isoformat(), json.dumps(row)))
    con.commit()
    con.close()
    gate = threading.Event()
    db = SqliteStore(settings.sqlite_path)
    def wait(*args):
        gate.wait(5)
        yield from db.iter_query(*args)
    rp = SimpleNamespace(db=SimpleNamespace(query=db.query, iter_query=wait), _snap_files=lambda *args: [])
    v = VolSurfaceService(settings, None, SimpleNamespace(bars=lambda *args: []), rp, None, None, now_fn=lambda: NOW)
    try:
        for _ in range(100):
            end = v.surface_view('SPY', NOW)
            if end['status'] == 'ok':
                break
            time.sleep(.02)
        assert end['pending_surface'] and end['degraded_mode']
        assert v.surface_view('SPY', NOW - timedelta(minutes=1))['status'] == 'rebuilding'
        assert not v._hist
        gate.set()
        next(iter(v.history.jobs.values()))[1].result(5)
        assert not v.surface_view('SPY', NOW)['pending_surface']
        assert v.surface_view('SPY', NOW - timedelta(minutes=1))['status'] == 'unavailable'
    finally:
        gate.set()
        v.stop()
