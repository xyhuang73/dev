"""Read LocalData monthly Parquet shards, with month-scoped legacy DB fallback."""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

import duckdb
import pandas as pd
from quant.data.localdata_indicators import DAILY_INDICATORS, expand_daily_indicators

DB_PATH = Path(r"E:\03_back_test_data\LocalData\market.duckdb")
SUPPORTED_SOURCES = {"Q", "T"}
BAR_COLUMNS = ["symbol", "period", "timestamp", "trading_day", "open", "high", "low", "close",
               "volume", "amount", "volume_unit", "source", "source_file", "extras_json",
               "import_batch", "imported_at"]


def _restore_verified_units(frame):
    """Read compatibility for legacy rows, using verified source provenance only."""
    frame = frame.copy()
    if frame.empty:
        return frame
    unknown = frame["volume_unit"].eq("source_unit")
    verified_q = (frame["source"].eq("Q") & frame["period"].eq("1d")
                  & frame["symbol"].isin(["600000.SH", "600004.SH", "600006.SH"]))
    verified_t = (frame["source"].eq("T") & frame["period"].eq("1m")
                  & frame["source_file"].str.contains("A股_分时数据_沪深", regex=False, na=False))
    frame.loc[unknown & (verified_q | verified_t), "volume_unit"] = "lots"
    return frame


def _validate_source(source: str) -> str:
    value = str(source).strip().upper()
    if value not in SUPPORTED_SOURCES:
        raise ValueError(f"LocalData 行情来源必须是 Q 或 T，收到：{source!r}")
    return value


def _connect() -> duckdb.DuckDBPyConnection:
    if not DB_PATH.is_file():
        raise FileNotFoundError(f"LocalData 目录库不存在：{DB_PATH}")
    return duckdb.connect(str(DB_PATH), read_only=True)


def load_instrument_name(symbol: str) -> str:
    """Read the local instrument display name without requiring a QMT connection.

    Missing metadata must not prevent the price chart from being displayed.
    Names are current local metadata, not historical names as of the bar date.
    """
    try:
        with _connect() as con:
            row = con.execute(
                "SELECT name FROM instruments WHERE symbol = ?",
                [str(symbol).strip().upper()],
            ).fetchone()
    except (FileNotFoundError, duckdb.Error):
        return ""
    return str(row[0]).strip() if row and row[0] else ""


def _month_keys(start: str, end: str) -> list[str]:
    lo, hi = pd.to_datetime(start), pd.to_datetime(end)
    if lo > hi:
        raise ValueError("起始日期不能晚于结束日期")
    return pd.period_range(lo, hi, freq="M").strftime("%Y%m").tolist()


def _types_for_month(con, source: str, period: str, month: str,
                     symbols: list[str] | None, asset_type: str | None) -> list[str | None]:
    if asset_type:
        return [asset_type]
    kinds: set[str] = set()
    try:
        if symbols:
            kinds.update(str(r[0]) for r in con.execute(
                "SELECT DISTINCT asset_type FROM instruments WHERE symbol IN (SELECT * FROM UNNEST(?))",
                [symbols]).fetchall() if r[0])
        else:
            kinds.update(str(r[0]) for r in con.execute(
                "SELECT DISTINCT asset_type FROM instruments").fetchall() if r[0])
        kinds.update(str(r[0]) for r in con.execute(
            "SELECT DISTINCT asset_type FROM bar_partitions WHERE source=? AND period=? AND partition_month=?",
            [source, period, month]).fetchall() if r[0])
    except duckdb.CatalogException:
        return [None]
    return sorted(kinds) or [None]


def _read_month(con, source: str, period: str, month: str, start, end,
                symbols: list[str] | None, asset_type: str | None, *, query_only=False,
                symbols_only=False):
    partition = None
    if asset_type:
        try:
            row = con.execute("""SELECT file_path FROM bar_partitions
                WHERE source=? AND asset_type=? AND period=? AND partition_month=?""",
                [source, asset_type, period, month]).fetchone()
            partition = row[0] if row else None
        except duckdb.CatalogException:
            partition = None

    if partition:
        if not Path(partition).is_file():
            raise FileNotFoundError(f"LocalData 分片清单指向的文件不存在：{partition}")
        columns = "DISTINCT symbol" if symbols_only else ",".join(BAR_COLUMNS)
        sql = f"SELECT {columns} FROM read_parquet(?) WHERE source=? AND period=? AND trading_day BETWEEN ? AND ?"
        params: list[object] = [partition, source, period, start, end]
    else:
        columns = "DISTINCT b.symbol" if symbols_only else ",".join("b." + c for c in BAR_COLUMNS)
        sql = f"SELECT {columns} FROM bars b"
        if asset_type:
            sql += " LEFT JOIN instruments i ON i.symbol=b.symbol"
        sql += " WHERE b.source=? AND b.period=? AND b.trading_day BETWEEN ? AND ?"
        params = [source, period, start, end]
        if asset_type:
            sql += " AND coalesce(i.asset_type,'equity')=?"
            params.append(asset_type)

    if symbols:
        sql += " AND " + ("symbol" if partition else "b.symbol") + " IN (SELECT * FROM UNNEST(?))"
        params.append(symbols)
    if not symbols_only and source == 'T' and period == '1d':
        has_factors = asset_type in ('equity', None) and con.execute(
            "select count(*) from information_schema.tables where table_name='t_adj_factors'"
        ).fetchone()[0]
        if has_factors:
            sql = f'SELECT q.*, f.adj_factor FROM ({sql}) q LEFT JOIN t_adj_factors f USING(symbol,trading_day)'
        else:
            sql = f'SELECT q.*, NULL::DOUBLE AS adj_factor FROM ({sql}) q'
    if query_only:
        return sql, params
    try:
        return con.execute(sql, params).df()
    except duckdb.CatalogException as exc:
        if partition:
            raise
        # Support an empty/new LocalData directory while the legacy bars table is absent.
        if "bars" in str(exc).lower():
            return pd.DataFrame(columns=BAR_COLUMNS)
        raise


def _load_bars_with_connection(con, symbols: list[str] | None, period: str, start: str, end: str,
                               source: str, asset_type: str | None = None) -> pd.DataFrame:
    lo, hi = pd.to_datetime(start).date(), pd.to_datetime(end).date()
    frames: list[pd.DataFrame] = []
    for month in _month_keys(start, end):
        year, month_num = int(month[:4]), int(month[4:])
        month_start = pd.Timestamp(year=year, month=month_num, day=1).date()
        month_end = (pd.Timestamp(year=year, month=month_num, day=1) + pd.offsets.MonthEnd(0)).date()
        start_day, end_day = max(lo, month_start), min(hi, month_end)
        for kind in _types_for_month(con, source, period, month, symbols, asset_type):
            frame = _read_month(con, source, period, month, start_day, end_day, symbols, kind)
            if not frame.empty:
                frames.append(frame)
    if not frames:
        return pd.DataFrame(columns=BAR_COLUMNS + (["adj_factor"] if source == "T" and period == "1d" else []))
    bars = pd.concat(frames, ignore_index=True)
    return bars.drop_duplicates(subset=["symbol", "period", "timestamp", "source"], keep="first")


def load_bars(symbols: Iterable[str] | None, period: str, start: str, end: str,
              source: str, asset_type: str | None = None) -> pd.DataFrame:
    """Load only intersecting monthly shards and requested symbols/date range."""
    source = _validate_source(source)
    requested = sorted({str(s).strip().upper() for s in (symbols or []) if str(s).strip()}) or None
    con = _connect()
    try:
        return expand_daily_indicators(_restore_verified_units(
            _load_bars_with_connection(con, requested, period, start, end, source, asset_type)))
    finally:
        con.close()


def iter_bar_chunks(symbols: Iterable[str] | None, period: str, start: str, end: str,
                    source: str, asset_type: str | None = None, chunk_size: int = 50_000):
    """Stream globally time-ordered bars. Close the generator when stopping early.

    None selects all symbols; an explicitly empty iterable selects none.
    DuckDB sorts with disk spill; Python retains only one requested chunk.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    source = _validate_source(source)
    requested = None if symbols is None else sorted({str(s).strip().upper() for s in symbols})
    if requested == []:
        return
    months = _month_keys(start, end)
    lo, hi = pd.Timestamp(start).date(), pd.Timestamp(end).date()
    con = _connect()
    try:
        for month in months:
            first = pd.Timestamp(year=int(month[:4]), month=int(month[4:]), day=1)
            begin, finish = max(lo, first.date()), min(hi, (first + pd.offsets.MonthEnd()).date())
            queries, params = [], []
            for kind in _types_for_month(con, source, period, month, requested, asset_type):
                sql, values = _read_month(con, source, period, month, begin, finish,
                                          requested, kind, query_only=True)
                queries.append(sql)
                params.extend(values)
            combined = " UNION ALL ".join(queries)
            sql = f"""SELECT * FROM ({combined})
                QUALIFY row_number() OVER (PARTITION BY symbol,period,timestamp,source
                    ORDER BY imported_at DESC,import_batch DESC)=1
                ORDER BY timestamp,symbol"""
            con.execute(sql, params)
            names = [col[0] for col in con.description]
            while True:
                rows = con.fetchmany(chunk_size)
                if not rows:
                    break
                yield expand_daily_indicators(_restore_verified_units(
                    pd.DataFrame.from_records(rows, columns=names)))
    finally:
        con.close()


def list_daily_symbols(source: str, start: str, end: str, asset_type: str | None = None) -> list[str]:
    """List symbols with daily data; the equity filter is applied before any top-N cap."""
    source = _validate_source(source)
    months = _month_keys(start, end)
    lo, hi = pd.Timestamp(start).date(), pd.Timestamp(end).date()
    symbols: set[str] = set()
    with _connect() as con:
        for month in months:
            first = pd.Timestamp(year=int(month[:4]), month=int(month[4:]), day=1)
            begin, finish = max(lo, first.date()), min(hi, (first + pd.offsets.MonthEnd()).date())
            for kind in _types_for_month(con, source, "1d", month, None, asset_type):
                sql, params = _read_month(con, source, "1d", month, begin, finish, None, kind,
                                          query_only=True, symbols_only=True)
                symbols.update(symbol for (symbol,) in con.execute(sql, params).fetchall())
    return sorted(symbols)


def load_daily_panel(symbols: Iterable[str], start: str, end: str, source: str) -> pd.DataFrame:
    """Load requested daily bars; T index minutes can provide daily reference bars if needed."""
    source = _validate_source(source)
    requested = sorted({str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()})
    columns = ["datetime", "vt_symbol", "open", "high", "low", "close", "volume", "amount", "vwap", "volume_unit"] + list(DAILY_INDICATORS) + (["adj_factor"] if source == "T" else [])
    if not requested:
        return pd.DataFrame(columns=columns)

    daily = load_bars(requested, "1d", start, end, source)
    panel = pd.DataFrame(columns=["datetime", "vt_symbol", "open", "high", "low", "close", "volume", "amount"])
    if not daily.empty:
        panel = daily.rename(columns={"timestamp": "datetime", "symbol": "vt_symbol"})[
            ["datetime", "vt_symbol", "open", "high", "low", "close", "volume", "amount", "volume_unit"] + list(DAILY_INDICATORS) + (["adj_factor"] if source == "T" else [])
        ]
    if source == "T":
        minute = load_bars(requested, "1m", start, end, source, asset_type="index")
        if not minute.empty:
            minute_daily = minute.sort_values("timestamp").groupby(["symbol", "trading_day"], as_index=False).agg(
                datetime=("trading_day", "first"), vt_symbol=("symbol", "first"),
                open=("open", "first"), high=("high", "max"), low=("low", "min"),
                close=("close", "last"), volume=("volume", "sum"), amount=("amount", "sum"),
                volume_unit=("volume_unit", lambda values: values.iloc[0] if values.nunique()==1 else "mixed"),
            )[["datetime", "vt_symbol", "open", "high", "low", "close", "volume", "amount", "volume_unit"]]
            panel = minute_daily if panel.empty else pd.concat([panel, minute_daily], ignore_index=True)
            panel = panel.drop_duplicates(subset=["vt_symbol", "datetime"], keep="first")

    if panel.empty:
        return pd.DataFrame(columns=columns)
    panel["datetime"] = pd.to_datetime(panel["datetime"], errors="coerce")
    for field in ("open", "high", "low", "close", "volume", "amount"):
        panel[field] = pd.to_numeric(panel[field], errors="coerce")
    panel = panel.dropna(subset=["datetime", "vt_symbol", "open", "high", "low", "close"])
    panel["volume"] = panel["volume"].fillna(0.0)
    panel = _filter_close_outliers(panel, max_jump_ratio=120.0)
    panel["vwap"] = (panel["high"] + panel["low"] + panel["close"]) / 3.0
    for field in [*DAILY_INDICATORS, "adj_factor"]:
        if field not in panel:
            panel[field] = float("nan")
    return panel[columns].sort_values(["vt_symbol", "datetime"], kind="mergesort").reset_index(drop=True)


def _filter_close_outliers(panel: pd.DataFrame, *, max_jump_ratio: float) -> pd.DataFrame:
    """Apply the same conservative adjacent-close noise filter used by the DAT panel."""
    parts = []
    for _, group in panel.groupby("vt_symbol", sort=False):
        group = group.sort_values("datetime", kind="mergesort").reset_index(drop=True)
        close = pd.to_numeric(group["close"], errors="coerce")
        ratio = close / close.shift(1)
        keep = ratio.isna() | ((ratio >= 1.0 / max_jump_ratio) & (ratio <= max_jump_ratio))
        parts.append(group.loc[keep])
    return pd.concat(parts, ignore_index=True) if parts else panel
