"""Explicit manual sensitivity adjustments to each contemporaneous fitted model."""
from copy import deepcopy
import math
from .dataset import FEATURES


def validate_adjustments(adjustments):
    if not isinstance(adjustments,dict):raise ValueError('系数调整必须为字典')
    for key,value in adjustments.items():
        if key not in [*FEATURES,'intercept'] or type(value) not in (int,float) or not math.isfinite(value):
            raise ValueError('系数调整仅允许四个特征及 intercept 的有限数值')


def adjusted_models(models,adjustments):
    validate_adjustments(adjustments)
    result=deepcopy(models)
    for model in result:
        model['beta']=[v+adjustments.get(key,0) for key,v in zip(FEATURES,model['beta'])]
        model['intercept']+=adjustments.get('intercept',0)
    return result
