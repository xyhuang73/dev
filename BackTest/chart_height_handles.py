"""同一画布内的上下分隔条；仅调整相邻坐标轴高度，不改变行情或坐标范围。"""
from matplotlib.lines import Line2D
from PySide6.QtCore import Qt


class ChartHeightHandles:
    def __init__(self, canvas):
        self.canvas = canvas
        self.axes = []
        self.lines = []
        self.ratios = [3, 1, 1]
        self.drag = None
        canvas.mpl_connect('button_press_event', self.press)
        canvas.mpl_connect('motion_notify_event', self.motion)
        canvas.mpl_connect('button_release_event', self.release)
        canvas.mpl_connect('figure_leave_event', self.release)

    def attach(self, axes):
        # figure.clear() 后重新绑定；高度比例保留在控制器中。
        self.axes = list(axes)
        self.drag = None
        self.lines = []
        for _ in self.axes[:-1]:
            line = Line2D([], [], transform=self.canvas.figure.transFigure,
                          color='#cbd5e1', linewidth=5, solid_capstyle='round',
                          zorder=20)
            self.canvas.figure.add_artist(line)
            self.lines.append(line)
        self.update_lines()

    def update_lines(self):
        for i, line in enumerate(self.lines):
            upper, lower = self.axes[i].get_position(), self.axes[i+1].get_position()
            y = (upper.y0 + lower.y1) / 2
            line.set_data([upper.x0, upper.x1], [y, y])

    def hit(self, event):
        if event.x is None or event.y is None:
            return None
        width, height = self.canvas.figure.bbox.size
        for i, line in enumerate(self.lines):
            xs, ys = line.get_data()
            if xs[0]*width <= event.x <= xs[1]*width and abs(event.y-ys[0]*height) <= 7:
                return i
        return None

    def press(self, event):
        index = self.hit(event)
        if event.button == 1 and index is not None:
            self.drag = (index, event.y, self.axes[index].get_position().frozen(),
                         self.axes[index+1].get_position().frozen())

    def motion(self, event):
        if self.drag is None:
            if self.hit(event) is not None:
                self.canvas.setCursor(Qt.CursorShape.SizeVerCursor)
            else:
                self.canvas.unsetCursor()
            return
        if event.y is None:
            return
        index, start, upper, lower = self.drag
        # 保留轴间标签空间，且两个图都保留可见的最小高度。
        height = self.canvas.figure.bbox.height
        minimum = min(45 / height, (upper.height + lower.height) / 4)
        delta = max(min((event.y-start)/height, upper.height-minimum),
                    minimum-lower.height)
        self.axes[index].set_position([upper.x0, upper.y0+delta, upper.width, upper.height-delta])
        self.axes[index+1].set_position([lower.x0, lower.y0, lower.width, lower.height+delta])
        self.ratios = [ax.get_position().height for ax in self.axes]
        self.update_lines()
        self.canvas.draw_idle()

    def release(self, event):
        self.drag = None
        self.canvas.unsetCursor()
