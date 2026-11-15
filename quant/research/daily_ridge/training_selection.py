"""按可用的已完成标签日期取最近比例，不使用未来数据总长度。"""
import math

def validate_fraction(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not 0<value<=1:
        raise ValueError('model.training_fraction必须在(0,1]内，0.8表示80%')

def select_training(samples,fraction):
    validate_fraction(fraction)
    dates=sorted(samples.datetime.unique())
    count=math.ceil(len(dates)*fraction)
    selected=samples[samples.datetime>=dates[-count]] if count else samples.iloc[:0]
    # 仅保留基本数值保护，不再要求用户填写日期/行数下限。
    ready=selected.datetime.nunique()>=2 and len(selected)>=5
    return selected,dict(available_dates=len(dates),selected_dates=count,selected_rows=len(selected),fraction=fraction,ready=ready)
