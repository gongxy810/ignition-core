"""夜航社（Dealer GEX）补充源：总纲「一.1」——只在 Moomoo 无法提供时使用。

硬性守卫：任何期权链 / 合约列表 / 期权报价 / Greeks 路径一律拒绝（抛 ForbiddenEndpoint，不发请求）。
按美东交易日分桶，SQLite 原子预扣跨重启生效。Heatmap 独占 80%，其他桶合计不超过 20%。
请求只在 asyncio 里 await httpx，不占事件循环。

官方 REST 契约（12-11 加固）：
- GET /discover 免费：启动调用 1 次，记录 quota.monthly_remaining 与 darkpool / dealer_gex_live 可用性（不轮询 darkpool）。
- ETag：同一 (path, params) 缓存 ETag + 响应体，下次带 If-None-Match；304 复用缓存，不计 units（预扣退回）。
- 并发：全局在途 ≤ 3（账户上限 in_flight_max=5）；/flow 前缀 ≤ 1。
- 按 error.code 分支：202 materializing → retry_after_seconds 有限重试；429 → Retry-After 退避，QUOTA_EXHAUSTED 当日熔断；
  503 READ_MODEL_UNAVAILABLE → 最多 3 次重试；503 SERVICE_DISABLED / 404 NOT_FOUND → 降级（该路径 30 分钟内不再请求）。
  202 / 304 / 错误响应不计费（legacy-HANDOFF：304、202 和错误响应不计费）。
"""
from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
from contextlib import closing
import re
import time
from datetime import datetime

import httpx

from app.config import Settings
from app.engine.vol_surface import day_minutes
from app.sources.router import SourceState
from app.timeutil import ET

FORBIDDEN = re.compile(r"(option[-_]?chain|/chains?(/|$|\?)|/contracts?(/|$|\?)|option[-_]?quotes?|/greeks?(/|$|\?)|/expirations?)", re.I)


log = logging.getLogger(__name__)

MAX_IN_FLIGHT = 3
MAX_FLOW_IN_FLIGHT = 1
MAX_202_RETRIES = 4
MAX_429_RETRIES = 2
MAX_503_RETRIES = 3
DEGRADE_S = 1800.0


class ForbiddenEndpoint(PermissionError):
    pass


class BudgetExhausted(RuntimeError):
    pass


class EndpointDegraded(RuntimeError):
    """503 SERVICE_DISABLED / 404 NOT_FOUND：降级，冷却期内不再请求该路径。"""


def _err_code(r: httpx.Response) -> str:
    try:
        return str(((r.json() or {}).get("error") or {}).get("code") or "")
    except ValueError:
        return ""


def _retry_after(r: httpx.Response, default: float) -> float:
    try:
        v = ((r.json() or {}).get("error") or {}).get("retry_after_seconds")
        if v is not None:
            return max(0.2, min(30.0, float(v)))
    except ValueError:
        pass
    try:
        return max(0.2, min(60.0, float(r.headers.get("Retry-After", default))))
    except ValueError:
        return default


class NightwatchClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, sleep=None, now_fn=None):
        self.s = settings
        self.now = now_fn or (lambda: datetime.now(ET))
        self.ledger = settings.data_root / 'cache' / 'rest_quota.sqlite'
        self._quota_lock = asyncio.Lock()
        enabled = settings.NIGHTWATCH_ENABLED and bool(settings.DEALER_GEX_API_KEY)
        # 常驻 REST 只有 dealer-gex（DealerGexService / 扫描器调度）；其他路径仅显式调用
        self.state = SourceState("nightwatch", enabled, "standby" if enabled else "disabled",
                                 "REST 未调度" if enabled else "未启用或缺少 API Key")
        self._client = httpx.AsyncClient(base_url=settings.DEALER_GEX_API_URL, timeout=10.0, transport=transport,
                                         headers={"Authorization": f"Bearer {settings.DEALER_GEX_API_KEY}"})
        self._sleep = sleep or asyncio.sleep
        self._day = None
        self.units_used = 0
        self.units_by_bucket: dict[str, int] = {}
        self._sem: asyncio.Semaphore | None = None
        self._flow_sem: asyncio.Semaphore | None = None
        self._etag: dict[tuple, tuple[str, dict]] = {}
        self.not_modified = 0
        self.halted_day: str | None = None      # QUOTA_EXHAUSTED 熔断日
        self.degraded: dict[str, tuple[float, str]] = {}
        self.discover_info: dict | None = None
        self.last_codes: dict[str, str] = {}

    @staticmethod
    def check_path(path: str) -> None:
        if FORBIDDEN.search(path) or re.search(r"/stocks/bars(?:/|$)", path, re.I):
            raise ForbiddenEndpoint(f"禁止经夜航社请求期权链/合约/Greeks: {path}（改走 Moomoo OpenD）")

    def cap(self, bucket: str) -> int:
        total = self.s.NIGHTWATCH_DAILY_UNITS
        if bucket == 'heatmap':
            return min(total * 4 // 5, self.s.HEATMAP_MAX_UNITS_DAY)
        if bucket == 'dealer_gex':
            return min(total // 5, self.s.DEALER_GEX_MAX_UNITS_DAY, self.s.SCANNER_GEX_DAILY_QUOTA)
        return min(total // 5, self.s.NIGHTWATCH_MAX_UNITS)

    def _today(self) -> str:
        return self.now().astimezone(ET).date().isoformat()

    def _window(self, path: str) -> bool:
        n = self.now().astimezone(ET)
        minute = n.hour * 60 + n.minute
        start = 565 if '/heatmap/' in path else 510 if '/dealer-gex/' in path else 570
        return start <= minute < 570 + day_minutes(n.date(), 390) and day_minutes(n.date(), 390) > 0

    def _account(self, day, bucket, delta):
        self.ledger.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(self.ledger, timeout=2)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS daily(day TEXT,bucket TEXT,units INTEGER,PRIMARY KEY(day,bucket))')
            db.execute('BEGIN IMMEDIATE')
            counts = dict(db.execute('SELECT bucket,units FROM daily WHERE day=?', (day,)))
            total = self.s.NIGHTWATCH_DAILY_UNITS
            used = counts.get(bucket, 0)
            others = sum(counts.values()) - counts.get('heatmap', 0)
            if delta > 0 and (used + delta > self.cap(bucket) or sum(counts.values()) + delta > total
                              or (bucket != 'heatmap' and others + delta > total // 5)):
                raise BudgetExhausted(f'{bucket} 已达到分桶或合计上限')
            if delta:
                counts[bucket] = max(0, used + delta)
                db.execute('INSERT OR REPLACE INTO daily VALUES(?,?,?)', (day, bucket, counts[bucket]))
            return counts

    async def _charge(self, day, units, bucket):
        async with self._quota_lock:
            counts = await asyncio.to_thread(self._account, day, bucket, units)
            if day == self._today():
                self._day, self.units_by_bucket, self.units_used = day, counts, sum(counts.values())

    async def restore(self):
        if self.ledger.exists():
            await self._charge(self._today(), 0, 'default')

    def _headers(self, key):
        # 冷启动无服务端验证器；空 opaque-tag 不会像 * 一样使首次 GET 丢失正文。
        return {'If-None-Match': self._etag.get(key, ('""', None))[0]}

    def _sems(self) -> tuple[asyncio.Semaphore, asyncio.Semaphore]:
        if self._sem is None:  # 在事件循环里懒建
            self._sem, self._flow_sem = asyncio.Semaphore(MAX_IN_FLIGHT), asyncio.Semaphore(MAX_FLOW_IN_FLIGHT)
        return self._sem, self._flow_sem

    async def _send(self, path: str, params: dict | None, headers: dict) -> httpx.Response:
        sem, fsem = self._sems()
        if path.startswith("/flow"):
            async with fsem, sem:
                return await self._request(path, params, headers)
        async with sem:
            return await self._request(path, params, headers)

    async def _request(self, path, params, headers):
        if path != '/discover' and (not self._window(path) or self.halted_day == self._today()):
            raise BudgetExhausted('非请求时段或已熔断')
        return await self._client.get(path, params=params, headers=headers)

    async def discover(self) -> dict | None:
        """GET /discover（免费）：月度余量 + 关键能力可用性。失败只记日志。"""
        if not self.state.enabled:
            return None
        try:
            if not self._window('/discover'):
                return None
            key = ('/discover', ())
            r = await self._send('/discover', None, self._headers(key))
            if r.status_code == 304:
                return self.discover_info
            r.raise_for_status()
            if r.headers.get('etag'):
                self._etag[key] = (r.headers['etag'], r.json())
            d = (r.json() or {}).get("data") or {}
        except Exception as e:  # noqa: BLE001
            log.warning("夜航社 discover 失败: %s", e)
            return None
        caps = {x.get("command"): x for x in d.get("capabilities_detail") or [] if isinstance(x, dict)}
        q = d.get("quota") or {}
        info = {"monthly_remaining": q.get("monthly_remaining"), "monthly_limit": q.get("monthly_limit"),
                "monthly_reset_at": q.get("monthly_reset_at"), "in_flight_max": q.get("in_flight_max"),
                "rpm_limit": q.get("rpm_limit"),
                "darkpool": {k: bool(v.get("available")) for k, v in caps.items() if str(k).startswith("darkpool.")},
                "dealer_gex_live": bool((caps.get("derived.dealer_gex_live") or {}).get("available")),
                "at": time.time()}
        self.discover_info = info
        log.info("夜航社 discover：monthly_remaining=%s/%s · dealer_gex_live=%s · darkpool=%s（不轮询）",
                 info["monthly_remaining"], info["monthly_limit"], info["dealer_gex_live"], info["darkpool"])
        return info

    async def get(self, path: str, params: dict | None = None, *, units: int = 1, bucket: str = "default") -> dict:
        self.check_path(path)
        if not self.state.enabled:
            raise RuntimeError("夜航社未启用")
        if self.halted_day == self._today():
            raise BudgetExhausted("夜航社月度配额耗尽（QUOTA_EXHAUSTED），今日已熔断")
        dg = self.degraded.get(path)
        if dg and time.monotonic() < dg[0]:
            raise EndpointDegraded(f"{path} 已降级（{dg[1]}），冷却中")
        if not isinstance(units, int) or units < 1:
            raise ValueError('计费单位必须为正整数')
        if '/heatmap/' in path:
            if 'history' in path and not self.s.HEATMAP_HISTORY_ENABLED:
                raise ForbiddenEndpoint('历史 Heatmap 分页默认禁用')
            bucket, units = 'heatmap', 1 if path.endswith('/snapshot') else 10
        elif bucket == 'heatmap':
            raise ForbiddenEndpoint('非 Heatmap 路径不得借用专用额度')
        if not self._window(path):
            raise BudgetExhausted('非请求时段')
        day = self._today()
        await self._charge(day, units, bucket)
        self.state.status = "connected"
        key = (path, tuple(sorted((params or {}).items())))
        n202 = n429 = n503 = 0
        while True:
            hdr = self._headers(key)
            try:
                r = await self._send(path, params, hdr)
            except (BudgetExhausted, httpx.ConnectError, httpx.ConnectTimeout):
                await self._charge(day, -units, bucket)
                raise
            code = _err_code(r) if r.status_code >= 300 or r.status_code == 202 else ""
            self.last_codes[path] = f"{r.status_code}{' ' + code if code else ''}"
            if r.status_code == 304:
                await self._charge(day, -units, bucket)
                self.not_modified += 1
                if key not in self._etag:
                    raise RuntimeError('304 缺本地缓存')
                return self._etag[key][1]
            if r.status_code == 202:
                if n202 >= MAX_202_RETRIES:
                    await self._charge(day, -units, bucket)
                    raise RuntimeError(f"{path} 仍在生成（202 materializing）")
                n202 += 1
                await self._sleep(_retry_after(r, 1.0 * n202))
                continue
            if r.status_code == 429:
                if code == "QUOTA_EXHAUSTED":
                    await self._charge(day, -units, bucket)
                    self.halted_day = self._today()
                    self.state.detail = "QUOTA_EXHAUSTED：今日停止轮询"
                    log.error("夜航社 QUOTA_EXHAUSTED：今日熔断所有 REST 轮询")
                    raise BudgetExhausted("QUOTA_EXHAUSTED")
                if n429 >= MAX_429_RETRIES:
                    await self._charge(day, -units, bucket)
                    raise RuntimeError(f"{path} 429 {code or 'RATE_LIMITED'}")
                n429 += 1
                await self._sleep(_retry_after(r, 2.0 * n429) + random.uniform(0, 0.3))
                continue
            if r.status_code == 503 and code == "READ_MODEL_UNAVAILABLE":
                if n503 >= MAX_503_RETRIES:
                    await self._charge(day, -units, bucket)
                    raise RuntimeError(f"{path} 503 READ_MODEL_UNAVAILABLE（已重试 {n503} 次）")
                n503 += 1
                await self._sleep(_retry_after(r, 2.0 ** n503))
                continue
            if (r.status_code == 503 and code == "SERVICE_DISABLED") or r.status_code == 404:
                await self._charge(day, -units, bucket)
                why = f"{r.status_code} {code or 'NOT_FOUND'}"
                self.degraded[path] = (time.monotonic() + DEGRADE_S, why)
                log.warning("夜航社 %s 降级：%s（%d 分钟内不再请求）", path, why, DEGRADE_S // 60)
                raise EndpointDegraded(f"{path} {why}")
            if r.status_code >= 400:
                await self._charge(day, -units, bucket)
                r.raise_for_status()
            body = r.json()
            if r.headers.get("etag"):
                self._etag[key] = (r.headers["etag"], body)
            return body

    async def aclose(self) -> None:
        await self._client.aclose()
