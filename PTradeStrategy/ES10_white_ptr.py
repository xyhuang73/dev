"""ES10_white_ptr：券商 PTrade 股票分钟回测版，可整份复制到客户端。

决策逻辑移植自内部 ES10_dark_ptr（ES000011）；参数基线：
PS-ES000009-9fea2396a7310a30。只使用 PTrade 接口和客户端可用库。
券商回测负责印花税、经手费和撮合；sell_tax 保留为 ES9 对账基线。
历史行业排序使用 PTrade HY 行业分类，部分客户端只提供当前归属，
此时历史行业筛选存在前视风险，不可把回测收益当作无前视验证。

【策略说明】
小市值轮动，按指数均线择时，默认隔周周五调仓，目标持有 4 只股票。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 日历防御窗口外，基准前收盘不低于 MA20 或 MA5 时允许建仓。
2. 从小市值股票中剔除停牌、风险警示、上市时间不足及不符合交易限制的股票。
3. 按近 452 日涨停次数保留有涨停记录者的前 15%，按现价相对启动价的比例排序，并分散行业。

【卖出条件】
1. 调仓时卖出落选且未受昨日涨停保护的持仓。昨日涨停股在午后检查时开板则退出。
2. 成本检查时价格低于买入成本的 94% 则止损。
3. 持仓盈利达到 150% 时按持仓量的 50% 提交减仓，实际成交受可卖数量和交易规则限制。
4. 午后检查换手率，跳过停牌、不可卖或接近涨停的股票。历史平均换手过低，或当日换手及相对倍数同时超过阈值时退出。
5. 进入防御状态时清理可卖股票，按配置转入防御资产。恢复交易前退出防御资产。
"""

from types import SimpleNamespace
import numpy as np
import pandas as pd
import traceback
from datetime import time, datetime, timedelta
from collections import defaultdict


# ======================================================================
# 01 参数默认值与决策追踪映射
# ======================================================================

PARAMS = {
    'rebalance_day': 5,  # 调仓星期（周一=1）
    'rebalance_weeks': 2,  # 调仓间隔（沿用原 ordinal 周锚点）
    'stock_num': 4,  # 目标股票持仓数
    'init_stock_count': 800,  # 按总市值升序截取股票数
    'min_listing_days': 365,  # 上市至少自然日数
    'use_limit_history': True,  # 启用历史涨停基因与起点排序
    'limit_days_window': 452,  # 历史涨停回看交易日
    'limit_top_fraction': 0.15,  # 保留有涨停记录股票的比例
    'reconstruct_industry': True,  # 本地分析允许使用后期申万资料回溯行业归属
    'use_sector_filter': True,  # 优先热门行业（最终行业分散仍执行）
    'sector_sample_size': 200,  # 行业热度样本：指数内流通市值最小股票数
    'top_sector_count': 4,  # 热门行业数
    'sector_check_count': 50,  # 参与热门行业匹配的前排股票数
    'hot_stock_quota': 3,  # 热门行业优先名额
    'industry_cap': 8,  # 最终候选行业数上限，每行业一股
    'use_ma_filter': True,  # 启用基准均线择时
    'ma_benchmark': '399101.SZ',  # 均线择时指数（PTrade 代码）
    'ma_long_period': 20,  # 长均线交易日数
    'ma_short_period': 5,  # 短均线交易日数
    'enable_empty_months': True,  # 启用日历防御窗口
    'empty_months': [[1, 15, 1, 31], [4, 15, 4, 30]],  # 防御窗口：[起月,起日,止月,止日]，沿用原日期比较
    'defensive_assets': ['511880.SS'],  # 防御资产列表；首个有资金时买入，空列表仅持币
    'run_stoploss': True,  # 启用个股止损与阶梯止盈
    'stoploss_limit': 0.94,  # 止损成本倍率（0.94 即低于成本 6%）
    'cooldown_days': 5,  # 止损后禁买自然日数
    'partial_profit': 1.5,  # 减仓触发盈利比例（1.5 即盈利150%）
    'partial_fraction': 0.5,  # 触发减仓时卖出比例
    'turnover_days': 20,  # 历史平均换手率回看交易日
    'shrink_turnover': 0.003,  # 历史均换手率低于此值则缩量退出
    'expand_turnover': 0.08,  # 放量退出要求的当日换手率
    'expand_multiple': 1.8,  # 放量退出要求的换手倍率
    'near_limit_ratio': 0.97,  # 接近涨停时跳过换手退出的价格倍率
    'commission_rate': 0.0001,  # 股票双边佣金率
    'minimum_commission': 1.0,  # 每单最低佣金（元）
    'sell_tax': 0.0005,  # 本地撮合使用的股票卖出印花税率
    'slippage_rate': 0.0002,  # 股票价格比例滑点
}

# 旧诊断协议名称 → ES9 函数，保持历史报告事件名和含义不变。
ES9_TRACE_FUNCTIONS = {
    'prepare_stock_list': 'prepare_trading_day',
    'weekly_adjustment': 'rebalance_portfolio',
    'get_stock_list': 'select_stock_candidates',
    'filter_new_stock': 'filter_by_listing_age',
    'filter_kcbj_stock': 'filter_excluded_board_prefixes',
    'filter_cooldown_stock': 'filter_stoploss_cooldown',
    'filter_limit_stocks': 'filter_unheld_at_price_limits',
    'get_history_highlimit': 'screen_by_historical_limit_up_count',
    'get_start_point': 'rank_by_price_to_startpoint',
    'get_stock_industry': 'select_one_stock_per_industry',
    'check_remain_amount': 'refill_after_exit_signal',
    'filter_not_buy_again': 'exclude_previously_held_for_refill',
    'buy_security': 'buy_for_empty_slots',
    'today_is_between': 'is_calendar_defense_window',
}


# ======================================================================
# 02 初始化、回调注册与隔周日历
# ======================================================================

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
    for i in range(0, len(codes), size):
        yield codes[i:i + size]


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
    for batch in _batches(codes):
        frame = get_fundamentals(batch, 'valuation', fields=[field], date=day.strftime('%Y%m%d'))
        if frame is None or frame.empty:
            log.warning('估值数据为空：%s，跳过该批次 %s 只股票' % (day, len(batch)))
        elif field not in frame:
            raise ValueError('PTrade valuation 缺少字段 %s' % field)
        else:
            yield frame[field]


def _cap_rank(codes, field, day):
    series = list(_valuation_batches(codes, field, day))
    if not series:
        return []
    values = pd.to_numeric(pd.concat(series), errors='coerce')
    values = values[values.gt(0) & np.isfinite(values)]
    return list(dict.fromkeys(_code(s) for s in values.sort_values(kind='stable').index))


def _valuation(code, end_date, fields, count=1):
    # PTrade a_floats 单位股；内部换手率公式沿用万股口径。
    parts = list(_valuation_batches([code], 'a_floats', end_date))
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
            rebalance_portfolio(context)
        except Exception:
            # 券商输出有时只留下异常末行；补齐回调调用栈，不吞掉异常。
            log.error('[ES10 调仓异常]\n' + traceback.format_exc())
            raise


def initialize(context):
    for name, value in PARAMS.items():
        setattr(g, name, value)
    # 参数及运行时证券代码统一使用 PTrade 后缀。
    g.ma_benchmark = _code(g.ma_benchmark)
    g.defensive_assets = [_code(code) for code in g.defensive_assets]
    if is_trade():
        raise RuntimeError('ES10_white_ptr 仅用于回测，不用于实盘交易。')
    set_benchmark('399101.SZ')
    set_universe([g.ma_benchmark, *g.defensive_assets])
    set_slippage(slippage=g.slippage_rate)
    for asset_type in ('STOCK', 'ETF'):
        set_commission(commission_ratio=g.commission_rate,
                       min_commission=g.minimum_commission, type=asset_type)
    if g.reconstruct_industry or g.use_sector_filter:
        log.warning('PTrade HY 行业可能为当前分类；历史回测请核验行业归属和前视风险。')

    # 市场状态：normal(20日线上) / rebound(20日线下5日线上) / empty(均在下方)
    g.market_state = 'normal'
    # ==============================

    g.python_rebalance_day = g.rebalance_day - 1
    g._rebalance_week = None
    g._rebalance_sessions = []
    g.pass_april = g.enable_empty_months
    g.no_trading_buy = g.defensive_assets

    g.before_market_open_executed = False
    g.enhance_return_enabled = False

    g.hold_list = []
    g.yesterday_HL_list = []
    g.target_list = []
    g.not_buy_again = []

    g.stoploss_cooldown = {}

    g.top_sectors = []

    g.up_price = 20
    g.reason_to_sell = ''
    g.stoploss_strategy = 1

    g.HV_control = False
    g.HV_duration = 120
    g.HV_ratio = 0.9

    g.no_trading_hold_signal = False
    g.no_trading_today_signal = False

    run_daily(context, _scheduled_rebalance, time='09:55')
    run_daily(context, check_cost_based_exits, time='09:56')
    run_daily(context, run_afternoon_exit_and_refill, time='14:20')
    run_daily(context, run_afternoon_exit_and_refill, time='14:55')
    run_daily(context, enter_defensive_allocation, time='14:50')
    run_daily(context, cancel_open_orders_and_trim_positions, time='10:12')

    log.info(f"策略初始化完成")  # noqa: F541 - 对齐 ES9 原始函数
    log.info(f"调仓日: 星期{g.rebalance_day}，每{g.rebalance_weeks}周调仓一次")
    log.info(f"均线过滤: {'启用' if g.use_ma_filter else '禁用'} (MA{g.ma_long_period}/MA{g.ma_short_period})")
    if g.enable_empty_months:
        log.info(f"空仓月份: {g.empty_months}")


def is_rebalance_week(context):
    week_index = _now(context).date().toordinal() // 7
    return week_index % g.rebalance_weeks == 0


# ======================================================================
# 03 盘前准备、指数均线择时与日历防御
# ======================================================================

def update_index_timing_state(context):
    """
    根据基准指数昨日收盘价与 MA5 / MA20 的关系判断市场状态：
      normal : close >= MA20                    → 正常交易
      rebound: MA5 <= close < MA20              → 反弹窗口，可买入
      empty  : close < MA5 and close < MA20     → 空仓
    """
    if not g.use_ma_filter:
        g.market_state = 'normal'
        return

    try:
        df = _price(g.ma_benchmark, end_date=context.previous_date,
                       frequency='daily', fields=['close'],
                       count=g.ma_long_period, panel=False)
        if df is None or len(df) < g.ma_long_period:
            g.market_state = 'normal'
            return

        closes = df['close'].values
        ma_long = float(np.mean(closes))
        ma_short = float(np.mean(closes[-g.ma_short_period:]))
        current = float(closes[-1])

        if current >= ma_long:
            g.market_state = 'normal'
        elif current >= ma_short:
            g.market_state = 'rebound'
        else:
            g.market_state = 'empty'

        log.info(f"[市场状态] {g.market_state} | 昨收={current:.2f} "
                 f"MA{g.ma_short_period}={ma_short:.2f} MA{g.ma_long_period}={ma_long:.2f}")
    except Exception as e:
        log.warning(f"更新市场状态失败: {e}")
        g.market_state = 'normal'


def should_defend_today(context):
    if is_calendar_defense_window(context):
        return True
    if g.use_ma_filter and g.market_state == 'empty':
        return True
    return False


def prepare_trading_day(context):
    g._clock = _now(context)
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

    # ===== 更新市场状态并综合判断是否空仓 =====
    update_index_timing_state(context)
    g.no_trading_today_signal = should_defend_today(context)

    # 若不再空仓，尽早卖出防御性资产，释放现金
    if not g.no_trading_today_signal:
        exit_defensive_allocation(context)
    # ============================================

    # 清理过期的止损冷却记录
    today_str = _now(context).strftime('%Y-%m-%d')
    expired_stocks = []
    for stock, stop_date in g.stoploss_cooldown.items():
        if (datetime.strptime(today_str, '%Y-%m-%d') -
            datetime.strptime(stop_date, '%Y-%m-%d')).days > g.cooldown_days:
            expired_stocks.append(stock)
    for stock in expired_stocks:
        del g.stoploss_cooldown[stock]

    if _now(context).weekday() == g.python_rebalance_day and is_rebalance_week(context):
        refresh_popular_industries(context)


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
# 04 选股：最小总市值、涨停基因、起点比值排序、热门行业与行业去重
# ======================================================================

def sw_level2_industry_names(info):
    # Native JoinQuant returns one L2; the local approximate reader can return several.
    options = info.get('sw_l2_options', [info.get('sw_l2', {})])
    return tuple(dict.fromkeys(item['industry_name'] for item in options if item.get('industry_name')))


def refresh_popular_industries(context):
    # 空仓状态不更新
    if g.no_trading_today_signal:
        g.top_sectors = []
        return

    try:
        current_date = _now(context).date()
        index_stocks = [_code(x) for x in get_index_stocks('399101.SZ', date=context.previous_date.strftime('%Y%m%d'))]
        small_cap_stocks = _cap_rank(index_stocks, 'float_value', context.previous_date)[:g.sector_sample_size]
        if not small_cap_stocks:
            g.top_sectors = []
            return

        sector_counts = defaultdict(int)
        batch_size = 100
        for i in range(0, len(small_cap_stocks), batch_size):
            batch = small_cap_stocks[i:i+batch_size]
            try:
                ind_result = _industry(security=batch, date=current_date)
                for stock in batch:
                    if stock in ind_result:
                        for sector_name in sw_level2_industry_names(ind_result[stock]):
                            sector_counts[sector_name] += 1
            except Exception:
                continue

        if sector_counts:
            top_sectors = sorted(sector_counts.items(), key=lambda x: x[1], reverse=True)[:g.top_sector_count]
            g.top_sectors = [sector[0] for sector in top_sectors]
            log.info(f"当前小市值股票集中的热门行业: {g.top_sectors}")
        else:
            g.top_sectors = []
    except Exception as e:
        log.error(f"更新行业信息失败: {str(e)}")
        g.top_sectors = []


def collect_tradable_universe(context):
    """缓存只覆盖静态资格；即便命中缓存，仍按原顺序刷新宿主的报价快照。"""
    yesterday = context.previous_date
    # Reuse only the daily, quote-independent membership. Keep today's ST,
    # liquidity and cooldown checks at the actual callback time.
    day_key = (_now(context).date(), yesterday, g.min_listing_days)
    if getattr(g, '_candidate_day_key', None) != day_key:
        listed = [_code(x) for x in (get_Ashares(yesterday.strftime('%Y%m%d')) or [])]
        eligible = filter_excluded_board_prefixes(listed)
        _stock_info(eligible)
        g._daily_candidates = filter_by_listing_age(context, eligible)
        g._candidate_day_key = day_key
    current_data = _quotes(g._daily_candidates)
    initial_list = filter_tradable_stock(g._daily_candidates, current_data)
    return filter_stoploss_cooldown(context, initial_list), current_data


def select_smallest_market_caps(initial_list, previous_date):
    """按昨日日频总市值排序后截取原有名额。"""
    return _cap_rank(initial_list, 'total_value', previous_date)[:g.init_stock_count]


def prioritize_popular_industries(context, startpoint_list):
    """热门优先与行业去重是两步；只有命中热门股时才在这里提前截断。"""
    if g.use_sector_filter and g.top_sectors and len(g.top_sectors) > 0 and startpoint_list:
        stock_industry_map = {}
        current_date = _now(context).date()
        check_stocks = startpoint_list[:min(g.sector_check_count, len(startpoint_list))]
        try:
            ind_result = _industry(security=check_stocks, date=current_date)
            for stock in check_stocks:
                if stock in ind_result:
                    stock_industry_map[stock] = sw_level2_industry_names(ind_result[stock])
        except Exception as e:
            log.warning(f"获取行业信息失败: {str(e)}")

        hot_industry_stocks = []
        other_stocks = []
        for stock in startpoint_list:
            if stock in stock_industry_map:
                if any(name in g.top_sectors for name in stock_industry_map[stock]):
                    hot_industry_stocks.append(stock)
                else:
                    other_stocks.append(stock)
            else:
                other_stocks.append(stock)

        if hot_industry_stocks:
            selected_from_hot = hot_industry_stocks[:min(g.hot_stock_quota, 2*g.stock_num, len(hot_industry_stocks))]
            remaining_needed = g.stock_num*2 - len(selected_from_hot)
            combined_list = selected_from_hot + other_stocks[:remaining_needed]
        else:
            combined_list = startpoint_list
    else:
        combined_list = startpoint_list
    return combined_list


def select_stock_candidates(context):
    """按 ES8 原顺序筛选；返回有序候选，不分配现金、不提交订单。"""
    if g.no_trading_today_signal:
        return []

    initial_list, current_data = collect_tradable_universe(context)
    # 先按市值截取，再剔除封涨跌停的未持仓股，不回头补足市值名额。
    initial_list = select_smallest_market_caps(initial_list, context.previous_date)
    initial_list = filter_unheld_at_price_limits(context, initial_list, current_data)

    if g.use_limit_history:
        highlimit_list = screen_by_historical_limit_up_count(context, initial_list, g.limit_days_window, p=g.limit_top_fraction)
        startpoint_list = rank_by_price_to_startpoint(context, highlimit_list, g.limit_days_window)
    else:
        # 保留已完成的市值排序及当日可交易过滤；不跳过后面的行业分散。
        startpoint_list = list(initial_list)
        log.info('[快速验证] 仅跳过450日涨停历史筛选与起点排序，不代表原策略业绩')

    combined_list = prioritize_popular_industries(context, startpoint_list)
    selected_stocks = select_one_stock_per_industry(combined_list)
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
    observe = globals().get('_observe_es8_value')
    if observe:
        with_bars = set(df.dropna(subset=['close', 'high_limit'])['code'])
        for rank, row in enumerate(grouped_result.itertuples(index=False), 1):
            observe('limit_history', row.code, count=int(row.count), rank=rank, total=total, limit=limit)
        for code in with_bars.difference(grouped_result['code']):
            observe('limit_history', code, count=0, total=total, limit=limit)
        for code in set(stock_list).difference(with_bars):
            observe('limit_history', code, total=total, limit=limit)
    log.info(f"涨停基因筛选（前{p*100:.0f}%）：{len(result_list)}只股票")
    return result_list


def rank_by_price_to_startpoint(context, stock_list, days=2*250):
    convert = None  # 使用券商前复权行情；不依赖本地复权因子。
    df = _price(
        stock_list, end_date=context.previous_date, frequency="daily",
        fields=["open", "low", "close", "high_limit"], count=days, panel=False,
        fq=None if convert else "pre",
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
                    low = (convert(code, row['low'], pd.Timestamp(row['time']).date(), _now(context).date())
                           if convert else row['low'])
                    if np.isfinite(low) and low > 0:
                        stock_start_point[code] = low
                    break

    observe = globals().get('_observe_es8_value')
    for code, start_point in stock_start_point.items():
        last_price = current_data[code].last_price
        # 比值小者优先；保留跌破参考起点的股票，不按与 1 的距离排。
        bias = last_price / start_point
        stock_price_bias[code] = bias
        if observe:
            observe('startpoint', code, start=float(start_point), bias=float(bias))

    sorted_list = sorted(stock_price_bias.items(), key=lambda x: x[1], reverse=False)
    return [i[0] for i in sorted_list]


def select_one_stock_per_industry(stock_list):
    result = _industry(security=stock_list)
    selected_stocks = []
    industry_list = []
    for stock_code, info in result.items():
        industry_name = next((n for n in sw_level2_industry_names(info) if n not in industry_list), None)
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
        observe = globals().get('_observe_es8_value')
        if observe:
            observe('tradable', stock, price=float(quote.last_price))
        # 简称无效时无法执行原有特殊标记过滤，不把未知股票视为可买。
        name = _stock_name(quote.name)
        if (quote.last_price > 0 and not quote.is_st and name is not None
                and 'ST' not in name.upper() and '*' not in name and '退' not in name and not quote.paused):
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
    observe = globals().get('_observe_es8_value')

    def screen(codes, latest, upper):
        result = []
        for stock in codes:
            side = 'upper' if upper else 'lower'
            if stock in held:
                result.append(stock)
                if observe:
                    observe('price_limits', stock, held=True)
            elif stock in latest and len(latest[stock]):
                price = latest[stock].iloc[-1]
                quote = current_data[stock]
                limit = quote.high_limit if upper else quote.low_limit
                passed = price < limit if upper else price > limit
                if passed:
                    result.append(stock)
                if observe:
                    observe('price_limits', stock, **{side: [
                        float(price) if np.isfinite(price) else None,
                        float(limit) if np.isfinite(limit) else None, bool(passed)]})
            elif observe:
                observe('price_limits', stock, **{side: [None, None, False]})
        return result
    survivors = screen(stock_list, prices, True)
    # With asynchronous last bars the subset can have a different final row.
    # Preserve the original _history(subset) semantics in that exceptional case.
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
    observe = globals().get('_observe_es8_value')
    filtered_list = []
    for stock in stock_list:
        if stock in g.stoploss_cooldown:
            stop_date = g.stoploss_cooldown[stock]
            days_diff = (datetime.strptime(today_str, '%Y-%m-%d') -
                        datetime.strptime(stop_date, '%Y-%m-%d')).days
            if observe:
                observe('cooldown', stock, days=days_diff)
            if days_diff <= g.cooldown_days:
                continue
        elif observe:
            observe('cooldown', stock, no_stop=True)
        filtered_list.append(stock)
    return filtered_list


# ======================================================================
# 05 组合：调仓、撤单、建仓与补仓
# ======================================================================

def rebalance_portfolio(context):
    g._clock = _now(context)
    if not is_rebalance_week(context):
        log.info("本周非调仓周，不进行调仓")
        return

    # ===== 综合空仓判断 =====
    if g.no_trading_today_signal:
        log.info("当前为空仓状态（空仓月份 或 20日线之下且跌破5日线），不进行调仓")
        return

    # 非空仓日：如果之前有防御性资产则先卖出（prepare_trading_day 中已处理，此处兜底）
    exit_defensive_allocation(context)

    g.hold_list = []
    for position in list(_positions(context).values()):
        g.hold_list.append(position.security)

    g.not_buy_again = []
    g.target_list = select_stock_candidates(context)
    target_list = g.target_list[:g.stock_num*2]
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
    if _now(context).weekday() != g.python_rebalance_day or not is_rebalance_week(context):
        return
    # ===== 空仓状态跳过 =====
    if g.no_trading_today_signal:
        return

    log.info("=== 10:12 撤单与持仓清理开始 ===")

    open_orders = get_open_orders()
    if open_orders:
        log.info(f"发现{len(open_orders)}个未成交订单，正在撤销...")
        for order in open_orders:
            if str(order.status) not in ('3', '4', '5', '6', '8', '9'):
                cancel_order(order)

    # 早盘清理只卖不补；这里针对前 stock_num 只，09:55 主调仓使用更宽的候选。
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
    return any(str(item.status) == '8' and abs(item.filled) == abs(item.amount)
               for item in (get_order(order) or ()))


def buy_for_empty_slots(context, target_list, cash=0, buy_number=0):
    if cash <= 0:
        cash = context.portfolio.cash
    if cash <= 0:
        log.info("现金余额不足或为负，无法买入")
        return

    # ===== 空仓状态不买入 =====
    if g.no_trading_today_signal:
        log.info("当前为空仓状态，不进行买入")
        return

    if g.reason_to_sell == 'stoploss':
        log.info("使用止损后资金进行买入")
        g.reason_to_sell = ''

    position_count = len([s for s in _positions(context) if s not in g.defensive_assets])
    target_num = g.stock_num
    if buy_number == 0:
        buy_number = target_num - position_count
    if buy_number <= 0:
        log.info("持仓已满，无需买入")
        return

    log.info('需要买入%d只股票，可用资金%.2f元' % (buy_number, cash))

    if cash > 0 and buy_number > 0:
        valid_targets = []
        current_data = _quotes(target_list)
        for stock in target_list:
            if stock in current_data:
                current_price = current_data[stock].last_price
                if current_price > 0:
                    min_investment = current_price * 100
                    if min_investment <= cash / buy_number * 1.5:
                        valid_targets.append(stock)
                    else:
                        log.info(f"[买入跳过] {stock}股价过高（{current_price:.2f}），跳过")

        if not valid_targets:
            log.info("没有符合条件的可买入股票")
            return

        value = cash / buy_number
        bought_num = 0

        for stock in valid_targets:
            if stock not in _positions(context) or _positions(context)[stock].total_amount == 0:
                if bought_num < buy_number:
                    current_price = current_data[stock].last_price
                    min_buy_value = current_price * 100
                    if value >= min_buy_value:
                        order_target_value(stock, value)
                        log.info("买入[%s] %.2f元" % (stock, value))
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
    if g.no_trading_today_signal:
        return

    if g.reason_to_sell in ('limitup', 'stoploss'):
        g.hold_list = []
        for position in list(_positions(context).values()):
            g.hold_list.append(position.security)

        real_count = len([s for s in g.hold_list if s not in g.defensive_assets])
        if real_count < g.stock_num:
            target_list = select_stock_candidates(context)
            target_list = exclude_previously_held_for_refill(target_list)
            target_list = target_list[:min(g.stock_num - real_count, len(target_list))]
            log.info('有余额可用%.2f元。目标列表: %s' % (context.portfolio.cash, target_list))

            if _now(context).time() < time(14, 30):
                buy_for_empty_slots(context, target_list)
            else:
                log.info('临近收盘，不再买入新股票')
        g.reason_to_sell = ''
    else:
        if context.portfolio.cash > context.portfolio.portfolio_value * 0.05:
            log.info('有余额可用%.2f元，但非止损后资金，下周再交易' % context.portfolio.cash)
        g.reason_to_sell = ''


# ======================================================================
# 06 风控：止损止盈、开板与换手退出、防御仓位
# ======================================================================

def check_cost_based_exits(context):
    # ===== 空仓状态跳过 =====
    if g.no_trading_today_signal:
        return

    if g.run_stoploss:
        if g.stoploss_strategy == 1:
            for stock in list(_positions(context).keys()):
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
                    g.reason_to_sell = 'stoploss'
                    g.stoploss_cooldown[stock] = _now(context).strftime('%Y-%m-%d')


def exit_prior_limit_up_if_unsealed(context):
    if g.no_trading_today_signal:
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
    g._clock = _now(context)
    if g.no_trading_today_signal:
        return
    exit_prior_limit_up_if_unsealed(context)
    check_turnover_exits(context)
    refill_after_exit_signal(context)


def check_turnover_exits(context):
    current_data = _quotes(list(_positions(context)))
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
    # ===== 综合空仓（空仓月份 + 均线空仓）触发清仓和买防御资产 =====
    if g.no_trading_today_signal:
        # 保留原处理标志：标志表示已发起防御处理，不代表委托已全部成交。
        if len(g.hold_list) != 0 and g.no_trading_hold_signal == False:
            for stock in g.hold_list[:]:
                if stock in _positions(context) and stock not in g.defensive_assets:
                    position = _positions(context)[stock]
                    if submit_full_exit(position):
                        log.info("空仓状态卖出[%s]" % stock)
            if g.defensive_assets and len(g.defensive_assets) > 0:
                log.info("空仓期间买入防御性资产: %s" % g.defensive_assets)
                for stock in g.defensive_assets:
                    if context.portfolio.cash > 0:
                        order_target_value(stock, context.portfolio.cash)
                        break
            g.no_trading_hold_signal = True


def exit_defensive_allocation(context):
    if g.no_trading_hold_signal == True:
        for stock in g.defensive_assets:
            if stock in _positions(context):
                position = _positions(context)[stock]
                submit_full_exit(position)
                log.info("结束空仓，卖出防御性资产[%s]" % stock)
        g.no_trading_hold_signal = False
