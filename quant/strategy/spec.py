"""策略稳定注册信息。"""
from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import Callable

from .parameters import ParameterSchema
from .small_cap_event import analysis_display_id


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    strategy_version: str
    display_name: str
    module: str
    class_name: str
    vector_runner: str
    parameter_schema: ParameterSchema
    supported_modes: tuple[str, ...] = ("vector",)
    asset_types: tuple[str, ...] = ("stock",)
    warmup_bars: int = 0

    event_runner: str | None = None
    script_source: str | None = None

    def load_strategy_class(self) -> type:
        if self.script_source is not None:
            raise ValueError(f'{self.strategy_id} 是脚本策略，没有内部策略类')
        if not self.module.startswith(self.strategy_id + '_') or not self.module.isidentifier():
            raise ValueError(f'内部策略模块名必须以 {self.strategy_id}_ 开头：{self.module}')
        return getattr(import_module(f'InnerStrategy.strategies.{self.module}'), self.class_name)

    def load_vector_runner(self) -> Callable:
        module_name, function_name = self.vector_runner.rsplit(".", 1)
        return getattr(import_module(module_name), function_name)

    def legacy_entry(self) -> dict[str, str]:
        return {
            "id": self.strategy_id,
            "label": f"{analysis_display_id(self.strategy_id)} | {self.display_name}" + (f" | {self.class_name}" if self.class_name else ""),
            "module": self.module,
            "class": self.class_name,
            "version": self.strategy_version,
        }

