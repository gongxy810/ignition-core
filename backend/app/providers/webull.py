"""Webull Provider：经本地代理（或兼容网关）访问 Webull OpenAPI 行情。

Webull 官方 OpenAPI 需 App Key / Secret 做请求签名，并依赖其官方 SDK；这里不在进程内实现签名，
而是对接 WEBULL_API_URL 指向的本地代理（由代理负责签名 / 会话），约定以下最小 JSON 接口：

  GET {url}/health                         → {"ok": true}
  GET {url}/quote?symbol=SPY               → {"last_price", "bid", "ask", "volume", "prev_close_price"}
  GET {url}/bars?symbol=SPY&interval=1m&limit=30
                                           → [{"time": K 线起点，epoch 秒/毫秒 或 ISO, "open","high","low","close","volume"}]
  GET {url}/bars?symbol=SPY&interval=1m&limit=1000&start=<epoch 秒>&end=<epoch 秒>&extended=true
                                           → 同上，指定区间（含盘前盘后），K 线补齐用
  GET {url}/option-chain?symbol=SPY        → {"spot": 600.1, "rows": [{"type": "CALL"|"PUT", "strike", "expiry": "YYYY-MM-DD",
                                              "iv"（小数或百分数，≤ 5 视为小数）, "oi", "volume", "bid", "ask", "delta"}]}

请求头：x-app-key: WEBULL_APP_KEY；Authorization: Bearer WEBULL_TOKEN（有则带）。全部带超时；不合约定 → ProviderError。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import httpx

from app.providers.base import ProviderError, mask, num
from app.timeutil import ET


def _dt(v) -> datetime | None:
    x = num(v)
    if x is not None:
        return datetime.fromtimestamp(x / 1000 if x > 1e11 else x, ET)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d.astimezone(ET) if d.tzinfo else d.replace(tzinfo=ET)


class WebullProvider:
    name, label = "webull", "Webull"

    def __init__(self, settings, *, transport: httpx.BaseTransport | None = None):
        self.s = settings
        self._transport = transport
        self._client: httpx.Client | None = None

    def config(self) -> dict:
        return {"api_url": self.s.WEBULL_API_URL, "app_key": mask(self.s.WEBULL_APP_KEY), "token": mask(self.s.WEBULL_TOKEN)}

    def apply_config(self, cfg: dict) -> bool:
        before = (self.s.WEBULL_API_URL, self.s.WEBULL_APP_KEY, self.s.WEBULL_TOKEN)
        if "api_url" in cfg:
            self.s.WEBULL_API_URL = str(cfg.get("api_url") or "").strip().rstrip("/")
        # 密钥：空串 / 打码回显值 = 不改
        for k, attr in (("app_key", "WEBULL_APP_KEY"), ("token", "WEBULL_TOKEN")):
            v = cfg.get(k)
            if isinstance(v, str) and v and "•" not in v:
                setattr(self.s, attr, v.strip())
        changed = (self.s.WEBULL_API_URL, self.s.WEBULL_APP_KEY, self.s.WEBULL_TOKEN) != before
        if changed:
            self.close()
        return changed

    def http(self) -> httpx.Client:
        if not self.s.WEBULL_API_URL:
            raise ProviderError("未配置 WEBULL_API_URL")
        if self._client is None:
            h = {}
            if self.s.WEBULL_APP_KEY:
                h["x-app-key"] = self.s.WEBULL_APP_KEY
            if self.s.WEBULL_TOKEN:
                h["Authorization"] = f"Bearer {self.s.WEBULL_TOKEN}"
            self._client = httpx.Client(base_url=self.s.WEBULL_API_URL, headers=h,
                                        timeout=self.s.PROVIDER_TIMEOUT_S, transport=self._transport)
        return self._client

    def close(self) -> None:
        c, self._client = self._client, None
        if c is not None:
            c.close()

    def _get(self, path: str, **params):
        try:
            r = self.http().get(path, params=params)
        except httpx.HTTPError as e:
            raise ProviderError(f"Webull {path}: {e.__class__.__name__}") from e
        if r.status_code != 200:
            raise ProviderError(f"Webull {path}: HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError(f"Webull {path}: 非 JSON") from e

    def probe_sync(self) -> dict:
        try:
            res = self._get("/health")
        except ProviderError as e:
            return {"ok": False, "detail": str(e)}
        ok = isinstance(res, dict) and bool(res.get("ok"))
        return {"ok": ok, "detail": f"Webull 代理 {self.s.WEBULL_API_URL} " + ("就绪" if ok else "未就绪（/health ok≠true）")}

    def has_chain(self, ticker: str) -> bool:
        return True

    def quote(self, ticker: str) -> dict | None:
        r = self._get("/quote", symbol=ticker.upper())
        if not isinstance(r, dict) or num(r.get("last_price")) is None:
            return None
        return {k: num(r.get(k)) for k in ("last_price", "bid", "ask", "volume", "prev_close_price")}

    def history_bars(self, ticker: str, day: str) -> list[dict]:
        d0 = datetime.fromisoformat(day).replace(tzinfo=ET)
        rows = self.bars(ticker, "1m", 1000, start=int(d0.replace(hour=4).timestamp()),
                         end=int(d0.replace(hour=20).timestamp()), extended="true")
        return [r for r in rows if r["dt"].date().isoformat() == day]

    def bars(self, ticker: str, ktype: str = "1m", limit: int = 30, **extra) -> list[dict]:
        res = self._get("/bars", symbol=ticker.upper(), interval=ktype, limit=limit, **extra)
        step = timedelta(minutes=1 if ktype == "1m" else 5)
        out = []
        for b in res if isinstance(res, list) else []:
            dt = _dt(b.get("time"))
            if dt is not None:
                out.append({"dt": dt + step, **{k: num(b.get(k)) for k in ("open", "high", "low", "close", "volume")}})
        return out[-limit:]

    def option_chain(self, ticker: str) -> tuple[float | None, list[dict]]:
        res = self._get("/option-chain", symbol=ticker.upper())
        if not isinstance(res, dict):
            raise ProviderError("Webull 期权链格式不合约定")
        now = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
        rows = []
        for i, r in enumerate(res.get("rows") or []):
            typ = str(r.get("type", "")).upper()
            k, exp = num(r.get("strike")), str(r.get("expiry") or "")[:10]
            if typ not in ("CALL", "PUT") or k is None or len(exp) != 10:
                continue
            iv = num(r.get("iv"))
            rows.append({"code": f"WEBULL.{ticker.upper()}.{exp}.{typ[0]}{k:g}", "option_type": typ,
                         "option_strike_price": k, "strike_time": exp,
                         "option_implied_volatility": None if iv is None else (iv * 100 if iv <= 5 else iv),
                         "option_open_interest": num(r.get("oi")), "volume": num(r.get("volume")),
                         "bid_price": num(r.get("bid")), "ask_price": num(r.get("ask")),
                         "last_price": num(r.get("last_price", r.get("last"))),
                         "option_delta": num(r.get("delta")), "update_time": now})
        return num(res.get("spot")), rows
