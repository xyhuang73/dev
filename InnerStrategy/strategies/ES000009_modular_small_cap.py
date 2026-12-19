"""ES000009 小市值择时：一份源码，按职责分区。

阅读入口：initialize → prepare_trading_day / rebalance_portfolio；
选股主线见 select_stock_candidates，交易规则和默认参数沿用原 ES9。
末尾「本地工作台适配」只用于本项目的注册和导出，不是交易逻辑。

【策略说明】
小市值轮动，按指数均线择时，默认隔周周五调仓，目标持有 4 只股票。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 日历防御窗口外，基准前收盘不低于 MA20 或 MA5 时允许建仓。
2. 从小市值股票中剔除停牌、风险警示、上市时间不足及不符合交易限制的股票。
3. 按近 450 日涨停次数保留有涨停记录者的前 15%，按现价相对启动价的比例排序，并分散行业。

【卖出条件】
1. 调仓时卖出落选且未受昨日涨停保护的持仓。昨日涨停股在午后检查时开板则退出。
2. 成本检查时价格低于买入成本的 94% 则止损。
3. 持仓盈利达到 150% 时按持仓量的 50% 提交减仓，实际成交受可卖数量和交易规则限制。
4. 午后检查换手率，跳过停牌、不可卖或接近涨停的股票。历史平均换手过低，或当日换手及相对倍数同时超过阈值时退出。
5. 进入防御状态时清理可卖股票，按配置转入防御资产。恢复交易前退出防御资产。
"""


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

# 本地注册只读取参数；执行策略时才使用宿主提供的聚宽接口。
#本例魔改20261208
if __name__ != 'InnerStrategy.strategies.ES000009_modular_small_cap':
    from jqdata import *
import numpy as np
import pandas as pd
from datetime import time, datetime, timedelta
from collections import defaultdict

# 名称: (默认值, 说明[, 下限, 上限, 步长])。ES9 运行脚本与分析页使用这里的默认值。
# 冻结来源：PS-ES000008-cd5706df17f73584（2021-01-01 至 2021-12-30，扣费后 +52.54%）。
# 相对 ES8 原生默认唯一变化：reconstruct_industry=True，允许非时点可见的行业回溯。
ES9_FIELDS = {
    'rebalance_day': (5, '调仓星期（周一=1）', 1, 5, 1),
    'rebalance_weeks': (2, '调仓间隔（沿用原 ordinal 周锚点）', 1, 12, 1),
    'stock_num': (4, '目标股票持仓数', 1, 50, 1),
    'init_stock_count': (800, '按总市值升序截取股票数', 1, 6000, 1),
    'min_listing_days': (365, '上市至少自然日数', 0, 3650, 1),
    'use_limit_history': (True, '启用历史涨停基因与起点排序'),
    'limit_days_window': (450, '历史涨停回看交易日', 1, 1000, 1),
    'limit_top_fraction': (0.15, '保留有涨停记录股票的比例', 0.01, 1, 0.01),
    'reconstruct_industry': (True, '本地分析限定：允许依据后期申万资料回溯归属（非当时可见）'),
    'use_sector_filter': (True, '优先热门行业（最终行业分散仍执行）'),
    'sector_sample_size': (200, '行业热度样本：指数内流通市值最小股票数', 1, 3000, 1),
    'top_sector_count': (4, '热门行业数', 1, 100, 1),
    'sector_check_count': (50, '参与热门行业匹配的前排股票数', 1, 1000, 1),
    'hot_stock_quota': (3, '热门行业优先名额', 1, 50, 1),
    'industry_cap': (8, '最终候选行业数上限，每行业一股', 1, 100, 1),
    'use_ma_filter': (True, '启用基准均线择时'),
    'ma_benchmark': ('399101.XSHE', '均线择时指数（聚宽代码）'),
    'ma_long_period': (20, '长均线交易日数', 2, 250, 1),
    'ma_short_period': (5, '短均线交易日数', 1, 120, 1),
    'enable_empty_months': (True, '启用日历防御窗口'),
    'empty_months': ([[1,15,1,31],[4,15,4,30]], '防御窗口：[起月,起日,止月,止日]，沿用原日期比较'),
    'defensive_assets': (['511880.XSHG'], '防御资产列表；首个有资金时买入，空列表仅持币'),
    'run_stoploss': (True, '启用个股止损与阶梯止盈'),
    'stoploss_limit': (0.94, '止损成本倍率（0.94 即低于成本 6%）', 0.01, 1, 0.01),
    'cooldown_days': (5, '止损后禁买自然日数', 0, 90, 1),
    'partial_profit': (1.5, '减仓触发盈利比例（1.5 即盈利150%）', 1, 5, 0.1),
    'partial_fraction': (0.5, '触发减仓时卖出比例', 0.01, 1, 0.01),
    'turnover_days': (20, '历史平均换手率回看交易日', 1, 250, 1),
    'shrink_turnover': (0.003, '历史均换手率低于此值则缩量退出', 0, 0.1, 0.001),
    'expand_turnover': (0.08, '放量退出要求的当日换手率', 0, 1, 0.01),
    'expand_multiple': (1.8, '放量退出要求的换手倍率', 0.1, 10, 0.1),
    'near_limit_ratio': (0.97, '接近涨停时跳过换手退出的价格倍率', 0.01, 1, 0.01),
    'commission_rate': (0.0001, '股票双边佣金率', 0, 0.01, 0.0001),
    'minimum_commission': (1.0, '每单最低佣金（元）', 0, 100, 0.5),
    'sell_tax': (0.0005, '股票卖出印花税率', 0, 0.01, 0.0001),
    'slippage_rate': (0.0002, '股票价格比例滑点', 0, 0.1, 0.0001),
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
# 02 初始化、聚宽回调注册与隔周日历
# ======================================================================

def initialize(context):
    overrides = globals().get('ES9_OVERRIDES', {})
    for name, field in ES9_FIELDS.items():
        setattr(g, name, overrides.get(name, field[0]))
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

    run_daily(prepare_trading_day, '9:05')
    run_weekly(rebalance_portfolio, g.rebalance_day, '9:55')
    run_daily(check_cost_based_exits, time='9:56')
    run_daily(run_afternoon_exit_and_refill, time='14:20')
    run_daily(run_afternoon_exit_and_refill, time='14:55')
    run_daily(enter_defensive_allocation, '14:50')
    run_daily(cancel_open_orders_and_trim_positions, '10:12')

    log.info(f"策略初始化完成")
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
        refresh_popular_industries(context)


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
        sw_level2 = get_industries(name='sw_l2', date=current_date)

        if isinstance(sw_level2, pd.DataFrame):
            sw_code_to_name = pd.Series(sw_level2['name'].values, index=sw_level2.index).to_dict()
        elif isinstance(sw_level2, dict):
            sw_code_to_name = sw_level2
        else:
            g.top_sectors = []
            return

        index_stocks = get_index_stocks('399101.XSHE')
        q = query(valuation.code).filter(valuation.code.in_(index_stocks)) \
            .order_by(valuation.circulating_market_cap.asc()).limit(g.sector_sample_size)
        small_cap_stocks = list(get_fundamentals(q).code)
        if not small_cap_stocks:
            g.top_sectors = []
            return

        sector_counts = defaultdict(int)
        batch_size = 100
        for i in range(0, len(small_cap_stocks), batch_size):
            batch = small_cap_stocks[i:i+batch_size]
            try:
                ind_result = get_industry(security=batch, date=current_date)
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
    day_key = (context.current_dt.date(), yesterday, g.min_listing_days)
    listed = get_all_securities("stock", yesterday)  # primes this callback's quote snapshot
    if getattr(g, '_candidate_day_key', None) != day_key:
        g._daily_candidates = filter_excluded_board_prefixes(filter_by_listing_age(context, listed.index.tolist()))
        g._candidate_day_key = day_key
    current_data = get_current_data()
    initial_list = filter_tradable_stock(g._daily_candidates, current_data)
    return filter_stoploss_cooldown(context, initial_list), current_data


def select_smallest_market_caps(initial_list):
    """按估值接口返回的总市值顺序截取，保留原有并列顺序。"""
    observe = globals().get('_observe_es8_value')
    fields = (valuation.code, valuation.market_cap) if observe else (valuation.code,)
    q = query(*fields).filter(valuation.code.in_(initial_list)) \
        .order_by(valuation.market_cap.asc())
    df = get_fundamentals(q)
    return df['code'].tolist()[:g.init_stock_count]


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

    initial_list, current_data = collect_tradable_universe(context)
    # 先按市值截取，再剔除封涨跌停的未持仓股，不回头补足市值名额。
    initial_list = select_smallest_market_caps(initial_list)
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
    df = get_price(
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
    convert = globals().get('local_startpoint_price')
    df = get_price(
        stock_list, end_date=context.previous_date, frequency="daily",
        fields=["open", "low", "close", "high_limit"], count=days, panel=False,
        fq=None if convert else "pre",
    )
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
    result = get_industry(security=stock_list)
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
        if (quote.last_price > 0 and not quote.is_st and 'ST' not in quote.name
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
        for order in open_orders:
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
    log.info(f"剩余现金: {context.portfolio.cash:.2f}元")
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
            log.info('有余额可用%.2f元。目标列表: %s' % (context.portfolio.cash, target_list))

            if context.current_dt.time() < time(14, 30):
                buy_for_empty_slots(context, target_list)
            else:
                log.info('临近收盘，不再买入新股票')
        g.reason_to_sell = ''
    else:
        if context.portfolio.cash > context.portfolio.total_value * 0.05:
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
                    if context.portfolio.cash > 0:
                        order_target_value(stock, context.portfolio.cash)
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


# === 本地工作台适配 ===
# 仅在项目注册时启用；导出的 strategy.py 不带本节。

if __name__ == 'InnerStrategy.strategies.ES000009_modular_small_cap':
    import re
    from datetime import date
    from math import isfinite
    from pathlib import Path

    from quant.strategy.parameters import ParameterDefinition, ParameterSchema

    # 仅用于本地表单与回测参数校验，沿用 ES8 的参数约束。
    def _validate_parameter_relationships(p):
        if not all(isfinite(v) for v in p.values() if isinstance(v, float)):
            return '数值参数须为有限数'
        if p['ma_short_period'] >= p['ma_long_period']:
            return '短均线周期必须小于长均线周期'
        for window in p['empty_months']:
            if not isinstance(window, (tuple, list)) or len(window) != 4 or any(type(x) is not int for x in window):
                return '空仓窗口必须为 [起月,起日,止月,止日]'
            a, b, c, d = window
            try:
                if date(2001, a, b) > date(2001 + (c < a), c, d):
                    return '空仓窗口结束日早于开始日'
            except ValueError:
                return '空仓窗口日期无效'
        for code in [p['ma_benchmark'], *p['defensive_assets']]:
            if not isinstance(code, str) or not re.fullmatch(r'\d{6}\.(XSHE|XSHG)', code):
                return '请使用聚宽证券代码，如 399101.XSHE'

    def _build_parameter_schema():
        non_searchable_costs = {'commission_rate', 'minimum_commission', 'sell_tax', 'slippage_rate'}
        definitions = tuple(
            ParameterDefinition(name, type(default).__name__, default, description, *bounds,
                                searchable=bool(bounds) and name not in non_searchable_costs)
            for name, (default, description, *bounds) in ES9_FIELDS.items()
        )
        schema = ParameterSchema(definitions, (_validate_parameter_relationships,))
        schema.validate()
        return schema

    class ModularSmallCapTiming:
        strategy_id = 'ES000009'
        strategy_version = '1.0.0'
        parameter_schema = _build_parameter_schema()

        @classmethod
        def frozen_script(cls, params=None):
            """导出本文件的策略正文和校验后的参数，不打包本地工作台代码。"""
            values = cls.parameter_schema.validate(params)
            source = Path(__file__).read_text(encoding='utf-8')
            body, marker, _ = source.partition('\n# === 本地工作台适配 ===\n')
            if not marker:
                raise ValueError('ES9 源码缺少本地工作台适配分界')
            return (body.rstrip() + f'\n\nES9_OVERRIDES = {values!r}\n').encode('utf-8')
