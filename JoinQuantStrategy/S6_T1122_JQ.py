# coding: utf-8
"""S6_T1122 聚宽单文件版：整份粘贴到策略编辑器，选 Python3、每天。
日期与初始资金由回测页面设置。原 QMT 默认使用当前成分；本版固定首个回测日
之前一交易日的沪深300成分，不引入事后成分。日线前复权，平台负责撮合与扣费。
盘前只用上一交易日及以前的行情；开盘只用开盘价检查跳空/涨跌停并委托。
资格状态从 state_start 回放，突破、量比、均线、资格有效期与来源参数不变。

【策略说明】
先建立突破资格，再用量价条件确认入场。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 收盘上穿买入均线建立资格。连续跌破、深跌或超过有效期则取消资格。
2. 资格有效时，要求放量突破前高、均线向上且收盘位置达到阈值，持仓不加仓。
3. 收盘高于买入均线，历史负斜率占比不超过上限，最新斜率不低于负容忍度，历史不足不买。

【卖出条件】
1. 收盘下穿卖出均线发出退出信号。入场资格失效本身不触发卖出。
"""
from jqdata import *
import numpy as np
import pandas as pd

INDEX = '000300.XSHG'
PARAMS = {'arm_max_age': 30,
 'breakout_buffer': 0.02,
 'breakout_window': 7,
 'commission_rate': 0.0003,
 'invalid_below_days': 1,
 'invalid_break_pct': 0.011,
 'latest_slope_tolerance': 0.0779,
 'ma_slope_days': 3,
 'ma_window': 35,
 'max_negative_slope_ratio': 0.1,
 'max_positions': 1,
 'min_close_location': 1.0,
 'min_volume_ratio': 2.1,
 'minimum_commission': 5.0,
 'sell_ma_window': 15,
 'slippage_bps': 5.0,
 'state_start': 20100101,
 'trend_lookback_days': 30,
 'volume_window': 20}

SOURCE_RUN = 'S000006-f040b22535d0457ebea81f6adfd61074'

class S6Core:
    def __init__(self, params):
        self.params = dict(params)

    def prepare_features(self, panel, cancel_check=lambda: False):
        p = panel.copy()
        p['datetime'] = pd.to_datetime(p.datetime)
        if p.duplicated(['datetime', 'vt_symbol']).any():
            raise ValueError('行情主键重复')
        cfg = self.params
        state_start = pd.to_datetime(str(cfg['state_start']), format='%Y%m%d')
        groups = []
        for _, g in p.groupby('vt_symbol', sort=True):
            if cancel_check():
                raise InterruptedError('回测已停止')
            g = g.sort_values('datetime').copy()
            ohlcv = g[['open', 'high', 'low', 'close', 'volume']].apply(pd.to_numeric, errors='coerce')
            valid = (np.isfinite(ohlcv).all(axis=1) & (ohlcv[['open','high','low','close']] > 0).all(axis=1)
                     & (ohlcv.volume > 0) & (ohlcv.high >= ohlcv[['open','close','low']].max(axis=1))
                     & (ohlcv.low <= ohlcv[['open','close']].min(axis=1)))
            g['data_valid'] = valid
            # Invalid sessions never generate signals; rolling windows require full valid history.
            c = ohlcv.close.where(valid)
            g['ma'] = c.rolling(cfg['ma_window']).mean()
            g['sell_ma'] = c.rolling(cfg['sell_ma_window']).mean()
            g['cross_up'] = (c > g.ma) & (c.shift() <= g.ma.shift())
            g['sell'] = (c < g.sell_ma) & (c.shift() >= g.sell_ma.shift())
            g['prior_high'] = ohlcv.high.where(valid).shift().rolling(cfg['breakout_window']).max()
            g['prior_volume'] = ohlcv.volume.where(valid).shift().rolling(cfg['volume_window']).mean()
            g['volume_ratio'] = ohlcv.volume / g.prior_volume.where(g.prior_volume > 0)
            g['close_location'] = (c - ohlcv.low) / (ohlcv.high - ohlcv.low).where(ohlcv.high > ohlcv.low)
            g['price_ok'] = c > g.prior_high * (1 + cfg['breakout_buffer'])
            g['volume_ok'] = g.volume_ratio >= cfg['min_volume_ratio']
            k = cfg['ma_slope_days']
            slope = (g.ma / g.ma.shift(k) - 1) / k
            slope = slope.replace([np.inf, -np.inf], np.nan)
            negative = slope.lt(0).astype(float).where(slope.notna())
            n = cfg['trend_lookback_days']
            ratio = negative.shift(1).rolling(n, min_periods=n).mean()
            g['ma_slope'] = slope
            g['negative_slope_ratio'] = ratio
            g['trend_history_ready'] = slope.notna() & ratio.notna()
            g['price_above_ma'] = c > g.ma
            g['negative_slope_ratio_ok'] = ratio <= cfg['max_negative_slope_ratio']
            g['latest_slope_ok'] = slope >= -cfg['latest_slope_tolerance']
            g['trend_ok'] = g.trend_history_ready & g.price_above_ma & g.negative_slope_ratio_ok & g.latest_slope_ok
            g['strength_ok'] = g.close_location >= cfg['min_close_location']
            g['exit_guard_ok'] = (c >= g.sell_ma) & ~g.sell
            armed, since, age, below = False, pd.NaT, 0, 0
            states = []
            for row_number, r in enumerate(g.itertuples()):
                if row_number % 1024 == 0 and cancel_check():
                    raise InterruptedError('回测已停止')
                event, reason = 'inactive', ''
                if r.datetime < state_start:
                    event = 'warmup'
                elif not r.data_valid or pd.isna(r.ma):
                    event = 'data_unavailable'
                else:
                    below = below + 1 if r.close < r.ma else 0
                    if armed:
                        age += 1
                    if below >= cfg['invalid_below_days']:
                        reason = 'consecutive_below_ma'
                    elif r.close < r.ma * (1 - cfg['invalid_break_pct']):
                        reason = 'deep_break_below_ma'
                    elif armed and cfg['arm_max_age'] and age >= cfg['arm_max_age']:
                        reason = 'age_expired'
                    if reason:
                        event = 'invalidated' if armed else 'inactive'
                        armed, since, age = False, pd.NaT, 0
                    elif r.cross_up and not armed:
                        armed, since, age, below = True, r.datetime, 0, 0
                        event = 'armed'
                    else:
                        event = 'retained' if armed else 'inactive'
                states.append((armed, since, age, below, event, reason))
            for i, name in enumerate(('armed','armed_since','armed_age','below_ma_count','state_event','invalid_reason')):
                g[name] = [s[i] for s in states]
            g['entry_ready'] = g.data_valid & g.armed & g[['price_ok','volume_ok','trend_ok','strength_ok','exit_guard_ok']].all(axis=1)
            g['buy'] = g.entry_ready
            g['entry_reason'] = np.where(g.buy, 'armed_volume_price_breakout', '')
            groups.append(g)
        if not groups:
            raise ValueError('没有股票行情')
        return pd.concat(groups, ignore_index=True)

FIELDS = ['open', 'high', 'low', 'close', 'volume', 'paused']


def initialize(context):
    set_benchmark(INDEX)
    set_option('use_real_price', True)
    set_option('avoid_future_data', True)
    set_slippage(PriceRelatedSlippage(2 * PARAMS['slippage_bps'] / 10000.0))
    g.pool = []
    g.pending_exits = []
    g.buys = []
    g.marks = {}
    g.last_open = None
    g.prepared_for = None
    g.tax = None
    run_daily(prepare, time='before_open', reference_security=INDEX)
    run_daily(execute_open, time='open', reference_security=INDEX)
    run_daily(report, time='after_close', reference_security=INDEX)


def held(context):
    return {s: p for s, p in context.portfolio.positions.items() if p.total_amount > 0}


def replay(code, previous):
    # 同原脚本：预热日线 + 从 state_start 开始的完整资格状态。停牌不造 K 线。
    lookback = max(PARAMS['ma_window'] + PARAMS['ma_slope_days'] + PARAMS['trend_lookback_days'],
                   PARAMS['sell_ma_window'], PARAMS['breakout_window'], PARAMS['volume_window'])
    start = pd.Timestamp(str(PARAMS['state_start'])) - pd.Timedelta(days=2 * lookback + 60)
    if start.date() > previous:
        return None
    frame = get_price(code, start_date=start.date(), end_date=previous, frequency='daily',
                      fields=FIELDS, skip_paused=True, fq='pre')
    if frame is None or frame.empty:
        return None
    frame = frame.loc[frame.paused == 0].copy()
    frame['datetime'] = pd.to_datetime(frame.index)
    if frame.empty or frame.datetime.iloc[-1].date() != previous:
        return None
    frame['vt_symbol'] = code
    return S6Core(PARAMS).prepare_features(frame).iloc[-1]


def may_buy(bars):
    # 只用原策略的必要条件缩小完整回放范围。停牌导致短窗不足时放行，不误筛。
    r = bars.iloc[-1]
    if not (r.high > r.low and (r.close - r.low) / (r.high - r.low) >= PARAMS['min_close_location']):
        return False
    w = PARAMS['breakout_window']
    if len(bars) > w and r.close <= bars.high.iloc[-w-1:-1].max() * (1 + PARAMS['breakout_buffer']):
        return False
    v = PARAMS['volume_window']
    return (len(bars) <= v or r.volume >= bars.volume.iloc[-v-1:-1].mean() * PARAMS['min_volume_ratio'] * (1 - 1e-12))


def prepare(context):
    previous = context.previous_date
    today = context.current_dt.date()
    tax = 0.0005 if today.isoformat() >= '2023-08-28' else 0.001
    if tax != g.tax:
        set_order_cost(OrderCost(open_tax=0, close_tax=tax, open_commission=PARAMS['commission_rate'],
                                 close_commission=PARAMS['commission_rate'], min_commission=PARAMS['minimum_commission']), type='stock')
        g.tax = tax
    if not g.pool:
        g.pool = sorted(set(get_index_stocks(INDEX, date=previous) or []))
        if not g.pool:
            raise ValueError('沪深300历史成分为空：%s' % previous)
        log.info('S6 固定股票池：%s，%d只；来源 %s' % (previous, len(g.pool), SOURCE_RUN))
    positions = held(context)
    exits = set(g.pending_exits).intersection(positions)
    buys, marks = [], {}
    universe = sorted(set(g.pool).union(positions))
    count = 1 + max(PARAMS['volume_window'], PARAMS['breakout_window'])
    for i in range(0, len(universe), 50):
        batch = universe[i:i+50]
        raw = get_price(batch, end_date=previous, count=count, frequency='daily', fields=FIELDS,
                        skip_paused=False, fq='pre', panel=False)
        if raw is None or raw.empty:
            raise ValueError('日线批次返回空数据：%s，首只 %s' % (previous, batch[0]))
        for code, bars in raw.sort_values('time').groupby('code'):
            last = bars.iloc[-1]
            if pd.Timestamp(last.time).date() != previous:
                continue
            # 停牌填充的收盘价仅供已触发的退出在复牌时做跳空检查，不生成新信号。
            if np.isfinite(last.close) and last.close > 0:
                marks[code] = float(last.close)
            bars = bars.loc[bars.paused == 0]
            if last.paused != 0 or bars.empty or (code not in positions and not may_buy(bars)):
                continue
            r = replay(code, previous)
            if r is not None:
                if r.sell and code in positions:
                    exits.add(code)
                if r.buy and not r.sell and code in g.pool:
                    buys.append(code)
    g.pending_exits, g.buys, g.marks = sorted(exits), sorted(buys), marks
    g.prepared_for = today
    log.info('S6 信号日=%s 有昨收=%d 买入候选=%s 待退出=%s' % (previous, len(marks), g.buys, g.pending_exits))


def opening_price(code, quote, sell, now):
    if quote.paused:
        return None
    # 日频不依赖 day_open。开盘回调仅查询当天的 open，不取尚未完成的 OHLCV。
    mark = g.marks.get(code, 0)
    bar = get_price(code, start_date=now.date(), end_date=now.date(), frequency='daily',
                    fields=['open'], skip_paused=False, fq=None)
    op = (bar.open.iloc[-1] if bar is not None and not bar.empty and
          pd.Timestamp(bar.index[-1]).date() == now.date() else None)
    if not (op is not None and np.isfinite(op) and op > 0 and mark > 0):
        log.warn('S6 缺开盘价或有效昨收，跳过 %s' % code)
        return None
    if sell and (op <= mark * 0.95 or op <= quote.low_limit):
        return None
    if not sell and (op >= mark * 1.05 or op >= quote.high_limit):
        return None
    return float(op)


def execute_open(context):
    today = context.current_dt.date()
    if g.prepared_for != today or g.last_open == today:
        return
    g.last_open = today
    quotes = get_current_data()
    if get_open_orders():
        return
    positions = held(context)
    for code in g.pending_exits:
        if code in positions and positions[code].closeable_amount > 0 and opening_price(code, quotes[code], True, context.current_dt):
            order(code, -int(positions[code].closeable_amount))
    # 未成交/部分成交仍占持仓名额，并在下个开盘重试退出。
    positions = held(context)
    g.pending_exits = sorted(set(g.pending_exits).intersection(positions))
    if get_open_orders():
        return
    slots = PARAMS['max_positions'] - len(positions)
    for code in g.buys:
        if slots <= 0:
            break
        if code in positions:
            continue
        op = opening_price(code, quotes[code], False, context.current_dt)
        if op is None:
            continue
        budget = min(context.portfolio.available_cash, context.portfolio.total_value / PARAMS['max_positions'])
        px = op * (1 + PARAMS['slippage_bps'] / 10000.0)
        qty = int(budget / px / 100) * 100
        while qty > 0 and qty * px + max(PARAMS['minimum_commission'], qty * px * PARAMS['commission_rate']) > budget:
            qty -= 100
        if qty > 0:
            o = order(code, qty)
            if o is not None and (o.filled > 0 or get_open_orders()):
                slots -= 1


def report(context):
    for t in get_trades().values():
        log.info('S6 成交：%s' % t)
