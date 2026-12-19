"""应用日志：运行期异常与关键事件，追加写入，按大小滚动。"""

import logging
import os

from logging.handlers import RotatingFileHandler

_LOGGER = None
_LOG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_logger():
    """返回全局应用日志 logger（懒初始化，单例）。"""
    global _LOGGER
    if _LOGGER is not None:
        return _LOGGER

    _LOGGER = logging.getLogger('app2048')
    _LOGGER.setLevel(logging.INFO)
    if not _LOGGER.handlers:
        handler = RotatingFileHandler(
            os.path.join(_LOG_DIR, 'app.log'),
            maxBytes=5 * 1024 * 1024,   # 5MB 滚动
            backupCount=2,
            encoding='utf-8',
        )
        handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s %(message)s'))
        _LOGGER.addHandler(handler)
        _LOGGER.propagate = False
    return _LOGGER


def log_info(msg):
    get_logger().info(msg)


def log_error(msg, exc=None):
    logger = get_logger()
    if exc:
        logger.error('%s\n%s', msg, exc)
    else:
        logger.error('%s', msg)