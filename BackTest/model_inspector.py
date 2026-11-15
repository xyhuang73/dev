"""模型训练产物只读查看器；不把拟合系数混入可寻优超参数。"""
import json
from pathlib import Path
import numpy as np
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QPushButton,QComboBox,QLabel,QTableWidget,QTableWidgetItem,QFileDialog,QMessageBox,QAbstractItemView
from matplotlib.figure import Figure
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg

class ModelInspector(QWidget):
    def __init__(self,parent=None):
        super().__init__(parent); self.snapshots=[]
        layout=QVBoxLayout(self); bar=QHBoxLayout();layout.addLayout(bar)
        button=QPushButton('打开模型或回测训练快照');button.clicked.connect(self.choose);bar.addWidget(button)
        self.selector=QComboBox();bar.addWidget(self.selector);self.selector.currentIndexChanged.connect(self.render)
        self.info=QLabel('尚未加载训练结果。训练成功后自动展示，也可打开model.json或*.models.json。');self.info.setWordWrap(True);layout.addWidget(self.info)
        self.table=QTableWidget(0,6);self.table.setHorizontalHeaderLabels(['模型序号','参数/特征','标准化均值','标准化尺度','拟合系数β','截距'])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);layout.addWidget(self.table)
        self.figure=Figure(figsize=(7,3));self.canvas=FigureCanvasQTAgg(self.figure);layout.addWidget(self.canvas)
    def choose(self):
        path,_=QFileDialog.getOpenFileName(self,'查看训练参数','reports','JSON (*.json)')
        if path:self.open_path(path)
    def open_path(self,path):
        try:
            data=json.loads(Path(path).read_text(encoding='utf-8-sig'))
            snapshots=data if isinstance(data,list) else [data]
            if not snapshots or not all(isinstance(s,dict) and (s.get('ensemble') or s.get('models') or 'beta' in s) for s in snapshots):raise ValueError('文件不包含已训练模型；参数标签或失败任务不是模型产物')
            self.snapshots=snapshots;self.path=str(path)
            self.selector.blockSignals(True);self.selector.clear()
            for i,s in enumerate(snapshots):self.selector.addItem(str(s.get('date',s.get('selected_through',f'模型 {i+1}'))))
            self.selector.blockSignals(False);self.selector.setCurrentIndex(len(snapshots)-1);self.render()
        except Exception as exc:QMessageBox.warning(self,'无法查看模型',str(exc))
    def render(self,*args):
        index=self.selector.currentIndex()
        if not 0<=index<len(self.snapshots):return
        s=self.snapshots[index];models=s.get('ensemble') or s.get('models') or [s]
        features=s.get('features') or ['m','z','mz','d'][:len(models[0]['beta'])]
        self.table.setRowCount(sum(len(m['beta']) for m in models));row=0
        for i,m in enumerate(models):
            for j,beta in enumerate(m['beta']):
                vals=[i+1,features[j],(m.get('mean') or m.get('center'))[j],m['scale'][j],beta,m['intercept']]
                for col,v in enumerate(vals):self.table.setItem(row,col,QTableWidgetItem(f'{v:.8g}' if isinstance(v,float) else str(v)))
                row+=1
        self.table.resizeColumnsToContents()
        self.info.setText(f'文件：{self.path}\n模型数：{len(models)}；训练标签截止：{s.get("trained_through",s.get("label_end_max","未记录"))}。β作用于标准化特征；μ与s随股票/日期变化，见回测报告“模型预测诊断”，不是固定训练系数。历史文件在此仅查看，不表示可加载交易。')
        self.figure.clear();ax=self.figure.add_subplot(111);betas=np.asarray([m['beta'] for m in models]);ax.bar(features,betas.mean(0),yerr=betas.std(0),capsize=5);ax.axhline(0,color='gray');ax.set_title('Standardized coefficients: mean +/- std across models');self.figure.tight_layout();self.canvas.draw_idle()
