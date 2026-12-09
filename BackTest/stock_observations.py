"""Read-only stock/day observations from one registered strategy run."""
from quant.strategy.small_cap_event import SMALL_CAP_EVENT_KEYS
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
import json
import math

import pandas as pd

from quant.report.es8_stock_decision import DecisionReport, symbol_key
from quant.strategy.registry import get_strategy_spec

DETAIL_VERSION = 3

SUPPORTED = {'S000003', 'S000004', 'S000005', 'S000006', 'S000007', 'ES000007'} | SMALL_CAP_EVENT_KEYS


def stock_catalog():
    from quant.data.localdata_market import _connect
    from quant.gateway.jq_listing_directory import ListingDirectory
    import duckdb
    names = {}
    try:
        with _connect() as con:
            names.update(con.execute("SELECT symbol,coalesce(name,'') FROM instruments WHERE asset_type='equity'").fetchall())
    except (OSError,duckdb.Error): pass
    try:
        for r in ListingDirectory.configured().intervals.itertuples():
            if pd.notna(r.display_name): names[symbol_key(r.code)] = str(r.display_name)
    except (OSError,ValueError,ImportError): pass
    return names


def observation_job(base, config, symbols, start, end):
    if not symbols or start > end:
        raise ValueError('请先加入观测股票，并确认开始日期不晚于结束日期。')
    spec = get_strategy_spec(base.strategy_key)
    if not spec or base.strategy_key not in SUPPORTED or base.backtest_mode not in spec.supported_modes:
        raise ValueError(f'{base.strategy_key} 不支持当前模式 {base.backtest_mode} 的逐日观测。')
    params = config if base.strategy_key != 'S000003' else {**base.effective_strategy_params(), 'strategy_config': config}
    job = replace(base, start_date=start, end_date=end, strategy_params=spec.parameter_schema.validate(params))
    job.observed_symbols = tuple(dict.fromkeys(map(symbol_key, symbols)))
    return job


def day(value):
    return str(value)[:10]


def candle(row):
    values = [getattr(row,k,None) for k in ('open','high','low','close')]
    if any(pd.isna(v) or not math.isfinite(v) or v <= 0 for v in values): return None
    o,h,l,c = map(float,values)
    return [o,h,l,c] if l <= min(o,c) <= max(o,c) <= h else None


def condition_row(r):
    from numbers import Real
    def display(v):
        if pd.isna(v): return '—'
        return f'{v:.7g}' if isinstance(v,float) else str(v)
    gap = ''
    if pd.notna(r.gap):
        gap = '无偏差' if r.gap == 0 and r.result not in ('不满足', '未触发') else '偏差 ' + display(abs(r.gap))
    elif all(isinstance(v, Real) and not isinstance(v, bool) and pd.notna(v) for v in (r.actual, r.required)):
        if r.result in ('满足', '触发'):
            gap = '无偏差'
        elif r.result in ('不满足', '未触发'):
            gap = f'偏差 {abs(r.actual-r.required):.6g}'
    reason = r.result
    if pd.isna(r.actual):
        gap, reason = '', f'{reason}；未计算或未记录实际数值'
    return [r.condition,display(r.required),display(r.actual),gap,reason]


def normalize_legacy_rows(rows):
    for row in rows:
        outcome = row[5]
        if row[3] in ('已保留', '未保留', '未记录', '未计算'):
            row[3:6] = ['—', '', f'{outcome}；旧报告没有实际数值，请重新回测']
            continue
        if row[4] in ('—', '不适用', '未记录', '未计算'):
            row[4] = ''
            continue
        try:
            gap = float(row[4])
        except (TypeError, ValueError):
            continue
        row[4] = (('无偏差' if gap == 0 and outcome not in ('不满足', '未触发')
                   else f'偏差 {abs(gap):.7g}') if math.isfinite(gap) else '')


def bundle_rows(job, bundle, days, symbol):
    if job.strategy_key == 'S000003':
        from .single_stock_diagnostics import diagnose_symbol
    elif job.strategy_key == 'S000004':
        from quant.report.ma_breakout_diagnostics import diagnose_symbol
    else:
        from quant.report.armed_breakout_diagnostics import diagnose_symbol
    params = job.effective_strategy_params()
    detail, bars = diagnose_symbol(bundle if job.strategy_key == 'S000003' else {**bundle, 'diagnostics': []}, symbol, params.get('strategy_config', params))
    conditions, audit, trades = (defaultdict(list) for _ in range(3))
    for r in detail.itertuples():
        conditions[day(r.date)].append(condition_row(r))
    for r in bundle['diagnostics']:
        if r['vt_symbol'] == symbol:
            audit[day(r['datetime'])].append('策略记录：' + ' ｜ '.join(f'{k}={v}' for k,v in r.items() if k not in ('datetime','vt_symbol') and pd.notna(v)))
    for r in bundle['trades'].itertuples():
        if r.vt_symbol == symbol:
            trades[day(r.datetime)].append(f"实际{'买入' if r.side == 'BUY' else '卖出'} {r.volume:g} 股，价格 {r.price:g}，费用 {r.fee:g} ｜ {getattr(r, 'fill_datetime', r.datetime)}")
    held = {day(r.datetime) for r in bundle['positions'].itertuples() if r.vt_symbol == symbol}
    candles = {day(r.datetime): candle(r) for r in bars.itertuples()}
    for i,d in enumerate(days):
        rows = [[d,'成交账本','—','—','',line] for line in trades[d] or ['当日无成交']]
        rows.extend([[d,'执行记录','—','—','',line] for line in audit[d]])
        if symbol not in bundle['codes']:
            rows.append([d,'股票池','属于本次组合股票池','不在池内','','未参与信号计算'])
        else:
            if job.strategy_key != 'S000003':
                prev = days[i-1] if i else None
                if prev:
                    rows.extend([[f'执行信号日 {prev}',*r] for r in conditions[prev]])
                    rows.extend([[prev,'信号日记录','—','—','',v] for v in audit[prev]])
                if not prev or prev in held or not conditions[prev]:
                    why = '首日无上一回测日信号' if not prev else '上一日收盘已有持仓' if prev in held else '上一信号日无条件记录'
                    rows.append([d,'执行前状态','—','—','',why])
            rows.extend([[f'当日 {d}',*r] for r in conditions[d]])
            if not conditions[d]: rows.append([d,'个股筛选','—','—','','无当日条件记录'])
        yield d, rows, candles.get(d)


def observe(job, progress, cancelled):
    from .engines.event_engine import EventDrivenBacktestEngine
    from .engines.vector_engine import VectorBacktestEngine
    job.cancel_check = cancelled
    es8 = job.strategy_key in SMALL_CAP_EVENT_KEYS
    if es8:
        job.es8_decision_trace = job.compact_report = True
        job.replay_progress = lambda pct, msg: progress(f'{pct}% ｜ {msg}')
    else:
        job.validation_bundle = {}
    from .jq_run_service import SUPPORTED as ACCOUNT_STRATEGIES
    if job.strategy_key in ACCOUNT_STRATEGIES:
        from .runner import run_backtest
        result = run_backtest(job, progress=progress)
    else:
        engine = EventDrivenBacktestEngine() if job.backtest_mode == 'event' else VectorBacktestEngine()
        result = engine.run(job, progress=progress)
    path = result.excel_path if result.ok else result.diagnostic_report_path
    if not path or cancelled():
        raise ValueError(result.message)
    progress('正在按交易日整理本次组合的观测记录…')
    report = DecisionReport(path) if es8 else None
    bundle = getattr(job, 'validation_bundle', None)
    days = report.days if es8 else sorted(set(map(day,bundle['equity'].datetime)))
    if not days:
        raise ValueError('本次回测没有交易日记录。')
    symbols = job.observed_symbols
    rows = {s:{} for s in symbols}
    if es8:
        for d in days:
            if cancelled(): raise InterruptedError('已停止')
            for s in symbols:
                details = []
                report.explain(s,d,details)
                rows[s][d] = dict(details=details,ohlc=None)
    else:
        for s in symbols:
            if cancelled(): raise InterruptedError('已停止')
            for d,details,bar in bundle_rows(job,bundle,days,s):
                rows[s][d] = dict(details=details,ohlc=bar)
    warning = ''
    missing = [s for s in symbols if any(v['ohlc'] is None for v in rows[s].values())]
    if missing:
        try:
            from .qixingaozhao_backtest_runner import _fetch_panel
            panel = _fetch_panel(missing,job.start_date,job.end_date,progress,job.market_data_source)
            for r in panel.itertuples():
                d = day(r.datetime)
                if r.vt_symbol in rows and d in rows[r.vt_symbol] and rows[r.vt_symbol][d]['ohlc'] is None:
                    rows[r.vt_symbol][d]['ohlc'] = candle(r)
        except Exception as exc:
            warning = f'行情图数据读取失败：{exc}'
    catalog = stock_catalog()
    data = dict(detail_version=DETAIL_VERSION, names={s:catalog.get(s,'') for s in symbols},strategy=job.strategy_key, mode=job.backtest_mode, start=job.start_date,end=job.end_date,
                report=str(path), diagnostic=not result.ok, message=result.message, days=days, stocks=rows, warning=warning)
    if cancelled(): raise InterruptedError('已停止')
    dest = Path(path).parent/'stock_observations.json'
    dest.write_text(json.dumps(data,ensure_ascii=False,allow_nan=False),encoding='utf8')
    return data
