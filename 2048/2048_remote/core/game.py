"""游戏环境（纯 numpy 实现）。"""

import numpy as np

from .constants import SIZE, N_ACTIONS


def merge_row(row):
    """对一行向左压缩合并，返回 (新行, 本次得分)。"""
    nz = row[row != 0]
    out, gained, i = [], 0, 0
    while i < len(nz):
        if i + 1 < len(nz) and nz[i] == nz[i + 1]:
            v = int(nz[i]) + 1
            out.append(v)
            gained += 2 ** v
            i += 2
        else:
            out.append(int(nz[i]))
            i += 1
    out.extend([0] * (SIZE - len(out)))
    return np.array(out, dtype=np.int32), gained


def _left(b):
    new = np.zeros_like(b)
    g = 0
    for r in range(SIZE):
        new[r], gg = merge_row(b[r])
        g += gg
    return new, g


def move(board, action):
    """执行移动，返回 (新棋盘, 得分)。0=上 1=右 2=下 3=左。"""
    if action == 3:                                            # 左
        return _left(board)
    if action == 1:                                            # 右
        nb, g = _left(np.ascontiguousarray(board[:, ::-1]))
        return np.ascontiguousarray(nb[:, ::-1]), g
    if action == 0:                                            # 上
        nb, g = _left(np.ascontiguousarray(board.T))
        return np.ascontiguousarray(nb.T), g
    nb, g = _left(np.ascontiguousarray(board.T[:, ::-1]))      # 下
    return np.ascontiguousarray(nb[:, ::-1].T), g


def is_terminal(board):
    """判断是否终局：无空格且无相邻相等块。"""
    if np.any(board == 0):
        return False
    if np.any(board[:, :-1] == board[:, 1:]):
        return False
    if np.any(board[:-1, :] == board[1:, :]):
        return False
    return True


def legal_actions(board):
    """列举合法动作（不改变棋盘的动作不计入）。"""
    out = []
    for a in range(N_ACTIONS):
        nb, _ = move(board, a)
        if not np.array_equal(nb, board):
            out.append(a)
    return out


class Game2048:
    def __init__(self, seed=None):
        self.rng = np.random.default_rng(seed)
        self.board = np.zeros((SIZE, SIZE), dtype=np.int32)
        self.score = 0
        self.reset()

    def reset(self):
        self.board[:] = 0
        self.score = 0
        self._add_tile()
        self._add_tile()
        return self.board.copy()

    def _add_tile(self):
        empty = np.argwhere(self.board == 0)
        if len(empty) == 0:
            return False
        i, j = empty[self.rng.integers(len(empty))]
        # 90% 出 2（log2=1），10% 出 4（log2=2）
        self.board[i, j] = 1 if self.rng.random() < 0.9 else 2
        return True

    def legal_actions(self):
        return legal_actions(self.board)

    def step(self, action):
        """执行一步，返回 (新棋盘, 奖励, 是否终局)。"""
        prev_empty = int(np.sum(self.board == 0))
        prev_max = int(self.board.max())

        nb, gained = move(self.board, action)
        if np.array_equal(nb, self.board):
            return self.board, -1.0, False

        self.board = nb
        self.score += gained
        self._add_tile()
        done = not self.legal_actions()

        empty = int(np.sum(self.board == 0))
        max_tile = int(self.board.max())

        # ==================== 魔改版奖励 ====================
        # 1. 基础合并得分（对数平滑）
        r = np.log2(gained + 1) / 10.0 if gained > 0 else 0.0

        # 2. 空格维持奖励
        r += 0.1 * (empty - prev_empty)

        # 3. 大块突破重赏（log2 值>=7代表合成128及以上）
        if max_tile > prev_max:
            if max_tile >= 7:
                r += 3.0
            else:
                r += 1.5

        # 4. 角落诱惑（最大块在四个角之一就白给0.2分）
        max_pos = np.unravel_index(np.argmax(self.board), self.board.shape)
        if max_pos in [(0, 0), (0, 3), (3, 0), (3, 3)]:
            r += 0.2

        # 5. 死局惩罚
        if done:
            r -= 1.0

        return self.board, r, done