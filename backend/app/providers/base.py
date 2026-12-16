"""行情 / 期权链数据源统一接口（Moomoo / IBKR / Webull）。

铁律：夜航社**不是** Provider。flow WS / index-price / dealer-gex 仍走夜航社，期权链 / 合约报价 / Greeks
只能来自本包里的 Provider（Moomoo / IBKR / Webull），切换时绝不调用夜航社任何期权链 / Greeks 路径。

所有同步方法（quote / bars / option_chain / probe_sync）只在 asyncio.to_thread 里调用，带请求超时，
不在事件循环或 /api 请求线程里做网络 I/O。

期权链行统一成 Moomoo get_market_snapshot 的列名，交给 chain_service.chain_from_snapshot_rows：
  code, option_type ('CALL'|'PUT'), option_strike_price, strike_time ('YYYY-MM-DD'),
  option_implied_volatility（百分数，如 18.5）, option_open_interest, volume, bid_price, ask_price,
  option_delta（可 None）, update_time
K 线行：{dt: ET aware datetime（K 线结束时刻，与 OpenD time_key 同口径）, open, high, low, close, volume}
"""
from __future__ import annotations

import math
from typing import Any, Protocol

KTYPES = ("1m", "5m")


class ProviderError(RuntimeError):
    """数据源不可用 / 返回不合规。调用方据此降级为 unavailable，不编造数据。"""


def num(v: Any) -> float | None:
    """宽松解析数值：'18.5%' / 'C612.3' / '1,234' → float；空 / 非数 → None。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        t = str(v).strip().replace(",", "").rstrip("%")
        while t and t[0].isalpha():  # IBKR 前缀：C=上一收盘、H=停牌
            t = t[1:]
        try:
            f = float(t)
        except ValueError:
            return None
    return f if math.isfinite(f) else None


def mask(v: str) -> str:
    """密钥只回显尾 4 位。"""
    return "" if not v else ("•" * 4 + v[-4:] if len(v) > 4 else "•" * len(v))


class MarketDataProvider(Protocol):
    name: str
    label: str

    def config(self) -> dict: ...                     # 当前配置（密钥打码）
    def apply_config(self, cfg: dict) -> bool: ...    # 更新内存配置；返回是否有变化
    def probe_sync(self) -> dict: ...                 # {ok, detail}
    def has_chain(self, ticker: str) -> bool: ...
    def quote(self, ticker: str) -> dict | None: ...  # {last_price, bid, ask, volume, prev_close_price}
    def bars(self, ticker: str, ktype: str = "1m", limit: int = 30) -> list[dict]: ...
    def history_bars(self, ticker: str, day: str) -> list[dict]: ...  # 某交易日 1m（含盘前盘后），行格式同 bars
    def option_chain(self, ticker: str) -> tuple[float | None, list[dict]]: ...
