"""Small deterministic S4 grid study with chronologically isolated final test."""
from dataclasses import replace
from pathlib import Path
from uuid import uuid4
import json
import pandas as pd
from quant.strategy.ma_breakout import MaBreakoutStrategy
from quant.engine.close_signal_backtest import replay
from BackTest.ma_breakout_backtest_runner import load_panel, save_run, ROOT, WARNING


def run_study(job, windows=(10,20,40,60), *, panel=None, output_root=None, progress=None, cancel_check=lambda:False):
    log = progress or (lambda text:None)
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
    def execute(strategy,features,segment,label):
        start,end = segments[segment]
        result = replay(features,start,end,job.initial_capital,strategy.params,cancel_check)
        trial_job = replace(job,start_date=str(pd.Timestamp(start).date()),end_date=str(pd.Timestamp(end).date()),strategy_params=strategy.params)
        path,_ = save_run(trial_job,strategy,features[features.datetime<=pd.Timestamp(end)],result,directory/label)
        return result['metrics'],path
    for w in windows:
        if cancel_check(): raise InterruptedError('寻优已停止')
        log(f'S4 寻优：N={w}，训练/验证区间')
        try:
            strategy = MaBreakoutStrategy({**job.effective_strategy_params(),'ma_window':w})
            features = strategy.prepare_features(panel)
            cache[w] = (strategy,features)
            train,_ = execute(strategy,features,'train',f'N{w}-train')
            val,_ = execute(strategy,features,'validation',f'N{w}-validation')
            stress = MaBreakoutStrategy({**strategy.params,'commission_rate':min(.01,strategy.params['commission_rate']*2),'minimum_commission':min(1000.,strategy.params['minimum_commission']*2),'slippage_bps':min(100.,strategy.params['slippage_bps']*2)})
            cost,_ = execute(stress,features,'validation',f'N{w}-double-cost')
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
        test_metrics,test_path = execute(*cache[w],'test',f'N{w}-final-test')
    summary = dict(study_id=directory.name,strategy_id='S000004',strategy_version='1.0.0',warning=WARNING,
                   split={k:[str(pd.Timestamp(v).date()) for v in bounds] for k,bounds in segments.items()},
                   windows=windows,selection_rule='validation return - drawdown; adjacent worst score; >=3 round trips, drawdown<=20%, positive validation and double-cost return',
                   selected=selected,test_metrics=test_metrics,test_report=test_path,failures=failures,
                   status='COMPLETED' if rows else 'FAILED',promotion='research_only',
                   note='每段空仓开始，预热只用于计算均线；最终测试不参与选参。未通过门槛时不强行推荐。')
    pd.DataFrame(rows).to_csv(directory/'leaderboard.csv',index=False)
    (directory/'study.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    return directory,summary
