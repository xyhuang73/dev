"""Local single-axis and paired parameter sweeps; every point uses one frozen job."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Event, local
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
import math

from PySide6.QtCore import QThread, Signal
from .strategy_parameter_validation import FLAT_ANALYSIS_KEYS, validate


def context_key(context):
    """Compare execution conditions, excluding transient run and resolved fields."""
    result = {k: v for k, v in context.items() if k not in (
        'run_id', 'resolved_strategy_params', 'strategy_params', 'cancel_check')}
    for key in ('start_date', 'end_date'):
        result[key] = str(result.get(key, '')).replace('-', '')
    return result


def sweep_validator(context):
    if context.get('backend_key') == 'ptrade':
        from .ptrade_runner import params_for
        return lambda values: params_for(values, context['strategy_key'])
    return validate


def saved_sweeps(folder, base, context, space=None):
    """Read validated snapshots. With base=None, search across reference configurations."""
    wanted_context = context_key(context)
    if wanted_context.get('data_stamp') == 'unavailable':
        return []  # A catalog read error is not evidence of identical input data.
    matches = []
    check = sweep_validator(context)
    for path in sorted(folder.glob('SENS-*.json'), reverse=True):
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
            saved_base = saved['config']
            if (base is not None and saved_base != base) or context_key(saved['context']) != wanted_context:
                continue
            if space is not None and saved['space'] != space:
                continue
            pair = saved.get('pair')
            if pair is None:
                expected = make_sweep(saved_base, saved['space'], check=check)
                fields = ('config', 'parameter', 'offset', 'delta')
            else:
                expected = make_pair_sweep(saved_base, saved['space'], pair, saved['radius'], check=check)
                fields = ('config', 'parameter', 'offset', 'delta', 'pair_offsets', 'pair_values')
            if len(saved['points']) != len(expected):
                continue
            for actual, point in zip(saved['points'], expected):
                if (any(actual[k] != point[k] for k in fields)
                        or (point['status'] == '跳过' and actual['status'] != '跳过')):
                    raise ValueError('Invalid sweep point')
            matches.append(saved)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
            continue
    return matches


def reuse_successes(points, snapshots):
    successes = {}
    for snapshot in snapshots:  # newest valid success wins
        for point in snapshot['points']:
            score = point.get('total_return')
            if point.get('status') == '成功' and type(score) in (int, float) and math.isfinite(score):
                successes.setdefault(json.dumps(point['config'],sort_keys=True),point)
    for point in points:
        saved = successes.get(json.dumps(point['config'],sort_keys=True))
        if saved and point['status'] != '跳过':
            point.update(status='成功', total_return=saved['total_return'],
                         reason=saved.get('reason', ''), report=saved.get('report', ''))
    return points


def _axis(base, path, spec):
    keys = path.split('.')
    original = base
    for key in keys:
        original = original[key]
    lo, hi, step = (Decimal(str(spec[k])) for k in ('low', 'high', 'step'))
    if type(original) not in (int, float) or not all(v.is_finite() for v in (lo, hi, step)) or step <= 0 or lo > hi:
        raise ValueError(path + ' 范围或步长不合法')
    if type(original) is int and step != step.to_integral_value():
        raise ValueError(path + ' 整数参数步长必须是整数')
    if not lo <= Decimal(str(original)) <= hi:
        raise ValueError(path + ' 参考值不在允许范围内')
    return keys, original, lo, hi, step


def _set_value(config, keys, value):
    node = config
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value


def make_sweep(base, space, *, check=validate):
    check(base)
    points = []
    for path, spec in space.items():
        keys, original, lo, hi, step = _axis(base, path, spec)
        for offset in range(-5, 6):
            value = Decimal(str(original)) + offset * step
            config = deepcopy(base)
            actual = type(original)(value)
            _set_value(config, keys, actual)
            reason = ''
            try:
                if not lo <= value <= hi:
                    raise ValueError('超出允许范围')
                check(config)
            except (ValueError, TypeError, KeyError) as exc:
                reason = str(exc)
            points.append(dict(parameter=path, offset=offset, delta=float(step * offset),
                               value=actual, center=original, config=config,
                               status='跳过' if reason else '待运行', reason=reason,
                               total_return=None, report=''))
    return points


def make_pair_sweep(base, space, pair, radius=2, *, check=validate):
    """Return the full independent grid around the selected reference configuration."""
    if (not isinstance(pair, (tuple, list)) or len(pair) != 2
            or pair[0] == pair[1] or set(space) != set(pair)):
        raise ValueError('请选择两个不同的可搜索数值参数。')
    if type(radius) is not int or not 1 <= radius <= 5:
        raise ValueError('双参数分析步数必须在 1～5 之间。')
    check(base)
    axes = [_axis(base, path, space[path]) for path in pair]
    steps = range(-radius, radius+1)
    points = []
    for y in steps:
        for x in steps:
            config = deepcopy(base)
            values, problems = [], []
            for path, (keys, original, lo, hi, step), offset in zip(pair, axes, (x, y)):
                value = Decimal(str(original)) + offset * step
                actual = type(original)(value)
                values.append(actual)
                _set_value(config, keys, actual)
                if not lo <= value <= hi:
                    problems.append(path + ' 超出允许范围')
            if not problems:
                try:
                    check(config)
                except (ValueError, TypeError, KeyError) as exc:
                    problems.append(str(exc))
            points.append(dict(parameter=' × '.join(pair), offset=abs(x)+abs(y), delta=None,
                               pair_offsets=[x, y], pair_values=values, value=values, config=config,
                               status='跳过' if problems else '待运行', reason='；'.join(problems),
                               total_return=None, report=''))
    return points


def evaluate_sweep(job, points, run, cancelled=lambda: False, progress=lambda text: None,
                   updated=lambda points: None, max_workers=1):
    # Group identical configurations before dispatch: all axes share one centre.
    groups = {}
    for point in sorted(points, key=lambda p: p['offset'] != 0):
        if point['status'] == '待运行':
            groups.setdefault(json.dumps(point['config'], sort_keys=True), []).append(point)
    slot = local()  # Feature caches are private to each execution slot.

    def execute(point):
        if cancelled():
            return dict(status='未运行', total_return=None, reason='分析已停止，尚未运行此参数', report='')
        offsets = ', '.join(f'{n:+d}' for n in point.get('pair_offsets', [point['offset']]))
        progress(f"敏感性分析：{point['parameter']} = {point['value']}（偏移 {offsets} 步）")
        params = deepcopy(point['config']) if job.strategy_key in FLAT_ANALYSIS_KEYS else {
            **job.effective_strategy_params(), 'strategy_config': deepcopy(point['config'])}
        current = replace(job, strategy_params=params, backtest_mode='event' if job.strategy_key.startswith('ES') else 'vector', run_id=None)
        if not hasattr(slot, "features"):
            slot.features = {}
        current.feature_cache = slot.features
        current.compact_report = True
        current.cancel_check = cancelled
        try:
            result = run(current, progress=progress)
            score = result.total_return if result.ok else None
            ok = result.ok and score is not None and math.isfinite(score)
            diagnostic = result.diagnostic_report_path
            reason = result.message if not result.ok else ('' if ok else '回测未返回有限收益')
            outcome = dict(status='成功' if ok else ('仅供诊断' if diagnostic else '失败'),
                              total_return=score if ok else None,
                              reason=reason, report=diagnostic or result.excel_path or '')
        except Exception as exc:
            outcome = dict(status='失败', total_return=None, reason=str(exc), report='')
        if cancelled() and outcome['status'] == '失败' and outcome['reason'] == '回测已停止':
            outcome.update(status='已停止',total_return=None,reason='当前参数回测已中断')
        return outcome

    def publish(group, outcome):
        for point in group:
            point.update(outcome)
        updated(deepcopy(points))

    pending = iter(groups.values())
    if max_workers == 1:
        for group in pending:
            if cancelled():
                break
            publish(group, execute(group[0]))
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            active = {}
            while True:
                while len(active) < max_workers and not cancelled():
                    group = next(pending, None)
                    if group is None:
                        break
                    active[pool.submit(execute, group[0])] = group
                if not active:
                    break
                finished, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in finished:
                    publish(active.pop(future), future.result())
    if cancelled():
        for point in points:
            if point['status'] == '待运行':
                point.update(status='未运行',reason='分析已停止，尚未运行此参数')
    return points


class SensitivityWorker(QThread):
    progress = Signal(str)
    updated = Signal(object)
    done = Signal(object)

    def __init__(self, job, points, parent, max_workers=1):
        super().__init__(parent)
        self.job, self.points = deepcopy(job), deepcopy(points)
        self.max_workers = max_workers
        self.cancel_event = Event()
        self.stopped = False

    def requestInterruption(self):
        self.cancel_event.set()
        super().requestInterruption()

    def run(self):
        from .runner import run_backtest
        evaluate_sweep(self.job, self.points, run_backtest,
                       self.cancel_event.is_set, self.progress.emit, self.updated.emit, self.max_workers)
        # QThread clears its interruption flag after exiting; retain the outcome
        # for queued GUI slots and the persisted partial-result snapshot.
        self.stopped = self.isInterruptionRequested()
        self.done.emit(self.points)
