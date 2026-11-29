"""Dispatch registered ES strategies to their event replay, never a placeholder success."""
from __future__ import annotations

from collections.abc import Callable

from .base import BacktestEngine
from ..models import BacktestJobConfig, BacktestResult


class EventDrivenBacktestEngine(BacktestEngine):
    """运行正式注册的事件回放适配器。"""

    mode_id = "event"

    def run(self, job: BacktestJobConfig, *, progress: Callable[[str], None] | None = None) -> BacktestResult:
        from quant.strategy.registry import get_strategy_spec
        spec = get_strategy_spec(job.strategy_key)
        if not spec or 'event' not in spec.supported_modes or not spec.event_runner:
            return BacktestResult(False, '当前策略尚未支持正式事件回测，请选择 ES 事件策略。')
        from importlib import import_module
        module, name = spec.event_runner.rsplit('.', 1)
        return getattr(import_module(module), name)(job, progress=progress)
