# 聚宽兼容探针：网页与本地使用同一份文件，回测频率选日。
"""【策略说明】
日线开盘交替下单的兼容性探针。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 未持有 600000.XSHG 时买入 100 股。

【卖出条件】
1. 持有且可卖数量至少 100 股时卖出 100 股。
"""
from jqdata import *


def initialize(context):
    set_benchmark('000300.XSHG')
    set_option('avoid_future_data', True)
    run_daily(rebalance, time='open')


def rebalance(context):
    code = '600000.XSHG'
    if code not in context.portfolio.positions:
        order(code, 100)
    elif context.portfolio.positions[code].closeable_amount >= 100:
        order(code, -100)
