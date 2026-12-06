"""Only daily-close strategies carrying a tested runtime adapter are selectable."""

from quant.strategy.registry import list_strategy_specs
from InnerStrategy.strategies.S000004_ma_breakout import MaBreakoutStrategy
from InnerStrategy.strategies.S000005_armed_breakout import ArmedBreakoutStrategy
from InnerStrategy.strategies.S000006_slope_filtered_breakout import SlopeFilteredBreakoutStrategy

ADAPTERS = {
    cls.strategy_id: cls
    for cls in (
        MaBreakoutStrategy,
        ArmedBreakoutStrategy,
        SlopeFilteredBreakoutStrategy,
    )
}


def available():
    return [
        s
        for s in list_strategy_specs()
        if s.strategy_id in ADAPTERS and "paper" in s.supported_modes
    ]


PAPER = "模拟"
LIVE = "实盘"


def mode_of(value):
    modes = {PAPER: PAPER, LIVE: LIVE, "实时模拟": PAPER, "实盘只读": LIVE}
    if value not in modes:
        raise ValueError("未知交易模式")
    return modes[value]
