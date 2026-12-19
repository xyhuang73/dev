"""量价承接突破截面策略 V1（纯策略层，不连接账户）。

调用顺序：prepare_features -> generate_signals；次日开盘调用 entry_plan，
成交后建立 PositionState；每个交易日收盘 update_exit，实际卖出后 apply_sell。
行情须由数据层按交易日补齐并提供历史 eligible/listing_days，不能用今日名单。
所有价格及持仓阈值必须同尺度；真实价格转换、税费、T+1和成交由引擎负责。

【策略说明】
量价承接突破，按风险预算确定股数。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 历史股票池通过承接及放量突破筛选，次日开盘符合价格限制后按整手买入。

【卖出条件】
1. 动态止损、突破失败、无推进或到期退出。达到首个目标减仓，第二目标退出。
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from pathlib import Path
import json
import math
import numpy as np
import pandas as pd
from quant.engine.contracts import SignalFrame, SignalRecord, SignalDirection, TargetPosition, TargetPositionRecord

CONFIG_PATH = Path(__file__).with_name('daily_accumulation_follow_v1.json')


@dataclass
class PositionState:
    """可用 asdict 序列化；pending_qty 是尚未成交数量，不是重复委托量。"""
    entry: float
    breakout: float
    atr_entry: float
    risk: float
    stop: float
    quantity: int
    highest_close: float
    age: int = 0
    first_done: bool = False
    pending_qty: int = 0
    pending_reason: str = ''
    last_date: str = ''
    missing_prediction_days: int = 0
    buy_objective: float = 0.0
    sell_objective: float | None = None

    def snapshot(self):
        return asdict(self)

    def apply_sell(self, quantity: int):
        """仅在真实成交回报后扣仓；部分成交不会提前完成第一目标。"""
        if not 0 < quantity <= min(self.quantity, self.pending_qty):
            raise ValueError('卖出成交数量超出持仓或待退出数量')
        self.quantity -= quantity
        self.pending_qty -= quantity
        if self.pending_qty == 0:
            self.first_done |= self.pending_reason == 'first_target'
            self.pending_reason = ''

    def adjust(self, price_multiplier: float, quantity_multiplier: float):
        """由引擎在公司行为生效时调用，统一调整价格尺度和数量。"""
        if price_multiplier <= 0 or quantity_multiplier <= 0:
            raise ValueError('调整系数必须为正')
        for key in ('entry', 'breakout', 'atr_entry', 'risk', 'stop', 'highest_close'):
            setattr(self, key, getattr(self, key) * price_multiplier)
        self.quantity = round(self.quantity * quantity_multiplier)
        self.pending_qty = round(self.pending_qty * quantity_multiplier)


class DailyAccumulationFollowStrategy:
    """量价特征、截面信号、风险仓位及成交驱动退出状态机。"""
    strategy_id = 'daily_accumulation_follow_v1'

    def __init__(self, config=None, variant='C'):
        self.config = json.loads(CONFIG_PATH.read_text(encoding='utf-8')) if config is None else config
        if variant not in ('A', 'B', 'C'):
            raise ValueError('variant 必须为 A/B/C')
        self.variant = variant

    def prepare_features(self, panel, benchmark):
        """panel: datetime/vt_symbol/OHLC/volume/amount/eligible/listing_days。

        benchmark 为交易日索引的收盘 Series；panel 每只股票必须按基准日历补齐，
        缺失行情保留 NaN，不能向前填充。eligible 是数据层提供的历史普通股状态。
        """
        required = {'datetime', 'vt_symbol', 'open', 'high', 'low', 'close', 'volume', 'amount', 'eligible', 'listing_days'}
        if required - set(panel.columns):
            raise ValueError(f'缺少字段: {sorted(required - set(panel.columns))}')
        p = panel.copy()
        p['datetime'] = pd.to_datetime(p.datetime)
        if p.duplicated(['datetime', 'vt_symbol']).any():
            raise ValueError('行情主键重复')
        bench = benchmark.copy()
        bench.index = pd.to_datetime(bench.index)
        if bench.index.has_duplicates or not bench.index.is_monotonic_increasing:
            raise ValueError('基准日期必须唯一递增')
        if not set(p.datetime).issubset(set(bench.index)):
            raise ValueError('基准缺少行情日期')
        w = int(self.config["features"]["window"])
        half = max(1, w//2)
        minimum = int(self.config["features"]["up_down_days_min"])
        history = int(self.config["universe"]["complete_history_days"])
        out = []
        for symbol, raw in p.groupby('vt_symbol', sort=True):
            g = raw.set_index('datetime').sort_index().reindex(bench.loc[raw.datetime.min():raw.datetime.max()].index)
            g['vt_symbol'] = symbol
            c, h, l, v = g.close, g.high, g.low, g.volume
            tr = pd.concat([h-l, (h-c.shift()).abs(), (l-c.shift()).abs()], axis=1).max(axis=1)
            tr = tr.where(g[['high', 'low', 'close']].notna().all(axis=1))
            g['atr'] = tr.rolling(int(self.config["features"]["atr_window"])).mean()
            g['a'] = g.atr.shift()
            r = c.diff()
            up, down = v.where(r > 0), v.where(r < 0)
            g['U'] = up.rolling(w, min_periods=minimum).mean().shift() / down.rolling(w, min_periods=minimum).mean().shift()
            clv = ((2*c-h-l)/(h-l).replace(0, np.nan)).where(h != l, 0)
            g['A'] = (v*clv).rolling(w).sum().shift()/v.rolling(w).sum().shift()
            g['L'] = (l.rolling(half).min().shift()-l.rolling(half).min().shift(half+1))/g.a
            g['M'] = c.shift()/c.shift(w+1)-bench.shift()/bench.shift(w+1)
            g['B'] = h.rolling(w).max().shift()
            g['Q'] = v/v.rolling(w).mean().shift()
            g['D'] = (c-g.B)/g.a
            g['location'] = (c-l)/(h-l).replace(0, np.nan)
            g['ma60'] = c.rolling(int(self.config["entry"]["trend_ma"])).mean()
            g['mean_amount'] = g.amount.rolling(w).mean().shift()
            complete = g[['open','high','low','close','volume','amount']].notna().all(axis=1).rolling(history).sum().eq(history)
            g['universe'] = (complete & g.eligible.astype("boolean").fillna(False) & (g.listing_days >= self.config["universe"]["listing_days_min"]) & (g.mean_amount >= self.config["universe"]["mean_amount_20_min"]) & (v > 0))
            g.index.name = 'datetime'
            out.append(g.reset_index())
        return pd.concat(out, ignore_index=True) if out else p

    def rank_candidates(self, features):
        """按日截面先排名后过滤；保留完整候选供执行时跳过无法成交者。"""
        c = self.config
        f = features.copy()
        valid = np.isfinite(f[['U','A','L','M','a']]).all(axis=1) & (f.a > 0)
        f = f[f.universe & (valid if self.variant != 'A' else (f.a > 0))].copy()
        f['score'] = 0.0
        if self.variant != 'A':
            for key, weight in c['features']['weights'].items():
                groups = f.groupby('datetime')[key]
                n = groups.transform('size')
                percentile = ((groups.rank(method='average')-1)/(n-1)).where(n > 1, .5)
                f['score'] += 100*weight*percentile
            q = c['filter']
            f = f[(f.U >= q['U_min']) & (f.A >= q['A_min']) & (f.L >= q['L_min']) & (f.M > q['M_strict_min']) & (f.score >= q['score_min'])]
        e = c['entry']
        f = f[f.D.between(e['breakout_atr_min'], e['breakout_atr_max']) & f.Q.between(e['volume_ratio_min'], e['volume_ratio_max']) & (f.location >= e['close_location_min']) & (f.close > f.ma60)]
        return f.sort_values(['datetime','score','mean_amount','vt_symbol'], ascending=[True,False,False,True])

    def generate_signals(self, features):
        return SignalFrame.from_records(SignalRecord(pd.Timestamp(r.datetime).to_pydatetime(), r.vt_symbol, r.score, SignalDirection.LONG, 'volume_price_breakout') for r in self.rank_candidates(features).itertuples())

    def entry_plan(self, row, open_price, fill_price, equity, cash, used_risk, fee, lot=100):
        """次日开盘风险计划；fee(qty, price)由引擎传入，不默认零成本。

        调用方须先检查交易权限、空缺名额、信号时效和涨跌停。这里只计划，不确认成交。
        """
        e, p = self.config['entry'], self.config['portfolio']
        a, b = float(row['a']), float(row['B'])
        if lot <= 0 or not all(math.isfinite(x) and x > 0 for x in (a, b, open_price, fill_price, equity)):
            return None
        if not b <= open_price <= row['close']+e['open_gap_atr_max']*a:
            return None
        stop = max(b-self.config["exit"]["initial_structure_atr"]*a, fill_price-self.config["exit"]["initial_price_atr"]*a)
        risk = fill_price-stop
        if not e['risk_atr_min']*a <= risk <= e['risk_atr_max']*a or risk/fill_price > e['risk_price_max']:
            return None
        limits = [equity*p['risk_per_trade']/risk, equity*p['weight_max']/fill_price, row['mean_amount']*p['mean_amount_participation_max']/fill_price, max(0,equity*p['risk_total_max']-used_risk)/risk, cash/fill_price]
        qty = int(max(0,min(limits))//lot)*lot
        while qty and qty*fill_price+fee(qty,fill_price) > cash:
            qty -= lot
        return PositionState(fill_price,b,a,risk,stop,qty,fill_price) if qty else None

    def update_exit(self, state, date, close, atr, lot=100):
        """每交易日收盘调用一次；返回持仓目标量，成交只能在后续交易日发生。"""
        date = str(pd.Timestamp(date).date())
        if state.last_date and date <= state.last_date:
            raise ValueError('收盘事件重复或逆序')
        state.last_date = date
        state.age += 1
        x = self.config['exit']
        reason = ''
        valid = math.isfinite(close) and math.isfinite(atr) and atr > 0
        if valid:
            state.highest_close = max(state.highest_close, close)
            gain = (state.highest_close-state.entry)/state.risk
            schedule = next((r for r in x['schedule'] if state.age <= r['through_day']), x['schedule'][-1])
            if self.variant != 'B':
                floors = [state.stop] + [state.entry+floor*state.risk for threshold,floor in x['profit_floor_r'] if gain >= threshold]
                state.stop = max(*floors, state.highest_close-schedule['atr_multiple']*atr)
            tp1, tp2 = (2,4) if self.variant == 'B' else (schedule['tp1_r'],schedule['tp2_r'])
            if close <= state.stop:
                reason = 'dynamic_stop'
            elif state.age <= x['failed_breakout_days'] and close < state.breakout-x['failed_breakout_atr']*state.atr_entry:
                reason = 'failed_breakout'
            elif state.age == x['progress_check_day'] and gain < x['progress_min_r']:
                reason = 'no_progress'
            elif state.age >= x['max_age']:
                reason = 'max_age'
            elif close >= state.entry+tp2*state.risk:
                reason = 'final_target'
            elif not state.first_done and close >= state.entry+tp1*state.risk:
                reason = 'first_target'
        elif state.age >= x['max_age']:
            reason = 'max_age'
        if reason and reason != 'first_target':
            state.pending_qty, state.pending_reason = state.quantity, reason
        elif reason and not state.pending_qty:
            qty = int(state.quantity*x['partial_exit_fraction']//lot)*lot
            state.pending_qty = qty if qty and state.quantity-qty >= lot else state.quantity
            state.pending_reason = reason
        return state.quantity-state.pending_qty

    def build_targets(self, date, positions):
        """输出退出意图对应的统一目标；未成交意图持续保留。"""
        return TargetPosition.from_records(TargetPositionRecord(pd.Timestamp(date).to_pydatetime(), symbol, target_volume=s.quantity-s.pending_qty, reason=s.pending_reason or 'hold') for symbol,s in sorted(positions.items()))
