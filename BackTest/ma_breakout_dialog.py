"""S4 parameter and research window; expensive jobs execute off the UI thread."""
from dataclasses import replace
import json
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QDialog,QVBoxLayout,QFormLayout,QSpinBox,QDoubleSpinBox,QPushButton,QTextBrowser,QLabel
from quant.strategy.ma_breakout import SCHEMA
from BackTest.ma_breakout_backtest_runner import run_ma_breakout_backtest
from quant.research.ma_breakout_study import run_study


class Worker(QThread):
    progress = Signal(str)
    result = Signal(object)
    def __init__(self,job,study,parent):
        super().__init__(parent); self.job=job;self.study=study
    def run(self):
        try:
            self.job.cancel_check=self.isInterruptionRequested
            if self.study:
                path,summary=run_study(self.job,progress=self.progress.emit,cancel_check=self.isInterruptionRequested)
                self.result.emit((str(path),summary))
            else:
                self.result.emit(run_ma_breakout_backtest(self.job,progress=self.progress.emit))
        except Exception as exc:
            self.result.emit(str(exc))


class MaBreakoutDialog(QDialog):
    run_started = Signal(object)
    run_progress = Signal(str)
    run_completed = Signal(object,object)
    def __init__(self,job,parent=None):
        super().__init__(parent);self.job=job;self.worker=None
        self.setWindowTitle('S4 单均线突破 · 参数与寻优');self.resize(760,600)
        layout=QVBoxLayout(self)
        layout.addWidget(QLabel('收盘交叉 → 次日开盘；寻优按日期60%训练 / 20%验证 / 20%最终测试。'))
        form=QFormLayout();layout.addLayout(form);self.controls={}
        params=SCHEMA.validate(job.effective_strategy_params())
        for field in SCHEMA.definitions:
            box=QSpinBox() if field.value_type=='int' else QDoubleSpinBox()
            if isinstance(box,QDoubleSpinBox):box.setDecimals(5);box.setSingleStep(.0001)
            box.setRange(field.minimum,field.maximum);box.setValue(params[field.name])
            form.addRow(field.description or field.name,box);self.controls[field.name]=box
        self.run_button=QPushButton('运行当前参数');self.study_button=QPushButton('寻优 N=10 / 20 / 40 / 60')
        self.cancel_button=QPushButton('停止');self.cancel_button.setEnabled(False)
        for button in (self.run_button,self.study_button,self.cancel_button):layout.addWidget(button)
        self.log=QTextBrowser();layout.addWidget(self.log)
        self.run_button.clicked.connect(lambda:self.start(False));self.study_button.clicked.connect(lambda:self.start(True))
        self.cancel_button.clicked.connect(lambda:self.worker.requestInterruption() if self.worker else None)
    def start(self,study):
        current=self.job_provider() if hasattr(self,'job_provider') else self.job
        params={k:box.value() for k,box in self.controls.items()}
        self.active_job=replace(current,strategy_key='S000004',backtest_mode='vector',strategy_params=params)
        self.run_button.setEnabled(False);self.study_button.setEnabled(False);self.cancel_button.setEnabled(True)
        self.run_started.emit(self.active_job)
        self.worker=Worker(self.active_job,study,self)
        self.worker.progress.connect(self.log.append);self.worker.progress.connect(self.run_progress.emit)
        self.worker.result.connect(self.finished_result)
        self.worker.finished.connect(self.finished_worker);self.worker.start()
    def finished_worker(self):
        self.run_button.setEnabled(True);self.study_button.setEnabled(True);self.cancel_button.setEnabled(False)
    def finished_result(self,result):
        if isinstance(result,tuple):
            self.log.append('研究报告目录：'+result[0]+'\n'+json.dumps(result[1],ensure_ascii=False,indent=2))
        elif isinstance(result,str):self.log.append(result)
        else:
            self.log.append(result.message)
            self.run_completed.emit(self.active_job,result)
    def closeEvent(self,event):
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption();self.log.append('正在停止，请等待完成后关闭。');event.ignore()
        else:super().closeEvent(event)
