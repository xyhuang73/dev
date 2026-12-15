"""Shared ES10 chart and per-session decision ledger."""
from math import ceil, floor, isfinite

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator, FuncFormatter
import pandas as pd
from PySide6.QtCore import QSignalBlocker, QTimer, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QLineEdit, QTabWidget,
                               QPushButton, QVBoxLayout, QWidget)

from quant.report.es8_stock_decision import DecisionReport
from quant.report.ptrade_decisions import PTradeDecisions, directory


class StockPane(QWidget):
    def __init__(self, ledger):
        super().__init__()
        self.ledger = ledger
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.search = QLineEdit(placeholderText='搜索代码、名称、拼音缩写')
        self.search.setClearButtonEnabled(True)
        self.scope = QComboBox()
        self.scope.addItems(['全部股票', '区间未成交', '区间已成交'])
        self.date = QComboBox()
        ledger.symbol.setEditable(False)
        for widget in (self.search, self.scope, ledger.symbol, ledger.summary, QLabel('交易日'), self.date):
            row.addWidget(widget, 1 if widget in (self.search, ledger.symbol) else 0)
        layout.addLayout(row)
        self.canvas = FigureCanvasQTAgg(Figure(figsize=(8, 2.4)))
        self.ax = self.canvas.figure.add_axes([.065, .15, .89, .80])
        self.canvas.setMinimumHeight(155)
        layout.addWidget(self.canvas, 1)
        self.tabs = QTabWidget()
        for table, label in [(ledger.reasons, '未成交原因 / 条件缺额'), (ledger.table, '实际成交'), (ledger.order_table, '委托与拒单')]:
            self.tabs.addTab(table, label)
        controls = QWidget()
        buttons = QHBoxLayout(controls)
        buttons.setContentsMargins(0, 0, 0, 0)
        for label, action in [('放大', lambda: self.zoom(.75)), ('缩小', lambda: self.zoom(1/.75)),
                              ('全部行情', lambda: self.set_view(0, len(self.days)))]:
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(action)
            buttons.addWidget(button)
        self.tabs.setCornerWidget(controls)
        ledger.reasons.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.tabs, 1)
        self.timer = QTimer(self, singleShot=True, interval=180)
        self.timer.timeout.connect(self.filter_symbols)
        self.search.textChanged.connect(lambda: self.timer.start())
        self.search.returnPressed.connect(self.filter_symbols)
        self.scope.currentIndexChanged.connect(self.filter_symbols)
        self.date.currentTextChanged.connect(self.inspect_day)
        self.canvas.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.canvas.mpl_connect('key_press_event', self.step_day)
        self.canvas.mpl_connect('button_press_event', self.pick)
        self.canvas.mpl_connect('scroll_event', self.scroll_chart)
        self.reset()

    def reset(self):
        self.timer.stop()
        self.report = None
        self.symbols = []
        self.days = []
        self.cursor = None
        with QSignalBlocker(self.search), QSignalBlocker(self.scope), QSignalBlocker(self.date):
            self.search.clear(); self.scope.setCurrentIndex(0); self.date.clear()
        self.ledger.reasons.setRowCount(0)
        self.ax.clear()
        self.canvas.draw_idle()

    def load(self, path, symbols):
        if self.ledger.backend == 'joinquant':
            report = DecisionReport(path, allow_missing_ledger=True)
            if not report.fills:
                for fill in self.ledger.fills.itertuples():
                    time = str(getattr(fill, 'fill_datetime', fill.datetime))
                    qty = abs(float(fill.volume)) * (1 if fill.direction == '买入' else -1)
                    report.fills[time[:10], fill.vt_symbol].append(dict(
                        time=time, amount=qty, price=fill.price, order_id=None))
            try:
                report.names = directory(report.meta['start'], report.meta['end'])
            except (OSError, ValueError, KeyError):
                report.names = {}
            pool = set(report.symbols)
            if not report.traced or not pool:
                pool.update(report.names)
            orders = [dict(row, vt_symbol=symbol, datetime=row['add_time'],
                           direction='买入' if row['is_buy'].lower() == 'true' and float(row['amount']) >= 0 else '卖出')
                      for (_, symbol), rows in report.orders.items() for row in rows]
            self.ledger.orders = pd.DataFrame(orders)
            if not orders and not self.ledger.audit.empty:
                self.ledger.orders = self.ledger.audit.copy()
                if 'side' in self.ledger.orders:
                    self.ledger.orders['direction'] = self.ledger.orders.side.map({'BUY': '买入', 'SELL': '卖出'})
        else:
            report = PTradeDecisions(path)
            pool = set(report.names)
        self.report = report
        self.symbols = symbols + sorted(pool - set(symbols))
        self.traded = set(self.ledger.fills.get('vt_symbol', []))
        self.ledger.symbol.addItems(self.symbols)
        with QSignalBlocker(self.date):
            self.date.addItems(report.days)
            if report.selections:
                self.date.setCurrentText(report.selections[0])
        self.tabs.setCurrentIndex(0)

    def description(self):
        note = (f'选股日 {len(self.report.selections)} 天' if self.report.traced else
                '旧报告：按本地名录补充股票，未记录的筛选原因需重新运行回测' if self.report.names else
                '旧报告缺少本地名录和筛选记录，仅显示报告内标的')
        return f'本次报告 {len(self.symbols):,} 只 ｜ 成交 {len(self.traded)} 只 ｜ {note}'

    def filter_symbols(self, *_):
        self.timer.stop()
        if not self.report:
            return
        query = self.search.text().strip().upper()
        scope = self.scope.currentIndex()
        combo = self.ledger.symbol
        previous = combo.currentText()
        matches = [s for s in self.symbols if (not scope or (s in self.traded) == (scope == 2))
                   and query in f'{s} {self.report.names.get(s, "")}'.upper()]
        with QSignalBlocker(combo):
            combo.clear(); combo.addItems(matches)
            if previous in matches:
                combo.setCurrentText(previous)
        self.ledger.render()

    def draw(self, symbol, fills):
        ax = self.ax
        ax.clear()
        self.cursor = None
        self.days = []
        self.ledger.reasons.setRowCount(0)
        if not self.report or not symbol:
            self.ledger.summary.setText('无匹配股票' if self.report else '')
            self.canvas.draw_idle()
            return
        name = self.report.names.get(symbol, '').split(' ')[0]
        self.ledger.summary.setText(f'{name} ｜ 成交 {len(fills)} 笔 ｜ 匹配 {self.ledger.symbol.count()} 只')
        meta = self.report.meta
        try:
            from .backtest_dialog import _load_local_symbol_bars
            bars = _load_local_symbol_bars(symbol, meta['start'].replace('-', ''), meta['end'].replace('-', ''),
                                           meta.get('market_data_source') or 'localdata_t')
            if bars.empty:
                raise ValueError('区间无本地日线')
            self.days = bars.datetime.dt.strftime('%Y-%m-%d').tolist()
            x = range(len(bars))
            colors = ['#df3946' if c >= o else '#14936b' for o, c in zip(bars.open, bars.close)]
            ax.vlines(x, bars.low, bars.high, colors, linewidth=.8)
            self.bodies = ax.vlines(x, bars.open, bars.close, colors)
            self.lows = bars.low.tolist()
            self.highs = bars.high.tolist()
            flat = [i for i, (o,c) in enumerate(zip(bars.open, bars.close)) if o == c]
            if flat:
                ax.scatter(flat, bars.close.iloc[flat], marker='_', color='#df3946', s=12)
            positions = {d:i for i,d in enumerate(self.days)}
            for day in self.report.selections:
                if day in positions:
                    ax.axvline(positions[day], color='#94a3b8', ls='--', lw=.7, alpha=.55)
            for fill in fills.itertuples():
                pos = positions.get(str(fill.datetime)[:10])
                if pos is not None:
                    if isfinite(fill.price):
                        self.lows[pos] = min(self.lows[pos], fill.price)
                        self.highs[pos] = max(self.highs[pos], fill.price)
                    buy = fill.direction == '买入'
                    ax.scatter(pos, fill.price, marker='^' if buy else 'v', color='#2563eb' if buy else '#ed7610', zorder=4)
            self.set_view(0, len(bars))
            ax.xaxis.set_major_locator(MaxNLocator(7, integer=True))
            ax.xaxis.set_major_formatter(FuncFormatter(lambda n, _: self.days[int(n)] if 0 <= n < len(self.days) else ''))
            ax.tick_params(labelsize=8)
            ax.grid(axis='y', alpha=.2)
        except (ValueError, OSError, KeyError, RuntimeError) as exc:
            self.days = []
            ax.text(.5, .5, f'日线不可用：{exc}', ha='center', transform=ax.transAxes, wrap=True, fontfamily='Microsoft YaHei')
        self.inspect_day()

    def set_view(self, start, count):
        if not self.days:
            return
        start = max(0, min(round(start), len(self.days) - count))
        stop = start + count
        self.start, self.count = start, count
        self.ax.set_xlim(start - .8, stop - .2)
        low, high = min(self.lows[start:stop]), max(self.highs[start:stop])
        if isfinite(low) and isfinite(high):
            pad = max((high - low) * .08, abs(high) * .001, .01)
            self.ax.set_ylim(low - pad, high + pad)
        self.bodies.set_linewidth(max(1, min(14, 420/count)))
        self.canvas.draw_idle()

    def zoom(self, factor, anchor=None):
        if not self.days:
            return
        target = floor(self.count * factor) if factor < 1 else ceil(self.count * factor)
        target = min(len(self.days), max(5, target))
        left, right = self.ax.get_xlim()
        if anchor is None:
            anchor = (left + right) / 2
            if self.date.currentText() in self.days:
                selected = self.days.index(self.date.currentText())
                if left <= selected <= right:
                    anchor = selected
        fraction = (anchor - left) / (right - left)
        self.set_view(self.start + fraction * (self.count - target), target)

    def scroll_chart(self, event):
        if event.inaxes is self.ax and event.xdata is not None and event.step:
            self.zoom(.8 if event.step > 0 else 1.25, event.xdata)

    def step_day(self, event):
        if event.key not in ('left', 'right') or not self.days:
            return
        # A suspended stock may have no candle on a report trading day.
        step = 1 if event.key == 'right' else -1
        index = self.date.currentIndex() + step
        while 0 <= index < self.date.count():
            if self.date.itemText(index) in self.days:
                self.tabs.setCurrentIndex(0)
                self.date.setCurrentIndex(index)
                return
            index += step

    def pick(self, event):
        if event.inaxes is self.ax and event.xdata is not None and event.button == 1:
            self.canvas.setFocus(Qt.FocusReason.MouseFocusReason)
            i = round(event.xdata)
            if 0 <= i < len(self.days):
                self.tabs.setCurrentIndex(0)
                self.date.setCurrentText(self.days[i])

    def inspect_day(self, *_):
        day, symbol = self.date.currentText(), self.ledger.symbol.currentText()
        if self.cursor is not None:
            self.cursor.remove(); self.cursor = None
        if day in self.days:
            index = self.days.index(day)
            if not self.start <= index < self.start + self.count:
                self.set_view(index - self.count // 2, self.count)
            self.cursor = self.ax.axvline(index, color='#2563eb', lw=1.3)
        self.canvas.draw_idle()
        if not day or not symbol or not self.report:
            return
        rows, failures = [], []
        try:
            self.report.explain(symbol, day, rows, failures=failures)
        except (ValueError, OSError, KeyError, EOFError) as exc:
            failures = []
            rows = [[day, '追踪读取失败', '', '', '', str(exc)]]
        # Keep the conclusion and blockers visible even in a short docked pane.
        blocked = set(failures)
        rows = rows[:1] + [rows[i] for i in failures] + [row for i, row in enumerate(rows) if i and i not in blocked]
        fields = ['时间', '检查条件', '要求', '实际值', '缺额 / 偏差', '结果 / 原因']
        table = self.ledger.reasons
        self.ledger.populate(table, pd.DataFrame(rows, columns=fields), dict(zip(fields, fields)))
        for i in range(1, len(failures)+1):
            for j in range(len(fields)):
                table.item(i,j).setBackground(QColor('#fff0d9'))
        table.scrollToTop()
