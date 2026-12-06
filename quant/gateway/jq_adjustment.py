"""Shared historical price basis. Never invent factors on suspension dates."""
import numpy as np
import pandas as pd

POLICY_VERSION = 'shared-pre-basis-v2'
PRICE_FIELDS = ('open', 'high', 'low', 'close', 'pre_close', 'high_limit', 'low_limit')

def load_factors(con, symbols, lo, hi, reference):
    rows = con.execute(
        "select symbol,trading_day,adj_factor from t_adj_factors "
        "where symbol in (select unnest(?)) and (trading_day between ? and ? or trading_day=?)",
        [symbols, lo, hi, reference]).fetchall()
    return {(s, d): v for s, d, v in rows}

def valid(value):
    return value is not None and np.isfinite(value) and value > 0

def price_at_reference(price, historical_factor, reference_factor):
    if not valid(historical_factor) or not valid(reference_factor):
        return float('nan')
    return price * historical_factor / reference_factor

def adjust_frame(bars, symbol, factors, reference, fields):
    ref = factors.get((symbol, reference))
    if not valid(ref):
        raise ValueError('missing reference factor')
    values = pd.Series([factors.get((symbol, d), float('nan')) for d in bars.index.date], index=bars.index, dtype=float)
    # Explicit suspension placeholders have no OHLC to adjust. Keep them missing;
    # do not discard valid trading rows or synthesize a corporate-action factor.
    placeholder = bars.get('_halt_placeholder', pd.Series(False, index=bars.index)).eq(True)
    ohlc = [f for f in ('open','high','low','close') if f in bars]
    exempt = placeholder & bars[ohlc].isna().all(axis=1) if ohlc else pd.Series(False, index=bars.index)
    good = np.isfinite(values) & values.gt(0)
    if (~good & ~exempt).any():
        raise ValueError('missing historical factor')
    ratio = values.where(good) / ref
    for field in PRICE_FIELDS:
        if field in fields and field in bars:
            bars[field] = pd.to_numeric(bars[field]).astype(float) * ratio
    bars['factor'] = ratio
    return bars
