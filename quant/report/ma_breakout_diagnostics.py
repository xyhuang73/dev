"""S4 diagnostic adapter; explanations reflect the existing replay, not a new engine."""
import pandas as pd


def diagnose_symbol(bundle,symbol,config):
    history=bundle['features']
    f=history[history.vt_symbol==symbol].sort_values('datetime').copy()
    f['previous_close']=f.close.shift()
    f['previous_ma']=f.ma.shift()
    if 'sell_ma' not in f:f['sell_ma']=f.ma
    f['previous_sell_ma']=f.sell_ma.shift()
    f=f[f.datetime.between(bundle['start'],bundle['end'])]
    rows=[]
    def add(date,condition,actual,required,result,path=''):
        rows.append(dict(date=date,condition=condition,actual=actual,required=required,gap=None,result=result,path=path))
    for r in f.itertuples():
        ready=pd.notna(r.ma) and pd.notna(r.previous_ma) and pd.notna(r.previous_close) and pd.notna(r.close)
        add(r.datetime,'买入均线周期',config['ma_window'],'交易日数','信息','ma_window')
        add(r.datetime,'均线数据就绪',ready,True,'满足' if ready else '无法计算','ma_window')
        add(r.datetime,'当日收盘 / 买入均线',f'{r.close:.4f} / {r.ma:.4f}','上穿买入','信息','ma_window')
        for label,price,line,passed in [('前日收盘 ≤ 前日买入均线（元）',r.previous_close,r.previous_ma,r.previous_close<=r.previous_ma),('当日收盘 > 当日买入均线（元）',r.close,r.ma,r.close>r.ma)]:
            add(r.datetime,label,price,line,('满足' if passed else '不满足') if pd.notna(price) and pd.notna(line) else '无法计算','ma_window')
        add(r.datetime,'买入：收盘上穿均线',bool(r.buy),'昨日收盘≤均线，今日收盘>均线',('满足' if r.buy else '不满足') if ready else '无法计算','ma_window')
        sell_ready=pd.notna(r.sell_ma) and pd.notna(r.previous_sell_ma) and pd.notna(r.previous_close) and pd.notna(r.close)
        add(r.datetime,'卖出均线周期',config.get('sell_ma_window',config['ma_window']),'交易日数','信息','sell_ma_window')
        add(r.datetime,'当日收盘 / 卖出均线',f'{r.close:.4f} / {r.sell_ma:.4f}','下穿退出','信息','sell_ma_window')
        add(r.datetime,'退出：收盘下穿卖出均线',bool(r.sell),'昨日收盘≥卖出均线，今日收盘<卖出均线',('满足' if r.sell else '不满足') if sell_ready else '无法计算','sell_ma_window')
        add(r.datetime,'单股预算比例上限',1/config['max_positions'],'上一交易日资产 / 最多持股数','信息','max_positions')
        for key,label in [('commission_rate','交易佣金费率'),('minimum_commission','每笔最低佣金（元）'),('slippage_bps','成交滑点（基点）')]:
            add(r.datetime,label,config[key],'本次运行参数','信息',key)
    for audit in bundle['diagnostics']:
        if audit['vt_symbol']!=symbol:continue
        add(audit['datetime'],'买入执行' if audit['side']=='BUY' else '退出执行',audit['reason'],'信号次日开盘可成交','满足' if audit['reason']=='成交' else '不满足')
    return pd.DataFrame(rows,columns=['date','condition','actual','required','gap','result','path']),f
