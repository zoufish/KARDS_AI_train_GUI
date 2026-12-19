#网络参数与定义文件

import torch
import torch.nn as nn
import torch.nn.functional as F

from .constants import LOG2_MAX, N_ACTIONS, SIZE

ARCH_CNN = 'cnn'
ARCH_TCNN = 'tcnn'
ARCH_DUELING = 'dueling'
ARCH_RESNET = 'resnet'


class QNetCNN(nn.Module):
    """纯 CNN 架构（新版默认）。"""

    def __init__(self):
        super().__init__()
        self.body = nn.Sequential(
            nn.Conv2d(LOG2_MAX, 128, 3, padding=1), nn.ReLU(),
            nn.Conv2d(128, 128, 3, padding=1), nn.ReLU(),
            nn.Flatten(),
            nn.Linear(128 * SIZE * SIZE, 512), nn.ReLU(),
            nn.Linear(512, N_ACTIONS),
        )

    def forward(self, x):
        return self.body(x)


class QNetTransformer(nn.Module):
    """旧版 CNN + 位置编码 + Transformer 架构。"""

    def __init__(self):
        super().__init__()
        self.d_model = 128

        # 1. CNN 提取局部特征
        self.body = nn.Sequential(
            nn.Conv2d(LOG2_MAX, 64, 3, padding=1), nn.ReLU(),
            nn.Conv2d(64, self.d_model, 3, padding=1), nn.ReLU(),
        )

        # 2. 可学习的位置编码 (4x4 = 16 个格子)
        self.pos_embed = nn.Parameter(torch.zeros(1, SIZE * SIZE, self.d_model))

        # 3. Transformer 层（捕获全局依赖）
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=self.d_model,
            nhead=4,
            dim_feedforward=256,
            dropout=0.1,
            batch_first=True,
        )
        self.transformer = nn.TransformerEncoder(encoder_layer, num_layers=2)

        # 4. 输出头
        self.head = nn.Sequential(
            nn.Flatten(),
            nn.Linear(SIZE * SIZE * self.d_model, 512),
            nn.ReLU(),
            nn.Linear(512, N_ACTIONS),
        )

    def forward(self, x):
        x = self.body(x)                    # -> (B, 128, 4, 4)
        x = x.flatten(2).transpose(1, 2)    # -> (B, 16, 128)
        x = x + self.pos_embed
        x = self.transformer(x)             # -> (B, 16, 128)
        return self.head(x)                 # -> (B, 4)

class Test_Dueling_DQN(nn.Module):  #新增实验项
    def __init__(self):
        super().__init__()
        self.feature = nn.Sequential(
            nn.Conv2d(LOG2_MAX, 192, 3, padding=1), nn.ReLU(),
            nn.Conv2d(192, 192, 3, padding=1), nn.ReLU(),
            nn.Flatten(),
            nn.Linear(192 * 4 * 4, 512), nn.ReLU()
        )
        self.value = nn.Linear(512, 1)
        self.advantage = nn.Linear(512, N_ACTIONS)

    def forward(self, x):
        feat = self.feature(x)
        v = self.value(feat)
        a = self.advantage(feat)
        return v + a - a.mean(dim=1, keepdim=True)


# 定义残差块
class ResBlock(nn.Module):

    def __init__(self, channels):
        super().__init__()
        self.conv1 = nn.Conv2d(channels, channels, 3, padding=1)
        self.bn1 = nn.BatchNorm2d(channels)
        self.conv2 = nn.Conv2d(channels, channels, 3, padding=1)
        self.bn2 = nn.BatchNorm2d(channels)

    def forward(self, x):
        residual = x
        out = F.relu(self.bn1(self.conv1(x)))
        out = self.bn2(self.conv2(out))
        out += residual  # 残差连接，神级操作
        return F.relu(out)

class QNetResNet(nn.Module):

    """新版  ResNet + 全局池化 + 轻量级残差网络。"""

    def __init__(self):
        super().__init__()
        # 输入 16 通道 (one-hot)
        self.conv_in = nn.Conv2d(LOG2_MAX, 128, 3, padding=1)
        
        # 堆叠 2 个残差块（如果你的显卡撑得住，可以加到 3-4 个）
        self.res_blocks = nn.Sequential(
            ResBlock(128),
            ResBlock(128)
        )
        
        # Dueling 拆分
        self.value = nn.Sequential(
            nn.Conv2d(128, 1, 1),          # 1x1 卷积将通道降至 1
            nn.Flatten(),                  # 变成 [Batch, 16]
            nn.Linear(16, 1)               # 输出 V(s)
        )
        self.advantage = nn.Sequential(
            nn.Conv2d(128, 1, 1),          # 1x1 卷积将通道降至 1
            nn.Flatten(),                  # 变成 [Batch, 16] (对应16个格子的优势)
            nn.Linear(16, N_ACTIONS)       # 输出 A(s,a)
        )

    def forward(self, x):
        feat = F.relu(self.conv_in(x))
        feat = self.res_blocks(feat)
        
        v = self.value(feat)
        a = self.advantage(feat)
        
        # Dueling 合并
        q = v + a - a.mean(dim=1, keepdim=True)
        return q

ARCH_CLASSES = {
    ARCH_CNN: QNetCNN,
    ARCH_TCNN: QNetTransformer,
    ARCH_DUELING: Test_Dueling_DQN,
    ARCH_RESNET: QNetResNet,
}


# 默认网络（新训练使用纯 CNN）
QNet = QNetCNN

# Dueling DQN 的规范别名（Test_Dueling_DQN 为既有定义，保留向后兼容）
DuelingQNet = Test_Dueling_DQN

# ResNet 的规范别名（QNetResNet 为既有定义）
ResNetQNet = QNetResNet

ARCH_NAMES_CN = {
    ARCH_CNN: '纯 CNN',
    ARCH_TCNN: 'CNN+Transformer（旧）',
    ARCH_DUELING: 'Dueling DQN',
    ARCH_RESNET: 'ResNet（残差）',
}


def detect_arch(state_dict):
    """按 state_dict 键名识别架构。

    - 'conv_in.'/'res_blocks.' 存在 -> ResNet（残差）
    - 'feature.' 存在 -> Dueling
    - 'value.'/'advantage.' 存在 -> Dueling
    - 'transformer.'/'pos_embed' -> CNN+Transformer（旧）
    - 其余 -> 纯 CNN
    """
    keys = list(state_dict.keys())
    joined = '\n'.join(keys)
    if 'conv_in.' in joined or 'res_blocks.' in joined:
        return ARCH_RESNET
    if 'feature.' in joined or 'value.' in joined or 'advantage.' in joined:
        return ARCH_DUELING
    for k in keys:
        if k.startswith('transformer.') or k.startswith('pos_embed'):
            return ARCH_TCNN
    return ARCH_CNN


def build_net(arch=ARCH_CNN):
    """按架构名构造网络。"""
    cls = ARCH_CLASSES.get(arch, QNetCNN)
    return cls()


def net_arch(net):
    """返回网络实例对应的架构名。"""
    if isinstance(net, QNetCNN):
        return ARCH_CNN
    if isinstance(net, QNetTransformer):
        return ARCH_TCNN
    if isinstance(net, Test_Dueling_DQN):
        return ARCH_DUELING
    if isinstance(net, QNetResNet):
        return ARCH_RESNET
    return ARCH_CNN


def load_net_any(state_dict, device='cpu'):
    """根据 state_dict 自动选择架构并加载，返回 (net, arch)。net 处于 eval 模式。"""
    arch = detect_arch(state_dict)
    net = build_net(arch)
    net.load_state_dict(state_dict)
    net.to(device)
    net.eval()
    return net, arch