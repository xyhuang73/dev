"""Actual fills, marked-to-market profit and selected-day holding explanation."""
import pandas as pd


def summarize_stock(bundle, symbol, date=None):
    trades=bundle['trades']
    trades=trades[trades.vt_symbol==symbol] if not trades.empty else trades
    buys=trades[trades.side=='BUY'] if not trades.empty else trades
    sells=trades[trades.side=='SELL'] if not trades.empty else trades
    quantity=float(buys.volume.sum()-sells.volume.sum()) if not trades.empty else 0
    f=bundle['features']
    f=f[(f.vt_symbol==symbol)&f.datetime.between(bundle['start'],bundle['end'])].sort_values('datetime')
    closes=f.close.dropna()
    market_value=quantity*float(closes.iloc[-1]) if quantity and len(closes) else (float('nan') if quantity else 0)
    profit=market_value
    if not trades.empty:
        profit+=float((sells.volume*sells.price).sum()-(buys.volume*buys.price).sum()-trades.fee.sum())
    capital=bundle.get('initial_capital',0)
    if bundle.get('run_metadata',{}).get('single_stock_symbol')==symbol:
        # Independent JQ account: use the engine's closing mark, not a second valuation.
        profit=float(bundle['equity'].equity.iloc[-1])-capital
    rate=profit/capital if capital>0 else None
    text=f'个股总收益（扣已发生费用，含期末浮盈）：{profit:+,.2f} 元'
    if bundle.get('strategy_key')=='S000007':
        text+='（独立撮合，不按初始资金折算）'
    else:
        text+=f' / {rate:+.2%}（占初始资金）' if rate is not None else '（缺少初始资金，无法计算收益率）'
    text+=f' | 买入 {len(buys)} 笔 · 卖出 {len(sells)} 笔 · 期末持仓 {quantity:g} 股'
    day=pd.Timestamp(date) if date is not None else bundle['end']
    past=trades[trades.datetime<=day] if not trades.empty else trades
    held=float(past.loc[past.side=='BUY','volume'].sum()-past.loc[past.side=='SELL','volume'].sum()) if not past.empty else 0
    events=[a for a in bundle.get('diagnostics',[]) if a['vt_symbol']==symbol and pd.Timestamp(a['datetime'])==day]
    reasons='；'.join(dict.fromkeys(a['reason'] for a in events))
    if held<=0:
        explanation='当日收盘无持仓，无可继续卖出的股票。'
        explanation+='截至当日没有买入成交；买入信号不等于成交。' if past.empty else '请查看当日及此前的实际买卖标记。'
    else:
        positions=bundle['positions']
        p=positions[(positions.vt_symbol==symbol)&(positions.datetime==day)] if not positions.empty else positions
        pending=p.iloc[-1].get('pending_reason','') if not p.empty else ''
        explanation=f'当日收盘持仓 {held:g} 股。'
        explanation+=f'已触发退出：{pending}；等待下一可成交开盘执行。' if pending else ('当日没有待执行卖单；等待收盘下穿均线。' if bundle.get('strategy_key') in ('S000004','S000005','S000006','S000007','ES000007') else '当日没有待执行卖单；查看卖出评分、止损、回撤及持有天数条件。')
    if reasons:explanation+=' 执行记录：'+reasons
    if buys.empty:
        counts=pd.Series([a['reason'] for a in bundle.get('diagnostics',[]) if a['vt_symbol']==symbol],dtype=object).value_counts()
        if not counts.empty:explanation+=' 区间主要未成交原因：'+'；'.join(f'{k}（{v}次）' for k,v in counts.head(3).items())
        blocked=[a for a in bundle.get('diagnostics',[]) if a['vt_symbol']==symbol and a.get('allowed_quantity')==0]
        for key,label in [('trade_risk_cap','单笔风险允许金额'),('position_cap','单股资金上限'),('cash_cap','可用现金'),('total_risk_cap','组合风险允许金额'),('liquidity_cap','流动性允许金额')]:
            hits=[a for a in blocked if a.get(key,float('inf'))<a.get('one_lot_cash' if key=='cash_cap' else 'one_lot_amount',0)]
            if hits:
                a=hits[-1];need=a.get('one_lot_cash' if key=='cash_cap' else 'one_lot_amount')
                explanation+=f" {label}不足一手 {len(hits)} 次（最近允许 {a[key]:.2f} 元，一手需 {need:.2f} 元）。"
    return text, explanation
