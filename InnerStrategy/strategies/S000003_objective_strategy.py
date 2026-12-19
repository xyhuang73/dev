"""S3 v3：B=mu-kb*s-往返成本>买入阈值；S=-mu+ks*s-卖出成本>卖出阈值。
每日收盘评分，下一可成交开盘执行；固定止损/移动止损/到期/预测缺失强制退出优先。
H是未来开盘到开盘毛收益预测周期，不是实际持有期。训练标签不是最终策略收益。
参数定义及利润最大寻优流程见项目skill s3-profit-objective。

【策略说明】
双目标预测策略，收盘计算买卖评分，下一可成交开盘执行。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 预测收益减风险折扣及往返费用后超过买入阈值，按评分和资金上限入选。

【卖出条件】
1. 负预测收益加风险项再减卖出费用后超过卖出阈值。
2. 固定止损、移动止损、到期或缺失预测优先触发强制退出。
"""
import numpy as np
import pandas as pd
from .unified_score_strategy import UnifiedScoreStrategy
from .daily_accumulation_follow_strategy import DailyAccumulationFollowStrategy
from quant.research.daily_ridge.dataset import build_samples, FEATURES
from quant.research.daily_ridge.ensemble import fit_ensemble, predict_ensemble

class ObjectiveStrategy(UnifiedScoreStrategy):
    def __init__(self,config,costs,capital,cancel_check=lambda:False):
        super().__init__(config,costs,capital,cancel_check)
        self.m=config['model']; self.d=config['decision']; self.r=config['risk']
        from quant.research.daily_ridge.coefficient_adjustments import validate_adjustments
        validate_adjustments(config.get('coefficient_adjustments',{}))
        if 'training_fraction' in self.m:
            from quant.research.daily_ridge.training_selection import validate_fraction
            validate_fraction(self.m['training_fraction'])
        self.p['kappa']=self.d['buy_uncertainty_weight']; self.p['margin']=self.d['buy_threshold']
        if not np.isfinite(self.m['regularization']) or self.m['regularization']<=0 or type(self.m['atr_window']) is not int or self.m['atr_window']<2: raise ValueError('模型正则强度和ATR窗口不合法')
        if any(not np.isfinite(v) or v<0 for v in self.d.values()): raise ValueError('决策参数须为非负有限数')
        if any(not 0<self.r[k]<1 for k in ('stop_loss_pct','trailing_drawdown_pct')): raise ValueError('止损比例须在0到1之间')
        if any(type(self.r[k]) is not int or self.r[k]<1 for k in ('max_hold_days','max_missing_prediction_days')): raise ValueError('退出天数须为正整数')

    def prepare_features(self,panel,benchmark):
        f=DailyAccumulationFollowStrategy.prepare_features(self,panel,benchmark)
        samples=build_samples(panel,benchmark,self.m['lookback'],self.m['horizon'],self.m['atr_window'])
        f=f.merge(samples[['datetime','vt_symbol',*FEATURES,'y','label_end_date','valid_features']],on=['datetime','vt_symbol'],validate='one_to_one')
        f['predicted_mean']=np.nan; f['model_std']=np.nan
        valid=f.valid_features & np.isfinite(f[FEATURES]).all(axis=1)
        models=[]; last=-self.m['refit_days']; dates=benchmark.index
        frozen=None
        if self.config.get('trained_model'):
            from quant.research.daily_ridge.trainer import load_model
            frozen=load_model(self.config['trained_model'])
            if not frozen.get('ensemble'): raise ValueError('S3 v3需要集成模型，请重新训练')
            if frozen['config'].get('model')!=self.m: raise ValueError('训练参数与模型文件不一致，请重新加载或训练')
            self.frozen=frozen; self.model_snapshots=[frozen]
        for k,date in enumerate(dates):
            if self.cancel_check(): raise InterruptedError('回测已停止')
            current=(f.datetime==date)&valid
            if not current.any(): continue
            if frozen:
                if date<=pd.Timestamp(frozen['selected_through']): continue
                models=frozen['ensemble']
            elif k-last>=self.m['refit_days']:
                pool=f[valid & (f.label_end_date<date) & np.isfinite(f.y)]
                selection={}
                if 'training_fraction' in self.m:
                    from quant.research.daily_ridge.training_selection import select_training
                    train,selection=select_training(pool,self.m['training_fraction'])
                    ready=selection['ready']
                else:
                    train=pool[pool.datetime>=dates[max(0,k-self.m['train_days'])]]
                    ready=len(train)>=self.m['min_samples'] and train.datetime.nunique()>=self.m['min_train_dates']
                if ready:
                    models=fit_ensemble(train,FEATURES,self.m,self.cancel_check); last=k
                    self.model_snapshots.append(dict(date=str(date),label_end_max=str(train.label_end_date.max()),selection=selection,models=models))
            if models:
                from quant.research.daily_ridge.coefficient_adjustments import adjusted_models
                effective=adjusted_models(models,self.config.get('coefficient_adjustments',{}))
                mu,std=predict_ensemble(effective,f.loc[current,FEATURES].to_numpy())
                f.loc[current,'predicted_mean']=mu; f.loc[current,'model_std']=std
        f['estimated_cost']=[self.cost(self.capital*self.config['portfolio']['weight_max'],d) for d in f.datetime]
        f['score']=f.predicted_mean-self.d['buy_uncertainty_weight']*f.model_std-f.estimated_cost-self.d['buy_threshold']
        return f

    def entry_plan(self,row,open_price,fill_price,*args,**kwargs):
        row=row.copy(); row['a']=fill_price*self.r['stop_loss_pct']/self.p['risk_atr']
        state=super().entry_plan(row,open_price,fill_price,*args,**kwargs)
        if state:
            # 风险预算和强制止损用同一初始距离，替代旧版ATR预算尺度。
            state.buy_objective=float(row.predicted_mean-self.d['buy_uncertainty_weight']*row.model_std-self.cost(state.quantity*fill_price,row.datetime))
            state.risk=state.entry*self.r['stop_loss_pct']; state.stop=state.entry-state.risk
        return state

    def update_exit(self,state,date,close,atr,lot=100,prediction=None):
        day=str(pd.Timestamp(date).date())
        if state.last_date and day<=state.last_date: raise ValueError('收盘事件重复或逆序')
        state.last_date=day; state.age+=1
        if state.pending_qty: return state.quantity-state.pending_qty
        mu,std=prediction if prediction is not None else (np.nan,np.nan)
        valid=np.isfinite(mu) and np.isfinite(std)
        state.missing_prediction_days=0 if valid else state.missing_prediction_days+1
        reason=''
        if np.isfinite(close) and close>0:
            state.highest_close=max(state.highest_close,close)
            if close<=state.entry*(1-self.r['stop_loss_pct']): reason='force_stop_loss'
            elif close<=state.highest_close*(1-self.r['trailing_drawdown_pct']): reason='force_trailing'
        if not reason and state.age>=self.r['max_hold_days']: reason='force_max_age'
        if not reason and state.missing_prediction_days>=self.r['max_missing_prediction_days']: reason='force_missing_prediction'
        if not reason and valid and np.isfinite(close) and close>0:
            notional=state.quantity*close; p=self.costs
            tax=.0005 if pd.Timestamp(date)>=pd.Timestamp('2023-08-28') else .001
            sell_cost=max(p['minimum_commission'],notional*p['commission_rate'])/notional+tax+.00001+p['slippage_bps']/10000
            score=-mu+self.d['sell_uncertainty_weight']*std-sell_cost
            state.sell_objective=float(score)
            if score>self.d['sell_threshold']: reason='sell_objective'
        if reason: state.pending_qty=state.quantity; state.pending_reason=reason
        return state.quantity-state.pending_qty
