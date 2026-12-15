"""共用单股分析界面：参数来源、后台分析、逐日诊断与图表。"""
from quant.strategy.small_cap_event import ES10_PTR_KEY
from copy import deepcopy
import pandas as pd
import numpy as np
import json
from PySide6.QtCore import QThread,Signal,Qt
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QPushButton,QComboBox,QLabel,QTableWidget,QTableWidgetItem,QMessageBox,QAbstractItemView,QFileDialog,QCheckBox,QSplitter
from matplotlib.figure import Figure
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.dates import AutoDateLocator, DateFormatter, date2num
from .single_stock_diagnostics import diagnose_symbol
from .diagnostic_units import display_diagnostic
from .single_stock_summary import summarize_stock
from .chart_height_handles import ChartHeightHandles

class StockWorker(QThread):
    done=Signal(object);progress=Signal(str)
    def __init__(self,job,config,pool_only=False):
        super().__init__();self.job=job;self.config=config;self.pool_only=pool_only
    def run(self):
        try:
            if self.pool_only:
                from .qixingaozhao_backtest_runner import _discover_available_codes
                start=self.job.start_date
                if self.job.market_data_source in ('localdata_t','localdata_q'):
                    from quant.data.localdata_market import list_daily_symbols
                    codes=list_daily_symbols('T' if self.job.market_data_source=='localdata_t' else 'Q',start,self.job.end_date,asset_type='equity')
                else:
                    codes=_discover_available_codes(self.progress.emit,self.job.market_data_source,start,self.job.end_date)
                codes=sorted(set(codes))
                # 当前区间数据库股票列表，不按组合前N截断。
                self.done.emit(dict(codes=codes));return
            from .single_stock_analysis import run_analysis
            self.job.validation_bundle={};self.job.cancel_check=self.isInterruptionRequested
            result=run_analysis(self.job,progress=self.progress.emit)
            if not result.ok:raise ValueError(result.message)
            self.job.validation_bundle['analysis_snapshot']=dict(engine_id=result.engine_id,engine_run_id=self.job.run_id,execution_period=self.job.execution_period,strategy_key=self.job.strategy_key,config=deepcopy(self.config),execution_parameters=deepcopy(self.job.effective_strategy_params()),search_editor=deepcopy(getattr(self.job,'analysis_search_editor',{})),start=self.job.start_date,end=self.job.end_date,initial_capital=self.job.initial_capital,market_data_source=self.job.market_data_source,symbol=getattr(self.job,'single_stock_symbol',None))
            self.job.validation_bundle['parameter_label']=getattr(self.job,'analysis_parameter_label','')
            from .single_stock_analysis import save_analysis_snapshot
            snapshot_path=save_analysis_snapshot(self.job.validation_bundle)
            if snapshot_path:self.progress.emit('单股分析参数与成交记录已保存：'+snapshot_path)
            self.done.emit(dict(bundle=self.job.validation_bundle,config=self.config,report=result.excel_path))
        except Exception as exc:self.done.emit(dict(error=str(exc)))

class SingleStockWidget(QWidget):
    def __init__(self,owner):
        super().__init__(owner);self.owner=owner;self.worker=None;self.bundle=None;self.config=None;self.edits={};self.drawing=False
        from PySide6.QtWidgets import QTabWidget
        from .run_stock_ledger import RunStockLedger
        self.views=QTabWidget(); QVBoxLayout(self).addWidget(self.views)
        self.ledger=RunStockLedger(getattr(getattr(owner,'job',None),'strategy_key',''))
        self.views.addTab(self.ledger,'原回测成交（无需重跑）')
        strategy_key = getattr(getattr(owner,'job',None),'strategy_key',None)
        from .stock_observations import SUPPORTED
        self.observation = None
        self.result_stale = False
        self.ledger_only = strategy_key == ES10_PTR_KEY
        if self.ledger_only:
            self.set_ledger_only(True)
            return
        if strategy_key in SUPPORTED:
            from .observation_pane import ObservationPane
            self.observation = ObservationPane(self)
            self.views.addTab(self.observation, '独立验证（多股逐日观测）')
            if self.ledger.analysis is not None:
                self.set_ledger_only(False)
            else:
                self.views.setCurrentWidget(self.observation)
            return
        independent=QWidget(); self.views.addTab(independent,'独立单股验证')
        self.views.setCurrentWidget(independent)
        layout=QVBoxLayout(independent);bar=QHBoxLayout();layout.addLayout(bar)
        self.symbol=QComboBox();self.symbol.setEditable(True);bar.addWidget(self.symbol)
        for name,callback in [('刷新当前股票池',self.refresh),('运行单股分析',self.verify),('停止',self.stop),('导出诊断',self.export),('保存为新标签',self.save_edits)]:
            b=QPushButton(name);b.clicked.connect(callback);bar.addWidget(b)
            if callback==self.verify: self.verify_button=b
        self.auto_run=QCheckBox('修改后单股回测');self.auto_run.setChecked(False);bar.addWidget(self.auto_run)
        self.filter=QComboBox();self.filter.addItems(['全部条件','不满足/无法计算','持仓及退出']);self.filter.currentIndexChanged.connect(self.render_table);bar.addWidget(self.filter)
        self.symbol.currentIndexChanged.connect(self.render)
        self.info=QLabel('只回测选中股票（资金独立），未绑定模型时仅使用该股票历史训练；结果不等同原组合。');self.info.setWordWrap(True);layout.addWidget(self.info)
        sourcebar=QHBoxLayout();layout.addLayout(sourcebar)
        self.source_label=QLabel('参数来源：当前表格（含所选标签、训练模型或寻优结果）');self.source_label.setWordWrap(True)
        sourcebar.addWidget(self.source_label,1)
        for label,callback in [('载入参数/模型文件',self.import_parameters),('载入本次最佳参数',self.use_best)]:
            button=QPushButton(label);button.clicked.connect(callback);sourcebar.addWidget(button)
        from .jq_run_service import SUPPORTED
        supported = strategy_key in SUPPORTED
        self.verify_button.setEnabled(supported); self.auto_run.setEnabled(supported)
        self.info.setText('BulletTrade 只回测选中股票，资金独立；不等同原组合成交。' if supported else '尚未适配聚宽单股账户回测；可查看历史组合成交。')
        self.result_stale=False
        self.profit_label=QLabel('个股总收益：等待单股验证');self.profit_label.setWordWrap(True);layout.addWidget(self.profit_label)
        self.exit_label=QLabel();self.exit_label.setWordWrap(True);layout.addWidget(self.exit_label)
        datebar=QHBoxLayout();layout.addLayout(datebar)
        datebar.addWidget(QLabel('诊断日期'))
        self.date_selector=QComboBox();self.date_selector.setMinimumWidth(160)
        self.date_selector.currentIndexChanged.connect(self.change_date);datebar.addWidget(self.date_selector)
        for label,step in [('上一日',-1),('下一日',1)]:
            button=QPushButton(label);button.clicked.connect(lambda checked=False,step=step:self.step_date(step));datebar.addWidget(button)
        self.date_status=QLabel('请选择股票并运行单股验证');datebar.addWidget(self.date_status,1)
        self.splitter=QSplitter(Qt.Orientation.Vertical,self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(8)
        self.splitter.setStyleSheet('QSplitter::handle:vertical { background: #d5d9df; } QSplitter::handle:vertical:hover { background: #8ab4e8; }')
        layout.addWidget(self.splitter,1)
        self.table=QTableWidget(0,8);self.table.setHorizontalHeaderLabels(['日期','条件','实际值','要求','缺口','结果','参数路径','修改后（参数单位）']);self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked|QAbstractItemView.EditTrigger.EditKeyPressed);self.table.cellDoubleClicked.connect(self.jump);self.splitter.addWidget(self.table)
        self.table.setAlternatingRowColors(True);self.table.verticalHeader().hide()
        self.table.itemChanged.connect(self.edit_parameter)
        self.table.cellClicked.connect(self.select_date)
        self.chart_panel=QWidget();chart_layout=QVBoxLayout(self.chart_panel);chart_layout.setContentsMargins(0,0,0,0)
        self.figure=Figure(figsize=(8,6),facecolor='#f8fafc');self.canvas=FigureCanvasQTAgg(self.figure)
        self.toolbar=NavigationToolbar2QT(self.canvas,self.chart_panel);self.toolbar.hide()
        controls=QHBoxLayout();chart_layout.addLayout(controls)
        self.chart_mode_buttons={}
        for label,callback in [('放大',lambda:self.zoom_chart(.7)),('缩小',lambda:self.zoom_chart(1/.7)),('全部行情',self.reset_chart),('定位选中日',self.focus_date),('平移',self.toolbar.pan),('框选放大',self.toolbar.zoom),('保存图片',self.toolbar.save_figure)]:
            button=QPushButton(label);button.clicked.connect(lambda checked=False,callback=callback:callback());controls.addWidget(button)
            if label in ('平移','框选放大'):
                button.setCheckable(True);self.chart_mode_buttons[label]=button
                button.clicked.connect(self.update_chart_mode)
        controls.addWidget(QLabel('滚轮缩放 · 点击K线选择日期 · 上下拖动灰色分隔条调整高度'),1)
        chart_layout.addWidget(self.canvas,1);self.splitter.addWidget(self.chart_panel)
        self.canvas.mpl_connect('scroll_event',self.scroll_chart)
        self.canvas.mpl_connect('button_press_event',self.click_chart)
        self.chart_heights=ChartHeightHandles(self.canvas)
        # Keep both panes reachable while allowing almost all space to go to either one.
        self.table.setMinimumHeight(40);self.canvas.setMinimumHeight(40)
        self.splitter.setStretchFactor(0,1);self.splitter.setStretchFactor(1,3)
        self.splitter.setSizes([200,600])
        self.splitter.handle(1).setToolTip('上下拖动，调整表格和图表高度')
    def set_ledger_only(self, enabled):
        self.ledger_only = enabled
        if self.views.count() > 1:
            self.views.setTabEnabled(1, not enabled)
        if self.ledger.analysis is not None:
            self.views.setCurrentWidget(self.ledger)
            self.views.setTabText(0, '全池单股分析（原组合回测）')
            self.ledger.notice.setText('滚轮缩放，点击日 K 后用 ← / → 切换交易日，查看未成交原因和缺额；虚线标出选股日，▲ 买入、▼ 卖出。')
        else:
            self.ledger.notice.clear()

    def bind_report(self, path, preferred=''):
        self.ledger.bind(path, preferred)
        if self.ledger.analysis is not None or self.observation is None or preferred:
            self.views.setCurrentWidget(self.ledger)

    def show_independent(self):
        self.owner.tabs.setCurrentWidget(self)
        if not self.ledger_only: self.views.setCurrentIndex(1)

    def edit_parameter(self,item):
        if self.drawing or item.column()!=7:return
        path=self.visible.iloc[item.row()].path
        row=next((i for i,(p,_) in enumerate(self.owner.rows) if p==path),None)
        if row is None:return
        original=self.owner.table.item(row,1).text()
        try:
            self.owner.table.item(row,1).setText(item.text())
            self.owner.values() # 类型、允许范围及关联约束同主参数表
        except Exception as exc:
            self.owner.table.item(row,1).setText(original)
            self.drawing=True;item.setText(original);self.drawing=False
            QMessageBox.warning(self,'参数不合法',str(exc));return
        self.edits[path]=item.text()
        self.drawing=True
        for i,r in self.visible.iterrows():
            if r.path==path:self.table.item(i,7).setText(item.text())
        self.drawing=False
        self.info.setText('修改已应用到当前参数，原结果已过期；点击保存为新标签可保留修改。')
        self.mark_stale()
        if self.auto_run.isChecked():self.verify()

    def save_edits(self):
        self.owner.save_tag()

    def mark_stale(self):
        if self.observation is not None:
            if self.observation.data:
                self.observation.set_report_status('参数已修改，当前图表仍为上次回测结果。')
            return
        if self.bundle is not None:
            self.result_stale=True
            self.info.setText('参数已修改：验证结果已过期，请重新验证。')
            self.update_stock_summary()
    def context(self):
        o=self.owner;c=o.values();job=o.current_job() if hasattr(o,'current_job') else deepcopy(o.job_provider() if hasattr(o,'job_provider') else o.job)
        if hasattr(o,'job') and job.strategy_key!=o.job.strategy_key:
            raise ValueError('主窗口策略已改变，请重新打开对应策略分析窗口')
        from .single_stock_analysis import prepare_job
        return prepare_job(job,c)

    def import_parameters(self):
        path,_=QFileDialog.getOpenFileName(self,'载入训练模型、训练配置或寻优参数','','JSON (*.json)')
        if not path:return
        try:
            from .single_stock_analysis import load_parameter_source
            c,state,label=load_parameter_source(path,self.owner.job.strategy_key,self.owner.values())
            self.owner.defaults(c)
            self.owner.restore_search_editor(state)
            self.mark_stale()
            self.source_label.setText('已载入：'+path+' | '+label)
        except Exception as exc:QMessageBox.warning(self,'载入失败',str(exc))

    def use_best(self):
        c=getattr(self.owner,'best_config',None)
        if c is None:
            QMessageBox.information(self,'尚无结果','请先完成寻参，或从窗口顶部选择历史参数标签。');return
        self.owner.defaults(c);self.mark_stale()
        self.source_label.setText('参数来源：本次寻优最佳参数；运行使用当前表格值')

    def launch(self,pool):
        try:
            if self.worker and self.worker.isRunning():raise ValueError('单股验证任务正在运行')
            if self.owner.worker and self.owner.worker.isRunning():raise ValueError('请先停止现有回测/寻优任务')
            job,c=self.context()
            job.analysis_parameter_label=self.owner.tags.currentText() if hasattr(self.owner,'tags') else ''
            job.analysis_search_editor=self.owner.search_editor_state() if hasattr(self.owner,'search_editor_state') else {}
            if not pool and self.symbol.currentText() not in [self.symbol.itemText(i) for i in range(self.symbol.count())]:raise ValueError('请选择当前股票池中的代码')
            if not pool:
                selected=self.symbol.currentText()
                if not selected.startswith(('000','001','002','003','600','601','603','605')):raise ValueError('当前撮合仅支持沪深主板；该股票已列出，但尚不支持回测')
                job.single_stock_symbol=selected
            self.worker=StockWorker(job,c,pool);self.worker.progress.connect(self.info.setText);self.worker.done.connect(self.finished);self.worker.start()
            self.info.setText(f'{job.market_data_source} | {job.start_date}～{job.end_date} | 正在'+('读取股票池' if pool else '回测选中股票及必要的基准行情'))
        except Exception as exc:QMessageBox.warning(self,'单股验证',str(exc))
    def refresh(self):self.launch(True)
    def verify(self):
        if self.ledger_only: return
        if self.observation is not None: self.observation.launch()
        else: self.launch(False)
    def stop(self):
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption()
            label = self.observation.status if self.observation is not None else self.info
            label.setText('正在停止，请等待当前数据读取完成')
    def finished(self,result):
        if 'error' in result:self.info.setText(result['error']);return
        if 'codes' in result:
            self.symbol.clear();self.symbol.addItems(result['codes']);self.info.setText(f'当前输入股票池 {len(result["codes"])} 只（包含未成交股票）');return
        self.bundle=result['bundle'];self.config=result['config']
        try:self.result_stale=self.config!=self.owner.values()
        except (ValueError,TypeError):self.result_stale=True
        self.source_label.setText('本次结果参数：'+self.owner.identity(self.config) if hasattr(self.owner,'identity') else '本次结果参数快照')
        self.source_label.setToolTip(self.bundle.get('snapshot_path',''))
        if self.symbol.currentText() not in self.bundle['codes']:self.info.setText('所选代码已不在当前股票池，请刷新');return
        self.render()
    def render(self,*args):
        if self.bundle is None or self.symbol.currentText() not in self.bundle['codes']:return
        if self.bundle.get('strategy_key') in ('S000004','S000005','S000006','S000007','ES000007'):
            self.render_ma();return
        self.detail,f=diagnose_symbol(self.bundle,self.symbol.currentText(),self.config)
        f=f.sort_values('datetime').copy()
        # Display on the forecast date using only that day's known close.
        # The model label itself is Open(t+H+1)/Open(t+1)-1, not close-to-close.
        reference=f.close*(1+f.predicted_mean)
        f['prediction_reference_price']=reference.where(
            np.isfinite(reference)&np.isfinite(f.predicted_mean)&(f.close>0)&(reference>0))
        self.chart_data=f
        previous=self.date_selector.currentText()
        dates=sorted(pd.to_datetime(self.detail['date']).dt.strftime('%Y-%m-%d').unique()) if not self.detail.empty else []
        self.date_selector.blockSignals(True);self.date_selector.clear();self.date_selector.addItems(dates)
        self.date_selector.setCurrentIndex(dates.index(previous) if previous in dates else len(dates)-1)
        self.date_selector.blockSignals(False)
        trades=self.bundle['trades'];trades=trades[trades.vt_symbol==self.symbol.currentText()] if not trades.empty else trades
        self.info.setText(f'{self.symbol.currentText()}：行情{len(f)}日，有效预测{f.predicted_mean.notna().sum()}日，合格买入信号{((f.score>0)&f.universe).sum()}日，成交{len(trades)}笔。双击条件跳转参数；上游无效显示无法计算。')
        self.figure.clear();self.date_lines=[]
        axes=self.figure.subplots(3,1,sharex=True,gridspec_kw={'height_ratios':self.chart_heights.ratios})
        self.axes=axes
        self.figure.subplots_adjust(left=.065,right=.985,top=.94,bottom=.09,hspace=.42)
        self.chart_heights.attach(axes)
        from matplotlib.font_manager import FontProperties
        font=FontProperties(family='Microsoft YaHei')
        for ax,title in zip(axes,['日K线 · 红涨绿跌','买入评分 B','卖出评分 S']):
            ax.set_title(title,loc='left',fontproperties=font,fontsize=10,color='#334155')
            ax.set_facecolor('white');ax.grid(True,color='#e2e8f0',linewidth=.6)
            ax.tick_params(axis='both',labelsize=8,colors='#64748b')
            ax.tick_params(axis='x',labelbottom=True)
            for spine in ax.spines.values():spine.set_color('#cbd5e1')
        axes[0].set_ylabel('Price',fontsize=9)
        locator=AutoDateLocator(minticks=5,maxticks=12,interval_multiples=True)
        axes[0].xaxis.set_major_locator(locator)
        axes[0].xaxis.set_major_formatter(DateFormatter('%Y-%m-%d'))
        from matplotlib.dates import date2num
        from matplotlib.patches import Rectangle
        for r in f.itertuples():
            if pd.isna(r.open) or pd.isna(r.close):continue
            x=date2num(r.datetime);color='#ef4444' if r.close>=r.open else '#16a085'
            axes[0].vlines(x,r.low,r.high,color=color,linewidth=.7)
            axes[0].add_patch(Rectangle((x-.3,min(r.open,r.close)),.6,max(abs(r.close-r.open),.001),color=color))
        axes[0].xaxis_date()
        horizon=self.config.get('model',{}).get('horizon','H')
        axes[0].plot(f.datetime,f.prediction_reference_price,color='#7c3aed',linewidth=1.6,
                     label=f'预测参考价（{horizon}交易日收益换算）',zorder=4)
        axes[0].set_title('日K线 · 红涨绿跌 | 紫线：当日收盘价 × (1 + μ)',
                          loc='left',fontproperties=font,fontsize=10,color='#334155')
        self.canvas.setToolTip(f'紫线为预测当日的参考价：当日收盘价 × (1 + 预测毛收益 μ)。\n'
                              f'模型预测下一交易日开盘至其后 {horizon} 个交易日开盘的收益；'
                              '参考价不等于次日或目标日的精确股价预测。缺失或无效预测断线显示。')
        if not trades.empty:
            for side,marker,color,label,offset in [('BUY','^','#dc2626','买入',-24),('SELL','v','#059669','卖出',24)]:
                t=trades[trades.side==side]
                if t.empty:continue
                axes[0].scatter(t.datetime,t.price,marker=marker,s=100,color=color,edgecolors='white',linewidths=.8,zorder=6,label=side)
                for trade in t.itertuples():
                    axes[0].annotate(label,xy=(date2num(trade.datetime),trade.price),xytext=(0,offset),textcoords='offset points',ha='center',va='center',fontproperties=font,fontsize=9,color=color,bbox=dict(boxstyle='round,pad=.2',fc='white',ec=color,alpha=.9),arrowprops=dict(arrowstyle='-',color=color),zorder=7)
        axes[1].plot(f.datetime,f.score+self.config['decision']['buy_threshold']);axes[1].axhline(self.config['decision']['buy_threshold'],color='red');axes[1].set_ylabel('Buy B')
        pos=self.bundle['positions']
        if not pos.empty:
            p=pos[pos.vt_symbol==self.symbol.currentText()];axes[0].plot(p.datetime,p.entry*(1-self.config['risk']['stop_loss_pct']),label='Stop');axes[0].plot(p.datetime,p.highest_close*(1-self.config['risk']['trailing_drawdown_pct']),label='Trailing');axes[2].plot(p.datetime,p.sell_objective);axes[2].axhline(self.config['decision']['sell_threshold'],color='red')
        axes[2].set_ylabel('Sell S')
        if axes[0].get_legend_handles_labels()[0]:axes[0].legend(loc='upper left',prop=font,frameon=False)
        if pos.empty or pos[pos.vt_symbol==self.symbol.currentText()].empty:
            axes[2].text(.5,.5,'该区间无持仓，暂无卖出评分',transform=axes[2].transAxes,ha='center',fontproperties=font,color='#94a3b8')
        self.toolbar.update()
        self.change_date()
        self.focus_date()
    def render_ma(self):
        if self.bundle.get('strategy_key') in ('S000005', 'S000006','S000007','ES000007'):
            from quant.report.armed_breakout_diagnostics import diagnose_symbol as diagnose_ma
        else:
            from quant.report.ma_breakout_diagnostics import diagnose_symbol as diagnose_ma
        from matplotlib.font_manager import FontProperties
        from matplotlib.patches import Rectangle
        self.detail,f=diagnose_ma(self.bundle,self.symbol.currentText(),self.config)
        self.chart_data=f
        previous=self.date_selector.currentText()
        dates=pd.to_datetime(f.datetime).dt.strftime('%Y-%m-%d').tolist()
        self.date_selector.blockSignals(True);self.date_selector.clear();self.date_selector.addItems(dates)
        self.date_selector.setCurrentIndex(dates.index(previous) if previous in dates else len(dates)-1)
        self.date_selector.blockSignals(False)
        self.figure.clear();self.date_lines=[]
        if len(self.chart_heights.ratios)!=2:
            self.chart_heights.ratios=[3,1]
        self.axes=self.figure.subplots(2,1,sharex=True,gridspec_kw={'height_ratios':self.chart_heights.ratios})
        self.figure.subplots_adjust(left=.075,right=.985,top=.94,bottom=.09,hspace=.42)
        self.chart_heights.attach(self.axes)
        font=FontProperties(family='Microsoft YaHei')
        for ax,title in zip(self.axes,['日K线与均线 · 实际买卖标记','成交量 · 红涨绿跌']):
            ax.set_title(title,loc='left',fontproperties=font,fontsize=10)
            ax.grid(True,color='#e2e8f0',linewidth=.6)
        for r in f.itertuples():
            if pd.isna(r.open) or pd.isna(r.close):continue
            x=date2num(r.datetime);color='#ef4444' if r.close>=r.open else '#16a085'
            self.axes[0].vlines(x,getattr(r,'low',min(r.open,r.close)),getattr(r,'high',max(r.open,r.close)),color=color,linewidth=.7)
            self.axes[0].add_patch(Rectangle((x-.3,min(r.open,r.close)),.6,max(abs(r.close-r.open),.001),color=color))
        self.axes[0].plot(f.datetime,f.ma,label=f"买入均线 {self.config['ma_window']} 日",color='#7c3aed')
        self.axes[0].plot(f.datetime,f.sell_ma,label=f"卖出均线 {self.config.get('sell_ma_window',self.config['ma_window'])} 日",color='#f59e0b',linestyle='--')
        trades=self.bundle['trades']
        trades=trades[trades.vt_symbol==self.symbol.currentText()] if not trades.empty else trades
        for side,marker,color,label in [('BUY','^','#dc2626','买入'),('SELL','v','#059669','卖出')]:
            t=trades[trades.side==side]
            if t.empty:continue
            self.axes[0].scatter(t.datetime,t.price,marker=marker,s=90,color=color,zorder=6,label=label)
        if self.bundle.get('strategy_key') in ('S000005', 'S000006','S000007','ES000007'):
            self.axes[0].plot(f.datetime, f.prior_high*(1+self.config['breakout_buffer']), color='#64748b', linestyle=':', label='前高突破门槛')
        self.axes[0].legend(prop=font,loc='upper left')
        volume=pd.to_numeric(f.get('volume',pd.Series(index=f.index,dtype=float)),errors='coerce')
        valid=np.isfinite(volume)&(volume>=0)
        colors=np.where(f.close>=f.open,'#ef4444','#16a085')
        self.axes[1].bar(f.loc[valid,'datetime'],volume[valid],width=.6,color=colors[valid],linewidth=0)
        units=set(f['volume_unit'].dropna()) if 'volume_unit' in f else set()
        unit={'lots':'手','shares':'股'}.get(next(iter(units)),'行情源单位') if len(units)==1 else '行情源单位'
        self.axes[1].set_ylabel(unit,fontproperties=font)
        self.axes[1].set_ylim(bottom=0)
        self.axes[1].ticklabel_format(axis='y',style='sci',scilimits=(0,4))
        if not valid.any():
            self.axes[1].text(.5,.5,'暂无有效成交量',transform=self.axes[1].transAxes,ha='center',fontproperties=font)
        self.axes[0].xaxis.set_major_locator(AutoDateLocator(minticks=5,maxticks=12))
        self.axes[0].xaxis.set_major_formatter(DateFormatter('%Y-%m-%d'))
        self.canvas.setToolTip('均线和交叉信号按收盘计算；买卖标记来自实际成交。信号不保证下一日成交。')
        self.info.setText(f'{self.symbol.currentText()}：行情 {len(f)} 日，上穿 {int(f.buy.sum())} 次，下穿 {int(f.sell.sum())} 次，成交 {len(trades)} 笔。保留最多持股数 {self.config.get("max_positions", "不限")}，单股预算不自动改为满仓。')
        if self.bundle.get('strategy_key') in ('S000005', 'S000006','S000007','ES000007'):
            self.info.setText(f'{self.symbol.currentText()}：行情 {len(f)} 日，上穿 {int(f.cross_up.sum())} 次，资格有效 {int(f.armed.sum())} 日，量价买入信号 {int(f.buy.sum())} 次，成交 {len(trades)} 笔。信号不等于成交；持仓不加仓。')
            self.canvas.setToolTip('S5：A资格有效 AND 放量突破 AND 均线上行 AND 强势收盘；收盘确认后下一市场交易日尝试买入。点线为前高突破门槛，三角为实际成交。')
        self.toolbar.update();self.change_date();self.focus_date()

    def render_table(self,*args):
        if not hasattr(self,'detail'):return
        from .strategy_analysis_dialog import AMOUNT_PATH, display_value
        d=self.detail
        if not d.empty:d=d[pd.to_datetime(d.date).dt.strftime('%Y-%m-%d')==self.date_selector.currentText()]
        if not d.empty and self.filter.currentIndex()==1:d=d[d.result.isin(['不满足','无法计算'])]
        if not d.empty and self.filter.currentIndex()==2:d=d[d.condition.str.contains('卖出|止损|持有|退出|预测缺失')]
        self.drawing=True
        self.visible=d.reset_index(drop=True);self.table.setRowCount(len(d))
        for row,record in enumerate(d.to_dict('records')):
            display,note=display_diagnostic(record,self.config,self.bundle.get('diagnostics',[]),self.symbol.currentText())
            values=[display[key] for key in ('date','condition','actual','required','gap','result','path')]
            for col,v in enumerate(values):
                if values[6]==AMOUNT_PATH:
                    if col==1:v='平均成交额（亿元）'
                    elif col in (2,3,4) and pd.notna(v):v=display_value(AMOUNT_PATH,v)
                item=QTableWidgetItem('—' if pd.isna(v) else (pd.Timestamp(v).strftime('%Y-%m-%d') if col==0 else str(v)));item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable);self.table.setItem(row,col,item)
                if note:item.setToolTip(note)
            path=values[6];item=QTableWidgetItem('')
            match=next((i for i,(p,_) in enumerate(self.owner.rows) if p==path),None)
            if match is not None and self.owner.table.item(match,1).flags() & Qt.ItemFlag.ItemIsEditable:
                item.setText(self.owner.table.item(match,1).text())
            else:item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(row,7,item)
        self.drawing=False
        self.table.resizeColumnsToContents()
        self.date_status.setText(f'{self.date_selector.currentText()} · {len(d)} 条诊断')

    def step_date(self,step):
        index=self.date_selector.currentIndex()+step
        if 0<=index<self.date_selector.count():self.date_selector.setCurrentIndex(index)

    def change_date(self,*args):
        self.render_table()
        self.update_stock_summary()
        if hasattr(self.owner,'coefficients'):self.owner.coefficients.refresh()
        if not self.date_selector.currentText() or not hasattr(self,'axes'):return
        date=pd.Timestamp(self.date_selector.currentText())
        for line in getattr(self,'date_lines',[]):
            if line.axes is not None:line.remove()
        self.date_lines=[ax.axvline(date,color='#6366f1',linestyle='--',linewidth=1) for ax in self.axes]
        lo,hi=self.axes[0].get_xlim()
        if not lo<=date2num(date)<=hi:self.focus_date()
        self.canvas.draw_idle()

    def update_stock_summary(self):
        if self.bundle is None or 'features' not in self.bundle:return
        text,explanation=summarize_stock(self.bundle,self.symbol.currentText(),self.date_selector.currentText() or None)
        prefix='【旧参数结果，需重新验证】' if self.result_stale else ''
        self.profit_label.setText(prefix+text)
        self.profit_label.setToolTip('按实际成交价扣除已发生买卖费用，未平仓按区间最后有效收盘价估值；未扣假设清仓费用。收益率分母为本次单股验证初始资金。')
        self.exit_label.setText(prefix+explanation)

    def set_chart_limits(self,lo,hi):
        if not hasattr(self,'chart_data') or self.chart_data.empty:return
        f=self.chart_data
        start=date2num(pd.Timestamp(f.datetime.min()))-1
        end=date2num(pd.Timestamp(f.datetime.max()))+1
        width=min(max(hi-lo,3),end-start)
        lo=max(start,min(lo,end-width));hi=lo+width
        self.axes[0].set_xlim(lo,hi)
        visible=f[(date2num(pd.to_datetime(f.datetime))>=lo)&(date2num(pd.to_datetime(f.datetime))<=hi)]
        if not visible.empty:
            low,high=visible.low.min(),visible.high.max()
            reference=visible.get('ma' if self.bundle.get('strategy_key') in ('S000004','S000005','S000006','S000007','ES000007') else 'prediction_reference_price',pd.Series(dtype=float)).dropna()
            if not reference.empty:
                low=min(low,reference.min());high=max(high,reference.max())
            if pd.notna(low) and pd.notna(high):
                pad=max((high-low)*.1,.01);self.axes[0].set_ylim(low-pad,high+pad)
        self.canvas.draw_idle()

    def zoom_chart(self,factor,center=None):
        if not hasattr(self,'axes'):return
        lo,hi=self.axes[0].get_xlim();center=(lo+hi)/2 if center is None else center
        self.set_chart_limits(center+(lo-center)*factor,center+(hi-center)*factor)

    def update_chart_mode(self):
        self.chart_mode_buttons['平移'].setChecked(self.toolbar.mode == 'pan/zoom')
        self.chart_mode_buttons['框选放大'].setChecked(self.toolbar.mode == 'zoom rect')

    def scroll_chart(self,event):
        if event.inaxes in getattr(self,'axes',[]) and event.xdata is not None:
            self.zoom_chart(.8 if event.button=='up' else 1.25,event.xdata)

    def reset_chart(self):
        if hasattr(self,'chart_data') and not self.chart_data.empty:
            self.set_chart_limits(date2num(pd.Timestamp(self.chart_data.datetime.min()))-1,date2num(pd.Timestamp(self.chart_data.datetime.max()))+1)

    def focus_date(self):
        if self.date_selector.currentText():
            center=date2num(pd.Timestamp(self.date_selector.currentText()));self.set_chart_limits(center-40,center+20)

    def click_chart(self,event):
        if self.toolbar.mode or event.button!=1 or event.xdata is None or event.inaxes not in getattr(self,'axes',[]):return
        if not self.date_selector.count():return
        days=[date2num(pd.Timestamp(self.date_selector.itemText(i))) for i in range(self.date_selector.count())]
        index=min(range(len(days)),key=lambda i:abs(days[i]-event.xdata))
        self.date_selector.setCurrentIndex(index)

    def export(self):
        if not hasattr(self,'detail'):return
        path,_=QFileDialog.getSaveFileName(self,'导出单股条件诊断','single_stock_diagnostics.csv','CSV (*.csv)')
        if path:
            from pathlib import Path
            self.detail.to_csv(path,index=False,encoding='utf-8-sig')
            Path(path).with_suffix('.parameters.json').write_text(json.dumps(self.bundle.get('analysis_snapshot',{}),ensure_ascii=False,indent=2),encoding='utf-8')

    def select_date(self,row,col):
        if not hasattr(self,'visible') or row>=len(self.visible):return
        self.date_selector.setCurrentText(pd.Timestamp(self.visible.iloc[row].date).strftime('%Y-%m-%d'))

    def jump(self,row,col):
        if col==7:return
        path=self.visible.iloc[row].path
        for i,(p,_) in enumerate(self.owner.rows):
            if p==path:self.owner.tabs.setCurrentWidget(self.owner.table);self.owner.table.setCurrentCell(i,1);self.owner.table.scrollToItem(self.owner.table.item(i,1));break
