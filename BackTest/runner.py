# -*- coding: utf-8 -*-
"""
正式账户回测的唯一入口。历史模式仅用于校验策略参数合同，不再决定成交引擎。
"""
from __future__ import annotations

from collections.abc import Callable

from .models import BacktestJobConfig, BacktestResult
from .adapters.job_config_adapter import job_to_run_config

def run_backtest(
    job: BacktestJobConfig,
    *,
    progress: Callable[[str], None] | None = None,
) -> BacktestResult:
    """
    统一入口；后续可在此增加参数校验、计时与指标汇总。

    progress: 可选进度文本回调（对话框追加等）；各引擎内部对关键步骤应 ``print``。
    """
    # GUI 仍提交旧 BacktestJobConfig；在唯一入口完成新合同校验和参数冻结。
    try:
        run_config = job_to_run_config(job)
    except (TypeError, ValueError) as exc:
        return BacktestResult(False, f"回测配置无效: {exc}")
    job.resolved_strategy_params = dict(run_config.strategy_params)
    job.run_id = run_config.run_id

    from .jq_registered import run_registered
    return run_registered(job, progress=progress)
