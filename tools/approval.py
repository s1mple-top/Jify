# -*- coding: utf-8 -*-
"""
工具审批模块 — 当工具需要审批时，向用户请求审批。

使用 Rich Panel 展示审批信息，暂停 Live 动画后等待用户输入：
  - Enter (Yes) → 放行，继续执行工具
  - n (No)      → 拒绝本次调用，返回错误供 LLM 调整方案
  - i (Interrupt) → 中断整个 agent loop（旧按键 b/break 仍兼容）

审批请求只登记进队列，工具线程阻塞在 Future 上等待；渲染面板与读取按键
统一由主线程在它独占终端的时机完成（CLI 走 service_pending_approval，
gateway 走 ApprovalBridge + WebSocket）。工具线程从不直接操作终端——那会与
prompt_toolkit 的 raw mode / rich Live 争屏，并把 termios 切回 canonical
（表现为输入退格错乱、光标错位）。
"""
import contextvars
import json
import os
import select
import shutil
import sys
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future
from concurrent.futures import wait as _future_wait
import termios
import threading
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from rich.panel import Panel
from rich.text import Text

from term_state import termios_lock, restore_terminal_sane
from theme import JifyTheme

if TYPE_CHECKING:  # 仅类型标注用，运行期不 import 展示层
    from output_engine import OutputEngine

# 用字符串注解：TYPE_CHECKING 下的名字在运行期不存在，
# 而 Python 3.14 起注解惰性求值，get_type_hints / __annotations__ 访问时仍会求值。
_engine: "Optional[OutputEngine]" = None
_web_bridge = None  # Web 审批桥（gateway 启动时设置，设置后审批改走浏览器弹窗）


class _BreakFlag:
    """按审批归属隔离的「审批中断」标记。

    原先是进程级 threading.Event：gateway 里 A 标签页点「中断」、A 的审批超时、
    A 断连后清理在途请求，都会把整个进程的中断位置位，B 标签页正在跑的工具被
    连带 cancel。改为按归属（contextvar _approval_owner）分桶，互不牵连。

    无归属（CLI 单会话、后台线程）统一落到空串桶，行为与改造前一致。
    保留 threading.Event 的 set/is_set/clear 三个方法，调用方无需改动。
    """

    _MAX_OWNERS = 256  # 防泄漏：淘汰过期的会话桶，避免长期进程无限累积

    def __init__(self):
        self._owners: "OrderedDict[str, None]" = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _key(owner: Optional[str]) -> str:
        if owner is None:
            try:
                owner = get_approval_owner()  # 定义在本文件更下方，调用期解析
            except Exception:
                owner = None
        return owner or ""

    def set(self, owner: Optional[str] = None) -> None:
        key = self._key(owner)
        with self._lock:
            self._owners[key] = None
            self._owners.move_to_end(key)
            while len(self._owners) > self._MAX_OWNERS:
                self._owners.popitem(last=False)

    def is_set(self, owner: Optional[str] = None) -> bool:
        key = self._key(owner)
        with self._lock:
            return key in self._owners

    def clear(self, owner: Optional[str] = None) -> None:
        key = self._key(owner)
        with self._lock:
            self._owners.pop(key, None)


break_requested = _BreakFlag()
_approval_active = False
_no_approve = False  # 免审批开关：True 时 request_approval 直接放行（--no-approve 启动）

# CLI 终端审批：工具线程只登记请求并阻塞在 Future 上，**不碰终端**。
# 渲染与读键盘由主线程在它自己知道的安全时机完成（见 service_pending_approval）。
# 这样避免了「独立线程抢终端」——那会与 prompt_toolkit 的 raw mode 和 rich Live
# 争同一块屏幕，并把 termios 从 raw 切回 canonical（表现为输入退格错乱）。
_cli_pending: Dict[str, tuple] = {}   # aid -> (Future, tool_name, state)
_cli_queue: list = []                 # 待渲染请求，按提交顺序
_cli_lock = threading.Lock()
_cli_renderer = None                  # 主线程注册的渲染回调
# 选择读取器：常驻 REPL UI 模式下由它接管（把提问做成底部输入框的一次模态读取），
# 避免 _read_approval_choice 的 termios 直读 stdin 与 prompt_toolkit 互踩。
_cli_choice_reader = None             # fn(tool_name, timeout) -> bool
# 向用户提问（ask_user）的渲染回调。与审批共用同一条串行队列，
# 区别只在渲染方式与回填值（选项下标 / None）。
_cli_question_renderer = None         # fn(req: dict) -> Optional[int]

# 审批预算的计时起点在「轮到渲染时」，不在登记时。
#
# 面板是串行渲染的（一次只显示一个），若从登记时刻起算预算，多个审批排队时
# 排在后面的会被前面的耗时吃掉预算：用户还没来得及看到面板，工具线程就已超时
# 放弃，还顺带把整轮任务判成「用户中断」。这里改为请求被取出去渲染时才写入
# taken_at，工具线程只按 taken_at 之后的耗时判定超时。
#
# 同时必须有排队阶段的上限：若当前上下文根本没有渲染者（无人值守、渲染器
# 未注册），不能让工具线程永久挂死。该上限只做兜底，远大于单次审批预算。
_QUEUE_WAIT_CAP = 600.0
# 工具线程检查超时/完成状态的轮询间隔。只等自己的 Future，开销可忽略。
_APPROVAL_POLL = 0.1
# 轮次级免审批：审批时选「本轮全放行」后，本会话本轮后续审批直接放行。
# 按会话归属存：gateway 多标签页时，一个会话放行不应波及其他会话。
# 键为会话 id，无归属（CLI）用空串。
_auto_approve_owners: set = set()
_auto_approve_lock = threading.Lock()

def set_approval_engine(engine: "OutputEngine") -> None:
    global _engine
    _engine = engine


def _auto_owner(owner: Optional[str]) -> str:
    return owner or ""


def set_auto_approve(enabled: bool, owner: Optional[str] = None) -> None:
    """开启/关闭轮次级免审批，默认作用于当前上下文的会话。"""
    key = _auto_owner(owner if owner is not None else get_approval_owner())
    with _auto_approve_lock:
        if enabled:
            _auto_approve_owners.add(key)
        else:
            _auto_approve_owners.discard(key)
    if enabled:
        _approve_pending_for_owner(key)


def _approve_pending_for_owner(owner_key: str) -> int:
    """把该会话已在排队/等在途的审批直接放行（轮次免审批开启时调用）。

    这些请求在开启之前就已登记，工具线程阻塞在 Future 上，不会再经过
    _request_approval 入口的 is_auto_approve 判断；不在这里放行的话，
    用户选了 shift 之后队列里剩下的还要逐个审批一遍。

    正在渲染中的那一个不在队列里（已被取出），不会重复回填。
    """
    aids = []
    with _cli_lock:
        for req in _cli_queue:
            if req.get("kind") == "question":
                continue
            aid = req.get("id", "")
            item = _cli_pending.get(aid)
            if item is None:
                continue
            if (item[2].get("owner") or "") == owner_key:
                aids.append(aid)
    finished = 0
    for aid in aids:
        if _finish(aid, approved=True, break_loop=False):
            finished += 1
    bridge = _web_bridge
    if bridge is not None:
        finished += bridge.approve_pending(owner_key)
    return finished


def is_auto_approve(owner: Optional[str] = None) -> bool:
    """查询当前会话本轮是否已开启免审批。"""
    key = _auto_owner(owner if owner is not None else get_approval_owner())
    with _auto_approve_lock:
        return key in _auto_approve_owners


def clear_auto_approve(owner: Optional[str] = None) -> None:
    """轮次起点重置本会话的轮次级免审批。"""
    key = _auto_owner(owner if owner is not None else get_approval_owner())
    with _auto_approve_lock:
        _auto_approve_owners.discard(key)


def set_no_approve(enabled: bool) -> None:
    """设置免审批模式（启动参数 --no-approve 或 /approve 命令调用）。"""
    global _no_approve
    _no_approve = enabled


def is_no_approve() -> bool:
    """查询当前是否处于免审批模式。"""
    return _no_approve


def set_web_bridge(bridge) -> None:
    """设置 Web 审批桥（gateway 启动时调用）。设置后审批请求改走浏览器弹窗，而非进程 stdin。"""
    global _web_bridge
    _web_bridge = bridge


# 审批请求的会话归属（contextvar）。
# 用途：gateway 多标签页/多会话时，每个 WS 连接只应收到「自己会话」的审批弹窗。
# 由 WS 处理端在调用 agent.run 前设置；asyncio.to_thread 会传播 contextvars，
# 因此工具线程里调 request_approval 时能读到。未设置（None）时退化为「谁都能取」，
# 与改造前行为一致，兼容子线程 / 后台任务等无归属调用。
_approval_owner: 'contextvars.ContextVar[Optional[str]]' = \
    contextvars.ContextVar('jify_approval_owner', default=None)


def set_approval_owner(owner: Optional[str]):
    """设置当前上下文的审批归属，返回 token 供 reset 使用。"""
    return _approval_owner.set(owner)


def reset_approval_owner(token) -> None:
    try:
        _approval_owner.reset(token)
    except ValueError:
        pass  # token 来自其他 Context（跨线程边界），忽略


def get_approval_owner() -> Optional[str]:
    return _approval_owner.get()


class ApprovalBridge:
    """Web 审批桥（线程安全单例）。

    gateway 启动时创建并 set_web_bridge(this)，此后 request_approval 不再操作进程 stdin，
    而是通过本桥：后台线程 request() 阻塞等待，asyncio drain_loop 轮询 poll() 取请求推给
    前端，前端点按钮回传后 respond() 回填 Future 解除阻塞。

    语义对齐 CLI 终端审批：
      - 批准  → f.set_result(True)
      - 拒绝  → f.set_result(False)
      - 中断  → f.set_exception(ApprovalBreak)（等价 CLI 的 b）
      - 超时  → 抛 ApprovalBreak（等价 CLI 的 select 超时 break）
    """

    def __init__(self):
        # aid -> (Future, tool_name, owner)。owner 显式存一份而不是只留在
        # _queue 里：请求被 poll 取走后仍在等回传，那时只能从 _pending 判断归属。
        self._pending: Dict[str, tuple] = {}
        self._lock = threading.Lock()
        # 待推送请求改为带锁的列表：poll 需按归属挑取，queue.Queue 只能先进先出
        self._queue: list = []

    def request(self, tool_name: str, args: dict, preview: Optional[str],
                timeout: float = 120.0) -> bool:
        """登记审批请求并阻塞等待前端回传。返回 True/False，或抛 ApprovalBreak。"""
        aid = uuid.uuid4().hex
        f: Future = Future()
        owner = get_approval_owner()
        with self._lock:
            self._pending[aid] = (f, tool_name, owner)
            self._queue.append({
                "id": aid,
                "tool_name": tool_name,
                "args": args,
                "preview": preview,
                # 归属会话：让对应 WS 连接认领，避免多标签页串台
                "_owner": owner,
            })
        try:
            return f.result(timeout=timeout)
        except TimeoutError:
            with self._lock:
                self._pending.pop(aid, None)
                self._queue = [it for it in self._queue if it.get("id") != aid]
            raise ApprovalBreak(tool_name)

    def poll(self, owner: Optional[str] = None,
             seen: Optional[set] = None) -> Optional[dict]:
        """查看一个待推送的审批请求（不消费，请求留在队列里直到有结果）；无则返回 None。

        owner 为调用方（WS 连接）的会话 id：
          - 请求归属相同 → 可取
          - 请求无归属（None）→ 任一方可取（后台/子线程发起的审批）
          - 归属不同 → 跳过，留给对应连接
        owner 传 None 表示不按归属过滤（等价改造前行为）。

        seen 为本连接已推送过的请求 id 集合，用于去重。同一会话的多个 WS 连接
        各自轮询，请求必须推给每个连接（谁先点谁生效），因此不能取走即删 ——
        否则只有先轮询到的那个连接能看到弹窗，其它连接只能等到超时。
        队列的清理统一由 respond / 超时 / purge 完成。
        """
        with self._lock:
            for item in self._queue:
                req_owner = item.get("_owner")
                if owner is not None and req_owner is not None and req_owner != owner:
                    continue
                if seen is not None and item.get("id") in seen:
                    continue
                out = dict(item)
                out.pop("_owner", None)
                return out
        return None

    def live_ids(self, owner: Optional[str] = None) -> set:
        """仍在等待结果的请求 id 集合（按 owner 过滤，语义同 poll）。

        供连接侧识别「已推给本连接、但结果已定（别处点了 / 超时 / 被清理）」
        的请求，向对应连接补发 approval_resolved 关闭弹窗。
        """
        with self._lock:
            return {
                it.get("id") for it in self._queue
                if owner is None or it.get("_owner") is None or it.get("_owner") == owner
            }

    def respond(self, aid: str, approved: bool, break_loop: bool) -> bool:
        """前端回传审批结果，回填 Future。返回是否成功（aid 存在且未完成）。

        无论成败都从 _queue 移除该请求：poll 不消费，队列由这里 / 超时 / purge 清理。
        同一会话的其它连接随后通过 live_ids 发现它已消失并关闭弹窗。
        """
        with self._lock:
            item = self._pending.pop(aid, None)
            self._queue = [it for it in self._queue if it.get("id") != aid]
        if item is None:
            return False
        f, tool_name, owner = item
        if f.done():
            return False
        if break_loop:
            # 用户在本会话点「中断」：这是真实用户意图，要传递中断信号。
            # 必须显式带 owner —— 本函数运行在 WS 处理端，那里的 contextvar
            # 是「连接」而非「发起该审批请求的会话」，取错桶等于信号丢失。
            f.set_exception(ApprovalBreak(tool_name, owner=owner))
        else:
            f.set_result(approved)
        return True

    def request_question(self, question: str, options: list,
                         timeout: float = 120.0) -> Optional[int]:
        """登记提问并阻塞等前端回传选项下标。Esc / 超时 / 清理 → None。"""
        aid = uuid.uuid4().hex
        f: Future = Future()
        owner = get_approval_owner()
        with self._lock:
            self._pending[aid] = (f, "ask_user", owner)
            self._queue.append({
                "id": aid,
                "kind": "question",
                "question": question,
                "options": list(options),
                "timeout": timeout,
                "_owner": owner,
            })
        try:
            return f.result(timeout=timeout)
        except (TimeoutError, ApprovalBreak):
            return None
        finally:
            with self._lock:
                self._pending.pop(aid, None)
                self._queue = [it for it in self._queue if it.get("id") != aid]

    def approve_pending(self, owner_key: str) -> int:
        """把该会话已排队的审批直接放行（轮次免审批开启时调用），返回处理数量。

        与 CLI 队列同因：这些请求在开启免审批前就已登记，工具线程已阻塞在
        Future 上，不会再走 _request_approval 入口的 is_auto_approve 判断。
        仅放行审批请求，ask_user 提问不受免审批影响。
        """
        with self._lock:
            aids = [
                aid for aid, (f, tool_name, owner) in self._pending.items()
                if tool_name != "ask_user"
                and (owner or "") == owner_key
                and not f.done()
            ]
        for aid in aids:
            self.respond(aid, approved=True, break_loop=False)
        return len(aids)

    def respond_question(self, aid: str, index) -> bool:
        """前端回传选项下标（None 表示跳过/Esc），回填 Future。"""
        with self._lock:
            item = self._pending.pop(aid, None)
            self._queue = [it for it in self._queue if it.get("id") != aid]
        if item is None:
            return False
        f = item[0]
        if f.done():
            return False
        f.set_result(index)
        return True

    def purge(self, owner: str) -> int:
        """把某会话名下所有在途审批判为中断，返回处理数量。

        会话被删除 / WS 连接断开 / 内存会话被驱逐后，不会再有 drain_loop
        轮询本会话的请求。不清掉的话工具线程要空等到 120s 超时才会收到
        ApprovalBreak，期间它占着 worker，也拖着整个 agent 轮次不结束。

        只动归属完全匹配的请求：无归属（None）的来自后台线程，不属于任何
        会话，删某个会话时不该牵连。
        """
        to_break: list = []
        with self._lock:
            for aid, item in list(self._pending.items()):
                if item[2] == owner:
                    self._pending.pop(aid, None)
                    to_break.append(item[:2])
            self._queue = [it for it in self._queue if it.get("_owner") != owner]
        # 锁外回填：set_exception 会唤醒工具线程，持锁做这件事可能让它
        # 在拿 _lock 时阻塞，形成不必要的耦合
        #
        # propagate=True + 显式 owner：
        #   - 必须置位**本会话**的停止标记，否则断连的 agent loop 不会自行停下。
        #     gateway 的 run_task.cancel() 杀不掉 asyncio.to_thread 里的线程，
        #     不置位的话该轮会继续跑，后续每个需审批的工具各自空等 120s，
        #     断连会话变成空转僵尸。
        #   - 不波及别的会话靠的是 owner 分桶（_BreakFlag），而不是「不置位」。
        #     置位的是 "SESS-A" 桶，B 会话读自己的桶，天然读不到。
        for f, tool_name in to_break:
            if not f.done():
                f.set_exception(ApprovalBreak(tool_name, owner=owner))
        return len(to_break)


def is_approval_active() -> bool:
    return _approval_active


# CLI 终端审批：主线程一侧的接口

def set_cli_renderer(fn) -> None:
    """注册主线程渲染回调。

    fn(req: dict) -> str，req 含 id / tool_name / args / preview / timeout，
    返回值取 "approve" / "reject" / "break"。CLI 启动时注册一次。
    """
    global _cli_renderer
    _cli_renderer = fn


def set_cli_choice_reader(fn) -> None:
    """注册选择读取器（fn(tool_name, timeout) -> bool）。None 表示走 termios 直读。"""
    global _cli_choice_reader
    _cli_choice_reader = fn


def set_cli_question_renderer(fn) -> None:
    """注册 ask_user 的渲染回调（fn(req: dict) -> Optional[int]）。None 表示当前离线交互。"""
    global _cli_question_renderer
    _cli_question_renderer = fn


def has_pending_approval() -> bool:
    """是否有待渲染的审批请求（供 prompt 唤醒与 toolbar 判定使用）。"""
    with _cli_lock:
        return bool(_cli_queue)


def pending_approval_count() -> int:
    """待渲染的审批请求数量（除当前正在渲染的之外还有几个在排队）。"""
    with _cli_lock:
        return len(_cli_queue)


def _take_pending_approval() -> Optional[dict]:
    """取出一个待渲染请求，并在此刻开始计算本次审批的预算。

    taken_at 必须在这里写入而不是登记时：排队阶段不算审批耗时，
    否则多个审批串行渲染时，后面的会被前面的耗时吃掉预算。
    """
    with _cli_lock:
        if not _cli_queue:
            return None
        req = _cli_queue.pop(0)
        item = _cli_pending.get(req.get("id", ""))
        if item is not None:
            item[2]["taken_at"] = time.monotonic()
        return req


def _withdraw(aid: str) -> bool:
    """撤回一个已登记但尚未渲染/已超时的请求。"""
    with _cli_lock:
        item = _cli_pending.pop(aid, None)
        if item is not None:
            _cli_queue[:] = [it for it in _cli_queue if it.get("id") != aid]
        return item is not None


def _finish(aid: str, approved: bool, break_loop: bool,
            propagate: bool = True) -> bool:
    """回填结果，唤醒阻塞中的工具线程。返回是否真正生效。

    propagate 仅对 break_loop 生效：用户主动选中断为 True，
    系统清理在途请求（/clear、/exit）为 False —— 后者不是用户意图，
    不该把中断标记留给下一个轮次。
    """
    with _cli_lock:
        item = _cli_pending.pop(aid, None)
        if item is not None:
            _cli_queue[:] = [it for it in _cli_queue if it.get("id") != aid]
    if item is None:
        return False
    f, tool_name, _state = item
    if f.done():
        return False
    if break_loop:
        f.set_exception(ApprovalBreak(tool_name, propagate=propagate))
    else:
        f.set_result(approved)
    return True


def _finish_value(aid: str, value) -> bool:
    """回填交互结果（ask_user 的选项下标 / None），唤醒阻塞中的工具线程。"""
    with _cli_lock:
        item = _cli_pending.pop(aid, None)
    if item is None:
        return False
    f, _tool_name, _state = item
    if f.done():
        return False
    f.set_result(value)
    return True


def service_pending_approval() -> str:
    """主线程调用：若存在待审批/待提问请求，渲染一个并回填结果。

    返回值供调用方判断是否需要让出循环：
      "approve" / "reject" / "break" / "question" 表示处理了一个请求，
      "none" 表示无事可做。

    调用前提：调用方当前独占终端（rich Live 已停、prompt_toolkit 已退出）。
    这里是整个 CLI 交互提示唯一的渲染点，工具线程永远不直接写终端。
    """
    # 后台对话（/back）线程：自己发起的审批已经被 fail-closed 拒绝（见
    # _request_approval 开头的 in_bg 判断），也不能去服务前台排队的审批。
    # 审批队列是整个进程共享的，后台线程在等自己任何工具时（哪怕是
    # 不需要审批的 read_file）都会调到本函数，会把前台的请求取走、
    # 在后台线程里弹出选择器，与前台抢同一个 ReplUI 选择器。
    try:
        from bg_scope import in_bg
        if in_bg():
            return "none"
    except Exception:
        pass

    renderer = _cli_renderer
    if renderer is None and _cli_question_renderer is None:
        return "none"
    req = _take_pending_approval()
    if req is None:
        return "none"

    aid = req["id"]
    if req.get("kind") == "question":
        qrenderer = _cli_question_renderer
        if qrenderer is None:
            _finish_value(aid, None)
            return "question"
        try:
            choice = qrenderer(req)
        except BaseException:
            # 渲染/读输入自身抛错（Ctrl+C 等）：回填 None，避免工具线程永远挂住
            _finish_value(aid, None)
            raise
        _finish_value(aid, choice)
        return "question"

    # 兜底：轮次免审批刚开启时可能有请求恰好错过登记时的判断（或刚被取出），
    # 直接放行，不再弹审批面板。
    item = _cli_pending.get(aid)
    if is_auto_approve((item[2].get("owner") if item else None) or ""):
        _finish(aid, approved=True, break_loop=False)
        return "approve"

    if renderer is None:
        _finish(aid, approved=False, break_loop=True)
        return "break"
    try:
        decision = renderer(req)
    except BaseException:
        # 渲染/读输入自身抛错（Ctrl+C 等）：按中断处理，避免工具线程永远挂住
        _finish(aid, approved=False, break_loop=True)
        raise

    if decision == "approve":
        _finish(aid, approved=True, break_loop=False)
        return "approve"
    if decision == "reject":
        _finish(aid, approved=False, break_loop=False)
        return "reject"
    _finish(aid, approved=False, break_loop=True)
    return "break"


def cancel_pending_approvals() -> int:
    """把所有在途审批判为中断，返回处理数量。

    用于 /clear、中断、退出等场景：这些时候不会再有主线程去渲染，
    留在队列里只会让工具线程空等到超时。

    propagate=False：清理是系统行为，不是用户在审批面板上选的「中断」。
    置位中断标记会让 agent loop 把整个任务判成被用户中断并丢弃后续工具调用。
    """
    with _cli_lock:
        aids = list(_cli_pending.keys())
        _cli_queue.clear()
    for aid in aids:
        _finish(aid, approved=False, break_loop=True, propagate=False)
    return len(aids)


def clear_break(owner: Optional[str] = None) -> None:
    break_requested.clear(owner)


class ApprovalBreak(Exception):
    """审批中断。

    propagate 只区分「要不要置位本会话的停止标记」：

    - True（默认）：用户主动选中断；也用于会话断连/淘汰/删除时的 purge。
      后者必须置位，否则 gateway 里 asyncio.to_thread 跑的 agent 线程无法被
      run_task.cancel() 杀掉，该轮会继续跑、后续审批各空等 120s。
    - False：仅用于 CLI 的 /clear、/exit 清理 —— 那里没有需要靠 break 退出的
      loop，主线程自己会收尾。

    隔离靠 owner 而非 propagate：标记按 owner 分桶，置位 "SESS-A" 的桶不会
    让 SESS-B 读到。所以「不波及别的会话」是 _BreakFlag 的职责。
    """

    def __init__(self, tool_name: str = "", propagate: bool = True,
                 owner: Optional[str] = None):
        self.tool_name = tool_name
        self.propagate = propagate
        self.owner = owner if owner is not None else get_approval_owner()
        if propagate:
            break_requested.set(self.owner)
        super().__init__(f"审批中断: 用户拒绝了 {tool_name} 并选择 break")


class ApprovalDenied(Exception):
    def __init__(self, tool_name: str = ""):
        self.tool_name = tool_name
        super().__init__(f"审批拒绝: 用户拒绝了 {tool_name}")


class ApprovalUnavailable(Exception):
    """当前上下文无法弹出审批（后台/无人值守），按 fail-closed 拒绝执行。

    与 ApprovalDenied 区分开：那不是用户的选择，而是「没法问」。调用方
    可以据此给出更准确的提示（改用前台执行 / 换个工具），避免把它当成
    用户明确拒绝而放弃整个方案。
    """

    def __init__(self, tool_name: str = ""):
        self.tool_name = tool_name
        super().__init__(f"审批不可用: 当前上下文无法为 {tool_name} 请求用户审批")


class UserInputUnavailable(Exception):
    """当前环境无法向用户发起交互式提问（非 CLI 交互终端 / 后台对话 / 桌面端）。"""

    def __init__(self, reason: str = ""):
        self.reason = reason
        super().__init__(reason or "当前环境不支持向用户提问")


def _format_args(args: dict) -> str:
    if not args:
        return ""
    parts = []
    for k, v in args.items():
        s = str(v)
        if len(s) > 200:
            s = s[:197] + "..."
        parts.append(f"{k}={s}")
    return ", ".join(parts)


def _render_diff(diff: str) -> Text:
    # 文件头两行（--- a/x / +++ b/x）只供桌面端 diff 卡片显示文件名标题用，
    # CLI 面板上方参数区已展示 path，重复显示只占屏，直接跳过
    lines = [l for l in diff.rstrip("\n").split("\n")
             if not (l.startswith('--- a/') or l.startswith('--- /dev/null')
                     or l.startswith('+++ b/'))]
    t = Text()
    for i, line in enumerate(lines):
        if line.startswith("---") or line.startswith("+++"):
            t.append(line, style=f"bold {JifyTheme.SUBTLE}")
        elif line.startswith("@@"):
            t.append(line, style=f"bold {JifyTheme.ACCENT}")
        elif line.startswith("+"):
            t.append(line, style="on #1a3a1a")
        elif line.startswith("-"):
            t.append(line, style="on #3a1a1a")
        else:
            t.append(line, style=JifyTheme.SUBTLE)
        if i < len(lines) - 1:
            t.append("\n")
    # 结尾补一个换行：调用方会在其后追加分隔线，缺换行会让分隔线粘在最后
    # 一行 diff 末尾，Rich 折行时连成一条被折断的长线。
    t.append("\n")
    return t


def _build_panel(tool_name: str, args_preview: str, preview: Optional[str],
                 width: int, queue_len: int, picker_mode: bool = False) -> Panel:
    """构建审批 Panel

    picker_mode：选择走输入框下方的选择列表（↑↓ 选、Enter 确认），
    不再提示 [Enter]/[n]/[b]/[s] 按键 —— 那套按键只在回退模式（termios
    直读）下有效，弹着选择列表时显示会误导。
    """
    panel_content = Text()
    panel_content.append(f"工具 '{tool_name}' 请求执行\n", style=f"bold {JifyTheme.ACCENT}")
    if args_preview:
        panel_content.append(f"\n参数: {args_preview}\n", style=JifyTheme.SUBTLE)
    else:
        panel_content.append("\n(无参数)\n", style=JifyTheme.SUBTLE)

    if preview:
        panel_content.append("\n" + "─" * (width - 4) + "\n", style=JifyTheme.SUBTLE)
        panel_content.append(_render_diff(preview))
        panel_content.append("─" * (width - 4) + "\n", style=JifyTheme.SUBTLE)

    if picker_mode:
        footer = "select an action below"
    else:
        footer = "[Enter] Yes    [n] No    [i] Interrupt    [s] Shift"
    if queue_len > 0:
        footer = f"[{queue_len + 1} approvals queued]  " + footer
    panel_content.append(f"\n{footer}", style=JifyTheme.YELLOW)

    return Panel(
        panel_content,
        title=f"[bold {JifyTheme.ACCENT}]⏳ 审批: {tool_name}[/]",
        border_style=JifyTheme.ACCENT,
        width=width,
    )


def _print_fallback(tool_name: str, args_preview: str, preview: Optional[str],
                    width: int, queue_len: int) -> None:
    """非 Rich 环境的回退渲染 构建审批块"""
    print()
    print(f"  ╭─ 审批: {tool_name} ─{'─' * (width - 13)}╮")
    print(f"  │  工具 '{tool_name}' 请求执行{' ' * (width - 17 - len(tool_name))}│")
    if args_preview:
        for line in _wrap_text(f"  参数: {args_preview}", width):
            print(line)
    if preview:
        print(f"  │{'─' * (width - 4)}│")
        for line in preview.split("\n")[:60]:
            print(f"  │ {line}{' ' * (width - 4 - len(line))} │")
        if len(preview.split("\n")) > 60:
            remaining = len(preview.splitlines()) - 60
            print(f"  │ ... ({remaining} more lines) ...{' ' * (width - 24 - len(str(remaining)))} │")
    print(f"  ╰{'─' * width}╯")
    print()


def _read_approval_choice(tool_name: str, timeout: float = 120.0) -> bool:
    """读取用户审批输入（由主线程在独占终端时调用）

    调用方需先停掉 rich Live、退出 prompt_toolkit，确保此刻没有其他
    渲染方持有终端。
    使用 select.select() 监听 stdin，超时未输入则自动 break。

    Args:
        timeout: 等待用户输入的超时秒数，超时后自动 break

    Returns:
        True  → 批准
        False → 拒绝
    Raises:
        ApprovalBreak → 用户选择中断 或 审批超时
    """
    global _approval_active

    if _cli_choice_reader is not None:
        # 常驻 UI 模式：输入归 prompt_toolkit 管，不能在这里直接抢 stdin
        _approval_active = True
        try:
            return _cli_choice_reader(tool_name, timeout)
        finally:
            _approval_active = False

    _approval_active = True
    fd = sys.stdin.fileno()
    _saved_tcattr = None
    try:
        with termios_lock:
            _saved_tcattr = termios.tcgetattr(fd)
    except (termios.error, OSError, ValueError):
        _saved_tcattr = None
    try:
        # 先排空所有待输出内容，确保 Panel / prompt 已传输到终端
        sys.stdout.flush()
        # tcdrain 等待内核输出缓冲区排空，防止 Live 大量 ANSI 输出积压
        # 导致终端驱动在切换模式后无法正常处理输入
        with termios_lock:
            termios.tcdrain(fd)
            _canonical = termios.tcgetattr(fd)
            _canonical[0] |= termios.ICRNL                 # iflag: CR→NL，确保 Enter 键被识别
            _canonical[3] |= termios.ECHO | termios.ICANON # lflag: 规范模式 + 回显
            termios.tcsetattr(fd, termios.TCSANOW, _canonical)
        time.sleep(0.08)  # 等待终端稳定，确保 ANSI 转义码处理完毕
        termios.tcflush(fd, termios.TCIFLUSH)

        while True:
            prompt = f"  Approve [{tool_name}]? [Enter] Yes / [N]o / [I]nterrupt / [S]hift: "
            # 先清上一轮残留，再写 prompt；避免清掉用户对当前 prompt 的抢先输入
            termios.tcflush(fd, termios.TCIFLUSH)
            sys.stdout.write(prompt)
            sys.stdout.flush()

            try:
                rlist, _, _ = select.select([fd], [], [], timeout)
            except (KeyboardInterrupt, ValueError):
                print("\n  [审批] 输入中断，默认拒绝")
                return False

            if not rlist:
                print("\n  [审批] ⊘ 超时未操作，默认中断循环\n")
                raise ApprovalBreak(tool_name)

            try:
                # 逐字节读取一行（读到 \n 为止），避免一次 os.read 吞掉多行
                raw = b''
                while True:
                    ch = os.read(fd, 1)
                    if not ch:
                        break
                    raw += ch
                    if ch == b'\n':
                        break
            except (EOFError, KeyboardInterrupt, OSError):
                print("\n  [审批] 输入中断，默认拒绝")
                return False

            if not raw:
                print("\n  [审批] 输入中断，默认拒绝")
                return False

            # 读取完一行后丢弃剩余输入，避免残留影响后续审批及新轮次输入
            try:
                termios.tcflush(fd, termios.TCIFLUSH)
            except termios.error:
                pass

            choice = raw.decode('utf-8', errors='replace').strip().lower()

            if not choice:
                print("  [审批] ✓ 已批准\n")
                return True
            if choice in ("y", "yes"):
                print("  [审批] ✓ 已批准\n")
                return True
            if choice in ("n", "no"):
                print("  [审批] ✗ 已拒绝\n")
                return False
            if choice in ("i", "interrupt", "b", "break"):
                print("  [审批] ⊘ 中断循环\n")
                raise ApprovalBreak(tool_name)
            if choice in ("s", "shift"):
                set_auto_approve(True)
                print("  [审批] ⇧ 本轮后续审批自动批准\n")
                return True
            print("  无效输入，请按回车批准 / n(拒绝) / i(中断) / s(本轮免审批)")
    finally:
        # 先尝试恢复进入审批前的终端状态；若获取失败则退化为 sane 兜底
        try:
            if _saved_tcattr is not None:
                with termios_lock:
                    termios.tcsetattr(fd, termios.TCSADRAIN, _saved_tcattr)
        except (termios.error, OSError, ValueError):
            pass
        # 无论是否恢复成功，都强制兜底到 canonical + echo，杜绝遗留 raw/-echo
        restore_terminal_sane()
        _approval_active = False


def _render_approval_panel(req: dict, queue_len: int = 0,
                           picker_mode: bool = False) -> None:
    """把审批面板打印出来（调用方已确保独占终端）。

    从原 consumer 线程里搬出来的渲染部分：只写屏幕，不读键盘、不改 termios。
    """
    tool_name = req.get("tool_name", "")
    args_preview = _format_args(req.get("args") or {})
    preview = req.get("preview")
    term_width = shutil.get_terminal_size().columns
    width = min(term_width - 4, 100)

    panel = _build_panel(tool_name, args_preview, preview, width, queue_len,
                         picker_mode=picker_mode)
    if _engine is not None and hasattr(_engine, '_console'):
        _engine._console.print()
        _engine._console.print(panel)
        _engine._console.print()
    else:
        _print_fallback(tool_name, args_preview, preview, width, queue_len)


def request_approval(tool_name: str, args: dict, preview: Optional[str] = None,
                     timeout: float = 120.0) -> bool:
    """请求用户审批工具执行，并把等待耗时记到本次调用的 CallContext 上。

    外层 deadline 从工具提交时刻起算，但「等人按回车」不是工具在跑。把这段
    时间累加进 call_ctx.approval_wait，外层据此补偿 deadline，避免多个工具
    逐个审批时排在后面的被误判成工具超时（审批自己另有预算，见 _request_approval）。
    """
    _ctx = None
    try:
        from tools.call_context import get_call_context
        _ctx = get_call_context()
    except Exception:
        pass
    if _ctx is None:
        return _request_approval(tool_name, args, preview, timeout)
    # 标记在途：排队等渲染期间外层也要能看到这段耗时，否则会被外层先判超时
    _ctx.begin_approval()
    try:
        return _request_approval(tool_name, args, preview, timeout)
    finally:
        _ctx.end_approval()


def _request_approval(tool_name: str, args: dict, preview: Optional[str] = None,
                      timeout: float = 120.0) -> bool:
    """请求用户审批工具执行。

    CLI 路径下本函数只把请求登记进队列，然后阻塞在 Future 上；
    真正的面板渲染与按键读取由主线程在安全时机完成
    （见 service_pending_approval）。工具线程不碰终端。

    Args:
        timeout: 等待用户输入的超时秒数，超时后自动视为 break（默认 120 秒）

    Returns:
        True  → 批准
        False → 拒绝
    Raises:
        ApprovalBreak → 用户在任意审批中选择中断 或 审批超时
    """
    # 后台对话（/back）等无人值守场景：没有可弹窗的终端，且不该自作主张放行。
    # fail-closed 拒绝，并让调用方能区分「用户拒绝」与「没法问」。
    try:
        from bg_scope import in_bg
        if in_bg():
            raise ApprovalUnavailable(tool_name)
    except ApprovalUnavailable:
        raise
    except Exception:
        pass

    # 轮次级免审批（本会话本轮已放行）：必须早于 web 桥，
    # 否则桌面端开启后仍会被逐个弹窗，等于没生效。
    if is_auto_approve():
        return True

    # Web 审批桥存在时改走浏览器弹窗（gateway），CLI 仍走主线程渲染
    if _web_bridge is not None:
        return _web_bridge.request(tool_name, args, preview, timeout)

    # 免审批模式：直接放行，不打断长程任务
    #
    # 注意顺序依赖：本分支排在 web 桥之后，因此在 gateway/桌面端进程内不可达
    # （桥在启动时必然设置，上面的 return 先返回了）。当前这是有意的 —— 桌面端
    # 不提供全局免批，只提供 shift 轮次免批（走上面的 is_auto_approve）。
    # 若将来要让桌面端支持全局免批，仅仅给 gw_parser 加 --no-approve 是不够的，
    # 必须同时把本分支挪到 web 桥之前，否则开关会静默失效且无任何提示。
    if _no_approve:
        return True

    aid = uuid.uuid4().hex
    f: Future = Future()
    # taken_at 由渲染侧在取走请求时写入（见 _take_pending_approval）：
    # 排队时间不计入本次审批的预算，避免多个审批串行渲染时后面的被饿死。
    # owner 记下请求归属：开启轮次免审批时按归属把已排队的请求一并放行。
    state: Dict[str, Any] = {"taken_at": None, "owner": get_approval_owner() or ""}
    with _cli_lock:
        _cli_pending[aid] = (f, tool_name, state)
        _cli_queue.append({
            "id": aid,
            "tool_name": tool_name,
            "args": args,
            "preview": preview,
            "timeout": timeout,
        })
    # 主线程轮询到并渲染后回填。两种超时分开判定：
    #   - 已轮到渲染：从 taken_at 起算 timeout，与用户实际可用时间对齐
    #   - 一直在排队：只受 _QUEUE_WAIT_CAP 兜底，避免无渲染者时永久挂死
    queued_at = time.monotonic()
    try:
        while True:
            if f.done():
                return f.result()
            taken_at = state["taken_at"]
            if taken_at is not None:
                if time.monotonic() - taken_at >= timeout:
                    _withdraw(aid)
                    raise ApprovalBreak(tool_name)
            elif time.monotonic() - queued_at >= _QUEUE_WAIT_CAP:
                _withdraw(aid)
                raise ApprovalBreak(tool_name)
            _future_wait([f], timeout=_APPROVAL_POLL)
    except BaseException:
        # 渲染/读键自身已回填或用户中断：确保登记不残留，否则队列里会留一个
        # 永远没人处理的条目，让后续 pending 计数虚高
        if not f.done():
            _withdraw(aid)
        raise


def request_user_choice(question: str, options: List[str],
                        timeout: float = 120.0) -> Optional[int]:
    """向用户发起选择题，阻塞等待选择结果。

    与审批共用同一条串行队列（同一时刻底部选择器只显示一个）：
    工具线程只登记请求，渲染与按键读取由主线程在 service_pending_approval
    里完成，因此等待时长同样计入 CallContext.approval_wait，不被外层工具
    超时误杀。

    Returns:
        选中的选项下标；用户按 Esc 取消 / 超时 / 被取消时返回 None。
    Raises:
        UserInputUnavailable: 当前环境没有可交互的终端（后台对话 / 无渲染器）。
    """
    try:
        from bg_scope import in_bg
        if in_bg():
            raise UserInputUnavailable("后台对话没有可交互的终端，无法向用户提问")
    except UserInputUnavailable:
        raise
    except Exception:
        pass
    if _web_bridge is None and _cli_question_renderer is None:
        raise UserInputUnavailable("当前终端不支持交互式提问")

    ctx = None
    try:
        from tools.call_context import get_call_context
        ctx = get_call_context()
    except Exception:
        pass
    if ctx is not None:
        ctx.begin_approval()
    try:
        # Web/桌面端走审批桥（WS 推 user_question，前端回传选项下标）
        if _web_bridge is not None:
            return _web_bridge.request_question(question, options, timeout)
        return _request_user_choice(question, options, timeout, ctx)
    finally:
        if ctx is not None:
            ctx.end_approval()


def _request_user_choice(question: str, options: List[str], timeout: float,
                         ctx) -> Optional[int]:
    aid = uuid.uuid4().hex
    f: Future = Future()
    state: Dict[str, Any] = {"taken_at": None, "owner": get_approval_owner() or ""}
    with _cli_lock:
        _cli_pending[aid] = (f, "ask_user", state)
        _cli_queue.append({
            "id": aid,
            "kind": "question",
            "question": question,
            "options": list(options),
            "timeout": timeout,
        })
    queued_at = time.monotonic()
    try:
        while True:
            if f.done():
                try:
                    return f.result()
                except ApprovalBreak:
                    # 系统清理在途交互（/clear、/exit）：按「未作答」处理
                    return None
            if ctx is not None and ctx.cancel_event.is_set():
                _withdraw(aid)
                return None
            taken_at = state["taken_at"]
            if taken_at is not None:
                if time.monotonic() - taken_at >= timeout:
                    _withdraw(aid)
                    return None
            elif time.monotonic() - queued_at >= _QUEUE_WAIT_CAP:
                _withdraw(aid)
                return None
            _future_wait([f], timeout=_APPROVAL_POLL)
    except BaseException:
        if not f.done():
            _withdraw(aid)
        raise


def _wrap_text(text: str, width: int) -> list:
    result = []
    inner = width - 4
    while len(text) > inner:
        result.append(f"  │ {text[:inner]} │")
        text = "  " + text[inner:]
    if text:
        result.append(f"  │ {text}{' ' * (inner - len(text))} │")
    return result
