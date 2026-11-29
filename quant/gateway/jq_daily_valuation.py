"""JoinQuant valuation-only queries over a single published T daily cross-section."""
import sqlite3
from functools import lru_cache

import pandas as pd
from sqlalchemy import column, select, table
from sqlalchemy.dialects import sqlite

from quant.data.localdata_market import load_bars

_table = table('valuation', *(column(k) for k in ('code', 'market_cap', 'circulating_market_cap')))
valuation = _table.c
query = select


@lru_cache(maxsize=4)
def _daily(day):
    return build_daily_db(day, load_bars(None, '1d', day, day, 'T', 'equity'))


def build_daily_db(day, bars):
    if bars.empty:
        raise ValueError(f'T 股票日线缺失：{day}')
    frame = pd.DataFrame({
        'code': bars.symbol.str.replace(r'\.SH$', '.XSHG', regex=True).str.replace(r'\.SZ$', '.XSHE', regex=True).str.replace(r'\.BJ$', '.XBSE', regex=True),
        'market_cap': bars.total_mv / 10000,
        'circulating_market_cap': bars.circ_mv / 10000,
    })
    db = sqlite3.connect(':memory:')
    frame.to_sql('valuation', db, index=False)
    db.execute('pragma query_only=ON')
    return db


def read_query(statement, day, daily_db=_daily):
    if not getattr(statement, 'is_select', False) or statement.get_final_froms() != [_table]:
        raise ValueError('当前仅支持 valuation 市值表查询')
    # Exclude unavailable capitalization when sorting; SQLite ASC otherwise puts NULL first.
    for term in statement._order_by_clauses:
        col = getattr(term, 'element', term)
        if col is _table.c.market_cap or col is _table.c.circulating_market_cap:
            statement = statement.where(col.is_not(None))
    sql = statement.compile(dialect=sqlite.dialect(), compile_kwargs={'render_postcompile': True})
    return pd.read_sql_query(str(sql), daily_db(day), params=tuple(sql.params[k] for k in sql.positiontup))
