"""Pure validation shared by analysis config adapters and the parameter editor."""
from quant.strategy.small_cap_event import ES10_PTR_KEY, SMALL_CAP_EVENT_KEYS
import math
from InnerStrategy.strategies.unified_score_strategy import validate_model

# Analysis strategies whose editor passes a flat registered schema to the runner.
FLAT_ANALYSIS_KEYS = frozenset({'S000004', 'S000005', 'S000006', 'S000007', 'ES000007', ES10_PTR_KEY}) | SMALL_CAP_EVENT_KEYS
EDITABLE_ANALYSIS_KEYS = FLAT_ANALYSIS_KEYS | {'S000003'}

def flatten(config,prefix=""):
    for key,value in config.items():
        path=f"{prefix}.{key}" if prefix else key
        if isinstance(value,dict): yield from flatten(value,path)
        else: yield path,value

def validate(c, strategy_key=None):
    if 'diff_pool' in c and 'rebalance_weeks' in c:
        from quant.strategy.registry import get_strategy_spec
        from quant.strategy.small_cap_event import DIFFUSION_JQ_KEYS, ES11_JQ_KEY, ES11_V4_KEY, ES13_V2_KEY, ES13_V3_KEY
        key = strategy_key if strategy_key in DIFFUSION_JQ_KEYS else (
            ES13_V3_KEY if 'dynamic_profit' in c else
            ES13_V2_KEY if 'aux_enabled' in c else
            ES11_V4_KEY if 'repair_half_budget' in c else ES11_JQ_KEY)
        get_strategy_spec(key).parameter_schema.validate(c)
        return
    if 'rebalance_weeks' in c:
        from InnerStrategy.strategies.ES000008_small_cap_timing import SmallCapTiming
        SmallCapTiming.parameter_schema.validate(c)
        return
    if 'trend_lookback_days' in c:
        from InnerStrategy.strategies.S000006_slope_filtered_breakout import SlopeFilteredBreakoutStrategy
        SlopeFilteredBreakoutStrategy(c)
        return
    if 'state_start' in c:
        from InnerStrategy.strategies.S000005_armed_breakout import ArmedBreakoutStrategy
        ArmedBreakoutStrategy(c)
        return
    if 'ma_window' in c:
        from InnerStrategy.strategies.S000004_ma_breakout import MaBreakoutStrategy
        MaBreakoutStrategy(c)
        return
    from quant.research.daily_ridge.coefficient_adjustments import validate_adjustments
    validate_adjustments(c.get('coefficient_adjustments',{}))
    for path,value in flatten(c):
        if isinstance(value,(float,int)) and not isinstance(value,bool) and not math.isfinite(value):
            raise ValueError(f'{path} 必须为有限数')
    if 'model' in c:
        from InnerStrategy.strategies.unified_score_strategy import MODEL_DEFAULTS
        validate_model({**MODEL_DEFAULTS,**c['model']})
        if 'training_fraction' in c['model']:
            from quant.research.daily_ridge.training_selection import validate_fraction
            validate_fraction(c['model']['training_fraction'])
        if 'decision' in c:
            if any(v<0 for v in c['decision'].values()): raise ValueError('决策参数须非负')
            r=c['risk']
            if not 0<r['stop_loss_pct']<1 or not 0<r['trailing_drawdown_pct']<1: raise ValueError('止损比例须在0到1之间')
            if any(type(r[k]) is not int or r[k]<1 for k in ('max_hold_days','max_missing_prediction_days')): raise ValueError('风控天数须为正整数')
            if c['model']['regularization']<=0 or c['model']['atr_window']<2: raise ValueError('正则强度或ATR窗口不合法')
        p=c['portfolio']
        if not 0<p['weight_max']<=1 or not 0<p['risk_per_trade']<=p['risk_total_max']<=1 or p['max_positions']<1: raise ValueError('仓位或风险预算不合法')
        if c['features']['atr_window']<2 or c['features']['window']<4: raise ValueError('特征窗口过短')
        return
    for group,low,high in [('entry','breakout_atr_min','breakout_atr_max'),('entry','volume_ratio_min','volume_ratio_max'),('entry','risk_atr_min','risk_atr_max')]:
        if c[group][low]>c[group][high]: raise ValueError(f'{low}不能大于{high}')
    f=c['features']; e=c['exit']; p=c['portfolio']
    if f['window']<4 or f['atr_window']<2 or f['up_down_days_min']<1 or 2*f['up_down_days_min']>f['window']: raise ValueError('窗口或最少样本数不合法')
    if abs(sum(f['weights'].values())-1)>1e-8 or min(f['weights'].values())<0: raise ValueError('权重必须非负且合计为1')
    if not 0<p['weight_max']<=1 or not 0<p['risk_per_trade']<=p['risk_total_max']<=1 or p['max_positions']<1: raise ValueError('仓位或风险预算不合法')
    if not 0<e['partial_exit_fraction']<1 or e['max_age']<=e['progress_check_day']: raise ValueError('持有期或减仓比例不合法')
    days=[x['through_day'] for x in e['schedule']]
    if days != sorted(set(days)) or days[-1]!=e['max_age']: raise ValueError('阶段截止日须递增且最后等于最大持有日')
    if any(x['tp1_r']>=x['tp2_r'] or x['atr_multiple']<=0 for x in e['schedule']): raise ValueError('阶段目标须TP1<TP2，ATR倍数须为正')

