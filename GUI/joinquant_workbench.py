"""Independent JoinQuant-compatible workbench; simulation runs outside the Qt process."""

import csv
import json
import re
import sys
import tokenize
from BackTest.jq_run_service import new_run, worker_command, record_status
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from pathlib import Path

from PySide6.QtCore import QDate, QProcess, QSettings, QUrl
from PySide6.QtGui import QDesktopServices, QPainter, QFont, QColor
from PySide6.QtCharts import QChart, QChartView, QLineSeries, QDateTimeAxis, QValueAxis
from PySide6.QtCore import Qt, QDateTime, QTime
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QCheckBox,
    QDateEdit,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

ROOT = Path(__file__).resolve().parents[1]
PORTAL = "https://www.joinquant.com/algorithm/index/list"


# Integer-looking values in these report columns are measurements, not identifiers.
MEASURE_FIELDS = frozenset("""price commission tax cash total_value positions_value returns
returns_pct benchmark_price benchmark_value benchmark_returns_pct excess_returns_pct daily_returns
avg_cost acc_avg_cost value multiplier realized_pnl_gross realized_pnl_net allocated_entry_fees
allocated_distributions 初始资金 最终资金 贝塔 夏普比率 信息比率 价格 市值 金额 成交额 收益率""".split())
NUMBER = re.compile(r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?%?")


def display_value(field, value):
    text = str(value)
    key = field.strip().lower()
    if (key in {"security", "symbol", "ticker", "date", "time", "datetime", "id", "code", "标的"}
            or key.endswith(("_id", "_code", "代码", "编号", "日期", "时间"))):
        return text
    if not NUMBER.fullmatch(text):
        return text
    if key not in MEASURE_FIELDS and not any(c in text for c in ".eE%"):
        return text
    try:
        number = Decimal(text.rstrip("%").replace(",", ""))
        if number.adjusted() > 100:  # Do not expand enormous exponents from arbitrary preview files.
            return text
        with localcontext() as ctx:
            ctx.prec = max(28, number.adjusted() + 4)
            rounded = number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return format(rounded or Decimal(0), ",.2f" if "," in text else ".2f") + ("%" if text.endswith("%") else "")
    except InvalidOperation:
        return text


def metric_cards(summary):
    from html import escape

    items = list(summary.items())
    cells = lambda chunk: "".join(
        f'<td width="145" style="padding:6px"><font color="#62758b">{escape(str(k))}</font><br/><b>{escape(display_value(k, v))}</b></td>'
        for k, v in chunk
    )
    return (
        '<table cellspacing="4">'
        + "".join(
            "<tr>" + cells(items[i : i + 5]) + "</tr>" for i in range(0, len(items), 5)
        )
        + "</table>"
    )


HEADERS = {
    "date": "日期",
    "order_id": "委托编号",
    "security": "标的",
    "amount": "数量",
    "price": "价格",
    "time": "成交时间",
    "commission": "佣金",
    "tax": "税费",
    "trade_id": "成交编号",
    "cash": "可用现金",
    "total_value": "总资产",
    "positions_value": "持仓市值",
    "returns": "累计盈亏",
    "returns_pct": "策略收益（%）",
    "benchmark_returns_pct": "基准收益（%）",
    "excess_returns_pct": "超额收益（%）",
    "code": "标的",
    "avg_cost": "平均成本",
    "closeable_amount": "可卖数量",
    "value": "市值",
}


class JoinQuantDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags((self.windowFlags() | Qt.WindowMinMaxButtonsHint)
                            & ~(Qt.WindowContextHelpButtonHint | Qt.MSWindowsFixedSizeDialogHint))
        self.setWindowFlag(Qt.WindowCloseButtonHint, True)
        self.setSizeGripEnabled(True)
        self.setWindowTitle("聚宽回测 · 本地工作台")
        self.resize(1170, 720)
        self.setFont(QFont("Microsoft YaHei UI", 9))
        self.path = ROOT / "JoinQuantStrategy/本地回测示例.py"
        self.proc = None
        self.folder = None
        layout = QVBoxLayout(self)
        title = QLabel("聚宽回测   /   回测详情")
        title.setStyleSheet(
            "background:#203461;color:white;padding:13px;font-size:18px;font-weight:bold"
        )
        layout.addWidget(title)
        parameters = QGroupBox("回测参数")
        layout.addWidget(parameters)
        bar = QHBoxLayout(parameters)
        bar.setSpacing(14)
        self.start = QDateEdit(QDate(2021, 1, 5))
        self.end = QDateEdit(QDate(2021, 1, 15))
        for wd in (self.start, self.end):
            wd.setCalendarPopup(True)
            wd.setDisplayFormat("yyyy-MM-dd")
        self.cash = QDoubleSpinBox()
        self.cash.setDecimals(2)
        self.cash.setRange(1, 1e11)
        self.cash.setValue(100000)
        self.freq = QComboBox()
        self.freq.addItems(["日线", "分钟"])
        self.freq.setToolTip("引擎按所选频率检查日线或分钟分区；策略的定时交易和显式行情周期仍由代码决定。")
        for label, wd in (("开始", self.start), ("结束", self.end), ("资金", self.cash),
                          ("引擎频率", self.freq)):
            field = QHBoxLayout()
            field.setSpacing(4)
            caption = QLabel(label)
            caption.setBuddy(wd)
            field.addWidget(caption)
            field.addWidget(wd)
            bar.addLayout(field)
        bar.addStretch(1)
        self.run_btn = QPushButton("运行回测")
        self.run_btn.clicked.connect(self.run)
        self.stop = QPushButton("停止")
        self.stop.setEnabled(False)
        self.stop.clicked.connect(self.cancel)
        actions = QHBoxLayout()
        actions.addWidget(self.run_btn)
        actions.addWidget(self.stop)
        bar.addLayout(actions)
        layout.addWidget(
            QLabel(
                "BulletTrade 兼容引擎 · 只读 LocalData（T）· 非官方结果。原始行情模拟，不含分红送转；历史涨跌停价未接入。"
            )
        )
        self.snapshot_check = QCheckBox("指数成分与申万行业：取不晚于查询日的最近快照（取消勾选则仅用当日）")
        self.snapshot_check.setChecked(True)
        layout.addWidget(self.snapshot_check)
        self.reconstruct_check = QCheckBox("行业近似：无历史快照时按后期资料纳入/剔除日回溯；多行业任一命中（非当时可见）")
        self.reconstruct_check.setChecked(True)
        self.snapshot_check.toggled.connect(self.reconstruct_check.setEnabled)
        layout.addWidget(self.reconstruct_check)
        self._bind_preferences()
        body = QHBoxLayout()
        layout.addLayout(body, 1)
        self.nav = QListWidget()
        self.nav.setFixedWidth(155)
        body.addWidget(self.nav)
        self.pages = QStackedWidget()
        body.addWidget(self.pages, 1)

        def page(name, widget):
            self.nav.addItem(name)
            self.pages.addWidget(widget)

        overview = QWidget()
        ol = QVBoxLayout(overview)
        self.metrics = QLabel("运行后显示收益指标")
        self.metrics.setToolTip(
            "补充统计按日收益、250个交易日年化，阿尔法的无风险利率取0；不保证与官网统计口径相同。"
        )
        self.metrics.setWordWrap(True)
        self.metrics.setStyleSheet("padding:12px;color:#233f67;font-size:15px")
        ol.addWidget(self.metrics)
        self.plot = QChartView()
        self.plot.setRenderHint(QPainter.Antialiasing)
        ol.addWidget(self.plot, 1)
        page("收益概述", overview)
        self.tables = {}
        self.table_notes = {}
        for key, name in [
            ("trades", "交易详情"),
            ("daily", "每日收益"),
            ("positions", "每日持仓"),
        ]:
            table = QTableWidget()
            table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            self.tables[key] = table
            container = QWidget()
            box = QVBoxLayout(container)
            note = QLabel('尚未生成报告，请先运行回测。')
            self.table_notes[key] = note
            box.addWidget(note)
            box.addWidget(table, 1)
            page(name, container)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.document().setMaximumBlockCount(2500)
        page("日志输出", self.log)
        self.source = QPlainTextEdit()
        self.source.setReadOnly(True)
        page("策略代码", self.source)
        self.preview = QTableWidget()
        self.preview.setEditTriggers(QAbstractItemView.NoEditTriggers)
        external = QWidget()
        box = QVBoxLayout(external)
        self.preview_note = QLabel('此页不自动显示回测结果。请选择要预览的 CSV 文件。')
        box.addWidget(self.preview_note)
        choose_csv = QPushButton('选择 CSV 文件…')
        choose_csv.clicked.connect(self.import_csv)
        box.addWidget(choose_csv)
        box.addWidget(self.preview, 1)
        page("外部 CSV 预览", external)
        self.nav.currentRowChanged.connect(self.pages.setCurrentIndex)
        self.nav.setCurrentRow(0)
        foot = QHBoxLayout()
        layout.addLayout(foot)
        self.status = QLabel()
        layout.addWidget(self.status)
        for text, slot in [
            ("ES11_white_jq", self.choose_es11),
            ("选择本地策略", self.choose),
            ("刷新源码", self.refresh),
            ("复制源码", self.copy),
            ("打开聚宽策略页", self.open_web),
            ("载入已有报告", self.choose_report),
            ("结果目录", self.open_folder),
            ("打开 CSV 预览", self.import_csv),
        ]:
            b = QPushButton(text)
            b.clicked.connect(slot)
            foot.addWidget(b)
        self.refresh()

    def _bind_preferences(self):
        config_path = ROOT / "Config" / "joinquant_workbench.ini"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        settings = QSettings(str(config_path), QSettings.IniFormat)
        settings.beginGroup("backtest")
        # Keep preferences saved by older releases when first creating the file.
        legacy = QSettings("TigerTrade", "JoinQuantWorkbench")
        legacy.beginGroup("backtest")
        for key in ("start", "end", "cash", "frequency", "snapshot", "reconstruct"):
            if not settings.contains(key) and legacy.contains(key):
                settings.setValue(key, legacy.value(key))
        settings.sync()
        self._preferences = settings
        saved_path = settings.value("strategy_path", "", type=str)
        if saved_path:
            self.path = Path(saved_path)

        def save(key, value):
            settings.setValue(key, value)
            settings.sync()

        self.start.setToolTip(f"参数修改后自动保存，下次打开恢复。配置文件：{config_path}")
        self.end.setToolTip(self.start.toolTip())
        self.cash.setToolTip(self.start.toolTip())
        for key, editor in (("start", self.start), ("end", self.end)):
            date = QDate.fromString(settings.value(key, "", type=str), Qt.ISODate)
            if editor.minimumDate() <= date <= editor.maximumDate():
                editor.setDate(date)
            editor.dateChanged.connect(
                lambda value, k=key: save(k, value.toString(Qt.ISODate))
            )
        try:
            cash = float(settings.value("cash", self.cash.value()))
        except (TypeError, ValueError):
            cash = self.cash.value()
        if self.cash.minimum() <= cash <= self.cash.maximum():
            self.cash.setValue(cash)
        self.cash.valueChanged.connect(lambda value: save("cash", value))
        self.freq.setCurrentText(settings.value("frequency", self.freq.currentText(), type=str))
        self.freq.currentTextChanged.connect(lambda value: save("frequency", value))
        for key, check in (("snapshot", self.snapshot_check), ("reconstruct", self.reconstruct_check)):
            check.setChecked(settings.value(key, True, type=bool))
            check.toggled.connect(lambda value, k=key: save(k, value))

    def choose_es11(self):
        if self.proc:
            return
        self.path = ROOT / "JoinQuantStrategy/ES11_white_jq.py"
        self._preferences.setValue("strategy_path", str(self.path))
        self.freq.setCurrentIndex(1)
        self.refresh()
        self.nav.setCurrentRow(5)

    def choose(self):
        if self.proc:
            return
        name, _ = QFileDialog.getOpenFileName(
            self, "选择聚宽策略", str(self.path.parent), "策略 (*.py);;所有文件 (*)"
        )
        if name:
            self.path = Path(name).resolve()
            self._preferences.setValue("strategy_path", str(self.path))
            self._preferences.sync()
            self.refresh()
            self.nav.setCurrentRow(5)

    def refresh(self):
        try:
            with tokenize.open(self.path) as f:
                text = f.read()
        except (OSError, SyntaxError, UnicodeError) as e:
            self.source.clear()
            self.status.setText(str(e))
            return None
        if self.path.name.lower() == 'es11_white_ptr.py' or 'ES11_white_ptr 仅用于回测' in text:
            self.source.clear()
            self.status.setText('当前为 PTrade 平台版，无法用于聚宽。请点击 ES11_white_jq 再复制源码。')
            return None
        self.source.setPlainText(text)
        if not self.proc:
            self.status.setText(f"策略：{self.path.name}")
        return text

    def copy(self):
        text = self.refresh()
        if text is not None:
            QApplication.clipboard().setText(text)
            self.status.setText(f"已复制聚宽源码：{self.path.name}（{len(text.splitlines())} 行）")

    def open_web(self):
        QDesktopServices.openUrl(QUrl(PORTAL))

    def open_folder(self):
        if self.folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.folder)))
        else:
            self.status.setText("尚未运行")

    def choose_report(self):
        if self.proc:
            self.status.setText('回测运行中，结束后可载入其他报告')
            return
        selected = QFileDialog.getExistingDirectory(self, '选择回测运行目录', str(ROOT / 'reports/jq_local'))
        if not selected:
            return
        folder = Path(selected)
        if folder.name == 'diagnostic':
            folder = folder.parent
        diagnostic = (folder / 'diagnostic/summary.json').is_file()
        directory = folder / 'diagnostic' if diagnostic else folder
        if not all((directory / f).is_file() for f in ('summary.json', 'daily.csv', 'positions.csv', 'trades.csv')):
            QMessageBox.information(self, '没有可载入的报告', '此目录没有完整的结果表。旧版本失败运行只保留日志，需要重新运行生成诊断报告。')
            return
        self.folder = folder
        self.log.clear()
        logfile = folder / 'engine.log'
        if logfile.is_file():
            with logfile.open('rb') as stream:
                # Only preview the tail rather than blocking Qt on an entire annual log.
                stream.seek(max(0, logfile.stat().st_size - 256_000))
                self.log.setPlainText(stream.read().decode('utf8', errors='replace'))
        self.show_report(directory, diagnostic)

    def fill(self, table, path):
        for enc in ("utf-8-sig", "gb18030"):
            try:
                with path.open(encoding=enc, newline="") as f:
                    from itertools import islice

                    r = csv.reader(f)
                    head = next(r, [])
                    rows = list(islice(r, 1000))
                break
            except UnicodeDecodeError:
                if enc == "gb18030":
                    raise
        table.clear()
        table.setColumnCount(len(head))
        table.setHorizontalHeaderLabels(
            [HEADERS.get(k, k) for k in head] if table is not self.preview else head
        )
        table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, v in enumerate(row[: len(head)]):
                table.setItem(i, j, QTableWidgetItem(display_value(head[j], v)))
        table.resizeColumnsToContents()

    def import_csv(self):
        name, _ = QFileDialog.getOpenFileName(
            self, "导入 CSV（预览前 1000 行）", str(self.folder or ROOT), "CSV (*.csv)"
        )
        if name:
            try:
                self.fill(self.preview, Path(name))
                self.preview_note.setText(f"{name}（预览 {self.preview.rowCount()} 行）")
                self.nav.setCurrentRow(6)
            except (OSError, UnicodeError, csv.Error) as e:
                QMessageBox.warning(self, "读取失败", str(e))

    def run(self):
        if self.proc or self.refresh() is None:
            return
        if self.start.date() > self.end.date():
            self.status.setText("结束日期不得早于开始日期")
            return
        cfg = dict(
            start=self.start.date().toString("yyyy-MM-dd"),
            end=self.end.date().toString("yyyy-MM-dd"),
            cash=self.cash.value(),
            frequency=["day", "minute"][self.freq.currentIndex()],
            source="T",
            strategy=str(self.path),
            corporate_actions=False,
            allow_stock_history_gaps=True,
            local_startpoint_adjustment=True,
            snapshot_validation=self.snapshot_check.isChecked(),
            industry_reconstruction=self.snapshot_check.isChecked() and self.reconstruct_check.isChecked(),
        )
        try:
            if self.path.resolve() == (ROOT / "JoinQuantStrategy/ES11_white_jq.py").resolve():
                from quant.strategy.small_cap_event import ES11_JQ_KEY
                from quant.gateway.security_status import HistoricalSecurityStatus
                import ast
                declarations = ast.parse(self.path.read_bytes()).body
                cfg['parameters'] = next((ast.literal_eval(node.value) for node in declarations
                                          if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                                          and node.targets[0].id == 'PARAMS'), {})
                self.freq.setCurrentIndex(1)
                cfg.update(strategy_key=ES11_JQ_KEY, strategy_source_variant="platform",
                           frequency="minute", bulk_daily=True, market_history_source="LocalData-T",
                           security_status_stamp=HistoricalSecurityStatus.configured().stamp)
            self.folder = new_run(cfg, self.path.read_bytes())
        except (OSError, ValueError, KeyError, SyntaxError) as exc:
            self.status.setText(f"无法创建运行：{exc}")
            return
        self.metrics.setText("运行中…")
        self.plot.chart().removeAllSeries()
        self.log.clear()
        for k,t in self.tables.items():
            t.setRowCount(0)
            t.setColumnCount(0)
            self.table_notes[k].setText("正在运行，结束后显示。")
        self.status.setText(f"运行中：{self.path.name}  |  {self.folder.name}")
        self.run_btn.setEnabled(False)
        self.stop.setEnabled(True)
        self.proc = QProcess(self)
        self.proc.setWorkingDirectory(str(ROOT))
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self.drain)
        self.proc.finished.connect(self.worker_done)
        self.proc.errorOccurred.connect(self.process_error)
        self.cancelled = False
        self.nav.setCurrentRow(4)
        executable, *args = worker_command(self.folder)
        self.proc.start(executable, args)

    def cancel(self):
        if self.proc:
            self.cancelled = True
            self.proc.kill()

    def drain(self):
        if self.proc:
            data = bytes(self.proc.readAllStandardOutput())
            if data:
                with (self.folder / "console.log").open("ab") as f:
                    f.write(data)
                self.log.appendPlainText(data.decode("utf8", errors="replace").rstrip())

    def process_error(self, error):
        if error == QProcess.FailedToStart:
            record_status(self.folder,'failed',reason=self.proc.errorString())
            self.log.appendPlainText(self.proc.errorString())
            self.worker_done(-1)

    def worker_done(self, code, *_):
        self.drain()
        self.proc.deleteLater()
        self.proc = None
        self.stop.setEnabled(False)
        self.run_btn.setEnabled(True)
        diagnostic = bool(code) and not self.cancelled and (self.folder / 'diagnostic/summary.json').is_file()
        if self.cancelled:
            record_status(self.folder,'cancelled')
        if self.cancelled or (code and not diagnostic):
            msg = '已停止，未生成报告' if self.cancelled else '运行失败，未生成报告；请查看日志末尾'
            self.status.setText(msg)
            self.metrics.setText(msg)
            for note in self.table_notes.values():
                note.setText(msg)
            return
        self.show_report(self.folder / 'diagnostic' if diagnostic else self.folder, diagnostic)

    def show_report(self, directory, diagnostic=False):
        try:
            summary = json.loads((directory / 'summary.json').read_text(encoding='utf8'))
            self.metrics.setText(metric_cards(summary))
            label = '校验未通过 · 仅供诊断' if diagnostic else '回测完成'
            for k,t in self.tables.items():
                self.fill(t, directory / f'{k}.csv')
                self.table_notes[k].setText(f'{label} · 预览 {t.rowCount()} 行（最多 1000 行）')
            with (directory / 'daily.csv').open(encoding='utf-8-sig') as f:
                rows = list(csv.DictReader(f))
            chart = QChart()
            chart.setTitle("累计收益（%）")
            axis = QDateTimeAxis()
            axis.setFormat("yyyy-MM-dd")
            axis.setTickCount(5)
            chart.addAxis(axis, Qt.AlignBottom)
            y = QValueAxis()
            y.setLabelFormat("%.2f")
            chart.addAxis(y, Qt.AlignLeft)
            vals = []
            times = []
            for key, name in [
                ("returns_pct", "策略"),
                ("benchmark_returns_pct", "基准"),
                ("excess_returns_pct", "超额"),
            ]:
                series = QLineSeries()
                series.setName(name)
                series.setColor(
                    QColor(
                        {"策略": "#3266a8", "基准": "#be4c4c", "超额": "#e6a04c"}[name]
                    )
                )
                for r in rows:
                    if not r.get(key):
                        continue
                    x = QDateTime(
                        QDate.fromString(r["date"][:10], "yyyy-MM-dd"), QTime(12, 0)
                    )
                    v = float(r[key])
                    series.append(x.toMSecsSinceEpoch(), v)
                    times.append(x)
                    vals.append(v)
                if series.count():
                    chart.addSeries(series)
                    series.attachAxis(axis)
                    series.attachAxis(y)
            if times:
                axis.setRange(
                    min(times),
                    max(times) if max(times) > min(times) else min(times).addDays(1),
                )
                y.setRange(min(vals) - 0.1, max(vals) + 0.1)
            old = self.plot.chart()
            self.plot.setChart(chart)
            old.deleteLater()
            self.nav.setCurrentRow(0)
            self.status.setText(
                f"{label} · {self.folder.name}（表格预览前 1000 行）"
            )
        except Exception as e:
            self.status.setText(f"报告读取失败：{e}")


def attach_joinquant(window):
    def show_dialog():
        dlg = window.findChild(JoinQuantDialog, "joinQuantWorkbench")
        if dlg is None:
            dlg = JoinQuantDialog(window)
            dlg.setObjectName("joinQuantWorkbench")
        if dlg.isMinimized():
            dlg.setWindowState(dlg.windowState() & ~Qt.WindowMinimized)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    window.findChild(QPushButton, "joinQuantButton").clicked.connect(show_dialog)
