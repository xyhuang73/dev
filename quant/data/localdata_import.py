"""Incremental Q/T source import into LocalData DuckDB.

This module keeps source rows separate by ``source`` and is intentionally
independent of QMT's XTQuant TCP service for local-file imports.
"""
from __future__ import annotations

import csv
import json
import os
import re
import uuid
import threading
from time import monotonic

_cancel_context = threading.local()

class ImportCancelled(BaseException):
    pass

def check_import_cancelled():
    event = getattr(_cancel_context, "event", None)
    if event is not None and event.is_set():
        raise ImportCancelled()

from datetime import date
from pathlib import Path
from typing import Any, Iterable

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
LOCALDATA_ROOT = Path(r"E:\03_back_test_data\LocalData")
DB_PATH = LOCALDATA_ROOT / "market.duckdb"
T_DAILY_ROOT = Path(r"E:\01_StockOrignData\A股数据_每日指标\每日指标")
T_DAILY_BASE = Path(r"E:\01_StockOrignData\A股数据_每日指标")
T_MINUTE_ROOT = Path(r"E:\01_StockOrignData\A股分钟数据\A股_分时数据_沪深\1分钟_按年汇总")
T_DELISTED_MINUTE_ROOT = T_MINUTE_ROOT.parent / "1分钟数据_已退市"
T_INDEX_MINUTE_ROOT = Path(r"E:\01_StockOrignData\A股分钟数据\A股_分时数据_指数\1分钟_按年汇总")
T_MARKET_STAT_MINUTE_ROOT = Path(r"E:\01_StockOrignData\A股分钟数据\市场统计指数_分时数据\1分钟_按年汇总")
T_SECTOR_MINUTE_ROOT = Path(r"E:\01_StockOrignData\A股分钟数据\行业概念板块_分时数据\1分钟_按年汇总")
STOCK_MASTER_FIELDS = (
    "TS代码", "股票代码", "股票名称", "地域", "所属行业", "股票全称", "英文全称", "拼音缩写",
    "市场类型", "交易所代码", "交易货币", "上市状态", "上市日期", "退市日期", "沪深港通标的",
    "实控人名称", "实控人企业性质",
)

_T_DAILY_MAP = {
    "开盘价": "open", "最高价": "high", "最低价": "low", "收盘价": "close",
    "成交量(手)": "volume", "成交额(千元)": "amount",
}
_T_MINUTE_MAP = {
    "开盘价": "open", "最高价": "high", "最低价": "low", "收盘价": "close",
    "成交量": "volume", "成交额": "amount",
}


def _connect() -> duckdb.DuckDBPyConnection:
    LOCALDATA_ROOT.mkdir(parents=True, exist_ok=True)
    (LOCALDATA_ROOT / "manifest").mkdir(exist_ok=True)
    (LOCALDATA_ROOT / "rejects").mkdir(exist_ok=True)
    con = duckdb.connect(str(DB_PATH))
    con.execute("""
        CREATE TABLE IF NOT EXISTS bars (
            symbol VARCHAR NOT NULL,
            period VARCHAR NOT NULL,
            timestamp TIMESTAMP NOT NULL,
            trading_day DATE NOT NULL,
            open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
            volume DOUBLE, amount DOUBLE,
            volume_unit VARCHAR NOT NULL,
            source VARCHAR NOT NULL,
            source_file VARCHAR NOT NULL,
            extras_json JSON,
            import_batch VARCHAR NOT NULL,
            imported_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
            PRIMARY KEY (symbol, period, timestamp, source)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS import_manifest (
            import_batch VARCHAR PRIMARY KEY,
            source VARCHAR NOT NULL,
            period VARCHAR NOT NULL,
            source_root VARCHAR NOT NULL,
            started_at TIMESTAMP NOT NULL,
            finished_at TIMESTAMP,
            files_seen BIGINT DEFAULT 0,
            files_ok BIGINT DEFAULT 0,
            rows_read BIGINT DEFAULT 0,
            rows_written BIGINT DEFAULT 0,
            rows_rejected BIGINT DEFAULT 0,
            requested_start DATE,
            requested_end DATE,
            artifact_path VARCHAR,
            status VARCHAR NOT NULL,
            message VARCHAR
        )
    """)
    con.execute("ALTER TABLE import_manifest ADD COLUMN IF NOT EXISTS requested_start DATE")
    con.execute("ALTER TABLE import_manifest ADD COLUMN IF NOT EXISTS requested_end DATE")
    con.execute("ALTER TABLE import_manifest ADD COLUMN IF NOT EXISTS artifact_path VARCHAR")
    con.execute("""CREATE TABLE IF NOT EXISTS bar_partitions (
        source VARCHAR NOT NULL, asset_type VARCHAR NOT NULL, period VARCHAR NOT NULL,
        partition_month VARCHAR NOT NULL, file_path VARCHAR NOT NULL,
        min_day DATE NOT NULL, max_day DATE NOT NULL, row_count BIGINT NOT NULL,
        symbol_count BIGINT NOT NULL, updated_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
        PRIMARY KEY(source,asset_type,period,partition_month)
    )""")
    con.execute("""
        CREATE TABLE IF NOT EXISTS instruments (
            symbol VARCHAR PRIMARY KEY, asset_type VARCHAR NOT NULL, exchange VARCHAR,
            name VARCHAR, source_code VARCHAR, metadata_json JSON,
            updated_at TIMESTAMP NOT NULL DEFAULT current_timestamp
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS trading_calendar (
            exchange VARCHAR NOT NULL, trading_day DATE NOT NULL, is_open BOOLEAN NOT NULL,
            previous_trading_day DATE, source VARCHAR NOT NULL, source_file VARCHAR NOT NULL,
            import_batch VARCHAR NOT NULL, imported_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
            PRIMARY KEY(exchange, trading_day, source)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS stock_master (
            symbol VARCHAR PRIMARY KEY,
            ts_code VARCHAR, stock_code VARCHAR, stock_name VARCHAR, region VARCHAR,
            industry VARCHAR, full_name VARCHAR, english_name VARCHAR, pinyin VARCHAR,
            market_type VARCHAR, exchange_code VARCHAR, currency VARCHAR,
            listing_status VARCHAR, listing_date DATE, delisting_date DATE,
            connect_target VARCHAR, controller_name VARCHAR, controller_enterprise_type VARCHAR,
            raw_json JSON, source VARCHAR NOT NULL, source_file VARCHAR NOT NULL,
            updated_at TIMESTAMP NOT NULL DEFAULT current_timestamp
        )
    """)
    # Backfill old rows without instrument metadata as equities. Explicit non-equity
    # imports register instruments in the same transaction, so they are not mislabeled.
    con.execute("""INSERT INTO instruments(symbol,asset_type,updated_at)
        SELECT DISTINCT b.symbol,'equity',current_timestamp FROM bars b
        WHERE NOT EXISTS (SELECT 1 FROM instruments i WHERE i.symbol=b.symbol)""")
    from quant.data.localdata_indicators import indicator_sql
    con.execute("CREATE OR REPLACE VIEW daily_indicators AS SELECT *, " + indicator_sql() + " FROM bars WHERE period='1d'")
    return con


def _norm_symbol(value: Any) -> str:
    if value is None or pd.isna(value):
        raise ValueError("证券代码为空")
    raw = str(value).strip().upper().replace("_", ".")
    if re.fullmatch(r"\d+\.0", raw):
        raw = raw[:-2].zfill(6)
    prefix = re.fullmatch(r"(SH|SZ|BJ)(\d{6})", raw)
    if prefix:
        raw = f"{prefix.group(2)}.{prefix.group(1)}"
    if re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", raw):
        return raw
    m = re.fullmatch(r"(SH|SZ|BJ)?(\d{6})(\.(SH|SZ|BJ))?", raw)
    if not m:
        raise ValueError(f"无法识别证券代码: {value!r}")
    market = m.group(1) or m.group(4)
    code = m.group(2)
    if not market:
        market = "SH" if code.startswith(("5", "6", "9")) else "SZ"
    return f"{code}.{market}"


def _norm_index_symbol(value: Any, name: str = "") -> str:
    """Normalize index codes with explicit Shanghai/Shenzhen mappings."""
    raw = str(value or "").strip().upper()
    raw = raw.removeprefix("SH").removeprefix("SZ")
    raw = raw.split(".")[0].zfill(6)
    if raw.startswith("399"):
        return f"{raw}.SZ"
    if raw.startswith(("000", "880")):
        return f"{raw}.SH"
    raise ValueError(f"指数代码缺少明确市场映射: {value!r} {name}")


def _register_instrument(con: duckdb.DuckDBPyConnection, symbol: str, asset_type: str,
                         *, name: str = "", exchange: str = "", source_code: str = "",
                         metadata: dict[str, Any] | None = None) -> None:
    con.execute("""INSERT OR REPLACE INTO instruments
        (symbol,asset_type,exchange,name,source_code,metadata_json,updated_at)
        VALUES (?,?,?,?,?,?,current_timestamp)""",
        [symbol, asset_type, exchange or None, name or None, source_code or None,
         json.dumps(metadata or {}, ensure_ascii=False, default=str)])


def import_index_member_snapshots(root: Path, progress=None) -> dict:
    """Import complete CNIndex snapshots offline, independent of bar date/symbol filters."""
    paths = sorted(p for p in root.iterdir() if p.is_file() and
                   re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)\.csv", p.name, re.I))
    if not paths:
        raise FileNotFoundError(f"未找到指数样本 CSV（如 399101.SZ.csv）：{root}")
    rows = []
    for n, path in enumerate(paths, 1):
        check_import_cancelled()
        index = path.stem.upper()
        seen = set()
        sample_date = None
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if not {"股票代码", "股票名称", "样本日期"} <= set(reader.fieldnames or []):
                raise ValueError(f"{path.name} 缺少股票代码、股票名称或样本日期")
            for row in reader:
                code, name, day = ((row.get(k) or "").strip() for k in ("股票代码", "股票名称", "样本日期"))
                if not code or not name or code in seen or (sample_date and sample_date != day):
                    raise ValueError(f"{path.name} 第 {reader.line_num} 行：成分缺失、重复或样本日期不一致")
                if sample_date is None:
                    try:
                        date.fromisoformat(day)
                    except ValueError as exc:
                        raise ValueError(f"{path.name} 无效样本日期：{day!r}") from exc
                    sample_date = day
                seen.add(code)
                rows.append((index, day, code, name, str(path)))
        if not seen:
            raise ValueError(f"{path.name} 样本为空，未覆盖已有名单")
        if progress and (n % 25 == 0 or n == len(paths)):
            progress(f"指数股票列表：已读取 {n}/{len(paths)} 个快照（按文件样本日，不按转换区间筛选）")

    frame = pd.DataFrame(rows, columns=["index_symbol", "sample_date", "member_code", "member_name", "source_file"])
    con = _connect()
    try:
        con.register("incoming_index_members", frame)
        con.execute("BEGIN TRANSACTION")
        con.execute("""CREATE TABLE IF NOT EXISTS index_member_snapshots (
            index_symbol VARCHAR NOT NULL, sample_date DATE NOT NULL, member_code VARCHAR NOT NULL,
            member_name VARCHAR NOT NULL, source_file VARCHAR NOT NULL, source VARCHAR NOT NULL,
            PRIMARY KEY(index_symbol, sample_date, member_code))""")
        con.execute("""DELETE FROM index_member_snapshots USING
            (SELECT DISTINCT index_symbol, sample_date::DATE AS sample_date FROM incoming_index_members) s
            WHERE index_member_snapshots.index_symbol=s.index_symbol AND index_member_snapshots.sample_date=s.sample_date""")
        con.execute("""INSERT INTO index_member_snapshots
            SELECT index_symbol, sample_date::DATE, member_code, member_name, source_file, 'CNINDEX'
            FROM incoming_index_members""")
        check_import_cancelled()
        con.commit()
    finally:
        con.close()  # Rolls back any uncommitted replacement on error/cancellation.
    return {"rows_written": len(rows), "files": len(paths), "database": str(DB_PATH)}


def import_t_stock_master(path: Path = T_DAILY_BASE / "股票列表.csv") -> dict[str, int | str]:
    """Import the T security master while preserving all requested fields."""
    if not path.is_file():
        raise FileNotFoundError(f"未找到股票列表：{path}")
    # Numeric YYYYMMDD must not be interpreted as nanoseconds since 1970.
    frame = _read_source_table(path, dtype={"TS代码": str, "股票代码": str, "上市日期": str, "退市日期": str})
    missing = sorted(set(STOCK_MASTER_FIELDS) - set(frame.columns))
    if missing:
        raise ValueError(f"股票列表缺少字段：{', '.join(missing)}")
    con = _connect()
    try:
        for rec in frame.loc[:, STOCK_MASTER_FIELDS].to_dict("records"):
            check_import_cancelled()
            symbol = _norm_symbol(rec["TS代码"])
            metadata = {k: (None if pd.isna(v) else v.item() if hasattr(v, "item") else v)
                        for k, v in rec.items()}
            exchange = str(rec.get("交易所代码") or "")
            name = str(rec.get("股票名称") or "")
            _register_instrument(con, symbol, "equity", name=name, exchange=exchange,
                                 source_code=str(rec.get("股票代码") or ""), metadata=metadata)
            def field(value: Any) -> str | None:
                return None if value is None or pd.isna(value) else str(value).strip()
            def date_field(value: Any) -> Any:
                parsed = pd.to_datetime(value, errors="coerce")
                return None if pd.isna(parsed) else parsed.date()
            con.execute("""INSERT OR REPLACE INTO stock_master
                (symbol,ts_code,stock_code,stock_name,region,industry,full_name,english_name,pinyin,
                 market_type,exchange_code,currency,listing_status,listing_date,delisting_date,
                 connect_target,controller_name,controller_enterprise_type,raw_json,source,source_file)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'T',?)""",
                [symbol, field(rec["TS代码"]), field(rec["股票代码"]), field(rec["股票名称"]),
                 field(rec["地域"]), field(rec["所属行业"]), field(rec["股票全称"]), field(rec["英文全称"]),
                 field(rec["拼音缩写"]), field(rec["市场类型"]), field(rec["交易所代码"]), field(rec["交易货币"]),
                 field(rec["上市状态"]), date_field(rec["上市日期"]), date_field(rec["退市日期"]),
                 field(rec["沪深港通标的"]), field(rec["实控人名称"]), field(rec["实控人企业性质"]),
                 json.dumps(metadata, ensure_ascii=False, default=str), str(path)])
        return {"instruments": len(frame), "path": str(path)}
    finally:
        con.close()


def import_t_trading_calendar(path: Path = T_DAILY_BASE / "交易日历.csv") -> dict[str, int | str]:
    if not path.is_file():
        raise FileNotFoundError(f"未找到交易日历：{path}")
    frame = _read_source_table(path, dtype=str)
    required = {"交易所", "日期", "是否交易", "上一个交易日"}
    if not required.issubset(frame.columns):
        raise ValueError(f"交易日历缺少字段：{', '.join(sorted(required-set(frame.columns)))}")
    batch = uuid.uuid4().hex
    con = _connect()
    try:
        con.execute("INSERT INTO import_manifest(import_batch,source,period,source_root,started_at,status,message) VALUES (?,?,?, ?,current_timestamp,'running','T trading calendar')",
                    [batch, "T", "calendar", str(path)])
        rows = []
        for rec in frame.to_dict("records"):
            check_import_cancelled()
            day = pd.to_datetime(rec["日期"], errors="coerce")
            if pd.isna(day):
                continue
            prev = pd.to_datetime(rec["上一个交易日"], errors="coerce")
            is_open = str(rec["是否交易"]).strip() in {"交易", "1", "True", "true"}
            rows.append((str(rec["交易所"]).strip().upper(), day.date(), is_open,
                         None if pd.isna(prev) else prev.date(), "T", str(path), batch))
        con.executemany("""INSERT OR REPLACE INTO trading_calendar
            (exchange,trading_day,is_open,previous_trading_day,source,source_file,import_batch)
            VALUES (?,?,?,?,?,?,?)""", rows)
        con.execute("UPDATE import_manifest SET finished_at=current_timestamp,files_seen=1,files_ok=1,rows_read=?,rows_written=?,status='completed' WHERE import_batch=?",
                    [len(frame), len(rows), batch])
        return {"rows_written": len(rows), "path": str(path), "batch": batch}
    finally:
        con.close()


def _read_source_table(path: Path, **kwargs: Any) -> pd.DataFrame:
    """Read user-selected CSV or Excel source files by extension."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path, encoding="utf-8-sig", **kwargs)
    if suffix in {".xls", ".xlsx", ".xlsm"}:
        return pd.read_excel(path, **kwargs)
    raise ValueError(f"不支持的表格格式：{path.suffix}（请选择 CSV/XLS/XLSX）")


def _t_file_symbol(path: Path, period: str) -> str:
    """Best-effort symbol lookup for the one-symbol-per-file T exports."""
    try:
        return _norm_symbol(path.stem)
    except ValueError:
        col = "股票代码" if period == "1d" else "代码"
        sample = pd.read_csv(path, usecols=[col], encoding="utf-8-sig", nrows=1)
        return _norm_symbol(sample.iloc[0][col])


def _float_or_none(value: Any) -> float | None:
    if value is None or pd.isna(value) or str(value).strip() == "":
        return None
    return float(value)


def _upsert_rows(con: duckdb.DuckDBPyConnection, rows: list[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    columns = ["symbol", "period", "timestamp", "trading_day", "open", "high", "low", "close",
               "volume", "amount", "volume_unit", "source", "source_file", "extras_json", "import_batch"]
    frame = pd.DataFrame.from_records(rows, columns=columns)
    # Preserve the old last-row-wins semantics within each input chunk.
    frame = frame.drop_duplicates(["symbol", "period", "timestamp", "source"], keep="last")
    con.register("_incoming_bars", frame)
    try:
        con.execute("""
        INSERT OR REPLACE INTO bars
        (symbol, period, timestamp, trading_day, open, high, low, close,
         volume, amount, volume_unit, source, source_file, extras_json, import_batch)
        SELECT * FROM _incoming_bars
        """)
    finally:
        con.unregister("_incoming_bars")
    return len(rows)


def _import_t_csv(con: duckdb.DuckDBPyConnection, path: Path, period: str, batch: str, start: str | None, end: str | None,
                  chunk_size: int = 100_000) -> tuple[int, int]:
    cols = _T_DAILY_MAP if period == "1d" else _T_MINUTE_MAP
    time_col = "交易日期" if period == "1d" else "时间"
    code_col = "股票代码" if period == "1d" else "代码"
    rows_read = rows_written = 0
    rel = str(path)
    for chunk in pd.read_csv(path, encoding="utf-8-sig", chunksize=chunk_size, low_memory=False):
        check_import_cancelled()
        out: list[tuple[Any, ...]] = []
        rows_read += len(chunk)
        dates = pd.to_datetime(chunk[time_col].astype(str), format="mixed", errors="coerce")
        mask = dates.notna()
        if start:
            mask &= dates >= pd.Timestamp(start)
        if end:
            mask &= dates < pd.Timestamp(end) + pd.Timedelta(days=1)
        chunk = chunk.loc[mask].copy()
        chunk[time_col] = dates.loc[mask]
        for rec in chunk.to_dict(orient="records"):
            check_import_cancelled()
            try:
                symbol = _norm_symbol(rec[code_col])
                ts = pd.to_datetime(rec[time_col], errors="raise").to_pydatetime()
                day = ts.date()
                day_s = day.strftime("%Y%m%d")
                if start and day_s < start or end and day_s > end:
                    continue
                extras = {str(k): (None if pd.isna(v) else v.item() if hasattr(v, "item") else v)
                          for k, v in rec.items() if k not in {code_col, time_col} and k not in cols}
                amount = _float_or_none(rec.get("成交额(千元)" if period == "1d" else "成交额"))
                # Keep observed source units in extras; canonical amount is CNY.
                if amount is not None and period == "1d":
                    amount *= 1000.0
                out.append((symbol, period, ts, day,
                            _float_or_none(rec.get("开盘价")), _float_or_none(rec.get("最高价")),
                            _float_or_none(rec.get("最低价")), _float_or_none(rec.get("收盘价")),
                            _float_or_none(rec.get("成交量(手)" if period == "1d" else "成交量")),
                            amount, "lots", "T", rel,
                            json.dumps(extras, ensure_ascii=False, default=str), batch))
            except Exception as exc:  # bad rows are isolated; batch continues
                continue
        rows_written += _upsert_rows(con, out)
    return rows_read, rows_written


def import_t_daily(start: str | None = None, end: str | None = None,
                   root: Path = T_DAILY_ROOT, progress=None, max_symbols: int | None = None,
                   selected_symbols: set[str] | None = None, stock_progress=None,
                   skip_existing: bool = False, import_master: bool = True,
                   import_calendar: bool = True) -> dict[str, Any]:
    result = _import_t_tree(root, "1d", start, end, progress, max_symbols, selected_symbols,
                            stock_progress, skip_existing=skip_existing)
    if import_master:
        master = import_t_stock_master()
        result["instruments"] = master["instruments"]
    if import_calendar:
        calendar = import_t_trading_calendar()
        result["calendar_rows"] = calendar["rows_written"]
    return result


def validate_minute_path(kind, path, start=None, end=None):
    groups = {"t_equity_minute": ("A股_分时数据_沪深", "沪深股票"),
              "t_index_minute": ("大盘指数", "A股_分时数据_指数"),
              "market_stat": ("市场统计指数", "市场统计指数_分时数据"),
              "sector": ("行业概念板块", "行业概念板块_分时数据")}
    if kind == "t_delisted_minute":
        kind = "t_equity_minute"
    if kind not in groups:
        return
    folder = Path(path).resolve()
    for category, names in groups.items():
        if category != kind and set(folder.parts).intersection(names):
            raise ValueError(f"分钟数据类别与目录不符，请选择{groups[kind][0]}目录：{folder}")
    if start and end and re.fullmatch(r"\d{4}_1min", folder.name):
        if folder.name[:4] != str(start)[:4] or folder.name[:4] != str(end)[:4]:
            raise ValueError("年度目录与转换区间不符，跨年请选按年汇总父目录")


def import_t_minute(year: int, start: str | None = None, end: str | None = None,
                    root: Path = T_MINUTE_ROOT, progress=None, max_symbols: int | None = None,
                    selected_symbols: set[str] | None = None, stock_progress=None,
                    skip_existing: bool = False, *, engine: str | None = None,
                    workers: int | None = None) -> dict[str, Any]:
    folder = root if re.fullmatch(r"\d{4}_1min", root.name) else root / f"{year}_1min"
    validate_minute_path("t_equity_minute", folder, year, year)
    year_start = f"{year}0101"
    year_end = f"{year}1231"
    bounded_start = max(start, year_start) if start else year_start
    bounded_end = min(end, year_end) if end else year_end
    engine = engine or os.environ.get('LOCALDATA_MINUTE_ENGINE', 'legacy')
    if engine not in {'cpu', 'legacy'}:
        raise ValueError('正式导入仅支持 cpu/legacy；GPU 请使用隔离对照脚本')
    if engine == 'cpu' and max_symbols is None:
        from .minute_fast import run
        result = run(folder, bounded_start, bounded_end, progress, selected_symbols, stock_progress,
                     skip_existing, workers or int(os.environ.get('LOCALDATA_MINUTE_WORKERS', '2')), 'cpu')
        if result is not None:
            return result
    elif engine == "cpu" and progress:
        progress("设置了前 N 个标的，使用兼容引擎保持原选股顺序")
    return _import_t_tree(folder, "1m", bounded_start, bounded_end, progress, max_symbols, selected_symbols,
                          stock_progress, skip_existing=skip_existing)


def import_t_delisted_minutes(start: str, end: str, root: Path = T_DELISTED_MINUTE_ROOT,
                              progress=None, max_symbols=None, stock_progress=None, workers=2):
    """Discover cross-year equity archives; fill missing minutes, never replace quotes."""
    if not start or not end or pd.Timestamp(start) > pd.Timestamp(end):
        raise ValueError('请指定有效的转换起止日期')
    root = Path(root)
    validate_minute_path("t_delisted_minute", root)
    files = sorted(p for p in root.rglob('*.csv')
                   if re.fullmatch(r'(sh|sz|bj)\d{6}', p.stem, re.I))
    if not files:
        raise FileNotFoundError(f'未找到退市分钟 CSV（如 sz000005.csv）：{root}')
    if max_symbols:
        allowed = set(sorted({p.stem.lower() for p in files})[:max_symbols])
        files = [p for p in files if p.stem.lower() in allowed]
    if progress:
        progress(f'退市分钟补缺：发现 {len(files)} 个文件，区间 {start} 至 {end}；保留已有行情')
    from .minute_fast import run
    return run(root, start, end, progress, None, stock_progress, False, workers, 'cpu',
               files=files, fill_only=True)


def discover_t_minute_years(root: Path = T_MINUTE_ROOT) -> list[int]:
    """Discover extracted annual folders; newly added years require no code change."""
    years = []
    for path in root.glob("*_1min"):
        match = re.fullmatch(r"(\d{4})_1min", path.name)
        if match and path.is_dir():
            years.append(int(match.group(1)))
    return sorted(set(years))


def _months_between(start: str, end: str) -> list[str]:
    lo, hi = pd.to_datetime(start), pd.to_datetime(end)
    if lo > hi:
        raise ValueError("起始日期不能晚于终止日期")
    return [value.strftime("%Y%m") for value in pd.period_range(lo, hi, freq="M")]


def _fully_covered_symbols(source: str, asset_type: str, period: str,
                           start: str, end: str) -> set[str]:
    """Find symbols present in every monthly shard intersecting the request.

    Coverage is intentionally evaluated at this pipeline's monthly shard
    granularity. Such source files can be skipped before OHLCV parsing; if any
    requested month is absent, the file is parsed and normal deduplication
    merges it with existing rows.
    """
    months = _months_between(start, end)
    con = _connect()
    try:
        catalog = dict(con.execute("""SELECT partition_month,file_path FROM bar_partitions
            WHERE source=? AND asset_type=? AND period=? AND partition_month IN (SELECT * FROM UNNEST(?))""",
            [source, asset_type, period, months]).fetchall())
        covered: set[str] | None = None
        for month in months:
            symbols: set[str] = set()
            path = catalog.get(month)
            if path and Path(path).is_file():
                symbols.update(row[0] for row in con.execute(
                    "SELECT DISTINCT symbol FROM read_parquet(?)", [path]).fetchall())
            month_start = date(int(month[:4]), int(month[4:]), 1)
            month_end = (pd.Timestamp(month_start) + pd.offsets.MonthEnd(0)).date()
            symbols.update(row[0] for row in con.execute("""SELECT DISTINCT b.symbol FROM bars b
                LEFT JOIN instruments i ON i.symbol=b.symbol
                WHERE b.source=? AND b.period=? AND coalesce(i.asset_type,'equity')=?
                  AND b.trading_day BETWEEN ? AND ?""",
                [source, period, asset_type, month_start, month_end]).fetchall())
            covered = symbols if covered is None else covered.intersection(symbols)
            if not covered:
                return set()
        return covered or set()
    finally:
        con.close()


def _profile_minute_files(root: Path, lo: date, hi: date):
    """Collect code CSVs in annual, historical or daily trees, ignoring ZIPs."""
    files = []
    for folder, dirs, names in os.walk(root):
        check_import_cancelled()
        parent = Path(folder)
        day = None
        match = re.fullmatch(r"(\d{4}|\d{8})_1min", parent.name, re.I)
        if match:
            stamp = match[1]
            if len(stamp) == 8:
                day = date.fromisoformat(stamp)
            if not lo.year <= int(stamp[:4]) <= hi.year or (day and not lo <= day <= hi):
                dirs.clear()
                continue
        dirs.sort()
        files.extend((parent / name, day) for name in sorted(names)
                     if re.fullmatch(r"\d{6}(?:_.*)?\.csv", name, re.I))
    return files


def _profile_days_present(con, asset_type, lo, hi):
    # A month with some published records may still be missing later daily files.
    covered = set(con.execute("""
        SELECT DISTINCT b.symbol, b.trading_day FROM bars b JOIN instruments i USING(symbol)
        WHERE b.source='T' AND b.period='1m' AND i.asset_type=? AND b.trading_day BETWEEN ? AND ?
    """, [asset_type, lo, hi]).fetchall())
    paths = con.execute("""SELECT file_path FROM bar_partitions WHERE source='T'
        AND period='1m' AND asset_type=? AND partition_month BETWEEN ? AND ?""",
        [asset_type, lo.strftime("%Y%m"), hi.strftime("%Y%m")]).fetchall()
    for (path,) in paths:
        check_import_cancelled()
        if path and Path(path).is_file():
            covered.update(con.execute("""SELECT DISTINCT symbol, CAST(trading_day AS DATE)
                FROM read_parquet(?) WHERE trading_day BETWEEN ? AND ?""", [path, lo, hi]).fetchall())
    return covered


def import_t_non_equity_minute(start: str, end: str, asset_type: str,
                                progress=None, max_symbols: int | None = None, stock_progress=None,
                                skip_existing: bool = False, root: Path | None = None) -> dict[str, Any]:
    """Import index/market-stat/sector minute profiles from annual folders or nested profile CSVs."""
    roots = {
        "index": T_INDEX_MINUTE_ROOT,
        "market_stat": T_MARKET_STAT_MINUTE_ROOT,
        "sector": T_SECTOR_MINUTE_ROOT,
    }
    if asset_type not in roots:
        raise ValueError(f"不支持的非股票标的类型：{asset_type}")
    root = root or roots[asset_type]
    validate_minute_path("t_index_minute" if asset_type == "index" else asset_type, root, start, end)
    lo, hi = pd.to_datetime(start), pd.to_datetime(end)
    if lo > hi:
        raise ValueError("起始日期不能晚于终止日期")
    if asset_type in {"market_stat", "sector"}:
        if progress:
            progress(f"递归扫描分钟 CSV：{root}")
        files = _profile_minute_files(root, lo.date(), hi.date())
        years = sorted({day.year if day else int(path.parent.name[:4])
                        for path, day in files if day or re.fullmatch(r"\d{4}_1min", path.parent.name)})
        if files and not years:
            years = list(range(lo.year, hi.year + 1))
    else:
        if re.fullmatch(r"\d{4}_1min", root.name):
            folder_year = int(root.name[:4])
            folders = [(folder_year, root)] if lo.year <= folder_year <= hi.year else []
        else:
            folders = [(y, root / f"{y}_1min") for y in discover_t_minute_years(root)
                       if lo.year <= y <= hi.year]
        years = [year for year, _ in folders]
        if not years:
            raise FileNotFoundError(f"{root} 下未找到覆盖 {lo.year}~{hi.year} 的 *_1min 年目录")
        files = [(p, None) for _, folder in folders for p in sorted(folder.glob("*.csv"))]
    if not files:
        raise FileNotFoundError(f"未找到分钟 CSV：{root}")
    batch = uuid.uuid4().hex
    con = _connect()
    con.execute("INSERT INTO import_manifest(import_batch,source,period,source_root,started_at,requested_start,requested_end,status) VALUES (?,?,?,?,current_timestamp,?,?,'running')",
                [batch, "T", "1m", str(root), lo.date(), hi.date()])
    read_n = written_n = files_ok = processed = rows_rejected = 0
    selected_symbols: set[str] = set()
    skipped_files = 0
    rejects: list[str] = []
    try:
        covered_days = (_profile_days_present(con, asset_type, lo.date(), hi.date())
                        if skip_existing and any(day for _, day in files) else set())
        covered_symbols = (_fully_covered_symbols("T", asset_type, "1m", start, end)
                           if skip_existing and any(day is None for _, day in files) else set())
        for ix, (path, file_day) in enumerate(files, 1):
            check_import_cancelled()
            # Filenames are e.g. 000300_2021.csv; index identity uses explicit market mapping.
            stem_code = path.stem.split("_")[0]
            try:
                symbol = (_norm_index_symbol(stem_code) if asset_type == "index" else
                          f"{stem_code.zfill(6)}.{ 'MKT' if asset_type == 'market_stat' else 'SEC' }")
                if max_symbols is not None and symbol not in selected_symbols and len(selected_symbols) >= max_symbols:
                    continue
                if ((symbol, file_day) in covered_days if file_day else symbol in covered_symbols):
                    skipped_files += 1
                    selected_symbols.add(symbol)
                    continue
                chunks = pd.read_csv(path, encoding="utf-8-sig", chunksize=100_000, low_memory=False)
                file_rows_written = 0
                name = ""
                for chunk in chunks:
                    check_import_cancelled()
                    rows = []
                    chunk["时间"] = pd.to_datetime(chunk["时间"], errors="coerce", format="mixed")
                    for rec in chunk.to_dict("records"):
                        check_import_cancelled()
                        read_n += 1
                        try:
                            ts = rec["时间"]
                            if pd.isna(ts):
                                rows_rejected += 1
                                continue
                            day = ts.date()
                            if day < lo.date() or day > hi.date():
                                continue
                            name = str(rec.get("名称") or name)
                            rows.append((symbol, "1m", ts.to_pydatetime(), day,
                                _float_or_none(rec.get("开盘价")), _float_or_none(rec.get("最高价")),
                                _float_or_none(rec.get("最低价")), _float_or_none(rec.get("收盘价")),
                                _float_or_none(rec.get("成交量")), _float_or_none(rec.get("成交额")),
                                "source_unit", "T", str(path), json.dumps({k:v for k,v in rec.items()
                                  if k not in {"时间","代码","名称","开盘价","最高价","最低价","收盘价","成交量","成交额"}},
                                  ensure_ascii=False, default=str), batch))
                        except Exception:
                            rows_rejected += 1
                            continue
                    chunk_written = _upsert_rows(con, rows)
                    written_n += chunk_written
                    file_rows_written += chunk_written
                if file_rows_written:
                    _register_instrument(con, symbol, asset_type, name=name,
                                         exchange="SH/SZ" if asset_type == "index" else "", source_code=stem_code)
                    selected_symbols.add(symbol)
                    if stock_progress:
                        stock_progress(len(selected_symbols), max_symbols or len(selected_symbols))
                files_ok += 1
            except Exception as exc:
                rejects.append(f"{path}: {type(exc).__name__}: {exc}")
            processed += 1
            if progress and (ix == 1 or ix % 25 == 0 or ix == len(files)):
                progress(f"T {asset_type} 1m: 文件 {ix}/{len(files)}，写入 {written_n:,} 行")
        status = "completed" if not rejects else "completed_with_rejects"
        con.execute("UPDATE import_manifest SET finished_at=current_timestamp,files_seen=?,files_ok=?,rows_read=?,rows_written=?,rows_rejected=?,status=?,message=? WHERE import_batch=?",
                    [processed, files_ok, read_n, written_n, rows_rejected, status,
                     "\n".join(rejects[:100]) or None, batch])
        if rejects:
            (LOCALDATA_ROOT / "rejects" / f"{batch}.log").write_text("\n".join(rejects), encoding="utf-8")
        return {"batch": batch, "files": processed, "files_ok": files_ok, "rows_read": read_n,
                "rows_written": written_n, "rows_rejected": rows_rejected, "rejects": len(rejects), "status": status,
                "asset_type": asset_type, "years": years, "database": str(DB_PATH),
                "skipped_existing": skipped_files}
    finally:
        con.close()


def _import_t_tree(root: Path, period: str, start: str | None, end: str | None, progress=None,
                   max_symbols: int | None = None,
                   selected_symbols: set[str] | None = None, stock_progress=None,
                   skip_existing: bool = False) -> dict[str, Any]:
    files = sorted(root.glob("*.csv"))
    if not files:
        raise FileNotFoundError(f"未找到 CSV: {root}")
    batch = uuid.uuid4().hex
    con = _connect()
    con.execute("INSERT INTO import_manifest(import_batch,source,period,source_root,started_at,requested_start,requested_end,status) VALUES (?,?,?,?,current_timestamp,?,?,'running')",
                [batch, "T", period, str(root), pd.to_datetime(start).date() if start else None,
                 pd.to_datetime(end).date() if end else None])
    total_read = total_written = files_ok = processed = 0
    selected_symbols = selected_symbols if selected_symbols is not None else set()
    covered_symbols = (_fully_covered_symbols("T", "equity", period, start, end)
                       if skip_existing and start and end else set())
    batch_symbols: set[str] = set()
    skipped_files = 0
    rejects: list[str] = []
    try:
        for ix, path in enumerate(files, 1):
            check_import_cancelled()
            try:
                file_symbol = _t_file_symbol(path, period)
            except Exception:
                file_symbol = ""
            if max_symbols is not None and len(selected_symbols) >= max_symbols and file_symbol not in selected_symbols:
                continue
            if max_symbols == 0:
                break
            if file_symbol and file_symbol in covered_symbols:
                skipped_files += 1
                selected_symbols.add(file_symbol)
                if progress and (skipped_files == 1 or skipped_files % 100 == 0):
                    progress(f"跳过已覆盖标的：{skipped_files} 个")
                continue
            processed += 1
            try:
                read_n, write_n = _import_t_csv(con, path, period, batch, start, end)
                total_read += read_n
                total_written += write_n
                files_ok += 1
                if write_n and file_symbol:
                    selected_symbols.add(file_symbol)
                    batch_symbols.add(file_symbol)
                    _register_instrument(con, file_symbol, "equity")
                    if stock_progress:
                        stock_progress(len(batch_symbols), max_symbols or len(batch_symbols))
            except Exception as exc:
                rejects.append(f"{path}: {exc}")
            if progress and (ix == 1 or ix % 100 == 0 or ix == len(files)):
                progress(f"T {period}: 文件 {ix}/{len(files)}，读取 {total_read:,} 行，写入 {total_written:,} 行")
        status = "completed" if not rejects else "completed_with_rejects"
        con.execute("UPDATE import_manifest SET finished_at=current_timestamp,files_seen=?,files_ok=?,rows_read=?,rows_written=?,rows_rejected=?,status=?,message=? WHERE import_batch=?",
            [processed, files_ok, total_read, total_written, total_read-total_written, status,
                     "\n".join(rejects[:100]) or None, batch])
        if rejects:
            rej = LOCALDATA_ROOT / "rejects" / f"{batch}.log"
            rej.write_text("\n".join(rejects), encoding="utf-8")
        return {"batch": batch, "files": processed, "files_ok": files_ok,
                "rows_read": total_read, "rows_written": total_written, "rejects": len(rejects),
                "symbols": sorted(selected_symbols), "database": str(DB_PATH), "status": status,
                "skipped_existing": skipped_files}
    finally:
        con.close()


def import_q_daily(datadir: Path, start: str | None = None, end: str | None = None,
                   progress=None, max_symbols: int | None = None,
                   selected_symbols: set[str] | None = None, stock_progress=None,
                   skip_existing: bool = False) -> dict[str, Any]:
    """Import verified QMT daily DAT files through the repository's validated parser."""
    from BackTest.factor_local_datadir_panel import _parse_single_dat

    files = sorted(datadir.glob("**/86400/*.DAT"))
    if not files:
        raise FileNotFoundError(f"未找到 QMT 日线 DAT: {datadir}")
    batch = uuid.uuid4().hex
    con = _connect()
    rows_written = files_ok = processed = 0
    selected_symbols = selected_symbols if selected_symbols is not None else set()
    covered_symbols = (_fully_covered_symbols("Q", "equity", "1d", start, end)
                       if skip_existing and start and end else set())
    skipped_files = 0
    batch_symbols: set[str] = set()
    try:
        con.execute("INSERT INTO import_manifest(import_batch,source,period,source_root,started_at,requested_start,requested_end,status) VALUES (?,?,?,?,current_timestamp,?,?,'running')",
                    [batch, "Q", "1d", str(datadir), pd.to_datetime(start).date() if start else None,
                     pd.to_datetime(end).date() if end else None])
        for ix, path in enumerate(files, 1):
            check_import_cancelled()
            market = path.parent.parent.name.upper()
            if market not in {"SH", "SZ", "BJ"}:
                continue
            symbol = f"{path.stem}.{market}"
            if max_symbols == 0:
                break
            if max_symbols is not None and len(selected_symbols) >= max_symbols and symbol not in selected_symbols:
                continue
            if symbol in covered_symbols:
                skipped_files += 1
                selected_symbols.add(symbol)
                continue
            processed += 1
            parsed = _parse_single_dat(path, symbol)
            rows: list[tuple[Any, ...]] = []
            for r in parsed:
                check_import_cancelled()
                ts = r["datetime"]
                day = ts.date()
                day_s = day.strftime("%Y%m%d")
                if start and day_s < start or end and day_s > end:
                    continue
                rows.append((symbol, "1d", ts, day, r.get("open"), r.get("high"), r.get("low"),
                             r.get("close"), r.get("volume"), None, ("lots" if symbol in {"600000.SH", "600004.SH", "600006.SH"} else "source_unit"), "Q", str(path), None, batch))
            if rows:
                rows_written += _upsert_rows(con, rows)
                _register_instrument(con, symbol, "equity", exchange=market,
                                     source_code=path.stem)
                files_ok += 1
                selected_symbols.add(symbol)
                batch_symbols.add(symbol)
                if stock_progress:
                    stock_progress(len(batch_symbols), max_symbols or len(batch_symbols))
            if progress and (ix == 1 or ix % 100 == 0 or ix == len(files)):
                progress(f"Q 日线: 文件 {ix}/{len(files)}，写入 {rows_written:,} 行")
        con.execute("UPDATE import_manifest SET finished_at=current_timestamp,files_seen=?,files_ok=?,rows_read=?,rows_written=?,status='completed' WHERE import_batch=?",
                    [processed, files_ok, rows_written, rows_written, batch])
        return {"batch": batch, "files": processed, "files_ok": files_ok,
                "rows_written": rows_written, "symbols": sorted(selected_symbols),
                "database": str(DB_PATH), "status": "completed", "skipped_existing": skipped_files}
    finally:
        con.close()


def query_bars(symbols: Iterable[str], period: str, start: str, end: str,
               source: str | None = None) -> pd.DataFrame:
    """Read a bounded LocalData range; never scans the full database into Python."""
    syms = [_norm_symbol(s) for s in symbols]
    if not syms:
        return pd.DataFrame()
    con = _connect()
    try:
        sql = "SELECT * FROM bars WHERE symbol IN (SELECT * FROM UNNEST(?)) AND period=? AND trading_day BETWEEN ? AND ?"
        params: list[Any] = [syms, period, pd.to_datetime(start).date(), pd.to_datetime(end).date()]
        if source:
            sql += " AND source=?"
            params.append(source)
        sql += " ORDER BY timestamp,symbol"
        return con.execute(sql, params).df()
    finally:
        con.close()


def _write_bar_partition(con: duckdb.DuckDBPyConnection, source: str, asset_type: str,
                         period: str, month_key: str, *, prune_legacy: bool,
                         outer_transaction: bool = False, phase=None, incoming=None, publish_batch=None) -> dict[str, Any] | None:
    """Merge one monthly source/type/period shard and publish it atomically."""
    year, month = int(month_key[:4]), int(month_key[4:])
    month_start = pd.Timestamp(year=year, month=month, day=1).date()
    month_end = (pd.Timestamp(year=year, month=month, day=1) + pd.offsets.MonthEnd(0)).date()
    old = con.execute("""SELECT file_path FROM bar_partitions
        WHERE source=? AND asset_type=? AND period=? AND partition_month=?""",
        [source, asset_type, period, month_key]).fetchone()
    old_path = Path(old[0]) if old else None
    if old_path and not old_path.is_file():
        raise FileNotFoundError(f"分片目录已有登记，但文件不存在：{old_path}")

    db_select = """SELECT b.*, coalesce(i.asset_type,'equity') AS asset_type
        FROM bars b LEFT JOIN instruments i ON i.symbol=b.symbol
        WHERE b.source=? AND b.period=? AND coalesce(i.asset_type,'equity')=?
          AND b.trading_day BETWEEN ? AND ?"""
    db_params: list[Any] = [source, period, asset_type, month_start, month_end]
    if incoming is not None:
        db_select, db_params = incoming
    if old_path:
        merged = f"""SELECT * FROM read_parquet(?)
            UNION ALL {db_select}"""
        merge_params = [str(old_path), *db_params]
    else:
        merged = db_select
        merge_params = db_params
    # bars already enforces the four-column primary key; instruments.symbol is unique.
    unique_rows = f"""SELECT * FROM ({merged}) AS combined
        QUALIFY row_number() OVER (
            PARTITION BY symbol,period,timestamp,source
            ORDER BY imported_at DESC,import_batch DESC
        )=1
        ORDER BY symbol,timestamp""" if old_path else db_select + " ORDER BY symbol,timestamp"

    root = LOCALDATA_ROOT / "bars" / source / asset_type / period / str(year)
    root.mkdir(parents=True, exist_ok=True)
    temp_path = root / f".{source}_{asset_type}_{period}_{month_key}.tmp.parquet"
    temp_path.unlink(missing_ok=True)
    if phase:
        phase("写入 Parquet")
    con.execute(f"COPY ({unique_rows}) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
                [*merge_params, str(temp_path)])
    if phase:
        phase("校验文件")
    stats = con.execute("""SELECT min(trading_day),max(trading_day),count(*),count(DISTINCT symbol)
        FROM read_parquet(?)""", [str(temp_path)]).fetchone()
    if incoming is not None:
        actual = con.execute('DESCRIBE SELECT * FROM read_parquet(?)', [str(temp_path)]).fetchall()
        expected = con.execute("DESCRIBE SELECT b.*, ''::VARCHAR AS asset_type FROM bars b").fetchall()
        if [r[:2] for r in actual] != [r[:2] for r in expected]:
            temp_path.unlink(missing_ok=True)
            raise ValueError('拒绝发布：Parquet 列顺序、名字或类型不兼容')
    if not stats or not stats[2]:
        temp_path.unlink(missing_ok=True)
        return None
    min_day, max_day, row_count, symbol_count = stats
    file_name = f"{source}_{asset_type}_{period}_{min_day:%Y%m%d}_{max_day:%Y%m%d}.parquet"
    final_path = root / file_name
    if publish_batch:
        from .minute_fast import journal, recover
        checkpoint = LOCALDATA_ROOT / '.minute-fast'
        journal(checkpoint, final_path, old_path, publish_batch)
    os.replace(temp_path, final_path)
    try:
        if not outer_transaction:
            con.execute("BEGIN TRANSACTION")
        con.execute("""INSERT OR REPLACE INTO bar_partitions
            (source,asset_type,period,partition_month,file_path,min_day,max_day,row_count,symbol_count,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,current_timestamp)""",
            [source, asset_type, period, month_key, str(final_path), min_day, max_day,
             row_count, symbol_count])
        if prune_legacy:
            if phase:
                phase("清理本月暂存行")
            # Parquet is fully written and verified before dropping this month from the staging table.
            con.execute("""DELETE FROM bars WHERE source=? AND period=? AND trading_day BETWEEN ? AND ?
                AND symbol IN (SELECT symbol FROM instruments WHERE asset_type=?)""",
                [source, period, month_start, month_end, asset_type])
        if publish_batch:
            con.execute("""UPDATE import_manifest SET artifact_path=concat_ws(';',nullif(artifact_path,''),?)
                        WHERE import_batch=?""",[str(final_path),publish_batch])
        if not outer_transaction:
            if phase:
                phase("提交本月事务")
            con.execute("COMMIT")
    except BaseException:
        if not outer_transaction:
            con.execute("ROLLBACK")
        if publish_batch:
            recover(con, checkpoint)
        elif old_path != final_path:
            final_path.unlink(missing_ok=True)
        raise
    if publish_batch:
        recover(con, checkpoint)
    elif old_path and old_path != final_path:
        old_path.unlink(missing_ok=True)
    return {"source": source, "asset_type": asset_type, "period": period,
            "month": month_key, "path": str(final_path), "rows": row_count,
            "symbols": symbol_count, "min_day": str(min_day), "max_day": str(max_day)}


def publish_import_batches(batch_ids: Iterable[str], *, progress=None) -> dict[str, Any]:
    """Publish imported rows as monthly Parquet shards and move their legacy month rows out of DuckDB."""
    ids = sorted({str(batch) for batch in batch_ids if batch})
    if not ids:
        raise ValueError("没有可发布的导入批次")
    con = _connect()
    try:
        # One snapshot covers eligibility, COPY, catalog writes and cleanup. Only use
        # the bulk path for brand-new shards: rollback can never replace a registered file.
        con.execute("BEGIN TRANSACTION")
        counts = con.execute("""SELECT b.source,coalesce(i.asset_type,'equity'),b.period,
                strftime(b.trading_day,'%Y%m') AS partition_month,count(*)
            FROM bars b LEFT JOIN instruments i ON i.symbol=b.symbol
            WHERE b.import_batch IN (SELECT * FROM UNNEST(?))
            GROUP BY 1,2,3,4 ORDER BY 1,2,3,4""", [ids]).fetchall()
        expected = {row[:4]: row[4] for row in counts}
        groups = list(expected)
        registered = set(con.execute("SELECT source,asset_type,period,partition_month FROM bar_partitions").fetchall())
        bulk = (len(groups) > 1 and registered.isdisjoint(groups) and
                not con.execute("SELECT 1 FROM bars WHERE import_batch NOT IN (SELECT * FROM UNNEST(?)) LIMIT 1",
                                [ids]).fetchone())
        if not bulk:
            con.execute("COMMIT")
        results = []
        started = monotonic()
        paths = []
        try:
            for index, (source, asset_type, period, month_key) in enumerate(groups, 1):
                check_import_cancelled()
                prefix = f"Parquet 分片 {index}/{len(groups)}：{source}/{asset_type}/{period}/{month_key}"
                shard_start = monotonic()
                def phase(name):
                    if progress:
                        progress(f"{prefix} · {name}（本片已用 {monotonic()-shard_start:.1f} 秒）")
                item = _write_bar_partition(con, source, asset_type, period, month_key,
                                            prune_legacy=not bulk, outer_transaction=bulk, phase=phase)
                if item:
                    results.append(item)
                    paths.append(item["path"])
                    if bulk and item["rows"] != expected[(source, asset_type, period, month_key)]:
                        raise ValueError(f"分片行数与暂存表不符，保留暂存数据：{prefix}")
                elif bulk:
                    raise ValueError(f"分片未写出，保留暂存数据：{prefix}")
                phase("校验通过，等待统一提交" if bulk else "完成")
            if bulk:
                check_import_cancelled()
                if progress:
                    progress(f"Parquet 发布：{len(paths)} 个分片已校验，开始一次性清理暂存表")
                con.execute("DELETE FROM bars")
            if paths:
                con.execute("UPDATE import_manifest SET artifact_path=? WHERE import_batch IN (SELECT * FROM UNNEST(?))",
                            [";".join(paths), ids])
            if bulk:
                if progress:
                    progress(f"Parquet 发布：清理结束，正在提交（发布累计 {monotonic()-started:.1f} 秒）")
                con.execute("COMMIT")
        except BaseException:
            if bulk:
                con.execute("ROLLBACK")
                for path in paths:
                    Path(path).unlink(missing_ok=True)
            raise
        if progress:
            progress(f"Parquet 发布：完成，{len(paths)} 个分片，共 {monotonic()-started:.1f} 秒")
        return {"partitions": results, "files": len(results),
                "rows": sum(item["rows"] for item in results), "paths": paths}
    finally:
        con.close()


def materialize_legacy_bars(*, source: str | None = None, period: str | None = None,
                            asset_type: str | None = None, prune_legacy: bool = False,
                            progress=None) -> dict[str, Any]:
    """Convert existing DuckDB bars by month; optional pruning is explicit and off by default."""
    con = _connect()
    try:
        predicates = []
        params: list[Any] = []
        if source:
            predicates.append("b.source=?")
            params.append(source.upper())
        if period:
            predicates.append("b.period=?")
            params.append(period)
        if asset_type:
            predicates.append("coalesce(i.asset_type,'equity')=?")
            params.append(asset_type)
        where = " WHERE " + " AND ".join(predicates) if predicates else ""
        groups = con.execute(f"""SELECT DISTINCT b.source,coalesce(i.asset_type,'equity'),b.period,
                strftime(b.trading_day,'%Y%m') AS partition_month
            FROM bars b LEFT JOIN instruments i ON i.symbol=b.symbol{where}
            ORDER BY 1,2,3,4""", params).fetchall()
        results = []
        for index, (src, kind, bar_period, month_key) in enumerate(groups, 1):
            item = _write_bar_partition(con, src, kind, bar_period, month_key,
                                        prune_legacy=prune_legacy)
            if item:
                results.append(item)
            if progress:
                progress(f"迁移 Parquet 分片 {index}/{len(groups)}：{src}/{kind}/{bar_period}/{month_key}")
        return {"partitions": results, "files": len(results),
                "rows": sum(item["rows"] for item in results), "pruned": prune_legacy}
    finally:
        con.close()


def count_available_symbols(source: str, period: str, start: str, end: str,
                            datadir: Path | None = None, progress=None) -> int:
    """Count source files containing at least one bar in the requested date range."""
    if start > end:
        raise ValueError("转换起始日期不能晚于转换终止日期")
    lo, hi = pd.to_datetime(start), pd.to_datetime(end)
    if source == "T" and period in {"1d", "1m", "1m_index", "1m_market_stat", "1m_sector"}:
        return len(list_t_available_symbols(period, start, end, progress=progress))

    if source == "Q" and period == "1d":
        if datadir is None:
            raise ValueError("统计 QMT 股票数需要 datadir")
        from BackTest.factor_local_datadir_panel import _parse_single_dat

        files = sorted(datadir.glob("**/86400/*.DAT"))
        found = 0
        for index, path in enumerate(files, 1):
            market = path.parent.parent.name.upper()
            if market not in {"SH", "SZ", "BJ"}:
                continue
            try:
                rows = _parse_single_dat(path, f"{path.stem}.{market}")
                if any(lo.date() <= row["datetime"].date() <= hi.date() for row in rows):
                    found += 1
            except Exception:
                continue
            if progress and (index == 1 or index % 250 == 0 or index == len(files)):
                progress(f"统计可用股票：{index}/{len(files)} 个源文件，匹配 {found} 只")
        return found

    raise ValueError(f"暂不支持统计来源 {source}、周期 {period}")


def list_t_available_symbols(period: str, start: str, end: str, progress=None) -> list[str]:
    """Return deterministic symbols with at least one source row in the bounded range."""
    lo, hi = pd.to_datetime(start), pd.to_datetime(end)
    if lo > hi:
        raise ValueError("转换起始日期不能晚于转换终止日期")
    profiles = {
        "1d": (T_DAILY_ROOT, "交易日期", False),
        "1m": (T_MINUTE_ROOT, "时间", False),
        "1m_index": (T_INDEX_MINUTE_ROOT, "时间", True),
        "1m_market_stat": (T_MARKET_STAT_MINUTE_ROOT, "时间", True),
        "1m_sector": (T_SECTOR_MINUTE_ROOT, "时间", True),
    }
    if period not in profiles:
        raise ValueError(f"不支持统计 T 来源周期：{period}")
    root, date_col, non_equity = profiles[period]
    if period == "1d":
        files = sorted(root.glob("*.csv"))
    else:
        files = [p for year in discover_t_minute_years(root) if lo.year <= year <= hi.year
                 for p in sorted((root / f"{year}_1min").glob("*.csv"))]
    found_symbols: set[str] = set()
    for index, path in enumerate(files, 1):
        try:
            overlaps = False
            with pd.read_csv(path, usecols=[date_col], encoding="utf-8-sig", chunksize=200_000) as reader:
                for chunk in reader:
                    check_import_cancelled()
                    dates = pd.to_datetime(chunk[date_col], errors="coerce")
                    if ((dates >= lo) & (dates <= hi + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1))).any():
                        overlaps = True
                        break
            if overlaps:
                symbol = path.stem.split("_")[0] if non_equity else _t_file_symbol(path, period)
                found_symbols.add(symbol)
        except Exception:
            continue
        if progress and (index == 1 or index % 250 == 0 or index == len(files)):
            progress(f"统计可用标的：{index}/{len(files)} 个源文件，匹配 {len(found_symbols)} 个")
    return sorted(found_symbols)


def build_localdata_stock_quarter_report() -> str:
    """Summarize distinct LocalData symbols by quarter, period, and source."""
    if not DB_PATH.is_file():
        return "LocalData 数据库尚不存在，请先导入数据。\n" f"数据库路径：{DB_PATH}"

    # Reuse the application's normal read/write connection mode. The GUI may
    # already hold this database open read/write; DuckDB rejects opening the
    # same file read-only in the same process while that connection exists.
    con = _connect()
    try:
        paths = [str(row[0]) for row in con.execute(
            "SELECT file_path FROM bar_partitions WHERE asset_type='equity' ORDER BY source,period,partition_month"
        ).fetchall()]
        equity_parts: list[str] = []
        part_params: list[Any] = []
        if paths:
            equity_parts.append("SELECT symbol,period,trading_day,source FROM read_parquet(?, union_by_name=true)")
            part_params.append(paths)
        equity_parts.append("""SELECT b.symbol,b.period,b.trading_day,b.source FROM bars b
            LEFT JOIN instruments i ON i.symbol=b.symbol
            WHERE coalesce(i.asset_type,'equity')='equity'
              AND NOT EXISTS (SELECT 1 FROM bar_partitions p WHERE p.source=b.source
                  AND p.asset_type='equity' AND p.period=b.period
                  AND p.partition_month=strftime(b.trading_day,'%Y%m'))""")
        equity_query = " UNION ALL ".join(equity_parts)
        total_rows = con.execute(f"SELECT COUNT(*) FROM ({equity_query}) q", part_params).fetchone()[0]
        if not total_rows:
            return "LocalData 数据库中暂无行情记录。\n" f"数据库路径：{DB_PATH}"

        totals = con.execute(f"""SELECT period,year(trading_day) AS yr,quarter(trading_day) AS qtr,
                COUNT(DISTINCT symbol) FROM ({equity_query}) q GROUP BY period,yr,qtr ORDER BY period,yr,qtr""",
            part_params).fetchall()
        overall = con.execute(f"""SELECT year(trading_day) AS yr,quarter(trading_day) AS qtr,
                COUNT(DISTINCT symbol) FROM ({equity_query}) q GROUP BY yr,qtr ORDER BY yr,qtr""",
            part_params).fetchall()
        by_source = con.execute(f"""SELECT period,source,year(trading_day) AS yr,quarter(trading_day) AS qtr,
                COUNT(DISTINCT symbol) FROM ({equity_query}) q GROUP BY period,source,yr,qtr ORDER BY period,source,yr,qtr""",
            part_params).fetchall()

        period_names = {"1d": "日线", "1m": "1分钟线"}
        source_names = {"Q": "QMT (Q)", "T": "CSV (T)"}
        lines = [
            "──────── LocalData 股票季度统计 ────────",
            f"数据库：{DB_PATH}",
            f"行情记录：{total_rows:,} 行",
            "口径：仅统计 asset_type=equity；该季度内至少有一条行情记录的去重股票数。",
            "",
            "【全部周期/来源】季度股票数（全局去重）",
        ]
        for year_value, quarter_value, count in overall:
            lines.append(f"  {year_value}年 Q{quarter_value}：{count:,} 只")
        lines.append("")
        grouped_totals: dict[str, list[tuple[int, int, int]]] = {}
        for period, year_value, quarter_value, count in totals:
            grouped_totals.setdefault(period, []).append((year_value, quarter_value, count))
        grouped_sources: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
        for period, source, year_value, quarter_value, count in by_source:
            grouped_sources.setdefault((period, source), []).append((year_value, quarter_value, count))

        for period in sorted(grouped_totals, key=lambda value: (value != "1d", value)):
            lines.append(f"【{period_names.get(period, period)}】季度股票数（合计去重）")
            for year_value, quarter_value, count in grouped_totals[period]:
                lines.append(f"  {year_value}年 Q{quarter_value}：{count:,} 只")
            lines.append("来源拆分：")
            for (source_period, source), rows in sorted(grouped_sources.items()):
                if source_period != period:
                    continue
                lines.append(f"  {source_names.get(source, source)}")
                for year_value, quarter_value, count in rows:
                    lines.append(f"    {year_value}年 Q{quarter_value}：{count:,} 只")
            lines.append("")
        return "\n".join(lines).rstrip()
    finally:
        con.close()
