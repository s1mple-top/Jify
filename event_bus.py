# -*- coding: utf-8 -*-

import queue
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass
class UIEvent:
    type: str
    data: Any = None
    think: Optional[bool] = False
    # MESSAGE 类提示是否按错误呈现（前端红色 note）；默认普通提示
    error: bool = False
    # 投递该事件所属的 team 会话 key。空表示「不属于任何会话」，谁都可以消费。
    # 由 _EventBus.put 按当前 ContextVar 自动填充，投递点无需逐个改。
    session: str = ""


class _EventBus(queue.Queue):
    """共享事件总线 — 工具 / 插件 / AgentLoop 向 CLIConsole 投递 UI 事件。

    覆写 put 而非在各投递点加判断：投递点散落十几处（agent_loop / team /
    todo_tool / 插件），逐个改容易漏；后台对话线程用 bg_scope 标记，凡是它
    投出来的事件一律丢弃，前台消费者不会读到别的轮次的 token 计数与错误行。

    单消费者场景（CLI）用 get_nowait/empty 直接全取，行为与改造前一致；
    多消费者场景（gateway 多会话）用 drain_for(key) 只取本会话的事件，其余
    暂存到 _parked 等各自会话来取 —— 否则后连上的会话会把别的会话的进度事件
    抢走（队列是单消费者语义，取一条就少一条）。
    """

    # 暂存区上限：每会话最多留这么多条，超出丢最旧的。防止某个会话长时间
    # 没人消费（标签页关了但没断连）把别的会话的事件一直囤在内存里。
    _PARK_LIMIT = 500

    def __init__(self):
        super().__init__()
        self._parked: Dict[str, List[Any]] = {}
        self._park_lock = threading.Lock()

    def put(self, item, block: bool = True, timeout=None) -> None:
        try:
            from bg_scope import in_bg
            if in_bg():
                return
        except Exception:
            pass
        # 打会话标记：team 的 ContextVar 在工具线程里由 AgentLoop 注入，
        # 在 run() 主线程里也一直有效，故 main 与 tool 两条投递路径都能带上。
        if isinstance(item, UIEvent) and not item.session:
            try:
                from team import get_team_key
                item.session = get_team_key()
            except Exception:
                pass
        super().put(item, block, timeout)

    def drain_for(self, key: str) -> List[Any]:
        """取走属于 key 的事件（含未标记的公共事件），其余暂存待各自会话消费。"""
        out: List[Any] = []
        with self._park_lock:
            out.extend(self._parked.pop(key, ()))
        while True:
            try:
                ev = self.get_nowait()
            except queue.Empty:
                break
            ev_key = getattr(ev, "session", "")
            if not ev_key or ev_key == key:
                out.append(ev)
                continue
            with self._park_lock:
                bucket = self._parked.setdefault(ev_key, [])
                bucket.append(ev)
                if len(bucket) > self._PARK_LIMIT:
                    del bucket[: len(bucket) - self._PARK_LIMIT]
        return out

    def drop_for(self, key: str) -> None:
        """丢弃属于 key 的事件（含已暂存的）。供会话删除/建连清场使用。"""
        with self._park_lock:
            self._parked.pop(key, None)
        while True:
            try:
                ev = self.get_nowait()
            except queue.Empty:
                break
            ev_key = getattr(ev, "session", "")
            if not ev_key or ev_key == key:
                continue
            with self._park_lock:
                bucket = self._parked.setdefault(ev_key, [])
                bucket.append(ev)
                if len(bucket) > self._PARK_LIMIT:
                    del bucket[: len(bucket) - self._PARK_LIMIT]

    def release(self, key: str) -> None:
        """丢弃该会话暂存的事件并清空暂存桶（会话已不存在，不会再有人取）。"""
        with self._park_lock:
            self._parked.pop(key, None)


event_bus = _EventBus()
