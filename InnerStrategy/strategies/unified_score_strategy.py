"""统一买入公式的日线实现（S000003 v2）。

A = predicted_mean - estimated_cost - kappa * model_std - margin。
只对A>0排序买入；不存在原版突破/量比/截面70分等第二套买入门槛。
预测目标：t+1开盘买入，t+H+1开盘卖出的毛收益。为保持标签一致，
本版采用固定H交易日持有退出，不复用旧版动态止盈止损。

特征为m=log(C/C[-L])、z=log(V/过去L日均量)、m*z、d=(C-MA)/ATR。
不重复加入与m高度相关的相对市场涨幅。系数由标准化岭回归估计。
每次训练只使用标签退出日严格早于当前日期的样本；标准化只拟合训练集。
按连续交易日块bootstrap生成多个模型；预测标准差是模型分歧，不是未来
收益标准差或保证覆盖率的置信区间。无模型/样本不足时不交易。
成本估计使用计划成交金额，实际入场按真实股数重新估算成本再检查A>0。
所有收益/成本/门槛均用小数（0.002=0.2%）。规则尚无盈利保证。

【策略说明】
日线模型按扣费收益排序，固定预测周期退出。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 预测毛收益扣减成本及模型安全边际后为正，按排名和资金限制开仓。

【卖出条件】
1. 买入日计为首日，第 H 日收盘发出卖出信号，下一可成交开盘退出。
"""
from copy import deepcopy
import numpy as np
import pandas as pd
from .daily_accumulation_follow_strategy import DailyAccumulationFollowStrategy, PositionState

MODEL_DEFAULTS = dict(lookback=20, horizon=10, train_days=504, min_train_dates=120,
                     min_samples=500, refit_days=20, alpha=10.0, ensemble_size=10,
                     block_days=20, seed=42, kappa=1.0, margin=0.002, risk_atr=2.0)


def validate_model(p):
    for key in ('lookback','horizon','train_days','min_train_dates','min_samples','refit_days','ensemble_size','block_days'):
        if type(p[key]) is not int or p[key]<1: raise ValueError('model.'+key+'须为正整数')
    if p['ensemble_size']<2 or p['min_train_dates']>p['train_days']: raise ValueError('模型数量至少2，最少训练日期不能超过训练窗口')
    for key in ('alpha','kappa','margin','risk_atr'):
        if not np.isfinite(p[key]) or p[key]<0: raise ValueError('model.'+key+'须非负有限数')
    if p['risk_atr']<=0: raise ValueError('risk_atr须大于0')
    if p['alpha']==0: raise ValueError('alpha须大于0')
    if type(p['seed']) is not int or p['seed']<0: raise ValueError('seed须为非负整数')


class UnifiedScoreStrategy(DailyAccumulationFollowStrategy):
    def __init__(self,config,costs,capital,cancel_check=lambda:False):
        super().__init__(deepcopy(config))
        self.p={**MODEL_DEFAULTS,**config['model']}; validate_model(self.p)
        self.costs=costs; self.capital=capital; self.cancel_check=cancel_check
        self.model_snapshots=[]

    def cost(self,notional,date):
        # 税费与当前探索撮合一致；未来卖出税率未知，以信号日已知税率估计。
        p=self.costs
        tax=.0005 if pd.Timestamp(date)>=pd.Timestamp('2023-08-28') else .001
        return 2*max(p['minimum_commission'],notional*p['commission_rate'])/notional+tax+.00002+2*p['slippage_bps']/10000

    def prepare_features(self,panel,benchmark):
        f=super().prepare_features(panel,benchmark)
        p=self.p; w=p['lookback']; h=p['horizon']; dates=pd.DatetimeIndex(benchmark.index)
        parts=[]
        for symbol,g in f.groupby('vt_symbol',sort=True):
            g=g.sort_values('datetime').copy()
            g['m']=np.log(g.close/g.close.shift(w))
            g['z']=np.log(g.volume.replace(0,np.nan)/g.volume.rolling(w).mean().shift().replace(0,np.nan))
            g['mz']=g.m*g.z; g['d']=(g.close-g.close.rolling(w).mean())/g.atr
            g['label']=g.open.shift(-h-1)/g.open.shift(-1)-1
            g['label_end']=g.datetime.shift(-h-1)
            parts.append(g)
        f=pd.concat(parts,ignore_index=True)
        cols=['m','z','mz','d']; valid=np.isfinite(f[cols]).all(axis=1)&f.universe
        for col in ('predicted_mean','model_std','estimated_cost','score'): f[col]=np.nan
        models=[]; last_fit=-p['refit_days']
        for index,date in enumerate(dates):
            if self.cancel_check(): raise InterruptedError('回测已停止')
            current=f.index[(f.datetime==date)&valid]
            if not len(current): continue
            if index-last_fit>=p['refit_days']:
                lo=dates[max(0,index-p['train_days'])]
                train=f[valid & (f.datetime>=lo)&(f.label_end<date)&np.isfinite(f.label)]
                unique=pd.DatetimeIndex(sorted(train.datetime.unique()))
                if len(unique)>=p['min_train_dates'] and len(train)>=p['min_samples']:
                    rng=np.random.default_rng(p['seed']+index); models=[]
                    by_day={d:train[train.datetime==d] for d in unique}
                    for _ in range(p['ensemble_size']):
                        if self.cancel_check(): raise InterruptedError('Backtest stopped')
                        sampled=[]
                        while len(sampled)<len(unique):
                            start=int(rng.integers(len(unique)))
                            sampled.extend(unique[start:min(start+p['block_days'],len(unique))])
                        data=pd.concat([by_day[d] for d in sampled[:len(unique)]])
                        x=data[cols].to_numpy(); y=data.label.to_numpy()
                        center=x.mean(axis=0); scale=x.std(axis=0); scale[scale<1e-12]=1
                        x=(x-center)/scale; intercept=y.mean()
                        beta=np.linalg.solve(x.T@x+p['alpha']*np.eye(len(cols)),x.T@(y-intercept))
                        models.append((center,scale,beta,intercept))
                    last_fit=index
                    self.model_snapshots.append(dict(date=str(date),label_end_max=str(train.label_end.max()),samples=len(train),models=[dict(center=a.tolist(),scale=b.tolist(),beta=c.tolist(),intercept=float(d)) for a,b,c,d in models]))
            if models:
                x=f.loc[current,cols].to_numpy()
                predictions=np.array([((x-a)/b)@c+d for a,b,c,d in models])
                mu=predictions.mean(axis=0); uncertainty=predictions.std(axis=0,ddof=1)
                cost=self.cost(self.capital*self.config['portfolio']['weight_max'],date)
                f.loc[current,'predicted_mean']=mu; f.loc[current,'model_std']=uncertainty
                f.loc[current,'estimated_cost']=cost
                f.loc[current,'score']=mu-cost-p['kappa']*uncertainty-p['margin']
        return f

    def generate_signals(self, features):
        from quant.engine.contracts import SignalFrame, SignalRecord, SignalDirection
        return SignalFrame.from_records(SignalRecord(pd.Timestamp(r.datetime).to_pydatetime(), r.vt_symbol, r.score, SignalDirection.LONG, 'unified_score_positive') for r in self.rank_candidates(features).itertuples())

    def rank_candidates(self,features):
        return features[features.universe & (features.score>0)].sort_values(['datetime','score','mean_amount','vt_symbol'],ascending=[True,False,False,True])

    def entry_plan(self,row,open_price,fill_price,equity,cash,used_risk,fee,lot=100):
        p=self.config['portfolio']; risk=self.p['risk_atr']*float(row.a)
        if risk<=0 or not np.isfinite(risk): return None
        qty=int(max(0,min(equity*p['weight_max']/fill_price,cash/fill_price,
            equity*p['risk_per_trade']/risk,max(0,equity*p['risk_total_max']-used_risk)/risk,
            row.mean_amount*p['mean_amount_participation_max']/fill_price))//lot)*lot
        while qty and qty*fill_price+fee(qty,fill_price)>cash: qty-=lot
        if not qty: return None
        score=row.predicted_mean-self.cost(qty*fill_price,row.datetime)-self.p['kappa']*row.model_std-self.p['margin']
        if score<=0: return None
        # risk只作仓位预算尺度；固定持有模型不把此线当止损触发条件。
        return PositionState(fill_price,fill_price,row.a,risk,fill_price-risk,qty,fill_price)

    def update_exit(self,state,date,close,atr,lot=100):
        date=str(pd.Timestamp(date).date())
        if state.last_date and date<=state.last_date: raise ValueError('收盘事件重复或逆序')
        state.last_date=date; state.age+=1
        if state.age>=self.p['horizon']:
            state.pending_qty=state.quantity; state.pending_reason='model_horizon'
        return state.quantity-state.pending_qty


def default_config():
    """新模型配置独立存储；历史参数标签仍可复现原版交易。"""
    import json
    from pathlib import Path
    return json.loads(Path(__file__).with_name('objective_v3.json').read_text(encoding='utf-8'))
