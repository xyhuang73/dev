"""ES000009 小市值择时：本地聚宽回测 / 聚宽网页 Python 3 分钟回测共用。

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

# 参数来源：ES9 同口径成功回测排名第一；见同目录 ES000009_使用说明.md。
# 本地行业回溯由回测宿主控制；网页只使用聚宽原生行业数据。
ES9_PARAMS = {'rebalance_day': 5,
 'rebalance_weeks': 2,
 'stock_num': 4,
 'init_stock_count': 800,
 'min_listing_days': 365,
 'use_limit_history': True,
 'limit_days_window': 452,
 'limit_top_fraction': 0.15,
 'reconstruct_industry': True,
 'use_sector_filter': True,
 'sector_sample_size': 200,
 'top_sector_count': 4,
 'sector_check_count': 50,
 'hot_stock_quota': 3,
 'industry_cap': 8,
 'use_ma_filter': True,
 'ma_benchmark': '399101.XSHE',
 'ma_long_period': 20,
 'ma_short_period': 5,
 'enable_empty_months': True,
 'empty_months': [[1, 15, 1, 31], [4, 15, 4, 30]],
 'defensive_assets': ['511880.XSHG'],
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
 'slippage_rate': 0.0002}


# ======================================================================
# 01 参数默认值与决策追踪映射
# ======================================================================

# 克隆自聚宽文章：https://www.joinquant.com/post/84055
# 标题：低位三连阳改进版发布以来收益27%年化1698%，回撤仅6%
# 作者：超然4817

# 克隆自聚宽文章：https://www.joinquant.com/post/81353
# 标题：小市值不盲买：涨停基因+行业分散+空仓防御
# 作者：huoshugx
# ES9 从 ES8 派生：结构独立，交易行为与同参数的 ES8 保持一致。

from jqdata import *
import numpy as np
import pandas as pd
from datetime import time, datetime, timedelta
from collections import defaultdict
from contextlib import contextmanager
from time import perf_counter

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
# 02 初始化、聚宽回调注册与隔周日历
# ======================================================================

ES9_DIAG_VERSION = 'ES9-FAST-V3'
ES9_FAST_QUOTES = True  # False 可切回全市场逐只检查，用于对照。
ES9_DIAGNOSTICS = True  # 跑通后可关闭详细诊断，不影响信号及交易。


@contextmanager
def _es9_span(label, verbose=True):
    """先输出开始标记；异常记录阶段后原样抛出，计时为实际经过时间。"""
    verbose = verbose and ES9_DIAGNOSTICS
    started = perf_counter()
    if verbose:
        log.info('[{}] BEGIN {}'.format(ES9_DIAG_VERSION, label))
    try:
        yield
    except Exception as exc:
        log.error('[{}] ERROR {} {:.2f}s {}: {}'.format(
            ES9_DIAG_VERSION, label, perf_counter() - started, type(exc).__name__, exc))
        raise
    else:
        if verbose:
            log.info('[{}] END {} {:.2f}s'.format(ES9_DIAG_VERSION, label, perf_counter() - started))


def _es9_step(label, func, *args, **kwargs):
    with _es9_span(label):
        return func(*args, **kwargs)


def _es9_clock_probe(context):
    """不读取行情、不下单；确认调度在推进以及当天盘前是否成功返回。"""
    today = context.current_dt.date()
    log.info('[{}] HEARTBEAT {} prepare_ok={}'.format(
        ES9_DIAG_VERSION, context.current_dt, getattr(g, '_es9_prepared_date', None) == today))


def initialize(context):
    log.info('[{}] INIT {}'.format(ES9_DIAG_VERSION, context.current_dt))
    with _es9_span('配置参数、基准、费用和日志级别'):
        for name, value in ES9_PARAMS.items():
            setattr(g, name, value)
        set_option('avoid_future_data', True)
        set_benchmark('399101.XSHE')
        set_option('use_real_price', True)
        set_slippage(PriceRelatedSlippage(g.slippage_rate), type="stock")
        set_order_cost(
            OrderCost(
                open_tax=0,
                close_tax=g.sell_tax,
                open_commission=g.commission_rate,
                close_commission=g.commission_rate,
                close_today_commission=0,
                min_commission=g.minimum_commission,
            ),
            type="stock",
        )
        log.set_level('order', 'error')
        log.set_level('system', 'error')
        log.set_level('strategy', 'debug')

    # 市场状态：normal(20日线上) / rebound(20日线下5日线上) / empty(均在下方)
    g.market_state = 'normal'
    # ==============================

    g.python_rebalance_day = g.rebalance_day - 1
    g.pass_april = g.enable_empty_months
    g.no_trading_buy = g.defensive_assets

    g._es9_prepare_log_days = 0
    g._es9_prepared_date = None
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

    _es9_step('注册 09:05 盘前', run_daily, prepare_trading_day, '9:05')
    # 保留 BulletTrade 原参数口径：短周不足第 N 个交易日时，在周内最后交易日调仓。
    _es9_step('注册 09:55 周调仓', run_weekly, rebalance_portfolio, g.rebalance_day, '9:55', force=True)
    _es9_step('注册 09:56 止损止盈', run_daily, check_cost_based_exits, time='9:56')
    _es9_step('注册 14:20 风控补仓', run_daily, run_afternoon_exit_and_refill, time='14:20')
    _es9_step('注册 14:55 风控补仓', run_daily, run_afternoon_exit_and_refill, time='14:55')
    _es9_step('注册 14:50 防御仓位', run_daily, enter_defensive_allocation, '14:50')
    _es9_step('注册 10:12 撤单清理', run_daily, cancel_open_orders_and_trim_positions, '10:12')
    if ES9_DIAGNOSTICS:
        _es9_step('注册 09:30 开盘心跳', run_daily, _es9_clock_probe, time='09:30')
        _es9_step('注册 14:59 尾盘心跳', run_daily, _es9_clock_probe, time='14:59')
    log.info('[{}] READY 等待交易日回调，涨停回看={} 日'.format(ES9_DIAG_VERSION, g.limit_days_window))
    log.info(f"调仓日: 星期{g.rebalance_day}，每{g.rebalance_weeks}周调仓一次")
    log.info(f"均线过滤: {'启用' if g.use_ma_filter else '禁用'} (MA{g.ma_long_period}/MA{g.ma_short_period})")
    if g.enable_empty_months:
        log.info(f"空仓月份: {g.empty_months}")


def is_rebalance_week(context):
    week_index = context.current_dt.date().toordinal() // 7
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
        with _es9_span('09:05 指数日线 get_price / {}'.format(g.ma_benchmark), g._es9_prepare_log_days <= 2):
            df = get_price(g.ma_benchmark, end_date=context.previous_date,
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
    with _es9_span('盘前准备 / {}'.format(context.current_dt), getattr(g, '_es9_prepare_log_days', 0) < 2):
        g._es9_prepare_log_days += 1
        g.hold_list = []
        for position in list(context.portfolio.positions.values()):
            g.hold_list.append(position.security)

        if g.hold_list != []:
            df = get_price(g.hold_list, end_date=context.previous_date, frequency='daily',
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
        today_str = context.current_dt.strftime('%Y-%m-%d')
        expired_stocks = []
        for stock, stop_date in g.stoploss_cooldown.items():
            if (datetime.strptime(today_str, '%Y-%m-%d') -
                datetime.strptime(stop_date, '%Y-%m-%d')).days > g.cooldown_days:
                expired_stocks.append(stock)
        for stock in expired_stocks:
            del g.stoploss_cooldown[stock]

        if context.current_dt.weekday() == g.python_rebalance_day and is_rebalance_week(context):
            _es9_step('盘前热门行业更新', refresh_popular_industries, context)
        g._es9_prepared_date = context.current_dt.date()


def is_calendar_defense_window(context):
    if not g.enable_empty_months:
        return False

    today = context.current_dt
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
        current_date = context.current_dt.date()
        sw_level2 = _es9_step('热门行业 get_industries', get_industries, name='sw_l2', date=current_date)

        if isinstance(sw_level2, pd.DataFrame):
            sw_code_to_name = pd.Series(sw_level2['name'].values, index=sw_level2.index).to_dict()
        elif isinstance(sw_level2, dict):
            sw_code_to_name = sw_level2
        else:
            g.top_sectors = []
            return

        index_stocks = _es9_step('热门行业 get_index_stocks', get_index_stocks, '399101.XSHE')
        q = query(valuation.code).filter(valuation.code.in_(index_stocks)) \
            .order_by(valuation.circulating_market_cap.asc()).limit(g.sector_sample_size)
        small_cap_stocks = list(_es9_step('热门行业 get_fundamentals', get_fundamentals, q).code)
        if not small_cap_stocks:
            g.top_sectors = []
            return

        sector_counts = defaultdict(int)
        batch_size = 100
        for i in range(0, len(small_cap_stocks), batch_size):
            batch = small_cap_stocks[i:i+batch_size]
            try:
                ind_result = _es9_step('热门行业 get_industry batch={}'.format(i // batch_size + 1),
                                       get_industry, security=batch, date=current_date)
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


def collect_static_universe(context):
    """缓存只覆盖静态资格；仍刷新本地宿主的报价快照。"""
    yesterday = context.previous_date
    # Reuse only the daily, quote-independent membership. Keep today's ST,
    # liquidity and cooldown checks at the actual callback time.
    day_key = (context.current_dt.date(), yesterday, g.min_listing_days)
    # The local provider also uses this call to prime the quote snapshot.
    listed = _es9_step('get_all_securities / {}'.format(yesterday), get_all_securities, 'stock', yesterday)
    if getattr(g, '_candidate_day_key', None) != day_key:
        qualified = _es9_step('上市资格 get_security_info 循环 / {} 只'.format(len(listed)),
                              filter_by_listing_age, context, listed.index.tolist())
        g._daily_candidates = filter_excluded_board_prefixes(qualified)
        g._candidate_day_key = day_key
    return g._daily_candidates


def select_by_legacy_quotes(context, static, current_data):
    initial = _es9_step('当日快照全量过滤 / {} 只'.format(len(static)),
                        filter_tradable_stock, static, current_data)
    initial = _es9_step('止损冷却过滤', filter_stoploss_cooldown, context, initial)
    return _es9_step('已通过快照的股票市值排序 / {} 只'.format(len(initial)),
                     select_smallest_market_caps, initial)


def scan_ranked_quotes(valuation_rows, current_data, quota):
    """只读满足配额所需的报价；并列/无效估值时返回 None，由原路径决定顺序。"""
    selected = []
    seen_caps = set()
    visited = 0
    for stock, cap in valuation_rows:
        if len(selected) == quota:
            # 截断处的并列可能改变旧查询选中哪只股票。
            if pd.isna(cap) or cap in seen_caps:
                return None, visited
            break
        visited += 1
        if not is_tradable_quote(stock, current_data[stock]):
            continue
        if pd.isna(cap) or cap in seen_caps:
            # 先过滤再排序和先排序再过滤，不能假设接口对并列返回相同顺序。
            return None, visited
        selected.append(stock)
        seen_caps.add(cap)
    return selected, visited


def select_by_ranked_quotes(context, static, current_data):
    # 单股诊断要求完整记录；大截面保守回退，避免接口行数上限截断预排序。
    safe_rows = 4000
    if not ES9_FAST_QUOTES or globals().get('_observe_es8_value') or len(static) >= safe_rows:
        return select_by_legacy_quotes(context, static, current_data)
    eligible = _es9_step('止损冷却过滤', filter_stoploss_cooldown, context, static)
    if not eligible:
        return []
    q = query(valuation.code, valuation.market_cap).filter(valuation.code.in_(eligible)) \
        .order_by(valuation.market_cap.asc())
    df = _es9_step('按总市值预排序 get_fundamentals / {} 只'.format(len(eligible)), get_fundamentals, q)
    if df is None or df.empty:
        return []
    if df['code'].duplicated().any() or len(df) >= safe_rows:
        log.warning('[{}] 估值结果可能不完整或有重复，回退原流程'.format(ES9_DIAG_VERSION))
        return select_by_legacy_quotes(context, static, current_data)
    selected, visited = _es9_step(
        '按市值读取快照，目标 {} 只'.format(g.init_stock_count), scan_ranked_quotes,
        df[['code', 'market_cap']].itertuples(index=False, name=None), current_data, g.init_stock_count,
    )
    if selected is None:
        log.info('[{}] 估值并列或缺失可能改变排序，读取 {} 只后回退原流程'.format(ES9_DIAG_VERSION, visited))
        return select_by_legacy_quotes(context, static, current_data)
    if ES9_DIAGNOSTICS:
        log.info('[{}] 快照读取 {} / {} 只，取得 {} 只'.format(
            ES9_DIAG_VERSION, visited, len(static), len(selected)))
    return selected


def select_smallest_market_caps(initial_list):
    """按估值接口返回的总市值顺序截取，保留原有并列顺序。"""
    if not initial_list:
        return []
    observe = globals().get('_observe_es8_value')
    fields = (valuation.code, valuation.market_cap) if observe else (valuation.code,)
    q = query(*fields).filter(valuation.code.in_(initial_list)) \
        .order_by(valuation.market_cap.asc())
    df = get_fundamentals(q)
    return [] if df is None or df.empty else df['code'].tolist()[:g.init_stock_count]


def prioritize_popular_industries(context, startpoint_list):
    """热门优先与行业去重是两步；只有命中热门股时才在这里提前截断。"""
    if g.use_sector_filter and g.top_sectors and len(g.top_sectors) > 0 and startpoint_list:
        stock_industry_map = {}
        current_date = context.current_dt.date()
        check_stocks = startpoint_list[:min(g.sector_check_count, len(startpoint_list))]
        try:
            ind_result = get_industry(security=check_stocks, date=current_date)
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

    static = _es9_step('静态股票池', collect_static_universe, context)
    current_data = _es9_step('get_current_data', get_current_data)
    initial_list = _es9_step('小市值与当日快照筛选', select_by_ranked_quotes, context, static, current_data)
    # 按市值截取之后才剔除封涨跌停的未持仓股，仍不回头补足市值名额。
    initial_list = _es9_step('分钟涨跌停 history / {} 只'.format(len(initial_list)),
                             filter_unheld_at_price_limits, context, initial_list, current_data)

    if g.use_limit_history:
        highlimit_list = _es9_step('涨停历史筛选 / {} 只 × {} 日'.format(len(initial_list), g.limit_days_window),
                                   screen_by_historical_limit_up_count, context, initial_list,
                                   g.limit_days_window, p=g.limit_top_fraction)
        startpoint_list = _es9_step('起点历史与排序 / {} 只 × {} 日'.format(len(highlimit_list), g.limit_days_window),
                                    rank_by_price_to_startpoint, context, highlimit_list, g.limit_days_window)
    else:
        # 保留已完成的市值排序及当日可交易过滤；不跳过后面的行业分散。
        startpoint_list = list(initial_list)
        log.info('[快速验证] 已跳过涨停历史筛选与起点排序，不代表原策略业绩')

    combined_list = _es9_step('热门行业排序', prioritize_popular_industries, context, startpoint_list)
    selected_stocks = _es9_step('申万行业去重 / {} 只'.format(len(combined_list)),
                                select_one_stock_per_industry, combined_list)
    final_list = selected_stocks[:g.stock_num*2]
    log.info(f'今日选股结果（共{len(final_list)}只）: {final_list[:min(10, len(final_list))]}')
    return final_list


def screen_by_historical_limit_up_count(context, stock_list, days=2*250, p=0.15):
    if not stock_list:
        return []
    df = _es9_step(
        'get_price 历史涨停日线', get_price, stock_list, end_date=context.previous_date, frequency="daily",
        fields=["close", "high_limit"], count=days, panel=False, fq=None,
    )
    if df is None or df.empty:
        return []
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
    if not stock_list:
        return []
    convert = globals().get('local_startpoint_price')
    df = _es9_step(
        'get_price 起点排序日线', get_price, stock_list, end_date=context.previous_date, frequency="daily",
        fields=["open", "low", "close", "high_limit"], count=days, panel=False,
        fq=None if convert else "pre",
    )
    if df is None or df.empty:
        return []
    stock_start_point = {}
    stock_price_bias = {}
    current_data = get_current_data()

    for code, group in df.groupby('code'):
        group = group.sort_values('time')
        limit_hit_rows = group[group['close'] == group['high_limit']]
        if not limit_hit_rows.empty:
            latest_limit_hit = limit_hit_rows.iloc[-1]
            latest_limit_index = latest_limit_hit.name
            previous_rows = group[group.index <= latest_limit_index].iloc[::-1]
            for idx, row in previous_rows.iterrows():
                if row['close'] < row['open']:
                    low = (convert(code, row['low'], pd.Timestamp(row['time']).date(), context.current_dt.date())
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
    if not stock_list:
        return []
    result = get_industry(security=stock_list) or {}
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


def is_tradable_quote(stock, quote):
    observe = globals().get('_observe_es8_value')
    if observe:
        observe('tradable', stock, price=float(quote.last_price))
    return (quote.last_price > 0 and not quote.is_st and 'ST' not in quote.name
            and '*' not in quote.name and '退' not in quote.name and not quote.paused)


def filter_tradable_stock(stock_list, current_data):
    return [stock for stock in stock_list if is_tradable_quote(stock, current_data[stock])]


def filter_excluded_board_prefixes(stock_list):
    filtered_list = []
    for stock in stock_list:
        if stock[0] not in ['4', '8'] and stock[:2] != '68':
            filtered_list.append(stock)
    return filtered_list


def filter_unheld_at_price_limits(context, stock_list, current_data):
    if not stock_list:
        return stock_list
    prices = history(1, unit='1m', field='close', security_list=stock_list)
    held = context.portfolio.positions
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
    # Preserve the original history(subset) semantics in that exceptional case.
    if survivors and len(prices.index) > 1 and len(survivors) < len(stock_list):
        prices = history(1, unit='1m', field='close', security_list=survivors)
    return screen(survivors, prices, False)


def filter_by_listing_age(context, stock_list):
    yesterday = context.previous_date
    filtered_list = []
    for stock in stock_list:
        try:
            start_date = get_security_info(stock).start_date
            if yesterday - start_date >= timedelta(days=g.min_listing_days):
                filtered_list.append(stock)
        except:
            continue
    return filtered_list


def filter_stoploss_cooldown(context, stock_list):
    today_str = context.current_dt.strftime('%Y-%m-%d')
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
    with _es9_span('周调仓 / {}'.format(context.current_dt), True):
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
        for position in list(context.portfolio.positions.values()):
            g.hold_list.append(position.security)

        g.not_buy_again = []
        g.target_list = select_stock_candidates(context)
        target_list = g.target_list[:g.stock_num*2]
        log.info("调仓目标列表: %s" % str(target_list))

        for stock in g.hold_list[:]:
            if (stock not in target_list) and (stock not in g.yesterday_HL_list):
                if stock in context.portfolio.positions and stock not in g.defensive_assets:
                    log.info("调仓卖出[%s]" % (stock))
                    submit_full_exit(context.portfolio.positions[stock])
            else:
                log.info("继续持有[%s]" % (stock))

        g.hold_list = []
        for position in list(context.portfolio.positions.values()):
            g.hold_list.append(position.security)

        buy_for_empty_slots(context, target_list)

        for position in list(context.portfolio.positions.values()):
            stock = position.security
            if stock not in g.not_buy_again:
                g.not_buy_again.append(stock)


def cancel_open_orders_and_trim_positions(context):
    if context.current_dt.weekday() != g.python_rebalance_day or not is_rebalance_week(context):
        return
    # ===== 空仓状态跳过 =====
    if g.no_trading_today_signal:
        return

    log.info("=== 10:12 撤单与持仓清理开始 ===")

    open_orders = get_open_orders()
    if open_orders:
        log.info(f"发现{len(open_orders)}个未成交订单，正在撤销...")
        for order in open_orders.values():
            if order.status == OrderStatus.open:
                cancel_order(order)

    # 早盘清理只卖不补；这里针对前 stock_num 只，09:55 主调仓使用更宽的候选。
    target_stocks = []
    if hasattr(g, 'target_list') and g.target_list:
        target_stocks = g.target_list[:g.stock_num]
    if not target_stocks:
        log.info("无目标股票，无需调仓")
        return

    orders_executed = 0
    for stock in list(context.portfolio.positions.keys()):
        position = context.portfolio.positions[stock]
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
    log.info(f"剩余现金: {context.portfolio.available_cash:.2f}元")
    log.info("=== 10:12 撤单与持仓清理结束 ===")


def exclude_previously_held_for_refill(stock_list):
    return [stock for stock in stock_list if stock not in g.not_buy_again]


def submit_full_exit(position):
    security = position.security
    order = order_target_value(security, 0)
    if order is not None:
        if order.status == OrderStatus.held and order.filled == order.amount:
            return True
    return False


def buy_for_empty_slots(context, target_list, cash=0, buy_number=0):
    if cash <= 0:
        cash = context.portfolio.available_cash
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

    position_count = len([s for s in context.portfolio.positions if s not in g.defensive_assets])
    target_num = g.stock_num
    if buy_number == 0:
        buy_number = target_num - position_count
    if buy_number <= 0:
        log.info("持仓已满，无需买入")
        return

    log.info('需要买入%d只股票，可用资金%.2f元' % (buy_number, cash))

    if cash > 0 and buy_number > 0:
        valid_targets = []
        current_data = get_current_data()
        for stock in target_list:
            # 聚宽报价按代码惰性加载，不依赖容器成员检查。
            try:
                current_price = current_data[stock].last_price
            except KeyError:
                continue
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
            if stock not in context.portfolio.positions or context.portfolio.positions[stock].total_amount == 0:
                if bought_num < buy_number:
                    current_price = current_data[stock].last_price
                    min_buy_value = current_price * 100
                    if value >= min_buy_value:
                        order_target_value(stock, value)
                        log.info("买入[%s] %.2f元" % (stock, value))
                        if stock not in g.not_buy_again:
                            g.not_buy_again.append(stock)
                        bought_num += 1
                        if len([s for s in context.portfolio.positions if s not in g.defensive_assets]) >= target_num:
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
        for position in list(context.portfolio.positions.values()):
            g.hold_list.append(position.security)

        real_count = len([s for s in g.hold_list if s not in g.defensive_assets])
        if real_count < g.stock_num:
            target_list = select_stock_candidates(context)
            target_list = exclude_previously_held_for_refill(target_list)
            target_list = target_list[:min(g.stock_num - real_count, len(target_list))]
            log.info('有余额可用%.2f元。目标列表: %s' % (context.portfolio.available_cash, target_list))

            if context.current_dt.time() < time(14, 30):
                buy_for_empty_slots(context, target_list)
            else:
                log.info('临近收盘，不再买入新股票')
        g.reason_to_sell = ''
    else:
        if context.portfolio.available_cash > context.portfolio.total_value * 0.05:
            log.info('有余额可用%.2f元，但非止损后资金，下周再交易' % context.portfolio.available_cash)
        g.reason_to_sell = ''


# ======================================================================
# 06 风控：止损止盈、开板与换手退出、防御仓位
# ======================================================================

def check_cost_based_exits(context):
    with _es9_span('止损止盈 / {}'.format(context.current_dt), getattr(g, '_es9_prepare_log_days', 0) <= 2):
        # ===== 空仓状态跳过 =====
        if g.no_trading_today_signal:
            return

        if g.run_stoploss:
            if g.stoploss_strategy == 1:
                for stock in list(context.portfolio.positions.keys()):
                    position = context.portfolio.positions[stock]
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
                        g.stoploss_cooldown[stock] = context.current_dt.strftime('%Y-%m-%d')


def exit_prior_limit_up_if_unsealed(context):
    if g.no_trading_today_signal:
        return

    now_time = context.current_dt
    for stock in g.yesterday_HL_list[:]:
        if stock in context.portfolio.positions and context.portfolio.positions[stock].closeable_amount > 0:
            try:
                current_data = get_price(stock, end_date=now_time, frequency='1m',
                                        fields=['close', 'high_limit'], skip_paused=False,
                                        fq='pre', count=1, panel=False, fill_paused=True)
                if len(current_data) > 0 and current_data.iloc[0, 0] < current_data.iloc[0, 1]:
                    log.info("[%s]涨停打开，卖出" % (stock))
                    submit_full_exit(context.portfolio.positions[stock])
                    g.reason_to_sell = 'limitup'
                    if stock in g.yesterday_HL_list:
                        g.yesterday_HL_list.remove(stock)
                else:
                    log.info("[%s]涨停，继续持有" % (stock))
            except Exception as e:
                log.warning("检查涨停状态失败[%s]: %s" % (stock, str(e)))


def run_afternoon_exit_and_refill(context):
    with _es9_span('尾盘风控与补仓 / {}'.format(context.current_dt), getattr(g, '_es9_prepare_log_days', 0) <= 2):
        if g.no_trading_today_signal:
            return
        exit_prior_limit_up_if_unsealed(context)
        check_turnover_exits(context)
        refill_after_exit_signal(context)


def check_turnover_exits(context):
    current_data = get_current_data()
    for stock in list(context.portfolio.positions.keys()):
        if stock in g.defensive_assets:
            continue
        if current_data[stock].paused == True:
            continue
        if not np.isfinite(current_data[stock].high_limit) or current_data[stock].last_price >= current_data[stock].high_limit * g.near_limit_ratio:
            continue
        if context.portfolio.positions[stock].closeable_amount == 0:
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
            log.info(f"{action} {stock} {get_security_info(stock).display_name} "
                    f"换手率:{rt:.2%}→均:{avg:.2%} 倍率:{r_ratio:.1f}x {icon}")
            submit_full_exit(context.portfolio.positions[stock])
            g.reason_to_sell = 'limitup'


def calculate_turnover_rate(context, stock, is_avg=False):
    if is_avg:
        end_date = context.previous_date
        df_volume = get_price(stock, end_date=end_date, frequency='daily',
                             fields=['volume'], count=g.turnover_days)
        if df_volume is None or len(df_volume) < g.turnover_days:
            return float('nan')  # 无完整均值，不触发本次换手退出
        df_cap = get_valuation(stock, end_date=end_date,
                              fields=['circulating_cap'], count=1)
        circulating_cap = df_cap['circulating_cap'].iloc[0] if not df_cap.empty else 0
        if not np.isfinite(circulating_cap) or circulating_cap <= 0:
            return float('nan')
        df_volume['turnover_ratio'] = df_volume['volume'] / (circulating_cap * 10000)
        return df_volume['turnover_ratio'].mean()
    else:
        date_now = context.current_dt
        df_vol = get_price(stock, start_date=date_now.date(), end_date=date_now,
                          frequency='1m', fields=['volume'], skip_paused=False,
                          fq='pre', panel=True, fill_paused=False)
        if df_vol is None or df_vol.empty:
            return float('nan')
        volume = df_vol['volume'].sum()
        date_pre = context.previous_date
        df_circulating_cap = get_valuation(stock, end_date=date_pre,
                                          fields=['circulating_cap'], count=1)
        circulating_cap = df_circulating_cap['circulating_cap'].iloc[0] if not df_circulating_cap.empty else 0
        if not np.isfinite(circulating_cap) or circulating_cap <= 0:
            return float('nan')
        turnover_ratio = volume / (circulating_cap * 10000)
        return turnover_ratio


def enter_defensive_allocation(context):
    with _es9_span('防御仓位 / {}'.format(context.current_dt), getattr(g, '_es9_prepare_log_days', 0) <= 2):
        # ===== 综合空仓（空仓月份 + 均线空仓）触发清仓和买防御资产 =====
        if g.no_trading_today_signal:
            # 保留原处理标志：标志表示已发起防御处理，不代表委托已全部成交。
            if len(g.hold_list) != 0 and g.no_trading_hold_signal == False:
                for stock in g.hold_list[:]:
                    if stock in context.portfolio.positions and stock not in g.defensive_assets:
                        position = context.portfolio.positions[stock]
                        if submit_full_exit(position):
                            log.info("空仓状态卖出[%s]" % stock)
                if g.defensive_assets and len(g.defensive_assets) > 0:
                    log.info("空仓期间买入防御性资产: %s" % g.defensive_assets)
                    for stock in g.defensive_assets:
                        if context.portfolio.available_cash > 0:
                            order_target_value(stock, context.portfolio.available_cash)
                            break
                g.no_trading_hold_signal = True


def exit_defensive_allocation(context):
    if g.no_trading_hold_signal == True:
        for stock in g.defensive_assets:
            if stock in context.portfolio.positions:
                position = context.portfolio.positions[stock]
                submit_full_exit(position)
                log.info("结束空仓，卖出防御性资产[%s]" % stock)
        g.no_trading_hold_signal = False
