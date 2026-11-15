"""S000003组合绩效：扣费完整持仓回合、零无风险利率日收益夏普。"""
import math
import pandas as pd


def calculate_metrics(equity, trades):
    nav = pd.to_numeric(equity['unit_nav'], errors='coerce').dropna()
    returns = nav.pct_change()
    if len(nav):
        returns.iloc[0] = nav.iloc[0]-1  # 账户初始净值为1，包含首日损益。
    std = returns.std(ddof=1)
    sharpe = float(returns.mean()/std*math.sqrt(252)) if len(nav)>1 and pd.notna(std) and std>0 else None
    positions = {}
    profits = []
    if not trades.empty:
        side_column = 'side' if 'side' in trades else 'action'
        # 稳定排序保留同日实际成交顺序；分批卖出仅在清仓时计一个回合。
        for _,row in trades.sort_values('datetime',kind='stable').iterrows():
            symbol = row['vt_symbol']
            qty, price, fee = int(row['volume']),float(row['price']),float(row['fee'])
            side = str(row[side_column]).upper()
            held, cashflow = positions.get(symbol,(0,0.0))
            if side == 'BUY':
                held += qty; cashflow -= qty*price+fee
            elif side == 'SELL':
                if qty>held: raise ValueError('成交回合缺少对应买入：'+symbol)
                held -= qty; cashflow += qty*price-fee
                if held == 0:
                    profits.append(cashflow); cashflow = 0.0
            else:
                raise ValueError('未知成交方向：'+side)
            positions[symbol]=(held,cashflow)
    count = len(profits)
    return dict(annualized_sharpe=sharpe,
                all_round_trips_win_rate=sum(p>0 for p in profits)/count if count else None,
                total_round_trips=count,
                trade_success_rate=count/len(nav) if len(nav) else None)
