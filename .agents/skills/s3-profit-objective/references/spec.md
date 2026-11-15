# 公式和参数

## 计算

m=log(Ct/Ct-L)；z=log(Vt/前L日均量)；mz=m*z；d=(Ct-MA_L)/ATR_W。ATR使用简单平均真实波幅，TR=max(high-low,abs(high-prev_close),abs(low-prev_close))。无有效价格/成交量/ATR时不产生预测。
y=Open(t+H+1)/Open(t+1)-1。训练标签结束日期必须早于预测时点。
每个模型从连续日期块有放回重采样，同日保留全部股票。单独拟合mean/scale，将特征标准化，最小化mean((y-intercept-X beta)^2)+regularization*sum(beta²)，截距不惩罚。
mu=所有模型预测平均值；s=预测样本标准差(ddof=1)。s是模型分歧，不是收益波动或覆盖率保证。
买入B=mu-buy_uncertainty_weight*s-round_cost；卖出S=-mu+sell_uncertainty_weight*s-sell_cost。
买入/卖出严格超过对应threshold。候选按B降序，同分按成交额降序、股票代码升序。
预测不等于最终交易利润。动态退出改变持有时长，必须完整回测。

## 可编辑参数

所有收益率/比例用小数，0.005=0.5%；金额存元，GUI成交额显示亿；天数均交易日。

|路径|默认|意义及增大影响|
|---|---:|---|
|model.lookback|20|四特征中动量、均量及均线窗口；越长越平滑、反应更慢|
|model.atr_window|20|ATR窗口；越长波动尺度越平滑|
|model.horizon|10|预测标签期限；改变后重新生成标签和训练，不等于最长持仓|
|model.train_days|504|最多使用的历史训练日期窗口；越长包含更多旧状态|
|model.min_train_dates|120|至少有效日期数；不足不训练，不作为利润搜索参数|
|model.min_samples|500|至少股票日期样本行数；与日期下限同时满足|
|model.refit_days|20|滚动重训间隔；越大更新越慢、训练次数越少|
|model.regularization|0.01|平均残差平方岭惩罚；越大系数收缩越强|
|model.ensemble_size|20|模型个数，至少2；越多计算更多，分歧估计通常更稳定|
|model.block_days|20|重采样连续日期块长度；改变保留的时间依赖尺度|
|model.seed|42|复现随机抽样，不参与利润寻优|
|decision.buy_threshold|0.005|买入所需额外净收益；越大越少买|
|decision.buy_uncertainty_weight|1|买入分歧惩罚倍数；越大越谨慎|
|decision.sell_threshold|0.005|普通退出门槛；越大越不易卖|
|decision.sell_uncertainty_weight|1|退出分歧惩罚倍数；越大越易退出|
|risk.stop_loss_pct|0.08|入场价下跌比例触发；越小止损越紧，也影响风险预算股数|
|risk.trailing_drawdown_pct|0.10|相对最高收盘价回撤比例；越小移动止损越紧|
|risk.max_hold_days|30|入场当天第1日，到期收盘发出强制卖出|
|risk.max_missing_prediction_days|3|连续缺少预测容忍日数；达到即退出|
|portfolio.max_positions|10|同时持股数上限|
|portfolio.weight_max|0.10|单股买入金额/净值上限|
|portfolio.risk_per_trade|0.005|初始止损距离×股数/净值预算；非实际损失保证|
|portfolio.risk_total_max|0.03|所有持仓初始风险预算之和上限|
|portfolio.mean_amount_participation_max|0.005|买入金额/历史日均成交额上限|
|universe.listing_days_min|120|最短上市交易日；探索数据使用观测天数替代|
|universe.complete_history_days|60|连续完整行情天数要求|
|universe.mean_amount_20_min|1亿|前20日平均成交额下限；越大股票池越小|

portfolio.add_positions固定false；旧features/filter/entry/exit保留用于历史兼容和底层特征准备，不参与v3寻优。execution成本以回测任务commission_rate、minimum_commission、slippage_bps为准，默认万三、5元、5基点。税费由执行器按日期统一估计。策略ID、版本、数据源、日期属于任务元数据，不参与数值寻优。

## 训练与优化步骤

训练输出包含每个模型的mean/scale/beta/intercept、特征顺序、完整配置、训练及验证截止日期、代码哈希。系数是训练结果，不手工遍历。
特征/标签/训练配置组合 -> 生成训练样本 -> 生成mu/s -> 遍历决策/风险/仓位组合 -> 完整扣费回测 -> 按净利润降序保存标签。
训练参数初始候选：lookback={10,20,40,60}、atr_window={10,20,40}、horizon={5,10,20}、train_days={252,504,756}、regularization={.0001,.001,.01,.1,1}、block_days={5,10,20}。先固定其他训练参数控制计算规模。
训练/验证/最终测试严格分开；测试期不用于寻参。训练MSE为诊断，v3独立训练不以MSE从多组lambda选模型；通过GUI配置regularization运行利润对照。现有搜索按离散步长随机生成组合，小空间可遍历，不保证找到全局最优。


## 比例模式（当前默认）

model.training_fraction=0.8，范围(0,1]。替代train_days/min_train_dates/min_samples三个手填值。
先过滤特征无效和标签尚未结束的样本，再统计不同交易日总数D，取最近ceil(D×比例)个日期的全部股票样本。滚动回测只统计当时已完成标签的数据；独立训练只统计指定训练区间且通过标签隔离的样本，验证数据不参与。
自动记录available_dates、selected_dates、selected_rows。少于2个日期或5行有效样本仍不能训练，这是数值保护不是可优化下限。
旧标签保留旧语义；恢复默认并保存新标签启用比例模式。比例不是训练/测试切分比例。
