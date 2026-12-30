# -*- coding: utf-8 -*-
"""builtin tool — shell 命令执行（白名单 + 审批 + 软超时转后台）

超时分两级，语义完全不同：
  软超时（DEFAULT_TIMEOUT）——到点【不杀进程】，把命令转入后台继续跑，
      已经产出的输出原样交还模型，并给出日志路径供后续 cat。解决两件事：
        1. 慢命令（nmap -p-、nuclei 全模板）不再被误判为失败；
        2. 网络抖动导致的实际耗时超预期，不会白等一场。
  硬超时（HARD_TIMEOUT）——真正的保活兜底。转后台后由 watchdog 线程到点
      杀整个进程组，防止真卡死的命令永久占住 worker（SubagentRunner 是同步
      执行，不杀就永远回不来）。
"""

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from tools.registry import register_tool, _subagent_whitelist
from tools.builtin.allowlist import check_allowlist, is_file_modifying
from tools.call_context import register_killer, is_cancelled

# 软超时：到点转为后台，不杀进程。模型可用 timeout 参数覆盖，但不得超过硬超时
DEFAULT_TIMEOUT = int(os.environ.get("JIFY_EXEC_TIMEOUT", "30"))
# 硬超时：转后台后最多再跑这么久，到点强杀进程组
HARD_TIMEOUT = int(os.environ.get("JIFY_EXEC_HARD_TIMEOUT", "600"))
# 长 sleep 拦截阈值。软超时转后台 + 完成通知 + 空闲唤醒落地后，「用 sleep 等任务」
# 已是过时用法：纯 sleep 转后台再收到「完成」什么也没干，白耗一轮推理；而
# `sleep 50; tail …` 这类组合还会因为首段 sleep 把整条命令拖进后台，套出一层无用日志。
# 只拦顶层纯 sleep（模型直接写的等待），循环体里的 sleep 0.5、引号内文本、脚本内部
# 的 sleep 都放行，避免误伤「等条件成立」的 until 循环。
_LONG_SLEEP_SECONDS = 25
_SLEEP_CMD_RE = re.compile(r"^\s*sleep\s+(\d+(?:\.\d+)?)\s*$")
_CMD_SEP_RE = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
MAX_OUTPUT_BYTES = 102400  # 100KB
_KILL_GRACE = 2.0  # SIGTERM 后等待优雅退出的秒数，超时补 SIGKILL
# 进程退出路径上的优雅期：用户正等着 /exit 返回，不能为顽固进程等满 _KILL_GRACE
_EXIT_KILL_GRACE = 0.2
_LOG_DIR = Path(tempfile.gettempdir()) / "jify_exec"
_LOG_KEEP = 60  # 保留最近 N 份日志，避免长跑堆积成灾

# 仍在后台运行的进程：{pid: log_path}。_prune_logs 跳过这些文件的清理，
# 否则「输出很少、mtime 很旧」的静默长任务（nmap 扫端口）会被当成垃圾删掉，
# 模型此后 cat 到的是空文件，转后台的价值直接归零。
_live_background: dict = {}
_live_lock = threading.Lock()

# 后台任务元信息：{pid: {command, log_path, start}}，供 CLI 输入态 bottom_toolbar
# 显示「还在跑什么、跑了多久」。与 _live_background 同锁维护。
_bg_meta: dict = {}
# 完成事件队列：watchdog 观察到进程退出时登记，主 loop 在迭代开头 drain 后
# 以 system-reminder 注入上下文；loop 已结束则滞留到下一轮 run() 搭车注入。
_bg_events: list = []
_EVENTS_KEEP = 20  # 未消费事件上限，防长跑进程反复转后台堆积




def _prune_logs() -> None:
    """只保留最近 _LOG_KEEP 份日志，且绝不删仍在后台运行的任务。

    清理失败不影响执行。
    """
    try:
        with _live_lock:
            protected = {str(p) for p in _live_background.values()}
        files = sorted(_LOG_DIR.glob("exec-*.log"), key=lambda p: p.stat().st_mtime)
        removable = [p for p in files if str(p) not in protected]
        for old in removable[:-_LOG_KEEP]:
            old.unlink(missing_ok=True)
    except Exception:
        pass


def _long_sleep_blocker(command: str) -> Optional[str]:
    """检测顶层的长 sleep，命中则返回拒绝文案（含替代路径），否则 None。

    按 `&&` `||` `;` `|` 拆段后逐段匹配「纯 sleep N」：
    - `sleep 50; tail …` / `cat x && sleep 60` 命中，防套娃
    - `until nc -z h p; do sleep 0.5; done` 拆出 `do sleep 0.5`，不命中
    - `echo "a; sleep 60"` 拆出 `sleep 60"`（带引号），不命中
    """
    for seg in _CMD_SEP_RE.split(command):
        m = _SLEEP_CMD_RE.match(seg)
        if not m:
            continue
        try:
            secs = float(m.group(1))
        except ValueError:
            continue
        if secs >= _LONG_SLEEP_SECONDS:
            return (
                f"被拒绝：顶层 sleep {m.group(1)}s 属于无效等待，本轮不会执行。"
                "软超时后命令会自动转后台，完成时会通知你并自动唤醒继续，不需要 sleep 等。"
                "按场景改：等条件成立用 `until <探测命令>; do sleep 1; done`（如 "
                "`until nc -z 127.0.0.1 8080; do sleep 1; done`）；跑长命令直接执行，"
                "超时会自动转后台；只剩等待时直接结束本轮回复，不要空转或反复 sleep。"
            )
    return None


def _schedule_hard_kill(proc: subprocess.Popen, kill_fn, delay: float,
                        command: str = "", log_path: str = "") -> None:
    """转后台后挂一个 daemon watchdog：到点仍未退出就杀整个进程组。

    必须是 daemon 线程：进程退出时不该被它 join 住。
    退出时注销 _live_background，让该日志重新可被 prune；
    同时登记完成事件，由主 loop 注入上下文（见 drain_background_events）。

    归属者在调用线程取（watchdog 是裸 Thread，不继承 contextvars），
    事件带上它，只有发起这次命令的那一轮才会注入。
    """
    from bg_scope import bg_owner
    owner = bg_owner()

    def _watch() -> None:
        hard_killed = False
        try:
            proc.wait(timeout=delay)
        except subprocess.TimeoutExpired:
            hard_killed = True
            kill_fn()
        except Exception:
            pass
        finally:
            with _live_lock:
                _live_background.pop(proc.pid, None)
                _bg_meta.pop(proc.pid, None)
                _bg_events.append({
                    "pid": proc.pid,
                    "command": command,
                    "log_path": log_path,
                    "exit_code": proc.returncode,
                    "hard_killed": hard_killed,
                    "finished_at": time.time(),
                    "owner": owner,
                })
                del _bg_events[:-_EVENTS_KEEP]

    threading.Thread(target=_watch, name=f"exec-hardkill-{proc.pid}", daemon=True).start()


def drain_background_events(owner: Optional[str] = None) -> list:
    """取走未消费的后台完成事件（读走即弃）。无事件返回空列表。

    owner 给定时只取走该归属者的事件，其余原样留在队列里：前台与后台对话
    可能同时在 drain，若一方把另一方的事件取走再过滤丢弃，那条通知就永久
    丢了。按 owner 只摘自己那部分，两边互不干扰。
    """
    with _live_lock:
        if owner is None:
            events = list(_bg_events)
            _bg_events.clear()
            return events
        mine = [e for e in _bg_events if e.get("owner", "") == owner]
        if not mine:
            return []
        _bg_events[:] = [e for e in _bg_events if e.get("owner", "") != owner]
        return mine


def has_background_events(owner: Optional[str] = None) -> bool:
    """是否还有待消费的后台完成事件（只查询，不取走）。

    供空闲唤醒判断用：drain / consume 会取走事件，而唤醒判断需要
    可反复调用的窥视，取走留给注入点。owner 给定只查该归属者。
    """
    with _live_lock:
        if owner is None:
            return bool(_bg_events)
        return any(e.get("owner", "") == owner for e in _bg_events)


def background_snapshot() -> list:
    """当前在跑的后台任务快照（不消费），供 CLI 输入态 toolbar 渲染。

    返回 [{pid, command, log_path, elapsed}]，按启动时间排序。
    """
    now = time.time()
    with _live_lock:
        return sorted(
            (
                {"pid": pid, "command": m["command"], "log_path": m["log_path"],
                 "elapsed": now - m["start"]}
                for pid, m in _bg_meta.items()
            ),
            key=lambda x: x["elapsed"], reverse=True,
        )


def kill_all_background() -> list:
    """终止全部仍在后台运行的 exec 进程组，供进程退出前清理。

    watchdog 是 daemon 线程，进程一退即消失，硬超时不会再触发；不在这里收掉，
    后台命令会过继给 init 变成孤儿继续跑。返回处理过的 pgid 列表。

    与 watchdog 的 _KILL_GRACE 不同：退出路径上只等 0.2s。用户正在等进程结束，
    SIGTERM 给了这段窗口还不走，说明它本就不打算体面退出，直接 SIGKILL 收掉。
    """
    with _live_lock:
        pgids = list(_live_background.keys())
    if not pgids:
        return []
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except Exception:
            pass
    deadline = time.time() + _EXIT_KILL_GRACE
    while time.time() < deadline:
        if not any(_pgid_alive(p) for p in pgids):
            break
        time.sleep(0.05)
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except Exception:
            pass
    return pgids


def _pgid_alive(pgid: int) -> bool:
    """进程组是否仍有存活进程（signal 0 只做权限/存在性检查）。"""
    try:
        os.killpg(pgid, 0)
        return True
    except Exception:
        return False


def _read_log(path: Path, limit: int = MAX_OUTPUT_BYTES) -> str:
    """读取日志文件；不存在或读失败返回空串。"""
    try:
        with open(path, "r", errors="replace") as f:
            return f.read(limit)
    except Exception:
        return ""


@register_tool(
    name="exec",
    description=(
        "Execute a shell command on the local system. "
        "Pass `timeout` (seconds) to control how long this call waits synchronously — it is "
        "NOT a kill switch: on timeout the command keeps running in the background and you get "
        "{background:true, log_path, pid} plus whatever output was already produced. "
        "In that case DO NOT re-run the same command and do not poll in a loop — "
        "you will be notified automatically when it finishes. Continue with other work "
        "meanwhile, or `cat <log_path>` if you need progress early. "
        "In the local system the command runs under an exec timeout: "
        "normally on timeout you get {background:true, log_path, pid} and the command keeps "
        "running (you will be notified when it finishes; do not poll). "
        "If instead you get {timed_out:true, error, timeout_sec}, the command was killed "
        "at the timeout — in that case shrink the scope or pass a larger `timeout` "
        "explicitly; do not re-run the identical command."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Shell command to execute"},
            "workdir": {"type": "string", "description": "Working directory"},
            "timeout": {
                "type": "number",
                "description": (
                    f"Seconds to wait synchronously before handing the command to the "
                    f"background (default {DEFAULT_TIMEOUT}s, max {HARD_TIMEOUT}s). "
                    "The process is not killed; raise it for slow commands when you need "
                    "the result inline."
                ),
            },
        },
        "required": ["command"],
    },
    parallel_safe=False,
    requires_approval=False,
    # 该工具内部会自行调用 request_approval（最长等待 120s），加命令执行时长，
    # 故不能落在 15s 默认档，否则用户还在审批时外层已报超时、命令却照旧执行。
    # 软超时 30s 转后台后由 watchdog 兜底，这里留余量给审批与收尾。
    timeout=180,
)
def exec_tool(command: str, workdir: Optional[str] = None,
              timeout: Optional[float] = None) -> str:
    """Execute shell command with allowlist + approval + soft-timeout-to-background"""

    # 顶层长 sleep 直接拒绝：转后台 + 完成通知已取代「轮询等待」的旧用法
    block_msg = _long_sleep_blocker(command)
    if block_msg:
        return json.dumps({
            "error": block_msg,
            "blocked": True,
        })

    # 白名单检查
    allowed, needs_approval, reason, parsed = check_allowlist(command)
    if not allowed:
        return json.dumps({
            "error": f"命令被拒绝: {reason}",
            "blocked": True,
        })

    # 审批流程
    approved = True
    if needs_approval or is_file_modifying(command):
        from tools.approval import (
            request_approval, ApprovalBreak, ApprovalUnavailable,
        )
        try:
            approved = request_approval("exec", {"command": command, "workdir": workdir})
        except ApprovalBreak:
            return json.dumps({
                "error": "exec 被用户中断 (break)。",
                "approval_break": True,
            })
        except ApprovalUnavailable:
            # 后台（/back）等无人值守上下文：没有终端可弹窗，approval.py 按
            # fail-closed 抛本异常。必须在这里接住 —— 漏到 registry.dispatch 的
            # 通用 except Exception 会被包成 "Tool 'exec' execution failed: ..."，
            # 丢掉结构化标记，模型会误以为是命令本身执行失败而去重试。
            # 文案与 registry 的同类分支保持一致。
            return json.dumps({
                "error": "工具 'exec' 需要用户审批，但当前处于后台上下文，"
                         "没有人可以审批，已拒绝执行。请在前台会话中执行该操作，"
                         "或改用不需要审批的工具。",
                "approval_unavailable": True,
            }, ensure_ascii=False)
        if not approved:
            return json.dumps({
                "error": "exec 命令被用户拒绝执行，请调整方案。",
                "approval_denied": True,
            })

    # 输出落文件而非内存管道：软超时转后台后，进程要继续往同一个地方写，
    # 模型后续 cat 这个文件就能看到增量。管道会在工具返回时关闭，做不到。
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    _prune_logs()
    try:
        fd, log_path_str = tempfile.mkstemp(prefix="exec-", suffix=".log", dir=str(_LOG_DIR))
    except Exception as e:
        return json.dumps({"error": f"无法创建日志文件: {e}"})
    log_path = Path(log_path_str)

    # 执行
    try:
        log_file = os.fdopen(fd, "w", errors="replace")
    except Exception as e:
        return json.dumps({"error": f"无法打开日志文件: {e}"})

    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=workdir or None,
            stdout=log_file,          # stderr 合并进同一文件：保留完整时序，
            stderr=subprocess.STDOUT,  # 比原先「二选一」更能定位问题
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            text=True,
        )
    except FileNotFoundError:
        log_file.close()
        return json.dumps({"error": "找不到 shell 或命令"})
    except Exception as e:
        log_file.close()
        return json.dumps({"error": f"执行异常: {e}"})

    # start_new_session=True 使 shell 成为新会话/进程组组长，pgid == pid。
    # 必须 kill 整个进程组：命令里的 `a && b`、`sh -c` 派生出的孙进程与 shell 同组，
    # 只杀 shell 会留下孤儿进程继续跑（实测 sleep 300 存活）。
    killed_flag = {"done": False}

    def _kill_group() -> bool:
        if killed_flag["done"]:
            return True
        killed_flag["done"] = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return True  # 组已不存在，等于已终止
        except Exception:
            return False
        deadline = time.time() + _KILL_GRACE
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        # 组长可能已退出但组内仍有孙进程，补一刀；组不存在则忽略
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            return False
        return True

    pgid = proc.pid
    # 登记给外层：调用被取消时由外层触发清理
    register_killer(f"exec(pgid={pgid})", _kill_group)

    soft = min(float(timeout), float(HARD_TIMEOUT)) if timeout else float(DEFAULT_TIMEOUT)
    # subagent / team 模式超时直接杀（见下方分支）：默认给到硬超时上限（600s），
    # 与主 Agent 模式转后台后的可用时长一致，不凭空砍成 30s。模型显式传
    # timeout 时仍以它为准（封顶 HARD_TIMEOUT）。
    if not timeout and _subagent_whitelist.get() is not None:
        soft = float(HARD_TIMEOUT)
    try:
        proc.wait(timeout=soft)
        timed_out = False
    except subprocess.TimeoutExpired:
        timed_out = True
    except Exception as e:
        _kill_group()
        log_file.close()
        return json.dumps({"error": f"执行异常: {e}"})

    # 无论是正常结束还是转后台，日志文件都必须在这里关掉：
    # 父进程持有的写端不关，子进程的输出虽然已落盘，但读取时可能看不到尾部。
    try:
        log_file.flush()
        log_file.close()
    except Exception:
        pass

    if not timed_out:
        output = _read_log(log_path)
        stderr_like = output
        output = output[:MAX_OUTPUT_BYTES]

        # 被信号终止时说明是被外部取消（killer 发 SIGTERM），不是命令自身失败。
        # 若只说 (exit -15)，模型会误判为普通错误并重试。
        if proc.returncode is not None and proc.returncode < 0 and is_cancelled():
            return json.dumps({
                "error": (
                    "调用已被取消，命令收到 SIGTERM 后终止。命令可能已执行到中途，"
                    "副作用可能部分发生。"
                ),
                "cancelled": True,
                "terminated": True,
                "exit_code": proc.returncode,
            })

        if len(stderr_like) > MAX_OUTPUT_BYTES:
            output += "\n... [输出已截断]"

        output = output.strip()
        return output or f"(exit {proc.returncode})"

    # subagent / team 模式直接杀掉：它们的执行循环是同步的（没有「后台命令完成
    # 自动唤醒」的回注通道，SubagentRunner 也不消费后台事件），转后台只会留下
    # 没人管的孤儿进程——输出读不到、模型继续往下跑、最后被硬超时砍掉，整轮白费。
    if _subagent_whitelist.get() is not None:
        _kill_group()
        partial = _read_log(log_path)[:MAX_OUTPUT_BYTES].strip()
        payload = {
            "error": (
                f"命令执行超时（{soft:g}s），已终止。"
                "请缩小范围或显式传更小的 timeout 重试，不要原样重跑同一条命令。"
            ),
            "timed_out": True,
            "timeout_sec": soft,
        }
        if partial:
            payload["partial_output"] = partial
        return json.dumps(payload, ensure_ascii=False)

    # 软超时：不杀进程，转后台
    # 已产出的输出立刻回传（此前这段数据被丢弃，模型只能看到「超时」然后重跑）。
    partial = _read_log(log_path)[:MAX_OUTPUT_BYTES].strip()
    with _live_lock:
        _live_background[proc.pid] = log_path
        _bg_meta[proc.pid] = {"command": command, "log_path": str(log_path), "start": time.time()}
    _schedule_hard_kill(proc, _kill_group, max(1.0, HARD_TIMEOUT - soft),
                        command=command, log_path=str(log_path))

    payload = {
        "timed_out": True,
        "background": True,
        "log_path": str(log_path),
        "pid": proc.pid,
        "soft_timeout_sec": soft,
        "hard_timeout_sec": HARD_TIMEOUT,
        "partial_output": partial or None,
        "hint": (
            f"命令只是转入后台继续执行（pid={proc.pid}），不是失败也不是任务结束，"
            f"不要重跑同样的命令。输出持续写入 {log_path}，"
            f"结束时会自动通知你（含退出码与输出尾部），无需轮询等待。"
            f"接下来怎么走取决于是否还有别的工作："
            f"（1）还有其他可推进的步骤 → 直接继续做，不要等这条命令；"
            f"（2）这条命令是唯一剩余工作、后续步骤依赖它的结果 → "
            f"向用户简要说明正在后台执行什么，然后结束本轮回复即可——"
            f"命令完成时会自动唤醒你继续，不要为了等待而空转或反复 sleep。"
            f"若需提前查看进展，用 `exec cat {log_path}`。"
            f"进程会在 {HARD_TIMEOUT}s 后被强制终止（除非先自行结束）。"
        ),
    }
    if partial:
        payload["output_so_far"] = partial
    return json.dumps(payload, ensure_ascii=False)
