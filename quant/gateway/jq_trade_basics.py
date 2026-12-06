"""Read observed T price bands and explicitly dated halts; never infer a missing bar."""
from collections import defaultdict
from functools import lru_cache
import pandas as pd

NAN = float('nan')


def halted(events, timestamp=None):
    for span, kind in events:
        if kind != '停牌':
            continue
        if not span:
            return True
        if timestamp is not None:
            clock = timestamp.strftime('%H:%M')
            for item in span.replace('，', ',').split(','):
                bounds = item.strip().split('-')
                if len(bounds) == 2 and bounds[0] <= clock < bounds[1]:
                    return True
    return False


class TradeBasicsReader:
    def __init__(self, con):
        self.batch_budget = 64 * 1024**2
        self.con = con
        # Instance-local caches (one read-only catalogue per backtest).
        self.lookup = lru_cache(maxsize=512)(self._lookup)

    def clear(self):
        self.lookup.cache_clear()
        self._batch = None

    def prime(self, symbols, lo, hi):
        """One bounded batch per window; reuse subsets without 512-entry LRU churn."""
        symbols = set(symbols)
        if len(symbols) > 1024 or (hi - lo).days > 1000:
            return
        cached = getattr(self, '_batch', None)
        if cached and cached[0] <= lo <= hi <= cached[1] and symbols <= cached[2]:
            return
        self._batch = None  # release the old window before constructing another
        self.lookup.cache_clear()
        # Conservative per-record allowance includes Python tuples/dicts and scalars.
        estimated = 0
        bands, events = defaultdict(dict), defaultdict(dict)
        cursor = self.con.execute(
            'select symbol,day,high_limit,low_limit from t_price_bands '
            'where day between ? and ? and symbol in (select unnest(?))',
            [lo, hi, sorted(symbols)])
        def records(cursor):
            while True:
                chunk = cursor.fetchmany(2048)
                if not chunk:
                    break
                yield from chunk
        for sym, day, high, low in records(cursor):
            estimated += 512
            if estimated > self.batch_budget:
                return
            bands[sym][sym, day] = (high if high is not None else NAN, low if low is not None else NAN)
        cursor = self.con.execute(
            'select symbol,day,span,event from t_halt_events '
            'where day between ? and ? and symbol in (select unnest(?))',
            [lo, hi, sorted(symbols)])
        for sym, day, span, event in records(cursor):
            estimated += 768 + 4 * (len(span or '') + len(event or ''))
            if estimated > self.batch_budget:
                return
            events[sym].setdefault((sym, day), []).append((span, event))
        self._batch = (lo, hi, symbols, bands, events)

    def _window(self, symbol, lo, hi):
        cached = getattr(self, '_batch', None)
        if cached and cached[0] <= lo <= hi <= cached[1] and symbol in cached[2]:
            bands = cached[3].get(symbol, {})
            events = cached[4].get(symbol, {})
            # Only event dates affect reindexing; bands are accessed by bar date.
            return bands, {k: v for k, v in events.items() if lo <= k[1] <= hi}
        return self.lookup(symbol, lo, hi)

    def _lookup(self, symbol, lo, hi):
        where = 'day between ? and ?' + (' and symbol=?' if symbol else '')
        args = [lo,hi] + ([symbol] if symbol else [])
        bands = {(s,d):(h if h is not None else NAN,l if l is not None else NAN) for s,d,h,l in
                 self.con.execute('select symbol,day,high_limit,low_limit from t_price_bands where '+where,args).fetchall()}
        events = defaultdict(list)
        for s,d,span,event in self.con.execute('select symbol,day,span,event from t_halt_events where '+where,args).fetchall():
            events[s,d].append((span,event))
        return bands, events

    def apply(self, bars, symbol, lo, hi, daily, sessions):
        # Empty monthly reads can carry an object Index. Keep the datetime
        # contract when unioning explicitly observed suspension dates.
        bars = bars.copy()
        bars.index = pd.DatetimeIndex(bars.index, name=bars.index.name)
        if bars.empty:
            for column in ('open', 'high', 'low', 'close', 'pre_close', 'volume', 'amount'):
                if column in bars:
                    bars[column] = bars[column].astype('float64')
        bands, events = self._window(symbol, lo.date(), hi.date())
        bars['_halt_placeholder'] = False
        if daily:
            # Explicit full-day suspensions count as sessions, not invented OHLC.
            extra = [pd.Timestamp(d) for (_,d),ev in events.items() if halted(ev) and pd.Timestamp(d) in sessions]
            if extra:
                missing = pd.DatetimeIndex(extra).difference(bars.index)
                bars = bars.reindex(bars.index.union(missing)).sort_index()
                bars.loc[missing, '_halt_placeholder'] = True
                bars.loc[missing, ['volume','amount','volume_unit']] = [0.,0.,'shares']
        keys = [(symbol,t.date()) for t in bars.index]
        pairs = [bands.get(k,(NAN,NAN)) for k in keys]
        bars['high_limit'] = [p[0] for p in pairs]
        bars['low_limit'] = [p[1] for p in pairs]
        bars['paused'] = [halted(events[k], None if daily else t) if k in events else v == 0
                          for k,t,v in zip(keys,bars.index,bars.volume)]
        return bars
