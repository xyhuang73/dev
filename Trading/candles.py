"""Compact price view: historical bars explicitly labeled, never used as execution quotes."""

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W


class Candles(W.QWidget):
    def __init__(self):
        super().__init__()
        self.bars = []
        self.setMinimumSize(175, 130)

    def paintEvent(self, event):
        pen = G.QPainter(self)
        rect = self.rect().adjusted(8, 8, -8, -22)
        pen.fillRect(self.rect(), G.QColor("#152332"))
        pen.setPen(G.QColor("#c9d9e6"))
        if not self.bars:
            pen.drawText(rect, C.Qt.AlignCenter, "等待已完成日K")
            return
        lo = min(row[3] for row in self.bars)
        hi = max(row[2] for row in self.bars)

        def y(value):
            return int(
                rect.bottom() - (value - lo) / max(0.01, hi - lo) * rect.height()
            )

        dx = rect.width() / len(self.bars)
        for i, (_, op, h, l, cl) in enumerate(self.bars):
            x = int(rect.left() + (i + 0.5) * dx)
            color = G.QColor("#ff7373" if cl >= op else "#51ce9b")
            pen.setPen(color)
            pen.drawLine(x, y(h), x, y(l))
            pen.fillRect(
                int(x - dx * 0.28),
                min(y(op), y(cl)),
                max(1, int(dx * 0.56)),
                max(1, abs(y(op) - y(cl))),
                color,
            )
        pen.setPen(G.QColor("#c9d9e6"))
        pen.drawText(8, self.height() - 4, f"{self.bars[0][0]} — {self.bars[-1][0]}")
