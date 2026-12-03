# -*- coding: utf-8 -*-
"""日志初始化 —— 全部写入 ~/.jify/error/error.log，不碰终端。

为什么必须写文件而不是 stderr：
CLI 运行期间 Rich Live 动画占着 stderr 持续重绘状态行，任何打到 stderr 的
输出都会插进动画中间，把渲染打乱（日志行与状态行交错）。而 Python 的
logging 在未配置时靠 lastResort handler 把 WARNING 及以上直接送 stderr，
等于默认就带着这个干扰。安装 FileHandler 后 lastResort 不再生效，终端干净。

默认只记 WARNING：DEBUG/INFO 里有每轮数条的常规信息（缓存断点、参数调整等），
日常落盘纯属噪音，需要时用 JIFY_DEBUG=1 打开。
"""

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_DIR = Path.home() / ".jify" / "error"
LOG_FILE = LOG_DIR / "error.log"

# 单文件 2MB、保留 3 份。异常日志量很小，这个上限足够覆盖很久的排障窗口，
# 又不会无限涨。
_MAX_BYTES = 2 * 1024 * 1024
_BACKUP_COUNT = 3

_configured = False


def setup_logging(debug: bool = False) -> Path:
    """安装文件日志 handler，返回日志文件路径。

    幂等：重复调用不会叠加 handler。
    """
    global _configured
    if _configured:
        return LOG_FILE

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # 日志含文件路径、会话 id、异常堆栈，收紧为仅属主可读
    try:
        LOG_DIR.chmod(0o700)
    except OSError:
        pass

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.WARNING)

    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=_MAX_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
    )
    # 日志含文件路径与会话 id，收紧为仅属主可读写
    try:
        LOG_FILE.chmod(0o600)
    except OSError:
        pass
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    root.addHandler(handler)

    # 装了 handler 后 lastResort 自动失效，但显式置空更保险：
    # 避免某些库在就绪前先触发过一次输出。
    logging.lastResort = None

    # 第三方库的 INFO 级别噪音（httpx 每次请求一行）不落盘
    for noisy in ("httpx", "httpcore", "urllib3", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _configured = True
    return LOG_FILE


def is_enabled() -> bool:
    """日志是否已初始化。"""
    return _configured