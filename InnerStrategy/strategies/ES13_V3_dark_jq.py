"""ES13_V3_dark_jq（ES_JQ_13_V3 / ES000019），本地聚宽分钟分析版。
保留 V2 双池选股，退潮期动态整仓止盈。空仓时辅助池按相对收益、量比和趋势补充一个试探名额。
盘前小市值四态 → 每日建仓补缺或双周换股 → 相对强弱修正双排名前四 → 行业分散。
市场截面由 jq_offline_run 注入，非客户端发布版。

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

#本例魔改20261208
from typing import TYPE_CHECKING

# 分析器读取声明，运行时使用引擎提供的 API 和策略状态。
if TYPE_CHECKING:
    from InnerStrategy.strategies._es10_engine_api import (
        OrderCost,
        OrderStatus,
        PriceRelatedSlippage,
        cancel_order,
        g,
        get_all_securities,
        get_current_data,
        get_fundamentals,
        get_industry,
        get_open_orders,
        get_price,
        get_security_info,
        get_valuation,
        history,
        log,
        order_target,
        order_target_value,
        query,
        run_daily,
        run_weekly,
        set_option,
        set_order_cost,
        set_slippage,
        valuation,
    )
else:
    from jqdata import *  # pyright: ignore[reportWildcardImportFromLibrary]  # noqa: F403

import numpy as np
import pandas as pd
from datetime import time, datetime, timedelta

# ES13 聚宽分析页与运行脚本共用：默认值、说明、下限、上限、步长。
# 历史涨停保留比例为 17%，试探转修复按正常单股预算买入。
# 搜索范围、步长与勾选来源：ES_PTR_10 参数标签-20261212-233614-556002（a05251344c04aff3）。
ES9_FIELDS = {
    'dynamic_profit': (True, '启用退潮期动态整仓止盈'),
    'profit_activation': (0.1, '最高浮盈启动比例', 0.01, 1.0, 0.01),
    'profit_drawdown': (0.06, '持仓高点回撤比例', 0.01, 0.5, 0.01),
    'profit_ma5': (True, '止盈须跌破实时 MA5'),
    'profit_atr': (False, '止盈额外确认：回落至少指定倍数的 ATR14'),
    'profit_atr_multiple': (2.0, 'ATR14 回落倍数', 0.5, 6.0, 0.5),
    'profit_relative': (False, '止盈额外确认：近3日跑输小市值池'),
    'aux_enabled': (True, '启用相对强势辅助池'),
    'aux_weight': (0.20, '辅助仓目标资金比例', 0.15, 0.25, 0.05),
    'aux_limit_fraction': (0.0, '辅助池历史涨停保留比例，0 为取消筛选', 0., 1., 0.05),
    'repair_half_budget': (False, '试探转修复时限制股票买入后目标仓位为50%'),
    'mv_weight': (0.5, '总市值排名权重，比例权重为其余部分', 0., 1., 0.05),
    'diff_pool': (800, '每日独立小市值观察池', 1, 5000, 50),
    'diff_days': (5, '扩散涨幅交易日区间', 1, 19, 1),
    'diff_fast': (6, '扩散快线跨度', 2, 60, 1),
    'rs_weight': (0.2, '5日相对强弱分位权重，剩余权重按原双排名分配', 0., 1., 0.05),
    'panic_ratio': (0.20, '上涨比例低于此值直接防御', 0., 0.35, 0.05),
    'repair_ratio': (0.40, '扩散修复最低上涨比例', 0.35, 0.50, 0.05),
    'strong_width': (0.50, '强势最低20日均线宽度', 0.40, 0.90, 0.05),
    'stop_freeze_count': (2, '当日触发成本止损的不同股票数达到此值暂停买入', 1, 4, 1),
    'diff_slow': (28, '扩散慢线跨度', 3, 120, 1),
    'rebalance_day': (5, '调仓星期（周一=1）', 1, 5, 1),
    'rebalance_weeks': (2, '调仓间隔（沿用原 ordinal 周锚点）', 1, 12, 1),
    'stock_num': (4, '目标股票持仓数', 1, 50, 1),
    'init_stock_count': (800, '按总市值升序截取股票数', 1, 6000, 5),
    'min_listing_days': (365, '上市至少自然日数', 0, 3650, 5),
    'limit_days_window': (452, '历史涨停回看交易日', 1, 1000, 5),
    'limit_top_fraction': (0.17, '保留有涨停记录股票的比例', 0.01, 1, 0.01),
    'reconstruct_industry': (True, '本地分析限定：允许依据后期申万资料回溯归属（非当时可见）'),
    'unknown_industry_cap': (1, '未知行业股票组合上限（含在途买单，0为跳过）', 0, 4, 1),
    'industry_cap': (8, '最终候选行业数上限，每行业一股', 1, 100, 1),
    'enable_empty_months': (True, '启用日历防御窗口'),
    'empty_months': ([[1,15,1,31],[4,15,4,30]], '防御窗口：[起月,起日,止月,止日]，沿用原日期比较'),
    'defensive_assets': (['511880.XSHG'], '防御资产列表；首个有资金时买入，空列表仅持币'),
    'run_stoploss': (True, '启用个股止损与阶梯止盈'),
    'stoploss_limit': (0.94, '止损成本倍率（0.94 即低于成本 6%）', 0.01, 1, 0.01),
    'cooldown_days': (5, '止损后禁买自然日数', 0, 90, 1),
    'turnover_days': (20, '历史平均换手率回看交易日', 1, 250, 2),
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
    'weekly_adjustment': 'mark_due',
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

    g.gaps = []
    g.probe_used = False
    g.probe_code = None
    g.probe_age = 0
    g.probe_exiting = False
    g.buy_slots = 0
    g.stopped_today = set()
    g.relative5 = {}
    g.unknown_candidates = set()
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

    run_daily(prepare_trading_day, '9:05')
    # 沿用宿主节假日调度，仅打标；09:55 统一生成至多一份主计划。
    run_weekly(mark_due, g.rebalance_day, '9:45')
    run_daily(dispatch, '9:55')
    run_daily(retry_after_fund_exit, '10:05')
    run_daily(check_cost_based_exits, time='9:56')
    run_daily(run_afternoon_exit_and_refill, time='14:20')
    run_daily(run_afternoon_exit_and_refill, time='14:55')
    run_daily(enter_defensive_allocation, '14:50')
    run_daily(cancel_open_orders_and_trim_positions, '10:12')

    log.info("策略初始化完成")
    log.info(f"调仓日: 星期{g.rebalance_day}，每{g.rebalance_weeks}周调仓一次")
    log.info(f"小市值扩散择时: {g.diff_days}日 EMA{g.diff_fast}/{g.diff_slow}")
    if g.enable_empty_months:
        log.info(f"空仓月份: {g.empty_months}")


def is_rebalance_week(context):
    week_index = context.current_dt.date().toordinal() // 7
    return week_index % g.rebalance_weeks == 0


# ======================================================================
# 03 盘前准备、小市值扩散择时与日历防御
# ======================================================================

def audit(context, **fields):
    write = globals().get('local_market_audit')
    if write:
        write(dict(time=str(context.current_dt), **fields))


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
    history_reader = globals()['local_market_history']
    warmup = max(140, 5 * g.diff_slow)
    fields = {'diff_ok': None}
    for day, pool, ratios in history_reader(context.previous_date, warmup, g.min_listing_days, g.diff_pool):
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
    if fields.get('asof') != str(pd.Timestamp(context.previous_date).date()):
        return {'diff_ok': None}
    # 复用 T-1 的收盘/昨收截面；不使用当日收盘，也不额外请求历史行情。
    if fields['diff_ok'] is not None and fields['width20'] is not None:
        ret3 = ratios[-3:].prod(axis=0) - 1.
        g.pool3 = float(ret3.mean())
        g.returns3 = {code.replace('.SH', '.XSHG').replace('.SZ', '.XSHE'): float(r)
                      for code, r in zip(pool, ret3)}
        gains = ratios[-5:].prod(axis=0) - 1.
        avg = float(gains.mean())
        fields['pool_return5'] = avg
        if g.aux_enabled:
            path = ratios[-10:].cumprod(axis=0)
            trend = path[-1] / path.mean(axis=0) - 1
            g.aux_trend = dict(zip(g.returns3, trend))
        g.relative5 = {code.replace('.SH', '.XSHG').replace('.SZ', '.XSHE'): float(ret - avg)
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
    today = context.current_dt.date()
    if g.signal_day == today:
        return
    g.profit_exits = set()
    g.pending_fund = False
    g.reason_to_sell = ''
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
    today_str = context.current_dt.strftime('%Y-%m-%d')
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
# 04 选股：最小总市值、涨停基因、起点比值排序、行业去重
# ======================================================================

def sw_level2_industry_names(info):
    # Native JoinQuant returns one L2; the local approximate reader can return several.
    options = info.get('sw_l2_options', [info.get('sw_l2', {})])
    return tuple(dict.fromkeys(item['industry_name'] for item in options if item.get('industry_name')))


def collect_tradable_universe(context):
    """缓存只覆盖静态资格；即便命中缓存，仍按原顺序刷新宿主的报价快照。"""
    yesterday = context.previous_date
    # Reuse only the daily, quote-independent membership. Keep today's ST,
    # liquidity and cooldown checks at the actual callback time.
    day_key = (context.current_dt.date(), yesterday, g.min_listing_days)
    listed = globals().get('local_candidate_universe', get_all_securities)('stock', yesterday)  # primes this callback's quote snapshot
    if getattr(g, '_candidate_day_key', None) != day_key:
        g._daily_candidates = filter_excluded_board_prefixes(filter_by_listing_age(context, listed.index.tolist()))
        g._candidate_day_key = day_key
    current_data = get_current_data()
    initial_list = filter_tradable_stock(g._daily_candidates, current_data)
    return filter_stoploss_cooldown(context, initial_list), current_data


def select_smallest_market_caps(initial_list):
    """按估值接口返回的总市值顺序截取，保留原有并列顺序。"""
    fields = (valuation.code, valuation.market_cap)
    q = query(*fields).filter(valuation.code.in_(initial_list)) \
        .order_by(valuation.market_cap.asc())
    df = get_fundamentals(q)
    df = df.iloc[:g.init_stock_count]
    g.caps = dict(zip(df.code, df.market_cap))
    return df.code.tolist()


def select_stock_candidates(context):
    return rank_candidates(context, observe_only=False)


def rank_candidates(context, observe_only):
    """按 ES13 双排名筛选；返回有序候选，不分配现金、不提交订单。"""
    if g.no_trading_today_signal and not observe_only:
        return []

    initial_list, current_data = collect_tradable_universe(context)
    # 先按市值截取，再剔除封涨跌停的未持仓股，不回头补足市值名额。
    initial_list = select_smallest_market_caps(initial_list)
    initial_list = filter_unheld_at_price_limits(context, initial_list, current_data)

    highlimit_list = screen_by_historical_limit_up_count(context, initial_list, g.limit_days_window, p=g.limit_top_fraction)
    startpoint_list = rank_by_price_to_startpoint(context, highlimit_list, g.limit_days_window)
    # 先截断，再去重；不从第五名起递补。保持决策追踪器的单参数接口。
    g.industry_asof = context.previous_date
    if observe_only:
        return startpoint_list[:4]
    selected_stocks = select_one_stock_per_industry(startpoint_list[:4])
    final_list = selected_stocks[:g.stock_num*2]
    log.info(f'今日选股结果（共{len(final_list)}只）: {final_list[:min(10, len(final_list))]}')
    return final_list


def screen_by_historical_limit_up_count(context, stock_list, days=2*250, p=0.17):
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

    ranking = dual_rank(stock_list, stock_price_bias, g.caps, g.mv_weight, g.relative5, g.rs_weight)
    if observe:
        for stock, rp, rm, score in ranking.itertuples(index=False, name=None):
            observe('startpoint', stock, rank_price=rp, rank_size=rm, score=score, relative5=g.relative5.get(stock), market_cap=float(g.caps[stock]))
    return ranking.code.tolist()


def dual_rank(codes, bias, caps, weight, relative=None, rs_weight=0.):
    # 两个分位必须来自相同有效样本；综合分相同则保留涨停筛选的先后次序。
    data = pd.DataFrame({'code': list(codes)})
    data['bias'] = data.code.map(bias).astype(float)
    data['mv'] = data.code.map(caps).astype(float)
    data = data.loc[np.isfinite(data.bias) & np.isfinite(data.mv) & (data.bias > 0) & (data.mv > 0)].copy()
    data['rp'] = data.bias.rank(pct=True, method='average')
    data['rm'] = data.mv.rank(pct=True, method='average')
    data['score'] = (1 - weight) * data.rp + weight * data.rm
    if relative and rs_weight:
        # 跑赢越多越优。池外股票缺值按中性分位，不硬过滤。
        rs = data.code.map(relative).astype(float)
        strength = (rs.rank(ascending=False, method='average') - 0.5) / max(1, rs.count())
        data['score'] = (1 - rs_weight) * data.score + rs_weight * strength.fillna(0.5)
    return data.sort_values('score', kind='stable')[['code', 'rp', 'rm', 'score']]


def select_one_stock_per_industry(stock_list):
    g.unknown_candidates = set()
    if not stock_list:
        return []
    industries = get_industry(security=stock_list, date=g.industry_asof) or {}
    selected_stocks = []
    used = set()
    for code in stock_list:
        if len(selected_stocks) >= g.industry_cap:
            break
        names = sw_level2_industry_names(industries.get(code) or {})
        if names:
            name = next((n for n in names if n not in used), None)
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
    return selected_stocks


def available_industry_targets(targets, reserved):
    # 调仓卖单未成交、昨日涨停保留股及未成交买单仍占用未知行业名额。
    if not g.unknown_candidates.intersection(targets).difference(reserved):
        return targets
    info = get_industry(security=sorted(reserved), date=g.industry_asof) if reserved else {}
    used = sum(not sw_level2_industry_names(info.get(code) or {}) for code in reserved)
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

def open_orders():
    orders = get_open_orders() or {}
    return list(orders.values() if hasattr(orders, 'values') else orders)


def occupied(context):
    held = {s for s, pos in context.portfolio.positions.items() if pos.total_amount > 0}
    return (held | {o.security for o in open_orders() if o.is_buy}) - set(g.defensive_assets)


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
    return (any(s in g.defensive_assets and pos.total_amount > 0 for s, pos in context.portfolio.positions.items())
            or any(o.security in g.defensive_assets for o in open_orders()))


def improving(gaps, positive):
    if len(gaps) != 3 or positive is None:
        return False
    a, b, c = gaps
    return a < b < c < 0 and c - a >= 0.03 - 1e-12 and positive >= 0.20


def leading(returns, pool):
    if len(returns) != 4 or not np.isfinite([*returns, pool]).all():
        return False
    avg = sum(returns) / 4
    return avg > 0 and avg - pool >= 0.015 - 1e-12 and sum(r > pool for r in returns) >= 3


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
          returns=returns, pool=g.pool3, passed=passed)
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
    history = local_aux_history(context.previous_date)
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
    rows = []
    for code in pool:
        if code not in g.returns3 or g.returns3[code] <= 0:
            continue
        symbol = code.replace('.XSHE', '.SZ').replace('.XSHG', '.SH')
        rows.append((code, g.returns3[code] - g.pool3, g.relative5[code] + spread,
                     volumes.get(symbol, np.nan), g.aux_trend[code]))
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
    day = context.current_dt.date()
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


def retry_after_fund_exit(context):
    if g.pending_fund and g.plan_day == context.current_dt.date() and g.allow:
        g.pending_fund = False
        ready = not fund_pending(context)
        audit(context, event='fund_recheck', ready=ready)
        if ready:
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
        remaining = max(0., cash - context.portfolio.total_value * 0.5)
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
                budget = min(context.portfolio.cash, context.portfolio.total_value * g.aux_weight)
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
    for position in list(context.portfolio.positions.values()):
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
    if g.plan_day != context.current_dt.date():
        return
    # ===== 空仓状态跳过 =====
    if g.no_trading_today_signal:
        return

    log.info("=== 10:12 撤单与持仓清理开始 ===")

    orders = open_orders()
    if orders:
        log.info(f"发现{len(orders)}个未成交订单，正在撤销...")
        for order in orders:
            if order.status == OrderStatus.open:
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
        current_data = get_current_data()
        for stock in available_industry_targets(target_list, reserved):
            if stock not in reserved and stock not in g.profit_exits and stock in current_data:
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
            if stock not in context.portfolio.positions or context.portfolio.positions[stock].total_amount == 0:
                if bought_num < buy_number:
                    current_price = current_data[stock].last_price
                    min_buy_value = current_price * 100
                    if value >= min_buy_value:
                        order = order_target_value(stock, value)
                        if order is None or 'reject' in str(order.status).lower():
                            log.warning(f'买入未受理 {stock}')
                            continue
                        log.info("已提交买入[%s] %.2f元" % (stock, value))
                        if stock not in g.not_buy_again:
                            g.not_buy_again.append(stock)
                        if g.probe_targets:
                            g.probe_used, g.probe_code = True, stock
                            g.probe_age, g.probe_exiting = 0, False
                            audit(context, event='probe_order', code=stock, budget=value, auxiliary=g.aux_today)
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
    if not can_buy():
        return

    if g.reason_to_sell in ('limitup', 'stoploss'):
        g.hold_list = []
        for position in list(context.portfolio.positions.values()):
            g.hold_list.append(position.security)

        real_count = len([s for s in g.hold_list if s not in g.defensive_assets])
        if real_count < g.buy_slots:
            target_list = select_stock_candidates(context)
            target_list = exclude_previously_held_for_refill(target_list)
            target_list = available_industry_targets(target_list, occupied(context))
            target_list = target_list[:min(g.buy_slots - real_count, len(target_list))]
            log.info('有余额可用%.2f元。目标列表: %s' % (context.portfolio.cash, target_list))

            if context.current_dt.time() < time(14, 30):
                buy_for_empty_slots(context, target_list)
            else:
                log.info('临近收盘，不再买入新股票')
        g.reason_to_sell = ''
    else:
        if context.portfolio.cash > context.portfolio.total_value * 0.05:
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
            for stock in list(context.portfolio.positions.keys()):
                if stock in g.defensive_assets:
                    continue
                position = context.portfolio.positions[stock]
                cost = position.avg_cost
                price = position.price
                if price < cost * g.stoploss_limit or (stock == g.probe_code and price <= cost * 0.95):
                    if stock == g.probe_code:
                        g.probe_exiting = True
                    order_target_value(stock, 0)
                    log.info(f"[止损] {stock}, 成本{cost:.2f}, 现价{price:.2f}, 亏损{(1-price/cost)*100:.1f}%")
                    g.stopped_today.add(stock)
                    audit(context, event='stop_trigger', code=stock, count=len(g.stopped_today),
                          frozen=len(g.stopped_today) >= g.stop_freeze_count)
                    g.reason_to_sell = 'stoploss'
                    g.stoploss_cooldown[stock] = context.current_dt.strftime('%Y-%m-%d')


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
    bars = get_price(code, end_date=context.previous_date, frequency='daily', count=n,
                     fields=fields, fq='pre', panel=True)
    if bars is None or len(bars) < n or not np.isfinite(bars[fields].to_numpy()).all():
        return None, None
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
    quotes = get_current_data()
    pending = {o.security for o in open_orders()}
    for code, pos in list(context.portfolio.positions.items()):
        if (code in g.defensive_assets or code in pending or code in g.profit_exits
                or pos.total_amount <= 0 or pos.closeable_amount < pos.total_amount or not pos.buy_time):
            continue
        quote = quotes[code]
        price = quote.last_price
        if quote.paused or not (0 < pos.avg_cost < price < quote.high_limit):
            continue
        # 仅在需要决策时读取本轮成交后的分钟高点，避免上轮高点和买入分钟污染。
        start = pos.buy_time + timedelta(minutes=1)
        if start > context.current_dt:
            continue
        bars = get_price(code, start_date=start, end_date=context.current_dt, frequency='1m',
                         fields=['high'], fq='pre', panel=True, fill_paused=False)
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
        order = order_target_value(code, 0)
        accepted = order is not None and 'reject' not in str(order.status).lower()
        if accepted:
            g.profit_exits.add(code)
        audit(context, event='profit_exit', code=code, shares=shares, cost=cost, price=price,
              peak=peak, ma5=ma5, atr=atr, rs3=relative, accepted=accepted)


def exit_prior_limit_up_if_unsealed(context):
    if g.allow is False:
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
    if g.allow is False:
        return
    exit_prior_limit_up_if_unsealed(context)
    check_turnover_exits(context)
    check_profit_exits(context)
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
    # 仅有效禁止信号触发；UNKNOWN 不因缺数卖出。
    if g.allow is False:
        # 保留原处理标志：标志表示已发起防御处理，不代表委托已全部成交。
        selling = {o.security for o in open_orders() if not o.is_buy}
        remaining = [s for s in context.portfolio.positions if s not in g.defensive_assets and s not in selling]
        if remaining:
            for stock in remaining:
                if stock in context.portfolio.positions and stock not in g.defensive_assets:
                    position = context.portfolio.positions[stock]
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
        selling = {o.security for o in open_orders() if not o.is_buy}
        for stock in g.defensive_assets:
            if stock not in selling and stock in context.portfolio.positions:
                position = context.portfolio.positions[stock]
                submit_full_exit(position)
                log.info("结束空仓，卖出防御性资产[%s]" % stock)
        g.no_trading_hold_signal = False

ES9_OVERRIDES = {
    'dynamic_profit': True,
    'profit_activation': 0.1,
    'profit_drawdown': 0.06,
    'profit_ma5': True,
    'profit_atr': False,
    'profit_atr_multiple': 2.0,
    'profit_relative': False,
    'aux_enabled': True,
    'aux_weight': 0.20,
    'aux_limit_fraction': 0.0,
    'repair_half_budget': False,
    'mv_weight': 0.5,
    'diff_pool': 800,
    'diff_days': 5,
    'diff_fast': 6,
    'rs_weight': 0.2,
    'panic_ratio': 0.20,
    'repair_ratio': 0.40,
    'strong_width': 0.50,
    'stop_freeze_count': 2,
    'diff_slow': 28,
    'rebalance_day': 5,
    'rebalance_weeks': 2,
    'stock_num': 4,
    'init_stock_count': 800,
    'min_listing_days': 365,
    'limit_days_window': 452,
    'limit_top_fraction': 0.17,
    'reconstruct_industry': True,
    'unknown_industry_cap': 1,
    'industry_cap': 8,
    'enable_empty_months': True,
    'empty_months': [[1, 15, 1, 31], [4, 15, 4, 30]],
    'defensive_assets': ['511880.XSHG'],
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
    'slippage_rate': 0.0002,
}
