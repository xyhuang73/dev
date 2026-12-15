"""ES11_white_ptr | ES11 小市值四态与相对强弱 · 分钟回测专用
ES000012 / PS-ES000012-af624b9e1df42dab，2021 同区间已完成敏感性样本。
首日重建 140 个交易日的独立观察池，需历史估值、状态与复权行情权限。
观察池 800，选股池 840，四态限仓，修正双排名前四再行业去重。
PTrade HY 分类可能仅反映当前行业；税费和撮合以券商回测配置为准。
"""
from types import SimpleNamespace
import traceback
from time import monotonic
import numpy as np
import pandas as pd
from datetime import time, datetime, timedelta

PARAMS = {
    'mv_weight': 0.5,
    'diff_pool': 800,
    'diff_days': 5,
    'diff_fast': 6,
    'rs_weight': 0.2,
    'panic_ratio': 0.2,
    'repair_ratio': 0.4,
    'strong_width': 0.5,
    'stop_freeze_count': 2,
    'diff_slow': 28,
    'rebalance_day': 5,
    'rebalance_weeks': 2,
    'stock_num': 4,
    'init_stock_count': 840,
    'min_listing_days': 365,
    'limit_days_window': 452,
    'limit_top_fraction': 0.15,
    'industry_cap': 8,
    'enable_empty_months': True,
    'empty_months': [[1, 15, 1, 31], [4, 15, 4, 30]],
    'defensive_assets': ['511880.SS'],
    'run_stoploss': True,
    'stoploss_limit': 0.94,
    'cooldown_days': 5,
    'partial_profit': 1.5,
    'partial_fraction': 0.5,
    'turnover_days': 20,
    'shrink_turnover': 0.003,
    'expand_turnover': 0.08,
    'expand_multiple': 1.8,
    'near_limit_ratio': 0.97,
    'commission_rate': 0.0001,
    'minimum_commission': 1.0,
    'sell_tax': 0.0005,
    'slippage_rate': 0.0002,
}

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
    pieces = [pd.DataFrame.from_records(rows).assign(code=_code(code))
              for code, rows in (data or {}).items() if len(rows)]
    if not pieces:
        return pd.DataFrame(columns=['time', 'code', *fields])
    frame = pd.concat(pieces, ignore_index=True)
    times = frame.pop('datetime').astype(str).str.replace(r'\.0$', '', regex=True)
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


def _valuation_batches(codes, field, day):
    parts = []
    for batch in _batches(codes):
        frame = get_fundamentals(batch, 'valuation', fields=[field], date=day.strftime('%Y%m%d'))
        if frame is None or frame.empty:
            log.warning('估值数据为空：%s，跳过该批次 %s 只股票' % (day, len(batch)))
        elif field not in frame:
            raise ValueError('PTrade valuation 缺少字段 %s' % field)
        else:
            parts.append(frame[field])
    return parts


def _cap_rank(codes, field, day):
    series = _valuation_batches(codes, field, day)
    if not series:
        return []
    values = pd.to_numeric(pd.concat(series), errors='coerce')
    values = values[values.gt(0) & np.isfinite(values)]
    return list(dict.fromkeys([_code(s) for s in values.sort_values(kind='mergesort').index]))


def _valuation(code, end_date, fields, count=1):
    # PTrade a_floats 单位股；内部换手率公式沿用万股口径。
    parts = _valuation_batches([code], 'a_floats', end_date)
    shares = pd.to_numeric(pd.concat(parts), errors='coerce') if parts else pd.Series(dtype=float)
    return pd.DataFrame({'circulating_cap': shares / 10000.0})


def _industry(security, date=None):
    day = g._clock.date()
    if getattr(g, '_industry_day', None) != day:
        g._industry_day, g._industry_cache = day, {}
    result = {}
    for code in security:
        if code not in g._industry_cache:
            blocks = get_stock_blocks(code) or {}
            g._industry_cache[code] = {'sw_l2_options': [
                {'industry_name': item[1]} for item in (blocks.get('HY') or []) if len(item) >= 2]}
        result[code] = g._industry_cache[code]
    return result


def before_trading_start(context, data):
    g._clock = _now(context)
    log.info('[ES11 盘前] 开始准备，历史截止日=%s' % context.previous_date)
    prepare_trading_day(context)


def handle_data(context, data):
    # PTrade 回测入口；决策由盘前钩子和定时任务驱动。
    pass


def _scheduled_rebalance(context):
    day = _now(context).date()
    monday = day - timedelta(days=day.weekday())
    sunday = monday + timedelta(days=6)
    if g._rebalance_week != monday:
        # 券商日历返回 ndarray，元素可能是旧版 pandas 不接受的 numpy.str_。
        # 先转 Python 字符串，只解析当周；用完整自然周，避免截断回测时提前调仓。
        first, last = monday.strftime('%Y%m%d'), sunday.strftime('%Y%m%d')
        sessions = set()
        for raw in get_all_trades_days(last):
            key = str(raw)[:10].replace('-', '')[:8]
            if first <= key <= last:
                sessions.add(datetime.strptime(key, '%Y%m%d').date())
        if day not in sessions:
            log.warning('PTrade 交易日历缺少当前交易日 %s，本次跳过调仓检查。' % day)
            return
        g._rebalance_sessions = sorted(sessions)
        g._rebalance_week = monday
    sessions = g._rebalance_sessions
    if day == sessions[min(g.rebalance_day, len(sessions)) - 1]:
        try:
            mark_due(context)
        except Exception:
            # 券商输出有时只留下异常末行；补齐回调调用栈，不吞掉异常。
            log.error('[ES11 调仓异常]\n' + traceback.format_exc())
            raise



def _order_code(item):
    return _code(getattr(item, 'symbol', None) or getattr(item, 'security', None) or getattr(item, 'sid', ''))


def _order_buy(item):
    return str(getattr(item, 'entrust_bs', '1')) in ('1','B','BUY')



def _sessions(end, count):
    raw = get_all_trades_days(end.strftime('%Y%m%d'))
    return [pd.Timestamp(str(day)).date() for day in raw[-count:]]


def _ranked_universe(day, min_age):
    shares = get_Ashares(day.strftime('%Y%m%d'))
    codes = sorted([_code(c) for c in shares if c.startswith(('00','30','60'))])
    return _cap_rank(codes, 'total_value', day)


def _eligible(batch, day, min_age):
    status = get_stock_status(batch, 'ST', query_date=day.strftime('%Y%m%d')) or {}
    flags = {_code(k): v for k, v in status.items()}
    _stock_info(batch)
    return [c for c in batch if pd.notna(flags.get(c)) and not flags[c]
            and day - _security_info(c).start_date >= timedelta(days=min_age)]


def _adjusted_daily(codes, day):
    return _price(codes, end_date=day, count=21, fields=['close','volume'], fq='pre', panel=False)



def _history_windows(end, warmup):
    # 首次逐日重建历史股票池，不用今天的成分回填。以后只处理新增交易日。
    end = pd.Timestamp(end).date()
    days = _sessions(end, warmup + 20)
    if not days or days[-1] != end:
        return []
    last = g.signal_asof
    if last is not None and last not in days:
        g.samples = 0
        g.ema.clear()
    return [days[i-20:i+1] for i in range(20, len(days))
            if last is None or days[i] > last]


def _historical_halt(code, day):
    flags = get_stock_status([code], 'HALT', query_date=day.strftime('%Y%m%d')) or {}
    for key, value in flags.items():
        if _code(key) == code and isinstance(value, (bool, np.bool_, int, np.integer)):
            return value == 1
    return False


def _retry_daily(code, start, end):
    frame = _price([code], start_date=start, end_date=end, fields=['close', 'volume'],
                   fq='pre', panel=False)
    frame = frame.loc[frame.code == code].copy()
    frame.index = pd.to_datetime(frame.time).dt.date
    return frame


def _valid_close(value):
    return pd.notna(value) and np.isfinite(value) and value > 0


def _repair_window(code, window, original):
    # 显式日期补查。始终以同一历史日为复权截止日。
    rows = _timed_history_query('单股补查', _retry_daily, code, window[0], window[-1])
    values = original.copy()
    prior = np.nan
    for i, day in enumerate(window):
        if _valid_close(values[i]):
            prior = values[i]
            continue
        row = rows.loc[day] if day in rows.index else None
        price = row['close'] if row is not None else np.nan
        volume = row['volume'] if row is not None else np.nan
        if _valid_close(price):
            values[i] = price
        elif _historical_halt(code, day):
            if i == 0:
                # 从窗口前一交易日倒查；任何未经证实的缺口都会切断延续。
                span = 21
                while True:
                    sessions = _sessions(day, span)
                    if not sessions or sessions[-1] != day or len(sessions) < 2:
                        break
                    earlier = _timed_history_query('单股补查', _retry_daily, code, sessions[0], window[-1])
                    blocked = False
                    for prev in reversed(sessions[:-1]):
                        candidate = earlier.at[prev, 'close'] if prev in earlier.index else np.nan
                        if _valid_close(candidate):
                            prior = candidate
                            break
                        if not _historical_halt(code, prev):
                            blocked = True
                            break
                    if blocked or _valid_close(prior) or len(sessions) < span:
                        break
                    span *= 2
            values[i] = prior
        else:
            values[i] = np.nan
        if not _valid_close(values[i]):
            prev_day = window[i-1] if i else 'before_window'
            reason = 'missing_row' if row is None else 'invalid_close'
            log.warning('[扩散行情缺口] asof=%s code=%s prev=%s prev_close=%s day=%s original=%s retry_close=%s volume=%s reason=%s' %
                        (window[-1], code, prev_day, prior, day, original[i], price, volume, reason))
        prior = values[i]
    return values


def _timed_history_query(label, func, *args):
    stat = g._history_timings.setdefault(label, [0, 0.0])
    stat[0] += 1
    report = stat[0] == 1 or stat[0] % 10 == 0
    if report:
        log.info('[ES11 预热] %s 第%s次 开始' % (label, stat[0]))
    started = monotonic()
    result = func(*args)
    elapsed = monotonic() - started
    stat[1] += elapsed
    if report or elapsed >= 5:
        log.info('[ES11 预热] %s 第%s次 返回，耗时 %.1f 秒' % (label, stat[0], elapsed))
    return result


def _market_slice(day, window, min_age, size):
    started = monotonic()
    g._history_timings = {}
    ranked = _timed_history_query('市值排名', _ranked_universe, day, min_age)
    pool, pieces = [], []
    for batch in _batches(ranked):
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
        invalid = ~np.isfinite(close) | (close <= 0)
        for col in np.flatnonzero(invalid.any(axis=0)):
            close[:, col] = _repair_window(codes[col], window, close[:, col])
        pieces.append(close[1:] / close[:-1])
        pool.extend(codes)
        if len(pool) == size:
            break
    summary = '，'.join(['%s %s次/%.1f秒' % (k, v[0], v[1])
                        for k, v in g._history_timings.items()])
    log.info('[ES11 预热] %s 完成，池=%s，总耗时 %.1f 秒，%s' %
             (day, len(pool), monotonic() - started, summary))
    return pool, np.hstack(pieces) if pieces else np.empty((20, 0))


def initialize(context):
    for name, value in PARAMS.items():
        setattr(g, name, value)
    g.signal_asof = None
    if is_trade():
        raise RuntimeError('ES11_white_ptr 仅用于回测')
    g._rebalance_week = None
    set_universe(['000300.SS'] + g.defensive_assets)
    set_slippage(slippage=g.slippage_rate)
    for asset in ('STOCK', 'ETF'):
        set_commission(commission_ratio=g.commission_rate, min_commission=g.minimum_commission, type=asset)
    g.buy_slots = 0
    g.stopped_today = set()
    g.relative5 = {}
    g.market_state = 'unknown'
    g.last_allow = g.allow = None
    g.signal_day = g.due_day = g.plan_day = None
    g.pending_fund = False
    g.ema = {}
    g.samples = 0
    # ==============================

    g.python_rebalance_day = g.rebalance_day - 1
    g.pass_april = g.enable_empty_months
    g.no_trading_buy = g.defensive_assets

    g.before_market_open_executed = False
    g.enhance_return_enabled = False

    g.hold_list = []
    g.yesterday_HL_list = []
    g.target_list = []
    g.not_buy_again = []

    g.stoploss_cooldown = {}


    g.up_price = 20
    g.reason_to_sell = ''
    g.stoploss_strategy = 1

    g.HV_control = False
    g.HV_duration = 120
    g.HV_ratio = 0.9

    g.no_trading_hold_signal = False
    g.no_trading_today_signal = False

    run_daily(context, _scheduled_rebalance, time='09:45')
    run_daily(context, dispatch, time='09:55')
    run_daily(context, check_cost_based_exits, time='09:56')
    run_daily(context, retry_after_fund_exit, time='10:05')
    run_daily(context, cancel_open_orders_and_trim_positions, time='10:12')
    run_daily(context, run_afternoon_exit_and_refill, time='14:20')
    run_daily(context, enter_defensive_allocation, time='14:50')
    run_daily(context, run_afternoon_exit_and_refill, time='14:55')

    log.info("策略初始化完成")
    log.info(f"调仓日: 星期{g.rebalance_day}，每{g.rebalance_weeks}周调仓一次")
    log.info(f"小市值扩散择时: {g.diff_days}日 EMA{g.diff_fast}/{g.diff_slow}")
    if g.enable_empty_months:
        log.info(f"空仓月份: {g.empty_months}")


def is_rebalance_week(context):
    week_index = _now(context).date().toordinal() // 7
    return week_index % g.rebalance_weeks == 0


# ======================================================================
# 03 盘前准备、小市值扩散择时与日历防御
# ======================================================================

def audit(context, **fields):
    log.info('[ES11] %s' % fields)


def update_ema(state, span, value):
    # pandas ewm(adjust=True): 同时累积带衰减的分子和权重。
    num, den = state.get(span, (0., 0.))
    q = 1 - 2 / (span + 1)
    num, den = value + q * num, 1 + q * den
    state[span] = (num, den)
    return num / den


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


def diffusion_state(context):
    g.relative5 = {}
    warmup = max(140, 5 * g.diff_slow)
    fields = {'diff_ok': None}
    log.info('[ES11 预热] 开始查询交易日历，截止日=%s' % context.previous_date)
    started = monotonic()
    windows = _history_windows(context.previous_date, warmup)
    log.info('[ES11 预热] 日历返回，本次处理 %s 个历史日，耗时 %.1f 秒' %
             (len(windows), monotonic() - started))
    for index, window in enumerate(windows, 1):
        log.info('[ES11 预热 %s/%s] 开始处理 %s' % (index, len(windows), window[-1]))
        day = window[-1]
        pool, ratios = _market_slice(day, window, g.min_listing_days, g.diff_pool)
        g.signal_asof = day
        fields = dict(asof=str(day), pool=len(pool), diff_ok=None)
        positive, width = market_measures(ratios, g.diff_days) if len(pool) == g.diff_pool else (None, None)
        fields.update(positive=positive, width20=width)
        if positive is None:
            # 不跨未知缺口连接两段 EMA。重新积累足够有效截面前暂停交易。
            g.ema.clear()
            g.samples = 0
            log.warning(f'[扩散缺数] {day} 有效池 {len(pool)}')
            continue
        fast = update_ema(g.ema, g.diff_fast, positive)
        slow = update_ema(g.ema, g.diff_slow, positive)
        g.samples += 1
        fields.update(fast=fast, slow=slow, samples=g.samples)
        if g.samples >= warmup:
            fields['diff_ok'] = fast > slow
    if fields.get('asof') != str(pd.Timestamp(context.previous_date).date()):
        return {'diff_ok': None}
    # 复用 T-1 的日收益截面；不使用当日收盘，也不额外请求历史行情。
    if fields['diff_ok'] is not None and fields['width20'] is not None:
        gains = ratios[-5:].prod(axis=0) - 1.
        avg = float(gains.mean())
        fields['pool_return5'] = avg
        g.relative5 = {code: float(ret - avg)
                       for code, ret in zip(pool, gains)}
    return fields


def market_policy(block, diff, positive, width):
    # 返回状态、持仓许可、允许新增买入时的总持股上限；不因退潮机械清仓。
    if block:
        return 'calendar', False, 0
    if diff is None or positive is None or width is None:
        return 'unknown', None, 0
    if positive < g.panic_ratio:
        return 'weak', False, 0
    if width >= g.strong_width and positive >= 0.50:
        return 'strong', True, g.stock_num
    if diff and positive >= g.repair_ratio:
        return 'repair', True, max(1, g.stock_num // 2)
    if width >= 0.35 or positive >= g.repair_ratio:
        return 'fade', True, 0
    return 'weak', False, 0


def mark_due(context):
    if is_rebalance_week(context):
        g.due_day = _now(context).date()


def prepare_trading_day(context):
    today = _now(context).date()
    if g.signal_day == today:
        return
    g.pending_fund = False
    g.reason_to_sell = ''
    g.hold_list = []
    for position in list(_positions(context).values()):
        g.hold_list.append(position.security)

    if g.hold_list != []:
        df = _price(g.hold_list, end_date=context.previous_date, frequency='daily',
                      fields=['close', 'high_limit', 'low_limit'], count=1, panel=False, fill_paused=False)
        if df is None or df.empty:
            log.warning('持仓昨日日线不可用，无法确认昨日涨停；继续执行盘前市场状态检查')
            g.yesterday_HL_list = []
        else:
            df = df[df['close'] == df['high_limit']]
            g.yesterday_HL_list = list(df['code'])
    else:
        g.yesterday_HL_list = []

    snapshot = diffusion_state(context)
    block = is_calendar_defense_window(context)
    g.stopped_today = set()
    g.market_state, g.allow, g.buy_slots = market_policy(
        block, snapshot['diff_ok'], snapshot.get('positive'), snapshot.get('width20'))
    g.edge = g.allow is True and g.last_allow is not True
    g.no_trading_today_signal = not g.buy_slots
    audit(context, event='market', block=block, allow=g.allow, previous=g.last_allow,
          edge=g.edge, state=g.market_state, buy_slots=g.buy_slots, **snapshot)
    if g.allow is not None:
        g.last_allow = g.allow
    g.signal_day = today
    if g.buy_slots:
        exit_defensive_allocation(context)

    # 清理过期的止损冷却记录
    today_str = _now(context).strftime('%Y-%m-%d')
    expired_stocks = []
    for stock, stop_date in g.stoploss_cooldown.items():
        if (datetime.strptime(today_str, '%Y-%m-%d') -
            datetime.strptime(stop_date, '%Y-%m-%d')).days > g.cooldown_days:
            expired_stocks.append(stock)
    for stock in expired_stocks:
        del g.stoploss_cooldown[stock]


def is_calendar_defense_window(context):
    if not g.enable_empty_months:
        return False

    today = _now(context)
    current_year = today.year
    for start_month, start_day, end_month, end_day in g.empty_months:
        start_date = datetime(current_year, start_month, start_day)
        if end_month < start_month:
            end_year = current_year + 1
        else:
            end_year = current_year
        try:
            end_date = datetime(end_year, end_month, end_day)
        except ValueError:
            if end_month == 12:
                next_month = 1
                next_year = end_year + 1
            else:
                next_month = end_month + 1
                next_year = end_year
            end_date = datetime(next_year, next_month, 1) - timedelta(days=1)
        # 沿用原时间比较：止日为 00:00，盘前回调已超过止日。
        if start_date <= today <= end_date:
            return True
    return False


# ======================================================================
# 04 选股：最小总市值、涨停基因、起点比值排序、行业去重
# ======================================================================

def sw_level2_industry_names(info):
    # 行业数据可能返回多个归属。
    options = info.get('sw_l2_options', [info.get('sw_l2', {})])
    return tuple(dict.fromkeys([item['industry_name'] for item in options if item.get('industry_name')]))


def collect_tradable_universe(context):
    """缓存只覆盖静态资格；即便命中缓存，仍按原顺序刷新宿主的报价快照。"""
    yesterday = context.previous_date
    # Reuse only the daily, quote-independent membership. Keep today's ST,
    # liquidity and cooldown checks at the actual callback time.
    day_key = (_now(context).date(), yesterday, g.min_listing_days)
    if getattr(g, '_candidate_day_key', None) != day_key:
        listed = [_code(x) for x in get_Ashares(yesterday.strftime('%Y%m%d'))]
        eligible = filter_excluded_board_prefixes(listed)
        _stock_info(eligible)
        g._daily_candidates = filter_by_listing_age(context, eligible)
        g._candidate_day_key = day_key
    current_data = _quotes(g._daily_candidates)
    initial_list = filter_tradable_stock(g._daily_candidates, current_data)
    return filter_stoploss_cooldown(context, initial_list), current_data


def select_smallest_market_caps(initial_list):
    parts = _valuation_batches(initial_list, 'total_value', g.industry_asof)
    if not parts:
        return []
    caps = pd.to_numeric(pd.concat(parts), errors='coerce')
    caps = caps[(caps > 0) & np.isfinite(caps)].sort_values(kind='mergesort').iloc[:g.init_stock_count]
    g.caps = {_code(c): float(value) for c, value in caps.items()}
    return list(g.caps)


def select_stock_candidates(context):
    """按 ES11 双排名筛选；返回有序候选，不分配现金、不提交订单。"""
    if g.no_trading_today_signal:
        return []

    g.industry_asof = context.previous_date
    initial_list, current_data = collect_tradable_universe(context)
    # 先按市值截取，再剔除封涨跌停的未持仓股，不回头补足市值名额。
    initial_list = select_smallest_market_caps(initial_list)
    initial_list = filter_unheld_at_price_limits(context, initial_list, current_data)

    if not initial_list:
        return []
    highlimit_list = screen_by_historical_limit_up_count(context, initial_list, g.limit_days_window, p=g.limit_top_fraction)
    if not highlimit_list:
        return []
    startpoint_list = rank_by_price_to_startpoint(context, highlimit_list, g.limit_days_window)
    # 先截断，再去重；不从第五名起递补。
    selected_stocks = select_one_stock_per_industry(startpoint_list[:4])
    final_list = selected_stocks[:g.stock_num*2]
    log.info(f'今日选股结果（共{len(final_list)}只）: {final_list[:min(10, len(final_list))]}')
    return final_list


def screen_by_historical_limit_up_count(context, stock_list, days=2*250, p=0.15):
    df = _price(
        stock_list, end_date=context.previous_date, frequency="daily",
        fields=["close", "high_limit"], count=days, panel=False, fq=None,
    )
    hits = df[df["close"] == df["high_limit"]]
    grouped_result = hits.groupby('code').size().reset_index(name='count')
    grouped_result = grouped_result.sort_values(by=["count"], ascending=False)
    total = len(grouped_result)
    # 分母仅包括收盘涨停过的股票；向下取整可能得到零只。
    limit = int(total*p)
    result_list = grouped_result['code'].tolist()[:limit]
    log.info(f"涨停基因筛选（前{p*100:.0f}%）：{len(result_list)}只股票")
    return result_list


def rank_by_price_to_startpoint(context, stock_list, days=2*250):
    df = _price(
        stock_list, end_date=context.previous_date, frequency="daily",
        fields=["open", "low", "close", "high_limit"], count=days, panel=False,
        fq="pre",
    )
    stock_start_point = {}
    stock_price_bias = {}
    current_data = _quotes(stock_list)

    for code, group in df.groupby('code'):
        group = group.sort_values('time')
        limit_hit_rows = group[group['close'] == group['high_limit']]
        if not limit_hit_rows.empty:
            latest_limit_hit = limit_hit_rows.iloc[-1]
            latest_limit_index = latest_limit_hit.name
            previous_rows = group[group.index <= latest_limit_index].iloc[::-1]
            for idx, row in previous_rows.iterrows():
                if row['close'] < row['open']:
                    low = row['low']
                    if np.isfinite(low) and low > 0:
                        stock_start_point[code] = low
                    break

    for code, start_point in stock_start_point.items():
        last_price = current_data[code].last_price
        # 比值小者优先；保留跌破参考起点的股票，不按与 1 的距离排。
        bias = last_price / start_point
        stock_price_bias[code] = bias

    ranking = dual_rank(stock_list, stock_price_bias, g.caps, g.mv_weight, g.relative5, g.rs_weight)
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
    if relative and rs_weight:
        # 跑赢越多越优。池外股票缺值按中性分位，不硬过滤。
        rs = data.code.map(relative).astype(float)
        strength = (rs.rank(ascending=False, method='average') - 0.5) / max(1, rs.count())
        data['score'] = (1 - rs_weight) * data.score + rs_weight * strength.fillna(0.5)
    return data.sort_values('score', kind='mergesort')[['code', 'rp', 'mv_rank', 'score']]


def select_one_stock_per_industry(stock_list):
    if not stock_list:
        return []
    industries = _industry(security=stock_list, date=g.industry_asof) or {}
    selected_stocks = []
    industry_list = []
    for stock_code in stock_list:
        names = sw_level2_industry_names(industries.get(stock_code) or {})
        if not names:
            log.warning(f'[行业去重] {stock_code} 无有效券商行业，跳过')
            continue
        industry_name = None
        for n in names:
            if n not in industry_list:
                industry_name = n
                break
        if industry_name is not None:
            industry_list.append(industry_name)
            selected_stocks.append(stock_code)
            if len(industry_list) >= g.industry_cap:
                break
    return selected_stocks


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


# ======================================================================
# 05 组合：调仓、撤单、建仓与补仓
# ======================================================================

def open_orders():
    orders = get_open_orders() or {}
    return list(orders.values() if hasattr(orders, 'values') else orders)


def occupied(context):
    held = {s for s, pos in _positions(context).items() if pos.total_amount > 0}
    return (held | {_order_code(o) for o in open_orders() if _order_buy(o)}) - set(g.defensive_assets)


def decide_action(allow, due, count, target):
    if allow is None:
        return 'DATA_HOLD'
    if not allow:
        return 'DEFEND'
    if target == 0:
        return 'HOLD'
    if due:
        return 'REBALANCE'
    if not count:
        return 'RECOVER'
    return 'CHECK_REFILL' if count < target else 'HOLD'


def fund_pending(context):
    return (any([s in g.defensive_assets and pos.total_amount > 0 for s, pos in _positions(context).items()])
            or any([_order_code(o) in g.defensive_assets for o in open_orders()]))


def dispatch(context):
    day = _now(context).date()
    if g.signal_day != day or g.plan_day == day:
        return
    count = len(occupied(context))
    # 修复期只分批建仓，不为换股卖掉原持仓。
    action = decide_action(g.allow, day == g.due_day and g.market_state == 'strong', count, g.buy_slots)
    active = action in ('RECOVER', 'REBALANCE', 'CHECK_REFILL')
    waiting = active and fund_pending(context)
    audit(context, event='plan', action=action, due=day == g.due_day, occupied=count, waiting=waiting)
    if not active:
        return
    g.plan_action = action
    g.plan_day = day
    g.target_list = []
    g.pending_fund = waiting
    if not waiting:
        execute_plan(context)


def retry_after_fund_exit(context):
    if g.pending_fund and g.plan_day == _now(context).date() and g.allow:
        g.pending_fund = False
        ready = not fund_pending(context)
        audit(context, event='fund_recheck', ready=ready)
        if ready:
            execute_plan(context)


def execute_plan(context):
    if not can_buy():
        return
    if g.plan_action != 'CHECK_REFILL':
        rebalance_portfolio(context)
        return
    # 普通补缺不修改调仓目标，不卖旧仓；下单时再次核算持仓及在途买单。
    if len(occupied(context)) < g.buy_slots:
        candidates = select_stock_candidates(context)
        if candidates:
            buy_for_empty_slots(context, candidates)


def rebalance_portfolio(context):
    if not g.allow:
        return
    g.hold_list = []
    for position in list(_positions(context).values()):
        g.hold_list.append(position.security)

    g.not_buy_again = []
    g.target_list = select_stock_candidates(context)
    target_list = g.target_list[:g.stock_num*2]
    if not target_list:
        log.warning('没有有效候选，保留原持仓')
        return
    log.info("调仓目标列表: %s" % str(target_list))

    for stock in g.hold_list[:]:
        if (stock not in target_list) and (stock not in g.yesterday_HL_list):
            if stock in _positions(context) and stock not in g.defensive_assets:
                log.info("调仓卖出[%s]" % (stock))
                submit_full_exit(_positions(context)[stock])
        else:
            log.info("继续持有[%s]" % (stock))

    g.hold_list = []
    for position in list(_positions(context).values()):
        g.hold_list.append(position.security)

    buy_for_empty_slots(context, target_list)

    for position in list(_positions(context).values()):
        stock = position.security
        if stock not in g.not_buy_again:
            g.not_buy_again.append(stock)


def cancel_open_orders_and_trim_positions(context):
    if g.plan_day != _now(context).date():
        return
    # ===== 空仓状态跳过 =====
    if g.no_trading_today_signal:
        return

    log.info("=== 10:12 撤单与持仓清理开始 ===")

    orders = open_orders()
    if orders:
        log.info(f"发现{len(orders)}个未成交订单，正在撤销...")
        for order in orders:
            if str(order.status) not in ('3','4','5','6','8','9'):
                cancel_order(order)

    if g.plan_action == 'CHECK_REFILL':
        return  # 仅撤单，禁止按补仓候选清理原持仓。
    target_stocks = []
    if hasattr(g, 'target_list') and g.target_list:
        target_stocks = g.target_list[:g.stock_num]
    if not target_stocks:
        log.info("无目标股票，无需调仓")
        return

    orders_executed = 0
    for stock in list(_positions(context).keys()):
        position = _positions(context)[stock]
        if stock in g.defensive_assets:
            continue
        if position.closeable_amount > 0:
            if stock in getattr(g, 'yesterday_HL_list', []):
                log.info(f"[尾盘调仓] {stock}为昨日涨停股，保留持仓")
                continue
            if stock not in target_stocks:
                order_target(stock, 0)
                log.info(f"[尾盘调仓卖出] {stock}，当前持仓{position.total_amount}股")
                orders_executed += 1

    log.info(f"尾盘共执行{orders_executed}笔卖出订单")
    log.info(f"剩余现金: {context.portfolio.cash:.2f}元")
    log.info("=== 10:12 撤单与持仓清理结束 ===")


def exclude_previously_held_for_refill(stock_list):
    return [stock for stock in stock_list if stock not in g.not_buy_again]


def submit_full_exit(position):
    security = position.security
    order = order_target_value(security, 0)
    if order is None:
        return False
    for item in (get_order(order) or ()):
        if str(item.status) == '8' and abs(item.filled) == abs(item.amount):
            return True
    return False


def can_buy():
    return g.allow is True and g.buy_slots > 0 and len(g.stopped_today) < g.stop_freeze_count


def buy_for_empty_slots(context, target_list, cash=0, buy_number=0):
    if cash <= 0:
        cash = context.portfolio.cash
    if cash <= 0:
        log.info("现金余额不足或为负，无法买入")
        return

    # ===== 空仓状态不买入 =====
    if not can_buy():
        log.info("当前暂停新增买入")
        return

    if g.reason_to_sell == 'stoploss':
        log.info("使用止损后资金进行买入")
        g.reason_to_sell = ''

    reserved = occupied(context)
    position_count = len(reserved)
    target_num = g.stock_num
    # 只减少可买只数，仍按正常满仓空位分配现金，避免两只股票用掉全部资金。
    normal_slots = target_num - position_count
    buy_number = min(buy_number or normal_slots, g.buy_slots - position_count)
    if buy_number <= 0:
        log.info("持仓已满，无需买入")
        return

    log.info('需要买入%d只股票，可用资金%.2f元' % (buy_number, cash))

    if cash > 0 and buy_number > 0:
        valid_targets = []
        current_data = _quotes(target_list)
        for stock in target_list:
            if stock not in reserved and current_data[stock] is not None:
                current_price = current_data[stock].last_price
                if current_price > 0:
                    min_investment = current_price * 100
                    if min_investment <= cash / normal_slots * 1.5:
                        valid_targets.append(stock)
                    else:
                        log.info(f"[买入跳过] {stock}股价过高（{current_price:.2f}），跳过")

        if not valid_targets:
            log.info("没有符合条件的可买入股票")
            return

        value = cash / normal_slots
        bought_num = 0

        for stock in valid_targets:
            if bought_num >= buy_number:
                break
            if stock not in _positions(context) or _positions(context)[stock].total_amount == 0:
                if bought_num < buy_number:
                    current_price = current_data[stock].last_price
                    min_buy_value = current_price * 100
                    if value >= min_buy_value:
                        order = order_target_value(stock, value)
                        if order is None:
                            log.warning(f'买入未受理 {stock}')
                            continue
                        log.info("已提交买入[%s] %.2f元" % (stock, value))
                        if stock not in g.not_buy_again:
                            g.not_buy_again.append(stock)
                        bought_num += 1
                        if len([s for s in _positions(context) if s not in g.defensive_assets]) >= target_num:
                            break
                    else:
                        log.info(f"[买入跳过] {stock}分配资金{value:.0f}元不足购买100股（需{min_buy_value:.0f}元）")
            else:
                log.info("[%s]已持有，跳过" % stock)

        if bought_num == 0:
            log.info("未能成功买入任何股票")
        else:
            log.info("成功买入%d只股票" % bought_num)


def refill_after_exit_signal(context):
    if not can_buy():
        return

    if g.reason_to_sell in ('limitup', 'stoploss'):
        g.hold_list = []
        for position in list(_positions(context).values()):
            g.hold_list.append(position.security)

        real_count = len([s for s in g.hold_list if s not in g.defensive_assets])
        if real_count < g.buy_slots:
            target_list = select_stock_candidates(context)
            target_list = exclude_previously_held_for_refill(target_list)
            target_list = target_list[:min(g.buy_slots - real_count, len(target_list))]
            log.info('有余额可用%.2f元。目标列表: %s' % (context.portfolio.cash, target_list))

            if _now(context).time() < time(14, 30):
                buy_for_empty_slots(context, target_list)
            else:
                log.info('临近收盘，不再买入新股票')
        g.reason_to_sell = ''
    else:
        if context.portfolio.cash > context.portfolio.portfolio_value * 0.05:
            log.info('有余额可用%.2f元，但未触发事件补仓' % context.portfolio.cash)
        g.reason_to_sell = ''


# ======================================================================
# 06 风控：止损止盈、开板与换手退出、防御仓位
# ======================================================================

def check_cost_based_exits(context):
    # ===== 空仓状态跳过 =====
    if g.allow is False:
        return

    if g.run_stoploss:
        if g.stoploss_strategy == 1:
            for stock in list(_positions(context).keys()):
                if stock in g.defensive_assets:
                    continue
                position = _positions(context)[stock]
                cost = position.avg_cost
                price = position.price
                profit_ratio = price / cost - 1

                # 原版全止盈分支被前面的减仓条件覆盖，默认行为仅为减仓。
                if profit_ratio >= g.partial_profit:
                    sell_amount = int(position.total_amount * g.partial_fraction)
                    order_target(stock, position.total_amount - sell_amount)
                    log.info(f"[阶梯止盈] {stock} 盈利{profit_ratio*100:.1f}%，卖出{g.partial_fraction:.0%}持仓")
                elif price < cost * g.stoploss_limit:
                    order_target_value(stock, 0)
                    log.info(f"[止损] {stock}, 成本{cost:.2f}, 现价{price:.2f}, 亏损{(1-price/cost)*100:.1f}%")
                    g.stopped_today.add(stock)
                    audit(context, event='stop_trigger', code=stock, count=len(g.stopped_today),
                          frozen=len(g.stopped_today) >= g.stop_freeze_count)
                    g.reason_to_sell = 'stoploss'
                    g.stoploss_cooldown[stock] = _now(context).strftime('%Y-%m-%d')


def exit_prior_limit_up_if_unsealed(context):
    if g.allow is False:
        return

    now_time = _now(context)
    for stock in g.yesterday_HL_list[:]:
        if stock in _positions(context) and _positions(context)[stock].closeable_amount > 0:
            try:
                current_data = _price(stock, end_date=now_time, frequency='1m',
                                        fields=['close', 'high_limit'], skip_paused=False,
                                        fq='pre', count=1, panel=False, fill_paused=True)
                if len(current_data) > 0 and current_data.iloc[0, 0] < current_data.iloc[0, 1]:
                    log.info("[%s]涨停打开，卖出" % (stock))
                    submit_full_exit(_positions(context)[stock])
                    g.reason_to_sell = 'limitup'
                    if stock in g.yesterday_HL_list:
                        g.yesterday_HL_list.remove(stock)
                else:
                    log.info("[%s]涨停，继续持有" % (stock))
            except Exception as e:
                log.warning("检查涨停状态失败[%s]: %s" % (stock, str(e)))


def run_afternoon_exit_and_refill(context):
    if g.allow is False:
        return
    exit_prior_limit_up_if_unsealed(context)
    check_turnover_exits(context)
    refill_after_exit_signal(context)


def check_turnover_exits(context):
    current_data = _quotes(_positions(context))
    for stock in list(_positions(context).keys()):
        if stock in g.defensive_assets:
            continue
        if current_data[stock].paused == True:
            continue
        if not np.isfinite(current_data[stock].high_limit) or current_data[stock].last_price >= current_data[stock].high_limit * g.near_limit_ratio:
            continue
        if _positions(context)[stock].closeable_amount == 0:
            continue

        rt = calculate_turnover_rate(context, stock, False)
        avg = calculate_turnover_rate(context, stock, True)
        if not np.isfinite(rt) or not np.isfinite(avg) or avg == 0:
            continue

        r_ratio = rt / avg
        action, icon = '', ''
        if avg < g.shrink_turnover:
            action, icon = '缩量', '❄️'
        elif rt > g.expand_turnover and r_ratio > g.expand_multiple:
            action, icon = '放量', '🔥'

        if action:
            log.info(f"{action} {stock} {_security_info(stock).display_name} "
                    f"换手率:{rt:.2%}→均:{avg:.2%} 倍率:{r_ratio:.1f}x {icon}")
            submit_full_exit(_positions(context)[stock])
            g.reason_to_sell = 'limitup'


def calculate_turnover_rate(context, stock, is_avg=False):
    if is_avg:
        end_date = context.previous_date
        df_volume = _price(stock, end_date=end_date, frequency='daily',
                             fields=['volume'], count=g.turnover_days)
        if df_volume is None or len(df_volume) < g.turnover_days:
            return float('nan')  # 无完整均值，不触发本次换手退出
        df_cap = _valuation(stock, end_date=end_date,
                              fields=['circulating_cap'], count=1)
        circulating_cap = df_cap['circulating_cap'].iloc[0] if not df_cap.empty else 0
        if not np.isfinite(circulating_cap) or circulating_cap <= 0:
            return float('nan')
        df_volume['turnover_ratio'] = df_volume['volume'] / (circulating_cap * 10000)
        return df_volume['turnover_ratio'].mean()
    else:
        date_now = _now(context)
        df_vol = _price(stock, start_date=date_now.date(), end_date=date_now,
                          frequency='1m', fields=['volume'], skip_paused=False,
                          fq='pre', panel=True, fill_paused=False)
        if df_vol is None or df_vol.empty:
            return float('nan')
        volume = df_vol['volume'].sum()
        date_pre = context.previous_date
        df_circulating_cap = _valuation(stock, end_date=date_pre,
                                          fields=['circulating_cap'], count=1)
        circulating_cap = df_circulating_cap['circulating_cap'].iloc[0] if not df_circulating_cap.empty else 0
        if not np.isfinite(circulating_cap) or circulating_cap <= 0:
            return float('nan')
        turnover_ratio = volume / (circulating_cap * 10000)
        return turnover_ratio


def enter_defensive_allocation(context):
    # 仅有效禁止信号触发；UNKNOWN 不因缺数卖出。
    if g.allow is False:
        # 保留原处理标志：标志表示已发起防御处理，不代表委托已全部成交。
        selling = {_order_code(o) for o in open_orders() if not _order_buy(o)}
        remaining = [s for s in _positions(context) if s not in g.defensive_assets and s not in selling]
        if remaining:
            for stock in remaining:
                if stock in _positions(context) and stock not in g.defensive_assets:
                    position = _positions(context)[stock]
                    if submit_full_exit(position):
                        log.info("空仓状态卖出[%s]" % stock)
            if g.defensive_assets and not fund_pending(context):
                log.info("空仓期间买入防御性资产: %s" % g.defensive_assets)
                for stock in g.defensive_assets:
                    if context.portfolio.cash > 0:
                        order_target_value(stock, context.portfolio.cash)
                        break
            g.no_trading_hold_signal = True


def exit_defensive_allocation(context):
    if g.no_trading_hold_signal or fund_pending(context):
        selling = {_order_code(o) for o in open_orders() if not _order_buy(o)}
        for stock in g.defensive_assets:
            if stock not in selling and stock in _positions(context):
                position = _positions(context)[stock]
                submit_full_exit(position)
                log.info("结束空仓，卖出防御性资产[%s]" % stock)
        g.no_trading_hold_signal = False

