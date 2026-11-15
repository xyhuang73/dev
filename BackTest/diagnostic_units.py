"""Translate diagnostic quantities into editable parameter units for the UI only."""
import math
import pandas as pd


CAP_UNITS = {
    'portfolio.weight_max': ('position_cap', '单股资金比例（小数）'),
    'portfolio.risk_per_trade': ('trade_risk_cap', '单笔风险比例（小数）'),
    'portfolio.risk_total_max': ('total_risk_cap', '组合风险比例（小数）'),
    'portfolio.mean_amount_participation_max': ('liquidity_cap', '成交额参与比例（小数）'),
}


def display_diagnostic(row, config, audits, symbol):
    """Return display fields and an explanation, retaining raw diagnostics unchanged.

    Budget rows compare the configured fraction with the minimum fraction needed
    for one lot. Total risk includes risk already used by existing positions.
    """
    out = dict(row)
    path = row['path']
    note = ''
    if path in CAP_UNITS:
        key, out['condition'] = CAP_UNITS[path]
        audit = next((a for a in audits if a['vt_symbol'] == symbol
                      and pd.Timestamp(a['datetime']) == pd.Timestamp(row['date']) and key in a), {})
        p = config['portfolio']
        parameter = path.split('.')[-1]
        equity = audit.get('prior_equity')
        if equity is None:
            equity = audit.get('position_cap', float('nan')) / p['weight_max'] if p['weight_max'] > 0 else float('nan')
        risk = audit.get('risk_pct', config.get('risk', {}).get('stop_loss_pct', float('nan')))
        need = row['required']
        ratio = float('nan')
        if key == 'liquidity_cap':
            mean = audit.get('signal_mean_amount')
            if mean is None:
                mean = row['actual'] / p[parameter] if p[parameter] > 0 else float('nan')
            if mean > 0:ratio = need / mean
        elif equity > 0:
            if key == 'position_cap':ratio = need / equity
            elif key == 'trade_risk_cap':ratio = need * risk / equity
            else:
                used = audit.get('used_risk')
                if used is None:
                    # A clipped zero capacity cannot recover the used-risk amount.
                    used = max(0, equity*p[parameter]-row['actual']*risk) if row['actual'] > 0 else float('nan')
                ratio = (used + need*risk) / equity
        note = (f"原金额口径：允许 {row['actual']} 元；一手要求 {need} 元；缺口 {row['gap']} 元。\n"
                '实际值为回测时配置比例；要求为买入一手所需的最低比例，0.01 表示 1%。'
                '组合风险要求包含已有持仓占用；风险比例按止损距离折算。')
        out.update(actual=p[parameter], required=ratio, gap=max(0, ratio-p[parameter]) if math.isfinite(ratio) else float('nan'))
        if not math.isfinite(ratio):
            out['result']='无法计算'
            note+='\n缺少有效换算基数，请重新运行单股验证。'
    elif path in ('risk.stop_loss_pct', 'risk.trailing_drawdown_pct'):
        threshold = config['risk'][path.split('.')[-1]]
        base = row['required'] / (1-threshold)
        drawdown = 1-row['actual']/base if base > 0 else float('nan')
        note=f"原价格口径：收盘 {row['actual']} 元；触发价 {row['required']} 元。0.01 表示 1%。"
        out.update(condition='固定止损跌幅（小数）' if path.endswith('stop_loss_pct') else '移动止损回撤（小数）',
                   actual=drawdown, required=threshold, gap=max(0, threshold-drawdown) if math.isfinite(drawdown) else float('nan'))
    elif path == 'decision.buy_uncertainty_weight':
        note=f"分歧扣分（收益率小数）={row['actual']}；参数控制的是乘数。"
        out.update(condition='买入分歧惩罚倍数（倍）', actual=config['decision']['buy_uncertainty_weight'])
    elif row['condition'] == '有效预测':
        out['path']=''  # Prediction availability is not a training-day count.
    elif row['condition'] == '比例训练就绪检查':
        note=str(row['actual'])
        out.update(condition='训练数据比例（小数）', actual=config['model']['training_fraction'], required='就绪检查见提示')
    elif row['condition'] == '可用现金':
        out['condition']='可用现金（元）'
    elif row['condition'] == '含费及整手后允许股数':
        out['condition']='含费及整手后允许股数（股）'
    return out, note
