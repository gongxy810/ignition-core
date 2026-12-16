# Contributing to Ignition Core

Thanks for your interest! Contributions of all sizes are welcome: bug reports, docs,
new data-source adapters, indicator modules and front-end visualisation work.

> 中文简要指引见本文末尾。

## Ways to contribute

- **New data-source adapters** – the `backend/app/providers/` package defines a small
  provider interface (Moomoo, IBKR and Webull are examples). Adapters for other brokers or
  data vendors are very welcome.
- **Indicator / signal modules** – new exposure metrics, volatility-surface diagnostics, or
  module-5 style detectors under `backend/app/engine/` (pure functions + unit tests).
- **Front-end visualisation** – charts, workbench layouts and accessibility under
  `frontend/src/` (React + TypeScript, canvas/SVG).
- **Offline tooling** – back-testing and replay scripts under `backend/scripts/`.
- **Docs and translations.**

Please open an issue first for anything larger than a small fix so we can agree on the approach.

## Development setup

Prerequisites: Python 3.11+ (CI uses 3.12), Node.js 20+ (CI uses 22), Git.
A Moomoo OpenD gateway is **not** needed to run the tests.

```bash
git clone https://github.com/<you>/ignition-core.git
cd ignition-core
cp .env.example .env            # optional for tests; required to run the app

# backend
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
python -m pip install -r requirements.txt

# frontend
cd ../frontend
npm ci
```

Run the app: `cd backend && python -m app` (serves the API and `frontend/dist` on
`http://127.0.0.1:8765`), and `cd frontend && npm run dev` for the Vite dev server with
hot reload (proxies `/api` and `/ws` to the backend).

## Tests

Run these before opening a pull request – CI runs the same commands.

```bash
# backend (from backend/)
python -m pytest -x --tb=short -q

# frontend (from frontend/)
npx tsc --noEmit
npx vitest run
npm run build
```

Test rules:

- Tests must **never** call a real paid API, connect to OpenD, read your `.env`, or touch a
  real `data/` directory. Use the temporary-directory fixtures in `backend/tests/conftest.py`
  and random ports.
- Add or update tests for every behaviour change; prefer pure, deterministic functions.
- Never commit market data, SQLite databases, logs or generated reports (see `.gitignore`).

## Branches and pull requests

1. Fork the repository and create a topic branch from `main`:
   `feat/<short-name>`, `fix/<short-name>` or `docs/<short-name>`.
2. Keep PRs focused and small enough to review; one logical change per PR.
3. Use clear commit messages (imperative mood, e.g. `Add IBKR option-chain adapter`).
   [Conventional Commits](https://www.conventionalcommits.org/) prefixes are appreciated but not required.
4. Fill in the pull-request template, make sure CI is green, and link the related issue.
5. A maintainer will review; please respond to comments by pushing follow-up commits.

## Code style

- Python: type hints for public functions, no hidden global state, keep I/O at the edges.
- TypeScript: strict mode is on; keep chart maths in pure functions that can be unit-tested.
- New configuration goes into `backend/app/config.py` **and** `.env.example` with an English
  comment and a safe placeholder value.

## Security

Never include API keys, tokens, account IDs, webhook URLs or personal paths in code, tests,
issues or logs. If you find a leaked secret or a vulnerability, please report it privately via
GitHub's "Report a vulnerability" (Security tab) instead of opening a public issue.

## 中文简要指引

- 欢迎贡献：新数据源适配器（`backend/app/providers/`）、指标/信号模块（`backend/app/engine/`）、前端可视化（`frontend/src/`）、离线回测脚本与文档翻译。
- 环境：Python 3.11+、Node.js 20+；跑测试**不需要** OpenD，也不需要真实 `.env` 与 `data/`。
- 提交前请通过：后端 `python -m pytest -x --tb=short -q`；前端 `npx tsc --noEmit`、`npx vitest run`、`npm run build`。
- 分支命名 `feat/…`、`fix/…`、`docs/…`；PR 保持小而聚焦，并填写 PR 模板。
- 严禁提交密钥、账号、本地路径、行情数据或数据库文件。
