"""仅处理复用 WS 推送的当日双边行情。没有合约发现、REST、供应商 Greeks 或虚构的挂单量。"""
from __future__ import annotations

from collections import defaultdict
from threading import Lock
from datetime import datetime
import math
import re
import time

import numpy as np

from app.engine.exposures import Chain
from app.timeutil import ET

CONTRACT = re.compile(r'(SPXW|SPY|QQQ)(\d{6})([CP])(\d{8})')
PLAN = [('SPX', 'SPXW', 25, 5), ('SPY', 'SPY', 12, 1), ('QQQ', 'QQQ', 12, 1)]


class OptionQuoteFallback:
    def __init__(self, service):
        self.service = service
        self.inbox = {}
        self._guard = Lock()
        self.book = defaultdict(dict)
        self.primary = {}
        self.last = {}
        self.day = None
        self.used = 0

    def targets(self):
        svc = self.service
        now = svc.now_fn().astimezone(ET)
        groups = []
        for t, root, count, step in PLAN:
            if t not in svc.tickers or not svc.in_session(t, now):
                continue
            spot = self.spot(t)
            if not spot:
                continue
            ts, base = self.primary.get(t, (-1e9, None))
            covered = set()
            if base is not None and time.monotonic() - ts <= (12 if t in svc.watched() else 300):
                covered = self._covered(base, now.date())
            symbols = []
            groups.append(symbols)
            for i in sorted(range(-count, count), key=abs):
                k = (round(spot / step) + i) * step
                if k > 0:
                    symbols.extend(f'{root}{now:%y%m%d}{side}{k*1000:08d}' for side in 'CP'
                                   if (k, side == 'C') not in covered)
        # Interleave call/put pairs so a reduced budget still covers all roots.
        return [s for i in range(0, max(map(len, groups), default=0), 2)
                for group in groups for s in group[i:i+2]][:200]

    def spot(self, t):
        try:
            v = float((self.service.hub.latest(f'quote:{t}') or {}).get('quote', {}).get('last_price') or 0)
            return v if math.isfinite(v) and v > 0 else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _covered(base, day):
        return {(float(k), bool(c)) for k, c, d, b, a in zip(
            base.strike, base.is_call, base.expiry, base.bid, base.ask)
            if d == day and 0 < b <= a and a - b <= .4 * (a + b)}

    def offer(self, rows):
        # Quotes are snapshots. Keep one per contract between chain polls.
        received = time.monotonic()
        with self._guard:
            for row in rows:
                symbol = row.get("contract_symbol")
                if not isinstance(symbol, str):
                    continue
                stamp = row.get("quoted_at") or row.get("as_of")
                try:
                    at = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
                    if at and at.tzinfo is None:
                        continue
                except (ValueError, AttributeError):
                    continue
                prev = self.inbox.get(symbol)
                if prev and at and prev[2] and at < prev[2]:
                    continue
                if prev or len(self.inbox) < 1024:
                    self.inbox[symbol] = (received, row, at)

    def merge(self, frames):
        svc = self.service
        now, mono = svc.now_fn().astimezone(ET), time.monotonic()
        if self.day != now.date():
            self.day = now.date()
            self.book.clear(); self.primary.clear(); self.last.clear()
        for t, (ch, _, at, source) in frames.items():
            if source == 'moomoo' and at.astimezone(ET).date() == self.day:
                self.primary[t] = (mono, ch)
        with self._guard:
            pending, self.inbox = self.inbox, {}
        expiry = now.strftime('%y%m%d')
        for received, row, quoted in pending.values():
            m = CONTRACT.fullmatch(str(row.get('contract_symbol') or '').removeprefix('O:'))
            if not m or m[2] != expiry:
                continue
            t = 'SPX' if m[1] == 'SPXW' else m[1]
            key = int(m[4]) / 1000, m[3] == 'C'
            try:
                bid, ask = float(row['bid_usd']), float(row['ask_usd'])
                age = (now - quoted).total_seconds() if quoted else 0
                if not -2 <= age <= 30:
                    continue
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            # Preserve source freshness across merges, even for delayed packets.
            fresh_at = min(received, mono - max(age, 0))
            if key in self.book[t] and self.book[t][key][0] > fresh_at:
                continue
            if 0 < bid <= ask < math.inf:
                self.book[t][key] = (fresh_at, bid, ask, received)
            else:
                self.book[t].pop(key, None)
        for t, book in self.book.items():
            if t not in svc.tickers or not svc.in_session(t, now):
                continue
            if t in frames and frames[t][3] != 'moomoo':
                continue
            if t not in frames and mono - self.last.get(t, -1e9) < 3:
                continue
            quotes = {k: v for k, v in book.items() if mono - v[0] <= 30}
            self.book[t] = quotes
            if not quotes or (t not in frames and max(v[3] for v in quotes.values()) <= self.last.get(t, -1e9)):
                continue
            spot = self.spot(t)
            if not spot:
                continue
            ts, base = self.primary.get(t, (-1e9, None))
            if base is not None and mono - ts > (12 if t in svc.watched() else 300):
                base = None
            if base is not None:
                valid = self._covered(base, self.day)
                quotes = {key: val for key, val in quotes.items() if key not in valid}
                if not quotes:
                    continue
            count = len(quotes)
            z = np.full(count, np.nan)
            # 只保留报价列；不让这些合约进入 OI / 动态头寸链。
            ws = Chain(np.array([k for k, _ in quotes]), np.array([c for _, c in quotes]), [self.day]*count, z.copy(), z.copy(), z,
                       np.array([v[1] for v in quotes.values()]), np.array([v[2] for v in quotes.values()]))
            if base is not None:
                keep = np.array([d != self.day or (float(k), bool(c)) not in quotes for d, k, c in zip(base.expiry,base.strike,base.is_call)], bool)
                old = base.take(keep)
                for key in ('strike','is_call','iv','oi','volume','bid','ask'):
                    setattr(ws, key, np.concatenate([getattr(old,key), getattr(ws,key)]))
                for key in ('bid_sz','ask_sz'):
                    if getattr(old,key) is not None:
                        setattr(ws, key, np.concatenate([getattr(old,key), z]))
                ws.expiry = old.expiry + ws.expiry
            self.last[t] = mono
            self.used += count
            frames[t] = (ws, spot, now, ('OpenD + ' if base is not None else '') + 'WS option-quotes · 本地反解 IV')
