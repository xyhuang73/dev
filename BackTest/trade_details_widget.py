"""Strategy/parameter-bound, read-only trade queries over persisted run reports."""
import json
import pandas as pd
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
                               QLineEdit, QTableWidget, QAbstractItemView)
from .run_stock_ledger import read_ledgers, RunStockLedger


class TradeDetailsWidget(QWidget):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.fills = pd.DataFrame()
        layout = QVBoxLayout(self)
        self.source = QLabel(); self.source.setWordWrap(True)
        layout.addWidget(self.source)
        self.runs = QComboBox(); layout.addWidget(self.runs)
        filters = QHBoxLayout()
        self.symbol = QLineEdit(); self.symbol.setPlaceholderText('搜索股票代码')
        self.date = QComboBox()
        self.direction = QComboBox(); self.direction.addItems(['全部方向', '买入', '卖出'])
        for widget in (self.symbol, self.date, self.direction): filters.addWidget(widget)
        layout.addLayout(filters)
        self.summary = QLabel(); layout.addWidget(self.summary)
        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table)
        self.runs.currentIndexChanged.connect(self.load)
        self.symbol.textChanged.connect(self.render)
        self.date.currentTextChanged.connect(self.render)
        self.direction.currentTextChanged.connect(self.render)

    def refresh(self):
        try:
            config = self.owner.values()
            ident = self.owner.identity(config)
        except (ValueError, TypeError):
            config = None
            ident = '当前参数无效'
        records = [r for r in self.owner.runs
                   if config is not None and r.get('config') == config
                   and r.get('context', {}).get('strategy_key') == self.owner.job.strategy_key
                   and r.get('status') in ('成功', '仅供诊断') and r.get('path')]
        previous = self.runs.currentData()
        self.runs.blockSignals(True); self.runs.clear()
        for record in reversed(records):
            context = record.get('context', {})
            self.runs.addItem(f"{record.get('time', '')} | {record.get('status')} | {context.get('start_date', '')}～{context.get('end_date', '')} | {context.get('execution_period', '')}", record)
        if previous in records: self.runs.setCurrentIndex(list(reversed(records)).index(previous))
        self.runs.blockSignals(False)
        self.source.setText(f'{self.owner.job.strategy_key} | {ident} | 历史回测参数快照；成交金额不含费用')
        self.source.setToolTip(json.dumps(config, ensure_ascii=False, indent=2))
        self.load()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def load(self, *_):
        self.fills = pd.DataFrame()
        record = self.runs.currentData()
        self.error = ''
        if record:
            try:
                self.fills, _, _ = read_ledgers(record['path'], self.owner.job.strategy_key)
                self.runs.setToolTip(record['path'])
            except (ValueError, KeyError, OSError, ImportError) as exc:
                self.error = f'不能读取成交报告：{exc}'
        self.date.blockSignals(True); self.date.clear(); self.date.addItem('全部日期')
        if not self.fills.empty:
            time_column = 'fill_datetime' if 'fill_datetime' in self.fills else 'datetime'
            self.fills = self.fills.sort_values(time_column, kind='stable').copy()
            self.fills['trade_date'] = self.fills[time_column].astype(str).str[:10]
            self.fills['trade_time'] = self.fills[time_column].astype(str).str[11:19]
            self.date.addItems(sorted(self.fills.trade_date.unique()))
        self.date.blockSignals(False)
        self.render()

    def render(self, *_):
        frame = self.fills
        if not frame.empty:
            frame = frame[frame.vt_symbol.astype(str).str.contains(self.symbol.text().strip(), regex=False, case=False)]
            if self.date.currentIndex() > 0: frame = frame[frame.trade_date == self.date.currentText()]
            if self.direction.currentIndex() > 0: frame = frame[frame.direction == self.direction.currentText()]
        self.summary.setText(self.error or (f'成交 {len(frame)} 笔' if self.runs.count() else '当前策略与参数没有关联的回测报告，请运行回测或选择已有参数。'))
        RunStockLedger.populate(self.table, frame, dict(trade_date='日期', trade_time='成交时间', vt_symbol='标的', direction='交易类型', volume='成交数量', price='成交价', amount='成交额', fee='手续费', reason='成交原因'))
