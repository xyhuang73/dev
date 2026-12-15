"""Qt presentation for a single paired sweep; both axes use the same results."""
from math import isfinite

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.colors import Normalize
from matplotlib.figure import Figure
from matplotlib.ticker import PercentFormatter
from mpl_toolkits.mplot3d.art3d import Poly3DCollection
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QSizePolicy


class SensitivityPairChart(FigureCanvasQTAgg):
    point_selected = Signal(object)

    def __init__(self):
        super().__init__(Figure(figsize=(9, 4), layout='constrained'))
        self.setMinimumWidth(0)
        self.setMinimumHeight(360)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.points = {}
        self.selected = None
        self.heat = self.surface = None
        self.selection_artists = []
        self.mpl_connect('button_press_event', self._on_click)

    def update_points(self, points, radius):
        from matplotlib import colormaps
        view = (self.surface.elev, self.surface.azim) if self.surface else (28, -55)
        self.points = {tuple(p['pair_offsets']): p for p in points}
        self.limit = radius
        n = 2*radius + 1
        scores = np.full((n, n), np.nan)
        steps = range(-radius, radius+1)
        for (x, y), p in self.points.items():
            r = p.get('total_return')
            if p['status'] == '成功' and r is not None and isfinite(r):
                scores[y+radius, x+radius] = r*100
        finite = scores[np.isfinite(scores)]
        low, high = (float(finite.min()), float(finite.max())) if finite.size else (0, 1)
        if low == high:
            low, high = low-.5, high+.5
        norm = Normalize(low, high)
        cmap = colormaps['viridis'].with_extremes(bad='#e5e7eb')
        self.figure.clear()
        self.selection_artists = []
        self.heat = heat = self.figure.add_subplot(121)
        self.surface = surface = self.figure.add_subplot(122, projection='3d', computed_zorder=False)
        image = heat.imshow(scores, origin='lower', extent=(-radius-.5, radius+.5)*2,
                            cmap=cmap, norm=norm, interpolation='nearest')
        if finite.size:
            cb = self.figure.colorbar(image, ax=[heat, surface], shrink=.8, pad=.04, format=PercentFormatter(100))
            cb.set_label('扣费总收益', fontfamily='Microsoft YaHei')
        heat.set_title('热力图（点击格子）', fontfamily='Microsoft YaHei')
        surface.set_title('三维网格（拖动旋转）', fontfamily='Microsoft YaHei')
        for ax in (heat, surface):
            # Full parameter names are displayed in the selectors above the chart.
            ax.set_xlabel('X / 步', fontfamily='Microsoft YaHei')
            ax.set_ylabel('Y / 步', fontfamily='Microsoft YaHei')
            ax.set_xticks(list(steps) if ax is heat else list(steps)[::max(1,radius//2)])
            ax.set_yticks(list(steps) if ax is heat else list(steps)[::max(1,radius//2)])
            ax.tick_params(labelsize=8)
        if radius <= 2:
            for x, y in self.points:
                score = scores[y+radius,x+radius]
                label = f'{score:.2f}%' if isfinite(score) else '—'
                luminance = np.dot(cmap(norm(score))[:3], (.2126,.7152,.0722)) if isfinite(score) else 1
                heat.text(x,y,label,ha='center',va='center',fontsize=8,
                          color='black' if luminance > .53 else 'white')
        surface.zaxis.set_major_formatter(PercentFormatter(100))
        surface.set(xlim=(-radius,radius), ylim=(-radius,radius), zlim=(low,high))
        surface.view_init(*view)
        vertices, shades = [], []
        for yi in range(n-1):
            for xi in range(n-1):
                corners = [(xi,yi),(xi+1,yi),(xi+1,yi+1),(xi,yi+1)]
                z = [scores[y,x] for x,y in corners]
                if np.isfinite(z).all():
                    vertices.append([(x-radius,y-radius,r) for (x,y),r in zip(corners,z)])
                    shades.append(cmap(norm(np.mean(z))))
        if vertices:
            surface.add_collection3d(Poly3DCollection(vertices,facecolors=shades,edgecolors='#374151',
                                                       linewidths=.55,zorder=2))
        yi, xi = np.where(np.isfinite(scores))
        if xi.size:
            surface.scatter(xi-radius,yi-radius,scores[yi,xi],c=scores[yi,xi],cmap=cmap,norm=norm,
                            s=13,depthshade=False,zorder=3)
        else:
            surface.text2D(.5,.53,'暂无有效回测收益',transform=surface.transAxes,ha='center',
                           fontfamily='Microsoft YaHei')
        self.scores = scores
        self.select(self.selected)

    def _on_click(self, event):
        if event.inaxes is not self.heat or event.button != 1 or event.xdata is None or event.ydata is None:
            return
        key = (int(np.floor(event.xdata+.5)),int(np.floor(event.ydata+.5)))
        if key in self.points:
            self.select(key)
            self.point_selected.emit(self.points[key])

    def select(self, key):
        from matplotlib.patches import Rectangle
        for artist in self.selection_artists:
            artist.remove()
        self.selection_artists = []
        self.selected = key if key in self.points else None
        if self.selected is not None:
            x, y = self.selected
            self.selection_artists.append(self.heat.add_patch(Rectangle((x-.5,y-.5),1,1,fill=False,
                edgecolor='#f97316',linewidth=2.5,clip_on=False,zorder=5)))
            score = self.scores[y+self.limit,x+self.limit]
            if isfinite(score):
                bottom = self.surface.get_zlim()[0]
                guide, = self.surface.plot([x,x],[y,y],[bottom,score],'--',color='#f97316',zorder=6)
                mark = self.surface.scatter([x],[y],[score],c='#f97316',edgecolors='white',
                                            linewidths=1,s=72,depthshade=False,zorder=7)
                self.selection_artists.extend((guide,mark))
        self.draw_idle()
