"""Single-writer, direct Parquet publication for T equity minutes; no live/QMT calls."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack

import duckdb
import pandas as pd

from quant.data import localdata_import as imp

_LOCK = threading.Lock()
GROUP_SIZE = 24


def _wsl(path):
    win = PureWindowsPath(path)
    if len(win.drive) != 2 or not win.is_absolute():
        raise ValueError(f'GPU 试验需要本地 Windows 盘符：{path}')
    return '/mnt/' + win.drive[0].lower() + '/' + '/'.join(win.parts[1:])


def _remove_group(cache, path):
    resolved = path.resolve()
    if resolved.parent != cache.resolve() or not re.fullmatch(r'[0-9a-f]{64}(?:\.partial)?', resolved.name):
        raise ValueError(f'拒绝删除非本次分组目录：{path}')
    shutil.rmtree(resolved)


def _groups(entries, workers, cache, start, end, backend, progress):
    # Interleave heavy files across workers; file_no retains the original duplicate precedence.
    from . import minute_fast_worker as worker
    version = hashlib.sha256(Path(worker.__file__).read_bytes()).hexdigest()
    todo = sorted(entries, key=lambda pair: (-Path(pair[1]).stat().st_size, pair[0]))
    size = min(GROUP_SIZE, max(1, (len(todo) + workers - 1) // workers))
    groups = [todo[i:i+size] for i in range(0, len(todo), size)]
    pending, parts, counts, completed = {}, {}, [], []
    unique_symbols = []
    began = time.monotonic()
    def consume(folder, expected):
        item = json.loads((folder/'done.json').read_text(encoding='utf8'))
        if [row[0] for row in item['files']] != [seq for seq, _ in expected]:
            raise ValueError('缓存源文件序号不匹配')
        local_parts = []
        for name in item['parts']:
            path = folder/name
            if not path.is_file():
                raise FileNotFoundError(path)
            if path.resolve().parents[1] != (folder/'parts').resolve():
                raise ValueError('非法分片缓存路径')
            local_parts.append(str(path))
        # Row counts from Parquet metadata, no full data scan.
        if local_parts:
            with duckdb.connect() as probe:
                n = probe.execute('SELECT sum(num_rows) FROM parquet_file_metadata(?)',[local_parts]).fetchone()[0]
        else:
            n = 0
        if n != sum(w for _,_,w in item['files']):
            raise ValueError(f'临时分片行数与输入不匹配：{folder}')
        for path in map(Path,local_parts):
            parts.setdefault(path.parent.name.split('=')[1], []).append(str(path))
        unique_symbols.extend(item['unique_symbols'])
        completed.append(folder)
        counts.extend(item['files'])
        if progress:
            progress(f'T 1m: 文件 {len(counts)}/{len(entries)}，读取 {sum(r for _,r,w in counts):,} 行，写入临时分片（{sum(r for _,r,w in counts)/max(.01,time.monotonic()-began):,.0f} 行/秒）')
    try:
        for group in groups:
            imp.check_import_cancelled()
            fingerprint = [(i, p, Path(p).stat().st_size, Path(p).stat().st_mtime_ns) for i,p in group]
            key = hashlib.sha256(json.dumps([version, pd.__version__, duckdb.__version__, backend, start, end, fingerprint]).encode()).hexdigest()
            folder = cache/key
            if (folder/'done.json').is_file():
                consume(folder, group)
                continue
            partial = cache/(key+'.partial')
            if partial.exists():
                _remove_group(cache,partial)
            job = {'folder': str(partial), 'files': group, 'start': start, 'end': end,
                   'locations': {p: str(Path(p).resolve()) for _,p in group}}
            config = cache/(key+'.json')
            cmd = [sys.executable, '-m', 'quant.data.minute_fast_worker', str(config)]
            if backend == 'gpu':
                job.update(folder=_wsl(partial), windows_mount=True)
                cmd = ['wsl.exe', '--cd', _wsl(imp.ROOT), '--exec', os.getenv('LOCALDATA_WSL_PYTHON','python3'),
                       '-m','cudf.pandas','-m','quant.data.minute_fast_worker',_wsl(config)]
            config.write_text(json.dumps(job), encoding='utf8')
            err = cache/(key+'.log')
            with err.open('wb') as stream:
                proc = subprocess.Popen(cmd, cwd=imp.ROOT, stdout=stream, stderr=subprocess.STDOUT,
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            pending[proc] = partial, folder, group, config, err
            while len(pending) >= workers:
                _poll(pending, consume)
        while pending:
            _poll(pending, consume)
    finally:
        for proc in pending:
            if proc.poll() is None:
                proc.terminate()
            proc.wait()
    distinct_keys = None not in unique_symbols and len(unique_symbols) == len(set(unique_symbols))
    return parts, counts, completed, distinct_keys


def _poll(pending, consume):
    imp.check_import_cancelled()
    for proc, (partial, folder, group, config, err) in list(pending.items()):
        status = proc.poll()
        if status is None:
            continue
        del pending[proc]
        if status:
            raise RuntimeError(f'分钟解析失败；未发布，请查看 {err}: '+err.read_text(encoding='utf8',errors='replace')[-1200:])
        partial.rename(folder)
        config.unlink(); err.unlink()
        consume(folder, group)
        return
    time.sleep(.15)


def journal(cache, final, old, batch):
    """Keep canonical paths unchanged, but retain old bytes until catalog commit."""
    backup = cache / 'previous.parquet'
    if old == final:
        try:
            os.link(final, backup)
        except OSError:
            shutil.copyfile(final, backup)
    payload = dict(final=str(final), old=str(old) if old else None, batch=batch)
    tmp = cache/'publish.tmp'
    tmp.write_text(json.dumps(payload), encoding='utf8')
    tmp.replace(cache/'publish.json')


def recover(db, cache):
    record, backup = cache/'publish.json', cache/'previous.parquet'
    if record.is_file():
        item = json.loads(record.read_text(encoding='utf8'))
        final = Path(item['final']); old = Path(item['old']) if item['old'] else None
        base = (imp.LOCALDATA_ROOT/'bars'/'T'/'equity'/'1m').resolve()
        if any(not p.resolve().is_relative_to(base) for p in (final,old) if p):
            raise ValueError('非法发布恢复路径')
        row = db.execute('SELECT artifact_path FROM import_manifest WHERE import_batch=?',[item['batch']]).fetchone()
        committed = row and str(final) in (row[0] or '').split(';')
        if committed:
            if old and old != final:
                old.unlink(missing_ok=True)
        elif old == final:
            # Copy then replace so a second recovery is safe if interrupted here.
            tmp = final.with_suffix('.restore.tmp')
            try:
                tmp.unlink(missing_ok=True)
                os.link(backup,tmp)
            except OSError:
                shutil.copyfile(backup,tmp)
            os.replace(tmp,final)
            tmp.unlink(missing_ok=True)
        else:
            final.unlink(missing_ok=True)
        record.unlink()
    backup.unlink(missing_ok=True)


def run(folder, start, end, progress, selected, stock_progress, skip_existing, workers, backend, *, files=None, fill_only=False):
    """Return None for an incompatible legacy staging DB; caller retains the original path."""
    files = sorted(folder.glob('*.csv')) if files is None else files
    if not files:
        raise FileNotFoundError(f'未找到 CSV: {folder}')
    workers = 1 if backend == 'gpu' else max(1, min(int(workers), 4))
    cache = imp.LOCALDATA_ROOT / '.minute-fast'
    cache.mkdir(parents=True, exist_ok=True)
    selected = selected if selected is not None else set()
    with ExitStack() as stack:
        if not _LOCK.acquire(False):
            raise RuntimeError('已有分钟快速导入正在运行')
        stack.callback(_LOCK.release)
        # Exclusive writable DuckDB handle prevents a second process using this cache.
        stack.callback(duckdb.connect(str(cache/'lock.db')).close)
        db = imp._connect(); stack.callback(db.close)
        recover(db,cache)
        staged = db.execute("SELECT 1 FROM bars WHERE source='T' AND period='1m' LIMIT 1").fetchone()
        if staged and not fill_only:
            if progress: progress('暂存表有未发布分钟行，改用兼容导入，不跳过旧数据')
            return None
        covered = imp._fully_covered_symbols('T','equity','1m',start,end) if skip_existing else set()
        entries, symbols, skipped = [], {}, 0
        for i,path in enumerate(files):
            imp.check_import_cancelled()
            try:
                code = imp._t_file_symbol(path,'1m')
            except (ValueError, KeyError, IndexError):
                code = ''
            if code in covered:
                skipped += 1; selected.add(code)
            else:
                entries.append((i,str(path))); symbols[i] = code
        total_bytes = sum(Path(p).stat().st_size for _,p in entries)
        if shutil.disk_usage(cache).free < total_bytes + 128*1024**2:
            raise OSError('临时磁盘空间不足（预检按待解析 CSV 总大小加 128 MiB 预留）')
        if progress: progress(f'开始导入 T 股票分钟：{backend}，{workers} 路，{len(entries)} 个源文件')
        parts, counts, completed, distinct_keys = _groups(entries,workers,cache,start,end,backend,progress)
        batch = uuid.uuid4().hex
        total_read = sum(r for _,r,w in counts); written = sum(w for _,r,w in counts)
        success = sorted({symbols[i] for i,r,w in counts if w and symbols[i]})
        if stock_progress: stock_progress(len(success), len(success))
        db.execute('''INSERT INTO import_manifest (import_batch,source,period,source_root,started_at,
                   requested_start,requested_end,status) VALUES (?, 'T','1m',?,current_timestamp,?,?,'running')''',
                   [batch,str(folder),pd.Timestamp(start).date(),pd.Timestamp(end).date()])
        paths = []
        added = 0
        try:
            for code in success:
                imp._register_instrument(db,code,'equity')
            for idx,(month, pieces) in enumerate(sorted(parts.items()),1):
                imp.check_import_cancelled()
                # Cast every payload field to the legacy bars type. The only extra public field is asset_type.
                src = '''SELECT symbol,'1m'::VARCHAR AS period,timestamp,timestamp::DATE AS trading_day,
                         open,high,low,close,volume,amount,'lots'::VARCHAR AS volume_unit,'T'::VARCHAR AS source,
                         source_file,extras_json::JSON AS extras_json,?::VARCHAR AS import_batch,
                         current_timestamp::TIMESTAMP AS imported_at,'equity'::VARCHAR AS asset_type
                         FROM read_parquet(?,hive_partitioning=false)'''
                if not distinct_keys:
                    src += ''' QUALIFY row_number() OVER (PARTITION BY symbol,timestamp
                               ORDER BY file_no DESC,row_no DESC)=1'''
                params = [batch, pieces]
                if fill_only:
                    old = db.execute("SELECT file_path FROM bar_partitions WHERE source='T' AND "
                                     "asset_type='equity' AND period='1m' AND partition_month=?", [month]).fetchone()
                    if old:
                        src = f'SELECT n.* FROM ({src}) n ANTI JOIN read_parquet(?) o USING(symbol,timestamp)'
                        params.append(old[0])
                    # Once a shard exists, readers use it instead of the legacy bars table.
                    # Include legacy-only rows when publishing, with published quotes taking precedence.
                    if staged:
                        month_start = pd.to_datetime(month, format='%Y%m')
                        month_end = month_start + pd.offsets.MonthBegin(1)
                        legacy = """SELECT b.*, 'equity' AS asset_type FROM bars b
                            LEFT JOIN instruments i ON i.symbol=b.symbol
                            WHERE b.source='T' AND b.period='1m' AND b.trading_day>=?
                              AND b.trading_day<? AND coalesce(i.asset_type,'equity')='equity'"""
                        bounds = [month_start.date(), month_end.date()]
                        src = f'SELECT n.* FROM ({src}) n ANTI JOIN ({legacy}) l USING(symbol,timestamp)'
                        params.extend(bounds)
                    missing = db.execute(f'SELECT count(*) FROM ({src})', params).fetchone()[0]
                    if progress: progress(f'退市分钟 {month}：待补 {missing:,} 条')
                    if not missing:
                        continue
                    added += missing
                    if staged:
                        legacy_params = list(bounds)
                        if old:
                            legacy = f'SELECT l.* FROM ({legacy}) l ANTI JOIN read_parquet(?) o USING(symbol,timestamp)'
                            legacy_params.append(old[0])
                        src = f'{src} UNION ALL {legacy}'
                        params.extend(legacy_params)
                began = time.monotonic()
                def phase(text):
                    imp.check_import_cancelled()
                    if progress: progress(f'Parquet 分片 {idx}/{len(parts)}：T/equity/1m/{month} · {text}（本片已用 {time.monotonic()-began:.1f} 秒）')
                item = imp._write_bar_partition(db,'T','equity','1m',month,prune_legacy=False,
                                                phase=phase,incoming=(src,params), publish_batch=batch)
                if item is None: raise ValueError(f'快速分片为空：{month}')
                paths.append(item['path'])
                if progress: progress(f'Parquet 分片 {idx}/{len(parts)}：{month} 已提交，{item["rows"]:,} 行')
            db.execute("""UPDATE import_manifest SET finished_at=current_timestamp,status='completed',
                       files_seen=?,files_ok=?,rows_read=?,rows_written=?,rows_rejected=?,artifact_path=?
                       WHERE import_batch=?""", [len(entries),len(entries),total_read,added if fill_only else written,total_read-written,';'.join(paths),batch])
        except BaseException:
            db.execute("UPDATE import_manifest SET status='interrupted' WHERE import_batch=?",[batch])
            raise
        selected.update(success)
        # Checkpoints are retained on error; clean only verified groups for this completed job.
        for dirname in completed:
            if dirname.parent == cache and (dirname/'done.json').is_file():
                _remove_group(cache,dirname)
        return dict(batch=batch, published={'paths':paths,'files':len(paths)}, files=len(entries), files_ok=len(entries),
                    rows_read=total_read, rows_written=added if fill_only else written, rejects=0, symbols=sorted(selected),
                    database=str(imp.DB_PATH),status='completed',skipped_existing=skipped)
