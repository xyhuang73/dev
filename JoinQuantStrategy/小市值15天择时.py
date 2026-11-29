# 克隆自聚宽文章：https://www.joinquant.com/post/84055
# 标题：低位三连阳改进版发布以来收益27%年化1698%，回撤仅6%
# 作者：超然4817

# 克隆自聚宽文章：https://www.joinquant.com/post/81353
# 标题：小市值不盲买：涨停基因+行业分散+空仓防御
# 作者：huoshugx
# 修改：每2周调仓一次 + 20日均线过滤（20日线上正常交易；20日线下但5日线上反弹买入；均在下方空仓）

from jqdata import *
# No jqfactor functions are used.
import numpy as np
import pandas as pd
from datetime import time, datetime, timedelta
from collections import defaultdict

# 初始化函数 
def initialize(context):
    set_option('avoid_future_data', True)
    set_benchmark('399101.XSHE')
    set_option('use_real_price', True)
    set_slippage(PriceRelatedSlippage(0.0002), type="stock")
    set_order_cost(
        OrderCost(
            open_tax=0,
            close_tax=0.0005,
            open_commission=0.0001,
            close_commission=0.0001,
            close_today_commission=0,
            min_commission=1,
        ),
        type="stock",
    )
    log.set_level('order', 'error')
    log.set_level('system', 'error')
    log.set_level('strategy', 'debug')
    
    # ========== 可配置参数 ==========
    g.rebalance_day = 5          # 调仓日：1=周一 ... 5=周五
    g.stock_num = 4
    g.stoploss_limit = 0.94
    g.init_stock_count = 800
    g.limit_days_window = 450
    g.use_limit_history = False  # 快验：仅跳过450日涨停/起点筛选；正式对账设为True
    
    # 空仓月份参数
    g.enable_empty_months = True
    g.empty_months = [(1, 15, 1, 31), (4, 15, 4, 30)]
    
    # 防御性资产
    g.defensive_assets = ['511880.XSHG']
    
    # ===== 新增：均线过滤参数 =====
    g.use_ma_filter = True              # 是否启用均线过滤
    g.ma_long_period = 20               # 长均线周期
    g.ma_short_period = 5               # 短均线周期
    g.ma_benchmark = '399101.XSHE'      # 判断基准
    # 市场状态：normal(20日线上) / rebound(20日线下5日线上) / empty(均在下方)
    g.market_state = 'normal'
    # ==============================
    
    g.python_rebalance_day = g.rebalance_day - 1
    g.pass_april = g.enable_empty_months
    g.no_trading_buy = g.defensive_assets
    
    g.run_stoploss = True
    g.before_market_open_executed = False
    g.enhance_return_enabled = False
    
    g.hold_list = []
    g.yesterday_HL_list = []
    g.target_list = []
    g.not_buy_again = []
    
    g.stoploss_cooldown = {}
    
    g.top_sectors = []
    g.use_sector_filter = True
    
    g.up_price = 20
    g.reason_to_sell = ''
    g.stoploss_strategy = 1
    
    g.HV_control = False
    g.HV_duration = 120
    g.HV_ratio = 0.9
    
    g.no_trading_hold_signal = False
    g.no_trading_today_signal = False
    
    run_daily(prepare_stock_list, '9:05')
    run_weekly(weekly_adjustment, g.rebalance_day, '9:55')
    run_daily(sell_stocks, time='9:56')
    run_daily(trade_afternoon, time='14:20')
    run_daily(trade_afternoon, time='14:55')
    run_daily(close_account, '14:50')
    run_daily(execute_tail_orders, '10:12')
    
    log.info(f"策略初始化完成")
    log.info(f"调仓日: 星期{g.rebalance_day}，每2周调仓一次")
    log.info(f"均线过滤: {'启用' if g.use_ma_filter else '禁用'} (MA{g.ma_long_period}/MA{g.ma_short_period})")
    if g.enable_empty_months:
        log.info(f"空仓月份: {g.empty_months}")


def is_rebalance_week(context):
    week_index = context.current_dt.date().toordinal() // 7
    return week_index % 2 == 0


# ===== 新增：更新市场状态（基于昨日收盘价） =====
def update_market_state(context):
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


# ===== 新增：合并"空仓月份 + 均线空仓"判断 =====
def is_empty_period(context):
    if today_is_between(context):
        return True
    if g.use_ma_filter and g.market_state == 'empty':
        return True
    return False
# ========================================


def prepare_stock_list(context):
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
    update_market_state(context)
    g.no_trading_today_signal = is_empty_period(context)
    
    # 若不再空仓，尽早卖出防御性资产，释放现金
    if not g.no_trading_today_signal:
        close_no_trading_hold(context)
    # ============================================
    
    # 清理过期的止损冷却记录
    today_str = context.current_dt.strftime('%Y-%m-%d')
    expired_stocks = []
    for stock, stop_date in g.stoploss_cooldown.items():
        if (datetime.strptime(today_str, '%Y-%m-%d') - 
            datetime.strptime(stop_date, '%Y-%m-%d')).days > 5:
            expired_stocks.append(stock)
    for stock in expired_stocks:
        del g.stoploss_cooldown[stock]
    
    if context.current_dt.weekday() == g.python_rebalance_day and is_rebalance_week(context):
        update_sector_flow(context)


def sw_l2_names(info):
    # Native JoinQuant returns one L2; the local approximate reader can return several.
    options = info.get('sw_l2_options', [info.get('sw_l2', {})])
    return tuple(dict.fromkeys(item['industry_name'] for item in options if item.get('industry_name')))


def update_sector_flow(context):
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
            .order_by(valuation.circulating_market_cap.asc()).limit(200)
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
                        for sector_name in sw_l2_names(ind_result[stock]):
                            sector_counts[sector_name] += 1
            except Exception:
                continue
        
        if sector_counts:
            top_sectors = sorted(sector_counts.items(), key=lambda x: x[1], reverse=True)[:4]
            g.top_sectors = [sector[0] for sector in top_sectors]
            log.info(f"当前小市值股票集中的前3行业: {g.top_sectors}")
        else:
            g.top_sectors = []
    except Exception as e:
        log.error(f"更新行业信息失败: {str(e)}")
        g.top_sectors = []


def get_stock_list(context):
    # 空仓状态返回空列表
    if g.no_trading_today_signal:
        return []
    
    final_list = []
    yesterday = context.previous_date
    initial_list = get_all_securities("stock", yesterday).index.tolist()

    initial_list = filter_new_stock(context, initial_list)
    initial_list = filter_kcbj_stock(initial_list)
    initial_list = filter_st_stock(initial_list)
    initial_list = filter_paused_stock(initial_list)
    initial_list = filter_cooldown_stock(context, initial_list)
    
    q = query(valuation.code).filter(valuation.code.in_(initial_list)) \
        .order_by(valuation.market_cap.asc())
    df = get_fundamentals(q)
    initial_list = df['code'].tolist()[:g.init_stock_count]

    initial_list = filter_limitup_stock(context, initial_list)
    initial_list = filter_limitdown_stock(context, initial_list)
    
    if g.use_limit_history:
        highlimit_list = get_history_highlimit(context, initial_list, g.limit_days_window, p=0.15)
        startpoint_list = get_start_point(context, highlimit_list, g.limit_days_window)
    else:
        # 保留已完成的市值排序及当日可交易过滤；不跳过后面的行业分散。
        startpoint_list = list(initial_list)
        log.info('[快速验证] 仅跳过450日涨停历史筛选与起点排序，不代表原策略业绩')
    
    if g.use_sector_filter and g.top_sectors and len(g.top_sectors) > 0 and startpoint_list:
        stock_industry_map = {}
        current_date = context.current_dt.date()
        check_stocks = startpoint_list[:min(50, len(startpoint_list))]
        try:
            ind_result = get_industry(security=check_stocks, date=current_date)
            for stock in check_stocks:
                if stock in ind_result:
                    stock_industry_map[stock] = sw_l2_names(ind_result[stock])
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
            selected_from_hot = hot_industry_stocks[:min(3, len(hot_industry_stocks))]
            remaining_needed = g.stock_num*2 - len(selected_from_hot)
            combined_list = selected_from_hot + other_stocks[:remaining_needed]
        else:
            combined_list = startpoint_list
    else:
        combined_list = startpoint_list
    
    selected_stocks = get_stock_industry(combined_list)
    final_list = selected_stocks[:g.stock_num*2]
    log.info(f'今日选股结果（共{len(final_list)}只）: {final_list[:min(10, len(final_list))]}')
    return final_list


def weekly_adjustment(context):
    if not is_rebalance_week(context):
        log.info("本周非调仓周（每2周调仓），不进行调仓")
        return
    
    # ===== 综合空仓判断 =====
    if g.no_trading_today_signal:
        log.info("当前为空仓状态（空仓月份 或 20日线之下且跌破5日线），不进行调仓")
        return
    
    # 非空仓日：如果之前有防御性资产则先卖出（prepare_stock_list 中已处理，此处兜底）
    close_no_trading_hold(context)
    
    g.hold_list = []
    for position in list(context.portfolio.positions.values()):
        g.hold_list.append(position.security)
        
    g.not_buy_again = []
    g.target_list = get_stock_list(context)
    target_list = g.target_list[:g.stock_num*2]
    log.info("调仓目标列表: %s" % str(target_list))

    for stock in g.hold_list[:]:
        if (stock not in target_list) and (stock not in g.yesterday_HL_list):
            if stock in context.portfolio.positions and stock not in g.defensive_assets:
                log.info("调仓卖出[%s]" % (stock))
                close_position(context.portfolio.positions[stock])
        else:
            log.info("继续持有[%s]" % (stock))
    
    g.hold_list = []
    for position in list(context.portfolio.positions.values()):
        g.hold_list.append(position.security)
        
    buy_security(context, target_list)
    
    for position in list(context.portfolio.positions.values()):
        stock = position.security
        if stock not in g.not_buy_again:
            g.not_buy_again.append(stock)


def sell_stocks(context):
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

                if profit_ratio >= 1.0:
                    if profit_ratio >= 1.5:
                        sell_amount = int(position.total_amount * 0.5)
                        order_target(stock, position.total_amount - sell_amount)
                        log.info(f"[阶梯止盈] {stock} 盈利{profit_ratio*100:.1f}%，卖出50%持仓")
                    elif profit_ratio >= 2.0:
                        order_target_value(stock, 0)
                        log.info(f"[阶梯止盈] {stock} 盈利{profit_ratio*100:.1f}%，全部止盈")
                elif price < cost * g.stoploss_limit:
                    order_target_value(stock, 0)
                    log.info(f"[止损] {stock}, 成本{cost:.2f}, 现价{price:.2f}, 亏损{(1-price/cost)*100:.1f}%")
                    g.reason_to_sell = 'stoploss'
                    g.stoploss_cooldown[stock] = context.current_dt.strftime('%Y-%m-%d')


def execute_tail_orders(context):
    if context.current_dt.weekday() != g.python_rebalance_day or not is_rebalance_week(context):
        return
    # ===== 空仓状态跳过 =====
    if g.no_trading_today_signal:
        return
    
    log.info("=== 简化尾盘调仓开始 ===")
    
    open_orders = get_open_orders()
    if open_orders:
        log.info(f"发现{len(open_orders)}个未成交订单，正在撤销...")
        for order in open_orders:
            if order.status == OrderStatus.open:
                cancel_order(order)
    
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
    log.info("=== 简化尾盘调仓结束 ===")


def today_is_between(context):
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
        if start_date <= today <= end_date:
            return True
    return False


def get_history_highlimit(context, stock_list, days=2*250, p=0.15):
    df = get_price(
        stock_list, end_date=context.previous_date, frequency="daily",
        fields=["close", "high_limit"], count=days, panel=False,
    )
    df = df[df["close"] == df["high_limit"]]
    grouped_result = df.groupby('code').size().reset_index(name='count')
    grouped_result = grouped_result.sort_values(by=["count"], ascending=False)
    result_list = grouped_result["code"].tolist()[:int(len(grouped_result)*p)]
    log.info(f"涨停基因筛选（前{p*100:.0f}%）：{len(result_list)}只股票")
    return result_list


def get_start_point(context, stock_list, days=2*250):
    df = get_price(
        stock_list, end_date=context.previous_date, frequency="daily",
        fields=["open", "low", "close", "high_limit"], count=days, panel=False,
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
                    stock_start_point[code] = row['low']
                    break
    
    for code, start_point in stock_start_point.items():
        last_price = current_data[code].last_price
        bias = last_price / start_point
        stock_price_bias[code] = bias
    
    sorted_list = sorted(stock_price_bias.items(), key=lambda x: x[1], reverse=False)
    return [i[0] for i in sorted_list]


def get_stock_industry(stock_list):
    result = get_industry(security=stock_list)
    selected_stocks = []
    industry_list = []
    for stock_code, info in result.items():
        industry_name = next((n for n in sw_l2_names(info) if n not in industry_list), None)
        if industry_name is not None:
            industry_list.append(industry_name)
            selected_stocks.append(stock_code)
            if len(industry_list) >= 8:
                break
    return selected_stocks


def filter_paused_stock(stock_list):
    current_data = get_current_data()
    return [stock for stock in stock_list if not current_data[stock].paused]


def filter_st_stock(stock_list):
    current_data = get_current_data()
    return [stock for stock in stock_list
            if current_data[stock].last_price > 0 and not current_data[stock].is_st
            and 'ST' not in current_data[stock].name
            and '*' not in current_data[stock].name
            and '退' not in current_data[stock].name]


def filter_kcbj_stock(stock_list):
    filtered_list = []
    for stock in stock_list:
        if stock[0] not in ['4', '8'] and stock[:2] != '68':
            filtered_list.append(stock)
    return filtered_list


def filter_limitup_stock(context, stock_list):
    if len(stock_list) == 0:
        return stock_list
    last_prices = history(1, unit='1m', field='close', security_list=stock_list)
    current_data = get_current_data()
    filtered_list = []
    for stock in stock_list:
        if stock in context.portfolio.positions.keys():
            filtered_list.append(stock)
        elif stock in last_prices.columns and len(last_prices[stock]) > 0:
            if last_prices[stock].iloc[-1] < current_data[stock].high_limit:
                filtered_list.append(stock)
    return filtered_list


def filter_limitdown_stock(context, stock_list):
    if len(stock_list) == 0:
        return stock_list
    last_prices = history(1, unit='1m', field='close', security_list=stock_list)
    current_data = get_current_data()
    filtered_list = []
    for stock in stock_list:
        if stock in context.portfolio.positions.keys():
            filtered_list.append(stock)
        elif stock in last_prices.columns and len(last_prices[stock]) > 0:
            if last_prices[stock].iloc[-1] > current_data[stock].low_limit:
                filtered_list.append(stock)
    return filtered_list


def filter_new_stock(context, stock_list):
    yesterday = context.previous_date
    filtered_list = []
    for stock in stock_list:
        try:
            start_date = get_security_info(stock).start_date
            if yesterday - start_date >= timedelta(days=365):
                filtered_list.append(stock)
        except:
            continue
    return filtered_list


def filter_cooldown_stock(context, stock_list):
    today_str = context.current_dt.strftime('%Y-%m-%d')
    filtered_list = []
    for stock in stock_list:
        if stock in g.stoploss_cooldown:
            stop_date = g.stoploss_cooldown[stock]
            days_diff = (datetime.strptime(today_str, '%Y-%m-%d') - 
                        datetime.strptime(stop_date, '%Y-%m-%d')).days
            if days_diff <= 5:
                continue
        filtered_list.append(stock)
    return filtered_list


def filter_not_buy_again(stock_list):
    return [stock for stock in stock_list if stock not in g.not_buy_again]


def close_position(position):
    security = position.security
    order = order_target_value(security, 0)
    if order is not None:
        if order.status == OrderStatus.held and order.filled == order.amount:
            return True
    return False


def buy_security(context, target_list, cash=0, buy_number=0):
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


def check_limit_up(context):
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
                    close_position(context.portfolio.positions[stock])
                    g.reason_to_sell = 'limitup'
                    if stock in g.yesterday_HL_list:
                        g.yesterday_HL_list.remove(stock)
                else:
                    log.info("[%s]涨停，继续持有" % (stock))
            except Exception as e:
                log.warning("检查涨停状态失败[%s]: %s" % (stock, str(e)))


def check_remain_amount(context):
    if g.no_trading_today_signal:
        return
    
    if g.reason_to_sell in ('limitup', 'stoploss'):
        g.hold_list = []
        for position in list(context.portfolio.positions.values()):
            g.hold_list.append(position.security)
        
        real_count = len([s for s in g.hold_list if s not in g.defensive_assets])
        if real_count < g.stock_num:
            target_list = get_stock_list(context)
            target_list = filter_not_buy_again(target_list)
            target_list = target_list[:min(g.stock_num - real_count, len(target_list))]
            log.info('有余额可用%.2f元。目标列表: %s' % (context.portfolio.cash, target_list))
            
            if context.current_dt.time() < time(14, 30):
                buy_security(context, target_list)
            else:
                log.info('临近收盘，不再买入新股票')
        g.reason_to_sell = ''
    else:
        if context.portfolio.cash > context.portfolio.total_value * 0.05:
            log.info('有余额可用%.2f元，但非止损后资金，下周再交易' % context.portfolio.cash)
        g.reason_to_sell = ''


def trade_afternoon(context):
    if g.no_trading_today_signal:
        return
    check_limit_up(context)
    huanshou(context)
    check_remain_amount(context)


def huanshou(context):
    current_data = get_current_data()
    shrink, expand = 0.003, 0.1
    for stock in list(context.portfolio.positions.keys()):
        if stock in g.defensive_assets:
            continue
        if current_data[stock].paused == True:
            continue
        if current_data[stock].last_price >= current_data[stock].high_limit * 0.97:
            continue
        if context.portfolio.positions[stock].closeable_amount == 0:
            continue
        
        rt = huanshoulv(context, stock, False)
        avg = huanshoulv(context, stock, True)
        if avg == 0: 
            continue
        
        r_ratio = rt / avg
        action, icon = '', ''
        if avg < shrink:
            action, icon = '缩量', '❄️'
        elif rt > (expand * 0.8) and r_ratio > 1.8:
            action, icon = '放量', '🔥'
        
        if action:
            log.info(f"{action} {stock} {get_security_info(stock).display_name} "
                    f"换手率:{rt:.2%}→均:{avg:.2%} 倍率:{r_ratio:.1f}x {icon}")
            close_position(context.portfolio.positions[stock])
            g.reason_to_sell = 'limitup'


def huanshoulv(context, stock, is_avg=False):
    if is_avg:
        start_date = context.current_dt - timedelta(days=20)
        end_date = context.previous_date
        df_volume = get_price(stock, end_date=end_date, frequency='daily', 
                             fields=['volume'], count=20)
        df_cap = get_valuation(stock, end_date=end_date, 
                              fields=['circulating_cap'], count=1)
        circulating_cap = df_cap['circulating_cap'].iloc[0] if not df_cap.empty else 0
        if circulating_cap == 0:
            return 0.0
        df_volume['turnover_ratio'] = df_volume['volume'] / (circulating_cap * 10000)
        return df_volume['turnover_ratio'].mean()
    else:
        date_now = context.current_dt
        df_vol = get_price(stock, start_date=date_now.date(), end_date=date_now, 
                          frequency='1m', fields=['volume'], skip_paused=False, 
                          fq='pre', panel=True, fill_paused=False)
        volume = df_vol['volume'].sum()
        date_pre = context.previous_date
        df_circulating_cap = get_valuation(stock, end_date=date_pre, 
                                          fields=['circulating_cap'], count=1)
        circulating_cap = df_circulating_cap['circulating_cap'].iloc[0] if not df_circulating_cap.empty else 0
        if circulating_cap == 0:
            return 0.0
        turnover_ratio = volume / (circulating_cap * 10000)
        return turnover_ratio


def close_account(context):
    # ===== 综合空仓（空仓月份 + 均线空仓）触发清仓和买防御资产 =====
    if g.no_trading_today_signal:
        if len(g.hold_list) != 0 and g.no_trading_hold_signal == False:
            for stock in g.hold_list[:]:
                if stock in context.portfolio.positions and stock not in g.defensive_assets:
                    position = context.portfolio.positions[stock]
                    if close_position(position):
                        log.info("空仓状态卖出[%s]" % stock)
            if g.defensive_assets and len(g.defensive_assets) > 0:
                log.info("空仓期间买入防御性资产: %s" % g.defensive_assets)
                for stock in g.defensive_assets:
                    if context.portfolio.cash > 0:
                        order_target_value(stock, context.portfolio.cash)
                        break
            g.no_trading_hold_signal = True


def close_no_trading_hold(context):
    if g.no_trading_hold_signal == True:
        for stock in g.defensive_assets:
            if stock in context.portfolio.positions:
                position = context.portfolio.positions[stock]
                close_position(position)
                log.info("结束空仓，卖出防御性资产[%s]" % stock)
        g.no_trading_hold_signal = False