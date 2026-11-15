"""参数允许范围：训练、回测与搜索共用校验，不将合法值静默截断。"""
import math
from PySide6.QtWidgets import QStyledItemDelegate,QDoubleSpinBox,QSpinBox,QMessageBox

def check_bounds(value,low,high,step,path):
    if not all(math.isfinite(float(x)) for x in (value,low,high,step)):raise ValueError(path+' 必须是有限数值')
    if low>high or step<=0:raise ValueError(path+' 下限不得超过上限，步长须大于0')
    if not low<=value<=high:raise ValueError(f'{path} 当前值{value}超出允许范围[{low}, {high}]，请同时调整范围或当前值')

class RangeDelegate(QStyledItemDelegate):
    def createEditor(self,parent,option,index):
        table=self.parent(); dialog=table.window()
        if index.column()==1:
            try:
                import json
                value=json.loads(index.data())
                if type(value) not in (int,float):return super().createEditor(parent,option,index)
                lo=float(table.item(index.row(),3).text());hi=float(table.item(index.row(),4).text())
                editor=QSpinBox(parent) if type(value) is int else QDoubleSpinBox(parent)
                if isinstance(editor,QDoubleSpinBox):editor.setDecimals(10)
                editor.setRange(int(lo) if type(value) is int else lo,int(hi) if type(value) is int else hi)
                return editor
            except (ValueError,TypeError):pass
        return super().createEditor(parent,option,index)
    def setEditorData(self,editor,index):
        if isinstance(editor,(QSpinBox,QDoubleSpinBox)):editor.setValue(float(index.data()) if isinstance(editor,QDoubleSpinBox) else int(index.data()))
        else:super().setEditorData(editor,index)
    def setModelData(self,editor,model,index):
        if isinstance(editor,(QSpinBox,QDoubleSpinBox)):
            editor.interpretText();model.setData(index,str(editor.value()))
        else:super().setModelData(editor,model,index)
