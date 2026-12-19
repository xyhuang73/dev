"""ES13 V3 只读探针。分钟回测 2021-02-22 至 2021-11-19，或只跑其中一个检查日。
只构造指定日期的截面，无持仓、冷却记录或 EMA 预热。复制带 [E13] 的日志。

【策略说明】
只读截面诊断，验证 PTrade 数据接口。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 只计算候选与指标，不提交买单。

【卖出条件】
1. 不维护持仓，不提交卖单。
"""
from types import SimpleNamespace
from datetime import datetime, timedelta
from time import monotonic
import numpy as np
import pandas as pd

WATCH = {
    '20210222': ['002316.SZ','300071.SZ','002199.SZ','000609.SZ','300278.SZ'],
    '20210510': ['300270.SZ','300235.SZ','002622.SZ','300022.SZ','002858.SZ'],
    '20210513': ['300264.SZ','002622.SZ','300270.SZ','300235.SZ','300807.SZ'],
    '20210604': ['300270.SZ','300097.SZ','603133.SS','300654.SZ','300807.SZ'],
    '20211119': ['600421.SS','300521.SZ','000679.SZ','000691.SZ','002893.SZ','000017.SZ']
}


def initialize(context):
    if is_trade():
        raise RuntimeError('仅用于回测')
    set_universe(['000300.SS'])
    g.min_listing_days, g.init_stock_count, g.limit_days_window = 365, 800, 452
    g.mv_weight, g.rs_weight, g.limit_top_fraction = .5, .2, .17
    g.stoploss_cooldown = {}
    g._history_verbose = False
    run_daily(context, inspect_day, time='09:55')
    log.info('[E13] START 20210222 20210510 20210513 20210604 20211119')


def handle_data(context, data):
    pass


def inspect_day(context):
    g._clock = _now(context)
    key = g._clock.strftime('%Y%m%d')
    if key not in WATCH:
        return
    codes, end = WATCH[key], context.previous_date
    log.info('[E13] %s BEGIN asof=%s' % (key, end))
    g.relative5, g.candidate_ranks, g.limit_counts = {}, {}, {}
    g._halt_cache = {}
    ret3, eligible, top = {}, [], []
    try:
        pool, ratios = _market_slice(end, _sessions(end, 21), 365, 800)
        pos, width = market_measures(ratios, 5)
        r3 = ratios[-3:].prod(axis=0)-1
        r5 = ratios[-5:].prod(axis=0)-1
        log.info('[E13] %s pool=%s positive=%s width=%s pool3=%s pool5=%s' %
                 (key,len(pool),pos,width,r3.mean(),r5.mean()))
        if len(pool) == 800 and pos is not None and width is not None:
            ret3 = dict(zip(pool, r3))
            g.relative5 = dict(zip(pool, r5-r5.mean()))
            initial, quotes = collect_tradable_universe(context)
            eligible = filter_unheld_at_price_limits(context, select_smallest_market_caps(initial), quotes)
            top = screen_by_historical_limit_up_count(context, eligible, 452, .17)
            ranked = rank_by_price_to_startpoint(context, top, 452)
            log.info('[E13] %s eligible=%s selected=%s top10=%s' % (key,len(eligible),len(top),ranked[:10]))
    except Exception as exc:
        log.warning('[E13] %s RANK_ERROR %s' % (key,exc))
    for code in codes:
        try:
            inspect_symbol(key, end, code, ret3, eligible, top)
        except Exception as exc:
            log.warning('[E13] %s %s ERROR %s' % (key,code,exc))
    log.info('[E13] %s END' % key)


def inspect_symbol(key, end, code, ret3, eligible, top):
    listed = _security_info(code).start_date
    try:
        blocks = get_stock_blocks(code) or {}
        log.info('[E13] %s %s HY=%s keys=%s' % (key,code,blocks.get('HY'),list(blocks)))
    except Exception as exc:
        log.warning('[E13] %s %s HY_ERROR %s' % (key,code,exc))
    log.info('[E13] %s %s listed=%s cap=%s pool=%s hits=%s selected=%s rank=%s r3=%s rs5=%s' %
             (key,code,listed,getattr(g, '_caps_values', {}).get(code),code in eligible,g.limit_counts.get(code),
              code in top,g.candidate_ranks.get(code),ret3.get(code),g.relative5.get(code)))
    raw = _price([code],end_date=end,count=452,fields=['open','close','high_limit','low'],fq=None)
    raw = raw.sort_values('time')
    raw['session'] = pd.to_datetime(raw.time).dt.date
    sessions = _sessions(end,452)
    valid = _complete_history(raw,sessions,{code:listed})
    start = _raw_start(raw)
    hits = raw.loc[_raw_hits(raw)]
    log.info('[E13] %s %s raw=%s distinct=%s missing=%s valid=%s first=%s hits=%s last=%s start=%s' %
             (key,code,len(raw),raw.session.nunique(),len(set(sessions)-set(raw.session)),len(valid),
              raw.time.min(),len(hits),hits.time.max(),start))
    pre = _price([code],end_date=end,count=452,fields=['open','close','high_limit','low'],fq='pre')
    pre = pre.sort_values('time')
    pre['session'] = pd.to_datetime(pre.time).dt.date
    low = raw.loc[raw.session==start,'low'].tolist()
    adjusted = pre.loc[pre.session==start,'low'].tolist()
    log.info('[E13] %s %s pre=%s preHits=%s preStart=%s low=%s adjLow=%s lastRaw=%s lastPre=%s quote=%s' %
             (key,code,len(pre),int(_raw_hits(pre).sum()),_raw_start(pre),low,adjusted,
              raw.close.tail(1).tolist(),pre.close.tail(1).tolist(),_quotes([code])[code].last_price))


def _code(value):
    """统一券商返回的长短交易所后缀。"""
    suffix = {'XSHG': 'SS', 'SH': 'SS', 'XSHE': 'SZ'}
    stem, sep, exchange = str(value).partition('.')
    return stem + sep + suffix.get(exchange, exchange)



def _now(context):
    return context.blotter.current_dt



def _positions(context):
    return {_code(p.sid): SimpleNamespace(security=_code(p.sid), total_amount=p.amount,
            closeable_amount=p.enable_amount, avg_cost=p.cost_basis, price=p.last_sale_price)
            for p in context.portfolio.positions.values() if p.amount > 0}



def _batches(codes, size=200):
    codes = list(dict.fromkeys(codes))
    # Avoid nested generators in the PTrade runtime.
    return [codes[i:i + size] for i in range(0, len(codes), size)]



def _bar_frame(data, fields):
    items = [(_code(code), rows) for code, rows in (data or {}).items() if len(rows)]
    if not items:
        return pd.DataFrame(columns=['time', 'code', *fields])
    # 结构化数组一次合并，避免每只股票各建一张表。
    dtype = getattr(items[0][1], 'dtype', None)
    if getattr(dtype, 'names', None) and all([getattr(r, 'dtype', None) == dtype for _, r in items]):
        frame = pd.DataFrame.from_records(np.concatenate([r for _, r in items]))
        frame['code'] = np.repeat([c for c, _ in items], [len(r) for _, r in items])
    else:
        frame = pd.concat([pd.DataFrame.from_records(r).assign(code=c) for c, r in items],
                          ignore_index=True)
    raw = frame.pop('datetime')
    # 同一批日线通常只含21个不同日期，先按唯一日期解析一次。
    if fields == ['close', 'volume'] and pd.api.types.is_integer_dtype(raw):
        unique = raw.unique()
        if unique.min() >= 19000101 and unique.max() <= 29991231:
            parsed = pd.to_datetime(unique.astype(str), format='%Y%m%d', errors='coerce')
            if not parsed.isna().any():
                frame['time'] = raw.map(dict(zip(unique, parsed)))
                return frame.reindex(columns=['time', 'code', *fields])
    times = raw.astype(str).str.replace(r'\.0$', '', regex=True)
    dates = pd.Series(pd.NaT, index=frame.index, dtype='datetime64[ns]')
    for width, fmt in ((8, '%Y%m%d'), (12, '%Y%m%d%H%M'), (14, '%Y%m%d%H%M%S'), (17, '%Y%m%d%H%M%S%f')):
        mask = times.str.len() == width
        dates.loc[mask] = pd.to_datetime(times.loc[mask], format=fmt, errors='coerce')
    iso = dates.isna() & times.str.match(r'^\d{4}-\d{2}-\d{2}(?:$|[ T])')
    if iso.any():
        dates.loc[iso] = pd.to_datetime(times.loc[iso], errors='coerce')
    if dates.isna().any():
        i = dates.index[dates.isna()][0]
        log.warning('[行情日期解析失败] code=%s datetime=%r rows=%s' %
                    (frame.at[i, 'code'], times.at[i], int(dates.isna().sum())))
    frame['time'] = dates
    return frame.reindex(columns=['time', 'code', *fields]).dropna(subset=['time'])



def _price(security, start_date=None, end_date=None, frequency='daily', fields=None,
           count=None, panel=True, fq='pre', skip_paused=False, fill_paused=True):
    """按决策函数需要，将 PTrade 结构化行情整理成表。"""
    fields = list(fields or ())
    single = isinstance(security, str)
    codes = [security] if single else security
    if frequency == '1m':
        # PTrade get_price 不包含当日数据，盘中改由 get_history 读取。
        quote_fields = [field for field in fields if field not in ('high_limit', 'low_limit')]
        if not quote_fields:
            quote_fields = ['close']
        frame = _minute(codes, quote_fields, count or 240)
        if start_date is not None and not frame.empty:
            frame = frame[frame.time >= pd.Timestamp(start_date)]
        for field in set(fields) - set(quote_fields):
            limits = _latest(codes, [field], '1d')
            frame[field] = frame['code'].map({code: row[field] for code, row in limits.items()})
    else:
        end = pd.Timestamp(end_date).strftime('%Y%m%d')
        start = pd.Timestamp(start_date).strftime('%Y%m%d') if start_date is not None else None
        rows = [_bar_frame(get_price(batch, start_date=start, end_date=end, frequency='1d',
                                     fields=fields, fq=fq, count=count, is_dict=True), fields)
                for batch in _batches(codes)]
        frame = pd.concat(rows, ignore_index=True) if rows else _bar_frame({}, fields)
    if single:
        return frame.set_index('time').reindex(columns=fields)
    return frame.reindex(columns=['time', 'code', *fields])



def _minute(codes, fields, count):
    frames = [_bar_frame(get_history(count, '1m', fields, security_list=batch, fq=None,
                                     include=True, is_dict=True), fields) for batch in _batches(codes)]
    frame = pd.concat(frames, ignore_index=True) if frames else _bar_frame({}, fields)
    return frame[frame.time.dt.normalize() == pd.Timestamp(g._clock.date())] if not frame.empty else frame



def _history(count, unit, field, security_list):
    if unit != '1m':
        raise ValueError('策略盘中报价只使用 1m')
    rows = _minute(security_list, [field], count)
    return rows.pivot(index='time', columns='code', values=field)



def _latest(codes, fields, unit):
    if unit == '1m':
        frame = _minute(codes, fields, 1)
    else:
        frames = [_bar_frame(get_history(1, '1d', fields, security_list=batch, fq=None,
                                         include=True, is_dict=True), fields) for batch in _batches(codes)]
        frame = pd.concat(frames, ignore_index=True) if frames else _bar_frame({}, fields)
        if not frame.empty:
            frame = frame[frame.time.dt.normalize() == pd.Timestamp(g._clock.date())]
    return frame.drop_duplicates('code', keep='last').set_index('code').to_dict('index')



def _stock_info(codes):
    if getattr(g, '_stock_info_day', None) != g._clock.date():
        g._stock_info_day = g._clock.date()
        g._stock_info = {}
    for batch in _batches([code for code in codes if code not in g._stock_info]):
        if getattr(g, '_count_info', False):
            g._history_calls['资料'] = g._history_calls.get('资料', 0) + 1
        result = get_stock_info(batch, field=['stock_name', 'listed_date']) or {}
        g._stock_info.update({_code(code): item for code, item in result.items()})
    return g._stock_info



def _stock_name(value):
    # NaN 的真值为 True，不能用 `value or code` 兜底后再执行字符串筛选。
    if isinstance(value, (str, np.str_)):
        return str(value).strip() or None
    return None



def _security_info(code):
    info = _stock_info([code]).get(code, {})
    listed = info.get('listed_date')
    return SimpleNamespace(start_date=pd.Timestamp(str(listed)).date() if listed else g._clock.date(),
                           display_name=_stock_name(info.get('stock_name')) or code)



def _quotes(codes):
    codes = list(dict.fromkeys(codes))
    if not codes:
        return {}
    ticks = _latest(codes, ['close'], '1m')
    bands = _latest(codes, ['high_limit', 'low_limit'], '1d')
    infos = _stock_info(codes)
    st, halt = {}, {}
    for batch in _batches(codes):
        st.update({_code(k): v for k, v in (get_stock_status(batch, 'ST') or {}).items()})
        halt.update({_code(k): v for k, v in (get_stock_status(batch, 'HALT') or {}).items()})
    return {code: SimpleNamespace(last_price=ticks.get(code, {}).get('close', np.nan),
            high_limit=bands.get(code, {}).get('high_limit', np.nan),
            low_limit=bands.get(code, {}).get('low_limit', np.nan),
            is_st=st.get(code, True), paused=halt.get(code, True),
            name=_stock_name(infos.get(code, {}).get('stock_name'))) for code in codes}



def _history_request(kind, batch, day):
    key = day.strftime('%Y%m%d')
    if kind == '市值':
        frame = get_fundamentals(batch, 'valuation', fields=['total_value'], date=key)
        if frame is None or frame.empty:
            return {}
        return {_code(c): v for c, v in frame['total_value'].items()}
    if kind == 'ST':
        data = get_stock_status(batch, 'ST', query_date=key)
    else:
        data = get_price(batch, end_date=key, frequency='1d', fields=['close', 'volume'],
                         fq='pre', count=21, is_dict=True)
    return {_code(c): v for c, v in (data or {}).items()}



def _history_data(kind, codes, day):
    # 大批次不完整时只补缺失证券。明显截断或接口拒绝时后续使用原批量。
    if not hasattr(g, '_small_batches'):
        g._small_batches = set()
    counts = getattr(g, '_history_calls', {})
    limit = 500 if kind == '市值' else 400
    result = {}
    if kind in g._small_batches:
        limit = 200
    for batch in _batches(codes, limit):
        missing = batch
        if len(batch) > 200 and kind not in g._small_batches:
            counts[kind] = counts.get(kind, 0) + 1
            try:
                rows = _history_request(kind, batch, day)
            except Exception as exc:
                log.warning('[ES13_V3] %s 大批次失败，改用200只重查 %s' % (kind, exc))
                rows = {}
            # 避免接口按总行数截断，导致部分股票只拿到短窗口。
            missing = [c for c in batch if c not in rows or
                       (kind == '日线' and len(rows[c]) < 21)]
            result.update(rows)
            if len(missing) > len(batch) * 0.1:
                g._small_batches.add(kind)
                log.warning('[ES13_V3] %s 缺少%s/%s，后续按200只查询' %
                            (kind, len(missing), len(batch)))
        for small in _batches(missing):
            counts[kind] = counts.get(kind, 0) + 1
            result.update(_history_request(kind, small, day))
    return result



def _market_caps(codes, day):
    # 仅缓存一个估值日。返回顺序跟随本次传入的股票，保留并列时的稳定排序。
    if getattr(g, '_caps_day', None) != day:
        g._caps_day, g._caps_values = day, {}
    missing = [c for c in codes if c not in g._caps_values]
    if missing:
        g._caps_values.update(_history_data('市值', missing, day))
    values = pd.to_numeric(pd.Series([g._caps_values.get(c, np.nan) for c in codes],
                                     index=codes, dtype=object), errors='coerce')
    return values[values.gt(0) & np.isfinite(values)].sort_values(kind='mergesort')



def _sessions(end, count):
    raw = get_all_trades_days(end.strftime('%Y%m%d'))
    return [pd.Timestamp(str(day)).date() for day in raw[-count:]]



def _ranked_universe(day, min_age):
    shares = get_Ashares(day.strftime('%Y%m%d'))
    codes = sorted([_code(c) for c in shares if c.startswith(('00','30','60'))])
    return _market_caps(codes, day).index.tolist()



def _eligible(batch, day, min_age):
    g._count_info = True
    try:
        info = _stock_info(batch)
    finally:
        g._count_info = False
    cutoff = day - timedelta(days=min_age)
    eligible = []
    for code in batch:
        listed = info.get(code, {}).get('listed_date')
        if listed and pd.Timestamp(str(listed)).date() <= cutoff:
            eligible.append(code)
    flags = _history_data('ST', eligible, day)
    return [c for c in eligible if pd.notna(flags.get(c)) and not flags[c]]



def _adjusted_daily(codes, day):
    return _bar_frame(_history_data('日线', codes, day), ['close', 'volume'])



def _halt_batch(codes, day):
    return get_stock_status(codes, 'HALT', query_date=day.strftime('%Y%m%d')) or {}



def _confirmed_halts(codes, day):
    cache = g._halt_cache.setdefault(day, {})
    missing = [c for c in codes if c not in cache]
    g._halt_hits += len(codes) - len(missing)
    for batch in _batches(missing):
        flags = _timed_history_query('历史停牌', _halt_batch, batch, day)
        for key, value in flags.items():
            if isinstance(value, (bool, np.bool_, int, np.integer)) and value in (0, 1):
                cache[_code(key)] = bool(value)
    return {c for c in codes if cache.get(c, False)}



def _retry_daily(codes, start, end):
    return _price(codes, start_date=start, end_date=end, fields=['close', 'volume'],
                  fq='pre', panel=False)



def _load_missing(cache, codes, start, end, upper):
    # cache 仅属于当前复权截止日。扩大查询区间时只加入未扫描的日期。
    for batch in _batches(codes):
        rows = _timed_history_query('行情补查', _retry_daily, batch, start, end)
        if rows.empty:
            continue
        days = pd.to_datetime(rows.time).dt.date
        mask = (days >= start) & (days < upper)
        for code, day, price, volume in zip(rows.code[mask], days[mask], rows.close[mask], rows.volume[mask]):
            cache[code, day] = (price, volume)



def _valid_close(value):
    return pd.notna(value) and np.isfinite(value) and value > 0



def _prior_prices(codes, window, cache):
    # 每轮只检查更早的一段。缺价且未证实停牌即停止追溯该股。
    pending = list(codes)
    prior = {}
    upper = window[0]
    span = 20
    while pending:
        sessions = _sessions(upper, span + 1)
        if len(sessions) < 2 or sessions[-1] != upper:
            break
        _load_missing(cache, pending, sessions[0], window[-1], upper)
        for day in reversed(sessions[:-1]):
            missing = []
            for code in pending:
                price = cache.get((code, day), (np.nan,))[0]
                if _valid_close(price):
                    prior[code] = price
                else:
                    missing.append(code)
            pending = _confirmed_halts(missing, day) if missing else []
            if not pending:
                break
        if len(sessions) < span + 1:
            break
        upper = sessions[0]
        span *= 2
    return prior



def _repair_windows(pool, window, close):
    invalid = ~np.isfinite(close) | (close <= 0)
    cols = np.flatnonzero(invalid.any(axis=0))
    if not len(cols):
        return
    cache = {}
    _load_missing(cache, [pool[j] for j in cols], window[0], window[-1], window[-1] + timedelta(days=1))
    retried = set()
    for i, day in enumerate(window):
        missing = {}
        for j in np.flatnonzero(invalid[i]):
            code = pool[j]
            price = cache.get((code, day), (np.nan,))[0]
            if _valid_close(price):
                close[i, j] = price
            else:
                missing[code] = j
        if not missing:
            continue
        halted = _confirmed_halts(list(missing), day)
        prior = _prior_prices(halted, window, cache) if i == 0 else {}
        for code, j in missing.items():
            previous = close[i-1, j] if i else prior.get(code, np.nan)
            if code in halted and _valid_close(previous):
                close[i, j] = previous
                continue
            # 批量补查仍有未知缺口时，保留原单股查询，每股每窗口最多一次。
            if len(cols) > 1 and code not in retried:
                retried.add(code)
                single = {}
                _load_missing(single, [code], window[0], window[-1], window[-1] + timedelta(days=1))
                for key, item in single.items():
                    if _valid_close(item[0]):
                        cache[key] = item
                price = cache.get((code, day), (np.nan,))[0]
                if _valid_close(price):
                    close[i, j] = price
                    continue
            price, volume = cache.get((code, day), (np.nan, np.nan))
            reason = 'invalid_close' if (code, day) in cache else 'missing_row'
            log.warning('[扩散行情缺口] asof=%s code=%s prev=%s prev_close=%s day=%s original=%s retry_close=%s volume=%s reason=%s' %
                        (window[-1], code, window[i-1] if i else 'before_window', previous, day,
                         close[i, j], price, volume, reason))
            close[i, j] = np.nan



def _timed_history_query(label, func, *args):
    stat = g._history_timings.setdefault(label, [0, 0.0])
    stat[0] += 1
    report = (getattr(g, '_history_verbose', True) and stat[0] == 1) or stat[0] % 10 == 0
    if report:
        log.info('[ES13_V3 预热] %s 第%s次 开始' % (label, stat[0]))
    started = monotonic()
    result = func(*args)
    elapsed = monotonic() - started
    stat[1] += elapsed
    if report or elapsed >= 5:
        log.info('[ES13_V3 预热] %s 第%s次 返回，耗时 %.1f 秒' % (label, stat[0], elapsed))
    return result



def _market_slice(day, window, min_age, size):
    started = monotonic()
    g._history_timings = {}
    g._history_calls = {}
    g._halt_hits = 0
    if not hasattr(g, '_halt_cache'):
        g._halt_cache = {}
    ranked = _timed_history_query('市值排名', _ranked_universe, day, min_age)
    pool, pieces = [], []
    for batch in _batches(ranked, 400):
        valid = _timed_history_query('资格筛选', _eligible, batch, day, min_age)
        if not valid:
            continue
        bars = _timed_history_query('批量行情', _adjusted_daily, valid, day)
        if bars is None or bars.empty:
            continue
        dates = pd.to_datetime(bars['time']).dt.date
        active = set(bars.loc[(dates == day) & (bars.volume > 0) & (bars.close > 0), 'code'])
        codes = [c for c in valid if c in active][:size-len(pool)]
        if not codes:
            continue
        close = bars.assign(session=dates).pivot(index='session', columns='code', values='close')
        close = close.reindex(index=window, columns=codes).values.astype(float)
        pieces.append(close)
        pool.extend(codes)
        if len(pool) == size:
            break
    prices = np.hstack(pieces) if pieces else np.empty((len(window), 0))
    _repair_windows(pool, window, prices)
    summary = '，'.join(['%s %s次/%.1f秒' % (k, v[0], v[1])
                        for k, v in g._history_timings.items()])
    log.info('[ES13_V3 预热] %s 完成，池=%s，总耗时 %.1f 秒，停牌缓存命中=%s，接口次数=%s，%s' %
             (day, len(pool), monotonic() - started, g._halt_hits, g._history_calls, summary))
    return pool, prices[1:] / prices[:-1]



def _daily_history(codes, **kwargs):
    # 分批获取长周期日线。合并后统一排名，避免各批独立截断。
    parts = []
    for i in range(0, len(codes), 100):
        frame = _price(codes[i:i+100], **kwargs)
        if frame is not None and not frame.empty:
            parts.append(frame)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()



def market_measures(ratios, days):
    # 每列为同一只股票，行按交易日排列；连续价格以窗口首日为 1。
    good = np.isfinite(ratios) & (ratios > 0)
    width = positive = None
    if good[-19:].all():
        prices = np.vstack([np.ones(ratios.shape[1]), ratios[-19:].cumprod(axis=0)])
        width = float(np.mean(prices[-1] > prices.mean(axis=0)))
    if good[-days:].all():
        positive = float(np.mean(ratios[-days:].prod(axis=0) > 1.0 + 1e-12))
    return positive, width



def collect_tradable_universe(context):
    """缓存只覆盖静态资格；即便命中缓存，仍按原顺序刷新宿主的报价快照。"""
    yesterday = context.previous_date
    g.industry_asof = yesterday
    # Reuse only the daily, quote-independent membership. Keep today's ST,
    # liquidity and cooldown checks at the actual callback time.
    day_key = (_now(context).date(), yesterday, g.min_listing_days)
    if getattr(g, '_candidate_day_key', None) != day_key:
        listed = [_code(x) for x in get_Ashares(yesterday.strftime('%Y%m%d'))]
        active = {_code(x) for x in get_Ashares(_now(context).strftime('%Y%m%d'))}
        eligible = filter_excluded_board_prefixes([code for code in listed if code in active])
        _stock_info(eligible)
        g._daily_candidates = filter_by_listing_age(context, eligible)
        g._candidate_day_key = day_key
    current_data = _quotes(g._daily_candidates)
    initial_list = filter_tradable_stock(g._daily_candidates, current_data)
    return filter_stoploss_cooldown(context, initial_list), current_data



def select_smallest_market_caps(initial_list):
    caps = _market_caps(initial_list, g.industry_asof).iloc[:g.init_stock_count]
    g.caps = {_code(c): float(value) for c, value in caps.items()}
    return list(g.caps)



def _complete_history(frame, sessions, listed):
    # 允许停牌行，禁止重复日期、跨窗补行和上市前的占位行冒充完整日线。
    if frame.empty or not sessions:
        return frame.iloc[:0].copy()
    frame = frame.copy()
    frame['session'] = pd.to_datetime(frame.time).dt.date
    frame = frame.loc[frame.session.isin(sessions)]
    counts = frame.groupby('code').session.agg(['size', 'nunique'])
    full = counts.index[(counts['size'] == len(sessions)) & (counts['nunique'] == len(sessions))]
    eligible = [c for c in full if c in listed and listed[c] <= sessions[0]]
    return frame.loc[frame.code.isin(eligible)]



def _raw_hits(frame):
    return (frame.close > 0) & np.isfinite(frame.close) & (frame.close == frame.high_limit)



def screen_by_historical_limit_up_count(context, stock_list, days=2*250, p=0.17):
    g.limit_counts = {}
    g.raw_starts = {}
    if not stock_list:
        return []
    end = context.previous_date
    sessions = _sessions(end, days)
    if len(sessions) != days or sessions[-1] != end or len(set(sessions)) != days:
        log.warning('[E13] DAYS 日历不完整，跳过选股 %s' % end)
        return []
    _stock_info(stock_list)
    listed = {c: _security_info(c).start_date for c in stock_list}
    codes = [c for c in stock_list if listed[c] <= sessions[0]]
    raw = _daily_history(codes, end_date=end, frequency='daily',
                         fields=['open', 'close', 'high_limit'], count=days, panel=False, fq=None)
    df = _complete_history(raw, sessions, listed)
    complete = set(df.code) if not df.empty else set()
    log.info('[E13] DAYS 截止=%s 需要=%s 入池=%s 上市不足=%s 缺行或重复=%s 完整=%s' %
             (end, days, len(stock_list), len(stock_list)-len(codes), len(codes)-len(complete), len(complete)))
    if df.empty:
        return []
    counts = df.loc[_raw_hits(df)].groupby('code').size().reset_index(name='count')
    counts = counts.sort_values(by=['count'], ascending=False)
    total = len(counts)
    limit = int(total * p)
    result = counts.code.tolist()[:limit]
    g.limit_counts = dict(zip(counts.code, counts['count']))
    # 仅在本次主池排名复用原价，不跨交易日缓存大表。
    if result:
        g.raw_starts = {c: _raw_start(group.sort_values('session')) for c, group in
                            df.loc[df.code.isin(result)].groupby('code')}
    log.info('[E13] LIMIT 有涨停=%s 截取=%s 末位次数=%s' %
             (total, limit, g.limit_counts[result[-1]] if result else None))
    return result



def _raw_start(group):
    hits = group.loc[_raw_hits(group)]
    if hits.empty:
        return None
    last = hits.session.iloc[-1]
    down = group.loc[(group.session <= last) & (group.close > 0) & (group.close < group.open)]
    return None if down.empty else down.session.iloc[-1]



def rank_by_price_to_startpoint(context, stock_list, days=2*250):
    starts = g.raw_starts
    g.raw_starts = {}
    codes = [c for c in stock_list if starts.get(c) is not None]
    if not codes:
        return []
    # 原价确定日期。只按同股同日匹配前复权低价，不比较复权后的涨停价。
    adj = _daily_history(codes, end_date=context.previous_date, frequency='daily',
                         fields=['low'], count=days, panel=False, fq='pre')
    if adj.empty:
        return []
    points = adj.loc[pd.to_datetime(adj.time).dt.date == adj.code.map(starts)]
    points = points.loc[~points.code.duplicated(keep=False)]
    lows = {c: low for c, low in zip(points.code, points.low) if _valid_close(low)}
    quotes = _quotes(codes)
    bias = {c: quotes[c].last_price / low for c, low in lows.items()}
    ranking = dual_rank(stock_list, bias, g.caps, g.mv_weight, g.relative5, g.rs_weight)
    g.candidate_ranks = dict(zip(ranking.code, range(1, len(ranking)+1)))
    g.rank_time = _now(context)
    for n, row in enumerate(ranking.head(10).itertuples(index=False), 1):
        c = row.code
        log.info('[E13] RANK %s #%s %s 涨停=%s 起点=%s 复权低=%.5f 现价=%.5f 比值=%.6f 市值=%.2f 价格分=%.6f 市值分=%.6f 相对5日=%s 强度分=%.6f 综合=%.6f' %
                 (g.rank_time, n, c, g.limit_counts[c], starts[c], lows[c], quotes[c].last_price,
                  bias[c], g.caps[c], row.rp, row.mv_rank, g.relative5.get(c), row.rs_rank, row.score))
    return ranking.code.tolist()



def dual_rank(codes, bias, caps, weight, relative=None, rs_weight=0.):
    # 两个分位必须来自相同有效样本；综合分相同则保留涨停筛选的先后次序。
    data = pd.DataFrame({'code': list(codes)})
    data['bias'] = data.code.map(bias).astype(float)
    data['mv'] = data.code.map(caps).astype(float)
    data = data.loc[np.isfinite(data.bias) & np.isfinite(data.mv) & (data.bias > 0) & (data.mv > 0)].copy()
    data['rp'] = data.bias.rank(pct=True, method='average')
    data['mv_rank'] = data.mv.rank(pct=True, method='average')
    data['score'] = (1 - weight) * data.rp + weight * data.mv_rank
    data['rs_rank'] = 0.5
    if relative and rs_weight:
        # 跑赢越多越优。池外股票缺值按中性分位，不硬过滤。
        rs = data.code.map(relative).astype(float)
        strength = (rs.rank(ascending=False, method='average') - 0.5) / max(1, rs.count())
        data['rs_rank'] = strength.fillna(0.5)
        data['score'] = (1 - rs_weight) * data.score + rs_weight * data.rs_rank
    return data.sort_values('score', kind='mergesort')[['code', 'rp', 'mv_rank', 'rs_rank', 'score']]



def filter_tradable_stock(stock_list, current_data):
    filtered = []
    for stock in stock_list:
        quote = current_data[stock]
        if (quote.name and quote.last_price > 0 and not quote.is_st and 'ST' not in quote.name
                and '*' not in quote.name and '退' not in quote.name and not quote.paused):
            filtered.append(stock)
    return filtered



def filter_excluded_board_prefixes(stock_list):
    filtered_list = []
    for stock in stock_list:
        if stock[0] not in ['4', '8'] and stock[:2] != '68':
            filtered_list.append(stock)
    return filtered_list



def filter_unheld_at_price_limits(context, stock_list, current_data):
    if not stock_list:
        return stock_list
    prices = _history(1, unit='1m', field='close', security_list=stock_list)
    held = _positions(context)

    def screen(codes, latest, upper):
        result = []
        for stock in codes:
            if stock in held:
                result.append(stock)
            elif stock in latest and len(latest[stock]):
                price = latest[stock].iloc[-1]
                quote = current_data[stock]
                limit = quote.high_limit if upper else quote.low_limit
                passed = price < limit if upper else price > limit
                if passed:
                    result.append(stock)
        return result
    survivors = screen(stock_list, prices, True)
    # With asynchronous last bars the subset can have a different final row.
    # Preserve the original history(subset) semantics in that exceptional case.
    if survivors and len(prices.index) > 1 and len(survivors) < len(stock_list):
        prices = _history(1, unit='1m', field='close', security_list=survivors)
    return screen(survivors, prices, False)



def filter_by_listing_age(context, stock_list):
    yesterday = context.previous_date
    filtered_list = []
    for stock in stock_list:
        try:
            start_date = _security_info(stock).start_date
            if yesterday - start_date >= timedelta(days=g.min_listing_days):
                filtered_list.append(stock)
        except:
            continue
    return filtered_list



def filter_stoploss_cooldown(context, stock_list):
    today_str = _now(context).strftime('%Y-%m-%d')
    filtered_list = []
    for stock in stock_list:
        if stock in g.stoploss_cooldown:
            stop_date = g.stoploss_cooldown[stock]
            days_diff = (datetime.strptime(today_str, '%Y-%m-%d') -
                        datetime.strptime(stop_date, '%Y-%m-%d')).days
            if days_diff <= g.cooldown_days:
                continue
        filtered_list.append(stock)
    return filtered_list



