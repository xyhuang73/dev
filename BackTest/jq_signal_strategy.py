"""Executed by BulletTrade with its injected JoinQuant API. Frozen inputs appended below."""
import csv
from datetime import date
from pathlib import Path


def initialize(context):
    g.exits = set()
    g.day = None
    set_slippage(PriceRelatedSlippage(2 * PARAMS['slippage_bps'] / 10000))
    for clock in (['09:31', '09:32', '09:33', '09:34', '09:35'] if MINUTE else ['09:30']):
        run_daily(execute, time=clock)
    run_daily(expire, time='09:36' if MINUTE else '09:31')


def expire(context):
    # A complete execution window without an up-to-date quote is unknown, not a zero-return success.
    gaps = g.missing - g.quoted
    if gaps:
        dest = Path(__file__).with_name('execution_gaps.csv')
        new = not dest.exists()
        with dest.open('a', newline='', encoding='utf-8') as stream:
            writer = csv.writer(stream)
            if new: writer.writerow(['date','security','reason'])
            for code in sorted(gaps): writer.writerow([context.current_dt.date(),code,'整个执行窗口无有效分钟报价'])
    for order in get_open_orders().values():
        cancel_order(order)


def execute(context):
    now = context.current_dt
    positions = context.portfolio.positions
    held = {code for code, pos in positions.items() if pos.total_amount > 0}
    if g.day != now.date():
        if not COVERAGE[0] <= str(now.date()) <= COVERAGE[1]:
            raise ValueError('超出已冻结信号区间，请在策略分析中重新生成策略')
        g.day = now.date()
        g.missing, g.quoted = set(), set()
        buys, sells = SIGNALS.get(str(context.previous_date)[:10], ([], []))
        g.exits &= held
        g.exits.update(held.intersection(sells))
        g.buys = [code for code in buys if code not in held and code not in sells]
        if TOP_ONE:
            g.buys = g.buys[:1]  # no substitution after a failed order
        g.entered = set()
        set_order_cost(OrderCost(open_commission=PARAMS['commission_rate'],
                                 close_commission=PARAMS['commission_rate'],
                                 min_commission=PARAMS['minimum_commission'],
                                 close_tax=.0005 if now.date() >= date(2023, 8, 28) else .001), type='stock')
    busy = {o.security for o in get_open_orders().values()}
    def has_quote(code):
        if not MINUTE:
            return True
        # Never use yesterday's or an earlier minute's quote to fill this slot.
        bars = get_price(code, end_date=now, count=1, frequency='1m', fields=['close','volume'], fq=None)
        available = (bars is not None and not bars.empty and bars.index[-1] == now
                and bars.iloc[-1]['close'] > 0 and bars.iloc[-1]['volume'] > 0)
        (g.quoted if available else g.missing).add(code)
        return available
    for code in sorted(g.exits & held - busy):
        if positions[code].closeable_amount and has_quote(code):
            order_target_value(code, 0)
    slots = PARAMS['max_positions'] - len(held | busy)
    budget = context.portfolio.available_cash
    for code in g.buys:
        if slots <= 0 or budget <= 0:
            break
        if code in busy or code in held or code in g.entered or not has_quote(code):
            continue
        value = min(budget, context.portfolio.total_value / PARAMS['max_positions'])
        if order_target_value(code, value) is not None:
            g.entered.add(code)
            slots -= 1
            budget -= value
