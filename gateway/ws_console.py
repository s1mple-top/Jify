"""WebSocket 流式控制台 —— 接口对齐 CLIConsole，通过队列桥接同步/异步。

consume_stream / _fire_tool 骨架继承自 BaseStreamConsumer（stream_consumer.py），
子类只实现钩子：chunk → ws 消息、工具 fire 通知、future 收尾解包。
"""

import json as _json
import queue
from typing import Any, Dict, Optional

from fastapi import WebSocket
from stream_consumer import BaseStreamConsumer
from event_bus import event_bus

# 工具结果回传前端时的截断长度（前端卡片只展示 300 字符）
_TOOL_RESULT_PREVIEW_CHARS = 4000
# 工具参数预览的截断长度：write_file 这类参数可能几十 KB，整段塞进 ws 会拖慢前端
_TOOL_ARGS_PREVIEW_CHARS = 2000


def _tool_args_preview(args: Any, args_str: Any) -> str:
    """工具参数预览（前端卡片展示用）。解析失败时退回模型给的原始参数串。"""
    if isinstance(args, dict) and args:
        text = _json.dumps(args, ensure_ascii=False)
    else:
        text = str(args_str or "").strip() or "{}"
    if len(text) > _TOOL_ARGS_PREVIEW_CHARS:
        text = (text[:_TOOL_ARGS_PREVIEW_CHARS]
                + f"…（已截断，完整 {len(text)} 字符）")
    return text


class WebSocketConsole(BaseStreamConsumer):
    """
    对齐 CLIConsole 接口，可由 AgentLoop.run() 同步调用。

    消息通过 _outgoing 队列产出，由 asyncio 侧 drain_outgoing() 异步推送到 WebSocket。
    """

    def __init__(self, ws: WebSocket, session_key: str = ""):
        self.ws = ws
        # 本连接所属的 team 会话 key：event_bus 是多消费者共享的公共队列，
        # 必须只取本会话的事件，否则会把别的会话的进度抢走（队列取一条少一条）。
        self.session_key = session_key
        self.last_reasoning_content = ""
        # Anthropic 扩展思考块（按 content block index 分组），需随 assistant 消息原样回传
        self._thinking_blocks: Dict[int, Dict] = {}
        self.total_tokens_sent = 0
        self.total_tokens_recv = 0
        self._stream_buffer = ""
        # 队列必须先于 phase 建好：phase 的 setter 会往里投消息
        self._outgoing: queue.Queue = queue.Queue()
        self.__phase = "idle"
        self.event_bus = event_bus

    @property
    def _model_phase(self) -> str:
        return self.__phase

    @_model_phase.setter
    def _model_phase(self, value: str):
        """AgentLoop._set_phase 的落点。

        CLI 那边它流向 OutputEngine 的动画线程；这里推一条 ws 消息给前端，
        否则压缩这种会阻塞数十秒的动作在界面上毫无痕迹，看起来像卡死。
        """
        if value == self.__phase:
            return
        self.__phase = value
        self._send({"type": "phase", "phase": value})

    # AgentLoop.run() 要求的接口

    def start_round(self):
        pass

    def stop_live(self):
        pass

    def finalize(self):
        self._stream_buffer = ""
        self.last_reasoning_content = ""

    def stream_end(self):
        pass

    def flush_stream(self, is_final: bool = False):
        pass

    # 消息队列桥接

    def _send(self, msg: dict):
        self._outgoing.put(msg)

    def report_api_error(self, message: str) -> None:
        """单行错误提示，前端按小号红字渲染。"""
        self._send({"type": "error", "content": message})

    def drain_events(self):
        """清空本会话的积压事件，防止上一轮/其他会话的事件泄漏到当前轮。

        只清本会话（含未标记的公共事件），其余会话的暂存保留 —— 它们还要用。
        """
        self.event_bus.drop_for(self.session_key)

    async def drain_outgoing(self):
        """一次排空所有积压消息（由 asyncio 侧定期调用）。

        顺序：先转发 consume_stream 产生的主消息流，再转发 event_bus 里的
        结构化事件（todo / diff / text / message / error / team_update）。这样
        工具线程、agent_loop 投递到 event_bus 的能力（CLI 已消费）也能透传到
        前端，避免断层。
        """
        while True:
            try:
                msg = self._outgoing.get_nowait()
                await self.ws.send_json(msg)
            except queue.Empty:
                break

        for ev in self.event_bus.drain_for(self.session_key):
            payload = self._translate_event(ev)
            if payload:
                await self.ws.send_json(payload)

    def _translate_event(self, ev) -> Optional[dict]:
        """把 event_bus 的 UIEvent 翻译成前端可渲染的 ws 消息。

        对齐 CLIConsole._drain_sent_events 的消费语义；Token_Send 等纯计数事件
        在此消费掉但不转发（WebUI 暂不需要 token 动画）。
        """
        ev_type = getattr(ev, 'type', '')
        if ev_type == 'todo_update':
            return {"type": "todo_update", "todos": ev.data}
        if ev_type == 'DIFF':
            return {"type": "diff", "content": str(ev.data)}
        if ev_type == 'TEXT':
            data_str = str(ev.data)
            if data_str.startswith('* preparing '):
                return None
            return {"type": "text", "content": data_str}
        if ev_type == 'MESSAGE':
            return {"type": "message", "content": str(ev.data),
                    "error": bool(getattr(ev, "error", False))}
        if ev_type == 'ERROR':
            return {"type": "error", "content": str(ev.data)}
        if ev_type == 'team_update':
            data = ev.data if isinstance(ev.data, dict) else {}
            return {
                "type": "team_update",
                "worker_id": data.get("worker_id"),
                "info": data.get("info"),
                "clear": data.get("clear", False),
            }
        if ev_type == 'workflow_step':
            return {"type": "workflow_step", "data": ev.data}
        return None

    # BaseStreamConsumer 钩子实现

    def _reset_stream_state(self) -> None:
        self._thinking_blocks = {}
        self._send({"type": "thinking_start"})

    @property
    def last_thinking_blocks(self) -> list:
        """按 content block 顺序返回本轮思考块（供回传给 Anthropic）。"""
        return [self._thinking_blocks[i] for i in sorted(self._thinking_blocks)]

    def _on_content(self, text: str) -> None:
        self.total_tokens_recv += len(text)
        self._send({"type": "text_chunk", "content": text})

    def _on_thinking(self, text: str, index: int = -1) -> None:
        self.last_reasoning_content += text
        block = self._thinking_blocks.setdefault(
            index, {"type": "thinking", "thinking": "", "signature": ""}
        )
        if block["type"] == "thinking":
            block["thinking"] += text
        self._send({"type": "thinking", "content": text})

    def _on_thinking_signature(self, signature: str, redacted: str, index: int = -1) -> None:
        if redacted:
            self._thinking_blocks[index] = {"type": "redacted_thinking", "data": redacted}
        elif signature:
            block = self._thinking_blocks.setdefault(
                index, {"type": "thinking", "thinking": "", "signature": ""}
            )
            if block["type"] == "thinking":
                block["signature"] = signature

    def _prepare_tool_submit(self, tc_id, name, args, args_str, registry):
        msg = {"type": "tool_start", "tool_name": name, "tool_id": tc_id}
        # 需要审批的工具在审批窗口已经展示过参数，卡片里不再重复一遍
        tool = registry.get(name) if hasattr(registry, "get") else None
        if not getattr(tool, "requires_approval", False):
            msg["args"] = _tool_args_preview(args, args_str)
        self._send(msg)

        def _exec_tool(tid, tname, targs):
            try:
                result = registry.dispatch(tname, targs)
                return tid, result, None
            except Exception as e:
                return tid, _json.dumps({"error": str(e)}, ensure_ascii=False), str(e)

        return _exec_tool

    def _on_future_result(self, tc_id, future, pre_results, tc_names, tc_args,
                          timeout: float = 120.0, call_ctx=None) -> None:
        from agent_loop import _tool_timeout_result

        # 签名 key（name:json(args)），必须与 agent_loop._execute_tools 的命中逻辑一致。
        # 曾用 tc_id 作 key，导致超时后兜底执行找不到缓存而把工具重复跑一遍。
        _name = tc_names.get(tc_id, "")
        _args = tc_args.get(tc_id, {})
        _sig = f"{_name}:{_json.dumps(_args, sort_keys=True)}"

        try:
            tid, raw, err = future.result(timeout=timeout)
        except Exception as e:
            is_timeout = isinstance(e, TimeoutError)
            if is_timeout and call_ctx is not None:
                call_ctx.cancel()   # 终止该工具登记的外部资源（进程组 / 容器）
            payload = (_tool_timeout_result(timeout, call_ctx) if is_timeout
                       else _json.dumps({"error": str(e)}, ensure_ascii=False))
            hint = "已终止外部资源" if (is_timeout and call_ctx is not None and call_ctx.killed) else \
                   ("已放弃等待" if is_timeout else "")
            self._send({
                "type": "tool_error",
                "tool_id": tc_id,
                "error": (f"工具执行超时（{timeout:g}s），{hint}"
                          if is_timeout else str(e)),
            })
            pre_results[_sig] = payload
            return

        if err:
            self._send({"type": "tool_error", "tool_id": tid, "error": err})
        else:
            self._send({"type": "tool_result", "tool_id": tid, "result": raw})
        pre_results[_sig] = raw

    def _on_tool_result(self, tool_id: str, name: str, args: Any,
                        result: str, is_error: bool = False) -> None:
        """非预执行工具（exec / write_file / subagent_run / team_* 等）的结果回报。

        这些工具不走流式预执行，其 tool_start 已由 _prepare_tool_submit 发出，
        若这里不回结果，前端卡片会一直停在「执行工具」状态。
        前端只展示 300 字符，这里先截断：exec 等工具的输出可达数 MB，
        整段塞进 ws 消息会让前端 JSON.parse 卡住，也白占带宽。
        """
        if len(result) > _TOOL_RESULT_PREVIEW_CHARS:
            result = (result[:_TOOL_RESULT_PREVIEW_CHARS]
                      + f"\n…（已截断，完整 {len(result)} 字符）")
        if is_error:
            self._send({"type": "tool_error", "tool_id": tool_id, "error": result})
        else:
            self._send({"type": "tool_result", "tool_id": tool_id, "result": result})
