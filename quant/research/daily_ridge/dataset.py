"""日线训练样本：日历对齐、特征因果性、标签结束日期显式保存。"""
import numpy as np
import pandas as pd
FEATURES = ['m','z','mz','d']
VERSION = '3'

def build_samples(panel, benchmark, window=20, horizon=10, atr_window=None):
    if window<2 or horizon<1: raise ValueError('window>=2, horizon>=1')
    p=panel.copy(); p['datetime']=pd.to_datetime(p.datetime)
    b=benchmark.copy(); b.index=pd.to_datetime(b.index)
    if not b.index.is_monotonic_increasing or b.index.has_duplicates: raise ValueError('基准日历必须递增且唯一')
    if p.duplicated(['datetime','vt_symbol']).any(): raise ValueError('重复行情主键')
    parts=[]
    for symbol,raw in p.groupby('vt_symbol'):
        g=raw.set_index('datetime').reindex(b.index)
        c,h,l,v=g.close,g.high,g.low,g.volume
        tr=pd.concat([h-l,(h-c.shift()).abs(),(l-c.shift()).abs()],axis=1).max(axis=1).where(c.notna())
        m=np.log(c/c.shift(window)); z=np.log(v/v.shift().rolling(window).mean())
        out=pd.DataFrame(dict(m=m,z=z,mz=m*z,d=(c-c.rolling(window).mean())/tr.rolling(atr_window or window).mean(),q=m-np.log(b/b.shift(window))))
        out['y']=g.open.shift(-horizon-1)/g.open.shift(-1)-1
        out['entry_date']=pd.Series(b.index,index=b.index).shift(-1)
        out['label_end_date']=pd.Series(b.index,index=b.index).shift(-horizon-1)
        out['vt_symbol']=symbol; out.index.name='datetime'
        out=out.replace([np.inf,-np.inf],np.nan)
        out['valid_features']=out[FEATURES].notna().all(axis=1)&(v>0)&(c>0)
        parts.append(out.reset_index())
    return pd.concat(parts,ignore_index=True)
