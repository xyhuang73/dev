"""Single-stock orchestration: parameter sources -> job snapshot -> analysis bundle.

No Qt or broker dependency. Execution and market data remain in registered runners.
The widget consumes a bundle of features, fills, positions and diagnostic records.
"""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import json
from uuid import uuid4

ANALYSIS_ROOT=Path(__file__).resolve().parents[1]/'reports'/'single_stock_analysis'


def save_analysis_snapshot(bundle):
    """Persist the exact successful run, including fills and execution diagnostics."""
    if 'features' not in bundle:return None
    run_id='SINGLE-'+uuid4().hex
    directory=ANALYSIS_ROOT/run_id
    directory.mkdir(parents=True,exist_ok=False)
    snapshot={**bundle['analysis_snapshot'],'run_id':run_id,'parameter_label':bundle.get('parameter_label','')}
    path=directory/'parameters.json'
    path.write_text(json.dumps(snapshot,ensure_ascii=False,indent=2),encoding='utf-8')
    for key in ('trades','equity','positions'):
        bundle[key].to_csv(directory/(key+'.csv'),index=False,encoding='utf-8-sig')
    if bundle.get('strategy_key') in ('S000005', 'S000006','S000007','ES000007'):
        bundle['features'].to_csv(directory/'features.csv',index=False,encoding='utf-8-sig')
        (directory/'state_metadata.json').write_text(json.dumps(bundle.get('run_metadata',{}),ensure_ascii=False,indent=2),encoding='utf-8')
    import pandas as pd
    pd.DataFrame(bundle['diagnostics']).to_csv(directory/'diagnostics.csv',index=False,encoding='utf-8-sig')
    bundle['analysis_snapshot']=snapshot
    bundle['snapshot_path']=str(path)
    return str(path)


def prepare_job(job, config):
    config=deepcopy(config)
    if job.strategy_key in ('S000004','S000005','S000006','S000007','ES000007'):
        from quant.strategy.registry import get_strategy_spec
        params=get_strategy_spec(job.strategy_key).parameter_schema.validate(config)
    elif job.strategy_key=='S000003' and 'decision' in config:
        params={**job.effective_strategy_params(),'strategy_config':config}
    else:
        raise ValueError('单股分析目前支持 S3 v3、S4、S5')
    return replace(job,backtest_mode='event' if job.strategy_key.startswith('ES') else 'vector',strategy_params=params),config


def load_parameter_source(path, strategy_key, current):
    """Read saved tags/search exports, training configs or compatible frozen models.

    Return strategy config, search editor state and source explanation. Search
    bounds never replace the concrete parameter values used for analysis.
    """
    path=Path(path)
    data=json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data,dict):raise ValueError('参数文件必须是 JSON 对象')
    declared=data.get('strategy_id',data.get('strategy_key',data.get('context',{}).get('strategy_key')))
    ident=data.get('id','')
    if ident.startswith('PS-'):declared=ident.split('-')[1]
    nested=data.get('config',{})
    if isinstance(nested,dict):declared=declared or nested.get('strategy_id')
    if declared and declared!=strategy_key:raise ValueError('参数文件与当前策略不匹配')
    state=deepcopy(data.get('search_editor',{}))
    if 'ensemble' in data:
        if strategy_key!='S000003':raise ValueError('S4 不使用训练模型')
        from quant.research.daily_ridge.trainer import load_model
        model=load_model(path)
        if not model.get('ensemble'):raise ValueError('模型没有可用集成参数')
        config=deepcopy(current)
        config['model']=deepcopy(model['config']['model'])
        config['trained_model']=str(path.resolve())
        label='已训练模型；回测须晚于模型验证截止日期，且行情来源一致'
    else:
        config=deepcopy(data.get('base',data.get('config',data.get('parameters',data))))
        if not isinstance(config,dict):raise ValueError('缺少有效参数配置')
        if 'model' in config and 'decision' not in config:
            if strategy_key!='S000003':raise ValueError('训练配置仅适用于 S3')
            training=config
            config=deepcopy(current)
            config['model']={**config['model'],**training['model']}
            config['training_setup']={k:v for k,v in training.items() if k not in ('model','strategy_id')}
            config.pop('trained_model',None)
            label='训练配置（未绑定模型）：单股历史滚动训练；独立训练日期保留在训练设置中'
        else:
            label='寻优/保存参数：使用具体当前值；搜索范围不作为运行值'
        for key,bounds in data.get('space',{}).items():
            state[key]={**bounds,'selected':True}
        if config.get('trained_model'):
            model_path=Path(config['trained_model'])
            if not model_path.is_absolute():config['trained_model']=str((path.parent/model_path).resolve())
    # Same validation as the parameter editor, with strict strategy separation.
    if strategy_key in ('S000004','S000005','S000006','S000007','ES000007'):
        from quant.strategy.registry import get_strategy_spec
        config=get_strategy_spec(strategy_key).parameter_schema.validate(config)
    else:
        if 'decision' not in config:raise ValueError('需要 S3 v3 的完整策略配置')
        from .strategy_parameter_validation import validate
        validate(config)
    return config,state,label


def run_analysis(job, progress=None):
    if job.strategy_key in ('S000006','S000007','ES000007'):
        from .slope_filtered_breakout_backtest_runner import run_slope_filtered_breakout_backtest
        return run_slope_filtered_breakout_backtest(job,progress=progress)
    if job.strategy_key=='S000005':
        from .armed_breakout_backtest_runner import run_armed_breakout_backtest
        return run_armed_breakout_backtest(job,progress=progress)
    if job.strategy_key=='S000004':
        from .ma_breakout_backtest_runner import run_ma_breakout_backtest
        return run_ma_breakout_backtest(job,progress=progress)
    if job.strategy_key=='S000003':
        from .daily_accumulation_backtest_runner import run_daily_accumulation_backtest
        return run_daily_accumulation_backtest(job,progress=progress)
    raise ValueError('当前策略未注册单股分析适配器')
