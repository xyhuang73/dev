"""S000004: causal close/SMA crossover signals, independent of execution.

【策略说明】
单均线突破，买卖均线周期可以分别设置。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 收盘价上穿买入均线，下一可成交开盘买入。

【卖出条件】
1. 收盘价下穿卖出均线，下一可成交开盘退出。
"""
import math
import pandas as pd
from quant.strategy.parameters import ParameterSchema, ParameterDefinition as P
from quant.engine.contracts import SignalFrame, SignalRecord, SignalDirection

class MaBreakoutSchema(ParameterSchema):
    def validate(self, values=None):
        supplied=dict(values or {})
        # Old saved configurations used one period for both entry and exit.
        supplied.setdefault('sell_ma_window',supplied.get('ma_window',20))
        return super().validate(supplied)


SCHEMA = MaBreakoutSchema((
    P('ma_window', 'int', 20, minimum=2, maximum=250, searchable=True, description='买入均线周期（交易日）；收盘上穿时买入'),
    P('sell_ma_window', 'int', 20, minimum=2, maximum=250, searchable=True, description='卖出均线周期（交易日）；收盘下穿时卖出'),
    P('max_positions', 'int', 5, minimum=1, maximum=100, description='最多持股数'),
    P('commission_rate', 'float', .0003, minimum=0, maximum=.01, description='交易佣金费率；0.0003 表示万分之三'),
    P('minimum_commission', 'float', 5., minimum=0, maximum=1000, description='每笔交易最低佣金（元）'),
    P('slippage_bps', 'float', 5., minimum=0, maximum=100, description='成交滑点（基点）；1 基点 = 0.01%'),
))


class MaBreakoutStrategy:
    strategy_id = 'S000004'
    strategy_version = '1.1.0'

    def __init__(self, params=None):
        self.params = SCHEMA.validate(params)
        if any(not math.isfinite(v) for v in self.params.values()):
            raise ValueError('参数必须为有限数值')

    def prepare_features(self, panel):
        p = panel.copy()
        p['datetime'] = pd.to_datetime(p.datetime)
        if p.duplicated(['datetime', 'vt_symbol']).any():
            raise ValueError('行情主键重复')
        out = []
        for _, g in p.groupby('vt_symbol', sort=True):
            g = g.sort_values('datetime').copy()
            c = pd.to_numeric(g.close, errors='raise').where(lambda x: x > 0)
            ma = c.rolling(self.params['ma_window']).mean()
            g['ma'] = ma
            sell_ma = c.rolling(self.params['sell_ma_window']).mean()
            g['sell_ma'] = sell_ma
            g['buy'] = (c > ma) & (c.shift() <= ma.shift())
            g['sell'] = (c < sell_ma) & (c.shift() >= sell_ma.shift())
            out.append(g)
        if not out:
            raise ValueError('没有股票行情')
        return pd.concat(out, ignore_index=True)

    def generate_signals(self, features):
        return SignalFrame.from_records(
            SignalRecord(r.datetime, r.vt_symbol, None,direction,reason)
            for r in features.itertuples()
            for active,direction,reason in ((r.buy,SignalDirection.LONG,'close_cross_above_sma'),
                                           (r.sell,SignalDirection.EXIT,'close_cross_below_sma'))
            if active)
