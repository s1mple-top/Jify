"""Jify CLI package."""
from .console import CLIConsole
from .app import (
    JifyCLI,
    # SlashCompleter,  # 2026-12-19 注释掉：Tab 补全下线
    SLASH_COMMANDS,
    # divider,
    meta,
    read_input,
    main_loop,
    single_turn,
    main,
)

__all__ = [
    "CLIConsole",
    "JifyCLI",
    # "SlashCompleter",  # 2026-12-19 注释掉：Tab 补全下线
    "SLASH_COMMANDS",
    # "divider",
    "meta",
    "read_input",
    "main_loop",
    "single_turn",
    "main",
]
