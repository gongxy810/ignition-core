# Third-party notices

The project itself is released under the [MIT License](LICENSE). The items below are
governed by their own licences.

## Source files under MPL-2.0

`frontend/src/indicators/ictAio/*` is a TypeScript port of the **ICT-AIO v21.2**
indicator, © ICT_ES_NQ_Quant_Research_Lab, licensed under the
[Mozilla Public License 2.0](https://mozilla.org/MPL/2.0/). Each of these files keeps its
MPL-2.0 header and remains MPL-2.0 (file-level copyleft): if you modify them, publish
your modifications to those files under MPL-2.0. The rest of the repository is unaffected.

## Runtime dependencies (installed from the package registries, not vendored)

| Package | Licence |
|---|---|
| `@luxalgo/vela` (charting engine) | Apache-2.0 |
| `react`, `react-dom` | MIT |
| `@fontsource/jetbrains-mono` | OFL-1.1 (font), MIT (package) |
| `fastapi`, `uvicorn`, `httpx`, `pydantic`, `pydantic-settings` | MIT / BSD-3-Clause |
| `numpy`, `pandas`, `scipy`, `pyarrow`, `exchange_calendars` | BSD-3-Clause / Apache-2.0 |
| `moomoo-api` | Proprietary (Futu / Moomoo), installed from PyPI under its own terms |

Run `pip-licenses` / `npx license-checker` for the authoritative, version-exact list.

## Data and trademarks

This repository ships **no market data**. Moomoo, OpenD, Interactive Brokers, Webull,
Yahoo Finance, TradingView and every other product name are trademarks of their
respective owners and are used for identification only; no affiliation or endorsement
is implied. Using any data source is subject to that provider's terms of service and your
own market-data entitlements.

## Optional local plug-in

An additional "Liquidity Paradigm" overlay can be loaded if a file named
`frontend/src/indicators/lpPlugin.ts` exists locally. It is intentionally **not**
part of this repository (the upstream script carries no redistributable licence), and
the application builds and runs normally without it.
