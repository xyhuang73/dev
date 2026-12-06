"""仅进程内单条预测缓存；数据内容、代码、模型文件和预测参数共同定址。"""
import hashlib,json
from pathlib import Path
from copy import deepcopy
import pandas as pd
_CACHE={}
def prepare_cached(strategy,stock,benchmark,log):
    c=strategy.config
    cfg={k:c.get(k) for k in ('model','features','universe','entry','trained_model','coefficient_adjustments')}
    h=hashlib.sha256(json.dumps(cfg,sort_keys=True).encode())
    h.update(pd.util.hash_pandas_object(stock,index=True).values.tobytes());h.update(pd.util.hash_pandas_object(benchmark,index=True).values.tobytes())
    root=Path(__file__).resolve().parents[1]
    for name in ['InnerStrategy/strategies/S000003_objective_strategy.py','InnerStrategy/strategies/daily_accumulation_follow_strategy.py','quant/research/daily_ridge/dataset.py','quant/research/daily_ridge/ensemble.py','quant/research/daily_ridge/training_selection.py']:
        h.update((root/name).read_bytes())
    if c.get('trained_model'):h.update(Path(c['trained_model']).read_bytes())
    h.update((root/'quant/research/daily_ridge/coefficient_adjustments.py').read_bytes())
    key=h.hexdigest()
    if key in _CACHE:
        f,snapshots=_CACHE[key];f=f.copy(deep=True);strategy.model_snapshots=deepcopy(snapshots);log('复用内容校验一致的模型预测缓存；重新计算成本和交易评分。')
        f['estimated_cost']=[strategy.cost(strategy.capital*c['portfolio']['weight_max'],d) for d in f.datetime]
        f['score']=f.predicted_mean-c['decision']['buy_uncertainty_weight']*f.model_std-f.estimated_cost-c['decision']['buy_threshold']
        return f
    f=strategy.prepare_features(stock,benchmark);_CACHE.clear();_CACHE[key]=(f.copy(deep=True),deepcopy(strategy.model_snapshots));return f
