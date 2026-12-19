"""Registered close-signal strategies -> frozen JQ script -> actual BulletTrade ledger."""
from quant.strategy.small_cap_event import SMALL_CAP_EVENT_KEYS
import json
import math
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

from .jq_run_service import engine_for, ROOT, data_stamp, new_run, record_status, validate_job, worker_command
from .models import BacktestResult


def prepare(job, log, cancelled):
    from quant.strategy.registry import get_strategy_spec
    spec = get_strategy_spec(job.strategy_key)
    if spec is None:
        raise ValueError(f'未注册的内部策略：{job.strategy_key}')
    if job.strategy_key in SMALL_CAP_EVENT_KEYS:
        if getattr(job, 'single_stock_symbol', None) or job.execution_period != '1m' or job.backtest_mode != 'event':
            raise ValueError(f'{job.strategy_key} 仅支持全市场截面组合、分钟事件回测')
        start, end = pd.Timestamp(job.start_date), pd.Timestamp(job.end_date)
        if start > end or not math.isfinite(job.initial_capital) or job.initial_capital <= 0:
            raise ValueError('检查回测日期和初始资金')
        params = spec.parameter_schema.validate(job.effective_strategy_params())
        from scripts.local_coverage_map import check_history
        from quant.strategy.small_cap_event import DIFFUSION_JQ_KEYS
        warmup = max(140, 5 * params['diff_slow']) + 19 if job.strategy_key in DIFFUSION_JQ_KEYS else 1
        log(f'检查股票日线、分钟行情及此前 {warmup} 个交易日的日线')
        check_history(str(start.date()), str(end.date()), int(warmup))
        cfg = dict(start=str(start.date()), end=str(end.date()), cash=job.initial_capital,
                   source='T', frequency='minute', execution_profile='native-intraday-callbacks',
                   strategy_key=job.strategy_key, parameters=params, dataset_id=job.dataset_id,
                   universe_id='all-stocks-as-of-previous-date', universe=[], data_stamp=data_stamp(job.strategy_key),
                   snapshot_validation=True, stock_gap_policy=job.stock_gap_policy, industry_reconstruction=params['reconstruct_industry'], corporate_actions=False)
        from quant.strategy.small_cap_event import DIFFUSION_JQ_KEYS, SESSION_JQ_KEYS
        if job.strategy_key in DIFFUSION_JQ_KEYS:
            cfg['bulk_daily'] = True
            cfg['report_benchmark'] = '000300.SH（引擎默认基准）'
        if job.strategy_key in SESSION_JQ_KEYS:
            from quant.gateway.security_status import HistoricalSecurityStatus, POLICY
            cfg.update(security_status_policy=POLICY, security_status_stamp=HistoricalSecurityStatus.configured().stamp)
        if getattr(job, 'es8_decision_trace', False) or job.strategy_key in SESSION_JQ_KEYS:
            cfg['es8_decision_trace'] = True
            cfg['es8_observed_symbols'] = list(getattr(job, 'observed_symbols', ()))
        log(f'{job.strategy_key} 使用昨日全市场股票池，不按主窗口股票数量截断。')
        if params['reconstruct_industry']:
            log('已允许后期行业资料回溯，仅可作近似研究，非当时可见。')
        if spec.script_source is not None:
            from quant.strategy.es10_variants import freeze_joinquant
            script = freeze_joinquant(params, source=spec.script_source)
            cfg.update(backend_key='joinquant', strategy_source=spec.script_source)
        else:
            script = spec.load_strategy_class().frozen_script(params)
        return new_run(cfg, script), None
    from .ma_breakout_backtest_runner import load_panel
    strategy_class = spec.load_strategy_class()
    strategy = strategy_class(job.effective_strategy_params())
    params = strategy.params
    start, end = pd.Timestamp(job.start_date), pd.Timestamp(job.end_date)
    anchor = pd.Timestamp(str(params['state_start'])) if 'state_start' in params else start
    if anchor > start or start > end or not math.isfinite(job.initial_capital) or job.initial_capital <= 0:
        raise ValueError('检查资格起点、回测日期和初始资金')
    lookback = max(params['ma_window'] + params.get('ma_slope_days', 0) + params.get('trend_lookback_days', 0),
                   params['sell_ma_window'], params.get('breakout_window', 0), params.get('volume_window', 0))
    warm = (anchor - pd.Timedelta(days=2*lookback+60)).strftime('%Y-%m-%d')
    stamp = data_stamp()
    cache = getattr(job,'feature_cache',{})
    signal_params = {k:v for k,v in params.items() if k not in ('max_positions','commission_rate','minimum_commission','slippage_bps')}
    key = (stamp,job.strategy_key,str(start),str(end),job.universe_size,getattr(job,'single_stock_symbol',None),tuple(sorted(signal_params.items())))
    features = cache.get(key)
    if features is None:
        panel = load_panel(job, log, history_start=warm)
        features = strategy.prepare_features(panel) if job.strategy_key == 'S000004' else strategy.prepare_features(panel, cancelled)
        cache.clear(); cache[key] = features  # one panel per study; never cache ledger or orders
    current = features[features.datetime.between(start, end)]
    if current.empty:
        raise ValueError('所选股票池在区间内无日线')
    top = job.strategy_key == 'ES000007'
    if top and ('total_mv' not in current or not current.total_mv.gt(0).any()):
        raise ValueError('缺少 ES000007 所需的信号日总市值')
    signals = {}
    def jq(codes):
        return [s.replace('.SH','.XSHG').replace('.SZ','.XSHE') for s in codes]
    for day, group in current.loc[current.buy | current.sell].groupby('datetime'):
        buys = group[group.buy & ~group.sell]
        buys = buys[buys.total_mv.gt(0)].sort_values(['total_mv','vt_symbol']) if top else buys.sort_values('vt_symbol')
        signals[str(day.date())] = (jq(buys.vt_symbol), jq(group.loc[group.sell,'vt_symbol']))
    minute = job.execution_period == '1m'
    source = Path(__file__).with_name('jq_signal_strategy.py').read_text(encoding='utf-8-sig')
    source += f'\nPARAMS = {params!r}\nMINUTE = {minute!r}\nTOP_ONE = {top!r}\nCOVERAGE = {(str(start.date()),str(end.date()))!r}\nSIGNALS = {signals!r}\n'
    cfg = dict(start=str(start.date()), end=str(end.date()), cash=job.initial_capital, source='T',
               frequency='minute' if minute else 'day', strategy_key=job.strategy_key, parameters=params,
               universe=sorted(current.vt_symbol.unique()), single_stock_symbol=getattr(job,'single_stock_symbol',None),
               execution_profile='native-next-0931-0935' if minute else 'native-next-0930',
               data_stamp=stamp, dataset_id=job.dataset_id, universe_id=job.universe_id,
               snapshot_validation=False, industry_reconstruction=False, corporate_actions=False)
    return new_run(cfg, source.encode('utf8')), features


def read_csv(path, columns=()):
    try:
        return pd.read_csv(path)
    except pd.errors.EmptyDataError:
        return pd.DataFrame(columns=columns)


def report(job, folder, features, *, diagnostic=False):
    """Project engine records into existing GUI column names. Never match or reprice a fill."""
    def symbol(s):
        return s.str.replace('.XSHE','.SZ',regex=False).str.replace('.XSHG','.SH',regex=False)
    ledger = folder/'diagnostic' if diagnostic else folder
    daily = read_csv(ledger/'daily.csv')
    nav = daily.total_value / job.initial_capital
    if daily.empty or not nav.map(math.isfinite).all():
        raise ValueError('引擎未返回有效账户净值')
    equity = daily.assign(datetime=pd.to_datetime(daily.date).dt.normalize(),nav=nav,equity=daily.total_value,total_asset=daily.total_value,daily_return=nav.pct_change().fillna(nav.iloc[0]-1))
    raw = read_csv(ledger/'trades.csv', ['time','security','amount','commission','tax','price'])
    trades = pd.DataFrame({'datetime':pd.to_datetime(raw.time).dt.normalize(), 'fill_datetime':pd.to_datetime(raw.time),
                           'vt_symbol':symbol(raw.security.astype(str)), 'volume':raw.amount.abs(), 'price':raw.price,
                           'side':raw.amount.map(lambda x:'BUY' if x>0 else 'SELL'), 'fee':raw.commission+raw.tax})
    trades['action'] = trades.side
    trades['reason'] = 'BulletTrade 实际成交'
    p = read_csv(ledger/'positions.csv',['date','code','amount','value'])
    positions = p.assign(datetime=pd.to_datetime(p.date).dt.normalize(),vt_symbol=symbol(p.code.astype(str)),volume=p.amount)
    orders = read_csv(ledger/'orders.csv')
    audit = pd.DataFrame({'datetime':pd.to_datetime(orders.add_time).dt.normalize(), 'vt_symbol':symbol(orders.security.astype(str)),
                          'side':orders.is_buy.map({True:'BUY',False:'SELL'}).mask(orders.amount.lt(0),'SELL'), 'reason':orders.status.replace({'filled':'成交'})})
    if 'reason' in orders:
        audit['reason'] = orders.reason.replace({'halted':'引擎：停牌禁止撮合', 'outside_listing':'引擎：不在上市区间'}).fillna(audit.reason)
    score = float(nav.iloc[-1]-1)
    metrics = dict(simple_return_vs_initial_capital=score,final_equity=float(daily.total_value.iloc[-1]),
                   total_round_trips=int((trades.side=='SELL').sum()),turnover=float((trades.price*trades.volume).sum()/job.initial_capital),
                   max_drawdown=float((1-nav/nav.cummax().clip(lower=1)).max()),trade_count=len(trades),total_fees=float(trades.fee.sum()))
    cfg = json.loads((folder/'config.json').read_text(encoding='utf8'))
    if diagnostic:
        cfg['report_status'] = 'diagnostic'
        cfg['diagnostic_reason'] = json.loads((folder/'result.json').read_text(encoding='utf8'))['reason']
        metrics.update(report_status='diagnostic', diagnostic_reason=cfg['diagnostic_reason'])
    if job.strategy_key in SMALL_CAP_EVENT_KEYS:
        if 'benchmark_returns_pct' in daily:
            equity['benchmark_nav'] = 1 + daily.benchmark_returns_pct / 100
            # set_benchmark in the ES8 script is independent of the editable timing MA index.
            equity['benchmark_name'] = cfg.get('report_benchmark', '399101.SZ（策略基准）')
        engine_summary = json.loads((ledger/'summary.json').read_text(encoding='utf8'))
        for name, label in [('annualized_return','策略年化收益'), ('all_round_trips_win_rate','交易胜率'), ('annualized_sharpe','夏普比率')]:
            raw_value = str(engine_summary.get(label, '')).strip()
            try:
                value = float(raw_value.rstrip('%')) / (100 if raw_value.endswith('%') else 1)
            except ValueError:
                continue
            if math.isfinite(value):
                metrics[name] = value
    cfg['initial_capital'] = cfg['cash']
    cfg['start_date'],cfg['end_date'] = cfg['start'],cfg['end']
    cfg['market_data_source'] = 'localdata_t'
    directory = ledger/'analysis'; directory.mkdir()
    (directory/'config.json').write_text(json.dumps(cfg,ensure_ascii=False,indent=2),encoding='utf8')
    (directory/'metrics.json').write_text(json.dumps(metrics,allow_nan=False),encoding='utf8')
    for name,frame in [('trades',trades),('positions',positions),('equity',equity),('diagnostics',audit)]:
        frame.to_csv(directory/f'{name}.csv',index=False)
    if not diagnostic and hasattr(job,'validation_bundle'):
        job.validation_bundle.update(strategy_key=job.strategy_key,features=features,positions=positions,trades=trades,equity=equity,
            start=pd.Timestamp(cfg['start']),end=pd.Timestamp(cfg['end']),initial_capital=job.initial_capital,
            codes=cfg['universe'],diagnostics=audit.to_dict('records'),run_metadata=cfg)
    message = f'BulletTrade {cfg["execution_profile"]}：账户收益 {score:.2%}，成交 {len(trades)} 笔。'
    gap_count = json.loads((folder/'result.json').read_text(encoding='utf8')).get('quote_gap_count', 0)
    if gap_count:
        message += f' 个股数据警告：{gap_count} 条查询记录，见 {folder / "minute_data_issues.csv"}。'
    if not diagnostic and getattr(job,'compact_report',False):
        return BacktestResult(True,message,str(directory/'metrics.json'),engine_id=engine_for(job.strategy_key),total_return=score)
    path = directory/'report.xlsx'
    with pd.ExcelWriter(path) as writer:
        for frame,sheet in [(trades,'逐笔买卖明细'),(positions,'持仓快照'),(equity,'净值曲线'),(audit,'入场执行诊断'),
                            (pd.DataFrame({'vt_symbol':sorted(set(trades.vt_symbol))}),'按ETF汇总统计'),
                            (pd.DataFrame(metrics.items(), columns=['key','value']),'组合收益统计')]:
            frame.to_excel(writer,sheet_name=sheet,index=False)
    if diagnostic:
        return BacktestResult(False, f"本次回放仅供诊断，不参与收益排名：{cfg['diagnostic_reason']}\n记录：{folder}",
                              engine_id=engine_for(job.strategy_key), diagnostic_report_path=str(path))
    return BacktestResult(True,message,str(path),
                          engine_id=engine_for(job.strategy_key),total_return=score)


# The outer timestamp is wall time. Only the bracketed engine clock is simulated time.
_SIM_CLOCK = re.compile(rb'\[(?:DEBUG|INFO|WARNING|ERROR)\] \[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]')


class ReplayProgress:
    def __init__(self, job, folder, notify):
        self.path = folder / 'engine.log'
        self.notify = notify
        self.start = pd.Timestamp(job.start_date).to_pydatetime().replace(hour=9, minute=0)
        self.end = pd.Timestamp(job.end_date).to_pydatetime().replace(hour=15)
        self.offset = 0
        self.last_clock = ''
        self.next_poll = 0.

    def poll(self, final=False):
        now = time.monotonic()
        if not final and now < self.next_poll:
            return
        self.next_poll = now + 1.
        try:
            with self.path.open('rb') as stream:
                size = stream.seek(0, 2)
                if size == self.offset:
                    return
                # Bound work even if a verbose strategy wrote megabytes since the last poll.
                stream.seek(max(0, self.offset - 64, size - 16384))
                tail = stream.read(16384)
                self.offset = stream.tell()
        except OSError:
            return
        matches = _SIM_CLOCK.findall(tail)
        if not matches:
            return
        stamp = matches[-1].decode('ascii')
        if stamp <= self.last_clock:
            return
        current = datetime.fromisoformat(stamp)
        if not self.start.date() <= current.date() <= self.end.date():
            return
        self.last_clock = stamp
        fraction = (current - self.start) / (self.end - self.start)
        self.notify(max(0, min(99, int(100 * fraction))), stamp[:16])


def run_registered(job, progress=None):
    log = progress or (lambda message: None)
    cancelled = getattr(job, 'cancel_check', lambda: False)
    folder = None
    try:
        if cancelled(): raise InterruptedError
        validate_job(job)
        folder, features = prepare(job, log, cancelled)
        job.run_id = folder.name
        log(f'聚宽兼容引擎 | {folder}')
        if cancelled(): raise InterruptedError
        notify = getattr(job, 'replay_progress', None)
        replay = ReplayProgress(job, folder, notify) if notify else None
        with (folder/'console.log').open('wb') as console, subprocess.Popen(worker_command(folder),cwd=ROOT,
                stdout=console,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as proc:
            while True:
                if cancelled():
                    proc.kill(); proc.wait(); raise InterruptedError
                try:
                    code = proc.wait(timeout=.2); break
                except subprocess.TimeoutExpired:
                    if replay:
                        replay.poll()
        if replay:
            replay.poll(final=True)
        if cancelled(): raise InterruptedError
        if code:
            status = json.loads((folder/'result.json').read_text(encoding='utf8'))
            if (job.strategy_key in SMALL_CAP_EVENT_KEYS and
                    status.get('status') == 'diagnostic' and (folder/'diagnostic/summary.json').is_file()):
                return report(job, folder, features, diagnostic=True)
            if status.get('reason'):
                return BacktestResult(False, f"聚宽回测未通过：{status['reason']}\n记录：{folder}")
            with (folder/'console.log').open('rb') as stream:
                stream.seek(max(0,stream.seek(0,2)-1800))
                detail = stream.read().decode('utf8',errors='replace').strip()
            return BacktestResult(False,f'聚宽回测未通过：{detail}\n记录：{folder}')
        if replay:
            notify(99, '生成报告中')
        return report(job, folder, features)
    except InterruptedError:
        if folder: record_status(folder,'cancelled')
        return BacktestResult(False,'回测已停止')
    except Exception as exc:
        if folder: record_status(folder,'failed',reason=str(exc))
        return BacktestResult(False,f'聚宽回测失败：{exc}')
