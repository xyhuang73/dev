"""Read completed platform reports in place; no second copy or mutable index."""
from dataclasses import dataclass
from datetime import date, datetime
import json
import math
from pathlib import Path
import re

from .ptrade_runner import ROOT

REPORTS_ROOT = ROOT / 'reports' / 'ptrade_local'


@dataclass(frozen=True)
class WorkbenchRun:
    folder: Path
    start: str
    end: str
    capital: float
    period: str
    total_return: float
    saved_at: float

    @property
    def run_id(self):
        return self.folder.name

    @property
    def number(self):
        return f"PTR-{self.run_id[:12]}"

    @property
    def equity_path(self):
        return self.folder / 'equity.csv'

    @property
    def label(self):
        return (f'{self.number}  {self.start} ~ {self.end}  '
                f'{self.capital:,.2f} 元 · {self.period} · {self.total_return:+.2%}')

    @property
    def tooltip(self):
        saved = datetime.fromtimestamp(self.saved_at).strftime('%Y-%m-%d %H:%M:%S')
        return f'{self.label}\n完整编号：{self.run_id}\n保存时间：{saved}\n{self.folder}'


def platform_runs(reports_root, strategy_path, strategy_key):
    """Use the recorded source identity, not filename alone or current source hash."""
    try:
        source = strategy_path.relative_to(ROOT).as_posix()
        folders = list(reports_root.iterdir())
    except (ValueError, OSError):
        return []
    runs = []
    for folder in folders:
        if not re.fullmatch(r'[0-9a-f]{32}', folder.name) or not folder.is_dir():
            continue
        try:
            cfg = json.loads((folder / 'config.json').read_text(encoding='utf-8-sig'))
            if (cfg.get('backend_key') != 'ptrade' or cfg.get('strategy_source_variant') != 'platform'
                    or cfg.get('strategy_key') != strategy_key or cfg.get('run_id') != folder.name
                    or cfg.get('strategy_source') != source):
                continue
            metrics_file = folder / 'metrics.json'
            if not (folder / 'equity.csv').is_file():
                continue
            metrics = json.loads(metrics_file.read_text(encoding='utf-8-sig'))
            capital, total_return = float(cfg['capital']), float(metrics['total_return'])
            if capital <= 0 or not math.isfinite(capital) or not math.isfinite(total_return):
                continue
            start, end = (date.fromisoformat(cfg[field]).isoformat() for field in ('start', 'end'))
            runs.append(WorkbenchRun(folder, start, end, capital, str(cfg['execution_period']),
                                     total_return, metrics_file.stat().st_mtime))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            # Incomplete, cancelled or malformed reports are not history options.
            continue
    return sorted(runs, key=lambda run: (run.saved_at, run.run_id), reverse=True)
