# Ignition Core

[English](README.md) | [简体中文](README.zh-CN.md)

一套可自托管的、面向美股与指数（SPX、SPY、QQQ 等）的实时**期权结构与波动率工作站**。
它把实时 1 分钟 K 线、做市商敞口热力图（GEX / VEX / CHEX）、期权对冲流（HIRO 与 Market Tide）、
0DTE 波动率偏斜工作台和基于规则的信号雷达整合在一起，全部基于你自己的行情源在本地计算。

> **免责声明：** 仅供研究与学习，**不构成任何投资建议**，也不是买卖任何证券的推荐。详见[免责声明](#免责声明)。

## 概览与核心功能

| 模块 | 内容 |
|---|---|
| **实时 K 线** | 实时 1 分钟 K 线与多标的搜索，EMA / 成交量叠加，关键点位线（Call / Put Wall、Gamma Flip、预期波幅轨道），可选 ICT 风格叠加层。自动检测并回补 K 线缺口。 |
| **做市商敞口热力图** | 行权价 × 时间的 **GEX**、**VEX**（Vanna）、**CHEX**（Charm）热力图，基于期权链本地计算（Black-Scholes 希腊值、未平仓量、股票期权去美式化），可叠加供应商热力图。 |
| **对冲流** | **HIRO** 风格的累计对冲压力曲线与 **Market Tide**（净看涨 / 看跌权利金），另有异动期权台和逐笔成交带。推送断流会被检测并在图上标示。 |
| **0DTE 波动率工作台** | eSSVI 校准的隐含波动率曲面，以及五图工作台：**3D 曲面**、**Tilt**（Call / Put 偏斜，上下双轨并带历史分时段通道）、**Flux**（净流冲击脉冲，标注 Call Wall / Gamma Flip / Put Wall）、**0d Liq**（盘口深度与撤单潮检测）、**0d RND**（风险中性分布与概率徽章）。三种布局预设加原版四宫格，并带回放条。 |
| **模块 4.2 · 预期波幅与 Gamma-Theta** | 带偏度修正的 1σ 预期波幅轨道、Gamma-Theta 体制卡片与各期限表。 |
| **模块 5 · 信号脉冲雷达** | 基于规则的检测器：5.1 γ 挤压 / 气泡、5.2 HIRO 与墙位背离、5.3 Charm / 尾盘钉住、5.4 Vanna 压降与鲸鱼扫单代理。分时段稳健 Z 基线（含样本不足时的临时基线冷启动）、当日触发持久化与事件时间线。 |
| **离线工具** | 模块 5 的每日盘后**回测**、分钟级离线回放、SPX K 线缺口补齐，以及回放信号的安全预览与一键清理。 |

## 架构与技术栈

```
 Moomoo OpenD ─┐                     ┌─ FastAPI REST  (/api/*)
 IBKR / Webull ─┼─► providers ─► engines ─► services ─┤
 可选数据供应商 ┘  （行情、期权链）（GEX/VEX/CHEX、   └─ WebSocket (/ws，按主题推送)
                                      波动率曲面、RND、        │
                                      信号、基线）             ▼
                      本地 SQLite（WAL，单写线程）+ Parquet 湖     React + Vite + TypeScript
                                                                  （Vela 图表，SVG / canvas）
```

- **后端**——Python 3.11+、FastAPI / Uvicorn、SQLite（单写队列）、Parquet（PyArrow / pandas）、NumPy / SciPy。
  默认以 Moomoo OpenD 为行情与期权链来源；IBKR Client Portal 和 Webull 签名代理为可选数据源，运行时可切换。
  纯计算在 `backend/app/engine/`，编排在 `backend/app/services/`。
- **前端**——React 18、Vite、TypeScript（strict）、[Vela](https://velacharts.dev) 图表引擎、自绘 SVG / canvas 面板、Vitest + jsdom 测试。
  后端会在 `/` 提供构建后的 `frontend/dist`。

```
backend/   app/{engine,services,providers,sources,storage,feed}、scripts/、tests/
frontend/  src/{chart,panel,flow,vol,indicators}、src/__tests__/
scripts/   start.bat 使用的 Windows 辅助脚本
```

## 快速开始

### 环境依赖

- Python **3.11+** 与 Node.js **20+**（npm）
- 本地运行并已登录的 [Moomoo OpenD](https://www.moomoo.com/download/OpenAPI)，并具备美股 / 期权行情权限
  （实时数据需要；**运行测试不需要**）
- 主要开发平台是 Windows（`start.bat`）；macOS / Linux 可按下面的手动命令运行。

### 安装与运行

```bash
git clone https://github.com/<你的账号>/ignition-core.git
cd ignition-core

# 1. 配置（切勿提交 .env）
cp .env.example .env        # Windows：copy .env.example .env
#    编辑 .env：至少确认 OPEND_HOST / OPEND_PORT 与 TICKERS

# 2. 创建数据目录和必需的哨兵文件
mkdir -p data/db data/klines data/lake data/archive/raw
touch data/.quant_volume_sentinel     # Windows：type nul > data\.quant_volume_sentinel

# 3. 后端
cd backend
python -m venv .venv
source .venv/bin/activate             # Windows：.venv\Scripts\activate
python -m pip install -r requirements.txt

# 4. 前端（生产构建，由后端托管）
cd ../frontend
npm ci
npm run build

# 5. 启动
cd ../backend
python -m app                         # http://127.0.0.1:8765
```

Windows 用户完成第 1–4 步后可直接运行 `start.bat`。前端开发请用 `cd frontend && npm run dev`
（Vite 监听 `http://127.0.0.1:5173`，把 `/api` 与 `/ws` 代理到后端；可用 `IGNITION_BACKEND=host:port` 指向其他实例）。

用 Ctrl+C 或 `POST /api/admin/shutdown`（仅限本机）停止后端；两种方式都会排空写队列并对 SQLite 做 checkpoint。

### 运行测试

```bash
cd backend  && python -m pytest -x --tb=short -q
cd frontend && npx tsc --noEmit && npx vitest run && npm run build
```

测试使用临时目录与随机端口，不会读取你的 `.env`、不会调用任何付费 API，也不会碰 `data/`。

## 配置与数据源

所有配置都在 `.env` 中（见带完整英文注释的 [`.env.example`](.env.example)）。

| 数据源 | 是否必需 | 用途 |
|---|---|---|
| **Moomoo OpenD** | 实时数据必需（默认数据源） | 行情、1 分钟 K 线、期权链与希腊值 |
| **IBKR Client Portal Gateway** | 可选 | 备选行情 / 期权链来源（`MARKET_DATA_PROVIDER=ibkr`） |
| **Webull 签名代理** | 可选 | 备选数据源（`MARKET_DATA_PROVIDER=webull`） |
| **Dealer-GEX / 订单流供应商**（REST + WebSocket） | 可选，**默认关闭** | 供应商做市商 GEX、期权流与 SPX 指数价。需要你自己的订阅：设置 `NIGHTWATCH_ENABLED=true`、`DEALER_GEX_API_URL`、`DEALER_GEX_API_KEY`；每日 unit 预算会限制花费。 |
| **Yahoo Finance 图表接口** | 可选（`SPX_YAHOO_ENABLED`） | 尽力而为的 SPX 1 分钟缺口补齐 |

不启用可选供应商时，K 线、敞口引擎、波动率工作台、预期波幅和信号雷达仍可基于 OpenD 行情运行；
HIRO / Market Tide 对冲流面板与供应商热力图需要供应商数据。

### 离线回放与回测脚本

在 `backend/` 目录运行。除特别说明外，它们对本地数据都是只读的。

```bash
# 模块 5 每日盘后回测（触发点位、后续收益、MFE/MAE、误报）
python scripts/backtest_module5_daily.py --day 2026-12-15 --tickers SPX,SPY,QQQ --horizons 5,15,30 --out report.txt

# 5.1–5.4 分钟级离线回放（规格门控 vs 放宽门控）
python scripts/replay_module5_offline.py --day 2026-12-15 --tickers SPX,SPY,QQQ --out report.md

# 把回放信号预览到看板（带"[回放测试]"标记），之后一键清理
python scripts/replay_preview_to_board.py --day 2026-12-15            # 干跑
python scripts/replay_preview_to_board.py --day 2026-12-15 --write    # 写入预览行
python scripts/replay_preview_to_board.py --clean-preview             # 只删除预览行

# SPX 1 分钟缺口扫描 / 补齐，以及 OpenD 期权代码探测
python scripts/backfill_spx_klines.py            # 默认只扫描；加 --run 才插入缺失行
python scripts/probe_spx_option_code.py
```

## 路线图

适合社区认领的方向（欢迎先开 issue 说明）：

- [ ] **多券商 / 数据源适配**——Polygon、Databento、Tradier、Schwab、IBKR TWS API。
- [ ] **Demo 离线模式**——内置合成或开放数据样例，不依赖券商或供应商也能跑起整个 UI。
- [ ] **策略回测扩展**——参数扫描、滚动前推验证、交易成本模型、净值曲线。
- [ ] **更多指标**——更多期限的偏度修正预期波幅、离散度、期限结构诊断。
- [ ] **跨平台打包**——Docker 镜像、`docker compose`、Linux / macOS 启动脚本。
- [ ] **国际化**——英文界面文案（目前以中文为主）。
- [ ] **文档**——架构详解、公式参考、截图 / GIF。

## 参与贡献

欢迎提交 Pull Request。开发环境、测试命令、分支与 PR 规范，以及最需要帮助的方向
（新数据源适配器、指标模块、前端可视化），请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。
安全漏洞请通过仓库 Security 标签页私下报告。

## 许可证

[MIT](LICENSE) © 2026 gongxy810。部分文件使用其他许可证，见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 免责声明

本项目**仅供研究与学习**，不构成投资、财务、法律或税务建议，也不构成买卖任何证券或衍生品的要约或招揽。
期权及杠杆产品存在重大亏损风险。模型输出（敞口、信号、概率、回测）是基于假设和不完美数据的估计，
可能有误或延迟，历史表现不代表未来结果。你需自行对投资决策负责，并遵守所使用的各数据提供方的条款。
软件按"现状"提供，不附带任何形式的担保；作者不对使用本软件产生的任何损失承担责任。
