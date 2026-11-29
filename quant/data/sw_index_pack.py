"""Offline T index/SW package. Scan containers, not 330k archive entries, for GUI preview."""
from __future__ import annotations

import csv
import io
import hashlib
import re
import shutil
import tempfile
import uuid
import zlib
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from zipfile import ZipFile

import duckdb
from quant.data import localdata_import as local

ROOT = Path(r'E:\01_StockOrignData\A股_申万行业_大盘指数')
MEMBER = {'上交所指数成分', '深交所指数成分', '中证指数成分'}
ESSENTIAL = {'members', 'industries', 'classification'}
BARS = {'index_day', 'index_week', 'index_month', 'sw_day'}
NAMES = {'members':'指数成分', 'industries':'个股申万归属', 'classification':'申万分类目录',
         'basic':'指数基本信息', 'metrics':'大盘每日指标', 'index_day':'指数日线',
         'index_week':'指数周线','index_month':'指数月线','sw_day':'申万日线'}


def scan(root, full=False):
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f'资料包目录不存在：{root}')
    groups, unknown = defaultdict(list), []
    for p in sorted(root.rglob('*')):
        if not p.is_file():
            continue
        rel = p.relative_to(root); top = rel.parts[0]; kind = None
        key = rel.as_posix()
        if p.suffix.lower() in ('.csv', '.zip'):
            if top in MEMBER:
                m = re.fullmatch(re.escape(top)+r'_(\d{8})', rel.parts[1].split('.')[0]) if len(rel.parts)>1 else None
                if m:
                    kind = 'members'; key = top+'/'+m[1]
            elif top == '申万行业分类': kind = 'classification'
            elif top == '申万行业成分_每日更新' and re.search(r'\d{8}$', p.stem): kind = 'industries'
            elif top.startswith('指数基本信息_'): kind = 'basic'
            else:
                name = rel.parts[1] if top=='增量数据' and len(rel.parts)>1 else Path(top).stem
                kind = {'大盘指数每日指标':'metrics', '指数日线行情':'index_day', '指数月线行情':'index_month',
                        '指数周线行情':'index_week','申万行业日线行情':'sw_day'}.get(name)
        if kind is None: unknown.append(key)
        elif full or kind in ESSENTIAL: groups[(kind,key)].append(p)
    return groups, unknown


def signature(paths):
    h=hashlib.sha256()
    for p in paths:
        st=p.stat(); h.update(f'{p.resolve()}:{st.st_size}:{st.st_mtime_ns}\n'.encode())
    return h.hexdigest()


def preview(root, full=False, db=None):
    groups,unknown=scan(root,full); known={}; note=''
    db=Path(db or local.DB_PATH)
    if db.exists():
        try:
            with duckdb.connect(str(db),read_only=True) as c:
                if c.execute("select count(*) from information_schema.tables where table_name='pack_manifest'").fetchone()[0]:
                    known=dict(c.execute('select origin,signature from pack_manifest').fetchall())
        except duckdb.IOException: note='；数据库占用，增量状态待导入时核实'
    counts=Counter(); days=defaultdict(list); skipped=0; expanded=0
    for (kind,key),paths in groups.items():
        counts[NAMES[kind]]+=1; skipped+=known.get(key)==signature(paths)
        expanded+=int(any(p.suffix=='.zip' for p in paths) and len(paths)>1)
        dates=re.findall(r'(?<!\d)\d{8}(?!\d)',key); days[kind].extend(dates)
    return ('扫描预览（包/文件组；不是股票数）\n'+'、'.join(f'{k} {v}' for k,v in counts.items())+
        f'\n已登记未变化 {skipped}；待核对/导入 {len(groups)-skipped}；ZIP 与展开目录并存 {expanded} 组{note}。\n'+
        '文件名快照范围：'+'；'.join(f'{NAMES[k]} {min(v)}—{max(v)}' for k,v in days.items() if v)+
        f'\n其他 {len(unknown)} 项不导入：'+', '.join(unknown[:5]))


@contextmanager
def combined_csv(paths):
    """Concatenate consistent CSV headers on disk; never extract untrusted zip paths."""
    with tempfile.TemporaryDirectory(prefix='swpack_') as td:
        tmp=Path(td)/'rows.csv'; header=None; seen={}
        with tmp.open('w', encoding='utf8', newline='\n') as out:
            def append(name, f):
                nonlocal header
                with io.TextIOWrapper(f, encoding='utf-8-sig', newline=None) as text:
                    head=text.readline().strip()
                    if not head: return
                    if header is None:
                        header=head; out.write(head+'\n')
                    elif head!=header: raise ValueError(f'{name} 的列名/顺序不一致')
                    shutil.copyfileobj(text,out); out.write('\n')
            for p in sorted(paths,key=lambda x:x.suffix!='.zip'):
                local.check_import_cancelled()
                if p.suffix.lower()=='.zip':
                    with ZipFile(p) as z:
                        for m in z.infolist():
                            if not m.filename.lower().endswith('.csv'): continue
                            local.check_import_cancelled(); name=Path(m.filename).name
                            if name in seen:
                                if seen[name]!=m.CRC: raise ValueError(f'压缩包重名内容冲突：{name}')
                                continue
                            with z.open(m) as f: append(name,f)
                            seen[name]=m.CRC
                else:
                    if p.name in seen:
                        with p.open('rb') as f:
                            crc=0
                            while block:=f.read(1024*1024): crc=zlib.crc32(block,crc)
                        if crc!=seen[p.name]: raise ValueError(f'展开 CSV 与 ZIP 内容冲突：{p.name}')
                        continue
                    with p.open('rb') as f: append(p.name,f)
        if not header: raise ValueError('没有有效 CSV')
        yield tmp, next(csv.reader([header]))


# Common SQL projections; original fields/units retained in info and metrics.
def ident(s): return '"'+s.replace('"','""')+'"'


def projection(kind,key,headers):
    def d(col): return f'''strptime("{col}", '%Y%m%d')::DATE'''
    day=d('交易日期'); sym='"指数代码"'; name='"行业名称"'
    if kind=='members':
        return f'{sym} AS symbol,{day} AS day,"成分股票代码" AS member,"权重"::DOUBLE AS weight', ['symbol','day','member']
    if kind=='industries':
        stamp=re.search(r'(\d{8})\.csv$',key)[1]
        cols=','.join(f'"{cn}级行业{field}" AS l{i}_{eng}' for i,cn in enumerate('一二三',1) for field,eng in [('代码','code'),('名称','name')])
        return f"strptime('{stamp}','%Y%m%d')::DATE AS day,\"股票代码\" AS symbol,{cols},{d('纳入日期')} AS in_date,{d('剔除日期')} AS out_date", ['day','symbol','in_date']
    if kind=='classification':
        return f'{sym} AS symbol,{name} AS name,"行业分级" AS level,"行业代码" AS code,"父级代码" AS parent,"分类来源" AS version', ['version','symbol']
    if kind in BARS:
        sw=kind=='sw_day'; vol='成交量(万股)' if sw else '成交量(手)'; amt='成交额(万元)' if sw else '成交额(千元)'
        cols=','.join(f'"{cn}点位"::DOUBLE AS "{en}"' for cn,en in [('开盘','open'),('最高','high'),('最低','low'),('收盘','close')]);
        used={'指数代码','交易日期','开盘点位','最高点位','最低点位','收盘点位',vol,amt}
        extra=''.join(','+ident(h)+('' if h=='行业名称' else '::DOUBLE AS '+ident(h)) for h in headers if h not in used)
        return f'{sym} AS symbol,{day} AS day,{cols},"{vol}"::DOUBLE*{10000 if sw else 100} AS volume,"{amt}"::DOUBLE*{10000 if sw else 1000} AS amount{extra}', ['symbol','day']
    # Keep named valuation and instrument attributes queryable in DuckDB.
    attrs=','.join(ident(h)+('::DOUBLE AS '+ident(h) if kind=='metrics' else '') for h in headers if h not in ['指数代码','交易日期'])
    if kind=='metrics': return f'{sym} AS symbol,{day} AS day,{attrs}', ['symbol','day']
    return f'{sym} AS symbol,{attrs}', ['symbol']


def q(s): return "'"+str(s).replace("'","''")+"'"


def validate(c,table,keys):
    key=','.join(keys)
    if c.execute(f"SELECT 1 FROM {table} WHERE "+' OR '.join(f'{k} IS NULL' for k in keys)+' LIMIT 1').fetchone():
        raise ValueError('缺少业务主键')
    dup=c.execute(f'SELECT {key} FROM {table} GROUP BY {key} HAVING count(*)>1 LIMIT 1').fetchone()
    if dup: raise ValueError(f'同一业务键数值冲突：{dup}')


def isolate_industry_conflicts(c, origin):
    """Exclude ambiguous stocks for this snapshot only, retaining all alternatives for audit."""
    c.execute("""CREATE OR REPLACE TEMP TABLE ambiguous AS
        SELECT DISTINCT day, symbol FROM (
            SELECT day,symbol,in_date FROM incoming GROUP BY ALL HAVING count(*)>1
        )""")
    c.execute("CREATE TABLE IF NOT EXISTS pack_industry_conflicts AS SELECT *, ''::VARCHAR AS origin, '行业归属冲突' AS reason FROM incoming LIMIT 0")
    c.execute('DELETE FROM pack_industry_conflicts WHERE origin=?', [origin])
    c.execute("""INSERT INTO pack_industry_conflicts SELECT i.*, ?, '行业归属冲突'
        FROM incoming i JOIN ambiguous USING(day,symbol)""", [origin])
    conflicts = c.execute('SELECT count(*) FROM ambiguous').fetchone()[0]
    if conflicts:
        c.execute('DELETE FROM incoming USING ambiguous a WHERE incoming.day=a.day AND incoming.symbol=a.symbol')
    return conflicts


def publish_group(c, root, kind, key, paths, sig, created, retired):
    with combined_csv(paths) as (tmp,headers):
        cols,keys=projection(kind,key,headers)
        c.execute(f"CREATE OR REPLACE TEMP TABLE incoming AS SELECT DISTINCT {cols} FROM read_csv(?,header=true,all_varchar=true,strict_mode=true)",[str(tmp)])
    count=c.execute('select count(*) from incoming').fetchone()[0]
    if not count: raise ValueError('空数据组，不覆盖已有数据')
    if kind=='industries':
        isolate_industry_conflicts(c,key)
        count=c.execute('SELECT count(*) FROM incoming').fetchone()[0]
    validate(c,'incoming',keys)
    if kind=='members' and c.execute("select count(*) from incoming where day!=strptime(?, '%Y%m%d')::date",[key[-8:]]).fetchone()[0]:
        raise ValueError('成分记录日期与包快照日期不同，请核对')
    table='pack_'+kind
    if kind not in BARS:
        raw=table+'_records'
        c.execute(f'CREATE TABLE IF NOT EXISTS {raw} AS SELECT *, NULL::VARCHAR AS origin FROM incoming LIMIT 0')
        c.execute(f'DELETE FROM {raw} WHERE origin=?',[key]); on=' AND '.join(f'a.{k}=b.{k}' for k in keys)
        attrs=[r[0] for r in c.execute('describe incoming').fetchall() if r[0] not in keys]
        diff=' OR '.join(f'a."{k}" IS DISTINCT FROM b."{k}"' for k in attrs)
        if c.execute(f'SELECT 1 FROM incoming a JOIN {raw} b ON {on} WHERE {diff} LIMIT 1').fetchone():
            raise ValueError('与已有来源相同业务键但字段不同，已回滚')
        c.execute(f'INSERT INTO {raw} BY NAME SELECT *, ? AS origin FROM incoming',[key]);c.execute(f'CREATE OR REPLACE VIEW {table} AS SELECT DISTINCT * EXCLUDE(origin) FROM {raw}')
    else:
        # One immutable, catalogued monthly shard per kind/month. Keep the previous
        # files intact on rollback; origin enables removal of superseded source rows.
        partdir=root/'bars'/'T_pack'/kind;partdir.mkdir(parents=True,exist_ok=True)
        months={r[0] for r in c.execute("select distinct strftime(day,'%Y%m') from incoming").fetchall()}
        months.update(r[0] for r in c.execute('select month from pack_bar_sources where kind=? and origin=?',[kind,key]).fetchall())
        c.execute('delete from pack_bar_sources where kind=? and origin=?',[kind,key]);
        for m in sorted(months):
            local.check_import_cancelled();old=c.execute('select path from pack_bar_parts where kind=? and month=?',[kind,m]).fetchone()
            sql="SELECT *,? AS origin FROM incoming WHERE strftime(day,'%Y%m')=?";params=[key,m]
            if old: sql+=' UNION ALL BY NAME SELECT * FROM read_parquet(?) WHERE origin<>?';params += [old[0],key]
            c.execute('CREATE OR REPLACE TEMP TABLE merged AS '+sql,params)
            c.execute('CREATE OR REPLACE TEMP VIEW unique_rows AS SELECT DISTINCT * EXCLUDE(origin) FROM merged');validate(c,'unique_rows',keys)
            if c.execute('select 1 from merged where origin=? limit 1',[key]).fetchone(): c.execute('insert into pack_bar_sources values(?,?,?)',[kind,key,m])
            path=partdir/f'{m}_{uuid.uuid4().hex}.parquet';created.append(path)
            if old: retired.append(Path(old[0]))
            c.execute('COPY merged TO ? (FORMAT PARQUET,COMPRESSION ZSTD)',[str(path)])
            c.execute('insert or replace into pack_bar_parts values(?,?,?)',[kind,m,str(path)])
        active=[p for (p,) in c.execute('select path from pack_bar_parts where kind=? order by month',[kind]).fetchall()]
        c.execute(f'CREATE OR REPLACE VIEW {table} AS SELECT DISTINCT * EXCLUDE(origin) FROM read_parquet(['+','.join(q(p) for p in active)+'])')
    c.execute('INSERT OR REPLACE INTO pack_manifest VALUES (?,?,?,?,current_timestamp)',[key,kind,sig,count]);return count


def import_package(root=ROOT, full=False, progress=None, *, db=None):
    groups,unknown=scan(root,full); db=Path(db or local.DB_PATH);db.parent.mkdir(parents=True,exist_ok=True)
    if not groups: raise ValueError('未识别到资料包，请选择包含申万行业分类等子目录的根目录')
    rows=done=skip=0; errors=[]
    try:
        connection = duckdb.connect(str(db))
    except duckdb.IOException as exc:
        raise ValueError(f'无法打开 LocalData 写连接；请先结束占用同一数据库的回测或外部连接，然后重试。{exc}') from exc
    with connection as c:
        c.execute('CREATE TABLE IF NOT EXISTS pack_manifest(origin VARCHAR PRIMARY KEY,kind VARCHAR,signature VARCHAR,rows_written BIGINT,updated_at TIMESTAMP)');
        c.execute('CREATE TABLE IF NOT EXISTS pack_bar_parts(kind VARCHAR,month VARCHAR,path VARCHAR,PRIMARY KEY(kind,month))');
        c.execute('CREATE TABLE IF NOT EXISTS pack_bar_sources(kind VARCHAR,origin VARCHAR,month VARCHAR)');
        c.execute('CREATE TABLE IF NOT EXISTS pack_rejects(rejected_at TIMESTAMP,origin VARCHAR,message VARCHAR)');
        known=dict(c.execute('select origin,signature from pack_manifest').fetchall());
        for i,((kind,key),paths) in enumerate(groups.items(),1):
            local.check_import_cancelled();sig=signature(paths)
            if known.get(key)==sig: skip+=1;continue
            if progress: progress(f'资料包 {i}/{len(groups)}：{key}')
            c.begin(); created=[]; retired=[]
            try:
                n=publish_group(c,db.parent,kind,key,paths,sig,created,retired);local.check_import_cancelled();c.commit();rows+=n;done+=1
            except (Exception,local.ImportCancelled) as e:
                c.rollback()
                for path in created: path.unlink(missing_ok=True)
                if isinstance(e,local.ImportCancelled): raise
                err=f'{key}：{e}';errors.append(err)
                c.execute('insert into pack_rejects values (current_timestamp,?,?)',[key,str(e)])
                if progress:progress('资料包拒绝：'+err)
            else:
                for path in retired:
                    if path.parent.resolve() == (db.parent/'bars'/'T_pack'/kind).resolve():
                        try: path.unlink(missing_ok=True)
                        except OSError: pass  # Retained but not referenced by the catalogue.
        conflicts = 0
        if any(kind=='industries' for kind,_ in groups) and c.execute("select count(*) from information_schema.tables where table_name='pack_industry_conflicts'").fetchone()[0]:
            counts=c.execute('select origin,count(distinct (day,symbol)) from pack_industry_conflicts group by origin').fetchall()
            conflicts=sum(n for key,n in counts if ('industries',key) in groups)
        if errors and not done: raise ValueError(f'已提交 {done} 组；{len(errors)} 组冲突或无效。首项：{errors[0]}')
    if progress: progress(f'资料包完成：导入 {done} 组，跳过未变化 {skip} 组，忽略未识别 {len(unknown)} 项。')
    details=[]
    if conflicts: details.append(f'行业归属冲突 {conflicts} 个股票/日期组合，候选记录见 pack_industry_conflicts；其余有效记录已保留。')
    if errors: details.append(f'{len(errors)} 组未提交；首项：{errors[0]}')
    return dict(rows_written=rows,files=done,skipped_existing=skip,
                status='partial_success' if details else 'completed', message=' '.join(details))
