# LocalData layout and staged delivery notes

## Target directory

```text
E:\03_back_test_data\
└─ LocalData\
   ├─ market.duckdb                 # partition catalog, instruments, stock master, calendar, manifests
   ├─ manifest\
   ├─ rejects\
   └─ bars\
      ├─ T\equity\1d\YYYY\T_equity_1d_YYYYMMDD_YYYYMMDD.parquet
      ├─ T\equity\1m\YYYY\T_equity_1m_YYYYMMDD_YYYYMMDD.parquet
      ├─ T\index\1m\YYYY\T_index_1m_YYYYMMDD_YYYYMMDD.parquet
      ├─ T\market_stat\1m\YYYY\*.parquet
      └─ T\sector\1m\YYYY\*.parquet
```

DuckDB stores the catalog and metadata; monthly Parquet shards are the canonical bar store. Each shard contains many symbols and an actual inclusive date range in its filename. Raw Q/T source trees remain in place. Legacy `bars` rows are read only for months that have not yet been migrated.

## Suggested logical schema

`bars_1d` and `bars_1m`:

| Column | Type | Meaning |
|---|---|---|
| symbol | VARCHAR | Normalized exchange symbol, e.g. `600000.SH` |
| period | VARCHAR | `1d`, `1m`, `5m`, etc. |
| timestamp | TIMESTAMP | Bar timestamp in Asia/Shanghai; daily bars use the trading date convention documented by the importer |
| trading_day | DATE | Exchange trading date |
| open/high/low/close | DOUBLE | Prices in CNY |
| volume | DOUBLE | Canonical unit must be set and documented; preserve source unit before normalizing |
| amount | DOUBLE | Canonical CNY; convert T's `成交额(千元)` by 1,000 if verified |
| adj_factor | DOUBLE nullable | Adjustment factor when available; raw OHLC stays unadjusted unless explicitly modeled otherwise |
| source | VARCHAR | `Q` or `T` |
| source_file | VARCHAR | Original relative path |
| import_batch | VARCHAR | Stable ingestion batch identifier |

Daily indicators not part of OHLCV belong in `daily_factors(symbol, trading_day, factor_name/value)` or a typed wide daily-factor table. Choose wide vs long after inspecting actual factor usage; avoid storing all indicators as untyped strings.

`import_manifest` should include batch id, source, source root/file count, period, requested/observed date range, rows read/inserted/updated/rejected, conflict policy, schema version, start/end time, and status. `import_rejects` should retain source file, row number, raw payload or reason, and error classification without blocking valid rows.

`bar_partitions` is keyed by `(source, asset_type, period, partition_month)` and stores `file_path`, exact `min_day`/`max_day`, row count, symbol count, and last update time. A reimport merges the affected month with the existing Parquet shard, deduplicates on `(symbol, period, timestamp, source)`, writes a temporary file, atomically replaces the shard, then removes the migrated month from the legacy staging table.

## Size planning for a one-year backtest

Approximate theoretical rows at 244 sessions/year and 240 one-minute bars/session:

- daily: `symbols × 244`;
- one-minute: `symbols × 244 × 240`;
- five-minute: `symbols × 244 × 48`.

Examples: 500 symbols yield about 122k daily rows and 29.3m one-minute rows; 5,000 symbols yield about 1.22m daily and 292.8m one-minute rows. These are capacity estimates, not expected file sizes. Measure actual rows, sparse bars, column widths, compression, and storage on representative imports before setting disk requirements.

## Source-specific adapter notes

### T daily indicators

- Current input directory: `E:\01_StockOrignData\A股数据_每日指标\每日指标`.
- Observed files are one CSV per symbol, with comma-separated UTF-8-looking headers and dates such as `1991-04-04`; verify BOM/encoding and malformed rows across samples.
- Normalize `股票代码` values such as `000001.SZ`; parse `交易日期`; map OHLC; map volume in lots and amount in thousand yuan only after confirming downstream canonical units.
- Keep indicator fields including turnover, PE/PB, shares, and market values. Nulls are valid and must remain null rather than zero.

### T minute bars

- Current input example: `E:\01_StockOrignData\A股分钟数据\A股_分时数据_沪深\1分钟_按年汇总\2021_1min`.
- Observed per-symbol CSV header: `时间,代码,名称,开盘价,收盘价,最高价,最低价,成交量,成交额,涨幅,振幅`.
- Example code `sh600000` normalizes to `600000.SH`; parse timestamps such as `2021-01-04 09:30:00` as Asia/Shanghai and retain `trading_day`.
- Inspect all file-name and code variants (SH/SZ/BJ, capitalization, possible ETF/index prefixes) before hardcoding one normalization expression.

### QMT

- Current install root: `D:\MinQmt\国金证券QMT交易端`.
- The working XTQuant package was observed at `bin.x64\Lib\site-packages\xtquant`, version `xtquant_250807`; local TCP service availability is a separate concern from parsing local files.
- Existing daily DAT decoding lives in `BackTest/factor_local_datadir_panel.py`. Reuse its verified daily parser and `qmt_service` data-root resolution.
- Do not pass minute DAT through the daily parser. Prefer verified XTQuant download/API or a separately validated minute DAT decoder. Keep the T minute adapter available as an independent source.

## Query shapes

- Cross-sectional: `WHERE period = '1d' AND trading_day = ?` (or a date window), select the full universe needed, order by symbol only if deterministic output is required.
- Event-driven: `WHERE period = ? AND trading_day BETWEEN ? AND ? AND symbol IN (...) ORDER BY timestamp, symbol`, streamed in bounded chunks. Preserve timestamp ties and define deterministic symbol ordering.
- Single-symbol chart/diagnostics: look up only monthly shard paths intersecting the requested range, then predicate on symbol, period, and bounded timestamp range; do not materialize full-market annual data.

## Strategy gateway contract

Strategies should depend on a source-neutral data gateway, not storage adapters. Keep the first contract small and match existing runner needs:

```python
load_bars(symbols, period, start, end, fields=None) -> DataFrame
load_cross_section(trading_day, symbols, period="1d", fields=None) -> DataFrame
iter_events(symbols, period, start, end, chunk_size=...) -> Iterator[BarBatch]
```

The cross-sectional result should keep stable column names and a long-table shape (`symbol`, `timestamp`/`trading_day`, OHLCV, requested factors). The event iterator emits sorted bounded chunks; it must not collect the entire annual universe first.

Backtest job configuration should carry:

```text
dataset_id, source_policy, period, universe_id, start_date, end_date
```

`source_policy` is one of `prefer_Q`, `prefer_T`, `Q_only`, `T_only`. Keep source rows/provenance in storage and resolve precedence in the repository query/view. When a requested symbol/date is absent in the selected source, return/report a data gap instead of silently falling back unless an explicit mixed-source policy is added.

Migration order:

1. Put the existing local daily DAT panel behind the gateway without changing its returned frame contract.
2. Route one daily cross-sectional runner through `load_cross_section`; compare panel rows and strategy signals with the current path on the same period.
3. Add T minute CSV and use `iter_events` for one minute strategy; keep its signal/portfolio code unchanged.
4. Add Q minute bars only after validating the minute source adapter.
5. Treat event reader and event engine as separate deliverables: ordered bars are necessary but do not implement matching, fees, slippage, order state, or portfolio accounting by themselves.

Current repository caveat: vector dispatch is registered but unregistered/unimplemented strategies return a placeholder from `BackTest/engines/vector_engine.py`; `BackTest/engines/event_engine.py` is a placeholder. A LocalData gateway does not itself make those modes execute.

## GUI behavior

In `GUI/UpdateStock.ui`, the current QMT download button remains a QMT operation. A separate LocalData import action should select Q/T sources, periods, and date bounds, then run a background worker. Report rows scanned/added/updated/rejected, coverage, and destination database path. Disable duplicate launch while a batch is active and restore controls on all completion/error paths.
