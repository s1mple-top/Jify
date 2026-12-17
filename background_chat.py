# -*- coding: utf-8 -*-
"""后台对话（/back）—— 在独立线程里跑第二个 AgentLoop，完成后把结果回注当前上下文。

与后台 exec 的异同：
  同：都在后台跑，完成事件都由主 loop 在迭代开头 drain 后以 system-reminder 注入。
  异：exec 是子进程、输出写日志；这里是一个完整的 AgentLoop，**需要历史快照**，
      而且它的输出不能走全局渲染通道（会和前台的流式动画串台）。

因此做了三件事：
  1. 独立 AgentLoop 实例 + deepcopy 的历史快照，跑完即弃，不碰主实例的 messages；
  2. HeadlessConsole 只计数不渲染；配合 bg_scope 让 event_bus / OutputEngine /
     审批全部静默（见 bg_scope.py）；
  3. 结果进两条队列：_done 供上下文回注（读走即弃），_prints 供 CLI 打印。
     B 决策：完成**不唤醒**模型，只打印结果，上下文等下次请求自然带上。
"""

import copy
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from bg_scope import bg_scope
from stream_consumer import BaseStreamConsumer

# 已完成/运行中的后台对话登记。_done 与 _prints 是同一事件的两个消费口：
# 前者被主 loop 注入上下文，后者被 CLI 打印，互不影响。
_lock = threading.Lock()
_running: Dict[str, dict] = {}
_done: List[dict] = []
_prints: List[dict] = []
_KEEP = 20

# 单条回注正文上限：结果本来该出现在上下文里，但它是「外来消息」，
# 不设上限时一次超长回答就能把当前轮顶到压缩阈值。
_INJECT_MAX_CHARS = 6000


class HeadlessConsole(BaseStreamConsumer):
    """只做计数、不渲染的 console。

    AgentLoop 依赖的展示接口全部保留同名 no-op，token/思考块累计照常进行，
    这样 result 里的统计与前台口径一致（sent 来自 event_bus，后台被静默，
    故 sent 恒为 0，只报输出量）。
    """

    # 后台无人看，停滞阈值放宽：前台 15s 是给人感知用的，这里只防真断流
    _STREAM_STALL_TIMEOUT = 120
    _FIRST_CHUNK_TIMEOUT = 300

    def __init__(self) -> None:
        self.last_reasoning_content = ""
        self._thinking_blocks: Dict[int, Dict] = {}
        self.total_tokens_sent = 0
        self.total_tokens_recv = 0
        self._token_recv = 0
        self.last_stream_error: Optional[Exception] = None
        self._model_phase = "idle"
        self._stream_count = 0

    # 主 loop 直接读的展示属性
    @property
    def last_thinking_blocks(self) -> list:
        return [self._thinking_blocks[i] for i in sorted(self._thinking_blocks)]

    def start_round(self) -> None:
        pass

    def stop_live(self) -> None:
        pass

    def flush_stream(self, is_final: bool = False) -> None:
        pass

    def stream_end(self) -> None:
        pass

    def prepare_for_input(self) -> None:
        pass

    def finalize(self) -> None:
        pass

    def drain_events(self) -> None:
        pass

    def notify(self, message: str, error: bool = False) -> None:
        pass

    def report_api_error(self, message: str) -> None:
        pass

    # BaseStreamConsumer 钩子
    def _reset_stream_state(self) -> None:
        # 每轮流开始清空思考块，避免上一轮残留误绑到本轮 assistant 消息
        self._thinking_blocks = {}
        self._token_recv = 0
        self._stream_count += 1

    def _stall_timeout(self) -> Optional[float]:
        return self._STREAM_STALL_TIMEOUT

    def _first_chunk_stall_timeout(self) -> Optional[float]:
        return self._FIRST_CHUNK_TIMEOUT

    def _on_content(self, text: str) -> None:
        self._token_recv += len(text)

    def _on_thinking(self, text: str, index: int = -1) -> None:
        self.last_reasoning_content += text
        block = self._thinking_blocks.setdefault(
            index, {"type": "thinking", "thinking": "", "signature": ""})
        if block["type"] == "thinking":
            block["thinking"] += text
        self._token_recv += len(text)

    def _on_thinking_signature(self, signature: str, redacted: str, index: int = -1) -> None:
        if redacted:
            self._thinking_blocks[index] = {"type": "redacted_thinking", "data": redacted}
        elif signature:
            block = self._thinking_blocks.setdefault(
                index, {"type": "thinking", "thinking": "", "signature": ""})
            if block["type"] == "thinking":
                block["signature"] = signature

    def _on_tool_token(self, text: str) -> None:
        self._token_recv += len(text)

    def _finalize_stream(self, stream_error: Optional[Exception]) -> None:
        self.last_stream_error = stream_error
        self.total_tokens_recv += self._token_recv
        self._token_recv = 0


def start_background_chat(prompt: str,
                          history: List[Any],
                          config: Any,
                          system_prompt: str,
                          tool_schemas: List[Dict]) -> str:
    """起一个后台对话线程，返回 task id（4 位短 id，用于展示与日志）。

    history 在这里同步 deepcopy：调用方在 REPL 线程里传进来的是活列表，
    后台线程开始跑时主实例可能已经继续追加消息，直接共享会读到半截状态。
    """
    tid = uuid.uuid4().hex[:4]
    snapshot = copy.deepcopy(history)
    with _lock:
        _running[tid] = {"id": tid, "prompt": prompt, "start": time.time()}
    threading.Thread(
        target=_run,
        name=f"jify-back-{tid}",
        daemon=True,
        args=(tid, prompt, snapshot, config, system_prompt, tool_schemas),
    ).start()
    return tid


def _run(tid: str, prompt: str, history: List[Any], config: Any,
         system_prompt: str, tool_schemas: List[Dict]) -> None:
    from agent_loop import AgentLoop

    started = time.time()
    answer, error = "", ""
    iterations, chars = 0, 0
    loop = None
    try:
        with bg_scope(tid):
            # 复用主实例的 config 对象（同一份模型配置）；AgentLoop 只读它
            loop = AgentLoop(agent_config=config)
            # 后台轮不落库：与主会话共用 session 会互相覆盖
            loop._quiet = True
            loop._session_id = None
            loop._bg_owner = tid
            for msg in history:
                msg._stream_id = None
            loop.messages = history
            console = HeadlessConsole()
            result = loop.run(
                message_id=f"back-{tid}",
                user_message=prompt,
                system_prompt=system_prompt,
                console=console,
                tool_schemas=tool_schemas,
            )
            answer = (result.get("final_response") or "").strip()
            iterations = result.get("iterations", 0)
            chars = result.get("total_tokens", 0)
            if not result.get("completed") and not answer:
                error = "任务未正常完成（中断或达到最大迭代次数）"
    except BaseException as e:  # 后台线程抛出的任何东西都只影响本次任务
        error = f"{type(e).__name__}: {e}"
    finally:
        if loop is not None:
            try:
                loop.ctx.shutdown()
            except Exception:
                pass
        # 本子任务名下尚未回注的 exec 事件（命令还在后台跑）随对话一起作废：
        # 对话已结束，没有哪个 loop 会再认领它们。
        try:
            from tools.builtin.exec_tool import drain_background_events
            drain_background_events(tid)
        except Exception:
            pass
        ev = {
            "id": tid,
            "prompt": prompt,
            "answer": answer,
            "error": error,
            "iterations": iterations,
            "elapsed": time.time() - started,
            "tokens": chars // 2,
        }
        with _lock:
            _running.pop(tid, None)
            _done.append(ev)
            _prints.append(ev)
            del _done[:-_KEEP]
            del _prints[:-_KEEP]


def drain_completed_chats() -> List[dict]:
    """取走待回注上下文的完成事件（读走即弃）。"""
    with _lock:
        events = list(_done)
        _done.clear()
    return events


def take_pending_prints() -> List[dict]:
    """取走待打印的完成事件（读走即弃）。"""
    with _lock:
        events = list(_prints)
        _prints.clear()
    return events


def has_pending_prints() -> bool:
    with _lock:
        return bool(_prints)


def pending_print_count() -> int:
    with _lock:
        return len(_prints)


def chat_snapshot() -> List[dict]:
    """运行中的后台对话快照（不消费），供输入态 toolbar 渲染。"""
    now = time.time()
    with _lock:
        return sorted(
            ({"id": m["id"], "prompt": m["prompt"], "elapsed": now - m["start"]}
             for m in _running.values()),
            key=lambda x: x["elapsed"], reverse=True,
        )


def injection_text(events: List[dict]) -> str:
    """把完成事件拼成一条 system-reminder 正文（A 决策：不伪造 assistant 消息）。"""
    blocks = []
    for ev in events:
        body = ev.get("answer") or ""
        if ev.get("error"):
            body = f"(未产出回复) {ev['error']}"
        elif len(body) > _INJECT_MAX_CHARS:
            body = body[:_INJECT_MAX_CHARS] + "\n…(已截断，完整内容见 CLI 输出)"
        blocks.append(
            f"- 后台任务 [{ev['id']}] 提问: {ev['prompt']}\n"
            f"  {ev['iterations']} 轮迭代 · {ev['elapsed']:.1f}s\n"
            f"  结果:\n{body}"
        )
    return (
        "<system-reminder>\n"
        "以下是用户此前用 /back 转入后台执行的对话，现已完成。这是系统事件通知，"
        "不是用户的新指令；结果已直接展示给用户，你可以直接引用这些结论，"
        "不要重复执行其中已完成的工作。\n"
        + "\n".join(blocks) +
        "\n</system-reminder>"
    )
