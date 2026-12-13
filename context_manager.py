# -*- coding: utf-8 -*-
"""
上下文管理器

维护跨轮次对话历史的**旁路摘要**（session_summary）与待压缩轮次缓冲，供 agent_loop 使用。

设计要点（配合 append-only 消息序列）：
- 真正的对话历史就是 agent_loop 中的 messages 序列（user/assistant/tool 逐条 append，不再重格式化）
- 本模块只负责「旁路预算」：每 INCREMENTAL_COMPRESS_INTERVAL 轮把新轮次异步折叠进 session_summary
- 摘要产物**不进入请求序列**；只有当 agent_loop 检测到上下文超阈值时，才把 session_summary
  作为**一条合成消息**注入到序列前端（一次性前缀替换），其余轮次继续 append
- _pending_compress 始终表示「尚未折叠进 session_summary 的轮次」；
  只有后台压缩**成功后**才从缓冲移除，避免折叠瞬间出现内容缺口

超阈值折叠的两条路径（由 agent_loop._compact_prefix 实现）：
- 路径 A（有可直接替换的旧正文）：用 session_summary 替换前缀，【零同步 LLM 调用】
- 路径 B（无可替换内容，即旧正文已全部摘要化）：把「现有摘要 + 未压缩轮次原文」
  合并压缩成新摘要后整体替换（**同步一次 LLM**），立即收敛，不必等攒够 4 轮

发送前预检语义（agent_loop._maybe_compact_prefix(preserve_current=True)）：
- 检查点从「迭代末」提前到「发请求前」，防止单次 tool 结果暴涨一步跨过真实模型窗口
- 预检模式下无旁路摘要时【只压本轮之前的历史，保留本轮 user 原文】；第一轮无历史
  可压则不动作。原因：此轮尚未产出回复，若压「含本轮」会把用户真实问题摘要化后
  发给模型，语义错误
- 迭代末（preserve_current=False）触发时本轮已产出回复，才允许「含本轮」兜底全量
"""

import queue
import threading
from dataclasses import dataclass, field
from typing import List, Optional, Callable

from context_shed import COMPACT_SECTION_SPEC, format_tool_calls


@dataclass
class TurnRecord:
    user_msg: str
    assistant_msg: str
    intent: str = ""  # 用户本轮意图快照（user_msg 前 100 字），供压缩时参考
    transcript: List[dict] = field(default_factory=list)
    start_idx: int = 0  # 本轮在 messages 中的起始下标（用于计算「已压缩边界」）

    def __post_init__(self):
        """自动从 user_msg 提取 intent（若未显式传入）。"""
        if not self.intent:
            self.intent = self.user_msg[:100].replace("\n", " ").strip()


class ContextManager:
    """跨轮次旁路上下文管理。

    采用增量压缩策略：每 INCREMENTAL_COMPRESS_INTERVAL 轮将新轮次异步折叠进
    session_summary，避免全量压缩带来的 token 开销。

    Attributes:
        session_summary: 旧轮次压缩后的文本摘要（旁路产物，不主动注入请求）
        summarizer: LLM 摘要函数，签名 (prompt: str) -> str
        _pending_compress: 尚未折叠进 session_summary 的轮次
    """

    # 常量
    INCREMENTAL_COMPRESS_INTERVAL = 4  # 每 N 轮触发一次增量压缩
    # 摘要总量上限的保守默认值（字符）。真实值由 AgentConfig 按模型窗口派生
    # 后从构造函数传入；保留默认值是为了让脱离 config 的独立使用（测试、
    # 脚本）仍能工作。写死在这里的历史原因正是本次修掉的问题：不随窗口缩放
    # 时，小窗口下摘要自身会超过整个窗口，大窗口下又只占窗口的零头。
    DEFAULT_MAX_SUMMARY_CHARS = 170000

    # 已知限制：max_summary_chars 在构造时取值，之后固定不变。宿主运行时
    # 切换模型（config.activate_model）不会回头更新它，因此切到窗口更小的
    # 模型后，_do_compact 的触发判定仍按旧窗口的上限，可能偏大而不触发。
    def __init__(self, summarizer: Optional[Callable[[str], str]] = None,
                 max_summary_chars: Optional[int] = None):
        self.session_summary: str = ""
        self.summarizer = summarizer
        self.max_summary_chars: int = int(
            max_summary_chars or self.DEFAULT_MAX_SUMMARY_CHARS)
        self._pending_compress: List[TurnRecord] = []  # 尚未折叠进摘要的轮次
        self._skip_pending_once: bool = False  # 兜底整体压缩已含当前轮，下一轮 end_turn 跳过入 pending
        self._summary_lock = threading.Lock()
        # 摘要版本号：每次写入 session_summary 递增。后台增量压缩在发起 LLM 前
        # 记下版本，写回前再核对 —— 期间若主流程做过覆盖式压缩，就丢弃自己
        # 那份基于旧摘要的结果，避免把更新的摘要顶掉（那会丢失刚并入的轮次，
        # 且 pending 已被清空，形成永久缺口）。
        self._summary_version: int = 0
        # 是否已有一份增量压缩在队列里或正在跑。
        # 没有它会怎样：pending 只在压缩【成功后】才清空，而触发条件是
        # `len(pending) >= 4`。若压缩比用户打字慢，pending 一直停留在 >=4，
        # 于是每多聊一轮就再入队一份快照；每份快照执行时前面的轮次已被上一份
        # 压掉，实际只剩末尾 1 轮，导致「压 1 轮却要把整段旧摘要重发一遍」，
        # 12 轮能从 3 次调用涨到 9 次。
        # 不在 worker 收尾时自动补投一次：摘要熔断冷却期内 summarizer 直接返回
        # 空串，补投会立刻再次入队，形成不产生任何进展的空转。
        self._compress_inflight: bool = False

        # 单一后台线程串行消费压缩任务，消除并发写入冲突
        self._compress_queue: queue.Queue = queue.Queue()
        self._worker = threading.Thread(target=self._compress_worker, daemon=True)
        self._worker.start()

    def shutdown(self) -> None:
        """优雅关闭后台压缩线程"""
        self._compress_queue.put(None)
        # 不 join：/clear 后会新建 ContextManager，旧摘要结果已被丢弃，
        # 等待积压的 LLM 摘要任务纯属浪费。daemon 线程跑完后因哨兵自然退出。

    def end_turn(self, user_msg: str, assistant_msg: str,
                 transcript: List[dict] = None, start_idx: int = 0) -> None:
        """结束一轮对话，将本轮加入待压缩缓冲，并按节奏触发后台增量压缩。

        增量压缩策略：
        1. 新轮次加入 _pending_compress 缓冲区
        2. 每 INCREMENTAL_COMPRESS_INTERVAL 轮将缓冲区快照入队，由后台线程
           串行消费（压缩成功后从缓冲区移除，避免折叠瞬间缺口）
        3. 若 session_summary 仍超长，也入队触发 LLM 二次压缩

        所有 LLM 调用均通过队列异步处理，end_turn 立即返回。
        """
        intent = user_msg[:100].replace("\n", " ").strip()
        record = TurnRecord(
            user_msg=user_msg,
            assistant_msg=assistant_msg,
            intent=intent,
            transcript=transcript or [],
            start_idx=start_idx,
        )

        # 兜底整体压缩（_compact_prefix 无摘要分支）已把本轮内容并入 session_summary，
        # 本轮不应重复入 pending，否则会被增量压缩二次概括，造成内容重复与 start_idx 冲突。
        if self._skip_pending_once:
            self._skip_pending_once = False
            return

        self._pending_compress.append(record)

        # 增量压缩：每 N 轮将缓冲区快照入队
        if len(self._pending_compress) >= self.INCREMENTAL_COMPRESS_INTERVAL:
            if self.summarizer:
                # 已有一份在队列里或正在跑就不再投：pending 要等压缩成功才清空，
                # 期间它会持续停在 >= N，不挡的话每聊一轮都多投一份快照。
                with self._summary_lock:
                    need_queue = not self._compress_inflight
                    if need_queue:
                        self._compress_inflight = True
                if need_queue:
                    self._compress_queue.put(("inc", list(self._pending_compress)))
            else:
                # 未配置 summarizer 时退化为纯文本拼接（同步，开销极小）
                for t in self._pending_compress:
                    sep = "\n\n" if self.session_summary else ""
                    self.session_summary += sep + self._format_turn(t)
                self._pending_compress.clear()

        # 安全兜底：session_summary 超长 → 入队触发二次压缩
        if (self.summarizer
                and len(self.session_summary) > self.max_summary_chars):
            self._compress_queue.put(("compact",))

    def get_session_summary(self) -> str:
        """返回旁路摘要文本（仅 session_summary 本身，不含未压缩轮次）。"""
        return self.session_summary

    def summary_revision(self) -> tuple:
        """摘要变更指纹 (版本号, 长度)，供外部轮询判断是否需要重新取正文。

        版本号覆盖 LLM 压缩写回与主流程覆盖替换；长度覆盖无 summarizer 时的
        同步拼接（那条路径不改版本号）。两者组合后不必每次比对全文。
        """
        with self._summary_lock:
            return (self._summary_version, len(self.session_summary))

    def get_compress_boundary(self, default_idx: int) -> int:
        """返回 session_summary 已覆盖到的 messages 边界下标。

        即「最老未压缩轮次」的起始下标：该下标之前的全部内容都已折进
        session_summary，可安全用摘要替换；其后（pending 轮次）尚未压缩，
        须原样保留在正文，避免出现「既不在摘要、又被删除」的内容缺口。

        若无 pending（全部轮次均已压缩），返回 default_idx（当前轮起点）。
        """
        if self._pending_compress:
            return min(t.start_idx for t in self._pending_compress)
        return default_idx

    def rebase(self, shift: int) -> None:
        """替换前缀后，同步平移所有未压缩轮次记录的 start_idx。

        只在确实有 pending 时生效；shift 为 messages 前缀缩减量。
        """
        if shift == 0:
            return
        for t in self._pending_compress:
            t.start_idx += shift

    # 已废弃：由后台增量压缩（end_turn/_do_incremental_compress）与前缀替换
    # （agent_loop._compact_prefix）共同取代，当前无任何调用者。保留代码供回溯。
    # def flush_pending_sync(self) -> bool:
    #     """同步把待压缩轮次折叠进 session_summary。
    #
    #     供 agent_loop 在**前缀折叠前**调用，确保 session_summary 覆盖到折叠边界，
    #     避免出现「既不在摘要、又被折叠掉」的内容缺口。仅在确实有 pending 时才调 LLM。
    #
    #     Returns:
    #         True 表示 pending 已成功折叠（或本就为空），session_summary 已覆盖折叠边界；
    #         False 表示 LLM 摘要失败，pending 未折叠，调用方需重试或降级全量压缩。
    #     """
    #     if not self.summarizer:
    #         return True
    #     with self._summary_lock:
    #         turns = list(self._pending_compress)
    #         if not turns:
    #             return True
    #         new_turns_text = "\n\n".join(self._format_turn(t) for t in turns)
    #         current_summary = self.session_summary
    #         if current_summary:
    #             prompt = (
    #                 "以下是之前对话的摘要，请严格保留其全部内容，"
    #                 "只能追加、不能删除或修改已有摘要中的任何内容：\n\n"
    #                 f"{current_summary}\n\n"
    #                 "以下是新的对话轮次，请将其中的用户意图、关键结果、"
    #                 "主要进展、正在进行还未完成的工作追加整合到摘要末尾：\n\n"
    #                 f"{new_turns_text}"
    #             )
    #         else:
    #             prompt = (
    #                 "请总结以下对话轮次中的用户意图、关键结果和主要进展，"
    #                 "要求尽可能简洁但保留核心：\n\n"
    #                 f"{new_turns_text}"
    #             )
    #         try:
    #             result = self.summarizer(prompt)
    #         except Exception:
    #             return False
    #         if not result:
    #             return False
    #         self.session_summary = result
    #         self._pending_compress = [
    #             t for t in self._pending_compress if t not in turns
    #         ]
    #         return True

    # 内部辅助
    @staticmethod
    def _format_turn(t: TurnRecord) -> str:
        """将 TurnRecord 格式化为结构化文本。"""
        if t.transcript:
            lines = []
            for entry in t.transcript:
                role = entry.get("role", "")
                if role == "user":
                    lines.append(f"用户: {entry.get('content', '')}")
                elif role == "tool":
                    name = entry.get("name", "unknown")
                    result = entry.get("result", "")
                    if result:
                        lines.append(f"工具结果 [{name}]:\n{result}")
                    else:
                        lines.append(f"工具调用: {name}")
                elif role == "assistant":
                    content = entry.get("content", "") or ""
                    # 调工具那一轮的 content 常为空，动作全在 tool_calls 里。
                    # 只取 content 会得到一行空的「Jify: 」，摘要因此不知道
                    # 后面的工具结果来自哪条命令（与 context_shed.serialize_for_summary 同源）。
                    call_text = format_tool_calls(entry.get("tool_calls") or [])
                    if call_text:
                        content = f"{content}\n{call_text}" if content else call_text
                    lines.append(f"Jify: {content}")
            return "\n".join(lines)
        return f"用户: {t.user_msg}\nJify: {t.assistant_msg}"

    def _compress_worker(self) -> None:
        """后台线程：串行消费压缩队列，消除并发写入冲突。"""
        while True:
            item = self._compress_queue.get()
            if item is None:  # 哨兵：优雅退出
                break
            task_type = item[0]
            if task_type == "inc":
                progressed = False
                try:
                    progressed = self._do_incremental_compress(item[1])
                finally:
                    with self._summary_lock:
                        # 只有「确实压掉了一些轮次」才续投下一批。积压场景（用户
                        # 打字远快于压缩）下 pending 可能仍 >= N，不续投就只能等
                        # 下一轮对话来触发，用户停手时这段内容会一直悬着。
                        # 失败/空返回时 progressed 为 False，绝不续投：摘要熔断
                        # 冷却期内 summarizer 直接返回空串，续投会立刻再入队，
                        # 白转一圈却不产生任何进展。
                        more = (progressed
                                and len(self._pending_compress)
                                >= self.INCREMENTAL_COMPRESS_INTERVAL)
                        # 复位与续投在同一把锁里完成，避免 end_turn 在中间插进来
                        # 看到 inflight=False 而多投一份重复快照。
                        self._compress_inflight = more
                    if more:
                        self._compress_queue.put(("inc", list(self._pending_compress)))
            elif task_type == "compact":
                self._do_compact()

    def _do_incremental_compress(self, pending_turns: List[TurnRecord]) -> bool:
        """增量压缩：基于当前 session_summary 追加新轮次信息。成功后从缓冲移除。

        LLM 调用放在锁外：主流程的覆盖式压缩需要能立刻拿到锁写入新摘要，否则
        会被这里的同步等待拖住数秒乃至超时。写回前核对版本号 —— 期间若摘要
        已被主流程整体换掉，本次结果基于旧摘要，直接丢弃（pending 保持不动，
        那些轮次的原文已被主流程压缩并入新摘要，不会丢失）。

        Returns:
            True 表示本轮确实把一些轮次折进了摘要（pending 因此缩短）。
            调用方（worker）靠它决定是否续投下一批：不能改用「pending 长度变小」
            来判断 —— 压缩期间用户可能又聊了几轮，pending 反而变长。
        """
        with self._summary_lock:
            # 已被 flush 处理过的轮次可能已不在 pending，过滤掉
            turns = [t for t in pending_turns if t in self._pending_compress]
            if not turns:
                return False
            current_summary = self.session_summary
            version = self._summary_version
            new_turns_text = "\n\n".join(self._format_turn(t) for t in turns)

        if current_summary:
            prompt = (
                "以下是之前对话的摘要。请把新轮次的信息并入其中，"
                "输出一份完整的合并后摘要（不是往末尾追加）。\n"
                "已有摘要里的关键信息不得丢失，但可以按下面的结构重新组织。\n"
                "输出必须按下列 9 项结构，顺序不变；某项确实没有内容时写「无」，"
                "但不得整项省略：\n\n"
                f"{COMPACT_SECTION_SPEC}\n"
                f"【已有摘要】\n{current_summary}\n\n"
                f"【新的对话轮次，需并入上述摘要】\n{new_turns_text}"
            )
        else:
            prompt = (
                "请把以下对话轮次压缩成摘要。\n"
                "输出必须按下列 9 项结构，顺序不变；某项确实没有内容时写「无」，"
                "但不得整项省略：\n\n"
                f"{COMPACT_SECTION_SPEC}\n"
                f"【对话轮次】\n{new_turns_text}"
            )

        try:
            # 发请求前再核对一次：从上面读到版本号到这里，主流程可能刚做过
            # 覆盖式压缩。此时再调 LLM 纯属浪费（结果必然被丢弃）。
            with self._summary_lock:
                if self._summary_version != version:
                    return False
            result = self.summarizer(prompt)
        except Exception:
            return False  # 后台压缩失败不影响主流程，pending 保留待下次重试

        if not result:
            return False
        with self._summary_lock:
            if self._summary_version != version:
                return False  # 摘要已被主流程整体替换，本次结果已过时
            self.session_summary = result
            self._summary_version += 1
            self._pending_compress = [
                t for t in self._pending_compress if t not in turns
            ]
        return True

    def _do_compact(self) -> None:
        """二次压缩：对超长的 session_summary 做全量 LLM 压缩。

        与增量压缩同样的版本核对：LLM 在锁外跑，写回前确认摘要没被主流程换掉。
        """
        with self._summary_lock:
            current = self.session_summary
            version = self._summary_version
            if len(current) <= self.max_summary_chars:
                return  # 已被之前的 compact 任务处理过

        compressed = self._llm_compress(current)
        if not compressed or compressed == current:
            return
        with self._summary_lock:
            if self._summary_version != version:
                return  # 摘要已被主流程整体替换，本次结果已过时
            self.session_summary = compressed
            self._summary_version += 1

    def replace_summary(self, text: str, clear_pending: bool = True) -> None:
        """用主流程压缩得到的摘要整体替换旁路摘要。

        与旁路增量压缩的区别：这是「全量覆盖」而非「追加」。主流程压缩时已经把
        待压缩轮次的原文一并压进新摘要（合并旧摘要），旧摘要的信息也在其中，
        所以直接覆盖即可；若与旧摘要拼接反而会重复。

        递增版本号让正在跑的后台压缩感知「摘要已被换掉」，丢弃自己那份基于旧
        摘要的结果 —— 否则后台慢一步返回就会把更新的摘要覆盖回去，刚并入的
        轮次信息丢失且 pending 已被清空，形成永久缺口。

        Args:
            text: 新的摘要文本
            clear_pending: 是否清空未压缩轮次缓冲。主流程压缩同时把那些轮次的
                原文折进了摘要，因此必须清空；只替换已压缩正文（路径 A）时不调用
                本方法。
        """
        with self._summary_lock:
            self.session_summary = text
            self._summary_version += 1
            if clear_pending:
                self._pending_compress.clear()

    def adopt_resume(self, summary: str = "", pending: List[TurnRecord] = None) -> None:
        """resume 后接管历史：回灌旁路摘要 + 登记未压缩轮次。

        为什么需要：摘要正文只存在于消息序列里的那条合成消息中，而 resume 只
        恢复消息、不恢复内存里的 session_summary。不接管的话，下次折叠会跳过
        摘要消息（它被当成「压缩产物」而非正文）、同时又取不到 existing summary，
        新摘要不含旧摘要内容，覆盖替换后旧历史永久丢失。

        登记 pending 的作用：让 get_compress_boundary 指向「第一条未被摘要覆盖的
        原文」，后续压缩因此走合并路径（旧摘要 + 未压缩原文）而不是零 LLM 的
        前缀替换 —— 后者会把尚未进摘要的正文直接删掉。

        幂等：已有摘要或已有 pending 时不覆盖，重复调用无害。

        Args:
            summary: 从序列摘要消息里剥出的纯摘要正文（可为空）
            pending: 摘要消息之后的原始轮次记录，start_idx 为绝对下标
        """
        with self._summary_lock:
            if summary and not self.session_summary:
                self.session_summary = summary
                self._summary_version += 1
            if pending and not self._pending_compress:
                self._pending_compress.extend(pending)

    def _llm_compress(self, prompt: str) -> str:
        """通过 summarizer 调用 LLM 压缩文本（全量二次压缩，安全兜底用）。"""
        if not self.summarizer:
            return prompt
        try:
            compress_prompt = (
                "请对以下对话摘要做二次压缩，去除冗余但保留全部关键信息。\n"
                "输出必须保持原有 9 项结构，顺序不变；某项确实没有内容时写「无」，"
                "但不得整项省略：\n\n"
                f"{COMPACT_SECTION_SPEC}\n"
                f"【待压缩的摘要】\n{prompt}"
            )
            result = self.summarizer(compress_prompt)
            return result if result else prompt
        except Exception:
            return prompt