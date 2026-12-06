"""S6 orchestration; one feature/replay path for portfolio and single-stock analysis."""
from uuid import uuid4
import hashlib
import pandas as pd

from BackTest.models import BacktestResult
from BackTest.ma_breakout_backtest_runner import load_panel, save_run, ROOT, WARNING
from BackTest.qixingaozhao_backtest_runner import _fetch_panel
from InnerStrategy.strategies.S000006_slope_filtered_breakout import SlopeFilteredBreakoutStrategy
from quant.engine.close_signal_backtest import replay


def run_slope_filtered_breakout_backtest(job, *, progress=None):
    log = progress or (lambda text: None)
    try:
        from InnerStrategy.strategies.S000007_breakout_seven import SignalSeven
        from InnerStrategy.strategies.ES000007_breakout_seven import EventSeven
        strategy = {'S000006': SlopeFilteredBreakoutStrategy, 'S000007': SignalSeven,
                    'ES000007': EventSeven}[job.strategy_key](job.effective_strategy_params())
        policy = {'S000007':'independent_lots', 'ES000007':'smallest_cap'}.get(job.strategy_key, 'portfolio')
        minute_reader = None
        if job.execution_period == '1m':
            from quant.data.seven_minute_quotes import MinuteQuotes
            minute_reader = MinuteQuotes(job.market_data_source)
        mode_label = '日线信号 / 个股1分钟撮合（09:31–09:35）' if minute_reader else '日线信号 / 次日开盘撮合'
        warning = WARNING.replace('5%开盘跳幅','5%分钟跳幅') if minute_reader else WARNING
        cfg = strategy.params
        state_start = pd.to_datetime(str(cfg['state_start']), format='%Y%m%d')
        if state_start > pd.Timestamp(job.start_date):
            raise ValueError('资格状态起点 state_start 不得晚于回测开始日期')
        cancel = getattr(job, 'cancel_check', lambda: False)
        warm = (state_start - pd.Timedelta(days=2 * (max(cfg['ma_window'] + cfg['ma_slope_days'] + cfg['trend_lookback_days'], cfg['sell_ma_window'], cfg['breakout_window'], cfg['volume_window'])) + 60)).strftime('%Y-%m-%d')
        log(f'{job.strategy_key}：从 {state_start:%Y-%m-%d} 固定起点回放资格；A有效 AND 量价突破，{mode_label}。')
        panel = load_panel(job, progress, history_start=warm)
        if cancel():
            raise InterruptedError('回测已停止')
        features = strategy.prepare_features(panel, cancel)
        calendar = _fetch_panel(['000300.SH'], job.start_date, job.end_date, progress, job.market_data_source)
        if calendar.empty:
            raise ValueError('缺少同源沪深300交易日日历，不能保证买单仅下一交易日有效')
        dates = sorted(pd.to_datetime(calendar.datetime).dt.normalize().unique())
        result = replay(features, job.start_date, job.end_date, job.initial_capital, cfg, cancel, market_dates=dates, execution=policy, minute_reader=minute_reader)
        coverage = {symbol: str(g.datetime.min().date()) for symbol, g in features.groupby('vt_symbol')}
        limited = sorted(symbol for symbol, g in features.groupby('vt_symbol') if not (g.datetime.lt(state_start) & g.ma.notna()).any())
        metadata = dict(signal_period='1d', execution_period=job.execution_period, state_start=str(state_start.date()), state_initialization='armed=False at fixed state_start; no inference from initial price',
                        history_first_dates=coverage, initialization_limited_symbols=limited,
                        calendar_source=f'{job.market_data_source}:000300.SH', calendar_sha256=hashlib.sha256(str(dates).encode()).hexdigest(),
                        candidate_order='symbol ascending (same baseline as S4)',
                        execution='next market session open; unfilled entries expire; persistent exits; no same-day volume used to decide open fill; exploratory fill assumption')
        if policy != 'portfolio':
            metadata.update(parameter_origin='PS-S000006-894bbacf755f055c (S6 参数196)', execution_policy=policy,
                            candidate_order=('all eligible symbols, 100 shares each' if policy=='independent_lots' else
                                             'signal-close total_mv ascending (万元); symbol breaks ties; top 1 only; no substitution'),
                            return_definition=('closed net P&L / closed buy cost including fees; open P&L separate'
                                               if policy=='independent_lots' else 'ending marked account equity / initial cash - 1'))
            if policy == 'independent_lots': metadata['initial_capital'] = '不适用'
        if minute_reader is not None:
            missing = sum(str(r).startswith('缺少个股分钟行情') for r in result['diagnostics'].get('reason', []))
            if missing and not any(minute_reader.sources.values()):
                raise ValueError('所有待执行股票日均缺少个股分钟行情，请导入 LocalData-T 个股1m或检查年度CSV目录；未使用日线代替。')
            metadata.update(signal_period='1d', execution_period='1m', execution='09:31–09:35 T分钟记录：按分钟均价加减滑点并限制于高低价内，10%成交量上限，买单窗口末撤余量，卖单跨日持续',
                            minute_sources=minute_reader.sources, missing_order_days=missing, warning=warning)
            log(f'{mode_label}；分钟数据来源（股票日）：{minute_reader.sources}；缺分钟行情的订单日 {missing}，未回退日线。')
        result['run_metadata'] = metadata
        if limited:
            log(f'资格初始化受限 {len(limited)} 只：从数据就绪后首次上穿建立资格；名单已写入报告。')
        if hasattr(job, 'validation_bundle'):
            positions = result['positions'].copy()
            pending = {(pd.Timestamp(r.datetime), r.symbol) for r in result['targets'].records if r.reason == 'pending_exit'}
            if not positions.empty:
                positions['pending_reason'] = ['均线下穿' if (pd.Timestamp(r.datetime), r.vt_symbol) in pending else '' for r in positions.itertuples()]
            job.validation_bundle.update(strategy_key=job.strategy_key, features=features, positions=positions,
                trades=result['trades'], equity=result['equity'], diagnostics=result['diagnostics'].to_dict('records'),
                start=pd.Timestamp(job.start_date), end=pd.Timestamp(job.end_date), codes=sorted(features.vt_symbol.unique()),
                initial_capital=job.initial_capital, run_metadata=metadata)
            if getattr(job, 'single_stock_symbol', None):
                return BacktestResult(True, f'{job.strategy_key} 单股独立分析完成（未与其他股票竞争）。')
        directory = ROOT / 'reports' / 'runs' / (job.strategy_key + '-' + uuid4().hex)
        path, signals = save_run(job, strategy, features, result, directory)
        m = result['metrics']
        if policy == 'independent_lots':
            rate = '无已平仓样本' if m['matched_return'] is None else f"{m['matched_return']:.2%}"
            message = f"S000007 已平仓撮合收益 {rate}；净利润 {m['realized_net_profit']:.2f} 元；闭合 {m['closed_round_trips']} 笔；期末未平仓 {m['open_positions']} 只。\n{warning}"
        else:
            message = f"{job.strategy_key} 资格保持＋量价突破\n{warning}\n收益 {m['simple_return_vs_initial_capital']:.2%}；最大回撤 {m['max_drawdown']:.2%}；成交 {m['trade_count']} 笔。"
        if policy == 'smallest_cap':
            on_cost = m['return_on_traded_buy_cost']
            message += f"\n期末权益 {m['final_equity']:.2f} 元，扣费净利润 {m['net_profit']:.2f} 元；累计实际买入成本 {m['total_buy_cost']:.2f} 元。"
            if on_cost is not None:
                message += f" 按累计买入成本计收益 {on_cost:.2%}（非账户收益率）。"
        if minute_reader is not None:
            message = f"{mode_label}；缺分钟行情订单日 {missing}。\n" + message
        if minute_reader is None and policy != 'portfolio':
            message = mode_label + '\n' + message
        log(message)
        return BacktestResult(True, message, path, signals, result['targets'])
    except Exception as exc:
        return BacktestResult(False, f'{job.strategy_key} 回测失败：{exc}')
