# -*- coding: utf-8 -*-
"""
命令白名单机制 — 取代旧的黑名单模式

命令分三类：
  - 只读/无害命令 → 直接放行
  - 危险命令       → 需用户审批
  - 不在白名单     → 需用户审批
"""

import os
import re
import shlex

# 白名单命令集

ALLOWED_READONLY_COMMANDS = {
    # 文件浏览与信息
    'ls', 'find', 'tree', 'file', 'stat', 'du', 'df',
    # 文本查看与搜索
    'cat', 'head', 'tail', 'less', 'more', 'grep', 'rg',
    # 文本统计与比较
    'wc', 'sort', 'uniq', 'diff', 'cmp', 'comm',
    # 路径与标识
    'pwd', 'dirname', 'basename', 'realpath', 'readlink', 'which', 'type',
    # 环境与进程信息
    'env', 'printenv', 'date', 'whoami', 'hostname', 'uname', 'id',
    # 基础输出
    'echo', 'printf', 'true', 'false', 'test', '[', 'sleep',
    # 网络诊断（只读）
    'curl', 'wget',
    # Python
    'python', 'python3', '.venv/bin/python',
}

ALLOWED_DANGEROUS_COMMANDS = {
    'mkdir', 'touch', 'cp', 'mv', 'rm', 'rmdir',
    'chmod', 'chown', 'ln', 'tar', 'gzip', 'gunzip', 'zip', 'unzip',
    'dd', 'sed', 'awk', 'tee', 'tr', 'cut',
    'pip', 'pip3', 'npm', 'yarn',
    'git',
}

GIT_SAFE_SUBCOMMANDS = {
    'status', 'log', 'diff', 'branch', 'tag', 'show',
    'rev-parse', 'rev-list', 'ls-files', 'ls-tree',
    'remote', 'stash',
}

# 文件修改重定向符 — 命中则触发审批
REDIRECT_PATTERNS = [
    r'(?<!\\)>>?(?!&)',   # > 和 >> （排除 >&）
    r'(?<!\\)\|',         # 管道
    r'(?<!\\)\$\(',       # 命令替换
    r'(?<!\\)`',          # 反引号命令替换
]

# 命令分隔符：出现在引号外即代表复合命令。正则无法区分引号内外的分号
# （如 echo "a; b"），故用逐字符扫描判定，见 _find_unquoted_separator。
COMMAND_SEPARATORS = {';', '&', '\n', '\r'}


def _find_unquoted_separator(command: str) -> str:
    """返回命令中第一个出现在引号外的分隔符，没有则返回空串。

    shell 的分隔语义依赖引号状态，正则做不到：'ls; rm' 是两个命令，
    而 echo "a; b" 是一个命令。这里按 shell 规则逐字符扫描，
    跟踪单引号/双引号/反斜杠转义状态。

    转义的分号（如 find -exec ... \\;）会被跳过，不算分隔符。
    引号未闭合时返回特殊标记 "unterminated"：不同 shell 对未闭合引号的
    处理不一致（bash 直接报错，某些 shell 会继续执行），不能当安全放行。
    """
    quote = ""       # 当前引号类型："" / "'" / '"'
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote:
            if ch == quote:
                quote = ""
            elif quote == '"' and ch == '\\':
                i += 2          # 双引号内反斜杠仍可转义
                continue
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == '\\':
            i += 2              # 引号外反斜杠转义下一个字符
            continue
        if ch in COMMAND_SEPARATORS:
            return ch
        i += 1
    return "unterminated" if quote else ""

# safe_exec 全局开关 — 由 CLI --safe-exec 参数控制

_safe_exec = False


def set_safe_exec(value: bool) -> None:
    """设置白名单模式开关。True = 启用白名单检查，False = 放行所有命令。"""
    global _safe_exec
    _safe_exec = value


# 白名单检查

def check_allowlist(command: str):
    """检查命令是否在白名单中

    Returns:
        (allowed, needs_approval, reason, parsed_command)
        - allowed: bool      是否允许执行
        - needs_approval: bool 是否需要用户审批
        - reason: str        拒绝/审批原因
        - parsed_command: str 解析出的第一层命令名
    """
    cmd = command.strip()
    if not cmd:
        return (False, False, "空命令", "")

    parsed = _parse_command_name(cmd)
    if not parsed:
        return (False, False, "无法解析命令", "")

    # 白名单模式未启用：放行所有命令，不审批
    if not _safe_exec:
        return (True, False, "", parsed)

    # 检测重定向 — 文件修改行为
    for pattern in REDIRECT_PATTERNS:
        if re.search(pattern, cmd):
            return (True, True, f"命令包含重定向/管道/命令替换，可能修改文件", parsed)

    # 检测复合命令：'ls; rm -rf ~' 这类首 token 在白名单里的写法必须拦下，
    # 否则白名单形同虚设。命中分隔符即要求审批，不再继续按首命令放行。
    sep = _find_unquoted_separator(cmd)
    if sep == "unterminated":
        return (True, True, "命令的引号未闭合，无法可靠解析，需要审批", parsed)
    if sep:
        shown = {"\n": "换行", "\r": "换行", ";": "分号", "&": "&"}[sep]
        return (True, True, f"命令包含多个子命令（{shown}分隔），需要审批", parsed)

    # git 特殊处理
    if parsed == "git":
        return _check_git_command(cmd)

    # 只读命令 — 直接放行
    if parsed in ALLOWED_READONLY_COMMANDS:
        return (True, False, "", parsed)

    # 危险命令 — 需审批
    if parsed in ALLOWED_DANGEROUS_COMMANDS:
        return (True, True, f"命令 '{parsed}' 可能修改文件，需要审批", parsed)

    # 不在任何白名单中 — 需审批
    return (True, True, f"命令 '{parsed}' 不在允许列表中，需要审批", parsed)


def _parse_command_name(command: str) -> str:
    """提取命令的第一层名称"""
    try:
        parts = shlex.split(command.strip())
        if not parts:
            return ""
        name = parts[0].rstrip(";|&")
        # 处理 sudo / env / 路径前缀
        if name in ("sudo",):
            if len(parts) > 1:
                name = parts[1].rstrip(";|&")
        name = os.path.basename(name)
        return name
    except ValueError:
        first = command.strip().split()[0] if command.strip().split() else ""
        return os.path.basename(first.rstrip(";|&"))


def _check_git_command(command: str):
    """git 命令细分检查"""
    try:
        parts = shlex.split(command.strip())
        if len(parts) < 2:
            return (True, False, "", "git")

        subcmd = parts[1]
        if subcmd in GIT_SAFE_SUBCOMMANDS:
            return (True, False, "", "git")
        else:
            return (True, True, f"git {subcmd} 可能修改仓库状态，需要审批", "git")
    except ValueError:
        return (True, True, "git 命令需要审批", "git")


def is_file_modifying(command: str) -> bool:
    """判断命令是否会修改文件（向后兼容接口）"""
    allowed, _, _, _ = check_allowlist(command)
    if not allowed:
        return True
    _, needs_approval, _, _ = check_allowlist(command)
    if needs_approval:
        return True
    return False
