# -*- coding: utf-8 -*-
"""JSON 落盘的原子写工具。

自进化产物（experiences.json / user_profile.json）会被后台线程与主流程同时写，
直接 open(w) + json.dump 在中途崩溃或并发交错时会留下半截 JSON，导致下次读取
解析失败、整份数据丢失。这里统一走「临时文件 + fsync + os.replace」，
保证任何时刻磁盘上的文件要么是旧的完整内容，要么是新的完整内容。
"""

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

# 同一进程内对同一路径的并发写串行化。os.replace 本身是原子的，
# 但「读-改-写」序列仍需互斥，否则两次更新会互相覆盖（丢数据）。
_locks: dict = {}
_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def atomic_write_json(path: str | Path, data: Any, indent: int = 2) -> None:
    """把 data 以 JSON 形式原子写入 path。

    先写到同目录的临时文件（同分区才能保证 os.replace 是原子 rename），
    fsync 后 replace 覆盖目标；失败时清理临时文件，原文件保持不变。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    with _lock_for(target):
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=indent)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise