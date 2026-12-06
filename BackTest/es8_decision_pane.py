"""ES8 stock/day drilldown: the symbol is a report filter, not a job input."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QPlainTextEdit,
                               QPushButton, QVBoxLayout, QWidget)

from quant.report.es8_stock_decision import DecisionReport


class ReplayWorker(QThread):
    progress = Signal(str)

    def __init__(self, job, parent):
        super().__init__(parent)
        self.job = job
        self.path = None
        self.message = ''

    def run(self):
        try:
            from .jq_registered import run_registered
            self.job.cancel_check = self.isInterruptionRequested
            self.job.replay_progress = lambda pct, label: self.progress.emit(f'组合回放 {pct}% ｜ {label}')
            result = run_registered(self.job, self.progress.emit)
            self.path = result.excel_path if result.ok else result.diagnostic_report_path
            self.message = result.message
        except Exception as exc:
            self.message = f'回放失败：{exc}'


class ES8DecisionPane(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.path = self.report = None
        self.generation = 0
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('股票只用于查询。回放保留全市场排名、组合资金和持仓；换股或换日无需重跑。'))
        row = QHBoxLayout()
        layout.addLayout(row)
        self.symbol = QComboBox()
        self.symbol.setEditable(True)
        self.symbol.setInsertPolicy(QComboBox.NoInsert)
        self.symbol.lineEdit().setPlaceholderText('可输入未成交代码，如 000595')
        self.date = QComboBox()
        for label, widget in [('股票', self.symbol), ('交易日', self.date)]:
            row.addWidget(QLabel(label))
            row.addWidget(widget, 1)
        self.query = QPushButton('查询原因')
        row.addWidget(self.query)
        self.replay = QPushButton('按当前参数回放完整组合')
        self.cancel = QPushButton('停止回放')
        self.cancel.setEnabled(False)
        row.addWidget(self.replay)
        row.addWidget(self.cancel)
        self.source = QLabel()
        self.source.setWordWrap(True)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.source)
        layout.addWidget(self.status)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        layout.addWidget(self.detail, 1)
        self.query.clicked.connect(self.render)
        self.symbol.activated.connect(self.render)
        self.symbol.lineEdit().editingFinished.connect(self.render)
        self.date.currentIndexChanged.connect(self.render)
        self.replay.clicked.connect(self.launch)
        self.cancel.clicked.connect(host.stop)
        self.bind(None)

    def bind(self, path, preferred=''):
        self.generation += 1
        if self.host.worker and self.host.worker.isRunning():
            self.host.worker.requestInterruption()
        self.path, self.preferred = path, preferred
        self.report = None
        self.detail.clear()
        self.date.clear()
        self.symbol.clear()
        self.symbol.setEditText(preferred)
        self.status.clear()
        self.source.setText('尚无组合报告，可运行回放。' if not path else '等待载入所选原报告')
        if path and self.isVisible():
            self.load()

    def showEvent(self, event):
        super().showEvent(event)
        if self.path and self.report is None:
            self.load()

    def load(self, replay=False):
        old_day = self.date.currentText()
        sym = self.symbol.currentText() or self.preferred
        try:
            self.report = DecisionReport(self.path)
        except (OSError, ValueError, KeyError) as exc:
            self.report = None
            self.source.setText(f'无法读取组合证据：{exc}。可用当前参数另行回放。')
            self.detail.clear()
            return
        self.origin = '独立组合回放' if replay else '所选原回测'
        for widget, items, preferred in [(self.symbol,self.report.symbols,sym), (self.date,self.report.days,old_day)]:
            widget.blockSignals(True)
            widget.clear()
            widget.addItems(items)
            if preferred and (widget.isEditable() or preferred in items):
                widget.setCurrentText(preferred)
            widget.blockSignals(False)
        self.update_source()
        self.render()

    def update_source(self):
        if self.report is None:
            return
        meta = self.report.meta
        try:
            stale = meta['parameters'] != self.host.owner.values()
        except (ValueError, KeyError, TypeError):
            stale = True
        self.host.result_stale = stale
        description = '仅供诊断 ｜ ' if meta.get('report_status') == 'diagnostic' else ''
        description += '与当前参数不同；查询仍使用该报告 ｜ ' if stale else ''
        self.source.setText(f"{self.origin} ｜ {description}{meta.get('start')}～{meta.get('end')} ｜ {Path(self.path)}")

    def render(self, *_):
        if self.report is not None:
            try:
                text = self.report.explain(self.symbol.currentText(), self.date.currentText())
            except (ValueError, KeyError, OSError) as exc:
                text = str(exc)
            self.detail.setPlainText(text)

    def launch(self):
        owner = self.host.owner
        if self.host.worker is not None:
            return
        if owner.worker and owner.worker.isRunning():
            self.status.setText('请先停止当前策略回测或寻优任务。')
            return
        try:
            job = replace(owner.current_job(), strategy_params=deepcopy(owner.values()), backtest_mode='event')
            job.es8_decision_trace = True
            job.compact_report = True
            self.host.worker = worker = ReplayWorker(job, self)
        except (ValueError, TypeError, OSError) as exc:
            self.status.setText(str(exc))
            return
        self.replay.setEnabled(False)
        self.cancel.setEnabled(True)
        self.status.setText('正在准备完整组合回放…')
        worker.generation = self.generation
        worker.progress.connect(self.status.setText)
        worker.finished.connect(self.finished)
        worker.start()

    def finished(self):
        worker = self.host.worker
        if worker.generation == self.generation:
            self.status.setText(worker.message)
            if worker.path and not worker.isInterruptionRequested():
                self.path = worker.path
                self.load(replay=True)
        self.host.worker = None
        worker.deleteLater()
        self.replay.setEnabled(True)
        self.cancel.setEnabled(False)
