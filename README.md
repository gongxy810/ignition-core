# Ignition Core

[English](README.md) | [简体中文](README.zh-CN.md)

A self-hosted, real-time **options-structure and volatility workstation** for US equities and
indices (SPX, SPY, QQQ and more). It combines live 1-minute charts, dealer exposure heat-maps
(GEX / VEX / CHEX), options order-flow (HIRO and Market Tide), a 0DTE volatility-skew
workstation and a rule-based signal radar, all computed locally from your own market-data feed.

> **Disclaimer:** research and educational software only. It is **not** investment advice,
> and nothing here is a recommendation to buy or sell any security. See [Disclaimer](#disclaimer).

## Overview & key features

| Area | What you get |
|---|---|
| **Live chart** | Real-time 1-minute K-lines with multi-symbol search, EMA and volume overlays, key-level lines (Call/Put Wall, Gamma Flip, expected-move rails) and optional ICT-style overlays. K-line gaps are detected and back-filled automatically. |
| **Dealer exposure heat-maps** | Strike × time maps of dealer **GEX**, **VEX** (vanna) and **CHEX** (charm), computed locally from the option chain (Black-Scholes Greeks, open interest, de-Americanisation for equity options), with an optional vendor heat-map overlay. |
| **Hedging flow** | **HIRO**-style cumulative hedging-pressure curve and **Market Tide** (net call/put premium), plus a unusual-options-activity board and time-and-sales tape. Stream gaps are detected and visualised. |
| **0DTE volatility workstation** | eSSVI-calibrated implied-vol surface and a five-panel workbench: **3D Surface**, **Tilt** (call/put skew, dual-track with seasonal bands), **Flux** (net-flow impulses with Call Wall / Gamma Flip / Put Wall levels), **0d Liq** (order-book depth and cancel-wave detection) and **0d RND** (risk-neutral density with probability badges). Three layout presets plus the classic four-pane view, and a replay bar. |
| **Module 4.2 – Expected Move & Gamma-Theta** | 1σ expected-move rails with skew correction, a Gamma-Theta regime card and horizon table. |
| **Module 5 – Signal pulse radar** | Rule-based detectors: 5.1 gamma squeeze / air pocket, 5.2 HIRO-vs-wall divergence, 5.3 charm / EOD pin, 5.4 vanna compression and whale-sweep proxy. Time-of-day robust-Z baselines with a provisional cold-start mode, persistent same-day trigger history and an events timeline. |
| **Offline tooling** | Daily post-market **back-test** of module 5, minute-by-minute offline replay, SPX K-line gap filler, and safe preview/clean-up of replayed signals. |

## Architecture & tech stack

```
 Moomoo OpenD ─┐                     ┌─ FastAPI REST  (/api/*)
 IBKR / Webull ─┼─► providers ─► engines ─► services ─┤
 optional vendor┘   (quotes, chains)  (GEX/VEX/CHEX,  └─ WebSocket (/ws, topic push)
                                        vol surface, RND,        │
                                        signals, baselines)      ▼
                      SQLite (WAL, single-writer) + Parquet lake      React + Vite + TypeScript
                      on local disk                                   (Vela charts, SVG/canvas)
```

- **Backend** – Python 3.11+, FastAPI / Uvicorn, SQLite with a single-writer queue, Parquet
  (PyArrow / pandas), NumPy / SciPy. Moomoo OpenD is the default quote and option-chain source;
  IBKR Client Portal and a Webull signing proxy are optional providers selectable at runtime.
  Pure calculation lives in `backend/app/engine/`, orchestration in `backend/app/services/`.
- **Frontend** – React 18, Vite, TypeScript (strict), [Vela](https://velacharts.dev) charting
  engine, custom SVG/canvas panels, Vitest + jsdom tests. The backend serves the built
  `frontend/dist` at `/`.

```
backend/   app/{engine,services,providers,sources,storage,feed}, scripts/, tests/
frontend/  src/{chart,panel,flow,vol,indicators}, src/__tests__/
scripts/   Windows helper scripts used by start.bat
```

## Quick start

### Prerequisites

- Python **3.11+** and Node.js **20+** (npm)
- [Moomoo OpenD](https://www.moomoo.com/download/OpenAPI) running locally and logged in, with
  US stock / option market-data entitlements (needed for live data; **not** needed for tests)
- Windows is the primary development platform (`start.bat`); macOS/Linux work with the
  manual commands below.

### Install and run

```bash
git clone https://github.com/<your-account>/ignition-core.git
cd ignition-core

# 1. configuration (never commit .env)
cp .env.example .env        # Windows: copy .env.example .env
#    edit .env: at minimum check OPEND_HOST / OPEND_PORT and TICKERS

# 2. data directory with the required marker file
mkdir -p data/db data/klines data/lake data/archive/raw
touch data/.quant_volume_sentinel     # Windows: type nul > data\.quant_volume_sentinel

# 3. backend
cd backend
python -m venv .venv
source .venv/bin/activate             # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt

# 4. frontend (production build, served by the backend)
cd ../frontend
npm ci
npm run build

# 5. start
cd ../backend
python -m app                         # http://127.0.0.1:8765
```

Windows users can run `start.bat` after steps 1–4. For front-end development use
`cd frontend && npm run dev` (Vite on `http://127.0.0.1:5173`, proxying `/api` and `/ws` to
the backend; set `IGNITION_BACKEND=host:port` to point at another instance).

Stop the backend with Ctrl+C or `POST /api/admin/shutdown` (localhost only); both drain the
write queue and checkpoint SQLite.

### Run the tests

```bash
cd backend  && python -m pytest -x --tb=short -q
cd frontend && npx tsc --noEmit && npx vitest run && npm run build
```

Tests use temporary directories and random ports; they never read your `.env`, never call a
paid API and never touch `data/`.

## Configuration & data sources

All settings live in `.env` (see the fully commented [`.env.example`](.env.example)).

| Source | Required? | Used for |
|---|---|---|
| **Moomoo OpenD** | Required for live data (default provider) | Quotes, 1-minute K-lines, option chains and Greeks |
| **IBKR Client Portal Gateway** | Optional | Alternative quote / chain provider (`MARKET_DATA_PROVIDER=ibkr`) |
| **Webull signing proxy** | Optional | Alternative provider (`MARKET_DATA_PROVIDER=webull`) |
| **Dealer-GEX / order-flow vendor** (REST + WebSocket) | Optional, **off by default** | Vendor dealer GEX, options flow tape and SPX index price. Needs your own subscription: set `NIGHTWATCH_ENABLED=true`, `DEALER_GEX_API_URL`, `DEALER_GEX_API_KEY`. A daily unit budget caps spending. |
| **Yahoo Finance chart endpoint** | Optional (`SPX_YAHOO_ENABLED`) | Best-effort SPX 1-minute gap filling |

Without the optional vendor the chart, exposure engine, volatility workbench, expected move
and signal radar still run from your OpenD feed; the HIRO / Market Tide flow panels and vendor
heat-map need the vendor feed.

### Offline replay and back-test scripts

Run from `backend/`. All of them are read-only against your local data unless stated.

```bash
# Daily post-market back-test of module 5 (signals, forward returns, MFE/MAE, false alarms)
python scripts/backtest_module5_daily.py --day 2026-12-15 --tickers SPX,SPY,QQQ --horizons 5,15,30 --out report.txt

# Minute-by-minute offline replay of detectors 5.1-5.4 (strict spec gating vs relaxed gating)
python scripts/replay_module5_offline.py --day 2026-12-15 --tickers SPX,SPY,QQQ --out report.md

# Preview replayed signals on the dashboard (clearly labelled "[回放测试]"), then remove them
python scripts/replay_preview_to_board.py --day 2026-12-15            # dry run
python scripts/replay_preview_to_board.py --day 2026-12-15 --write    # write preview rows
python scripts/replay_preview_to_board.py --clean-preview             # delete only preview rows

# SPX 1-minute gap scan / fill, and an OpenD option-code probe
python scripts/backfill_spx_klines.py            # scan only; add --run to insert missing rows
python scripts/probe_spx_option_code.py
```

## Roadmap

Ideas that are well suited to community work (open an issue to claim one):

- [ ] **Multi-broker data adapters** – Polygon, Databento, Tradier, Schwab, IBKR TWS API.
- [ ] **Demo / offline mode** – a bundled synthetic or open-data sample so the UI runs with no broker or vendor.
- [ ] **Strategy back-test extensions** – parameter sweeps, walk-forward validation, transaction-cost model, equity curves.
- [ ] **More indicators** – skew-adjusted expected move for more tenors, dispersion, term-structure diagnostics.
- [ ] **Cross-platform packaging** – Docker image, `docker compose`, Linux/macOS start scripts.
- [ ] **Internationalisation** – English UI strings (currently mostly Chinese).
- [ ] **Docs** – architecture deep-dives, formula references, screenshots / GIFs.

## Contributing

Pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) for the dev setup,
test commands, branch / PR conventions and the areas where help is most useful (new data-source
adapters, indicator modules, front-end visualisation). Report vulnerabilities privately via the
repository's Security tab.

## License

[MIT](LICENSE) © 2026 gongxy810. Some files are under other licences, see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Disclaimer

This project is provided for **research and educational purposes only**. It is not investment,
financial, legal or tax advice and does not constitute an offer or solicitation to buy or sell
any security or derivative. Options and leveraged products carry substantial risk of loss.
Model outputs (exposures, signals, probabilities, back-tests) are estimates built on
assumptions and imperfect data, can be wrong or delayed, and past performance does not
guarantee future results. You are solely responsible for your own decisions and for complying
with the terms of every data provider you use. The software is provided "as is" without
warranty of any kind; the authors accept no liability for any loss arising from its use.
