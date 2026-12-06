"""ES000008: run the original cross-sectional callbacks, not a close-signal proxy."""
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
