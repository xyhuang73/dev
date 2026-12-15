"""参数收益排名；收益为扣费后总收益率，失败/取消不参与。"""
import json
import math
import re
from pathlib import Path

from quant.strategy.small_cap_event import analysis_display_id
STORE=Path(__file__).resolve().parents[1]/'Config'/'strategy_analysis'

def display_parameter_id(parameter_id: str) -> str:
    """Show the public strategy ID without changing the stored parameter ID."""
    parts = parameter_id.split('-', 2)
    if len(parts) == 3 and parts[0] == 'PS':
        return f'PS-{analysis_display_id(parts[1])}-{parts[2]}'
    return parameter_id


def run_return(record):
    if record.get('status')!='成功': return None
    value=record.get('total_return')
    if value is None and record.get('path') and Path(record['path']).is_file():
        try:
            import pandas as pd
            rows=pd.read_excel(record['path'],sheet_name='组合收益统计')
            metrics=dict(zip(rows.key,rows.value))
            value=metrics.get('matched_return', metrics.get('simple_return_vs_initial_capital'))
        except Exception: pass
    if value is None:
        match=re.search(r'总收益\s*([-+]?\d+(?:\.\d+)?)%',record.get('message',''))
        if match: value=float(match.group(1))/100
    try: return float(value) if math.isfinite(float(value)) else None
    except (TypeError,ValueError): return None

def read_runs():
    path=STORE/'runs.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else []

def ranked_runs(records):
    best={}
    for r in records:
        value=run_return(r)
        if value is None or not r.get('config'): continue
        item=dict(r,total_return=value)
        if r['id'] not in best or value>best[r['id']]['total_return']: best[r['id']]=item
    return sorted(best.values(),key=lambda r:(-r['total_return'],r['id']))

def current_ranked_runs(job, records):
    backend = getattr(job, 'backend_key', 'joinquant')
    if backend != 'joinquant':
        # Historical PTrade runs remain viewable, but are not comparable until
        # source/config/data equality is verified by a dedicated ranking contract.
        return []
    from .jq_run_service import engine_for
    keys = ('execution_period','initial_capital','market_data_source','universe_size',
            'universe_id','dataset_id','data_stamp','stock_gap_policy')
    def matches(record):
        context = record.get('context', {})
        return (context.get('backend_key', 'joinquant') == backend and record.get('engine_id') == engine_for(job.strategy_key) and context.get('strategy_key') == job.strategy_key
                and all(context.get(k) == getattr(job,k,None) for k in keys)
                and all(str(context.get(k)).replace('-','') == str(getattr(job,k)).replace('-','')
                        for k in ('start_date','end_date')))
    return ranked_runs(r for r in records if matches(r))

def apply_best(job):
    """主窗口使用该策略历史成功记录中的最高收益参数，并显式记录来源环境。"""
    if job.strategy_key!='S000003': return None
    ranked=current_ranked_runs(job,read_runs())
    if not ranked: return None
    best=ranked[0]
    job.strategy_params={**job.strategy_params,'strategy_config':best['config']}
    job.resolved_strategy_params={}
    return best


def delete_parameter_set(parameter_id, store=None):
    """删除一个参数组合的全部标签文件与排名记录；历史Excel报告保留。

    只处理指定目录中的PS参数JSON，不使用记录里的报告路径进行文件删除。
    """
    directory = Path(store if store is not None else STORE).resolve()
    if not re.fullmatch(r'PS-(?:S00000[34567]|ES00000[789]|ES00001[01])-[0-9a-f]{16}', parameter_id):
        raise ValueError('无效参数编号')
    files = []
    for path in directory.glob('PS-*.json'):
        if path.is_symlink() or path.resolve().parent != directory:
            continue
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('id') == parameter_id:
            files.append(path)
    runs_path = directory / 'runs.json'
    if runs_path.is_symlink():
        raise ValueError('参数记录不能为符号链接')
    runs = json.loads(runs_path.read_text(encoding='utf-8')) if runs_path.exists() else []
    remaining = [r for r in runs if r.get('id') != parameter_id]
    if runs_path.exists():
        temporary = directory / 'runs.delete.tmp'
        temporary.write_text(json.dumps(remaining, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(runs_path)
    for path in files:
        path.unlink()
    return remaining, len(files), len(runs)-len(remaining)
