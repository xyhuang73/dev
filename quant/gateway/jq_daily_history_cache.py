"""Bounded, provider-owned cache of raw daily stock bars (never strategy signals)."""
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import pandas as pd


@dataclass
class Entry:
    lo: pd.Timestamp
    hi: pd.Timestamp
    bars: pd.DataFrame
    size: int


class DailyHistoryCache:
    def __init__(self, budget=128 * 1024**2, max_symbols=1024):
        self.entries = OrderedDict()
        self.budget = budget
        self.max_symbols = max_symbols
        self.bytes = 0
        self.stats = dict(month_batches=0, covered_symbols=0)

    def clear(self):
        self.entries.clear()
        self.bytes = 0

    def read(self, symbols, lo, hi, workers, load):
        # Bound temporary concat/groupby frames independently of retained cache size.
        symbols = list(dict.fromkeys(symbols))
        if len(symbols) > 128:
            result = {}
            for start in range(0, len(symbols), 128):
                result.update(self.read(symbols[start:start+128], lo, hi, workers, load))
            return result
        # Sole caller is the simulation thread. Workers receive immutable job
        # inputs and never see the cache or mutate a published DataFrame.
        day = pd.Timedelta(days=1)
        ranges = defaultdict(list)
        hits, overlap = {}, {}
        for sym in dict.fromkeys(symbols):
            entry = self.entries.get(sym)
            if entry and entry.lo <= lo and hi <= entry.hi:
                self.entries.move_to_end(sym)
                hits[sym] = entry.bars  # caller slices to its own cutoff on a copy
                continue
            if entry and entry.hi >= lo and entry.lo <= hi:
                overlap[sym] = entry.bars.loc[lo:hi]
                spans = [(lo, entry.lo-day), (entry.hi+day, hi)]
            else:
                spans = [(lo, hi)]
            for start, end in spans:
                if start > end:
                    continue
                ranges[start, end].append(sym)

        self.stats['covered_symbols'] += len(hits)
        if not ranges:
            return hits

        jobs = defaultdict(list)
        for (start, end), syms in ranges.items():
            for month in pd.period_range(start, end, freq='M'):
                jobs[max(start, month.start_time), min(end, month.end_time.normalize())].extend(syms)

        def read_one(item):
            (start, end), codes = item
            return load(codes, start, end)

        if workers == 1 or len(jobs) == 1:
            frames = list(map(read_one, jobs.items()))
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
                frames = list(pool.map(read_one, jobs.items()))
        # Group once for the window, not once per stock per month.
        nonempty = [f for f in frames if not f.empty]
        merged = (pd.concat(nonempty, ignore_index=True) if nonempty else frames[0])
        merged = merged.set_index('timestamp').sort_index()
        empty = merged.iloc[:0].drop(columns='symbol')
        chunks = {sym: frame.drop(columns='symbol')
                  for sym, frame in merged.groupby('symbol', sort=False)}
        self.stats['month_batches'] += len(jobs)
        # Publish only after all reads succeeded. Coverage includes legitimate
        # gaps, but completeness/halts/fq are re-evaluated for EVERY request.
        for sym in dict.fromkeys(symbols):
            if sym in hits:
                continue
            bars = chunks.get(sym, empty)
            if sym in overlap and not overlap[sym].empty:
                bars = (pd.concat([overlap[sym], bars]).sort_index()
                        if not bars.empty else overlap[sym].copy())
            hits[sym] = bars
            old = self.entries.pop(sym, None)
            if old:
                self.bytes -= old.size
            size = int(bars.memory_usage(index=True, deep=True).sum()) + 256
            self.entries[sym] = Entry(lo, hi, bars, size)
            self.bytes += size
        while self.bytes > self.budget or len(self.entries) > self.max_symbols:
            self.bytes -= self.entries.popitem(last=False)[1].size
        return hits
