"""ES000008: run the original cross-sectional callbacks, not a close-signal proxy.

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
import ast
from datetime import date
from math import isfinite
from pathlib import Path
import re

from quant.strategy.parameters import ParameterDefinition, ParameterSchema

SOURCE = Path(__file__).with_name('ES000008_小市值15天择时.py')


def _constraints(p):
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


def _schema():
    # Read literal metadata without importing jqdata or executing the trading script.
    module = ast.parse(SOURCE.read_text(encoding='utf-8-sig'))
    fields = next(ast.literal_eval(n.value) for n in module.body if isinstance(n, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == 'ES8_FIELDS' for t in n.targets))
    definitions = []
    costs = {'commission_rate', 'minimum_commission', 'sell_tax', 'slippage_rate'}
    for name, (default, label, *bounds) in fields.items():
        definitions.append(ParameterDefinition(name, type(default).__name__, default, label, *bounds,
                                               searchable=bool(bounds) and name not in costs))
    return ParameterSchema(tuple(definitions), (_constraints,))


class SmallCapTiming:
    parameter_schema = _schema()

    @classmethod
    def frozen_script(cls, params):
        validated = cls.parameter_schema.validate(params)
        return (SOURCE.read_text(encoding='utf-8-sig') + f'\nES8_OVERRIDES = {validated!r}\n').encode('utf-8')
