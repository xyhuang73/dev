"""Selected-day model inspection and explicit manual coefficient adjustments."""
import math
import numpy as np
import pandas as pd
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QTableWidget,QTableWidgetItem,QMessageBox,QComboBox,QHeaderView
from quant.research.daily_ridge.dataset import FEATURES
from quant.research.daily_ridge.coefficient_adjustments import adjusted_models


class CoefficientWidget(QWidget):
    def __init__(self,owner):
        super().__init__(owner);self.owner=owner
        layout=QVBoxLayout(self)
        description=QLabel('买卖共用预测：μ=子模型预测均值，σ=子模型预测标准差。买入 B=μ−κ买×σ−往返成本；卖出 S=−μ+κ卖×σ−卖出成本。\n'
                           '每个子模型：预测=截距+Σ[β×(特征−训练均值)/训练标准差]。调整量加到每个子模型的标准化系数；0 保留训练值。\n'
                           '人工调整用于整个回测区间，是手动敏感性实验；查看历史结果后调参属于样本内探索。原训练模型不被覆盖。')
        description.setWordWrap(True);layout.addWidget(description)
        self.status=QLabel('先完成单股验证，再选择股票和诊断日期。');self.status.setWordWrap(True);layout.addWidget(self.status)
        self.scores=QLabel();self.scores.setWordWrap(True);layout.addWidget(self.scores)
        self.score_table=QTableWidget(0,7)
        self.score_table.setHorizontalHeaderLabels(['计算日期','评分（集成模型）','μ','分歧项 ±κσ','成本','评分值 / 门槛','计算口径与结果'])
        self.score_table.setMaximumHeight(135);layout.addWidget(self.score_table)
        self.adjustments=QTableWidget(5,3);self.adjustments.setHorizontalHeaderLabels(['系数','含义','人工调整量（可编辑）'])
        for i,(key,label) in enumerate(zip([*FEATURES,'intercept'],['价格动量','成交量相对强度','动量×量能','均线偏离/ATR','预测截距'])):
            for col,value in enumerate((key,label,'0')):
                item=QTableWidgetItem(value)
                if col!=2:item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.adjustments.setItem(i,col,item)
        self.adjustments.setMaximumHeight(210);self.adjustments.resizeColumnsToContents();layout.addWidget(self.adjustments)
        bar=QHBoxLayout();layout.addLayout(bar)
        for label,callback in [('选择股票/日期',lambda:owner.tabs.setCurrentWidget(owner.single_stock)),('应用系数调整',self.apply),('恢复训练系数',self.reset),('保存为新标签',owner.save_tag),('重新单股验证',lambda:owner.single_stock.verify())]:
            button=QPushButton(label);button.clicked.connect(lambda checked=False,callback=callback:callback());bar.addWidget(button)
        selector=QHBoxLayout();layout.addLayout(selector);selector.addWidget(QLabel('子模型'))
        self.model_selector=QComboBox();self.model_selector.setMinimumWidth(180);selector.addWidget(self.model_selector)
        selector.addWidget(QLabel('只筛选系数展示；买卖评分仍使用全部子模型的集成预测。'),1)
        self.model_selector.currentIndexChanged.connect(self.show_model)
        self.model_rows=[]
        self.prediction_label=QLabel();self.prediction_label.setWordWrap(True);layout.addWidget(self.prediction_label)
        self.prediction_context=''
        self.table=QTableWidget(0,9);self.table.setHorizontalHeaderLabels(['子模型','特征','当日值','训练均值','训练标准差','训练系数 β','已应用调整量','实际系数 β','当日贡献'])
        self.table.horizontalHeaderItem(3).setToolTip('该子模型抽中的训练样本逐特征平均；不是其他模型的平均。')
        self.table.horizontalHeaderItem(4).setToolTip('该子模型抽中的训练样本逐特征标准差（ddof=0）；小于1e-12时以1作归一化尺度。与子模型预测间的σ（ddof=1）不同。')
        self.table.setAlternatingRowColors(True);layout.addWidget(self.table,1)

    def sync(self):
        for i,key in enumerate([*FEATURES,'intercept']):
            self.adjustments.item(i,2).setText(str(self.owner.base.get('coefficient_adjustments',{}).get(key,0)))

    def apply(self):
        try:
            values={key:float(self.adjustments.item(i,2).text()) for i,key in enumerate([*FEATURES,'intercept'])}
            if not all(math.isfinite(v) for v in values.values()):raise ValueError('调整量必须是有限数值')
            c=self.owner.values();c['coefficient_adjustments']=values
            state=self.owner.search_editor_state()
            self.owner.defaults(c);self.owner.restore_search_editor(state)
            self.owner.parameters_changed();self.owner.single_stock.mark_stale()
            self.refresh()
        except Exception as exc:QMessageBox.warning(self,'系数调整失败',str(exc))

    def reset(self):
        for i in range(5):self.adjustments.item(i,2).setText('0')
        self.apply()

    def refresh(self):
        previous=self.model_selector.currentIndex()
        self.model_selector.blockSignals(True);self.model_selector.clear();self.model_selector.blockSignals(False)
        self.model_rows=[];self.table.setRowCount(0);self.scores.clear();self.score_table.setRowCount(0)
        self.prediction_label.clear();self.prediction_context=''
        single=self.owner.single_stock;b=single.bundle
        if not b or 'features' not in b or not single.date_selector.currentText():
            self.status.setText('先完成单股验证，再选择股票和诊断日期。');return
        date=pd.Timestamp(single.date_selector.currentText());symbol=single.symbol.currentText()
        snapshots=b.get('model_snapshots',[])
        applicable=[s for s in snapshots if ('date' in s and pd.Timestamp(s['date'])<=date) or ('ensemble' in s and pd.Timestamp(s['selected_through'])<date)]
        if not applicable:
            self.status.setText(f'{symbol} · {date:%Y-%m-%d}：该日没有可用训练模型；旧结果请重新验证。');return
        snap=applicable[-1];models=snap.get('models',snap.get('ensemble',[]))
        f=b['features'];rows=f[(f.vt_symbol==symbol)&(f.datetime==date)]
        if rows.empty or not models:return
        row=rows.iloc[-1];adjust=single.config.get('coefficient_adjustments',{})
        ident=self.owner.identity(single.config)
        tag=b.get('parameter_label') or ident
        horizon=single.config['model']['horizon']
        target=row.get('y',float('nan'));end=row.get('label_end_date',pd.NaT)
        target_text=f'事后真实标签 y={target:.10g}（{target:+.4%}），标签结束日 {pd.Timestamp(end):%Y-%m-%d}' if pd.notna(target) and pd.notna(end) else '真实标签 y 暂不可用（未来行情不足或标签缺失）'
        self.prediction_context=(f'参数标签：{tag} | 结果参数ID：{ident}\n'
                                 f'{symbol} · {date:%Y-%m-%d} · 预测目标 y=Open(t+{horizon+1})/Open(t+1)−1（交易日，毛收益，未扣费用）。'
                                 f'{target_text}；真实标签仅作事后对照，不参与当日预测。\n'
                                 f'集成 μ={row.predicted_mean:.10g}；预测分歧 σ={row.model_std:.10g}。')
        effective=adjusted_models(models,adjust)
        stale='【旧参数结果，需重新验证】' if single.result_stale else ''
        self.status.setText(f"{stale}{symbol} · {date:%Y-%m-%d} · 模型生效/截止：{snap.get('date',snap.get('selected_through'))} · {len(models)} 个子模型。下表对应已完成回测的系数；编辑调整量后需应用并重新验证。")
        self.scores.setText('评分列表使用单股验证选中日的集成预测。买卖门槛、分歧倍数在参数列表修改；无持仓卖出评分仅供试算。')
        self.fill_scores(b,single.config,row,date,symbol)
        data=[]
        for index,(raw,model) in enumerate(zip(models,effective),1):
            for j,key in enumerate(FEATURES):
                value=row.get(key,float('nan'));contribution=(value-raw['mean'][j])/raw['scale'][j]*model['beta'][j]
                data.append([index,key,value,raw['mean'][j],raw['scale'][j],raw['beta'][j],adjust.get(key,0),model['beta'][j],contribution])
            data.append([index,'intercept','—','—','—',raw['intercept'],adjust.get('intercept',0),model['intercept'],model['intercept']])
        self.model_rows=data
        self.model_selector.blockSignals(True)
        self.model_selector.addItems([f'子模型 {i}' for i in range(1,len(models)+1)])
        self.model_selector.setCurrentIndex(min(max(previous,0),len(models)-1))
        self.model_selector.blockSignals(False);self.show_model()

    def show_model(self,*args):
        selected=self.model_selector.currentIndex()+1
        data=[row for row in self.model_rows if row[0]==selected]
        if data:
            prediction=sum(row[8] for row in data)
            stale='【旧参数结果，需重新验证】' if self.owner.single_stock.result_stale else ''
            self.prediction_label.setText(f'{stale}子模型 {selected} 预测 ŷ={prediction:.10g}（{prediction:+.4%}）=四项贡献＋截距\n'+self.prediction_context)
        else:self.prediction_label.clear()
        self.table.setRowCount(len(data))
        for i,values in enumerate(data):
            for j,value in enumerate(values):
                item=QTableWidgetItem(format(value,'.10g') if isinstance(value,(float,np.floating)) else str(value))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable);self.table.setItem(i,j,item)
        self.table.resizeColumnsToContents()

    def fill_scores(self,b,config,row,date,symbol):
        d=config['decision'];mu=row.predicted_mean;s=row.model_std
        pos=b['positions']
        held=pos[(pos.vt_symbol==symbol)&(pos.datetime==date)] if not pos.empty else pos
        quantity=float(held.iloc[-1].quantity) if not held.empty else 0
        notional=quantity*row.close if quantity>0 else b.get('initial_capital',0)*config['portfolio']['weight_max']
        costs=b.get('execution_costs')
        sell_cost=float('nan')
        if costs and math.isfinite(notional) and notional>0:
            tax=.0005 if date>=pd.Timestamp('2023-08-28') else .001
            sell_cost=max(costs['minimum_commission'],notional*costs['commission_rate'])/notional+tax+.00001+costs['slippage_bps']/10000
        basis=f'按当日持仓 {quantity:g} 股及收盘价重算' if quantity>0 else f'无持仓试算：假设卖出金额 {notional:g} 元（初始资金×仓位上限），不代表卖单'
        if costs is None:basis='旧结果缺少费用配置，请重新单股验证'
        data=[]
        for label,mean,uncertainty,cost,threshold,scope in [
            ('买入 B',mu,-d['buy_uncertainty_weight']*s,row.estimated_cost,d['buy_threshold'],'当日集成预测及回测往返成本；满足评分不等于可成交'),
            ('卖出 S',-mu,d['sell_uncertainty_weight']*s,sell_cost,d['sell_threshold'],basis+'；强制退出优先'),
        ]:
            score=mean+uncertainty-cost
            verdict='满足严格大于门槛' if score>threshold else '未超过门槛'
            if not math.isfinite(score):verdict='无法计算'
            data.append([f'{date:%Y-%m-%d}',label,mu,uncertainty,cost,f'{score:.10g} / {threshold:g}',scope+'；'+verdict])
        self.score_table.setRowCount(2)
        for i,values in enumerate(data):
            for j,value in enumerate(values):
                text=f'{value:.10g}' if isinstance(value,(float,np.floating)) else str(value)
                item=QTableWidgetItem(text);item.setToolTip(text);item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.score_table.setItem(i,j,item)
        self.score_table.resizeColumnsToContents()
        self.score_table.setColumnWidth(5,190)
        self.score_table.horizontalHeader().setSectionResizeMode(6,QHeaderView.ResizeMode.Stretch)
        self.score_table.resizeRowsToContents()
