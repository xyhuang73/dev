"""独立策略分析窗口：参数快照、标签、回测、结果与规则示意。"""
from quant.strategy.small_cap_event import ES10_JQ_KEY, ES10_PTR_KEY, FIXED_ANALYSIS_BACKENDS, SMALL_CAP_EVENT_KEYS, analysis_display_id
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile
import hashlib
import json
import math
from decimal import Decimal
from datetime import datetime
from .jq_run_service import engine_for as jq_engine_for, SUPPORTED, data_stamp, validate_job
from .strategy_analysis_store import current_ranked_runs, display_parameter_id
from PySide6.QtCore import Qt, QThread, Signal, QUrl, QEvent, QTimer, QPoint, QSignalBlocker, QSaveFile, QIODevice, QSettings
from PySide6.QtGui import QDesktopServices, QFont, QShortcut, QKeySequence, QGuiApplication
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QGridLayout,QSizePolicy,QLayout,QPushButton,QComboBox,QTableWidget,QTableWidgetItem,QTextBrowser,QTabWidget,QInputDialog,QMessageBox,QFileDialog,QSplitter)
from InnerStrategy.strategies.daily_accumulation_follow_strategy import DailyAccumulationFollowStrategy
from InnerStrategy.strategies.unified_score_strategy import default_config
from PySide6.QtWidgets import QProgressBar, QSpinBox, QLabel, QLineEdit, QMenu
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

from .strategy_parameter_validation import EDITABLE_ANALYSIS_KEYS, FLAT_ANALYSIS_KEYS, validate

class ComparisonWorker(QThread):
    def __init__(self, parent, inputs, output):
        super().__init__(parent)
        self.inputs, self.output = inputs, output
        self.error = ''

    def run(self):
        try:
            from quant.report.es10_compare import compare
            compare(*self.inputs, self.output)
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


class Worker(QThread):
    replay_progress = Signal(int, str)
    done=Signal(object)
    progress=Signal(str)
    def __init__(self,job,parent): super().__init__(parent); self.job=job
    def run(self):
        from BackTest.runner import run_backtest
        try:
            self.job.replay_progress = self.replay_progress.emit
            self.job.cancel_check = self.isInterruptionRequested
            self.done.emit(run_backtest(self.job,progress=self.progress.emit))
        except Exception as exc:
            from BackTest.models import BacktestResult
            self.done.emit(BacktestResult(False,str(exc)))

class SearchWorker(QThread):
    trial = Signal(object, object, object)
    replay_progress = Signal(int, str)
    progress = Signal(str)
    summary = Signal(object)

    def __init__(self, job, base, space, algorithm, budget, seed, parent):
        super().__init__(parent)
        self.job, self.base, self.space = deepcopy(job), deepcopy(base), deepcopy(space)
        self.algorithm, self.budget, self.seed = algorithm, budget, seed
        self.study_id = datetime.now().strftime('SEARCH-%Y%m%d-%H%M%S-%f')

    def run(self):
        from BackTest.runner import run_backtest
        from .search_checkpoint import SearchCheckpoint
        best, score, completed = None, None, 0
        diagnostics = {}
        checkpoint = None
        feature_cache = {}
        ptrade = self.job.backend_key == 'ptrade'
        error = None
        try:
            directory = Path(STORE)
            check = validate
            if ptrade:
                from .ptrade_runner import params_for
                check = lambda config: params_for(config, self.job.strategy_key)
                directory = directory / 'ptrade' / self.job.strategy_key
            elif self.job.strategy_key in FLAT_ANALYSIS_KEYS:
                directory = directory / self.job.strategy_key
            checkpoint = SearchCheckpoint(directory,self.job,self.base,self.space,self.algorithm,self.seed)
            context = checkpoint.state['spec']['context']
            self.study_id = checkpoint.state['study_id']
            completed = checkpoint.state['completed']
            if ptrade and completed > self.budget:
                raise ValueError(f'本断点已完成 {completed} 组；请提高回测上限，或更换随机种子开始新任务。')
            best,score = checkpoint.state['best'],checkpoint.state['score']
            checkpoint.save()
            if completed:
                self.progress.emit(f'恢复寻参断点：已完成 {completed} 组；从第 {completed+1} 组继续（总预算 {self.budget}）。')
            sampler = ALGORITHMS[self.algorithm][1]
            # 同种子重放只重建采样序列，不重复执行已完成的回测。
            for index,config in enumerate(sampler(self.base,self.space,self.budget,self.seed,check,self.isInterruptionRequested,diagnostics=diagnostics)):
                if self.isInterruptionRequested(): break
                if index < completed: continue
                self.progress.emit(f'寻参 {index+1}/{self.budget}：运行当前组合')
                params = config if self.job.strategy_key in FLAT_ANALYSIS_KEYS else {**self.job.effective_strategy_params(), 'strategy_config':config}
                job = replace(self.job, backtest_mode='event' if self.job.strategy_key.startswith('ES') else 'vector', strategy_params=params)
                job.feature_cache = feature_cache
                job.compact_report = True
                job.cancel_check = self.isInterruptionRequested
                if ptrade:
                    job.expected_ptrade_search_inputs = (context['engine_id'], context['data_stamp'], context['source_sha256'])
                    job.replay_progress = lambda percent, label, i=index: self.replay_progress.emit(
                        int((i * 100 + percent) / self.budget), f'寻参 {i+1}/{self.budget}：{label}')
                    job.replay_progress(0, '准备数据中')
                result = run_backtest(job, progress=self.progress.emit)
                # 中断中的组合保留当前位置，下次重跑本组，不能计作完成。
                if not result.ok and (self.isInterruptionRequested() or '已停止' in result.message):
                    break
                value = result.total_return if result.ok else None
                if value is not None and not math.isfinite(value): value=None
                checkpoint.commit(config,result,value)
                completed=checkpoint.state['completed']
                best,score=checkpoint.state['best'],checkpoint.state['score']
                metadata = dict(study_id=self.study_id, trial_index=index+1, algorithm=self.algorithm, seed=self.seed, search_space=self.space, objective='同区间扣费总收益最大')
                if ptrade:
                    metadata['context'] = context
                self.trial.emit(config,result,metadata)
                if self.isInterruptionRequested(): break
        except Exception as exc:
            error = str(exc)
            self.progress.emit('寻参错误：'+error)
        if self.isInterruptionRequested(): diagnostics['outcome']='cancelled'
        labels={'infeasible':'范围已穷举，无合法组合，已跳过本次任务',
                'exhausted':'合法组合已遍历完成', 'attempt_limit':'达到随机尝试上限；未抽中不代表范围无解',
                'budget_reached':'已达到试验组数', 'cancelled':'已停止'}
        self.progress.emit('采样诊断：'+labels.get(diagnostics.get('outcome'),'采样结束'))
        self.progress.emit(f"尝试 {diagnostics.get('attempts',0)} 次，合法 {diagnostics.get('accepted',0)} 组，重复 {diagnostics.get('duplicates',0)} 次。约束按首个失败原因计数；续跑包含序列重放。")
        for reason,count in diagnostics.get('rejected',{}).items():
            self.progress.emit(f'跳过 {count} 组：{reason}')
        if checkpoint is not None and error is None:
            try:
                checkpoint.state['sampling_diagnostics']=diagnostics
                checkpoint.save()
            except OSError as exc:
                error = str(exc)
                self.progress.emit('无法保存寻参断点：'+error)
        self.summary.emit(dict(config=best if error is None else None, score=score, completed=completed,
                               stopped=self.isInterruptionRequested(), diagnostics=diagnostics, error=error))


class StrategyAnalysisDialog(QDialog):
    run_started = Signal(object)
    run_progress = Signal(str)
    run_completed = Signal(object, object)
    report_selected = Signal(str)
    def __init__(self,job,parent=None):
        super().__init__(parent, Qt.Dialog | Qt.WindowTitleHint | Qt.WindowSystemMenuHint
                         | Qt.WindowCloseButtonHint | Qt.WindowMinMaxButtonsHint)
        self.job=deepcopy(job); self.worker=None; self.rows=[]; self.runs=[]
        self.store = STORE/job.strategy_key if job.strategy_key in FLAT_ANALYSIS_KEYS else STORE
        self._jq_store = self.store
        self._jq_job = deepcopy(job)
        self._backend_editors = {}
        self._backend_settings = QSettings('F3', 'StrategyAnalysis')
        self._backend_setting_key = 'backends/'+job.strategy_key
        self.job.backend_key = 'joinquant'
        self.job.data_stamp = data_stamp(job.strategy_key)
        self.job.engine_id = jq_engine_for(job.strategy_key)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setSizeGripEnabled(True)
        self.setFont(QFont('Microsoft YaHei', 10))
        self.setWindowTitle('策略分析 · '+analysis_display_id(job.strategy_key)+' · BulletTrade 本地兼容引擎'); self.resize(1250,820)
        # Keep large reports/labels inside a viewport instead of enlarging the native window.
        from PySide6.QtWidgets import QWidget, QScrollArea
        outer = QVBoxLayout(self); outer.setContentsMargins(0, 0, 0, 0)
        self.window_scroll = QScrollArea(self)
        self.window_scroll.setWidgetResizable(True)
        self.window_scroll.setMinimumSize(0, 0)
        outer.addWidget(self.window_scroll)
        content = QWidget()
        self.window_scroll.setWidget(content)
        layout=QVBoxLayout(content); bar=QHBoxLayout(); layout.addLayout(bar)
        self._recover_window_shortcut = QShortcut(QKeySequence('Ctrl+Shift+0'), self)
        self._recover_window_shortcut.activated.connect(self.recover_window)
        self.tag_search=QLineEdit()
        self.tag_search.setPlaceholderText('搜索参数名称，例如 42')
        self.tag_search.setClearButtonEnabled(True)
        self.tag_search.setMaximumWidth(260)
        bar.addWidget(self.tag_search)
        self.tags=QComboBox(); bar.addWidget(self.tags)
        self._tag_viewport=self.tags.view().viewport()
        self._tag_viewport.installEventFilter(self)
        self.tag_search.textChanged.connect(self.filter_tags)
        self.tag_matches=QPushButton('查看匹配')
        self.tag_matches.hide()
        bar.addWidget(self.tag_matches)
        self.tag_matches.clicked.connect(self.show_tag_matches)
        self.tag_search.returnPressed.connect(self.show_tag_matches)
        self.tags.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.tags.setMinimumContentsLength(20)
        self.tags.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Fixed)
        actions=QGridLayout(); layout.addLayout(actions)
        self.backend_combo = QComboBox()
        self.backend_combo.setObjectName('strategyAnalysisBackend')
        self.backend_combo.addItem('聚宽', 'joinquant')
        self.backend_combo.addItem('PTrade', 'ptrade')
        self.copy_source = QPushButton('复制本次 PTrade 源码')
        self.copy_source.clicked.connect(self.copy_ptrade_source)
        self.copy_source.hide()
        self._action_buttons = {}
        action_index=0
        for label,callback in [('保存为新标签',self.save_tag),('删除选中参数',self.delete_tag),('恢复默认',self.defaults),('解除模型绑定',self.detach_model),('校验参数',self.check),('运行回测',self.run_backtest),('停止回测',self.stop_backtest),('导出寻参配置',self.export),('打开选中报告',self.open_report)]:
            if label=='解除模型绑定' and job.strategy_key in FLAT_ANALYSIS_KEYS: continue
            b=QPushButton(label); b.clicked.connect(callback)
            self._action_buttons[label] = b
            if label=='运行回测':
                run_row=QHBoxLayout(); run_row.addWidget(b); run_row.addWidget(self.backend_combo)
                actions.addLayout(run_row,action_index//5,action_index%5)
            else:
                actions.addWidget(b,action_index//5,action_index%5)
            action_index+=1
            if label=='解除模型绑定' and job.strategy_key in FLAT_ANALYSIS_KEYS: b.hide()
            if label=='运行回测': self.run_button=b
            if label=='停止回测': self.stop_button=b; b.setEnabled(False)
        self.period_combo = QComboBox()
        if job.strategy_key not in SMALL_CAP_EVENT_KEYS:
            self.period_combo.addItem('日线', '1d')
        self.minute_supported = job.strategy_key in ('S000007','ES000007')
        if self.minute_supported or job.strategy_key in SMALL_CAP_EVENT_KEYS:
            self.period_combo.addItem('1分钟', '1m')
        self.period_combo.setCurrentIndex(self.period_combo.findData(job.execution_period))
        self.period_combo.setEnabled(self.minute_supported)
        self.period_combo.setToolTip('只切换成交撮合周期，不改变信号周期。分钟撮合需要 LocalData-T。' if self.minute_supported else '此策略当前仅支持日线撮合。')
        if job.strategy_key in SMALL_CAP_EVENT_KEYS:
            self.period_combo.setToolTip('按原策略的盘中时点运行，仅支持分钟撮合。')
        period_box=QHBoxLayout(); period_box.addWidget(QLabel('撮合周期')); period_box.addWidget(self.period_combo)
        actions.addLayout(period_box, action_index//5, action_index%5)
        self.comparison_worker = None
        if job.strategy_key in (ES10_JQ_KEY, ES10_PTR_KEY):
            self.compare_button = QPushButton('双引擎对比分析')
            self.compare_button.clicked.connect(self.compare_reports)
            actions.addWidget(self.compare_button, 1, 4)
        layout.addWidget(self.copy_source)
        self.period_combo.currentIndexChanged.connect(self._change_period)
        self.replay_bar = QProgressBar()
        self.replay_bar.setRange(0, 100)
        self.replay_bar.setTextVisible(False)
        self.replay_bar.setFixedWidth(360)
        self.replay_bar.hide()
        self.replay_label = QLabel()
        # A longer progress message must not resize the bar or the dialog.
        self.replay_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.replay_label.hide()
        replay_row = QHBoxLayout()
        replay_row.addWidget(self.replay_label, 1)
        replay_row.addWidget(self.replay_bar)
        layout.addLayout(replay_row)
        self.parameter_status=QLabel('当前为默认参数；运行使用表格当前值，修改后可保存为新标签。');layout.addWidget(self.parameter_status)
        self.parameter_status.setWordWrap(True)
        self._loading_tag=False
        self._parameters_dirty=False
        self._search_selection_key='default'
        searchbar=QHBoxLayout(); layout.addLayout(searchbar)
        searchbar.addWidget(QLabel('寻参算法'))
        self.search_algorithm=QComboBox()
        for key,(name,_) in ALGORITHMS.items(): self.search_algorithm.addItem(name,key)
        searchbar.addWidget(self.search_algorithm, 1)
        self.search_budget = QSpinBox()
        self.search_budget.setRange(1, 10000)
        self.search_budget.setValue(20)
        self.search_seed = QSpinBox()
        self.search_seed.setRange(0, 2147483647)
        self.search_seed.setValue(42)
        for title, field, help_text in (
            ('寻参回测上限（组）', self.search_budget,
             '仅用于「寻找最优参数」。每组是一整套策略参数，对应一次回测。'
             '例如填 20，整次寻参最多回测 20 组（含断点已完成组）；重复或校验不通过的候选不计入，实际可能少于 20 组。'),
            ('参数抽样种子', self.search_seed,
             '仅用于控制随机寻参抽取参数组合的顺序。保持算法、当前参数和搜索范围（含勾选项、步长）不变，'
             '相同种子可复现抽样顺序；换种子可尝试不同顺序。42 没有特殊含义，不影响单次回测。'),
        ):
            label = QLabel(title)
            label.setBuddy(field)
            label.setToolTip(help_text)
            field.setToolTip(help_text)
            searchbar.addWidget(label)
            searchbar.addWidget(field, 1)
        search_actions=QHBoxLayout(); layout.addLayout(search_actions)
        self.search_button=QPushButton('寻找最优参数'); self.search_button.clicked.connect(self.start_search); search_actions.addWidget(self.search_button)
        self.search_stop=QPushButton('停止寻参'); self.search_stop.setEnabled(False); self.search_stop.clicked.connect(self.stop_backtest); search_actions.addWidget(self.search_stop)
        self.best_button=QPushButton('载入本次最佳参数'); self.best_button.setEnabled(False); self.best_button.clicked.connect(self.load_best); search_actions.addWidget(self.best_button)
        self.search_status=QLabel('目标：已平仓撮合收益率最大（样本内）' if job.strategy_key=='S000007' else '目标：当前区间扣费总收益最大（样本内）'); layout.addWidget(self.search_status)
        self.search_status.setWordWrap(True)
        self.tabs=QTabWidget(); layout.addWidget(self.tabs)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Expanding)
        self.table=QTableWidget(0,7); self.table.setHorizontalHeaderLabels(['参数路径','当前值(JSON)','含义','允许下限','允许上限','步长','参与搜索'])
        from .parameter_bounds import RangeDelegate
        self.table.setItemDelegate(RangeDelegate(self.table))
        self.tabs.addTab(self.table,'参数与搜索范围')
        self.help=QTextBrowser(); self.tabs.addTab(self.help,'交易规则与示意')
        self.results=QTableWidget(0,5); self.results.setHorizontalHeaderLabels(['运行时间','参数ID','状态','收益与诊断','报告路径']); self.tabs.addTab(self.results,'参数组收益比较')
        from PySide6.QtWidgets import QWidget, QScrollArea
        self.sensitivity_tab=QWidget()
        sensitivity_layout=QVBoxLayout(self.sensitivity_tab)
        self.sensitivity_mode=QComboBox()
        self.sensitivity_mode.addItem('单参数扫描', 'single')
        self.sensitivity_mode.addItem('双参数联动（热力图 ↔ 三维网格）', 'pair')
        self.sensitivity_pair_controls=QWidget()
        pair_layout=QHBoxLayout(self.sensitivity_pair_controls)
        pair_layout.setContentsMargins(0,0,0,0)
        self.sensitivity_x=QComboBox(); self.sensitivity_y=QComboBox()
        for text,widget in (('X 轴',self.sensitivity_x),('Y 轴',self.sensitivity_y)):
            pair_layout.addWidget(QLabel(text)); pair_layout.addWidget(widget,1)
            widget.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            widget.setMinimumContentsLength(12)
        self.sensitivity_radius=QSpinBox()
        self.sensitivity_radius.setRange(1,5); self.sensitivity_radius.setValue(2)
        self.sensitivity_radius.setPrefix('±'); self.sensitivity_radius.setSuffix(' 步')
        self.sensitivity_radius.setToolTip('每轴相对参考值的档位数；实际步长取自参数表。')
        pair_layout.addWidget(self.sensitivity_radius)
        self.sensitivity_pair_budget=QLabel()
        pair_layout.addWidget(self.sensitivity_pair_budget)
        self.sensitivity_pair_controls.hide()
        sensitivity_layout.addWidget(self.sensitivity_mode,0,Qt.AlignLeft)
        sensitivity_layout.addWidget(self.sensitivity_pair_controls)
        self.sensitivity_mode.currentIndexChanged.connect(self.change_sensitivity_view)
        self.sensitivity_x.currentIndexChanged.connect(self.change_sensitivity_view)
        self.sensitivity_y.currentIndexChanged.connect(self.change_sensitivity_view)
        self.sensitivity_radius.valueChanged.connect(self.change_sensitivity_view)
        self._sensitivity_pair_chart=None
        self.sensitivity_button=QPushButton('分析选中参数 ±5 步')
        self.sensitivity_button.clicked.connect(self.start_sensitivity)
        sensitivity_actions=QHBoxLayout()
        sensitivity_actions.addWidget(QLabel('并行组数'))
        self.sensitivity_workers=QSpinBox()
        self.sensitivity_workers.setRange(1,8)
        self.sensitivity_workers.setValue(1)
        self.sensitivity_workers.setEnabled(job.strategy_key in SMALL_CAP_EVENT_KEYS)
        self.sensitivity_workers.setToolTip('小市值事件策略参数分析同时运行的回测组数（1 为串行）。每组独占回测内存，建议从 2 组试起。')
        sensitivity_actions.addWidget(self.sensitivity_workers)
        sensitivity_actions.addWidget(self.sensitivity_button)
        self.sensitivity_stop=QPushButton('停止分析')
        self.sensitivity_stop.setEnabled(False)
        self.sensitivity_stop.clicked.connect(self.stop_sensitivity)
        sensitivity_actions.addWidget(self.sensitivity_stop)
        self.sensitivity_progress=QLabel('尚未开始')
        self.sensitivity_progress.setWordWrap(True)
        sensitivity_actions.addStretch()
        sensitivity_layout.addLayout(sensitivity_actions)
        sensitivity_layout.addWidget(self.sensitivity_progress)
        self.sensitivity_status=QLabel('选择上方最优参数标签后点击分析；勾选维度优先，否则分析所有可搜索数值维度。横轴为实际参数偏差，0 为参考值。')
        self.sensitivity_status.setWordWrap(True)
        sensitivity_layout.addWidget(self.sensitivity_status)
        self.sensitivity_selection=QLabel('点击收益点查看参数编号、参数值与收益率')
        self.sensitivity_selection.setWordWrap(True)
        sensitivity_layout.addWidget(self.sensitivity_selection)
        self._sensitivity_canvases=[]
        self._selected_sensitivity_id=None
        scroll=QScrollArea(); scroll.setWidgetResizable(True)
        self.sensitivity_scroll=scroll
        scroll.viewport().installEventFilter(self)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sensitivity_charts=QWidget(); self.sensitivity_layout=QVBoxLayout(self.sensitivity_charts)
        self.sensitivity_layout.setAlignment(Qt.AlignTop)
        self.sensitivity_layout.setSizeConstraint(QLayout.SetMinAndMaxSize)
        self.sensitivity_empty=QLabel('尚未生成参数敏感性图\n\n请先选择上方参考参数，再点击“分析选中参数 ±5 步”。\n相同参数及回测条件下的历史结果会自动恢复。')
        self.sensitivity_empty.setAlignment(Qt.AlignCenter)
        self.sensitivity_empty.setWordWrap(True)
        self.sensitivity_empty.setMinimumHeight(180)
        self.sensitivity_layout.addWidget(self.sensitivity_empty)
        scroll.setWidget(self.sensitivity_charts); sensitivity_layout.addWidget(scroll)
        self.tabs.addTab(self.sensitivity_tab,'参数敏感性分析')
        self.log=QTextBrowser(); self.log.document().setMaximumBlockCount(2500); self.tabs.addTab(self.log,'运行日志')
        self.table.itemSelectionChanged.connect(self.show_help)
        from .single_stock_widget import SingleStockWidget
        self.single_stock=SingleStockWidget(self)
        self.tabs.addTab(self.single_stock,'单股分析')
        from .trade_details_widget import TradeDetailsWidget
        self.trade_details = TradeDetailsWidget(self)
        self.tabs.addTab(self.trade_details, '交易详情')
        self.table.itemChanged.connect(lambda item: self.single_stock.mark_stale() if item.column()!=6 else None)
        if job.strategy_key not in FLAT_ANALYSIS_KEYS:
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
        self.defaults(self.job.effective_strategy_params() if job.strategy_key in FLAT_ANALYSIS_KEYS else None)
        if job.strategy_key not in EDITABLE_ANALYSIS_KEYS:
            self.search_button.setEnabled(False)
            self.table.setEnabled(False); self.log.setText('当前策略使用主窗口参数执行回测；参数编辑与寻参仅支持S000003。')
        self.results.itemSelectionChanged.connect(self.show_run)
        path=self.store/'runs.json'
        if path.exists():
            for record in json.loads(path.read_text(encoding='utf-8')): self.add_result(record)
        self.sync_sensitivity_axes()
        for saved_path in sorted((self.store/'sensitivity').glob('SENS-*.json')):
            try:
                saved=json.loads(saved_path.read_text(encoding='utf-8'))
                if saved.get('context',{}).get('engine_id') == jq_engine_for(job.strategy_key):
                    self.register_sensitivity_parameters(saved.get('points',[]),saved)
            except (OSError,ValueError,KeyError,TypeError):
                continue
        # Restore only a successful report of this strategy, not the highest-return tag.
        last = next((r for r in reversed(self.runs) if r.get('status')=='成功' and
                     r.get('context',{}).get('strategy_key')==job.strategy_key and r.get('path') and Path(r['path']).is_file()), None)
        if last: self.single_stock.bind_report(last['path'])
        self.refresh_tags()
        self.tags.currentIndexChanged.connect(self.load_tag)
        self.table.itemChanged.connect(self.parameters_changed)
        if self.tags.count():self.tags.setCurrentIndex(0)
        self.tags.setToolTip('选择即载入参数及搜索范围；勾选会自动记住。切换标签会替换其他未保存的修改。')
        if job.strategy_key not in SUPPORTED:
            reason=f'{job.strategy_key} 尚未适配聚宽账户；历史报告与参数仍可查看。'
            for button in (self.run_button,self.search_button,self.sensitivity_button):
                button.setEnabled(False); button.setToolTip(reason)
            self.parameter_status.setText(reason)
        self._jq_period_items = [(self.period_combo.itemText(i), self.period_combo.itemData(i))
                                 for i in range(self.period_combo.count())]
        self.backend_combo.currentIndexChanged.connect(self.change_backend)
        fixed_backend = FIXED_ANALYSIS_BACKENDS.get(job.strategy_key)
        if fixed_backend == 'ptrade' or (fixed_backend is None and (
                self._backend_settings.value(self._backend_setting_key) == 'ptrade' or job.backend_key == 'ptrade')):
            self.backend_combo.setCurrentIndex(1)
        if fixed_backend:
            with QSignalBlocker(self.backend_combo):
                other = 'ptrade' if fixed_backend == 'joinquant' else 'joinquant'
                self.backend_combo.removeItem(self.backend_combo.findData(other))
            self.backend_combo.setEnabled(False)
        available=self.screen().availableGeometry()
        self.resize(min(1250,available.width()-40),min(820,available.height()-80))
        self.move(available.center()-self.rect().center())

    def showEvent(self, event):
        super().showEvent(event)
        # Native frame margins are only reliable after the window has been shown.
        QTimer.singleShot(0, self._fit_available_screen)

    def recover_window(self):
        self.showNormal()
        self._fit_available_screen(center=True)
        self.raise_()
        self.activateWindow()

    def _fit_available_screen(self, center=False):
        if self.isMaximized() or self.isFullScreen():
            return
        screen = self.screen()
        if screen is None:
            return
        area = screen.availableGeometry().adjusted(8, 8, -8, -8)
        frame = self.frameGeometry()
        extra_w = max(0, frame.width() - self.width())
        extra_h = max(0, frame.height() - self.height())
        self.resize(min(self.width(), max(1, area.width()-extra_w)),
                    min(self.height(), max(1, area.height()-extra_h)))
        frame = self.frameGeometry()
        x = area.center().x()-frame.width()//2 if center else frame.x()
        y = area.center().y()-frame.height()//2 if center else frame.y()
        x = max(area.left(), min(x, area.right()-frame.width()+1))
        y = max(area.top(), min(y, area.bottom()-frame.height()+1))
        self.move(self.pos() + QPoint(x-frame.x(), y-frame.y()))

    def parameters_changed(self,item=None):
        if self._loading_tag:return
        if item is not None and item.column()==6:
            self.remember_search_selection()
            return
        self._parameters_dirty=True
        if self.trade_details.isVisible(): self.trade_details.refresh()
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

    def defaults(self, config=None, *, reset_selection=False):
        ptrade = self.job.backend_key == 'ptrade'
        selected=()
        if not self._loading_tag:
            if reset_selection or not self.rows or not isinstance(config,dict):
                self._search_selection_key='default'
                selected=self.remembered_search_selection()
                if selected is None:
                    if self.job.strategy_key in FIXED_ANALYSIS_BACKENDS:
                        from quant.strategy.es10_variants import SOURCE_SEARCH_SELECTION
                        selected = SOURCE_SEARCH_SELECTION
                    else:
                        selected = ()
            else:
                selected=self.selected_search_paths()
        if ptrade:
            from .ptrade_runner import source_parameters, unavailable
            self.base = {} if unavailable(self.job.strategy_key) else (
                deepcopy(config) if isinstance(config, dict) else source_parameters(self.job.strategy_key))
            if self.job.strategy_key == ES10_PTR_KEY:
                from quant.strategy.es10_variants import PARAMETER_SCHEMA
                definitions = {f.name: f for f in PARAMETER_SCHEMA.definitions}
                definitions['ma_benchmark'] = replace(definitions['ma_benchmark'], description='均线择时指数（PTrade 代码）')
            else:
                definitions = {}
        elif self.job.strategy_key in FLAT_ANALYSIS_KEYS:
            from quant.strategy.registry import get_strategy_spec
            SCHEMA = get_strategy_spec(self.job.strategy_key).parameter_schema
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
            if ptrade:
                field = definitions.get(path)
                text,lo,hi = (field.description,field.minimum,field.maximum) if field else ('均线窗口（交易日）',2,120)
                active=True; searchable=bool(field and field.searchable)
            elif self.job.strategy_key in FLAT_ANALYSIS_KEYS:
                field=definitions[path]
                text,lo,hi=field.description or path,field.minimum,field.maximum
                active=True; searchable=field.searchable
            numeric=isinstance(value,(int,float)) and not isinstance(value,bool)
            if numeric and lo is None: lo,hi=(0,max(1,value*2))
            if numeric: lo,hi=min(lo,value),max(hi,value) # 旧标签建议范围必须包含其当前值
            step = 1 if isinstance(value,int) else (.001 if path in ('model.margin','decision.buy_threshold','decision.sell_threshold','model.regularization') else .05)
            if ptrade and path in definitions and definitions[path].step:
                step = definitions[path].step
            if not ptrade and self.job.strategy_key in FLAT_ANALYSIS_KEYS: step=definitions[path].step or (1 if isinstance(value,int) else .0001 if path=='commission_rate' else .1)
            if self.job.strategy_key == ES10_JQ_KEY and not numeric and not isinstance(value,bool):
                step = .05  # Match the PTrade editor placeholder for list and string fields.
            vals=[path,json.dumps(display_value(path,value),ensure_ascii=False),text,'' if lo is None else str(display_value(path,lo)),'' if hi is None else str(display_value(path,hi)),str(display_value(path,step)),'']
            for col,val in enumerate(vals):
                item=QTableWidgetItem(val)
                if col in (0,2) or (col==1 and not active): item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if col==6:
                    # Eligibility is independent of whether the backend can run searches.
                    flags = Qt.ItemFlag.NoItemFlags
                    if searchable and numeric:
                        flags |= Qt.ItemFlag.ItemIsUserCheckable
                        if not ptrade or self.job.strategy_key == ES10_PTR_KEY:
                            flags |= Qt.ItemFlag.ItemIsEnabled
                    item.setFlags(flags)
                    item.setCheckState(Qt.CheckState.Checked if searchable and numeric and path in selected
                                       else Qt.CheckState.Unchecked)
                    with QSignalBlocker(self.table):
                        self.table.setItem(row,col,item)
                else:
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
        if self.job.backend_key == 'ptrade':
            from .ptrade_runner import params_for
            return params_for(c, self.job.strategy_key)
        validate(c); return c

    def check(self):
        try: self.values(); QMessageBox.information(self,'参数校验','校验通过')
        except Exception as exc: QMessageBox.warning(self,'参数错误',str(exc))

    def register_sensitivity_parameters(self,points,snapshot):
        """Use the same persistent IDs/order for charts and the parameter selector."""
        known={r['id'] for r in self.runs}
        reports={(r['id'],r.get('path',''),r['status'],r.get('time','')) for r in self.runs}
        bound={(r['id'],r['path']) for r in self.runs if r.get('path')}
        pending={(r.get('time',''),r['id']):row for row,r in enumerate(self.runs) if r['status']=='待运行'}
        from .parameter_sensitivity import sweep_validator
        check=sweep_validator(snapshot.get('context',{}))
        stamp=snapshot.get('time','')
        changed=False
        for point in points:
            config=point['config']
            try: check(config)
            except (ValueError,TypeError,KeyError): continue
            ident=self.identity(config)
            key=(ident,point.get('report',''),point['status'],stamp)
            if key in reports or (point.get('report') and (ident,point['report']) in bound): continue
            if ident in known and point['status'] in ('待运行','跳过'): continue
            record=dict(time=snapshot.get('time',''),id=ident,config=deepcopy(config),
                        context=deepcopy(snapshot.get('context',{})),status=point['status'],
                        message=f"敏感性分析：{point['parameter']}={point['value']}；{point['status']}" + (f"：{point['reason']}" if point.get('reason') else ''),
                        engine_id=snapshot.get('context',{}).get('engine_id'),path=point.get('report',''),total_return=point.get('total_return'))
            if 'search_editor' in snapshot:
                record['search_editor']=snapshot['search_editor']
            row=pending.pop((stamp,ident),None)
            if row is None:
                self.add_result(record)
            else:
                self.runs[row]=record
                self.write_result_row(row,record)
            changed=True; known.add(ident); reports.add(key)
            if record['path']: bound.add((ident,record['path']))
        if changed:
            self.store.mkdir(parents=True,exist_ok=True)
            path=self.store/'runs.json'; temporary=path.with_suffix('.tmp')
            temporary.write_text(json.dumps(self.runs,ensure_ascii=False,indent=2),encoding='utf-8')
            temporary.replace(path)
        return changed

    def show_tag_matches(self):
        if self.tags.count(): self.tags.showPopup()

    def filter_tags(self,*args):
        if not hasattr(self,'_tag_entries'): return
        selected=self.tags.currentData(Qt.ItemDataRole.UserRole+2)
        if selected is not None: self._tag_selected_key=selected
        selected=getattr(self,'_tag_selected_key',None)
        query=self.tag_search.text().strip().casefold()
        self.tags.blockSignals(True); self.tags.clear()
        for text,config,state,key in self._tag_entries:
            if query and query not in text.casefold(): continue
            self.tags.addItem(text,config)
            i=self.tags.count()-1
            self.tags.setItemData(i,state,Qt.ItemDataRole.UserRole+1)
            self.tags.setItemData(i,key,Qt.ItemDataRole.UserRole+2)
        self.tags.setCurrentIndex(self.tags.findData(selected,Qt.ItemDataRole.UserRole+2) if selected is not None else -1)
        count=self.tags.count()
        self.tag_matches.setVisible(bool(query))
        self.tag_matches.setEnabled(count>0)
        self.tag_matches.setText(f'查看匹配（{count}）')
        self.tags.setPlaceholderText('无匹配参数，请修改搜索词' if not count else
                                    f'已找到 {count} 个匹配参数，点击右侧箭头或“查看匹配”选择')
        if query:
            self.tags.setToolTip('匹配结果：\n'+'\n'.join(self.tags.itemText(i) for i in range(count)))
        else:
            self.tags.setToolTip('选择即载入参数；参与搜索的勾选会自动记住。输入文字可筛选标签；右键列表项可单条删除。')
        self.tags.blockSignals(False)

    def run_editor_state(self,record):
        if self.job.strategy_key == ES10_JQ_KEY:
            from quant.strategy.es10_variants import SOURCE_PARAMETER_ID, SOURCE_SEARCH_SELECTION
            baseline_id = f"PS-{ES10_JQ_KEY}-{SOURCE_PARAMETER_ID.rsplit('-',1)[1]}"
            if record['id'] == baseline_id:
                # Keep the source bounds/steps from defaults(), not the old run editor.
                return {path: dict(selected=True) for path in SOURCE_SEARCH_SELECTION}

        if 'search_editor' in record:
            return record['search_editor']
        # Older search runs recorded only selected dimensions, in engine units.
        return {path: dict(selected=True, **{key: display_value(path, spec[key])
                    for key in ('low', 'high', 'step')})
                for path, spec in record.get('search_space', {}).items()}

    def refresh_tags(self):
        selected_key=self.tags.currentData(Qt.ItemDataRole.UserRole+2)
        if selected_key is None and self.tags.currentData():
            selected_key='run:'+self.identity(self.tags.currentData())
        self.tags.blockSignals(True)
        self.tags.clear(); self.store.mkdir(parents=True,exist_ok=True)
        try:
            hidden=self.hidden_run_ids()
        except (OSError, ValueError) as exc:
            self.log.append(f'无法读取已移除参数：{exc}')
            hidden=set()
        ranked=current_ranked_runs(self.job,[r for r in self.runs if r['id'] not in hidden])
        ids=list(dict.fromkeys(r['id'] for r in self.runs))
        known=set()
        for i,r in enumerate(ranked,1):
            known.add(r['id'])
            self.tags.addItem(f"{'最优 ' if i==1 else ''}参数{ids.index(r['id'])+1} · {display_parameter_id(r['id'])} | 收益 {r['total_return']:.2%}", r['config'])
            self.tags.setItemData(self.tags.count()-1,self.run_editor_state(r),Qt.ItemDataRole.UserRole+1)
            self.tags.setItemData(self.tags.count()-1,'run:'+r['id'],Qt.ItemDataRole.UserRole+2)
        latest={r['id']:r for r in sorted(self.runs,key=lambda r:r.get('time',''))}
        # Use the exact run shown in the dropdown, even when the same parameters
        # were replayed on another date range or with a different engine version.
        displayed = {**latest, **{r['id']: r for r in ranked}}
        self._tag_runs = {'run:'+ident: record for ident, record in displayed.items()}
        for ident in ids:
            r=latest[ident]
            if ident in known or ident in hidden or not r.get('config'): continue
            known.add(r['id'])
            self.tags.addItem(f"参数{ids.index(r['id'])+1} · {display_parameter_id(r['id'])} | {r['status']}（历史或非当前撮合口径，不参与排名）",r['config'])
            self.tags.setItemData(self.tags.count()-1,self.run_editor_state(r),Qt.ItemDataRole.UserRole+1)
            self.tags.setItemData(self.tags.count()-1,'run:'+r['id'],Qt.ItemDataRole.UserRole+2)
        for path in sorted(self.store.glob('PS-*.json')):
            data=json.loads(path.read_text(encoding='utf-8'))
            self._tag_runs[str(path)] = displayed.get(data['id'])
            self.tags.addItem(data['name']+' | '+display_parameter_id(data['id']),data['config'])
            self.tags.setItemData(self.tags.count()-1,data.get('search_editor',{}),Qt.ItemDataRole.UserRole+1)
            self.tags.setItemData(self.tags.count()-1,str(path),Qt.ItemDataRole.UserRole+2)
        if selected_key is not None:
            index=self.tags.findData(selected_key,Qt.ItemDataRole.UserRole+2)
            self.tags.setCurrentIndex(index)
        else:
            self.tags.setCurrentIndex(-1)
        self.tags.blockSignals(False)
        if self._parameters_dirty:self.parameters_changed()
        self._tag_entries=[(self.tags.itemText(i),self.tags.itemData(i),self.tags.itemData(i,Qt.ItemDataRole.UserRole+1),self.tags.itemData(i,Qt.ItemDataRole.UserRole+2)) for i in range(self.tags.count())]
        self.filter_tags()
    def sync_sensitivity_axes(self):
        paths=[path for row,(path,value) in enumerate(self.rows)
               if type(value) in (int,float) and self.table.item(row,6).flags() & Qt.ItemFlag.ItemIsEnabled]
        for axis,combo in enumerate((self.sensitivity_x,self.sensitivity_y)):
            current=combo.currentData()
            with QSignalBlocker(combo):
                combo.clear()
                for path in paths: combo.addItem(path,path)
                combo.setCurrentIndex(paths.index(current) if current in paths else (min(axis,len(paths)-1)))

    def sensitivity_space(self,pair=None):
        space={}; selected={}
        for row,(path,_) in enumerate(self.rows):
            if pair is not None and path not in pair: continue
            item=self.table.item(row,6)
            if not item.flags() & Qt.ItemFlag.ItemIsEnabled: continue
            space[path]=dict(zip(('low','high','step'),[internal_value(path,float(self.table.item(row,i).text())) for i in (3,4,5)]))
            if item.checkState()==Qt.CheckState.Checked: selected[path]=space[path]
        return space if pair is not None else selected or space

    def current_sensitivity_pair(self):
        return [self.sensitivity_x.currentData(),self.sensitivity_y.currentData()]

    def change_sensitivity_view(self,*_):
        if self.worker and self.worker.isRunning(): return
        paired=self.sensitivity_mode.currentData()=='pair'
        self.sync_sensitivity_axes()
        self.sensitivity_pair_controls.setVisible(paired)
        self.sensitivity_pair_budget.setText(f'最多 {(2*self.sensitivity_radius.value()+1)**2} 组')
        self.sensitivity_button.setText('分析两个参数' if paired else '分析选中参数 ±5 步')
        self.restore_sensitivity(restore_editor=False)

    def ptrade_sensitivity_job(self, job):
        from .ptrade_runner import script_path, validate_job as validate_ptrade
        validate_ptrade(job)
        job.sensitivity_source_sha256 = hashlib.sha256(script_path(job.strategy_key).read_bytes()).hexdigest()
        return job

    def sensitivity_reference(self):
        base = deepcopy(self.tags.currentData())
        if self.job.backend_key == 'ptrade':
            from .ptrade_runner import params_for
            return params_for(base if base is not None else self.values(), self.job.strategy_key)
        if base and self.job.strategy_key in FLAT_ANALYSIS_KEYS:
            from quant.strategy.registry import get_strategy_spec
            return get_strategy_spec(self.job.strategy_key).parameter_schema.validate(base)
        return base

    def restore_sensitivity(self, restore_editor=True):
        ptrade = self.job.backend_key == 'ptrade'
        if ptrade and self.job.strategy_key != ES10_PTR_KEY: return
        if self.worker and self.worker.isRunning(): return
        from .parameter_sensitivity import make_sweep, make_pair_sweep, saved_sweeps, reuse_successes, sweep_validator
        paired=self.sensitivity_mode.currentData()=='pair'
        pair=self.current_sensitivity_pair() if paired else None
        radius=self.sensitivity_radius.value()
        self.clear_sensitivity_selection(paired)
        self.sensitivity_snapshot={}
        self._selected_sensitivity_id=None
        points=[]; latest=None
        if not paired or (all(pair) and pair[0]!=pair[1]):
            try:
                base=self.sensitivity_reference()
                if not base: raise ValueError('没有参考参数')
                job=self.current_job()
                if ptrade: self.ptrade_sensitivity_job(job)
                context=job.__dict__
                check=sweep_validator(context)
                history=saved_sweeps(self.store/'sensitivity',None,context)
                restore_space=restore_editor and not paired
                space=None if restore_space else self.sensitivity_space(pair)
                latest=next((s for s in history if s['config']==base and s.get('pair')==pair
                             and (space is None or s['space']==space)
                             and (not paired or s.get('radius')==radius)),None)
                if latest:
                    space=latest['space']
                    # Keep this grid's diagnostic/stop details; only validated successes supply chart values.
                    points=deepcopy(latest['points'])
                    for point in points:
                        point['total_return']=None
                        if point['status']=='成功': point.update(status='待运行',reason='无有效收益，需补算',report='')
                else:
                    space=self.sensitivity_space(pair) if space is None else space
                    points=make_pair_sweep(base,space,pair,radius,check=check) if paired else make_sweep(base,space,check=check)
                reuse_successes(points,history)
            except (OSError,ValueError,TypeError,KeyError,ArithmeticError):
                points=[]; latest=None
        if not latest and not any(p['status']=='成功' for p in points):
            self.draw_sensitivity([])
            self.sensitivity_progress.setText('尚未开始')
            self.sensitivity_status.setText(
                'X、Y 参数各自变化，其他参数固定为上方参考标签。上下界和步长取自参数表；灰格不代表零收益。' if paired else
                ('PTrade 本地回放：使用选中标签（未选标签时使用当前表值）；勾选维度优先。' if ptrade else
                 '选择上方参考参数标签后点击分析；勾选维度优先，否则分析所有可搜索数值维度。'))
            return
        if latest:
            self.sensitivity_snapshot={k:deepcopy(v) for k,v in latest.items() if k not in ('points','stopped')}
        elif paired:
            self.sensitivity_snapshot=dict(pair=pair,radius=radius)
        if latest and restore_space:
            state={path:dict(selected=path in space) for path,_ in self.rows}
            for path,spec in space.items():
                state[path].update({k:str(display_value(path,v)) for k,v in spec.items()})
            self._loading_tag=True
            try: self.restore_search_editor(state)
            finally: self._loading_tag=False
        # Preview doesn't create new parameter records; cached successes already have their original records.
        self.draw_sensitivity(points,register=False)
        self.sensitivity_progress.setText('已恢复｜'+self.sensitivity_progress.text())
        self.sensitivity_status.setText(self.sensitivity_reuse_summary(points)+'；点击分析只补算未成功的参数。')

    @staticmethod
    def sensitivity_reuse_summary(points):
        tasks={json.dumps(p['config'],sort_keys=True):p['status'] for p in points if p['status']!='跳过'}
        reused=sum(status=='成功' for status in tasks.values())
        return f'复用 {reused} 组 / 待补算 {len(tasks)-reused} 组（按完整参数组合去重）'

    def save_sensitivity_progress(self,points,stopped=False):
        folder=self.store/'sensitivity'
        try:
            folder.mkdir(parents=True,exist_ok=True)
            path=self._sensitivity_save_path
            temporary=path.with_suffix('.tmp')
            temporary.write_text(json.dumps({**self.sensitivity_snapshot,'points':points,'stopped':stopped},ensure_ascii=False,indent=2),encoding='utf-8')
            temporary.replace(path)
        except Exception as exc:
            self.log.append('敏感性分析保存失败：'+str(exc))

    def sensitivity_updated(self,points):
        self.draw_sensitivity(points)
        self.save_sensitivity_progress(points)

    def start_sensitivity(self):
        ptrade = self.job.backend_key == 'ptrade'
        if ptrade and self.job.strategy_key != ES10_PTR_KEY: return
        if self.worker and self.worker.isRunning(): return
        try:
            from .parameter_sensitivity import make_sweep, make_pair_sweep, SensitivityWorker, saved_sweeps, reuse_successes, sweep_validator
            base=self.sensitivity_reference()
            if not base: raise ValueError('请先在上方选择最优参数或已保存的参考参数。')
            if self.job.strategy_key not in EDITABLE_ANALYSIS_KEYS:
                raise ValueError('当前策略尚不支持参数敏感性分析。')
            job=self.current_job()
            if ptrade: self.ptrade_sensitivity_job(job)
            else: validate_job(job)
            check=sweep_validator(job.__dict__)
            paired=self.sensitivity_mode.currentData()=='pair'
            pair=self.current_sensitivity_pair() if paired else None
            if paired and (not all(pair) or pair[0]==pair[1]):
                raise ValueError('请选择两个不同的可搜索数值参数。')
            space=self.sensitivity_space(pair)
            if not space: raise ValueError('没有可分析的数值参数维度。')
            radius=self.sensitivity_radius.value()
            points=make_pair_sweep(base,space,pair,radius,check=check) if paired else make_sweep(base,space,check=check)
            history=saved_sweeps(self.store/'sensitivity',None,job.__dict__)
            reuse_successes(points,history)
            reuse_summary=self.sensitivity_reuse_summary(points)
            self.clear_sensitivity_selection(paired)
            self.sensitivity_snapshot=dict(reference=self.tags.currentText() or '当前参数表',config=base,space=space,
                search_editor=self.search_editor_state(),context=deepcopy(job.__dict__),time=datetime.now().isoformat(timespec='microseconds'))
            if paired: self.sensitivity_snapshot.update(pair=pair,radius=radius)
            self._sensitivity_save_path=self.store/'sensitivity'/(datetime.now().strftime('SENS-%Y%m%d-%H%M%S-%f')+'.json')
            self.draw_sensitivity(points)
            self.tabs.setCurrentWidget(self.sensitivity_tab)
            if not any(p['status']=='待运行' for p in points):
                self.sensitivity_progress.setText('已完成（复用历史结果）｜'+self.sensitivity_progress.text())
                self.sensitivity_status.setText(reuse_summary+'；无需重新回测。')
                same_grid=[s for s in history if s['config']==base and s.get('pair')==pair
                           and (not paired or s.get('radius')==radius) and s['space']==space]
                fresh=make_pair_sweep(base,space,pair,radius,check=check) if paired else make_sweep(base,space,check=check)
                if (any(p['status']=='成功' for p in points)
                        and any(p['status']=='待运行' for p in reuse_successes(fresh,same_grid))):
                    self.save_sensitivity_progress(points)
                return
            workers=1 if ptrade else self.sensitivity_workers.value()
            self.worker=SensitivityWorker(job,points,self,max_workers=workers)
            self.sensitivity_workers.setEnabled(False)
            self.worker.progress.connect(self.log.append)
            self.worker.updated.connect(self.sensitivity_updated)
            self.worker.done.connect(self.sensitivity_done)
            self.worker.finished.connect(self.worker_finished)
            self.sensitivity_button.setEnabled(False)
            self.sensitivity_mode.setEnabled(False); self.sensitivity_pair_controls.setEnabled(False)
            self.tags.setEnabled(False)
            self.sensitivity_stop.setEnabled(True)
            self.run_button.setEnabled(False); self.search_button.setEnabled(False)
            self.stop_button.setEnabled(True)
            scope=' × '.join(pair)+'；其他参数固定' if paired else f'{len(space)} 个单参数维度'
            self.sensitivity_status.setText(f"分析中：{self.sensitivity_snapshot['reference']}；{job.start_date}～{job.end_date}，{job.market_data_source}，{scope}，并行上限 {workers} 组。{reuse_summary}；参考配置、范围和步长已冻结。")
            self.tabs.setCurrentWidget(self.sensitivity_tab)
            self.period_combo.setEnabled(False); self.worker.start()
        except Exception as exc:
            QMessageBox.warning(self,'无法分析',str(exc))

    def stop_sensitivity(self):
        from .parameter_sensitivity import SensitivityWorker
        if isinstance(self.worker,SensitivityWorker) and self.worker.isRunning():
            self.worker.requestInterruption()
            self.sensitivity_stop.setEnabled(False)
            self.stop_button.setEnabled(False); self.search_stop.setEnabled(False)
            self.sensitivity_status.setText('正在停止分析：等待当前回测退出，已完成参数的收益图将保留并保存。')
            self.log.append('停止敏感性分析：保留已完成参数，未完成参数不记为零收益。')

    def sensitivity_done(self,points):
        self.draw_sensitivity(points)
        prefix='已停止' if self.worker.stopped else '分析完成'
        self.sensitivity_progress.setText(prefix+'｜'+self.sensitivity_progress.text())
        snapshot={**self.sensitivity_snapshot,'points':points,
                  'stopped':self.worker.stopped}
        self.save_sensitivity_progress(points,stopped=snapshot['stopped'])
        count=sum(p['status']=='成功' for p in points)
        prefix='已停止' if snapshot['stopped'] else '分析完成'
        hint=('两图共用同一批扣费收益；灰格为缺失或无效结果，点击可看原因。其他参数固定。'
              if snapshot.get('pair') else '每图仅改变一个参数，0 是原参考值；缺失点见图下说明。邻近点可能超过原最优收益，不自动移动中心。')
        self.sensitivity_status.setText(f"{prefix}：{snapshot['reference']}；{count}/{len(points)} 个有效点。{hint}")

    def draw_sensitivity(self,points,register=True):
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        if register and self.register_sensitivity_parameters(points,getattr(self,'sensitivity_snapshot',{})):
            self.refresh_tags()
        # Count actual backtests, not chart points: the shared centre runs once.
        tasks={json.dumps(p['config'],sort_keys=True):p['status'] for p in points if p['status']!='跳过'}
        completed=sum(status in ('成功','失败','仅供诊断') for status in tasks.values())
        failed=sum(status=='失败' for status in tasks.values())
        diagnostic=sum(status=='仅供诊断' for status in tasks.values())
        stopped=sum(status in ('已停止','未运行') for status in tasks.values())
        skipped=sum(p['status']=='跳过' for p in points)
        self.sensitivity_progress.setText(
            f'已完成 {completed} 个 / 剩余 {len(tasks)-completed} 个'
            f'（共 {len(tasks)} 组回测，仅供诊断 {diagnostic} 组，失败 {failed} 组，已停止或未运行 {stopped} 组，跳过 {skipped} 个越界或无效点）')
        snapshot=getattr(self,'sensitivity_snapshot',{})
        ids={ident:i for i,ident in enumerate(dict.fromkeys(r['id'] for r in self.runs),1)}
        for point in points:
            ident=self.identity(point['config'])
            point['parameter_id']=ident
            point['parameter_number']=ids.setdefault(ident,len(ids)+1)
        if points and snapshot.get('pair'):
            if self._sensitivity_pair_chart is None:
                from .sensitivity_pair_chart import SensitivityPairChart
                self.reset_sensitivity_charts()
                self._sensitivity_pair_chart=SensitivityPairChart()
                self._sensitivity_pair_chart.point_selected.connect(self.show_pair_sensitivity_point)
                self.sensitivity_layout.addWidget(self._sensitivity_pair_chart)
            chart=self._sensitivity_pair_chart
            chart.update_points(points,snapshot['radius'])
            if chart.selected is not None:
                self.show_pair_sensitivity_point(chart.points[chart.selected], rebind=False)
            return
        self.reset_sensitivity_charts()
        if not points:
            paired=self.sensitivity_mode.currentData()=='pair'
            message=('请选参考标签和两个参数，再点“分析两个参数”。' if paired else
                     '请先选择上方参考参数，再点击“分析选中参数 ±5 步”。')
            self.sensitivity_empty=QLabel('尚未生成参数敏感性图\n\n'+message+'\n相同参数及回测条件下的历史结果会自动恢复。')
            self.sensitivity_empty.setAlignment(Qt.AlignCenter)
            self.sensitivity_empty.setWordWrap(True)
            self.sensitivity_empty.setMinimumHeight(180)
            self.sensitivity_layout.addWidget(self.sensitivity_empty)
            return
        for parameter in dict.fromkeys(p['parameter'] for p in points):
            group=[p for p in points if p['parameter']==parameter]
            figure=Figure(figsize=(9,3),layout='constrained')
            ax=figure.add_subplot(111)
            x=[display_value(parameter,p['delta']) for p in group]
            y=[p['total_return']*100 if p['total_return'] is not None else float('nan') for p in group]
            line,=ax.plot(x,y,'o-',picker=6)
            centre=group[5]
            ax.axvline(0,color='#dc2626',linestyle='--',label='参考参数（0）')
            if centre['total_return'] is not None:
                ax.scatter([0],[centre['total_return']*100],color='#dc2626',zorder=5)
                ax.annotate(f"参考收益 {centre['total_return']:.2%}",
                            (0,centre['total_return']*100),xytext=(8,-16),va='top',
                            textcoords='offset points',fontfamily='Microsoft YaHei',color='#dc2626',
                            bbox=dict(facecolor='white',edgecolor='none',alpha=.85))
            if not any(p['total_return'] is not None for p in group):
                ax.set_yticks([])
                ax.text(.5,.55,'尚无有效收益数据（非 0%）\n' + ('中心参数优先回测，完成后立即显示' if any(p['status']=='待运行' for p in group) else '各参数点状态及原因见图下说明'),
                        transform=ax.transAxes,ha='center',fontfamily='Microsoft YaHei',
                        bbox=dict(facecolor='white',edgecolor='none',alpha=.9))
            ax.set_xticks(x)
            unit='（亿）' if parameter==AMOUNT_PATH else ''
            ax.set_xlabel('相对参考值的偏差'+unit,fontfamily='Microsoft YaHei',fontsize=8)
            ax.set_ylabel('总收益率 (%)',fontfamily='Microsoft YaHei',fontsize=8)
            ax.set_title(f"{parameter} ｜参考值 {display_value(parameter,centre['center']):g} ｜步长 {display_value(parameter,group[6]['delta']):g}",fontfamily='Microsoft YaHei',fontsize=9)
            ax.tick_params(labelsize=8)
            ax.grid(alpha=.2)
            ax.legend(prop={'family':'Microsoft YaHei','size':8})
            canvas=FigureCanvasQTAgg(figure); canvas.setFixedHeight(210)
            canvas.setMinimumWidth(0)
            canvas.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Fixed)
            self.sensitivity_layout.addWidget(canvas)
            canvas._sensitivity_group=group
            canvas._sensitivity_line=line
            canvas._selection_artist=None
            self._sensitivity_canvases.append(canvas)
            canvas.mpl_connect('pick_event',lambda event,c=canvas:self.pick_sensitivity_point(event,c))
            issues=[f"{p['offset']:+d}步：{p['reason'] or p['status']}" for p in group if p['status']!='成功']
            if issues:
                label=QLabel('；'.join(issues)); label.setWordWrap(True)
                self.sensitivity_layout.addWidget(label)
        QTimer.singleShot(0,self.fit_sensitivity_charts)

    def reset_sensitivity_charts(self):
        while self.sensitivity_layout.count():
            widget=self.sensitivity_layout.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        self._sensitivity_canvases=[]
        self._sensitivity_pair_chart=None

    def clear_sensitivity_selection(self, paired):
        self._selected_sensitivity_id=None
        if getattr(self,'_selected_pair_report',None):
            self.bind_selected_report(None)
        self._selected_pair_report=None
        if self._sensitivity_pair_chart is not None:
            self._sensitivity_pair_chart.select(None)
        self.sensitivity_selection.setText('点击热力图格子定位三维点、查看收益和报告。' if paired else '点击收益点查看参数编号、参数值与收益率。')
        self.sensitivity_selection.setToolTip('')

    def show_pair_sensitivity_point(self,point,rebind=True):
        pair=self.sensitivity_snapshot['pair']
        values='  ｜  '.join(f'{axis} {path} = {display_value(path,val):g}（{offset:+d} 步）'
                            for axis,path,val,offset in zip(('X','Y'),pair,point['pair_values'],point['pair_offsets']))
        score=point.get('total_return')
        status=f'扣费总收益 {score:.2%}' if score is not None else point['status']+(f"：{point['reason']}" if point['reason'] else '')
        ident=f"参数{point['parameter_number']} · {display_parameter_id(point['parameter_id'])} ｜ " if score is not None else ''
        self.sensitivity_selection.setText(f'{ident}{values} ｜ {status}')
        self.sensitivity_selection.setToolTip(json.dumps(point['config'],ensure_ascii=False,indent=2))
        report=point.get('report') or ''
        if rebind or getattr(self,'_selected_pair_report',None)!=report:
            self._selected_pair_report=report
            self.bind_selected_report(report)

    def eventFilter(self,watched,event):
        if (watched is getattr(self,'_tag_viewport',None)
                and event.type() in (QEvent.MouseButtonPress,QEvent.MouseButtonRelease)
                and event.button()==Qt.MouseButton.RightButton):
            if event.type()==QEvent.MouseButtonRelease:
                self.show_tag_delete_menu(event.position().toPoint(),event.globalPosition().toPoint())
            return True
        if hasattr(self,'sensitivity_scroll') and watched is self.sensitivity_scroll.viewport() and event.type()==QEvent.Resize:
            QTimer.singleShot(0,self.fit_sensitivity_charts)
        return super().eventFilter(watched,event)

    def fit_sensitivity_charts(self):
        canvases=self._sensitivity_canvases
        if not canvases:return
        margins=self.sensitivity_layout.contentsMargins()
        overhead=margins.top()+margins.bottom()+max(0,self.sensitivity_layout.count()-1)*self.sensitivity_layout.spacing()
        for index in range(self.sensitivity_layout.count()):
            widget=self.sensitivity_layout.itemAt(index).widget()
            if widget not in canvases:
                overhead+=widget.heightForWidth(self.sensitivity_scroll.viewport().width()-18) if widget.hasHeightForWidth() else widget.sizeHint().height()
        # Two dimensions share the visible height; more dimensions remain scrollable.
        height=max(160,(self.sensitivity_scroll.viewport().height()-overhead)//min(2,len(canvases)))
        for canvas in canvases:
            if canvas.height()!=height:canvas.setFixedHeight(height)

    def pick_sensitivity_point(self,event,canvas):
        if event.artist is not canvas._sensitivity_line or not len(event.ind):return
        line=canvas._sensitivity_line
        index=min(event.ind,key=lambda i:sum((a-b)**2 for a,b in zip(
            line.axes.transData.transform((line.get_xdata()[i],line.get_ydata()[i])),
            (event.mouseevent.x,event.mouseevent.y))))
        point=canvas._sensitivity_group[index]
        if point['total_return'] is None:return
        self.bind_selected_report(point.get('report'))
        self._selected_sensitivity_id=point['parameter_id']
        self.sensitivity_selection.setText(
            f"选中参数{point['parameter_number']} · {display_parameter_id(point['parameter_id'])} ｜ {point['parameter']} = {display_value(point['parameter'],point['value']):g} ｜总收益 {point['total_return']:.2%}")
        self.sensitivity_selection.setToolTip(json.dumps(point['config'],ensure_ascii=False,indent=2))
        for chart in self._sensitivity_canvases:
            if chart._selection_artist is not None:chart._selection_artist.remove();chart._selection_artist=None
            for p in chart._sensitivity_group:
                if p['parameter_id']==point['parameter_id'] and p['total_return'] is not None:
                    chart._selection_artist=chart.figure.axes[0].scatter(
                        [display_value(p['parameter'],p['delta'])],[p['total_return']*100],
                        s=100,facecolors='none',edgecolors='#f59e0b',linewidths=2,zorder=6)
            chart.draw_idle()

    def selected_search_paths(self):
        return [path for row,(path,_) in enumerate(self.rows)
                if self.table.item(row,6).checkState()==Qt.CheckState.Checked]

    def search_selection_path(self):
        return self.store/f'.search_selections_{analysis_display_id(self.job.strategy_key)}.json'

    def read_search_selections(self):
        path = self.search_selection_path()
        try:
            data=json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            legacy = self.store/f'.search_selections_{self.job.strategy_key}.json'
            if legacy == path:
                return {}
            try:
                data=json.loads(legacy.read_text(encoding='utf-8'))
            except FileNotFoundError:
                return {}
        if not isinstance(data,dict):
            raise ValueError('勾选记录格式错误')
        return data

    def remembered_search_selection(self):
        try:
            selected=self.read_search_selections().get(self._search_selection_key)
            if isinstance(selected,list) and all(isinstance(path,str) for path in selected):
                return selected
        except (OSError,ValueError) as exc:
            self.log.append(f'无法读取寻参勾选记录：{exc}')
        return None

    def remember_search_selection(self):
        # Keep local preferences separate from parameter values and run snapshots.
        temporary=None
        try:
            path=self.search_selection_path()
            state=self.read_search_selections()
            state[self._search_selection_key]=self.selected_search_paths()
            path.parent.mkdir(parents=True,exist_ok=True)
            with NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,
                                    prefix=path.stem+'.',suffix='.tmp',delete=False) as stream:
                temporary=Path(stream.name)
                json.dump(state,stream,ensure_ascii=False,indent=2)
            temporary.replace(path)
        except (OSError,ValueError) as exc:
            self.log.append(f'无法保存寻参勾选记录：{exc}')
            if temporary is not None:
                try: temporary.unlink(missing_ok=True)
                except OSError: pass

    def restore_search_selection(self,selected):
        selected=set(selected)
        with QSignalBlocker(self.table):
            for row,(path,_) in enumerate(self.rows):
                item=self.table.item(row,6)
                if item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    item.setCheckState(Qt.CheckState.Checked if path in selected else Qt.CheckState.Unchecked)

    def search_editor_state(self):
        # 保存所有行，包括未勾选的范围；当前值与搜索范围独立。
        return {path:dict(low=self.table.item(row,3).text(),high=self.table.item(row,4).text(),step=self.table.item(row,5).text(),selected=self.table.item(row,6).checkState()==Qt.CheckState.Checked) for row,(path,_) in enumerate(self.rows)}

    def restore_search_editor(self,state):
        for row,(path,_) in enumerate(self.rows):
            item=state.get(path)
            if not item: continue
            for col,key in ((3,'low'),(4,'high'),(5,'step')):
                if key in item: self.table.item(row,col).setText(str(item[key]))
            if self.table.item(row,6).flags() & Qt.ItemFlag.ItemIsUserCheckable:
                with QSignalBlocker(self.table):
                    self.table.item(row,6).setCheckState(Qt.CheckState.Checked if item.get('selected',False) else Qt.CheckState.Unchecked)

    def save_tag(self):
        try:
            c=self.values()
            stamp=datetime.now().strftime('%Y%m%d-%H%M%S-%f')
            name=f'参数标签-{stamp}'
            ident=self.identity(c); path=self.store/(ident+'-'+stamp+'.json')
            path.write_text(json.dumps(dict(name=name,id=ident,config=c,search_editor=self.search_editor_state(),search_editor_version=1),ensure_ascii=False,indent=2),encoding='utf-8')
            self.tag_search.clear()
            self.refresh_tags()
            index=self.tags.findData(str(path),Qt.ItemDataRole.UserRole+2)
            if index>=0:
                self.tags.setCurrentIndex(index)
        except Exception as exc: QMessageBox.warning(self,'保存失败',str(exc))

    def show_tag_delete_menu(self,position,global_position):
        index=self.tags.view().indexAt(position)
        if not index.isValid():
            return
        key=index.data(Qt.ItemDataRole.UserRole+2)
        if not key:
            return
        text=index.data()
        view=self.tags.view()
        row=index.row()
        scroll=view.verticalScrollBar().value()
        view.setCurrentIndex(index)

        def remove_entry():
            self.delete_tag_entry(key,text)
            QTimer.singleShot(1,self.tags,restore_popup)

        def restore_popup():
            # A modal confirmation can dismiss the combo popup on some platforms.
            if not self.tags.count():
                self.tags.hidePopup()
                return
            if not self.tags.isVisible():
                return
            if not view.isVisible():
                self.tags.showPopup()
            target=view.model().index(min(row,self.tags.count()-1),0)
            view.setCurrentIndex(target)
            view.verticalScrollBar().setValue(scroll)
            view.scrollTo(target)

        menu=QMenu(self)
        menu.addAction('删除').triggered.connect(remove_entry)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(global_position)

    def hidden_runs_path(self):
        return self.store/f'.hidden_parameter_runs_{self.job.strategy_key}.json'

    def hidden_run_ids(self):
        try:
            data=json.loads(self.hidden_runs_path().read_text(encoding='utf-8'))
        except FileNotFoundError:
            return set()
        if not isinstance(data,list) or not all(isinstance(item,str) for item in data):
            raise ValueError('已移除参数记录格式错误')
        return set(data)

    def delete_tag_entry(self,key,text):
        if not any(entry[3]==key for entry in self._tag_entries):
            return
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self,'正在运行','请先等待当前任务结束，再删除参数。')
            return
        is_run=key.startswith('run:')
        scope='只从参数下拉列表移除该项，回测记录保留。' if is_run else '只删除该标签，其他标签和回测记录保留。'
        question=f'删除 {text}？'+chr(10)*2+scope+'历史 Excel 报告保留。'
        answer=QMessageBox.question(self,'删除参数条目',question,
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No)
        if answer!=QMessageBox.StandardButton.Yes:
            return
        role=Qt.ItemDataRole.UserRole+2
        active_key=self.tags.currentData(role) or getattr(self,'_tag_selected_key',None)
        row=self.tags.findData(key,role)
        try:
            if is_run:
                hidden=self.hidden_run_ids() | {key.removeprefix('run:')}
                output=QSaveFile(str(self.hidden_runs_path()))
                payload=json.dumps(sorted(hidden),ensure_ascii=False,indent=2).encode('utf-8')
                if not output.open(QIODevice.OpenModeFlag.WriteOnly):
                    raise OSError(output.errorString())
                if output.write(payload)!=len(payload) or not output.commit():
                    raise OSError(output.errorString())
            else:
                path=Path(key)
                if path.is_symlink() or path.resolve().parent!=self.store.resolve() or not path.match('PS-*.json'):
                    raise ValueError('无效标签文件')
                path.unlink()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self,'删除失败',str(exc))
            return
        if active_key==key:
            self._tag_selected_key=None
            self._parameters_dirty=False
        self.refresh_tags()
        if active_key==key:
            if self.tags.count():
                self.tags.setCurrentIndex(min(max(row,0),self.tags.count()-1))
            else:
                self.defaults()
                self._parameters_dirty=False
                self.parameter_status.setText('当前为默认参数；运行使用表格当前值。')
        self.log.append(f'已从参数列表移除：{text}')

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
            self.log.append(f'已删除 {display_parameter_id(ident)}：{files} 个参数文件、{records} 条收益记录；历史报告保留。')
        except Exception as exc:
            QMessageBox.warning(self,'删除失败',str(exc))

    def load_tag(self,*args):
        if not self.tags.currentData():return
        c=self.tags.currentData()
        state=self.tags.currentData(Qt.ItemDataRole.UserRole+1) or {}
        key=self.tags.currentData(Qt.ItemDataRole.UserRole+2)
        # Labels with identical parameter values can still have different selections.
        self._search_selection_key=key if key and key.startswith('run:') else (
            'tag:'+Path(key).name if key else 'run:'+self.identity(c))
        self._loading_tag=True
        try:
            self.defaults(c)
            self.restore_search_editor(state)
        finally:
            self._loading_tag=False
        self._parameters_dirty=False
        if self.trade_details.isVisible(): self.trade_details.refresh()
        for index in range(self.tags.count()):
            self.tags.setItemText(index,self.tags.itemText(index).removesuffix(' · 已修改，未保存'))
        self.parameter_status.setText('已应用：'+self.tags.currentText()+'；运行使用表格当前值。')
        if hasattr(self,'single_stock'): self.single_stock.mark_stale()
        if not state:self.log.append('此历史标签未保存搜索范围，已显示默认建议范围；修改后保存为新标签即可保留。')
        self.sync_sensitivity_axes()
        remembered=self.remembered_search_selection()
        if remembered is not None:
            self.restore_search_selection(remembered)
        self.restore_sensitivity(restore_editor=not state and remembered is None)
        self.bind_selected_report(self.tag_report_path())

    def tag_report_path(self):
        key = self.tags.currentData(Qt.ItemDataRole.UserRole+2)
        return self.run_report_path(self._tag_runs.get(key))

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

    def current_job(self):
        job = deepcopy(self.job_provider() if hasattr(self,'job_provider') else self.job)
        if job.strategy_key != self.job.strategy_key:
            raise ValueError('主窗口策略已改变，请重新打开对应策略分析窗口。')
        job.backend_key = self.job.backend_key
        job.execution_period = self.period_combo.currentData()
        if job.backend_key == 'ptrade':
            from .ptrade_runner import engine_for, input_stamp
            engine_id = engine_for(job.strategy_key)
            job.strategy_params = {}
            job.resolved_strategy_params = {}
            job.data_stamp = input_stamp(job.strategy_key)
        else:
            engine_id = jq_engine_for(job.strategy_key)
            job.data_stamp = data_stamp(job.strategy_key)
        job.engine_id = engine_id
        return job

    def change_backend(self, *_):
        backend = self.backend_combo.currentData()
        old = self.job.backend_key
        if backend == old:
            return
        if self.worker is not None or (self.single_stock.worker and self.single_stock.worker.isRunning()):
            with QSignalBlocker(self.backend_combo):
                self.backend_combo.setCurrentIndex(self.backend_combo.findData(old))
            return
        self._backend_editors[old] = (deepcopy(self.base), self.job.execution_period,
            [[self.table.item(row,col).text() for col in (1,3,4,5)] for row in range(self.table.rowCount())],
            self.selected_search_paths())
        if old == 'joinquant':
            self._jq_job = deepcopy(self.job)
        ptrade = backend == 'ptrade'
        self.job = deepcopy(self._jq_job)
        self.job.backend_key = backend
        self.store = STORE/'ptrade'/self.job.strategy_key if ptrade else self._jq_store
        remembered = self._backend_editors.get(backend)
        from .ptrade_runner import period_for
        period = period_for(self.job.strategy_key) if ptrade else self.job.execution_period
        with QSignalBlocker(self.period_combo):
            self.period_combo.clear()
            for text,value in ([('1分钟' if period == '1m' else '日线',period)] if ptrade else self._jq_period_items):
                self.period_combo.addItem(text,value)
            self.period_combo.setCurrentIndex(self.period_combo.findData(remembered[1] if remembered else period))
        self.job = self.current_job()
        if self.job.strategy_key not in FIXED_ANALYSIS_BACKENDS:
            self._backend_settings.setValue(self._backend_setting_key, backend)
        self.best_config = None
        self.best_button.setEnabled(False)
        if ptrade and self.job.strategy_key != ES10_PTR_KEY:
            self.search_status.setText('此 PTrade 策略不支持自动寻参。')
        elif ptrade:
            self.search_status.setText('PTrade 本地分钟寻参：按本区间扣费总收益比较，可停止和续跑。')
        else:
            self.search_status.setText('尚未开始')
        self.replay_bar.hide(); self.replay_label.hide()
        self.log.clear()
        self._selected_pair_report = None
        self.reset_sensitivity_charts()
        self.draw_sensitivity([], register=False)
        self.bind_selected_report(None)
        self.runs = []
        self.results.setRowCount(0)
        history = self.store/'runs.json'
        if history.is_file():
            for record in json.loads(history.read_text(encoding='utf-8')):
                self.add_result(record)
        self._search_selection_key = 'default'
        initial_params = None
        if ptrade and self.job.strategy_key == ES10_PTR_KEY and not remembered:
            overrides = self._jq_job.effective_strategy_params()
            if overrides:
                from .ptrade_runner import source_parameters, params_for
                initial_params = params_for({**source_parameters(self.job.strategy_key), **overrides},
                                            self.job.strategy_key)
        self.defaults(initial_params, reset_selection=True)
        self.refresh_tags()
        if remembered:
            self.defaults(remembered[0])
            with QSignalBlocker(self.table):
                for row, values in enumerate(remembered[2]):
                    for col,value in zip((1,3,4,5),values):
                        self.table.item(row,col).setText(value)
            self.restore_search_selection(remembered[3])
        self.sync_sensitivity_axes()
        self.restore_sensitivity(restore_editor=False)
        ptrade_analysis = ptrade and self.job.strategy_key == ES10_PTR_KEY
        for pane in (self.single_stock,self.sensitivity_tab):
            self.tabs.setTabEnabled(self.tabs.indexOf(pane), not ptrade or ptrade_analysis)
        self.single_stock.set_ledger_only(ptrade_analysis)
        if ptrade_analysis:
            last = next((r['path'] for r in reversed(self.runs) if r.get('status')=='成功' and
                         r.get('context',{}).get('strategy_key')==self.job.strategy_key and
                         r.get('path') and Path(r['path']).is_file()), None)
            self.single_stock.bind_report(last)
        for name in ('training','inspector','coefficients'):
            if hasattr(self, name):
                self.tabs.setTabEnabled(self.tabs.indexOf(getattr(self,name)), not ptrade)
        self.copy_source.setVisible(ptrade and self.job.strategy_key != ES10_PTR_KEY)
        self.copy_source.setEnabled(False)
        self.setWindowTitle(f'策略分析 · {analysis_display_id(self.job.strategy_key)} · {"PTrade 本地回放" if ptrade else "BulletTrade 本地兼容引擎"}')
        self.update_backend_controls()

    def update_backend_controls(self):
        ptrade = self.job.backend_key == 'ptrade'
        if ptrade:
            from .ptrade_runner import unavailable
            reason = unavailable(self.job.strategy_key)
            self.parameter_status.setText(reason or 'PTrade 本地回放；尚未完成券商平台对照。')
        else:
            reason = '' if self.job.strategy_key in SUPPORTED else '该策略尚未适配聚宽账户回测。'
            self.parameter_status.setText(reason or '聚宽：运行使用表格当前值。')
        self.run_button.setEnabled(not reason)
        self.run_button.setToolTip(reason)
        search_enabled = not reason and (not ptrade or self.job.strategy_key == ES10_PTR_KEY
                                         and self.job.ptrade_source_variant == 'analysis')
        for control in (self.search_button, self.search_algorithm, self.search_budget, self.search_seed):
            control.setEnabled(search_enabled)
        self.sensitivity_button.setEnabled(not reason and (not ptrade or self.job.strategy_key == ES10_PTR_KEY))
        self.sensitivity_button.setToolTip(reason)
        self.sensitivity_workers.setEnabled(not ptrade and self.job.strategy_key in SMALL_CAP_EVENT_KEYS)
        self.period_combo.setEnabled(not ptrade and self.minute_supported)
        self.table.setEnabled(not reason and (ptrade or self.job.strategy_key in EDITABLE_ANALYSIS_KEYS))
        for label in ('保存为新标签','删除选中参数','恢复默认','校验参数','导出寻参配置','解除模型绑定'):
            button = self._action_buttons.get(label)
            if button:
                button.setEnabled(not ptrade or (not reason and label != '解除模型绑定' and (label != '导出寻参配置' or search_enabled)))

    def copy_ptrade_source(self):
        row = self.results.currentRow()
        if self.job.backend_key != 'ptrade' or self.job.strategy_key == ES10_PTR_KEY or row < 0:
            return
        try:
            report = Path(self.runs[row]['path'])
            source = report.with_name('strategy.py').read_bytes()
            cfg = json.loads(report.with_name('config.json').read_text(encoding='utf-8'))
            if cfg.get('backend_key') != 'ptrade' or hashlib.sha256(source).hexdigest() != cfg.get('strategy_sha256'):
                raise ValueError('源码与本次运行的哈希不一致')
            QGuiApplication.clipboard().setText(source.decode('utf-8-sig'))
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self,'无法复制源码',str(exc))

    def _change_period(self, *_):
        self.job.execution_period = self.period_combo.currentData()
        self.best_config = None
        self.best_button.setEnabled(False)
        self.show_help()
        self.refresh_tags()
        self.restore_sensitivity(restore_editor=False)

    def run_backtest(self):
        if self.worker and self.worker.isRunning(): return
        try:
            self.job=self.current_job()
            ptrade = self.job.backend_key == 'ptrade'
            if ptrade:
                from .ptrade_runner import validate_job as validate_ptrade, source_parameters
                validate_ptrade(self.job)
            else:
                validate_job(self.job)
            c=self.values(); self.running_config=deepcopy(c)
            self._run_search_editor=self.search_editor_state()
            params={**self.job.effective_strategy_params()}
            if ptrade: params = {} if c == source_parameters(self.job.strategy_key) else c
            elif self.job.strategy_key=='S000003': params['strategy_config']=c
            elif self.job.strategy_key in FLAT_ANALYSIS_KEYS: params=c
            job=replace(self.job,strategy_params=params,backtest_mode='event' if self.job.strategy_key.startswith('ES') else 'vector')
            self.active_job=job
            self.single_stock.bind_report(None)
            self.run_started.emit(job)
            self.run_button.setEnabled(False); self.search_button.setEnabled(False); self.stop_button.setEnabled(True); self.worker=Worker(job,self)
            self.show_replay_progress(0, '准备数据中')
            self.replay_label.show()
            self.replay_bar.show()
            self.worker.replay_progress.connect(self.show_replay_progress)
            self.worker.progress.connect(self.log.append); self.worker.progress.connect(self.run_progress.emit); self.worker.done.connect(self.finished_run)
            self.worker.finished.connect(self.worker_finished); self.period_combo.setEnabled(False); self.backend_combo.setEnabled(False); self.worker.start(); self.tabs.setCurrentWidget(self.log)
        except Exception as exc: QMessageBox.warning(self,'运行失败',str(exc))

    def show_replay_progress(self, value, label):
        self.replay_bar.setValue(value)
        text = f'回测进度 {value}%　{label}'
        self.replay_label.setText(text)
        self.replay_label.setToolTip(text)

    def finished_run(self,result,metadata=None):
        if isinstance(self.worker, Worker):
            if result.ok:
                self.show_replay_progress(100, '已完成')
            elif result.diagnostic_report_path:
                self.show_replay_progress(100, '已结束，仅供诊断')
            else:
                status = '仅供诊断' if result.diagnostic_report_path else ('已停止' if self.worker.isInterruptionRequested() or result.message == '回测已停止' else '失败')
                self.show_replay_progress(self.replay_bar.value(), status)
        if not isinstance(self.worker, SearchWorker):
            self.single_stock.bind_report(result.excel_path if result.ok else result.diagnostic_report_path)
            self.run_completed.emit(getattr(self,'active_job',self.job),result)
        if self.job.strategy_key not in EDITABLE_ANALYSIS_KEYS:
            self.log.append(result.message)
            return
        record=dict(time=datetime.now().isoformat(timespec='seconds'),id=self.identity(self.running_config),status='成功' if result.ok else ('已停止' if result.message=='回测已停止' else '失败'),message=result.message,path=result.excel_path or '',config=self.running_config,context=self.job.__dict__)
        if result.diagnostic_report_path:
            record.update(status='仅供诊断', path=result.diagnostic_report_path)
        if metadata:
            record.update(metadata)
        elif isinstance(self.worker, Worker):
            record['search_editor']=self._run_search_editor
        record.update(engine_id=result.engine_id,total_return=result.total_return)
        self.add_result(record); (self.store/'runs.json').write_text(json.dumps(self.runs,ensure_ascii=False,indent=2),encoding='utf-8'); self.tabs.setCurrentWidget(self.results); self.refresh_tags()

    def stop_backtest(self):
        from .parameter_sensitivity import SensitivityWorker
        if isinstance(self.worker,SensitivityWorker):
            self.stop_sensitivity()
            return
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption(); self.stop_button.setEnabled(False)
            self.search_stop.setEnabled(False)
            if isinstance(self.worker, SearchWorker):
                self.search_status.setText('正在停止：保存寻参断点；下次相同配置从未完成组合继续。')
            self.log.append('正在停止：等待当前数据读取/特征计算完成，在下一个检查点退出。')

    def worker_finished(self):
        worker = self.sender() or self.worker
        if worker is not None and not worker.isRunning():
            if self.worker is worker:
                self.worker = None
            worker.deleteLater()
        self.sensitivity_workers.setEnabled(self.job.strategy_key in SMALL_CAP_EVENT_KEYS)
        self.period_combo.setEnabled(self.minute_supported)
        self.sensitivity_button.setEnabled(self.job.strategy_key in SUPPORTED)
        self.sensitivity_mode.setEnabled(True); self.sensitivity_pair_controls.setEnabled(True)
        self.tags.setEnabled(True)
        self.sensitivity_stop.setEnabled(False)
        self.run_button.setEnabled(self.job.strategy_key in SUPPORTED); self.stop_button.setEnabled(False)
        self.search_button.setEnabled(self.job.strategy_key in SUPPORTED); self.search_stop.setEnabled(False)
        self.backend_combo.setEnabled(self.job.strategy_key not in FIXED_ANALYSIS_BACKENDS)
        if self.job.backend_key == 'ptrade': self.update_backend_controls()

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
        selected=self.selected_search_paths()
        thresholds={'decision.buy_threshold','decision.sell_threshold'}
        self.defaults(c)
        for row,(path,_) in enumerate(self.rows):
            if path in thresholds:
                for col,value in ((3,'0'),(4,'0.02'),(5,'0.005')): self.table.item(row,col).setText(value)
        self.log.append('利润寻优：使用主窗口当前数据区间，滚动训练，遍历买卖阈值，以扣费总收益最大排名。独立训练页的MSE不参与排名。')
        self.restore_search_selection(thresholds)
        try:
            self.start_search()
        finally:
            self.restore_search_selection(selected)

    def start_search(self):
        if self.worker is not None: return
        try:
            self.job=self.current_job()
            ptrade = self.job.backend_key == 'ptrade'
            if ptrade:
                from .ptrade_runner import validate_job as validate_ptrade
                if self.job.strategy_key != ES10_PTR_KEY or self.job.ptrade_source_variant != 'analysis':
                    raise ValueError('仅 ES_PTR_10 本地策略分析支持 PTrade 自动寻参')
                validate_ptrade(self.job)
            else:
                validate_job(self.job)
            base=self.values(); space={}
            if ptrade:
                from quant.strategy.es10_variants import PARAMETER_SCHEMA
                searchable = {d.name for d in PARAMETER_SCHEMA.definitions if d.searchable}
            for row,(path,_) in enumerate(self.rows):
                if self.table.item(row,6).checkState()==Qt.CheckState.Checked:
                    if ptrade and path not in searchable:
                        raise ValueError(f'{path} 不支持自动寻参')
                    lo,hi,step=[internal_value(path,float(self.table.item(row,i).text())) for i in (3,4,5)]
                    space[path]=dict(low=lo,high=hi,step=step)
            if not space: raise ValueError('请在参数表勾选参与搜索，并设置上下界和步长。')
            algorithm=self.search_algorithm.currentData()
            # 不再用100次随机预检断言无解；工作线程跳过非法组合并记录原因。
            self._search_editor_at_start=self.search_editor_state()
            self.worker=SearchWorker(self.job,base,space,algorithm,self.search_budget.value(),self.search_seed.value(),self)
            self.worker.progress.connect(self.log.append); self.worker.trial.connect(self.search_trial)
            self.worker.summary.connect(self.search_summary); self.worker.finished.connect(self.worker_finished)
            self.run_button.setEnabled(False); self.search_button.setEnabled(False); self.search_stop.setEnabled(True)
            self.best_config = None
            self.best_button.setEnabled(False); self.search_status.setText('搜索运行中：所有组合使用同一资金、日期、数据源和成本配置。')
            self.backend_combo.setEnabled(False); self.sensitivity_button.setEnabled(False)
            if ptrade:
                self.show_replay_progress(0, '准备寻参')
                self.replay_label.show(); self.replay_bar.show()
                self.worker.replay_progress.connect(self.show_replay_progress)
            message=f'开始收益寻优：{self.job.start_date}～{self.job.end_date}，资金{self.job.initial_capital}，最多{self.search_budget.value()}组；目标为扣费总收益最大。'
            self.log.append(message)
            if hasattr(self,'training'): self.training.log.append(message)
            self.tabs.setCurrentWidget(self.log); self.period_combo.setEnabled(False); self.worker.start()
        except Exception as exc:
            self.log.append('无法开始寻参：'+str(exc))
            if hasattr(self,'training'): self.training.log.append('无法开始寻参：'+str(exc))
            QMessageBox.warning(self,'无法开始寻参',str(exc))

    def search_trial(self,config,result,metadata):
        self.running_config=deepcopy(config)
        self.finished_run(result,dict(metadata,search_editor=self._search_editor_at_start))

    def search_summary(self,summary):
        self.best_config=summary['config']; self.best_button.setEnabled(self.best_config is not None)
        diagnostic=summary.get('diagnostics',{})
        if self.job.backend_key == 'ptrade':
            ended = '寻参失败' if summary.get('error') else ('寻参已停止' if summary['stopped'] else '寻参已结束')
            self.show_replay_progress(self.replay_bar.value() if summary['stopped'] or summary.get('error') else 100, ended)
        if summary.get('error'):
            self.search_status.setText('寻参失败：'+summary['error'])
            self.tabs.setCurrentWidget(self.log)
            return
        if diagnostic.get('outcome') in {'infeasible','attempt_limit'}:
            self.search_status.setText('范围无解，已跳过' if diagnostic['outcome']=='infeasible' else '达到采样尝试上限，详见日志（不代表无解）')
            self.tabs.setCurrentWidget(self.log)
            return
        score='无成功结果' if summary['score'] is None else f"最佳收益 {summary['score']:.2%}"
        self.search_status.setText(f"{'已停止' if summary['stopped'] else '搜索结束'}，完成 {summary['completed']} 组；{score}。仅为本次区间样本内结果。")

    def load_best(self):
        if self.best_config is None or self.worker is not None: return
        selected=self.selected_search_paths()
        self.defaults(self.best_config)
        self.restore_search_editor(self._search_editor_at_start)
        self.restore_search_selection(selected)
        self.tabs.setCurrentWidget(self.table)

    def add_result(self,r):
        self.runs.append(r); row=self.results.rowCount(); self.results.insertRow(row)
        self.write_result_row(row,r)

    def write_result_row(self,row,r):
        for col,key in enumerate(('time','id','status','message','path')):
            text = display_parameter_id(r[key]) if key == 'id' else r[key]
            if key == 'message' and isinstance(text, str) and text.startswith('PTrade 本地回放总收益 '):
                from .ptrade_runner import compact_replay_message
                text = compact_replay_message(text)
            self.results.setItem(row,col,QTableWidgetItem(text))
        for col,width in enumerate((160,220,60,480,280)):
            self.results.setColumnWidth(col,width)

    def show_run(self):
        row=self.results.currentRow()
        self.copy_source.setEnabled(
            self.job.backend_key == 'ptrade' and self.job.strategy_key != ES10_PTR_KEY
            and row >= 0 and bool(self.runs[row]['path']))
        if row>=0:
            record=self.runs[row]
            self.log.setPlainText(json.dumps(record,ensure_ascii=False,indent=2))
            self.bind_selected_report(self.run_report_path(record))

    def run_report_path(self, record):
        if not record or record.get('status') not in ('成功', '仅供诊断'):
            return None
        context = record.get('context', {})
        if (context.get('strategy_key') != self.job.strategy_key or
                context.get('backend_key', 'joinquant') != self.job.backend_key):
            return None
        return record.get('path')

    def bind_selected_report(self,path):
        path=str(path) if path and Path(path).is_file() else ''
        self.single_stock.bind_report(path or None)
        self.report_selected.emit(path)

    def compare_reports(self):
        root = Path(__file__).resolve().parents[1]/'reports'
        inputs = []
        for title, folder, pattern in [('聚宽', 'jq_local', 'report.xlsx'), ('PTrade', 'ptrade_local', 'metrics.json')]:
            path, _ = QFileDialog.getOpenFileName(self, f'选择 {title} 分析版报告', str(root/folder), f'{title} ({pattern})')
            if not path:
                return
            inputs.append(path)
        output, _ = QFileDialog.getSaveFileName(self, '保存逐日双引擎差异', str(root/'双引擎对比.xlsx'), 'Excel (*.xlsx)')
        if not output:
            return
        self.comparison_worker = ComparisonWorker(self, inputs, output)
        self.compare_button.setEnabled(False)
        self.compare_button.setText('正在比对…')
        self.comparison_worker.finished.connect(self.comparison_ready)
        self.comparison_worker.start()

    def comparison_ready(self):
        worker = self.comparison_worker
        self.compare_button.setEnabled(True)
        self.compare_button.setText('双引擎对比分析')
        if worker.error:
            QMessageBox.warning(self, '对比失败', worker.error)
        else:
            self.log.append('双引擎对比已保存：'+worker.output)
            QDesktopServices.openUrl(QUrl.fromLocalFile(worker.output))
        worker.deleteLater()
        self.comparison_worker = None

    def open_report(self):
        if self.tabs.currentWidget() is self.sensitivity_tab and self.sensitivity_mode.currentData()=='pair':
            report=getattr(self,'_selected_pair_report',None)
            if report and Path(report).is_file(): QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(report).resolve())))
            return
        row=self.results.currentRow()
        if row>=0 and self.runs[row]['path']: QDesktopServices.openUrl(QUrl.fromLocalFile(self.runs[row]['path']))

    def show_help(self):
        if self.job.backend_key == 'ptrade':
            from .ptrade_runner import unavailable
            self.help.setPlainText(unavailable(self.job.strategy_key) or (
                'LocalData-T 分钟近似回放；使用回调分钟收盘价模拟成交。' if self.job.strategy_key == ES10_PTR_KEY
                else 'LocalData-T 日线；收盘生成信号，下一根日线开盘撮合。'))
            return
        if self.job.strategy_key not in SUPPORTED:
            self.help.setPlainText('此策略尚未适配聚宽账户回测；原研究参数和历史报告保留，不生成新账户收益。')
            return
        if self.job.strategy_key in SMALL_CAP_EVENT_KEYS:
            industry = ('默认允许按后期行业资料回溯，非历史时点可见。' if self.job.strategy_key == 'ES000009'
                        else '默认行业仅用当日或更早快照。')
            self.help.setPlainText(f'{self.job.strategy_key}：昨日全市场小市值选股（不受主窗口股票数量限制），行业分散，默认隔周周五 09:55 调仓。以前收盘与 MA20/MA5 择时，盘中执行止损、开板检查与防御。默认启用450日涨停历史筛选；{industry}')
            return
        if self.job.strategy_key == 'ES000007':
            execution = '下一交易日09:31–09:35按个股分钟行情撮合。' if self.job.execution_period=='1m' else '下一交易日按日线开盘价和滑点撮合。'
            self.help.setPlainText('日线收盘确认信号，'+execution+('S7：每笔100股，不限资金和持仓数。' if self.job.strategy_key=='S000007' else 'ES7：信号日总市值最小者优先，同市值按代码，不递补；按实际成交和期末估值统计账户收益。'))
            return
        if self.job.strategy_key=='S000006':
            self.help.setPlainText('S6：继承S5搜索最优参数。收盘高于买入均线，信号日前N日负斜率占比≤阈值，信号日最新斜率≥负容忍度；缺失历史拒绝买入。A资格、量价突破和次日成交规则沿用S5。斜率单位为每日比例，0.0005=0.05%/日。默认值未经S6样本外验证。')
            return
        if self.job.strategy_key=='S000005':
            self.help.setPlainText('S5：收盘上穿建立A资格；连续跌破或深跌取消资格。A有效且放量突破前高、均线向上、强势收盘，才发出买入信号；次日开盘尝试成交，拒单过期。持仓不加仓，卖出不重置A。state_start为统一状态起点，不晚于回测开始；初始化历史不足会明确报告。下穿卖出均线退出，A失效不等于止损。参数未经样本外验证，当前寻参为样本内扣费收益比较。')
            return
        if self.job.strategy_key in FLAT_ANALYSIS_KEYS:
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

    def reject(self):
        # Escape bypasses closeEvent on a QDialog.
        if self.comparison_worker and self.comparison_worker.isRunning():
            return
        super().reject()

    def closeEvent(self,event):
        if self.comparison_worker and self.comparison_worker.isRunning():
            QMessageBox.information(self, '正在比对', '请等待差异报告生成后关闭窗口。')
            event.ignore()
            return
        if hasattr(self,'single_stock') and self.single_stock.worker and self.single_stock.worker.isRunning():
            self.single_stock.stop();event.ignore();return
        if hasattr(self,'training') and self.training.busy():
            self.training.stop()
            QMessageBox.information(self,'正在保存断点','训练暂停完成后可关闭窗口。')
            event.ignore(); return
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self,'正在回测','请等待当前回测结束后关闭窗口。'); event.ignore()
        else: event.accept()
