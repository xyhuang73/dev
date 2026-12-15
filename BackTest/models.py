# -*- coding: utf-8 -*-
"""
回测任务与结果的轻量数据模型（与 Config/backtest.json 字段对齐）。
"""
from __future__ import annotations

from quant.strategy.small_cap_event import ES10_PTR_KEY, FIXED_ANALYSIS_BACKENDS, SMALL_CAP_EVENT_KEYS
from dataclasses import dataclass, field
from typing import Any, Literal, TYPE_CHECKING

if TYPE_CHECKING:
    from quant.engine.contracts import SignalFrame, TargetPosition

# 与引擎注册表一致：向量 = 全截面/矩阵一次性算收益；事件 = 按 K 线或逐笔驱动
BacktestMode = Literal["vector", "event"]


@dataclass
class BacktestJobConfig:
    """旧 GUI 的回测任务模型；由适配器转换为新 ``RunConfig``。"""

    initial_capital: float
    start_date: str
    end_date: str
    factor_key: str  # InnerStrategy inner_registry 因子编号，如 F000001
    strategy_key: str  # 策略编号，如 S000001
    backtest_mode: BacktestMode
    strategy_params: dict[str, Any] = field(default_factory=dict)
    resolved_strategy_params: dict[str, Any] = field(default_factory=dict, init=False, repr=False)
    run_id: str | None = None
    dataset_id: str = "local-current"
    universe_id: str = "configured-current"
    market_data_source: str = "localdata_q"
    universe_size: int = 39
    random_seed: int = 0

    execution_period: str | None = None  # 成交撮合周期；不改变策略信号频率
    backend_key: str = 'joinquant'
    ptrade_source_variant: Literal['analysis', 'platform'] = 'analysis'

    def __post_init__(self):
        self.backend_key = FIXED_ANALYSIS_BACKENDS.get(self.strategy_key, self.backend_key)
        if self.backend_key != 'joinquant':
            self.execution_period = self.execution_period or ('1m' if self.strategy_key == ES10_PTR_KEY else '1d')
            return
        if self.strategy_key in SMALL_CAP_EVENT_KEYS:
            # Persist in analysis context: older strict/estimated-limit runs are not comparable.
            self.stock_gap_policy = 'skip-unusable-stock-query-v1'
        if self.execution_period is None:
            self.execution_period = '1m' if self.strategy_key in ({'ES000007'} | SMALL_CAP_EVENT_KEYS) else '1d'
        if self.execution_period not in ('1d', '1m'):
            raise ValueError('撮合周期必须为 1d 或 1m')
        if self.strategy_key in SMALL_CAP_EVENT_KEYS and self.execution_period != '1m':
            raise ValueError(f'{self.strategy_key} 盘中调仓与风控要求分钟撮合')
        if self.execution_period == '1m' and self.strategy_key not in ({'S000007', 'ES000007'} | SMALL_CAP_EVENT_KEYS):
            raise ValueError('此策略尚未适配分钟撮合')

    def describe(self) -> str:
        """生成简短说明，供占位引擎与日志使用。"""
        return (
            f"资金={self.initial_capital}, 区间={self.start_date}~{self.end_date}, "
            f"因子 id={self.factor_key}, 策略 id={self.strategy_key}, 模式={self.backtest_mode}, 撮合周期={self.execution_period}, "
            f"显式参数={len(self.strategy_params)}项"
        )

    def effective_strategy_params(self) -> dict[str, Any]:
        """返回经 Schema 校验后的运行参数；入口外调用时兼容原始覆盖项。"""
        return dict(self.resolved_strategy_params or self.strategy_params)


@dataclass
class BacktestResult:
    """引擎运行结果；后续可扩展收益指标、净值序列等字段。"""

    ok: bool
    message: str
    # 策略回测生成的 Excel 报告绝对路径（未生成时为 None）
    excel_path: str | None = None
    signal_frame: SignalFrame | None = None
    target_positions: TargetPosition | None = None

    engine_id: str | None = None
    total_return: float | None = None
    diagnostic_report_path: str | None = None  # 可查看的完整账本，不是成功业绩
