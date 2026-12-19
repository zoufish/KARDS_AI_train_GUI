"""经验回放机制：均匀回放与优先回放（PER）。

两种实现对外暴露一致的使用方式（push / sample / __len__），可通过配置切换。
容量达到上限后按先进先出覆盖。
优先回放额外返回样本索引与归一化权重，以支持后续优先级更新。
"""

import math
import random

import numpy as np


class ReplayBuffer:
    """均匀回放。sample 返回 (batch, None, weights=None)。"""

    def __init__(self, capacity):
        self.capacity = capacity
        self.data = []
        self.pos = 0

    def __len__(self):
        return len(self.data)

    def push(self, item, priority=None):
        if len(self.data) < self.capacity:
            self.data.append(item)
        else:
            self.data[self.pos] = item
            self.pos = (self.pos + 1) % self.capacity

    def sample(self, n):
        batch = random.sample(self.data, n)
        return batch, None, None

    def update_priorities(self, indices, td_errors):
        # 均匀回放无需更新优先级
        pass


class SumTree:
    """线段树，用于 O(log n) 更新和采样。"""

    def __init__(self, capacity):
        self.capacity = capacity
        self.tree = np.zeros(2 * capacity - 1, dtype=np.float64)
        self.data = [None] * capacity
        self.ptr = 0
        self.size = 0

    def _propagate(self, idx, change):
        parent = (idx - 1) // 2
        self.tree[parent] += change
        if parent != 0:
            self._propagate(parent, change)

    def _retrieve(self, idx, s):
        left = 2 * idx + 1
        right = left + 1
        if left >= len(self.tree):
            return idx
        if s <= self.tree[left]:
            return self._retrieve(left, s)
        return self._retrieve(right, s - self.tree[left])

    def total(self):
        return self.tree[0]

    def add(self, priority, data):
        idx = self.ptr + self.capacity - 1
        self.data[self.ptr] = data
        self.update(idx, priority)
        self.ptr = (self.ptr + 1) % self.capacity
        self.size = min(self.size + 1, self.capacity)

    def update(self, idx, priority):
        change = priority - self.tree[idx]
        self.tree[idx] = priority
        self._propagate(idx, change)

    def get(self, s):
        idx = self._retrieve(0, s)
        data_idx = idx - self.capacity + 1
        return idx, self.tree[idx], self.data[data_idx]


class PERBuffer:
    """优先经验回放，接口与 ReplayBuffer 兼容。

    支持优先级指数 alpha、初始重要性采样指数 beta_start 及其退火、
    采样权重归一化。sample 返回 (batch, indices, weights)。
    """

    def __init__(self, capacity, alpha=0.6, beta_start=0.4,
                 beta_frames=100000, eps=1e-6):
        self.tree = SumTree(capacity)
        self.capacity = capacity
        self.alpha = alpha
        self.beta = beta_start
        self.beta_start = beta_start
        self.beta_frames = beta_frames
        self.frame = 1
        self.eps = eps
        self.max_priority = 1.0

    def __len__(self):
        return self.tree.size

    def push(self, item, priority=None):
        # 默认用当前最大优先级保证至少被采到一次；
        # 传入 priority 时用该优先级（如 Expectimax 分歧样本的强化）。
        if priority is None:
            priority = self.max_priority
        elif math.isnan(float(priority)) or math.isinf(float(priority)):
            priority = self.max_priority      # 防御 NaN/inf
        self.tree.add(priority ** self.alpha, item)
        if priority > self.max_priority:
            self.max_priority = priority

    def sample(self, batch_size):
        batch, indices, weights = [], [], []
        total = self.tree.total()
        # 防御：total 若为 0 / NaN / inf，回退到已填样本数
        if not (total > 0) or math.isnan(total) or math.isinf(total):
            total = float(max(self.tree.size, 1))
        segment = total / batch_size

        # beta 从 beta_start 线性退火到 1.0
        self.beta = min(1.0,
                        self.beta_start + self.frame *
                        (1.0 - self.beta_start) / self.beta_frames)
        self.frame += 1

        for i in range(batch_size):
            a = segment * i
            b = segment * (i + 1)
            s = random.uniform(a, b)
            idx, p, data = self.tree.get(s)
            if data is None or p is None:
                # 未填充/异常槽位：跳过本次，补一个有效样本重试
                continue
            if not (p > 0) or math.isnan(p) or math.isinf(p):
                p = 1.0
            prob = p / total
            wt = (self.tree.size * prob) ** (-self.beta)
            if math.isnan(wt) or math.isinf(wt):
                wt = 1.0
            batch.append(data)
            indices.append(idx)
            weights.append(wt)

        if not batch:
            # 兜底：从已填充前 size 个槽位均匀采样
            n = min(batch_size, self.tree.size)
            for k in range(n):
                batch.append(self.tree.data[k])
                indices.append(self.tree.capacity - 1 + k)
                weights.append(1.0)

        weights = np.array(weights, dtype=np.float32)
        wmax = weights.max()
        if not (wmax > 0) or math.isnan(wmax) or math.isinf(wmax):
            weights.fill(1.0)
        else:
            weights /= wmax          # 归一化，防止梯度过大
        return batch, indices, weights

    def update_priorities(self, indices, td_errors):
        for idx, td in zip(indices, td_errors):
            val = float(td)
            if math.isnan(val) or math.isinf(val):
                val = self.eps          # 防御 NaN/inf，避免污染优先级树
            p = (abs(val) + self.eps) ** self.alpha
            self.tree.update(idx, p)
            self.max_priority = max(self.max_priority, abs(val) + self.eps)