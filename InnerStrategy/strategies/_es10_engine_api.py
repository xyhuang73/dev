"""供静态检查使用的本地回测宿主声明。策略运行时由各自引擎提供实际对象。"""
from logging import Logger
from typing import Any, Callable

class EngineLogger(Logger):
    def set_level(self, channel: str, level: str) -> None: ...


# 两种引擎均提供的名称
cancel_order: Callable[..., Any]
g: Any
get_fundamentals: Callable[..., Any]
get_index_stocks: Callable[..., Any]
get_open_orders: Callable[..., Any]
log: EngineLogger
order_target: Callable[..., Any]
order_target_value: Callable[..., Any]
set_slippage: Callable[..., Any]

# 聚宽兼容引擎
OrderCost: Callable[..., Any]
OrderStatus: Any
PriceRelatedSlippage: Callable[..., Any]
get_all_securities: Callable[..., Any]
get_current_data: Callable[..., Any]
get_industries: Callable[..., Any]
get_industry: Callable[..., Any]
get_price: Callable[..., Any]
get_security_info: Callable[..., Any]
get_valuation: Callable[..., Any]
history: Callable[..., Any]
query: Callable[..., Any]
run_daily: Callable[..., Any]
run_weekly: Callable[..., Any]
set_benchmark: Callable[..., Any]
set_option: Callable[..., Any]
set_order_cost: Callable[..., Any]
valuation: Any

# PTrade 分钟分析引擎
normalize_security_code: Callable[[str], str]
get_Ashares: Callable[..., Any]
get_history: Callable[..., Any]
get_stock_blocks: Callable[..., Any]
get_stock_info: Callable[..., Any]
get_stock_status: Callable[..., Any]
get_trading_day: Callable[..., Any]
is_trade: Callable[..., Any]
set_commission: Callable[..., Any]
set_universe: Callable[..., Any]
