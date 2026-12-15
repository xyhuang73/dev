"""Local-only daily PTrade subset. Strategy code must be trusted."""
import ast
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

from quant.strategy.small_cap_event import ES10_PTR_KEY, ES11_PTR_KEY

from .models import BacktestResult

ROOT = Path(__file__).resolve().parents[1]
ENGINE_ID = 'ptrade-local-daily-v1'
MINUTE_ENGINE_ID = 'ptrade-local-minute-es10-v5'
DEFAULTS = dict(fast=5, slow=20)


def period_for(key):
    return '1m' if key in (ES10_PTR_KEY, ES11_PTR_KEY) else '1d'


def engine_for(key):
    if key == ES11_PTR_KEY:
        return 'ptrade-local-minute-es11-white-v1'
    return MINUTE_ENGINE_ID if period_for(key) == '1m' else ENGINE_ID


def script_path(key, source_variant='analysis'):
    if not re.fullmatch(r'E?S\d{6}', key):
        raise ValueError('无效策略编号')
    if source_variant not in ('analysis', 'platform'):
        raise ValueError('未知 PTrade 源码版本')
    if key == ES11_PTR_KEY:
        return ROOT / 'PTradeStrategy' / 'ES11_white_ptr.py'
    if key == ES10_PTR_KEY:
        if source_variant == 'platform':
            return ROOT / 'PTradeStrategy' / 'ES10_white_ptr.py'
        from quant.strategy.es10_variants import SOURCES
        return ROOT / SOURCES['ptrade']
    return ROOT / 'PTradeStrategy' / (key + '_PTR.py')


def unavailable(key, source_variant='analysis'):
    path = script_path(key, source_variant)
    if not path.is_file():
        return f'缺少 PTrade 策略文件：{path.name}'
    if key == ES11_PTR_KEY and source_variant != 'platform':
        return 'ES11 PTrade 仅提供工作台平台回测版'
    if key not in ('S000004', ES10_PTR_KEY, ES11_PTR_KEY):
        return 'PTrade 变体尚未注册或完成 API 和撮合验收。'
    return ''


def es9_parameters(params):
    """Keep the decision layer in ES9's security-code namespace."""
    values = dict(params)
    def to_jq(code):
        return code.replace('.SS', '.XSHG').replace('.SZ', '.XSHE')
    if isinstance(values.get('ma_benchmark'), str):
        values['ma_benchmark'] = to_jq(values['ma_benchmark'])
    if isinstance(values.get('defensive_assets'), list):
        values['defensive_assets'] = [to_jq(s) if isinstance(s, str) else s for s in values['defensive_assets']]
    return values


def params_for(raw, key='S000004'):
    if key == ES10_PTR_KEY:
        from quant.strategy.es10_variants import PARAMETER_SCHEMA
        schema = PARAMETER_SCHEMA
        values = schema.validate(es9_parameters(raw))
        def to_ptr(code):
            return code.replace('.XSHG', '.SS').replace('.XSHE', '.SZ')
        values['ma_benchmark'] = to_ptr(values['ma_benchmark'])
        values['defensive_assets'] = [to_ptr(s) for s in values['defensive_assets']]
        return values
    params = {**DEFAULTS, **raw}
    if set(params) != set(DEFAULTS) or any(type(v) is not int for v in params.values()):
        raise ValueError('PTrade 参数仅支持整数 fast、slow')
    if not 2 <= params['fast'] < params['slow'] <= 120:
        raise ValueError('PTrade 参数要求 2 ≤ fast < slow ≤ 120')
    return params


def validate_job(job):
    if job.strategy_key in (ES10_PTR_KEY, ES11_PTR_KEY) and job.backtest_mode != 'event':
        raise ValueError('PTrade 小市值择时仅支持事件回测')
    reason = unavailable(job.strategy_key, job.ptrade_source_variant)
    if job.ptrade_source_variant == 'platform' and job.strategy_params:
        raise ValueError('平台版仅使用源码内固化参数')
    if reason:
        raise ValueError(reason)
    if job.execution_period != period_for(job.strategy_key) or job.market_data_source != 'localdata_t':
        raise ValueError(f'该 PTrade 策略仅支持 LocalData-T / {period_for(job.strategy_key)}')
    if getattr(job, 'single_stock_symbol', None):
        raise ValueError('PTrade 单股分析尚未验收')


def freeze(source, raw, key='S000004'):
    if not raw:
        return source
    params = params_for({**source_parameters(key, source), **raw}, key)
    text = source.decode('utf-8-sig')
    targets = [n for n in ast.parse(text).body if isinstance(n, ast.Assign)
               and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
               and n.targets[0].id == 'PARAMS']
    if len(targets) != 1:
        raise ValueError('策略须提供唯一的 PARAMS 赋值')
    assignment = targets[0]
    lines = text.splitlines(keepends=True)
    lines[assignment.lineno - 1:assignment.end_lineno] = [f'PARAMS = {params!r}\n']
    return ''.join(lines).encode('utf-8')


def source_parameters(key, source=None):
    source = script_path(key).read_bytes() if source is None else source
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id == 'PARAMS':
            if key == ES11_PTR_KEY:
                return ast.literal_eval(node.value)
            return params_for(ast.literal_eval(node.value), key)
    raise ValueError('策略未声明 PARAMS')


class PTradeProgress:
    """Read only complete worker events, retaining the offset across polls."""

    def __init__(self, folder, notify):
        self.path = folder / 'progress.jsonl'
        self.notify = notify
        self.offset = 0

    def poll(self):
        latest = None
        try:
            with self.path.open('rb') as stream:
                stream.seek(self.offset)
                while line := stream.readline():
                    if not line.endswith(b'\n'):
                        break  # Worker was writing this line; retry it next poll.
                    self.offset = stream.tell()
                    latest = json.loads(line)
        except FileNotFoundError:
            return  # Worker is still starting up.
        if latest is not None:
            self.notify(latest['percent'], latest['label'])


def input_stamp(key, status_stamp=None):
    from .jq_run_service import data_stamp
    base = data_stamp(key)
    if period_for(key) != '1m':
        return base
    from quant.gateway.jq_listing_directory import ListingDirectory
    from quant.gateway.security_status import HistoricalSecurityStatus
    if status_stamp is None:
        try:
            status_stamp = HistoricalSecurityStatus.configured().stamp
        except (OSError, ValueError, KeyError):
            # In history view a bad input must not prevent opening old results.
            return 'unavailable'
    try:
        listing = ListingDirectory.configured()
        dimensions = tuple(hashlib.sha256(path.read_bytes()).hexdigest() for path in (listing.current, listing.retired))
    except (OSError, ValueError):
        return 'unavailable'
    return hashlib.sha256(repr((base, dimensions, status_stamp)).encode()).hexdigest()


def replay_summary(total_return, gap_count=0):
    message = f'PTrade 本地回放总收益 {total_return:.2%}。'
    if gap_count:
        message += f'个股行情数据警告：{gap_count}条。'
    return message


def compact_replay_message(message):
    # Format legacy rows for display only, keeping the original log intact.
    if not message.startswith('PTrade 本地回放总收益 '):
        return message
    message = re.sub(r'。无更名记录 \d+ 只，仅按无标记处理，见 security_unmarked\.csv', '', message)
    message = re.sub(r'。个股数据警告：(\d+) 条，见 minute_data_issues\.csv。', r'。个股行情数据警告：\1条。', message)
    return message + '。' if message.endswith('%') else message


class PTradeSearchInputsChanged(ValueError):
    """Stop a study without consuming a trial if its inputs are no longer comparable."""


def run_ptrade(job, *, progress=None):
    engine = engine_for(job.strategy_key)
    minute = period_for(job.strategy_key) == '1m'
    try:
        validate_job(job)
        from datetime import date
        def day(value):
            value = str(value).replace('-', '')
            return date.fromisoformat(value)
        start, end = day(job.start_date), day(job.end_date)
        capital = float(job.initial_capital)
        if start > end or not math.isfinite(capital) or capital <= 0:
            raise ValueError('回测区间或初始资金无效')
        raw = job.strategy_params
        path = script_path(job.strategy_key, job.ptrade_source_variant)
        original = path.read_bytes()
        source = freeze(original, raw, job.strategy_key)
        params = source_parameters(job.strategy_key, source)
        status_config = {}
        if minute:
            from quant.gateway.security_status import HistoricalSecurityStatus, POLICY
            status_config = dict(security_status_policy=POLICY,
                                 security_status_stamp=HistoricalSecurityStatus.configured().stamp)
        if job.strategy_key == ES11_PTR_KEY:
            status_config.update(industry_reconstruction=True, market_history_source='LocalData-T')
        job.data_stamp = input_stamp(job.strategy_key, status_config.get('security_status_stamp'))
        expected = getattr(job, 'expected_ptrade_search_inputs', None)
        if expected is not None and expected != (engine, job.data_stamp, hashlib.sha256(original).hexdigest()):
            raise PTradeSearchInputsChanged('PTrade 引擎、策略源码或数据快照已变化；请重新启动寻参。')
        folder = ROOT / 'reports' / 'ptrade_local' / uuid4().hex
        job.run_id = folder.name
        job.resolved_strategy_params = params
        folder.mkdir(parents=True)
        (folder / 'strategy.py').write_bytes(source)
        cfg = dict(backend_key='ptrade', engine_id=engine, run_id=job.run_id,
                   strategy_key=job.strategy_key, strategy_source=path.relative_to(ROOT).as_posix(),
                   strategy_source_variant=job.ptrade_source_variant,
                   strategy_sha256=hashlib.sha256(source).hexdigest(),
                   parameters=params, data_stamp=job.data_stamp, dataset_id=job.dataset_id, **status_config,
                   start=str(start), end=str(end), capital=capital, execution_period=period_for(job.strategy_key), source='T',
                   market_data_source='localdata_t', matching='minute-close-immediate-with-preopen-queue-v2' if minute else 'next-open-raw-v1',
                   commission_rate=params['commission_rate'] if minute else .0003,
                   minimum_commission=params['minimum_commission'] if minute else 5,
                   sell_tax=params['sell_tax'] if minute else .0005)
        (folder / 'config.json').write_text(json.dumps(cfg, indent=2), encoding='utf-8')
        if progress:
            progress(f'PTrade 本地回测（{cfg["execution_period"]}）：读取行情并运行模拟账本')
        cancel = getattr(job, 'cancel_check', lambda: False)
        notify = getattr(job, 'replay_progress', None)
        replay = PTradeProgress(folder, notify) if minute and notify else None
        with (folder / 'console.log').open('w', encoding='utf-8') as log:
            worker = 'scripts.ptrade_minute_run' if minute else 'scripts.ptrade_offline_run'
            with subprocess.Popen([sys.executable, '-X', 'utf8', '-m', worker, str(folder)],
                                  cwd=ROOT, stdout=log, stderr=subprocess.STDOUT) as process:
                try:
                    while True:
                        if cancel():
                            return BacktestResult(False, '回测已停止', engine_id=engine)
                        try:
                            code = process.wait(timeout=.2)
                            break
                        except subprocess.TimeoutExpired:
                            if replay:
                                replay.poll()
                finally:
                    if process.poll() is None:
                        process.kill()
        if replay:
            replay.poll()
        if code:
            tail = (folder / 'console.log').read_text(encoding='utf-8', errors='replace').splitlines()
            raise ValueError(f'{tail[-1] if tail else "worker 失败"}；日志：{folder / "console.log"}')
        result = json.loads((folder / 'metrics.json').read_text(encoding='utf-8'))
        message = replay_summary(result['total_return'], result.get('quote_gap_count', 0))
        return BacktestResult(True, message,
                              str(folder / 'metrics.json'), engine_id=engine,
                              total_return=result['total_return'])
    except PTradeSearchInputsChanged:
        raise
    except Exception as exc:
        return BacktestResult(False, f'PTrade 回测失败：{exc}', engine_id=engine)
