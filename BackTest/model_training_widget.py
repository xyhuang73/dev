"""独立训练界面：任务目录就是可恢复断点，不依赖当前编辑的策略参数。"""
import json
from pathlib import Path
from uuid import uuid4
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QPushButton,QPlainTextEdit,QTextBrowser,QFileDialog,QMessageBox,QComboBox,QLabel
from quant.research.daily_ridge.trainer import train,load_model

ROOT=Path(__file__).resolve().parents[1]

# 稳定方法ID写入任务快照；旧任务未记录方法时沿用原训练器。
# 新算法在此注册显示名称及同签名入口，界面不需要添加新的按钮。
DEFAULT_TRAINING_METHOD='daily_ridge'
TRAINING_METHODS={DEFAULT_TRAINING_METHOD: ('日期块集成岭回归', train)}

def training_method(config):
    key=config.get('training_method',DEFAULT_TRAINING_METHOD)
    if key not in TRAINING_METHODS:
        raise ValueError('不支持的训练方法：'+str(key))
    return key

class TrainingWorker(QThread):
    progress=Signal(str)
    model_ready=Signal(str)
    def __init__(self,config,directory,resume,parent):
        super().__init__(parent); self.config=config; self.directory=directory; self.resume=resume
    def run(self):
        try:
            key=training_method(self.config)
            self.progress.emit('训练方法：'+TRAINING_METHODS[key][0])
            path=TRAINING_METHODS[key][1](self.config,self.directory,self.resume,self.isInterruptionRequested,self.progress.emit)
            if path: self.model_ready.emit(str(path)); self.progress.emit('训练完成：'+str(path))
        except Exception as exc: self.progress.emit('训练失败：'+str(exc))

class ModelTrainingWidget(QWidget):
    model_selected=Signal(str)
    model_ready=Signal(str)
    def __init__(self,strategy_id,parent=None,*,config_provider=None,profit_callback=None):
        super().__init__(parent); self.worker=None; self.strategy_id=strategy_id
        # QTabWidget会重新设置QObject父对象，业务调用不得依赖parent()。
        self.config_provider=config_provider
        self.profit_callback=profit_callback
        self.method_panel=QWidget(self)
        method_layout=QHBoxLayout(self.method_panel);method_layout.setContentsMargins(6,0,0,0)
        method_layout.addWidget(QLabel('训练方法'))
        self.method=QComboBox();self.method.setObjectName('training_method')
        for key,(label,_) in TRAINING_METHODS.items():self.method.addItem(label,key)
        self.method.setToolTip('选择新建任务的模型训练算法；当前提供日期块集成岭回归。继续已有任务使用断点记录的方法。')
        method_layout.addWidget(self.method)
        layout=QVBoxLayout(self); bar=QHBoxLayout(); layout.addLayout(bar)
        self.start=QPushButton('新建并训练'); self.resume=QPushButton('继续已有任务'); self.pause=QPushButton('暂停训练'); self.load=QPushButton('加载训练模型到策略')
        for b in (self.start,self.resume,self.pause,self.load): bar.addWidget(b)
        self.sync=QPushButton('同步策略训练参数'); bar.addWidget(self.sync); self.sync.clicked.connect(self.sync_config)
        self.profit=QPushButton('当前区间收益寻优'); bar.addWidget(self.profit); self.profit.clicked.connect(self.profit_search)
        self.pause.setEnabled(False)
        self.editor=QPlainTextEdit(); layout.addWidget(self.editor)
        c=json.loads((ROOT/'configs/research/daily_ridge.json').read_text(encoding='utf-8-sig')); c['strategy_id']=strategy_id
        self.editor.setPlainText(json.dumps(c,ensure_ascii=False,indent=2))
        self.editor.setReadOnly(True)
        self.log=QTextBrowser(); layout.addWidget(self.log)
        self.log.setText('新建并训练只拟合预测模型，不优化交易利润。点击当前区间收益寻优进行扣费回测选优。允许短历史时会明确记录实际训练日下限，至少60日。暂停在当前数据块或λ计算完成后生效。更改配置/代码请新建任务。')
        self.editor.hide(); self.sync.hide() # 参数统一从策略工作区读取
        self.start.clicked.connect(self.new_task); self.resume.clicked.connect(self.resume_task); self.pause.clicked.connect(self.stop); self.load.clicked.connect(self.load_task)
        from quant.research.contracts import ADAPTERS
        self.start.setEnabled(strategy_id in ADAPTERS)
    def profit_search(self):
        if self.busy():
            self.log.append('请先暂停正在运行的训练任务。'); return
        if self.profit_callback is None:
            self.log.append('未连接策略收益寻优入口。'); return
        self.log.append('已收到收益寻优请求，正在检查任务和策略参数……')
        try:
            self.profit_callback()
        except Exception as exc:
            self.log.append('收益寻优启动失败：'+str(exc))
            QMessageBox.warning(self,'收益寻优启动失败',str(exc))

    def sync_config(self):
        try:
            c=json.loads(self.editor.toPlainText())
            if self.config_provider is None: raise ValueError('未连接策略参数来源')
            strategy=self.config_provider()
            c['model']=strategy['model']; c.pop('lambdas',None); c.pop('window',None); c.pop('horizon',None)
            self.editor.setPlainText(json.dumps(c,ensure_ascii=False,indent=2))
            self.log.append('已同步训练参数；数据源和训练/验证日期保留，请核对。')
        except Exception as exc: QMessageBox.warning(self,'同步失败',str(exc))

    def busy(self): return self.worker is not None and self.worker.isRunning()
    def stop(self):
        if self.busy(): self.worker.requestInterruption(); self.log.append('正在保存断点，请等待暂停完成。')
    def launch(self,c,d,resume):
        if self.busy(): return
        key=training_method(c)
        self.method.setCurrentIndex(self.method.findData(key));self.method.setEnabled(False)
        self.log.append('任务目录：'+str(d)); self.start.setEnabled(False); self.resume.setEnabled(False); self.pause.setEnabled(True)
        self.worker=TrainingWorker(c,d,resume,self); self.worker.progress.connect(self.log.append); self.worker.model_ready.connect(self.model_ready.emit)
        self.worker.finished.connect(self.finished); self.worker.start()
    def finished(self):
        self.method.setEnabled(True)
        self.start.setEnabled(True); self.resume.setEnabled(True); self.pause.setEnabled(False)
    def new_task(self):
        try:
            strategy=self.config_provider()
            c=dict(strategy['training_setup']);c.update(strategy_id=self.strategy_id,model=strategy['model'])
            c['training_method']=self.method.currentData()
            self.launch(c,ROOT/'reports/training'/('TRAIN-'+uuid4().hex),False)
        except Exception as exc: QMessageBox.warning(self,'配置错误',str(exc))
    def resume_task(self):
        path,_=QFileDialog.getOpenFileName(self,'选择任务断点',str(ROOT/'reports/training'),'manifest.json (manifest.json)')
        if not path: return
        try:
            c=json.loads(Path(path).read_text(encoding='utf-8'))['config']
            if c['strategy_id']!=self.strategy_id: raise ValueError('任务策略不匹配')
            current=self.config_provider()
            if c.get('model')!=current.get('model'): raise ValueError('断点训练参数与当前工作区不同，请载入原标签后继续')
            self.editor.setPlainText(json.dumps(c,ensure_ascii=False,indent=2)); self.launch(c,Path(path).parent,True)
        except Exception as exc: QMessageBox.warning(self,'恢复失败',str(exc))
    def load_task(self):
        path,_=QFileDialog.getOpenFileName(self,'选择模型',str(ROOT/'reports/training'),'model.json (model.json)')
        if not path: return
        try:
            m=load_model(path)
            if m['config']['strategy_id']!=self.strategy_id: raise ValueError('模型策略不匹配')
            self.model_selected.emit(path); self.log.append('已载入模型；回测开始日期必须晚于 '+m['selected_through'])
        except Exception as exc: QMessageBox.warning(self,'加载失败',str(exc))
