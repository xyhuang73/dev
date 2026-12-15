"""BulletTrade adapter for the existing, read-only LocalData catalogue (no SDK)."""

import csv
from collections import OrderedDict
from contextvars import ContextVar
from contextlib import contextmanager
from contextlib import nullcontext
from functools import lru_cache
from quant.gateway.jq_daily_history_cache import DailyHistoryCache

import duckdb
import pandas as pd
from bullet_trade.data.providers.base import DataProvider
from quant.data.localdata_market import _connect, _read_month, _load_bars_with_connection, _restore_verified_units
from quant.gateway.jq_trade_basics import TradeBasicsReader, halted, NAN
from quant.data.localdata_indicators import expand_daily_indicators


_optional_preclose = ContextVar('jq_optional_preclose', default=None)


@contextmanager
def optional_limit_reference():
    issues = []
    token = _optional_preclose.set(issues)
    try:
        yield issues
    finally:
        _optional_preclose.reset(token)


_QUOTE_FIELDS = {'open', 'high', 'low', 'close', 'volume', 'money', 'paused', 'high_limit', 'low_limit'}


def _symbol(code):
    return code.replace('.XSHG', '.SH').replace('.XSHE', '.SZ')


def _is_index(sym):
    return (sym.startswith('000') and sym.endswith('.SH')) or sym.startswith('399') or sym.endswith('.SI')


class LocalDataProvider(DataProvider):
    name = "tiger_localdata"
    has_adj_factors = False
    trade_basics = None

    def __init__(self, source="T", issue_file=None, *, daily_read_workers=2,
                 daily_cache_bytes=128 * 1024**2):
        if type(daily_read_workers) is not int or not 0 <= daily_read_workers <= 8:
            raise ValueError('daily_read_workers must be an integer from 0 to 8')
        if type(daily_cache_bytes) is not int or daily_cache_bytes < 0:
            raise ValueError('daily_cache_bytes must be a nonnegative integer')
        self.package_daily = lru_cache(maxsize=128)(self._package_daily)
        self.source = source
        self.error = None
        self.issue_file = issue_file
        self.quote_gaps = set()
        self.allow_stock_history_gaps = False
        self._valuation_db = None
        self._valuation_day = None
        self._quote_at = None
        self._quotes = {}
        self._universe_pending = False
        self._full_slice = False
        self._close_pair_day = None
        self._close_pairs = {}
        # Instance-local rolling raw history; never cache prices after fq/halts.
        self._daily_cache = DailyHistoryCache(budget=daily_cache_bytes)
        self._month_cache = OrderedDict()
        self._month_bytes = 0
        self.month_cache_budget = 64 * 1024**2
        self.daily_read_workers = daily_read_workers  # 0 selects the reference reader
        self._con = c = _connect()
        try:
            # Bound DuckDB's buffer pool independently of pandas caches.
            c.execute("SET memory_limit='512MB'")
            c.execute('SET threads=2')
            self.days = pd.DatetimeIndex(
                [
                    x[0]
                    for x in c.execute(
                        "select distinct trading_day from trading_calendar where exchange='SSE' and is_open order by trading_day"
                    ).fetchall()
                ]
            )
            self.pack_days = {r[0] for r in c.execute("SELECT table_name FROM information_schema.tables WHERE table_name IN ('pack_index_day','pack_sw_day')").fetchall()} if source=='T' else set()
            self.has_adj_factors = source == 'T' and bool(c.execute(
                "select count(*) from information_schema.tables where table_name='t_adj_factors'"
            ).fetchone()[0])
            self.trade_basics = TradeBasicsReader(c) if source == 'T' and c.execute(
                "select count(*) from information_schema.tables where table_name in ('t_price_bands','t_halt_events')"
            ).fetchone()[0] == 2 else None
            self.parts = set(
                c.execute(
                    "select asset_type,period,partition_month from bar_partitions where source=?",
                    [source],
                ).fetchall()
            )
        except BaseException:
            c.close()
            raise

    def close(self):
        self.package_daily.cache_clear()
        if self.trade_basics is not None:
            self.trade_basics.clear()
        self._quotes.clear()
        self._close_pairs.clear()
        self.quote_gaps.clear()
        if self._valuation_db is not None:
            self._valuation_db.close()
            self._valuation_db = None
        if hasattr(self, '_daily_cache'):
            self._daily_cache.clear()
        if '_month_cache' in self.__dict__:
            self._month_cache.clear()
            self._month_bytes = 0
        self._con.close()

    def borrow_connection(self):
        return nullcontext(self._con)

    def _bars(self, symbols, period, start, end, kind):
        return expand_daily_indicators(_restore_verified_units(_load_bars_with_connection(
            self._con, symbols, period, start, end, self.source, kind)))

    @property
    def daily_cache_stats(self):
        return {**self._daily_cache.stats, 'retained_bytes': self._daily_cache.bytes}

    def _daily_batch(self, codes, lo, hi):
        def load(symbols, start, end):
            with self._con.cursor() as cursor:
                raw = _load_bars_with_connection(cursor, symbols, '1d', start.date().isoformat(),
                                                 end.date().isoformat(), self.source, 'equity')
            # Other indicators aren't used by the quote-only fast path.
            bars = expand_daily_indicators(_restore_verified_units(raw), names=('pre_close',))
            return bars[['symbol', 'timestamp', 'open', 'high', 'low', 'close',
                         'volume', 'amount', 'volume_unit', 'pre_close']]

        return self._daily_cache.read([_symbol(code) for code in codes], lo, hi,
                                      self.daily_read_workers, load)

    def fail(self, msg):
        self.error = self.error or msg
        raise ValueError(msg)

    def record_quote_gap(self, code, period, lo, hi, count, actual, reason="行情条数不足"):
        reference = _optional_preclose.get()
        if reference is not None and self.allow_stock_history_gaps and period == '1d':
            reference.append(code)
        key = (code, period, lo, hi, count, actual, reason)
        if key in self.quote_gaps:
            return
        if self.issue_file is not None:
            first = not self.issue_file.exists()
            with self.issue_file.open('a', encoding='utf-8-sig', newline='') as stream:
                writer = csv.writer(stream)
                if first:
                    writer.writerow(['股票代码', '周期', '查询起始', '查询截止', '请求条数', '实际条数', '原因', '数据源', '处理'])
                writer.writerow([*key, self.source, '该次查询跳过此股'])
        self.quote_gaps.add(key)

    def get_trade_days(self, start_date=None, end_date=None, count=None):
        d = self.days
        if start_date is not None:
            d = d[d >= pd.Timestamp(start_date).normalize()]
        if end_date is not None:
            d = d[d <= pd.Timestamp(end_date).normalize()]
        return list((d[-count:] if count else d).to_pydatetime())

    def month(self, sym, period, kind, month):
        key = (sym, period, kind, month)
        if key in self._month_cache:
            self._month_cache.move_to_end(key)
            return self._month_cache[key][0]
        start = pd.Period(month, freq="M")
        frame = (
            self._bars(
                [sym],
                period,
                str(start.start_time.date()),
                str(start.end_time.date()),
                kind,
            )
            .sort_values("timestamp")
            .set_index("timestamp")
        )
        size = int(frame.memory_usage(index=True, deep=True).sum()) + 256
        if size <= self.month_cache_budget:
            self._month_cache[key] = (frame, size)
            self._month_bytes += size
        while self._month_bytes > self.month_cache_budget or len(self._month_cache) > 384:
            _, (_, removed) = self._month_cache.popitem(last=False)
            self._month_bytes -= removed
        return frame

    def _package_daily(self, sym, lo, hi):
        table = 'pack_sw_day' if sym.endswith('.SI') else 'pack_index_day'
        if table not in self.pack_days: return pd.DataFrame()
        frame = self._con.execute(f'SELECT day AS timestamp,open,high,low,close,volume,amount FROM {table} WHERE symbol=? AND day BETWEEN ? AND ? ORDER BY day', [sym,lo,hi]).df()
        return frame.assign(volume_unit='shares').set_index('timestamp')

    def _index_daily(self, sym, lo, hi):
        """Native completed daily bars win; aggregate minutes only for missing sessions."""
        direct = self.package_daily(sym, lo.date(), hi.date())
        sessions = self.days[(self.days >= lo) & (self.days <= hi)]
        missing = sessions[~sessions.isin(direct.index)]
        if not len(missing):
            return direct
        def aggregate(bars):
            return bars.sort_index().resample('D').agg({
                'open': 'first', 'close': 'last', 'high': 'max', 'low': 'min',
                'volume': 'sum', 'amount': 'sum', 'volume_unit': 'first',
            }).dropna(subset=['close'])
        if direct.empty:
            # Minute-only indexes retain the existing month cache for rolling queries.
            months = [self.month(sym, '1m', 'index', str(m)) for m in missing.to_period('M').unique()]
            bars = pd.concat(months)
            if bars.empty:
                return direct
            daily = aggregate(bars)
            return daily.loc[daily.index.isin(missing)]
        # Only read days missing from the native table. Overlaps always use native OHLCV.
        frames = [direct]
        for day in missing:
            bars = self._bars([sym], '1m', str(day.date()), str(day.date()), 'index')
            if not bars.empty:
                frames.append(aggregate(bars.set_index('timestamp')))
        return pd.concat(frames).sort_index() if frames else direct

    def _read_latest(self, hi, symbols):
        day = hi.date()
        sql, params = _read_month(self._con, self.source, '1m', hi.strftime('%Y%m'),
                                  day, day, symbols, 'equity', query_only=True)
        # Projection and both time bounds stay in DuckDB; no extras_json is decoded.
        # Retain one row per stock rather than materializing/sorting all minute
        # rows in a window operator for a full-market afternoon snapshot.
        columns = ('timestamp', 'open', 'high', 'low', 'close', 'volume', 'amount',
                   'volume_unit', 'source', 'period', 'source_file')
        packed = ', '.join(f'{name} := {name}' for name in columns)
        query = f"""SELECT symbol, latest.* FROM (
            SELECT symbol, arg_max(struct_pack({packed}), timestamp) AS latest
            FROM ({sql}) q WHERE timestamp BETWEEN ? AND ? GROUP BY symbol)"""
        try:
            frame = self._con.execute(query, [*params, hi.normalize().to_pydatetime(), hi.to_pydatetime()]).df()
        except duckdb.CatalogException as exc:
            # Same empty legacy catalogue behaviour as _read_month; never mask a broken shard.
            if ('equity', '1m', hi.strftime('%Y%m')) not in self.parts and 'Table with name bars does not exist' in str(exc):
                return ()
            raise
        return _restore_verified_units(frame).itertuples(index=False)

    def _prime_quotes(self, hi, syms):
        if hi != self._quote_at:
            self._quote_at, self._quotes, self._full_slice = hi, {}, False
        if self._full_slice:
            self._universe_pending = False
            return
        full = self._universe_pending
        missing = list(dict.fromkeys(s for s in syms if s not in self._quotes))
        if full or missing:
            rows = self._read_latest(hi, None if full else missing)
            self._quotes.update(dict.fromkeys(missing))  # negative cache for targeted queries
            self._quotes.update((r.symbol, r) for r in rows)
            self._full_slice, self._universe_pending = full, False

    def _quote_frame(self, codes, keys, lo, hi, multi, skip_paused):
        rows = []
        found = False
        bands, events = self.trade_basics.lookup(None, hi.date(), hi.date()) if self.trade_basics else ({}, {})
        for code in codes:
            key = (_symbol(code), hi.date())
            suspended = halted(events.get(key, ()), hi)
            high, low = bands.get(key, (NAN,NAN))
            r = self._quotes.get(_symbol(code))
            if r is None and suspended and 'paused' in keys:
                found = True
                if not skip_paused:
                    vals = dict.fromkeys(keys, NAN)
                    vals.update(paused=True, volume=0., money=0., high_limit=high, low_limit=low)
                    rows.append((hi, *(vals[k] for k in keys), code))
                continue
            if r is None:
                self.record_quote_gap(code, '1m', lo, hi, 1, 0)
                continue
            found = True
            if 'volume' in keys and r.volume_unit not in ('lots', 'shares'):
                self.fail(f'{code} 成交量单位未核实')
            paused = suspended if key in events else r.volume == 0
            if skip_paused and paused:
                continue
            vals = dict(open=r.open, high=r.high, low=r.low, close=r.close, paused=paused,
                        volume=r.volume * (100 if r.volume_unit == 'lots' else 1), money=r.amount,
                        high_limit=high, low_limit=low)
            rows.append((r.timestamp, *(vals[k] for k in keys), code))
        if not found:
            return pd.DataFrame(columns=(['time', 'code', *keys] if multi else keys))
        result = pd.DataFrame.from_records(rows, columns=['time', *keys, 'code'])
        if not rows:
            result['time'] = pd.DatetimeIndex([])
        return result if multi else result.drop(columns='code').set_index('time')

    def _cached_close_pair(self, code, lo, hi, fq):
        # The engine asks for two daily closes per current quote to estimate limits.
        # Cache only complete, ordinary pairs. Exceptional rows retain strict legacy checks.
        if self._close_pair_day != (lo, hi):
            frame = self._bars(None, '1d', str(lo.date()), str(hi.date()), 'equity')
            def by_day(day):
                return frame.loc[frame.timestamp.eq(day)].set_index('symbol')
            prev, cur = by_day(lo), by_day(hi)
            pairs = prev[['close']].join(cur[['close', 'pre_close']], how='inner', lsuffix='_prev')
            self._close_pairs = {r.Index: (r.close_prev, r.close, r.pre_close) for r in pairs.itertuples()}
            self._close_pair_day = (lo, hi)
        pair = self._close_pairs.get(_symbol(code))
        if pair is not None and not (fq == 'pre' and abs(pair[2] - pair[0]) > 0.011):
            return pd.DataFrame({'close': pair[:2]}, index=pd.DatetimeIndex([lo, hi], name='time'))

    def get_price(
        self,
        security,
        start_date=None,
        end_date=None,
        frequency="daily",
        fields=None,
        skip_paused=False,
        fq="pre",
        count=None,
        panel=True,
        fill_paused=True,
        pre_factor_ref_date=None,
        **kwargs,
    ):
        if fq not in (None, "pre", "none"):
            self.fail(f"未适配复权模式：{fq}")
        multi = not isinstance(security, str)
        codes = list(security) if multi else [security]
        keys = list(fields or ["open", "high", "low", "close", "volume", "money"])
        hi = pd.Timestamp(end_date)
        if pd.isna(hi):
            self.fail("历史查询缺少截止时间")
        daily = frequency in ("daily", "1d", "day")
        if not daily and frequency not in ("minute", "1m"):
            self.fail(f"未适配行情频率：{frequency}")
        lookback = count if daily else (count or 1) // 240 + 2
        prior = self.get_trade_days(end_date=hi, count=lookback or 1)

        if not prior and start_date is None:
            self.fail("所需交易日历或预热历史为空")
        lo = pd.Timestamp(
            start_date if start_date is not None else prior[0]
        ).normalize()
        # BulletTrade may supply wall-clock today when use_real_price is unset.
        # A replay can use an earlier explicit basis, never a future one.
        clock = pd.Timestamp(self.fq_reference_date()).normalize() if 'fq_reference_date' in vars(self) else None
        ref = pd.Timestamp(pre_factor_ref_date).normalize() if pre_factor_ref_date is not None else (
            clock if clock is not None else hi.normalize())
        if clock is not None and ref > clock:
            ref = clock
        adjust = fq == 'pre' and self.has_adj_factors
        reuse_history_hits = False
        # Same-session prices at their own reference date have factor ratio 1.
        # Keep the cross-sectional quote cache; only historical reads need factors.
        if ((not adjust or ref == hi.normalize()) and codes and start_date is None and not daily and count == 1 and set(keys) <= _QUOTE_FIELDS
                and not any(_is_index(_symbol(code)) for code in codes)):
            if 'paused' in keys and hi.hour * 60 + hi.minute >= 570:
                self._prime_quotes(hi, map(_symbol, codes))
                cached = True
            else:
                # History may legitimately cross sessions. A positive same-session hit is equivalent;
                # a missing quote is not proof of missing history.
                reuse_history_hits = hi == self._quote_at
                cached = reuse_history_hits and all(self._quotes.get(_symbol(c)) is not None for c in codes)
            if cached:
                if multi and panel and len(codes) > 1:
                    self.fail('多标的请使用 panel=False')
                return self._quote_frame(codes, keys, lo, hi, multi, skip_paused)
        if (not adjust and daily and not multi and start_date is None and count == 2 and keys == ['close']
                and not skip_paused and hi == self._quote_at and self._full_slice
                and not _is_index(_symbol(security)) and len(prior) == 2 and prior[-1].date() == hi.date()):
            pair = self._cached_close_pair(security, lo, hi.normalize(), fq)
            if pair is not None:
                return pair
        if daily:
            hi = hi.normalize()
        factor_rows = {}
        if adjust:
            from quant.gateway.jq_adjustment import load_factors
            factor_rows = load_factors(self._con, [_symbol(c) for c in codes], lo.date(), hi.date(), ref.date())
        batch = None
        if (daily and multi and not panel and start_date is None and count is not None
                and count >= 30 and 1 <= len(codes) <= 1024
                and set(keys) <= _QUOTE_FIELDS and getattr(self, 'daily_read_workers', 0)
                and not any(_is_index(_symbol(code)) for code in codes)):
            batch = self._daily_batch(codes, lo, hi)
        frames = []
        expected_days = None
        for code_index, code in enumerate(codes):
            if batch is not None and self.trade_basics and code_index % 128 == 0:
                self.trade_basics.prime([_symbol(c) for c in codes[code_index:code_index+128]], lo.date(), hi.date())
            sym = _symbol(code)
            if reuse_history_hits and self._quotes.get(sym) is not None:
                frames.append(self._quote_frame([code], keys, lo, hi, multi, skip_paused))
                continue
            kind = "index" if _is_index(sym) else "equity"
            period = "1d" if daily and kind != "index" else "1m"
            if batch is not None:
                b = batch[sym]
            elif daily and kind == 'index':
                b = self._index_daily(sym, lo, hi)
            else:
                chunks = [self.month(sym, period, kind, str(m))
                          for m in pd.period_range(lo, hi, freq="M")]
                b = pd.concat(chunks).sort_index() if chunks else pd.DataFrame()
            b = b.loc[lo:hi].copy()
            if not daily and start_date is not None:
                b = b.loc[pd.Timestamp(start_date) :]
            if self.trade_basics and kind == 'equity' and (daily or skip_paused or {'paused','high_limit','low_limit'}.intersection(keys)):
                b = self.trade_basics.apply(b, sym, lo, hi, daily, self.days)
            if not daily and kind == 'equity':
                # A current quote must belong to this session, even when yesterday has a price.
                if count == 1 and 'paused' in keys and hi.time() >= pd.Timestamp('09:30').time():
                    b = b.loc[hi.normalize():]
                if b.empty or (count and len(b) < count):
                    self.record_quote_gap(code, period, lo, hi, count, len(b))
                    continue
            if count:
                b = b.tail(count)
                if len(b) < count:
                    if kind == 'equity' and self.allow_stock_history_gaps:
                        self.record_quote_gap(code, period, lo, hi, count, len(b))
                        continue  # omit this security; never substitute incomplete history
                    if (_optional_preclose.get() is not None and daily and kind == 'equity' and count == 2
                            and keys == ['close'] and not multi):
                        # Only the engine's optional limit estimate. Direct history remains strict.
                        if self.issue_file is not None:
                            dest = self.issue_file.with_name('limit_reference_gaps.csv')
                            key = (code, lo, hi)
                            if not hasattr(self, '_reference_gaps'):
                                self._reference_gaps = set()
                            if key not in self._reference_gaps:
                                first = not dest.exists()
                                with dest.open('a', encoding='utf-8-sig', newline='') as stream:
                                    writer = csv.writer(stream)
                                    if first:
                                        writer.writerow(['股票代码','查询起始','查询截止','实际条数','处理'])
                                    writer.writerow([*key,len(b),'缺少前收参考，沿用引擎估算'])
                                self._reference_gaps.add(key)
                        continue
                    self.fail(
                        f"{code} 历史数据不足：请求 {count} 条，实际 {len(b)} 条，截止 {hi}"
                    )
            if daily and kind == "equity" and not skip_paused:
                if expected_days is None:
                    expected_days = pd.DatetimeIndex(self.get_trade_days(lo, hi))
                missing_days = expected_days.difference(b.index.normalize())
                if len(missing_days):
                    if self.allow_stock_history_gaps:
                        self.record_quote_gap(code, period, lo, hi, count, len(b), f'缺少 {missing_days[0].date()} 日线或停牌标记')
                        continue
                    self.fail(
                        f"{code} 缺少 {missing_days[0].date()} 日线或明确停牌标记"
                    )
            if daily and kind == "index" and hasattr(self, "required_days"):
                required = self.required_days[
                    (self.required_days >= lo) & (self.required_days <= hi)
                ]
                gap = required.difference(b.index.normalize())
                if len(gap):
                    self.fail(f"本地指数 {code} 在 {gap[0].date()} 缺失")
            if b.empty:
                if kind == 'equity' and self.allow_stock_history_gaps:
                    self.record_quote_gap(code, period, lo, hi, count, 0)
                    continue
                self.fail(
                    f"LocalData 无 {self.source}/{kind}/{period}：{code}，{lo.date()} 至 {hi.date()}"
                )
            if adjust and kind == 'equity':
                from quant.gateway.jq_adjustment import adjust_frame
                try:
                    b = adjust_frame(b, sym, factor_rows, ref.date(), keys)
                except ValueError:
                    if self.allow_stock_history_gaps:
                        self.record_quote_gap(code, period, lo, hi, count, len(b), '历史日或复权基准日缺少有效复权因子')
                        continue
                    self.fail(f'{code} 历史日或复权基准日 {ref.date()} 缺少有效复权因子')
            if (
                not adjust and "pre_close" in b
                and fq not in (None, "none")
                and (b.pre_close.sub(b.close.shift()).abs() > 0.011).any()
            ):
                if kind == 'equity' and self.allow_stock_history_gaps:
                    self.record_quote_gap(code, period, lo, hi, count, len(b), '除权或行情断点，缺少复权因子')
                    continue
                self.fail(
                    f"{code} 存在除权或行情断点，未配置复权因子，拒绝使用未复权价冒充前复权价"
                )
            b["money"] = b.amount
            if "volume" in keys:
                if not b.volume_unit.isin(["lots", "shares"]).all():
                    self.fail(f"{code} 成交量单位未核实")
                b["volume"] = b.volume.where(b.volume_unit == "shares", b.volume * 100)
            if "paused" not in b:
                b["paused"] = b.volume.eq(0)
            # Old catalogues and non-equity feeds may have no observed bands.
            for k in ("high_limit", "low_limit"):
                if k in keys and k not in b:
                    b[k] = float("nan")
            if skip_paused:
                b = b.loc[~b.paused]
            absent = set(keys) - set(b.columns)
            if absent:
                self.fail(f"{code} 未适配字段：{sorted(absent)}")
            part = b[keys].rename_axis("time")
            frames.append(part.assign(code=code).reset_index() if multi else part)
        if multi and panel and len(codes) > 1:
            self.fail("多标的请使用 panel=False")
        return (
            pd.concat(frames, ignore_index=multi)
            if frames
            else pd.DataFrame(columns=(["time", "code", *keys] if multi else keys))
        )

    def valuation_asof(self, security, end_date=None, fields=None, count=1, *, now):
        """Published T daily valuations. A session's close is unavailable before 15:00."""
        now = pd.Timestamp(now)
        cutoff = now.normalize() if now.hour >= 15 else now.normalize() - pd.Timedelta(days=1)
        end = pd.Timestamp(end_date).normalize() if end_date is not None else cutoff
        if end > cutoff:
            self.fail(f'估值 {end.date()} 在回测时间 {now} 尚不可见')
        supported = {'circulating_cap': ('float_share', 1), 'capitalization': ('total_share', 1),
                     'market_cap': ('total_mv', 10000), 'circulating_market_cap': ('circ_mv', 10000)}
        if self.source != 'T' or not fields or not set(fields) <= supported.keys() or not isinstance(count,int) or count < 1:
            self.fail('get_valuation 目前支持 T 日频、正整数 count 与指定市值/股本字段')
        codes = [security] if isinstance(security,str) else list(security)
        days = self.get_trade_days(end_date=end, count=count)
        if len(days)!=count: self.fail('估值交易日历不足')
        frames=[]
        for code in codes:
            sym=code.replace('.XSHG','.SH').replace('.XSHE','.SZ')
            bars=self._bars([sym],'1d',str(days[0].date()),str(days[-1].date()),'equity').sort_values('trading_day')
            expected=pd.DatetimeIndex(days); got=pd.DatetimeIndex(bars.trading_day)
            if self.allow_stock_history_gaps and (list(expected.date) != list(got.date) or
                    any(bars[supported[field][0]].isna().any() for field in fields)):
                self.record_quote_gap(code, '估值', days[0], end, count, len(bars), '历史估值缺失：' + ','.join(fields))
                continue
            if list(expected.date) != list(got.date): self.fail(f'{code} 历史估值缺失，截止 {end.date()}，需要 {count} 个交易日')
            out=pd.DataFrame({'code':code,'day':bars.trading_day})
            for field in fields:
                column, scale = supported[field]
                if bars[column].isna().any(): self.fail(f'{code} 缺少历史字段 {field}')
                out[field]=bars[column]/scale
            frames.append(out)
        return pd.concat(frames,ignore_index=True) if frames else pd.DataFrame(columns=['code','day',*fields])

    def get_index_stocks(self, index_symbol, date=None):
        self.fail(f"缺历史指数成分适配：{index_symbol} @ {date}；不使用今日成分代替")

    def startpoint_price(self, code, low, historical_day, current_day):
        # The effective factor is a corporate-action multiplier, not today's closing price.
        factors = dict(self._con.execute("""select trading_day,adj_factor from t_adj_factors
            where symbol=? and trading_day in (?,?)""", [_symbol(code),historical_day,current_day]).fetchall())
        if historical_day not in factors or current_day not in factors:
            self.record_quote_gap(code, '复权因子', historical_day, current_day, len({historical_day,current_day}),
                                  len(factors), '起点日或回测当日缺少复权因子')
            return float('nan')
        from quant.gateway.jq_adjustment import price_at_reference
        return price_at_reference(low, factors[historical_day], factors[current_day])

    def _listed_on(self, day):
        from quant.gateway.jq_listing_directory import ListingDirectory
        if day is None:
            self.fail('历史股票池查询必须提供回测日期')
        try:
            if not hasattr(self, '_listing_directory'):
                self._listing_directory = ListingDirectory.configured()
            return self._listing_directory.asof(pd.Timestamp(day).date())
        except (ValueError, OSError) as exc:
            self.fail(str(exc))

    def get_all_securities(self, types="stock", date=None):
        if types != 'stock' and types != ['stock'] and types != ('stock',):
            self.fail(f'本地生命周期名录仅支持 stock，收到 {types!r}')
        rows = self._listed_on(date).copy()
        # BulletTrade requests the members of this universe lazily, one symbol at a time.
        self._universe_pending = True
        return rows

    def get_security_info(self, security, date=None):
        # Other asset types keep BulletTrade's own metadata handling.
        if date is None:
            return {}
        rows = self._listed_on(date)
        if security not in rows.index:
            return {}
        info = rows.loc[security].to_dict()
        if hasattr(self, 'session_securities'):
            state = self.session_securities.status(security, pd.Timestamp(date).date())
            info['name'] = info['display_name'] = state.short_name if state else None
        return info

    def _valuation_snapshot(self, day):
        from quant.gateway.jq_daily_valuation import build_daily_db
        if self._valuation_db is None or day != self._valuation_day:
            db = build_daily_db(day, self._bars(None, '1d', day, day, 'equity'))
            if self._valuation_db is not None:
                self._valuation_db.close()
            self._valuation_day, self._valuation_db = day, db
        return self._valuation_db

    def get_fundamentals(self, query_object, date=None, statDate=None):
        from quant.gateway.jq_daily_valuation import read_query
        if self.source != 'T' or date is None or statDate is not None:
            self.fail('估值查询仅支持 T 日线和已解析的历史日期')
        days = self.get_trade_days(end_date=date, count=1)
        if not days:
            self.fail(f'没有 {date} 对应的交易日')
        try:
            return read_query(query_object, str(days[-1].date()), self._valuation_snapshot)
        except Exception as exc:
            self.fail(f'读取 T 日线市值失败：{exc}')

    def get_split_dividend(self, security, start_date=None, end_date=None):
        # Explicit raw-price simulation; disclosed in every report.
        return []

