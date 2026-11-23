"""Explain saved S5 states; never recompute a separate UI strategy."""
import pandas as pd


def diagnose_symbol(bundle, symbol, config):
    f = bundle['features']
    f = f[f.vt_symbol.eq(symbol) & f.datetime.between(bundle['start'], bundle['end'])].copy()
    rows = []
    def add(date, condition, actual, required, result='信息', path=''):
        rows.append(dict(date=date, condition=condition, actual=actual, required=required,
                         gap=None, result=result, path=path))
    for r in f.itertuples():
        add(r.datetime, '行情与指标有效', bool(r.data_valid and pd.notna(r.ma)), '有效OHLCV与完整均线', '满足' if r.data_valid and pd.notna(r.ma) else '无法计算')
        add(r.datetime, 'A：买入资格', bool(r.armed), '上穿后保持，未触发失效', '满足' if r.armed else '不满足', 'ma_window')
        add(r.datetime, '资格建立日期', str(r.armed_since), '不随买卖成交重置')
        add(r.datetime, '资格年龄', r.armed_age, f"上限 {config['arm_max_age']}；0无限期", path='arm_max_age')
        add(r.datetime, '连续跌破买入均线天数', r.below_ma_count, f"达到 {config['invalid_below_days']} 失效", path='invalid_below_days')
        add(r.datetime, '资格事件 / 失效原因', f'{r.state_event} / {r.invalid_reason}', f"深跌阈值 {config['invalid_break_pct']:.2%}", path='invalid_break_pct')
        for condition, actual, required, passed, path in (
            ('B：收盘突破前高', r.close, r.prior_high * (1 + config['breakout_buffer']), r.price_ok, 'breakout_buffer'),
            ('B：量比确认', r.volume_ratio, config['min_volume_ratio'], r.volume_ok, 'min_volume_ratio'),
            *((('B：价格高于均线', r.close, r.ma, r.price_above_ma, 'ma_window'),
               ('B：历史负斜率占比', r.negative_slope_ratio, config['max_negative_slope_ratio'], r.negative_slope_ratio_ok, 'max_negative_slope_ratio'),
               ('B：最新斜率（比例/日）', r.ma_slope, -config['latest_slope_tolerance'], r.latest_slope_ok, 'latest_slope_tolerance')) if 'trend_lookback_days' in config else
              (('B：均线向上', bool(r.trend_ok), '收盘>均线，均线高于此前值', r.trend_ok, 'ma_slope_days'),)),
            ('B：收盘强度', r.close_location, config['min_close_location'], r.strength_ok, 'min_close_location'),
            ('买卖冲突保护', r.close, f'收盘≥卖出均线 {r.sell_ma:.4f}，无退出信号', r.exit_guard_ok, 'sell_ma_window'),
            ('最终买入信号', bool(r.buy), 'A AND B AND 冲突保护；次日执行', r.buy, ''),
        ):
            ready = pd.notna(actual) and (not isinstance(required, (float, int)) or pd.notna(required))
            add(r.datetime, condition, actual, required, ('满足' if passed else '不满足') if ready else '无法计算', path)
        add(r.datetime, '退出：收盘下穿卖出均线', bool(r.sell), '持仓时次日尝试退出', '满足' if r.sell else '不满足', 'sell_ma_window')
    for audit in bundle['diagnostics']:
        if audit['vt_symbol'] == symbol:
            add(audit['datetime'], '买入执行' if audit['side'] == 'BUY' else '退出执行', audit['reason'],
                f"信号日期 {audit.get('signal_date', '—')}；下一市场交易日", '满足' if audit['reason'] == '成交' else '不满足')
    return pd.DataFrame(rows, columns=['date','condition','actual','required','gap','result','path']), f
