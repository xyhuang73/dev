"""确定性采样的断点：重放采样序列并跳过已完成项，不重跑回测。"""
from copy import deepcopy
from datetime import datetime
import hashlib
import json
from pathlib import Path

class SearchCheckpoint:
    def __init__(self, directory, job, base, space, algorithm, seed):
        context={key:getattr(job,key,None) for key in ('strategy_key','initial_capital','start_date','end_date','market_data_source','execution_period','universe_size','dataset_id','universe_id','random_seed')}
        from .jq_run_service import ENGINE_ID, data_stamp
        context['engine_id']=ENGINE_ID
        context['data_stamp']=data_stamp()
        params=dict(job.effective_strategy_params()); params.pop('strategy_config',None)
        # 搜索顺序依赖space插入顺序，必须纳入标识，不能只排序后散列。
        spec=dict(version=1,context=context,params=params,base=base,space=list(space.items()),algorithm=algorithm,seed=seed)
        root=Path(__file__).resolve().parents[1]
        code_files=('BackTest/parameter_search.py','BackTest/ma_breakout_backtest_runner.py','InnerStrategy/strategies/S000004_ma_breakout.py','quant/engine/close_signal_backtest.py') if job.strategy_key=='S000004' else ('BackTest/parameter_search.py','BackTest/daily_accumulation_backtest_runner.py','InnerStrategy/strategies/daily_accumulation_follow_strategy.py')
        if job.strategy_key=='S000005':
            code_files=('BackTest/parameter_search.py','BackTest/armed_breakout_backtest_runner.py','BackTest/ma_breakout_backtest_runner.py','InnerStrategy/strategies/S000005_armed_breakout.py','quant/engine/close_signal_backtest.py')
        if job.strategy_key in ('S000006','S000007','ES000007'):
            code_files=('BackTest/parameter_search.py','BackTest/slope_filtered_breakout_backtest_runner.py','BackTest/ma_breakout_backtest_runner.py','InnerStrategy/strategies/S000006_slope_filtered_breakout.py','InnerStrategy/strategies/S000005_armed_breakout.py','quant/engine/close_signal_backtest.py')
        if job.strategy_key in ('S000007','ES000007'):
            code_files += ('InnerStrategy/strategies/S000007_breakout_seven.py','quant/engine/seven_minute_match.py','quant/data/seven_minute_quotes.py')
        if job.strategy_key == 'ES000007':
            code_files += ('InnerStrategy/strategies/ES000007_breakout_seven.py',)
        if job.strategy_key == 'ES000008':
            code_files = ('BackTest/parameter_search.py','InnerStrategy/strategies/ES000008_小市值15天择时.py','InnerStrategy/strategies/ES000008_small_cap_timing.py',
                          'quant/gateway/jq_snapshot_metadata.py','quant/gateway/jq_daily_valuation.py')
        if job.strategy_key == 'ES000009':
            code_files = ('BackTest/parameter_search.py','InnerStrategy/strategies/ES000009_modular_small_cap.py',
                          'quant/strategy/small_cap_event.py', 'quant/gateway/jq_snapshot_metadata.py',
                          'quant/gateway/jq_daily_valuation.py')
        code_files += ('BackTest/jq_registered.py','BackTest/jq_signal_strategy.py','scripts/jq_offline_run.py','quant/gateway/jq_local_provider.py')
        spec['code']={name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in code_files}
        key=hashlib.sha256(json.dumps(spec,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        self.path=Path(directory)/'search_checkpoints'/(key+'.json')
        self.state=json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else dict(study_id=datetime.now().strftime('SEARCH-%Y%m%d-%H%M%S-%f'),spec=spec,completed=0,best=None,score=None,trials=[])

    def save(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        temp=self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(self.state,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
        temp.replace(self.path)

    def commit(self,config,result,value):
        """取消不得调用commit；完成/普通失败各消耗一组预算。"""
        s=self.state
        s['completed']+=1
        s['trials'].append(dict(index=s['completed'],config=deepcopy(config),ok=result.ok, status='成功' if result.ok else ('仅供诊断' if result.diagnostic_report_path else '失败'),
                                message=result.message,path=result.diagnostic_report_path or result.excel_path,value=value))
        if value is not None and (s['score'] is None or value>s['score']):
            s['best'],s['score']=deepcopy(config),value
        self.save()
