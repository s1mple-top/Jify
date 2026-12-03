# -*- coding: utf-8 -*-
"""配色与 Rich 主题定义。

独立成模块的原因：审批流程（tools/approval）需要配色来渲染面板，但不应因此
反向依赖展示层 output_engine（那会把整个渲染栈拉进 gateway 等无终端场景）。
本模块只依赖 rich / pygments，是两边共同的底层。
"""

from rich.console import Console as RichConsole
from rich.markdown import Markdown
from rich.theme import Theme
from pygments.styles.monokai import MonokaiStyle
from pygments.styles.dracula import DraculaStyle


class JifyTheme:
    ACCENT = "#d4a373"
    SUBTLE = "#585b70"
    GREEN = "#a6e3a1"
    YELLOW = "#f9e2af"
    RED = "#f38ba8"

    class CodeMonokai(MonokaiStyle):
        background_color = None

    class CodeDracula(DraculaStyle):
        background_color = None

    code = CodeMonokai

    MARKDOWN = Theme({
        "markdown.h1": "bold italic",
        "markdown.h2": "bold italic",
        "markdown.h3": "bold italic",
        "markdown.block_quote": "italic default",
        "markdown.code": "bold default",
        "markdown.strong": "bold default",
        "markdown.emphasis": "italic default",
        "markdown.item.bullet": "default",
        "markdown.item.number": "default",
        "markdown.list": "default",
        "markdown.paragraph": "default",
        "markdown.text": "default",
        "markdown.table": "default",
        "markdown.table.header": "bold default",
        "markdown.table.border": "default",
    })

    @classmethod
    def create_console(cls) -> RichConsole:
        return RichConsole(theme=cls.MARKDOWN)

    @classmethod
    def markdown(cls, text: str, code_theme=None) -> Markdown:
        return Markdown(text, code_theme=code_theme or cls.code)