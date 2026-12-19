"""检查点保存与加载（双格式 + 双架构兼容）。

保存内容：在线网络权重、目标网络权重、优化器状态、已完成局数、全局步数、
历史最佳分数、当前探索率、架构标识。

加载兼容：
- 完整检查点（含 'q' 键与元信息）
- 裸权重字典（仅权重，其余状态重置，并明确提示）
并且按权重键名自动识别架构（纯 CNN / CNN+Transformer），两种历史模型都能加载。
"""

import os

import torch

from .network import (
    ARCH_CNN,
    QNetCNN,
    build_net,
    detect_arch,
    net_arch,
)


def _default_meta():
    return {'ep': 0, 'gstep': 0, 'best_score': -1.0, 'eps': 1.0, 'arch': ARCH_CNN}


def _read_ckpt(path, device):
    try:
        return torch.load(path, map_location=device, weights_only=False)
    except TypeError:
        return torch.load(path, map_location=device)


def peek_arch(path, device='cpu'):
    """不加载网络、只读文件判断架构，返回架构名。"""
    ckpt = _read_ckpt(path, device)
    sd = ckpt['q'] if isinstance(ckpt, dict) and 'q' in ckpt else ckpt
    return detect_arch(sd)


def save_checkpoint(path, q, qt, opt, ep, gstep, best_score, eps):
    """保存完整检查点，返回保存路径。"""
    torch.save({
        'q': q.state_dict(),
        'qt': qt.state_dict(),
        'opt': opt.state_dict(),
        'ep': ep,
        'gstep': gstep,
        'best_score': best_score,
        'eps': eps,
        'arch': net_arch(q),
    }, path)
    return path


def save_best(path, q, qt, opt, ep, gstep, best_score, eps):
    """保存最佳模型为固定名称，返回保存路径。"""
    return save_checkpoint(path, q, qt, opt, ep, gstep, best_score, eps)


def load_checkpoint(path, device, need_optimizer=True, opt=None):
    """加载检查点，返回 (q, qt, meta)。按权重自动识别架构。

    - 完整检查点：恢复权重、元信息（ep/gstep/best_score/eps/arch），可选恢复优化器。
    - 裸权重字典：仅恢复 q / qt 权重，其余状态重置，meta 带 'warn' 提示。

    meta 键：'ep','gstep','best_score','eps','arch'（裸权重另有 'warn'）。
    """
    ckpt = _read_ckpt(path, device)

    if isinstance(ckpt, dict) and 'q' in ckpt:
        sd_q = ckpt['q']
        arch = detect_arch(sd_q)
    else:
        sd_q = ckpt
        arch = detect_arch(sd_q)

    q = build_net(arch).to(device)
    qt = build_net(arch).to(device)

    if isinstance(ckpt, dict) and 'q' in ckpt:
        q.load_state_dict(ckpt['q'])
        qt.load_state_dict(ckpt.get('qt', ckpt['q']))
        meta = {
            'ep': ckpt.get('ep', 0),
            'gstep': ckpt.get('gstep', 0),
            'best_score': ckpt.get('best_score', -1.0),
            'eps': ckpt.get('eps', 1.0),
            'arch': arch,
            'opt_state': ckpt.get('opt'),
        }
        if need_optimizer and opt is not None and 'opt' in ckpt:
            try:
                opt.load_state_dict(ckpt['opt'])
            except (ValueError, KeyError):
                # 优化器状态与当前参数不匹配时忽略，其余状态正常接续
                meta['opt_warn'] = 'optimizer state incompatible, skipped'
        return q, qt, meta

    # 裸权重字典：仅恢复权重
    q.load_state_dict(sd_q)
    qt.load_state_dict(sd_q)
    meta = _default_meta()
    meta['arch'] = arch
    meta['warn'] = ('loaded legacy state_dict: only weights restored, '
                    'gstep/eps/optimizer reset')
    return q, qt, meta


def resolve_output_dir(base_dir):
    """确保训练产出目录存在并返回其绝对路径。"""
    os.makedirs(base_dir, exist_ok=True)
    return os.path.abspath(base_dir)