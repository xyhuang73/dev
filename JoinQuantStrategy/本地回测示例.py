# 聚宽兼容探针：网页与本地使用同一份文件，回测频率选日。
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
