"""通用训练适配注册：其他策略显式注册样本构建器，不能自动猜标签。"""
from importlib import import_module
ADAPTERS={'S000003':('quant.research.daily_ridge.dataset','build_samples')}
def adapter_for(strategy_id):
    if strategy_id not in ADAPTERS: raise ValueError('该策略尚未注册训练适配器')
    module,name=ADAPTERS[strategy_id]
    return getattr(import_module(module),name)
