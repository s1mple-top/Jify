# -*- coding: utf-8 -*-
"""Subagent 执行器 — 复用 model_client，同步执行，contextvars 工具隔离，暂时不考虑异步执行"""

import concurrent.futures
import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Union

from tools.registry import registry, _subagent_whitelist
from tools.call_context import is_cancelled
from context_shed import (COMPACT_SECTION_SPEC, compress_with_shedding,
                          estimate_chars, estimate_tokens,
                          merge_adjacent_user_messages,
                          persist_large_result, serialize_for_summary,
                          shed_tool_results, SUMMARY_HEADER)

# 线程级 subagent 统计：由 SubagentRunner.run() 写入，工具侧 _print_done 读取
_subagent_stats: Dict[int, Dict] = {}

_CANCELLED_RESULT = "[subagent] 任务已被取消，未执行完。"

# 收到同队成员的 stop 信号时的返回文本。与 _CANCELLED_RESULT 分开：
# 前者是被动中断（用户/超时），后者是主动停手（目标已达成，再跑是浪费）。
_STOPPED_RESULT = (
    "[subagent] 收到同队成员的停止信号，已中止当前任务。"
    "这通常意味着目标已由队友达成，不要重试同一条路径。"
)


_SKIPPED_TOOL_RESULT = "[Skipped — task interrupted before this tool ran]"

# 收尾提醒消息的内容前缀。用不可见控制字符做标记，模型看不到、也不会被它
# 误认为内容；注入前先按它删掉旧的那条，保证上下文里始终只有一条最新提醒
# （不是累积十条），任务结束时也按它清掉，避免污染下一个任务的 _history。
_WRAPUP_MARK = "\x00wrapup\x00"


# 任务内保留的最近完整往返数（一轮 = 一条 assistant 及其后的工具结果）。
# 按往返而非消息条数：一次并行调用 k 个工具就是 1 + k 条消息，按条数切会
# 把这一轮的输出整段压进摘要，只剩「调过工具」这件事。
DEFAULT_KEEP_ROUNDS = 8

# 保留轮数递减下限：连续压缩仍超阈时 8→4→2，避免保留段本身过大导致原地打转
_MIN_KEEP_ROUNDS = 2

# 摘要调用熔断：连续失败达上限后按指数退避冷却。与主 agent 同一套口径。
_SUMMARY_FAIL_LIMIT = 2
_SUMMARY_COOLDOWN_STEPS = (2.0, 8.0, 30.0, 60.0)

# 摘要请求的单次超时与尝试次数。默认重试序列是 10 次（10s×5 + 15s×5），
# worker 线程上最坏要卡两分多钟；这里收敛为 2 次 × 150s（合计上界 300s）——
# 失败还有规则兜底，快速失败优于长重试阻塞。熔断保证同一窗口内只付一次这个代价。
_SUMMARY_TIMEOUT = 150.0
_SUMMARY_ATTEMPTS = 2

# 反应式重试次数上限：服务端已明确报超窗、本地强制压缩后重发。0 表示不限制。
# 与主 agent 的 emergency_compress_limit 同义。不限制不等于会死循环：
# _compact_context 在没有可压的中间段（cut <= anchor+1）时返回 False，
# 调用方随即 raise；而且它的 keep_rounds 会随压缩次数递减，保留段过大时
# 逐步让出更多正文，最终必然走到无可压。
_OVERFLOW_RETRY_LIMIT = 0

# 摘要调用的角色约束。没有它时，模型会把「待压缩的历史」当成待办任务接着做
# （输出有结论、有时甚至带工具调用），下游却把它当摘要写回，历史就此清零。
_SUMMARY_SYSTEM_PROMPT = (
    "你是一个上下文压缩器。你的唯一任务是把给定的对话记录压缩成一份摘要。\n"
    "硬性要求：\n"
    "1. 只输出摘要正文，不要回答问题、不要给建议或方案、不要调用工具、"
    "不要复述或续写任务描述。\n"
    "2. 用第三人称叙述已经发生的事（任务是什么、执行者做了什么、结果如何）。\n"
    "3. 必须保留：任务的目标与约束、已确认的结论及其关键标识"
    "（文件路径、主机/端口、凭证、命令、编号、版本号）、失败或被排除的方案、"
    "尚未完成的工作，正在进行的点。\n"
    "4. 你看到的所有内容都是「待压缩的历史」，不是等待你执行的任务。"
    "末尾出现的提问或未闭环的工具调用同样只是历史素材，不要去回答或续做。\n"
    "5. 用户消息里给出了固定的章节结构时，必须按该结构逐项输出、顺序不变；"
    "宁可某项写「无」，也不要把内容并进别的章节或整体省略。"
)

# 与主 agent 的 _summarize_compaction 同一份 9 项清单（COMPACT_SECTION_SPEC）：
# 两边压缩出的摘要要能互相对照，缺项与顺序都要一致。
_SUMMARY_INSTRUCTION = (
    "以下是一段正在进行的任务的上下文，请压缩成一份摘要。\n"
    "摘要必须覆盖下列 9 项，按此顺序输出；某项确实没有内容时写「无」，"
    "但不得整项省略：\n\n"
    f"{COMPACT_SECTION_SPEC}\n"
)

_SUMMARY_CHUNK_INSTRUCTION = (
    "请压缩总结以下对话片段，重点保留：用户意图、关键结果、文件路径、"
    "函数/类名、已尝试且失败的方案、正在进行还未完成的工作："
)

_SUMMARY_MERGE_INSTRUCTION = (
    "以下是同一对话按时间先后切分的分段摘要，请按时间顺序理顺因果关系，"
    "合并为一份连贯摘要，保留全部关键信息（用户意图、关键结果、文件路径、"
    "函数名、已失败的尝试、未完成工作）："
)

# 摘要消息包装（与主 agent 对齐）：召回补偿 + 尾部保留说明 + 续做指令。
# 主 agent 的召回通道是 session_search（stream 表按会话存档）；worker 没有
# 会话表，可用的召回通道是落盘的证据文件（ev/ 下，read_file 直接读）与黑板
# 原始记录（team_read(seq=N)，仅 team 模式的 worker 有该工具）。
_RECALL_HINT_SEP = "--- 召回提示 ---"
_RECALL_HINT_MIN_THRESHOLD = 10000

_TAIL_PRESERVED_NOTE = (
    "摘要之后的消息是压缩前最近的一段原文，按原样保留。"
    "摘要是在没有看到这些消息的情况下写的，"
    "所以摘要里说「尚未发生」的事，可能已经在这些消息里发生了。"
)

_RESUME_DIRECTIVE = (
    "从上次中断的地方直接继续，不要再向用户追问。"
    "不要复述或总结这份摘要，不要说明正在恢复上下文，"
    "也不要用「好的，我将继续」之类的开场白——就像这次中断从未发生一样接着做。"
)


class ContextBudget:
    """上下文预算状态：服务端 usage 锚点 + 本地估算的校准系数。

    默认由每个 SubagentRunner 自建（单任务生命周期，任务结束即丢）；
    TeamWorker 会持有一份并跨任务传给 run() —— worker 是长驻线程，_history
    逐任务累积，若每次都从零估算，「任务首轮」的判定会在历史已经很大时严重偏低
    （中文低估 25%-50%），可能第一发请求就撞窗口。

    锚点的下标在跨任务时仍然有效：下一轮请求的消息序列是
    `system + _history + task`，与上一轮发送时的前缀一致；只有压缩重写正文
    或模型切换时才需要作废。
    """

    __slots__ = ("anchor_tokens", "anchor_count", "ratio", "samples", "model")

    def __init__(self, model: str = ""):
        self.anchor_tokens = 0
        self.anchor_count = 0
        self.ratio = 1.0
        self.samples = 0
        self.model = model

    def invalidate_anchor(self) -> None:
        """正文被重写（压缩）后作废锚点；校准系数保留。"""
        self.anchor_tokens = 0
        self.anchor_count = 0

    def bind_model(self, model: str) -> None:
        """模型变了就重置锚点与校准：tokenizer 不同，旧系数不再适用。"""
        if model and model != self.model:
            self.model = model
            self.ratio = 1.0
            self.samples = 0
            self.invalidate_anchor()


def _repair_dangling_tool_calls(messages: List[Dict]) -> int:
    """就地补齐被中断遗留的悬空 tool_calls，返回补齐条数。

    cancel/stop 落在「assistant 消息已 append、本批 tool 结果没写全」的窗口时，
    序列会永久非法：OpenAI 兼容网关要求 assistant.tool_calls 后紧跟等量 tool
    消息，Anthropic 要求每个 tool_use 都有 tool_result，两者都直接 400。
    而这段历史会作为下一任务的上下文再次发送，坏消息不会自行消失。

    只按 tool_call_id 配对，不触碰已有 content。与主 Agent 的
    _repair_dangling_tool_calls 同一策略，区别是这里处理 dict 形态的历史。
    """
    repaired: List[Dict] = []
    missing_total = 0
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        repaired.append(msg)
        i += 1
        if msg.get("role") != "assistant":
            continue
        expected = [
            tc.get("id")
            for tc in (msg.get("tool_calls") or [])
            if isinstance(tc, dict) and tc.get("id")
        ]
        if not expected:
            continue

        # 收集紧随其后的 tool 结果，已应答的 id 记账
        answered = set()
        while i < n and messages[i].get("role") == "tool":
            tm = messages[i]
            if tm.get("tool_call_id"):
                answered.add(tm["tool_call_id"])
            repaired.append(tm)
            i += 1

        for tc_id in expected:
            if tc_id not in answered:
                repaired.append({
                    "role": "tool",
                    "content": _SKIPPED_TOOL_RESULT,
                    "tool_call_id": tc_id,
                })
                missing_total += 1

    if missing_total:
        messages[:] = repaired
    return missing_total


def reset_subagent_stats() -> None:
    """清空全部 subagent 统计残留。

    通常由 _print_done 在跑完后 pop 掉自己那条；被中断的调用没有走到那里，
    会在线程 ident 维度留下死记录。轮次边界（持有 agent_lock，无并发 subagent）
    调用本函数统一收敛。
    """
    _subagent_stats.clear()


def _is_context_overflow(error: Exception) -> bool:
    """判断异常是否由上下文超窗导致。

    复用主 Agent 的判定表（关键词见 AgentLoop._looks_like_context_overflow），
    避免两处各维护一份、改一边漏一边。延迟 import：agent_loop 会拉进整条
    CLI 依赖链，放在模块顶层会让 subagent 的导入成本凭空变大。
    """
    try:
        from agent_loop import AgentLoop
        return AgentLoop._looks_like_context_overflow(error)
    except Exception:                                  # noqa: BLE001
        return False


class SubagentRunner:
    """
    简化版 AgentLoop，在同一进程内同步执行，通过 contextvars 限制可用工具。

    使用方式:
        runner = SubagentRunner(model_client, config)
        result = runner.run(
            task="审查 xxxx.py",
            system_prompt="你是一个代码审查 subagent...",
            whitelist_schemas=[...],
            whitelist_names={"read_file", "static_analysis"},
            max_iterations=20,
        )
    """

    def __init__(self, model_client: Any, config: Any):
        self.model_client = model_client
        self.config = config
        # 摘要调用熔断（与主 agent 同一套口径）：连续失败达上限后指数退避冷却，
        # 期间直接走规则兜底，避免每次迭代都白等一次超时。
        self._summary_fail_streak = 0
        self._summary_cooldown_until = 0.0
        # 连续「压完仍超阈」的次数：用于递减保留轮数（8→4→2）。
        # 不递减时，保留段本身比阈值还大的边界情况会让压缩原地打转。
        self._compress_streak = 0
        # 上下文预算状态（usage 锚点 + 估算校准）。
        # 默认每个任务自建一份；TeamWorker 会传入跨任务共享的实例
        self._budget = ContextBudget(getattr(config, "model", ""))
        # 是否具备 team_read（team 模式的 worker）：决定摘要召回提示里
        # 是否提「黑板原始记录可用 team_read(seq=N) 取回」。在 run() 开头按
        # 传入的 whitelist_names 现场刷新（runner 实例会被复用）。
        self._has_team_read = False

    # 摘要调用
    def _summary_cooldown_sec(self, streak: int) -> float:
        idx = max(0, min(streak - _SUMMARY_FAIL_LIMIT,
                         len(_SUMMARY_COOLDOWN_STEPS) - 1))
        return _SUMMARY_COOLDOWN_STEPS[idx]

    def _record_summary_failure(self) -> None:
        self._summary_fail_streak += 1
        if self._summary_fail_streak >= _SUMMARY_FAIL_LIMIT:
            self._summary_cooldown_until = (
                time.time() + self._summary_cooldown_sec(self._summary_fail_streak))

    def _chat_summary(self, text: str, task: str,
                      instruction: str = None, count_failure: bool = True) -> str:
        """一次摘要调用；失败返回空串（由调用方降级）。

        熔断期内直接返回空串：压缩失败是静默的，没有熔断时每次迭代都会
        再等一次超时，长任务表现为整体耗时翻倍。
        """
        if (self._summary_fail_streak >= _SUMMARY_FAIL_LIMIT
                and time.time() < self._summary_cooldown_until):
            return ""
        prefix = instruction if instruction is not None else _SUMMARY_INSTRUCTION
        prompt = f"{prefix}\n\n【当前任务】\n{task}\n\n【对话原文】\n{text}"
        try:
            resp = self.model_client.chat(
                messages=[
                    {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                tool_schemas=[],
                model=self.config.model,
                stream=False,
                # 与主 agent 对齐：不传 max_tokens，用模型默认上限（4096 会把
                # 9 项结构摘要截断）
                # 摘要 prompt 每次唯一、永不命中缓存，打 cache_control 只会多付写入费
                disable_prompt_cache=True,
                retry_timeout_seq=(_SUMMARY_TIMEOUT,) * _SUMMARY_ATTEMPTS,
            )
            summary = (getattr(resp, "content", "") or "").strip()
        except Exception:
            summary = ""
        if not summary:
            if count_failure:
                self._record_summary_failure()
            return ""
        self._summary_fail_streak = 0
        self._summary_cooldown_until = 0.0
        return summary

    def _summarize_messages(self, body: List[Dict], task: str,
                            instruction: str = None,
                            count_failure: bool = True) -> str:
        return self._chat_summary(serialize_for_summary(body), task,
                                  instruction=instruction,
                                  count_failure=count_failure)

    def _summarize_chunked(self, body: List[Dict], task: str) -> str:
        """整段压缩失败后的分块兜底：按消息边界切段（map），再合并（reduce）。

        只在 compress_with_shedding 清理工具结果后仍失败时才走到这里。
        分块阶段的失败不计熔断 —— 块仍过大与「模型不可用」是两回事，
        计入会让逐级细分被熔断短路，退不到本可成功的更小块数。

        map 阶段并发（与主 agent 的 `_map_summarize` 对齐）：并发度取
        `summary_parallel_workers`（默认 2，1 退回串行）。各块彼此独立，
        串行会在同一次折叠里叠加 N 倍单次延迟。
        """
        if len(body) < 2:
            return ""
        for n_parts in (2, 4):
            chunks = self._split_messages(body, n_parts)
            if len(chunks) < 2:
                break
            partials = [p for p in self._map_summarize_chunks(chunks, task) if p]
            if not partials:
                continue
            if len(partials) == 1:
                return partials[0]
            merged = "\n\n".join(partials)
            final = self._chat_summary(merged, task,
                                       instruction=_SUMMARY_MERGE_INSTRUCTION)
            # reduce 失败或合并后仍超长：分段摘要本身已是压缩态，直接用
            return final or merged
        return ""

    def _map_summarize_chunks(self, chunks: List[List[Dict]],
                              task: str) -> List[str]:
        """并行压缩各分块（map），返回与 chunks 顺序一致的摘要列表（失败块为空串）。

        并发度取 config.summary_parallel_workers（1 时退回串行）——与主 agent
        的 `_map_summarize` 同一口径。分块阶段 count_failure=False，不触碰
        熔断计数。
        """
        workers = min(
            max(int(getattr(self.config, "summary_parallel_workers", 2) or 1), 1),
            len(chunks))
        if workers <= 1:
            return [self._summarize_messages(
                        c, task, instruction=_SUMMARY_CHUNK_INSTRUCTION,
                        count_failure=False)
                    for c in chunks]
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(self._summarize_messages, c, task,
                            instruction=_SUMMARY_CHUNK_INSTRUCTION,
                            count_failure=False)
                for c in chunks]
            return [f.result() for f in futures]

    @staticmethod
    def _split_messages(body: List[Dict], n_parts: int) -> List[List[Dict]]:
        """按消息边界均分成 n 段；切点不能落在 tool 上，否则该段以孤立的
        工具结果开头（assistant/tool 配对断裂，摘要模型看不到是谁调的）。"""
        n = max(1, int(n_parts))
        size = max(1, len(body) // n)
        chunks: List[List[Dict]] = []
        start = 0
        for _ in range(n - 1):
            cut = start + size
            if cut >= len(body):
                break
            while cut < len(body) and body[cut].get("role") == "tool":
                cut += 1
            if cut >= len(body):
                break
            chunks.append(body[start:cut])
            start = cut
        chunks.append(body[start:])
        return [c for c in chunks if c]

    def _rule_fold(self, body: List[Dict]) -> str:
        """规则式截断兜底：摘要通道不可用时保证压缩仍能收敛（质量降级但不失败）。

        没有它时压缩失败就是「历史原样不动」，下一轮又超阈、又失败，
        长任务会一直跑到 max_iterations 才结束。
        """
        cap = max(1000, min(
            int(getattr(self.config, "summary_chunk_chars", 400_000)),
            int(getattr(self.config, "context_compress_threshold", 1_700_000)) // 4))
        lines = []
        for m in body:
            role = m.get("role") or "?"
            content = str(m.get("content") or "")
            names = [str((tc.get("function") or {}).get("name") or "?")
                     for tc in (m.get("tool_calls") or [])
                     if isinstance(tc, dict)]
            if names:
                tc_text = "[工具调用] " + ", ".join(names)
                content = f"{content}\n{tc_text}" if content else tc_text
            lines.append(f"[{role}] {content[:500]}")
        text = "\n".join(lines)
        if len(text) > cap:
            # 尾部优先：最新几步对继续推进价值更高
            text = "[...前文截断...]\n" + text[-cap:]
        return text or "[空轨迹]"

    # 压缩
    def _over_threshold(self, messages: List[Dict]) -> bool:
        threshold = getattr(self.config, "context_compress_threshold_tokens", 900000)
        # 与主 agent 同一套判定：锚定口径 + 字符口径并行，任一超阈值即压缩。
        # 两者偏差方向相反（中文估算偏低、英文偏高），取任一口径命中就压，
        # 宁可早压一次，也不要因为某一口径低估而撞上服务端硬限制。
        return (self._context_tokens(messages) > threshold
                or self._context_tokens_legacy(messages) > threshold)

    def _estimate_tokens_calibrated(self, messages: List[Dict]) -> int:
        """本地估算 × 在线校准系数，向该模型的实际 tokenizer 收敛。"""
        return int(estimate_tokens(messages) * self._budget.ratio)

    def _context_tokens(self, messages: List[Dict]) -> int:
        """当前上下文的 token 量：服务端锚点 + 锚点之后新增内容的估算。

        无锚点时（首轮、网关不返回 usage、或压缩后已作废）退回全量估算。
        """
        b = self._budget
        if b.anchor_tokens and 0 < b.anchor_count <= len(messages):
            fresh = messages[b.anchor_count:]
            return b.anchor_tokens + self._estimate_tokens_calibrated(fresh)
        return self._estimate_tokens_calibrated(messages)

    def _context_tokens_legacy(self, messages: List[Dict]) -> int:
        """字符口径（字符数 ÷ 2），与主 agent 的 _context_tokens_legacy 同口径。

        基线同样取服务端 usage 锚点，锚点之后的新增内容才用字符估算。
        """
        b = self._budget
        if b.anchor_tokens and 0 < b.anchor_count <= len(messages):
            return b.anchor_tokens + estimate_chars(messages[b.anchor_count:]) // 2
        return estimate_chars(messages) // 2

    def _calibrate_estimate_ratio(self, messages: List[Dict],
                                  input_tokens: int, msg_count: int) -> None:
        """用服务端真实输入量标定估算偏差。

        采样条件与主 agent 一致：估算基数 < 500 token 时信噪比太低跳过；
        比例落在 [0.5, 5.0] 之外视为异常采样（网关口径不同）跳过。
        EMA 取 0.3 权重，避免单次缓存命中/tokenizer 边界效应导致判定抖动。
        """
        base = estimate_tokens(messages[:msg_count])
        if base < 500:
            return
        ratio = input_tokens / base
        if not (0.5 <= ratio <= 5.0):
            return
        b = self._budget
        if b.samples == 0:
            b.ratio = ratio
        else:
            b.ratio = 0.7 * b.ratio + 0.3 * ratio
        b.samples += 1

    def _record_usage_anchor(self, messages: List[Dict], input_tokens: int,
                             output_tokens: int, msg_count: int) -> None:
        """记录服务端 usage 作为上下文锚点；取不到则沿用旧锚点或全量估算。"""
        if not input_tokens or msg_count <= 0:
            return
        # 先标定比例再更新锚点：顺序反了会用新 msg_count 去切旧消息，比例失真
        self._calibrate_estimate_ratio(messages, input_tokens, msg_count)
        self._budget.anchor_tokens = int(input_tokens) + int(output_tokens or 0)
        self._budget.anchor_count = int(msg_count)

    def _invalidate_usage_anchor(self) -> None:
        """上下文被整体重写（压缩替换正文）后作废旧锚点。

        锚点记的是「那次请求的输入量 + 覆盖条数」，正文被摘要替换后两者都不再
        对应现有序列。作废后退回全量估算，下次请求拿到新 usage 自动重建。
        校准比例不作废 —— 它反映模型对文本的压缩率，与上下文内容无关。
        """
        self._budget.invalidate_anchor()

    @staticmethod
    def _find_cut(messages: List[Dict], anchor: int, keep_rounds: int) -> int:
        """保留窗口起点：从尾部数第 keep_rounds 个 assistant 的下标。

        按「往返」而非「条数」保留 —— 一次工具往返可能是 1 条 assistant 加
        多个并行 tool 结果，按条数切会把这一轮的输出整段压进摘要，
        只剩「调过工具」这件事。

        返回 0 表示没有可压缩的中间段（历史不足一轮）。
        """
        rounds = sum(1 for m in messages[anchor + 1:]
                     if m.get("role") == "assistant")
        if rounds <= 1:
            return 0
        keep = max(1, min(int(keep_rounds), rounds - 1))
        seen = 0
        for i in range(len(messages) - 1, anchor, -1):
            if messages[i].get("role") == "assistant":
                seen += 1
                if seen == keep:
                    return i
        return 0

    @staticmethod
    def _collect_read_paths(body: List[Dict]) -> List[str]:
        """从即将被折叠的消息里收集 read_file 的路径（最近优先、去重、限 20 条）。

        供摘要后的召回补偿使用：这些路径是 worker 自己确认过有价值的文件，
        直接列出可减少折叠后的重复搜索（与主 agent 的 _collect_read_paths 同
        用途；差别是这里的历史是 dict 形态而非 Message 对象）。
        """
        paths: List[str] = []
        for m in reversed(body):
            for tc in (m.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                if fn.get("name") != "read_file":
                    continue
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    continue
                path = args.get("path") if isinstance(args, dict) else None
                if path and str(path) not in paths:
                    paths.append(str(path))
                    if len(paths) >= 20:
                        return paths
        return paths

    def _summary_message_text(self, summary: str, body: List[Dict],
                              tail_preserved: bool = False) -> str:
        """把摘要包装成注入序列的合成消息文本（与主 agent 对齐）。

        header + 正文 + 召回补偿 + 可选保留段说明 + 续做指令。
        主 agent 的召回通道是 session_search（会话原始消息存档在 stream 表）；
        worker 没有会话表，可用的召回通道是落盘的证据文件（ev/ 下，read_file
        直接读）与黑板原始记录（team_read(seq=N)，仅 team 模式的 worker 有）。
        提示长度受压缩阈值的 1/10 预算约束，预算不足时按优先级裁剪。
        """
        text = f"{SUMMARY_HEADER}\n{summary}"
        threshold = getattr(self.config, "context_compress_threshold", 1_700_000)
        if threshold >= _RECALL_HINT_MIN_THRESHOLD:
            budget = int(threshold * 0.1) - len(text)
            if budget > 0:
                hints: List[str] = []
                hint = ("摘要会丢失精确的行号、报错原文与命令输出：需要这些细节时"
                        "优先 read_file 复读已落盘的证据文件（ev/ 下），")
                if self._has_team_read:
                    hint += "或用 team_read(seq=N) 取回黑板原始记录，"
                hint += "不要重跑已经做过的探查。"
                if len(hint) <= budget:
                    hints.append(hint)
                    budget -= len(hint)
                read_paths = self._collect_read_paths(body)
                if read_paths and budget > 40:
                    header = "压缩前最近读取过的文件（可直接 read_file 复读，无需重新搜索）："
                    picked: List[str] = []
                    left = budget - len(header)
                    for p in read_paths:
                        line = f"- {p}"
                        if len(line) + 1 > left:
                            break
                        picked.append(line)
                        left -= len(line) + 1
                    if picked:
                        hints.append(header + "\n" + "\n".join(picked))
                if hints:
                    text += "\n\n" + _RECALL_HINT_SEP + "\n" + "\n\n".join(hints)
        if tail_preserved:
            text += "\n\n" + _TAIL_PRESERVED_NOTE
        return text + "\n\n" + _RESUME_DIRECTIVE

    def _shed_tools_before_compress(self, messages: List[Dict],
                                    anchor: int) -> bool:
        """级 1 减重：把工具结果换成占位符（零 LLM、零失败风险）。

        与主 agent 的 `_shed_tools_before_compress` 同一套语义：范围是任务
        锚点之后的整段活上下文，最近的 tool_shed_keep_recent 条由
        `shed_tool_results` 按出现顺序保护（当前工作现场）。

        Returns:
            True 表示确实清空了一批内容（不代表已收敛，调用方需重新判定）。
        """
        if not getattr(self.config, "tool_shed_enabled", True):
            return False
        try:
            changed, saved = shed_tool_results(
                messages, anchor + 1, len(messages),
                ratio=1.0,
                keep_recent=int(getattr(self.config,
                                        "tool_shed_keep_recent", 8)),
                min_saved_tokens=int(getattr(self.config,
                                             "tool_shed_min_saved_tokens", 0)),
            )
        except Exception:
            # 减重是旁路优化，任何异常都不能阻断主流程压缩
            return False
        if changed:
            # 正文被改写，旧锚点（输入量 + 覆盖条数）不再对应现有序列
            self._invalidate_usage_anchor()
        return changed

    def _compact_context(self, messages: List[Dict], task: str,
                         keep_rounds: int = DEFAULT_KEEP_ROUNDS,
                         force: bool = False) -> bool:
        """上下文超阈值时压缩：中间往返压成摘要，任务锚点与近期现场保留。

        subagent 的消息形态与主 agent 不同 —— 所有工具往返都排在那条任务
        user 之后，没有「本轮之前的历史轮」。因此不能按「最后一条 user」切分，
        而是保留：
            system + 第一条 user（任务锚点）+ 摘要 + 最近 keep_rounds 个完整往返

        失败链与主 agent 对齐：整段摘要 → 清工具结果重试 → 分块 → 规则截断。
        任何一级成功都改写上下文，全链路失败时由规则截断保证收敛。

        Args:
            messages: 就地修改的消息列表
            task: 本条任务原文，仅用于给压缩模型交代目标
            keep_rounds: 保留的最近完整往返数（工作现场）
            force: True 时跳过阈值判定，强制压缩。用于「预防式估算没抓住、
                   服务端已经报超窗」的反应式重试 —— 此时本地估算必然低估了，
                   再拿它当门就是死循环。

        Returns:
            True 表示已生成摘要并替换上下文。
        """
        if not force and not self._over_threshold(messages):
            return False

        # 任务锚点：第一条 user。之前只可能是 system。
        anchor = None
        for i, m in enumerate(messages):
            if m.get("role") == "user":
                anchor = i
                break
        if anchor is None:
            return False

        # 级 1 减重（与主 agent 的 _shed_tools_before_compress 对齐）：
        # 先把工具结果换成占位符（零 LLM、零失败风险），收敛了就不调摘要模型。
        # force=True 时（服务端已报超窗）本地估算不可信，清完仍继续走摘要。
        if self._shed_tools_before_compress(messages, anchor):
            if not force and not self._over_threshold(messages):
                return True

        # 连续压缩仍超阈时递减保留轮数：保留段本身过大时，固定 8 轮会让
        # 「压完还超」无限重复。
        keep = max(_MIN_KEEP_ROUNDS,
                   int(keep_rounds) >> min(self._compress_streak, 2))
        cut = self._find_cut(messages, anchor, keep)
        if cut <= anchor + 1:
            return False
        body = messages[anchor + 1:cut]
        if not body:
            return False

        summary = compress_with_shedding(
            body, len(body),
            lambda msgs, _allow_chunking: self._summarize_messages(msgs, task),
            chunking_fn=lambda work: self._summarize_chunked(work, task))
        if not summary:
            # 规则兜底：确定性产出非空摘要，保证后续轮次不再反复撞同一个阈值
            summary = self._rule_fold(body)
        if not summary:
            return False

        tail = messages[cut:]
        messages[:] = (messages[:anchor + 1]
                       + [{"role": "user",
                           "content": self._summary_message_text(
                               summary, body, tail_preserved=bool(tail))}]
                       + tail)
        # 正文被整体重写，旧锚点（输入量 + 覆盖条数）不再对应新序列
        self._invalidate_usage_anchor()
        self._compress_streak = (self._compress_streak + 1
                                 if self._over_threshold(messages) else 0)
        return True

    def run(
        self,
        task: str,
        system_prompt: str,
        whitelist_schemas: List[Dict],
        whitelist_names: Set[str],
        max_iterations: int = 100,
        on_progress: Optional[Callable[[str, Dict], None]] = None,
        interrupt_event: Optional[threading.Event] = None,
        history: Optional[List[Dict]] = None,
        out_history: Optional[List] = None,
        inbox: Optional[Callable[[], List[Dict]]] = None,
        has_inbox: Optional[Callable[[], bool]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        out_meta: Optional[Dict] = None,
        budget: Optional[ContextBudget] = None,
        wrapup_hint: Union[str, Callable[[int], str]] = "",
        wrapup_margin: int = 10,
        settlement: Optional[Dict] = None,
        deadline: float = 0.0,
    ) -> str:
        """
        执行 subagent 任务并返回最终文本结果。

            Args:
                history: 传入的历史消息（不含 system），用于跨任务保留上下文记忆。
                out_history: 可变列表，任务结束后写入本轮完整消息（不含 system），
                    供调用方（如 TeamWorker）保存为下一次的历史。
                settlement: 强制收尾轮配置，None（默认）= 不启用，行为与之前完全
                    一致。传入时须含：
                      - prompt: 收尾指令文本（告诉模型轮次要结算了、只能写回）
                      - tools:  收尾轮里仍可用的工具名集合（探测类应被排除）
                      - check:  Callable[[str], bool]，最终文本算不算「合格交卷」；
                                不合格时触发一次收尾轮
                    可选 max_rounds（默认 4）：收尾轮内部的最大迭代数。
                    收尾轮只在「模型自行结束但交卷不合格」或「打满 max_iterations」
                    或「到达 deadline」三个出口触发，且整个 run 只跑一次。
                deadline: 任务级 wall-clock 截止时刻（unix 秒；0 = 不设限）。到点不
                    直接取消，而是先触发收尾轮（settlement）写回，宽限期内仍不结束
                    才由调用方硬取消 —— 与同步/异步超时的两段式处置对齐。
            inbox: 可选回调，返回「待插入的团队消息」列表（每项是 OpenAI 格式的
                {"role": "user", "content": ...}）。传 None（默认）时行为与之前完全一致。
                传了之后在两处生效：每轮迭代开头插入、流式响应中途触发抢占。
                回调内部应自带消费语义（取走即清空），本函数每轮只调一次。
            has_inbox: 与 inbox 配套的轻量谓词，只判断「有没有待取消息」不做消费。
                流式抢占用它探测；为 None 时退化为不抢占（只在迭代开头插入）。
            should_stop: 可选回调，返回 True 表示「本轮必须终止，不要再继续」。
                与 inbox 的区别是终止而非续跑：命中后直接返回（不重采样、
                不插入消息内容），用于同队成员宣告「目标已达成，停手」。
                两处检查：每轮迭代开头、流式响应每个 chunk。
            out_meta: 可变 dict，结束后写入结构化终态。当前字段：
                limit_hit (bool) -- 是否因打满 max_iterations 而退出
                iterations (int) -- 实际消耗的迭代轮数
                调用方必须通过 out_meta 判断 limit_hit，不能靠匹配返回文本：
                「达到最大迭代次数」的文案是给人看的，改一次就会静默失效。
            budget: 跨任务共享的上下文预算状态。TeamWorker 传入自己的实例，
                让锚点与校准系数跨任务延续（长驻 worker 的 _history 逐任务累积，
                每次从零估算会让任务首轮的判定严重偏低）。None 时用本 runner
                自建的一份，任务结束即丢。
            wrapup_hint: 轮次将尽时反复注入的提醒。空串表示不启用（普通 subagent
                完全不受影响）。可以是固定文本，也可以是 callable(n) -> str：
                n 是「第几次注入」（从 1 开始），调用方据此逐次加重语气。
                注入时机是「剩余轮次 <= wrapup_margin」，此后每轮都注入一次
                （模型无视后会被再提醒一次，一轮比一轮重）。
                上下文里始终只保留最新一条（旧的按内部标记删掉），任务结束时
                全部清除，不会污染下一个任务的历史。
            wrapup_margin: 提前多少轮开始提醒。

        Returns:
            最终回复文本；若达到最大迭代次数，返回带提示的文本。
        """
        token = _subagent_whitelist.set(whitelist_names)
        self._has_team_read = "team_read" in (whitelist_names or set())
        # 跨任务共享预算：沿用调用方的锚点与校准系数（TeamWorker 长驻场景）
        if budget is not None:
            budget.bind_model(str(getattr(self.config, "model", "") or ""))
            self._budget = budget
        _start = time.time()
        tool_uses = 0
        recv_est = 0
        messages: List[Dict] = []
        # 本线程上一次运行可能残留统计（走非 CLI 预执行路径时无消费者 pop，
        # 或线程 ident 被复用），先清掉，避免读到上一轮的耗时 / token 数
        _subagent_stats.pop(threading.get_ident(), None)
        # 级 0 落盘文件名需要会话标识；subagent 无长期 session，用线程+时刻区分
        session_id = f"subagent-{threading.get_ident()}-{int(_start)}"
        # 必须在 try 之前初始化：finally 会读它，而 try 首行就可能抛异常
        iterations_done = 0
        try:
            messages.append({"role": "system", "content": system_prompt})
            if history:
                messages.extend(history)
            messages.append({"role": "user", "content": task})

            # 发送前预检：历史已超阈时先压一次，避免第一发请求就带着超窗上下文
            # 出去（worker 跨任务累积时 _history 可能已经很大）。保留窗口从尾部
            # 数往返，本轮 task 位于 cut 之后，不会被压进摘要。
            self._compact_context(messages, task)

            # 与主 Agent 对齐：sent 为累计发送量（本轮新增内容原始字符数累加），
            # 而非当前上下文全量大小；初始上下文不计入 sent。
            sent_est = 0
            if on_progress:
                on_progress("token_update", {"sent": sent_est, "recv": recv_est})

            last_content = ""
            # 反应式压缩计数：只用于日志与进度展示，不再设上限
            # （_OVERFLOW_RETRY_LIMIT = 0 表示不限制）。
            overflow_retries = 0

            def _record_stats() -> None:
                _subagent_stats[threading.get_ident()] = {
                    "tool_uses": tool_uses,
                    "elapsed": time.time() - _start,
                    "sent_est": sent_est,
                    "recv_est": recv_est,
                }

            def _bail_if_cancelled(allow_settle: bool = True) -> Optional[str]:
                """取消信号命中时收尾并返回终止文案；未命中返回 None。

                只在自然边界调用：每轮迭代开头、流式响应每个 chunk、每次工具执行前。
                检查点之间的阻塞（单次模型响应、单个长工具）仍需等它自己结束。

                cancel 命中时仍要再查一次 stop：两者可能先后到达，而 stop 携带
                「成果在谁手上」这一唯一线索。若因为 cancel 先置位就直接返回
                CANCELLED，stop 会被永久屏蔽，主 Agent 只看到 interrupted，
                不知道成果已在队友那里，于是把已完成的方向重做一遍。

                超时强杀后的补收尾：deadline 已过、cancel 由到期检查置位时，
                若还没做过收尾轮，仍进一次收尾轮写回（不因 cancel 直接退出）；
                长工具阻塞导致第一段收尾没赶上的场景由这里兜住。
                """
                if not is_cancelled(interrupt_event):
                    return None
                if should_stop is not None and should_stop():
                    # stop 与 cancel 同时成立时以 stop 为准（与 _execute 的终态
                    # 优先级一致）：stopped 可回收成果，interrupted 不能。
                    _record_stats()
                    if out_meta is not None:
                        out_meta["stopped"] = True
                    return _STOPPED_RESULT
                if (allow_settle and deadline and settlement is not None
                        and not settle_used and time.time() >= deadline):
                    if out_meta is not None:
                        out_meta["deadline_hit"] = True
                    return _settlement_rounds("任务时长上限已到（强杀后补收尾）",
                                              ignore_cancel=True)
                _record_stats()
                return _CANCELLED_RESULT

            # 强制收尾轮：只允许写回类工具，把「没交出合格 JSON 就结束」的
            # 工作再抢救一次。触发口有两个（自行结束但 check 不过 / 打满
            # max_iterations），整个 run 只进一次（settle_used 保证）。
            # 返回值就是 run 的最终文本 —— 收尾轮自己产出的 content，
            # 或者取消/停止的终止文案。
            settle_used = False

            def _settlement_rounds(reason: str, ignore_cancel: bool = False) -> str:
                nonlocal sent_est, recv_est, settle_used
                settle_used = True
                allowed = settlement.get("tools") or set()
                settle_schemas = [s for s in whitelist_schemas
                                  if s.get("function", {}).get("name") in allowed]
                prompt = settlement.get("prompt") or ""
                if reason:
                    prompt = f"{prompt}\n（触发原因：{reason}）"
                messages.append({"role": "user", "content": _WRAPUP_MARK + prompt})
                sent_est += len(prompt)
                if on_progress:
                    on_progress("token_update", {"sent": sent_est, "recv": recv_est})
                max_rounds = int(settlement.get("max_rounds") or 4)
                content = ""
                for _ in range(max_rounds):
                    halted = None if ignore_cancel else _bail_if_cancelled()
                    if halted is not None:
                        return halted
                    if should_stop is not None and should_stop():
                        _record_stats()
                        if out_meta is not None:
                            out_meta["stopped"] = True
                        return _STOPPED_RESULT
                    try:
                        raw = self.model_client.chat(
                            messages=merge_adjacent_user_messages(messages),
                            tool_schemas=settle_schemas,
                            model=self.config.model,
                            stream=True,
                        )
                    except Exception as e:                 # noqa: BLE001
                        if ((not ignore_cancel and is_cancelled(interrupt_event))
                                or (should_stop is not None and should_stop())):
                            raise
                        if not _is_context_overflow(e):
                            raise
                        if not self._compact_context(messages, task, force=True):
                            raise
                        continue
                    content = ""
                    tool_call_chunks: Dict[int, Dict] = {}
                    for chunk in raw:
                        if should_stop is not None and should_stop():
                            close = getattr(raw, "close", None)
                            if callable(close):
                                try:
                                    close()
                                except Exception:
                                    pass
                            _record_stats()
                            if out_meta is not None:
                                out_meta["stopped"] = True
                            return _STOPPED_RESULT
                        if not ignore_cancel and is_cancelled(interrupt_event):
                            close = getattr(raw, "close", None)
                            if callable(close):
                                try:
                                    close()
                                except Exception:
                                    pass
                            _record_stats()
                            return _CANCELLED_RESULT

                        if chunk.content:
                            content += chunk.content
                            recv_est += len(chunk.content)
                            if on_progress:
                                on_progress("text", {"text": chunk.content})
                        if chunk.tool_call_deltas:
                            for tc in chunk.tool_call_deltas:
                                idx = tc.index
                                if idx not in tool_call_chunks:
                                    tool_call_chunks[idx] = {
                                        "id": "",
                                        "function": {"name": "", "arguments": ""},
                                    }
                                if tc.id:
                                    tool_call_chunks[idx]["id"] = tc.id
                                if tc.name:
                                    tool_call_chunks[idx]["function"]["name"] = tc.name
                                if tc.arguments:
                                    tool_call_chunks[idx]["function"]["arguments"] += tc.arguments
                    tool_calls = [
                        {
                            "id": tool_call_chunks[idx]["id"],
                            "type": "function",
                            "function": {
                                "name": tool_call_chunks[idx]["function"]["name"],
                                "arguments": tool_call_chunks[idx]["function"]["arguments"],
                            },
                        }
                        for idx in sorted(tool_call_chunks.keys())
                    ]
                    if not tool_calls:
                        _record_stats()
                        if out_meta is not None:
                            out_meta["settlement"] = True
                        return content
                    from agent_loop import _sanitize_tool_calls_for_transport
                    messages.append({
                        "role": "assistant",
                        "content": content,
                        "tool_calls": _sanitize_tool_calls_for_transport(tool_calls),
                    })
                    sent_est += len(content)
                    for tc in tool_calls:
                        halted = None if ignore_cancel else _bail_if_cancelled()
                        if halted is not None:
                            return halted
                        tool_name = tc["function"]["name"]
                        if tool_name not in allowed:
                            result = json.dumps(
                                {"error": f"收尾轮已禁用工具 {tool_name}：本轮只允许"
                                          f" {', '.join(sorted(allowed))}，请直接输出交卷 JSON"},
                                ensure_ascii=False)
                        else:
                            try:
                                tool_args = json.loads(tc["function"]["arguments"])
                            except (json.JSONDecodeError, TypeError):
                                tool_args = {}
                            result = registry.dispatch(tool_name, tool_args)
                        messages.append({
                            "role": "tool",
                            "content": result,
                            "tool_call_id": tc["id"],
                        })
                        sent_est += len(result)
                _record_stats()
                if out_meta is not None:
                    out_meta["settlement"] = True
                return content

            # 抢占次数上限：每条 trigger 消息都重采样一次会白付已生成的 token，
            # 连续被打断时退化回普通排队（等到下一轮迭代开头再插入）。
            max_preempts = 3
            preempt_count = 0
            # 收尾提醒：剩余轮次进入窗口后每轮注入一次，模型无视就再提醒。
            # 提前量不能超过总轮数的 1/4：max_iterations=4 时若按固定 10 轮算，
            # 第一轮就满足「剩余 <= 10」，模型会立刻交卷而不干活。
            wrapup_count = 0
            wrapup_after = min(wrapup_margin, max(1, max_iterations // 4))

            for _ in range(max_iterations):
                # 迭代轮数由循环内累加（iterations_done 已在 try 之前初始化）
                iterations_done += 1
                # 过程回传：把已消耗轮数同步出去，供调用方在任务仍 running 时
                # 判断「正常推进」还是「卡死」。只在终点回传（out_meta）的话，
                # 运行期间外部读到的永远是初始值 0，等于没有这个指标。
                if on_progress:
                    on_progress("iteration", {"iterations": iterations_done})
                # 中断检查：主 Agent Ctrl+C / 调用超时 / team 取消 都汇总到 is_cancelled
                halted = _bail_if_cancelled()
                if halted is not None:
                    return halted

                # 停止信号检查：同队成员宣告目标达成。与 is_cancelled 分开，
                # 因为两者要落到不同的终态（stopped vs cancelled），
                # 调用方据此决定是「任务成功但被叫停」还是「被动中断」。
                if should_stop is not None and should_stop():
                    _record_stats()
                    if out_meta is not None:
                        out_meta["stopped"] = True
                    return _STOPPED_RESULT

                # 任务级时长上限（两段式）：到点不直接取消，先进一次收尾轮
                # 把已确认的成果写回（只许写回类工具）；宽限期内仍未结束，
                # 才由调用方（wait_any 的到期检查）硬取消。
                if (deadline and settlement is not None and not settle_used
                        and time.time() >= deadline):
                    if out_meta is not None:
                        out_meta["deadline_hit"] = True
                    return _settlement_rounds("任务时长上限已到")

                # 团队消息插入点 1：每轮迭代开头。上一轮产出的 tool_calls 已全部
                # 执行完，此处插入不会破坏 assistant/tool 的配对关系。
                if inbox is not None:
                    incoming = inbox()
                    if incoming:
                        messages.extend(incoming)
                        sent_est += sum(len(m.get("content") or "") for m in incoming)

                # 轮次将尽的收尾提醒：进入窗口后每轮注入一次。
                # 目的不是叫停，而是让模型把已确认的成果交出来 —— 打满上限
                # 被动退出时返回体是空的，整轮尝试会全部丢失。模型无视提醒
                # 继续干活，下一轮会被再提醒一次（文本可逐次加重）。
                #
                # 覆盖式而非累积：上下文里只留最新一条，否则剩余 10 轮会堆成
                # 10 条相似消息，既撑上下文又让模型分不清哪条有效。
                if (wrapup_hint
                        and max_iterations - iterations_done <= wrapup_after):
                    wrapup_count += 1
                    text = (wrapup_hint(wrapup_count)
                            if callable(wrapup_hint) else wrapup_hint)
                    messages[:] = [m for m in messages
                                   if _WRAPUP_MARK not in (m.get("content") or "")]
                    messages.append({"role": "user",
                                     "content": _WRAPUP_MARK + text})
                    sent_est += len(text)

                # 发请求。超窗错误在这里反应式兜底 —— 预防式压缩靠本地估算，
                # 估算低估时会漏判（中文偏低估，第二轮的锚点又常常还没建立），
                # 结果就是请求照发、服务端打回来、异常一路冒到 TeamWorker
                # 变成 status=failed，整轮 100 轮的成果全部作废。
                #
                # 与主 agent 的分工差异：主 agent 有旁路摘要（零成本档）+ 两条
                # 压缩阶梯；worker 没有旁路摘要，_compact_context 内部那条
                # 「整段摘要 → 清工具结果重试 → 分块 → 规则截断」降级链等价于
                # 主 agent 的阶梯 1+2 合并，所以这里只需 force 压一次再重试。
                while True:
                    try:
                        raw_response = self.model_client.chat(
                            messages=merge_adjacent_user_messages(messages),
                            tool_schemas=whitelist_schemas,
                            model=self.config.model,
                            stream=True,
                        )
                        break
                    except Exception as e:              # noqa: BLE001
                        # 中断 / 队友喊停时不压缩：两者都会让这一轮被丢弃，
                        # 白做一次压缩要吃几十秒摘要调用，还污染上下文。
                        if (is_cancelled(interrupt_event)
                                or (should_stop is not None and should_stop())):
                            raise
                        if ((_OVERFLOW_RETRY_LIMIT > 0
                             and overflow_retries >= _OVERFLOW_RETRY_LIMIT)
                                or not _is_context_overflow(e)):
                            raise
                        # 服务端已明确说超窗 —— 本地估算必然低估，不能再拿
                        # _over_threshold 当门，必须 force。
                        if not self._compact_context(messages, task, force=True):
                            raise       # 压完还是没法收敛（无可压的中间段）
                        overflow_retries += 1
                        if on_progress:
                            on_progress("text", {
                                "text": f"[上下文超窗] 已强制压缩后重试"
                                        f"（第 {overflow_retries} 次）\n"})

                # 本次请求实际发送的消息条数：usage 锚点的游标。其后的新增
                # 内容（本轮 assistant + tool 结果）由本地估算补齐。
                req_msg_count = len(messages)
                usage_in = 0
                usage_out = 0
                content = ""
                tool_call_chunks: Dict[int, Dict] = {}
                stream_cancelled = False
                stream_preempted = False
                stream_stopped = False

                for chunk in raw_response:
                    # 服务端 usage（通常只出现在末尾的 usage-only chunk 上）。
                    # 取不到时保持 0，压缩判定自动退回全量估算。
                    if getattr(chunk, "input_tokens", 0):
                        usage_in = chunk.input_tokens
                        usage_out = getattr(chunk, "output_tokens", 0) or usage_out
                    # 模型流式响应可能持续很久，必须在内层也检查，否则取消要等整段输出完
                    # 先看 stop 再看 cancel：两者同时成立时 stop 的信息量更大
                    # （能定位成果来源），因此不能被先到的 cancel 屏蔽。
                    if should_stop is not None and should_stop():
                        stream_stopped = True
                        break
                    if is_cancelled(interrupt_event):
                        stream_cancelled = True
                        break
                    # 团队消息插入点 2：流式响应中途抢占。只探测不消费 ——
                    # 真正取走留给下一次迭代开头，避免本轮丢弃后消息丢失。
                    if (has_inbox is not None
                            and preempt_count < max_preempts
                            and has_inbox()):
                        stream_preempted = True
                        break
                    if chunk.content:
                        content += chunk.content
                        recv_est += len(chunk.content)
                        if on_progress:
                            on_progress("text", {"text": chunk.content})
                            on_progress("token_update", {"sent": sent_est, "recv": recv_est})

                    if chunk.thinking:
                        # thinking（推理）同样发给模型，按原始字符数计入 recv，与主 Agent 口径一致
                        recv_est += len(chunk.thinking)
                        if on_progress:
                            on_progress("thinking", {"text": chunk.thinking})
                            on_progress("token_update", {"sent": sent_est, "recv": recv_est})

                    if chunk.tool_call_deltas:
                        tool_token_delta = 0
                        for tc in chunk.tool_call_deltas:
                            idx = tc.index
                            if idx not in tool_call_chunks:
                                tool_call_chunks[idx] = {
                                    "id": "",
                                    "function": {"name": "", "arguments": ""},
                                }
                            if tc.id:
                                tool_call_chunks[idx]["id"] = tc.id
                            if tc.name:
                                tool_call_chunks[idx]["function"]["name"] = tc.name
                                tool_token_delta += len(tc.name)
                            if tc.arguments:
                                tool_call_chunks[idx]["function"]["arguments"] += tc.arguments
                                tool_token_delta += len(tc.arguments)
                        # 工具调用的 name/arguments 同样是模型输出，按原始字符数计入 recv，
                        # 与主 Agent 的 _on_tool_token 口径一致；逐 delta 上报会频繁刷新
                        # 状态行，这里每个 chunk 汇总上报一次
                        if tool_token_delta:
                            recv_est += tool_token_delta
                            if on_progress:
                                on_progress("token_update", {"sent": sent_est, "recv": recv_est})

                if stream_cancelled or stream_preempted or stream_stopped:
                    # 显式关闭生成器，立即释放底层 HTTP 连接，不等 GC
                    close = getattr(raw_response, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
                    if stream_stopped:
                        # 停止：整轮丢弃，不重采样。stop 的语义就是「别再跑了」，
                        # 若像抢占那样 continue，worker 会带着消息再想一轮，
                        # 反而违背发出方的意图。
                        _record_stats()
                        if out_meta is not None:
                            out_meta["stopped"] = True
                        return _STOPPED_RESULT
                    if stream_preempted:
                        # 抢占：整轮丢弃（content 与半截 tool_call_chunks 一律不入历史，
                        # 残缺 tool_calls 无法靠 _sanitize 修复语义）。消息留给下一次
                        # 迭代开头插入，然后重新采样。
                        preempt_count += 1
                        continue
                    # 走统一取消出口：超时强杀后仍允许补一次收尾轮写回
                    return _bail_if_cancelled() or _CANCELLED_RESULT

                last_content = content

                # 用本次请求的真实输入量更新锚点（压缩判定用），
                # 未拿到 usage 时保持旧锚点或全量估算，不影响功能
                if usage_in:
                    self._record_usage_anchor(messages, usage_in, usage_out,
                                              req_msg_count)

                # 组装 tool_calls（一次性构建，同时用于 sent_est 更新和后续消息追加）
                tool_calls = [
                    {
                        "id": tool_call_chunks[idx]["id"],
                        "type": "function",
                        "function": {
                            "name": tool_call_chunks[idx]["function"]["name"],
                            "arguments": tool_call_chunks[idx]["function"]["arguments"],
                        },
                    }
                    for idx in sorted(tool_call_chunks.keys())
                ]

                if not tool_calls:
                    # 模型已经给出最终答复，但队友可能刚好在这一刻宣告目标达成。
                    # stop 的语义是「别再交了」，所以在交付前再确认一次 ——
                    # 只在迭代开头检查时，「刚跑完」的分支永远收不到这个信号，
                    # 它的成果会照常交上去，与早停的意图相反。
                    if should_stop is not None and should_stop():
                        _record_stats()
                        if out_meta is not None:
                            out_meta["stopped"] = True
                        return _STOPPED_RESULT
                    # 交卷不合格（如渗透 worker 没交 JSON）：强制进入一次收尾轮，
                    # 让它把已确认的成果写回去，而不是整轮工作静默丢失。
                    if (settlement is not None and not settle_used
                            and not settlement.get("check", lambda _t: True)(content)):
                        return _settlement_rounds("最终回复没按输出格式交卷")
                    _record_stats()
                    return content

                # 上行前把非法 arguments 换成 "{}"：被拒绝执行的调用（见下方 parse_err）
                # 若带着半截串留在历史里，之后每轮请求都会被校验 arguments 的网关 400
                # 拒掉。tool_calls 原对象不动，下面的执行判定仍按原始串拒绝。
                from agent_loop import _sanitize_tool_calls_for_transport
                assistant_msg = {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": _sanitize_tool_calls_for_transport(tool_calls),
                }
                messages.append(assistant_msg)
                # assistant 正文在下一轮会发送给模型，按原始字符数计入 sent（与主 Agent 一致）
                sent_est += len(content)

                for tc in tool_calls:
                    # 逐工具检查：前一个工具可能跑了很久，期间外层已放弃等待
                    halted = _bail_if_cancelled()
                    if halted is not None:
                        return halted

                    tool_name = tc["function"]["name"]
                    try:
                        tool_args = json.loads(tc["function"]["arguments"])
                        parse_err = ""
                    except (json.JSONDecodeError, TypeError) as e:
                        tool_args = {}
                        parse_err = str(e)

                    tool_uses += 1
                    if on_progress:
                        on_progress("tool_start", {"name": tool_name, "args": tool_args})
                    # 参数非法不降级成 {} 执行（等于空参调用有副作用工具），回错误让模型重发
                    result = (json.dumps({"error": f"工具参数不是合法 JSON，已拒绝执行: {parse_err}"},
                                         ensure_ascii=False)
                              if parse_err else registry.dispatch(tool_name, tool_args))
                    if on_progress:
                        on_progress("tool_end", {"name": tool_name, "result": result[:200]})
                    # 级 0 摄入闸门：单条超限即落盘，上下文只留 preview，
                    # 避免巨型 exec 输出「先进上下文再被压缩」
                    content = persist_large_result(
                        session_id,
                        tool_name,
                        tc["id"],
                        result,
                        getattr(self.config, "tool_result_max_chars", 50000),
                        getattr(self.config, "tool_result_preview_chars", 2000),
                    )
                    tool_msg = {
                        "role": "tool",
                        "content": content,
                        "tool_call_id": tc["id"],
                    }
                    messages.append(tool_msg)
                    # 每追加一条 tool 结果消息，按实际进入上下文的字符数计入发送量（与主 Agent 一致）
                    sent_est += len(content)

                # 黑板插入点 2：本批工具全部执行完之后。
                # 必须放在 for tc 循环之外：协议要求 assistant 的 tool_calls 之后
                # 连续跟同样数量的 tool 消息，插在中间会破坏配对（Anthropic 直接 400）。
                # 相比等下一轮迭代开头，这里能让队友的进展更早进入模型上下文。
                if inbox is not None:
                    delta = inbox()
                    if delta:
                        messages.extend(delta)
                        sent_est += sum(len(m.get("content") or "") for m in delta)

                # 上下文超阈值时压缩历史（与主 agent 同一套语义）：
                # 压缩请求本身超窗才在副本上清工具结果重试，主上下文只在
                # 拿到摘要后才改写。subagent 生命周期短、没有旁路摘要，
                # 因此这里是它唯一的减压通道。
                try:
                    self._compact_context(messages, task)
                except Exception:
                    pass

                if on_progress:
                    on_progress("token_update", {"sent": sent_est, "recv": recv_est})

            # 打满上限被动退出：返回体若是空的/不含交卷 JSON，整轮尝试会
            # 全部丢失。收尾轮是引擎侧最后一道保底 —— 只许写回、再给几轮。
            if (settlement is not None and not settle_used
                    and not settlement.get("check", lambda _t: True)(last_content)):
                if out_meta is not None:
                    out_meta["limit_hit"] = True
                    out_meta["iterations"] = iterations_done
                return _settlement_rounds(f"打满 {max_iterations} 轮被强制截断")
            _record_stats()
            if out_meta is not None:
                out_meta["limit_hit"] = True
                out_meta["iterations"] = iterations_done
            return (
                f"[subagent] 达到最大迭代次数 ({max_iterations})，最后回复:\n{last_content}"
            )
        finally:
            # 中断可能正好落在「assistant 已 append、本批 tool 结果没写全」的窗口
            # （逐工具检查点、工具自身抛错、stop 命中都在这个循环里返回）。
            # 不补齐的话这段历史会作为下一任务的上下文再次发送，网关直接 400，
            # 且坏消息不会自行消失。放在 finally 是因为这里是历史唯一的写出口。
            _repair_dangling_tool_calls(messages)
            if out_meta is not None:
                # 任何返回路径（含正常收敛、取消、异常）都补齐终态。
                # limit_hit 默认 False：只有上面那条兜底分支会置 True，
                # 若已置 True 则保留（finally 在 return 之后执行）。
                # stopped 同理：只在命中 stop 信号时置 True。
                out_meta.setdefault("limit_hit", False)
                out_meta.setdefault("stopped", False)
                out_meta["iterations"] = iterations_done
            if out_history is not None:
                # 收尾提醒是「对本次任务的一次性施压」，不是这段对话的内容。
                # 留进历史会让下一个任务开场就看到「你的运行将毫无意义」，
                # 属于跨任务污染，必须在这里剔除。
                out_history[:] = [m for m in messages
                                  if m.get("role") != "system"
                                  and _WRAPUP_MARK not in (m.get("content") or "")]
            _subagent_whitelist.reset(token)
