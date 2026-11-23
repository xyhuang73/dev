"""S6 orchestration; one feature/replay path for portfolio and single-stock analysis."""
from uuid import uuid4
import hashlib
import pandas as pd

from BackTest.models import BacktestResult
from BackTest.ma_breakout_backtest_runner import load_panel, save_run, ROOT, WARNING
from BackTest.qixingaozhao_backtest_runner import _fetch_panel
from quant.strategy.slope_filtered_breakout import SlopeFilteredBreakoutStrategy
from quant.engine.close_signal_backtest import replay


def run_slope_filtered_breakout_backtest(job, *, progress=None):
    log = progress or (lambda text: None)
    try:
        strategy = SlopeFilteredBreakoutStrategy(job.effective_strategy_params())
        cfg = strategy.params
        state_start = pd.to_datetime(str(cfg['state_start']), format='%Y%m%d')
        if state_start > pd.Timestamp(job.start_date):
            raise ValueError('资格状态起点 state_start 不得晚于回测开始日期')
        cancel = getattr(job, 'cancel_check', lambda: False)
        warm = (state_start - pd.Timedelta(days=2 * (max(cfg['ma_window'] + cfg['ma_slope_days'] + cfg['trend_lookback_days'], cfg['sell_ma_window'], cfg['breakout_window'], cfg['volume_window'])) + 60)).strftime('%Y-%m-%d')
        log(f'S6：从 {state_start:%Y-%m-%d} 固定起点回放资格；A有效 AND 量价突破，次日开盘尝试成交。')
        panel = load_panel(job, progress, history_start=warm)
        if cancel():
            raise InterruptedError('回测已停止')
        features = strategy.prepare_features(panel, cancel)
        calendar = _fetch_panel(['000300.SH'], job.start_date, job.end_date, progress, job.market_data_source)
        if calendar.empty:
            raise ValueError('缺少同源沪深300交易日日历，不能保证买单仅下一交易日有效')
        dates = sorted(pd.to_datetime(calendar.datetime).dt.normalize().unique())
        result = replay(features, job.start_date, job.end_date, job.initial_capital, cfg, cancel, market_dates=dates)
        coverage = {symbol: str(g.datetime.min().date()) for symbol, g in features.groupby('vt_symbol')}
        limited = sorted(symbol for symbol, g in features.groupby('vt_symbol') if not (g.datetime.lt(state_start) & g.ma.notna()).any())
        metadata = dict(state_start=str(state_start.date()), state_initialization='armed=False at fixed state_start; no inference from initial price',
                        history_first_dates=coverage, initialization_limited_symbols=limited,
                        calendar_source=f'{job.market_data_source}:000300.SH', calendar_sha256=hashlib.sha256(str(dates).encode()).hexdigest(),
                        candidate_order='symbol ascending (same baseline as S4)',
                        execution='next market session open; unfilled entries expire; persistent exits; no same-day volume used to decide open fill; exploratory fill assumption')
        result['run_metadata'] = metadata
        if limited:
            log(f'资格初始化受限 {len(limited)} 只：从数据就绪后首次上穿建立资格；名单已写入报告。')
        if hasattr(job, 'validation_bundle'):
            positions = result['positions'].copy()
            pending = {(pd.Timestamp(r.datetime), r.symbol) for r in result['targets'].records if r.reason == 'pending_exit'}
            if not positions.empty:
                positions['pending_reason'] = ['均线下穿' if (pd.Timestamp(r.datetime), r.vt_symbol) in pending else '' for r in positions.itertuples()]
            job.validation_bundle.update(strategy_key='S000006', features=features, positions=positions,
                trades=result['trades'], equity=result['equity'], diagnostics=result['diagnostics'].to_dict('records'),
                start=pd.Timestamp(job.start_date), end=pd.Timestamp(job.end_date), codes=sorted(features.vt_symbol.unique()),
                initial_capital=job.initial_capital, run_metadata=metadata)
            if getattr(job, 'single_stock_symbol', None):
                return BacktestResult(True, 'S6 单股分析完成；资格与量价诊断已生成。')
        directory = ROOT / 'reports' / 'runs' / ('S000006-' + uuid4().hex)
        path, signals = save_run(job, strategy, features, result, directory)
        m = result['metrics']
        message = f"S000006 资格保持＋量价突破\n{WARNING}\n收益 {m['simple_return_vs_initial_capital']:.2%}；最大回撤 {m['max_drawdown']:.2%}；成交 {m['trade_count']} 笔。"
        log(message)
        return BacktestResult(True, message, path, signals, result['targets'])
    except Exception as exc:
        return BacktestResult(False, f'S000006 回测失败：{exc}')
