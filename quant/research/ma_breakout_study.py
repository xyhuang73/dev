"""Small deterministic S4 grid study with chronologically isolated final test."""
from dataclasses import replace
from pathlib import Path
from uuid import uuid4
import json
import pandas as pd
from InnerStrategy.strategies.S000004_ma_breakout import MaBreakoutStrategy
from BackTest.runner import run_backtest
from BackTest.jq_run_service import validate_job, ENGINE_ID
from BackTest.ma_breakout_backtest_runner import load_panel, ROOT


def run_study(job, windows=(10,20,40,60), *, panel=None, output_root=None, progress=None, cancel_check=lambda:False):
    log = progress or (lambda text:None)
    validate_job(job)
    if panel is not None:
        raise ValueError('正式账户研究必须从 LocalData-T 读取同源信号和成交行情，不接受外部面板。')
    windows = sorted(set(windows))
    if len(windows)<2:
        raise ValueError('至少需要两个候选周期')
    for w in windows:
        MaBreakoutStrategy({**job.effective_strategy_params(),'ma_window':w})
    panel = load_panel(job,progress) if panel is None else panel.copy()
    panel['datetime'] = pd.to_datetime(panel.datetime)
    dates = sorted(panel.loc[panel.datetime.between(pd.Timestamp(job.start_date),pd.Timestamp(job.end_date)), 'datetime'].unique())
    if len(dates)<60:
        raise ValueError('研究区间至少需要60个交易日；建议使用多年数据')
    a,b = int(len(dates)*.6),int(len(dates)*.8)
    segments = {'train':(dates[0],dates[a-1]),'validation':(dates[a],dates[b-1]),'test':(dates[b],dates[-1])}
    directory = Path(output_root or ROOT/'reports'/'studies')/('S000004-'+uuid4().hex)
    directory.mkdir(parents=True)
    rows, cache, failures = [],{},[]
    feature_cache = {}
    def execute(strategy,segment):
        start,end = segments[segment]
        trial_job = replace(job,start_date=str(pd.Timestamp(start).date()),end_date=str(pd.Timestamp(end).date()),strategy_params=strategy.params)
        trial_job.cancel_check = cancel_check
        trial_job.compact_report = True
        trial_job.feature_cache = feature_cache
        result = run_backtest(trial_job, progress=progress)
        if cancel_check(): raise InterruptedError('寻优已停止')
        if not result.ok: raise ValueError(result.message)
        return json.loads(Path(result.excel_path).read_text(encoding='utf8')),result.excel_path
    for w in windows:
        if cancel_check(): raise InterruptedError('寻优已停止')
        log(f'S4 寻优：N={w}，训练/验证区间')
        try:
            strategy = MaBreakoutStrategy({**job.effective_strategy_params(),'ma_window':w})
            cache[w] = strategy
            train,_ = execute(strategy,'train')
            val,_ = execute(strategy,'validation')
            stress = MaBreakoutStrategy({**strategy.params,'commission_rate':min(.01,strategy.params['commission_rate']*2),'minimum_commission':min(1000.,strategy.params['minimum_commission']*2),'slippage_bps':min(100.,strategy.params['slippage_bps']*2)})
            cost,_ = execute(stress,'validation')
            rows.append(dict(ma_window=w,train_return=train['simple_return_vs_initial_capital'],validation_return=val['simple_return_vs_initial_capital'],max_drawdown=val['max_drawdown'],round_trips=val['total_round_trips'],turnover=val['turnover'],double_cost_return=cost['simple_return_vs_initial_capital'],score=val['simple_return_vs_initial_capital']-val['max_drawdown']))
        except InterruptedError:
            raise
        except Exception as exc:
            failures.append(dict(ma_window=w,error=str(exc)))
    for i,row in enumerate(rows):
        neighborhood = rows[max(0,i-1):i+2]
        row['neighbor_score'] = min(r['score'] for r in neighborhood)
        row['eligible'] = row['round_trips']>=3 and row['max_drawdown']<=.2 and row['validation_return']>0 and row['double_cost_return']>0
    eligible = [r for r in rows if r['eligible']]
    selected = max(eligible,key=lambda r:(r['neighbor_score'],r['score'],-r['ma_window'])) if eligible else None
    test_metrics,test_path = None,None
    if selected:
        w = selected['ma_window']
        log(f'冻结 N={w}，仅此候选进入最终20%测试区间')
        test_metrics,test_path = execute(cache[w],'test')
    summary = dict(study_id=directory.name,strategy_id='S000004',strategy_version='1.0.0',engine_id=ENGINE_ID,warning='本地兼容引擎，非官方回测',
                   split={k:[str(pd.Timestamp(v).date()) for v in bounds] for k,bounds in segments.items()},
                   windows=windows,selection_rule='validation return - drawdown; adjacent worst score; >=3 round trips, drawdown<=20%, positive validation and double-cost return',
                   selected=selected,test_metrics=test_metrics,test_report=test_path,failures=failures,
                   status='COMPLETED' if rows else 'FAILED',promotion='research_only',
                   note='每段空仓开始，预热只用于计算均线；最终测试不参与选参。未通过门槛时不强行推荐。')
    pd.DataFrame(rows).to_csv(directory/'leaderboard.csv',index=False)
    (directory/'study.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    return directory,summary
