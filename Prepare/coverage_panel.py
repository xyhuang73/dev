"""Monthly published-bar coverage in the import window."""
from concurrent.futures import ThreadPoolExecutor
from PySide6.QtCore import QTimer, QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QLabel, QPushButton, QSpinBox

from quant.data.localdata_status import QUERIES, read_catalog, summary
from scripts.local_coverage_map import out, refresh

LABELS = dict(q_daily='QMT日线', t_daily='股票日线', t_equity_minute='股票分钟',
              t_index_minute='指数分钟', market_stat='市场统计分钟', sector='行业概念板块分钟')
COLORS = ['#e2e8f0', '#75ddbb', '#ffd17a', '#ff8989']
STATES = ['未见分区', '交易日有记录', '缺交易日', '来源错配']
POOL = ThreadPoolExecutor(max_workers=1)


class CoveragePanel:
    def __init__(self, window, start):
        parent = window.centralWidget()
        window.setMinimumWidth(1280)
        self.cells = {}
        self.data = None
        for key, label in LABELS.items():
            row = window.findChild(QPushButton, 'pushButton_browse_' + key)
            self.cells[label] = []
            for month in range(1, 13):
                cell = QLabel(str(month), parent)
                cell.setGeometry(990 + (month-1)*23, row.y()+3, 21, 24)
                self.cells[label].append(cell)
        self.details = {}
        self.catalog = {}
        for key in QUERIES:
            if key == 'factor':
                y = 510
            else:
                row = window.findChild(QPushButton, 'pushButton_browse_' + key)
                y = row.y() + 3
            field = QLabel(parent)
            field.setGeometry(990, y, 275, 24)
            field.setIndent(7)
            self.details[key] = field
        self.year = QSpinBox(parent)
        self.year.setGeometry(990, 439, 85, 28)
        self.year.setRange(1990, 2100)
        self.year.setValue(start.date().year())
        self.year.valueChanged.connect(self.draw)
        start.dateChanged.connect(lambda date: self.year.setValue(date.year()))
        self.open = QPushButton('本地数据全景', parent)
        self.open.setGeometry(1080, 439, 115, 28)
        self.open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(out/'index.html'))))
        self.button = QPushButton('刷新', parent)
        self.button.setGeometry(1200, 439, 65, 28)
        self.button.clicked.connect(self.reload)
        self.legend = QLabel(parent)
        self.legend.setGeometry(990, 470, 280, 30)
        self.timer = QTimer(parent)
        self.timer.timeout.connect(self.poll)
        self.reload()

    def reload(self):
        self.button.setEnabled(False)
        self.open.setEnabled(False)
        self.legend.setText('正在核对已发布行情…')
        self.catalog = {}
        self.data = None
        self.draw()
        self.catalog_future = POOL.submit(read_catalog)
        self.future = POOL.submit(refresh)
        self.timer.start(200)

    def poll(self):
        if not self.catalog and self.catalog_future.done():
            try:
                self.catalog = self.catalog_future.result()
            except Exception as exc:
                self.catalog = dict.fromkeys(QUERIES, str(exc))
            self.draw()
        if not self.future.done() or not self.catalog:
            return
        self.timer.stop()
        self.button.setEnabled(True)
        try:
            self.data = self.future.result()
        except Exception as exc:
            self.data = None
            self.legend.setText('扫描失败，悬停查看原因')
            self.legend.setToolTip(str(exc))
        else:
            self.open.setEnabled(True)
            self.legend.setText('绿 有记录   黄 待核   红 错配   灰 未见')
            self.legend.setToolTip('黄色表示缺交易日、缺文件或暂时无法查询。月格未核对逐股逐分钟完整性。')
        self.draw()

    def draw(self):
        year = self.year.value()
        for key, field in self.details.items():
            text, tip, status = summary(key, self.catalog.get(key), year)
            if key == 'factor':
                text = '前复权 · ' + text
            field.setText(field.fontMetrics().elidedText(text, Qt.ElideRight, field.width()-12))
            field.setToolTip(f'{year} 年 · {text}\n{tip}')
            field.setStyleSheet(f'background:{COLORS[status]}; color:#213448; border-radius:3px')
        for label, row in self.cells.items():
            for month, cell in enumerate(row, 1):
                key = f'{label}{self.year.value()}{month:02}'
                item = (self.data or {}).get(key, {})
                status = item.get('status', 0)
                color = COLORS[status] if self.data is not None else '#ffffff'
                cell.setStyleSheet(f'background:{color}; color:#213448; border-radius:3px; padding-left:2px')
                tip = STATES[status] if self.data is not None else '待核对'
                if item:
                    tip += f"\n{item['n']} 个代码，{item['rows']:,} 行\n缺失交易日：{', '.join(item['missing']) or '未发现'}\n{item['path']}"
                cell.setToolTip(key + ' ' + tip)

