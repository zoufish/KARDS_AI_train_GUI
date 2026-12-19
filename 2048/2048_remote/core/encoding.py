"""状态编码：将棋盘（log2 值）独热展开后重排为通道优先张量。

纯函数：同一棋盘多次编码结果一致，且不修改输入棋盘。
编码常量必须与网络输入严格一致（见 constants）。
"""

import numpy as np

from .constants import LOG2_MAX

_EYE = np.eye(LOG2_MAX, dtype=np.float32)


def encode(board):
    """board: (4,4) log2 值整数棋盘 -> (16,4,4) 独热张量。"""
    return _EYE[np.clip(board, 0, LOG2_MAX - 1)].transpose(2, 0, 1)


def encode_batch(boards):
    """批量编码：多个 (4,4) 棋盘 -> (B,16,4,4) 独热张量。

    相比逐板 encode()+np.stack，用一次高级索引批量完成，显著减少 CPU 开销，
    适用于 Expectimax 等需要大批量候选状态编码的场景。
    boards: list 或 (B,4,4) 数组。
    """
    arr = np.stack(boards) if isinstance(boards, list) else boards
    arr = np.ascontiguousarray(arr)
    # arr: (B,4,4) -> 高级索引 -> (B,4,4,16) -> (B,16,4,4)
    return _EYE[np.clip(arr, 0, LOG2_MAX - 1)].transpose(0, 3, 1, 2)