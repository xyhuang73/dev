"""S000003 日线量价策略 GUI runner。缺少历史状态时明确标记探索回测。"""
from __future__ import annotations
from datetime import datetime
from pathlib import Path
import json
import math
import pandas as pd
from .models import BacktestResult
from .qixingaozhao_backtest_runner import _fetch_panel, _discover_available_codes
from InnerStrategy.strategies.daily_accumulation_follow_strategy import DailyAccumulationFollowStrategy
from InnerStrategy.strategies.unified_score_strategy import UnifiedScoreStrategy, default_config
from InnerStrategy.strategies.S000003_objective_strategy import ObjectiveStrategy
from quant.engine.contracts import SignalFrame, TargetPosition

DEFAULT_PARAMS = dict(variant='C', commission_rate=0.0003, minimum_commission=5.0, slippage_bps=5.0)


def simulate(strategy, features, benchmark, start, end, capital, params, diagnostics=None, cancel_check=None):
    """收盘发信号，次日先卖后买；日线一字/开盘极端涨跌保守拒绝。

    本探索撮合对所有股票采用5%开盘跳幅限制（可能少成交），不伪称还原历史涨跌停。
    除权附近的大幅跳变拒绝新买入；正式回测需数据层提供复权及证券历史规则。
    """
    candidates = strategy.rank_candidates(features)
    cash = capital
    positions, marks = {}, {}
    trades, equity, snapshots, targets = [], [], [], []
    previous = pd.DataFrame()
    diagnostics = diagnostics if diagnostics is not None else []
    fee = lambda q,p: max(params['minimum_commission'], q*p*params['commission_rate'])
    slip = params['slippage_bps']/10000
    dates = benchmark.loc[start:end].index
    prior_equity = capital
    for date in dates:
        if cancel_check and cancel_check(): raise InterruptedError("回测已停止")
        daily = features[features.datetime == date].set_index('vt_symbol')
        # 昨日已确认退出不可因价格恢复撤销；停牌及不可成交时意图持续。
        for symbol, state in list(positions.items()):
            if symbol not in daily.index:
                continue
            row = daily.loc[symbol]
            op = row.open
            old = marks[symbol]
            if state.pending_qty and (pd.isna(op) or op<=0 or op<=old*.95):
                diagnostics.append(dict(datetime=date,vt_symbol=symbol,reason='卖出意图保留：开盘缺失或5%保守拒卖',open=op))
            if state.pending_qty and pd.notna(op) and op > 0 and op > old*.95:
                q, price = state.pending_qty, op*(1-slip)
                tax = .0005 if date >= pd.Timestamp('2023-08-28') else .001
                cost = fee(q,price)+q*price*(tax+.00001)
                reason = state.pending_reason
                cash += q*price-cost
                state.apply_sell(q)
                trades.append(dict(datetime=date,vt_symbol=symbol,side='SELL',volume=q,price=price,fee=cost,reason=reason))
                if not state.quantity:
                    del positions[symbol]
        for _, row in previous.iterrows():
            symbol = row.vt_symbol
            audit = dict(datetime=date, signal_date=row.datetime, vt_symbol=symbol, reason='', cash_cap=cash, position_cap=prior_equity*strategy.config['portfolio']['weight_max'])
            audit.update(prior_equity=prior_equity, used_risk=sum(s.quantity*s.risk for s in positions.values()), signal_mean_amount=row.mean_amount)
            if isinstance(strategy,ObjectiveStrategy) and symbol in daily.index:
                price=float(daily.loc[symbol,'open'])*(1+slip)
                risk_pct=strategy.config['risk']['stop_loss_pct']; portfolio=strategy.config['portfolio']
                audit['risk_pct']=risk_pct
                audit.update(one_lot_amount=price*100,trade_risk_cap=prior_equity*portfolio['risk_per_trade']/risk_pct,total_risk_cap=max(0,prior_equity*portfolio['risk_total_max']-sum(s.quantity*s.risk for s in positions.values()))/risk_pct,liquidity_cap=row.mean_amount*portfolio['mean_amount_participation_max'])
            diagnostics.append(audit)
            if len(positions) >= strategy.config['portfolio']['max_positions']:
                audit['reason'] = '持仓数量已达上限'
                continue
            if symbol in positions or symbol not in daily.index:
                audit['reason'] = '已有持仓或缺少当日行情'
                continue
            op = daily.loc[symbol,'open']
            if pd.isna(op) or not 0 < op < row.close*1.05:
                audit['reason'] = '开盘无效或触发5%保守拒买'
                continue
            price = op*(1+slip)
            cost_fn = lambda q,p: fee(q,p)+q*p*.00001
            if isinstance(strategy,ObjectiveStrategy):
                limit=min(audit[k] for k in ('cash_cap','position_cap','trade_risk_cap','total_risk_cap','liquidity_cap'))
                qty=int(max(0,limit/price)//100)*100
                while qty and qty*price+cost_fn(qty,price)>cash:qty-=100
                audit['allowed_quantity']=qty
                audit['one_lot_cash']=100*price+cost_fn(100,price)
                if qty:audit['actual_score']=float(row.predicted_mean-strategy.d['buy_uncertainty_weight']*row.model_std-strategy.cost(qty*price,row.datetime)-strategy.d['buy_threshold'])
            state = strategy.entry_plan(row,op,price,prior_equity,cash,sum(s.quantity*s.risk for s in positions.values()),cost_fn,lot=100)
            audit.update(open=op, one_lot_amount=price*100, position_cap=prior_equity*strategy.config['portfolio']['weight_max'])
            if not state:
                if isinstance(strategy,UnifiedScoreStrategy):
                    audit['reason'] = '仓位/整手/现金限制或按实际股数扣费后A不大于0'
                elif op < row.B:
                    audit['reason'] = '开盘低于突破位'
                elif op > row.close+strategy.config['entry']['open_gap_atr_max']*row.a:
                    audit['reason'] = '开盘超过允许追价上限'
                else:
                    risk = price-max(row.B-row.a,price-2*row.a)
                    e = strategy.config['entry']
                    if not e['risk_atr_min']*row.a <= risk <= e['risk_atr_max']*row.a or risk/price > e['risk_price_max']:
                        audit['reason'] = '初始风险距离不合格'
                    elif price*100 > audit['position_cap']:
                        audit['reason'] = '单股仓位上限不足一手'
                    else:
                        audit['reason'] = '风险预算、流动性或含费现金不足一手'
            if state:
                audit['reason'] = '买入成交'
                if isinstance(strategy,ObjectiveStrategy):audit['actual_score']=state.buy_objective-strategy.d['buy_threshold']
                cost = cost_fn(state.quantity,price)
                cash -= state.quantity*price+cost
                positions[symbol] = state
                marks[symbol] = price
                trades.append(dict(datetime=date,vt_symbol=symbol,side='BUY',volume=state.quantity,price=price,fee=cost,reason='unified_score_positive' if isinstance(strategy,UnifiedScoreStrategy) else 'volume_price_breakout'))
        for symbol,state in positions.items():
            close,atr = float('nan'),float('nan')
            if symbol in daily.index:
                close,atr = daily.loc[symbol,['close','atr']]
            if pd.notna(close) and close > 0:
                marks[symbol] = close
            if isinstance(strategy,ObjectiveStrategy):
                prediction=tuple(daily.loc[symbol,['predicted_mean','model_std']]) if symbol in daily.index else None
                strategy.update_exit(state,date,close,atr,prediction=prediction)
            else:
                strategy.update_exit(state,date,close,atr)
            snapshots.append(dict(datetime=date,vt_symbol=symbol,**state.snapshot()))
        targets.extend(strategy.build_targets(date,positions).records)
        value = sum(s.quantity*marks[k] for k,s in positions.items())
        prior_equity = cash+value
        equity.append(dict(datetime=date,cash=cash,market_value=value,total_asset=prior_equity,nav=prior_equity/capital))
        previous = candidates[candidates.datetime == date]
    return pd.DataFrame(equity),pd.DataFrame(trades),pd.DataFrame(snapshots),TargetPosition.from_records(targets)


def run_daily_accumulation_backtest(job, *, progress=None):
    log = progress or (lambda message: None)
    try:
        cancel_check = getattr(job, "cancel_check", lambda: False)
        def checkpoint():
            if cancel_check(): raise InterruptedError("回测已停止")
        checkpoint()
        params = {**DEFAULT_PARAMS, **job.effective_strategy_params()}
        config = params.get('strategy_config') or default_config()
        strategy = UnifiedScoreStrategy(config,params,job.initial_capital,cancel_check) if 'model' in config else DailyAccumulationFollowStrategy(config=config, variant=params['variant'])
        start,end = pd.Timestamp(job.start_date),pd.Timestamp(job.end_date)
        if 'decision' in config:
            strategy = ObjectiveStrategy(config,params,job.initial_capital,cancel_check)
        if config.get('trained_model'):
            from InnerStrategy.strategies.frozen_ridge_strategy import FrozenRidgeStrategy
            if 'decision' not in config:
                strategy = FrozenRidgeStrategy(config,params,job.initial_capital,cancel_check)
            else:
                from quant.research.daily_ridge.trainer import load_model
                strategy.frozen=load_model(config['trained_model'])
            if start <= pd.Timestamp(strategy.frozen['selected_through']):
                raise ValueError('已训练模型只能在验证结束日期之后回测，请调整主窗口开始日期')
            expected_source = {'localdata_t':'T','localdata_q':'Q'}.get(job.market_data_source,job.market_data_source)
            if expected_source != strategy.frozen['config']['source']:
                raise ValueError('模型与回测行情来源不一致')
        warm = (start-pd.Timedelta(days=max(730,int((config.get('model',{}).get('train_days',504)+180)*1.6)))).strftime('%Y-%m-%d')
        selected=getattr(job,'single_stock_symbol',None)
        codes = [selected] if selected else _discover_available_codes(progress,job.market_data_source,warm,job.end_date)
        # 首版限沪深主板普通股，避免用100股规则错误撮合科创板。
        codes = sorted(c for c in codes if c.startswith(('000','001','002','003','600','601','603','605')) and c.endswith(('.SH','.SZ')) and c != '000300.SH')
        if not selected and job.universe_size > 0:
            codes = codes[:job.universe_size]
        if not codes:
            return BacktestResult(False,'所选行情源没有可用的沪深主板股票。')
        panel = _fetch_panel(codes+['000300.SH'],warm,job.end_date,progress,job.market_data_source)
        checkpoint()
        panel['datetime'] = pd.to_datetime(panel.datetime)
        benchmark = panel[panel.vt_symbol == '000300.SH'].set_index('datetime').close.sort_index()
        if benchmark.empty or benchmark.loc[start:end].empty:
            return BacktestResult(False,'缺少同源沪深300（000300.SH）日线，无法计算相对强弱；请先导入基准数据。')
        stock = panel[panel.vt_symbol.isin(codes)].sort_values(['vt_symbol','datetime']).copy()
        warning = '探索回测：历史ST/退市状态及复权未核验；用已观察历史长度替代上市年龄，首版限主板，开盘涨跌5%保守拒单；不能作为正式可交易收益。'
        stock['eligible'] = True
        stock['listing_days'] = stock.groupby('vt_symbol').cumcount()+1
        log(warning)
        checkpoint()
        if isinstance(strategy,ObjectiveStrategy):
            from .prediction_cache import prepare_cached
            features=prepare_cached(strategy,stock,benchmark,log)
        else:
            features = strategy.prepare_features(stock,benchmark)
        if isinstance(strategy,UnifiedScoreStrategy) and features.loc[features.datetime.between(start,end),'predicted_mean'].notna().sum()==0 and not hasattr(job,'validation_bundle'):
            return BacktestResult(False,'训练样本不足，区间内未生成预测；请扩大历史数据或调整model训练样本下限。')
        checkpoint()
        diagnostics = []
        eq,trades,pos,targets = simulate(strategy,features,benchmark,start,end,job.initial_capital,params,diagnostics,cancel_check)
        if hasattr(job,'validation_bundle'):
            job.validation_bundle['model_snapshots']=strategy.model_snapshots
            job.validation_bundle['execution_costs']={key:params[key] for key in ('minimum_commission','commission_rate','slippage_bps')}
            job.validation_bundle.update(features=features,diagnostics=diagnostics,positions=pos,trades=trades,equity=eq,start=start,end=end,codes=codes,initial_capital=job.initial_capital)
        if selected:
            return BacktestResult(True,f'单股独立回测完成：{selected}，成交{len(trades)}笔（不代表原组合结果）')
        if not trades.empty:
            trades['action'] = trades['side']
        counts = pd.Series([r['reason'] for r in diagnostics],dtype='object').value_counts().to_dict()
        log(f'实际股票池 {len(codes)} 只（前N设置={job.universe_size}）；入场执行统计：{counts}')
        if eq.empty:
            return BacktestResult(False,'所选区间无有效交易日。')
        eq['unit_nav'] = eq['nav']
        eq['daily_return'] = eq.nav.pct_change().fillna(0)
        eq['benchmark_nav'] = benchmark.reindex(eq.datetime).to_numpy()/benchmark.loc[eq.datetime.iloc[0]]
        eq['excess_nav'] = eq.nav/eq.benchmark_nav
        ret = eq.nav.iloc[-1]-1
        dd = (1-eq.nav/eq.nav.cummax().clip(lower=1)).max()
        from quant.report.volume_price_metrics import calculate_metrics
        extra_metrics = calculate_metrics(eq, trades)
        name = '双目标函数与强制退出 v3' if isinstance(strategy,ObjectiveStrategy) else ('统一净收益评分（固定持有期）' if isinstance(strategy,UnifiedScoreStrategy) else '量价承接突破截面策略')
        message = f'S000003 {name}\n{warning}\n总收益 {ret:.2%}，最大回撤 {dd:.2%}，成交 {len(trades)} 笔。'
        directory = Path(__file__).resolve().parents[1]/'reports'/'strategy'
        directory.mkdir(parents=True,exist_ok=True)
        path = directory/f'strategy_backtest_S000003_{datetime.now():%Y%m%d_%H%M%S_%f}.xlsx'
        checkpoint()
        with pd.ExcelWriter(path,engine='openpyxl') as writer:
            eq.to_excel(writer,sheet_name='净值曲线',index=False)
            trades.to_excel(writer,sheet_name='逐笔买卖明细',index=False)
            pd.DataFrame(diagnostics).to_excel(writer,sheet_name='入场执行诊断',index=False)
            pos.to_excel(writer,sheet_name='持仓快照',index=False)
            pd.DataFrame({'vt_symbol':sorted(trades.vt_symbol.unique()) if not trades.empty else []}).to_excel(writer,sheet_name='按ETF汇总统计',index=False)
            pd.DataFrame(list({'strategy_id':'S000003','market_data_source':job.market_data_source,'start_date':job.start_date,'end_date':job.end_date,'initial_capital':job.initial_capital,'说明':message,'参数':json.dumps(params,ensure_ascii=False),'策略配置':json.dumps(strategy.config,ensure_ascii=False)}.items()),columns=['key','value']).to_excel(writer,sheet_name='回测任务',index=False)
            pd.DataFrame(list({'simple_return_vs_initial_capital':ret,'max_drawdown':dd,'trade_days':len(eq),'benchmark_name':'沪深300',**extra_metrics}.items()),columns=['key','value']).to_excel(writer,sheet_name='组合收益统计',index=False)
            strategy.rank_candidates(features).to_excel(writer,sheet_name='候选信号',index=False)
            if isinstance(strategy,UnifiedScoreStrategy):
                columns=['datetime','vt_symbol','predicted_mean','model_std','estimated_cost','score','universe']
                features.loc[features.datetime.between(start,end),columns].to_excel(writer,sheet_name='模型预测诊断',index=False)
        if isinstance(strategy,UnifiedScoreStrategy):
            path.with_suffix('.models.json').write_text(json.dumps(strategy.model_snapshots,ensure_ascii=False),encoding='utf-8')
        log(message)
        return BacktestResult(True,message,str(path),strategy.generate_signals(features[features.datetime.between(start,end)]),targets)
    except InterruptedError:
        return BacktestResult(False,"回测已停止")
    except Exception as exc:
        text = str(exc)
        if 'lock' in text.lower() or '另一个程序' in text or 'already open' in text:
            text += '\n请断开 DBeaver 对 LocalData 数据库的连接后重试；程序不会终止其他应用。'
        return BacktestResult(False,f'S000003 回测失败：{text}')
