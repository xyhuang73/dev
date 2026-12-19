"""Frozen S6 parameter 196 (PS-S000006-894bbacf755f055c); no historical return inherited.

【策略说明】
先建立突破资格，再用量价条件确认入场。每笔 100 股，不限资金及持仓数。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 收盘上穿买入均线建立资格。连续跌破、深跌或超过有效期则取消资格。
2. 资格有效时，要求放量突破前高、均线向上且收盘位置达到阈值，持仓不加仓。
3. 收盘高于买入均线，历史负斜率占比不超过上限，最新斜率不低于负容忍度，历史不足不买。

【卖出条件】
1. 收盘下穿卖出均线发出退出信号。入场资格失效本身不触发卖出。
"""
from dataclasses import replace
from quant.strategy.parameters import ParameterSchema
from InnerStrategy.strategies.S000006_slope_filtered_breakout import SCHEMA, SlopeFilteredBreakoutStrategy

WINNER = {'ma_window': 35, 'sell_ma_window': 15, 'max_positions': 1, 'commission_rate': 0.0003, 'minimum_commission': 5.0, 'slippage_bps': 5.0, 'state_start': 20100101, 'invalid_below_days': 1, 'invalid_break_pct': 0.011, 'arm_max_age': 30, 'breakout_window': 7, 'breakout_buffer': 0.02, 'volume_window': 20, 'min_volume_ratio': 2.1, 'ma_slope_days': 3, 'min_close_location': 1.0, 'trend_lookback_days': 30, 'max_negative_slope_ratio': 0.1, 'latest_slope_tolerance': 0.0779}

def schema(event):
    return ParameterSchema(tuple(replace(p, default=WINNER[p.name]) for p in SCHEMA.definitions
                                 if event or p.name != 'max_positions'), SCHEMA.constraints)

class SignalSeven(SlopeFilteredBreakoutStrategy):
    strategy_id = 'S000007'
    parameter_schema = schema(False)

    def __init__(self, params=None):
        self.params = self.parameter_schema.validate(params)

