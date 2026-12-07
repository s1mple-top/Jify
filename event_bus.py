# -*- coding: utf-8 -*-

import queue
from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class UIEvent:
    type: str
    data: Any = None
    think: Optional[bool] = False


class _EventBus(queue.Queue):
    """共享事件总线 — 工具 / 插件 / AgentLoop 向 CLIConsole 投递 UI 事件。

    覆写 put 而非在各投递点加判断：投递点散落十几处（agent_loop / team /
    todo_tool / 插件），逐个改容易漏；后台对话线程用 bg_scope 标记，凡是它
    投出来的事件一律丢弃，前台消费者不会读到别的轮次的 token 计数与错误行。
    """

    def put(self, item, block: bool = True, timeout=None) -> None:
        try:
            from bg_scope import in_bg
            if in_bg():
                return
        except Exception:
            pass
        super().put(item, block, timeout)


event_bus = _EventBus()
