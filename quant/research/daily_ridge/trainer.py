"""可恢复岭回归任务。提交单位：证券数据、证券样本、λ试验；临时文件不算完成。"""
from pathlib import Path
import hashlib,json,sys,os
import numpy as np
import pandas as pd
from quant.research.contracts import adapter_for
from .dataset import FEATURES

ROOT=Path(__file__).resolve().parents[3]
def digest(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def write_json(path,value):
    path=Path(path); tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8'); tmp.replace(path)
def code_identity():
    import inspect
    from quant.research.contracts import ADAPTERS
    paths={Path(__file__).with_name('training_selection.py'),Path(__file__).with_name('ensemble.py'),ROOT/'InnerStrategy/strategies/S000003_objective_strategy.py',Path(__file__),Path(__file__).with_name('dataset.py'),ROOT/'quant/research/contracts.py'}
    paths.update(Path(inspect.getfile(adapter_for(key))) for key in ADAPTERS)
    paths.update(ROOT/'InnerStrategy/strategies'/name for name in ('frozen_ridge_strategy.py','unified_score_strategy.py','daily_accumulation_follow_strategy.py'))
    return {str(p.relative_to(ROOT)):digest(p) for p in sorted(paths)}
def fit(x,y,lam):
    mean=x.mean(axis=0); scale=x.std(axis=0); scale[scale==0]=1
    z=(x-mean)/scale; intercept=float(y.mean())
    beta=np.linalg.solve(z.T@z/len(y)+lam*np.eye(x.shape[1]),z.T@(y-intercept)/len(y))
    return dict(mean=mean.tolist(),scale=scale.tolist(),beta=beta.tolist(),intercept=intercept)
def predict(model,x):
    return ((np.asarray(x)-model['mean'])/model['scale'])@np.asarray(model['beta'])+model['intercept']
def load_model(path):
    m=json.loads(Path(path).read_text(encoding='utf-8'))
    expected=getattr(adapter_for(m['config']['strategy_id']),'features',FEATURES)
    if m['features']!=expected or m['code_identity']!=code_identity(): raise ValueError('模型特征或代码版本不兼容，请重新训练或使用原版本')
    return m

class Paused(Exception): pass

def train(config,job_dir,resume=False,cancel=lambda:False,progress=print,loader=None,symbols=None):
    """同目录排他执行。原始数据固化为任务快照，恢复不混入后来修改的行情。"""
    config=dict(config)
    if 'model' in config:
        config.update(window=config['model']['lookback'],horizon=config['model']['horizon'],lambdas=[config['model']['regularization']])
    directory=Path(job_dir); directory.mkdir(parents=True,exist_ok=True)
    lock=open(directory/'task.lock','a+b'); lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
    if os.name=='nt':
        import msvcrt
        try: msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError: lock.close(); raise ValueError('该任务正在另一进程运行')
    else:
        import fcntl
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError: lock.close(); raise ValueError('该任务正在另一进程运行')
    # GUI和磁盘接收同一份带时间戳的日志，关闭窗口后仍可复核。
    import time
    from datetime import datetime
    started=time.monotonic(); notify=progress
    def progress(message):
        line=f'[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}'
        with (directory/'training.log').open('a',encoding='utf-8') as stream: stream.write(line+'\n')
        notify(line)
    manifest_path=directory/'manifest.json'; manifest=None
    def checkpoint():
        if cancel(): raise Paused()
    def commit(): write_json(manifest_path,manifest)
    def artifact(name,make):
        checkpoint(); path=directory/name
        if name in manifest['artifacts'] and path.exists() and digest(path)==manifest['artifacts'][name]:
            return pd.read_csv(path,parse_dates=['datetime'])
        if name in manifest['artifacts'] and name.startswith('raw_'):
            raise ValueError('原始快照损坏；为避免混用更新行情，请另建任务')
        frame=make(); tmp=path.with_suffix('.tmp'); frame.to_csv(tmp,index=False); tmp.replace(path)
        manifest['artifacts'][name]=digest(path); commit(); progress('已提交 '+name); checkpoint()
        return frame
    try:
        if config['window']<2 or config['horizon']<1 or not config['lambdas'] or any(x<=0 for x in config['lambdas']): raise ValueError('窗口/持有期/λ不合法')
        dates=[pd.Timestamp(config[k]) for k in ('train_start','train_end','validation_start','validation_end')]
        if not dates[0]<=dates[1]<dates[2]<=dates[3]: raise ValueError('训练/验证时间必须有序且不重叠')
        progress(f"状态：初始化；数据源 LocalData-{config['source']}；读取区间 {config['data_start']}～{config['data_end']}")
        progress(f"配置训练期 {dates[0].date()}～{dates[1].date()}；验证期 {dates[2].date()}～{dates[3].date()}；验证期用于选λ，不是独立测试")
        if loader is None:
            from quant.data.localdata_market import load_daily_panel,list_daily_symbols,DB_PATH
            progress(f"本地目录库：{DB_PATH}；按月Parquet优先，缺失月份回退本地库；不请求在线行情")
            loader=lambda codes,start,end:load_daily_panel(codes,start,end,config['source'])
            if symbols is None and not manifest_path.exists(): symbols=list_daily_symbols(config['source'],config['data_start'],config['data_end'])
        if manifest_path.exists():
            if not resume: raise ValueError('任务已存在，请选择继续训练')
            manifest=json.loads(manifest_path.read_text(encoding='utf-8'))
            if manifest['config']!=config or manifest['code_identity']!=code_identity(): raise ValueError('配置或代码已变化，请另建任务')
            if manifest['environment']!={'python':sys.version,'numpy':np.__version__,'pandas':pd.__version__}: raise ValueError('运行环境变化，请另建任务')
        else:
            codes=sorted(s for s in symbols if s.endswith(('.SZ','.SH')) and s.startswith(('000','001','002','003','600','601','603','605')) and s!=config['benchmark'])[:config['max_symbols'] or None]
            if not codes: raise ValueError('没有训练股票')
            manifest=dict(config=config,code_identity=code_identity(),environment={'python':sys.version,'numpy':np.__version__,'pandas':pd.__version__},symbols=codes,artifacts={},trials={},status='CREATED',warning='探索模型：历史证券状态、复权及可交易性尚未验证，验证标签不等同可交易组合收益')
        # 未完整取得原始快照时，恢复前复核已缓存行情；检测到来源修订则拒绝混用。
        if resume and any('raw_'+sym+'.csv' not in manifest['artifacts'] for sym in manifest['symbols']):
            for name, expected in manifest['artifacts'].items():
                if not name.startswith('raw_'): continue
                checkpoint()
                symbol = config['benchmark'] if name=='raw_benchmark.csv' else name[4:-4]
                fresh=loader([symbol],config['data_start'],config['data_end'])
                content=fresh.to_csv(index=False).encode('utf-8')
                # CSV落盘在Windows上使用CRLF。
                saved=(directory/name).read_bytes().replace(b'\r\n',b'\n')
                if content.replace(b'\r\n',b'\n') != saved:
                    raise ValueError('行情已更新，未完成的数据快照不能续接，请新建任务')
        manifest['status']='RUNNING'; commit()
        raw_b=artifact('raw_benchmark.csv',lambda:loader([config['benchmark']],config['data_start'],config['data_end']))
        b=raw_b.set_index('datetime').close.sort_index()
        if b.empty: raise ValueError('同源基准为空')
        frames=[]; builder=adapter_for(config['strategy_id'])
        feature_names=getattr(builder,'features',FEATURES)
        for number,symbol in enumerate(manifest['symbols'],1):
            progress(f"数据/样本阶段 {number}/{len(manifest['symbols'])} ({100*number/len(manifest['symbols']):.1f}%)：{symbol}")
            raw=artifact('raw_'+symbol+'.csv',lambda s=symbol:loader([s],config['data_start'],config['data_end']))
            if raw.empty: continue
            sample=artifact('samples_'+symbol+'.csv',lambda r=raw:builder(r,b,config['window'],config['horizon'],**({'atr_window':config['model']['atr_window']} if 'model' in config else {})))
            frames.append(sample)
        if not frames: raise ValueError('没有有效样本')
        samples=pd.concat(frames,ignore_index=True)
        samples['label_end_date']=pd.to_datetime(samples.label_end_date)
        valid=samples[feature_names+['y']].notna().all(axis=1)&samples.valid_features.eq(True)
        tr=samples[valid & samples.datetime.between(dates[0],dates[1]) & (samples.label_end_date<dates[2])]
        va=samples[valid & samples.datetime.between(dates[2],dates[3]) & (samples.label_end_date<=dates[3])]
        progress(f'有效训练样本 {len(tr)} 行，日期 {tr.datetime.min()}～{tr.datetime.max()}，标签最晚 {tr.label_end_date.max()}；有效验证样本 {len(va)} 行，日期 {va.datetime.min()}～{va.datetime.max()}')
        if len(tr)<(5 if 'training_fraction' in config.get('model',{}) else 100) or len(va)<(1 if 'training_fraction' in config.get('model',{}) else 20): raise ValueError(f'有效训练/验证样本不足：{len(tr)}/{len(va)}')
        x=tr[feature_names].to_numpy(float); y=tr.y.to_numpy(float); vx=va[feature_names].to_numpy(float); vy=va.y.to_numpy(float)
        # 缓存标准化和G/g于本次任务内，6个λ共用；恢复时只重算这一小步骤。
        mean=x.mean(0); scale=x.std(0); scale[scale==0]=1; z=(x-mean)/scale
        gram=z.T@z/len(y); rhs=z.T@(y-y.mean())/len(y)
        progress('状态：拟合与验证；收益统计为H日标签毛收益，未扣费、非组合净值收益')
        for trial_number,lam in enumerate(config['lambdas'],1):
            checkpoint(); key=str(lam)
            if key in manifest['trials']:
                progress(f'验证进度 {trial_number}/{len(config["lambdas"])}：复用已完成 λ={lam}')
                continue
            beta=np.linalg.solve(gram+lam*np.eye(len(feature_names)),rhs)
            model=dict(mean=mean.tolist(),scale=scale.tolist(),beta=beta.tolist(),intercept=float(y.mean()))
            predicted=predict(model,vx); mse=float(np.mean((predicted-vy)**2)); base=float(np.mean((vy-y.mean())**2))
            daily=va[['datetime','y']].copy(); daily['predicted']=predicted
            ics=[g.predicted.corr(g.y,method='spearman') for _,g in daily.groupby('datetime') if len(g)>2 and g.predicted.nunique()>1 and g.y.nunique()>1]
            ic=float(np.nanmean(ics)) if ics and np.isfinite(ics).any() else None
            manifest['trials'][key]=dict(model=model,mse=mse,baseline_mse=base,oos_r2=1-mse/base if base>0 else None,rank_ic=ic)
            selected=vy[predicted>0]
            stats=dict(positive_predictions=int(len(selected)),mean_gross_return=float(selected.mean()) if len(selected) else None,positive_return_rate=float((selected>0).mean()) if len(selected) else None)
            manifest['trials'][key]['label_diagnostics']=stats
            commit()
            progress(f'验证进度 {trial_number}/{len(config["lambdas"])}：λ={lam}；MSE={mse:.8f}；基准MSE={base:.8f}；R²={manifest["trials"][key]["oos_r2"]}；RankIC={ic}')
            progress(f'预测为正样本的H日毛收益诊断（非策略收益）：{stats}')
            checkpoint()
        best=min(manifest['trials'],key=lambda k:(manifest['trials'][k]['mse'],-float(k)))
        model={**manifest['trials'][best]['model'], 'features':feature_names,'config':config,'lambda':float(best),'code_identity':code_identity(),'trained_through':str(tr.label_end_date.max().date()),'selected_through':config['validation_end'],'status':'research_unvalidated','sample_count':len(tr)}
        if 'model' in config:
            from .ensemble import fit_ensemble
            mc=config['model']
            if 'training_fraction' in mc:
                from .training_selection import select_training
                tr,selection=select_training(tr,mc['training_fraction'])
                model['training_selection']=selection
                progress('自动训练数据选择：'+str(selection))
                if not selection['ready']: raise ValueError('已完成标签的数据不足：至少需要2个日期及5行有效样本')
            else:
                available=sorted(tr.datetime.unique())
                tr=tr[tr.datetime>=available[max(0,len(available)-mc['train_days'])]]
                count=tr.datetime.nunique()
                if count<mc['min_train_dates'] and config.get('allow_short_history',False) and count>=60:
                    from copy import deepcopy
                    mc=deepcopy(mc); mc['min_train_dates']=count
                    model['config']=deepcopy(config); model['config']['model']=mc
                    progress(f'当前数据适配：有效训练日期{count}天，原下限{config["model"]["min_train_dates"]}天，模型实际下限改为{count}天并写入模型配置。')
                if len(tr)<mc['min_samples'] or count<mc['min_train_dates']:
                    raise ValueError(f'集成训练样本不足：有效{len(tr)}行/{count}个交易日，要求至少{mc["min_samples"]}行/{mc["min_train_dates"]}日；扩大训练日期或启用allow_short_history（至少60日）。')
            model['ensemble']=fit_ensemble(tr,feature_names,mc,cancel)
            model['format_version']=3
            model['selection_objective']='fixed training config; select by net backtest profit'
        write_json(directory/'model.json',model)
        write_json(directory/'metrics.json',dict(train_samples=len(tr),validation_samples=len(va),trials=manifest['trials'],best_lambda=best,warning=manifest['warning']))
        manifest['status']='SUCCEEDED'; commit(); progress(f'状态：完成；最佳λ={best}；耗时 {time.monotonic()-started:.1f} 秒；模型：{directory / "model.json"}')
        return directory/'model.json'
    except Paused:
        manifest['status']='PAUSED'; commit(); progress('训练已暂停，可继续'); return None
    except Exception as exc:
        progress('状态：失败；'+str(exc))
        if manifest is not None: manifest['status']='FAILED'; manifest['error']=str(exc); commit()
        raise
    finally:
        lock.close()
