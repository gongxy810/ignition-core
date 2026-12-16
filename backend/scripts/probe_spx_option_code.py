"""实测 OpenD 中 SPX 期权链的底层代码格式（只读 OpenD，0 夜航社 units，不碰 data/、不影响运行中的 8765）。

用法（在 backend 目录）：  .venv\\Scripts\\python.exe scripts\\probe_spx_option_code.py
逐个尝试 MOOMOO_OPTION_CODE_MAP 里 SPX 的候选（默认 US..SPX | US.SPX | US..SPXW），打印到期日数量与首个到期日的链条数。
把能用的代码排到 .env 的 MOOMOO_OPTION_CODE_MAP 最前面即可（后端运行时也会自动探测并记住第一个成功者）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from app.config import get_settings  # noqa: E402


def main() -> int:
    s = get_settings()
    import moomoo as ft  # OpenD SDK
    ctx = ft.OpenQuoteContext(host=s.OPEND_HOST, port=s.OPEND_PORT)
    ok = None
    try:
        for code in s.option_code_candidates("SPX"):
            ret, exp = ctx.get_option_expiration_date(code)
            if ret != ft.RET_OK or not len(exp):
                print(f"✗ {code}: {exp}")
                continue
            first = str(exp["strike_time"].iloc[0])
            ret, ch = ctx.get_option_chain(code, start=first, end=first)
            n = len(ch) if ret == ft.RET_OK else ch
            print(f"✓ {code}: {len(exp)} 个到期日，首个 {first} 链 {n} 条，样例 {list(ch['code'][:3]) if ret == ft.RET_OK else ''}")
            ok = ok or code
    finally:
        ctx.close()
    print(f"结论：{ok or '候选均不可用'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
