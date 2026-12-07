"""Auth / 用户管理 —— 从 gateway.py 提取。"""

import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Dict, Optional

import yaml
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Token 状态

_tokens: Dict[str, dict] = {}
_tokens_lock = threading.Lock()
_TOKEN_EXPIRE_SECONDS = 24 * 3600


# Token 管理

def _create_token(username: str, user_id: str) -> str:
    token = secrets.token_hex(32)
    with _tokens_lock:
        _tokens[token] = {
            "user_id": user_id,
            "username": username,
            "created_at": time.time(),
        }
    return token


def _validate_token(token: str) -> Optional[str]:
    with _tokens_lock:
        entry = _tokens.get(token)
        if not entry:
            return None
        if time.time() - entry["created_at"] > _TOKEN_EXPIRE_SECONDS:
            del _tokens[token]
            return None
        return entry["user_id"]


def register_token(token: str, username: str, user_id: str) -> None:
    """登记一个外部已持有的 token（桌面端主进程生成，经环境变量注入）。

    与 _create_token 的区别只在于 token 值由调用方给定：桌面端不用走浏览器
    登录页，但仍复用同一套 token 存储与过期校验。
    """
    with _tokens_lock:
        _tokens[token] = {
            "user_id": user_id,
            "username": username,
            "created_at": time.time(),
        }


def _revoke_token(token: str) -> bool:
    """删除指定 token，用于主动退出登录。返回是否成功删除。"""
    with _tokens_lock:
        if token in _tokens:
            del _tokens[token]
            return True
        return False


# 历史版本硬编码的默认管理员口令。曾经安装过的用户 config.yaml 里仍是这个值，
# 而它是公开可查的，等同于无认证。读取时一律视为「未配置」。
_LEGACY_DEFAULT_TOKENS = {"jify-admin-2026"}


def _get_admin_token() -> str:
    try:
        with open(os.path.expanduser("~/.jify/config.yaml")) as f:
            cfg = yaml.safe_load(f) or {}
        token = cfg.get("admin_token", "") or ""
        if token in _LEGACY_DEFAULT_TOKENS:
            logger.warning(
                "admin_token 仍是历史版本硬编码的默认值，已拒绝使用。"
                "请在 ~/.jify/config.yaml 中改为随机值（如 python -c "
                "\"import secrets;print(secrets.token_urlsafe(24))\" 的输出）"
            )
            return ""
        return token
    except Exception:
        return ""


# 登录失败限速（内存计数，按来源 IP 滑动窗口）

_LOGIN_MAX_FAILS = 5
_LOGIN_WINDOW_SECONDS = 60
_login_fails: Dict[str, list] = {}
_login_lock = threading.Lock()


def _login_fails_recent(ip: str) -> list:
    """返回窗口内的失败时间戳，同时清理过期记录。"""
    now = time.time()
    with _login_lock:
        stamps = [t for t in _login_fails.get(ip, []) if now - t < _LOGIN_WINDOW_SECONDS]
        if stamps:
            _login_fails[ip] = stamps
        else:
            _login_fails.pop(ip, None)
        return stamps


def is_login_rate_limited(ip: str) -> bool:
    """窗口内失败次数达到上限则拒绝，返回 True 表示已限速。"""
    return len(_login_fails_recent(ip)) >= _LOGIN_MAX_FAILS


def record_login_failure(ip: str) -> None:
    now = time.time()
    with _login_lock:
        _login_fails.setdefault(ip, []).append(now)


def clear_login_failures(ip: str) -> None:
    with _login_lock:
        _login_fails.pop(ip, None)


# 请求模型

class AdminLoginRequest(BaseModel):
    token: str
