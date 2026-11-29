"""BulletTrade adapter for the existing, read-only LocalData catalogue (no SDK)."""

import csv
from contextvars import ContextVar
from contextlib import contextmanager
from contextlib import nullcontext
from functools import lru_cache

import duckdb
import pandas as pd
from bullet_trade.data.providers.base import DataProvider
from quant.data.localdata_market import _connect, _read_month, _load_bars_with_connection, _restore_verified_units
from quant.data.localdata_indicators import expand_daily_indicators


_optional_preclose = ContextVar('jq_optional_preclose', default=False)


@contextmanager
def optional_limit_reference():
    token = _optional_preclose.set(True)
    try:
        yield
    finally:
        _optional_preclose.reset(token)


_QUOTE_FIELDS = {'open', 'high', 'low', 'close', 'volume', 'money', 'paused', 'high_limit', 'low_limit'}


def _symbol(code):
    return code.replace('.XSHG', '.SH').replace('.XSHE', '.SZ')


def _is_index(sym):
    return (sym.startswith('000') and sym.endswith('.SH')) or sym.startswith('399') or sym.endswith('.SI')


class LocalDataProvider(DataProvider):
    name = "tiger_localdata"

    def __init__(self, source="T", issue_file=None):
        self.source = source
        self.error = None
        self.issue_file = issue_file
        self.quote_gaps = set()
        self._valuation_db = None
        self._valuation_day = None
        self._quote_at = None
        self._quotes = {}
        self._universe_pending = False
        self._full_slice = False
        self._close_pair_day = None
        self._close_pairs = {}
        self._con = c = _connect()
        try:
            self.days = pd.DatetimeIndex(
                [
                    x[0]
                    for x in c.execute(
                        "select distinct trading_day from trading_calendar where exchange='SSE' and is_open order by trading_day"
                    ).fetchall()
                ]
            )
            self.pack_days = {r[0] for r in c.execute("SELECT table_name FROM information_schema.tables WHERE table_name IN ('pack_index_day','pack_sw_day')").fetchall()} if source=='T' else set()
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
        if self._valuation_db is not None:
            self._valuation_db.close()
            self._valuation_db = None
        self._con.close()

    def borrow_connection(self):
        return nullcontext(self._con)

    def _bars(self, symbols, period, start, end, kind):
        return expand_daily_indicators(_restore_verified_units(_load_bars_with_connection(
            self._con, symbols, period, start, end, self.source, kind)))

    def fail(self, msg):
        self.error = self.error or msg
        raise ValueError(msg)

    def record_quote_gap(self, code, period, lo, hi, count, actual):
        key = (code, period, lo, hi, count, actual)
        if key in self.quote_gaps:
            return
        if self.issue_file is not None:
            first = not self.issue_file.exists()
            with self.issue_file.open('a', encoding='utf-8-sig', newline='') as stream:
                writer = csv.writer(stream)
                if first:
                    writer.writerow(['股票代码', '周期', '查询起始', '查询截止', '请求条数', '实际条数', '数据源', '处理'])
                writer.writerow([*key, self.source, '该次查询跳过此股'])
        self.quote_gaps.add(key)

    def get_trade_days(self, start_date=None, end_date=None, count=None):
        d = self.days
        if start_date is not None:
            d = d[d >= pd.Timestamp(start_date).normalize()]
        if end_date is not None:
            d = d[d <= pd.Timestamp(end_date).normalize()]
        return list((d[-count:] if count else d).to_pydatetime())

    @lru_cache(maxsize=384)
    def month(self, sym, period, kind, month):
        start = pd.Period(month, freq="M")
        return (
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

    @lru_cache(maxsize=128)
    def package_daily(self, sym, lo, hi):
        table = 'pack_sw_day' if sym.endswith('.SI') else 'pack_index_day'
        if table not in self.pack_days: return pd.DataFrame()
        frame = self._con.execute(f'SELECT day AS timestamp,open,high,low,close,volume,amount FROM {table} WHERE symbol=? AND day BETWEEN ? AND ? ORDER BY day', [sym,lo,hi]).df()
        return frame.assign(volume_unit='shares').set_index('timestamp')

    def _read_latest(self, hi, symbols):
        day = hi.date()
        sql, params = _read_month(self._con, self.source, '1m', hi.strftime('%Y%m'),
                                  day, day, symbols, 'equity', query_only=True)
        # Projection and both time bounds stay in DuckDB; no extras_json is decoded.
        query = f"""SELECT symbol, timestamp, open, high, low, close,
            volume, amount, volume_unit, source, period, source_file FROM ({sql}) q
            WHERE timestamp BETWEEN ? AND ?
            QUALIFY row_number() OVER (PARTITION BY symbol ORDER BY timestamp DESC)=1"""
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
        for code in codes:
            r = self._quotes.get(_symbol(code))
            if r is None:
                self.record_quote_gap(code, '1m', lo, hi, 1, 0)
                continue
            found = True
            if 'volume' in keys and r.volume_unit not in ('lots', 'shares'):
                self.fail(f'{code} 成交量单位未核实')
            paused = r.volume == 0
            if skip_paused and paused:
                continue
            vals = dict(open=r.open, high=r.high, low=r.low, close=r.close, paused=paused,
                        volume=r.volume * (100 if r.volume_unit == 'lots' else 1), money=r.amount,
                        high_limit=float('nan'), low_limit=float('nan'))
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
        reuse_history_hits = False
        if (codes and start_date is None and not daily and count == 1 and set(keys) <= _QUOTE_FIELDS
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
        if (daily and not multi and start_date is None and count == 2 and keys == ['close']
                and not skip_paused and hi == self._quote_at and self._full_slice
                and not _is_index(_symbol(security)) and len(prior) == 2 and prior[-1].date() == hi.date()):
            pair = self._cached_close_pair(security, lo, hi.normalize(), fq)
            if pair is not None:
                return pair
        if daily:
            hi = hi.normalize()
        frames = []
        for code in codes:
            sym = _symbol(code)
            if reuse_history_hits and self._quotes.get(sym) is not None:
                frames.append(self._quote_frame([code], keys, lo, hi, multi, skip_paused))
                continue
            kind = "index" if _is_index(sym) else "equity"
            period = "1d" if daily and kind != "index" else "1m"
            chunks = [
                self.month(sym, period, kind, str(m))
                for m in pd.period_range(lo, hi, freq="M")
            ]
            b = pd.concat(chunks).sort_index() if chunks else pd.DataFrame()
            if daily and period == "1m" and not b.empty:
                b = (
                    b.resample("D")
                    .agg(
                        {
                            "open": "first",
                            "close": "last",
                            "high": "max",
                            "low": "min",
                            "volume": "sum",
                            "amount": "sum",
                            "volume_unit": "first",
                        }
                    )
                    .dropna(subset=["close"])
                )
            if daily and kind == 'index' and self.pack_days:
                direct = self.package_daily(sym, lo.date(), hi.date())
                if not direct.empty:
                    # Prefer source daily OHLC over minute aggregation on overlapping days.
                    b = pd.concat([direct, b.loc[~b.index.isin(direct.index)]]).sort_index()
            b = b.loc[lo:hi].copy()
            if not daily and start_date is not None:
                b = b.loc[pd.Timestamp(start_date) :]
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
                    if (_optional_preclose.get() and daily and kind == 'equity' and count == 2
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
                expected = pd.DatetimeIndex(self.get_trade_days(lo, hi))
                missing_days = expected.difference(b.index.normalize())
                if len(missing_days):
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
                self.fail(
                    f"LocalData 无 {self.source}/{kind}/{period}：{code}，{lo.date()} 至 {hi.date()}"
                )
            if (
                "pre_close" in b
                and fq not in (None, "none")
                and (b.pre_close.sub(b.close.shift()).abs() > 0.011).any()
            ):
                self.fail(
                    f"{code} 存在除权或行情断点，未配置复权因子，拒绝使用未复权价冒充前复权价"
                )
            b["money"] = b.amount
            if "volume" in keys:
                if not b.volume_unit.isin(["lots", "shares"]).all():
                    self.fail(f"{code} 成交量单位未核实")
                b["volume"] = b.volume.where(b.volume_unit == "shares", b.volume * 100)
            b["paused"] = b.volume.eq(0)
            # No locally verified historical limits: BulletTrade applies its documented estimate.
            for k in ("high_limit", "low_limit"):
                if k in keys:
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
        return rows.loc[security].to_dict() if security in rows.index else {}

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

