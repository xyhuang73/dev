"""显式、稳定的正式策略注册表。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from .parameters import ParameterDefinition, ParameterSchema, infer_definitions
from .spec import StrategySpec


def _replace(definitions: dict[str, ParameterDefinition], name: str, **changes: Any) -> None:
    current = definitions[name]
    values = current.__dict__.copy()
    values.update(changes)
    definitions[name] = ParameterDefinition(**values)


def _s000001_schema() -> ParameterSchema:
    from InnerStrategy.strategies.S000001_qixingaozhao_etf_rotation_strategy import DEFAULT_PARAMS

    defs = infer_definitions(DEFAULT_PARAMS)
    _replace(defs, "lookback_days", minimum=3, maximum=250, step=1, searchable=True, description="动量回看交易日")
    _replace(defs, "holdings_num", minimum=1, maximum=20, step=1, searchable=True, description="目标持仓数量")
    _replace(defs, "loss", minimum=0.5, maximum=1.0, step=0.01, searchable=True)
    _replace(defs, "volume_lookback", minimum=2, maximum=60, step=1, searchable=True)
    _replace(defs, "volume_threshold", minimum=1.0, maximum=20.0, step=0.1, searchable=True)
    _replace(defs, "short_lookback_days", minimum=2, maximum=120, step=1, searchable=True)
    _replace(defs, "sell_ma_window", minimum=1, maximum=250, step=1, searchable=True)
    _replace(defs, "sell_upper_ratio", minimum=1.0, maximum=3.0, step=0.01, searchable=True)
    _replace(defs, "sell_lower_ratio", minimum=0.1, maximum=1.0, step=0.01, searchable=True)
    _replace(defs, "sell_priority", choices=("lower_first", "upper_first", "by_open"))
    _replace(defs, "sell_trigger_mode", choices=("tp_sl", "tp_only", "sl_only"))

    def _score_bounds(params: dict[str, Any]) -> str | None:
        return "min_score_threshold 必须小于 max_score_threshold" if params["min_score_threshold"] >= params["max_score_threshold"] else None

    return ParameterSchema(tuple(defs.values()), (_score_bounds,))


def _s000002_defaults() -> dict[str, Any]:
    from InnerStrategy.slss_strategy_config import load_slss_strategy_config, slss_strategy_config_to_dict

    return slss_strategy_config_to_dict(load_slss_strategy_config())


def _s000002_schema() -> ParameterSchema:
    defs = infer_definitions(_s000002_defaults())
    _replace(defs, "decision_mode", choices=("threshold", "cross_section_rank"), searchable=True)
    _replace(defs, "cross_section_long_top_n", minimum=1, maximum=100, step=1, searchable=True)
    _replace(defs, "cross_section_short_min_rank", minimum=2, maximum=1000, step=1, searchable=True)
    _replace(defs, "cross_section_short_bottom_n", minimum=0, maximum=100, step=1, searchable=True)
    _replace(defs, "buy_threshold", minimum=-100.0, maximum=100.0, step=0.1, searchable=True)
    _replace(defs, "sell_threshold", minimum=-100.0, maximum=100.0, step=0.1, searchable=True)
    _replace(defs, "fixed_lot", minimum=1, maximum=1_000_000, step=100)
    _replace(defs, "alpha_prepare_workers", minimum=1, maximum=64, step=1)

    def _rank_bounds(params: dict[str, Any]) -> str | None:
        if params["decision_mode"] == "cross_section_rank" and params["cross_section_short_min_rank"] <= params["cross_section_long_top_n"]:
            return "cross_section_short_min_rank 必须大于 cross_section_long_top_n"
        return None

    return ParameterSchema(tuple(defs.values()), (_rank_bounds,))


_STRATEGY_DIR = Path(__file__).resolve().parents[2] / 'InnerStrategy' / 'strategies'


def _source_exists(module: str) -> bool:
    return (_STRATEGY_DIR / f'{module}.py').is_file()


def invalidate_strategy_specs() -> None:
    _registry.cache_clear()


@lru_cache(maxsize=1)
def _registry() -> dict[str, StrategySpec]:
    specs: tuple[StrategySpec, ...] = ()
    specs += (
        StrategySpec(
            strategy_id="S000001",
            strategy_version="1.0.0",
            display_name="七星高照 ETF 轮动",
            module="S000001_qixingaozhao_etf_rotation_strategy",
            class_name="QixingaozhaoEtfRotationStrategy",
            vector_runner="BackTest.qixingaozhao_backtest_runner.run_qixingaozhao_backtest",
            parameter_schema=_s000001_schema(),
            supported_modes=("vector",),
            asset_types=("etf", "stock"),
            warmup_bars=250,
        ),
    )
    if _source_exists("S000002_stratified_ls_sharpe_equal_weight_strategy"):
        specs += (
            StrategySpec(
                strategy_id="S000002",
                strategy_version="1.0.0",
                display_name="分层多空夏普等权策略",
                module="S000002_stratified_ls_sharpe_equal_weight_strategy",
                class_name="StratifiedLongShortSharpeEqualWeightStrategy",
                vector_runner="BackTest.vector_slss_runner.run_vector_slss_backtest",
                parameter_schema=_s000002_schema(),
                supported_modes=("vector",),
                asset_types=("stock",),
                warmup_bars=60,
            ),
        )
    if _source_exists("S000003_objective_strategy"):
        specs += (StrategySpec(
            strategy_id="S000003", strategy_version="3.0.0",
            display_name="双目标函数利润策略",
            module="S000003_objective_strategy",
            class_name="ObjectiveStrategy",
            vector_runner="BackTest.daily_accumulation_backtest_runner.run_daily_accumulation_backtest",
            parameter_schema=ParameterSchema((
                ParameterDefinition("variant", "str", "C", choices=("A", "B", "C")),
                ParameterDefinition("strategy_config", "object", {}),
                ParameterDefinition("commission_rate", "float", 0.0003, minimum=0, maximum=0.01),
                ParameterDefinition("minimum_commission", "float", 5.0, minimum=0),
                ParameterDefinition("slippage_bps", "float", 5.0, minimum=0, maximum=100),
            )), supported_modes=("vector",), warmup_bars=120,
        ),)
    from InnerStrategy.strategies.S000004_ma_breakout import SCHEMA
    specs += (StrategySpec(
        strategy_id="S000004", strategy_version="1.1.0",
        display_name="单均线突破（S4）", module="S000004_ma_breakout",
        class_name="MaBreakoutStrategy",
        vector_runner="BackTest.ma_breakout_backtest_runner.run_ma_breakout_backtest",
        parameter_schema=SCHEMA, supported_modes=("vector", "paper"),
        asset_types=("stock",), warmup_bars=251,
    ),)
    from InnerStrategy.strategies.S000005_armed_breakout import SCHEMA as ARMED_SCHEMA
    specs += (StrategySpec(
        strategy_id="S000005", strategy_version="1.0.0",
        display_name="资格保持与量价突破（S5）", module="S000005_armed_breakout",
        class_name="ArmedBreakoutStrategy",
        vector_runner="BackTest.armed_breakout_backtest_runner.run_armed_breakout_backtest",
        parameter_schema=ARMED_SCHEMA, supported_modes=("vector", "paper"),
        asset_types=("stock",), warmup_bars=311,
    ),)
    from InnerStrategy.strategies.S000006_slope_filtered_breakout import SCHEMA as SLOPE_SCHEMA
    specs += (StrategySpec(
        strategy_id="S000006", strategy_version="1.0.0",
        display_name="历史斜率过滤与量价突破（S6）", module="S000006_slope_filtered_breakout",
        class_name="SlopeFilteredBreakoutStrategy",
        vector_runner="BackTest.slope_filtered_breakout_backtest_runner.run_slope_filtered_breakout_backtest",
        parameter_schema=SLOPE_SCHEMA, supported_modes=("vector", "paper"),
        asset_types=("stock",), warmup_bars=561,
    ),)
    runner = 'BackTest.slope_filtered_breakout_backtest_runner.run_slope_filtered_breakout_backtest'
    if _source_exists('S000007_breakout_seven'):
        from InnerStrategy.strategies.S000007_breakout_seven import SignalSeven

        specs += (StrategySpec(strategy_id=SignalSeven.strategy_id, strategy_version=SignalSeven.strategy_version,
            display_name='向量·不限资金撮合', module='S000007_breakout_seven', class_name='SignalSeven',
            vector_runner=runner, parameter_schema=SignalSeven.parameter_schema, warmup_bars=561),)
        if _source_exists('ES000007_breakout_seven'):
            from InnerStrategy.strategies.ES000007_breakout_seven import EventSeven

            specs += (StrategySpec(strategy_id=EventSeven.strategy_id, strategy_version=EventSeven.strategy_version,
                display_name='事件·最低总市值', module='ES000007_breakout_seven', class_name='EventSeven',
                vector_runner='', event_runner=runner, parameter_schema=EventSeven.parameter_schema,
                supported_modes=('event',), warmup_bars=561),)
    if _source_exists('ES000008_small_cap_timing') and _source_exists('ES000008_小市值15天择时'):
        from InnerStrategy.strategies.ES000008_small_cap_timing import SmallCapTiming
        specs += (StrategySpec(strategy_id='ES000008', strategy_version='1.0.0',
            display_name='事件·小市值15天择时（隔周调仓）', module='ES000008_small_cap_timing',
            class_name='SmallCapTiming', vector_runner='', event_runner='BackTest.jq_registered.run_registered',
            parameter_schema=SmallCapTiming.parameter_schema, supported_modes=('event',)),)
    if _source_exists('ES000009_modular_small_cap'):
        from InnerStrategy.strategies.ES000009_modular_small_cap import ModularSmallCapTiming
        specs += (StrategySpec(strategy_id=ModularSmallCapTiming.strategy_id,
            strategy_version=ModularSmallCapTiming.strategy_version,
            display_name='事件·小市值择时（模块化）', module='ES000009_modular_small_cap',
            class_name='ModularSmallCapTiming', vector_runner='', event_runner='BackTest.jq_registered.run_registered',
            parameter_schema=ModularSmallCapTiming.parameter_schema, supported_modes=('event',)),)
    from .es10_variants import ES13_V3_SOURCE, ES13_V2_SOURCE, ES13_SOURCE, ES11_V4_SOURCE, ES11_V3_SOURCE, ES12_SOURCE, ES11_SOURCE, PARAMETER_SCHEMA, SOURCES, joinquant_schema
    from .small_cap_event import ES10_JQ_KEY, ES10_PTR_KEY, ES13_V3_KEY, ES13_V2_KEY, ES13_JQ_KEY, ES11_V4_KEY, ES11_V3_KEY, ES12_JQ_KEY, ES11_JQ_KEY

    for key, backend, source, title in (
        (ES10_JQ_KEY, 'joinquant', SOURCES['joinquant'], '小市值择时'),
        (ES10_PTR_KEY, 'ptrade', SOURCES['ptrade'], '小市值择时'),
        (ES13_V3_KEY, 'joinquant', ES13_V3_SOURCE, '双候选池与动态整仓止盈'),
        (ES13_V2_KEY, 'joinquant', ES13_V2_SOURCE, '双候选池与相对强势试探'),
        (ES13_JQ_KEY, 'joinquant', ES13_SOURCE, '小市值双排名与独立试探仓'),
        (ES11_V4_KEY, 'joinquant', ES11_V4_SOURCE, 'ES11_V4 试探仓独立名额'),
        (ES11_V3_KEY, 'joinquant', ES11_V3_SOURCE, 'ES11_V3 双排名提前修复'),
        (ES12_JQ_KEY, 'joinquant', ES12_SOURCE, '小市值双排名与扩散恢复'),
        (ES11_JQ_KEY, 'joinquant', ES11_SOURCE, '小市值双排名与扩散恢复'),
    ):
        runner = 'BackTest.jq_registered.run_registered' if backend == 'joinquant' else 'BackTest.ptrade_runner.run_ptrade'
        if _source_exists(source.stem):
            specs += (StrategySpec(strategy_id=key, strategy_version='1.0.0', module=source.stem, class_name='',
                display_name=title, vector_runner='', event_runner=runner, supported_modes=('event',),
                parameter_schema=joinquant_schema(source=source) if backend == 'joinquant' else PARAMETER_SCHEMA,
                script_source=source.as_posix()),)
    return {spec.strategy_id: spec for spec in specs}


def get_strategy_spec(strategy_id: str) -> StrategySpec | None:
    return _registry().get(strategy_id)


def list_strategy_specs() -> tuple[StrategySpec, ...]:
    return tuple(_registry().values())
