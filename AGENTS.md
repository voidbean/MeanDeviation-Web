# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## Project Overview

**8848 股票策略分析器** — A FastAPI web app for A-share (Chinese stock market) analysis based on the "8848" trading strategy. The app fetches real-time quotes via Tushare, calculates pressure/support levels, applies Fibonacci retracement signals, and optionally calls an LLM (Codex/OpenAI/Gemini) for AI-driven trading advice.

The port number 8848 is intentional — it matches the strategy name.

## Commands

### Setup
```bash
cp .env.example .env   # then fill in tokens
uv sync                # install dependencies
```

### Run
```bash
# Foreground
uv run uvicorn app:app --host 0.0.0.0 --port 8848

# Background (via script)
./start.sh
./stop.sh
```

### Fetch historical data (requires TUSHARE_TOKEN)
```bash
uv run python fetch_history.py             # last 60 trading days
uv run python fetch_history.py --backfill  # last 90 days (first-time init)
```

### Crontab for daily data fetch (after market close)
```
35 15 * * 1-5 cd /path/to/MeanDeviation-Web && uv run python fetch_history.py >> fetch_history.log 2>&1
```

## Architecture

The codebase has been refactored from a single `app.py` into a modular structure. The entry point is still `app.py` but it is now a thin launcher.

### Entry point: `app.py`
Initializes FastAPI, runs `init_db()` on startup, starts the background intraday snapshot thread, then registers all route modules:
```
routes.main.register(app, templates)
routes.sector.register(app, templates)
routes.review.register(app, templates)
routes.limit_down.register(app, templates)
```

### `core/` — shared config and persistence
- **`core/config.py`**: loads `.env` (root-level only), initializes Tushare `pro` API, exposes `AI_PROVIDER`, `DB_PATH`, `SKILLS_DIR`, `COMMON_STOCKS`, etc. `load_dotenv()` is called here — **all `.env` writes must target the root `.env`, not any subdirectory `.env`**.
- **`core/db.py`**: all SQLite access. Tables: `stock_name_cache`, `daily_records`, `portfolio`, `query_history`, `temp_results`, `intraday_snapshots`, `trade_log`, `ai_conversations`, `stock_tags`. Schema migrations use `try/except` around `ALTER TABLE`.
- **`core/strategy.py`**: `calculate_8848()`, `calculate_strategy()`, `calculate_8848_history()`, `to_ts_code()`, `load_skills()`, `build_ai_prompt()`, `get_stock_volume_chart_data()`.

### `services/` — business logic
- **`services/tushare_tools.py`**: `TOOL_DEFINITIONS` list, all `_tool_*()` functions, `execute_tool()`, provider-specific tool format builders (`_build_claude/openai/gemini_tools()`).
- **`services/ai.py`**: `call_ai_model_with_tools()`, `call_ai_model_streaming()`, `call_ai_model()`, `_save_ai_conversation()`, `_load_ai_conversation()`.
- **`services/indicators.py`**: 揉搓线分析 (`analyze_rousu_lines`, `analyze_rousu_lines_intraday`), intraday snapshot fetch/background loop, volatility stats, MACD, BOLL, 移动筹码 etc.
- **`services/tools.py`**: re-exports everything from `tushare_tools.py` and `ai.py` for backwards-compatible imports.

### `routes/` — FastAPI route registration
Each module exports `register(app, templates)`. Do NOT import routes at module level — they are registered in `app.py`.
- **`routes/main.py`**: homepage, stock analysis, batch analysis, portfolio, AI stream/chat, common stocks management, AI provider config.
- **`routes/sector.py`**: sector analysis endpoints.
- **`routes/review.py`**: trade log review endpoints.

**Critical**: `routes/main.py` manages `COMMON_STOCKS` as a module-level global and writes `.env` changes via `_ENV_PATH = os.path.join(os.path.dirname(__file__), "..", ".env")` — this resolves to the root `.env`, which is the same file `core/config.py` reads at startup. Never use `os.path.dirname(__file__)` alone as the `.env` path inside `routes/`.

### Dashboard templates
The stock, watchlist, sector, review and profile pages extend `templates/_desk_base.html` for navigation and the shared research-notebook theme (`templates/_desk.css`). Price moves, signal badges and risk states retain their semantic colors. Pages with AI text opt into `templates/_note_markdown.html` for sanitized Markdown with a plain-text fallback.

### `templates/index.html`
Jinja2 entry template for the stock dashboard. The stock research notebook uses `templates/_stock_ai.html` (markup and global handlers) and `templates/_stock_ai.css` (included in the page head). Standard forms use server-side POSTs. Exceptions:
- AI analysis uses `startAiStream()` → `EventSource` to `/ai_stream` (SSE, no page reload)
- Follow-up chat uses `sendAiChat()` → `/ai_chat` (SSE)
- Tag edits use `openTagModal()` / `saveTagModal()` → POST `/update_stock_tag`

**Important**: `startAiStream()`, `sendAiChat()`, `openTagModal()`, `saveTagModal()`, `filterByTag()`, `addStock()`, `removeStock()` must all be in **global JS scope** (outside `DOMContentLoaded`), as they are called from `onclick` attributes.

### After-close double limit-down report
`services/limit_down_schedule.py` runs in the 8848 lifespan, using the Shanghai timezone and verified exchange calendar (never the watch-plan weekday fallback). GET `/limit-down` only reads dated SQLite snapshots. The separate POST `/limit-down/run-today` reuses the scheduler’s verified calendar and SQLite lease; never trigger a scan on a page refresh or take the target date from the browser. Scheduled scans use raw daily quotes and the day’s limit prices, never QFQ records; missing data is not zero hits. Publishing a report is an observation, not a trade action.

### After-close MA55 report
`services/ma55_scan.py` runs in a separate POSIX child of the Web lifespan. It freezes the permitted Tushare roster, verified exchange calendar and raw closing anchors; BaoStock anonymously supplies all three qfq price series. Keep its single-session lock, quota, checkpoints and read-only `/ma55-report` archive separate from the Eastmoney live subscriptions and the double limit-down job. Main boards only by default; ChiNext/STAR are opt-ins, never include BJ. See `docs/ma55-after-close.md`.

Only POST `/ma55-report/analyze` starts the optional per-candidate Agent. Validate the entire selection against the displayed trading day's checked candidates. Its request-local tool reads only the frozen candidate, not rolling minute windows, live MA55 subscriptions or general stock tools. GET results and repeat visits never start a model call. Completed reviews are keyed by report day and code.

### `fetch_history.py`
Standalone script (not imported by `app.py`) — pulls daily OHLC from Tushare Pro and upserts into `daily_records`. Run manually or via cron.

### `skills/` directory
`analysis_discipline.md` is the shared evidence, risk and review guide. Keep dated market opinions, stock picks and fixed allocations out of it; market conclusions come from the current request's data. Stock analysis (including follow-ups) and sector analysis additionally load `volume_price.md` for comparing price reactions and activity at key levels. Personal trading notes live under `personal/`; `monitor/a-share-ma55.md` is optional context for stock AI analysis and follow-ups, and is also used for watch plans and calibration. Stock analysis can read verified closed bars on demand; it never starts monitoring or emits MA55 alerts.

## SQLite Tables (`stock_cache.db`)

| Table | Purpose |
|---|---|
| `stock_name_cache` | code → name, two-layer (in-memory dict + SQLite) |
| `daily_records` | OHLC + avg_price + amount + open per (date, code) |
| `portfolio` | cost_price, stage_high/low, max_price per code |
| `query_history` | last 50 queries shown in UI sidebar |
| `temp_results` | short-lived query results keyed by UUID, auto-purged after 30 min |
| `intraday_snapshots` | per-minute price snapshots, used for 揉搓线 and volatility |
| `trade_log` | manual trade records with review/emotion fields |
| `ai_conversations` | multi-turn chat history keyed by session_id, auto-purged after 2 hours |
| `stock_tags` | code → industry tag (e.g. "白酒", "银行"), user-editable |

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `TUSHARE_TOKEN` | — | Tushare Pro API token |
| `COMMON_STOCK_CODES` | — | Comma-separated codes for batch analysis |
| `AI_PROVIDER` | `Codex` | `Codex` / `openai` / `gemini` |
| `CLAUDE_API_KEY` / `CLAUDE_MODEL` / `CLAUDE_BASE_URL` | — | Codex config |
| `OPENAI_API_KEY` / `OPENAI_MODEL` / `OPENAI_BASE_URL` | — | OpenAI / DeepSeek / Ollama config |
| `OPENAI_MAX_TOKENS` | `16384` | Output token budget for OpenAI-compatible APIs |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | — | Gemini config |

## Tool Use Architecture

`/ai_stream` and `/ai_analyze` run an agentic loop where the LLM can call Tushare tools before producing final analysis.

**Available tools** (defined in `TOOL_DEFINITIONS` in `services/tushare_tools.py`):

| Tool | Source | Returns |
|---|---|---|
| `get_intraday_lines` | local snapshots | Stock price, cumulative average, sample volume ratio |
| `get_index_intraday` | local snapshots | Index levels and sample volume ratios (avg is not an index level) |
| `get_moneyflow` | `moneyflow` | Large-order amounts and net flow |
| `get_top_list` | `top_list` | Recent Dragon-Tiger entries |
| `get_daily_basic` | `daily_basic` | PE/PB/turnover/market cap |
| `get_technical_indicators` | local daily records | Moving averages, BOLL, box ranges, recent closes |
| `get_ma55_reference` | local verified MA55 cache (read-only) | Dated daily background and closed 60/15-minute levels and states, if available |
| `get_margin_data` | `margin` | Margin balances by day |
| `get_sector_flow` | `index_daily` | Relative sector performance, not net inflows |
| `get_futures_positions` | `fut_holding` | Aggregated IF position records |
| `get_disclosure_calendar` | `disclosure_date` | Planned and actual reporting dates |
| `get_share_reduction` | `stk_holdertrade` | Reported shareholder transactions, not plans |
| `get_etf_flow` | `fund_daily` | ETF prices and traded amounts, not net inflows |
| `get_chip_distribution` | `cyq_perf` | Chip cost distribution |
| `get_technical_factors` | `stk_factor_pro` | Unadjusted technical factors |

Describe what each tool measures; do not embed a market forecast, trader identity, or trade instruction in its description or returned notes.

**To add a new tool**: add entry to `TOOL_DEFINITIONS`, implement `_tool_<name>()` in `tushare_tools.py`, add branch in `execute_tool()`. The three provider format builders pick it up automatically.

**Provider-specific formats**:
- Codex: `input_schema`, loop exits on `stop_reason == "end_turn"`
- OpenAI: models matched by `_uses_responses_for_tools()` use Responses with flat function definitions and pass reasoning items and tool outputs to the next round. Other models use Chat Completions with nested function definitions.
- Gemini: `FunctionDeclaration` + `start_chat()`, loop exits when no `function_call` parts

## Key Design Decisions

- **`.env` path**: always the root-level `.env`. `core/config.py` loads it at import time. `routes/main.py` writes to it via `_ENV_PATH = os.path.join(os.path.dirname(__file__), "..", ".env")`. Never write to `routes/.env` or any subdirectory `.env`.
- **`COMMON_STOCKS` hot-reload**: `POST /update_common_stocks` writes root `.env` then calls `load_dotenv(override=True)` to update in-process globals without restart.
- **Stock code normalization**: `to_ts_code()` in `core/stock_codes.py` (re-exported by `core/strategy.py`) converts `600519` / `sh600519` / `600519.SH` → Tushare Pro format. `fetch_history.py` has its own copy — keep in sync.
- **SSE streaming**: `call_ai_model_streaming()` is a sync generator run in a `threading.Thread`; events pass through `queue.Queue` to the async FastAPI generator. Both `/ai_stream` and `/ai_chat` use this pattern. Heartbeat comment sent every 15s.
- **AI timeout**: `call_ai_model_with_tools()` uses 180s; `MAX_TOOL_ROUNDS=5` prevents infinite loops.
- **Schema migrations**: inline in `init_db()` via `try/except` around `ALTER TABLE` (SQLite has no `ADD COLUMN IF NOT EXISTS`).
- **`daily_records.amount`**: stored in 千元. Display as 亿元: `amount / 100000`.
- **Stock tags**: stored in `stock_tags` SQLite table (not in `.env`). `get_distinct_tags()` returns all in-use tags for datalist suggestions. Tag colors assigned by JS `_tagColor()` — fixed map for common industries, hash-based fallback for custom tags.
