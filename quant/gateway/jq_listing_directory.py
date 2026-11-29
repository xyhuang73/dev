"""T 股票名录生命周期；只读原始本地文件，不依赖 K 线或 QMT 进程。"""
from __future__ import annotations

from datetime import date
from functools import cached_property, lru_cache
from pathlib import Path

import pandas as pd

from quant.data.localdata_config import load_localdata_ui_config


class ListingDirectory:
    def __init__(self, current: Path, retired: Path):
        self.current, self.retired = current, retired

    @classmethod
    def configured(cls):
        paths = load_localdata_ui_config().get('paths', {})
        if not paths.get('stock_master'):
            raise ValueError('请在 LocalData 中配置股票列表文件')
        current = Path(paths['stock_master'])
        return cls(current, Path(paths.get('delisted_stock_master') or current.with_name('退市股票列表.csv')))

    @cached_property
    def intervals(self):
        frames = []
        for path, retired in ((self.current, False), (self.retired, True)):
            if not path.is_file():
                raise FileNotFoundError(f'缺少本地股票名录：{path}；不能只用当前上市名单回测历史')
            reader = pd.read_csv if path.suffix.lower()=='.csv' else pd.read_excel
            f = reader(path, dtype=str, usecols=['TS代码','股票名称','上市日期','退市日期','拼音缩写'])
            # T600018.SH is the delisted predecessor of 600018.SH. Keep separate lifetimes.
            sym = f['TS代码'].str.strip().str.upper()
            if retired: sym = sym.str.replace(r'^T(?=\d{6}\.)','',regex=True)
            if not sym.str.fullmatch(r'\d{6}\.(SH|SZ|BJ)').fillna(False).all():
                raise ValueError(f'{path.name} 中存在未识别的股票代码')
            start = pd.to_datetime(f['上市日期'],format='%Y%m%d',errors='raise')
            end = pd.to_datetime(f['退市日期'],format='%Y%m%d',errors='raise')
            if start.isna().any() or (retired and end.isna().any()) or (end<=start).any():
                raise ValueError(f'{path.name} 上市/退市日期缺失或倒置')
            jq = sym.str[:6]+'.'+sym.str.split('.').str[-1].map({'SH':'XSHG','SZ':'XSHE','BJ':'XBSE'})
            frames.append(pd.DataFrame({'code':jq, 'display_name':f['股票名称'], 'name':f['拼音缩写'], 'start':start, 'end':end}))
        all_rows = pd.concat(frames,ignore_index=True).sort_values(['code','start'])
        prev = all_rows.groupby('code')['end'].shift()
        if (all_rows.code.duplicated() & (prev.isna() | (all_rows.start<prev))).any():
            raise ValueError('同代码有重叠的上市区间，不能唯一确定历史股票')
        return all_rows

    @lru_cache(maxsize=4)
    def asof(self, day: date):
        d = pd.Timestamp(day); f = self.intervals
        # Delisting effective date is the first day outside the listed universe.
        f = f.loc[(f.start<=d) & (f.end.isna() | (d<f.end))].set_index('code')
        out = f[['display_name','name']].copy(); out['start_date'] = f.start.dt.date
        # At this point in the simulation each returned security is still listed.
        out['end_date'] = date(2200,1,1); out['type'] = 'stock'
        return out
