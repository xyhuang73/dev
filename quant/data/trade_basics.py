"""Import T's observed daily price bands and dated halt/resumption records, not estimates."""
from datetime import datetime
from pathlib import Path
import csv

from quant.data.localdata_import import _connect, check_import_cancelled

SPECS = (
    ('每日涨跌停价格', 't_price_bands', ('股票代码','交易日期','昨日收盘价','涨停价','跌停价'),
     'ref_close DOUBLE, high_limit DOUBLE, low_limit DOUBLE', 'symbol,day'),
    ('每日停复牌', 't_halt_events', ('股票代码','交易日期','停复牌时间段','停复牌类型'),
     'span VARCHAR, event VARCHAR', 'symbol,day,span,event'),
)


def import_trade_basics(root, start, end, max_symbols=None, overwrite=False, progress=lambda _: None):
    lo, hi = [datetime.strptime(x, '%Y%m%d').date() for x in (start,end)]
    if lo > hi:
        raise ValueError('转换日期范围无效')
    groups = [dict((f.stem.upper(), f) for f in sorted((Path(root)/s[0]).glob('*.csv'))) for s in SPECS]
    if not all(groups):
        raise ValueError('请选择包含每日停复牌、每日涨跌停价格 CSV 子目录的根目录')
    symbols = sorted(set(groups[0]) | set(groups[1]))[:max_symbols or None]
    files = written = 0
    with _connect() as con:
        con.execute('begin transaction')
        for (label, table, headers, schema, key), group in zip(SPECS, groups):
            con.execute(f'create table if not exists {table}(symbol varchar, day date, {schema}, source_file varchar, primary key({key}))')
            paths = [group[s] for s in symbols if s in group]
            names = ['symbol','date_text', *[v.split()[0] for v in schema.split(',')]]
            columns = str(dict.fromkeys(names,'VARCHAR'))
            for i in range(0,len(paths),128):
                check_import_cancelled()
                chunk = paths[i:i+128]; valid = []
                for f in chunk:
                    with f.open(encoding='utf-8-sig',newline='') as stream:
                        header = next(csv.reader(stream),None)
                    if not header or not any(header): continue  # empty vendor placeholders
                    if tuple(header) != headers: raise ValueError(f'{f}: 未识别列 {header}')
                    valid.append(str(f))
                if not valid: continue
                files += len(valid)
                values = ("cast(ref_close as double),cast(high_limit as double),cast(low_limit as double)" if table=='t_price_bands'
                          else "coalesce(span,''),event")
                con.execute(f'''create or replace temp table incoming as select distinct upper(symbol) symbol,
                    strptime(date_text,'%Y%m%d')::date as day,{values},filename source_file
                    from read_csv(?, columns={columns},header=true,auto_detect=false,filename=true)
                    where date_text between ? and ?''',[valid,start,end])
                if overwrite:
                    con.execute(f'delete from {table} where source_file in (select unnest(?)) and day between ? and ?', [valid,lo,hi])
                inserted = con.execute(f'insert into {table} select * from incoming on conflict do nothing').fetchone()[0]
                written += inserted
                progress(f'{label}：{min(i+128,len(paths))}/{len(paths)} 个文件，累计写入 {written:,} 行')
        check_import_cancelled()
        con.execute('commit')
    return {'rows_written':written,'files':files}
