"""独立策略分析窗口：参数快照、标签、回测、结果与规则示意。"""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import hashlib
import json
import math
from decimal import Decimal
from datetime import datetime
from .strategy_analysis_store import ranked_runs, run_return
from PySide6.QtCore import Qt, QThread, Signal, QUrl
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QPushButton,QComboBox,QTableWidget,QTableWidgetItem,QTextBrowser,QTabWidget,QInputDialog,QMessageBox,QFileDialog,QSplitter)
from InnerStrategy.strategies.daily_accumulation_follow_strategy import DailyAccumulationFollowStrategy
from InnerStrategy.strategies.unified_score_strategy import default_config
from PySide6.QtWidgets import QSpinBox, QLabel
from .parameter_search import ALGORITHMS

STORE = Path(__file__).resolve().parents[1]/'Config'/'strategy_analysis'
# 参数的说明与搜索范围；范围用于生成搜索任务，不会自动替换当前值。
META = {
 'training_fraction':('可用已完成标签历史日期的训练比例；0.8=80%，自动取最近数据',.1,1.),
 'buy_threshold':('买入净收益门槛；0.005=0.5%，越大买入越少',0.,.03),
 'sell_threshold':('卖出评分门槛；越大普通卖出越难触发',0.,.03),
 'buy_uncertainty_weight':('买入分歧惩罚倍数；越大越谨慎',0.,3.),
 'sell_uncertainty_weight':('卖出分歧惩罚倍数；越大越容易退出',0.,3.),
 'stop_loss_pct':('相对入场价止损比例；0.08=8%，非保证损失上限',.02,.15),
 'trailing_drawdown_pct':('相对持仓最高收盘价回撤比例',.03,.20),
 'max_hold_days':('强制退出持有交易日；入场当天第1天',5,60),
 'max_missing_prediction_days':('连续无预测强制退出交易日',1,10),
 'regularization':('平均残差平方口径岭正则；越大系数收缩越强',.0001,1.),
 'lookback':('模型特征回看交易日',10,60),'horizon':('未来收益预测周期（交易日）；不是强制持有天数',3,30),
 'train_days':('滚动训练窗口交易日',252,1008),'min_train_dates':('最少训练日期数',60,252),'min_samples':('最少训练样本行数',100,5000),
 'refit_days':('重训间隔交易日',5,60),'alpha':('岭回归正则强度；抑制系数波动',1.,100.),
 'ensemble_size':('日期块重采样模型数量',2,30),'block_days':('重采样连续日期块长度',5,60),
 'seed':('模型重采样随机种子',0,10000),'kappa':('模型分歧惩罚系数',0.,3.),'margin':('额外净收益门槛；0.002=0.2%',0.,.02),
 'risk_atr':('仓位预算ATR倍数；本模型不作为止损触发线',1.,4.),
 'window':('量价回看窗口；低点比较使用两个半窗口',10,60),
 'atr_window':('ATR波动窗口',10,40), 'up_down_days_min':('上涨/下跌日各至少样本数',2,8),
 'listing_days_min':('上市交易日下限',60,250),'complete_history_days':('连续完整行情天数',60,120),
 'mean_amount_20_min':('前期平均成交额最低值（亿）',2e7,5e8),
 'U_min':('上涨日均量/下跌日均量下限',1,2),'A_min':('成交量加权收盘强度下限',0,.4),
 'L_min':('低点抬升ATR倍数下限',0,1),'M_strict_min':('相对基准收益严格下限',0,.1),
 'score_min':('截面综合得分下限',50,95),'trend_ma':('趋势均线天数',20,120),
 'max_positions':('最多同时持股数量',1,20),'weight_max':('单股资金占比上限',.05,.3),
 'risk_per_trade':('单笔初始风险/净值',.002,.01),'risk_total_max':('组合风险/净值上限',.01,.06),
 'max_age':('最大持有交易日',15,60),'partial_exit_fraction':('第一目标减仓比例',.25,.75),
 'schedule':('分阶段截止日、ATR倍数和TP1/TP2的R倍数',None,None),
 'profit_floor_r':('浮盈触发R倍数及对应保护R倍数',None,None),
}

AMOUNT_PATH = 'universe.mean_amount_20_min'


def display_value(path, value):
    """金额仅在GUI使用亿元；历史标签和引擎仍以元存储。"""
    return float(Decimal(str(value))/Decimal('100000000')) if path == AMOUNT_PATH else value


def internal_value(path, value):
    if path != AMOUNT_PATH:
        return value
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('成交额必须为有限数值（亿）')
    yuan = Decimal(str(value))*Decimal('100000000')
    if yuan != yuan.to_integral_value():
        raise ValueError('成交额换算后必须为整数元')
    return int(yuan)


def flatten(config,prefix=''):
    for key,value in config.items():
        path=f'{prefix}.{key}' if prefix else key
        if isinstance(value,dict): yield from flatten(value,path)
        else: yield path,value

def assign(config,path,value):
    keys=path.split('.'); node=config
    for key in keys[:-1]: node=node[key]
    node[keys[-1]]=value

from .strategy_parameter_validation import validate

class Worker(QThread):
    done=Signal(object)
    progress=Signal(str)
    def __init__(self,job,parent): super().__init__(parent); self.job=job
    def run(self):
        from BackTest.runner import run_backtest
        try:
            self.job.cancel_check = self.isInterruptionRequested
            self.done.emit(run_backtest(self.job,progress=self.progress.emit))
        except Exception as exc:
            from BackTest.models import BacktestResult
            self.done.emit(BacktestResult(False,str(exc)))

class SearchWorker(QThread):
    trial = Signal(object, object, object)
    progress = Signal(str)
    summary = Signal(object)

    def __init__(self, job, base, space, algorithm, budget, seed, parent):
        super().__init__(parent)
        self.job, self.base, self.space = deepcopy(job), deepcopy(base), deepcopy(space)
        self.algorithm, self.budget, self.seed = algorithm, budget, seed
        self.study_id = datetime.now().strftime('SEARCH-%Y%m%d-%H%M%S-%f')

    def run(self):
        from BackTest.engines.vector_engine import VectorBacktestEngine
        from .search_checkpoint import SearchCheckpoint
        best, score, completed = None, None, 0
        diagnostics = {}
        checkpoint = None
        try:
            checkpoint = SearchCheckpoint(STORE/'S000004' if self.job.strategy_key=='S000004' else STORE,self.job,self.base,self.space,self.algorithm,self.seed)
            self.study_id = checkpoint.state['study_id']
            completed = checkpoint.state['completed']
            best,score = checkpoint.state['best'],checkpoint.state['score']
            checkpoint.save()
            if completed:
                self.progress.emit(f'恢复寻参断点：已完成 {completed} 组；从第 {completed+1} 组继续（总预算 {self.budget}）。')
            sampler = ALGORITHMS[self.algorithm][1]
            # 同种子重放只重建采样序列，不重复执行已完成的回测。
            for index,config in enumerate(sampler(self.base,self.space,self.budget,self.seed,validate,self.isInterruptionRequested,diagnostics=diagnostics)):
                if self.isInterruptionRequested(): break
                if index < completed: continue
                self.progress.emit(f'寻参 {index+1}/{self.budget}：运行当前组合')
                params = config if self.job.strategy_key=='S000004' else {**self.job.effective_strategy_params(), 'strategy_config':config}
                job = replace(self.job, backtest_mode='vector', strategy_params=params)
                job.cancel_check = self.isInterruptionRequested
                result = VectorBacktestEngine().run(job, progress=self.progress.emit)
                # 中断中的组合保留当前位置，下次重跑本组，不能计作完成。
                if not result.ok and (self.isInterruptionRequested() or '已停止' in result.message):
                    break
                value = run_return(dict(status='成功' if result.ok else '失败',path=result.excel_path or '',message=result.message))
                if value is not None and not math.isfinite(value): value=None
                checkpoint.commit(config,result,value)
                completed=checkpoint.state['completed']
                best,score=checkpoint.state['best'],checkpoint.state['score']
                metadata = dict(study_id=self.study_id, trial_index=index+1, algorithm=self.algorithm, seed=self.seed, search_space=self.space, objective='同区间扣费总收益最大')
                self.trial.emit(config,result,metadata)
                if self.isInterruptionRequested(): break
        except Exception as exc:
            self.progress.emit('寻参错误：'+str(exc))
        if self.isInterruptionRequested(): diagnostics['outcome']='cancelled'
        labels={'infeasible':'范围已穷举，无合法组合，已跳过本次任务',
                'exhausted':'合法组合已遍历完成', 'attempt_limit':'达到随机尝试上限；未抽中不代表范围无解',
                'budget_reached':'已达到试验组数', 'cancelled':'已停止'}
        self.progress.emit('采样诊断：'+labels.get(diagnostics.get('outcome'),'采样结束'))
        self.progress.emit(f"尝试 {diagnostics.get('attempts',0)} 次，合法 {diagnostics.get('accepted',0)} 组，重复 {diagnostics.get('duplicates',0)} 次。约束按首个失败原因计数；续跑包含序列重放。")
        for reason,count in diagnostics.get('rejected',{}).items():
            self.progress.emit(f'跳过 {count} 组：{reason}')
        if checkpoint is not None:
            checkpoint.state['sampling_diagnostics']=diagnostics
            checkpoint.save()
        self.summary.emit(dict(config=best, score=score, completed=completed, stopped=self.isInterruptionRequested(), diagnostics=diagnostics))


class StrategyAnalysisDialog(QDialog):
    run_started = Signal(object)
    run_progress = Signal(str)
    run_completed = Signal(object, object)
    def __init__(self,job,parent=None):
        super().__init__(parent); self.job=deepcopy(job); self.worker=None; self.rows=[]; self.runs=[]
        self.store = STORE/'S000004' if job.strategy_key=='S000004' else STORE
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)
        self.setFont(QFont('Microsoft YaHei', 10))
        self.setWindowTitle('策略分析 · '+job.strategy_key); self.resize(1250,820)
        layout=QVBoxLayout(self); bar=QHBoxLayout(); layout.addLayout(bar)
        self.tags=QComboBox(); bar.addWidget(self.tags)
        for label,callback in [('保存为新标签',self.save_tag),('删除选中参数',self.delete_tag),('恢复默认',self.defaults),('解除模型绑定',self.detach_model),('校验参数',self.check),('运行回测',self.run_backtest),('停止回测',self.stop_backtest),('导出寻参配置',self.export),('打开选中报告',self.open_report)]:
            b=QPushButton(label); b.clicked.connect(callback); bar.addWidget(b)
            if label=='解除模型绑定' and job.strategy_key=='S000004': b.hide()
            if label=='运行回测': self.run_button=b
            if label=='停止回测': self.stop_button=b; b.setEnabled(False)
        self.parameter_status=QLabel('当前为默认参数；运行使用表格当前值，修改后可保存为新标签。');layout.addWidget(self.parameter_status)
        self._loading_tag=False
        self._parameters_dirty=False
        searchbar=QHBoxLayout(); layout.addLayout(searchbar)
        searchbar.addWidget(QLabel('寻参算法'))
        self.search_algorithm=QComboBox()
        for key,(name,_) in ALGORITHMS.items(): self.search_algorithm.addItem(name,key)
        searchbar.addWidget(self.search_algorithm)
        searchbar.addWidget(QLabel('最多试验组数'))
        self.search_budget=QSpinBox(); self.search_budget.setRange(1,10000); self.search_budget.setValue(20); searchbar.addWidget(self.search_budget)
        searchbar.addWidget(QLabel('随机种子'))
        self.search_seed=QSpinBox(); self.search_seed.setRange(0,2147483647); self.search_seed.setValue(42); searchbar.addWidget(self.search_seed)
        self.search_button=QPushButton('寻找最优参数'); self.search_button.clicked.connect(self.start_search); searchbar.addWidget(self.search_button)
        self.search_stop=QPushButton('停止寻参'); self.search_stop.setEnabled(False); self.search_stop.clicked.connect(self.stop_backtest); searchbar.addWidget(self.search_stop)
        self.best_button=QPushButton('载入本次最佳参数'); self.best_button.setEnabled(False); self.best_button.clicked.connect(self.load_best); searchbar.addWidget(self.best_button)
        self.search_status=QLabel('目标：当前区间扣费总收益最大（样本内）'); layout.addWidget(self.search_status)
        self.tabs=QTabWidget(); layout.addWidget(self.tabs)
        self.table=QTableWidget(0,7); self.table.setHorizontalHeaderLabels(['参数路径','当前值(JSON)','含义','允许下限','允许上限','步长','参与搜索'])
        from .parameter_bounds import RangeDelegate
        self.table.setItemDelegate(RangeDelegate(self.table))
        self.tabs.addTab(self.table,'参数与搜索范围')
        self.help=QTextBrowser(); self.tabs.addTab(self.help,'交易规则与示意')
        self.results=QTableWidget(0,5); self.results.setHorizontalHeaderLabels(['运行时间','参数ID','状态','收益与诊断','报告路径']); self.tabs.addTab(self.results,'参数组收益比较')
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        self.figure=Figure(); self.canvas=FigureCanvasQTAgg(self.figure)
        self.tabs.addTab(self.canvas,'参数序号—收益')
        self.log=QTextBrowser(); self.tabs.addTab(self.log,'运行日志')
        self.table.itemSelectionChanged.connect(self.show_help)
        from .single_stock_widget import SingleStockWidget
        self.single_stock=SingleStockWidget(self)
        self.tabs.addTab(self.single_stock,'单股分析')
        self.table.itemChanged.connect(lambda *_: self.single_stock.mark_stale())
        if job.strategy_key!='S000004':
            from .model_training_widget import ModelTrainingWidget
            self.training=ModelTrainingWidget(job.strategy_key,self,config_provider=self.values,profit_callback=self.training_profit_search)
            from .model_inspector import ModelInspector
            self.inspector=ModelInspector(self); self.tabs.addTab(self.inspector,'训练结果可视化')
            self.training.model_selected.connect(self.load_training_model)
            self.training.model_ready.connect(self.inspect_model)
            self.tabs.addTab(self.training,'模型训练与恢复')
            from .coefficient_widget import CoefficientWidget
            self.coefficients=CoefficientWidget(self)
            self.tabs.addTab(self.coefficients,'买卖评分与模型系数')
            # 页签右侧常驻，查看训练结果时也能看到当前训练方法。
            self.tabs.setCornerWidget(self.training.method_panel,Qt.Corner.TopRightCorner)
            self.tabs.currentChanged.connect(lambda *_:self.coefficients.refresh() if self.tabs.currentWidget() is self.coefficients else None)
        self.defaults(self.job.effective_strategy_params() if job.strategy_key=='S000004' else None)
        if job.strategy_key not in ('S000003','S000004'):
            self.search_button.setEnabled(False)
            self.table.setEnabled(False); self.log.setText('当前策略使用主窗口参数执行回测；参数编辑与寻参仅支持S000003。')
        self.results.itemSelectionChanged.connect(self.show_run)
        path=self.store/'runs.json'
        if path.exists():
            for record in json.loads(path.read_text(encoding='utf-8')): self.add_result(record)
        self.refresh_tags()
        self.tags.currentIndexChanged.connect(self.load_tag)
        self.table.itemChanged.connect(self.parameters_changed)
        if self.tags.count():self.tags.setCurrentIndex(0)
        self.tags.setToolTip('选择即载入参数及搜索范围；运行使用当前表格。切换标签会替换未保存的修改，请先保存为新标签。')

    def parameters_changed(self,*args):
        if self._loading_tag:return
        self._parameters_dirty=True
        self.parameter_status.setText('已修改，未保存：运行使用表格当前值；保存为新标签可保留修改，原标签不变。')
        index=self.tags.currentIndex()
        if index>=0 and not self.tags.itemText(index).endswith(' · 已修改，未保存'):
            self.tags.setItemText(index,self.tags.itemText(index)+' · 已修改，未保存')

    def inspect_model(self,path):
        self.inspector.open_path(path); self.tabs.setCurrentWidget(self.inspector)

    def detach_model(self):
        c=self.values(); c.pop('trained_model',None); self.defaults(c)
        self.log.append('已解除模型绑定，可修改训练参数；下次回测采用滚动训练。')

    def load_training_model(self,path):
        from quant.research.daily_ridge.trainer import load_model
        m=load_model(path)
        if not m.get('ensemble'): raise ValueError('请使用v3配置重新训练集成模型')
        c=self.values(); c['model']=deepcopy(m['config']['model']); c['trained_model']=path
        self.defaults(c)
        self.log.append('已选择独立训练模型：'+path)
        self.inspect_model(path)

    def defaults(self, config=None):
        if self.job.strategy_key=='S000004':
            from quant.strategy.ma_breakout import SCHEMA
            self.base=SCHEMA.validate(config if isinstance(config,dict) else None)
            definitions={field.name:field for field in SCHEMA.definitions}
        else:
            self.base=deepcopy(config) if isinstance(config,dict) else default_config()
        if 'decision' in self.base and 'training_setup' not in self.base:
            setup=json.loads((Path(__file__).resolve().parents[1]/'configs/research/daily_ridge.json').read_text(encoding='utf-8-sig'))
            self.base['training_setup']={k:v for k,v in setup.items() if k not in ('model','window','horizon','lambdas','strategy_id')}
        self.rows=sorted(((p,v) for p,v in flatten(self.base) if not p.startswith('coefficient_adjustments.')),key=lambda item:item[0])
        if 'decision' in self.base:
            self.rows=[(p,v) for p,v in self.rows if not p.startswith(('features.','filter.','entry.','exit.')) and p!='portfolio.add_positions']
        self.table.setRowCount(len(self.rows))
        for row,(path,value) in enumerate(self.rows):
            key=path.split('.')[-1]; text,lo,hi=META.get(key,(key.replace('_',' '),None,None))
            active=path.split('.')[0] in {'universe','features','filter','entry','portfolio','exit'} and not isinstance(value,bool) and key!='atr_method'
            if 'model' in self.base:
                active=path.split('.')[0] in {'universe','portfolio','model','decision','risk','training_setup'} or path in {'features.atr_window','features.window'}
                if path.split('.')[0] in {'filter','entry','exit'} or path.startswith('features.weights'):
                    text='旧版参数（本模型不使用）'
                if isinstance(value,bool): active=False
            if 'decision' in self.base and path.startswith(('filter.','entry.','exit.','features.')): active=False
            if self.base.get('trained_model') and path.startswith('model.'): active=False
            searchable=active and path not in ('model.seed','model.min_samples','model.min_train_dates')
            if self.job.strategy_key=='S000004':
                field=definitions[path]
                text,lo,hi=field.description or path,field.minimum,field.maximum
                active=True; searchable=field.searchable
            numeric=isinstance(value,(int,float)) and not isinstance(value,bool)
            if numeric and lo is None: lo,hi=(0,max(1,value*2))
            if numeric: lo,hi=min(lo,value),max(hi,value) # 旧标签建议范围必须包含其当前值
            step = 1 if isinstance(value,int) else (.001 if path in ('model.margin','decision.buy_threshold','decision.sell_threshold','model.regularization') else .05)
            if self.job.strategy_key=='S000004': step=definitions[path].step or (1 if isinstance(value,int) else .0001 if path=='commission_rate' else .1)
            vals=[path,json.dumps(display_value(path,value),ensure_ascii=False),text,'' if lo is None else str(display_value(path,lo)),'' if hi is None else str(display_value(path,hi)),str(display_value(path,step)),'']
            for col,val in enumerate(vals):
                item=QTableWidgetItem(val)
                if col in (0,2) or (col==1 and not active): item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if col==6:
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable if searchable and numeric else Qt.ItemFlag.NoItemFlags); item.setCheckState(Qt.CheckState.Unchecked)
                self.table.setItem(row,col,item)
        for col,width in enumerate((260,220,300,90,90,70,85)):
            self.table.setColumnWidth(col,width)
        self.show_help()
        if hasattr(self,'coefficients'):self.coefficients.sync()

    def values(self):
        c=deepcopy(self.base)
        for row,(path,old) in enumerate(self.rows):
            val=internal_value(path,json.loads(self.table.item(row,1).text()))
            if type(val)!=type(old) and not (isinstance(old,float) and type(val) in (float,int)): raise ValueError(path+' 类型不匹配')
            if type(val) in (int,float):
                from .parameter_bounds import check_bounds
                low,high,step=[internal_value(path,float(self.table.item(row,i).text())) for i in (3,4,5)]
                check_bounds(val,low,high,step,path)
            assign(c,path,val)
        validate(c); return c

    def check(self):
        try: self.values(); QMessageBox.information(self,'参数校验','校验通过')
        except Exception as exc: QMessageBox.warning(self,'参数错误',str(exc))

    def refresh_tags(self):
        selected_key=self.tags.currentData(Qt.ItemDataRole.UserRole+2)
        self.tags.blockSignals(True)
        self.tags.clear(); self.store.mkdir(parents=True,exist_ok=True)
        ranked=ranked_runs(self.runs)
        ids=list(dict.fromkeys(r['id'] for r in self.runs))
        known=set()
        for i,r in enumerate(ranked,1):
            known.add(r['id'])
            self.tags.addItem(f"{'最优 ' if i==1 else ''}参数{ids.index(r['id'])+1} · {r['id']} | 收益 {r['total_return']:.2%}", r['config'])
            self.tags.setItemData(self.tags.count()-1,'run:'+r['id'],Qt.ItemDataRole.UserRole+2)
        for path in sorted(self.store.glob('PS-*.json')):
            data=json.loads(path.read_text(encoding='utf-8'))
            self.tags.addItem(data['name']+' | '+data['id'],data['config'])
            self.tags.setItemData(self.tags.count()-1,data.get('search_editor',{}),Qt.ItemDataRole.UserRole+1)
            self.tags.setItemData(self.tags.count()-1,str(path),Qt.ItemDataRole.UserRole+2)
        if selected_key is not None:
            index=self.tags.findData(selected_key,Qt.ItemDataRole.UserRole+2)
            self.tags.setCurrentIndex(index)
        else:
            self.tags.setCurrentIndex(-1)
        self.tags.blockSignals(False)
        if self._parameters_dirty:self.parameters_changed()
        ax=self.figure.clear(); ax=self.figure.add_subplot(111)
        # 序号按参数首次出现顺序稳定编号；下拉排序变化不会改变横坐标。
        ids=list(dict.fromkeys(r['id'] for r in self.runs))
        points=sorted((ids.index(r['id'])+1,r['total_return']*100) for r in ranked)
        ax.plot([x for x,y in points],[y for x,y in points],'o-')
        ax.set_xlabel('参数序号',fontfamily='Microsoft YaHei'); ax.set_ylabel('总收益率 (%)',fontfamily='Microsoft YaHei')
        ax.axhline(0,color='gray',linewidth=.7); ax.grid(alpha=.2)
        if points: ax.set_xticks([x for x,y in points])
        ax.set_title('每组参数最高成功回测收益（历史不同环境）',fontfamily='Microsoft YaHei')
        self.figure.tight_layout(); self.canvas.draw_idle()

    def search_editor_state(self):
        # 保存所有行，包括未勾选的范围；当前值与搜索范围独立。
        return {path:dict(low=self.table.item(row,3).text(),high=self.table.item(row,4).text(),step=self.table.item(row,5).text(),selected=self.table.item(row,6).checkState()==Qt.CheckState.Checked) for row,(path,_) in enumerate(self.rows)}

    def restore_search_editor(self,state):
        for row,(path,_) in enumerate(self.rows):
            item=state.get(path)
            if not item: continue
            for col,key in ((3,'low'),(4,'high'),(5,'step')):
                if key in item: self.table.item(row,col).setText(str(item[key]))
            if self.table.item(row,6).flags() & Qt.ItemFlag.ItemIsEnabled:
                self.table.item(row,6).setCheckState(Qt.CheckState.Checked if item.get('selected',False) else Qt.CheckState.Unchecked)

    def save_tag(self):
        try:
            c=self.values()
            stamp=datetime.now().strftime('%Y%m%d-%H%M%S-%f')
            name=f'参数标签-{stamp}'
            ident=self.identity(c); path=self.store/(ident+'-'+stamp+'.json')
            path.write_text(json.dumps(dict(name=name,id=ident,config=c,search_editor=self.search_editor_state(),search_editor_version=1),ensure_ascii=False,indent=2),encoding='utf-8')
            self.refresh_tags()
            index=self.tags.findData(str(path),Qt.ItemDataRole.UserRole+2)
            if index>=0:
                self.tags.setCurrentIndex(index)
                self.load_tag()
        except Exception as exc: QMessageBox.warning(self,'保存失败',str(exc))

    def delete_tag(self):
        """以参数ID删除，包含同值组合的别名，避免被收益排行重新带回。"""
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self,'正在运行','请先停止并等待回测或寻参结束，再删除参数。')
            return
        config = self.tags.currentData()
        if not config:
            return
        ident = self.identity(config)
        answer = QMessageBox.question(self,'删除选中参数',
            f'删除 {self.tags.currentText()}？\n\n将删除该参数组合的所有本地标签JSON及关联收益记录（包括同参数的其他标签名）。\n历史Excel报告保留。',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            from .strategy_analysis_store import delete_parameter_set
            remaining, files, records = delete_parameter_set(ident, self.store)
            self.results.setRowCount(0)
            self.runs=[]
            for record in remaining:
                self.add_result(record)
            if getattr(self,'best_config',None) and self.identity(self.best_config)==ident:
                self.best_config=None
                self.best_button.setEnabled(False)
            self.refresh_tags()
            if self.tags.count():
                if self.tags.currentIndex()<0:self.tags.setCurrentIndex(0)
                self.load_tag()
            else:
                self.defaults()
            self.log.append(f'已删除 {ident}：{files} 个参数文件、{records} 条收益记录；历史报告保留。')
        except Exception as exc:
            QMessageBox.warning(self,'删除失败',str(exc))

    def load_tag(self,*args):
        if not self.tags.currentData():return
        c=self.tags.currentData()
        state=self.tags.currentData(Qt.ItemDataRole.UserRole+1) or {}
        self._loading_tag=True
        try:
            self.defaults(c)
            self.restore_search_editor(state)
        finally:
            self._loading_tag=False
        self._parameters_dirty=False
        for index in range(self.tags.count()):
            self.tags.setItemText(index,self.tags.itemText(index).removesuffix(' · 已修改，未保存'))
        self.parameter_status.setText('已应用：'+self.tags.currentText()+'；运行使用表格当前值。')
        if hasattr(self,'single_stock'): self.single_stock.mark_stale()
        if not state:self.log.append('此历史标签未保存搜索范围，已显示默认建议范围；修改后保存为新标签即可保留。')

    def identity(self,c): return 'PS-'+self.job.strategy_key+'-'+hashlib.sha256(json.dumps(c,sort_keys=True).encode()).hexdigest()[:16]

    def export(self):
        try:
            c=self.values(); space={}
            for row,(path,_) in enumerate(self.rows):
                if self.table.item(row,6).checkState()==Qt.CheckState.Checked:
                    lo,hi,step=[internal_value(path,float(self.table.item(row,i).text())) for i in (3,4,5)]
                    if lo>hi or step<=0: raise ValueError(path+' 搜索范围/步长错误')
                    space[path]=dict(low=lo,high=hi,step=step)
            path,_=QFileDialog.getSaveFileName(self,'导出寻参输入',self.job.strategy_key+'_search.json','JSON (*.json)')
            if path: Path(path).write_text(json.dumps(dict(strategy_id=self.job.strategy_key,base=c,space=space,context=self.job.__dict__),ensure_ascii=False,indent=2),encoding='utf-8')
        except Exception as exc: QMessageBox.warning(self,'导出失败',str(exc))

    def run_backtest(self):
        if self.worker and self.worker.isRunning(): return
        try:
            if hasattr(self,'job_provider'):
                latest=self.job_provider()
                if latest.strategy_key != self.job.strategy_key:
                    raise ValueError('主窗口策略已改变，请重新打开对应策略分析窗口。')
                self.job=deepcopy(latest)
            c=self.values(); self.running_config=deepcopy(c)
            params={**self.job.effective_strategy_params()}
            if self.job.strategy_key=='S000003': params['strategy_config']=c
            elif self.job.strategy_key=='S000004': params=c
            job=replace(self.job,strategy_params=params,backtest_mode='vector' if self.job.strategy_key=='S000004' else self.job.backtest_mode)
            self.active_job=job
            self.run_started.emit(job)
            self.run_button.setEnabled(False); self.search_button.setEnabled(False); self.stop_button.setEnabled(True); self.worker=Worker(job,self)
            self.worker.progress.connect(self.log.append); self.worker.progress.connect(self.run_progress.emit); self.worker.done.connect(self.finished_run)
            self.worker.finished.connect(self.worker_finished); self.worker.start(); self.tabs.setCurrentWidget(self.log)
        except Exception as exc: QMessageBox.warning(self,'运行失败',str(exc))

    def finished_run(self,result):
        if not isinstance(self.worker, SearchWorker):
            self.run_completed.emit(getattr(self,'active_job',self.job),result)
        if self.job.strategy_key not in ('S000003','S000004'):
            self.log.append(result.message)
            return
        record=dict(time=datetime.now().isoformat(timespec='seconds'),id=self.identity(self.running_config),status='成功' if result.ok else ('已停止' if result.message=='回测已停止' else '失败'),message=result.message,path=result.excel_path or '',config=self.running_config,context=self.job.__dict__)
        record['total_return']=run_return(record)
        self.add_result(record); (self.store/'runs.json').write_text(json.dumps(self.runs,ensure_ascii=False,indent=2),encoding='utf-8'); self.tabs.setCurrentWidget(self.results); self.refresh_tags()

    def stop_backtest(self):
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption(); self.stop_button.setEnabled(False)
            self.search_stop.setEnabled(False)
            self.search_status.setText('正在停止：保存寻参断点；下次相同配置从未完成组合继续。')
            self.log.append('正在停止：等待当前数据读取/特征计算完成，在下一个检查点退出。')

    def worker_finished(self):
        self.run_button.setEnabled(True); self.stop_button.setEnabled(False)
        self.search_button.setEnabled(self.job.strategy_key in ('S000003','S000004')); self.search_stop.setEnabled(False)

    def training_profit_search(self):
        if self.worker and self.worker.isRunning():
            self.training.log.append('已有回测或寻优任务运行中，已切换到运行日志；可使用停止寻参/停止回测。')
            self.log.append('重复点击：任务正在运行，未启动第二个任务。')
            self.tabs.setCurrentWidget(self.log)
            return
        c=self.values()
        if 'decision' not in c:
            raise ValueError('当前标签是旧版策略，不包含买卖目标阈值。请恢复默认载入S3 v3后再寻优。')
        c.pop('trained_model',None)
        self.defaults(c)
        for row,(path,_) in enumerate(self.rows):
            if path in ('decision.buy_threshold','decision.sell_threshold'):
                for col,value in ((3,'0'),(4,'0.02'),(5,'0.005')): self.table.item(row,col).setText(value)
                self.table.item(row,6).setCheckState(Qt.CheckState.Checked)
        self.log.append('利润寻优：使用主窗口当前数据区间，滚动训练，遍历买卖阈值，以扣费总收益最大排名。独立训练页的MSE不参与排名。')
        self.start_search()

    def start_search(self):
        if self.worker and self.worker.isRunning(): return
        try:
            if hasattr(self,'job_provider'):
                latest=self.job_provider()
                if latest.strategy_key!=self.job.strategy_key: raise ValueError('主窗口策略已改变，请重新打开策略分析')
                self.job=deepcopy(latest)
            base=self.values(); space={}
            for row,(path,_) in enumerate(self.rows):
                if self.table.item(row,6).checkState()==Qt.CheckState.Checked:
                    lo,hi,step=[internal_value(path,float(self.table.item(row,i).text())) for i in (3,4,5)]
                    space[path]=dict(low=lo,high=hi,step=step)
            if not space: raise ValueError('请在参数表勾选参与搜索，并设置上下界和步长。')
            algorithm=self.search_algorithm.currentData()
            # 不再用100次随机预检断言无解；工作线程跳过非法组合并记录原因。
            self.worker=SearchWorker(self.job,base,space,algorithm,self.search_budget.value(),self.search_seed.value(),self)
            self.worker.progress.connect(self.log.append); self.worker.trial.connect(self.search_trial)
            self.worker.summary.connect(self.search_summary); self.worker.finished.connect(self.worker_finished)
            self.run_button.setEnabled(False); self.search_button.setEnabled(False); self.search_stop.setEnabled(True)
            self.best_button.setEnabled(False); self.search_status.setText('搜索运行中：所有组合使用同一资金、日期、数据源和成本配置。')
            message=f'开始收益寻优：{self.job.start_date}～{self.job.end_date}，资金{self.job.initial_capital}，最多{self.search_budget.value()}组；目标为扣费总收益最大。'
            self.log.append(message)
            if hasattr(self,'training'): self.training.log.append(message)
            self.tabs.setCurrentWidget(self.log); self.worker.start()
        except Exception as exc:
            self.log.append('无法开始寻参：'+str(exc))
            if hasattr(self,'training'): self.training.log.append('无法开始寻参：'+str(exc))
            QMessageBox.warning(self,'无法开始寻参',str(exc))

    def search_trial(self,config,result,metadata):
        self.running_config=deepcopy(config)
        self.finished_run(result)
        self.runs[-1].update(metadata)
        (self.store/'runs.json').write_text(json.dumps(self.runs,ensure_ascii=False,indent=2),encoding='utf-8')

    def search_summary(self,summary):
        self.best_config=summary['config']; self.best_button.setEnabled(self.best_config is not None)
        diagnostic=summary.get('diagnostics',{})
        if diagnostic.get('outcome') in {'infeasible','attempt_limit'}:
            self.search_status.setText('范围无解，已跳过' if diagnostic['outcome']=='infeasible' else '达到采样尝试上限，详见日志（不代表无解）')
            self.tabs.setCurrentWidget(self.log)
            return
        score='无成功结果' if summary['score'] is None else f"最佳收益 {summary['score']:.2%}"
        self.search_status.setText(f"{'已停止' if summary['stopped'] else '搜索结束'}，完成 {summary['completed']} 组；{score}。仅为本次区间样本内结果。")

    def load_best(self):
        self.defaults(self.best_config)
        self.tabs.setCurrentWidget(self.table)

    def add_result(self,r):
        self.runs.append(r); row=self.results.rowCount(); self.results.insertRow(row)
        for col,key in enumerate(('time','id','status','message','path')): self.results.setItem(row,col,QTableWidgetItem(r[key]))
        for col,width in enumerate((160,220,60,480,280)):
            self.results.setColumnWidth(col,width)

    def show_run(self):
        row=self.results.currentRow()
        if row>=0: self.log.setPlainText(json.dumps(self.runs[row],ensure_ascii=False,indent=2))

    def open_report(self):
        row=self.results.currentRow()
        if row>=0 and self.runs[row]['path']: QDesktopServices.openUrl(QUrl.fromLocalFile(self.runs[row]['path']))

    def show_help(self):
        if self.job.strategy_key=='S000004':
            self.help.setPlainText('S4 均线突破：收盘价上穿买入均线产生买入信号，下穿卖出均线产生退出信号，下一可成交开盘执行。买入周期 ma_window 和卖出周期 sell_ma_window 可分别编辑、参与寻参；无需模型训练。旧标签缺少卖出周期时沿用其买入周期。通用寻参以当前区间扣费总收益最大为目标，属于样本内比较，不是独立样本外验证。')
            return
        if 'decision' in self.base:
            self.help.setPlainText('S3 v3：买入B=μ−κb×s−往返成本，B>买入阈值；卖出S=−μ+κs×s−卖出成本，S>卖出阈值。强制退出优先：固定止损、最高收盘价回撤、持有到期、预测持续缺失。下一可成交开盘执行。H仅是预测周期。训练与滚动模式共享四特征和日期块集成岭回归。寻优以扣费总利润最大为目标，MSE仅作诊断。参数完整说明见项目skill s3-profit-objective。')
            return
        if self.base.get('trained_model'):
            self.help.setPlainText('独立训练模型：共享训练特征m/z/mz/d/q。预测毛收益减去估计交易成本及model.margin，结果大于0才候选；成交前重算成本。固定训练配置horizon日退出。此路径不使用滚动训练参数及kappa分歧惩罚。回测区间必须在模型验证结束日期之后。模型文件：'+self.base['trained_model'])
            return
        if 'model' in self.base:
            self.help.setHtml('<h2>统一买入公式</h2><p>A = 预测平均毛收益 − 往返成本 − κ×模型预测标准差 − 额外收益门槛。</p><p>收盘仅对A&gt;0的股票排序；次日开盘按资金、整手和流动性限制计算股数，重新扣费，仍A&gt;0才买入。执行层保留停牌及涨跌幅拒单规则。</p><p>以未来H日开盘到开盘收益训练，标签退出日期必须早于训练时点。标准化岭回归与日期块重采样生成预测；分歧不是收益置信保证。</p><p>买入当天计第1日，第H日收盘发出卖出，下一可成交开盘退出。无法成交时延后，实际收益可能偏离训练标签。旧版突破门槛和动态止盈止损不参与此模型。</p><p>恢复默认载入v2；载入历史标签保留其原版规则。预测模型参数在model组，可保存标签、寻参。此默认值未经收益优化。</p>')
            return
        row=self.table.currentRow(); selected=self.table.item(row,0).text() if row>=0 else ''
        self.help.setHtml('<h2>量价承接突破：交易过程</h2><p>选中参数：'+selected+'</p><p>历史股票池 → U/A/L/M排名 → 量价阈值 → 放量突破 → 次日开盘检查 → 风险预算及整手限制 → 买入。</p><pre>前期窗口      t日收盘     t+1开盘\n[量价承接] → [突破确认] → [允许区间内才成交]\n                        ↓\n                  E 入场价格\n                  SL=max(B−a,E−2a)\n                  R=E−SL\n                  TP1=E+2R，TP2=E+4R</pre><p>以上为默认值演示；修改参数后回测使用当前配置。</p><p>退出优先级：动态止损 → 突破失败 → 无推进 → 到期 → 第二目标 → 首次减半。止损只能上移，信号下一可成交日执行。</p><p>持有1～10/11～20/21～30日，默认ATR追踪倍数3/2.5/2，最终目标4R/3R/2R。10000元×10%仅1000元，价格超过10元通常不足一手。</p><p>探索回测仍缺少完整历史状态与复权校验。结果按参数快照和回测环境关联，自动优化算法留给后续接入；导出按钮提供搜索空间。</p>')

    def closeEvent(self,event):
        if hasattr(self,'single_stock') and self.single_stock.worker and self.single_stock.worker.isRunning():
            self.single_stock.stop();event.ignore();return
        if hasattr(self,'training') and self.training.busy():
            self.training.stop()
            QMessageBox.information(self,'正在保存断点','训练暂停完成后可关闭窗口。')
            event.ignore(); return
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self,'正在回测','请等待当前回测结束后关闭窗口。'); event.ignore()
        else: event.accept()
