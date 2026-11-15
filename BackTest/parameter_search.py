"""可插拔参数建议器；只产生配置，不访问GUI、行情或全局参数文件。"""
from copy import deepcopy
from decimal import Decimal
import json
import math
import random


def random_search(base, space, budget, seed, validate, cancelled=lambda:False, diagnostics=None):
    """按离散步长随机采样，保留整数类型，去重并跳过不合法组合。

    有限尝试次数避免约束过严时无限循环；停止在采样过程中也有效。
    """
    if not space: raise ValueError('请至少勾选一个参与搜索的参数')
    rng=random.Random(seed); grids=[]
    for path,spec in space.items():
        keys=path.split('.'); original=base
        for key in keys: original=original[key]
        lo,hi,step=(Decimal(str(spec[k])) for k in ('low','high','step'))
        if not all(x.is_finite() for x in (lo,hi,step)) or lo>hi or step<=0:
            raise ValueError(path+' 搜索范围或步长不合法')
        if type(original) not in (int,float): raise ValueError(path+' 仅支持数值搜索')
        if type(original) is int and any(x!=x.to_integral_value() for x in (lo,hi,step)):
            raise ValueError(path+' 整数参数的范围和步长必须为整数')
        grids.append((keys,lo,step,int((hi-lo)//step)+1,type(original)))
    stats = diagnostics if diagnostics is not None else {}
    stats.update(attempts=0, duplicates=0, accepted=0, rejected={}, examples={}, outcome='running')
    total=math.prod(grid[3] for grid in grids)
    stats['space_size']=total
    # 小空间随机顺序逐项穷举，可以证明无解；大空间有界随机，不能声称无解。
    exhaustive=total<=10000
    if exhaustive:
        indices=list(range(total)); rng.shuffle(indices)
    else:
        indices=(rng.randrange(total) for _ in range(max(1000,budget*200)))
    seen=set(); produced=0
    for index in indices:
        if cancelled():
            stats['outcome']='cancelled'; return
        if produced>=budget:
            stats['outcome']='budget_reached'; return
        stats['attempts']+=1
        if index in seen:
            stats['duplicates']+=1; continue
        seen.add(index)
        config=deepcopy(base)
        # 混合进制把序号映射到各个参数的离散格点，不越过步长/范围。
        for keys,lo,step,size,kind in grids:
            digit=index % size; index//=size
            node=config
            for key in keys[:-1]: node=node[key]
            node[keys[-1]]=kind(lo+step*digit)
        try:
            validate(config)
        except (ValueError,TypeError,KeyError) as exc:
            reason=str(exc) or type(exc).__name__
            stats['rejected'][reason]=stats['rejected'].get(reason,0)+1
            if reason not in stats['examples']:
                stats['examples'][reason]=config
            continue
        produced+=1; stats['accepted']=produced
        yield config
    stats['outcome']=('infeasible' if produced==0 else 'exhausted') if exhaustive else 'attempt_limit'


# 后续算法按同一签名注册，无需修改窗口的回测循环。
ALGORITHMS={'random':('随机搜索（离散步长）',random_search)}
