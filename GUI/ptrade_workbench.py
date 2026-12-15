"""Standalone PTrade backtest surface; independent of the analysis dialog."""
import csv
import json
import math
import tokenize
from pathlib import Path

from PySide6.QtCharts import QChart, QChartView, QDateTimeAxis, QLineSeries
from PySide6.QtCore import QDate, QLocale, QSettings, QSignalBlocker, QThread, Qt, Signal
from PySide6.QtWidgets import (QApplication, QCalendarWidget, QDialog, QDoubleSpinBox, QFileDialog,
                               QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QSizePolicy, QSplitter, QTabWidget, QTableWidget,
                               QTableWidgetItem, QToolButton, QVBoxLayout, QWidget, QWidgetAction)

from quant.strategy.small_cap_event import ES10_PTR_KEY, ES11_PTR_KEY

from BackTest.ptrade_history import REPORTS_ROOT, platform_runs
from BackTest.models import BacktestJobConfig, BacktestResult
from BackTest.ptrade_runner import period_for, script_path, unavailable
from BackTest.runner import run_backtest


class CalendarDateButton(QToolButton):
    """A date field that opens a calendar from the entire button."""
    dateChanged = Signal(QDate)

    def __init__(self, date):
        super().__init__()
        self._date = QDate()
        popup = QMenu(self)
        action = QWidgetAction(popup)
        self.calendar = QCalendarWidget()
        self.calendar.setLocale(QLocale('zh_CN'))
        self.calendar.setDateRange(QDate(1752, 9, 14), QDate(9999, 12, 31))
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.NoVerticalHeader)
        self.calendar.clicked.connect(self._choose_date)
        self.calendar.activated.connect(self._choose_date)
        action.setDefaultWidget(self.calendar)
        popup.addAction(action)
        popup.aboutToShow.connect(self._reset_calendar_page)
        self.setMenu(popup)
        self.setPopupMode(QToolButton.InstantPopup)
        self.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
        self.setDate(date)

    def date(self):
        return self._date

    def setDate(self, date):
        if date.isValid() and self.calendar.minimumDate() <= date <= self.calendar.maximumDate() and date != self._date:
            self._date = date
            self.setText(date.toString(Qt.ISODate))
            self.dateChanged.emit(date)

    def _reset_calendar_page(self):
        self.calendar.setSelectedDate(self._date)
        self.calendar.showSelectedDate()

    def _choose_date(self, date):
        self.setDate(date)
        self.menu().close()


class BacktestWorker(QThread):
    progress = Signal(str)
    replay_progress = Signal(int, str)
    result = Signal(object)

    def __init__(self, job, parent):
        super().__init__(parent)
        self.job = job

    def run(self):
        self.job.cancel_check = self.isInterruptionRequested
        self.job.replay_progress = self.replay_progress.emit
        try:
            result = run_backtest(self.job, progress=self.progress.emit)
        except Exception as exc:
            result = BacktestResult(False, str(exc))
        self.result.emit(result)


class PTradeWorkbench(QDialog):
    def __init__(self, parent=None, *, settings=None, reports_root=REPORTS_ROOT):
        super().__init__(parent)
        self.setWindowTitle('PTrade 回测 · 本地工作台')
        self.setWindowFlag(Qt.WindowMinMaxButtonsHint)
        self.resize(1220, 730)
        self.worker = None
        self._settings = settings if settings is not None else QSettings('TigerTrade', 'PTradeWorkbench')
        self._current_item = None
        self._reports_root = reports_root
        self._history_key = None
        self._history_runs = []
        self.run_file = None
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('PTrade 本地回放 · LocalData-T · 未与券商客户端校准'))
        split = QSplitter()
        layout.addWidget(split, 1)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.addWidget(QLabel('策略'))
        self.strategies = QListWidget()
        self.strategies.setTextElideMode(Qt.ElideMiddle)
        self.load_button = QPushButton('载入文件…')
        self.load_button.clicked.connect(self.choose_files)
        left_layout.addWidget(self.load_button)
        self.strategies.setContextMenuPolicy(Qt.CustomContextMenu)
        self.strategies.customContextMenuRequested.connect(self.show_strategy_menu)
        self._hidden_builtin_files = {Path(name) for name in
                                      self._settings.value('hidden_builtin_files', [], type=list)
                                      if isinstance(name, str)}
        self._builtin_files = {}
        for key in (ES10_PTR_KEY, 'S000004', ES11_PTR_KEY):
            if not unavailable(key, 'platform'):
                path = script_path(key, 'platform').absolute()
                self._builtin_files[path] = key
                if path not in self._hidden_builtin_files:
                    self._add_file(path, strategy_key=key)
        left_layout.addWidget(self.strategies)
        split.addWidget(left)

        center = QWidget()
        center_layout = QVBoxLayout(center)
        toolbar = QHBoxLayout()
        center_layout.addLayout(toolbar)
        self.start = CalendarDateButton(QDate(2021, 2, 8))
        self.end = CalendarDateButton(QDate(2021, 2, 19))
        self.cash = QDoubleSpinBox()
        self.cash.setRange(1, 1e11)
        self.cash.setValue(10000)
        self.period = QLabel()
        self.period.setToolTip('由当前策略决定，无需单独设置。')
        self._bind_backtest_preferences()
        for label, control in (('开始', self.start), ('结束', self.end), ('资金', self.cash), ('周期', self.period)):
            toolbar.addWidget(QLabel(label))
            toolbar.addWidget(control)

        actions = QHBoxLayout()
        center_layout.addLayout(actions)
        self.copy = QPushButton('复制源码')
        self.copy.clicked.connect(lambda: QApplication.clipboard().setText(self.source.toPlainText()))
        self.run_button = QPushButton('运行回测')
        self.run_button.clicked.connect(self.start_run)
        self.stop_button = QPushButton('停止')
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_run)
        actions.addWidget(self.copy)
        actions.addStretch()
        actions.addWidget(self.run_button)
        actions.addWidget(self.stop_button)

        self.current_file = QLabel()
        self.current_file.setTextFormat(Qt.PlainText)
        self.current_file.setStyleSheet('font-weight: bold;')
        self.current_file.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        center_layout.addWidget(self.current_file)
        self.file_status = QLabel()
        self.file_status.setTextFormat(Qt.PlainText)
        self.file_status.setWordWrap(True)
        center_layout.addWidget(self.file_status)

        editors = QSplitter(Qt.Vertical)
        center_layout.addWidget(editors, 1)
        self.source = QPlainTextEdit(readOnly=True)
        self.source.setLineWrapMode(QPlainTextEdit.NoWrap)
        editors.addWidget(self.source)
        self.output = QTabWidget()
        self.log = QPlainTextEdit(readOnly=True)
        self.errors = QPlainTextEdit(readOnly=True)
        self.output.addTab(self.log, '输出')
        self.output.addTab(self.errors, '错误')
        editors.addWidget(self.output)
        editors.setSizes([440, 160])
        split.addWidget(center)

        results = QWidget()
        results_layout = QVBoxLayout(results)
        results_layout.addWidget(QLabel('回测概述'))
        self.summary = QLabel('尚未运行')
        self.summary.setWordWrap(True)
        self.summary.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        progress_row = QHBoxLayout()
        progress_row.addWidget(self.summary, 1)
        self.replay_bar = QProgressBar()
        self.replay_bar.setFixedWidth(240)
        self.replay_bar.setRange(0, 100)
        self.replay_bar.setValue(0)
        self.replay_bar.setToolTip('尚未运行')
        progress_row.addWidget(self.replay_bar, alignment=Qt.AlignVCenter)
        results_layout.addLayout(progress_row)
        self.replay_stage = QLabel()
        self.replay_stage.setTextFormat(Qt.PlainText)
        self.replay_stage.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.replay_stage.hide()
        results_layout.addWidget(self.replay_stage)
        self.result_file = QLabel()
        self.result_file.setTextFormat(Qt.PlainText)
        self.result_file.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.result_file.hide()
        results_layout.addWidget(self.result_file)
        history_row = QHBoxLayout()
        history_row.addWidget(QLabel('历史回测'))
        self.history_button = QToolButton()
        self.history_button.setPopupMode(QToolButton.InstantPopup)
        self.history_button.setToolTip('勾选当前策略的历史回测，按交易日期叠加净值。明细显示最新一条已勾选记录。')
        self.history_menu = QMenu(self.history_button)
        self.history_list = QListWidget()
        self.history_list.setAccessibleName('可勾选的历史回测结果')
        self.history_list.setMinimumSize(480, 155)
        self.history_list.setTextElideMode(Qt.ElideNone)
        action = QWidgetAction(self.history_menu)
        action.setDefaultWidget(self.history_list)
        self.history_menu.addAction(action)
        self.history_button.setMenu(self.history_menu)
        self.history_list.itemChanged.connect(self._history_selection_changed)
        history_row.addWidget(self.history_button)
        history_row.addStretch()
        results_layout.addLayout(history_row)
        self.chart = QChartView(QChart())
        results_layout.addWidget(self.chart, 2)
        ledgers = QTabWidget()
        self.tables = {}
        for name, title in (('trades', '成交'), ('orders', '委托'), ('positions', '持仓')):
            table = QTableWidget()
            table.setEditTriggers(QTableWidget.NoEditTriggers)
            self.tables[name] = table
            ledgers.addTab(table, title)
        results_layout.addWidget(ledgers, 3)
        split.addWidget(results)
        split.setSizes([155, 650, 415])
        split.setStretchFactor(1, 3)
        split.setStretchFactor(2, 2)
        for name in self._settings.value('loaded_files', [], type=list):
            if isinstance(name, str) and Path(name).is_absolute() and Path(name).suffix.lower() == '.py':
                self._add_file(Path(name))
        last_file = self._settings.value('current_file', '', type=str)
        item = self._find_file(Path(last_file)) if last_file else None
        self.strategies.currentItemChanged.connect(self.select_strategy)
        if item is not None:
            self.strategies.setCurrentItem(item)
        elif self.strategies.count():
            self.strategies.setCurrentRow(0)
        else:
            self.select_strategy(None)

    def _bind_backtest_preferences(self):
        def save(key, value):
            self._settings.setValue(f'backtest/{key}', value)
            self._settings.sync()

        for key, editor in (('start', self.start), ('end', self.end)):
            stored = self._settings.value(f'backtest/{key}', '', type=str)
            date = QDate.fromString(stored, Qt.ISODate)
            editor.setDate(date)
            editor.dateChanged.connect(lambda value, key=key: save(key, value.toString(Qt.ISODate)))
            editor.setToolTip('点击日期打开日历；选择后自动保存。')

        try:
            cash = float(self._settings.value('backtest/cash', self.cash.value()))
        except (TypeError, ValueError, OverflowError):
            cash = self.cash.value()
        if self.cash.minimum() <= cash <= self.cash.maximum():
            self.cash.setValue(cash)
        self.cash.valueChanged.connect(lambda value: save('cash', value))
        self.cash.setToolTip('修改后自动保存，下次打开恢复。')

    def _find_file(self, path):
        for row in range(self.strategies.count()):
            item = self.strategies.item(row)
            if Path(item.data(Qt.UserRole)) == path:
                return item
        return None

    def _add_file(self, path, *, strategy_key=None):
        existing = self._find_file(path)
        if existing is not None:
            return existing
        item = QListWidgetItem(path.name)
        item.setData(Qt.UserRole, str(path))
        item.setData(Qt.UserRole + 1, strategy_key)
        item.setToolTip(str(path) + (f'\n内置策略：{strategy_key}' if strategy_key else ''))
        self.strategies.addItem(item)
        return item

    def choose_files(self):
        if self.worker is not None:
            return
        current = self.strategies.currentItem()
        default_dir = (Path(current.data(Qt.UserRole)).parent if current is not None
                       else Path(__file__).resolve().parents[1] / 'PTradeStrategy')
        names, _ = QFileDialog.getOpenFileNames(self, '载入 PTrade 策略文件', str(default_dir),
                                                'Python 策略 (*.py)', options=QFileDialog.DontResolveSymlinks)
        selected = None
        for name in names:
            if Path(name).suffix.lower() != '.py':
                continue
            path = Path(name).absolute()
            self._hidden_builtin_files.discard(path)
            selected = self._add_file(path, strategy_key=self._builtin_files.get(path))
        if selected is None:
            return
        self._save_strategy_list()
        if selected == current:
            self.select_strategy(selected)
        else:
            self.strategies.setCurrentItem(selected)

    def _save_strategy_list(self):
        items = [self.strategies.item(row) for row in range(self.strategies.count())]
        self._settings.setValue('loaded_files', [item.data(Qt.UserRole) for item in items
                                                if not item.data(Qt.UserRole + 1)])
        self._settings.setValue('hidden_builtin_files', sorted(map(str, self._hidden_builtin_files)))
        self._settings.sync()

    def show_strategy_menu(self, position):
        item = self.strategies.itemAt(position)
        if item is None or self.worker is not None:
            return
        self.strategies.setCurrentItem(item)
        menu = QMenu(self.strategies)
        remove = menu.addAction('从列表中删除')
        delete = menu.addAction('彻底删除文件…')
        action = menu.exec(self.strategies.viewport().mapToGlobal(position))
        menu.deleteLater()
        if action is remove or action is delete:
            self.remove_strategy(item, delete_file=action is delete)

    def remove_strategy(self, item, *, delete_file=False):
        row = self.strategies.row(item)
        if self.worker is not None or row < 0:
            return
        path = Path(item.data(Qt.UserRole))
        if delete_file:
            if not path.is_absolute() or path.suffix.lower() != '.py':
                return
            dialog = QMessageBox(QMessageBox.Warning, '彻底删除策略文件', '',
                                 QMessageBox.Yes | QMessageBox.Cancel, self)
            dialog.setTextFormat(Qt.PlainText)
            dialog.setText(f'将直接删除以下文件，不经过回收站，无法通过工作台恢复：\n\n{path}')
            dialog.setDefaultButton(QMessageBox.Cancel)
            dialog.setEscapeButton(QMessageBox.Cancel)
            if dialog.exec() != QMessageBox.Yes or self.worker is not None:
                return
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                self.errors.setPlainText(f'无法删除策略文件：{path}\n{exc}')
                self.output.setCurrentWidget(self.errors)
                return
        if path in self._builtin_files:
            self._hidden_builtin_files.add(path)
        current = self.strategies.currentItem()
        with QSignalBlocker(self.strategies):
            self.strategies.takeItem(row)
            if item is current:
                self.strategies.setCurrentRow(min(row, self.strategies.count() - 1))
        self.select_strategy(self.strategies.currentItem())
        self._save_strategy_list()

    def select_strategy(self, item):
        if self._current_item is not None:
            previous = self._current_item
            previous.setText(Path(previous.data(Qt.UserRole)).name)
            font = previous.font()
            font.setBold(False)
            previous.setFont(font)
        self._current_item = item
        self.run_file = None
        self.source.clear()
        self.period.clear()
        self.file_status.hide()
        self.run_button.setEnabled(False)
        self.copy.setEnabled(False)
        if item is None:
            self._settings.remove('current_file')
            self.current_file.setText('当前文件：未选择')
            self.current_file.setToolTip('')
            self._refresh_history(None, None)
            return
        path = Path(item.data(Qt.UserRole))
        key = item.data(Qt.UserRole + 1)
        self._refresh_history(path, key)
        item.setText(f'当前 · {path.name}')
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        self.current_file.setText(f'当前文件：{path.name}' + ('（PTrade 平台版）' if key else ''))
        self.current_file.setToolTip(item.toolTip())
        self._settings.setValue('current_file', str(path))
        self._settings.sync()
        try:
            with tokenize.open(path) as stream:
                self.source.setPlainText(stream.read())
        except (OSError, SyntaxError, UnicodeError) as exc:
            self.file_status.setText(f'无法读取当前文件：{exc}')
            self.file_status.show()
            return
        is_analysis_source = path == script_path(ES10_PTR_KEY).resolve()
        self.copy.setEnabled(not is_analysis_source)
        if is_analysis_source:
            self.file_status.setText('这是内部策略分析版，不可复制到券商客户端；请选择 ES10_white_ptr.py。')
            self.file_status.show()
            return
        if not key:
            self.period.setText('—')
            self.file_status.setText('此文件未注册到本地 PTrade 回测引擎，仅可预览和复制。')
            self.file_status.show()
            return
        self.period.setText('分钟' if period_for(key) == '1m' else '日线')
        self.run_file = path
        self.run_button.setEnabled(self.worker is None)

    def _refresh_history(self, path, key, *, new_id=None):
        history_key = f'history/{key}/checked' if key else None
        previously_checked = self._checked_history_ids() if history_key == self._history_key else []
        self._history_key = history_key
        self._history_runs = platform_runs(self._reports_root, path, key) if path and key else []
        with QSignalBlocker(self.history_list):
            self.history_list.clear()
            saved = self._settings.contains(self._history_key) if self._history_key else False
            selected = set(self._settings.value(self._history_key, [], type=list)) if saved else set()
            if new_id:
                selected.update(previously_checked)
                selected.add(new_id)
            elif not saved and self._history_runs:
                selected.add(self._history_runs[0].run_id)
            for run in self._history_runs:
                item = QListWidgetItem(run.label)
                item.setData(Qt.UserRole, run.run_id)
                item.setToolTip(run.tooltip)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked if run.run_id in selected else Qt.Unchecked)
                self.history_list.addItem(item)
        visible = self._render_history()
        if new_id and visible and self._history_key:
            self._remember_history()
        return visible

    def _checked_history_ids(self):
        return [item.data(Qt.UserRole) for index in range(self.history_list.count())
                if (item := self.history_list.item(index)).checkState() == Qt.Checked]

    def _remember_history(self):
        self._settings.setValue(self._history_key, self._checked_history_ids())
        self._settings.sync()

    def _history_selection_changed(self, item):
        if self._history_key:
            self._remember_history()
        self._render_history()

    def _render_history(self):
        checked = set(self._checked_history_ids())
        selected = [run for run in self._history_runs if run.run_id in checked]
        self.history_button.setEnabled(bool(self._history_runs) and not self.stop_button.isEnabled())
        self.history_button.setText(f'已勾选 {len(selected)} / {len(self._history_runs)} 项'
                                    if self._history_runs else '暂无历史回测')
        curves, readable, errors = [], [], []
        for run in selected:
            try:
                points = self._equity_points(run.equity_path)
                if not points:
                    raise ValueError('净值数据为空')
                curves.append((run.number, points))
                readable.append(run)
            except (OSError, ValueError, KeyError, TypeError, csv.Error) as exc:
                errors.append(f'{run.number}：{exc}')
        self._draw_equity(curves)
        if readable:
            primary = readable[0]
            try:
                self._show_report_details(primary.folder / 'metrics.json', number=primary.number)
            except (OSError, ValueError, KeyError, TypeError, csv.Error) as exc:
                errors.append(f'{primary.number} 明细：{exc}')
        else:
            self.summary.setText('请勾选历史回测' if self._history_runs else '尚未运行')
            self.result_file.hide()
            for table in self.tables.values():
                table.setRowCount(0)
        if errors:
            self.errors.appendPlainText('读取历史回测失败：\n' + '\n'.join(errors))
            self.output.setCurrentWidget(self.errors)
        return bool(readable)

    def start_run(self):
        item = self.strategies.currentItem()
        if self.worker is not None or item is None or self.run_file is None:
            return
        key = item.data(Qt.UserRole + 1)
        if not key or Path(item.data(Qt.UserRole)) != self.run_file:
            return
        if self.start.date() > self.end.date():
            self.errors.setPlainText('开始日期不能晚于结束日期。')
            self.output.setCurrentWidget(self.errors)
            return
        job = BacktestJobConfig(self.cash.value(), self.start.date().toString(Qt.ISODate),
            self.end.date().toString(Qt.ISODate), 'F000001', key, 'event' if key.startswith('ES') else 'vector',
            backend_key='ptrade', market_data_source='localdata_t', execution_period=period_for(key),
            ptrade_source_variant='platform')
        self.log.clear()
        self.errors.clear()
        self.output.setCurrentWidget(self.log)
        self.summary.setText('运行中')
        self.replay_bar.setRange(0, 0)
        self.set_replay_stage('正在准备回测数据')
        self.result_file.setText(f'回测文件：{self.run_file.name}')
        self.result_file.setToolTip(str(self.run_file))
        self.result_file.show()
        self.history_button.setEnabled(False)
        for table in self.tables.values():
            table.setRowCount(0)
        self.worker = BacktestWorker(job, self)
        self.worker.progress.connect(self.log.appendPlainText)
        self.worker.replay_progress.connect(self.show_replay_progress)
        self.worker.result.connect(self.show_result)
        self.worker.finished.connect(self.finish_run)
        for control in (self.strategies, self.load_button, self.start, self.end, self.cash, self.run_button):
            control.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.worker.start()

    def set_replay_stage(self, label):
        self.replay_stage.setText(label)
        self.replay_stage.setToolTip(label)
        self.replay_stage.show()
        self.replay_bar.setToolTip(label)

    def show_replay_progress(self, value, label):
        if not self.stop_button.isEnabled():
            return
        if self.replay_bar.maximum() == 0:
            # The worker emits 0 while it loads data and processes the first day.
            # Keep the active indicator until a positive percentage is available.
            if value > 0:
                self.replay_bar.setRange(0, 100)
        if self.replay_bar.maximum() and value >= self.replay_bar.value():
            self.replay_bar.setValue(min(99, value))
        elif self.replay_bar.maximum():
            return  # Ignore stale progress and its stage text together.
        self.set_replay_stage(label)

    def stop_run(self):
        if self.worker is not None:
            self.worker.requestInterruption()
            self.stop_button.setEnabled(False)
            self.summary.setText('正在停止')
            self.set_replay_stage('正在停止，请稍候…')

    def finish_run(self):
        self.worker.deleteLater()
        self.worker = None
        for control in (self.strategies, self.load_button, self.start, self.end, self.cash):
            control.setEnabled(True)
        self.run_button.setEnabled(self.run_file is not None)
        self.stop_button.setEnabled(False)
        self.history_button.setEnabled(bool(self._history_runs))

    def clear_equity_chart(self):
        chart = self.chart.chart()
        chart.removeAllSeries()
        for axis in chart.axes():
            chart.removeAxis(axis)
            axis.deleteLater()

    @staticmethod
    def _equity_points(path):
        points = []
        with path.open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                day = QDate.fromString(row['datetime'], Qt.ISODate)
                nav = float(row['nav'])
                if not day.isValid() or not math.isfinite(nav):
                    raise ValueError(f"无效净值记录：{row['datetime']}")
                points.append((day, nav))
        return sorted(points, key=lambda point: point[0])

    def show_equity_chart(self, path):
        self._draw_equity([('', self._equity_points(path))])

    def _draw_equity(self, curves):
        self.clear_equity_chart()
        chart = self.chart.chart()
        chart.setTitle('策略净值（按交易日）')
        dates = []
        for name, points in curves:
            if not points:
                continue
            series = QLineSeries()
            series.setName(name)
            series.setPointsVisible(len(points) == 1)
            for day, nav in points:
                dates.append(day)
                series.append(day.startOfDay().toMSecsSinceEpoch(), nav)
            chart.addSeries(series)
        chart.legend().setVisible(any(series.name() for series in chart.series()))
        if not dates:
            return
        chart.createDefaultAxes()
        for axis in chart.axes(Qt.Orientation.Horizontal):
            chart.removeAxis(axis)
            axis.deleteLater()
        first, last = min(dates), max(dates)
        if first == last:
            first, last = first.addDays(-1), last.addDays(1)
        date_axis = QDateTimeAxis()
        date_axis.setFormat('yyyy-MM-dd')
        date_axis.setTickCount(min(4, first.daysTo(last) + 1))
        date_axis.setRange(first.startOfDay(), last.startOfDay())
        chart.addAxis(date_axis, Qt.AlignmentFlag.AlignBottom)
        for series in chart.series():
            series.attachAxis(date_axis)

    def _show_report_details(self, report, *, number=None):
        for table in self.tables.values():
            table.setRowCount(0)
        metrics = json.loads(report.read_text(encoding='utf-8-sig'))
        self.summary.setText(f"策略收益 {metrics['total_return']:.2%}    成交 {metrics['trades']} 笔")
        if number:
            item = self.strategies.currentItem()
            source = Path(item.data(Qt.UserRole)).name if item is not None else ''
            self.result_file.setText(f'明细：{number} · {source}')
            self.result_file.setToolTip(str(report.parent))
            self.result_file.show()
        for name, table in self.tables.items():
            with report.with_name(name + '.csv').open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.reader(stream)
                columns = next(reader, [])
                table.setColumnCount(len(columns))
                table.setHorizontalHeaderLabels(columns)
                for index, row in enumerate(reader):
                    if index == 1000:
                        break
                    table.insertRow(index)
                    for col, value in enumerate(row[:len(columns)]):
                        table.setItem(index, col, QTableWidgetItem(value))

    def show_result(self, result):
        last_progress = max(0, self.replay_bar.value()) if self.replay_bar.maximum() else 0
        self.replay_bar.setRange(0, 100)
        self.replay_bar.setValue(100 if result.ok else last_progress)
        self.replay_bar.setToolTip('回测已完成' if result.ok else result.message)
        self.replay_stage.hide()
        self.summary.setText(result.message)
        self.log.appendPlainText(result.message)
        if not result.ok:
            if result.message != '回测已停止':
                self.errors.setPlainText(result.message)
                self.output.setCurrentWidget(self.errors)
            return
        try:
            report = Path(result.excel_path)
            self.log.appendPlainText(str(report))
            item = self.strategies.currentItem()
            if self.run_file and item is not None and report.parent.parent == self._reports_root:
                key = item.data(Qt.UserRole + 1)
                self._refresh_history(self.run_file, key, new_id=report.parent.name)
                if any(run.run_id == report.parent.name for run in self._history_runs):
                    return
            self.show_equity_chart(report.with_name('equity.csv'))
            self._show_report_details(report)
        except (OSError, ValueError, KeyError, TypeError, csv.Error) as exc:
            self.errors.setPlainText(f'读取回测报告失败：{exc}')
            self.output.setCurrentWidget(self.errors)

    def reject(self):
        if self.worker is not None:
            self.stop_run()
            return
        super().reject()


def attach_ptrade(window):
    def show_dialog():
        dialog = window.findChild(PTradeWorkbench, 'ptradeWorkbench')
        if dialog is None:
            dialog = PTradeWorkbench(window)
            dialog.setObjectName('ptradeWorkbench')
        elif dialog.worker is None:
            dialog.select_strategy(dialog.strategies.currentItem())
        if dialog.isMinimized():
            dialog.setWindowState(dialog.windowState() & ~Qt.WindowMinimized)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    window.findChild(QPushButton, 'ptradeButton').clicked.connect(show_dialog)
