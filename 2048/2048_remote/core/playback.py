"""对局执行器（编排层核心）。

职责：加载指定模型（自动识别纯 CNN / CNN+Transformer 架构）并切换推理模式；
以可选种子创建新对局；按所选策略在合法动作中决策并执行；
逐步上报棋盘与统计；支持外部中止。
"""

import time

import numpy as np
import torch

from .constants import ACTION_NAMES
from .device import device_label, resolve_device
from .game import Game2048
from .network import load_net_any
from .policy import STRATEGIES, select_action


class PlayExecutor:
    """对局执行器。事件经 emit 回调上报：
        frame(board, score, steps, action_name, reward)  每步棋盘与统计
        done(result)  最终结果 dict
        log(message)   调试信息
    """

    def __init__(self, emit, should_stop=None):
        self.emit = emit
        self.should_stop = should_stop if should_stop else (lambda: False)

    def run(self, model_path, strategy='adaptive', gamma=0.995,
            danger_empty=2, deep_empty=4, seed=None, step_interval=1.0,
            device_pref='auto'):
        """执行一局。step_interval 为每步间隔秒数（0 表示尽快）。"""
        device = resolve_device(device_pref)
        self.emit('log', message=f'device = {device_label(device)}')
        if strategy not in STRATEGIES:
            strategy = 'adaptive'

        ckpt = self._read(model_path, device)
        if isinstance(ckpt, dict) and 'q' in ckpt:
            sd = ckpt['q']
        else:
            sd = ckpt
        q, arch = load_net_any(sd, device)
        self.emit('log', message=f'network arch = {arch}')

        env = Game2048(seed=seed)
        step = 0

        while True:
            legal = env.legal_actions()
            if not legal:
                break
            a = select_action(strategy, q, env.board, legal, device,
                              gamma, danger_empty, deep_empty)

            board, r, done = env.step(a)
            step += 1
            self.emit('frame', board=env.board.copy(), score=env.score,
                      steps=step, action_name=ACTION_NAMES[a], reward=r)

            if step_interval > 0 and not self.should_stop():
                time.sleep(step_interval)

            if done or self.should_stop():
                break

        result = {
            'score': env.score,
            'max_tile': int(2 ** env.board.max()),
            'steps': step,
            'board': env.board.copy(),
            'arch': arch,
        }
        self.emit('done', result=result)
        return result

    @staticmethod
    def _read(path, device):
        try:
            return torch.load(path, map_location=device, weights_only=False)
        except TypeError:
            return torch.load(path, map_location=device)