#!/usr/bin/env python3
"""
2048 演示脚本（自包含版，兼容旧版 31 万参数 QNet）

不依赖 2048.py，内置游戏环境、编码和旧 QNet 结构。
可加载两种 checkpoint：
    - 完整 checkpoint（含 'q' 键）
    - 裸 state_dict（torch.save(q.state_dict()) 保存的）

用法：
    python play.py
    python play.py -m best_qt/dqn2048_best_1.pt -n 10
    python play.py --lookahead 1 -n 5
    python play.py --lookahead 2 --danger-empty 2 -n 10
    python play.py --lookahead 0 -n 5
"""

import argparse
import sys
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn

# ============================================================
# 常量
# ============================================================
SIZE = 4
N_ACTIONS = 4          # 0:上 1:右 2:下 3:左
LOG2_MAX = 16

ACTION_NAMES = {0: '↑ 上', 1: '→ 右', 2: '↓ 下', 3: '← 左'}


# ============================================================
# 游戏环境
# ============================================================
def merge_row(row):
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
    if action == 3:
        return _left(board)
    if action == 1:
        nb, g = _left(np.ascontiguousarray(board[:, ::-1]))
        return np.ascontiguousarray(nb[:, ::-1]), g
    if action == 0:
        nb, g = _left(np.ascontiguousarray(board.T))
        return np.ascontiguousarray(nb.T), g
    nb, g = _left(np.ascontiguousarray(board.T[:, ::-1]))
    return np.ascontiguousarray(nb[:, ::-1].T), g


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
        self.board[i, j] = 1 if self.rng.random() < 0.9 else 2
        return True

    def legal_actions(self):
        out = []
        for a in range(N_ACTIONS):
            nb, _ = move(self.board, a)
            if not np.array_equal(nb, self.board):
                out.append(a)
        return out

    def step(self, action):
        nb, gained = move(self.board, action)
        if np.array_equal(nb, self.board):
            return self.board, -1.0, False
        self.board = nb
        self.score += gained
        self._add_tile()
        done = not self.legal_actions()
        return self.board, float(gained), done


# ============================================================
# 编码 + 全新 QNet
# ============================================================
class QNet(nn.Module):
    def __init__(self):
        super().__init__()
        self.d_model = 128
        
        # 1. CNN 提取局部特征
        self.body = nn.Sequential(
            nn.Conv2d(LOG2_MAX, 64, 3, padding=1), nn.ReLU(),
            nn.Conv2d(64, self.d_model, 3, padding=1), nn.ReLU(),
        )
        
        # 2. 可学习的位置编码 (4x4 = 16 个格子)
        self.pos_embed = nn.Parameter(torch.zeros(1, 16, self.d_model))
        
        # 3. Transformer 层 (捕获全局依赖)
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=self.d_model, 
            nhead=4,            # 4个注意力头
            dim_feedforward=256,
            dropout=0.1,
            batch_first=True
        )
        self.transformer = nn.TransformerEncoder(encoder_layer, num_layers=2)
        
        # 4. 输出头
        self.head = nn.Sequential(
            nn.Flatten(),
            nn.Linear(16 * self.d_model, 512),
            nn.ReLU(),
            nn.Linear(512, N_ACTIONS)
        )

    def forward(self, x):
        # x: (B, 16, 4, 4)
        x = self.body(x)                  # -> (B, 128, 4, 4)
        
        # 展平为序列: (B, 128, 16) -> 转置为 (B, 16, 128)
        x = x.flatten(2).transpose(1, 2)  
        
        # 加入位置信息
        x = x + self.pos_embed            
        
        # 过 Transformer
        x = self.transformer(x)           # -> (B, 16, 128)
        
        # 展平输出 Q 值
        return self.head(x)               # -> (B, 4)


# ============================================================
# 终端渲染
# ============================================================
class Color:
    RESET = '\033[0m'
    BG = {
        0:  '\033[48;5;238m', 1:  '\033[48;5;252m', 2:  '\033[48;5;250m',
        3:  '\033[48;5;222m', 4:  '\033[48;5;215m', 5:  '\033[48;5;209m',
        6:  '\033[48;5;203m', 7:  '\033[48;5;197m', 8:  '\033[48;5;220m',
        9:  '\033[48;5;226m', 10: '\033[48;5;190m', 11: '\033[48;5;154m',
    }
    FG_DARK  = '\033[30m'
    FG_LIGHT = '\033[97m'


def cell_text(v, width, use_color):
    if v == 0:
        text = '.'.center(width)
        if use_color:
            return Color.BG[0] + Color.FG_LIGHT + text + Color.RESET
        return text
    n = 2 ** int(v)
    text = str(n).center(width)
    if not use_color:
        return text
    idx = min(int(v), max(Color.BG.keys()))
    bg = Color.BG.get(idx, Color.BG[max(Color.BG.keys())])
    fg = Color.FG_LIGHT if int(v) >= 7 else Color.FG_DARK
    return bg + fg + text + Color.RESET


def print_board(board, use_color=True):
    cell_w = 7
    line = '+' + ('-' * cell_w + '+') * SIZE
    print(line)
    for r in range(SIZE):
        row = '|'
        for c in range(SIZE):
            row += cell_text(int(board[r, c]), cell_w, use_color) + '|'
        print(row)
        print(line)


def clear_screen():
    sys.stdout.write('\033[2J\033[H')
    sys.stdout.flush()


# ============================================================
# 模型加载
# ============================================================
def load_model(path, device):
    try:
        ckpt = torch.load(path, map_location=device, weights_only=False)
    except TypeError:
        ckpt = torch.load(path, map_location=device)

    if isinstance(ckpt, dict) and 'q' in ckpt:
        sd = ckpt['q']
        meta = {k: ckpt.get(k) for k in ('ep', 'gstep', 'best_score', 'eps')}
    else:
        sd = ckpt
        meta = {}

    q = QNet().to(device)
    q.load_state_dict(sd)
    q.eval()
    return q, meta


# ============================================================
# 动作选择
# ============================================================
def _is_terminal(board):
    if np.any(board == 0):
        return False
    if np.any(board[:, :-1] == board[:, 1:]):
        return False
    if np.any(board[:-1, :] == board[1:, :]):
        return False
    return True


def _legal_actions(board):
    out = []
    for a in range(N_ACTIONS):
        nb, _ = move(board, a)
        if not np.array_equal(nb, board):
            out.append(a)
    return out


@torch.no_grad()
def select_action_greedy(q, board, legal, device):
    s = np.ascontiguousarray(encode(board))
    qv = q(torch.from_numpy(s).unsqueeze(0).to(device))[0].cpu().numpy()
    return max(legal, key=lambda a: qv[a])


@torch.no_grad()
def _eval_actions_1ply(q, board, legal, device, gamma, terminal_penalty=-10.0):
    """一层 expectimax，返回 dict: action -> value"""
    all_states, all_terminal, candidates = [], [], []
    for a in legal:
        nb, gained = move(board, a)
        if np.array_equal(nb, board):
            continue
        empty = np.argwhere(nb == 0)
        if len(empty) == 0:
            all_states.append(np.ascontiguousarray(encode(nb)))
            all_terminal.append(_is_terminal(nb))
            candidates.append((a, gained / 100.0,
                               [len(all_states) - 1], [1.0]))
            continue
        idxs, ws = [], []
        for (i, j) in empty:
            for tile, p in ((1, 0.9), (2, 0.1)):
                nb2 = nb.copy(); nb2[i, j] = tile
                all_states.append(np.ascontiguousarray(encode(nb2)))
                all_terminal.append(_is_terminal(nb2))
                idxs.append(len(all_states) - 1)
                ws.append(p / len(empty))
        candidates.append((a, gained / 100.0, idxs, ws))
    if not candidates:
        return {}
    batch = torch.from_numpy(np.stack(all_states)).to(device)
    qv = q(batch).cpu().numpy()
    v = np.where(all_terminal, terminal_penalty,
                 qv.max(axis=1)).astype(np.float64)
    return {a: r + gamma * float(np.dot(v[idxs], ws))
            for a, r, idxs, ws in candidates}


@torch.no_grad()
def select_action_1ply(q, board, legal, device, gamma=0.995):
    vals = _eval_actions_1ply(q, board, legal, device, gamma)
    return max(vals, key=vals.get) if vals else legal[0]


@torch.no_grad()
def _eval_actions_2ply(q, board, legal, device, gamma, terminal_penalty=-10.0):
    """两层 expectimax，全批量 forward，返回 dict: action -> value"""
    # 阶段 1：枚举 s1
    action_s1, s1_list = [], []
    for a in legal:
        nb, gained = move(board, a)
        if np.array_equal(nb, board):
            continue
        empty = np.argwhere(nb == 0)
        if len(empty) == 0:
            idx = len(s1_list); s1_list.append(nb)
            action_s1.append((a, gained / 100.0, [idx], [1.0]))
            continue
        idxs, ws = [], []
        for (i, j) in empty:
            for tile, p in ((1, 0.9), (2, 0.1)):
                nb2 = nb.copy(); nb2[i, j] = tile
                idx = len(s1_list); s1_list.append(nb2)
                idxs.append(idx)
                ws.append(p / len(empty))
        action_s1.append((a, gained / 100.0, idxs, ws))
    if not action_s1:
        return {}

    # 阶段 2：枚举每个 s1 的后继 s2
    s2_list, s2_terminal, s1_eval = [], [], []
    for s1 in s1_list:
        s1_legal = _legal_actions(s1)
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
                idx = len(s2_list); s2_list.append(nb2)
                s2_terminal.append(_is_terminal(nb2))
                entries.append((g2 / 100.0, [idx], [1.0]))
                continue
            idxs, ws = [], []
            for (i, j) in empty2:
                for tile, p in ((1, 0.9), (2, 0.1)):
                    nb3 = nb2.copy(); nb3[i, j] = tile
                    idx = len(s2_list); s2_list.append(nb3)
                    s2_terminal.append(_is_terminal(nb3))
                    idxs.append(idx)
                    ws.append(p / len(empty2))
            entries.append((g2 / 100.0, idxs, ws))
        s1_eval.append(entries if any_valid else None)

    # 阶段 3：批量算 V(s2)
    if s2_list:
        batch = torch.from_numpy(
            np.stack([encode(b) for b in s2_list])).to(device)
        qv = q(batch).cpu().numpy()
        v_s2 = np.where(s2_terminal, terminal_penalty,
                        qv.max(axis=1)).astype(np.float64)
    else:
        v_s2 = np.zeros(0)

    # 阶段 4：V_1(s1)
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

    # 阶段 5：最终 value(a)
    return {a: r + gamma * float(np.dot(v_s1[idxs], ws))
            for a, r, idxs, ws in action_s1}


@torch.no_grad()
def select_action_adaptive(q, board, legal, device, gamma=0.995,
                           danger_empty=2):
    """空格 <= danger_empty 时用两层，否则一层"""
    if int(np.sum(board == 0)) <= danger_empty:
        vals = _eval_actions_2ply(q, board, legal, device, gamma)
        if vals:
            return max(vals, key=vals.get)
        return legal[0]
    vals = _eval_actions_1ply(q, board, legal, device, gamma)
    return max(vals, key=vals.get) if vals else legal[0]


# ============================================================
# 单局
# ============================================================
def play_one(q, device, seed, show_step, use_color,
             lookahead=2, gamma=0.995, danger_empty=2, step_interval=1):
    env = Game2048(seed=seed)
    step = 0

    if show_step:
        clear_screen()
        print(f'=== 初始棋盘 (seed={seed}) ===')
        print_board(env.board, use_color)

    while True:
        legal = env.legal_actions()
        if not legal:
            break

        if lookahead == 2:
            a = select_action_adaptive(q, env.board, legal, device,
                                       gamma, danger_empty)
        elif lookahead == 1:
            a = select_action_1ply(q, env.board, legal, device, gamma)
        else:
            a = select_action_greedy(q, env.board, legal, device)

        board, r, done = env.step(a)
        step += 1

        if show_step and step % step_interval == 0:
            clear_screen()
            print(f'第 {step} 步：{ACTION_NAMES[a]}   '
                  f'得分 {env.score}   奖励 {r:+.2f}')
            print_board(env.board, use_color)

        if done:
            break

    return {
        'score': env.score,
        'max_tile': int(2 ** env.board.max()),
        'steps': step,
        'board': env.board.copy(),
    }


# ============================================================
# 主程序
# ============================================================
def main():
    p = argparse.ArgumentParser(description='2048 DQN 演示（自包含版）')
    p.add_argument('-m', '--model', type=str, default='dqn2048.pt',
                   help='模型文件路径（默认 dqn2048.pt）')
    p.add_argument('-n', '--games', type=int, default=5,
                   help='玩几局（默认 5）')
    p.add_argument('--lookahead', type=int, default=2, choices=[0, 1, 2],
                   help='0=贪心, 1=一层搜索, 2=自适应两层（默认 2）')
    p.add_argument('--gamma', type=float, default=0.995,
                   help='搜索折扣因子（默认 0.995）')
    p.add_argument('--danger-empty', type=int, default=2,
                   help='自适应模式下，空格 <= 此值时升到两层（默认 2）')
    p.add_argument('--step', action='store_true',
                   help='逐步显示棋盘（默认只显示每局最终棋盘）')
    p.add_argument('--step-interval', type=int, default=1,
                   help='--step 模式下每 N 步刷新一次（默认 1）')
    p.add_argument('--no-color', action='store_true', help='关闭颜色')
    p.add_argument('--seed', type=int, default=None,
                   help='随机种子；不指定则每局随机')
    p.add_argument('--device', type=str, default='cpu',
                   help='cpu / cuda（默认 cpu，单局推理足够）')
    args = p.parse_args()

    use_color = not args.no_color
    device = torch.device(args.device)

    if not Path(args.model).exists():
        print(f'找不到模型文件: {args.model}', file=sys.stderr)
        sys.exit(1)

    try:
        q, meta = load_model(args.model, device)
    except Exception as e:
        print(f'加载模型失败: {e}', file=sys.stderr)
        print('提示：本脚本内置旧版 31 万参数 QNet。'
              '如果你加载的是 Dueling 结构模型（约 280 万参数），'
              '这里会报形状不匹配，请改用对应版本的 play 脚本。',
              file=sys.stderr)
        sys.exit(2)

    if meta:
        info = ', '.join(f'{k}={v}' for k, v in meta.items() if v is not None)
        if info:
            print(f'已加载模型 {args.model}  ({info})')
    print(f'设备: {device}   lookahead: {args.lookahead}   '
          f'danger_empty: {args.danger_empty}\n')

    results = []
    for i in range(args.games):
        seed = None if args.seed is None else args.seed + i
        res = play_one(q, device, seed, args.step, use_color,
                       lookahead=args.lookahead, gamma=args.gamma,
                       danger_empty=args.danger_empty,
                       step_interval=args.step_interval)
        results.append(res)

        print(f'\n===== 第 {i + 1} 局 (seed={seed}) =====')
        print_board(res['board'], use_color)
        print(f'最终得分: {res["score"]}   最大块: {res["max_tile"]}   '
              f'步数: {res["steps"]}')

    scores = [r['score'] for r in results]
    tiles = [r['max_tile'] for r in results]
    t1024 = sum(1 for t in tiles if t >= 1024)
    t2048 = sum(1 for t in tiles if t >= 2048)
    print('\n===== 汇总 =====')
    print(f'局数: {len(results)}')
    print(f'平均分: {np.mean(scores):.1f}   最高分: {max(scores)}   '
          f'最低分: {min(scores)}')
    print(f'最大块: {max(tiles)}   出现过的块: {sorted(set(tiles))}   '
          f'1024数量: {t1024}   2048数量: {t2048}')


if __name__ == '__main__':
    main()