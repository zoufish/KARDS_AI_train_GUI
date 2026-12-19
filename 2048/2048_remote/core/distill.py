"""知识蒸馏（Knowledge Distillation）—— 从已训练教师模型蒸馏到学生网络。

复合损失：Loss_total = Loss_TD + λ(t) * Loss_KD

- Loss_TD：原有的 SmoothL1Loss（带 PER 重要性采样权重 w），逻辑不变。
- Loss_KD：KD 蒸馏损失，默认 MSE（可选 Huber），对齐学生与教师的 Q 值。
  推荐对学生/教师 Q 值做标准化（mean/std）对齐，避免尺度不匹配。

教师网络：
- 加载后置为 eval()，前向用 torch.no_grad()，梯度完全冻结，永不更新。
- 学生网络结构不限（支持 cnn / dueling / tcnn 任意架构）。

λ(t) 退火：从 lambda_init 线性衰减到 lambda_end（默认 0.05），在 lambda_steps 步内完成。
"""

import os

import torch
import torch.nn.functional as F

from .network import load_net_any

KD_MSE = 'mse'
KD_HUBER = 'huber'


def load_teacher(path, device):
    """加载教师模型，返回 eval 模式的网络。支持完整检查点与裸权重，自动识别架构。"""
    try:
        ckpt = torch.load(path, map_location=device, weights_only=False)
    except TypeError:
        ckpt = torch.load(path, map_location=device)
    if isinstance(ckpt, dict) and 'q' in ckpt:
        sd = ckpt['q']
    else:
        sd = ckpt
    teacher, arch = load_net_any(sd, device)
    teacher.eval()
    return teacher, arch


def compute_kd_loss(student_q, teacher_q, loss_type=KD_MSE,
                    normalize=True, temperature=1.0):
    """计算 KD 损失。

    student_q / teacher_q: (B, N_ACTIONS) 张量，均为在线网络前向（教师可带梯度但调用方应 no_grad）。
    normalize: 对学生/教师 Q 值按各自 mean/std 标准化后再算距离，防止尺度不匹配。
    temperature: 缩放 Q 值（默认 1.0，MSE 场景无需软化）。

    返回标量张量。
    """
    if student_q.shape != teacher_q.shape:
        raise ValueError('student/teacher Q shape mismatch: '
                         f'{tuple(student_q.shape)} vs {tuple(teacher_q.shape)}')

    sq = student_q
    tq = teacher_q

    if temperature != 1.0:
        sq = sq / temperature
        tq = tq / temperature

    if normalize:
        # 标准化：减去各自 mean，除以各自 std（加小量防除零）
        eps = 1e-8
        sq = (sq - sq.mean(dim=1, keepdim=True)) / (sq.std(dim=1, keepdim=True) + eps)
        tq = (tq - tq.mean(dim=1, keepdim=True)) / (tq.std(dim=1, keepdim=True) + eps)

    if loss_type == KD_HUBER:
        return F.smooth_l1_loss(sq, tq)
    return F.mse_loss(sq, tq)


def anneal_lambda(gstep, lambda_init, lambda_end, lambda_steps, mode='linear'):
    """λ(t) 退火。

    - 'linear'：lambda_init → lambda_end 线性衰减，lambda_steps 步后保持 lambda_end。
    - 'exponential'：指数衰减。
    lambda_end 默认 0.05，不降到 0（保留微弱监督）。
    """
    if lambda_steps <= 0:
        return float(lambda_end)
    t = min(1.0, gstep / float(lambda_steps))
    if mode == 'exponential':
        ratio = lambda_end / max(lambda_init, 1e-9)
        return float(lambda_end * (ratio ** t))
    # linear
    return float(lambda_init + (lambda_end - lambda_init) * t)


class Distiller:
    """蒸馏器：持有教师模型与蒸馏参数，负责加载、前向、λ 退火、KD 损失。"""

    def __init__(self, teacher_path, device,
                 loss_type=KD_MSE, normalize=True, temperature=1.0,
                 lambda_init=0.6, lambda_end=0.05, lambda_steps=200000,
                 lambda_mode='linear'):
        self.teacher_path = teacher_path
        self.device = device
        self.loss_type = loss_type
        self.normalize = normalize
        self.temperature = temperature
        self.lambda_init = lambda_init
        self.lambda_end = lambda_end
        self.lambda_steps = lambda_steps
        self.lambda_mode = lambda_mode
        self.teacher, self.teacher_arch = load_teacher(teacher_path, device)

    def lambda_at(self, gstep):
        return anneal_lambda(gstep, self.lambda_init, self.lambda_end,
                             self.lambda_steps, self.lambda_mode)

    @torch.no_grad()
    def teacher_q(self, s):
        """教师前向（冻结梯度）。s 已在 device 上。"""
        return self.teacher(s)

    def kd_loss(self, student_q, s):
        """计算 KD 损失。student_q 是学生在线网络对 s 的前向结果（可带梯度）。"""
        teacher_q = self.teacher_q(s)
        return compute_kd_loss(student_q, teacher_q,
                               loss_type=self.loss_type,
                               normalize=self.normalize,
                               temperature=self.temperature)

    def __repr__(self):
        return (f'Distiller(teacher={self.teacher_arch}, loss={self.loss_type}, '
                f'normalize={self.normalize}, T={self.temperature}, '
                f'lambda {self.lambda_init}->{self.lambda_end} over {self.lambda_steps} steps, '
                f'mode={self.lambda_mode})')