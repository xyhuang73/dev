"""Private workers for the T equity minute fast path. Never open the market database."""
from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pandas as pd

from quant.data.localdata_import import _T_MINUTE_MAP, _norm_symbol, _float_or_none


def _symbol(value):
    try:
        return _norm_symbol(value)
    except ValueError:
        return None


def _number(value):
    # Unusual object columns use exactly the legacy scalar conversion (e.g. whitespace).
    try:
        return _float_or_none(value), True
    except (TypeError, ValueError, OverflowError):
        return None, False


def normalize(frame, start, end):
    dates = pd.to_datetime(frame['时间'].astype(str), format='mixed', errors='coerce')
    selected = dates.ge(start) & dates.lt(end)
    data = frame.loc[selected]
    out = pd.DataFrame(index=data.index)
    codes = data['代码']
    out['symbol'] = codes.map({v: _symbol(v) for v in codes.dropna().unique()})
    valid = out.symbol.notna()
    out['timestamp'] = dates.loc[selected].dt.floor('us')
    for key, column in _T_MINUTE_MAP.items():
        if key not in data:
            out[column] = float('nan')
        elif pd.api.types.is_numeric_dtype(data[key]):
            out[column] = data[key].astype('float64')
        else:
            parsed = data[key].map(_number)
            valid &= parsed.map(lambda x: x[1]).astype(bool)
            out[column] = parsed.map(lambda x: x[0]).astype('float64')
    out = out.loc[valid].copy()
    # Preserve the original JSON text (including float precision, nulls and key order).
    extra = data.drop(columns=['时间', '代码', *_T_MINUTE_MAP], errors='ignore').loc[valid]
    keys = list(extra.columns)
    if keys:
        extra = extra.astype(object).where(extra.notna(), None)
        out['extras_json'] = [json.dumps(dict(zip(keys, row)), ensure_ascii=False, default=str)
                              for row in extra.itertuples(index=False, name=None)]
    else:
        out['extras_json'] = '{}'
    out['row_no'] = out.index.astype('int64')
    return out


def build_group(job):
    """One bounded group, partitioned by month before the coordinator sees it."""
    if job.get('windows_mount'):
        import cupy
        if cupy.cuda.runtime.getDeviceCount() < 1:
            raise RuntimeError('GPU 对照需要可见的 CUDA 设备')
    folder = Path(job['folder']); folder.mkdir(parents=True, exist_ok=False)
    start, end = pd.Timestamp(job['start']), pd.Timestamp(job['end']) + pd.Timedelta(days=1)
    files, unique_symbols = [], []
    with duckdb.connect(str(folder / 'stage.db'), config={'threads': '1', 'memory_limit': '512MB'}) as db:
        db.execute('''CREATE TABLE chunk(symbol VARCHAR, timestamp TIMESTAMP, open DOUBLE,
            high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, amount DOUBLE, extras_json JSON,
            row_no BIGINT, file_no BIGINT, source_file VARCHAR)''')
        for seq, source in job['files']:
            read = written = 0
            one_symbol, previous_ts, disjoint = None, None, True
            location = job['locations'][source]
            path = Path(location)
            if job.get('windows_mount'):
                from pathlib import PureWindowsPath
                win = PureWindowsPath(location)
                path = Path('/mnt', win.drive[0].lower(), *win.parts[1:])
            for frame in pd.read_csv(path, encoding='utf-8-sig', chunksize=100_000, low_memory=False):
                read += len(frame)
                out = normalize(frame, start, end)
                if not out.empty:
                    if disjoint:
                        codes = out.symbol.unique()
                        ts = out['timestamp']
                        disjoint = (len(codes) == 1 and (one_symbol is None or codes[0] == one_symbol)
                                    and ts.is_monotonic_increasing and ts.is_unique
                                    and (previous_ts is None or ts.iloc[0] > previous_ts))
                        one_symbol, previous_ts = codes[0], ts.iloc[-1]
                    out['file_no'], out['source_file'] = seq, source
                    host = out.as_cpu_object() if job.get('windows_mount') and hasattr(out,'as_cpu_object') else out
                    db.register('incoming', host)
                    try:
                        db.execute('INSERT INTO chunk BY NAME SELECT * FROM incoming')
                    finally:
                        db.unregister('incoming')
                    written += len(out)
            files.append([seq, read, written])
            if written:
                unique_symbols.append(one_symbol if disjoint else None)
        db.execute("""COPY (SELECT *, strftime(timestamp,'%Y%m') AS month FROM chunk)
                      TO ? (FORMAT PARQUET, PARTITION_BY(month), COMPRESSION SNAPPY)""", [str(folder / 'parts')])
    (folder / 'stage.db').unlink()
    manifest = {'files': files, 'unique_symbols': unique_symbols, 'parts': [str(p.relative_to(folder).as_posix()) for p in sorted((folder / 'parts').glob('*/*.parquet'))]}
    (folder / 'done.json').write_text(json.dumps(manifest), encoding='utf8')
    return manifest


if __name__ == '__main__':
    import sys
    build_group(json.loads(Path(sys.argv[1]).read_text(encoding='utf8')))
