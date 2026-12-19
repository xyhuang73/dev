"""Shared immutable input and process specification for both Qt and headless runs."""
from quant.strategy.small_cap_event import DIFFUSION_JQ_KEYS, SESSION_JQ_KEYS, ES10_PTR_KEY, ES11_PTR_KEY, SMALL_CAP_EVENT_KEYS
import hashlib
import json
from importlib.metadata import version
from pathlib import Path
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / 'reports' / 'jq_local'
BULLET_VERSION = version('bullet-trade')
ENGINE_ID = 'bullettrade-local-v1/' + BULLET_VERSION
SUPPORTED = {'S000004', 'S000005', 'S000006', 'ES000007'} | SMALL_CAP_EVENT_KEYS


def engine_for(key):
    if key in DIFFUSION_JQ_KEYS:
        return 'bullettrade-local-v4-bulk/' + BULLET_VERSION
    return 'bullettrade-local-v3/' + BULLET_VERSION if key in SESSION_JQ_KEYS else ENGINE_ID


def data_stamp(key=None):
    """Identity of local input catalog and its T shards; no bar data read."""
    from quant.data.localdata_market import DB_PATH, _connect
    paths = [DB_PATH]
    # Invalidate cached research if historical names, ST snapshots or lifetimes change.
    if key in SESSION_JQ_KEYS or key in (ES10_PTR_KEY, ES11_PTR_KEY):
        from quant.gateway.security_status import configured_files
        from quant.gateway.jq_listing_directory import ListingDirectory
        try:
            directory = ListingDirectory.configured()
            normalized, snapshots, renames = configured_files()
            paths.extend([directory.current, directory.retired, *normalized, *snapshots])
            if renames:
                paths.append(renames)
        except (ValueError, OSError):
            pass  # Opening historical reports must remain possible without LocalData.
    if DB_PATH.is_file():
        import duckdb
        try:
            with _connect() as con:
                paths += [Path(row[0]) for row in con.execute(
                    "select file_path from bar_partitions where source='T' order by file_path").fetchall()]
        except duckdb.Error:
            # Old/locked catalogs must not prevent opening a historical report.
            return 'unavailable'
    digest = hashlib.sha256()
    for path in paths:
        try:
            stat = path.stat(); identity = (stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            identity = None
        digest.update(repr((str(path), identity)).encode())
    return digest.hexdigest()


def validate_job(job):
    if job.strategy_key not in SUPPORTED:
        raise ValueError(f'{job.strategy_key} 尚未适配聚宽兼容账户回测，不运行旧撮合。')
    if job.market_data_source != 'localdata_t':
        raise ValueError('聚宽回测仅支持 LocalData-T。')


def record_status(folder, status, **details):
    path = folder / 'result.json'
    temporary = path.with_suffix('.tmp')
    config = folder/'config.json'
    engine = json.loads(config.read_text(encoding='utf8')).get('engine', ENGINE_ID) if config.exists() else ENGINE_ID
    temporary.write_text(json.dumps(dict(run_id=folder.name, engine_id=engine, status=status, **details),
                                    ensure_ascii=False, indent=2, allow_nan=False),encoding='utf8')
    temporary.replace(path)


def new_run(cfg, script):
    folder = RUNS / uuid4().hex
    folder.mkdir(parents=True)
    (folder / 'strategy.py').write_bytes(script)
    from quant.gateway.jq_adjustment import POLICY_VERSION
    cfg = dict(cfg, price_policy=POLICY_VERSION, engine=engine_for(cfg.get('strategy_key')), run_id=folder.name,
               strategy_sha256=hashlib.sha256(script).hexdigest())
    (folder / 'config.json').write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf8')
    record_status(folder, "prepared")
    return folder


def worker_command(folder):
    return [sys.executable, '-X', 'utf8', '-u', '-m', 'scripts.jq_offline_run', str(folder)]
