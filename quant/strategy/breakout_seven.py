"""Frozen S6 parameter 196 (PS-S000006-894bbacf755f055c); no historical return inherited."""
from dataclasses import replace
from .parameters import ParameterSchema
from .slope_filtered_breakout import SCHEMA, SlopeFilteredBreakoutStrategy

WINNER = {'ma_window': 35, 'sell_ma_window': 15, 'max_positions': 1, 'commission_rate': 0.0003, 'minimum_commission': 5.0, 'slippage_bps': 5.0, 'state_start': 20100101, 'invalid_below_days': 1, 'invalid_break_pct': 0.011, 'arm_max_age': 30, 'breakout_window': 7, 'breakout_buffer': 0.02, 'volume_window': 20, 'min_volume_ratio': 2.1, 'ma_slope_days': 3, 'min_close_location': 1.0, 'trend_lookback_days': 30, 'max_negative_slope_ratio': 0.1, 'latest_slope_tolerance': 0.0779}

def schema(event):
    return ParameterSchema(tuple(replace(p, default=WINNER[p.name]) for p in SCHEMA.definitions
                                 if event or p.name != 'max_positions'), SCHEMA.constraints)

class SignalSeven(SlopeFilteredBreakoutStrategy):
    strategy_id = 'S000007'
    parameter_schema = schema(False)

    def __init__(self, params=None):
        self.params = self.parameter_schema.validate(params)

class EventSeven(SignalSeven):
    strategy_id = 'ES000007'
    parameter_schema = schema(True)
