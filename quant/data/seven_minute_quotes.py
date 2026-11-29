"""LocalData-T equity execution quotes; never substitute a daily bar."""
from functools import lru_cache
from pathlib import Path
import json
import pandas as pd
from quant.data.localdata_market import load_bars
from quant.data.localdata_import import T_MINUTE_ROOT

WINDOW = ('09:31', '09:32', '09:33', '09:34', '09:35')
FIELDS = {'时间':'timestamp','最高价':'high','最低价':'low','成交量':'volume','成交额':'amount','代码':'code'}

@lru_cache(maxsize=64)
def _opening_rows(path, ticker, revision):
    # T distributes yearly CSVs. Keep only the execution window in the cache.
    f = pd.read_csv(path, usecols=list(FIELDS), encoding='utf-8-sig').rename(columns=FIELDS)
    f = f[f.timestamp.str.slice(11,16).isin(WINDOW) & f.code.str.lower().eq(ticker)].copy()
    f['timestamp'] = pd.to_datetime(f.timestamp)
    return f.set_index('timestamp').sort_index()

class MinuteQuotes:
    def __init__(self, source):
        if source != 'localdata_t':
            raise ValueError('S7/ES7 分钟撮合需要 LocalData-T 个股分钟行情，请切换行情源。')
        config = Path(__file__).resolve().parents[2]/'Config'/'localdata.json'
        paths = json.loads(config.read_text(encoding='utf-8-sig')).get('paths', {}) if config.exists() else {}
        root = Path(paths.get('t_equity_minute') or T_MINUTE_ROOT)
        self.root = root.parent if root.name.endswith('_1min') else root
        self.sources = {'LocalData-T':0,'T年度CSV':0}

    def __call__(self, date, symbols):
        if not symbols: return {}
        day = date.strftime('%Y-%m-%d')
        f = load_bars(sorted(symbols), '1m', day, day, 'T', 'equity')
        groups = dict(tuple(f.groupby('symbol'))) if not f.empty else {}
        out = {}
        for symbol in symbols:
            if symbol in groups:
                rows = groups[symbol].set_index('timestamp').copy()
                rows.index = pd.to_datetime(rows.index)
                rows = rows[rows.index.strftime('%H:%M').isin(WINDOW)]
                if not rows.volume_unit.eq('lots').all():
                    raise ValueError(f'{symbol} {day} 分钟成交量单位未经验证')
                origin = 'LocalData-T'
            else:
                code, exchange = symbol.split('.')
                ticker = exchange.lower()+code
                path = self.root/f'{date.year}_1min'/f'{ticker}_{date.year}.csv'
                if not path.is_file(): continue
                stat = path.stat()
                year = _opening_rows(path, ticker, (stat.st_size,stat.st_mtime_ns))
                rows = year.loc[day:day]
                origin = 'T年度CSV'
            if rows.index.has_duplicates: raise ValueError(f'{symbol} {day} 重复分钟记录')
            if not rows.empty:
                self.sources[origin] += 1
                out[symbol] = {t:(r.low,r.high,r.volume,r.amount,origin) for t,r in zip(rows.index,rows.itertuples())}
        return out
