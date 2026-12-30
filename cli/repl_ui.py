"""常驻底部 chrome 的 REPL UI（prompt_toolkit Application）。

线程模型：
    主线程跑 Application.run()，独占终端（raw mode + 重绘）；
    worker 线程跑原 REPL 主循环（斜杠命令 / chat / 工具），通过
    read_line() 阻塞等用户提交；console.print 经 patch_stdout 的
    StdoutProxy 输出到 chrome 上方的 scrollback（可回滚可复制）。
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from typing import Any, Callable, List, Optional

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.filters import Condition, has_focus
from prompt_toolkit.formatted_text import ANSI, FormattedText
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Float, FloatContainer, Layout
from prompt_toolkit.layout.containers import ConditionalContainer, HSplit, VSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.styles import Style
from rich.console import Console as RichConsole

from theme import JifyTheme

# UI 已停止（run() 返回 / stdin EOF / 异常）时 read_line 的返回值。
# worker 据此按 EOF 处理，否则它会一直阻塞在输入信箱上，而主线程在
# worker.join() 上等它，形成永久死锁（进程留在后台不退）。
UI_CLOSED = object()


_REPL_STYLE = Style.from_dict({
    "": "#ffffff",
    "prompt": f"bold {JifyTheme.ACCENT}",
    "pending": "bg:#45475a #ffffff",
    "pending.prompt": f"bg:#45475a bold {JifyTheme.ACCENT}",
    "rule": JifyTheme.SUBTLE,
    "hint": JifyTheme.SUBTLE,
    "picker": JifyTheme.SUBTLE,
    "picker.sel": f"bold {JifyTheme.ACCENT}",
    "detail.esc": f"bold {JifyTheme.ACCENT}",
    "submit-button": f"bold #1e1e2e bg:{JifyTheme.ACCENT}",
    "completion-menu.completion": "bg:#1e1e2e #ffffff",
    "completion-menu.completion.current": "bg:#45475a #ffffff",
    "completion-menu.meta.completion": "bg:#1e1e2e #585b70",
    "completion-menu.meta.completion.current": "bg:#45475a #ffffff",
})


class ReplUI:
    """常驻底部 chrome + 向 worker 线程投递输入。"""

    # 选择器按键提示（无标题时显示在底部提示行，有标题时并入标题行）
    _PICK_KEY_HINT = "↑/↓ 选择 · Enter 确认 · Esc 取消"
    # 斜杠命令补全的按键提示
    _SLASH_KEY_HINT = "↑/↓ 选择 · Tab 补全 · Esc 关闭"
    # 唤醒检查节拍（秒）
    _WAKE_INTERVAL = 0.2
    # 首帧保护 / 打字宽限期
    _WAKE_START_DELAY = 0.8
    _WAKE_GRACE = 3.0

    def __init__(self, completer=None, wake_provider: Optional[Callable[[], Any]] = None,
                 echo_fn: Optional[Callable[[str, str], None]] = None,
                 hint_provider: Optional[Callable[[], Optional[str]]] = None,
                 on_interrupt: Optional[Callable[[], None]] = None,
                 command_names=None,
                 inline_command_fn: Optional[Callable[[str], None]] = None,
                 inline_command_names=None) -> None:
        self._wake_provider = wake_provider
        self._echo_fn = echo_fn
        self._hint_provider = hint_provider
        self._on_interrupt = on_interrupt
        # 可执行斜杠命令名（不含前导 /），用于判断何时显示回车按钮
        self._command_names = set(command_names or ())
        # 命令名 → 说明，用于输入 "/" 时的补全列表
        self._command_desc: dict = dict(command_names or {}) if hasattr(command_names, "items") else {}
        # 运行中（无等待者）也能立即执行的命令：不进暂存区排队，直接起线程跑
        self._inline_command_fn = inline_command_fn
        self._inline_command_names = set(inline_command_names or ())

        # worker <-> UI 的输入信箱
        self._cond = threading.Condition()
        self._inbox: List[Any] = []
        self._pending_input: List[str] = []  # 无等待者时用户提交的输入，只交给下一次普通提示
        self._waiting = False      # worker 正阻塞在 read_line 等提交
        self._modal = False        # 审批这类一次性问答：不接受后台唤醒

        # 选择器（/model 等）：输入框下方弹出列表，↑↓ 选、Enter 确认、Esc 取消
        self._pick_cond = threading.Condition()
        self._picker_active = False
        self._picker_options: List[str] = []
        self._picker_current: Optional[int] = None
        self._picker_index = 0
        self._picker_done = False
        self._picker_result: Optional[int] = None
        self._picker_label: Optional[str] = None  # 首行标题（如审批的 Approve:）
        # 选择器同一时刻只服务一个调用方：后到的 pick 等前一个收尾再接管
        self._pick_gate = threading.Lock()

        self._cmd_index = 0
        self._cmd_dismissed = False

        # 底部输入框
        self._prompt_text = "> "
        self._paste_buffers: list = []  # 大段粘贴遮蔽：(占位符, 原文)
        self._buffer = Buffer(
            history=InMemoryHistory(),
            completer=completer,
            complete_while_typing=False,
            multiline=False,
            read_only=Condition(lambda: self._picker_active),
        )
        # 文本一变就重排斜杠补全：选中项回到第一条、Esc 关闭的态解除
        self._buffer.on_text_changed += self._on_buffer_text_changed

        # 状态行（由 OutputEngine 动画线程推入，None = 不占行）
        self._status_lock = threading.Lock()
        self._status: Any = None

        # 唤醒节流
        self._prompt_started = 0.0
        self._had_text = False
        self._wake_after = 0.0
        self._last_wake_check = 0.0

        # /team 详情视图：选中的 worker 名（None = 主视图）。Esc 退出。
        self._detail_worker: Optional[str] = None
        # worker 进度快照的取数回调（cli/app 注入，读 OutputEngine）
        self.detail_provider: Optional[Callable[[str], Optional[dict]]] = None

        self._stopped = threading.Event()
        self._closed = False  # UI 已停止：read_line 直接返回 UI_CLOSED
        # worker 首次进入 read_line（banner 已打完）时置位，用于延后启动 UI
        self._first_prompt = threading.Event()

        self._app = Application(
            layout=self._build_layout(),
            key_bindings=self._build_keybindings(),
            style=_REPL_STYLE,
            full_screen=False,
            mouse_support=False,
            min_redraw_interval=1 / 30,
        )
        # 单独按 Esc 时：输入层先等 ttimeoutlen(0.5s) 确认不是转义序列前缀，
        # 按键层再等 timeoutlen(1s) 确认后续无组合键；默认加起来 1.5s，取消
        # 选择器会明显迟滞，这里压低两段等待
        self._app.ttimeoutlen = 0.05
        self._app.timeoutlen = 0.2
        self._clamp_min_available_height()
        self._last_hint: Optional[str] = None

    def _clamp_min_available_height(self) -> None:
        """CPR 回包给出的 min_available_height 夹到布局自身期望高度以内。

        renderer 取高 = max(min_available_height, last_height, preferred)，
        CPR 回报的是「光标下方剩余行数」，常常大于 chrome 需要的高度；
        不夹住的话布局会被撑高，HSplit 把多出的行摊给可伸缩子项，
        表现为分隔线之间夹空行。
        """
        renderer = self._app.renderer
        orig = renderer.report_absolute_cursor_row

        def _report(row: int) -> None:
            orig(row)
            try:
                size = self._app.output.get_size()
                pref = self._app.layout.container.preferred_height(
                    size.columns, size.rows).preferred
            except Exception:
                return
            if pref > 0:
                renderer._min_available_height = min(renderer._min_available_height, pref)

        renderer.report_absolute_cursor_row = _report

    # 布局
    def _build_layout(self) -> Layout:
        detail_active = Condition(lambda: self._detail_worker is not None)
        status_window = ConditionalContainer(
            content=Window(
                FormattedTextControl(self._render_status),
                dont_extend_height=True,
            ),
            filter=Condition(lambda: self._status is not None and self._detail_worker is None),
        )
        # 不设 Window 级 style：Window 的 style 会给整个窗口矩形（含行尾空白）
        # 铺底色；底色改由 _render_pending 的每个文本片段自带，只覆盖文字部分。
        pending_window = ConditionalContainer(
            content=Window(
                FormattedTextControl(self._render_pending),
                wrap_lines=True,
                dont_extend_height=True,
            ),
            filter=Condition(self._has_pending_input),
        )
        # /team 详情：铺满输入框上方的全部行，末尾一行橙色 esc返回
        detail_window = ConditionalContainer(
            content=Window(
                FormattedTextControl(self._render_detail),
                wrap_lines=False,      # 折行由 _render_detail 按显示宽度自行处理
                height=self._detail_height,
            ),
            filter=detail_active,
        )
        detail_esc = ConditionalContainer(
            content=Window(
                FormattedTextControl(self._render_detail_esc),
                height=1, dont_extend_height=True,
            ),
            filter=detail_active,
        )
        top_rule = Window(
            FormattedTextControl(self._render_rule), height=1, dont_extend_height=True,
        )
        buffer_control = BufferControl(buffer=self._buffer)
        input_window = Window(
            buffer_control,
            wrap_lines=True,
            get_line_prefix=self._line_prefix,
        )
        # 斜杠命令输入时，输入行右端显示一个回车按钮提示
        submit_button = ConditionalContainer(
            content=Window(
                FormattedTextControl(self._render_submit_button),
                dont_extend_width=True,
                height=1,
            ),
            filter=Condition(self._shows_submit_button),
        )
        input_row = VSplit([input_window, submit_button])
        bottom_rule = Window(
            FormattedTextControl(self._render_rule), height=1, dont_extend_height=True,
        )
        picker_window = ConditionalContainer(
            content=Window(
                FormattedTextControl(self._render_picker),
                dont_extend_height=True,
            ),
            filter=Condition(lambda: self._picker_active),
        )
        hint_window = Window(
            FormattedTextControl(self._render_hint), height=1, dont_extend_height=True,
        )
        # 斜杠命令补全：输入框下方列出候选（命令名 + 说明），高度随候选数变化
        slash_window = ConditionalContainer(
            content=Window(
                FormattedTextControl(self._render_slash_menu),
                dont_extend_height=True,
            ),
            filter=Condition(self._slash_menu_open),
        )

        root = FloatContainer(
            content=HSplit([
                status_window,
                pending_window,
                detail_window,
                detail_esc,
                top_rule,
                input_row,
                bottom_rule,
                slash_window,
                picker_window,
                hint_window,
            ]),
            floats=[
                Float(
                    xcursor=True,
                    ycursor=True,
                    transparent=True,
                    content=CompletionsMenu(
                        max_height=12, scroll_offset=1,
                        extra_filter=has_focus(self._buffer),
                    ),
                ),
            ],
        )
        return Layout(root, focused_element=buffer_control)

    def _line_prefix(self, line_number: int, wrap_count: int):
        # 前缀只加在首行第一个折行段上：prompt_toolkit 的 line_number 只区分
        # 逻辑行（单行输入恒为 0），折回来的行同样传 (0, wrap_count>0)，
        # 只判 line_number 会让折行也带前缀。续行用等宽空格缩进对齐正文。
        if line_number == 0 and wrap_count == 0:
            return FormattedText([("class:prompt", self._prompt_text)])
        return " " * len(self._prompt_text)

    # 渲染回调（UI 线程）
    def _render_rule(self):
        width = max(10, get_app().output.get_size().columns)
        return FormattedText([("class:rule", "─" * width)])

    def _hint_text(self) -> str:
        text = None
        if self._hint_provider is not None:
            try:
                text = self._hint_provider()
            except Exception:
                text = None
        return text or ""

    def _render_hint(self):
        # 带标题的选择器（审批）把按键提示写在标题行里，底部恢复常规提示
        if self._picker_active and not self._picker_label:
            return FormattedText([("class:hint", "  " + self._PICK_KEY_HINT)])
        if self._slash_menu_open():
            return FormattedText([("class:hint", "  " + self._SLASH_KEY_HINT)])
        return FormattedText([("class:hint", "  " + self._hint_text())])

    def _matches_exact_command(self, text: str) -> bool:
        """输入是否已精确对到一条命令名（可带参数）。"""
        text = text.strip()
        if not text.startswith("/"):
            return False
        rest = text[1:]
        if not rest:
            return False
        return rest.split(None, 1)[0] in self._command_names

    def _shows_submit_button(self) -> bool:
        """输入已精确匹配到一条可执行斜杠命令（可带参数）时才显示回车按钮。

        只输入 "/" 或 "/User/Downloads" 这类路径（不是命令）不显示。
        """
        if not self._command_names:
            return False
        return self._matches_exact_command(self._buffer.text)

    def _render_submit_button(self):
        return FormattedText([("class:submit-button", " ↵ Enter ")])

    def _picker_window(self, total: int, index: int, label: bool) -> tuple:
        """选择器可见区间 [start, end)：选项超出屏幕高度时只渲染一屏并跟随选中项滚动。"""
        try:
            rows = get_app().output.get_size().rows
        except Exception:
            rows = 24
        # 扣除分隔线 / 输入框 / 底部提示行 / 标题行 / 状态区
        avail = max(1, rows - 6 - (1 if label else 0))
        if total <= avail:
            return 0, total
        start = index - avail // 2
        start = max(0, min(start, total - avail))
        return start, start + avail

    # 斜杠命令补全（输入 "/" 时列在输入框下方）

    def _slash_matches(self) -> List[str]:
        """当前输入为斜杠命令名（未带参数）时命中的命令名，按字典序。"""
        if not self._command_names or self._cmd_dismissed:
            return []
        text = self._buffer.text
        if not text.startswith("/") or " " in text:
            return []
        prefix = text[1:]
        return sorted(n for n in self._command_names if n.startswith(prefix))

    def _slash_menu_open(self) -> bool:
        return not self._picker_active and bool(self._slash_matches())

    def _on_buffer_text_changed(self, _buf) -> None:
        """文本一变：选中项回到第一条，Esc 关闭的状态一并解除。"""
        self._cmd_index = 0
        self._cmd_dismissed = False

    def _move_slash(self, delta: int) -> None:
        matches = self._slash_matches()
        if not matches:
            return
        self._cmd_index = (self._cmd_index + delta) % len(matches)
        self._invalidate()

    def _accept_slash(self) -> None:
        """把当前选中的候选写进输入框（补全，不提交）。"""
        matches = self._slash_matches()
        if not matches:
            return
        index = min(self._cmd_index, len(matches) - 1)
        self._buffer.text = f"/{matches[index]} "
        # 文本 setter 会把光标归零，补到末尾才能接着输参数
        self._buffer.cursor_position = len(self._buffer.text)

    @staticmethod
    def _clip_width(text: str, width: int) -> str:
        """按显示宽度截断（中文占 2 列），超出时尾部补省略号。"""
        from rich.cells import cell_len
        if width <= 1 or cell_len(text) <= width:
            return text
        out: List[str] = []
        used = 0
        for ch in text:
            w = cell_len(ch)
            if used + w > width - 1:
                break
            out.append(ch)
            used += w
        return "".join(out) + "…"

    def _render_slash_menu(self):
        matches = self._slash_matches()
        if not matches:
            return FormattedText([])
        from rich.cells import cell_len
        try:
            cols = get_app().output.get_size().columns
        except Exception:
            cols = 80
        index = min(self._cmd_index, len(matches) - 1)
        start, end = self._picker_window(len(matches), index, False)
        name_w = max(cell_len(n) for n in matches)
        # 说明列可用宽度：扣掉缩进 + 选中标记 + "/name" + 列间距
        desc_w = cols - (7 + name_w)
        frags = []
        for i in range(start, end):
            if i > start:
                frags.append(("", "\n"))
            name = matches[i]
            desc = str(self._command_desc.get(name, "")).partition("—")[0].strip()
            if desc_w > 4:
                desc = self._clip_width(desc, desc_w)
            selected = i == index
            line = f"  {'❯' if selected else ' '} /{name}"
            line += " " * (name_w - cell_len(name) + 2) + desc
            frags.append(("class:picker.sel" if selected else "class:picker", line))
        return FormattedText(frags)

    def _render_picker(self):
        with self._pick_cond:
            if not self._picker_active:
                return FormattedText([])
            options = list(self._picker_options)
            index = self._picker_index
            current = self._picker_current
            label = self._picker_label
        frags = []
        if label:
            title = label.rstrip(":").rstrip()
            frags.append(("class:prompt", f"{title}({self._PICK_KEY_HINT}) :\n"))
        start, end = self._picker_window(len(options), index, bool(label))
        for i in range(start, end):
            opt = options[i]
            if i > start:
                frags.append(("", "\n"))
            selected = i == index
            text = ("  ❯ " if selected else "    ") + opt
            if current is not None and i == current:
                text += "  ← 当前"
            frags.append(("class:picker.sel" if selected else "class:picker", text))
        return FormattedText(frags)

    # /team 详情视图
    @property
    def detail_worker(self) -> Optional[str]:
        return self._detail_worker

    def show_worker_detail(self, worker_id: str) -> None:
        """进入某个 team worker 的详情视图（仅 worker 线程调用；Esc 返回）。"""
        self._detail_worker = worker_id
        self._invalidate()

    def close_worker_detail(self) -> None:
        self._detail_worker = None
        self._invalidate()

    def _detail_height(self):
        from prompt_toolkit.layout.dimension import Dimension
        try:
            rows = get_app().output.get_size().rows
        except Exception:
            rows = 24
        # 扣除 esc 行 + 输入框上行 + 输入行 + 输入框下行 + hint 行
        extra = 0
        if self._picker_active:
            # 选择器展开时让出它的行数（标题行 + 每个选项一行）
            extra = len(self._picker_options) + (1 if self._picker_label else 0)
        h = max(3, rows - 5 - extra)
        return Dimension(min=1, max=h, preferred=h)

    @staticmethod
    def _wrap_to_width(text: str, width: int) -> List[str]:
        """按显示宽度（中文占 2 列）折行，保留原有换行。"""
        from rich.cells import cell_len
        out: List[str] = []
        for raw in (text or "").split("\n"):
            raw = raw.replace("\t", "    ")
            if not raw:
                out.append("")
                continue
            cur: List[str] = []
            used = 0
            for ch in raw:
                cw = cell_len(ch)
                if used + cw > width and cur:
                    out.append("".join(cur))
                    cur, used = [], 0
                cur.append(ch)
                used += cw
            out.append("".join(cur))
        return out

    # Markdown 渲染结果缓存：text → (width, rows)。详情每 0.2s 重绘一次，
    # 正文不变时直接复用，避免重复解析同一段 markdown。
    _md_cache: dict = {}
    _MD_CACHE_MAX = 8
    # 只渲染正文的尾部：详情只显示最后几屏，全文重渲染在大文本下要上百毫秒，
    # 会卡住 UI 线程（每 0.2s 一次）。1500 字符约够 30 行中文正文。
    _MD_TAIL_CHARS = 1500

    @staticmethod
    def _md_tail(text: str) -> str:
        """截取正文尾部用于渲染；切在半截代码块里时把围栏补齐，避免后续错当代码。"""
        if len(text) <= ReplUI._MD_TAIL_CHARS:
            return text
        seg = text[-ReplUI._MD_TAIL_CHARS:]
        nl = seg.find("\n")
        if nl >= 0:
            seg = seg[nl + 1:]
        fences = sum(1 for ln in seg.split("\n") if ln.lstrip().startswith("```"))
        if fences % 2 == 1:
            seg = "```\n" + seg
        return seg

    @classmethod
    def _md_rows(cls, text: str, width: int) -> List[List[tuple]]:
        """把正文按 Markdown 渲染成一行行 (style, text) 片段。

        rich 渲染成 ANSI 再由 prompt_toolkit ANSI 解析回片段，
        颜色/加粗/代码高亮等样式与主 Agent 输出一致。
        """
        tail = cls._md_tail(text)
        key = (width, tail)
        cached = cls._md_cache.get(key)
        if cached is not None:
            return cached
        rows: List[List[tuple]]
        try:
            from rich.console import Console as _RC
            from rich.markdown import Markdown
            from prompt_toolkit.formatted_text import ANSI, to_formatted_text

            buf = io.StringIO()
            console = _RC(file=buf, force_terminal=True, width=width,
                          legacy_windows=False, color_system="truecolor",
                          highlight=False)
            console.print(Markdown(tail, code_theme=JifyTheme.code), end="")
            frags = to_formatted_text(ANSI(buf.getvalue()))
            rows = [[]]
            for style, seg in frags:
                for i, part in enumerate(seg.split("\n")):
                    if i:
                        rows.append([])
                    if part:
                        rows[-1].append((style, part))
            # ANSI 解析结果是逐字符片段：按同行同样式合并，并裁掉行尾空白
            for row in rows:
                merged: List[tuple] = []
                for style, part in row:
                    if merged and merged[-1][0] == style:
                        merged[-1] = (style, merged[-1][1] + part)
                    else:
                        merged.append((style, part))
                while merged and not merged[-1][1].strip():
                    merged.pop()
                if merged:
                    style, part = merged[-1]
                    stripped = part.rstrip()
                    if stripped != part:
                        merged[-1] = (style, stripped)
                row[:] = merged
        except Exception:
            rows = [[("", ln)] for ln in tail.split("\n")]
        if len(cls._md_cache) >= cls._MD_CACHE_MAX:
            cls._md_cache.pop(next(iter(cls._md_cache)))
        cls._md_cache[key] = rows
        return rows

    @staticmethod
    def _tool_lines(text: str):
        """把 tool 行条目（JSON: {"name", "args"}）转成主 Agent 的 (调用行, 详情行)。

        采集侧存的是完整参数，这里调 OutputEngine.format_tool_call 做
        工具特化与长度截断；解析失败时退回原样显示。
        """
        from output_engine import OutputEngine

        try:
            entry = json.loads(text)
            name = entry.get("name", "")
            args_str = entry.get("args", "")
            if isinstance(entry, dict) and name:
                return OutputEngine.format_tool_call(name, args_str, full=False)
        except Exception:
            pass
        return text, None

    def _render_detail(self):
        """worker 详情：状态头 + thinking / 工具调用 / 正文，取尾部铺满视口。"""
        wid = self._detail_worker
        if wid is None:
            return FormattedText([])
        info = None
        if self.detail_provider is not None:
            try:
                info = self.detail_provider(wid)
            except Exception:
                info = None
        try:
            size = get_app().output.get_size()
            cols, rows = max(20, size.columns), size.rows
        except Exception:
            cols, rows = 80, 24
        max_lines = max(3, rows - 5)
        subtle = JifyTheme.SUBTLE
        accent = JifyTheme.ACCENT

        lines: List[List[tuple]] = []

        def add_wrapped(style: str, text: str, prefix: str = "", cont: str = "") -> None:
            body_width = max(10, cols - len(prefix))
            for i, ln in enumerate(self._wrap_to_width(text, body_width)):
                lead = prefix if i == 0 else cont
                lines.append([(style, lead + ln)])

        if info is None:
            lines.append([(f"bold {accent}", f"● {wid}"), (subtle, " · idle · 暂无活动")])
        else:
            status = info.get("status", "running")
            sym = {"pending": "○", "running": "●", "completed": "✓", "failed": "✗"}.get(status, "●")
            _start = info.get("_start")
            elapsed = (time.time() - _start) if _start is not None else info.get("elapsed", 0) or 0
            head = f" · {status} · {int(elapsed)}s · {info.get('tool_uses', 0)} tools"
            sent = (info.get("sent_est", 0) or 0) // 2
            recv = (info.get("recv_est", 0) or 0) // 2
            if sent or recv:
                head += f" · ↑{sent} ↓{recv} tokens"
            lines.append([(f"bold {accent}", f"{sym} {wid}"), (subtle, head)])

            for kind, text in info.get("lines") or []:
                if kind == "think":
                    # 与主 Agent 一致：每个 thinking 段各带一次头部，正文是
                    # 无缩进的 SUBTLE 纯文本
                    lines.append([(subtle, "✻ Thinking…")])
                    add_wrapped(subtle, text)
                elif kind == "tool":
                    # 与主 Agent 一致：复用 format_tool_call 的排版
                    # （• name 一行 + ⎿ 详情行，含工具特化与长度截断）
                    name_line, detail_line = self._tool_lines(text)
                    add_wrapped("bold #ffffff", name_line)
                    if detail_line:
                        add_wrapped("white", detail_line)
                else:
                    # 正文走 Markdown 渲染（与主 Agent 一致），样式由 rich 给出
                    lines.extend(self._md_rows(text, cols))

        if len(lines) > max_lines:
            lines = lines[-max_lines:]
        elif len(lines) < max_lines:
            # 内容不足一屏时贴底：新内容在下方，与主 Agent 的输出流向一致
            lines = [[] for _ in range(max_lines - len(lines))] + lines
        frags: List[tuple] = []
        for i, row in enumerate(lines):
            if i:
                frags.append(("", "\n"))
            frags.extend(row)
        return FormattedText(frags)

    def _render_detail_esc(self):
        return FormattedText([("class:detail.esc", "  esc返回")])

    def _refresh_hint(self) -> None:
        """提示行内容变化时才触发重绘（后台任务起止由它显形）。"""
        text = self._hint_text()
        if text != self._last_hint:
            self._last_hint = text
            self._invalidate()

    async def _ticker(self) -> None:
        """UI 线程定时任务：唤醒检查 + 提示行刷新（替代旧的 refresh_interval）。"""
        while True:
            await asyncio.sleep(self._WAKE_INTERVAL)
            try:
                self._maybe_wake()
            except Exception:
                pass
            try:
                self._refresh_hint()
            except Exception:
                pass
            try:
                self._shrink_layout_if_needed()
            except Exception:
                pass
            if self._detail_worker is not None:
                # 详情逐 0.2s 重绘：worker 进度快照由 OutputEngine 实时更新
                self._invalidate()

    def _shrink_layout_if_needed(self) -> None:
        """输入/状态行/选择器回落后收缩 chrome 高度。

        prompt_toolkit 渲染时长按 max(min_available_height, last_height, preferred)
        取，last_height 只增不减：删掉折行内容/关掉选择器后仍留着空行不回落。
        发现 preferred 小于上次渲染高度时 erase 一次重锚，下一帧从原布局顶部
        （紧贴上方输出）按新高度重画。
        """
        app = self._app
        if not app.is_running:
            return
        renderer = app.renderer
        last = renderer._last_screen
        if last is None:
            return
        size = app.output.get_size()
        try:
            need = app.layout.container.preferred_height(size.columns, size.rows).preferred
        except Exception:
            return
        if need < last.height:
            # 擦除 + 重画这一段把多次 flush 合并成一次写出，并包上同步输出
            # 序列（DEC 2026）：flash 来自「擦除后立刻 flush」那帧被终端画出。
            # 支持的终端（iTerm2 3.4+、kitty、WezTerm、Alacritty、foot、
            # Windows Terminal 1.16+、Ghostty、新版 tmux 等）靠同步序列缓存
            # 中间态；不支持的终端（如 macOS 自带 Terminal.app）靠合并写出
            # 一次画完，同样不再闪。不支持的终端把序列当普通控制符忽略，无副作用。
            out = app.output
            real_flush = out.flush
            out.flush = lambda: None
            try:
                out.write_raw("\x1b[?2026h")
                renderer.erase(leave_alternate_screen=False)
                # 用同步 _redraw 而不是 invalidate（异步）：擦除与重画必须在
                # 同一个同步块里，终端才只提交最终画面。
                app._redraw()
            finally:
                out.write_raw("\x1b[?2026l")
                out.flush = real_flush
                real_flush()

    def _render_status(self):
        with self._status_lock:
            renderable = self._status
        if renderable is None:
            return FormattedText([])
        cols = max(20, get_app().output.get_size().columns)
        buf = io.StringIO()
        # color_system 保持 auto：与主 console 共用同一色深。写死 truecolor 会让
        # 共享的 Style 缓存固化 24 位 ANSI 码（style._ansi），256 色终端下其他
        # console 复用同一 Style 时会把 38;2;… 吐给不识真彩的终端（被误读成红字）。
        console = RichConsole(
            file=buf, force_terminal=True,
            width=cols, legacy_windows=False, highlight=False,
        )
        try:
            console.print(renderable, end="")
        except Exception:
            return FormattedText([])
        text = buf.getvalue().rstrip("\n")
        if not text:
            return FormattedText([])
        # 上下各留一行空白：隔开上方回显的输入行与下方输入框上分隔线
        return ANSI("\n" + text + "\n")

    def _has_pending_input(self) -> bool:
        with self._cond:
            return bool(self._pending_input)

    def _render_pending(self):
        """运行中提交、尚未被下一轮取走的输入：灰底块贴在状态区与输入框之间。"""
        with self._cond:
            msgs = list(self._pending_input)
        frags = []
        for i, msg in enumerate(msgs):
            if i:
                frags.append(("", "\n"))
            frags.append(("class:pending.prompt", "  " + self._prompt_text))
            frags.append(("class:pending", msg.strip()))
        return FormattedText(frags)

    # 状态行推送（worker / 动画线程）
    def set_status(self, renderable: Any) -> None:
        with self._status_lock:
            if self._status is renderable:
                return
            self._status = renderable
        self._invalidate()

    @property
    def prompt_ready(self) -> bool:
        return self._first_prompt.is_set()

    # 选择器（输入框下方列表：↑↓ 选、Enter 确认、Esc 取消）
    def pick(self, options: List[str], current: Optional[int] = None,
             timeout: Optional[float] = None,
             label: Optional[str] = None) -> Optional[int]:
        """弹出选项列表并阻塞等用户选择（仅 worker 线程调用）。

        返回选中下标；Esc / Ctrl+C 取消、Application 退出或超时返回 None。
        超时与取消同返回 None：需要区分的调用方（审批）用外部 deadline 判定。
        label 渲染为列表首行标题（如审批的 "Approve:"），仅本调用方可见。

        选择器同一时刻只服务一个调用方：已有选择器在跑时，后到的调用等它收尾
        再接管（受自己的 timeout 约束）。否则后一个会覆盖前一个的选项与结果，
        两个调用方等的是同一个 _picker_done，一次确认会被同时消费。
        """
        if not options:
            return None
        deadline = None if timeout is None else time.monotonic() + timeout
        if deadline is None:
            acquired = self._pick_gate.acquire()
        else:
            remain = deadline - time.monotonic()
            acquired = remain > 0 and self._pick_gate.acquire(timeout=remain)
        if not acquired:
            return None
        try:
            if self._stopped.is_set():
                return None
            with self._pick_cond:
                self._picker_options = list(options)
                self._picker_current = current
                self._picker_index = (current if current is not None and 0 <= current < len(options) else 0)
                self._picker_result = None
                self._picker_done = False
                self._picker_label = label
                self._picker_active = True
            self._invalidate()
            with self._pick_cond:
                while not self._picker_done and not self._stopped.is_set():
                    if deadline is not None:
                        remain = deadline - time.monotonic()
                        if remain <= 0:
                            break
                        self._pick_cond.wait(remain)
                    else:
                        self._pick_cond.wait(0.2)
                result = self._picker_result
                self._picker_active = False
                self._picker_options = []
                self._picker_current = None
                self._picker_label = None
            self._invalidate()
            return result
        finally:
            self._pick_gate.release()

    def _move_picker(self, delta: int) -> None:
        with self._pick_cond:
            if not self._picker_active or not self._picker_options:
                return
            self._picker_index = (self._picker_index + delta) % len(self._picker_options)
        self._invalidate()

    def _finish_picker(self, result: Optional[int]) -> None:
        with self._pick_cond:
            if not self._picker_active or self._picker_done:
                return
            self._picker_result = result
            self._picker_done = True
            # 这里（UI 线程）就关掉激活态并立即收缩：否则下一帧会用旧的
            # last_height 先渲染一帧撑高的布局，留给下一次 ticker 收缩，
            # 那帧的空行会残在屏上
            self._picker_active = False
            self._pick_cond.notify_all()
        self._shrink_layout_if_needed()

    # 输入通道（worker 线程阻塞等待）
    def _normalize_prompt(self, prompt: str) -> str:
        s = (prompt or "").rstrip()
        if s in ("", ">", "❯"):
            return "> "
        return prompt

    def read_line(self, prompt: str = "> ",
                  timeout: Optional[float] = None) -> Optional[Any]:
        """阻塞等 UI 提交一行（或唤醒哨兵）。timeout 秒内没提交返回 None。

        仅由 worker 线程调用。返回的可能是字符串，也可能是调用方投进来的哨兵对象。
        """
        display = self._normalize_prompt(prompt)
        with self._cond:
            if self._closed:
                return UI_CLOSED
            self._prompt_text = display
            self._waiting = True
            self._first_prompt.set()
            self._modal = timeout is not None
            self._prompt_started = time.monotonic()
            self._had_text = False
            deadline = None if timeout is None else time.monotonic() + timeout
            # 置 _waiting 与检查 _pending_input 必须在同一把锁内：
            # 否则中间的 _invalidate() 放锁期间 _submit 会看到 _waiting=True
            # 而把消息投进 _inbox，旧暂存消息的顺序就乱了；反过来若是
            # 先看到 _waiting=False 把消息放进来，这里又查不到，消息滞留。
            # 模态（审批）不读暂存输入：用户此前提交的消息不能当作审批回答
            if not self._modal and self._pending_input:
                early = self._pending_input.pop(0)
                self._waiting = False
                self._modal = False
            else:
                early = None
        if early is not None:
            # 灰底块撤掉的同时把这条消息落进 scrollback（与运行中直接提交的回显一致）
            if isinstance(early, str) and self._echo_fn is not None:
                try:
                    self._echo_fn(display, early)
                except Exception:
                    pass
            self._invalidate()
            return early
        self._invalidate()
        with self._cond:
            try:
                while not self._inbox:
                    if self._closed:
                        return UI_CLOSED
                    remain = None if deadline is None else deadline - time.monotonic()
                    if remain is not None and remain <= 0:
                        # 模态超时：清掉输入的草稿，否则会滞留到下一次普通提示，
                        # 用户一按回车就把半截审批输入当正常提问发出去
                        self._buffer.reset()
                        self._paste_buffers = []
                        self._invalidate()
                        return None
                    self._cond.wait(timeout=remain)
                return self._inbox.pop(0)
            finally:
                self._waiting = False
                self._modal = False

    def _deliver(self, value: Any) -> None:
        with self._cond:
            self._inbox.append(value)
            self._cond.notify_all()

    def _is_inline_command(self, text: str) -> bool:
        """是否为「运行中可立即执行」的斜杠命令（由注入的命令名白名单判定）。"""
        if self._inline_command_fn is None or not self._inline_command_names:
            return False
        s = text.strip()
        if not s.startswith("/") or len(s) < 2:
            return False
        return s[1:].split(None, 1)[0] in self._inline_command_names

    def _run_inline_command(self, text: str) -> None:
        """运行中提交的只读斜杠命令：起独立线程立即执行，不进暂存区排队。

        不能在 UI 线程直接调：命令里的 pick() 要阻塞等 UI 线程继续泵事件，
        在 UI 线程上调会把自己卡死。
        """
        fn = self._inline_command_fn
        if fn is None:
            return
        try:
            threading.Thread(target=fn, args=(text,), daemon=True,
                             name="jify-inline-cmd").start()
        except Exception:
            pass

    # 按键绑定
    def _build_keybindings(self) -> KeyBindings:
        kb = KeyBindings()
        picker_active = Condition(lambda: self._picker_active)

        @kb.add(Keys.Up, filter=picker_active)
        def _picker_up(event) -> None:
            self._move_picker(-1)

        @kb.add(Keys.Down, filter=picker_active)
        def _picker_down(event) -> None:
            self._move_picker(1)

        @kb.add(Keys.Escape, filter=picker_active)
        def _picker_cancel(event) -> None:
            self._finish_picker(None)

        @kb.add(Keys.Escape, filter=Condition(
            lambda: self._detail_worker is not None and not self._picker_active))
        def _detail_back(event) -> None:
            self.close_worker_detail()

        slash_open = Condition(self._slash_menu_open)

        @kb.add(Keys.Down, filter=slash_open)
        def _slash_down(event) -> None:
            self._move_slash(1)

        @kb.add(Keys.Up, filter=slash_open)
        def _slash_up(event) -> None:
            self._move_slash(-1)

        @kb.add(Keys.Tab, filter=slash_open)
        def _slash_complete(event) -> None:
            self._accept_slash()

        @kb.add(Keys.Escape, filter=slash_open)
        def _slash_dismiss(event) -> None:
            self._cmd_dismissed = True
            self._invalidate()

        @kb.add(Keys.Enter)
        def _submit(event) -> None:
            if self._picker_active:
                self._finish_picker(self._picker_index)
                return
            buf = event.app.current_buffer
            text = buf.text
            # 补全列表展开时，Enter 先把选中的命令补进输入框（除非已敲全一个命令名）
            if self._slash_menu_open() and not self._matches_exact_command(text):
                self._accept_slash()
                return
            if self._detail_worker is not None:
                # 提交新输入即离开展示视图，回到主视图
                self._detail_worker = None
            for placeholder, content in self._paste_buffers:
                text = text.replace(placeholder, content, 1)
            self._paste_buffers = []
            buf.append_to_history()
            buf.reset()
            prompt_text = self._prompt_text
            queued = False
            inline = False
            with self._cond:
                if self._waiting:
                    # 判断与投递在同一把锁内完成：否则「读 _waiting」与
                    # 「投递」之间 worker 可能刚进入 read_line，消息会
                    # 落到 _pending_input 且无人再检查，导致这一轮不启动
                    if self._echo_fn is not None and text.strip():
                        try:
                            self._echo_fn(prompt_text, text)
                        except Exception:
                            pass
                    self._inbox.append(text)
                    self._cond.notify_all()
                elif text.strip():
                    # 无等待者（agent 运行中）提交的只读斜杠命令：不排队，
                    # 直接起线程执行（见 _run_inline_command）
                    inline = self._is_inline_command(text)
                    if not inline:
                        # 其余输入：暂存给下一次普通提示，模态（审批）不读这里，
                        # 空输入直接丢弃。这里不回显到 scrollback，改由灰底
                        # 暂存区展示，等下一轮取走时才回显
                        self._pending_input.append(text)
                        queued = True
            if queued:
                self._invalidate()
            if inline:
                self._run_inline_command(text)

        @kb.add(Keys.BracketedPaste)
        def _on_paste(event) -> None:
            paste_data = event.data
            if not paste_data:
                return
            # 终端粘贴可能带 \r\n 或 \r 行尾（部分终端多行粘贴只发 \r）。不归一化
            # 的话 \r 会留在 buffer 里（渲染成 ^M），且 "\n" 判定失效走不到遮蔽分支
            paste_data = paste_data.replace("\r\n", "\n").replace("\r", "\n")
            buf = event.app.current_buffer
            if buf.selection_state:
                buf.cut_selection()
            if len(paste_data) > 100 or "\n" in paste_data:
                idx = len(self._paste_buffers)
                placeholder = f"[Parse text {idx}:{len(paste_data)}]"
                self._paste_buffers.append((placeholder, paste_data))
                buf.insert_text(placeholder)
            else:
                buf.insert_text(paste_data)

        @kb.add("c-c")
        def _ctrl_c(event) -> None:
            if self._picker_active:
                self._finish_picker(None)
                return
            if self._modal:
                # 审批这类一次性问答：Ctrl+C 等价拒绝（与旧实现 KeyboardInterrupt 路径一致）
                self._buffer.reset()
                self._deliver("n")
                return
            if not self._waiting:
                # 一轮正在跑：中断 agent 本身
                if self._on_interrupt is not None:
                    try:
                        self._on_interrupt()
                    except Exception:
                        pass
                return
            if self._buffer.text:
                self._buffer.reset()

        return kb

    # 唤醒（审批 / 后台事件）
    def _maybe_wake(self) -> None:
        now = time.monotonic()
        if now - self._last_wake_check < self._WAKE_INTERVAL:
            return
        self._last_wake_check = now
        if not self._waiting or self._modal or self._picker_active or self._wake_provider is None:
            return
        if now - self._prompt_started < self._WAKE_START_DELAY:
            return
        if self._buffer.text:
            # 用户在打字：不抢占，把唤醒推迟到停笔后的宽限期结束
            self._had_text = True
            self._wake_after = now + self._WAKE_GRACE
            return
        if self._had_text and now < self._wake_after:
            return
        try:
            sentinel = self._wake_provider()
        except Exception:
            return
        if sentinel is not None:
            self._deliver(sentinel)

    # 生命周期
    def _invalidate(self) -> None:
        try:
            self._app.invalidate()
        except Exception:
            pass

    def _exit_app(self) -> None:
        try:
            self._app.exit()
        except Exception:
            pass

    def request_exit(self) -> None:
        """线程安全地请求退出 Application（不等待）。"""
        app = self._app
        loop = getattr(app, "loop", None)
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._exit_app)
                return
            except Exception:
                pass
        try:
            self._exit_app()
        except Exception:
            pass

    def shutdown(self, timeout: float = 5.0) -> None:
        """请求退出并等主线程把终端恢复完（raw mode 复位后才能 os._exit）。"""
        self.request_exit()
        self._stopped.wait(timeout)

    def run(self, pre_run: Optional[Callable[[], None]] = None) -> None:
        """主线程执行：初始化并进入 Application 主循环（阻塞直到 exit）。"""
        def _on_pre_run() -> None:
            if pre_run is not None:
                pre_run()
            self._app.create_background_task(self._ticker())

        try:
            self._app.run(pre_run=_on_pre_run)
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            # UI 停了就唤走还在 read_line 阻塞的 worker（按 EOF 走退出流程），
            # 否则主线程卡在 worker.join() 上永不返回
            with self._cond:
                self._closed = True
                self._cond.notify_all()
            self._stopped.set()
            with self._pick_cond:
                self._picker_done = True
                self._pick_cond.notify_all()
