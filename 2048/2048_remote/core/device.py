"""运行设备解析：默认优先使用 GPU（CUDA），无可用 GPU 时回退 CPU。

调用方传入偏好（'auto' / 'cuda' / 'cpu'），本模块统一解析为 torch.device。
'auto' 的语义是「有 CUDA 就用 CUDA」，因此默认即 GPU。
"""

import torch

DEVICE_AUTO = 'auto'
DEVICE_CUDA = 'cuda'
DEVICE_CPU = 'cpu'

DEVICE_LABELS = {
    DEVICE_AUTO: '自动（优先 GPU）',
    DEVICE_CUDA: 'GPU (CUDA)',
    DEVICE_CPU: 'CPU',
}


def cuda_available():
    try:
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def resolve_device(pref=None):
    """把偏好解析为 torch.device。

    - 'auto' / None：有 CUDA 用 CUDA，否则 CPU（默认行为即 GPU）
    - 'cuda' / 'gpu'：请求 GPU；不可用时回退 CPU
    - 'cpu'：强制 CPU
    """
    pref = (pref or DEVICE_AUTO)
    if isinstance(pref, torch.device):
        return pref
    pref = str(pref).strip().lower()
    if pref in (DEVICE_CPU,):
        return torch.device(DEVICE_CPU)
    if pref in (DEVICE_CUDA, 'gpu'):
        return torch.device(DEVICE_CUDA) if cuda_available() else torch.device(DEVICE_CPU)
    # auto 及其他未知值：优先 GPU
    return torch.device(DEVICE_CUDA) if cuda_available() else torch.device(DEVICE_CPU)


def device_label(device):
    """设备的人类可读描述，用于界面与日志。"""
    if isinstance(device, torch.device):
        if device.type == 'cuda':
            try:
                name = torch.cuda.get_device_name(device)
                return f'GPU (CUDA) - {name}'
            except Exception:
                return 'GPU (CUDA)'
        return 'CPU'
    return str(device)