"""Long-only daily close-signal replay; exploratory conservative execution model.

Inputs: OHLCV features with buy/sell flags. Outputs: ledger, fills, rejections,
holdings and targets. No broker connection. Entry orders expire after one bar;
exits persist until executable. Missing/zero-volume bars cannot fill.
"""
import math
import pandas as pd
from quant.engine.contracts import TargetPosition, TargetPositionRecord
from quant.report.volume_price_metrics import calculate_metrics


def replay(features, start, end, capital, params, cancel_check=lambda: False, *, market_dates=None):
    if not math.isfinite(capital) or capital <= 0 or pd.Timestamp(start) > pd.Timestamp(end):
        raise ValueError('日期或初始资金无效')
    data = features.sort_values(['datetime', 'vt_symbol'])
    dates = sorted(data.loc[data.datetime.between(pd.Timestamp(start), pd.Timestamp(end)), 'datetime'].unique())
    strict = market_dates is not None
    if strict:
        dates = sorted({pd.Timestamp(d) for d in market_dates if pd.Timestamp(start) <= pd.Timestamp(d) <= pd.Timestamp(end)})
        if not set(data.loc[data.datetime.between(pd.Timestamp(start), pd.Timestamp(end)), 'datetime']).issubset(dates):
            raise ValueError('市场日历未覆盖行情日期')
    if not dates:
        raise ValueError('区间内无行情')
    cash = float(capital)
    positions, marks, pending_exits = {}, {}, set()
    entries = []
    entry_metadata = {}
    exit_metadata = {}
    trades, equity, diagnostics, holdings, targets = [], [], [], [], []
    slip = params['slippage_bps'] / 10000
    def fee(q, price, sell, date):
        tax = (.0005 if date >= pd.Timestamp('2023-08-28') else .001) if sell else 0
        return max(params['minimum_commission'], q * price * params['commission_rate']) + q * price * (tax + .00001)
    last_equity = capital
    for date in dates:
        if cancel_check():
            raise InterruptedError('回测已停止')
        date = pd.Timestamp(date)
        daily = data[data.datetime == date].set_index('vt_symbol')
        for side, symbols in [('SELL', sorted(pending_exits)), ('BUY', entries)]:
            for symbol in symbols:
                reason = ''
                if side == 'BUY' and symbol in positions:
                    continue
                if symbol not in daily.index:
                    reason = '缺少行情'
                else:
                    r = daily.loc[symbol]
                    op = float(r.open)
                    if not math.isfinite(op) or op <= 0 or (not strict and (not math.isfinite(float(r.volume)) or r.volume <= 0)):
                        reason = '停牌或无效开盘/成交量'
                    elif symbol in marks and ((side == 'BUY' and op >= marks[symbol]*1.05) or (side == 'SELL' and op <= marks[symbol]*.95)):
                        reason = '5%开盘跳幅保守拒单（非历史涨跌停还原）'
                if not reason and side == 'BUY' and len(positions) >= params['max_positions']:
                    reason = '持仓上限'
                if not reason:
                    price = op * (1 + slip if side == 'BUY' else 1-slip)
                    if side == 'BUY':
                        budget = min(cash, last_equity / params['max_positions'])
                        qty = int(budget / price // 100)*100
                        while qty and qty*price+fee(qty,price,False,date)>budget:
                            qty -= 100
                        if qty == 0:
                            reason = '资金不足一手及费用'
                        else:
                            cost = fee(qty,price,False,date)
                            cash -= qty*price+cost
                            positions[symbol] = qty
                    else:
                        qty = positions.pop(symbol)
                        cost = fee(qty,price,True,date)
                        cash += qty*price-cost
                        pending_exits.remove(symbol)
                    if not reason:
                        row = dict(datetime=date,vt_symbol=symbol,side=side,action=side,volume=qty,price=price,fee=cost,reason='sma_crossover')
                        if strict:
                            row.update(signal_date=(entry_metadata if side == 'BUY' else exit_metadata).get(symbol, {}).get('signal_date'),
                                       reason=entry_metadata.get(symbol, {}).get('signal_reason', 'armed_volume_price_breakout') if side == 'BUY' else 'close_cross_below_sma')
                        trades.append(row)
                audit = dict(datetime=date,vt_symbol=symbol,side=side,reason=reason or '成交')
                if strict:
                    audit.update((entry_metadata if side == 'BUY' else exit_metadata).get(symbol, {}))
                    audit['order_status'] = ('expired' if side == 'BUY' else 'pending') if reason else 'filled'
                    if side == 'SELL' and not reason:
                        exit_metadata.pop(symbol, None)
                diagnostics.append(audit)
        entries = []
        entry_metadata = {}
        for symbol, r in daily.iterrows():
            if pd.notna(r.close) and r.close > 0:
                marks[symbol] = float(r.close)
            if r.sell and symbol in positions:
                pending_exits.add(symbol)
                exit_metadata.setdefault(symbol, dict(signal_date=date,signal_reason='close_cross_below_sma'))
            if r.buy and symbol not in positions and (not strict or (not r.sell and symbol not in pending_exits)):
                entries.append(symbol)
                entry_metadata[symbol] = dict(signal_date=date, signal_reason=getattr(r, 'entry_reason', 'sma_crossover'))
        for symbol, qty in positions.items():
            holdings.append(dict(datetime=date,vt_symbol=symbol,quantity=qty,close=marks[symbol]))
            targets.append(TargetPositionRecord(date,symbol,target_volume=0 if symbol in pending_exits else qty,reason='pending_exit' if symbol in pending_exits else 'hold'))
        for symbol in entries:
            targets.append(TargetPositionRecord(date,symbol,target_weight=1/params['max_positions'],reason='entry_intent_subject_to_capacity'))
        value = sum(q*marks[s] for s,q in positions.items())
        last_equity = cash+value
        equity.append(dict(datetime=date,cash=cash,market_value=value,total_asset=last_equity,nav=last_equity/capital,unit_nav=last_equity/capital))
    eq = pd.DataFrame(equity)
    fills = pd.DataFrame(trades,columns=['datetime','vt_symbol','side','action','volume','price','fee','reason'] + (['signal_date'] if strict else []))
    metrics = calculate_metrics(eq,fills)
    metrics.update(simple_return_vs_initial_capital=float(eq.nav.iloc[-1]-1),
                   max_drawdown=float((1-eq.nav/eq.nav.cummax().clip(lower=1)).max()),
                   trade_days=len(eq),trade_count=len(fills),
                   turnover=float((fills.volume*fills.price).sum()/capital),
                   total_fees=float(fills.fee.sum()))
    return dict(equity=eq,trades=fills,positions=pd.DataFrame(holdings),diagnostics=pd.DataFrame(diagnostics),
                targets=TargetPosition.from_records(targets),metrics=metrics)
