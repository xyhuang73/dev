"""Read-only per-symbol drilldown on one specific completed run. Never starts a backtest."""
import json
from pathlib import Path

import pandas as pd
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QLabel, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from .report_trade_adapter import normalize_trade_action


def read_ledgers(report, strategy, backend=None):
    path = Path(report)
    if not path.is_file():
        raise FileNotFoundError(f'原报告不存在：{path}')
    folder = path.parent
    universe = []
    if path.name in ('report.xlsx','metrics.json') and (folder/'config.json').is_file():
        meta = json.loads((folder/'config.json').read_text(encoding='utf-8'))
        if meta.get('strategy_key') != strategy:
            raise ValueError('报告策略不匹配')
        if backend and meta.get('backend_key') != backend:
            raise ValueError('报告引擎不匹配')
        universe = meta.get('universe', [])
        fills = pd.read_csv(folder/'trades.csv')
        try:
            audit = pd.read_csv(folder/'diagnostics.csv')
        except (FileNotFoundError, pd.errors.EmptyDataError):
            audit = pd.DataFrame()
    else:
        if backend:
            raise ValueError('缺少回测报告清单，无法验证引擎')
        with pd.ExcelFile(path) as book:
            fills = book.parse('逐笔买卖明细')
            audit = book.parse('入场执行诊断') if '入场执行诊断' in book.sheet_names else pd.DataFrame()
    if not fills.empty and not {'vt_symbol','datetime','price','volume'}.issubset(fills.columns):
        raise ValueError('该报告没有可识别的逐笔成交字段')
    fills = fills.rename(columns={'signal_datetime':'signal_date'} if 'signal_date' not in fills else {})
    if not fills.empty:
        fills['direction'] = fills['side' if 'side' in fills else 'action'].map(normalize_trade_action).map({'BUY':'买入','SELL':'卖出'})
        fills['amount'] = pd.to_numeric(fills.volume) * pd.to_numeric(fills.price)
    traded = sorted(set(fills.get('vt_symbol', [])))
    others = sorted(set(universe).union(audit.get('vt_symbol', [])) - set(traded))
    return fills, audit, traded + others


class RunStockLedger(QWidget):
    def __init__(self, strategy):
        super().__init__()
        self.strategy = strategy
        self.path = None
        self.backend = None
        self.orders = pd.DataFrame()
        self.loaded = False
        self.fills = self.audit = pd.DataFrame()
        layout = QVBoxLayout(self)
        self.notice = QLabel(); self.notice.setWordWrap(True); layout.addWidget(self.notice)
        self.source = QLabel('尚未绑定回测报告。完成策略回测后会自动显示，不需要单股重跑。')
        self.source.setWordWrap(True)
        layout.addWidget(self.source)
        self.symbol = QComboBox(); self.symbol.setEditable(True)
        self.symbol.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.summary = QLabel()
        self.table = QTableWidget(); self.reasons = QTableWidget()
        self.order_table = QTableWidget()
        for table in (self.table, self.reasons, self.order_table):
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.analysis = None
        from quant.strategy.small_cap_event import FIXED_ANALYSIS_BACKENDS
        if strategy in FIXED_ANALYSIS_BACKENDS:
            self.backend = FIXED_ANALYSIS_BACKENDS[strategy]
            from .ptrade_stock_pane import StockPane
            self.analysis = StockPane(self)
            layout.addWidget(self.analysis, 1)
        else:
            layout.addWidget(self.symbol)
            layout.addWidget(self.summary)
            for title, table in [('本次回测的实际成交（金额不含费用）', self.table), ('执行诊断（含未入选及拒单，如报告有记录）', self.reasons)]:
                layout.addWidget(QLabel(title)); layout.addWidget(table)
        self.symbol.currentTextChanged.connect(self.render)

    def bind(self, path, preferred=''):
        self.path = Path(path) if path else None
        self.preferred = preferred
        if self.analysis is not None:
            self.analysis.reset()
        self.loaded = False
        if not self.path:
            self.fills = self.audit = self.orders = pd.DataFrame()
            self.symbol.clear()
            self.source.setText('本次回测尚无有效成交报告。')
            self.render()
        elif self.isVisible(): self.load()

    def showEvent(self, event):
        super().showEvent(event)
        self.load()

    def load(self):
        if self.loaded or not self.path: return
        self.loaded = True
        self.fills = self.audit = self.orders = pd.DataFrame()
        self.symbol.blockSignals(True); self.symbol.clear()
        try:
            fills, audit, symbols = read_ledgers(self.path, self.strategy, self.backend)
            if self.backend == 'ptrade':
                orders_path = self.path.with_name('orders.csv')
                if orders_path.is_file():
                    self.orders = pd.read_csv(orders_path)
                    symbols += sorted(set(self.orders['vt_symbol'].dropna()) - set(symbols))
            self.fills, self.audit = fills, audit
            if self.analysis is not None:
                self.analysis.load(self.path, symbols)
            else:
                self.symbol.addItems(symbols)
            if self.preferred and self.symbol.findText(self.preferred) >= 0:
                self.symbol.setCurrentText(self.preferred)
            self.source.setText(f'{self.strategy} ｜ 原回测成交，只读，不随参数编辑改变 ｜ {self.path}')
            if self.analysis is not None:
                self.source.setText(self.analysis.description())
                self.source.setToolTip(str(self.path))
        except (ValueError, KeyError, OSError, ImportError) as exc:
            self.source.setText(f'不能读取原回测成交：{exc}')
        finally:
            self.symbol.blockSignals(False)
            self.render()

    @staticmethod
    def populate(table, frame, fields):
        table.setColumnCount(len(fields)); table.setHorizontalHeaderLabels(list(fields.values()))
        table.setRowCount(len(frame))
        for i, row in enumerate(frame.reindex(columns=list(fields)).itertuples(index=False,name=None)):
            for j, value in enumerate(row):
                text = '—' if pd.isna(value) else f'{value:,.4f}'.rstrip('0').rstrip('.') if isinstance(value,float) else str(value)
                table.setItem(i,j,QTableWidgetItem(text))
        table.resizeColumnsToContents()

    def render(self, *_):
        symbol = self.symbol.currentText()
        fills = self.fills[self.fills.vt_symbol == symbol] if 'vt_symbol' in self.fills else pd.DataFrame()
        audit = self.audit[self.audit.vt_symbol == symbol] if 'vt_symbol' in self.audit else pd.DataFrame()
        self.summary.setText(f'{symbol} ｜ 成交 {len(fills)} 笔' if len(fills) else '该股票在此报告中没有成交记录。')
        self.populate(self.table, fills, {('fill_datetime' if 'fill_datetime' in fills else 'datetime'):'成交时间', **dict(signal_date='信号日期',direction='方向',price='成交价',volume='成交股数',amount='成交金额',fee='费用',reason='成交原因')})
        has_orders = 'vt_symbol' in self.orders
        if has_orders:
            orders = self.orders[self.orders.vt_symbol == symbol]
            if self.backend == 'joinquant':
                self.populate(self.order_table, orders, dict(datetime='委托时间', order_id='委托号',
                              direction='方向', amount='委托股数', filled='成交股数', status='状态', reason='原因'))
            else:
                self.populate(self.order_table, orders, dict(datetime='委托时间', order_id='委托号',
                          target='目标数量', target_value='目标市值', status='状态', reason='原因'))
        else:
            self.order_table.setRowCount(0)
        if self.analysis is not None:
            self.analysis.draw(symbol, fills)
            return
        self.populate(self.reasons, audit, dict(datetime='日期',side='方向',reason='结果 / 原因',signal_date='信号日期',signal_rank='候选排名',signal_total_mv='信号日总市值（万元）'))
