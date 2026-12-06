"""GUI/CLI adapter for S4, reusing the project's market data gateway."""
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4
import hashlib
import json
import pandas as pd
from BackTest.models import BacktestResult
from BackTest.qixingaozhao_backtest_runner import _fetch_panel, _discover_available_codes
from InnerStrategy.strategies.S000004_ma_breakout import MaBreakoutStrategy
from quant.engine.close_signal_backtest import replay

ROOT = Path(__file__).resolve().parents[1]
WARNING = '探索回测：历史复权/ST/退市状态未核验；限沪深主板；5%开盘跳幅保守拒单并非历史涨跌停。未验证实盘可交易性。'


def load_panel(job, progress=None, max_window=250, history_start=None):
    warm = history_start or (pd.Timestamp(job.start_date)-pd.Timedelta(days=max_window*2+60)).strftime('%Y-%m-%d')
    selected=getattr(job,'single_stock_symbol',None)
    codes = [selected] if selected else _discover_available_codes(progress,job.market_data_source,warm,job.end_date)
    codes = sorted(c for c in codes if c.startswith(('000','001','002','003','600','601','603','605')) and c.endswith(('.SH','.SZ')) and c != '000300.SH')
    if not selected and job.universe_size > 0:
        codes = codes[:job.universe_size]
    if not codes:
        raise ValueError('所选行情源无沪深主板股票')
    panel = _fetch_panel(codes,warm,job.end_date,progress,job.market_data_source)
    panel = panel[panel.vt_symbol.isin(codes)].copy()
    panel['datetime'] = pd.to_datetime(panel.datetime)
    return panel


def save_run(job, strategy, features, result, directory):
    directory.mkdir(parents=True,exist_ok=False)
    signals = strategy.generate_signals(features[features.datetime.between(pd.Timestamp(job.start_date),pd.Timestamp(job.end_date))])
    config = dict(strategy_id=strategy.strategy_id,strategy_key=strategy.strategy_id,backtest_mode=job.backtest_mode,strategy_version=strategy.strategy_version,run_id=directory.name,
                  parameters=strategy.params,start_date=job.start_date,end_date=job.end_date,
                  initial_capital=job.initial_capital,market_data_source=job.market_data_source,
                  universe=sorted(features.vt_symbol.unique()),warning=WARNING,
                  dataset_sha256=hashlib.sha256(features.to_csv(index=False).encode()).hexdigest(),
                  execution='next_open; entry expires after one session; persistent exits; end holdings marked to close')
    config.update(result.get('run_metadata', {}))
    (directory/'config.json').write_text(json.dumps(config,ensure_ascii=False,indent=2),encoding='utf-8')
    (directory/'metrics.json').write_text(json.dumps(result['metrics'],ensure_ascii=False,indent=2),encoding='utf-8')
    features.to_csv(directory/'features.csv',index=False)
    for key in ('equity','trades','positions','diagnostics'):
        result[key].to_csv(directory/f'{key}.csv',index=False)
    pd.DataFrame([asdict(r) for r in signals.records]).to_csv(directory/'signals.csv',index=False)
    pd.DataFrame([asdict(r) for r in result['targets'].records]).to_csv(directory/'targets.csv',index=False)
    eq = result['equity'].copy()
    if 'nav' in eq:
        eq['daily_return'] = eq.nav.pct_change()
        eq.loc[eq.index[0],'daily_return'] = eq.nav.iloc[0]-1
    path = directory/'report.xlsx'
    with pd.ExcelWriter(path,engine='openpyxl') as writer:
        for key,sheet in [('trades','逐笔买卖明细'),('positions','持仓快照'),('diagnostics','入场执行诊断')]:
            result[key].to_excel(writer,sheet_name=sheet,index=False)
        eq.to_excel(writer,sheet_name='净值曲线' if 'nav' in eq else '独立撮合收益',index=False)
        pd.DataFrame({'vt_symbol':sorted(result['trades'].vt_symbol.unique())}).to_excel(writer,sheet_name='按ETF汇总统计',index=False)
        pd.DataFrame(list(result['metrics'].items()),columns=['key','value']).to_excel(writer,sheet_name='组合收益统计',index=False)
        pd.DataFrame([(k,json.dumps(v,ensure_ascii=False) if isinstance(v,(list,dict)) else v) for k,v in config.items()],columns=['key','value']).to_excel(writer,sheet_name='回测任务',index=False)
        if strategy.strategy_id in ('S000005', 'S000006'):
            features.loc[features.datetime.between(pd.Timestamp(job.start_date),pd.Timestamp(job.end_date)),
                         ['datetime','vt_symbol','armed','armed_since','armed_age','below_ma_count','state_event','invalid_reason','prior_high','volume_ratio','close_location','price_ok','volume_ok','trend_ok','strength_ok','exit_guard_ok','buy','sell']].to_excel(writer,sheet_name='资格与量价诊断',index=False)
        if strategy.strategy_id == 'S000006':
            features.loc[features.datetime.between(pd.Timestamp(job.start_date),pd.Timestamp(job.end_date)), ['datetime','vt_symbol','ma_slope','negative_slope_ratio','trend_history_ready','price_above_ma','negative_slope_ratio_ok','latest_slope_ok','trend_ok']].to_excel(writer,sheet_name='历史斜率诊断',index=False)
    return str(path),signals


def run_ma_breakout_backtest(job, *, progress=None):
    log = progress or (lambda text: None)
    try:
        strategy = MaBreakoutStrategy(job.effective_strategy_params())
        log('S4：读取行情并计算均线交叉；无需模型训练。')
        panel = load_panel(job,progress)
        features = strategy.prepare_features(panel)
        result = replay(features,job.start_date,job.end_date,job.initial_capital,strategy.params,getattr(job,'cancel_check',lambda:False))
        if hasattr(job,'validation_bundle'):
            positions=result['positions'].copy()
            # Target positions preserve exits waiting for the next executable open.
            pending={(pd.Timestamp(r.datetime),r.symbol) for r in result['targets'].records if r.reason=='pending_exit'}
            if not positions.empty:
                positions['pending_reason']=['均线下穿' if (pd.Timestamp(r.datetime),r.vt_symbol) in pending else '' for r in positions.itertuples()]
            job.validation_bundle.update(strategy_key='S000004',features=features,
                positions=positions,trades=result['trades'],equity=result['equity'],
                diagnostics=result['diagnostics'].to_dict('records'),
                start=pd.Timestamp(job.start_date),end=pd.Timestamp(job.end_date),
                codes=sorted(features.vt_symbol.unique()),initial_capital=job.initial_capital)
            if getattr(job,'single_stock_symbol',None):
                return BacktestResult(True,'S4 单股独立分析完成；保留当前持股上限与费用参数。')
        directory = ROOT/'reports'/'runs'/('S000004-'+uuid4().hex)
        path,signals = save_run(job,strategy,features,result,directory)
        metrics = result['metrics']
        message = f"S000004 均线突破 买入周期={strategy.params['ma_window']}，卖出周期={strategy.params['sell_ma_window']}\n{WARNING}\n收益 {metrics['simple_return_vs_initial_capital']:.2%}；最大回撤 {metrics['max_drawdown']:.2%}；成交 {metrics['trade_count']} 笔。"
        log(message)
        return BacktestResult(True,message,path,signals,result['targets'])
    except Exception as exc:
        return BacktestResult(False,f'S000004 回测失败：{exc}')
