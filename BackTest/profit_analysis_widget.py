"""Profit summaries for the report currently bound in strategy analysis."""
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot
from PySide6.QtWidgets import (QAbstractItemView, QHeaderView, QHBoxLayout, QLabel,
                               QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from quant.report.profit_analysis import analyze_profit
from .run_stock_ledger import read_ledgers


class _Result(QObject):
    ready = Signal(int, object, str)


class _Load(QRunnable):
    def __init__(self, token, path, strategy):
        super().__init__()
        self.token, self.path, self.strategy = token, path, strategy
        self.result = _Result()

    def run(self):
        try:
            fills, _, _ = read_ledgers(self.path, self.strategy)
            data = analyze_profit(self.path, fills)
        except Exception as exc:
            self.result.ready.emit(self.token, None, str(exc))
        else:
            self.result.ready.emit(self.token, data, '')


class ProfitAnalysisWidget(QWidget):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.path = None
        self.token = 0
        self.loaded = False
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        top.addWidget(self.status, 1)
        self.refresh = QPushButton('重新分析')
        self.refresh.clicked.connect(self.reload)
        top.addWidget(self.refresh)
        layout.addLayout(top)
        self.tables = []
        for title, first, weight in [('按卖出日市场状态统计', '市场状态', 5),
                                     ('按实际卖出原因统计', '卖出原因', 7)]:
            layout.addWidget(QLabel(title))
            headers = [first, '笔数', '平均最高涨幅', '平均卖出涨幅', '平均回吐(百分点)', '平均最大回撤']
            if weight == 7:
                headers.append('峰值差额(元)')
            table = QTableWidget(0, len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            table.setAlternatingRowColors(True)
            table.verticalHeader().hide()
            table.horizontalHeader().setMinimumSectionSize(65)
            table.setMinimumWidth(0)
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
            table.setColumnWidth(1, 72)
            table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            self.tables.append(table)
            layout.addWidget(table, weight)
        note = QLabel('按先进先出匹配已卖出股数，每段等权，涨幅未扣费。回吐为最高涨幅减卖出涨幅。'
                      '峰值差额为最高价与卖出价之差乘股数，含买入日高点，不能视作可实现收益。')
        note.setWordWrap(True)
        layout.addWidget(note)
        self.bind_report(None)

    def bind_report(self, path):
        self.path = str(path) if path else None
        self.token += 1
        self.loaded = False
        for table in self.tables:
            table.setRowCount(0)
        self.refresh.setEnabled(bool(self.path))
        self.status.setToolTip(self.path or '')
        self.status.setText('请选择已有回测报告或运行回测。' if not path else '等待分析')
        if self.isVisible():
            self.load()

    def reload(self):
        self.bind_report(self.path)

    def showEvent(self, event):
        super().showEvent(event)
        self.load()

    def load(self):
        if self.loaded or not self.path:
            return
        self.loaded = True
        self.refresh.setEnabled(False)
        folder = Path(self.path).parent
        run = folder.parent if folder.name == 'analysis' else folder
        self.label = f'{self.owner.job.strategy_key}  ·  {run.name}'
        self.status.setText(f'{self.label}  ·  正在读取成交和分钟行情…')
        task = _Load(self.token, self.path, self.owner.job.strategy_key)
        task.result.ready.connect(self.display, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    @Slot(int, object, str)
    def display(self, token, result, error):
        if token != self.token:
            return
        self.refresh.setEnabled(True)
        if result is None:
            self.status.setText(f'{self.label}  ·  无法分析：{error}')
            return
        states, reasons, used, total = result
        self.status.setText(f'{self.label}  ·  已统计 {used}/{total} 笔平仓配对  ·  '
                            f'行情缺失跳过 {total-used} 笔  ·  期末未卖出部分不计入')
        for table, rows in zip(self.tables, (states, reasons)):
            table.setRowCount(len(rows))
            for i, (name, count, peak, sold, gap, draw, amount) in enumerate(rows):
                values = [name, str(int(count)), f'{peak:.2%}', f'{sold:.2%}',
                          f'{gap:.2f}', f'{draw:.2%}', f'{amount:,.2f}']
                for j, value in enumerate(values[:table.columnCount()]):
                    item = QTableWidgetItem(str(value))
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    table.setItem(i, j, item)
