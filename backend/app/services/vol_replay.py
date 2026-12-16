"""波动率页专用的本地回放索引。一天只重建一次；拖动只切前缀，不改变全局回放或实时簿。"""
from __future__ import annotations

import heapq
import json
import logging
import math
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import numpy as np

from app.engine import realized as rv
from app.engine import vol_surface as vs
from app.engine.exposures import Chain
from app.engine.greeks import iv_to_fraction
from app.engine.orderflow import print_from_nightwatch
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
MICRO_VER = 2
STEP = 300
MAX_PRINTS = 1200  # 高成交量日每五分钟保留最近 N 笔，避免把百万行 JSON 同时载入内存


def load_snapshot(path):
    """仅供曲面回放。历史文件可能没有 bid/ask、量、OI 或 Greeks 列。"""
    import pyarrow.parquet as pq
    tab = pq.ParquetFile(path).read()
    if not tab.num_rows:
        return None
    def col(*names):
        for name in names:
            if name in tab.column_names:
                return np.asarray(tab[name].to_pylist(), float)
        return np.full(tab.num_rows, np.nan)
    at = datetime.fromtimestamp(float(np.nanmax(col('snapshot_at'))), ET)
    src = tab['source'][0].as_py() if 'source' in tab.column_names else ''
    spot = col('underlying')
    spot = spot[np.isfinite(spot) & (spot > 0)]
    z = np.zeros(tab.num_rows)
    iv = iv_to_fraction(col('iv'), src) if src in ('moomoo', 'nightwatch') else np.full_like(z, np.nan)
    sizes = [col(k) for k in ('bid_vol', 'ask_vol')]
    ch = Chain(col('strike'), np.array([x == 'C' for x in tab['right'].to_pylist()]),
               [date.fromisoformat(str(x)[:10]) for x in tab['expiration'].to_pylist()], iv, z, z,
               col('bid'), col('ask'), meta={'source': src, 'price': col('last_price', 'last', 'price'), 'mid': col('mid', 'mid_price')},
               bid_sz=sizes[0] if np.isfinite(sizes[0]).any() else None, ask_sz=sizes[1] if np.isfinite(sizes[1]).any() else None)
    return ch, float(spot[-1]) if len(spot) else None, at


def trade_chain(prints, spot: float) -> Chain:
    """逐笔附带的 NBBO 只能提供当笔的中价，不能拼成同步盘口。"""
    latest = {(p.expiry, p.strike, p.is_call): p for p in prints}
    expiries = sorted({p.expiry for p in latest.values()})
    # 只拟合有足够行权价的期限；限制同帧远端稀疏期限的优化工作量。
    strikes = defaultdict(set)
    for expiry, k, _ in latest:
        strikes[expiry].add(k)
    eligible = [e for e in expiries if len(strikes[e]) >= vs.MIN_POINTS]
    if not eligible:
        eligible = [e for e in expiries if len(strikes[e]) >= 3]
    selected = set(eligible[:4])
    for target in (30, 60, 90, 135):
        if eligible:
            day = prints[-1].ts.astimezone(ET).date() + timedelta(days=target)
            selected.add(min(eligible, key=lambda e: abs((e - day).days)))
    rows = [p for p in latest.values() if p.expiry in selected and abs(p.strike / spot - 1) <= 0.5]
    def midpoint(p):
        if p.bid and p.ask and 0 < p.bid <= p.ask and p.ask - p.bid <= vs.REL_SPREAD_MAX * (p.ask + p.bid) / 2:
            return (p.ask + p.bid) / 2
        return np.nan
    z = np.zeros(len(rows))
    return Chain(np.array([p.strike for p in rows]), np.array([p.is_call for p in rows], bool), [p.expiry for p in rows],
                 np.asarray([p.iv for p in rows], float), z, z, z, z,
                 meta={'price': [p.price for p in rows], 'mid': [midpoint(p) for p in rows], 'source': 'prints'})


def trade_batches(rp, ticker, day, stop, preview=False):
    """按真实时间而非写入顺序分桶。SQLite 先选行号再读取有限数量的 payload。"""
    start = datetime.fromisoformat(day + 'T09:30').replace(tzinfo=ET)
    base = int(start.timestamp())
    groups = defaultdict(list)
    db = getattr(rp, 'db', None)
    if preview:
        if db is None:
            return
        # 先沿 (session_date, ticker, rowid) 逆序读尾部，不等整日百万行索引。
        sql = ("SELECT payload FROM flow_live WHERE session_date=? AND ticker=? "
               "AND CAST(strftime('%s', occurred_at) AS INTEGER) BETWEEN ? AND ? ORDER BY rowid DESC LIMIT ?")
        batch = []
        for row in db.query(sql, (day, ticker, base, base + 390 * 60 - 1, MAX_PRINTS)):
            try:
                batch.append(json.loads(row['payload']))
            except (TypeError, ValueError):
                continue
        yield batch
        return
    if db is not None:
        sql = "SELECT rowid AS id, occurred_at FROM flow_live WHERE session_date=? AND ticker=?"
        for row in db.iter_query(sql, (day, ticker)):
            if stop.is_set():
                return
            try:
                ts = datetime.fromisoformat(row['occurred_at']).timestamp() - base
            except (ValueError, TypeError):
                continue
            if 0 <= ts < 390 * 60:
                group = groups[int(ts // STEP)]
                if len(group) < MAX_PRINTS:
                    heapq.heappush(group, (ts, row['id']))
                else:
                    heapq.heappushpop(group, (ts, row['id']))
    if groups:
        for group in groups.values():
            if stop.is_set():
                return
            rows = []
            for i in range(0, len(group), 500):
                ids = [x[1] for x in group[i:i + 500]]
                sql = 'SELECT payload FROM flow_live WHERE rowid IN (' + ','.join('?' for _ in ids) + ')'
                for r in db.query(sql, ids):
                    try:
                        rows.append(json.loads(r['payload']))
                    except (TypeError, ValueError):
                        continue
            yield rows
    elif hasattr(rp, '_flow_rows'):
        # 无 SQLite 成交的历史日还可能有 lake flow_events。
        for r in rp._flow_rows(ticker, day):
            if stop.is_set():
                return
            try:
                ts = datetime.fromisoformat(r['occurred_at']).timestamp() - base
            except (ValueError, TypeError, KeyError):
                continue
            if 0 <= ts < 390 * 60:
                groups[int(ts // STEP)].append(r)
        for group in groups.values():
            yield group[-MAX_PRINTS:]


class VolReplay:
    def __init__(self, service):
        self.svc = service
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='vol-replay')
        self.daily_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vol-replay-daily')
        self.lock = threading.Lock()
        self.jobs = {}
        self.partial = {}

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.daily_pool.shutdown(wait=True, cancel_futures=True)

    def get(self, t, at, kind):
        day = at.date().isoformat()
        # 盘中游标只能看到前一完整日的日线，不能使用收盘后才知道的当日高低价。
        end = day if at.hour >= 16 else (at.date() - timedelta(days=1)).isoformat()
        key = (kind, t, end if kind == 'daily' else day)
        with self.lock:
            now = time.monotonic()
            job = self.jobs.get(key)
            refresh = job and job[1].done() and now - job[0] > 600 and (
                job[1].exception() is not None or day >= self.svc.now_fn().astimezone(ET).date().isoformat())
            if not job or refresh:
                if len(self.jobs) >= 12:
                    victim = next((k for k, (_, f) in self.jobs.items() if f.done()), None)
                    if victim is None:
                        return None, '回放任务繁忙，正在排队'
                    del self.jobs[victim]
                    self.partial.pop(victim, None)
                self.partial.pop(key, None)
                fn = self._daily if kind == 'daily' else self._build
                pool = self.daily_pool if kind == 'daily' else self.pool
                job = self.jobs[key] = (now, pool.submit(fn, t, key[-1]))
        if not job[1].done():
            part = self.partial.get(key)
            if part and part['frames'][0][0] <= at:
                return part, None
            if now - job[0] > (15 if kind == 'daily' else 120):
                return None, '读取超时，后台仍在尝试'
            return None, None
        try:
            return job[1].result(), None
        except Exception as exc:  # noqa: BLE001
            log.warning('波动率回放 %s 失败: %s', key, exc)
            return None, '本地历史数据读取失败'

    def _daily(self, t, end):
        svc = self.svc
        d = svc._daily.get(t)
        if not d or d['asof'] < end:
            d = svc.daily_data(t, date.fromisoformat(end), local_only=True)
        rows = [r for r in d['rows'] if r['day'] <= end]
        return {**d, 'rows': rows, 'asof': rows[-1]['day'] if rows else end, 'cone': rv.cone(rows)}

    def _build(self, t, day):
        rp = self.svc.replay
        if getattr(rp, 'db', None) is not None and not rp._snap_files(t, day):
            try:
                part = self._timeline(t, day, preview=True)
                if part['frames']:
                    self.partial[('timeline', t, day)] = {**part, 'pending_surface': True}
            except Exception as exc:  # noqa: BLE001
                log.warning('尾帧预览不可用，转整日重建: %s', exc)
        return self._timeline(t, day)

    def _timeline(self, t, day, preview=False):
        svc, rp = self.svc, self.svc.replay
        bars = rv.rth_bars(svc.klines.bars(t, day))
        def spot_at(at):
            return next((b['close'] for b in reversed(bars) if b['time'] <= wall(at) and b['close'] > 0), None)
        frames, points, prints = {}, {}, defaultdict(list)
        saved = svc._load(svc.dir / f'last_{t}.json')
        if saved and saved.get('day') == day and saved.get('status') == 'ok':
            dt = datetime.fromisoformat(saved['at']).astimezone(ET)
            if dt.date().isoformat() == day and svc.in_session(t, dt):
                frames[dt] = saved
        mc = svc._load(svc._micro_path(day, t)) or {}
        if mc.get('day') == day and mc.get('ver') == MICRO_VER:
            points = {p['time']: p for p in mc['points']}
        live_labels = set(points) if mc.get('step') == 'live' else set()
        sources = []
        for f in rp._snap_files(t, day):
            if svc._stop.is_set():
                break
            try:
                got = load_snapshot(f)
                if got:
                    ch, spot, at = got
                    if at.date().isoformat() == day and svc.in_session(t, at):
                        sources.append((at, ch, spot or spot_at(at)))
            except Exception as exc:  # noqa: BLE001
                svc._fail('读取历史链', exc)
        base = datetime.fromisoformat(day + 'T09:30').replace(tzinfo=ET)
        try:
            for batch in trade_batches(rp, t, day, svc._stop, preview):
                for row in batch:
                    p = print_from_nightwatch(row)
                    if not p or p.ticker != t or p.stock_leg or p.multi_leg or not p.ts.tzinfo:
                        continue
                    delta = (p.ts - base).total_seconds()
                    if 0 <= delta < 390 * 60 and p.expiry >= base.date() and p.strike > 0 and p.price > 0 and p.size > 0:
                        prints[int(delta // STEP)].append(p)
        except Exception as exc:  # noqa: BLE001
            svc._fail('历史成交', exc)
            if not sources and not frames:
                raise
        for rows in prints.values():
            rows.sort(key=lambda p: p.ts)
            at = rows[-1].ts.astimezone(ET)
            spot = next((p.spot for p in reversed(rows) if p.spot and p.spot > 0 and math.isfinite(p.spot)), None) or spot_at(at)
            if spot and svc.in_session(t, at):
                sources.append((at, trade_chain(rows, spot), spot))
        guard = vs.TailGuard()
        strict_buckets = set()
        sparse = {}
        for at, ch, spot in sorted(sources, key=lambda x: x[0]):
            if svc._stop.is_set():
                break
            bucket = int((at - base).total_seconds() // STEP)
            trade = ch.meta.get('source') == 'prints'
            if not spot or not len(ch) or (trade and bucket in strict_buckets):
                continue
            try:
                cur = svc._calibrate(t, ch, spot, at, '历史成交' if trade else '历史链快照', False, guard)
                view = cur['view']
                if view['status'] != 'ok':
                    if any(len(sl.get('observations') or []) >= 3 for sl in view['skipped']):
                        sparse[at] = view
                    continue
                if not view['degraded_mode']:
                    strict_buckets.add(bucket)
                frames[at] = view
                recent = [(p.ts.timestamp(), p.expiry.isoformat(), {'strike': p.strike, 'is_call': p.is_call,
                           'size': p.size, 'price': p.price, 'spot': p.spot}) for b in (bucket - 1, bucket)
                          for p in prints.get(b, ()) if 0 <= (at - p.ts).total_seconds() < vs.TXN_WINDOW_S]
                label = ((wall(at) + 59 + int(bool(at.microsecond))) // 60) * 60
                factors = svc.factors(t, cur['res'], view, recent)
                if label not in live_labels:
                    points[label] = {'time': label, 'degraded_mode': view['degraded_mode'], **factors}
            except Exception as exc:  # noqa: BLE001
                svc._fail('回放切片', exc)
        seq = [points[k] for k in sorted(points)]
        if preview:
            # 尾帧并没有完整早盘历史，不把临时样本纳入季节性或冒充锁定值。
            for view in frames.values():
                if (view.get('clock') or {}).get('late'):
                    view['atm_0dte'] = {'mode': None, 'value': None}
            return {'frames': sorted(frames.items()), 'sparse': [], 'points': seq, 'bars': bars}
        if seq:
            svc._hist[(day, t)] = svc._bucketize(seq)
        # 之前的样本只能用于季节性，不填充当天缺失时段。
        paths = sorted((svc.dir / 'micro').glob(f'*/{t}.json'), reverse=True)
        for path in [p for p in paths if p.parent.name < day][:45]:
            key = (path.parent.name, t)
            if key not in svc._hist:
                old = svc._load(path) or {}
                if old.get('points'):
                    svc._hist[key] = svc._bucketize(old['points'])
        return {'frames': sorted(frames.items()), 'sparse': sorted(sparse.items()), 'points': seq, 'bars': bars}
