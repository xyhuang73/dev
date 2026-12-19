"""S6: causal, persistent setup AND volume/price breakout. No account state.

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
import math
from dataclasses import replace

import numpy as np
import pandas as pd

from InnerStrategy.strategies.S000004_ma_breakout import SCHEMA as MA_SCHEMA
from quant.strategy.parameters import ParameterDefinition as P, ParameterSchema
from quant.engine.contracts import SignalFrame, SignalRecord, SignalDirection


def _validate(values):
    if any(not math.isfinite(v) for v in values.values()):
        return '所有参数必须为有限数'
    try:
        pd.to_datetime(str(values['state_start']), format='%Y%m%d')
    except ValueError:
        return 'state_start 必须为有效 YYYYMMDD 日期'


SCHEMA = ParameterSchema(tuple(
    replace(p, default=16 if p.name == 'ma_window' else 21,
            description='资格建立均线周期' if p.name == 'ma_window' else p.description)
    if p.name in ('ma_window', 'sell_ma_window') else p
    for p in MA_SCHEMA.definitions
) + (
    P('state_start', 'int', 20100101, minimum=19900101, maximum=21001231,
      description='资格回放固定起点 YYYYMMDD；须不晚于回测开始，历史不足明确记录'),
    P('invalid_below_days', 'int', 2, minimum=1, maximum=20, searchable=True, step=1, description='连续有效收盘低于均线几日取消资格'),
    P('invalid_break_pct', 'float', .02, minimum=.001, maximum=.3, searchable=True, step=.005, description='单日低于均线的失效幅度（0.02=2%）'),
    P('arm_max_age', 'int', 0, minimum=0, maximum=1000, step=5, description='资格有效交易日上限；0无限期，不由再次上穿刷新'),
    P('breakout_window', 'int', 20, minimum=2, maximum=250, searchable=True, step=5, description='突破此前N日最高价，不含当天'),
    P('breakout_buffer', 'float', .005, minimum=0, maximum=.2, searchable=True, step=.005, description='突破前高缓冲（0.005=0.5%）'),
    P('volume_window', 'int', 20, minimum=2, maximum=250, step=5, description='此前均量窗口，不含当天'),
    P('min_volume_ratio', 'float', 1.5, minimum=.1, maximum=20, searchable=True, step=.25, description='今日量/此前均量下限'),
    P('ma_slope_days', 'int', 3, minimum=1, maximum=60, step=1, description='均线上升对比交易日数'),
    P('min_close_location', 'float', .7, minimum=0, maximum=1, searchable=True, step=.1, description='(收盘-最低)/(最高-最低)下限'),
), (_validate,))



# Frozen S5 search winner (20 trials, seed 100, sample return 83.308%).
BASE_DEFAULTS = {'ma_window': 64, 'sell_ma_window': 121, 'max_positions': 1, 'commission_rate': 0.0003, 'minimum_commission': 5.0, 'slippage_bps': 5.0, 'state_start': 20100101, 'invalid_below_days': 4, 'invalid_break_pct': 0.121, 'arm_max_age': 30, 'breakout_window': 100, 'breakout_buffer': 0.005, 'volume_window': 20, 'min_volume_ratio': 1.5, 'ma_slope_days': 3, 'min_close_location': 0.3}
SCHEMA = ParameterSchema(tuple(replace(p, default=BASE_DEFAULTS.get(p.name, p.default),
    description='均线百分比斜率跨度（交易日）' if p.name == 'ma_slope_days' else p.description)
    for p in SCHEMA.definitions) + (
    P('trend_lookback_days', 'int', 10, minimum=1, maximum=250, searchable=True, step=5, description='信号日前负斜率统计窗口，不含信号日'),
    P('max_negative_slope_ratio', 'float', .3, minimum=0, maximum=1, searchable=True, step=.1, description='历史负斜率天数占比上限（0.3=30%）'),
    P('latest_slope_tolerance', 'float', .0005, minimum=0, maximum=.1, searchable=True, step=.0001, description='最新每日斜率负值容忍度（0.0005=0.05%/日）'),
), (_validate,))

class SlopeFilteredBreakoutStrategy:
    strategy_id = 'S000006'
    strategy_version = '1.0.0'

    def __init__(self, params=None):
        self.params = SCHEMA.validate(params)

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

    def generate_signals(self, features):
        return SignalFrame.from_records(
            SignalRecord(r.datetime, r.vt_symbol, None, direction, reason)
            for r in features.itertuples()
            for active, direction, reason in (
                (r.buy, SignalDirection.LONG, 'armed_volume_price_breakout'),
                (r.sell, SignalDirection.EXIT, 'close_cross_below_sma')) if active)
