"""Read the selected strategy's module documentation without running its code."""
import ast
from pathlib import Path
import tokenize

from quant.strategy.registry import get_strategy_spec

STRATEGIES = Path(__file__).resolve().parents[1] / 'InnerStrategy' / 'strategies'


def rules_path(key, config):
    spec = get_strategy_spec(key)
    if spec is None:
        return None
    module = spec.module
    if key == 'ES000008':
        module = 'ES000008_小市值15天择时'
    elif key == 'S000003' and 'decision' not in config:
        if config.get('trained_model'):
            module = 'frozen_ridge_strategy'
        elif 'model' in config:
            module = 'unified_score_strategy'
        else:
            module = 'daily_accumulation_follow_strategy'
    return STRATEGIES / (module + '.py')


def rules_text(key, config):
    path = rules_path(key, config)
    if path is None:
        return f'{key} 未找到注册策略源码。'
    try:
        with tokenize.open(path) as source:
            text = ast.get_docstring(ast.parse(source.read(), filename=str(path)), clean=False)
    except (OSError, SyntaxError, UnicodeError) as exc:
        return f'无法读取 {path.name} 的交易规则，{exc}'
    return (text or '').strip() or f'{path.name} 尚未填写策略说明、买入条件和卖出条件。'
