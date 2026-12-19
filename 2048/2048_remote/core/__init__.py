"""2048 + DQN 公共核心层。

本包仅依赖 NumPy / PyTorch，不引入任何图形框架，
保证命令行回归与 GUI 共用同一份业务实现（单一事实来源）。
"""

from .constants import SIZE, N_ACTIONS, LOG2_MAX, ACTION_NAMES
from .game import Game2048
from .encoding import encode
from .network import (
    QNet,
    QNetCNN,
    QNetTransformer,
    QNetResNet,
    ResNetQNet,
    ARCH_CNN,
    ARCH_TCNN,
    ARCH_RESNET,
    ARCH_NAMES_CN,
    build_net,
    detect_arch,
    load_net_any,
    net_arch,
)
from .device import (
    DEVICE_AUTO,
    DEVICE_CUDA,
    DEVICE_CPU,
    DEVICE_LABELS,
    cuda_available,
    device_label,
    resolve_device,
)
from .replay import ReplayBuffer, PERBuffer
from .policy import (
    STRATEGIES,
    STRATEGY_NAMES_CN,
    heuristic_eval,
    select_action,
    select_action_greedy,
    select_action_1ply,
    select_action_2ply,
    select_action_3ply,
    select_action_adaptive,
)
from .checkpoint import (
    load_checkpoint,
    peek_arch,
    save_best,
    save_checkpoint,
)
from .trainer import Trainer
from .playback import PlayExecutor

__all__ = [
    "SIZE", "N_ACTIONS", "LOG2_MAX", "ACTION_NAMES",
    "Game2048", "encode",
    "QNet", "QNetCNN", "QNetTransformer", "QNetResNet", "ResNetQNet",
    "ARCH_CNN", "ARCH_TCNN", "ARCH_RESNET", "ARCH_NAMES_CN",
    "build_net", "detect_arch", "load_net_any", "net_arch",
    "DEVICE_AUTO", "DEVICE_CUDA", "DEVICE_CPU", "DEVICE_LABELS",
    "cuda_available", "device_label", "resolve_device",
    "ReplayBuffer", "PERBuffer",
    "STRATEGIES", "STRATEGY_NAMES_CN", "heuristic_eval", "select_action",
    "select_action_greedy", "select_action_1ply", "select_action_2ply",
    "select_action_3ply", "select_action_adaptive",
    "load_checkpoint", "peek_arch", "save_best", "save_checkpoint",
    "Trainer", "PlayExecutor",
]