"""配置：docs/specs/data-lake-windows.md §1（数据根目录 + 哨兵）、§8.5（业务代码不自动建目录）。

所有相对路径一律相对项目根（backend/ 的上一级）解析，与进程当前目录无关。
多标的完全由 TICKERS 配置驱动；某标的在 OpenD 没有代码（MOOMOO_CODE_MAP 写 "-"）时，
它在 OpenD 能力上为 unavailable，前端按 /api/tickers 的状态置灰，不报错。
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from typing import Annotated

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SENTINEL_NAME = ".quant_volume_sentinel"


class DataRootError(RuntimeError):
    """数据根目录不合格（缺目录 / 缺哨兵）。启动即退出，绝不自动建目录。"""


def _csv(v):
    if isinstance(v, str):
        return [x.strip().upper() for x in v.split(",") if x.strip()]
    return [str(x).upper() for x in v]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(PROJECT_ROOT / ".env"), env_file_encoding="utf-8", extra="ignore")

    # ---- 数据层 ----
    DATA_ROOT: Path = Path("data")
    SQLITE_PATH: Path = Path("data/db/ignition.db")
    CHART_PRICES_PATH: Path = Path("data/klines/chart-prices.sqlite")
    LAKE_DIR: Path = Path("data/lake")
    RAW_DIR: Path = Path("data/archive/raw")
    LOG_DIR: Path = Path("logs")            # 后端滚动日志（python -m app 才写）

    # ---- 标的 ----
    TICKERS: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["SPX", "SPY", "QQQ"])
    MOOMOO_CODE_MAP: str = "SPX:-"
    # 期权链底层代码（与现价代码解耦）：SPX 现价走夜航社 index-price，期权链走 OpenD。
    # 值为「|」分隔的候选，运行时按顺序探测（get_option_expiration_date 成功者胜出并缓存）。
    MOOMOO_OPTION_CODE_MAP: str = "SPX:US..SPX|US.SPX|US..SPXW"

    # ---- Moomoo OpenD（首选数据源）----
    MOOMOO_ENABLED: bool = True
    OPEND_HOST: str = "127.0.0.1"
    OPEND_PORT: int = 11111
    OPEND_PROBE_TIMEOUT_S: float = 1.0

    # ---- 启动预热：只优先这些核心标的（逐笔簿 / 回放先算），其余首次请求时按需加载 ----
    WARM_TICKERS: Annotated[list[str], NoDecode] = ["SPX", "SPY", "QQQ"]

    # ---- K 线补齐（services/kline_backfill.py）：用当前激活的券商 Provider 拉历史 1m，0 夜航社 units ----
    KLINE_BACKFILL_DAYS: int = 5              # 主图标的检查最近几个交易日（扫描池固定 2 个）
    KLINE_BACKFILL_COOLDOWN_S: float = 300.0  # 同一标的同一天两次请求的最小间隔

    # SPX：本地逐笔/lake → Yahoo 公共图表。旧的收费补齐开关不再生效。
    SPX_YAHOO_ENABLED: bool = True
    SPX_YAHOO_COOLDOWN_S: float = 600.0
    NDX_ENABLED: bool = False

    # ---- 行情 / 期权链数据源（可运行时切换：POST /api/provider/switch）----
    # 夜航社不在候选里：flow / index-price / dealer-gex 仍走夜航社，期权链 / Greeks 严禁走夜航社
    MARKET_DATA_PROVIDER: str = "moomoo"  # moomoo | ibkr | webull
    PROVIDER_TIMEOUT_S: float = 5.0       # 单次请求超时（IBKR / Webull）
    PROVIDER_POLL_S: float = 5.0          # 非 Moomoo 源的现价 / 1m K 线轮询间隔（Moomoo 走推送）
    IBKR_API_URL: str = ""                # Client Portal Gateway，例 https://127.0.0.1:5000/v1/api；空 = 用 HOST/PORT 拼
    IBKR_HOST: str = "127.0.0.1"
    IBKR_PORT: int = 5000
    IBKR_CLIENT_ID: int = 1
    IBKR_VERIFY_SSL: bool = False         # CP Gateway 默认自签证书
    WEBULL_API_URL: str = ""              # Webull OpenAPI 本地代理地址，例 http://127.0.0.1:8899
    WEBULL_APP_KEY: str = ""
    WEBULL_TOKEN: str = ""

    # ---- 夜航社（仅补充：dealer GEX / flow / SPX 现金指数；严禁轮询期权链）----
    NIGHTWATCH_ENABLED: bool = True
    DEALER_GEX_API_URL: str = "https://YOUR_DEALER_GEX_API_HOST/v1"  # placeholder: set your vendor URL in .env
    DEALER_GEX_API_KEY: str = ""
    NIGHTWATCH_MAX_UNITS: int = 1
    NIGHTWATCH_DAILY_UNITS: int = Field(default=4000, ge=0)
    HEATMAP_MAX_UNITS_DAY: int = Field(default=3200, ge=0)
    HEATMAP_ENABLED: bool = False  # 新增付费调度需显式开启
    HEATMAP_HISTORY_ENABLED: bool = False
    HEATMAP_CORE_TICKERS: str = "SPX,SPY,QQQ"
    HEATMAP_WATCHLIST_TICKERS: str = "AAPL,MSFT,NVDA,AMZN,META,GOOGL,TSLA,MU,AMD,NFLX,IWM,IBIT,TLT"
    HEATMAP_CORE_INTERVAL_S: float = Field(default=300, ge=60)
    HEATMAP_WATCH_INTERVAL_S: float = Field(default=900, ge=60)
    HEATMAP_FOCUS_INTERVAL_S: float = Field(default=300, ge=60)
    HEATMAP_WATCH_FULL: bool = False
    STREAM_OPTION_QUOTES_ENABLED: bool = True
    DEALER_GEX_TICKERS: str = "SPX"
    DEALER_GEX_INTERVAL_S: float = 300.0
    DEALER_GEX_MAX_UNITS_DAY: int = 800
    SCANNER_PAID_GEX: bool = False
    SCANNER_TICKERS: str = "SPX,SPY,QQQ,NVDA,TSLA,META,GOOGL,AAPL,MSFT,AMZN,MU,AMD,NFLX,IWM,IBIT,TLT"
    SCANNER_GEX_INTERVAL_SEC: float = 900.0
    SCANNER_GEX_DAILY_QUOTA: int = 800
    SCANNER_CHAIN_TTL_SEC: float = 600.0   # 扫描池 Moomoo 5–14 DTE 链快照缓存（0 夜航社 units）
    # 盘前 GEX 扫描（premarket_gex）：交易日 09:12 自动跑；Discord 推送默认关，须显式打开
    PREMARKET_ENABLED: bool = True
    PREMARKET_DISCORD_ENABLED: bool = False
    DISCORD_PREMARKET_WEBHOOK_URL: str = Field(default="", repr=False)
    SCANNER_REFRESH_SEC: float = 120.0     # 卡片重算间隔（本地计算 + Moomoo 快照，0 夜航社 units）

    # ---- 采集健康（p1-feed-health：μ 默认值）----
    FEED_MU_FLOW: float = 0.02
    FEED_MU_INDEX: float = 0.05

    # ---- 计算（module1-implementation B 节：r、q 为配置项，界面显示）----
    RATE_R: float = 0.04
    DIV_YIELD_MAP: str = "SPX:0.013,SPY:0.012,QQQ:0.006"
    CHAIN_INTERVAL_S: float = 300.0     # MooMoo 链快照间隔（0 夜航社额度）
    CHAIN_MAX_EXPIRIES: int = 4         # 每标的取最近几个到期日
    EXPOSURE_REFRESH_S: float = 5.0     # 规格 1.1 §4：全链敞口每 5 秒重算（后台线程，0 units）
    # ---- 规格 1.2 结构点位（services/structure_service.py；全部本机计算 + OpenD，0 夜航社 units）----
    STRUCTURE_REFRESH_S: float = 60.0       # 规格 1.2 §4：动态点位每 1 分钟更新（后台线程）
    STRUCTURE_POOL: str = "SPY,QQQ,IWM,AAPL,MSFT,NVDA,TLT"  # Blind Spots 关联资产池 U
    STRUCTURE_POOL_INTERVAL_S: float = 900.0  # 关联资产链 / 5m K 线刷新间隔（OpenD）
    STRUCTURE_RETURN_DAYS: int = 20         # β / ρ / κ 的滚动窗口（交易日）
    STRUCTURE_MIN_RETURN_DAYS: int = 5      # 共同样本少于此天数的关联资产不参与
    STRUCTURE_KAPPA_DEFAULT: float = 1.2    # κ 回退值（ATM IV 样本未满 20 日时）
    STRUCTURE_LEVEL_WEIGHTS: str = ""       # ω_level 覆盖，例 "CW:1.5,PW:1.5"；规格未给数值，默认全部 1
    # ---- 规格 1.3 时空热力图（services/heatmap_service.py；全部本机计算，0 夜航社 units）----
    FLOW_PANEL_PUSH_S: float = 0.4          # 对冲流面板采样点推送间隔
    UOA_TICK_MS: int = 50                   # 规格 2.2 §4：50 ms 聚类窗口关闭后推送
    UOA_LATE_MS: int = 250                  # 上游行乱序余量（窗口关闭前多等）
    UOA_MIN_PREMIUM: float = 25_000.0       # 异动台展示门槛（单簇权利金）；低于门槛只计数
    TAPE_PUSH_MS: int = 100                 # 规格 2.1 §4：逐笔面板微批推送间隔
    TAPE_PUSH_MAX: int = 500                # 单个微批最多推送笔数
    # ---- 规格 3.1 / 3.2 实时曲面（services/vol_surface_service.py；合约与报价只走 OpenD，0 夜航社 units）----
    VOL_QUOTE_S: float = 3.0                # 近端合约快照间隔（曲面随之每 2–5 秒重算一次）
    VOL_FULL_EVERY: int = 4                 # 每几轮拉一次全部到期日
    VOL_SESSION_MAP: str = "SPX:405,XSP:405,NDX:405,RUT:405,VIX:405"  # 单日交易分钟数；未列出的按 390
    VOL_EUROPEAN: str = "SPX,XSP,NDX,RUT,VIX"  # 欧式行权；其余按美式做去美式化
    RATE_CURVE: str = ""                    # r(T)：「日历日:利率」逗号分隔，例 "30:0.037,90:0.036"；空 = 平坦 RATE_R
    DIVIDENDS: str = ""                     # 离散分红：「标的:除息日:金额[:S]」，S = 特别股息
    OCC_CASH_DIV_USD: float = Field(default=12.50, ge=0)  # 项目调整阈值，美元/标准合约，不是股价比例
    OCC_SPECIAL_DIV_USD: float | None = Field(default=12.50, ge=0)  # None 不自动调整特别股息
    VOL_EVENTS: str = ""                    # 事件：「标的或*:公布日:BMO|DMH|AMC[:名称]」
    HEATMAP_STEP_MAP: str = "SPX:5,SPY:1,QQQ:1"  # 价格轴步长；未列出的标的取现价附近行权价间距的众数
    HEATMAP_SIGMAS: float = 3.0             # 价格轴半宽 = n × 日内隐含标准差
    HEATMAP_KEEP_DAYS: int = 3              # 分钟状态快照保留天数（峰值基准另存 40 日）
    ORDERFLOW_PUBLISH_S: float = 0.4    # 订单流快照及主图末端增量推送间隔
    CHAIN_TERM_TARGETS_D: str = "30,60,90"  # module3-5 §1.6：额外拉取紧邻 30/60/90 天两侧的到期日（只占 OpenD 配额）
    EVENT_DATES: str = ""               # module3-5 §2/§5.3：事件日（YYYY-MM-DD，逗号分隔；AMC 财报填次一交易日）
    QUARANTINE_CONSERVATIVE: bool = False  # 规格 5.0：开盘隔离到 09:45
    # 分时段基线冷启动：规格满 20 日（噪音带 14 日）；本系统默认 ≥ 2 日即运行（TOD Z / CHEX P80 / 噪音带统一门槛，下限 2），
    # 设 20 = 回到严格规格口径。历史不足 20 日时，
    # 5.1 / 5.3 / 5.4 用「临时基线」评估，触发记录带 provisional_baseline 标记；满 20 日自动恢复规格口径
    TOD_MIN_SAMPLES: int = 2
    FLOW_ARCHIVE_ENABLED: bool = True       # 收盘后把 flow_live 旧日导出 parquet 并删库（services/flow_archive.py）
    FLOW_LIVE_KEEP_DAYS: int = Field(default=3, ge=1)  # flow_live 保留最近几个交易日（含当日）
    # 阈值（默认 = 规格口径；.env 可临时放宽用于盘中观察，配合 scripts/backtest_module5_daily.py 逐步校准）
    SIG51_CANCEL_Z_MIN: float = 2.0     # 5.1 盘口（OTM 流动性）Z 下限，规格 2.0
    SIG53_CHEX_PCT: float = 80.0        # 5.3 CHEX$,15m 的 ToD 历史分位门槛，规格 P80
    SWEEP_PROXY: bool = True            # 5.4 鲸鱼扫单：没有逐笔 sweep_fills 输入时，用 flow_live 的 has_sweep 行做本地代理（engine/sweep_proxy.py）
    SIGNAL_EVAL_S: float = 1.0          # 规格 5.1：每 1 秒扫描

    # ---- API ----
    API_HOST: str = "127.0.0.1"
    API_PORT: int = 8765
    WS_PUSH_INTERVAL_MS: int = 350

    # ---- SQLite（data-lake-windows §3）----
    SQLITE_CHECKPOINT_INTERVAL_S: float = 105.0  # 原文 90–120 s
    SQLITE_WRITE_BATCH_MAX: int = 500
    SQLITE_WRITE_BATCH_WINDOW_MS: float = 20.0

    @field_validator("TICKERS", "WARM_TICKERS", mode="before")
    @classmethod
    def _parse_tickers(cls, v):
        return _csv(v)

    # ---------- 派生 ----------
    def abs_path(self, p: Path) -> Path:
        return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()

    @property
    def data_root(self) -> Path:
        return self.abs_path(self.DATA_ROOT)

    @property
    def sqlite_path(self) -> Path:
        return self.abs_path(self.SQLITE_PATH)

    @property
    def chart_prices_path(self) -> Path:
        return self.abs_path(self.CHART_PRICES_PATH)

    @property
    def lake_dir(self) -> Path:
        return self.abs_path(self.LAKE_DIR)

    @property
    def raw_dir(self) -> Path:
        return self.abs_path(self.RAW_DIR)

    def quote_tickers(self) -> list[str]:
        return list(dict.fromkeys([*self.TICKERS, *self.scanner_tickers(), *self.heatmap_tiers()[1]]))

    def heatmap_tiers(self) -> tuple[list[str], list[str]]:
        def symbols(text):
            return list(dict.fromkeys(t for t in _csv(text) if t.isascii() and t.isalnum() and (t != 'NDX' or self.NDX_ENABLED)))
        core = symbols(self.HEATMAP_CORE_TICKERS)
        return core, [t for t in symbols(self.HEATMAP_WATCHLIST_TICKERS) if t not in core]

    def scanner_tickers(self) -> list[str]:
        return [t for t in _csv(self.SCANNER_TICKERS) if t != "NDX" or self.NDX_ENABLED]

    def dealer_gex_tickers(self) -> list[str]:
        return [t for t in _csv(self.DEALER_GEX_TICKERS) if t != "NDX" or self.NDX_ENABLED]

    def event_dates(self):
        from datetime import date
        return sorted(date.fromisoformat(x.strip()) for x in self.EVENT_DATES.split(",") if x.strip())

    def term_targets(self) -> list[int]:
        return [int(x) for x in self.CHAIN_TERM_TARGETS_D.split(",") if x.strip()]

    def div_yield(self, ticker: str) -> float:
        for item in self.DIV_YIELD_MAP.split(","):
            if ":" in item:
                k, v = item.split(":", 1)
                if k.strip().upper() == ticker.upper():
                    return float(v)
        return 0.0

    def option_code_candidates(self, ticker: str) -> list[str]:
        """期权链底层代码候选。未单独配置 → 同现价代码（US.<T>）；现价代码为 None 且未配置 → []。"""
        if ticker.upper() == 'NDX':
            return ['US..NDX', 'US..NDXP'] if self.NDX_ENABLED else []
        for item in self.MOOMOO_OPTION_CODE_MAP.split(","):
            if ":" in item:
                k, v = item.split(":", 1)
                if k.strip().upper() == ticker.upper():
                    return [c.strip() for c in v.split("|") if c.strip() and c.strip() != "-"]
        c = self.moomoo_code(ticker)
        return [c] if c else []

    def warm_order(self, tickers) -> list[str]:
        """核心标的（WARM_TICKERS）排前面，其余保持原顺序。"""
        core = [t for t in self.WARM_TICKERS if t in tickers]
        return core + [t for t in tickers if t not in core]

    def has_option_chain(self, ticker: str) -> bool:
        return bool(self.option_code_candidates(ticker))

    def moomoo_code(self, ticker: str) -> str | None:
        """OpenD 代码；None = OpenD 不提供该标的。默认 US.<TICKER>。"""
        if ticker.upper() == 'NDX':
            return None
        mapping = {}
        for item in self.MOOMOO_CODE_MAP.split(","):
            if ":" in item:
                k, v = item.split(":", 1)
                mapping[k.strip().upper()] = v.strip()
        code = mapping.get(ticker.upper(), f"US.{ticker.upper()}")
        if code in ("", "-") or code.startswith("US.."):  # 指数代码一律不向 OpenD 请求
            return None
        return code


def check_data_root(s: Settings) -> None:
    """data-lake-windows §1 / §8.5：根目录、哨兵、数据库目录、lake 任一缺失即报错，不 mkdir。"""
    root = s.data_root
    problems = []
    if not root.is_dir():
        problems.append(f"数据根目录不存在: {root}")
    elif not (root / SENTINEL_NAME).is_file():
        problems.append(f"缺少哨兵文件: {root / SENTINEL_NAME}")
    if not s.sqlite_path.parent.is_dir():
        problems.append(f"数据库目录不存在: {s.sqlite_path.parent}")
    if not s.lake_dir.is_dir():
        problems.append(f"lake 目录不存在: {s.lake_dir}")
    if problems:
        raise DataRootError("；".join(problems))


@lru_cache
def get_settings() -> Settings:
    return Settings()
