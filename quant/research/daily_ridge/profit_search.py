"""固定训练模型，在任务验证行情上按实际扣费组合利润选择交易参数。
仅使用任务已固化的raw快照，预测复用；选优期不是样本外，模型仍禁止在选优期实盘推理。
"""
from copy import deepcopy
from pathlib import Path
import json
import numpy as np
import pandas as pd
from .trainer import load_model,write_json
from .dataset import build_samples,FEATURES
from .ensemble import predict_ensemble

def optimize_profit(model_path, base=None, capital=10000., budget=20, seed=42, costs=None, cancel=lambda:False, progress=print):
    from InnerStrategy.strategies.unified_score_strategy import default_config
    from InnerStrategy.strategies.daily_accumulation_follow_strategy import DailyAccumulationFollowStrategy
    from InnerStrategy.strategies.S000003_objective_strategy import ObjectiveStrategy
    from BackTest.daily_accumulation_backtest_runner import simulate,DEFAULT_PARAMS
    from BackTest.parameter_search import random_search
    path=Path(model_path); directory=path.parent; model=load_model(path); config=model['config']; mc=config['model']
    if not model.get('ensemble'): raise ValueError('利润选优需要v3集成模型')
    base=deepcopy(base or default_config()); base['model']=deepcopy(mc); base.pop('trained_model',None)
    costs={**DEFAULT_PARAMS,**(costs or {})}
    manifest=json.loads((directory/'manifest.json').read_text(encoding='utf-8'))
    benchmark=pd.read_csv(directory/'raw_benchmark.csv',parse_dates=['datetime']).set_index('datetime').close.sort_index()
    parts=[]
    for symbol in manifest['symbols']:
        if cancel(): raise InterruptedError('利润选优已停止')
        raw=pd.read_csv(directory/('raw_'+symbol+'.csv'),parse_dates=['datetime']);parts.append(raw)
    panel=pd.concat(parts,ignore_index=True).sort_values(['vt_symbol','datetime'])
    panel['eligible']=True;panel['listing_days']=panel.groupby('vt_symbol').cumcount()+1
    f=DailyAccumulationFollowStrategy(base).prepare_features(panel,benchmark)
    samples=build_samples(panel,benchmark,mc['lookback'],mc['horizon'],mc['atr_window'])
    f=f.merge(samples[['datetime','vt_symbol',*FEATURES]],on=['datetime','vt_symbol'],validate='one_to_one')
    valid=np.isfinite(f[FEATURES]).all(axis=1)
    f['predicted_mean']=np.nan;f['model_std']=np.nan
    mu,std=predict_ensemble(model['ensemble'],f.loc[valid,FEATURES].to_numpy())
    f.loc[valid,'predicted_mean']=mu;f.loc[valid,'model_std']=std
    start=pd.Timestamp(config['validation_start']);end=pd.Timestamp(config['validation_end'])
    if start<=pd.Timestamp(model['trained_through']): raise ValueError('利润选优区间与训练标签重叠')
    space={'decision.buy_threshold':dict(low=0.,high=.02,step=.005),'decision.sell_threshold':dict(low=0.,high=.02,step=.005),'decision.buy_uncertainty_weight':dict(low=0.,high=2.,step=.5),'decision.sell_uncertainty_weight':dict(low=0.,high=2.,step=.5)}
    configs=[base]+list(random_search(base,space,max(0,budget-1),seed,lambda c:None,cancel))
    trials=[];best=None;best_frames=None
    progress(f'开始利润选优：训练模型固定，验证区间{start.date()}~{end.date()}，资金{capital}，最多{budget}组；按扣费总收益排序（样本内）。')
    for i,c in enumerate(configs,1):
        if cancel(): break
        strategy=ObjectiveStrategy(c,costs,capital,cancel);d=c['decision']
        f['estimated_cost']=[strategy.cost(capital*c['portfolio']['weight_max'],dt) for dt in f.datetime]
        f['score']=f.predicted_mean-d['buy_uncertainty_weight']*f.model_std-f.estimated_cost-d['buy_threshold']
        eq,trades,positions,_=simulate(strategy,f,benchmark,start,end,capital,costs,cancel_check=cancel)
        if eq.empty: raise ValueError('选优日期无行情')
        value=float(eq.nav.iloc[-1]-1);profit=float(eq.total_asset.iloc[-1]-capital)
        record=dict(trial=i,total_return=value,net_profit=profit,trades=len(trades),config=c)
        trials.append(record)
        if best is None or value>best['total_return']:best=record;best_frames=(eq.copy(),trades.copy(),positions.copy())
        write_json(directory/'profit_search.json',dict(objective='net_profit_max',status='RUNNING',start=str(start.date()),end=str(end.date()),capital=capital,costs=costs,trials=trials,best=best))
        progress(f'利润选优 {i}/{len(configs)}：扣费收益{value:.2%}，利润{profit:.2f}元，成交{len(trades)}笔；当前最佳{best["total_return"]:.2%}')
    if best is None: raise InterruptedError('利润选优已停止，无已完成组合')
    report=directory/'profit_best.xlsx'
    with pd.ExcelWriter(report,engine='openpyxl') as writer:
        for frame,sheet in zip(best_frames,['净值曲线','逐笔买卖明细','持仓快照']):frame.to_excel(writer,sheet_name=sheet,index=False)
        pd.DataFrame([{k:v for k,v in t.items() if k!='config'} for t in trials]).to_excel(writer,sheet_name='利润排名',index=False)
    best_config=deepcopy(best['config']);best_config['trained_model']=str(path.resolve())
    write_json(directory/'best_strategy_config.json',best_config)
    result=dict(objective='net_profit_max',status='STOPPED' if cancel() else 'SUCCEEDED',start=str(start.date()),end=str(end.date()),capital=capital,costs=costs,trials=trials,best=best,report=str(report),best_config=str(directory/'best_strategy_config.json'))
    write_json(directory/'profit_search.json',result)
    progress(f'利润选优完成：本次{len(trials)}组中最佳收益{best["total_return"]:.2%}，利润{best["net_profit"]:.2f}元；报告{report}')
    return result
