"""Plot helper used by dashboard. The live event queue is the original WorkerBridge FIFO."""
from __future__ import annotations

from pathlib import Path


class LinePlot:
    """Render multi-series curves on the original app's Matplotlib canvas; no UI calls from workers."""

    def __init__(self, figure, *, line_width=1.7, point_size=3, background="#fcfdfe", font_path=None):
        self.figure = figure
        self.line_width, self.point_size = line_width, point_size
        self.font_path = font_path
        if font_path is not None and Path(font_path).is_file():
            from matplotlib import font_manager
            font_manager.fontManager.addfont(str(font_path))
            family = font_manager.FontProperties(fname=str(font_path)).get_name()
            import matplotlib
            matplotlib.rcParams['font.sans-serif'] = [family, 'DejaVu Sans']
            matplotlib.rcParams['axes.unicode_minus'] = False
        self.series: dict[str, tuple[list[float], list[float]]] = {}

    def reset(self):
        self.series.clear()

    def update(self, name: str, x: float, y: float | None):
        if y is None or y != y:
            return
        xs, ys = self.series.setdefault(name, ([], []))
        if xs and x <= xs[-1]:
            ys[-1] = y
        else:
            xs.append(x)
            ys.append(y)

    def render(self, caption: str = ""):
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        colors = {"胜率": "#1b6ca8", "训练胜率": "#6394b7", "评测步数": "#c2731d", "训练步数": "#d5a36d",
                  "KL": "#296254", "熵": "#774699", "训练收益": "#b04e73", "非法动作": "#bb2a2a"}
        drawable = [(name, xs, ys) for name, (xs, ys) in self.series.items() if xs]
        if not drawable:
            ax.text(.5, .5, "等待训练数据", ha="center", va="center", color="#526271", transform=ax.transAxes)
            ax.set_xticks([])
            ax.set_yticks([])
            ax.set_title("PPO / 训练监控", loc="left", color="#24384b", weight="bold")
        else:
            for name, xs, ys in drawable:
                ax.plot(xs, ys, lw=self.line_width, marker="o", ms=self.point_size, label=name, color=colors.get(name))
            ax.legend(frameon=False, loc="best", ncol=min(3, len(drawable)))
            ax.set_xlabel("optimizer_step")
            ax.set_title(caption or "PPO / 训练监控", loc="left", color="#24384b", fontweight="bold")
            ax.spines[["top", "right"]].set_visible(False)
            ax.grid(alpha=.17)
        self.figure.tight_layout(pad=1.7)
        self.figure.canvas.draw_idle()
