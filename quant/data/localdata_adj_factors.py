"""Optional T adjustment factors. Preserve raw OHLC and independently backfill old bars."""
from pathlib import Path
from datetime import datetime
import numpy as np
import pandas as pd

from quant.data.localdata_import import _connect, check_import_cancelled


def factor_root(daily_root):
    root = Path(daily_root)
    for path in (root.parent / '技术因子_前复权', root / '技术因子_前复权'):
        if path.is_dir():
            return path
    raise FileNotFoundError(f'{root}：找不到配套目录 技术因子_前复权（同级或子目录）')


def standalone_factor_symbols(daily_root, max_symbols=None):
    """Match stock files in the daily directory, without invoking the bar importer."""
    import re
    symbols = sorted({p.stem.upper() for p in Path(daily_root).glob('*.csv')
                      if re.fullmatch(r'\d{6}\.(SH|SZ|BJ)', p.stem, re.IGNORECASE)})
    if not symbols:
        raise FileNotFoundError(f'{daily_root}：没有找到按股票代码命名的每日指标 CSV')
    return symbols[:max_symbols]


def import_factors(daily_root, symbols, start, end, overwrite=False, progress=lambda _: None):
    root = factor_root(daily_root)
    lo, hi = [datetime.strptime(s, '%Y%m%d') for s in (start, end)]
    missing, processed, written, invalid = [], 0, 0, 0
    gap_count, gap_examples = 0, []
    symbols = sorted(set(symbols))
    with _connect() as con:
        con.execute('begin transaction')
        con.execute('''create table if not exists t_adj_factors(symbol varchar, trading_day date,
                    adj_factor double not null, source_file varchar, primary key(symbol,trading_day))''')
        for i in range(0, len(symbols), 64):
            frames = []
            for sym in symbols[i:i+64]:
                check_import_cancelled()
                path = root / (sym + '.csv')
                if not path.is_file() or path.stat().st_size < 5:
                    missing.append(sym); continue
                df = pd.read_csv(path, usecols=['股票代码','交易日期','复权因子'], dtype=str, encoding='utf-8-sig')
                dates = pd.to_datetime(df['交易日期'].str.replace('-', '', regex=False), format='%Y%m%d', errors='raise')
                df = df.loc[dates.between(lo, hi)].copy()
                if not df['股票代码'].str.upper().eq(sym).all():
                    raise ValueError(f'{path}: 股票代码与文件名不一致')
                df['trading_day'] = dates.loc[df.index]
                df['adj_factor'] = pd.to_numeric(df['复权因子'], errors='coerce')
                good = df.adj_factor.gt(0) & np.isfinite(df.adj_factor)
                invalid += int((~good).sum())
                frame = df.loc[good,['trading_day','adj_factor']].drop_duplicates()
                if frame.trading_day.duplicated().any(): raise ValueError(f'{path}: 同日因子冲突')
                daily_path = Path(daily_root) / path.name
                if daily_path.is_file():
                    raw_dates = pd.read_csv(daily_path, usecols=['交易日期'], dtype=str, encoding='utf-8-sig')['交易日期']
                    bar_dates = pd.to_datetime(raw_dates.str.replace('-', '', regex=False), format='%Y%m%d')
                    gaps = pd.DatetimeIndex(bar_dates[bar_dates.between(lo, hi)]).difference(frame.trading_day)
                    gap_count += len(gaps)
                    gap_examples.extend(f'{sym}/{d:%Y-%m-%d}' for d in gaps[:max(0, 5-len(gap_examples))])
                if not frame.empty:
                    frames.append(frame.assign(symbol=sym,source_file=str(path)))
                processed += 1
            if frames:
                rows = pd.concat(frames,ignore_index=True)
                conflicts = con.execute("""select count(*) from rows r join t_adj_factors f
                    using(symbol,trading_day) where abs(r.adj_factor-f.adj_factor)>1e-10""").fetchone()[0]
                if conflicts and not overwrite:
                    raise ValueError(f'已有复权因子与源文件冲突 {conflicts} 条；未覆盖，请先审计')
                policy = ('do update set adj_factor=excluded.adj_factor, source_file=excluded.source_file'
                          if overwrite else 'do nothing')
                written += con.execute(f'''insert into t_adj_factors select symbol,trading_day,adj_factor,source_file
                                         from rows on conflict(symbol,trading_day) {policy}''').fetchone()[0]
            progress(f'前复权因子：{min(i+64,len(symbols))}/{len(symbols)} 只，写入 {written:,} 行')
        check_import_cancelled()
        con.execute('commit')
    msg = f'因子文件缺失 {len(missing)} 个（{", ".join(missing[:10])}），无效因子 {invalid} 行'
    if gap_count:
        msg += f'；源文件缺少有效因子的日线 {gap_count} 条（示例：{", ".join(gap_examples)}）'
    return dict(rows_written=written,files=processed,status='partial_success' if missing or invalid or gap_count else 'completed',message=msg)
