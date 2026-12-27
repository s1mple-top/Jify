# -*- coding: utf-8 -*-
"""
Model Client — OpenAI / Anthropic API 客户端，统一结果封装层

单例模式
通过 @lru_cache 或模块级缓存实现，线程安全。
"""

import os
import sys
import json
import random
import socket
import time
import logging
import threading

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Iterator

logger = logging.getLogger(__name__)


# 统一响应类型（跨 provider）
@dataclass
class ToolCallDelta:
    """流式工具调用增量"""
    index: int = 0
    id: str = ""
    name: str = ""
    arguments: str = ""


@dataclass
class StreamChunk:
    """统一的流式 chunk，适配 OpenAI / Anthropic 原生协议"""
    content: str = ""
    thinking: str = ""
    # thinking 块在该轮 content 中的序号。Anthropic 的 interleaved thinking
    # 一轮可能出现多个 thinking 块，必须按 index 分开累积，否则签名会串块。
    thinking_index: int = -1
    # Anthropic 扩展思考：signature 必须原样回传，否则多轮工具调用会报
    # "Expected thinking or redacted_thinking block"
    thinking_signature: str = ""
    # redacted_thinking block 的 data（不可解密，原样回传）
    thinking_redacted: str = ""
    tool_call_deltas: List[ToolCallDelta] = field(default_factory=list)
    finish_reason: str = ""
    # 服务端报告的本次请求 token 用量（压缩判定用，与 UI 的字符计数无关）。
    # input_tokens 是「本次请求发送的全部输入」，不是新增消息的量，因此可直接
    # 作为上下文总量的锚点；output_tokens 是本次生成量。
    # 取不到时保持 0，由调用方退回本地估算。
    input_tokens: int = 0
    output_tokens: int = 0


class UnifiedResponse:
    """
    统一的非流式响应。

    tool_calls 格式：[{"id": "...", "type": "function", "function": {"name": "...", "arguments": "..."}}]
    thinking_blocks 格式：[{"type": "thinking", "thinking": "...", "signature": "..."} |
                          {"type": "redacted_thinking", "data": "..."}]
    """
    def __init__(self, content="", thinking="", tool_calls=None, model=""):
        self.content = content
        self.thinking = thinking
        self.thinking_blocks: List[Dict] = []
        self.tool_calls = tool_calls or []
        self.model = model
        # 服务端报告的 token 用量（压缩判定用）。0 表示未取到，调用方退回估算。
        self.input_tokens: int = 0
        self.output_tokens: int = 0


# 流式重连辅助
def _chunk_has_payload(sc: "StreamChunk") -> bool:
    """判断 chunk 是否携带了会展示给用户/影响下游的内容。"""
    return bool(
        sc.content
        or sc.thinking
        or sc.tool_call_deltas
        or sc.finish_reason
        or getattr(sc, "thinking_signature", "")
        or getattr(sc, "thinking_redacted", "")
    )


class _RetryableStreamMixin:
    """流式迭代中断重连。

    只在**尚未产出任何内容**时重连：此时重放请求不会造成重复输出。
    一旦已经 yield 过内容（正文/思考/工具参数），中断只能向上抛——
    重放会重复输出，语义上不可自动恢复。
    """

    def _init_retry(self, reopen, max_attempts: int) -> None:
        self._reopen = reopen
        self._max_attempts = max(1, int(max_attempts or 1))
        self._attempt = 1
        self._emitted = False
        # 用户主动中断（close）后不允许再重连：中断语义是「立刻停」，
        # 重连会把刚停掉的流重新拉起来。
        self._closed = False

    def _shutdown_transport(self) -> None:
        """强制掐断底层 socket，让阻塞中的读立即返回。

        stream.close() 只是标记迭代器关闭，已经在 recv 里阻塞的那个读线程
        要等 HTTP 读超时才会醒来（实测约 10s）。这期间 AgentLoop.run 尚未
        返回，上层仍判「任务运行中」，用户停止后立刻追问会被拒绝。
        """
        resp = getattr(self._stream, "response", None)
        ns = (getattr(resp, "extensions", None) or {}).get("network_stream")
        sock = getattr(ns, "_sock", None) if ns is not None else None
        if sock is None:
            return
        try:
            import socket as _socket
            sock.shutdown(_socket.SHUT_RDWR)
        except Exception:
            pass

    def _mark_emitted(self, sc: "StreamChunk") -> None:
        if not self._emitted and _chunk_has_payload(sc):
            self._emitted = True

    def _reopen_stream(self, exc: Exception) -> bool:
        """判断并执行重连。返回 True 表示已换上新流，应继续迭代。"""
        if self._reopen is None or self._emitted or self._closed:
            return False
        if self._attempt >= self._max_attempts:
            return False
        if not _is_transient(exc):
            return False
        self._attempt += 1
        # 指数退避：首次重连多为连接抖动，但 ReadTimeout 的主因是服务端 prefill
        # 大上下文或网关限流，这类状态的恢复窗口是秒级到十秒级。原先 0.5~1s 的
        # 固定抖动会让两次重连挤在同一时间窗内，第 2 次基本必然同样失败。
        # max_attempts=3 => 2 次重连，退避 2s / 4s；叠加 3 次 10s 读超时后
        # 累计约 36s，与 _retry 的 backoff_base=3.0 同量级。
        wait = 2.0 ** (self._attempt - 1) + random.uniform(0, 1)
        logger.debug(
            "stream interrupted before any output (%s), reconnecting %d/%d in %.1fs",
            type(exc).__name__, self._attempt, self._max_attempts, wait,
        )
        time.sleep(wait)
        # 退避期间可能收到用户中断（close 置 _closed）：重连会把刚停掉的流拉起来
        if self._closed:
            return False
        self._stream = self._reopen()
        return True


# 流式适配器
class OpenAIStreamAdapter(_RetryableStreamMixin):
    """把 OpenAI stream chunks 转为统一的 StreamChunk 迭代器"""

    def __init__(self, openai_stream: Iterator, reopen=None, max_attempts: int = 3):
        self._stream = openai_stream
        self._init_retry(reopen, max_attempts)

    def __iter__(self):
        return self._next()

    def close(self) -> None:
        """关闭底层 HTTP 流，使阻塞的迭代立即退出（用于 ESC 中断）"""
        self._closed = True
        self._shutdown_transport()
        try:
            self._stream.close()
        except Exception:
            pass

    def _next(self):
        """迭代 chunk 流；尚未产出内容时的瞬时中断会自动重连。"""
        while True:
            try:
                yield from self._iter_once()
                return
            except Exception as exc:
                if self._closed:
                    # close() 是在 UI 线程里对读线程正用着的 socket 做
                    # shutdown；读线程随即抛 BrokenPipe/EBADF 等连接类异常。
                    # 这是中断的副产物，不是 API 故障：统一转成 RequestAborted，
                    # 让上层按用户中断静默收尾。
                    raise RequestAborted("流已被用户中断") from exc
                if not self._reopen_stream(exc):
                    raise

    def _iter_once(self):
        # 部分网关的并行 tool_call delta 不带 index（或 index 恒为 0）。原先一律折叠到 0，
        # 会把多个调用的 arguments 拼进同一槽位（后者被前者的半截 JSON 污染），
        # 甚至覆盖 name。这里按「出现新 id / 新 name」分配递增槽位：
        #   - delta 完全没有 index  -> 用自增计数
        #   - index 退化为常量（同槽位又出现新调用）-> 同样视为该网关不用 index，继续自增
        # 两条都只是「重新分配」，不抛错：这类网关原本能产出结果（虽然错乱），
        # 抛错会把它变成整轮失败，是更差的结局。
        slot_ids: Dict[int, str] = {}
        slot_names: Dict[int, str] = {}
        # 原 index -> 实际槽位。网关把 index 退化成常量时，同一 index 会接连承载
        # 多个调用；一旦重映射，该 index 的后续 arguments delta 也必须跟着走。
        remap: Dict[int, int] = {}
        auto_index = 0

        def _starts_new_call(idx: int, tc_id: str, tc_name: str) -> bool:
            prev_id = slot_ids.get(idx, "")
            prev_name = slot_names.get(idx, "")
            return bool((tc_id and prev_id and tc_id != prev_id) or
                        (tc_name and prev_name and tc_name != prev_name))

        def _next_slot() -> int:
            return max(auto_index, max(slot_ids, default=-1) + 1)

        for chunk in self._stream:
            sc = StreamChunk()

            # usage 必须先取：开启 include_usage 后，末尾那个携带真实用量的
            # chunk 的 choices 恰好是空列表，若先判 choices 就会被整条丢掉。
            usage = getattr(chunk, "usage", None)
            if usage is not None:
                sc.input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
                sc.output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)

            if not hasattr(chunk, "choices") or not chunk.choices:
                yield sc
                continue

            delta = chunk.choices[0].delta

            if hasattr(delta, "content") and delta.content:
                sc.content = delta.content

            rc = (getattr(delta, "reasoning_content", None) or
                  getattr(delta, "reasoning", None))
            if not rc and hasattr(delta, "model_extra") and delta.model_extra:
                rc = delta.model_extra.get("reasoning_content") or delta.model_extra.get("reasoning")
            if rc:
                sc.thinking = rc

            if hasattr(delta, "tool_calls") and delta.tool_calls:
                for tc in delta.tool_calls:
                    tc_id = getattr(tc, "id", "") or ""
                    fn = getattr(tc, "function", None)
                    tc_name = (getattr(fn, "name", "") or "") if fn else ""

                    raw_idx = getattr(tc, "index", None)
                    if raw_idx is None:
                        if _starts_new_call(auto_index, tc_id, tc_name):
                            auto_index += 1
                        idx = auto_index
                    else:
                        idx = remap.get(raw_idx, raw_idx)
                        if _starts_new_call(idx, tc_id, tc_name):
                            # index 不可信的网关：按到达顺序续接新槽位，
                            # 并记住该原 index 之后都指向新槽位
                            auto_index = _next_slot()
                            remap[raw_idx] = idx = auto_index

                    if tc_id:
                        slot_ids[idx] = tc_id
                    if tc_name:
                        slot_names[idx] = tc_name

                    tcd = ToolCallDelta(index=idx, id=tc_id)
                    if fn is not None:
                        tcd.name = tc_name
                        tcd.arguments = getattr(fn, "arguments", "") or ""
                    sc.tool_call_deltas.append(tcd)

            if hasattr(chunk.choices[0], "finish_reason") and chunk.choices[0].finish_reason:
                sc.finish_reason = chunk.choices[0].finish_reason

            self._mark_emitted(sc)
            yield sc


# Anthropic stop_reason → OpenAI 风格 finish_reason。
# pause_turn / refusal 无对等值：refusal 映射为 content_filter，
# pause_turn 原样保留（表示可回传继续，不应被当作正常结束）。
_STOP_REASON_MAP = {
    "end_turn": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "stop_sequence": "stop",
    "refusal": "content_filter",
    "pause_turn": "pause_turn",
}


class AnthropicStreamAdapter(_RetryableStreamMixin):
    """把 Anthropic SSE 事件流转换为统一的 StreamChunk 迭代器"""

    def __init__(self, anthropic_stream: Iterator, reopen=None, max_attempts: int = 3):
        self._stream = anthropic_stream
        self._init_retry(reopen, max_attempts)

    def __iter__(self):
        return self._next()

    def close(self) -> None:
        """关闭底层 HTTP 流，使阻塞的迭代立即退出（用于 ESC 中断）"""
        self._closed = True
        self._shutdown_transport()
        try:
            self._stream.close()
        except Exception:
            pass

    def _next(self):
        """迭代 SSE 事件流；尚未产出内容时的瞬时中断会自动重连。"""
        while True:
            try:
                yield from self._iter_once()
                return
            except Exception as exc:
                if self._closed:
                    # 同 OpenAIStreamAdapter：close() 掐断 socket 引起的读异常
                    # 属于用户中断的副产物，不能当作 API 故障上报。
                    raise RequestAborted("流已被用户中断") from exc
                if not self._reopen_stream(exc):
                    raise

    def _iter_once(self):
        for event in self._stream:
            sc = StreamChunk()
            event_type = getattr(event, "type", "")
            if not event_type and isinstance(event, dict):
                event_type = event.get("type", "")

            if event_type == "error":
                # 服务端在流中途下发的错误（overloaded_error 等）必须向上抛，
                # 否则会被当作空 chunk 吞掉，上层误以为正常结束。
                raise _parse_stream_error_event(event)

            if event_type == "content_block_start":
                cb = getattr(event, "content_block", None)
                if cb and getattr(cb, "type", "") == "text":
                    sc.content = getattr(cb, "text", "") or ""
                elif cb and getattr(cb, "type", "") == "tool_use":
                    sc.tool_call_deltas.append(ToolCallDelta(
                        index=getattr(event, "index", 0),
                        id=getattr(cb, "id", "") or "",
                        name=getattr(cb, "name", "") or "",
                    ))
                elif cb and getattr(cb, "type", "") == "thinking":
                    sc.thinking = getattr(cb, "thinking", "") or ""
                    sc.thinking_index = getattr(event, "index", -1)
                elif cb and getattr(cb, "type", "") == "redacted_thinking":
                    sc.thinking_redacted = getattr(cb, "data", "") or ""
                    sc.thinking_index = getattr(event, "index", -1)

            elif event_type == "content_block_delta":
                delta = getattr(event, "delta", None)
                if delta:
                    dt = getattr(delta, "type", "")
                    if dt == "text_delta":
                        sc.content = getattr(delta, "text", "") or ""
                    elif dt == "input_json_delta":
                        sc.tool_call_deltas.append(ToolCallDelta(
                            index=getattr(event, "index", 0),
                            arguments=getattr(delta, "partial_json", "") or "",
                        ))
                    elif dt == "thinking_delta":
                        sc.thinking = getattr(delta, "thinking", "") or ""
                        sc.thinking_index = getattr(event, "index", -1)
                    elif dt == "signature_delta":
                        sc.thinking_signature = getattr(delta, "signature", "") or ""
                        sc.thinking_index = getattr(event, "index", -1)

            elif event_type == "message_delta":
                delta = getattr(event, "delta", None)
                if delta is None and isinstance(event, dict):
                    delta = event.get("delta")
                if delta is not None:
                    stop = (getattr(delta, "stop_reason", None)
                            if not isinstance(delta, dict)
                            else delta.get("stop_reason")) or ""
                    if stop:
                        # 未知值原样透传，不猜测为 "stop" 以免误报正常结束
                        sc.finish_reason = _STOP_REASON_MAP.get(stop, stop)
                # usage 只认 message_delta：message_start 里的 input_tokens 是
                # 占位/预估值（实测同一请求 start 报 5、delta 报 27，非流式也是
                # 27），拿它当锚点会严重低估上下文。
                usage = getattr(event, "usage", None)
                if usage is None and isinstance(event, dict):
                    usage = event.get("usage")
                if usage is not None:
                    get = (usage.get if isinstance(usage, dict)
                           else lambda k, d=0: getattr(usage, k, d))
                    # Anthropic 口径的 input_tokens 不含缓存命中/写入的部分，
                    # 必须把 cache_read / cache_creation 加回来才是本次发送的
                    # 全部输入（否则命中前缀缓存后锚点只剩几十 token）。
                    sc.input_tokens = (int(get("input_tokens", 0) or 0)
                                       + int(get("cache_read_input_tokens", 0) or 0)
                                       + int(get("cache_creation_input_tokens", 0) or 0))
                    sc.output_tokens = int(get("output_tokens", 0) or 0)

            self._mark_emitted(sc)
            yield sc



class AnthropicStreamError(Exception):
    """Anthropic SSE 流中途下发的 error 事件（HTTP 200 之后的服务端错误）。

    SDK 只在 ``event: error`` 时抛错；部分网关会把它写成普通 data 消息，
    此时由适配器自行识别，避免被当成空 chunk 静默吞掉。
    """

    def __init__(self, error_type: str, message: str, retryable: bool = False):
        self.error_type = error_type
        self.retryable = retryable
        super().__init__(f"Anthropic stream error [{error_type}]: {message}")


# 可重试的服务端错误（限流 / 过载 / 网关超时 / 内部错误）
_STREAM_RETRYABLE_ERRORS = {
    "rate_limit_error",
    "overloaded_error",
    "api_error",
    "gateway_timeout_error",
    "timeout_error",
}


def _parse_stream_error_event(event) -> AnthropicStreamError:
    """从 error 事件中解析出错误类型与消息。"""
    err = getattr(event, "error", None)
    if err is None and isinstance(event, dict):
        err = event.get("error")

    if isinstance(err, dict):
        etype = str(err.get("type") or "unknown_error")
        emsg = str(err.get("message") or err)
    elif err is not None:
        etype = str(getattr(err, "type", "") or "unknown_error")
        emsg = str(getattr(err, "message", "") or err)
    else:
        etype = "unknown_error"
        emsg = str(event)

    return AnthropicStreamError(
        etype,
        emsg,
        retryable=etype in _STREAM_RETRYABLE_ERRORS,
    )


# def _make_cache_key(provider: str, api_key: str, base_url: str) -> str:
#     """生成缓存 key"""
#     return f"{provider}::{api_key}::{base_url}"


_RETRYABLE_PATTERNS = (
    "RateLimitError",
    "APIConnectionError",
    "APITimeoutError",
    "InternalServerError",
    "ServiceUnavailableError",
    "ConnectionError",
    "Timeout",
    "TimeoutError",
    "RemoteDisconnected",
    "IncompleteRead",
    "ChunkedEncodingError",
    "ServerError",
    "ProxyError",
    "RetryError",
)


_QUOTA_PATTERNS = (
    "insufficient_quota",
    "insufficient_balance",
    "insufficientbalance",
    "quota_exceeded",
    "quotaexceeded",
    "allocationquota",
    "freetieronly",
    "arrearage",
    "overdue",
    "billing",
    "credit balance",
    "balance is low",
    "exceeded your current quota",
    "余额不足",
    "额度不足",
    "额度已用尽",
    "欠费",
)


def _exception_texts(exc: Exception) -> List[str]:
    """收集异常自身及 body 中可用于关键词匹配的文本。"""
    texts = [str(exc)]
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        def _walk(node):
            if isinstance(node, dict):
                for value in node.values():
                    _walk(value)
            elif isinstance(node, (list, tuple)):
                for value in node:
                    _walk(value)
            elif isinstance(node, str):
                texts.append(node)
        _walk(body)
    elif isinstance(body, str):
        texts.append(body)
    return texts


def _is_quota_error(exc: Exception) -> bool:
    """判断是否为余额/额度耗尽类错误（不可重试）。

    各家状态码不统一：OpenAI 用 429 insufficient_quota，DeepSeek 用 402，
    阿里云百炼多为 400/403 且错误码形如 Arrearage / AllocationQuotaExceeded，
    因此只能综合状态码、错误码和消息关键词判断。
    """
    status = _extract_http_status(exc)
    if status == 402:  # Payment Required，语义明确
        return True
    blob = " ".join(_exception_texts(exc)).lower()
    if any(p in blob for p in _QUOTA_PATTERNS):
        return True
    code = _extract_error_code(exc).lower()
    if code and any(p in code for p in _QUOTA_PATTERNS):
        return True
    cause = exc.__cause__ or exc.__context__
    if cause is not None and cause is not exc:
        return _is_quota_error(cause)
    return False


def _is_transient(exc: Exception) -> bool:
    """判断异常是否为瞬时错误（值得重试）。"""
    # 余额/额度问题重试无意义，直接排除（优先于流错误自带的可重试判定）
    if _is_quota_error(exc):
        return False
    if isinstance(exc, AnthropicStreamError):
        # 服务端在流中下发的错误自带可重试判定
        return exc.retryable
    exc_name = type(exc).__name__
    for name in _RETRYABLE_PATTERNS:
        if name in exc_name or name in str(type(exc)):
            return True
    # 递归检查异常链（from/__cause__）
    if exc.__cause__ is not None:
        return _is_transient(exc.__cause__)
    if exc.__context__ is not None and exc.__context__ is not exc:
        return _is_transient(exc.__context__)
    return False


_ERROR_HINTS = {
    401: "API Key 无效或已过期，请检查配置",
    403: "无访问权限，或该模型未开通",
    404: "接口地址或模型名不存在，请检查 base_url / model",
    429: "请求过于频繁，请稍后重试",
    500: "服务端内部错误，请稍后重试",
    502: "网关错误，请稍后重试",
    503: "服务暂不可用，请稍后重试",
    504: "服务端响应超时，请稍后重试",
}


def _extract_http_status(exc: Exception) -> Optional[int]:
    """从各 SDK 异常里尽力取出 HTTP 状态码。"""
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    cause = exc.__cause__ or exc.__context__
    if cause is not None and cause is not exc:
        return _extract_http_status(cause)
    return None


def _extract_error_code(exc: Exception) -> str:
    """取出 provider 返回的业务错误码，如 InvalidApiKey。"""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        for key in ("code", "type", "error"):
            value = body.get(key)
            if isinstance(value, dict):
                value = value.get("code") or value.get("type")
            if isinstance(value, str) and value:
                return value
    if isinstance(exc, AnthropicStreamError):
        return exc.error_type or ""
    return ""


def format_api_error(exc: Exception) -> str:
    """把各类 API 异常压缩成一行人类可读的提示。

    例：``API 调用失败：API Key 无效或已过期，请检查配置（401 InvalidApiKey）``
    """
    status = _extract_http_status(exc)
    code = _extract_error_code(exc)
    exc_name = type(exc).__name__

    if _is_quota_error(exc):
        hint = "账户余额不足或额度已用尽，请充值后重试"
    elif isinstance(exc, AnthropicStreamError):
        hint = str(exc)
        code = ""  # 错误类型已包含在 str 里，避免重复
    elif status is not None:
        hint = _ERROR_HINTS.get(status) or _ERROR_HINTS.get(status // 100 * 100) or "请求失败"
    elif "Timeout" in exc_name or "Timeout" in str(type(exc)) or "TimeoutError" in exc_name:
        hint = "请求超时，请检查网络或稍后重试"
    elif "Connection" in exc_name or "ProxyError" in exc_name or "RemoteDisconnected" in exc_name:
        hint = "无法连接到 API 服务，请检查网络或 base_url"
    else:
        # 兜底：取首行、去掉超长内容
        first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else exc_name
        hint = first_line[:160]

    suffix = ""
    if status is not None or code:
        suffix = f"（{' '.join(str(x) for x in (status, code) if x)}）"
    return f"API 调用失败：{hint}{suffix}"


class RequestAborted(Exception):
    """用户主动中断导致请求被放弃。

    与 API 故障区分开：它表示「这次请求不要了」，上层应静默收尾，
    不能当成 API 错误上报给用户。
    """


def _collect_sockets(obj, depth: int = 0) -> List[Any]:
    """递归找出 httpcore / httpx / ssl 对象里持有的底层 socket。"""
    if depth > 8:
        return []
    if isinstance(obj, socket.socket):
        return [obj]
    if isinstance(obj, (list, tuple, set)):
        out: List[Any] = []
        for item in obj:
            out.extend(_collect_sockets(item, depth + 1))
        return out
    if not type(obj).__module__.startswith(("httpcore", "httpx", "ssl")):
        return []
    out = []
    for value in getattr(obj, "__dict__", {}).values():
        out.extend(_collect_sockets(value, depth + 1))
    return out


def _shutdown_client_sockets(sdk_client: Any) -> None:
    """强制掐断 SDK 客户端连接池里在途连接的 socket。

    非流式请求阻塞在 recv 上时，client.close() 只标记关闭、不会唤醒读线程
    （实测仍阻塞），必须 shutdown socket 才会立刻返回。
    """
    http_client = getattr(sdk_client, "_client", None) or sdk_client
    transports = []
    transport = getattr(http_client, "_transport", None)
    if transport is not None:
        transports.append(transport)
    transports.extend((getattr(http_client, "_mounts", None) or {}).values())
    for transport in transports:
        pool = getattr(transport, "_pool", None)
        if pool is None:
            continue
        for conn in list(getattr(pool, "_connections", None) or []):
            for sock in _collect_sockets(conn):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def _close_quietly(obj: Any) -> None:
    try:
        obj.close()
    except Exception:
        pass


def _requests_in_thread(thread_id: int) -> List[Any]:
    """找出指定线程当前正在等待响应的 httpcore PoolRequest 所用的连接。

    通过该线程的调用栈拿 httpcore 里的 `pool_request` 局部变量，再取它
    绑定的 connection。线程还没走到发请求那步（建连、排队等槽位）或已
    退出时返回空。
    """
    out: List[Any] = []
    frame = sys._current_frames().get(thread_id)
    while frame is not None:
        pool_request = frame.f_locals.get("pool_request")
        if (pool_request is not None
                and type(pool_request).__name__ == "PoolRequest"):
            conn = getattr(pool_request, "connection", None)
            if conn is not None:
                out.append(conn)
        frame = frame.f_back
    return out


def _shutdown_thread_request_sockets(sdk_client: Any, thread_id: int,
                                     timeout: float = 0.5) -> None:
    """掐断指定线程那条在途请求所用的 socket。

    与 _shutdown_client_sockets 关整个连接池不同：只动这个线程自己那一条
    连接，同客户端上并发的其它请求（后台对话 / 团队 worker / 子 agent）
    不受影响。

    线程可能还没走到 httpcore 发请求那一步，短时间内重试几次；找不到就
    放弃（响应之后到达时由 _invoke_abortable 的放弃分支关掉）。
    """
    deadline = time.monotonic() + timeout
    while True:
        if thread_id not in sys._current_frames():
            return  # 线程已退出，没有可掐的连接
        conns = _requests_in_thread(thread_id)
        if conns:
            for conn in conns:
                for sock in _collect_sockets(conn):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.01)


def _invoke_abortable(func, kwargs: Dict[str, Any],
                      should_stop: Callable[[], bool],
                      on_abort: Optional[Callable[[], None]] = None,
                      abort_client: Optional[Any] = None):
    """发起一次请求，等待期间可被中断信号放弃。

    请求本身（建连 / TLS 握手 / 等服务端首包）无法从中途掐断，一旦它卡在
    一次阻塞读里，用户点停止也只会等到读超时才返回（实测 10s 级），上层
    因此一直判「任务运行中」。这里把请求丢进后台线程，主线程只做可中断的
    等待：命中中断就立刻丢弃这次请求，并由 on_abort / abort_client 掐掉
    在途 socket，让后台线程也马上退出（不掐就只能等它自身的超时）。

    被放弃的请求如果事后还是拿到了响应（服务端慢、还没来得及掐断），
    没人会去消费它，这里顺手关掉，释放它占着的连接。
    """
    box: Dict[str, Any] = {}
    abandoned = threading.Event()
    lock = threading.Lock()

    def _call() -> None:
        try:
            result = func(**kwargs)
        except BaseException as exc:  # noqa: BLE001 - 后台线程：异常必须回传给主线程
            with lock:
                if not abandoned.is_set():
                    box["error"] = exc
            return
        with lock:
            if abandoned.is_set():
                discard = True
            else:
                box["result"] = result
                discard = False
        if discard:
            _close_quietly(result)

    worker = threading.Thread(target=_call, daemon=True)
    worker.start()

    def _abandon() -> None:
        """标记放弃，并收走/关掉可能已经落到 box 里的响应。"""
        with lock:
            abandoned.set()
            pending = box.pop("result", None)
        if pending is not None:
            _close_quietly(pending)

    def _abort() -> None:
        if on_abort is not None:
            try:
                on_abort()
            except Exception:
                pass
        elif abort_client is not None:
            _shutdown_thread_request_sockets(abort_client, worker.ident)

    try:
        while worker.is_alive():
            if should_stop():
                _abandon()
                _abort()
                raise RequestAborted("请求已被用户中断")
            worker.join(0.1)
    except RequestAborted:
        raise
    except BaseException:
        # 主线程被 KeyboardInterrupt 等打断：同样要掐掉在途连接，
        # 否则后台线程会抱着 socket 挂到超时
        _abandon()
        _abort()
        raise
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _retry(func, max_attempts: int = 3, backoff_base: float = 3.0,
           timeout_seq: Optional[List[float]] = None,
           should_stop: Optional[Callable[[], bool]] = None,
           on_retry: Optional[Callable[[int, int, Exception], None]] = None,
           on_abort: Optional[Callable[[], None]] = None,
           abort_client: Optional[Any] = None):
    """对可调用对象 func 进行重试，指数退避。

    仅对瞬时错误重试（网络、超时、限流、服务端 5xx）。
    永久性错误（认证、参数错误）直接抛出。

    Args:
        func: 可调用对象，当 timeout_seq 不为 None 时需接受 timeout 关键字参数
        max_attempts: 最大尝试次数（含首次）
        backoff_base: 退避底数，等待时间 = backoff_base ** (attempt-1) 秒。
                      当传入 timeout_seq 时此参数无效，改为固定小抖动。
        timeout_seq: 每次尝试的 HTTP 超时（秒），长度应等于 max_attempts。
                     例如 [20,20,20,20,20,30,30,30,30,30] 表示前 5 次 20s 超时、
                     后 5 次 30s 超时。
        should_stop: 返回 True 表示调用方已请求中断。每次尝试前与退避等待期间
                     都会检查，命中即抛 RequestAborted，不再发起下一次请求。
        on_retry: (attempt, max_attempts, exc)。确认可重试、即将等待重试时回调。
                  挂起型故障（连接黑洞）最坏要熬 10 次 × 20-30s 才见错误，
                  没有这条回调，前端全程只能看到「思考中」。
        on_abort: 中断命中时调用，用于掐掉正在阻塞的底层连接（socket shutdown）。
        abort_client: 未传 on_abort 时用：中断命中时只掐掉本线程那条在途
                  请求的连接（不动连接池里其它连接）。

    Raises:
        最后一次尝试的异常；should_stop 命中时抛 RequestAborted。
    """
    def _check_stop() -> None:
        if should_stop is not None and should_stop():
            if on_abort is not None:
                try:
                    on_abort()
                except Exception:
                    pass
            raise RequestAborted("请求已被用户中断")

    last_exc = None
    for attempt in range(1, max_attempts + 1):
        _check_stop()
        call_kwargs = {"timeout": timeout_seq[attempt - 1]} if timeout_seq else {}
        try:
            if should_stop is None:
                return func(**call_kwargs) if call_kwargs else func()
            # 有中断信号时走可放弃调用：阻塞中的请求不再把调用方挂在超时上
            return _invoke_abortable(func, call_kwargs, should_stop,
                                     on_abort=on_abort, abort_client=abort_client)
        except RequestAborted:
            raise
        except Exception as exc:
            last_exc = exc
            if not _is_transient(exc):
                raise
            if attempt == max_attempts:
                raise
            if on_retry is not None:
                try:
                    on_retry(attempt, max_attempts, exc)
                except Exception:
                    pass
            if timeout_seq:
                wait = 0.5 + random.uniform(0, 0.5)  # 固定小抖动，超时本身已足够
            else:
                wait = backoff_base ** (attempt - 1) + random.uniform(0, 1)
            logger.debug(
                "Chat attempt %d/%d failed (transient): %s. Retrying in %.1fs...",
                attempt, max_attempts, exc, wait,
            )
            # 退避切片等待：用户点停止后 0.1s 内就能退出，不必等满退避窗口
            deadline = time.time() + wait
            while True:
                _check_stop()
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                time.sleep(min(0.1, remaining))
    raise last_exc  # type: ignore[misc]



# OpenAI 客户端
@lru_cache(maxsize=8)
def get_openai_client(api_key: Optional[str] = None,
                      base_url: Optional[str] = None,
                      timeout: float = 10.0,
                      max_retries: Optional[int] = None) -> "OpenAIClient":
    """
    获取 OpenAI 客户端实例（自动缓存，同一参数不重复创建）。

    环境变量：
        OPENAI_API_KEY
        OPENAI_BASE_URL
    """
    return OpenAIClient(api_key=api_key, base_url=base_url, timeout=timeout,
                        max_retries=max_retries)


class OpenAIClient:
    """
    OpenAI 兼容客户端（OpenAI / Groq / Together / LMDeploy / vLLM / Ollama 等）。

    兼容旧版（< 1.0）和新版（>= 1.0）openai SDK：
    - 旧版：openai.ChatCompletion.create()
    - 新版：OpenAI().chat.completions.create()

    所有参数均可通过环境变量覆盖：
        OPENAI_API_KEY
        OPENAI_BASE_URL
    """

    def __init__(self, api_key: Optional[str] = None,
                 base_url: Optional[str] = None,
                 timeout: float = 10.0,
                 max_retries: Optional[int] = None):
        self.api_key = api_key or os.getenv("OPENAI_API_KEY") or "dummy"
        self.base_url = base_url or os.getenv("OPENAI_BASE_URL") or ""
        self.timeout = timeout
        self._legacy = False
        self._client_v1 = None

        # 尝试新版 SDK (>= 1.0)
        try:
            from openai import OpenAI as _OpenAI
            extra_kwargs = {"timeout": timeout}
            if self.base_url:
                extra_kwargs["base_url"] = self.base_url
            # SDK 自带重试默认 2 次，会叠加在调用方的重试链之上；
            # 需要单次尝试的调用（如连通性检查）传 max_retries=0 关掉
            if max_retries is not None:
                extra_kwargs["max_retries"] = max_retries
            self._client_v1 = _OpenAI(api_key=self.api_key, **extra_kwargs)
        except ImportError:
            # 回退到旧版 SDK (< 1.0)
            import openai
            openai.api_key = self.api_key
            if self.base_url:
                openai.api_base = self.base_url
            self._legacy = True

    def chat(self, messages: List[Dict], tool_schemas: List[Dict],
             model: str, **kwargs) -> Any:
        """
        调用 OpenAI Chat Completions API。

        - 非流式：返回 UnifiedResponse
        - 流式 (stream=True)：返回 OpenAIStreamAdapter，迭代产出 StreamChunk
        """
        extra = {}
        for k in ("temperature", "max_tokens", "top_p", "stream", "extra_body"):
            if k in kwargs:
                extra[k] = kwargs[k]

        # 摘要等辅助调用可通过 kwargs 传 retry_timeout_seq 收敛重试（有规则兜底，
        # 快速失败优于 10 次 × 20-30s 的长重试阻塞）
        _timeout_seq = kwargs.pop("retry_timeout_seq", None) or [20.0] * 5 + [30.0] * 5
        _attempts = len(_timeout_seq)
        # 调用方（AgentLoop）传入中断探针：用户点停止后不再发起下一次重试
        _should_stop = kwargs.pop("should_stop", None)
        # 每次确认重试时回调调用方（AgentLoop 借此把「正在重试 N/M」提示给前端）
        _on_retry = kwargs.pop("on_retry", None)
        # 调用方要求「中断时连底层连接一起掐掉」：非流式请求阻塞在 recv 上，
        # 不掐 socket 后台线程要挂到读超时才退出。
        _shutdown_on_abort = kwargs.pop("shutdown_on_abort", False)
        _on_abort = (lambda: _shutdown_client_sockets(self._client_v1)) \
            if (_shutdown_on_abort and _should_stop is not None
                and self._client_v1 is not None) else None

        if self._legacy:
            import openai
            params = {"model": model, "messages": messages, **extra}
            if tool_schemas is not None and len(tool_schemas) > 0:
                params["functions"] = [f["function"] for f in tool_schemas]
                params["function_call"] = "auto"
            raw = _retry(
                lambda timeout: openai.ChatCompletion.create(**params, request_timeout=timeout),
                max_attempts=_attempts,
                timeout_seq=_timeout_seq,
                should_stop=_should_stop,
                on_retry=_on_retry,
            )
            if extra.get("stream"):
                # 迭代中若在产出任何内容前中断，用同一组参数重开流
                return OpenAIStreamAdapter(
                    raw,
                    reopen=lambda: openai.ChatCompletion.create(
                        **params, request_timeout=_timeout_seq[0]
                    ),
                    max_attempts=3,
                )
            return _openai_raw_to_unified(raw)
        else:
            chat_kwargs = {"model": model, "messages": messages, **extra}
            if tool_schemas is not None and len(tool_schemas) > 0:
                chat_kwargs["tools"] = tool_schemas
                chat_kwargs["tool_choice"] = "auto"
            if extra.get("stream"):
                # 流式默认每个 chunk 的 usage 都是 null，只有显式开启才会在末尾
                # 追加一个 choices=[] 的 usage-only chunk（实测第三方兼容端点
                # 同样遵循此约定）。压缩判定需要它作为上下文总量的精确锚点。
                chat_kwargs["stream_options"] = {"include_usage": True}
            raw = _retry(
                lambda timeout: self._client_v1.chat.completions.create(**chat_kwargs, timeout=timeout),
                max_attempts=_attempts,
                timeout_seq=_timeout_seq,
                should_stop=_should_stop,
                on_retry=_on_retry,
                on_abort=_on_abort,
                abort_client=self._client_v1,
            )
            if extra.get("stream"):
                # 迭代中若在产出任何内容前中断，用同一组参数重开流
                return OpenAIStreamAdapter(
                    raw,
                    reopen=lambda: self._client_v1.chat.completions.create(
                        **chat_kwargs, timeout=_timeout_seq[0]
                    ),
                    max_attempts=3,
                )
            return _openai_raw_to_unified(raw)



# Anthropic 客户端
@lru_cache(maxsize=8)
def get_anthropic_client(api_key: Optional[str] = None,
                         base_url: Optional[str] = None,
                         timeout: float = 10.0,
                         max_retries: Optional[int] = None) -> "AnthropicClient":
    """
    获取 Anthropic 客户端实例。

    环境变量：
        ANTHROPIC_API_KEY
        ANTHROPIC_BASE_URL
    """
    return AnthropicClient(api_key=api_key, base_url=base_url, timeout=timeout,
                           max_retries=max_retries)


class AnthropicClient:
    """
    Anthropic Messages API 客户端。

    所有参数均可通过环境变量覆盖，优先从配置拿：
        ANTHROPIC_API_KEY
    """

    def __init__(self, api_key: Optional[str] = None,
                 base_url: Optional[str] = None,
                 timeout: float = 10.0,
                 max_retries: Optional[int] = None):
        try:
            from anthropic import Anthropic
        except ImportError:
            raise ImportError("anthropic package not installed. Run: pip install anthropic")

        self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY")
        if not self.api_key:
            raise ValueError("ANTHROPIC_API_KEY not set")
        self.base_url = base_url or os.getenv("ANTHROPIC_BASE_URL")
        self.timeout = timeout
        extra_kwargs = {"timeout": timeout}
        if self.base_url:
            extra_kwargs["base_url"] = self.base_url
        # SDK 自带重试默认 2 次，会叠加在调用方的重试链之上；
        # 需要单次尝试的调用（如连通性检查）传 max_retries=0 关掉
        if max_retries is not None:
            extra_kwargs["max_retries"] = max_retries
        self._client = Anthropic(api_key=self.api_key, **extra_kwargs)

    def chat(self, messages: List[Dict], tool_schemas: List[Dict],
             model: str, **kwargs) -> Any:
        """
        调用 Anthropic Messages API。

        格式差异：
        - Anthropic 的 system 消息不在 messages 数组中，需单独提取
        - 工具结果通过 content 中的 tool_result block 表达，不是 role=tool

        - 非流式：返回 UnifiedResponse
        - 流式 (stream=True)：返回 AnthropicStreamAdapter，迭代产出 StreamChunk
        """
        system_parts: List[Dict] = []
        filtered_messages = []
        for msg in messages:
            if msg.get("role") != "system":
                filtered_messages.append(msg)
                continue
            # 多条 system 按顺序合并；content 可能是字符串或 block 数组
            # （block 数组用于 cache_control，必须原样保留）
            c = msg.get("content")
            if isinstance(c, str):
                if c.strip():
                    system_parts.append({"type": "text", "text": c})
            elif isinstance(c, list):
                for b in c:
                    if isinstance(b, str):
                        if b.strip():
                            system_parts.append({"type": "text", "text": b})
                    elif isinstance(b, dict) and b.get("type") == "text":
                        if (b.get("text") or "").strip():
                            system_parts.append(b)

        # max_tokens 收敛到模型上限：超限会被 Anthropic 直接 400
        max_tokens = _normalize_max_tokens(model, kwargs.get("max_tokens"))

        # thinking 是 Messages API 的顶层参数：从 extra_body 中提取后交给 SDK 序列化，
        # 同时规范化 budget_tokens（Anthropic 要求必填且 1024 <= budget < max_tokens）。
        extra_body = kwargs.get("extra_body")
        extra_body = dict(extra_body) if isinstance(extra_body, dict) else {}
        thinking_cfg = None
        raw_thinking = extra_body.pop("thinking", None)
        if isinstance(raw_thinking, dict):
            thinking_cfg = _normalize_thinking(raw_thinking, max_tokens)
        thinking_enabled = thinking_cfg is not None and thinking_cfg.get("type") == "enabled"

        anthropic_messages = []
        _pending_tool_results = []
        for msg in filtered_messages:
            role = msg.get("role")
            if role == "tool":
                tool_use_id = msg.get("tool_call_id") or ""
                if not tool_use_id:
                    # Anthropic 要求 tool_result 必须带 tool_use_id，缺失会被 400 拒绝
                    logger.warning("drop tool message without tool_call_id")
                    continue
                _pending_tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": msg.get("content", ""),
                    "is_error": bool(msg.get("is_error", False)),
                })
            else:
                if _pending_tool_results:
                    anthropic_messages.append({
                        "role": "user",
                        "content": _pending_tool_results,
                    })
                    _pending_tool_results = []
                if role == "assistant":
                    converted = _assistant_to_anthropic(msg, thinking_enabled=thinking_enabled)
                    if converted is not None:
                        anthropic_messages.append(converted)
                else:
                    # 只保留 role/content，丢弃 reasoning_content、tool_call_id 等
                    # OpenAI/内部私有字段（SDK 对未知字段原样透传，Anthropic 会 400）
                    sanitized = _sanitize_anthropic_message(msg)
                    if sanitized is not None:
                        anthropic_messages.append(sanitized)
        if _pending_tool_results:
            anthropic_messages.append({
                "role": "user",
                "content": _pending_tool_results,
            })

        create_kwargs = {
            "model": model,
            "messages": anthropic_messages,
            "max_tokens": max_tokens,
        }
        if system_parts:
            # 始终用 block 数组：字符串形态挂不上 cache_control，会让 prompt cache 失效。
            # 单段时也走数组，Anthropic 对两种形态等价接受。
            create_kwargs["system"] = system_parts
        if tool_schemas:
            create_kwargs["tools"] = _openai_tools_to_anthropic(tool_schemas)

        if thinking_cfg is not None:
            create_kwargs["thinking"] = thinking_cfg

        # 开启 thinking 时 Anthropic 只接受默认采样参数，传非默认值会 400
        for k in ("temperature", "top_p"):
            if k not in kwargs:
                continue
            if thinking_enabled:
                if k == "temperature" and kwargs[k] != 1:
                    logger.debug("drop temperature=%s because thinking is enabled", kwargs[k])
                elif k == "temperature":
                    create_kwargs[k] = 1
                else:
                    logger.debug("drop top_p=%s because thinking is enabled", kwargs[k])
                continue
            create_kwargs[k] = kwargs[k]

        is_stream = kwargs.get("stream", False)
        if is_stream:
            create_kwargs["stream"] = True

        # 注入 prompt cache 断点（system 末尾 + 最后一条消息末尾）。
        # 必须在所有消息/系统/工具字段定型之后、发请求之前执行。
        #
        # 一次性辅助调用（摘要压缩等）应传 disable_prompt_cache=True 跳过：
        # 这类请求的 prompt 每次唯一、永远不命中，而 Anthropic 官方缓存写入
        # 约 1.25x 单价，打点等于白付 25% 的 input 费用。
        _skip_cache = kwargs.pop("disable_prompt_cache", False)
        if not _skip_cache and prompt_cache_enabled():
            try:
                injected = _apply_anthropic_cache_control(create_kwargs)
                if injected:
                    logger.debug("anthropic prompt cache breakpoints: %d", injected)
            except Exception:
                # 打点是纯优化，任何异常都不能阻断主请求
                logger.debug("apply cache_control failed", exc_info=True)

        # 透传剩余 extra_body（如 DeepSeek 的 output_config 等扩展参数）。
        # 必须通过 SDK 的 extra_body 参数传给请求体，不能展开成顶层 kwarg，
        # 否则 reasoning_effort 等扩展字段会被当作 create() 的非法关键字参数。

        # 摘要等辅助调用可通过 kwargs 传 retry_timeout_seq 收敛重试（理由同 OpenAIClient）
        _timeout_seq = kwargs.pop("retry_timeout_seq", None) or [20.0] * 5 + [30.0] * 5
        _should_stop = kwargs.pop("should_stop", None)
        _on_retry = kwargs.pop("on_retry", None)
        # 调用方要求「中断时连底层连接一起掐掉」：非流式请求阻塞在 recv 上，
        # 不掐 socket 后台线程要挂到读超时才退出。
        _shutdown_on_abort = kwargs.pop("shutdown_on_abort", False)
        _on_abort = (lambda: _shutdown_client_sockets(self._client)) \
            if (_shutdown_on_abort and _should_stop is not None) else None
        raw = _retry(
            lambda timeout: self._client.messages.create(**create_kwargs, extra_body=extra_body, timeout=timeout),
            max_attempts=len(_timeout_seq),
            timeout_seq=_timeout_seq,
            should_stop=_should_stop,
            on_retry=_on_retry,
            on_abort=_on_abort,
            abort_client=self._client,
        )

        if is_stream:
            # 迭代中若在产出任何内容前中断，用同一组参数重开流
            return AnthropicStreamAdapter(
                raw,
                reopen=lambda: self._client.messages.create(
                    **create_kwargs, extra_body=extra_body, timeout=_timeout_seq[0]
                ),
                max_attempts=3,
            )
        return _anthropic_raw_to_unified(raw)


# 各模型族的输出 token 上限。Anthropic 对超过上限的 max_tokens 直接 400，
# 因此这里统一做 min(请求值, 上限) 收敛。
_MODEL_MAX_OUTPUT = (
    # 长前缀优先匹配。5.x 系列同步上限统一 128K（批处理 300K 需 beta 头，不在此列）
    ("claude-opus-5", 128000),
    ("claude-sonnet-5", 128000),
    ("claude-haiku-5", 128000),
    ("claude-fable-5", 128000),
    ("claude-opus-4", 32000),
    ("claude-sonnet-4", 64000),
    ("claude-haiku-4", 32000),
    ("claude-3-7-sonnet", 64000),
    ("claude-3-5-sonnet", 8192),
    ("claude-3-5-haiku", 8192),
    ("claude-3-opus", 4096),
    ("claude-3-sonnet", 4096),
    ("claude-3-haiku", 4096),
)
# 表内未收录的模型：分 default（未显式指定时实际发出的值）与 upperLimit
# （显式配置更大值时封顶）两档。default 不取上限，是因为 max_tokens 只是
# 「最多能生成多少」而非一定会用满，按上限预留会白占可用输入预算。
# 表内条目存的是 upperLimit，其 default 由 min(_DEFAULT_MAX_OUTPUT, 上限) 得出。
_DEFAULT_MAX_OUTPUT = 32000
_DEFAULT_MAX_OUTPUT_CEILING = 128000


def _model_max_output(model: str) -> int:
    """按模型名解析输出 token 上限（upperLimit）。"""
    name = (model or "").lower()
    for prefix, limit in _MODEL_MAX_OUTPUT:
        if name.startswith(prefix):
            return limit
    return _DEFAULT_MAX_OUTPUT_CEILING


def _default_max_output(model: str) -> int:
    """未显式指定 max_tokens 时实际使用的输出预算。"""
    return min(_DEFAULT_MAX_OUTPUT, _model_max_output(model))


def _normalize_max_tokens(model: str, requested) -> int:
    """把 max_tokens 收敛到模型上限内；未指定时取 default 档。"""
    limit = _model_max_output(model)
    if not isinstance(requested, int) or requested <= 0:
        return _default_max_output(model)
    if requested > limit:
        logger.debug(
            "clamp max_tokens %s -> %s for model %s", requested, limit, model
        )
        return limit
    return requested


def _normalize_thinking(cfg: Dict, max_tokens: int) -> Optional[Dict]:
    """规范化 thinking 配置。

    Anthropic 硬性约束：
    - type=enabled 时 budget_tokens 必填
    - 1024 <= budget_tokens < max_tokens
    不满足时补默认值；max_tokens 过小以致无法满足下限则放弃开启
    （返回 None），避免必然 400 的请求。
    """
    merged = dict(cfg)
    ttype = (merged.get("type") or "").lower()
    if ttype != "enabled":
        return merged or None

    try:
        max_tokens = int(max_tokens)
    except (TypeError, ValueError):
        max_tokens = 20480

    budget = merged.get("budget_tokens")
    if not isinstance(budget, int) or budget <= 0:
        budget = 4096

    # budget 必须严格小于 max_tokens，且不低于 1024
    upper = max_tokens - 1
    if upper < 1024:
        logger.warning(
            "thinking disabled: max_tokens=%s is too small (need > 1024) for budget_tokens",
            max_tokens,
        )
        return None
    budget = max(1024, min(budget, upper))
    merged["budget_tokens"] = budget
    return merged


def _sanitize_anthropic_message(msg: Dict) -> Optional[Dict]:
    """把内部/OpenAI 风格消息裁剪为 Anthropic 合法结构。

    只保留 role 与 content，避免 reasoning_content / tool_calls / tool_call_id
    等私有字段被 SDK 原样透传进请求体（Anthropic 对未知字段返回 400）。
    空内容消息（Anthropic 会以 text block 不能为空拒绝）直接丢弃。
    """
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return None

    content = msg.get("content", "")
    if isinstance(content, str):
        if not content.strip():
            return None
        return {"role": role, "content": [{"type": "text", "text": content}]}
    if isinstance(content, list):
        blocks = [
            b for b in content
            if isinstance(b, dict) and b.get("type")
        ]
        if not blocks:
            return None
        return {"role": role, "content": blocks}
    return None


def _openai_tools_to_anthropic(tool_schemas: List[Dict]) -> List[Dict]:
    """OpenAI 工具格式 → Anthropic 工具格式"""
    result = []
    for ts in tool_schemas:
        fn = ts.get("function", ts)
        anthro = {
            "name": fn.get("name", ""),
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters", fn.get("input_schema", {})),
        }
        result.append(anthro)
    return result


# prompt cache 断点
# Anthropic 的 prompt cache 是显式 opt-in：请求里不标 cache_control 就不缓存，
# 每轮把 system prompt + tools + 全部历史按原价重算。Jify 的固定前缀
# （system ~6K 字符 + 21 个工具 schema ~12K 字符）远超最小可缓存长度，
# 不打点等于持续付费却拿不到任何折扣。
#
# 断点布局（共 2 个，留 2 个余量）：
#   1) system 最后一个 block —— tools 排在其前缀里，一并被覆盖，故 tools 不打点
#   2) 最后一条消息的最后一个 block —— 覆盖到当前轮，下一轮转为历史即命中
# thinking / redacted_thinking 块上不能打点：
# 带签名的思考块要原样回传，附挂字段会让校验失败。
#
# 官方 api.anthropic.com 必须打点才生效。走中转（deepseek / ark / qianwen 等）
# 时这些标记要么被服务端用来决定缓存边界、要么作为未知字段丢弃，实测均不报错。
_MAX_CACHE_BREAKPOINTS = 4
_CACHE_UNSTAMPABLE_TYPES = ("thinking", "redacted_thinking")


def prompt_cache_enabled() -> bool:
    """prompt cache 断点注入开关，默认开启。

    环境变量 JIFY_DISABLE_PROMPT_CACHE=1 可关闭，用于个别中转对
    cache_control 字段处理异常时的兜底。
    """
    return os.getenv("JIFY_DISABLE_PROMPT_CACHE", "").strip().lower() not in (
        "1", "true", "yes", "on"
    )


def _cache_ttl() -> Optional[str]:
    """缓存存活时间。默认不显式指定（服务端 5m）；设 1h 可覆盖长任务间隙。"""
    ttl = os.getenv("JIFY_PROMPT_CACHE_TTL", "").strip().lower()
    return ttl if ttl in ("5m", "1h") else None


def _cache_marker(ttl: Optional[str]) -> Dict[str, str]:
    marker: Dict[str, str] = {"type": "ephemeral"}
    if ttl:
        marker["ttl"] = ttl
    return marker


def _apply_anthropic_cache_control(create_kwargs: Dict) -> int:
    """给 Messages API 请求注入 prompt cache 断点，返回实际注入数量（原地修改**

    create_kwargs **，但不触碰调用方传入的 block 对象**）。

    只打 2 个断点：system 末尾 + 最后一条消息末尾。tools 不打点，因为
    Anthropic 的缓存前缀按 tools → system → messages 顺序累积，system 上的
    断点天然把 tools 一起覆盖。

    无副作用很重要：`_sanitize_anthropic_message` 处理 block 数组时保留的是
    原始 dict 引用（`[b for b in content if ...]`），若原地修改最后一个 block，
    会把 cache_control 写回调用方的 message 对象，进而污染 agent 的历史消息
    （被压缩摘要化、序列化进数据库）。因此这里一律「复制列表 + 复制目标 block」
    后再打点。
    """
    marker = _cache_marker(_cache_ttl())
    # 全程只读一份 ttl 决定，避免中途变化导致同一次请求出现混合 TTL
    injected = 0

    # 1) system 末尾
    system = create_kwargs.get("system")
    if isinstance(system, str):
        if system.strip():
            system = [{"type": "text", "text": system}]
            create_kwargs["system"] = system
        else:
            system = None
    if isinstance(system, list) and system:
        last = system[-1]
        if isinstance(last, dict) and isinstance(last.get("text"), str) and last["text"].strip():
            new_system = list(system)
            new_system[-1] = {**last, "cache_control": dict(marker)}
            create_kwargs["system"] = new_system
            injected += 1

    # 2) 最后一条消息（从后往前找第一个可打点的块）
    if injected < _MAX_CACHE_BREAKPOINTS:
        messages = create_kwargs.get("messages")
        if isinstance(messages, list) and messages:
            for idx in range(len(messages) - 1, -1, -1):
                msg = messages[idx]
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                if isinstance(content, str):
                    if not content.strip():
                        continue
                    content = [{"type": "text", "text": content}]
                if not isinstance(content, list) or not content:
                    continue
                last = content[-1]
                if not isinstance(last, dict):
                    continue
                if last.get("type") in _CACHE_UNSTAMPABLE_TYPES:
                    continue
                # 空文本块打点会被 API 以 "text content blocks must be non-empty" 拒绝
                if last.get("type") == "text" and not (last.get("text") or "").strip():
                    continue
                new_content = list(content)
                new_content[-1] = {**last, "cache_control": dict(marker)}
                new_msg = dict(msg)
                new_msg["content"] = new_content
                new_messages = list(messages)
                new_messages[idx] = new_msg
                create_kwargs["messages"] = new_messages
                injected += 1
                break

    return injected


def _thinking_blocks_to_anthropic(msg: Dict) -> List[Dict]:
    """把消息里的 thinking 块列表转为 Anthropic content block。

    支持 interleaved thinking（一轮多个 thinking 块）：
    - thinking_blocks 为有序列表，逐块原样回传
    - 缺 signature 的 thinking 块会被 Anthropic 判为非法，跳过不传
    兼容旧字段 thinking_signature / thinking_redacted（单块）。
    """
    raw_blocks = msg.get("thinking_blocks") or []
    if not raw_blocks:
        # 兼容旧形态
        redacted = msg.get("thinking_redacted") or ""
        signature = msg.get("thinking_signature") or ""
        reasoning = msg.get("reasoning_content")
        if redacted:
            raw_blocks = [{"type": "redacted_thinking", "data": redacted}]
        elif signature and reasoning is not None:
            raw_blocks = [{
                "type": "thinking",
                "thinking": reasoning,
                "signature": signature,
            }]
        else:
            raw_blocks = []

    result = []
    for b in raw_blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type")
        if btype == "redacted_thinking":
            data = b.get("data") or ""
            if data:
                result.append({"type": "redacted_thinking", "data": data})
        elif btype == "thinking":
            signature = b.get("signature") or ""
            text = b.get("thinking")
            if signature and text is not None:
                result.append({
                    "type": "thinking",
                    "thinking": text,
                    "signature": signature,
                })
    return result


def _assistant_to_anthropic(msg: Dict, thinking_enabled: bool = False) -> Optional[Dict]:
    """把内部/OpenAI 格式的 assistant 消息转为 Anthropic content block 格式。

    开启扩展思考时，thinking / redacted_thinking block 必须原样置顶回传，
    否则带 tool_use 的历史会在下一轮被 Anthropic 以
    "Expected thinking or redacted_thinking block" 拒绝。
    """
    content = msg.get("content", "") or ""
    tool_calls = msg.get("tool_calls") or []
    blocks = []

    if thinking_enabled:
        blocks.extend(_thinking_blocks_to_anthropic(msg))

    if content:
        blocks.append({"type": "text", "text": content})
    for tc in tool_calls:
        fn = tc.get("function", {})
        args_str = fn.get("arguments", "{}")
        try:
            args = json.loads(args_str) if isinstance(args_str, str) else args_str
        except (json.JSONDecodeError, TypeError):
            args = {}
        blocks.append({
            "type": "tool_use",
            "id": tc.get("id", ""),
            "name": fn.get("name", ""),
            "input": args,
        })
    if not blocks:
        return None
    return {"role": "assistant", "content": blocks}



# 原始响应 → UnifiedResponse 转换
def _openai_raw_to_unified(raw) -> UnifiedResponse:
    content = ""
    tool_calls = []
    thinking = ""
    if hasattr(raw, "choices") and raw.choices:
        choice = raw.choices[0]
        content = choice.message.content or ""
        thinking = (getattr(choice.message, "reasoning_content", None) or
                    getattr(choice.message, "reasoning", None) or "")
        if not thinking:
            msg_extra = getattr(choice.message, "model_extra", None) or {}
            thinking = msg_extra.get("reasoning_content") or msg_extra.get("reasoning") or ""
        if choice.message.tool_calls:
            for tc in choice.message.tool_calls:
                tool_calls.append({
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                })
    resp = UnifiedResponse(
        content=content,
        thinking=thinking,
        tool_calls=tool_calls,
        model=getattr(raw, "model", ""),
    )
    usage = getattr(raw, "usage", None)
    if usage is not None:
        resp.input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        resp.output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    return resp


def _anthropic_raw_to_unified(raw) -> UnifiedResponse:
    content_parts = []
    tool_calls = []
    thinking = ""
    thinking_blocks: List[Dict] = []
    for block in getattr(raw, "content", []) or []:
        t = getattr(block, "type", "")
        if t == "text":
            content_parts.append(getattr(block, "text", "") or "")
        elif t == "tool_use":
            args = getattr(block, "input", {}) or {}
            tool_calls.append({
                "id": getattr(block, "id", "") or "",
                "type": "function",
                "function": {
                    "name": getattr(block, "name", "") or "",
                    "arguments": json.dumps(args) if not isinstance(args, str) else args,
                },
            })
        elif t == "thinking":
            text = getattr(block, "thinking", "") or ""
            thinking += text
            thinking_blocks.append({
                "type": "thinking",
                "thinking": text,
                "signature": getattr(block, "signature", "") or "",
            })
        elif t == "redacted_thinking":
            thinking_blocks.append({
                "type": "redacted_thinking",
                "data": getattr(block, "data", "") or "",
            })
    resp = UnifiedResponse(
        content="\n".join(content_parts),
        thinking=thinking,
        tool_calls=tool_calls,
        model=getattr(raw, "model", ""),
    )
    resp.thinking_blocks = thinking_blocks
    usage = getattr(raw, "usage", None)
    if usage is not None:
        # 同流式口径：input_tokens 不含缓存命中/写入，需加回缓存字段
        resp.input_tokens = (int(getattr(usage, "input_tokens", 0) or 0)
                             + int(getattr(usage, "cache_read_input_tokens", 0) or 0)
                             + int(getattr(usage, "cache_creation_input_tokens", 0) or 0))
        resp.output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    return resp



# 工厂函数（统一入口，线程安全）
@lru_cache(maxsize=4)
def get_model_client(provider: str,
                     api_key: Optional[str] = None,
                     base_url: Optional[str] = None,
                     timeout: float = 10.0,
                     max_retries: Optional[int] = None) -> Any:
    """
    统一工厂函数，根据 provider 返回对应客户端实例。

    Args:
        provider: "openai" | "anthropic" | "groq" | "together" | "vllm" 等
                  OpenAI 兼容的都传 "openai"
        api_key: API Key，可通过环境变量覆盖
        base_url: 自定义端点（仅 OpenAI 路径）
        timeout: 请求超时（秒）

    Returns:
        客户端实例，支持 .chat() 方法
    """
    provider = provider.lower().strip()

    if provider in ("openai", "groq", "together", "vllm", "lmdeploy", "ollama", "local"):
        return get_openai_client(api_key=api_key, base_url=base_url, timeout=timeout,
                                 max_retries=max_retries)
    elif provider in ("anthropic", "claude"):
        return get_anthropic_client(api_key=api_key, base_url=base_url, timeout=timeout,
                                    max_retries=max_retries)
    else:
        raise ValueError(f"Unknown provider: {provider!r}. "
                         f"Supported: openai, anthropic, groq, together, vllm, lmdeploy, ollama, local")
