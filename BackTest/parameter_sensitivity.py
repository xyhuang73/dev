"""One-at-a-time local parameter sweeps; every point uses one frozen job."""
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


def saved_sweeps(folder, base, context, space=None):
    """Read compatible old and new snapshots; one interrupted run can't hide earlier successes."""
    matches = []
    for path in sorted(folder.glob('SENS-*.json'), reverse=True):
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
            if saved['config'] != base or context_key(saved['context']) != context_key(context):
                continue
            if space is not None and saved['space'] != space:
                continue
            expected = make_sweep(base, saved['space'])
            if len(saved['points']) != len(expected):
                continue
            for actual, point in zip(saved['points'], expected):
                if any(actual[k] != point[k] for k in ('config','parameter','offset','delta')):
                    raise ValueError('Invalid sweep point')
            matches.append(saved)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return matches


def reuse_successes(points, snapshots):
    successes = {}
    for snapshot in snapshots:  # newest valid success wins
        for point in snapshot['points']:
            score = point.get('total_return')
            if point['status'] == '成功' and isinstance(score, (int,float)) and math.isfinite(score):
                successes.setdefault(json.dumps(point['config'],sort_keys=True),point)
    for point in points:
        saved = successes.get(json.dumps(point['config'],sort_keys=True))
        if saved and point['status'] != '跳过':
            point.update({k:saved[k] for k in ('status','total_return','reason','report')})
    return points


def make_sweep(base, space):
    validate(base)
    points = []
    for path, spec in space.items():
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
        for offset in range(-5, 6):
            value = Decimal(str(original)) + offset * step
            config = deepcopy(base)
            node = config
            for key in keys[:-1]:
                node = node[key]
            node[keys[-1]] = type(original)(value)
            reason = ''
            try:
                if not lo <= value <= hi:
                    raise ValueError('超出允许范围')
                validate(config)
            except (ValueError, TypeError, KeyError) as exc:
                reason = str(exc)
            points.append(dict(parameter=path, offset=offset, delta=float(step * offset),
                               value=node[keys[-1]], center=original, config=config,
                               status='跳过' if reason else '待运行', reason=reason,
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
        progress(f"敏感性分析：{point['parameter']} = {point['value']}（偏移 {point['offset']:+d} 步）")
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
