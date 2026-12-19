"""配置持久化：最轻量本地文件方案（JSON），不引入数据库。

上次使用的训练参数与对局参数在下次启动时恢复。
"""

import json
import os

_CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            'app_config.json')

DEFAULTS = {
    'train': {
        'episodes': 3000,
        'gamma': 0.99,
        'lr': 1e-3,
        'batch': 64,
        'buffer': 100000,
        'target_sync': 1000,
        'eps_end': 0.05,
        'eps_decay': 100000,
        'train_every': 2,
        'eval_every': 200,
        'eval_games': 10,
        'seed': 0,
        'per': False,
        'per_alpha': 0.6,
        'per_beta': 0.4,
        'n_step': 3,
        'load': '',
        'device': 'auto',
        'arch': 'cnn',
        'tau': 0.005,
        # 蒸馏
        'distill_enabled': False,
        'distill_teacher': '',
        'distill_loss': 'mse',
        'distill_normalize': True,
        'distill_temp': 1.0,
        'distill_lambda_init': 0.6,
        'distill_lambda_end': 0.05,
        'distill_lambda_steps': 200000,
        'distill_lambda_mode': 'linear',
        # 训练时 Expectimax 介入
        'expimax_enabled': False,
        'expimax_prob': 0.1,
        'expimax_strategy': 'adaptive',
        'expimax_divergence_boost': False,
        'expimax_boost': 5.0,
    },
    'play': {
        'model': 'dqn2048_tcnn.pt',
        'strategy': 'adaptive',
        'gamma': 0.995,
        'danger_empty': 2,
        'deep_empty': 4,
        'step_interval': 0.15,
        'seed': '',
        'color': True,
        'device': 'auto',
    },
}


def _load():
    try:
        with open(_CONFIG_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        # 与默认值合并，缺失键补默认
        for section in DEFAULTS:
            if section not in data:
                data[section] = {}
            for k, v in DEFAULTS[section].items():
                data[section].setdefault(k, v)
        return data
    except (FileNotFoundError, ValueError, OSError):
        return json.loads(json.dumps(DEFAULTS))


def save(section, key, value):
    """保存单个配置项。"""
    data = _load()
    data.setdefault(section, {})
    data[section][key] = value
    try:
        with open(_CONFIG_PATH, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def get(section, key, default=None):
    data = _load()
    return data.get(section, {}).get(key, default if default is not None
                                     else DEFAULTS.get(section, {}).get(key))


def get_all(section):
    data = _load()
    return data.get(section, dict(DEFAULTS.get(section, {})))