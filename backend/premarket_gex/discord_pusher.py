"""Discord Webhook 推送：消息 1 总览、消息 2 Top 9 / Risk 开关 / 雷达、消息 3 附件（md + txt）。
URL 来自 .env 的 DISCORD_PREMARKET_WEBHOOK_URL；URL 本身绝不写进日志或返回值。"""
from __future__ import annotations

import logging
from pathlib import Path

import httpx

log = logging.getLogger(__name__)
MAX_LEN = 2000


def push(url: str, m1: str, m2: str, files: list[Path], *, client: httpx.Client | None = None, timeout: float = 15.0) -> dict:
    if not url:
        return {"sent": False, "reason": "未配置 DISCORD_PREMARKET_WEBHOOK_URL"}
    for m in (m1, m2):
        if len(m) > MAX_LEN:
            return {"sent": False, "reason": f"消息超过 {MAX_LEN} 字"}
    own = client is None
    cl = client or httpx.Client(timeout=timeout)
    status = []
    try:
        for m in (m1, m2):
            r = cl.post(url, json={"content": m, "allowed_mentions": {"parse": []}})
            status.append(r.status_code)
            r.raise_for_status()
        parts = {f"files[{i}]": (p.name, p.read_bytes(), "text/plain") for i, p in enumerate(files)}
        r = cl.post(url, data={"payload_json": '{"content": "📎 报告与 TV 配置"}'}, files=parts)
        status.append(r.status_code)
        r.raise_for_status()
        return {"sent": True, "status": status}
    except httpx.HTTPError as e:
        log.warning("Discord 推送失败（第 %d 条）：%s", len(status), type(e).__name__)
        return {"sent": False, "status": status, "reason": type(e).__name__}
    finally:
        if own:
            cl.close()
