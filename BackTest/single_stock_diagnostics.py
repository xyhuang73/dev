"""单股逐日条件诊断；消费完整组合回放，不缩小训练股票池。"""
import numpy as np
import pandas as pd

def diagnose_symbol(bundle,symbol,config):
    f=bundle['features']; f=f[(f.vt_symbol==symbol)&f.datetime.between(bundle['start'],bundle['end'])].copy()
    rows=[]
    def add(date,condition,actual,required,gap,result,path=''):
        rows.append(dict(date=date,condition=condition,actual=actual,required=required,gap=gap,result=result,path=path))
    for r in f.itertuples():
        date=r.datetime
        for name,key,actual,required in [('历史长度','universe.listing_days_min',r.listing_days,config['universe']['listing_days_min']),('平均成交额','universe.mean_amount_20_min',r.mean_amount,config['universe']['mean_amount_20_min'])]:
            ok=pd.notna(actual)
            add(date,name,actual,required,max(0,required-actual) if ok else None,'满足' if ok and actual>=required else ('不满足' if ok else '无法计算'),key)
        add(date,'股票池合格',r.universe,True,None,'满足' if r.universe else '不满足')
        history=bundle['features']; history=history[(history.vt_symbol==symbol)&(history.datetime<=date)].tail(config['universe']['complete_history_days'])
        complete=int(history[['open','high','low','close','volume','amount']].notna().all(axis=1).sum())
        need=config['universe']['complete_history_days']
        add(date,'窗口内完整行情天数',complete,need,max(0,need-complete),'满足' if complete>=need else '不满足','universe.complete_history_days')
        valid=np.isfinite(r.predicted_mean) and np.isfinite(r.model_std)
        add(date,'有效预测',valid,True,None,'满足' if valid else '无法计算','model.min_train_dates')
        if not valid:
            pool=bundle['features'];pool=pool[pool.valid_features & pool.y.notna() & (pool.label_end_date<date)]
            m=config['model']
            if 'training_fraction' not in m:
                dates=sorted(bundle['features'].datetime.unique());eligible=[d for d in dates if d<date][-m['train_days']:]
                if eligible:pool=pool[pool.datetime>=eligible[0]]
                for label,actual,need,path in [('有效训练日期',pool.datetime.nunique(),m['min_train_dates'],'model.min_train_dates'),('有效训练样本',len(pool),m['min_samples'],'model.min_samples')]:add(date,label,actual,need,max(0,need-actual),'满足' if actual>=need else '不满足',path)
            else:
                from quant.research.daily_ridge.training_selection import select_training
                _,selection=select_training(pool,m['training_fraction'])
                add(date,'比例训练就绪检查',str(selection),True,None,'满足' if selection['ready'] else '不满足','model.training_fraction')
        if valid:
            add(date,'预测毛收益 μ',r.predicted_mean,'诊断项',None,'信息')
            add(date,'模型分歧扣分',config['decision']['buy_uncertainty_weight']*r.model_std,'诊断项',None,'信息','decision.buy_uncertainty_weight')
            add(date,'预计往返成本',r.estimated_cost,'诊断项',None,'信息')
            threshold=config['decision']['buy_threshold']
            add(date,'买入评分 B',r.score+threshold,'严格大于 '+str(threshold),max(0,-r.score),'满足' if r.score>0 else '不满足','decision.buy_threshold')
    for a in bundle['diagnostics']:
        if a['vt_symbol']!=symbol:continue
        date=a['datetime'];add(date,'组合执行结果',a['reason'],'可成交',None,'满足' if a['reason']=='买入成交' else '不满足')
        for key,label,path in [('cash_cap','可用现金',''),('position_cap','单股资金上限','portfolio.weight_max'),('trade_risk_cap','单笔风险允许金额','portfolio.risk_per_trade'),('total_risk_cap','组合风险允许金额','portfolio.risk_total_max'),('liquidity_cap','流动性允许金额','portfolio.mean_amount_participation_max')]:
            if key in a:
                need=a.get('one_lot_cash',a.get('one_lot_amount',float('nan'))) if key=='cash_cap' else a.get('one_lot_amount',float('nan'));value=a[key]
                add(date,label,value,need,max(0,need-value),'满足' if value>=need else '不满足',path)
        if 'allowed_quantity' in a:add(date,'含费及整手后允许股数',a['allowed_quantity'],100,max(0,100-a['allowed_quantity']),'满足' if a['allowed_quantity']>=100 else '不满足')
        if 'actual_score' in a:add(date,'实际股数扣费后评分余量',a['actual_score'],'严格大于0',max(0,-a['actual_score']),'满足' if a['actual_score']>0 else '不满足')
    pos=bundle['positions'];held=set()
    if not pos.empty:
        for r in pos[pos.vt_symbol==symbol].itertuples():
            held.add(r.datetime)
            for name,actual,limit,path in [('普通卖出评分',r.sell_objective,config['decision']['sell_threshold'],'decision.sell_threshold'),('持有天数',r.age,config['risk']['max_hold_days'],'risk.max_hold_days'),('连续预测缺失',r.missing_prediction_days,config['risk']['max_missing_prediction_days'],'risk.max_missing_prediction_days')]:
                add(r.datetime,name,actual,limit,max(0,limit-actual) if pd.notna(actual) else None,'信息',path)
            close=f.loc[f.datetime==r.datetime,'close'];close=float(close.iloc[0]) if len(close) else np.nan
            for name,line,path in [('固定止损',r.entry*(1-config['risk']['stop_loss_pct']),'risk.stop_loss_pct'),('移动止损',r.highest_close*(1-config['risk']['trailing_drawdown_pct']),'risk.trailing_drawdown_pct')]:
                add(r.datetime,name,close,line,max(0,close-line) if np.isfinite(close) else None,'触发' if close<=line else '未触发',path)
            add(r.datetime,'待退出意图',r.pending_reason or '无',r.pending_qty,None,'待成交' if r.pending_qty else '信息')
    for date in f.datetime:
        if date not in held:add(date,'卖出条件','无持仓','不适用',None,'不适用')
    return pd.DataFrame(rows),f
