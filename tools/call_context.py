# -*- coding: utf-8 -*-
"""工具调用的可终止资源协议。

问题：Python 无法强杀线程。工具超时后线程仍卡在 C 层阻塞（等进程 / 等网络 / 等 IO），
外层只能放弃等待，无法真正终止。

办法：把「可被外部杀死的资源句柄」交给调用方托管。工具在拿到外部资源（子进程、
容器、连接）时登记一个 killer；外层超时时从 watchdog 线程调用它，真正把资源干掉。
工具线程随后会因为资源消失而自行返回，不是被强行打断。

覆盖边界（两级机制互补，缺一不可）：

1. killer 协议：能终止「外部资源」（子进程 / 容器）。工具线程随之自行返回。
2. 取消信号：kill 不掉的东西（纯 Python 循环、模型流式响应、进程内等待）靠
   工具在自然边界主动检查后优雅退出。这需要工具配合，故只在长循环里接入。
"""

import contextvars
import threading
import time
from typing import Any, Callable, List, Optional, Tuple


class CallContext:
    """单次工具调用的上下文，承载可终止资源的登记、取消信号与统一清理。

    线程安全：工具线程登记、watchdog 线程执行清理，两边并发访问。
    """

    def __init__(self, cancel_event: Optional[threading.Event] = None,
                 # labels 已停用：无任何工具读取 call_ctx.labels（原计划的
                 # 攻击图定位/评分留痕消费方未落地，属死接线）。
                 # 恢复时加回形参、下方属性，并在 typing 导入里补 Dict。
                 # labels: Optional[Dict[str, str]] = None,
                 ) -> None:
        self._killers: List[Tuple[str, Callable[[], Any]]] = []
        self._lock = threading.Lock()
        self._killed = False
        self.kill_results: List[Tuple[str, bool, str]] = []
        self._registered_after_kill = 0
        # 协作式取消信号：kill 不掉进程内阻塞，只能靠工具自行检查后退出。
        # 与 killer 分开：killer 杀资源（强制、立即），cancel_event 通知线程（协作、下一个检查点生效）。
        # 允许外部注入：跨线程场景（team worker）需要与调用方共用同一个 Event。
        self.cancel_event = cancel_event or threading.Event()
        # 本次调用累计花在等人审批上的秒数。
        #
        # 外层 deadline 从提交时刻起算，而审批是「等人」不是「工具在跑」：
        # 用户逐个确认多个工具时，排在后面的会白白消耗预算，明明仍处于合法
        # 等待状态却被外层判成工具超时。外层据此把这段时间加回去。
        #
        # 只记录、不判断：审批自己另有预算（tools.approval 的 timeout），
        # 这里纯粹是给外层超时做补偿，避免两层语义打架。
        self.approval_wait = 0.0
        self._approval_wait_lock = threading.Lock()
        # 当前是否正卡在审批里（未返回）。排队等渲染时也算在途：
        # 只靠返回后累计的话，在途期间 effective_deadline 看不到这段耗时，
        # 外层仍会提前把它判超时。effective_deadline 会把这个在途时长算进去。
        self._approval_pending_since: Optional[float] = None
        # 调用方身份标签（worker_id / task_scope 等）。工具无法从 arguments
        # 可靠得知「是谁在调用」，而有些工具（如攻击图定位、评分留痕）必须知道。
        # 由执行层在创建上下文时写入，工具只读。
        # 已停用：无任何工具读取（死接线），恢复时与签名里的形参一起打开。
        # self.labels: Dict[str, str] = dict(labels or {})

    def register_killer(self, name: str, killer: Callable[[], Any]) -> None:
        """登记外部资源的终止函数。

        竞态处理：若清理已经执行过（外层已超时），立即执行本次登记 —— 否则工具在
        超时后才创建的资源会永久泄漏。这是唯一正确的顺序，不能只记录。

        killer 应满足：幂等、快速返回、不抛异常（抛了也会被吞掉）。
        """
        with self._lock:
            already_killed = self._killed
            if not already_killed:
                self._killers.append((name, killer))
        if already_killed:
            self._registered_after_kill += 1
            self._run_one(name, killer)

    def _run_one(self, name: str, killer: Callable[[], Any]) -> None:
        try:
            ok = bool(killer())
            note = ""
        except Exception as e:  # killer 自身异常不能影响清理流程
            ok = False
            note = str(e)
        self.kill_results.append((name, ok, note))

    def kill_all(self) -> List[Tuple[str, bool, str]]:
        """执行全部已登记的 killer，并把上下文标记为已清理。"""
        with self._lock:
            self._killed = True
            pending = list(self._killers)
            self._killers.clear()
        for name, killer in pending:
            self._run_one(name, killer)
        return list(self.kill_results)

    @property
    def killed(self) -> bool:
        return self._killed

    def cancel(self) -> None:
        """置位取消信号并清理全部外部资源。

        顺序：先 set 信号再 kill 资源 —— 工具若正在检查信号，能立刻看到；
        工具若卡在 killer 能杀的地方，资源消失后自然返回。
        """
        self.cancel_event.set()
        self.kill_all()

    def begin_approval(self) -> None:
        """标记「开始等审批」。嵌套调用只记最外层一次。"""
        with self._approval_wait_lock:
            if self._approval_pending_since is None:
                self._approval_pending_since = time.monotonic()

    def end_approval(self) -> None:
        """标记「审批结束」，把这段耗时并入累计值。"""
        with self._approval_wait_lock:
            started = self._approval_pending_since
            if started is not None:
                self.approval_wait += max(0.0, time.monotonic() - started)
                self._approval_pending_since = None

    def effective_deadline(self, base_deadline: float) -> float:
        """把审批等待时长补偿到 deadline 上。

        外层超时的语义是「工具本身最多跑这么久」，等人审批不是工具在跑，
        因此这段时间要加回去。未发生审批时返回值与入参相同。

        在途审批（还在等渲染 / 等回填）也计入：否则排队中的工具在外层看来
        一直没进展，会先被外层判超时，等不到自己的审批预算。
        """
        now = time.monotonic()
        with self._approval_wait_lock:
            waited = self.approval_wait
            since = self._approval_pending_since
        if since is not None:
            waited += max(0.0, now - since)
        return base_deadline + waited

    def summary(self) -> Optional[str]:
        """把清理结果压成一句给人/模型看的话；无登记资源时返回 None。"""
        results = list(self.kill_results)
        if not results and not self._registered_after_kill:
            return None
        ok_items = [n for n, ok, _ in results if ok]
        fail_items = [(n, note) for n, ok, note in results if not ok]
        parts = []
        if ok_items:
            parts.append("已终止: " + ", ".join(ok_items))
        if self._registered_after_kill:
            parts.append(f"另有 {self._registered_after_kill} 项在超时后才创建，已即时清理")
        for n, note in fail_items:
            parts.append("终止失败: %s%s" % (n, ("（%s）" % note) if note else ""))
        return "；".join(parts)


# 当前工具调用的上下文（contextvars，供工具内部获取）
_call_context: 'contextvars.ContextVar[Optional[CallContext]]' = \
    contextvars.ContextVar('jify_call_context', default=None)


def get_call_context() -> Optional[CallContext]:
    """工具内部调用，拿到本次调用的上下文；不在工具调用中时返回 None。"""
    return _call_context.get()


def set_call_context(ctx: Optional[CallContext]):
    return _call_context.set(ctx)


def reset_call_context(token) -> None:
    try:
        _call_context.reset(token)
    except ValueError:
        # token 来自其他 Context，忽略（跨线程 reset 的边界情况）
        pass


def register_killer(name: str, killer: Callable[[], Any]) -> bool:
    """工具内部调用：登记一个可终止的外部资源。

    Returns:
        True 表示已登记（或已超时并立即清理）；False 表示没有活跃上下文。
    """
    ctx = get_call_context()
    if ctx is None:
        return False
    ctx.register_killer(name, killer)
    return True


def is_cancelled(extra_event: Optional[threading.Event] = None) -> bool:
    """当前调用是否已被取消。工具在长循环的自然边界调用它，命中即优雅退出。

    两级信号源，取或：
    - extra_event：显式传入的事件。跨线程场景必须走这条 —— 裸 threading.Thread
      不继承 contextvars（如 team worker 线程），拿不到调用上下文。
    - 当前线程的 CallContext.cancel_event。

    注意：这不是"能被强杀"。检查点之间的阻隔（一次模型流式响应、一次长命令）
    仍然要等它自然结束才能被发现，因此工具应在循环最内层也插入检查。
    """
    if extra_event is not None and extra_event.is_set():
        return True
    ctx = get_call_context()
    return ctx is not None and ctx.cancel_event.is_set()
