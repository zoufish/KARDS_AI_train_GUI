"""动作选择策略：贪心 / 单层 / 两层 / 三层 / 自适应分层搜索。

硬性要求：
1. 只在合法动作集合内选择；合法集合为空时视为对局结束，不得返回动作。
2. 所有候选状态必须批量前向，禁止逐条前向。
3. 终局状态的价值必须替换为约定的惩罚值，不得直接取网络输出。

搜索策略在 Q 值之外叠加 2048 专家启发式（空格数、最大块、角落奖励、
单调性惩罚、平滑度惩罚），与升级后的 play.py 口径一致。
推理模式由调用方负责（传入的 q 应处于 eval 模式）。
"""

import numpy as np
import torch

from .constants import N_ACTIONS, SIZE
from .encoding import encode, encode_batch
from .game import is_terminal, legal_actions, move

TERMINAL_PENALTY = -10.0
HEUR_WEIGHT = 1.0

# 搜索展开的候选状态上限：超过则降级到更浅的一层，避免内存爆炸。
# 3 层搜索在空位较多时状态数为 O(空位^3)，必须保护。
MAX_3PLY_STATES = 60000
MAX_2PLY_STATES = 200000


# ---------------------------------------------------------------- 启发式
def heuristic_eval(board):
    """2048 专家启发式（参考经典 2048-ai 权重设计）。

    返回值与 Q 值同量级，便于加权叠加。
    """
    empty_count = int(np.sum(board == 0))
    max_tile = int(np.max(board))

    # 单调性惩罚：行/列越不单调，扣分越多
    mono_penalty = 0.0
    for i in range(SIZE):
        row = board[i, :]
        inc = sum(max(0, int(row[j + 1]) - int(row[j])) for j in range(SIZE - 1))
        dec = sum(max(0, int(row[j]) - int(row[j + 1])) for j in range(SIZE - 1))
        mono_penalty += min(inc, dec)

        col = board[:, i]
        inc = sum(max(0, int(col[j + 1]) - int(col[j])) for j in range(SIZE - 1))
        dec = sum(max(0, int(col[j]) - int(col[j + 1])) for j in range(SIZE - 1))
        mono_penalty += min(inc, dec)

    # 平滑度惩罚：相邻非零格差值越大扣分越多
    smooth_penalty = 0.0
    for i in range(SIZE):
        for j in range(SIZE):
            v = int(board[i, j])
            if v == 0:
                continue
            if j + 1 < SIZE and board[i, j + 1] != 0:
                smooth_penalty += abs(v - int(board[i, j + 1]))
            if i + 1 < SIZE and board[i + 1, j] != 0:
                smooth_penalty += abs(v - int(board[i + 1, j]))

    # 最大块在角落的奖励
    corner_bonus = 0.0
    if max_tile > 0:
        corners = [int(board[0, 0]), int(board[0, SIZE - 1]),
                   int(board[SIZE - 1, 0]), int(board[SIZE - 1, SIZE - 1])]
        if max_tile in corners:
            corner_bonus = 3.0 * max_tile

    return (empty_count * 3.0
            + max_tile * 2.0
            + corner_bonus
            - mono_penalty * 0.5
            - smooth_penalty * 0.1)


def heuristic_eval_batch(boards):
    """向量化批量启发式评估。boards: (B,4,4) 数组 -> (B,) 价值数组。

    与 heuristic_eval 逐板结果一致，但用 numpy 批量计算，
    显著降低 Expectimax 大批量候选状态评估的 CPU 开销。
    """
    arr = np.asarray(boards, dtype=np.int64)
    if arr.ndim == 2:
        arr = arr[None]
    empty_count = np.sum(arr == 0, axis=(1, 2)).astype(np.float64)
    max_tile = arr.max(axis=(1, 2))

    # 单调性惩罚：行方向 diff 的 inc/dec，取 min 累加
    drow = np.diff(arr, axis=2)                     # (B,4,3)
    inc_row = np.maximum(drow, 0)
    dec_row = np.maximum(-drow, 0)
    mono_row = np.minimum(inc_row.sum(axis=2), dec_row.sum(axis=2)).sum(axis=1)
    dcol = np.diff(arr, axis=1)                     # (B,3,4)
    inc_col = np.maximum(dcol, 0)
    dec_col = np.maximum(-dcol, 0)
    mono_col = np.minimum(inc_col.sum(axis=1), dec_col.sum(axis=1)).sum(axis=1)
    mono_penalty = mono_row + mono_col

    # 平滑度惩罚：相邻非零格差值累加
    drow_abs = np.abs(drow)
    nz_h = (arr[:, :, :-1] != 0) & (arr[:, :, 1:] != 0)   # 水平相邻均非零
    smooth_h = (drow_abs * nz_h).sum(axis=(1, 2))
    dcol_abs = np.abs(dcol)
    nz_v = (arr[:, :-1, :] != 0) & (arr[:, 1:, :] != 0)   # 垂直相邻均非零
    smooth_v = (dcol_abs * nz_v).sum(axis=(1, 2))
    smooth_penalty = smooth_h + smooth_v

    # 角落奖励
    corners = np.stack([arr[:, 0, 0], arr[:, 0, 3], arr[:, 3, 0], arr[:, 3, 3]],
                       axis=1)                      # (B,4)
    corner_bonus = np.where((corners == max_tile[:, None]).any(axis=1),
                            3.0 * max_tile, 0.0).astype(np.float64)

    return (empty_count * 3.0
            + max_tile * 2.0
            + corner_bonus
            - mono_penalty.astype(np.float64) * 0.5
            - smooth_penalty.astype(np.float64) * 0.1)


# ---------------------------------------------------------------- 批量估值
@torch.no_grad()
def _batch_values(q, boards, terminals, device, terminal_penalty,
                  heur_w=HEUR_WEIGHT):
    """对所有候选棋盘批量前向，返回叠加启发式后的价值数组。"""
    if not boards:
        return np.zeros(0)
    batch = torch.from_numpy(encode_batch(boards)).to(device)
    qv = q(batch).cpu().numpy()
    v_q = np.where(terminals, terminal_penalty, qv.max(axis=1))
    if heur_w:
        heur = heuristic_eval_batch(boards)
        return v_q + heur_w * heur
    return v_q


# ---------------------------------------------------------------- 贪心
@torch.no_grad()
def select_action_greedy(q, board, legal, device):
    s = np.ascontiguousarray(encode(board))
    qv = q(torch.from_numpy(s).unsqueeze(0).to(device))[0].cpu().numpy()
    return max(legal, key=lambda a: qv[a])


# ---------------------------------------------------------------- 1 层
def _eval_actions_1ply(q, board, legal, device, gamma,
                       terminal_penalty=TERMINAL_PENALTY, heur_w=HEUR_WEIGHT):
    """一层 expectimax：返回 {action: value}。"""
    states, terminals, candidates = [], [], []
    for a in legal:
        nb, gained = move(board, a)
        if np.array_equal(nb, board):
            continue
        empty = np.argwhere(nb == 0)
        if len(empty) == 0:
            states.append(nb)
            terminals.append(is_terminal(nb))
            candidates.append((a, gained / 100.0, [len(states) - 1], [1.0]))
            continue
        idxs, ws = [], []
        for (i, j) in empty:
            for tile, p in ((1, 0.9), (2, 0.1)):
                nb2 = nb.copy()
                nb2[i, j] = tile
                idxs.append(len(states))
                states.append(nb2)
                terminals.append(is_terminal(nb2))
                ws.append(p / len(empty))
        candidates.append((a, gained / 100.0, idxs, ws))
    if not candidates:
        return {}
    v = _batch_values(q, states, terminals, device, terminal_penalty, heur_w)
    return {a: r + gamma * float(np.dot(v[idxs], ws))
            for a, r, idxs, ws in candidates}


def select_action_1ply(q, board, legal, device, gamma=0.995):
    vals = _eval_actions_1ply(q, board, legal, device, gamma)
    return max(vals, key=vals.get) if vals else legal[0]


# ---------------------------------------------------------------- 2 层
def _eval_actions_2ply(q, board, legal, device, gamma,
                       terminal_penalty=TERMINAL_PENALTY, heur_w=HEUR_WEIGHT):
    """两层 expectimax：action -> 随机块 -> action -> 随机块 -> V。"""
    # 阶段 1：动作后状态 s1 及其随机块分支
    action_s1, s1_list = [], []
    for a in legal:
        nb, gained = move(board, a)
        if np.array_equal(nb, board):
            continue
        empty = np.argwhere(nb == 0)
        if len(empty) == 0:
            idx = len(s1_list)
            s1_list.append(nb)
            action_s1.append((a, gained / 100.0, [idx], [1.0]))
            continue
        idxs, ws = [], []
        for (i, j) in empty:
            for tile, p in ((1, 0.9), (2, 0.1)):
                nb2 = nb.copy()
                nb2[i, j] = tile
                idxs.append(len(s1_list))
                s1_list.append(nb2)
                ws.append(p / len(empty))
        action_s1.append((a, gained / 100.0, idxs, ws))
    if not action_s1:
        return {}

    # 阶段 2：从每个 s1 展开 s2
    s2_list, s2_terminal, s1_eval = [], [], []
    for s1 in s1_list:
        s1_legal = legal_actions(s1)
        if not s1_legal:
            s1_eval.append(None)
            continue
        entries, any_valid = [], False
        for a2 in s1_legal:
            nb2, g2 = move(s1, a2)
            if np.array_equal(nb2, s1):
                continue
            any_valid = True
            empty2 = np.argwhere(nb2 == 0)
            if len(empty2) == 0:
                idx = len(s2_list)
                s2_list.append(nb2)
                s2_terminal.append(is_terminal(nb2))
                entries.append((g2 / 100.0, [idx], [1.0]))
                continue
            idxs, ws = [], []
            for (i, j) in empty2:
                for tile, p in ((1, 0.9), (2, 0.1)):
                    nb3 = nb2.copy()
                    nb3[i, j] = tile
                    idxs.append(len(s2_list))
                    s2_list.append(nb3)
                    s2_terminal.append(is_terminal(nb3))
                    ws.append(p / len(empty2))
            entries.append((g2 / 100.0, idxs, ws))
        s1_eval.append(entries if any_valid else None)

    # 阶段 3：批量算 V(s2)
    v_s2 = _batch_values(q, s2_list, s2_terminal, device, terminal_penalty, heur_w)

    # 阶段 4：V(s1)
    v_s1 = np.empty(len(s1_list), dtype=np.float64)
    for i, entries in enumerate(s1_eval):
        if entries is None:
            v_s1[i] = terminal_penalty
            continue
        best = -1e9
        for r2, idxs, ws in entries:
            val = r2 + gamma * float(np.dot(v_s2[idxs], ws)) if idxs else r2
            if val > best:
                best = val
        v_s1[i] = best if best > -1e8 else terminal_penalty

    # 阶段 5：动作价值
    return {a: r + gamma * float(np.dot(v_s1[idxs], ws))
            for a, r, idxs, ws in action_s1}


def select_action_2ply(q, board, legal, device, gamma=0.995):
    vals = _eval_actions_2ply(q, board, legal, device, gamma)
    return max(vals, key=vals.get) if vals else legal[0]


# ---------------------------------------------------------------- 3 层
def _eval_actions_3ply(q, board, legal, device, gamma,
                       terminal_penalty=TERMINAL_PENALTY, heur_w=HEUR_WEIGHT):
    """三层 expectimax：
    action -> 随机块 -> action -> 随机块 -> action -> 随机块 -> V(s3)
    """
    # 阶段 1：动作后状态 s1 + 随机块概率
    action_s1, s1_list = [], []
    for a in legal:
        nb, gained = move(board, a)
        if np.array_equal(nb, board):
            continue
        empty = np.argwhere(nb == 0)
        if len(empty) == 0:
            idx = len(s1_list)
            s1_list.append(nb)
            action_s1.append((a, gained / 100.0, [idx], [1.0]))
            continue
        idxs, ws = [], []
        for (i, j) in empty:
            for tile, p in ((1, 0.9), (2, 0.1)):
                nb2 = nb.copy()
                nb2[i, j] = tile
                idxs.append(len(s1_list))
                s1_list.append(nb2)
                ws.append(p / len(empty))
        action_s1.append((a, gained / 100.0, idxs, ws))
    if not action_s1:
        return {}

    # 阶段 2：s1 -> s2
    s2_list, s1_to_s2 = [], []
    for s1 in s1_list:
        s1_legal = legal_actions(s1)
        if not s1_legal:
            s1_to_s2.append(None)
            continue
        entries, any_valid = [], False
        for a2 in s1_legal:
            nb2, g2 = move(s1, a2)
            if np.array_equal(nb2, s1):
                continue
            any_valid = True
            empty2 = np.argwhere(nb2 == 0)
            if len(empty2) == 0:
                idx = len(s2_list)
                s2_list.append(nb2)
                entries.append((g2 / 100.0, [idx], [1.0]))
                continue
            idxs, ws = [], []
            for (i, j) in empty2:
                for tile, p in ((1, 0.9), (2, 0.1)):
                    nb3 = nb2.copy()
                    nb3[i, j] = tile
                    idxs.append(len(s2_list))
                    s2_list.append(nb3)
                    ws.append(p / len(empty2))
            entries.append((g2 / 100.0, idxs, ws))
        s1_to_s2.append(entries if any_valid else None)

    # 阶段 3：s2 -> s3（s2 是确定状态，再走一层动作 + 随机块）
    s3_list, s3_terminal, s2_to_s3 = [], [], []
    for s2 in s2_list:
        s2_legal = legal_actions(s2)
        if not s2_legal:
            s2_to_s3.append(None)
            continue
        entries = []
        for a3 in s2_legal:
            nb3, g3 = move(s2, a3)
            if np.array_equal(nb3, s2):
                continue
            empty3 = np.argwhere(nb3 == 0)
            if len(empty3) == 0:
                idx = len(s3_list)
                s3_list.append(nb3)
                s3_terminal.append(is_terminal(nb3))
                entries.append((g3 / 100.0, [idx], [1.0]))
                continue
            idxs, ws = [], []
            for (i, j) in empty3:
                for tile, p in ((1, 0.9), (2, 0.1)):
                    if len(s3_list) >= MAX_3PLY_STATES:
                        # 状态超限：降级为两层，保证可完成
                        return _eval_actions_2ply(q, board, legal, device, gamma,
                                                  terminal_penalty, heur_w)
                    nb4 = nb3.copy()
                    nb4[i, j] = tile
                    idxs.append(len(s3_list))
                    s3_list.append(nb4)
                    s3_terminal.append(is_terminal(nb4))
                    ws.append(p / len(empty3))
            entries.append((g3 / 100.0, idxs, ws))
        s2_to_s3.append(entries if entries else None)

    # 阶段 4：批量算 V(s3)
    v_s3 = _batch_values(q, s3_list, s3_terminal, device, terminal_penalty, heur_w)

    # 阶段 5：V(s2)
    v_s2 = np.empty(len(s2_list), dtype=np.float64)
    for i, entries in enumerate(s2_to_s3):
        if entries is None:
            v_s2[i] = terminal_penalty
            continue
        best = -1e9
        for r3, idxs, ws in entries:
            val = r3 + gamma * float(np.dot(v_s3[idxs], ws)) if idxs else r3
            if val > best:
                best = val
        v_s2[i] = best if best > -1e8 else terminal_penalty

    # 阶段 6：V(s1)
    v_s1 = np.empty(len(s1_list), dtype=np.float64)
    for i, entries in enumerate(s1_to_s2):
        if entries is None:
            v_s1[i] = terminal_penalty
            continue
        best = -1e9
        for r2, idxs, ws in entries:
            val = r2 + gamma * float(np.dot(v_s2[idxs], ws)) if idxs else r2
            if val > best:
                best = val
        v_s1[i] = best if best > -1e8 else terminal_penalty

    return {a: r + gamma * float(np.dot(v_s1[idxs], ws))
            for a, r, idxs, ws in action_s1}


def select_action_3ply(q, board, legal, device, gamma=0.995):
    vals = _eval_actions_3ply(q, board, legal, device, gamma)
    return max(vals, key=vals.get) if vals else legal[0]


# ---------------------------------------------------------------- 自适应
def select_action_adaptive(q, board, legal, device, gamma=0.995,
                           danger_empty=2, deep_empty=4):
    """分层搜索：
    空格 <= danger_empty：3 层
    空格 <= deep_empty  ：2 层
    其他                ：1 层
    """
    empty = int(np.sum(board == 0))
    if empty <= danger_empty:
        vals = _eval_actions_3ply(q, board, legal, device, gamma)
        if vals:
            return max(vals, key=vals.get)
    if empty <= deep_empty:
        vals = _eval_actions_2ply(q, board, legal, device, gamma)
        if vals:
            return max(vals, key=vals.get)
    vals = _eval_actions_1ply(q, board, legal, device, gamma)
    return max(vals, key=vals.get) if vals else legal[0]


# ---------------------------------------------------------------- 策略表
STRATEGIES = {
    'greedy': select_action_greedy,
    '1ply': select_action_1ply,
    '2ply': select_action_2ply,
    '3ply': select_action_3ply,
    'adaptive': select_action_adaptive,
}

STRATEGY_NAMES_CN = {
    'greedy': '贪心',
    '1ply': '单层搜索',
    '2ply': '两层搜索',
    '3ply': '三层搜索',
    'adaptive': '自适应（分层）',
}


def select_action(strategy, q, board, legal, device, gamma=0.995,
                  danger_empty=2, deep_empty=4):
    """统一入口：按策略名选择动作。"""
    fn = STRATEGIES.get(strategy, select_action_adaptive)
    if strategy == 'adaptive':
        return fn(q, board, legal, device, gamma, danger_empty, deep_empty)
    if strategy in ('1ply', '2ply', '3ply'):
        return fn(q, board, legal, device, gamma)
    return fn(q, board, legal, device)