"""棋盘视图：将棋盘状态渲染为可视方块。

渲染逻辑与业务逻辑分离，不感知模型。对局与训练共用同一套渲染实现。
方块按数值映射到固定色阶，数值越大颜色越暖；空格中性底色；
方块文字颜色根据背景明暗自动切换。
"""

import tkinter as tk

from core.constants import SIZE

# log2 值 -> (背景色, 前景是否深色)
_COLORS = {
    0: ('#cdc1b4', True),
    1: ('#eee4da', True),
    2: ('#ede0c8', True),
    3: ('#f2b179', True),
    4: ('#f59563', True),
    5: ('#f67c5f', False),
    6: ('#f65e3b', False),
    7: ('#edcf72', True),
    8: ('#edcc61', True),
    9: ('#edc850', True),
    10: ('#edc53f', True),
    11: ('#edc22e', True),
    12: ('#3c3a32', False),
    13: ('#3c3a32', False),
    14: ('#3c3a32', False),
    15: ('#3c3a32', False),
}


def cell_colors(v):
    """返回 (背景色, 文字色) 元组。"""
    bg, dark = _COLORS.get(int(v), _COLORS[15])
    return bg, ('#776e65' if dark else '#f9f6f2')


class BoardView(tk.Canvas):
    """4x4 棋盘画布。仅渲染，不参与决策。"""

    def __init__(self, master, size=360, **kw):
        self.grid_size = size
        self.cell = size // SIZE
        super().__init__(master, width=size, height=size + 26,
                         bg='#bbada0', highlightthickness=0, **kw)

    def render(self, board, score=None, max_tile=None, steps=None,
               caption=None):
        """渲染棋盘。board 为 (4,4) log2 值。可选附上统计信息。"""
        self.delete('tile')
        pad = 6
        for r in range(SIZE):
            for c in range(SIZE):
                v = int(board[r, c])
                x0, y0 = c * self.cell + pad, r * self.cell + pad
                x1, y1 = (c + 1) * self.cell - pad, (r + 1) * self.cell - pad
                bg, fg = cell_colors(v)
                self.create_rectangle(x0, y0, x1, y1, fill=bg,
                                      outline=bg, tags='tile')
                if v != 0:
                    text = str(2 ** v)
                    self.create_text((x0 + x1) // 2, (y0 + y1) // 2,
                                     text=text, fill=fg,
                                     font=('Microsoft YaHei', 20, 'bold'),
                                     tags='tile')
        self._draw_stats(score, max_tile, steps, caption)

    def _draw_stats(self, score, max_tile, steps, caption):
        self.delete('stats')
        parts = []
        if score is not None:
            parts.append(f'\u5f97\u5206 {score}')
        if max_tile is not None:
            parts.append(f'\u6700\u5927 {max_tile}')
        if steps is not None:
            parts.append(f'\u6b65\u6570 {steps}')
        line = '   '.join(parts)
        if line:
            self.create_text(4, self.grid_size + 8, anchor='nw', text=line,
                             fill='#776e65', font=('Microsoft YaHei', 10),
                             tags='stats')
        if caption:
            self.create_text(self.grid_size - 4, self.grid_size + 8,
                             anchor='ne', text=caption, fill='#776e65',
                             font=('Microsoft YaHei', 10), tags='stats')