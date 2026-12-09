"""Search stocks before running, inspect the resulting portfolio by day."""
from quant.strategy.small_cap_event import SMALL_CAP_EVENT_KEYS
import json
from pathlib import Path
from PySide6.QtCore import Qt, QDate, QThread, Signal, QTimer, QSaveFile, QIODevice
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QLabel,QLineEdit,QComboBox,QTableWidget,QTableWidgetItem,QAbstractItemView,QSlider,QDateEdit,QPushButton,QCompleter)
from matplotlib.figure import Figure
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from .stock_observations import DETAIL_VERSION, DecisionReport, normalize_legacy_rows, observation_job, observe, stock_catalog, symbol_key


class Worker(QThread):
    progress = Signal(str)

    def __init__(self,job,parent):
        super().__init__(parent)
        self.job, self.data, self.error = job, None, ''

    def run(self):
        try:
            self.data = observe(self.job,self.progress.emit,self.isInterruptionRequested)
        except Exception as exc:
            self.error = str(exc)


class ObservationPane(QWidget):
    def __init__(self,host):
        super().__init__(host)
        self.host, self.data, self.catalog = host,None,None
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('观测名单只决定记录哪些股票，不改变策略股票池、资金或排名。'))
        def row(*widgets):
            bar = QHBoxLayout(); layout.addLayout(bar)
            for w in widgets: bar.addWidget(w)
        def button(text,callback):
            w = QPushButton(text); w.clicked.connect(callback); return w
        self.search = QLineEdit(); self.search.setPlaceholderText('按代码或名称搜索，也可直接输入六位代码')
        self.names = {}
        self.watch = QComboBox()
        row(self.search,button('加入观测',self.add_stock),self.watch,button('移除当前股票',lambda: self.watch.removeItem(self.watch.currentIndex())))
        self.search.returnPressed.connect(self.add_stock)
        job = host.owner.job
        def date_input(value):
            text = str(value)
            date = QDate.fromString(text,'yyyyMMdd' if len(text)==8 and text.isdigit() else 'yyyy-MM-dd')
            w = QDateEdit(date if date.isValid() else QDate.currentDate()); w.setCalendarPopup(True); w.setDisplayFormat('yyyy-MM-dd'); return w
        self.start,self.end = date_input(job.start_date),date_input(job.end_date)
        self.launch_button = button('启动组合回测',self.launch)
        self.cancel = button('停止',self.stop); self.cancel.setEnabled(False)
        row(QLabel('从'),self.start,QLabel('至'),self.end,QLabel('事件回测' if job.backtest_mode=='event' else '向量回测'),self.launch_button,self.cancel)
        self.status = QLabel('请选择观测股票。'); self.status.setWordWrap(True); layout.addWidget(self.status)
        self.stock,self.slider,self.date = QComboBox(),QSlider(Qt.Orientation.Horizontal),QLabel()
        row(QLabel('本次结果'),self.stock,self.slider,self.date)
        self.chart = FigureCanvasQTAgg(Figure(figsize=(6,2),tight_layout=True))
        self.ax = self.chart.figure.subplots(); self.marker = None
        self.detail = QTableWidget(0,6)
        self.detail.setHorizontalHeaderLabels(['时间／信号日','检查项','本次策略要求','当日实际值','偏差','结论／原因'])
        self.detail.verticalHeader().hide()
        self.detail.horizontalHeader().setStretchLastSection(True)
        self.detail.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.detail.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        for col,width in enumerate((140,140,180,150,155,300)): self.detail.setColumnWidth(col,width)
        layout.addWidget(self.chart,1); layout.addWidget(self.detail,1)
        for action in ('button_press_event','motion_notify_event'): self.chart.mpl_connect(action,self.pick)
        self.stock.currentIndexChanged.connect(self.plot); self.slider.valueChanged.connect(self.render)

        self.memory_path = host.owner.store / f'.observation_{job.strategy_key}_{job.backtest_mode}.json'
        self.last_view = {}
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(250)
        self.save_timer.timeout.connect(self.save_memory)
        self.restore_memory()
        for signal in (self.watch.currentIndexChanged, self.watch.model().rowsRemoved,
                       self.start.dateChanged, self.end.dateChanged, self.stock.currentIndexChanged,
                       self.slider.valueChanged):
            signal.connect(self.schedule_save)

    def schedule_save(self,*_):
        self.save_timer.start()

    def hideEvent(self,event):
        if self.save_timer.isActive():
            self.save_memory()
        super().hideEvent(event)

    def save_memory(self):
        self.save_timer.stop()
        if self.data and self.stock.currentData():
            self.last_view = dict(report=self.data['report'], symbol=self.stock.currentData(),
                                  day=self.data['days'][self.slider.value()])
        state = dict(watch=[[self.watch.itemData(i),self.watch.itemText(i)] for i in range(self.watch.count())],
                     selected=self.watch.currentData(),start=self.start.date().toString('yyyy-MM-dd'),
                     end=self.end.date().toString('yyyy-MM-dd'),view=self.last_view)
        payload = json.dumps(state,ensure_ascii=False).encode('utf8')
        try:
            self.memory_path.parent.mkdir(parents=True,exist_ok=True)
            out = QSaveFile(str(self.memory_path))
            if not out.open(QIODevice.OpenModeFlag.WriteOnly) or out.write(payload)!=len(payload) or not out.commit():
                raise OSError(out.errorString())
        except OSError as exc:
            self.status.setText(f'观测状态未保存：{exc}')

    def restore_memory(self):
        if not self.memory_path.is_file(): return
        try:
            state = json.loads(self.memory_path.read_text(encoding='utf8'))
            for code,label in state['watch']:
                self.watch.addItem(label,symbol_key(code))
            idx = self.watch.findData(state.get('selected'))
            if idx >= 0: self.watch.setCurrentIndex(idx)
            for key,widget in [('start',self.start),('end',self.end)]:
                date = QDate.fromString(state[key],'yyyy-MM-dd')
                if date.isValid(): widget.setDate(date)
            self.status.setText(f'已恢复观测设置，名单共 {self.watch.count()} 只。')
            view = state.get('view')
            if not view: return
            path = Path(view['report']).parent / 'stock_observations.json'
            data = json.loads(path.read_text(encoding='utf8'))
            job = self.host.owner.job
            if (data['strategy'],data['mode']) != (job.strategy_key,job.backtest_mode) or not data['days'] or not data['stocks']:
                raise ValueError('报告不匹配或没有观测结果')
            # Old text-only reports cannot supply candles or diagnostic rows.
            for entries in data['stocks'].values():
                for d in data['days']:
                    if not {'details','ohlc'} <= entries[d].keys(): raise ValueError('旧版报告缺少逐日明细')
            legacy = data.get('detail_version', 1) < DETAIL_VERSION
            if legacy and job.strategy_key in SMALL_CAP_EVENT_KEYS:
                report = DecisionReport(data['report'])
                for symbol, entries in data['stocks'].items():
                    for d, entry in entries.items():
                        entry['details'] = []
                        report.explain(symbol, d, entry['details'])
            elif legacy:
                for entries in data['stocks'].values():
                    for entry in entries.values():
                        normalize_legacy_rows(entry['details'])
            self.show_result(data)
            idx = self.stock.findData(view.get('symbol'))
            if idx >= 0: self.stock.setCurrentIndex(idx)
            if view.get('day') in data['days']: self.slider.setValue(data['days'].index(view['day']))
            self.last_view = view
            status = '上次回测结果（非重新计算）｜' + self.status.text()
            self.set_report_status(status)
        except (OSError,ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
            self.status.setText(f'无法恢复完整观测记录，可重新启动组合回测：{exc}')

    def set_report_status(self, text):
        if self.data and self.data.get('detail_version', 1) < DETAIL_VERSION:
            text += '｜旧报告未记录的数值需重新回测'
        self.status.setText(text)

    def showEvent(self,event):
        super().showEvent(event)
        if self.catalog is None:
            try:
                self.names = stock_catalog()
                self.catalog = QCompleter([f'{s} {self.names[s]}' for s in sorted(self.names)],self.search)
                self.catalog.setFilterMode(Qt.MatchFlag.MatchContains); self.catalog.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
                self.search.setCompleter(self.catalog)
            except Exception as exc:
                self.status.setText(f'股票目录未加载，可直接输入代码：{exc}')

    def add_stock(self):
        try:
            code = symbol_key((self.search.text().split() or [''])[0])
        except ValueError as exc:
            self.status.setText(str(exc)); return
        name = self.names.get(code) or '名称未知'
        if self.watch.findData(code)<0: self.watch.addItem(f'{code} {name}',code)
        self.watch.setCurrentIndex(self.watch.findData(code)); self.search.clear()
        self.status.setText(f'已选 {self.watch.count()} 只观测股票。')

    def launch(self):
        owner = self.host.owner
        if self.host.worker is not None or (owner.worker and owner.worker.isRunning()):
            self.status.setText('请先等待当前任务结束。'); return
        try:
            job = observation_job(owner.current_job(),owner.values(),[self.watch.itemData(i) for i in range(self.watch.count())],self.start.date().toString('yyyy-MM-dd'),self.end.date().toString('yyyy-MM-dd'))
        except Exception as exc:
            self.status.setText(str(exc)); return
        self.save_memory()
        self.data = None; self.stock.clear(); self.date.clear(); self.detail.setRowCount(0); self.ax.clear(); self.chart.draw_idle()
        self.host.worker = worker = Worker(job,self)
        self.launch_button.setEnabled(False); self.cancel.setEnabled(True); self.status.setText('正在运行完整策略组合…')
        worker.progress.connect(self.status.setText); worker.finished.connect(self.finished); worker.start()

    def stop(self):
        if self.host.worker: self.host.worker.requestInterruption(); self.status.setText('正在停止…')

    def finished(self):
        worker = self.sender(); self.host.worker = None
        self.launch_button.setEnabled(True); self.cancel.setEnabled(False)
        if worker.data and not worker.isInterruptionRequested(): self.show_result(worker.data)
        else: self.status.setText(worker.error or '已停止。')
        worker.deleteLater()

    def show_result(self,data):
        self.stock.clear(); self.data = data
        self.status.setText(f"{data['strategy']} ｜ {data['start']} ～ {data['end']} ｜ {data['message']} {data['warning']}")
        self.slider.setRange(0,len(data['days'])-1); self.slider.setValue(0); 
        for code in data['stocks']:
            name = data.get('names',{}).get(code) or self.names.get(code) or '名称未知'
            self.stock.addItem(f'{code} {name}',code)

    def plot(self,*_):
        symbol = self.stock.currentData()
        if not self.data or symbol not in self.data['stocks']: return
        self.ax.clear(); days = self.data['days']
        bars = [(i,v) for i,d in enumerate(days) if (v:=self.data['stocks'][symbol][d]['ohlc']) is not None]
        if bars:
            x,values = zip(*bars); o,h,l,c = zip(*values)
            colors = ['#c94242' if end>=start else '#18825a' for start,end in zip(o,c)]
            self.ax.vlines(x,l,h,colors=colors,linewidth=1)
            self.ax.bar(x,[abs(end-start) for start,end in zip(o,c)],bottom=[min(start,end) for start,end in zip(o,c)],width=.65,color=colors)
            for i,(start,_,__,end) in bars:
                if start==end: self.ax.hlines(end,i-.325,i+.325,color='#c94242')
        self.ax.set_title(self.stock.currentText()+' · 日 K',fontfamily=['Microsoft YaHei','SimHei','sans-serif'])
        self.ax.set_xlim(-.5,len(days)-.5); ticks = sorted(set(round(i*(len(days)-1)/4) for i in range(5)))
        self.ax.set_xticks(ticks,[days[i] for i in ticks]); self.marker = self.ax.axvline(0,color='#d04a3a'); self.render()

    def pick(self,event):
        if self.data and event.inaxes is self.ax and event.xdata is not None and (event.button == 1 or 1 in (getattr(event,'buttons',None) or ())):
            self.slider.setValue(round(event.xdata))

    def render(self,*_):
        symbol = self.stock.currentData()
        if not self.data or symbol not in self.data['stocks']: return
        i = self.slider.value(); d = self.data['days'][i]; entry = self.data['stocks'][symbol][d]
        self.date.setText(d if entry['ohlc'] else d+'（缺日线）')
        details = entry['details']
        self.detail.setUpdatesEnabled(False)
        try:
            self.detail.setRowCount(len(details))
            for row,values in enumerate(details):
                for col,value in enumerate(values):
                    cell = QTableWidgetItem(str(value)); cell.setToolTip(str(value))
                    self.detail.setItem(row,col,cell)
            self.detail.resizeRowsToContents(); self.detail.scrollToTop()
        finally:
            self.detail.setUpdatesEnabled(True)
        if self.marker is not None: self.marker.set_xdata([i,i])
        self.chart.draw_idle()
