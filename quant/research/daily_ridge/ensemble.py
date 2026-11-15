"""共享日期块集成岭回归：平均残差平方 + regularization * ||beta||²。"""
import numpy as np
import pandas as pd

def fit_ensemble(samples, columns, config, cancel=lambda:False):
    dates=sorted(samples.datetime.unique()); rng=np.random.default_rng(config['seed'])
    models=[]
    for _ in range(config['ensemble_size']):
        if cancel(): raise InterruptedError('训练已停止')
        selected=[]
        while len(selected)<len(dates):
            k=int(rng.integers(len(dates))); selected.extend(dates[k:k+config['block_days']])
        data=pd.concat([samples[samples.datetime==d] for d in selected[:len(dates)]])
        x=data[columns].to_numpy(float); y=data.y.to_numpy(float)
        mean=x.mean(0); scale=x.std(0); scale[scale<1e-12]=1
        z=(x-mean)/scale
        beta=np.linalg.solve(z.T@z/len(y)+config['regularization']*np.eye(len(columns)),z.T@(y-y.mean())/len(y))
        models.append(dict(mean=mean.tolist(),scale=scale.tolist(),beta=beta.tolist(),intercept=float(y.mean())))
    return models

def predict_ensemble(models,x):
    predictions=np.array([((np.asarray(x)-m['mean'])/m['scale'])@m['beta']+m['intercept'] for m in models])
    return predictions.mean(0),predictions.std(0,ddof=1)
