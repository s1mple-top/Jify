# -*- coding: utf-8 -*-
"""后台对话作用域（/back）。

用 contextvar 标记「当前线程正跑在后台对话里」，让跨线程的全局副作用自动收口：

  - event_bus.put 丢弃：后台轮的 token 计数 / 错误提示不该混进前台的流式动画。
  - team.get_output_engine 返回 None：subagent / team 的进度行不渲染到前台。
  - approval.request_approval 抛 ApprovalUnavailable：后台线程没有终端可以弹窗，
    按 fail-closed 拒绝执行，而不是放行。需要审批的工具（patch_file / exec 等）
    在后台轮里一律不可用，用户需回到前台执行。

contextvars 会随 copy_context 传播进工具线程（_submit_daemon 与流式 fire 路径都
是这么做的），所以工具内部发起的这些调用同样被收口，不需要逐个工具改。
"""

import contextlib
import contextvars

_bg: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "jify_bg_scope", default=False)
# 作用域归属者（后台对话的 task id）。后台轮里转后台的 exec 命令带上它，
# 完成事件只回注给发起者；发起者已结束时事件被丢弃，不会串到前台会话。
_owner: contextvars.ContextVar[str] = contextvars.ContextVar(
    "jify_bg_owner", default="")


def in_bg() -> bool:
    """当前线程是否处于后台对话作用域内。"""
    return _bg.get()


def bg_owner() -> str:
    """当前后台作用域的归属 id（不在作用域内返回空串）。"""
    return _owner.get()


@contextlib.contextmanager
def owner_scope(owner: str):
    """只标记归属者，不置 in_bg 作用域。

    与前台的归属区分走同一条通道（exec 的完成事件按 owner 回注），
    需要「多个前台会话各自收自己的事件」时用它，比如 gateway 按会话隔离。
    """
    t_owner = _owner.set(owner)
    try:
        yield
    finally:
        _owner.reset(t_owner)


@contextlib.contextmanager
def bg_scope(owner: str = ""):
    """进入后台对话作用域（随线程/上下文传播）。"""
    t_bg = _bg.set(True)
    t_owner = _owner.set(owner)
    try:
        yield
    finally:
        _owner.reset(t_owner)
        _bg.reset(t_bg)
