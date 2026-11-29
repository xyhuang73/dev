"""Replay prior-close orders on completed T minute bars, not daily opening prices."""
import math
import pandas as pd


def match_window(date, entries, exits, positions, basis, marks, cash, equity, params, research,
                 read_quotes, trade_rows, audits, entry_info, exit_info, fee):
    symbols = set(entries) | set(exits)
    quotes = read_quotes(date, symbols) if symbols else {}
    window = [date + pd.Timedelta(hours=9, minutes=m) for m in range(31,36)]
    orders = [('SELL', s) for s in sorted(exits)] + [('BUY', s) for s in entries if s not in positions]
    filled, requested, notional, charged = {}, {}, {}, {}
    reasons = {o:'缺少个股分钟行情（非确认停牌）' for o in orders}
    closed_cost = profit = rounds = 0
    slip = params['slippage_bps']/10000
    for ts in window:
        # Only cash/slots available before this bar may fund a new order.
        available = cash
        slots = 0 if research else max(0, params['max_positions'] - len(positions))
        for order in orders:
            side, s = order
            sell = side == 'SELL'
            done = filled.get(order,0)
            if order in requested and done == requested[order]: continue
            quote = quotes.get(s,{}).get(ts)
            if quote is None: continue
            lo, hi, lots, amount, origin = quote
            if not all(pd.notna(x) and math.isfinite(x) and x>0 for x in (lo,hi,lots,amount)) or hi<lo:
                reasons[order]='分钟无成交量或价格无效'; continue
            vwap = amount/(lots*100)
            if not lo-.011 <= vwap <= hi+.011:
                reasons[order]='分钟均价与高低价不符，拒绝使用'; continue
            if s in marks and (vwap <= marks[s]*.95 if sell else vwap >= marks[s]*1.05):
                reasons[order]='5%分钟跳幅保守拒单（非历史涨跌停还原）'; continue
            price = min(hi,max(lo,vwap*(1-slip if sell else 1+slip)))
            if not sell and not research and not done and not slots:
                reasons[order]='持仓上限'; continue
            budget = min(available,equity/params['max_positions']) if not sell and not research else None
            if order not in requested:
                target = positions[s] if sell else 100 if research else int(budget/price//100)*100
                if budget is not None:
                    while target and price*target+fee(target,price,False,date)>budget: target -= 100
                if not target:
                    reasons[order]='资金不足一手及费用'; continue
                requested[order]=target
            qty = min(requested[order]-done, int(lots*.10)*100)
            if not qty:
                reasons[order]='分钟成交量参与上限不足一手'; continue
            def incremental(q):
                turnover = notional.get(order,0.)+q*price
                return fee(1,turnover,sell,date)-charged.get(order,0.)
            if not sell and not research:
                qty=min(qty,int(available/price//100)*100)
                while qty and qty*price+incremental(qty)>available: qty-=100
                if not qty:
                    reasons[order]='可用现金不足'; continue
            cost=incremental(qty); value=qty*price
            if sell:
                matched=basis[s]*qty/positions[s]; closed_cost+=matched; profit+=value-cost-matched
                basis[s]-=matched; positions[s]-=qty; cash+=value-cost
                if not positions[s]:
                    del positions[s],basis[s]; exits.discard(s); rounds+=1
            else:
                if not done: slots-=1
                cash-=value+cost; available-=value+cost
                positions[s]=positions.get(s,0)+qty; basis[s]=basis.get(s,0.)+value+cost
            filled[order]=done+qty; notional[order]=notional.get(order,0.)+value; charged[order]=charged.get(order,0.)+cost
            info=(exit_info if sell else entry_info).get(s,{})
            trade_rows.append(dict(datetime=date,fill_datetime=ts,vt_symbol=s,side=side,action=side,volume=qty,
                                   price=price,fee=cost,reason=info.get('signal_reason',''),signal_date=info.get('signal_date'),
                                   bar_vwap=vwap,minute_source=origin))
            reasons[order]='窗口内部分成交'
    for order in orders:
        side,s=order; done=filled.get(order,0); complete=done>0 and done==requested.get(order)
        info=(exit_info if side=='SELL' else entry_info).get(s,{})
        audits.append(dict(datetime=date,vt_symbol=s,side=side,filled_volume=done,reason='成交' if complete else reasons[order],
                           order_status='filled' if complete else ('pending' if side=='SELL' else 'expired'), **info))
        if side=='SELL' and complete: exit_info.pop(s,None)
    return cash,closed_cost,profit,rounds
