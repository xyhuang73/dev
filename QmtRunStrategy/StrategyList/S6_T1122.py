# coding: utf-8
"""S6：复制本文件到 QMT 内置 Python 编辑器，日线、副图；无需外部参数文件。

运行配置：
- backtest：点击回测；股票池、日期、资金、费用、滑点、基准和复权由QMT决定。
- paper：实时行情＋本地虚拟资金，使用下方 PAPER_INITIAL_CAPITAL 和模拟成本。
- live：填写 ACCOUNT_ID，在QMT实盘环境运行；使用独立策略账户。
POOL_SECTOR填写QMT板块名时，从QMT读取成分股；留空使用QMT股票池或主图。
指数主图不能直接交易；基准设置不会自动创建股票池。
默认POOL_ASOF=current，使用当前板块成分固定回测，存在历史成分选择偏差。
historical模式才查询开始日/首个回放日成分；需要对应历史板块数据，空值不自动回退。
PARAMS 是冻结的S6最优参数；SOURCE_RUN 指向项目中保留的原始报告。
原报告2021年样本内收益202.5594%，不是QMT验证收益或未来收益。

数据和运行限制：
下载股票池和000300.SH日线（后者仅供交易日日历）。state_start为资格回放起点，
不是回测起点；需更早的预热历史。QMT须提供pandas/numpy，语法兼容Python3.6。
相同行情的信号计算与原S6一致，QMT撮合、费用和数据差异会影响成交和收益。
本地验证通过，仍需客户端编译、回测和交易回报联调。
实时买入仅在开盘第一分钟尝试，未成交退出跨日保留；不自动撤单或追单。
模拟撮合不处理盘口排队/部分成交，实盘持仓以账户查询为准。

诊断和恢复：
默认只输出到QMT日志窗口，不访问文件系统。LOG_DIR可选填QMT允许的目录。
STATE_DIR留空时paper只在内存保存状态；实盘必须配置可写STATE_DIR以防重启重复委托。
DEBUG=True显示逐股条件；HALTED表示异常暂停，日志含完整堆栈。
改变参数/股票池前停止策略，核对未完成委托后归档旧状态；勿并行运行同名策略。
不确定委托不自动重报，须核对QMT真实订单，避免删状态后重复下单。
接口参考：https://dict.thinktrader.net/innerApi/variable_convention.html

【策略说明】
先建立突破资格，再用量价条件确认入场。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 收盘上穿买入均线建立资格。连续跌破、深跌或超过有效期则取消资格。
2. 资格有效时，要求放量突破前高、均线向上且收盘位置达到阈值，持仓不加仓。
3. 收盘高于买入均线，历史负斜率占比不超过上限，最新斜率不低于负容忍度，历史不足不买。

【卖出条件】
1. 收盘下穿卖出均线发出退出信号。入场资格失效本身不触发卖出。
"""
import os
import json
import math
import traceback
import hashlib
from datetime import datetime
from typing import TYPE_CHECKING

# QMT injects these functions. Type-only declarations avoid local IDE undefined-name warnings.
# Do not add runtime stubs: they would shadow QMT's real broker functions.
if TYPE_CHECKING:
    from typing import Any, Callable
    get_trade_detail_data: Callable[..., Any]
    passorder: Callable[..., Any]
    timetag_to_datetime: Callable[..., str]

import numpy as np
import pandas as pd

MODE = 'backtest'
POOL_SECTOR = '沪深300'  # QMT板块名称，例如'沪深300'或自定义板块；留空用QMT传入股票池/主图。
POOL_ASOF = 'current'  # current=当前成分固定回测；historical=历史成分，需对应数据。
ACCOUNT_ID = ''  # Required only for live; use a dedicated strategy account.
STRATEGY_NAME = 'S6_T1122'
PAPER_INITIAL_CAPITAL = 1000000.0  # Only local paper mode; QMT capital is backtest-only.
DIVIDEND_TYPE = 'follow'  # Follow QMT chart adjustment.
DEBUG = False
# Real-time entries are only attempted during the opening minute.
ENTRY_END = '093100'
LOG_DIR = ''  # Default: QMT log window only; optional QMT-permitted directory.
STATE_DIR = ''  # Optional for paper; required writable QMT-permitted directory for live.
_file_log_disabled = False
PARAMS = {'arm_max_age': 30,
 'breakout_buffer': 0.02,
 'breakout_window': 7,
 'commission_rate': 0.0003,
 'invalid_below_days': 1,
 'invalid_break_pct': 0.011,
 'latest_slope_tolerance': 0.0779,
 'ma_slope_days': 3,
 'ma_window': 35,
 'max_negative_slope_ratio': 0.1,
 'max_positions': 1,
 'min_close_location': 1.0,
 'min_volume_ratio': 2.1,
 'minimum_commission': 5.0,
 'sell_ma_window': 15,
 'slippage_bps': 5.0,
 'state_start': 20100101,
 'trend_lookback_days': 30,
 'volume_window': 20}

SOURCE_RUN = 'S000006-f040b22535d0457ebea81f6adfd61074'

class S6Core:
    def __init__(self, params):
        self.params = dict(params)

    def prepare_features(self, panel, cancel_check=lambda: False):
        p = panel.copy()
        p['datetime'] = pd.to_datetime(p.datetime)
        if p.duplicated(['datetime', 'vt_symbol']).any():
            raise ValueError('行情主键重复')
        cfg = self.params
        state_start = pd.to_datetime(str(cfg['state_start']), format='%Y%m%d')
        groups = []
        for _, g in p.groupby('vt_symbol', sort=True):
            if cancel_check():
                raise InterruptedError('回测已停止')
            g = g.sort_values('datetime').copy()
            ohlcv = g[['open', 'high', 'low', 'close', 'volume']].apply(pd.to_numeric, errors='coerce')
            valid = (np.isfinite(ohlcv).all(axis=1) & (ohlcv[['open','high','low','close']] > 0).all(axis=1)
                     & (ohlcv.volume > 0) & (ohlcv.high >= ohlcv[['open','close','low']].max(axis=1))
                     & (ohlcv.low <= ohlcv[['open','close']].min(axis=1)))
            g['data_valid'] = valid
            # Invalid sessions never generate signals; rolling windows require full valid history.
            c = ohlcv.close.where(valid)
            g['ma'] = c.rolling(cfg['ma_window']).mean()
            g['sell_ma'] = c.rolling(cfg['sell_ma_window']).mean()
            g['cross_up'] = (c > g.ma) & (c.shift() <= g.ma.shift())
            g['sell'] = (c < g.sell_ma) & (c.shift() >= g.sell_ma.shift())
            g['prior_high'] = ohlcv.high.where(valid).shift().rolling(cfg['breakout_window']).max()
            g['prior_volume'] = ohlcv.volume.where(valid).shift().rolling(cfg['volume_window']).mean()
            g['volume_ratio'] = ohlcv.volume / g.prior_volume.where(g.prior_volume > 0)
            g['close_location'] = (c - ohlcv.low) / (ohlcv.high - ohlcv.low).where(ohlcv.high > ohlcv.low)
            g['price_ok'] = c > g.prior_high * (1 + cfg['breakout_buffer'])
            g['volume_ok'] = g.volume_ratio >= cfg['min_volume_ratio']
            k = cfg['ma_slope_days']
            slope = (g.ma / g.ma.shift(k) - 1) / k
            slope = slope.replace([np.inf, -np.inf], np.nan)
            negative = slope.lt(0).astype(float).where(slope.notna())
            n = cfg['trend_lookback_days']
            ratio = negative.shift(1).rolling(n, min_periods=n).mean()
            g['ma_slope'] = slope
            g['negative_slope_ratio'] = ratio
            g['trend_history_ready'] = slope.notna() & ratio.notna()
            g['price_above_ma'] = c > g.ma
            g['negative_slope_ratio_ok'] = ratio <= cfg['max_negative_slope_ratio']
            g['latest_slope_ok'] = slope >= -cfg['latest_slope_tolerance']
            g['trend_ok'] = g.trend_history_ready & g.price_above_ma & g.negative_slope_ratio_ok & g.latest_slope_ok
            g['strength_ok'] = g.close_location >= cfg['min_close_location']
            g['exit_guard_ok'] = (c >= g.sell_ma) & ~g.sell
            armed, since, age, below = False, pd.NaT, 0, 0
            states = []
            for row_number, r in enumerate(g.itertuples()):
                if row_number % 1024 == 0 and cancel_check():
                    raise InterruptedError('回测已停止')
                event, reason = 'inactive', ''
                if r.datetime < state_start:
                    event = 'warmup'
                elif not r.data_valid or pd.isna(r.ma):
                    event = 'data_unavailable'
                else:
                    below = below + 1 if r.close < r.ma else 0
                    if armed:
                        age += 1
                    if below >= cfg['invalid_below_days']:
                        reason = 'consecutive_below_ma'
                    elif r.close < r.ma * (1 - cfg['invalid_break_pct']):
                        reason = 'deep_break_below_ma'
                    elif armed and cfg['arm_max_age'] and age >= cfg['arm_max_age']:
                        reason = 'age_expired'
                    if reason:
                        event = 'invalidated' if armed else 'inactive'
                        armed, since, age = False, pd.NaT, 0
                    elif r.cross_up and not armed:
                        armed, since, age, below = True, r.datetime, 0, 0
                        event = 'armed'
                    else:
                        event = 'retained' if armed else 'inactive'
                states.append((armed, since, age, below, event, reason))
            for i, name in enumerate(('armed','armed_since','armed_age','below_ma_count','state_event','invalid_reason')):
                g[name] = [s[i] for s in states]
            g['entry_ready'] = g.data_valid & g.armed & g[['price_ok','volume_ok','trend_ok','strength_ok','exit_guard_ok']].all(axis=1)
            g['buy'] = g.entry_ready
            g['entry_reason'] = np.where(g.buy, 'armed_volume_price_breakout', '')
            groups.append(g)
        if not groups:
            raise ValueError('没有股票行情')
        return pd.concat(groups, ignore_index=True)



def log(event, **fields):
    global _file_log_disabled
    row = dict(time=datetime.now().isoformat(), event=event, mode=MODE, **fields)
    line = json.dumps(row, ensure_ascii=True, default=str)
    print(line)
    if not LOG_DIR or _file_log_disabled:
        return
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, STRATEGY_NAME + '_' + MODE + '.jsonl'), 'a', encoding='utf8') as f:
            f.write(line + '\n')
    except Exception as exc:
        _file_log_disabled = True
        # Never recurse into log(): logging failure must not hide the original error.
        print('FILE_LOG_DISABLED: {}. Continue with QMT console logging.'.format(exc))


def save_state(C):
    if MODE == 'backtest' or not C.state_path:
        return
    tmp = C.state_path + '.tmp'
    with open(tmp, 'w', encoding='utf8') as f:
        json.dump(C.s6, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, C.state_path)


def qmt_date(value):
    """Parse dates strictly; -1/None are unset, never a date like '1'."""
    text = str(value).strip()
    for fmt in ('%Y%m%d', '%Y%m%d%H%M%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, fmt).strftime('%Y%m%d')
        except ValueError:
            pass
    return ''


def init(C, _pool_date=None):
    try:
        if MODE not in ('backtest', 'paper', 'live'):
            raise ValueError('MODE must be backtest, paper or live')
        if str(C.period).lower() not in ('1d', 'd', 'day'):
            raise ValueError('Select daily bars (1d) and subplot mode')
        if bool(C.do_back_test) != (MODE == 'backtest'):
            raise ValueError('MODE mismatch: backtest requires QMT Backtest; paper/live require Run')
        if MODE == 'live' and not ACCOUNT_ID:
            raise ValueError('Set ACCOUNT_ID before live mode')
        C.account = ACCOUNT_ID if MODE == 'live' else 'S6_BACKTEST'
        if MODE != 'paper':
            C.set_account(C.account)
        C.halted = True
        C.s6_waiting_date = False
        if POOL_SECTOR.strip():
            if POOL_ASOF not in ('current', 'historical'):
                raise ValueError('POOL_ASOF must be current or historical')
            if MODE == 'backtest' and POOL_ASOF == 'historical':
                pool_date = _pool_date or qmt_date(getattr(C, 'start', None))
                if not pool_date:
                    C.s6_waiting_date = True
                    log('WAIT_FIRST_BACKTEST_BAR', start_raw=getattr(C, 'start', None),
                        message='QMT start date unset; resolve sector on first replay bar')
                    return
                C.s6_universe = list(C.get_stock_list_in_sector(POOL_SECTOR.strip(), pool_date) or [])
            else:
                pool_date = 'current_snapshot'
                if MODE == 'backtest':
                    print('【股票池口径】使用当前QMT板块成分固定回测，不是历史成分；结果存在成分选择偏差。')
                C.s6_universe = list(C.get_stock_list_in_sector(POOL_SECTOR.strip()) or [])
            log('QMT_SECTOR_POOL', sector=POOL_SECTOR, asof=POOL_ASOF, date=pool_date, count=len(C.s6_universe))
        else:
            C.s6_universe = list(C.get_universe() or [])
            if not C.s6_universe:
                code = str(getattr(C, 'stockcode', '') or '')
                market = str(getattr(C, 'market', '') or '')
                if code and market:
                    C.s6_universe = [code if '.' in code else code + '.' + market]
                    log('CHART_UNIVERSE_FALLBACK', symbols=C.s6_universe)
        C.s6_universe = sorted(set(str(s).strip().upper() for s in C.s6_universe))
        index_symbols = [s for s in C.s6_universe if
                         (s.endswith('.SH') and s.startswith('000')) or
                         (s.endswith('.SZ') and s.startswith('399'))]
        if not C.s6_universe or index_symbols:
            print('【股票池未就绪，已停止】QMT没有提供可直接交易的股票池，或池中含指数：' + str(index_symbols))
            print('单股回测：在“基本信息”的默认品种选择股票，或在股票日线图运行；基准可保留000300。')
            print("多股回测：在代码顶部填写 POOL_SECTOR = '你的QMT板块名'，例如明确选择沪深300时填写'沪深300'。")
            print('板块为空：current模式请检查QMT板块列表；historical模式另需对应历史成分数据。没有执行交易。')
            return
        initial_capital = float(C.capital) if MODE == 'backtest' else PAPER_INITIAL_CAPITAL
        if not math.isfinite(initial_capital) or initial_capital <= 0:
            raise ValueError('Initial capital must be positive')
        C.s6_end = qmt_date(getattr(C, 'end', None)) if MODE == 'backtest' else ''
        if MODE == 'backtest' and not C.s6_end:
            log('BAR_BOUNDED_HISTORY', end_raw=getattr(C, 'end', None),
                message='Read history through current replay day; QMT controls end date')
        C.history_data = None
        C.history_features = {}
        C.core = S6Core(PARAMS)
        C.cached = None
        C.cached_day = None
        C.halted = False
        identity = json.dumps([PARAMS, POOL_ASOF, C.s6_universe, ACCOUNT_ID, getattr(C, 'dividend_type', DIVIDEND_TYPE), initial_capital], sort_keys=True)
        C.fingerprint = hashlib.sha256(identity.encode()).hexdigest()
        C.state_path = ''
        if MODE != 'backtest':
            if STATE_DIR:
                os.makedirs(STATE_DIR, exist_ok=True)
                C.state_path = os.path.join(STATE_DIR, STRATEGY_NAME + '_' + MODE + '_state.json')
            elif MODE == 'live':
                raise ValueError('Live requires writable STATE_DIR permitted by QMT; no orders were sent')
            else:
                log('PAPER_MEMORY_ONLY', message='Restart resets virtual cash/positions; STATE_DIR is optional')
        C.s6 = dict(fingerprint=C.fingerprint, last_day='', exits=[], submitted={},
                    cash=initial_capital, positions={}, marks={}, equity=initial_capital)
        if C.state_path and os.path.exists(C.state_path):
            with open(C.state_path, encoding='utf8') as f:
                C.s6 = json.load(f)
            if C.s6['fingerprint'] != C.fingerprint:
                raise ValueError('State/config mismatch: archive old state before changing configuration')
        save_state(C)  # Verify persistence before any live order can be submitted.
        log('INIT', source=SOURCE_RUN, params=PARAMS, symbols=len(C.s6_universe),
            numpy=np.__version__, pandas=pd.__version__, state=C.state_path,
            universe=C.s6_universe, capital=initial_capital,
            start=getattr(C, 'start', ''), end=getattr(C, 'end', ''),
            benchmark=getattr(C, 'benchmark', ''), adjustment=getattr(C, 'dividend_type', 'follow'))
    except Exception:
        C.halted = True
        log('INIT_ERROR', traceback=traceback.format_exc())
        raise


def normalize_frame(df, symbol):
    g = df.copy()
    # QMT daily index normally YYYYMMDD; numeric epoch timestamps also supported.
    idx = pd.Index(g.index).astype(str)
    if len(idx) and len(idx[0]) == 13 and idx[0].isdigit():
        dates = pd.to_datetime(pd.Index(g.index).astype('int64'), unit='ms', utc=True).tz_convert('Asia/Shanghai').tz_localize(None)
    else:
        dates = pd.to_datetime(idx.str.slice(0, 8), format='%Y%m%d', errors='coerce')
        if dates.isna().any():
            dates = pd.to_datetime(g.index, errors='raise')
    g['datetime'] = dates.normalize()
    g['vt_symbol'] = symbol
    return g.reset_index(drop=True)


def load_features(C, day):
    if C.cached_day == day:
        return C.cached
    warm = (pd.Timestamp(str(PARAMS['state_start'])) - pd.Timedelta(days=2 * max(
        PARAMS['ma_window'] + PARAMS['ma_slope_days'] + PARAMS['trend_lookback_days'],
        PARAMS['sell_ma_window'], PARAMS['breakout_window'], PARAMS['volume_window']) + 60)).strftime('%Y%m%d')
    if MODE == 'backtest' and C.s6_end and C.history_data is not None:
        data = C.history_data
    else:
        data = C.get_market_data_ex(['open', 'high', 'low', 'close', 'volume'],
            C.s6_universe + ['000300.SH'], period='1d', start_time=warm,
            end_time=C.s6_end if MODE == 'backtest' and C.s6_end else day, count=-1,
            dividend_type=DIVIDEND_TYPE, fill_data=False, subscribe=False)
        if MODE == 'backtest' and C.s6_end:
            C.history_data = data
    calendar = normalize_frame(data['000300.SH'], '000300.SH')
    previous = calendar.loc[calendar.datetime < pd.Timestamp(day), 'datetime']
    if previous.empty:
        raise ValueError('Missing market calendar/history: download 000300.SH daily data')
    previous = previous.max()
    signals, opens, closes = {}, {}, {}
    for symbol in sorted(C.s6_universe):
        frame = data.get(symbol)
        if frame is None or frame.empty:
            log('MISSING_DATA', symbol=symbol, day=day)
            continue
        g = normalize_frame(frame, symbol)
        history = g[g.datetime < pd.Timestamp(day)]
        if history.empty:
            continue
        if MODE == 'backtest' and C.s6_end:
            if symbol not in C.history_features:
                C.history_features[symbol] = C.core.prepare_features(g)
            full = C.history_features[symbol]
            f = full[full.datetime < pd.Timestamp(day)]
        else:
            f = C.core.prepare_features(history)
        last = f.iloc[-1]
        closes[symbol] = float(last.close)
        if last.datetime == previous:
            signals[symbol] = last
        else:
            log('STALE_SIGNAL_SKIPPED', symbol=symbol, last=str(last.datetime), required=str(previous))
        today = g[g.datetime == pd.Timestamp(day)]
        if not today.empty:
            opens[symbol] = float(today.iloc[-1].open)
    C.cached = (signals, opens, closes)
    C.cached_day = day
    log('DATA_READY', day=day, previous=str(previous), symbols=len(signals), opens=len(opens))
    return C.cached


def account_snapshot(C, day):
    if MODE == 'paper':
        pos = C.s6['positions']
        return C.s6['cash'], {s: (p['qty'], p['qty'] if p['date'] < day else 0) for s, p in pos.items()}, []
    accounts = get_trade_detail_data(C.account, 'stock', 'account')
    if not accounts:
        raise RuntimeError('No account snapshot returned')
    positions = get_trade_detail_data(C.account, 'stock', 'position')
    orders = get_trade_detail_data(C.account, 'stock', 'order')
    pos = {}
    for p in positions:
        symbol = p.m_strInstrumentID + '.' + p.m_strExchangeID
        if p.m_nVolume > 0:
            pos[symbol] = (int(p.m_nVolume), int(p.m_nCanUseVolume))
    if MODE == 'live' and any(s not in C.s6_universe for s in pos):
        raise RuntimeError('Use a dedicated strategy account: unrelated positions found')
    return float(accounts[0].m_dAvailable), pos, orders


def fee(qty, price, sell, day):
    # Backtest engine applies the QMT UI fees; never charge embedded research fees twice.
    if MODE == 'backtest':
        return 0.0
    tax = (0.0005 if day >= '20230828' else 0.001) if sell else 0
    return max(PARAMS['minimum_commission'], qty * price * PARAMS['commission_rate']) + qty * price * (tax + 0.00001)


def submit(C, day, symbol, sell, qty, price):
    side = 'SELL' if sell else 'BUY'
    key = day + '_' + symbol + '_' + side
    if key in C.s6['submitted']:
        log('DUPLICATE_SKIPPED', key=key)
        return False
    # Persist BEFORE submission: uncertain submissions must never auto-retry.
    C.s6['submitted'][key] = 'intent'
    save_state(C)
    if MODE == 'paper':
        cost = fee(qty, price, sell, day)
        if sell:
            C.s6['cash'] += qty * price - cost
            del C.s6['positions'][symbol]
        else:
            C.s6['cash'] -= qty * price + cost
            C.s6['positions'][symbol] = dict(qty=qty, date=day)
        C.s6['submitted'][key] = 'paper_filled'
    else:
        passorder(24 if sell else 23, 1101, C.account, symbol, 11, price, qty,
                  STRATEGY_NAME, 0 if MODE == 'backtest' else 1, key, C)
        C.s6['submitted'][key] = 'sent_not_confirmed'
    save_state(C)
    log('ORDER', key=key, qty=qty, price=price, status=C.s6['submitted'][key])
    return True


def handlebar(C):
    if getattr(C, 's6_waiting_date', False):
        try:
            first_day = timetag_to_datetime(C.get_bar_timetag(C.barpos), '%Y%m%d')
            if not qmt_date(first_day):
                raise ValueError('QMT replay bar has no valid date: ' + str(first_day))
            init(C, first_day)
        except Exception:
            C.s6_waiting_date = False
            C.halted = True
            log('DEFERRED_INIT_ERROR', traceback=traceback.format_exc())
            return
    if getattr(C, 'halted', True):
        return
    try:
        day = timetag_to_datetime(C.get_bar_timetag(C.barpos), '%Y%m%d')
        if MODE != 'backtest':
            if not C.is_last_bar() or day != datetime.now().strftime('%Y%m%d'):
                return
            clock = datetime.now().strftime('%H%M%S')
            if clock < '093000' or clock > '145700' or '113000' < clock < '130000':
                return
        else:
            clock = '093000'
        if C.s6['last_day'] == day:
            return
        signals, opens, closes = load_features(C, day)
        cash, positions, orders = account_snapshot(C, day)
        # Do not overlap outstanding account orders; statuses 53/54/56/57 are terminal.
        active = [o for o in orders if int(o.m_nOrderStatus) not in (53, 54, 56, 57)]
        if active:
            log('WAIT_PENDING_ORDERS', count=len(active), day=day)
            return
        exits = set(C.s6['exits']) & set(positions)
        for symbol, row in signals.items():
            if DEBUG or row.buy or row.sell:
                log('SIGNAL', symbol=symbol, day=day, buy=bool(row.buy), sell=bool(row.sell),
                    armed=bool(row.armed), volume_ratio=row.volume_ratio,
                    negative_slope_ratio=row.negative_slope_ratio, price_ok=bool(row.price_ok),
                    trend_ok=bool(row.trend_ok), strength_ok=bool(row.strength_ok))
            if row.sell and symbol in positions:
                exits.add(symbol)
        C.s6['exits'] = sorted(exits)
        save_state(C)
        ticks = C.get_full_tick(list(set(signals) | set(positions))) if MODE != 'backtest' else {}
        equity = cash + sum(q[0] * closes.get(s, C.s6['marks'].get(s, 0)) for s, q in positions.items())
        # Use prior closing equity for portfolio sizing, as the project replay does.
        budget_equity = C.s6.get('equity', equity) if MODE == 'backtest' else equity
        slots = len(positions)
        sold = False
        for sell, candidates in [(True, sorted(exits)), (False, sorted(s for s, r in signals.items() if r.buy and not r.sell))]:
            for symbol in candidates:
                if not sell and (symbol in positions or slots >= PARAMS['max_positions'] or clock > ENTRY_END):
                    continue
                if MODE == 'live' and sold and not sell:
                    continue  # Wait until next callback confirms sale before reinvesting.
                op = opens.get(symbol, 0) if MODE == 'backtest' else float(ticks.get(symbol, {}).get('open', 0))
                mark = closes.get(symbol, 0)
                if not math.isfinite(op) or op <= 0 or mark <= 0:
                    log('REJECT', symbol=symbol, reason='missing open/previous close')
                    continue
                if (not sell and op >= mark * 1.05) or (sell and op <= mark * .95):
                    log('REJECT', symbol=symbol, reason='baseline conservative 5 percent opening gap')
                    continue
                reference = op if MODE == 'backtest' else float(ticks.get(symbol, {}).get('lastPrice', 0))
                if reference <= 0:
                    continue
                slip = 0.0 if MODE == 'backtest' else PARAMS['slippage_bps'] / 10000
                price = round(reference * (1 - slip if sell else 1 + slip), 2)
                if sell:
                    qty = positions[symbol][1]
                else:
                    budget = min(cash, budget_equity / PARAMS['max_positions'])
                    qty = int(budget / price / 100) * 100
                    while qty > 0 and qty * price + fee(qty, price, False, day) > budget:
                        qty -= 100
                if qty <= 0:
                    log('REJECT', symbol=symbol, reason='insufficient cash or sellable quantity')
                    continue
                if submit(C, day, symbol, sell, qty, price):
                    if sell:
                        sold = True
                        if MODE == 'paper':
                            cash = C.s6['cash']
                            slots -= 1
                            exits.discard(symbol)
                        elif MODE == 'backtest':
                            cash, positions, unused_orders = account_snapshot(C, day)
                            slots = len(positions)
                    else:
                        cash -= qty * price + fee(qty, price, False, day)
                        slots += 1
        C.s6['exits'] = sorted(exits)
        C.s6['marks'].update(closes)
        C.s6['equity'] = equity
        # Live/paper wait for a later callback to confirm sells; duplicate keys prevent repeat orders.
        if MODE == 'backtest' or not sold:
            C.s6['last_day'] = day
        save_state(C)
        log('DAY_COMPLETE', day=day, cash=cash, positions=positions, equity=equity)
    except Exception:
        C.halted = True
        log('HALTED', day=locals().get('day'), traceback=traceback.format_exc())
        # No automatic retry after an ambiguous broker response.


def order_callback(C, order):
    log('ORDER_CALLBACK', remark=getattr(order, 'm_strRemark', ''),
        status=getattr(order, 'm_nOrderStatus', None),
        traded=getattr(order, 'm_nVolumeTraded', None),
        message=getattr(order, 'm_strCancelInfo', ''))


def deal_callback(C, deal):
    log('DEAL_CALLBACK', remark=getattr(deal, 'm_strRemark', ''),
        symbol=getattr(deal, 'm_strInstrumentID', ''), volume=getattr(deal, 'm_nVolume', None),
        price=getattr(deal, 'm_dPrice', None))


def orderError_callback(C, order_args, error):
    C.halted = True
    log('ORDER_ERROR_HALTED', arguments=str(order_args), error=str(error))
