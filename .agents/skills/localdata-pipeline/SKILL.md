---
name: localdata-pipeline
description: Build and evolve the project's LocalData ingestion and backtest data layer from QMT (Q) and source CSV/Excel (T), including daily and minute bars, GUI import controls, and staged implementation.
metadata:
  short-description: Implement Q/T to LocalData pipeline
---

# LocalData pipeline

Use this skill when planning, implementing, debugging, or reviewing the project's QMT/Excel ingestion, LocalData storage, or backtest data access. Treat this as an incremental migration: preserve current app behavior while introducing the new data layer.

## User-defined terms and locations

- `Q`: QMT source data. Current QMT install is `D:\MinQmt\国金证券QMT交易端`; QMT writes standard-client history under its `datadir` when present. Do not assume `userdata_mini` exists.
- `T`: source daily-indicator CSV files under `E:\01_StockOrignData\A股数据_每日指标\每日指标` (the user calls this Excel data, but current files are CSV).
- `T` minute source: annual per-symbol CSV files under `E:\01_StockOrignData\A股分钟数据\A股_分时数据_沪深\1分钟_按年汇总\<year>_1min`.
- `T` trading calendar: locate and inventory the calendar file(s) under `E:\01_StockOrignData\A股数据_每日指标` (the exact subdirectory/schema must be discovered from the real files; do not guess the filename or format).
- `T` market-index minute source: annual data under `E:\01_StockOrignData\A股分钟数据\市场统计指数_分时数据\1分钟_按年汇总\<year>_1min`.
- `T` sector/concept minute source: annual data under `E:\01_StockOrignData\A股分钟数据\行业概念板块_分时数据\1分钟_按年汇总\<year>_1min`.
- `T` index data may also arrive through the existing QMT source or another explicitly registered import source. Preserve its actual provenance; never label data Q/T based only on asset type.
- `LocalData`: normalized, user-owned backtest data. Final output root: `E:\03_back_test_data`.
- Backtests must support both cross-sectional/batch queries and timestamp-ordered event simulation. Do not load an entire multi-year/all-symbol dataset into memory for a single-symbol query.

## Storage and normalized contracts

- Use `E:\03_back_test_data\LocalData\market.duckdb` as a small catalog/metadata store and monthly Parquet shards as the canonical bar store. Keep source files untouched. `bar_partitions` maps source, asset type, period, month, date coverage, row/symbol counts, and file path.
- Keep daily and intraday bars logically separate by a validated `period` discriminator. Publish them as one Parquet shard per source/asset-type/period/month; keep instruments, typed stock master, trading calendar, import manifest, and partition catalog in DuckDB. During import, DuckDB `bars` is a staging/legacy table and published month rows are removed only after the Parquet file is written and verified.
- One DuckDB market store is the recommended home for equity, ETF, index, market-statistics, and sector/concept bars. Do not create a second index database or mix non-equity instruments into the equity universe. Use a canonical `instruments` dimension (or equivalent) with at least `symbol`, `asset_type`, `exchange`, `name`, and source/vendor identifiers. Allowed `asset_type` values should distinguish at least `equity`, `etf`, `index`, `market_stat`, and `sector`/`concept`; keep the value set explicit and versioned.
- Keep `source` (Q/T/other actual provider) independent from `asset_type` (equity/index/sector/etc.). Same instrument may have separate Q and T rows in bars, keyed by `(symbol, period, timestamp, source)`; source choice and precedence are query-time policy, never ingest-time silent overwrites.
- Add a `trading_calendar` table keyed by `(exchange, trading_day, source)` with open/closed status and optional session metadata. Import the discovered T calendar and retain provenance. Do not infer exchange holidays from missing bars when an authoritative calendar is available.
- The existing T daily importer is equity-oriented. Extend it with explicit import profiles and field maps instead of treating every CSV as a stock file. Preserve the requested stock master fields as typed columns in a dedicated `stock_master` relation keyed by canonical `TS代码` (which contains the exchange suffix); retain `股票代码` as its own source identifier and preserve the original row as JSON for forward compatibility. Fields: TS代码, 股票代码, 股票名称, 地域, 所属行业, 股票全称, 英文全称, 拼音缩写, 市场类型, 交易所代码, 交易货币, 上市状态, 上市日期, 退市日期, 沪深港通标的, 实控人名称, 实控人企业性质.
- Canonical bar identity is `(symbol, period, timestamp)`. Store normalized symbols such as `600000.SH` and `000001.SZ`, period, timestamp, trading day, OHLC, volume, amount, adjustment factor where known, source (`Q` or `T`), source file, import batch, and ingestion time.
- Retain T's additional daily indicators as typed columns or a related daily-factors table; do not discard them when constructing OHLCV bars.
- Preserve units and source semantics. In particular, inspect whether volume is shares/lots and amount is yuan/thousand-yuan before conversion; record conversions in importer metadata.
- Resolve duplicate keys deterministically and visibly. Preserve provenance; never silently mix Q/T values. Prefer source-specific records or explicit configurable precedence.
- Store monthly files below `LocalData/bars/<source>/<asset_type>/<period>/<year>/`, named with actual inclusive coverage, e.g. `T_equity_1d_20210104_20210129.parquet`. One file contains many symbols; never create one file per symbol or day. Rows are sorted by `(symbol,timestamp)` for selective stock-pool and single-symbol reads. Readers consult the DuckDB partition catalog, open only month files intersecting the selected dates, then apply date/symbol filters inside DuckDB.
- The LocalData import GUI exposes `强制覆盖`. Checked means reparse selected source files and publish, with new rows winning duplicate keys. Unchecked means skip a symbol's source file before OHLCV parsing only when every calendar-month shard intersecting the requested range already contains that symbol; if any requested month is absent, parse the file and merge/deduplicate so missing months are filled. This is a month-granularity fast path, not a claim of per-trading-day completeness. Report skipped symbols/files explicitly.
- The LocalData import GUI uses independent checked path rows for QMT daily DAT, T daily indicators, stock master, trading calendar, T equity minutes, T index minutes, market-stat minutes, and sector/concept minutes. Persist each selected path and checked state. Pick stock-master/calendar as individual CSV/XLS/XLSX files and the other inputs as folders; QMT's row is prefilled from the current `datadir` but remains browsable. Annual-minute rows accept either the year root or a specific `<year>_1min` directory. Import selected rows as one background job and report path-specific errors without stopping unrelated selected rows.

## Observed source schemas

- T daily-indicator CSV columns include `股票代码`, `交易日期`, OHLC, `昨收价`, `涨跌额`, `涨跌幅`, `成交量(手)`, `成交额(千元)`, turnover, valuation, shares, and market-cap columns. Missing indicators are expected; preserve nulls.
- T 1-minute CSV sample columns are `时间,代码,名称,开盘价,收盘价,最高价,最低价,成交量,成交额,涨幅,振幅`. A sample code is lowercase `sh600000`; normalize to `600000.SH`. Parse `时间` as local exchange time and derive `trading_day`.
- Index, market-statistics, and sector/concept minute trees are separate import profiles but share the canonical bar contract and one market store. Inspect real filenames/headers before implementing; do not assume the per-file symbol/name convention is identical to equity minute CSVs. Assign their `asset_type` from the selected import profile or validated source metadata.
- Symbol normalization for indices must use an explicit exchange mapping when the source omits suffixes. For example, `000300` is `000300.SH`, while `399006` is `399006.SZ`; never apply the equity-prefix heuristic blindly to index codes. Preserve sector/concept identifiers and names as their own canonical instrument namespace if they are not exchange-listed securities.
- Annual minute folders are discovered dynamically from the configured root using the `<year>_1min` naming pattern. A newly extracted year must be importable without source-code edits; reject unsupported/missing years with a clear coverage message. Do not hard-code 2021 in path construction or tests beyond sample fixtures.
- For every selected start/end date range, update the affected monthly Parquet shards. File names contain the actual inclusive date coverage; the partition catalog records the month key, exact min/max dates, row count, symbol count, and path. Reimport merges by `(symbol,period,timestamp,source)` and atomically replaces only affected month files. Backtests resolve required shards from the catalog for their own date range; they do not require a one-file-per-backtest-range export.
- QMT local `.DAT` formats are period/client-version specific. Reuse a parser only for formats already validated in this repository. Existing daily DAT parser is in `BackTest/factor_local_datadir_panel.py`; do not assume it parses minute DAT. If QMT minute DAT cannot be decoded reliably, ingest minute bars from T first and leave Q minute ingestion as an explicit unsupported adapter until validated.

## GUI integration

- The existing import/update dialog is `GUI/UpdateStock.ui`, wired by `Prepare/update_stock_dialog.py`.
- Add a distinct `Import/Update LocalData` action without repurposing or mislabeling the current QMT download action. If helpful, expose source checkboxes (Q daily, Q minute, T daily, T minute) and date range; defaults should avoid unexpectedly importing the full universe/year.
- Run bulk scans/imports off the GUI thread. Stream coarse progress, counts, date coverage, skipped rows, conflicts, and errors to the existing main-window log relay.
- Persist the selected source paths and LocalData root in a dedicated data config, not by overloading `Config/qmt.json` beyond QMT connection/install settings.

## Local strategy and backtest integration

- Local strategies consume canonical `Bar`/panel data through a `MarketDataGateway` or `LocalDataRepository`; strategy logic must not know about QMT DAT, source CSV/Excel, DuckDB SQL, or XTQuant connectivity.
- Provide three shared query shapes: `load_bars(symbols, period, start, end, fields=None)` for bounded time series; `load_cross_section(trading_day, symbols, period='1d', fields=None)` for batch cross-sectional work; and `iter_events(symbols, period, start, end, chunk_size=...)` for timestamp-ordered event simulation.
- Extend backtest job configuration with `dataset_id`, `period`, `source_policy`, `universe_id`, and date range. Suggested source policies: `prefer_Q`, `prefer_T`, `Q_only`, `T_only`. Preserve Q/T provenance and apply precedence at query time; never silently overwrite one source with another during ingest.
- Cross-sectional readers should fetch only the requested trading day/date range and universe. Event readers should stream bounded chunks ordered by `(timestamp, symbol)` and preserve deterministic ordering for same-time events. Single-symbol access must be a bounded symbol/period/time query.
- Universe selection must always filter by `asset_type` before applying a top-N cap. For the current LocalData-T stock-universe behavior, query `source=T AND asset_type='equity'`, apply the documented deterministic symbol ordering, then take the configured first N; index, ETF, market-statistics, sector, and concept rows must never consume the equity N. Load reference/index/sector instruments through a separate explicit query even when they share the same store.
- Introduce a `MarketDataBundle`/equivalent that separates `universe_bars` from `reference_bars` (benchmark/regime indexes) and optional sector/market-statistics panels. A backtest can use T equities with Q or T indexes by explicit `reference_source`/source policy. Persist the actual universe source, reference source, asset types, symbols, period, date range, and precedence in each run artifact.
- Missing reference-only indexes should be reported in the GUI/log with the exact symbols and handled by the strategy's explicit missing-reference policy (for the current S000001 request, missing reference contributions are zero and do not abort the equity run). Missing tradable equity bars remain missing observations; never fabricate OHLC/volume by filling zero prices. A missing benchmark may use a flat zero-return comparator only when that policy is selected and the report must label it clearly.
- Migrate old readers through adapters. Existing `BackTest/factor_market_panel.py` switches between local DAT and XTQuant, and `BackTest/factor_local_datadir_panel.py` contains a verified QMT daily DAT parser; route these behind the gateway before rewriting strategies.
- Migrate one daily cross-sectional strategy first, then one minute event strategy. Keep strategy signal and portfolio logic unchanged during data-source migration; convert only at the gateway boundary.
- Treat ingestion and backtest execution as separate stages. T daily/minute and verified Q daily can feed LocalData even while XTQuant is unavailable. Do not block these adapters on Q's external service. Q minute ingestion remains unavailable until its API or file format is independently validated.
- Audit actual engine readiness before describing strategy integration as complete. In this repository `BackTest/engines/vector_engine.py` only dispatches implemented runners (others return placeholders), and `BackTest/engines/event_engine.py` is currently a placeholder. LocalData readers alone do not make those backtest modes executable; implement and validate the engines separately.

## Staged implementation workflow

For roadmap work, deliver one bounded stage at a time and keep the stages independently usable:

1. **Inventory and schema**: inspect representative files from every source and periods/years; confirm encodings, delimiters, headers, units, symbol mapping, timestamps, duplicate behavior, and data coverage. Write the schema and data contract before bulk conversion.
2. **LocalData foundation**: add database dependency/config, schema creation, import manifest, idempotent upsert/replace-by-range, and targeted query functions. Verify single-symbol and single-day reads do not scan/materialize all data.
3. **T daily and minute adapters**: implement CSV streaming/chunked ingestion, type normalization, unit conversions, symbol normalization, and row-level rejects. Preserve original files. Add explicit profiles for stock daily indicators/master data, equity minutes, market-index minutes, and sector/concept minutes.
4. **Calendar and instrument master**: inventory the calendar and security-master files under the stated daily-data root; map all requested master fields, explicitly map index codes/exchanges, register asset types, import the trading calendar, and verify equities remain distinguishable from indexes/ETFs/sectors.
5. **Q adapters**: reuse verified Q daily DAT parser. Implement Q minute only after byte-layout/API validation; do not conflate quote-server availability with local-file importability.
6. **GUI actions**: wire source selection/date ranges and asset-type profiles to background import workers; discover annual folders dynamically; surface progress, coverage, manifest results, and date-range artifact names. Keep Q download and LocalData import as separate operations.
7. **Backtest gateway and config**: add the repository/gateway query shapes and `dataset_id/source_policy/reference_source/period` to job config; route one existing panel reader through it while preserving its output schema.
8. **Cross-sectional migration**: migrate one daily strategy and compare its prepared equity panel and reference/index panel against the existing path over a fixed date range.
9. **Event reader and engine**: implement ordered chunk iteration first, then event queue, strategy callbacks, matching, fees/slippage, portfolio updates, and replay artifacts. Do not present an event-mode placeholder as a real backtest.
10. **Coverage and performance review**: report annual row counts/storage/import time and single-symbol/year query performance. Add schema/version metadata and reproducible import batches. Verify a newly added annual folder imports without code changes, the selected T equity top-N is unchanged by index/sector imports, and backtests open only intersecting monthly shards. Use `scripts/migrate_localdata_to_partitions.py` for legacy bars; keep legacy rows until partitions are verified, then prune only with an explicit backup and approval.

Do not claim a stage is complete solely because a database file exists. Verify the actual row counts, sample values, units, date coverage, and query path for each supported source.

For implementation details and schema examples, read [references/data-layout-and-stages.md](references/data-layout-and-stages.md).
