"""已训练模型推理：共享训练特征；扣费排序，沿用固定H日退出和仓位限制。

【策略说明】
日线模型按扣费收益排序，固定预测周期退出。
以下为源码默认规则，参数覆盖以实际运行配置为准。

【买入条件】
1. 预测毛收益扣减成本及模型安全边际后为正，按排名和资金限制开仓。

【卖出条件】
1. 买入日计为首日，第 H 日收盘发出卖出信号，下一可成交开盘退出。
"""
import numpy as np
import pandas as pd
from .unified_score_strategy import UnifiedScoreStrategy
from .daily_accumulation_follow_strategy import DailyAccumulationFollowStrategy
from quant.research.daily_ridge.dataset import build_samples, FEATURES
from quant.research.daily_ridge.trainer import load_model, predict


class FrozenRidgeStrategy(UnifiedScoreStrategy):
    def __init__(self, config, costs, capital, cancel_check=lambda: False):
        super().__init__(config, costs, capital, cancel_check)
        self.frozen = load_model(config['trained_model'])
        if self.frozen['config']['strategy_id'] != 'S000003':
            raise ValueError('模型与策略不匹配')
        self.p['horizon'] = self.frozen['config']['horizon']
        # 单个岭回归没有模型分歧估计，不冒充bootstrap不确定性。
        self.p['kappa'] = 0
        self.model_snapshots = [self.frozen]

    def prepare_features(self, panel, benchmark):
        f = DailyAccumulationFollowStrategy.prepare_features(self, panel, benchmark)
        m = self.frozen
        samples = build_samples(panel, benchmark, m['config']['window'], m['config']['horizon'])
        f = f.merge(samples[['datetime', 'vt_symbol', *FEATURES]], on=['datetime', 'vt_symbol'], validate='one_to_one')
        valid = np.isfinite(f[FEATURES]).all(axis=1) & (f.datetime > pd.Timestamp(m['selected_through']))
        f['predicted_mean'] = np.nan
        f.loc[valid, 'predicted_mean'] = predict(m, f.loc[valid, FEATURES].to_numpy())
        f['model_std'] = 0.0
        f['estimated_cost'] = [self.cost(self.capital*self.config['portfolio']['weight_max'], d) for d in f.datetime]
        f['score'] = f.predicted_mean - f.estimated_cost - self.p['margin']
        return f
