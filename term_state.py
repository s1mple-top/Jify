# -*- coding: utf-8 -*-
"""终端状态原语 —— 全局 termios 锁与 stdin 规范化。

独立成模块的原因：审批流程（tools/approval）与展示层（output_engine）都需要
串行化 tcgetattr/tcsetattr，并共用同一把锁。若把这些原语留在 output_engine，
审批模块就必须反向 import 展示层，导致 tools 依赖 UI，gateway 场景也白白拉入
整个 Rich 渲染栈。放在底层模块后，两边都只依赖这里。
"""

import sys
import termios
import threading

# 全局终端模式锁：保护所有 tcgetattr/tcsetattr 操作。
# 审批流程(approval)与 prompt_toolkit、动画线程都可能切换终端模式，
# 统一用这把锁串行化，防止并发切换导致 termios 状态错乱（输入失效）。
termios_lock = threading.Lock()


def restore_terminal_sane() -> None:
    """把 stdin 恢复到规范的 canonical + echo 状态，作为 prompt_toolkit 进入前的兜底。

    exec 子进程或审批流程若遗留 raw / -echo 等异常终端状态，会导致下一次
    read_input() 无法回显或无法输入；此函数在每次进入输入前强制纠正。
    非 tty 环境（如管道、重定向）直接跳过，避免无谓报错。
    """
    try:
        fd = sys.stdin.fileno()
        if not sys.stdin.isatty():
            return
        with termios_lock:
            attr = termios.tcgetattr(fd)
            attr[0] |= termios.ICRNL                    # iflag: CR -> NL
            attr[3] |= termios.ECHO | termios.ICANON    # lflag: 规范模式 + 回显
            termios.tcsetattr(fd, termios.TCSADRAIN, attr)
    except (termios.error, OSError, ValueError):
        pass