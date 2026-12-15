"""Move one registered analysis strategy out of the source tree for reversible deletion."""
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from InnerStrategy import inner_registry
from quant.strategy.registry import get_strategy_spec, invalidate_strategy_specs

# These are shared with account/paper-trading infrastructure, not removable leaves.
_PROTECTED = {
    'S000001': '其他策略共用的行情和回测入口依赖该源码',
    'S000004': '其他策略和模型交易使用该源码',
    'S000005': '模型交易和部分策略寻参使用该源码',
    'S000006': '模型交易及 S7 策略使用该源码',
}
_COMPANION_FILES = {'ES000008': ('ES000008_小市值15天择时.py',)}


def strategy_files_for_deletion(strategy_key: str) -> tuple[Path, ...]:
    """Resolve only registered, strategy-owned Python sources inside the workspace."""
    entry = inner_registry.get_strategy_entry(strategy_key)
    if entry is None:
        raise ValueError('策略已不存在，请刷新列表。')
    if strategy_key in _PROTECTED:
        raise ValueError(f'不能删除：{_PROTECTED[strategy_key]}。')
    if strategy_key == 'S000007' and inner_registry.get_strategy_entry('ES000007'):
        raise ValueError('ES000007 依赖此文件，请先删除 ES000007。')
    spec = get_strategy_spec(strategy_key)
    module = entry.get('module')
    if spec is None or module != spec.module or not module.isidentifier() or module.startswith('_'):
        raise ValueError('注册表中的策略源码名称不合法。')
    root = inner_registry._STRATEGIES_DIR
    if root.resolve() != root:
        raise ValueError('策略目录不能重定向到其他位置。')
    files = tuple(root / name for name in (f'{module}.py', *_COMPANION_FILES.get(strategy_key, ())))
    for path in files:
        if path.resolve() != path or not path.is_file():
            raise ValueError(f'策略源码缺失或不是普通文件：{path.name}')
    return files


def delete_analysis_strategy(strategy_key: str, expected_files: tuple[Path, ...]) -> Path:
    files = strategy_files_for_deletion(strategy_key)
    if files != expected_files:
        raise ValueError('待删除的策略源码已变更，请重新确认。')
    archive_root = files[0].parent.parent / '.deleted_strategies'
    if archive_root.resolve() != archive_root:
        raise ValueError('策略回收目录不能重定向到其他位置。')
    archive = archive_root / f'{datetime.now():%Y%m%d-%H%M%S}-{strategy_key}-{uuid4().hex[:8]}'
    archive.mkdir(parents=True)
    moved = []
    try:
        for source in files:
            destination = archive / source.name
            source.rename(destination)
            moved.append((source, destination))
        inner_registry.force_rebuild_inner_registry_file()
    except Exception:
        try:
            for source, destination in reversed(moved):
                destination.rename(source)
            archive.rmdir()
        finally:
            invalidate_strategy_specs()
        raise
    return archive
