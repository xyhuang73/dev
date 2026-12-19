"""ES13_V3_white_ptr | PTrade 分钟回测专用，双候选池、试探仓与退潮整仓止盈。
来源 ES000019，聚宽参数快照 53514c14fb74418684d84795b4b2a58d。
参考区间 2021-01-01 至 2021-12-30，初始资金 10000 元。
行业使用 PTrade HY，可能仅反映当前分类。税费和撮合以券商设置为准。

【策略说明】
以小市值股的上涨占比和均线宽度控制仓位，按市值、启动价偏离和相对强度选股。允许空仓时提前试探。辅助池可补充一次入场机会。退潮时动态保护盈利，整仓退出。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 盘前观察 800 只小市值股。近 5 日上涨占比低于 20% 进入弱势。默认日历防御窗口为 1 月 15 至 31 日、4 月 15 至 30 日，优先于市场判断。数据不足时不新买。
2. 强势要求站上 MA20 的占比和上涨占比均达到 50%，目标 4 只。否则扩散快线（6 日）高于慢线（28 日）且上涨占比达到 40% 时为修复，目标 2 只。
3. 其余情况下，均线宽度达到 35% 或上涨占比达到 40% 为退潮，否则为弱势。两者均暂停常规买入。
4. 09:55 检查建仓和补缺，强势时隔周周五换股。过滤停牌、风险警示、新股及不可买标的，按近 452 日涨停次数保留有涨停记录者的前 17%。
5. 按总市值与现价相对启动价的比例双排名，叠加 5 日相对强度。先取前 4 名再按行业去重，不从第 5 名递补。止损股冷却 5 个自然日，当天 2 只触发止损后暂停买入。
6. 退潮或弱势且空仓时，快线减慢线仍为负、连续两次收窄且累计改善至少 3 个百分点，上涨占比至少 20%。前四股近 3 日平均收益为正、跑赢小市值池至少 1.5 个百分点且至少 3 只跑赢，才试买 1 只。
7. 主试探未选中且机会未用时，若上涨占比至少 20%、小市值池近 5 日跑赢指数，检查辅助池。要求近 3 日上涨且跑赢池、近 5 日跑赢指数、量比至少 1、价格高于 10 日均线。合格至少 3 只，择优买 1 只，预算为总资产的 20%。
8. 转入修复时，试探股若在正常名单内则计入名额，否则可额外保留，仍受总持股上限约束。

【卖出条件】
1. 调仓时卖出落选且未受昨日涨停保护的持仓。昨日涨停股在午后检查时开板则退出。
2. 09:56 成本检查时价格低于买入成本的 94% 则止损。
3. 试探股价格不高于成本的 95% 时止损。许可恢复前，快慢线差连续两次下降、上涨占比低于 20% 或试探计龄达到 5 日，任一触发防御退出。
4. 09:56、14:20、14:55 检查动态止盈。仅在退潮且允许持仓时，买入后最高浮盈达到 10%、现价较高点回落至少 6%、仍盈利且低于实时 MA5，整仓卖出。
5. 动态止盈要求全仓可卖、未停牌、未封涨停且无未结委托。实时 MA5 取此前四日收盘和现价的均值。ATR 与相对弱势确认默认关闭。
6. 14:20、14:55 检查换手率，跳过停牌、不可卖或价格达到涨停价 97% 的股票。20 日平均换手低于 0.3%，或当日换手超过 8% 且超过均值的 1.8 倍时退出。
7. 14:50 在防御状态下清理可卖股票，按配置转入防御资产。恢复交易前退出防御资产。
"""
from types import SimpleNamespace
import traceback
from time import monotonic
import numpy as np
import pandas as pd
from datetime import time, datetime, timedelta

PARAMS = {'dynamic_profit': True,
 'profit_activation': 0.1,
 'profit_drawdown': 0.06,
 'profit_ma5': True,
 'profit_atr': False,
 'profit_atr_multiple': 2.0,
 'profit_relative': False,
 'aux_enabled': True,
 'aux_weight': 0.2,
 'aux_limit_fraction': 0.0,
 'repair_half_budget': False,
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
 'init_stock_count': 800,
 'min_listing_days': 365,
 'limit_days_window': 452,
 'limit_top_fraction': 0.17,
 'unknown_industry_cap': 1,
 'industry_cap': 8,
 'enable_empty_months': True,
 'empty_months': [[1, 15, 1, 31], [4, 15, 4, 30]],
 'enable_defensive_etf': False,  # True 开启防御ETF买卖，False 防御时持现金
 'defensive_assets': ['511880.SS'],
 'run_stoploss': True,
 'stoploss_limit': 0.94,
 'cooldown_days': 5,
 'turnover_days': 20,
 'shrink_turnover': 0.003,
 'expand_turnover': 0.08,
 'expand_multiple': 1.8,
 'near_limit_ratio': 0.97,
 'commission_rate': 0.0001,
 'minimum_commission': 1.0,
 'sell_tax': 0.0005,
 'slippage_rate': 0.0002}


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


def _direct_bars(codes, fields, unit, count, fq, start=None, end=None):
    # 新版客户端直接返回日期索引、code 列及行情字段。旧客户端只切换一次。
    mode = 'price' if end is not None else 'history_' + unit
    if not hasattr(g, '_dict_modes'):
        g._dict_modes = set()
    def request(as_dict):
        if end is not None:
            return get_price(codes, start_date=start, end_date=end, frequency=unit,
                             fields=fields, fq=fq, count=count, is_dict=as_dict)
        return get_history(count, unit, fields, security_list=codes, fq=fq,
                           include=True, is_dict=as_dict)

    if mode not in g._dict_modes:
        try:
            data = request(False)
        except (TypeError, ValueError, NotImplementedError) as exc:
            log.warning('[行情] %s 不支持直接取表 %s' % (mode, exc))
            g._dict_modes.add(mode)
            data = None
        if isinstance(data, pd.DataFrame) and set(fields).issubset(data.columns):
            date_col = 'time' if 'time' in data else 'datetime'
            times = data[date_col] if date_col in data else data.index
            if ('code' in data or len(codes) == 1) and pd.api.types.is_datetime64_any_dtype(times):
                frame = data[fields].reset_index(drop=True)
                frame['time'] = np.asarray(times)
                if 'code' in data:
                    labels = data['code']
                    frame['code'] = labels.map({c: _code(c) for c in labels.unique()}).values
                else:
                    frame['code'] = codes[0]
                return frame[['time', 'code'] + fields]
        if isinstance(data, dict):
            g._dict_modes.add(mode)
            return _bar_frame(data, fields)
        if data is not None and not getattr(data, 'empty', False):
            g._dict_modes.add(mode)
            log.warning('[行情] %s 返回格式不兼容，改用字典' % mode)
    return _bar_frame(request(True), fields)


def _price(security, start_date=None, end_date=None, frequency='daily', fields=None,
           count=None, panel=True, fq='pre', skip_paused=False, fill_paused=True):
    """优先使用客户端直接返回的行情表。"""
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
        rows = [_direct_bars(batch, fields, '1d', count, fq, start, end)
                for batch in _batches(codes)]
        frame = pd.concat(rows, ignore_index=True) if rows else _bar_frame({}, fields)
    if single:
        return frame.set_index('time').reindex(columns=fields)
    return frame.reindex(columns=['time', 'code', *fields])


def _minute(codes, fields, count):
    frames = [_direct_bars(batch, fields, '1m', count, None) for batch in _batches(codes)]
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
        frames = [_direct_bars(batch, fields, '1d', 1, None) for batch in _batches(codes)]
        frame = pd.concat(frames, ignore_index=True) if frames else _bar_frame({}, fields)
        if not frame.empty:
            frame = frame[frame.time.dt.normalize() == pd.Timestamp(g._clock.date())]
    return frame.drop_duplicates('code', keep='last').set_index('code').to_dict('index')


def _stock_info(codes):
    if getattr(g, '_stock_info_day', None) != g._clock.date():
        g._stock_info_day = g._clock.date()
        g._stock_info = {}
    missing = [c for c in codes if c not in g._stock_info]
    if missing:
        g._stock_info.update(_history_data('资料', missing, g._clock.date()))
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


def _history_request(kind, batch, day):
    key = day.strftime('%Y%m%d')
    if kind == '市值':
        frame = get_fundamentals(batch, 'valuation', fields=['total_value'], date=key)
        if frame is None or frame.empty:
            return {}
        return {_code(c): v for c, v in frame['total_value'].items()}
    if kind == '资料':
        data = get_stock_info(batch, field=['stock_name', 'listed_date'])
    elif kind == 'ST':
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
    g.candidate_ranks, g.rank_time = {}, None
    log.info('[ES13_V3 盘前] 开始准备，历史截止日=%s' % context.previous_date)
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
            log.error('[ES13_V3 调仓异常]\n' + traceback.format_exc())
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
    return _market_caps(codes, day).index.tolist()


def _eligible(batch, day, min_age):
    info = _stock_info(batch)
    cutoff = day - timedelta(days=min_age)
    eligible = []
    for code in batch:
        listed = info.get(code, {}).get('listed_date')
        if listed and pd.Timestamp(str(listed)).date() <= cutoff:
            eligible.append(code)
    flags = _history_data('ST', eligible, day)
    return [c for c in eligible if pd.notna(flags.get(c)) and not flags[c]]


def _adjusted_daily(codes, day):
    # 优先直接取整批日线，仅对截断或缺失的股票走原分批补查。
    if '日线' in getattr(g, '_small_batches', set()) and len(codes) > 200:
        return pd.concat([_adjusted_daily(batch, day) for batch in _batches(codes)],
                         ignore_index=True)
    if not hasattr(g, '_small_batches'):
        g._small_batches = set()
    counts = getattr(g, '_history_calls', {})
    counts['日线'] = counts.get('日线', 0) + 1
    try:
        bars = _direct_bars(codes, ['close','volume'], '1d', 21, 'pre', end=day.strftime('%Y%m%d'))
    except Exception:
        if len(codes) <= 200:
            raise
        log.warning('[日线] 大批次失败，按200只重查')
        bars = pd.DataFrame(columns=['code'])
    lengths = bars.groupby('code').size().to_dict()
    missing = [code for code in codes if lengths.get(code, 0) < 21]
    if not missing:
        return bars
    if len(missing) > len(codes) * .1 and len(codes) > 200:
        g._small_batches.add('日线')
    retry = _bar_frame(_history_data('日线', missing, day), ['close','volume'])
    if retry.empty:
        return bars
    return pd.concat([bars[~bars.code.isin(retry.code)], retry], ignore_index=True)



def _history_windows(end, warmup):
    # 首次逐日重建历史股票池，不用今天的成分回填。以后只处理新增交易日。
    end = pd.Timestamp(end).date()
    days = _sessions(end, warmup + 20)
    if not days or days[-1] != end:
        return []
    last = g.signal_asof
    if last is not None and last not in days:
        g.samples = 0
        g.gaps.clear()
        g.ema.clear()
    return [days[i-20:i+1] for i in range(20, len(days))
            if last is None or days[i] > last]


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


def _aux_history(end, codes):
    # 同一六日窗口：上证指数五日涨幅、个股昨日原始成交量 / 此前五日均量。
    days = _sessions(end, 6)
    if len(days) != 6 or days[-1] != end or not codes:
        return None
    index = _price('000001.SS', end_date=end, count=6, frequency='daily',
                      fields=['close'], fq=None, skip_paused=False)
    if index is None or len(index) != 6 or not (index.close > 0).all():
        return None
    index = index.sort_index()
    if list(index.index.date) != days:
        return None
    ratios = {}
    for batch in _batches(codes):
        bars = _price(batch, end_date=end, count=6, frequency='daily', fields=['volume'],
                         fq=None, panel=False, skip_paused=False)
        if bars is None or bars.empty:
            continue
        volume = bars.assign(day=pd.to_datetime(bars.time).dt.date).pivot(
            index='day', columns='code', values='volume').reindex(days)
        avg = volume.iloc[:-1].mean(skipna=False)
        ratios.update((volume.iloc[-1] / avg.where(avg > 0)).dropna().to_dict())
    return float(index.close.iloc[-1] / index.close.iloc[0] - 1), ratios


def initialize(context):
    for name, value in PARAMS.items():
        setattr(g, name, value)
    g.signal_asof = None
    if is_trade():
        raise RuntimeError('ES13_V3_white_ptr 仅用于回测')
    g._rebalance_week = None
    set_universe(['000300.SS'] + (g.defensive_assets if g.enable_defensive_etf else []))
    log.info('[防御模式] %s' % ('ETF' if g.enable_defensive_etf else '现金'))
    set_slippage(slippage=g.slippage_rate)
    for asset in ('STOCK', 'ETF'):
        set_commission(commission_ratio=g.commission_rate, min_commission=g.minimum_commission, type=asset)
    log.info("ES13_V3 | 53514c14 | 分钟回测")
    g.entry_times = {}
    g.gaps = []
    g.probe_used = False
    g.probe_code = None
    g.probe_age = 0
    g.probe_exiting = False
    g.unknown_candidates = set()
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

    run_daily(context, exit_defensive_allocation, time='09:31')
    run_daily(context, check_fund_and_rebalance, time='09:45')
    run_daily(context, dispatch, time='09:55')
    run_daily(context, check_cost_based_exits, time='09:56')
    run_daily(context, retry_after_fund_exit, time='10:05')
    run_daily(context, confirm_fund_exit, time='10:10')
    run_daily(context, cancel_open_orders_and_trim_positions, time='10:12')
    run_daily(context, run_afternoon_exit_and_refill, time='14:20')
    run_daily(context, enter_defensive_allocation, time='14:50')
    run_daily(context, retry_defensive_buy, time='14:53')
    run_daily(context, run_afternoon_exit_and_refill, time='14:55')
    run_daily(context, retry_defensive_buy, time='14:56')
    run_daily(context, report_defensive_buy, time='14:59')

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
    log.info('[ES13_V3] %s' % fields)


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
    log.info('[ES13_V3 预热] 开始查询交易日历，截止日=%s' % context.previous_date)
    started = monotonic()
    g._halt_cache = {}
    windows = _history_windows(context.previous_date, warmup)
    log.info('[ES13_V3 预热] 日历返回，本次处理 %s 个历史日，耗时 %.1f 秒' %
             (len(windows), monotonic() - started))
    for index, window in enumerate(windows, 1):
        g._history_verbose = index == 1 and len(windows) > 1
        log.info('[ES13_V3 预热 %s/%s] 开始处理 %s' % (index, len(windows), window[-1]))
        day = window[-1]
        pool, ratios = _market_slice(day, window, g.min_listing_days, g.diff_pool)
        g.signal_asof = day
        fields = dict(asof=str(day), pool=len(pool), diff_ok=None)
        positive, width = market_measures(ratios, g.diff_days) if len(pool) == g.diff_pool else (None, None)
        fields.update(positive=positive, width20=width)
        if positive is None:
            # 不跨未知缺口连接两段 EMA。重新积累足够有效截面前暂停交易。
            g.gaps.clear()
            g.ema.clear()
            g.samples = 0
            log.warning(f'[扩散缺数] {day} 有效池 {len(pool)}')
            continue
        fast = update_ema(g.ema, g.diff_fast, positive)
        slow = update_ema(g.ema, g.diff_slow, positive)
        g.gaps = (g.gaps + [fast - slow])[-3:]
        g.samples += 1
        fields.update(fast=fast, slow=slow, samples=g.samples)
        if g.samples >= warmup:
            fields['diff_ok'] = fast > slow
    g._halt_cache.clear()
    if fields.get('asof') != str(pd.Timestamp(context.previous_date).date()):
        return {'diff_ok': None}
    # 复用 T-1 的收盘/昨收截面；不使用当日收盘，也不额外请求历史行情。
    if fields['diff_ok'] is not None and fields['width20'] is not None:
        ret3 = ratios[-3:].prod(axis=0) - 1.
        g.pool3 = float(ret3.mean())
        g.returns3 = {code: float(r)
                      for code, r in zip(pool, ret3)}
        gains = ratios[-5:].prod(axis=0) - 1.
        avg = float(gains.mean())
        fields['pool_return5'] = avg
        if g.aux_enabled:
            path = ratios[-10:].cumprod(axis=0)
            trend = path[-1] / path.mean(axis=0) - 1
            g.aux_trend = dict(zip(pool, trend))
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
        g.due_day = context.current_dt.date()


def prepare_trading_day(context):
    today = _now(context).date()
    if g.signal_day == today:
        return
    g.profit_exits = set()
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
    # 只在试探仓首次转入修复时调整名额，正常盘前状态及风控仍由 V3 接管。
    g.handoff = g.probe_code if g.market_state == 'repair' else None
    g.probe_ready = False
    g.probe_targets = []
    g.aux_today = False
    g.aux_snapshot = snapshot
    update_probe(context, snapshot)
    audit(context, event='probe_state', state=g.market_state, gaps=g.gaps, ready=g.probe_ready,
          used=g.probe_used, held=g.probe_code, pool3=g.pool3 if g.relative5 else None,
          positive=snapshot.get('positive'), width=snapshot.get('width20'))
    g.edge = g.allow is True and g.last_allow is not True
    g.no_trading_today_signal = not g.buy_slots
    audit(context, event='market', block=block, allow=g.allow, previous=g.last_allow,
          edge=g.edge, state=g.market_state, buy_slots=g.buy_slots, **snapshot)
    if g.allow is not None:
        g.last_allow = g.allow
    g.signal_day = today
    # 防御资产从 09:31 开始退出。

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


def select_stock_candidates(context):
    return rank_candidates(context, observe_only=False)


def rank_candidates(context, observe_only):
    """按 ES13 双排名筛选；返回有序候选，不分配现金、不提交订单。"""
    if g.no_trading_today_signal and not observe_only:
        return []

    g.candidate_ranks, g.rank_time = {}, _now(context)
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
    g.industry_asof = context.previous_date
    if observe_only:
        return startpoint_list[:4]
    selected_stocks = select_one_stock_per_industry(startpoint_list[:4])
    final_list = selected_stocks[:g.stock_num*2]
    log.info(f'今日选股结果（共{len(final_list)}只）: {final_list[:min(10, len(final_list))]}')
    return final_list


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
        log.warning('[ES13日线] 日历不完整，跳过选股 %s' % end)
        return []
    _stock_info(stock_list)
    listed = {c: _security_info(c).start_date for c in stock_list}
    codes = [c for c in stock_list if listed[c] <= sessions[0]]
    raw = _daily_history(codes, end_date=end, frequency='daily',
                         fields=['open', 'close', 'high_limit'], count=days, panel=False, fq=None)
    df = _complete_history(raw, sessions, listed)
    complete = set(df.code) if not df.empty else set()
    log.info('[ES13日线] 截止=%s 需要=%s 入池=%s 上市不足=%s 缺行或重复=%s 完整=%s' %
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
    log.info('[ES13涨停] 有涨停=%s 截取=%s 末位次数=%s' %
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
        log.info('[ES13排名] %s #%s %s 涨停=%s 起点=%s 复权低=%.5f 现价=%.5f 比值=%.6f 市值=%.2f 价格分=%.6f 市值分=%.6f 相对5日=%s 强度分=%.6f 综合=%.6f' %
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


def select_one_stock_per_industry(stock_list):
    g.unknown_candidates = set()
    if not stock_list:
        return []
    industries = _industry(security=stock_list, date=g.industry_asof) or {}
    selected_stocks = []
    used = set()
    for code in stock_list:
        if len(selected_stocks) >= g.industry_cap:
            break
        names = sw_level2_industry_names(industries.get(code) or {})
        if names:
            name = next(iter([n for n in names if n not in used]), None)
            if name is None:
                continue
            used.add(name)
        else:
            if len(g.unknown_candidates) >= g.unknown_industry_cap:
                log.info(f'[行业未知] {code} 已达候选上限，跳过')
                continue
            g.unknown_candidates.add(code)
            log.info(f'[行业未知] {code} 按原排名保留，买入前核对组合名额')
        selected_stocks.append(code)
    log.info('[ES13行业] HY=%s 保留=%s' % (
        {c: sw_level2_industry_names(industries.get(c) or {}) for c in stock_list}, selected_stocks))
    return selected_stocks


def available_industry_targets(targets, reserved):
    # 调仓卖单未成交、昨日涨停保留股及未成交买单仍占用未知行业名额。
    if not g.unknown_candidates.intersection(targets).difference(reserved):
        return targets
    info = _industry(security=sorted(reserved), date=g.industry_asof) if reserved else {}
    used = len([code for code in reserved if not sw_level2_industry_names(info.get(code) or {})])
    result = []
    for code in targets:
        if code in g.unknown_candidates and code not in reserved:
            if used >= g.unknown_industry_cap:
                log.info(f'[行业未知] {code} 组合名额已满，不新增')
                continue
            used += 1
        result.append(code)
    return result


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
    items = orders.values() if hasattr(orders, 'values') else orders
    return [o for o in items if g.enable_defensive_etf or _order_code(o) not in g.defensive_assets]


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
    if not g.enable_defensive_etf:
        return False
    for code in _positions(context):
        if code in g.defensive_assets:
            return True
    for order in open_orders():
        if _order_code(order) in g.defensive_assets:
            return True
    return False


def improving(gaps, positive):
    if len(gaps) != 3 or positive is None:
        return False
    a, b, c = gaps
    return a < b < c < 0 and c - a >= 0.03 - 1e-12 and positive >= 0.20


def leading(returns, pool):
    if len(returns) != 4 or not np.isfinite([*returns, pool]).all():
        return False
    avg = sum(returns) / 4
    return avg > 0 and avg - pool >= 0.015 - 1e-12 and len([r for r in returns if r > pool]) >= 3


def update_probe(context, snapshot):
    # 单次试探，从订单受理起占用机会。正常许可恢复后由原策略接管。
    state = g.market_state
    if state in ('strong', 'repair', 'calendar'):
        g.probe_used = False
        g.probe_code = None
        return
    if g.probe_code and g.probe_code not in occupied(context):
        g.probe_code = None
    if state not in ('weak', 'fade'):
        return
    positive = snapshot['positive']
    if not g.probe_code:
        g.probe_ready = not g.probe_used and improving(g.gaps, positive)
        return
    g.probe_age += 1
    falling = len(g.gaps) == 3 and g.gaps[0] > g.gaps[1] > g.gaps[2]
    g.probe_exiting = g.probe_exiting or falling or positive < 0.20 or g.probe_age >= 5
    # 保留试探仓时不补买。失败则沿用原防御卖出，未成交次日继续处理。
    g.allow = not g.probe_exiting
    audit(context, event='probe_hold', code=g.probe_code, age=g.probe_age, exiting=g.probe_exiting)


def check_probe(context):
    codes = rank_candidates(context, observe_only=True)
    returns = [g.returns3.get(code) for code in codes]
    passed = None not in returns and leading(returns, g.pool3)
    audit(context, event='probe_check', state=g.market_state, gaps=g.gaps, codes=codes,
          returns=returns, pool=g.pool3, passed=passed,
          relative3=[None if v is None else v-g.pool3 for v in returns])
    if not passed:
        return
    targets = select_one_stock_per_industry(codes)
    if not targets:
        return
    g.probe_targets = targets
    g.allow, g.buy_slots, g.no_trading_today_signal = True, 1, False
    exit_defensive_allocation(context)


def rank_auxiliary(rows):
    """Rank positive leaders only. Keep volume spikes from dominating the score."""
    if not rows:
        return []
    data = pd.DataFrame(rows, columns=['code', 'rs1', 'rs2', 'volume', 'trend'])
    factors = ['rs1', 'rs2', 'volume', 'trend']
    data = data.loc[np.isfinite(data[factors]).all(axis=1) & (data.rs1 > 0) &
                    (data.rs2 > 0) & (data.volume >= 1) & (data.trend > 0)].copy()
    if len(data) < 3:
        return []
    ranks = data[factors].rank(pct=True)
    data['score'] = ranks.dot([.35, .35, .15, .15])
    return data.sort_values(['score', 'code'], ascending=[False, True]).to_dict('records')


def check_auxiliary(context):
    snapshot = g.aux_snapshot
    if snapshot.get('positive') is None or snapshot['positive'] < max(.20, g.panic_ratio):
        return
    history = _aux_history(context.previous_date, list(g.returns3))
    if history is None:
        audit(context, event='aux_skip', reason='missing_history')
        return
    index5, volumes = history
    spread = snapshot['pool_return5'] - index5
    if spread <= 0:
        audit(context, event='aux_skip', reason='style', rs3=spread)
        return
    initial, quotes = collect_tradable_universe(context)
    pool = filter_unheld_at_price_limits(context, select_smallest_market_caps(initial), quotes)
    if g.aux_limit_fraction > 0:
        pool = screen_by_historical_limit_up_count(context, pool, g.limit_days_window,
                                                   p=g.aux_limit_fraction)
    g.raw_starts = {}
    rows = []
    for code in pool:
        if code not in g.returns3 or g.returns3[code] <= 0:
            continue
        rows.append((code, g.returns3[code] - g.pool3, g.relative5[code] + spread,
                     volumes.get(code, np.nan), g.aux_trend[code]))
    ranked = rank_auxiliary(rows)
    audit(context, event='aux_rank', asof=snapshot['asof'], index5=index5, rs3=spread,
          count=len(ranked), leaders=ranked[:4])
    if not ranked:
        return
    g.industry_asof = context.previous_date
    targets = select_one_stock_per_industry([row['code'] for row in ranked[:4]])
    if targets:
        g.probe_targets = targets
        g.aux_today = True
        g.allow, g.buy_slots, g.no_trading_today_signal = True, 1, False
        exit_defensive_allocation(context)


def dispatch(context):
    day = _now(context).date()
    if g.signal_day != day or g.plan_day == day:
        return
    count = len(occupied(context))
    if g.probe_ready and not count:
        check_probe(context)
    if (g.aux_enabled and not count and not g.probe_targets and not g.probe_used
            and g.market_state in ('weak', 'fade') and not g.buy_slots):
        check_auxiliary(context)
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


def check_fund_and_rebalance(context):
    _scheduled_rebalance(context)
    exit_defensive_allocation(context)


def retry_after_fund_exit(context):
    if g.pending_fund and g.plan_day == _now(context).date() and g.allow:
        exit_defensive_allocation(context)
        confirm_fund_exit(context)


def confirm_fund_exit(context):
    # 补单可能在下一分钟才成交。只在持仓和在途委托均清空后执行一次。
    if not (g.pending_fund and g.plan_day == _now(context).date() and g.allow):
        return
    ready = not fund_pending(context)
    audit(context, event='fund_recheck', ready=ready)
    if ready:
        g.pending_fund = False
        g.no_trading_hold_signal = False
        execute_plan(context)


def repair_targets(candidates, held, probe, slots, maximum):
    # 试探股本就在前列时计入正常名额，禁止顺延买入第三名。
    top = candidates[:slots]
    extra = probe in held and probe not in top
    limit = min(maximum, slots + int(extra))
    return [code for code in top if code not in held][:max(0, limit - len(held))]


def transfer_probe(context, candidates):
    held = occupied(context)
    normal = g.buy_slots
    targets = repair_targets(candidates, held, g.handoff, normal, g.stock_num)
    if not targets:
        return
    cash = context.portfolio.cash
    budget = cash / (g.stock_num - len(held))
    if g.repair_half_budget:
        # 不强卖试探股，目标半仓减去当前已用资金，余额在新买标的间均分。
        remaining = max(0., cash - context.portfolio.portfolio_value * 0.5)
        budget = min(budget, remaining / len(targets))
    audit(context, event='repair_transfer', probe=g.handoff, normal=candidates[:normal],
          targets=targets, budget=budget, half=g.repair_half_budget)
    if budget <= 0:
        return
    # 临时扩容仅适用于这次前排补缺，下午不得用额外名额买其他股票。
    g.buy_slots = max(normal, len(held) + len(targets))
    try:
        buy_for_empty_slots(context, targets, buy_number=len(targets), per_stock=budget)
    finally:
        g.buy_slots = normal


def execute_plan(context):
    if not can_buy():
        return
    if g.probe_targets:
        if not occupied(context):
            if g.aux_today:
                budget = min(context.portfolio.cash, context.portfolio.portfolio_value * g.aux_weight)
                buy_for_empty_slots(context, g.probe_targets, buy_number=1, per_stock=budget)
            else:
                buy_for_empty_slots(context, g.probe_targets, buy_number=1)
        g.buy_slots = 0
        g.no_trading_today_signal = True
        return
    if g.plan_action != 'CHECK_REFILL':
        rebalance_portfolio(context)
        return
    # 普通补缺不修改调仓目标，不卖旧仓；下单时再次核算持仓及在途买单。
    if len(occupied(context)) < g.buy_slots:
        candidates = select_stock_candidates(context)
        if g.handoff and g.handoff in occupied(context):
            transfer_probe(context, candidates)
            return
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
                _sell_trace(context, stock, '调仓未入目标')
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
                _sell_trace(context, stock, '撤单后清理')
                order_target(stock, 0)
                log.info(f"[尾盘调仓卖出] {stock}，当前持仓{position.total_amount}股")
                orders_executed += 1

    log.info(f"尾盘共执行{orders_executed}笔卖出订单")
    log.info(f"剩余现金: {context.portfolio.cash:.2f}元")
    log.info("=== 10:12 撤单与持仓清理结束 ===")


def exclude_previously_held_for_refill(stock_list):
    return [stock for stock in stock_list if stock not in g.not_buy_again]


def _sell_trace(context, code, reason):
    ranks = getattr(g, 'candidate_ranks', {})
    audit(context, event='sell_decision', code=code, reason=reason, state=g.market_state,
          rank_time=getattr(g, 'rank_time', None), rank=ranks.get(code), ranked=len(ranks),
          targets=g.target_list[:4])


def submit_full_exit(position):
    security = position.security
    if not g.enable_defensive_etf and security in g.defensive_assets:
        return False
    order = order_target_value(security, 0)
    if order is None:
        return False
    for item in (get_order(order) or ()):
        if str(item.status) == '8' and abs(item.filled) == abs(item.amount):
            return True
    return False


def can_buy():
    return g.allow is True and g.buy_slots > 0 and len(g.stopped_today) < g.stop_freeze_count


def buy_for_empty_slots(context, target_list, cash=0, buy_number=0, per_stock=None):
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
        value = cash / normal_slots if per_stock is None else per_stock
        valid_targets = []
        current_data = _quotes(target_list)
        for stock in available_industry_targets(target_list, reserved):
            if stock in g.defensive_assets:
                continue
            if stock not in reserved and stock not in g.profit_exits and current_data[stock] is not None:
                current_price = current_data[stock].last_price
                if current_price > 0:
                    min_investment = current_price * 100
                    if min_investment <= value * 1.5:
                        valid_targets.append(stock)
                    else:
                        log.info(f"[买入跳过] {stock}股价过高（{current_price:.2f}），跳过")

        if not valid_targets:
            log.info("没有符合条件的可买入股票")
            return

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
                        if order is None or 'reject' in str(getattr(order, 'status', '')).lower():
                            log.warning(f'买入未受理 {stock}')
                            continue
                        g.entry_times[stock] = _now(context)
                        log.info("已提交买入[%s] %.2f元" % (stock, value))
                        if stock not in g.not_buy_again:
                            g.not_buy_again.append(stock)
                        if g.probe_targets:
                            g.probe_used, g.probe_code = True, stock
                            g.probe_age, g.probe_exiting = 0, False
                            audit(context, event='probe_order', code=stock, budget=value, auxiliary=g.aux_today)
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
            target_list = available_industry_targets(target_list, occupied(context))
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
                if price < cost * g.stoploss_limit or (stock == g.probe_code and price <= cost * 0.95):
                    if stock == g.probe_code:
                        g.probe_exiting = True
                    _sell_trace(context, stock, '试探止损' if stock == g.probe_code else '成本止损')
                    order_target_value(stock, 0)
                    log.info(f"[止损] {stock}, 成本{cost:.2f}, 现价{price:.2f}, 亏损{(1-price/cost)*100:.1f}%")
                    g.stopped_today.add(stock)
                    audit(context, event='stop_trigger', code=stock, count=len(g.stopped_today),
                          frozen=len(g.stopped_today) >= g.stop_freeze_count)
                    g.reason_to_sell = 'stoploss'
                    g.stoploss_cooldown[stock] = _now(context).strftime('%Y-%m-%d')


    check_profit_exits(context)


def profit_signal(cost, price, peak, ma5=None, atr=None, relative=None):
    if not (np.isfinite([cost, price, peak]).all() and 0 < cost < price <= peak):
        return False
    if peak / cost - 1 < g.profit_activation - 1e-12 or 1 - price / peak < g.profit_drawdown - 1e-12:
        return False
    if g.profit_ma5 and not (ma5 is not None and np.isfinite(ma5) and price < ma5):
        return False
    if g.profit_atr and not (atr is not None and np.isfinite(atr) and atr > 0
                             and peak - price >= g.profit_atr_multiple * atr):
        return False
    if g.profit_relative and not (relative is not None and np.isfinite(relative) and relative < 0):
        return False
    return True


def profit_indicators(context, code, price):
    # 已完成的四个交易日与当前价组成实时 MA5。ATR 只用截至昨日的数据。
    if not (g.profit_ma5 or g.profit_atr):
        return None, None
    fields = ['close', 'high', 'low'] if g.profit_atr else ['close']
    n = 15 if g.profit_atr else 4
    bars = _price(code, end_date=context.previous_date, frequency='daily', count=n,
                     fields=fields, fq='pre', panel=True)
    if bars is None or len(bars) < n or not np.isfinite(bars[fields].values).all():
        return None, None
    bars = bars.sort_index()
    ma5 = float((bars.close.tail(4).sum() + price) / 5)
    atr = None
    if g.profit_atr:
        prev = bars.close.shift()
        tr = np.maximum(bars.high, prev) - np.minimum(bars.low, prev)
        atr = float(tr.tail(14).mean())
    return ma5, atr


def check_profit_exits(context):
    if not g.dynamic_profit or g.market_state != 'fade' or not g.allow:
        return
    quotes = _quotes(list(_positions(context)))
    pending = {_order_code(o) for o in open_orders()}
    for code, pos in list(_positions(context).items()):
        entry = (getattr(pos, 'init_time', None) or getattr(pos, 'buy_time', None)
                 or g.entry_times.get(code))
        if (code in g.defensive_assets or code in pending or code in g.profit_exits
                or pos.total_amount <= 0 or pos.closeable_amount < pos.total_amount or not entry):
            continue
        quote = quotes[code]
        price = quote.last_price
        if quote.paused or not (0 < pos.avg_cost < price < quote.high_limit):
            continue
        # 仅在需要决策时读取本轮成交后的分钟高点，避免上轮高点和买入分钟污染。
        start = pd.Timestamp(entry).to_pydatetime() + timedelta(minutes=1)
        if start > _now(context):
            continue
        # _minute 仅取当天。持仓高点需覆盖买入日到当前时刻。
        now = _now(context)
        count = 240 * ((now.date() - start.date()).days + 1)
        bars = _direct_bars([code], ['high'], '1m', count, 'pre')
        if not bars.empty:
            if bars.time.min() > start:
                log.warning('[ES13_V3] %s 分钟历史可能截断，最早=%s 需要=%s' %
                            (code, bars.time.min(), start))
                continue
            bars = bars.loc[(bars.time >= start) & (bars.time <= now)]
        if bars is None or bars.empty or not np.isfinite(bars.high.max()):
            audit(context, event='profit_missing', code=code)
            continue
        peak = max(float(bars.high.max()), float(price))
        ma5, atr = profit_indicators(context, code, price)
        relative = g.returns3.get(code)
        if relative is not None:
            relative -= g.pool3
        if not profit_signal(pos.avg_cost, price, peak, ma5, atr, relative):
            continue
        shares, cost = pos.total_amount, pos.avg_cost
        _sell_trace(context, code, '退潮止盈')
        order = order_target_value(code, 0)
        accepted = order is not None and 'reject' not in str(getattr(order, 'status', '')).lower()
        if accepted:
            g.profit_exits.add(code)
        audit(context, event='profit_exit', code=code, shares=shares, cost=cost, price=price,
              peak=peak, ma5=ma5, atr=atr, rs3=relative, accepted=accepted)


def exit_prior_limit_up_if_unsealed(context):
    if g.allow is False:
        return

    now_time = _now(context)
    for stock in g.yesterday_HL_list[:]:
        if stock in g.defensive_assets:
            continue
        if stock in _positions(context) and _positions(context)[stock].closeable_amount > 0:
            try:
                current_data = _price(stock, end_date=now_time, frequency='1m',
                                        fields=['close', 'high_limit'], skip_paused=False,
                                        fq='pre', count=1, panel=False, fill_paused=True)
                if len(current_data) > 0 and current_data.iloc[0, 0] < current_data.iloc[0, 1]:
                    log.info("[%s]涨停打开，卖出" % (stock))
                    _sell_trace(context, stock, '昨日涨停开板')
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
    check_profit_exits(context)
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
            _sell_trace(context, stock, action)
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
    if g.allow is not False or g.signal_day != _now(context).date():
        return
    g.defense_order = None
    g.defense_reason = ''
    pending = {_order_code(o) for o in open_orders()}
    for code, position in _positions(context).items():
        if code in g.defensive_assets or code in pending or position.closeable_amount <= 0:
            continue
        _sell_trace(context, code, '防御退出股票')
        sell_id = order_target_value(code, 0)
        log.info('[防御卖出] %s 委托=%s' % (code, sell_id))
    # 空仓也进入买入检查。后续回调只复查资金和买单，不重复卖股。
    retry_defensive_buy(context)


def _defense_status(context, reason):
    g.defense_reason = reason
    log.info('[防御买入] %s %s，现金=%.2f' %
             (_now(context).strftime('%H:%M'), reason, context.portfolio.cash))


def retry_defensive_buy(context):
    if not g.enable_defensive_etf:
        return
    if g.allow is not False or g.signal_day != _now(context).date() or not g.defensive_assets:
        return
    positions = _positions(context)
    pending = {_order_code(o) for o in open_orders()}
    if pending.intersection(g.defensive_assets):
        return _defense_status(context, '防御资产委托在途')
    if set(positions).intersection(g.defensive_assets):
        g.no_trading_hold_signal = True
        return _defense_status(context, '已有防御持仓')
    # 委托列表与持仓可能异步刷新。只有明确撤单或废单且零成交才重发。
    previous = getattr(g, 'defense_order', None)
    if previous is not None:
        reports = get_order(previous) or []
        if not reports or any([str(o.status) not in ('6', '9') or o.filled != 0 for o in reports]):
            return _defense_status(context, '等待防御买单回报或持仓同步，委托=%s' % previous)
    if pending or any([pos.closeable_amount > 0 for pos in positions.values()]):
        return _defense_status(context, '等待股票委托完成或可卖持仓清空')
    cash = context.portfolio.cash
    if not np.isfinite(cash) or cash <= 0:
        return _defense_status(context, '暂无可用资金')
    code = g.defensive_assets[0]
    price = _latest([code], ['close'], '1m').get(code, {}).get('close')
    if not _valid_close(price):
        return _defense_status(context, '%s 缺少有效分钟报价' % code)
    # 整手预算预留配置的滑点和最低佣金，不用超出余额的委托试单。
    budget = min(cash - g.minimum_commission, cash / (1 + g.commission_rate))
    budget /= 1 + g.slippage_rate
    if budget < price * 100:
        return _defense_status(context, '%s 不足一手，现价=%.4f，100份市值=%.2f，预算=%.2f' %
                               (code, price, price * 100, budget))
    order_id = order_target_value(code, budget)
    g.defense_order = order_id
    if order_id is None:
        return _defense_status(context, '%s 买单未受理' % code)
    _defense_status(context, '%s 已提交，委托=%s，目标金额=%.2f' % (code, order_id, budget))


def report_defensive_buy(context):
    if not g.enable_defensive_etf:
        return
    if g.allow is not False or g.signal_day != _now(context).date() or not g.defensive_assets:
        return
    positions = _positions(context)
    held = {c: pos.total_amount for c, pos in positions.items() if c in g.defensive_assets}
    pending = [_order_code(o) for o in open_orders()]
    order_id = getattr(g, 'defense_order', None)
    reports = (get_order(order_id) or []) if order_id is not None else []
    status = [(str(o.status), o.filled) for o in reports]
    g.no_trading_hold_signal = bool(held)
    message = '[防御核对] 持仓=%s，现金=%.2f，在途=%s，委托状态及成交量=%s，上次检查=%s' % (
        held, context.portfolio.cash, pending, status, getattr(g, 'defense_reason', '未执行'))
    if held:
        log.info(message)
    else:
        log.warning(message)


def exit_defensive_allocation(context):
    if not g.enable_defensive_etf:
        return
    now = _now(context)
    if (g.signal_day != now.date() or not g.allow or not g.buy_slots
            or not time(9, 31) <= now.time() <= time(10, 5)):
        return
    positions = _positions(context)
    pending = {_order_code(o) for o in open_orders()}
    for stock in g.defensive_assets:
        position = positions.get(stock)
        remaining = position.total_amount if position else 0
        if stock in pending:
            log.info('[防御退出] %s 有在途委托，剩余持仓=%s' % (stock, remaining))
            continue
        if not position:
            continue
        if position.closeable_amount <= 0:
            log.warning('[防御退出] %s 暂不可卖，剩余持仓=%s' % (stock, remaining))
            continue
        order_id = order_target_value(stock, 0)
        if order_id is None:
            log.warning('[防御退出] %s 卖单未受理，剩余持仓=%s' % (stock, remaining))
            continue
        reports = get_order(order_id) or []
        current = _positions(context).get(stock)
        audit(context, event='fund_exit', stock=stock, order_id=order_id,
              status=[str(o.status) for o in reports], filled=[o.filled for o in reports],
              remaining=current.total_amount if current else 0)
    if g.no_trading_hold_signal and not fund_pending(context):
        g.no_trading_hold_signal = False
        log.info('[防御退出] 已确认无防御持仓及在途委托')

