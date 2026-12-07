# -*- coding: utf-8 -*-
"""
工具审批模块 — 当工具需要审批时，直接同步向用户请求审批。

使用 Rich Panel 展示审批信息，暂停 Live 动画后等待用户输入：
  - Enter (Yes) → 放行，继续执行工具
  - n (No)      → 拒绝本次调用，返回错误供 LLM 调整方案
  - b (Break)   → 中断整个 agent loop

审批请求通过队列序列化，由独立 consumer 线程串行读取 input()，
调用线程阻塞在 Future 上等待审批结果。
"""
import contextvars
import json
import os
import queue
import select
import shutil
import sys
import time
import uuid
from concurrent.futures import Future
import termios
import threading
from typing import Any, Dict, Optional, TYPE_CHECKING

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
break_requested = threading.Event()
_approval_active = False
_approval_queue: queue.Queue = queue.Queue()
_consumer_started = False
_consumer_lock = threading.Lock()
_no_approve = False  # 免审批开关：True 时 request_approval 直接放行（--no-approve 启动）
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
        self._pending: Dict[str, tuple] = {}  # aid -> (Future, tool_name)
        self._lock = threading.Lock()
        # 待推送请求改为带锁的列表：poll 需按归属挑取，queue.Queue 只能先进先出
        self._queue: list = []

    def request(self, tool_name: str, args: dict, preview: Optional[str],
                timeout: float = 120.0) -> bool:
        """登记审批请求并阻塞等待前端回传。返回 True/False，或抛 ApprovalBreak。"""
        aid = uuid.uuid4().hex
        f: Future = Future()
        with self._lock:
            self._pending[aid] = (f, tool_name)
            self._queue.append({
                "id": aid,
                "tool_name": tool_name,
                "args": args,
                "preview": preview,
                # 归属会话：让对应 WS 连接认领，避免多标签页串台
                "_owner": get_approval_owner(),
            })
        try:
            return f.result(timeout=timeout)
        except TimeoutError:
            with self._lock:
                self._pending.pop(aid, None)
                self._queue = [it for it in self._queue if it.get("id") != aid]
            raise ApprovalBreak(tool_name)

    def poll(self, owner: Optional[str] = None) -> Optional[dict]:
        """取出一个待推送的审批请求；无则返回 None。

        owner 为调用方（WS 连接）的会话 id：
          - 请求归属相同 → 可取
          - 请求无归属（None）→ 任一方可取（后台/子线程发起的审批）
          - 归属不同 → 跳过，留给对应连接
        owner 传 None 表示不按归属过滤（等价改造前行为）。
        """
        with self._lock:
            for i, item in enumerate(self._queue):
                req_owner = item.get("_owner")
                if owner is None or req_owner is None or req_owner == owner:
                    self._queue.pop(i)
                    out = dict(item)
                    out.pop("_owner", None)
                    return out
        return None

    def respond(self, aid: str, approved: bool, break_loop: bool) -> bool:
        """前端回传审批结果，回填 Future。返回是否成功（aid 存在且未完成）。"""
        with self._lock:
            item = self._pending.pop(aid, None)
        if item is None:
            return False
        f, tool_name = item
        if f.done():
            return False
        if break_loop:
            f.set_exception(ApprovalBreak(tool_name))
        else:
            f.set_result(approved)
        return True


def is_approval_active() -> bool:
    return _approval_active


def clear_break() -> None:
    break_requested.clear()


class ApprovalBreak(Exception):
    def __init__(self, tool_name: str = ""):
        self.tool_name = tool_name
        break_requested.set()
        super().__init__(f"审批中断: 用户拒绝了 {tool_name} 并选择 break")


class ApprovalDenied(Exception):
    def __init__(self, tool_name: str = ""):
        self.tool_name = tool_name
        super().__init__(f"审批拒绝: 用户拒绝了 {tool_name}")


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
    lines = diff.rstrip("\n").split("\n")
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
                 width: int, queue_len: int) -> Panel:
    """构建审批 Panel"""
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

    footer = "[Enter] yes    [n] no    [b] break    [s] shift"
    if queue_len > 0:
        footer = f"[{queue_len + 1} 个审批排队]  " + footer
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
    print(f"  │  [Enter] yes    [n] no    [b] break    [s] shift{' ' * max(0, width - 48)}│")
    print(f"  ╰{'─' * width}╯")
    print()


def _read_approval_choice(tool_name: str, timeout: float = 120.0) -> bool:
    """读取用户审批输入（运行在 consumer 线程，保证只有一个 input() 活跃）

    stop_live 由 consumer 在外层调用；本函数负责 input() 循环。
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
            prompt = f"  Approve [{tool_name}]? [Enter] yes / [n]o / [b]reak / [s]hift: "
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
            if choice in ("b", "break"):
                print("  [审批] ⊘ 中断循环\n")
                raise ApprovalBreak(tool_name)
            if choice in ("s", "shift"):
                set_auto_approve(True)
                print("  [审批] ⇧ 本轮后续审批自动批准\n")
                return True
            print("  无效输入，请按回车批准 / n(拒绝) / b(中断) / s(本轮免审批)")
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


def _approval_consumer() -> None:
    """consumer 守护线程：从队列逐个取出审批请求，串行调用 input()"""
    while True:
        item = _approval_queue.get()
        if item is None:
            break

        tool_name, args, preview, timeout, future = item
        f: Future = future

        if break_requested.is_set():
            f.set_result(False)
            continue

        try:
            if _engine is not None:
                _engine.stop_live()

            args_preview = _format_args(args)
            term_width = shutil.get_terminal_size().columns
            width = min(term_width - 4, 100)
            queue_len = _approval_queue.qsize()

            panel = _build_panel(tool_name, args_preview, preview, width, queue_len)

            if _engine is not None and hasattr(_engine, '_console'):
                _engine._console.print()
                _engine._console.print(panel)
                _engine._console.print()
            else:
                _print_fallback(tool_name, args_preview, preview, width, queue_len)

            approved = _read_approval_choice(tool_name, timeout=timeout)
            f.set_result(approved)
        except ApprovalBreak as e:
            f.set_exception(ApprovalBreak(e.tool_name))
            _drain_queue()
        except Exception as e:
            f.set_exception(e)
        finally:
            # restart live AFTER terminal is fully restored (by _read_approval_choice's finally)
            # 跳过 break 场景：agent loop 即将退出，会通过 finalize() → stop_live() 清理，
            # 避免 restart_live() 与 stop_live() 在不同线程中并发导致 Live 泄露
            if _engine is not None and not break_requested.is_set():
                _engine.restart_live()


def _drain_queue() -> None:
    """清空队列中所有未处理的审批请求（break 时调用）"""
    while not _approval_queue.empty():
        try:
            _, _, _, _, f = _approval_queue.get_nowait()
            f.set_result(False)
        except queue.Empty:
            break


def _start_consumer() -> None:
    global _consumer_started
    with _consumer_lock:
        if _consumer_started:
            return
        clear_break()
        t = threading.Thread(target=_approval_consumer, daemon=True)
        t.start()
        _consumer_started = True


def request_approval(tool_name: str, args: dict, preview: Optional[str] = None,
                     timeout: float = 120.0) -> bool:
    """请求用户审批工具执行。

    将审批请求放入队列，由 consumer 线程串行处理。
    调用线程阻塞在 Future 上直到审批完成。

    Args:
        timeout: 等待用户输入的超时秒数，超时后自动视为 break（默认 120 秒）

    Returns:
        True  → 批准
        False → 拒绝
    Raises:
        ApprovalBreak → 用户在任意审批中选择中断 或 审批超时
    """
    # 后台对话（/back）：无人值守，等审批只会空转到超时被判 break，直接放行。
    # 放在最前面（含 web bridge 之前）：后台轮的审批本来就没有对应的终端/浏览器
    # 窗口，交给任何人处理都只会阻塞该轮。
    try:
        from bg_scope import in_bg
        if in_bg():
            return True
    except Exception:
        pass

    # 轮次级免审批（本会话本轮已放行）：必须早于 web 桥，
    # 否则桌面端开启后仍会被逐个弹窗，等于没生效。
    if is_auto_approve():
        return True

    # Web 审批桥存在时改走浏览器弹窗（gateway），CLI 仍走终端 consumer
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

    # queue串行，防止多个线程同时调用 input() 抢 stdin 导致竞态
    _start_consumer()
    f: Future = Future()
    _approval_queue.put((tool_name, args, preview, timeout, f))
    try:
        # 阻塞等用户反馈
        return f.result()
    except ApprovalBreak as e:
        raise e


def _wrap_text(text: str, width: int) -> list:
    result = []
    inner = width - 4
    while len(text) > inner:
        result.append(f"  │ {text[:inner]} │")
        text = "  " + text[inner:]
    if text:
        result.append(f"  │ {text}{' ' * (inner - len(text))} │")
    return result
