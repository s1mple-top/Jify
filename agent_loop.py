# -*- coding: utf-8 -*-
import asyncio
import copy
import json
import math
import concurrent.futures
import contextvars
import logging
import os
import time
import queue
import threading
import re
from collections import deque
from operator import length_hint
from typing import List, Dict, Any, Optional, Callable, Tuple
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import yaml
import uuid

logger = logging.getLogger(__name__)

from context_manager import ContextManager, TurnRecord

from model_client import get_model_client, format_api_error, RequestAborted
from context_shed import (COMPACT_SECTION_SPEC, compress_with_shedding,
                          estimate_chars, estimate_tokens,
                          merge_adjacent_user_messages,
                          persist_large_result,
                          serialize_for_summary, shed_tool_results,
                          SUMMARY_HEADER)

# 召回提示与摘要正文的分隔行。构造（_summary_message_text_with_hints）与
# resume 接管时的剥离（_strip_summary_wrappers）共用同一常量，避免字面量漂移
# 导致包装剥不干净、随合并压缩反复嵌套。
RECALL_HINT_SEP = "--- 召回提示 ---"
from jify_tool import registry, ToolCall, should_parallel, _MAX_WORKERS
from tools.registry import set_agent_config, reset_agent_config, accepts_timeout_param
from tools.call_context import (
    CallContext, set_call_context, reset_call_context,
)
from event_bus import event_bus, UIEvent
from plugins.hook_manager import hook_manager



# Agent Loop 核心
@dataclass
class Message:
    """对话消息"""
    # message_id: Optional[str] = None
    role: str  # system / user / assistant / tool
    content: str
    tool_calls: Optional[List[Dict]] = None
    reasoning_content: Optional[str] = None
    tool_call_id: Optional[str] = None
    # Anthropic 扩展思考块（有序），须随 thinking 块原样回传以支持多轮工具调用
    thinking_blocks: Optional[List[Dict]] = None


@dataclass
class ModelConfig:
    """单个模型配置 —— 包含 provider / model / base_url / api_key 的完整配置"""
    name: str            # 显示名称，如 "gpt-4o", "deepseek-chat"；可带窗口标注如 "deepseek[1M]"
    provider: str        # openai | anthropic
    model: str           # 实际模型 ID，如 "gpt-4o-2024-08-06"
    base_url: str = ""
    api_key: str = ""
    extra_body: dict = field(default_factory=dict)
    context_window: int = 0  # 上下文窗口 token 数；0 表示未确定，加载时按标注/映射表/默认值填充


# 系列前缀 → 上下文窗口（token）。长前缀/更具体者在前，匹配到即返回。
# 依据各厂商公开的模型卡；SFT/蒸馏一般不改窗口，故按系列判断可靠。
# 第三方中转的自定义模型名匹配不上时走 _DEFAULT_CONTEXT_WINDOW。
_SERIES_CONTEXT_WINDOWS: tuple = (
    ("deepseek", 1_000_000),
    ("gpt-6", 1_000_000),
    ("gpt-5.5", 1_000_000),
    ("gpt-5", 1_000_000),
    ("o3", 200_000),
    ("claude", 1_000_000),
    ("gemini", 1_000_000),
    ("qwen3", 262_000),
    ("kimi-k2.7", 262_144),
    ("kimi", 1_000_000),
    ("glm", 1_000_000),
    ("grok", 2_000_000),
    ("mistral", 1_000_000),
    ("ernie", 1_000_000),
    ("minimax", 1_000_000),
    ("step", 1_000_000),
    ("mimo", 1_000_000),
)

_DEFAULT_CONTEXT_WINDOW = 1_000_000

_WINDOW_ANNOTATION_RE = re.compile(r"\[\s*([0-9]+(?:\.[0-9]+)?)\s*([KMG])\s*\]\s*$", re.IGNORECASE)
_WINDOW_UNIT = {"K": 1_000, "M": 1_000_000, "G": 1_000_000_000}


def _parse_window_annotation(name: str) -> int:
    """从 name 尾部的 [1M]/[256K]/[1.5M] 标注解析窗口 token 数，无标注返回 0。"""
    if not name:
        return 0
    m = _WINDOW_ANNOTATION_RE.search(name)
    if not m:
        return 0
    try:
        return int(float(m.group(1)) * _WINDOW_UNIT[m.group(2).upper()])
    except (ValueError, KeyError):
        return 0


def _series_context_window(model: str) -> int:
    """按实际模型 ID 的前缀查系列窗口，未命中返回 0。"""
    name = (model or "").lower()
    for prefix, window in _SERIES_CONTEXT_WINDOWS:
        if name.startswith(prefix):
            return window
    return 0


def resolve_context_window(mc: "ModelConfig") -> int:
    """确定模型窗口：显式标注 > 系列前缀 > 默认值。

    优先级如此排序是因为标注是用户声明、最可靠；系列映射基于「SFT 不改窗口」
    的经验，覆盖不到中转自定义名；默认值只在两者都失手时兜底。
    """
    w = _parse_window_annotation(mc.name)
    if w:
        return w
    w = _series_context_window(mc.model)
    if w:
        return w
    return _DEFAULT_CONTEXT_WINDOW


def derive_compress_params(window_tokens: int) -> dict:
    """按模型上下文窗口推导压缩相关参数（字符数）。

    全部以 1M 窗口下的既有取值为基准等比缩放，保证换窗口时各参数仍互相配套：
    单条工具结果闸门与条数门槛的配比不变，折叠段与摘要分块的比例不变。

    字符数按 token 数 ×2 粗算（与项目内 //2 换算保持一致，中文略偏保守）。
    """
    # 窗口未知（0）时复用窗口解析的兜底值，让「未知窗口」在整个模块里只有一个
    # 含义。此前这里写死 1，derive 出的 token 阈值是 int(1*0.85)==0，
    # _should_compress() 恒真 —— 每一轮都压缩、且压完仍判超阈的死循环。
    # 用条件替换而非 max 取大：0 是「未知」哨兵，替换成默认值；已知窗口原样
    # 保留，小窗口（128K/200K）不会被抬到 1M 而永远不触发压缩。
    w = int(window_tokens or 0) or _DEFAULT_CONTEXT_WINDOW
    ratio = w / 1_000_000
    window_chars = w * 2
    return {
        # 阈值取窗口的 85%，留余量给 system prompt、tool schemas 与输出。
        # 90% 时 MAX_TOKENS 预留（默认 32K）在小窗口模型上会吃掉大半余量
        # （128K 窗口只剩 12.8K 可用），85% 把余量提到 19.2K。
        "context_compress_threshold": int(window_chars * 0.85),
        # token 口径阈值：供「usage 锚定 + 增量估算」的压缩判定使用。
        # 与上面的字符阈值并存 —— 字符阈值仍派生各类字符预算（摘要上限、
        # 规则截断块大小、召回提示预算），那些本来就是字符量纲，不受影响。
        "context_compress_threshold_tokens": int(w * 0.85),
        # 降级分块的单块上限（1M 下 400000）
        "summary_chunk_chars": max(1000, int(400_000 * ratio)),
        # 单条工具结果闸门（1M 下 50000）
        "tool_result_max_chars": max(1000, int(50_000 * ratio)),
        # 摘要总量上限（字符）：取压缩阈值的 1/10，即窗口的 8.5%。
        # 与阈值同源派生而非写死常量：写死时小窗口下摘要自身可能超过整个
        # 窗口（32K 窗口的阈值仅 54k 字符，而旧常量是 120k），大窗口下又
        # 只占窗口的 6%，长任务的关键细节被无谓压掉。
        # 夹在 [8k, 250k]：下限保证简短摘要不被压到失去信息量，上限来自
        # 1M 窗口下的实测经验（约 200k 字符、100k token 仍留足输出余量）。
        # 注意 8k 下限在窗口 <=9.4k token 时会反过来超过窗口。
        "max_summary_chars": max(8_000, min(int(window_chars * 0.085), 250_000)),
    }


@dataclass
class AgentConfig:
    """Agent 配置"""
    model: str = "Jify-Code pas 5"
    provider: str = "openai"  # openai | anthropic
    base_url: str = "https://Jify.xy/v1"
    api_key: str = ""
    tool_delay: float = 0.0
    max_workers: int = 8
    tool_timeout: float = 120.0  # 单次工具调用超时（秒）
    approval_tool_timeout: float = 180.0  # 审批类工具外层超时（秒），须大于审批等待 120s
    max_iterations: int = 5000  # 单轮最大迭代数（长程任务按天计，需覆盖数小时~一天的迭代）
    # 单轮内允许的紧急压缩次数上限；0 表示不限制。
    # 默认不限：额度是「整个 run() 共用一个计数器」，而一次长任务里可能发生
    # 多次独立的溢出（压下第一次，任务继续跑，攒满又来一次）。限死次数会让
    # 第二次溢出在阶梯还没走完时就被判定失败。真正的终止保障在阶梯内部：
    # 每阶做完都记标记（_emergency_history_done / _emergency_all_done），
    # 全部走过仍被拒即返回 False，天然有界。
    emergency_compress_limit: int = 0
    extra_body: dict = field(default_factory=dict)  # 附加到 API 请求体的参数，按 provider 自行配置
    # 运行时的思考强度档位（desktop 顶栏选择）。None/空串=跟随模型配置与供应商默认；
    # 取值 none/low/medium/high。不写入 config.yaml，只作用于当前会话实例。
    reasoning_effort_override: Optional[str] = None
    plugins_dir: str = "~/.jify/plugins" # 目录
    SelfEvolutionModel: str= ""
    SelfEvolutionTurn: int = 8  # 每 N 轮做一次画像提取
    enabled_plugins: Optional[List[str]] = None  # None = 全部加载
    context_compress_threshold: int = 1700000  # 字符口径阈值：派生摘要上限/规则截断块/召回提示等字符预算。按 1M 窗口（约 200 万字符）留 15% 余量得出
    context_compress_threshold_tokens: int = 850000  # token 口径阈值：压缩判定用（usage 锚定 + 增量估算）。按 1M 窗口留 15% 余量得出，不开放配置
    summary_chunk_chars: int = 400000  # 降级分块压缩时单块字符上限（整段压缩失败后才用）
    # 摘要总量上限（字符）：由模型窗口派生（窗口的 8.5%，夹在 [8k, 250k]）。
    # 与 context_compress_threshold 同源，供 ContextManager 的二次压缩判定
    # 与 _summary_total_cap 的兜底截断共用，避免两处各用一套判据。
    max_summary_chars: int = 170000
    summary_parallel_workers: int = 2  # 分段摘要并行度（1 = 串行），兼顾限流风险与折叠延迟
    summary_timeout: float = 120.0  # 摘要单次请求超时（秒），最多 2 次尝试（合计 240s 上限）。超时后走规则兜底，不会卡死主线程
    # 工具结果摄入侧闸门（级 0）：超限即落盘，上下文只留 preview，避免巨型结果先进上下文再压
    tool_result_max_chars: int = 50000  # 单条工具结果上限（字符），<=0 关闭闸门
    tool_result_preview_chars: int = 2000  # 落盘后上下文中保留的 preview 字符数
    # 压缩侧级 1 减重：超阈值后先把工具结果换成占位符（零 LLM），收敛则免掉摘要调用
    tool_shed_enabled: bool = True  # 总开关
    tool_shed_keep_recent: int = 8  # 按出现顺序保留最近 N 条工具结果原文（工作现场）
    # 绝对收益门槛（token）：>0 时省不够就不动手，0 表示不设门槛。
    # 默认 0：走到清理这一步时首要目标是腾空间，不是评估划不划算。设门槛会让
    # 「候选少但每条都很大」这种最该清理的场景被整体拒掉，一条都不清。
    tool_shed_min_saved_tokens: int = 0
    # 全量压缩后按「轮次组」原样保留的最近组数（组的起点是一条真实 user 消息）。
    # 保留最近一组让模型压完仍看得到
    # 上一次的完整工具输出，避免立刻重跑同一条命令。
    # 固定 1，不开放配置：保留组不会进摘要，而压缩写回是「整体替换 + 清空
    # pending」，>1 时被保留的前几组既没进摘要、也无人登记，下一轮 boundary
    # 会越过它们，走零 LLM 前缀替换时被当作「已压缩」删掉。1 恰好是本轮，
    # 下一轮 end_turn 会先登记 pending，因此安全。
    # 字段保留而非直接写死字面量：_keep_tail_start 的切点逻辑仍按通用 N 实现，
    # 将来修好保留组的登记后放开即可。
    compact_keep_groups: int = 1
    models: List[ModelConfig] = field(default_factory=list)  # 多模型配置列表
    active_model_name: Optional[str] = None  # 当前激活的模型配置名，None 表示 config.yaml 首个默认
    # 最近一次 activate_model 失败的原因（空串表示无失败）。切换是「要么全改要么
    # 全不改」，光靠 bool 返回值调用方分不清是名字写错还是连不通，故单独留字段。
    last_activate_error: str = ""

    @classmethod
    def load_from_yaml(cls, path: str = None) -> "AgentConfig":
        """
        从 ~/.jify/config.yaml 加载配置，缺失字段用默认值填充。

        优先级：config.yaml 的值 > AgentConfig 的默认值
        """
        if path is None:
            path = os.path.expanduser("~/.jify/config.yaml")
        defaults = cls()

        if not os.path.exists(path):
            return defaults

        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

        # 解析 models 列表
        models_raw = raw.get("models", [])
        models = []
        for entry in (models_raw if isinstance(models_raw, list) else []):
            if isinstance(entry, dict):
                mc = ModelConfig(
                    name=entry.get("name", ""),
                    provider=entry.get("provider", "openai"),
                    model=entry.get("model", ""),
                    base_url=entry.get("base_url", ""),
                    api_key=entry.get("api_key", ""),
                    extra_body=entry.get("extra_body", {}),
                )
                mc.context_window = resolve_context_window(mc)
                models.append(mc)

        # 只解析 models 列表：有则取第一个，否则回退到默认值。
        if models:
            first = models[0]
            model = first.model
            provider = first.provider
            base_url = first.base_url
            api_key = first.api_key
            extra_body = first.extra_body
            active_window = first.context_window
        else:
            model = defaults.model
            provider = defaults.provider
            base_url = defaults.base_url
            api_key = defaults.api_key
            extra_body = defaults.extra_body
            fallback = ModelConfig(
                name=model,
                provider=provider,
                model=model,
                base_url=base_url,
                api_key=api_key,
            )
            fallback.context_window = resolve_context_window(fallback)
            active_window = fallback.context_window
            models.append(fallback)

        # 压缩参数按激活模型的窗口派生，不再开放配置：
        # 阈值配大会导致折叠不及时而 API 溢出，配小则频繁折叠浪费 token，
        # 且其余参数需与阈值配套缩放，单独配置容易互相矛盾。
        derived = derive_compress_params(active_window)

        return cls(
            model=model,
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            max_iterations=raw.get("max_iterations", defaults.max_iterations),
            emergency_compress_limit=raw.get("emergency_compress_limit", defaults.emergency_compress_limit),
            tool_delay=raw.get("tool_delay", defaults.tool_delay),
            max_workers=raw.get("max_workers", defaults.max_workers),
            tool_timeout=raw.get("tool_timeout", defaults.tool_timeout),
            approval_tool_timeout=raw.get("approval_tool_timeout", defaults.approval_tool_timeout),
            extra_body=extra_body,
            plugins_dir=raw.get("plugins_dir", defaults.plugins_dir),
            SelfEvolutionModel=raw.get("SelfEvolutionModel", defaults.SelfEvolutionModel),
            SelfEvolutionTurn=raw.get("SelfEvolutionTurn", defaults.SelfEvolutionTurn),
            enabled_plugins=raw.get("enabled_plugins", defaults.enabled_plugins),
            # 压缩五参数全部按激活模型窗口派生，不开放配置：
            # 阈值配大会导致折叠不及时而 API 溢出，配小则频繁折叠浪费 token；
            # 其余四个需与阈值配套缩放，单独配置容易互相矛盾。
            context_compress_threshold=derived["context_compress_threshold"],
            context_compress_threshold_tokens=derived["context_compress_threshold_tokens"],
            summary_chunk_chars=derived["summary_chunk_chars"],
            max_summary_chars=derived["max_summary_chars"],
            summary_parallel_workers=raw.get("summary_parallel_workers", defaults.summary_parallel_workers),
            summary_timeout=raw.get("summary_timeout", defaults.summary_timeout),
            tool_result_max_chars=derived["tool_result_max_chars"],
            tool_result_preview_chars=raw.get("tool_result_preview_chars", defaults.tool_result_preview_chars),
            tool_shed_enabled=raw.get("tool_shed_enabled", defaults.tool_shed_enabled),
            tool_shed_keep_recent=raw.get("tool_shed_keep_recent", defaults.tool_shed_keep_recent),
            tool_shed_min_saved_tokens=raw.get("tool_shed_min_saved_tokens", defaults.tool_shed_min_saved_tokens),
            # compact_keep_groups 不从这里读：固定用默认值 1（理由见字段定义处）
            models=models,
        )

    def get_model_config(self, name: str) -> Optional[ModelConfig]:
        """根据名称查找模型配置"""
        for m in self.models:
            if m.name == name:
                return m
    @property
    def model_names(self) -> List[str]:
        """
        返回所有已配置的模型名称
        """
        return [m.name for m in self.models]

    def activate_model(self, name: str, verify: bool = False,
                       should_stop: Optional[Callable[[], bool]] = None) -> bool:
        """激活指定模型配置 —— 同步 provider / model / base_url / api_key / extra_body

        压缩五参数随模型的上下文窗口一起重算：切换到不同窗口的模型时，
        阈值与分块、闸门必须同步缩放，否则会出现「阈值按旧窗口、实际窗口更小」
        导致的溢出。

        窗口来源只有两处，都是本地可确定的信息，不发任何探测请求：
        name 尾部的显式标注（如 35B[1M]）优先，其次系列前缀映射与默认值。

        Args:
            name: 模型配置名
            verify: 切换前先同步发一条最小请求确认目标模型此刻可连通，通了才
                真的切。它只判连通性，不回读内容、不据此推断窗口。
            should_stop: 中断探针（返回 True 表示用户已请求中断），仅 verify 时
                使用：命中即放弃本次连通性检查，不切换。

        Returns:
            模型是否存在、通过校验并已切换。失败原因写在 self.last_activate_error。
        """
        self.last_activate_error = ""
        mc = self.get_model_config(name)
        if not mc:
            self.last_activate_error = f"未找到模型配置: {name}"
            return False
        # 校验放在写任何字段之前：连不通就别动现场，否则用户当前这轮对话
        # 已经被换到不可用的端点上，压参数也一起被改成了错的值。
        if verify:
            ok, reason = self.check_model_connectivity(mc, should_stop=should_stop)
            if not ok:
                self.last_activate_error = reason or "连通性检查失败"
                return False
        self.model = mc.model
        self.provider = mc.provider
        self.base_url = mc.base_url
        self.api_key = mc.api_key
        self.extra_body = (mc.extra_body or {}).copy()
        self.active_model_name = name
        # 用户显式标注的窗口最权威（如 35B[1M]）：切换时从 name 重新解析，
        # 不信任内存里可能被其他路径改写过的 context_window。
        annotated = _parse_window_annotation(mc.name)
        if annotated:
            mc.context_window = annotated
        derived = derive_compress_params(mc.context_window)
        self.context_compress_threshold = derived["context_compress_threshold"]
        self.context_compress_threshold_tokens = derived["context_compress_threshold_tokens"]
        self.summary_chunk_chars = derived["summary_chunk_chars"]
        # 改这里只影响 config；已创建的 ContextManager 持有构造时的快照，
        # 不会跟随。切到更小窗口的模型后，摘要二次压缩判定仍按旧上限。
        self.max_summary_chars = derived["max_summary_chars"]
        self.tool_result_max_chars = derived["tool_result_max_chars"]
        return True

    # 连通性检查的单次超时。正常 1~2s 返回，不可用时也快速放行。
    _CONNECT_TIMEOUT = 8.0
    # 只要模型回一个字，够判定链路通了。给 16 是留出推理模型的最小生成量，
    # 压到 1 会被部分端点以「max_tokens 过小」直接 400，误判成不可用。
    _CONNECT_MAX_TOKENS = 16

    def check_model_connectivity(self, mc: "ModelConfig",
                                 should_stop: Optional[Callable[[], bool]] = None
                                 ) -> Tuple[bool, str]:
        """同步发一条最小请求，确认目标模型此刻可连通。

        只回答「能通吗」：单次尝试、极小输出、不回读内容。不做窗口推断 ——
        连通性与上下文窗口是两件事，拿前者的结果当后者用只会把压缩判据带偏。

        可中断：should_stop 命中时放弃本次检查并返回失败（不切换）；
        同时掐掉在途连接，不等读超时。

        Returns:
            (是否可连通, 失败原因)。失败原因已由 format_api_error 收敛成
            一行人类可读文本，可直接展示给用户；被中断时为「已中断」。
        """
        try:
            client = get_model_client(
                mc.provider, api_key=mc.api_key,
                base_url=mc.base_url, timeout=self._CONNECT_TIMEOUT,
                # SDK 自带重试会叠在单次尝试之上（默认 2 次），关掉
                max_retries=0)
            client.chat(
                messages=[{"role": "user", "content": "输出 1"}],
                tool_schemas=[],
                model=mc.model,
                stream=False,
                max_tokens=self._CONNECT_MAX_TOKENS,
                # 单次尝试：切换模型不该被重试链拖住，失败就如实报错
                retry_timeout_seq=(self._CONNECT_TIMEOUT,),
                should_stop=should_stop,
                # 中断时连底层 socket 一起掐掉，不等读超时
                shutdown_on_abort=True,
            )
            return True, ""
        except RequestAborted:
            logger.debug("connectivity check aborted for %s", mc.name)
            return False, "已中断"
        except KeyboardInterrupt:
            # 非 TTY 兜底路径下 Ctrl+C 直接抛到这一层：与 should_stop 命中
            # 同样处理，不改切模型
            logger.debug("connectivity check interrupted for %s", mc.name)
            return False, "已中断"
        except Exception as e:
            logger.debug("connectivity check failed for %s: %s", mc.name, e)
            try:
                return False, format_api_error(e)
            except Exception:
                return False, str(e)[:160]


# 运行时思考强度档位（空串 = 默认，不覆盖）。desktop 顶栏的选项与 WS 协议取值同源。
EFFORT_LEVELS = ("", "none", "low", "medium", "high")

# 档位 → 各模型族实际接受的 wire 值。表中没有的族/档位一律不注入参数：
# 宁可该模型上档位不生效，也不要发出会被远端 400 的字段。
# 取值依据：各厂商官方文档（DeepSeek/百炼/智谱/Kimi），并对照 Claude Code、Codex 实际发出的请求做交叉验证，
# 并用真实 key 逐个档位实测过（非法取值返回 400/422 的模型按允许列表收敛）。
_EFFORT_WIRE = {
    # 官方映射：medium→high、xhigh→high、minimal→low、max/ultra→max，原样传均被接受
    "deepseek": {"minimal": "low", "low": "low", "medium": "medium", "high": "high",
                 "xhigh": "high", "max": "max", "ultra": "max"},
    # 实测允许 none/minimal/low/medium/high/xhigh/max，原样透传即可
    "glm": {"minimal": "low", "low": "low", "medium": "medium", "high": "high",
            "xhigh": "xhigh", "max": "max", "ultra": "max"},
    # Qwen4-Max: low/high/xhigh（medium→high）；Qwen3.8: low/medium/xhigh（high→xhigh）
    "qwen": {"minimal": "low", "low": "low", "medium": "medium", "high": "high",
             "xhigh": "xhigh", "max": "xhigh", "ultra": "xhigh"},
    # Kimi K3 官方只支持 low/high/max，medium 落到 high（未知值会被静默忽略，不能原样传）
    "kimi": {"minimal": "low", "low": "low", "medium": "high", "high": "high",
             "xhigh": "max", "max": "max", "ultra": "max"},
    # OpenAI Chat Completions 顶层 reasoning_effort
    "gpt": {"minimal": "minimal", "low": "low", "medium": "medium", "high": "high",
            "xhigh": "xhigh", "max": "max"},
    # Claude 带 effort capability 的模型（sonnet/opus 4-6+、5 系列）
    "claude": {"low": "low", "medium": "medium", "high": "high",
               "xhigh": "xhigh", "max": "max"},
    # MiMo OpenAI 端点：reasoning_effort 枚举 none/low/medium/high（实测，minimal/xhigh 会被 400）
    "mimo": {"minimal": "low", "low": "low", "medium": "medium", "high": "high"},
    # MiniMax Anthropic 端点：output_config.effort 实测允许 low/medium/high/xhigh/max
    "minimax": {"minimal": "low", "low": "low", "medium": "medium", "high": "high",
                "xhigh": "xhigh", "max": "max", "ultra": "max"},
}

# 旧 Claude（4-5 及更早）没有 effort 参数，只能用 thinking.budget_tokens 表达档位
_CLAUDE_BUDGET = {"minimal": 2048, "low": 2048, "medium": 4096, "high": 8192,
                  "xhigh": 16384, "max": 32768}

_CLAUDE_EFFORT_RE = re.compile(
    r"^claude-(?:sonnet|opus)-4-(?:6|7|8)(?:-|$)|^claude-(?:opus|sonnet|haiku|fable|mythos)-5",
    re.IGNORECASE,
)


def _model_family(model: str) -> str:
    """按模型名前缀识别厂商族；未知返回空串（不注入任何思考参数）。"""
    m = (model or "").lower()
    for prefix, family in (
        ("claude", "claude"), ("deepseek", "deepseek"), ("qwen", "qwen"),
        ("glm", "glm"), ("kimi", "kimi"), ("moonshot", "kimi"),
        ("minimax", "minimax"), ("mimo", "mimo"), ("gpt", "gpt"),
        ("o1", "gpt"), ("o3", "gpt"), ("o4", "gpt"),
    ):
        if m.startswith(prefix):
            return family
    return ""


def _strip_effort_fields(extra: dict) -> None:
    """去掉 extra_body 中残留的思考强度字段（保留 output_config 的其他键）。"""
    extra.pop("reasoning_effort", None)
    oc = extra.get("output_config")
    if isinstance(oc, dict) and "effort" in oc:
        oc = dict(oc)
        oc.pop("effort", None)
        if oc:
            extra["output_config"] = oc
        else:
            extra.pop("output_config", None)


def _apply_thinking_off(extra: dict, family: str, proto: str, model: str) -> bool:
    """关闭思考。返回是否真的注入了字段（False = 该模型无法关闭，保持原样）。"""
    if family == "gpt":
        # GPT-6 系列不支持 reasoning_effort=none；Chat Completions 也无通用关闭字段
        if model.startswith("gpt-5.1") or model.startswith("gpt-5.2"):
            _strip_effort_fields(extra)
            extra["reasoning_effort"] = "none"
            return True
        return False
    if proto == "anthropic":
        if family not in ("deepseek", "glm", "qwen", "claude", "minimax", "mimo", "kimi"):
            return False
        _strip_effort_fields(extra)
        extra["thinking"] = {"type": "disabled"}
        return True
    if family == "qwen":
        _strip_effort_fields(extra)
        extra["enable_thinking"] = False
        return True
    if family in ("deepseek", "glm", "kimi", "mimo"):
        _strip_effort_fields(extra)
        extra["thinking"] = {"type": "disabled"}
        return True
    return False


def _apply_thinking_level(extra: dict, family: str, proto: str, model: str, effort: str) -> bool:
    """设置思考强度档位。返回是否真的注入了字段。"""
    if family == "minimax":
        # M3 通过 thinking adaptive/disabled 开关；Anthropic 端点支持 output_config.effort
        _strip_effort_fields(extra)
        extra["thinking"] = {"type": "adaptive"}
        wire = _EFFORT_WIRE["minimax"].get(effort)
        if proto == "anthropic" and wire:
            oc = dict(extra.get("output_config") or {})
            oc["effort"] = wire
            extra["output_config"] = oc
        return True
    if family == "mimo":
        # MiMo 只有 thinking 开关；OpenAI 端点支持顶层 reasoning_effort，Anthropic 端点无 effort
        _strip_effort_fields(extra)
        if proto == "anthropic":
            extra["thinking"] = {"type": "enabled"}
            return True
        wire = _EFFORT_WIRE["mimo"].get(effort)
        if not wire:
            return False
        extra["thinking"] = {"type": "enabled"}
        extra["reasoning_effort"] = wire
        return True
    wire = _EFFORT_WIRE.get(family, {}).get(effort)
    if not wire:
        return False
    _strip_effort_fields(extra)
    if family == "gpt":
        extra["reasoning_effort"] = wire
        return True
    if family == "claude":
        if _CLAUDE_EFFORT_RE.search(model):
            extra["thinking"] = {"type": "adaptive"}
            oc = dict(extra.get("output_config") or {})
            oc["effort"] = wire
            extra["output_config"] = oc
        else:
            extra["thinking"] = {"type": "enabled",
                                 "budget_tokens": _CLAUDE_BUDGET.get(effort, 4096)}
        return True
    if proto == "anthropic":
        extra["thinking"] = {"type": "enabled"}
        oc = dict(extra.get("output_config") or {})
        oc["effort"] = wire
        extra["output_config"] = oc
        return True
    # openai 协议：百炼/通义的开关字段是 enable_thinking，其余沿用 thinking
    if family == "qwen":
        extra["enable_thinking"] = True
        extra["reasoning_effort"] = wire
        return True
    extra["thinking"] = {"type": "enabled"}
    extra["reasoning_effort"] = wire
    return True


def _merge_extra_body(config: "AgentConfig", apply_effort: bool = True) -> Tuple[dict, bool]:
    """组装发往 API 的 extra_body，返回 (extra_body, 是否注入了思考强度参数)。

    优先级：运行时档位选择 > config.extra_body 显式配置 > 供应商默认。
    apply_effort=False 供模型拒收思考参数后的降级重试使用。
    """
    model = (config.model or "").lower()
    base_url = (config.base_url or "").lower()
    defaults = {}
    # GLM 思考默认开启（与原 _get_provider_extra_body 行为一致）
    if "bigmodel.cn" in base_url or model.startswith("glm"):
        defaults["thinking"] = {"type": "enabled"}

    cfg_extra = dict(config.extra_body or {})
    # config 里的 reasoning_effort 走统一映射；原样透传给 anthropic 网关会成未知字段
    legacy_effort = cfg_extra.pop("reasoning_effort", None)

    extra = dict(defaults)
    extra.update(cfg_extra)

    if not apply_effort:
        return extra, False

    override = getattr(config, "reasoning_effort_override", None)
    effort = override if override not in (None, "", "default") else legacy_effort
    if effort in (None, "", "default"):
        return extra, False

    family = _model_family(config.model)
    if not family:
        return extra, False
    proto = "anthropic" if config.provider in ("anthropic", "claude") else "openai"

    if effort == "none":
        return extra, _apply_thinking_off(extra, family, proto, model)
    return extra, _apply_thinking_level(extra, family, proto, model, effort)


def _is_effort_rejected_error(exc: Exception) -> bool:
    """实测各家的参数校验状态码不统一：有的 400（glm/kimi/mimo/MiniMax），
    有的 422（DeepSeek 反序列化校验），故两者都认。
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status not in (400, 422):
        return False
    text = str(exc).lower()
    unsupported = ("not support", "unsupported", "not permitted", "extra inputs",
                   "unknown", "unknown variant", "invalid", "unexpected",
                   "非法", "must be one of", "allowed:", "only type=enabled")
    if "effort" in text and any(k in text for k in unsupported):
        return True
    if "thinking" in text and any(k in text for k in unsupported):
        return True
    return False



# Agent Loop
def _resolve_tool_timeout(td, config: "AgentConfig") -> float:
    """
    解析单次工具调用的外层超时（秒）。

    优先级：工具显式注册 timeout > config.tool_timeout，
    其中审批类工具（requires_approval=True）最低取 config.approval_tool_timeout
    （须 > 审批等待 120s，否则用户批准了、文件也改了，但外层已报假超时）。

    注意 approval_tool_timeout 是下限而非候选值：即便是显式注册了 timeout 的
    审批类工具，也必须在两者中取大，否则审批保护会被显式值绕过。
    """
    if td and td.timeout is not None:
        timeout = td.timeout
    else:
        timeout = config.tool_timeout
    if td and td.requires_approval:
        timeout = max(timeout, config.approval_tool_timeout)
    return timeout


# 单次调用超时的硬上限（秒）。工具参数里的 timeout 来自模型，属外部输入，
# 不设上限时一次调用就能把外层超时推到任意大，等于变相取消超时保护。
_MAX_CALL_TIMEOUT = 3600.0

# 参数 timeout 之外留给工具「超时后收尾」的余量：内层 subprocess/future 超时后
# 还要返回结果、写输出，外层必须略大于内层，否则外层先超时会误报。
_CALL_TIMEOUT_MARGIN = 30.0


def _resolve_call_timeout(td, config: "AgentConfig", args: Any = None) -> float:
    """解析单次工具调用超时 = 注册值/配置档 与 参数 timeout 取大。

    模型的工具参数里可以带 timeout（如 code_sandbox 跑长样本、team_delegate 等长任务），
    旧实现完全忽略它，导致这些参数被外层超时提前掐断且模型无从知晓。

    规则：
    - 仅当工具接受 timeout 参数时才认参数值（判定见 registry.accepts_timeout_param）；
    - 只放大不放小：参数需严格大于基准值才生效，避免模型把快工具压到 1s；
    - 参数非法（非数字 / bool / 非正数 / NaN / inf）时忽略，回落基准值；
    - 叠加余量后封顶 _MAX_CALL_TIMEOUT，params 是外部输入不能无限放大。
    """
    base = _resolve_tool_timeout(td, config)
    if not isinstance(args, dict):
        return base
    raw = args.get("timeout")
    # bool 是 int 子类，必须显式排除；NaN/inf 会让后续比较全部失效，也排除
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return base
    if not math.isfinite(raw):
        return base
    if raw <= 0 or float(raw) <= base:
        return base
    if not accepts_timeout_param(td.handler if td else None):
        return base
    return min(float(raw) + _CALL_TIMEOUT_MARGIN, _MAX_CALL_TIMEOUT)


def _submit_daemon(fn, *args):
    """在 daemon 线程中执行 fn，返回 (Future, CallContext)。

    不用 ThreadPoolExecutor 的原因：concurrent.futures.thread 会把每个 worker
    注册进 atexit，解释器退出时要 join 全部 worker。工具永久 hang 时线程无法强杀，
    这些 worker 会让进程退不出去（CLI 卡在退出）。

    daemon 线程不参与 atexit join，超时后可直接丢弃。
    限制仍在：Python 无法强杀线程；但通过 CallContext，工具登记的外部资源
    （子进程 / 容器）可在超时后被真正终止，工具线程随之自行返回。

    必须用 copy_context().run 而非裸线程：裸 threading.Thread 不继承 contextvars，
    工具将拿不到调用上下文（也无法登记 killer）。
    """
    fut: concurrent.futures.Future = concurrent.futures.Future()
    ctx = CallContext()
    parent = contextvars.copy_context()

    def _runner():
        # cancel() 生效时不执行 fn，语义与 executor 一致
        if not fut.set_running_or_notify_cancel():
            return

        def _inner():
            token = set_call_context(ctx)
            try:
                return fn(*args)
            finally:
                reset_call_context(token)

        try:
            fut.set_result(parent.run(_inner))
        except BaseException as e:  # 含 SystemExit，保证 Future 一定有结果
            fut.set_exception(e)

    threading.Thread(target=_runner, daemon=True, name="jify-tool-call").start()
    return fut, ctx


# 用户中断时 _await_tool 的返回哨兵。不能用 None：工具 handler 本身可能返回 None
# （表示"无输出"），二者混在一起会让正常空结果被误判成中断。
_TOOL_INTERRUPTED = object()

# 工具等待的轮询间隔：兼顾「中断后尽快退出」与「不空转 CPU」。
# 0.2s 意味着用户点停止后最多 200ms 工具就会被 cancel，与 CLI 的
# KeyboardInterrupt 即时性处于同一量级，肉眼看不出差别。
_TOOL_POLL_INTERVAL = 0.2


def _await_tool(future, call_ctx, interrupt_event, timeout: float):
    """等待工具结果，期间可被用户中断。

    future.result(timeout) 只在「工具自己返回」或「等满 timeout」时才醒，
    用户点了停止它完全无感——工具子进程会一直跑到自己结束，这期间
    AgentLoop.run 不返回，上层判「任务运行中」，新提问被拒。

    改为短周期轮询 + 多信号检查（interrupt 事件 / 取消信号 / 审批 break）：
    命中即 cancel() 终止已登记的子进程与容器，立刻返回哨兵，不再等工具跑完。
    语义与 CLI 的 Ctrl+C 路径对齐（那里是 KeyboardInterrupt 从
    future.result 抛出后 cancel）。

    Returns:
        工具结果；被中断时返回 _TOOL_INTERRUPTED。
    Raises:
        concurrent.futures.TimeoutError: 等满 timeout 仍未完成。
        其他异常: 工具自身抛出的异常，原样上抛。
    """
    from tools.approval import break_requested, service_pending_approval

    deadline = time.time() + timeout
    while True:
        # 先查信号再等：若在上一轮等待期间被中止，这里立刻退出。
        # break_requested 是审批选「中断」的通道，与 interrupt() 并列。
        if (interrupt_event.is_set() or call_ctx.cancel_event.is_set()
                or break_requested.is_set()):
            call_ctx.cancel()
            return _TOOL_INTERRUPTED
        # 趁等待工具的空档服务审批：工具线程只登记请求，渲染必须由主线程做，
        # 而主线程此刻正停在这个轮询循环里，是唯一能安全占用终端的位置。
        service_pending_approval()
        # 审批等待不计入工具执行预算：等人按回车不是工具在跑，这段时长已记在
        # call_ctx 上（见 request_approval），此处把 deadline 相应后移。
        remaining = call_ctx.effective_deadline(deadline) - time.time()
        if remaining <= 0:
            raise concurrent.futures.TimeoutError()
        # 用 wait() 而不是 future.result(timeout)：3.11+ 起
        # concurrent.futures.TimeoutError 就是内置 TimeoutError，若靠 except 分支
        # 区分「轮询没等到」和「工具自己抛了 TimeoutError」，后者会被当成轮询超时
        # 吞掉——工具明明已经失败，这里却继续空等到 deadline，最终误报成工具超时。
        # wait() 返回 done 集合，等待超时只是返回空集合，从不抛异常，两者可以干净区分。
        done, _ = concurrent.futures.wait(
            [future], timeout=min(_TOOL_POLL_INTERVAL, remaining))
        if done:
            # 已完成：result() 不会阻塞，工具自身的异常（含 TimeoutError）原样抛出
            return future.result()


def _tool_timeout_result(timeout: float, ctx: Optional[CallContext] = None) -> str:
    """构造超时结果。

    必须如实告知当前处于哪种状态，两者对模型的下一步决策完全不同：

    - 已终止：工具登记的外部资源（子进程 / 容器）已被杀掉，执行确实停住了，
      但副作用可能只做了一半（命令跑到中途、文件写了一半）。
    - 无法终止：Python 线程无法强杀，工具仍在后台跑，副作用还在持续发生。

    若不说清楚，模型会把两种情况都当成「失败」直接重试，导致重复执行。
    """
    results = list(ctx.kill_results) if ctx is not None else []
    summary = ctx.summary() if ctx is not None else None

    if results:
        all_ok = all(ok for _, ok, _ in results)
        if all_ok:
            head = (
                f"工具执行超时（{timeout:g}s），已停止等待并终止其占用的外部资源"
                f"（{summary}）。执行已确实停止，但副作用可能已部分发生"
                "（如命令执行到中途、文件未写完）。"
            )
            payload = {"timed_out": True, "terminated": True}
        else:
            head = (
                f"工具执行超时（{timeout:g}s），已尝试终止其外部资源，部分失败"
                f"（{summary}）。残留资源可能仍在运行。"
            )
            payload = {"timed_out": True, "terminated": False, "may_still_be_running": True}
    else:
        head = (
            f"工具执行超时（{timeout:g}s），已停止等待并发出取消信号。"
            "支持协作式取消的工具会在下一个检查点退出；其余工具仍会继续在后台运行，"
            "其副作用可能仍持续发生。"
        )
        payload = {
            "timed_out": True,
            "terminated": False,
            "cancel_requested": True,
            "may_still_be_running": True,
        }

    payload["error"] = head + "请先检查实际状态再决定是否重试，避免重复执行。"
    return json.dumps(payload, ensure_ascii=False)


def _result_is_error(raw: str) -> bool:
    """判断工具结果字符串是否表示失败。

    error 字段按真值判断而非「键存在」：code_sandbox 正常完成时返回
    {"success": true, "error": null}，用 `"error" in parsed` 会把成功误判成失败。
    """
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, dict) and bool(parsed.get("error"))


def _sanitize_tool_calls_for_transport(tool_calls: List[Dict]) -> List[Dict]:
    """回传前把非法 arguments 换成 "{}"，只影响线上请求，不动本地记录。

    参数不完整/半截 JSON 会被 _execute_tools 拒绝执行，但 assistant 消息带着原始串
    留在历史里，之后每一轮都会随请求重发。校验 arguments 的网关会因此一直 400，
    且这条坏消息不会自己消失。这里给出合法占位，避免把一次参数异常变成持久故障。
    返回新对象：调用方后续还要拿原始 arguments 做拒绝执行的判定。
    """
    out = []
    for tc in tool_calls:
        fn = tc.get("function", {})
        raw = fn.get("arguments", "")
        if isinstance(raw, str) and raw.strip():
            try:
                json.loads(raw)
            except ValueError:
                tc = {**tc, "function": {**fn, "arguments": "{}"}}
        out.append(tc)
    return out


def _timed_out_call(tc: "ToolCall", timeout: float, elapsed: float,
                    ctx: Optional[CallContext] = None) -> "ToolCall":
    """为超时的工具调用构造独立结果对象。

    不复用原对象：后台线程仍在运行，若它稍后回写 tc.result，会与超时结果产生竞态，
    导致同一次调用在 messages 里出现「先报超时、后变成成功」的不一致记录。
    """
    return ToolCall(
        id=tc.id,
        name=tc.name,
        args=tc.args,
        result=_tool_timeout_result(timeout, ctx),
        duration=elapsed,
        error=True,
    )


_COMPACT_RETRY_MARKER = "[上下文压缩重试锚点]"


class AgentLoop:
    """
    Agent 循环核心类
    """

    def __init__(self, model_client: Optional[Any] = None,
                 agent_config: Optional[AgentConfig] = None,
                 abortable_request: bool = True):
        self.messages: List[Message] = []
        self.iteration_count = 0
        self._interrupt_requested = False
        self._interrupt_event = threading.Event()  # 中断事件
        # 发出请求后是否允许「放弃等待」。开启时请求丢进后台线程、主线程轮询中断
        # 信号，点停止可立刻返回（代价：被丢弃的请求要等自身超时才释放连接）。
        # 关闭时请求在主线程同步阻塞，只有 Ctrl+C 能打断——CLI 就靠这个让中断
        # 直接把 socket 掐掉。跨线程的调用方（桌面端/WebUI/后台任务）没有信号
        # 可用，必须开启，否则点停止只能干等超时。
        self._abortable_request = abortable_request
        # 优先用外部注入的配置，否则从 config.yaml 加载，再否则用默认值
        self.config = agent_config or AgentConfig.load_from_yaml()
        self._injected_client = model_client

        # 会话级上下文管理器（增量压缩，每 3 轮通过 LLM 追加摘要到旁路，不干扰当前上下文，只方便最后的替换）
        # 注意 max_summary_chars 是构造时快照：activate_model 改的是 config，
        # 不会回写到已创建的 ctx。运行时切到窗口更小的模型后，二次压缩判定
        # 仍按旧窗口的上限，可能偏大而不触发（摘要涨过新窗口却不压）。
        self.ctx = ContextManager(summarizer=self._summarize,
                                      max_summary_chars=self.config.max_summary_chars)

        # 会话持久化（cli.py 退出时保存到 SQLite）
        self._session_messages: List[Message] = []
        self._session_messages_lock = threading.Lock()
        self._session_id: Optional[str] = None
        # 本 Agent 所属的 team 会话标识（空 = 走 team 的默认槽位，即旧行为）。
        # 同一个 team 池只服务一个会话，靠它把 worker 池/黑板隔离开。
        self.team_key: str = ""
        # 保护 _session_id 的「检查-创建-赋值」序列：save_conversation 与
        # _persist_stream 可能在不同线程并发执行（gateway 断开时 save 走
        # to_thread，而 agent.run 仍在另一线程持续写 stream），无锁会导致
        # 两边同时看到 None、各建一个 session，stream 与 messages 挂到不同 id 上
        self._session_id_lock = threading.Lock()
        # sessions 表里是否已为本会话建过行。会话行延迟到首次产生内容时才落库，
        # 避免「只建连接 / 新建后一言不发 / 刷新页面」留下空壳会话记录。
        self._session_row_created: bool = False
        self._resume_messages: List[Message] = []  # /resume 加载的历史消息
        # resume 会话保存时记录的上下文用量（token 估算 + 覆盖的消息条数），
        # 注入历史后用作估算基线，避免首轮退回全量估算（字符口径高估会提前压缩）
        self._resume_context_tokens: int = 0
        self._resume_context_msg_count: int = 0
        self._last_api_error: Optional[str] = None
        # 拒收思考强度参数的模型（400 后 latch，后续请求直接跳过注入，不反复撞错）
        self._effort_rejected_models: set = set()
        self._emergency_count: int = 0  # 本轮紧急压缩累计次数，run() 开始时复位（见 emergency_compress_limit）
        # 本轮是否已做过「压缩历史」。避免同一次超限里反复调模型压同一段历史。
        self._emergency_history_done: bool = False
        # 本轮是否已做过「压缩全部」。做完仍被拒说明压无可压（摘要+保留尾部
        # 本身就超过真实窗口），再重复调 LLM 压缩毫无意义，直接如实失败。
        self._emergency_all_done: bool = False
        # 上下文 token 锚定（仅用于压缩判定，UI 的字符计数不受影响）：
        #   _usage_anchor_tokens —— 上次请求服务端报告的 input+output 总量
        #   _usage_anchor_count  —— 那次请求覆盖到的 messages 条数
        # 锚点之后新增的消息（工具结果等）尚未被服务端计费，用本地估算补上。
        # 这样误差只落在最近几条上，不会随轮次累积；锚点为 0（网关不返回 usage）
        # 时退回全量估算。
        self._usage_anchor_tokens: int = 0
        self._usage_anchor_count: int = 0
        self._last_request_msg_count: int = 0
        # 本地估算的在线校准系数（实际 token / 估算 token），初始 1.0。
        # 每拿到一次服务端 usage 就用 EMA 修正，使「4 字节 = 1 token」这个
        # 粗略换算逐步贴合该模型真实的 tokenizer 表现。
        self._estimate_ratio: float = 1.0
        self._estimate_ratio_samples: int = 0
        # 最近一次主对话请求的估算 token 数（含校准），供通用 4xx 的溢出判定兜底
        self._last_request_est_tokens: int = 0
        self._turn_start_idx: int = 0  # 本轮新增消息的起始索引（折叠前缀时保留尾部）
        self._turn_archived: bool = True  # 本轮消息是否已归档进 _session_messages（True=无待归档）
        self._dirty: bool = False  # 自上次落库后是否有新增归档，False 时 save_conversation 直接跳过
        # 单轮长程折叠：分组与保留预算都在压缩时现算（按 assistant 消息起点
        # 切分 API 轮次），不再维护迭代块边界索引，省掉平移/失效逻辑
        # 压缩前最近读取过的文件路径，折叠后作为「召回提示」写进摘要消息
        self._recent_read_paths: deque = deque(maxlen=20)
        # 摘要熔断：连续失败达上限后冷却期内直接短路，避免长任务被反复超时拖死
        # （分段摘要并行时由同一把锁串行化计数，避免 += 丢计数导致提前/延后熔断）
        self._summary_lock = threading.Lock()
        self._summary_fail_streak: int = 0
        self._summary_cooldown_until: float = 0.0
        # 最近一次摘要调用失败的原因（None 表示没有异常：成功、熔断跳过、
        # 或模型返回空）。强制压缩要靠它区分「请求超窗」（该丢内容）与
        # 「网络波动」（原样重试即可），而 _summarize 的返回值只有空串，
        # 无法承载这个区别。
        #
        # 按线程隔离：ContextManager 的后台增量压缩线程同样会调 _summarize，
        # 共用一个实例字段时它写入 / 清空的值会顶掉主线程刚记下的异常，
        # 让主线程把超窗误判成网络错误（或反过来）—— 前者会白白丢掉历史，
        # 后者会在超窗上死循环重试。
        self._summary_exc_tls = threading.local()
        self._console: Any = None  # 本轮 console 引用（压缩进度实时回报用）

        # 后台对话（/back）标记：True 时本实例的消息不进 stream 表 / 会话汇总，
        # 避免与主会话抢同一个 session_id 互相覆盖。见 background_chat.py。
        self._quiet: bool = False
        # 本实例在后台作用域里的归属 id（空串 = 前台）。后台 exec 完成事件
        # 只回注给发起它的那一轮，见 _inject_background_events。
        self._bg_owner: str = ""

        # 活跃流引用：ESC 中断时关闭底层 HTTP 连接
        self._active_stream: Any = None

        # 正在执行中的工具调用上下文。interrupt() 到这里发取消信号，
        # 使工具登记的子进程 / 容器被真正终止（与 CLI 的 Ctrl+C 路径等价）。
        self._active_call_ctxs: List[CallContext] = []
        self._active_call_ctxs_lock = threading.Lock()

    @property
    def model_client(self):
        """懒加载 client，同一参数只创建一次（线程安全）"""
        if self._injected_client is not None:
            return self._injected_client
        return get_model_client(
            provider=self.config.provider,
            api_key=self.config.api_key or None,
            base_url=self.config.base_url or None,
        )

    def list_sessions(self, limit: int = 20):
        """列出最近会话"""
        from storage.db import get_db
        return get_db().list_sessions(limit)


    # 对话接口
    def clear_history(self) -> None:
        """清除所有累积的消息历史，重置上下文。"""
        self.ctx.shutdown()
        self.messages.clear()
        self.iteration_count = 0
        self._interrupt_requested = False
        self._interrupt_event.clear()
        self._last_api_error = None
        self.ctx = ContextManager(summarizer=self._summarize,
                                      max_summary_chars=self.config.max_summary_chars)
        self._turn_archived = True
        # 摘要熔断状态一并重置：/clear 是用户明确的"重来"信号，
        # 保留冷却期会让清空后的首次压缩直接跳过 LLM 走规则兜底
        with self._summary_lock:
            self._summary_fail_streak = 0
            self._summary_cooldown_until = 0.0
        with self._session_messages_lock:
            self._session_messages.clear()
            self._dirty = False
        # /clear 语义是「重来」，后续保存应写入新会话，不覆盖已入库的旧记录；
        # 同时让「clear 后未聊天就退出」的保存走 return None 路径（CLI 不再误报可 resume）
        with self._session_id_lock:
            self._session_id = None
            self._session_row_created = False

    def compact_now(self, force: bool = False) -> Dict[str, Any]:
        """手动触发一次上下文压缩（/compact）。

        与自动压缩的区别：**不检查阈值**。用户显式要求压缩就压缩，哪怕当前
        远未接近窗口上限 —— 主动整理历史是合理诉求，不需要先「超限」。

        压缩范围与自动路径一致：保留 system、摘要消息与最近
        compact_keep_groups 组完整往返（当前工作现场），其余全部折叠进摘要。
        压缩请求本身超窗时，内部会在快照副本上清工具结果后重试。

        不会把「最近一组往返」压进摘要 —— 那是当前工作现场，压掉后模型
        连上一轮问的是什么都不知道。若这段之后已无可压内容，直接如实返回
        未压缩，而不是退化成「连当前轮一起压」：手动命令重复执行不应逐次
        吞掉对话。

        Args:
            force: 压缩请求超窗时，是否允许继续丢弃最旧正文。
                True（/compact force）表示用户明确接受有损压缩：先清工具结果，
                仍超窗则每次丢开头 5%（上限 60%）再重试；非超窗错误（网络
                波动）则原样重试、不丢内容。
                False 只清工具结果，压不下就如实失败。

        Returns:
            dict:
                ok                是否确实完成了压缩
                reason            未完成的原因（ok=False 时非空）
                before_tokens     压缩前估算 token
                after_tokens      压缩后估算 token
                before_messages   压缩前消息条数
                after_messages    压缩后消息条数
                forced            是否使用了有损丢弃
        """
        # 前后两次都用同一个纯函数估算，量纲才能比：压缩会作废 usage 锚点，
        # 若压缩前读锚点口径、压缩后读全量估算，两个数字不可相减。
        before_tokens = self._estimate_tokens_calibrated(self.messages)
        before_messages = len(self.messages)
        result = {"ok": False, "reason": "", "before_tokens": before_tokens,
                  "after_tokens": before_tokens,
                  "before_messages": before_messages,
                  "after_messages": before_messages,
                  "forced": False}

        # 预检：与 _compress_all_with_shedding 的切点计算保持一致，只为在不
        # 调用模型之前给出准确原因，避免用户看到「压缩中」转半天却什么都没发生。
        # 注意这里不做 keep_start <= start 时「退化为全量压缩」的替换：那会把
        # 最近一组往返也压掉，重复执行会逐次吞掉对话。
        start, _turn_start = self._shed_regions()
        keep_start = self._keep_tail_start(start)
        if keep_start - start <= 0:
            if all(m.role == "system" for m in self.messages):
                result["reason"] = "会话为空，没有可压缩的内容"
            else:
                result["reason"] = ("当前轮之前没有可压缩的历史（最近一组往返"
                                    "会原样保留；如需清空请用 /clear）")
            return result

        try:
            ok = self._compress_all_with_shedding(discard_on_overflow=force)
        except KeyboardInterrupt:
            # 与自动路径一致：中断即放弃本次压缩，上下文原样保留，
            # 并打开熔断让下次压缩走本地规则截断，不重复卡住。
            self._trip_summary_breaker()
            raise

        if not ok:
            # 只有「确实超窗」才提示 force：网络 / 限流 / 模型空返回这类失败与
            # 输入体积无关，丢历史换不回摘要，提示 force 只会诱导用户白丢内容。
            exc = getattr(self._summary_exc_tls, "exc", None)
            overflow = exc is not None and self._looks_like_context_overflow(
                exc, getattr(self._summary_exc_tls, "tokens", 0),
                self._active_context_window())
            if overflow:
                result["reason"] = "压缩失败：压缩请求本身超出模型窗口。"
                if not force:
                    result["reason"] += "可使用 /compact force 允许丢弃最旧内容后重试"
            elif exc is not None:
                result["reason"] = f"压缩失败：摘要模型调用异常（{exc}）"
            else:
                result["reason"] = "压缩失败：摘要模型无返回。"
            return result

        # 上下文已被整体改写，紧急阶梯的「已做过」标记作废：下一轮若再溢出，
        # 应允许重新走完整阶梯，而不是沿用旧结论直接判失败。
        self._emergency_history_done = False
        self._emergency_all_done = False

        result["ok"] = True
        result["forced"] = force
        result["after_tokens"] = self._estimate_tokens_calibrated(self.messages)
        result["after_messages"] = len(self.messages)
        return result

    # 强制压缩（/compact）的丢弃阶梯参数。
    # 每次丢弃最开头这么多比例的内容，累计丢弃不超过上限 —— 再丢下去
    # 剩下的连「任务是什么」都不完整，摘要本身也失去意义。
    _FORCE_DISCARD_STEP = 0.05
    _FORCE_DISCARD_MAX = 0.60
    # 非超窗错误（网络波动 / 限流 / 超时）的原样重试次数：这类错误与内容
    # 多少无关，丢内容毫无帮助，只能退避重试。
    _FORCE_NET_RETRY_LIMIT = 3

    @staticmethod
    def _drop_prefix(work: List[Message], ratio: float) -> bool:
        """丢掉 work 开头约 ratio 比例的内容，返回是否真的删掉了东西。

        切点落在「非 tool 消息之前」，避免把 assistant(tool_calls) 与它的
        tool 结果切散 —— 悬空的 tool 消息会被严格校验的网关直接拒绝，
        那样压缩请求连发都发不出去。

        按字符数计量而非条数：一条 50k 字符的工具结果与一条 20 字符的
        寒暄差异巨大，按条数丢会显得毫无进展。
        """
        if ratio <= 0 or len(work) <= 1:
            return False
        total = sum(len(str(m.content or "")) for m in work)
        if total <= 0:
            return False
        target = total * ratio
        acc = 0
        cut = 0
        for i, m in enumerate(work):
            if acc >= target and m.role != "tool":
                cut = i
                break
            acc += len(str(m.content or ""))
        if cut <= 0:
            return False
        # 至少留一条，且不能把整段删空
        cut = min(cut, len(work) - 1)
        if cut <= 0:
            return False
        del work[:cut]
        return True

    def _summarize_body_with_discard(self, body: List[Message]) -> str:
        """强制压缩 body：请求超窗时逐次丢弃最开头的内容再重试。

        与 _summarize_body_with_shedding 的分工：
          - 那个清工具结果，正文一条不丢（信息零损失，只是压缩工具输出）
          - 这个丢最旧正文，被丢的部分永久不进摘要

        只在用户显式 /compact 时走这条路：那是「宁可有损也要压下」的授权。
        自动路径绝不使用 —— 静默丢历史会让模型凭空失忆。

        错误分两类，处理方式不同：
          - 请求超窗：丢开头 5%（上限 60%），再压。这是唯一能把请求缩小到
            窗口内的办法，不丢就永远发不出去。
          - 其它（网络波动 / 限流 / 超时）：原样重试，不丢任何内容。这类
            错误与内容多少无关，丢内容只是白白损失历史。

        Returns:
            摘要文本；阶梯耗尽仍无结果时返回空串。
        """
        work = list(body)
        existing = self.ctx.get_session_summary()
        steps = 0
        max_steps = max(1, int(self._FORCE_DISCARD_MAX / self._FORCE_DISCARD_STEP))
        net_retries = 0

        # 熔断中不要进来：_summarize 会直接返回空串且不带异常，那样每一轮都
        # 会被当作「空返回」去丢内容 —— 用户明确要求压缩，却只换来一堆历史
        # 被删掉、摘要一个字没有。此时如实失败，等冷却期过去即可。
        if (self._summary_fail_streak >= self._SUMMARY_FAIL_LIMIT
                and time.time() < self._summary_cooldown_until):
            remain = int(self._summary_cooldown_until - time.time())
            self._notify(f"[compact] 摘要模型处于熔断冷却期（剩余约 {remain}s），"
                         f"暂不做有损压缩")
            return ""

        # 手动压缩不计入摘要熔断：那是给自动路径「服务端长期不可用」准备的
        # 自我限流。用户主动要求压缩时连续几次整段失败是正常的（正在靠丢
        # 内容一步步逼近窗口），记成熔断会让随后的自动压缩直接跳过 LLM 走
        # 规则截断，用户看到的摘要质量莫名其妙地掉一档。故整条路径统一传
        # count_failure=False，而不是事后回滚计数 —— 回滚会与后台压缩线程
        # 并发写同一个计数器，互相覆盖。
        while True:
            if existing:
                summary = self._merge_summary(existing, work,
                                              allow_rule_fallback=False,
                                              allow_chunking=False,
                                              count_failure=False)
            else:
                summary = self._summarize_compaction(work,
                                                     allow_rule_fallback=False,
                                                     allow_chunking=False)
            if summary:
                return summary

            exc = getattr(self._summary_exc_tls, "exc", None)
            if exc is not None and not self._looks_like_context_overflow(
                    exc, getattr(self._summary_exc_tls, "tokens", 0),
                    self._active_context_window()):
                # 与内容规模无关的错误：丢内容没有意义，原样重试
                net_retries += 1
                if net_retries > self._FORCE_NET_RETRY_LIMIT:
                    logger.debug("force compact: network retries exhausted")
                    return ""
                self._notify(f"[compact] 压缩请求异常"
                             f"（第 {net_retries}/{self._FORCE_NET_RETRY_LIMIT} 次重试，"
                             f"不丢内容）：{exc}")
                continue

            # 超窗，或模型空返回（此时丢内容也未必有用，但值得试一次）
            if steps >= max_steps:
                logger.debug("force compact: discard budget exhausted at %.0f%%",
                             steps * self._FORCE_DISCARD_STEP * 100)
                return ""
            if not self._drop_prefix(work, self._FORCE_DISCARD_STEP):
                logger.debug("force compact: nothing left to drop")
                return ""
            steps += 1
            self._notify(f"[compact] 压缩请求仍超窗，已丢弃最旧 "
                         f"{steps * self._FORCE_DISCARD_STEP * 100:.0f}% 内容后重试...")

    def clear_reasoning_content(self) -> None:
        """切换模型后清空历史消息中的 reasoning_content，避免跨供应商残留污染。

        reasoning_content 是思考模型（DeepSeek/GLM 等）上一轮的思考原文，仅在
        同供应商的多轮 tool call 循环中续接使用。切换供应商后原样回传可能被
        严格校验的网关拒绝，故切换时统一清空（文本上下文 content 不受影响，
        模型切换回来会基于文本重新思考）。
        """
        for m in self.messages:
            if m.reasoning_content:
                m.reasoning_content = None
            # 模型切换后签名不再有效，必须同时清空，否则会被当作非法 thinking 块回传
            m.thinking_blocks = None
        with self._session_messages_lock:
            for m in self._session_messages:
                if m.reasoning_content:
                    m.reasoning_content = None
                m.thinking_blocks = None

    # 会话持久化
    def _ensure_session(self) -> Optional[str]:
        """返回当前会话 id，不存在则生成一个（**不落库**）。唯一允许写 _session_id 的入口。

        只生成 id、不建 sessions 记录：会话行在「首次真正产生内容」时才落库
        （见 _ensure_session_row / save_messages 的 upsert）。这样单纯建立连接、
        新建会话后一言不发、页面刷新等路径都不会在 sessions 表留下空壳记录。

        用双检锁把「检查-赋值」收敛成一次串行的原子操作：单会话内多个线程
        （save 的 to_thread 工作线程、run 内的 stream 写线程）同时首次取 id 时，
        只有一个能写入，其余拿到同一个结果。纯内存操作，无 IO。
        """
        sid = self._session_id
        if sid is not None:
            return sid
        with self._session_id_lock:
            if self._session_id is not None:   # 二次检查：锁外等待期间可能已被写好
                return self._session_id
            self._session_id = uuid.uuid4().hex[:8]
            return self._session_id

    def _ensure_session_row(self) -> Optional[str]:
        """确保 sessions 表存在当前会话记录（有真实内容时才调用）。

        幂等，内部用 INSERT OR IGNORE。已经建过就只走内存标志位，不再碰磁盘。
        """
        sid = self._ensure_session()
        if sid is None:
            return None
        if self._session_row_created:
            return sid
        from storage.db import get_db
        try:
            get_db().create_session(
                jify_name="cli",
                model=getattr(self.config, "model", ""),
                session_id=sid,
            )
            self._session_row_created = True
        except Exception:
            logger.debug("ensure_session_row failed", exc_info=True)
        return sid

    def save_conversation(self) -> Optional[str]:
        """将当前会话全部消息写入 SQLite，返回 session_id。

        保存策略：
        - 保留 user / assistant / tool 三种消息，跳过 system（resume 时重建）
        - assistant 的 tool_calls、tool 消息的 tool_call_id 原样落库，恢复后能重新
          组成合法的 tool_use / tool_result 配对。缺了它们，模型只看得到「我调用过
          某个工具」却拿不到任何结果，反而会以为自己查过
        - tool 结果存**上下文里的形态**：超限结果已被摄入闸门换成 preview + 落盘路径，
          与模型当时看到的完全一致；原始全文在 append-only 的 stream 表里

        取数来源是 self.messages（当前活上下文）而非 _session_messages（本轮增量池）：
        落库侧 save_messages 是 DELETE+INSERT 全量覆盖，只有传入完整历史才不会
        在第二次保存时把之前的轮次删掉（/resume 后继续对话即触发）。
        _session_messages 只用于 dirty 判定——决定要不要写，不决定写什么。
        压缩折叠后的原文由 append-only 的 stream 表保全，messages 表存活上下文快照。
        """
        if self._quiet:
            # 后台对话轮：不落库。两个 AgentLoop 写同一个 session 会互相覆盖，
            # 而后台轮的原文并不属于前台会话的对话记录。
            return None
        from storage.db import get_db

        with self._session_messages_lock:
            dirty = self._dirty

        # 自上次保存后无新增归档（gateway 切会话/刷新页面等高频断开路径）：直接跳过。
        # 无变化时重写纯属白做 IO，还会在事件循环里冻结其他请求。
        if not dirty:
            return self._session_id

        messages = [m for m in self.messages if m.role != "system"]
        if not messages:
            return None

        raw = []
        for m in messages:
            if m.role == "system":
                continue
            item: Dict[str, Any] = {"role": m.role, "content": m.content or ""}

            if m.role == "assistant":
                tc = getattr(m, "tool_calls", None)
                if tc:
                    item["tool_calls"] = tc
                # 思考原文与 thinking 块必须原样落库：Anthropic 多轮 tool use 要求
                # 把带 signature 的 thinking 块回传，缺了远端会直接拒请求。
                # reasoning_content 供 OpenAI 兼容的思考模型（DeepSeek/GLM 等）使用。
                if m.reasoning_content:
                    item["reasoning_content"] = m.reasoning_content
                if getattr(m, "thinking_blocks", None):
                    item["thinking_blocks"] = m.thinking_blocks
            elif m.role == "tool":
                if m.tool_call_id:
                    item["tool_call_id"] = m.tool_call_id
                # 失败标记只影响恢复后的展示与判断，不进模型上下文
                item["is_error"] = bool(getattr(m, "_is_error", False))

            raw.append(item)

        db = get_db()
        session_id = self._ensure_session_row()
        if session_id is None:
            return None
        # 上下文用量一并落库：/resume 后首轮直接用这个值做估算基线，
        # 不必退回全量字符估算（对英文/代码高估，会在实际用量很低时误触发压缩）。
        # 一轮正常结束时锚点即服务端回报的真实总量，此时末条 assistant 尚未
        # 计入锚点游标（anchor_count = len - 1），直接用锚点；其余情况
        # （中断、API 报错、压缩后锚点已作废）退回估算。
        try:
            if (self._usage_anchor_tokens
                    and self._usage_anchor_count == len(self.messages) - 1
                    and self.messages
                    and self.messages[-1].role == "assistant"):
                context_tokens = int(self._usage_anchor_tokens)
            else:
                context_tokens = int(self._context_tokens())
        except Exception:
            context_tokens = None
        db.save_messages(
            session_id, raw,
            jify_name="cli",
            model=getattr(self.config, "model", ""),
            context_tokens=context_tokens or None,
        )
        # 保存后清空，防止重复保存
        with self._session_messages_lock:
            self._session_messages.clear()
            self._dirty = False
        return session_id

    def _persist_stream(self, role: str, content: str, tool_name: str = "") -> None:
        """旁路持久化：全量消息（含 tool 消息）实时落库到 stream 表。

        修复「压缩黑洞」：messages/save_conversation 中的压缩与覆盖只影响
        活上下文，stream 表 append-only 永不删除，供 session_search 检索召回。
        落库失败静默（检索是旁路能力，不阻塞主流程）。返回的 stream id 挂在
        Message._stream_id 上，供折叠时精确打 compacted 标记。
        """
        if self._quiet:
            # 后台对话轮不写 stream 表（见 save_conversation 的同款理由）
            return None
        try:
            from storage.stream import get_stream_store
            # 首次真正写消息时才建 sessions 行：stream 表没有外键约束，
            # 但列表/恢复都以 sessions 行为准，缺行会导致会话在 UI 上不可见。
            session_id = self._ensure_session_row()
            if session_id is None:
                return None
            from storage.stream import set_current_session
            set_current_session(session_id)
            return get_stream_store().append(
                session_id, role, content, tool_name)
        except Exception:
            logger.debug("stream persist failed", exc_info=True)
            return None

    def _mark_folded_stream(self, old_messages: List[Message]) -> None:
        """前缀折叠/全量替换后，把被删除消息在 stream 表标记 compacted=1。

        P0 标记位方案：压缩只改标记（active=0），原文保留在库里、仍可检索。
        通过 Message._stream_id 与内存对象精确对应，不依赖下标推算。
        """
        try:
            kept = {id(m) for m in self.messages}
            ids = [m._stream_id for m in old_messages
                   if id(m) not in kept and getattr(m, "_stream_id", None)]
            if ids and self._session_id:
                from storage.stream import get_stream_store
                get_stream_store().mark_compacted(self._session_id, ids)
        except Exception:
            logger.debug("stream fold mark failed", exc_info=True)

    def _replace_messages(self, new_msgs: List[Message]) -> None:
        """整体替换 messages 序列，并把被替换掉的消息在 stream 表标记 compacted=1。

        所有折叠/截断路径的统一出口：替换动作与存档标记绑定，避免某条路径
        忘了打标记导致「活上下文已删、库里仍显示未压缩」。
        """
        old = list(self.messages)
        self.messages = new_msgs
        # 整体替换改了活上下文，落库侧必须知道：dirty 由 _archive_current_turn
        # 的增量归档置位，而压缩往往发生在归档之后（本轮已归档过一次），
        # 只靠它会让「压缩后的形态」永远写不进库，DB 与上下文就此分叉。
        self._dirty = True
        self._mark_folded_stream(old)
        # 序列被整体重写，旧 usage 锚点的「输入量 + 覆盖条数」不再对应现有内容
        self._invalidate_usage_anchor()

    def _archive_current_turn(self) -> None:
        """把本轮新增消息归档进 _session_messages（幂等，每轮至多归档一次）。

        正常完成 / 异常收尾路径各调用一次，run() 的 finally 再兜底一次：
        Ctrl+C 硬中断会直接展开调用栈、跳过收尾路径的归档代码，若不补救，
        _session_messages 为空 → save_conversation 返回 None → /exit 后
        无法生成 /resume 会话，整轮对话丢失。
        """
        if self._turn_archived:
            return
        if self._quiet:
            # 后台对话轮的 transcript 只留在本地实例里，不并入前台会话归档
            self._turn_archived = True
            return
        self._turn_archived = True
        with self._session_messages_lock:
            new_msgs = [m for m in self.messages[self._turn_start_idx:] if m.role != "system"]
            if new_msgs:
                self._session_messages.extend(new_msgs)
                self._dirty = True

    def load_conversation(self, session_id: str) -> List[Message]:
        """从 SQLite 加载会话消息，返回 Message 列表并存入 _resume_messages。

        resume 历史以**真实 message** 形式在本轮注入（append 到 messages 头部），
        不再重格式化为单条 user 文本写入 session_summary。
        """
        from storage.db import get_db

        db = get_db()
        raw = db.load_messages(session_id)

        messages: List[Message] = []
        for d in raw:
            m = Message(role=d["role"], content=d["content"])
            if d.get("tool_calls"):
                m.tool_calls = d["tool_calls"]
            if d.get("tool_call_id"):
                m.tool_call_id = d["tool_call_id"]
            if d.get("reasoning_content"):
                m.reasoning_content = d["reasoning_content"]
            # thinking 块：Anthropic 多轮 tool use 必须原样回传，缺了远端会拒请求
            if d.get("thinking_blocks"):
                m.thinking_blocks = d["thinking_blocks"]
            if d.get("is_error"):
                m._is_error = True
            messages.append(m)

        self._resume_messages = messages
        # 上次保存时记下的上下文用量，注入历史后作为估算基线。
        # 老会话没有这两列（NULL）时取 0，行为与之前一致（全量估算）。
        meta = db.get_session(session_id) or {}
        self._resume_context_tokens = int(meta.get("context_tokens") or 0)
        self._resume_context_msg_count = int(meta.get("context_message_count") or 0)
        with self._session_id_lock:
            self._session_id = session_id
        # 旁路摘要回灌：摘要正文只存在于序列里的合成消息（role=user 且以
        # SUMMARY_HEADER 开头）。不在这里回灌的话，内核重启后恢复会话时
        # ctx.session_summary 是空的，网关同步给桌面的就是空串 —— 右侧
        # 摘要栏要等到下一轮对话才重新出现。pending 轮次仍由
        # _adopt_resume_context 在真正 run 时登记（那时下标已修复）。
        for m in messages:
            if m.role == "user" and str(m.content or "").startswith(SUMMARY_HEADER):
                self.ctx.adopt_resume(
                    self._strip_summary_wrappers(str(m.content or "")))
                break
        return messages

    def _repair_dangling_tool_calls(self) -> None:
        """补齐上一轮被中断遗留的悬空 tool_calls。

        Ctrl+C 落在工具执行 / 审批等待期间时，assistant(tool_calls) 已 append，
        但对应的 role="tool" 结果未 append，序列会永久非法（OpenAI 兼容网关 400：
        assistant message with 'tool_calls' must be followed by tool messages；
        Anthropic：tool_use 缺少 tool_result），且每次请求都会同样失败。

        一轮内 Ctrl+C 直接展开调用栈、没有修复时机，故只在 run() 入口做一次
        全量配对检查：缺失的 tool_call_id 就地补一条中断结果。仅比较 role 与
        tool_call_id，不触碰 content。
        """
        if not self.messages:
            return

        repaired: List[Message] = []
        missing_total = 0
        i = 0
        n = len(self.messages)
        while i < n:
            msg = self.messages[i]
            repaired.append(msg)
            i += 1
            if msg.role != "assistant" or not msg.tool_calls:
                continue

            expected = []
            for tc in msg.tool_calls:
                tc_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                if tc_id:
                    expected.append(tc_id)
            if not expected:
                continue

            # 收集紧随其后的 tool 结果，已应答的 id 记账
            answered = set()
            while i < n and self.messages[i].role == "tool":
                tm = self.messages[i]
                if tm.tool_call_id:
                    answered.add(tm.tool_call_id)
                repaired.append(tm)
                i += 1

            for tc_id in expected:
                if tc_id not in answered:
                    repaired.append(Message(
                        role="tool",
                        content="[Skipped — user interrupt]",
                        tool_call_id=tc_id,
                    ))
                    missing_total += 1

        if missing_total:
            self.messages = repaired
            logger.debug("repaired %d dangling tool_calls from interrupted turn", missing_total)

    def run(self, message_id: str, user_message: str, system_prompt: str, console,
            tool_schemas, initial_messages: Optional[List[Message]] = None) -> Dict[str, Any]:
        """run 入口：无论以何种方式退出（正常 / API 错误 / Ctrl+C 硬中断 / 任意异常），
        都保证本轮消息归档进 _session_messages，否则 /exit 后无法 /resume。"""
        # 整轮对话都带上本会话的 team key：投递到 event_bus 的事件据此分流，
        # 否则 gateway 多会话时公共队列里的事件分不清归属。工具线程由
        # copy_context 继承这个值（见 _dispatch_with_config）。
        from team import set_team_key, reset_team_key
        tkey = set_team_key(self.team_key) if self.team_key else None
        # 本轮发起的所有 exec 归到本会话名下：转后台的完成事件按 owner 回注，
        # 多会话并发时不会串台。工具线程由 copy_context 继承这个值。
        from bg_scope import owner_scope
        try:
            with owner_scope(self._bg_owner):
                return self._run_impl(message_id, user_message, system_prompt,
                                      console, tool_schemas, initial_messages)
        finally:
            if tkey is not None:
                reset_team_key(tkey)
            self._archive_current_turn()

    def _run_impl(self, message_id: str, user_message: str, system_prompt: str, console, tool_schemas,
            initial_messages: Optional[List[Message]] = None) -> Dict[str, Any]:
        """
        启动一轮 Agent 对话

        Args:
            initial_messages: --resume 加载的历史消息（不含 system），
                              注入到本轮 system prompt 之后、user 消息之前。

        Returns:
            {
                "final_response": str,       # 最终回复文本
                "messages": List[Message],  # 完整消息历史
                "iterations": int,          # 消耗的迭代数
                "completed": bool,          # 是否正常完成
            }
        """
        self.iteration_count = 0
        self._last_api_error = None
        self._emergency_count = 0  # 紧急压缩额度按轮计：一天期任务不应被历史轮的失败额度锁死
        self._emergency_history_done = False  # 历史压缩标记按轮复位
        self._emergency_all_done = False      # 全量压缩标记按轮复位
        self._interrupt_requested = False
        self._interrupt_event.clear()
        # 轮次起点兜底：上一轮异常退出（中断 / API 报错）可能残留思考原文，
        # 不清空会被当作本轮首次请求的 extra_body.reasoning_content 发给模型
        console.last_reasoning_content = ""
        from tools.approval import clear_break, clear_auto_approve
        clear_break()
        # 上一轮压缩成功后若未走到 end_turn（Ctrl+C 等），该标记会残留到本 run，
        # 吞掉本 run 首轮的 pending 记录。轮次起点统一复位。
        self.ctx._skip_pending_once = False
        # 轮次级免审批（审批时按 s）只在本轮内有效，轮次起点重置
        clear_auto_approve()

        run_start = time.time()


        # Hook before_prompt_build
        ctx = hook_manager.trigger("before_prompt_build", {
            "system_prompt": system_prompt,
            "user_message": user_message,
        })
        # Jify 内 hook 提供修改 sp 的能力，目的是用于企业级敏感信息过滤
        system_prompt = ctx.get("system_prompt", system_prompt)

        # 更新或预置 system prompt（不清理 messages，跨轮累积）
        if system_prompt:
            if self.messages and self.messages[0].role == "system":
                self.messages[0].content = system_prompt
            else:
                self.messages.insert(0, Message(role="system", content=system_prompt))

        # 本轮的原始用户消息（不含历史拼接），供 ctx.end_turn 记录
        raw_user_message = user_message

        # 持有 console 引用：压缩等长耗时同步操作需要实时回报进度
        # （CLI 运行期无 event_bus 消费者，走总线会看不到）
        self._console = console

        # 本轮 transcript，供 ctx.end_turn 记录
        _turn_transcript: List[Dict] = [{"role": "user", "content": user_message}]

        # --resume 历史以真实 message 注入（仅一次），不写入 session_summary
        _resume = initial_messages or self._resume_messages
        # clear 之后 _resume 可能变成空列表（它常是 _resume_messages 本体），
        # 故先记下「本次是否真注入了历史」，供后面的 resume 接管判断使用
        _resume_injected = bool(_resume)
        # 会话进行中 /resume 时既有消息保留，其用量走现有锚点口径（服务端 usage），
        # 与恢复段保存的用量相加后作为拼接后序列的锚点
        _pre_count = len(self.messages)
        _pre_sys_off = 1 if (self.messages and self.messages[0].role == "system") else 0
        _pre_tokens = self._context_tokens() if _pre_count - _pre_sys_off > 0 else 0
        if _resume:
            for msg in _resume:
                if msg.role == "system":
                    continue
                self.messages.append(msg)
            self._resume_messages.clear()

        # 补齐上一轮中断遗留的悬空 tool_calls（必须在 append 本轮 user 之前，
        # 以免影响 _turn_start_idx；Ctrl+C 展开调用栈时本轮内无修复时机）
        self._repair_dangling_tool_calls()

        # resume 接管：把历史里的摘要消息回灌进旁路摘要、登记未压缩轮次。
        # 顺序必须在 repair 之后（repair 会插入 tool 消息，改变下标）与本轮
        # user 追加之前（否则本轮提问会被当成一组历史）。缺了这步，下次折叠
        # 会跳过摘要消息却取不到 existing summary，旧历史被整体替换掉。
        if _resume_injected:
            self._adopt_resume_context()
            self._restore_resume_context_anchor(_pre_count, _pre_tokens)

        # append-only：历史不再重格式化，用户消息作为真实 message 追加到序列末尾
        self.messages.append(Message(role="user", content=user_message))
        # 启动跨轮动画（秒数在 _call_model / _execute_tools 期间不再冻结）。
        # 放在旁路落库之前：_persist_stream 首次调用要懒初始化 SQLite 存储，
        # 历史库可能借此扫全表判断待迁移行（可达近 1 秒），先点亮状态栏再落库。
        if hasattr(console, 'start_round'):
            console.start_round()
        # 旁路落库：写入即持久（P0），stream id 挂在消息上供折叠标记
        self.messages[-1]._stream_id = self._persist_stream("user", user_message)

        # 本轮起始索引 = 本轮 user 消息所在下标（折叠时保留「本轮 user + assistant + tool」）
        self._turn_start_idx = len(self.messages) - 1
        # 归档标志在本轮起点复位；若在此之前的早期阶段被中断，标志仍为上轮的
        # True，run() finally 的兜底归档 no-op，不会把上轮消息重复归档
        self._turn_archived = False
        # 轮内折叠状态：分组在压缩时现算，无需在此重置

        # Hook after_prompt_build
        hook_manager.trigger("after_prompt_build", {
            "messages": self.messages,
            "system_prompt": system_prompt,
            "user_message": user_message,
        })

        # 注册工具 schema（供模型参考）
        # tool_schemas = self._get_tool_schemas()
        # 主循环
        is_interrupted = False
        final_msg = ""

        # 将当前 config 注入 contextvar，供工具执行期间 subagent_run 复用（覆盖流式预执行与兜底执行两条路径）
        _config_token = set_agent_config(self.config)

        # 限制 Loop 轮数
        while self.iteration_count < self.config.max_iterations:
            if self._interrupt_requested:
                break
            # 审批选「中断」：立刻退出循环，不再发起下一轮模型请求。
            # 原先只在模型流结束后检查（下面那个 break_requested 分支），
            # 导致选完 break 后还要白等一整次请求才显示中断。
            from tools.approval import break_requested
            if break_requested.is_set():
                break_requested.clear()
                self._notify("[审批] 用户终止当前任务。")
                # 审批打断不设 is_interrupted，避免产生 TaskCheckpoint 快照
                final_msg = "任务已被用户中断 (break)。"
                break

            self.iteration_count += 1

            # 后台 exec 完成事件注入点：上一轮 tool_calls 已全部执行完、
            # 本轮请求未组装，此处插入 user 消息不破坏 assistant/tool 配对。
            # loop 已结束期间完成的任务滞留队列，下一轮 run() 首轮在此搭车注入。
            self._inject_background_events()

            # 发送前预检：总字符超阈值先折叠前缀，避免带着超长序列发请求后
            # 一步跨过真实模型窗口导致 API 报错（把检查点从「迭代末」提前到「发请求前」）。
            # preserve_current=True：本轮尚未产出回复，绝不能把用户真实问题一并摘要化。
            # 与迭代末的检查同为幂等操作：未超阈值时 no-op。
            self._maybe_compact_prefix(preserve_current=True)

            # 模型推理（流式）
            # printer = threading.Thread(target=console.stream_printer,
            #                              daemon=True)
            # printer.start()

            # Hook llm_input
            hook_manager.trigger("llm_input", {
                "messages": self.messages,
                "iteration": self.iteration_count,
            })

            # 传递上轮思考内容给 API（思考模型需要 reasoning_content 传回）
            try:
                response = self._call_model(self.messages, tool_schemas, console.last_reasoning_content)
            except Exception as e:
                # 用户停止导致请求被放弃：不是 API 故障，静默收尾，
                # 不弹错误提示（interrupt 已经把状态推给前端了）。
                # 已中断时同样静默：中断瞬间那一次请求的失败与用户意图无关，
                # 弹「API 调用失败」只会误导成模型不可用。
                if isinstance(e, RequestAborted) or self._interrupt_requested:
                    logger.debug("API request aborted by user interrupt: %s", e)
                    tool_calls = []
                    text_content = ""
                    break
                # 完整堆栈落盘（WARNING 默认写入 error.log），界面仍只给一行友好提示
                logger.warning("API call failed at iteration %d", self.iteration_count, exc_info=True)
                # 紧急压缩：上下文溢出 → 阶梯压缩后重试。额度默认不限（见
                # emergency_compress_limit），终止由阶梯自身的 done 标记保证。
                if (self._emergency_budget_left()
                        and self._looks_like_context_overflow(
                            e, self._last_request_est_tokens,
                            self._active_context_window())):
                    self._emergency_count += 1
                    self._notify("[上下文溢出] 正在压缩上下文...")
                    # 措辞不写「调用模型」：阶梯 0/1 是零 LLM 的本地清理
                    # （清工具结果 / 换已有摘要），真调模型时阶梯 2/3 会另行提示。
                    if self._emergency_compress(user_message):
                        continue
                    # 阶梯耗尽：如实上报压缩失败，不再空烧注定失败的请求
                    self._last_api_error = "上下文压缩失败：所有压缩阶梯均未收敛"
                    friendly = ("上下文压缩失败：清空工具结果并做规则截断后仍超出模型窗口。"
                                "可先用 /compact force 允许丢弃最旧内容后重试；"
                                "仍不行请用 /clear 清空会话或换更大窗口的模型。")
                    tool_calls = []
                    text_content = friendly
                    try:
                        console.report_api_error(friendly)
                    except Exception:
                        pass
                    event_bus.put(UIEvent("ERROR", friendly))
                    break
                self._last_api_error = str(e)
                tool_calls = []
                friendly = format_api_error(e)
                text_content = friendly
                # 单行红色提示：CLI 直接打印，WebUI 走 error 消息
                try:
                    console.report_api_error(friendly)
                except Exception:
                    pass
                event_bus.put(UIEvent("ERROR", friendly))
                break

            # event_bus.put(UIEvent("THINK_START","Jify Think ..."))
            # 流式消费 + 组装完整响应（v2: 流式工具执行，返回预执行结果）
            complete_text, tool_call_chunks, finish_reason, pre_results = \
                console.consume_stream(response, self._interrupt_event)

            self._active_stream = None  # 流已消费完毕或被中断，清除引用

            # 记录服务端报告的 token 用量作为上下文锚点。游标取「本次请求实际
            # 发送的消息条数」——其后新增的工具结果尚未被服务端计费，需本地估算。
            self._record_usage_anchor(
                getattr(console, "last_input_tokens", 0),
                getattr(console, "last_output_tokens", 0),
                self._last_request_msg_count,
            )

            # 等待打印线程结束
            # printer.join(timeout=1)

            # 组装 tool_calls 并解析文本
            tool_calls = self._assemble_tool_calls(tool_call_chunks)
            text_content = self._extract_text_from_content(complete_text)

            # 流读取错误（stall / 服务端断流）被 consume_stream 吞掉后会返回
            # 空或不完整的 tool_calls。判据必须看 finish_reason 而不是「有没有
            # tool_calls」：流中途断掉时 tool_calls 可能已吐出大半，arguments 却是
            # 截断的 json。被截断的串多半解析失败、由 _execute_tools 拒执行，但
            # 恰好截到合法 JSON（如少一个字段）时仍会被执行，故完整性只能靠
            # finish_reason 判定：只有它表明模型正常结束，才能认为 tool_calls 完整。
            _stream_error = getattr(console, "last_stream_error", None)
            _stream_complete = finish_reason in (
                "tool_calls", "stop", "length", "content_filter", "pause_turn")
            if (_stream_error is not None and not _stream_complete
                    and not self._interrupt_requested):
                # 异常本体已在 consume_stream 抛出点记过 WARNING（含堆栈），
                # 这里只留一条带迭代轮次的 debug 痕迹。
                logger.debug("stream read failed at iteration %d: %r",
                             self.iteration_count, _stream_error)
                if (self._emergency_budget_left()
                        and self._looks_like_context_overflow(
                            _stream_error, self._last_request_est_tokens,
                            self._active_context_window())):
                    self._emergency_count += 1
                    self._notify("[上下文溢出] 正在压缩上下文...")
                    # 措辞不写「调用模型」：阶梯 0/1 是零 LLM 的本地清理
                    # （清工具结果 / 换已有摘要），真调模型时阶梯 2/3 会另行提示。
                    if self._emergency_compress(user_message):
                        continue
                    self._last_api_error = "上下文压缩失败：所有压缩阶梯均未收敛"
                    friendly = ("上下文压缩失败：清空工具结果并做规则截断后仍超出模型窗口。"
                                "可先用 /compact force 允许丢弃最旧内容后重试；"
                                "仍不行请用 /clear 清空会话或换更大窗口的模型。")
                    # 半截文本不能当最终回复（会误导为正常产出），清空走错误收尾
                    text_content = ""
                    try:
                        console.report_api_error(friendly)
                    except Exception:
                        pass
                    event_bus.put(UIEvent("ERROR", friendly))
                    break
                self._last_api_error = str(_stream_error)
                friendly = format_api_error(_stream_error)
                # 半截文本不能当最终回复（会误导为正常产出），清空走错误收尾
                text_content = ""
                try:
                    console.report_api_error(friendly)
                except Exception:
                    pass
                event_bus.put(UIEvent("ERROR", friendly))
                break

            # 无 tool_calls → 结束
            if not tool_calls:
                # 纯对话轮：同样把 assistant 回复落回 messages，供下轮携带。
                # 否则历史里会堆积连续的 user 消息，模型会把上一轮问题再答一遍。
                self.messages.append(Message(
                    role="assistant",
                    content=text_content or "",
                    reasoning_content=console.last_reasoning_content,
                    thinking_blocks=console.last_thinking_blocks or None,
                ))
                self.messages[-1]._stream_id = self._persist_stream(
                    "assistant", text_content or "")
                # 与工具分支对齐：本轮流已消费完毕，清空思考原文，
                # 避免下一轮 _call_model 把它当成 extra_body.reasoning_content 回传
                console.last_reasoning_content = ""

                # Hook llm_output
                hook_manager.trigger("llm_output", {
                    "final_response": text_content or "",
                    "iterations": self.iteration_count,
                })

                # 归档本轮记录（并且停止状态栏）
                console.stop_live()

                console.flush_stream(is_final=True)

                _turn_transcript.append({"role": "assistant", "content": text_content or ""})
                # 上下文超长检测（纯对话轮无工具分支，需在此单独检查，否则折叠永不触发）
                # 放在 end_turn 之前：本轮尚未入 pending，折叠不会把本轮同时写进摘要
                # 又在尾部重复出现。
                self._maybe_compact_prefix()
                self.ctx.end_turn(raw_user_message, text_content,
                                  transcript=_turn_transcript,
                                  start_idx=self._turn_start_idx)

                # console.Nanswer()
                # event_bus.put(UIEvent("MESSAGE", "----------"))
                # event_bus.put(UIEvent("DONE"))
                # time.sleep(0.2)
                # event_bus.put(UIEvent("MESSAGE", text_content))
                # event_bus.put(UIEvent("MESSAGE",
                #                               "----------\r\n" + "used ctx str length (Not token len): " + str(
                #                                   len(self.ctx.get_session_summary())) + "\r\n"))
                console.stream_end()
                # 持久化本轮完整消息（只追加本轮新增，避免重复）
                self._archive_current_turn()
                # append-only：messages 序列保留，供下轮继续追加（前缀缓存友好）

                reset_agent_config(_config_token)
                elapsed = time.time() - run_start
                total_tokens = console.total_tokens_sent + console.total_tokens_recv
                return {
                    "final_response": text_content or "",
                    "messages": self.messages,
                    "iterations": self.iteration_count,
                    "completed": True,
                    "elapsed": elapsed,
                    "total_tokens": total_tokens,
                }

            # 审批 break 检查
            from tools.approval import break_requested
            if break_requested.is_set():
                break_requested.clear()
                self._notify("[审批] 用户终止当前任务。")
                # 审批打断不设 is_interrupted，避免产生 TaskCheckpoint 快照
                final_msg = "任务已被用户中断 (break)。"
                break

            # 中间轮：动画运行中渲染本轮输出 模型执行意图的吐出
            console.flush_stream()

            # 追加 assistant 消息
            self.messages.append(Message(
                role="assistant",
                content=text_content or "",
                reasoning_content=console.last_reasoning_content,
                thinking_blocks=console.last_thinking_blocks or None,
                tool_calls=tool_calls,
            ))
            # 旁路落库：assistant 文本 + tool_calls 文本化描述
            _stream_content = text_content or ""
            if tool_calls:
                _tc_text = self._format_tool_calls_text(tool_calls)
                _stream_content = (_stream_content + "\n\n" + _tc_text).strip() if _stream_content else _tc_text
            self.messages[-1]._stream_id = self._persist_stream(
                "assistant", _stream_content)

            # 统一约定：事件里传原始字符数，显示层统一做一次 //2 换算 token
            event_bus.put(UIEvent("Token_Send", len(text_content or "")))

            # tool_calls 的 arguments 会随 assistant 消息在后续每轮重发给模型，需计入 sent。
            # 一般工具参数很小可忽略，但 write_file/patch_file 的 arguments 是全文，占比极大。
            _args_chars = sum(
                len(str(tc.get("function", {}).get("arguments", "")))
                for tc in (tool_calls or [])
            )
            if _args_chars:
                event_bus.put(UIEvent("Token_Send", _args_chars))

            # 清空 reasoning_content，下轮 consume_stream 会重新填充
            console.last_reasoning_content = ""

            # transcript 记录本轮 assistant 动作。必须带上 tool_calls：
            # 调工具那一轮的 content 通常是空串，只有 tool_calls 能说明"执行了什么"，
            # 缺了它上下文压缩后只剩一堆无来源的工具输出（见 context_manager._format_turn）。
            _turn_transcript.append({
                "role": "assistant",
                "content": text_content or "",
                "tool_calls": tool_calls or [],
            })

            # 执行工具（传入预执行结果，已完成的直接跳过） 兜底策略，防止fire漏掉
            results = self._execute_tools(tool_calls, pre_results)

            # 注入工具结果到 messages
            for tc_result in results:
                raw_content = tc_result.result or ""
                _tool_name = getattr(tc_result, "name", "") or ""
                # 级 0 摄入侧闸门：单条超限即落盘，上下文只留 preview，
                # 避免巨型结果「先进上下文再被压缩」——那种路径下压缩请求
                # 自身就要处理整段巨型文本，且压缩失败会退化到行级截断。
                content = persist_large_result(
                    self._session_id or "unknown",
                    _tool_name,
                    tc_result.id,
                    raw_content,
                    self.config.tool_result_max_chars,
                    self.config.tool_result_preview_chars,
                )
                self.messages.append(Message(
                    role="tool",
                    content=content,
                    tool_call_id=tc_result.id,
                ))
                # 失败标记：落库后恢复历史时要能区分「跑成功了」与「跑挂了」
                self.messages[-1]._is_error = bool(getattr(tc_result, "error", False))
                # 旁路落库：存**原始全文**（stream 表是 FTS 可检索的完整存档，
                # 落盘文件不可检索）。上下文的 preview 与存档的全文互不影响。
                self.messages[-1]._stream_id = self._persist_stream(
                    "tool", raw_content, tool_name=_tool_name)

                # 工具执行结果也会随 messages 发送给模型，估算 token 数计入 sent，其余 toolcallid 上方塞入
                if content:
                    event_bus.put(UIEvent("Token_Send", len(content)))

                # 单独领出来可以考虑放弃掉某些tool的结果，减少token的效果，不过效果会下降
                _turn_transcript.append({
                    "role": "tool",
                    "name": tc_result.name,
                    "tool_call_id": tc_result.id,
                    "result": content,
                })

            # 工具间延迟（可选）
            if self.config.tool_delay > 0:
                time.sleep(self.config.tool_delay)

            # 上下文超长检测
            # 旁路摘要注入：把历史折叠成一条合成摘要消息置于序列前端（一次性前缀替换），
            # 之后所有新轮次继续 append，两次折叠之间全程命中远程前缀缓存。
            self._maybe_compact_prefix()

        is_interrupted = self._interrupt_requested or is_interrupted
        if self._last_api_error:
            final_msg = text_content if text_content else f"[API 调用失败] {self._last_api_error}"
        elif is_interrupted:
            final_msg = final_msg or "任务被中断"
        elif not final_msg:
            final_msg = "达到最大迭代次数"
        # 异常收尾（中断 / API 报错 / 达最大迭代 / 审批 break）未经过无 tool_calls 分支的
        # end_turn，在本轮退出点统一归档。否则该轮内容既不进摘要、又会被后续折叠丢弃。
        # 正常收尾已在分支内 end_turn 并 return，此处不会重复。
        self.ctx.end_turn(raw_user_message, final_msg,
                         transcript=_turn_transcript,
                         start_idx=self._turn_start_idx)
        self._notify(final_msg)
        # 持久化本轮完整消息（只追加本轮新增，避免重复）
        self._archive_current_turn()
        # append-only：messages 序列保留
        reset_agent_config(_config_token)
        elapsed = time.time() - run_start
        total_tokens = console.total_tokens_sent + console.total_tokens_recv
        return {
            "final_response": final_msg,
            "messages": self.messages,
            "iterations": self.iteration_count,
            "completed": False,
            "interrupted": is_interrupted,
            "elapsed": elapsed,
            "total_tokens": total_tokens,
        }


    # 工具执行
    def _dispatch_with_config(self, name: str, args: Dict[str, Any]) -> str:
        """在 worker 线程中注入当前 config 后执行工具，供 subagent_run 复用主 Agent 的 config。"""
        token = set_agent_config(self.config)
        # 同时注入本会话的 team key：team_* 工具内部靠 get_leader() 无参取 leader，
        # 只能从上下文里判断该用哪个会话的 worker 池。工具线程由 copy_context
        # 派生，这里 set 的 key 对该线程内所有工具调用可见。
        # 延迟导入：team 依赖 subagent，顶层导入会形成环。
        from team import set_team_key, reset_team_key
        tkey = set_team_key(self.team_key) if self.team_key else None
        try:
            return registry.dispatch(name, args)
        finally:
            reset_agent_config(token)
            if tkey is not None:
                reset_team_key(tkey)

    def _execute_tools(self, tool_calls: List[Dict[str, Any]],
                       pre_results: Dict[str, str] = None) -> List[ToolCall]:
        """
        执行一组 tool_calls，自动选择并行或串行。
        如果 pre_results 中已有结果，直接使用（流式预执行），不再重复调用。
        """
        pre_results = pre_results or {}
        # 按原始 tool_calls 下标占位，保证返回顺序与模型给出的顺序一致
        slots: List[Optional[ToolCall]] = [None] * len(tool_calls)
        enhanced: List[Tuple[int, ToolCall]] = []
        # 本函数内才产生结果的调用（预执行命中的结果在流式阶段已回报过，不能重复发）
        produced: set = set()

        for idx, tc in enumerate(tool_calls):
            raw_args = tc["function"]["arguments"]
            try:
                args = json.loads(raw_args) if raw_args else {}
            except Exception as e:
                # 参数非法绝不当空参执行：会把「半截 JSON」变成一次性无参调用
                # （exec / write_file 这类工具照样会跑）。直接回错误让模型重发。
                tcall = ToolCall(
                    id=tc["id"],
                    name=tc["function"]["name"],
                    args={},
                )
                tcall.result = json.dumps(
                    {"error": f"工具参数不是合法 JSON，已拒绝执行: {e}"},
                    ensure_ascii=False)
                tcall.duration = 0
                tcall.error = True
                slots[idx] = tcall
                produced.add(idx)
                continue
            tcall = ToolCall(
                id=tc["id"],
                name=tc["function"]["name"],
                args=args,
            )
            # 流式预执行命中（按 name:json(args) 匹配）
            _sig = f"{tcall.name}:{json.dumps(tcall.args, sort_keys=True)}"
            if _sig in pre_results:
                tcall.result = pre_results[_sig]
                tcall.duration = 0
                tcall.error = _result_is_error(tcall.result)
                slots[idx] = tcall
            else:
                enhanced.append((idx, tcall))

        if enhanced:
            # 剩余工具按策略执行（状态栏据此把首个 token 前的 "·" 换成往复推进的星形帧）
            self._set_phase("executing")
            try:
                pending = [tc for _, tc in enhanced]
                if should_parallel(pending):
                    done = self._execute_parallel(pending)
                else:
                    done = self._execute_sequential(pending)
            finally:
                self._set_phase("idle")
            for (idx, _), tc_result in zip(enhanced, done):
                slots[idx] = tc_result
                produced.add(idx)

        # 非预执行路径的结果回报：预执行命中已在流式阶段回报过，重复发会让
        # 前端同一卡片被写两次。CLI 的 _on_tool_result 是空实现。
        for idx in sorted(produced):
            tc = slots[idx]
            self._console._on_tool_result(tc.id, tc.name, tc.args,
                                          tc.result or "", bool(tc.error))

        return [tc for tc in slots if tc is not None]

    def _execute_parallel(self, tool_calls: List[ToolCall]) -> List[ToolCall]:
        """并行执行：每个工具独立超时，超时后不再等待后台线程。

        关键点：ThreadPoolExecutor 退出 with 时会 shutdown(wait=True) join 住 worker，
        把已检测到的超时原样抵消（表现为「超时形同虚设、永久 hang 卡死」）；
        即便手动 shutdown(wait=False)，worker 仍被 concurrent.futures.thread 注册进
        atexit，永久 hang 的线程会让进程退不出去。故改用 daemon 线程（_submit_daemon）。

        线程无法强杀，工具可能仍在后台跑完，故超时结果里提示副作用可能已发生。
        """
        from tools.approval import break_requested, service_pending_approval

        results: List[Optional[ToolCall]] = [None] * len(tool_calls)
        # 已放弃的调用：超时后由外层写入超时结果，工具线程的晚到回写必须被丢弃，
        # 否则同一调用会出现「先报超时、后变成工具自定义内容」的不一致记录
        abandoned: set = set()
        state_lock = threading.Lock()

        def _worker(index: int, tc: ToolCall):
            if self._interrupt_requested or break_requested.is_set():
                tc.result = "[Skipped — user interrupt]"
                tc.error = True
                tc.duration = 0
                with state_lock:
                    if index not in abandoned:
                        results[index] = tc
                return

            start = time.time()
            try:
                result = self._dispatch_with_config(tc.name, tc.args)
            except Exception as e:
                result = json.dumps({"error": str(e)})
            tc.result = result
            tc.duration = time.time() - start
            tc.error = _result_is_error(result)

            with state_lock:
                if index not in abandoned:
                    results[index] = tc

        workers = min(len(tool_calls), self.config.max_workers, _MAX_WORKERS)
        # 批内并发上限：槽位被永久 hang 的工具占满时，其余工具等不到槽位，
        # 由下方 deadline 逻辑判超时返回，而不是无限排队
        slots = threading.BoundedSemaphore(workers)

        def _guarded(index: int, tc: ToolCall, wait_budget: float):
            if not slots.acquire(timeout=max(wait_budget, 0)):
                return  # 未拿到槽位，results[index] 保持 None，由外层按 deadline 判超时
            try:
                _worker(index, tc)
            finally:
                slots.release()

        # 每个工具各自 deadline（从提交时刻起算），避免一个慢工具拖住整批
        # 参数里的 timeout 参与计算，否则模型请求的长任务会被注册值提前掐断
        submit_at = time.time()
        deadlines = [
            submit_at + _resolve_call_timeout(registry.get(tc.name), self.config, tc.args)
            for tc in tool_calls
        ]

        submitted = [
            _submit_daemon(_guarded, i, tc, deadlines[i] - submit_at)
            for i, tc in enumerate(tool_calls)
        ]
        futures = [f for f, _ in submitted]
        ctxs = [c for _, c in submitted]
        for c in ctxs:
            self._track_call_ctx(c)

        aborted = False
        try:
            while True:
                pending = [i for i, f in enumerate(futures) if not f.done()]
                if not pending:
                    break
                if self._interrupt_requested or break_requested.is_set():
                    aborted = True
                    for f in futures:
                        f.cancel()
                    break
                now = time.time()
                # 尚未完成的工具全部超时，才结束等待。
                # deadline 要扣除审批等待：等人按回车不是工具在跑，这段时长
                # 已记在各自 CallContext 上（见 request_approval），此处补偿回去，
                # 否则多个工具逐个审批时排在后面的会被误判成工具超时。
                if all(now >= ctxs[i].effective_deadline(deadlines[i]) for i in pending):
                    break
                # 等待期间服务审批：主线程是唯一能安全占用终端的一方
                service_pending_approval()
                wait_for = min(ctxs[i].effective_deadline(deadlines[i]) - now
                               for i in pending)
                concurrent.futures.wait(futures, timeout=min(0.2, max(wait_for, 0.01)))
        except BaseException:
            # Ctrl+C 会从这里的等待直接抛出，栈展开后走不到下方的 cancel 逻辑，
            # 未完成工具的线程（subagent / team）会在后台继续跑完。
            # 必须在逃逸前把取消信号 + killer 发出去。
            for i, f in enumerate(futures):
                if not f.done():
                    f.cancel()
                    ctxs[i].cancel()
            for c in ctxs:
                self._untrack_call_ctx(c)
            raise

        # 快照：此刻仍未完成的调用才是真正被放弃的（之后线程可能因资源被杀而返回）
        finished = {i for i, f in enumerate(futures) if f.done()}

        # 先标记放弃，阻止工具线程晚到回写；再释放锁做清理（kill 可能耗时数秒）
        with state_lock:
            abandoned.update(i for i in range(len(futures)) if i not in finished)

        # 放弃等待的调用必须终止其登记的外部资源（子进程 / 容器），否则进程残留。
        # 线程本身杀不掉，但 cancel() 会同时置位取消信号，让支持协作式退出的工具
        # （subagent / team）在下个检查点自行返回——这类工具没有可杀的资源。
        for i in sorted(abandoned):
            ctxs[i].cancel()
        for c in ctxs:
            self._untrack_call_ctx(c)

        # 兜底：超时 / 被取消的调用统一填充，调用方绝不能拿到 None
        with state_lock:
            for i, tc in enumerate(tool_calls):
                if results[i] is not None:
                    continue
                if aborted:
                    # 同样换独立对象，避免 worker 稍后回写造成竞态
                    results[i] = ToolCall(
                        id=tc.id,
                        name=tc.name,
                        args=tc.args,
                        result="[Skipped — user interrupt]",
                        duration=time.time() - submit_at,
                        error=True,
                    )
                else:
                    results[i] = _timed_out_call(
                        tc, deadlines[i] - submit_at, time.time() - submit_at, ctxs[i]
                    )

        return results

    def _track_call_ctx(self, call_ctx) -> None:
        """登记执行中的工具上下文，使 interrupt() 能终止其外部资源。

        登记后必须配对 _untrack_call_ctx，否则列表会随轮次无限增长。
        """
        with self._active_call_ctxs_lock:
            self._active_call_ctxs.append(call_ctx)

    def _untrack_call_ctx(self, call_ctx) -> None:
        with self._active_call_ctxs_lock:
            try:
                self._active_call_ctxs.remove(call_ctx)
            except ValueError:
                pass

    def _execute_sequential(self, tool_calls: List[ToolCall]) -> List[ToolCall]:
        """串行执行：每次用一个独立线程包装，支持超时 + interrupt + 审批 break"""
        from tools.approval import break_requested

        for i, tc in enumerate(tool_calls):
            if self._interrupt_requested or break_requested.is_set():
                for remaining in tool_calls[i:]:
                    remaining.result = "[Skipped — user interrupt]"
                    remaining.error = True
                break

            td = registry.get(tc.name)
            # 参数里的 timeout 参与计算，与并行路径保持一致
            timeout = _resolve_call_timeout(td, self.config, tc.args)

            start = time.time()
            # 用 daemon 线程而非 ThreadPoolExecutor：后者 worker 会被注册进 atexit，
            # 永久 hang 时进程退不出去（详见 _submit_daemon）
            future, call_ctx = _submit_daemon(self._dispatch_with_config, tc.name, tc.args)
            self._track_call_ctx(call_ctx)
            try:
                result = _await_tool(future, call_ctx, self._interrupt_event, timeout)
                if result is _TOOL_INTERRUPTED:
                    # 用户中断：工具线程无法强杀，但已通过 cancel() 终止其登记的外部资源
                    # （子进程 / 容器），线程随之自行返回，不能再等它跑完全程。
                    result = "[Skipped — user interrupt]"
                    tc.error = True
            except concurrent.futures.TimeoutError:
                # 线程无法强杀，但可终止其登记的外部资源；kill 不掉的部分靠取消信号
                call_ctx.cancel()
                result = _tool_timeout_result(timeout, call_ctx)
                tc.error = True
            except Exception as e:
                result = json.dumps({"error": str(e)})
                tc.error = True
            except BaseException:
                # Ctrl+C 等中断：subagent / team 没登记可杀资源，只能靠取消信号
                # 让它在下一个检查点退出；不 cancel 就会在后台跑完全程。
                # 必须排在 except Exception 之后：BaseException 是 Exception 的父类，
                # 放前面会把所有业务异常一并吞掉并向上抛，导致工具错误无法回传给模型。
                call_ctx.cancel()
                raise
            else:
                tc.error = False
            finally:
                future.cancel()
                self._untrack_call_ctx(call_ctx)
            tc.result = result
            tc.duration = time.time() - start
            if not tc.error:
                tc.error = _result_is_error(result)

        return tool_calls


    # 模型接口
    def _call_model(self, messages: List[Message],
                    tool_schemas: List[Dict],
                    reasoning_content: str = "") -> Any:
        """
        调用模型。流式返回生成器，由 _consume_stream 消费。
        """
        if self._injected_client is not None or self.config.provider:
            api_messages = []
            length_ = 0
            for msg in messages:
                m = {"role": msg.role, "content": msg.content}
                if msg.reasoning_content:  # 新增
                    m["reasoning_content"] = msg.reasoning_content
                # thinking 块仅 Anthropic 有意义，其他 provider 收到未知字段会报错
                if self.config.provider in ("anthropic", "claude"):
                    if msg.thinking_blocks:
                        m["thinking_blocks"] = msg.thinking_blocks
                if msg.tool_calls:
                    # 非法/半截 arguments 换成 "{}" 再上行，本地记录保持原样
                    m["tool_calls"] = _sanitize_tool_calls_for_transport(msg.tool_calls)
                if msg.tool_call_id:
                    m["tool_call_id"] = msg.tool_call_id
                api_messages.append(m)
                length_ = length_ + len(str(m))

            # 相邻 user 合并：压缩后「摘要(user) + 本轮提问(user)」会并排出现，
            # 部分网关把连续 user 当非法序列。只改发往 API 的副本。
            api_messages = merge_adjacent_user_messages(api_messages)
            # 本次请求的估算规模，供通用 4xx 的溢出判定兜底。与主动压缩判定
            # 共用同一口径：服务端 usage 锚点 + 锚点后新增消息的校准估算
            # （无锚点时才退回全量估算）。锚点的 input_tokens 本身已包含
            # system prompt 与工具定义，故不再单独叠加 tool_schemas。
            self._last_request_est_tokens = self._context_tokens()

            # 预检：上下文过大时提前警告（粗估：1 token ≈ 2 chars，128K ≈ 256K chars）
            # if length_ > 500000:
            #     event_bus.put(UIEvent("MESSAGE",
            #         f"⚠ 上下文较大 ({length_} chars, ~{length_ // 2} tokens)，可能导致连接中断。"))

            # 该模型此前拒收过思考强度参数就直接不注入，避免每轮先撞一次 400
            apply_effort = self.config.model not in self._effort_rejected_models
            extra_body, effort_injected = _merge_extra_body(self.config, apply_effort=apply_effort)
            # reasoning_content 仅对 OpenAI 兼容供应商有意义；Anthropic 请求体没有该字段，
            # 透传会被当作非法参数拒绝。
            if reasoning_content and self.config.provider not in ("anthropic", "claude"):
                extra_body["reasoning_content"] = reasoning_content

            # Hook before_api_call
            hook_manager.trigger("before_api_call", {
                "api_messages": api_messages,
                "model": self.config.model,
                "tool_schemas": tool_schemas,
            })

            chat_kwargs = dict(
                messages=api_messages,
                tool_schemas=tool_schemas,
                model=self.config.model,
                stream=True,
                extra_body=extra_body,
                # 用户点停止后重试/退避立即退出：否则线程会卡在 10 次重试里，
                # 上层仍判「任务运行中」，切模型/新提问一律被拒。
                # 关闭该能力时传 None，走同步调用，Ctrl+C 可直接掐断 socket。
                should_stop=(lambda: self._interrupt_requested) if self._abortable_request else None,
                # 连接类故障重试期间（挂起型最坏 10 次 × 20-30s ≈ 数分钟）
                # 前端只有「思考中」。首次重试即提示，让等待可理解。
                on_retry=self._on_model_retry,
            )
            try:
                response = self.model_client.chat(**chat_kwargs)
            except Exception as e:
                # 模型/网关不认思考强度相关字段时降级重试一次，
                # 并记住该模型，后续请求不再注入。远程 API 不会因此把对话打断。
                if not (effort_injected and _is_effort_rejected_error(e)):
                    raise
                logger.warning(
                    "model %s rejected effort params, retrying without them: %s",
                    self.config.model, e,
                )
                self._effort_rejected_models.add(self.config.model)
                extra_body, _ = _merge_extra_body(self.config, apply_effort=False)
                if reasoning_content and self.config.provider not in ("anthropic", "claude"):
                    extra_body["reasoning_content"] = reasoning_content
                chat_kwargs["extra_body"] = extra_body
                response = self.model_client.chat(**chat_kwargs)
            if self._interrupt_requested:
                # 中断落在「请求已返回、活跃流引用还没登记」的窗口：interrupt()
                # 那时看不到这条流，这里补关一次，避免它占着的连接没人释放
                try:
                    response.close()
                except Exception:
                    pass
                raise RequestAborted("流已被用户中断")
            # 本次请求实际发送的消息条数：usage 锚点的游标。其后新增的工具结果
            # 尚未被服务端计费，压缩判定时需对这部分做本地估算。
            # 取 messages 而非 api_messages 的条数：相邻 user 合并只影响线上形态，
            # 锚点游标必须对齐本地序列，否则会把已发送的内容重复计入新增量。
            self._last_request_msg_count = len(messages)

            # 保存活跃流引用，供 interrupt() 关闭底层连接
            self._active_stream = response

            # Hook after_api_call
            hook_manager.trigger("after_api_call", {
                "api_messages": api_messages,
                "model": self.config.model,
                "response": response,
            })

            return response

    # 响应解析
    def _assemble_tool_calls(self, tool_call_chunks: Dict[str, Dict]) -> List[Dict[str, Any]]:
        """从 tool_call_chunks dict 组装 tool_calls 列表"""
        if not tool_call_chunks:
            return []

        tool_calls = []
        for idx in sorted(tool_call_chunks.keys()):
            tc_data = tool_call_chunks[idx]
            fn = tc_data.get("function", {})
            # arguments 原样保留：这里解析成 dict 再序列化，会把半截 JSON 静默降级成 {}，
            # 等于用空参调用工具（exec 收到 '{"command": "rm -rf' 会照常执行）。合法性
            # 由 _execute_tools 判定，不合法直接拒绝执行并回错误给模型。
            tool_calls.append({
                "id": tc_data.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": fn.get("name", "") or "",
                    "arguments": fn.get("arguments", "") or "{}"
                }
            })
        return tool_calls

    def _extract_text_from_content(self, text: str) -> str:
        """从文本内容中提取最终回复（去掉 <thinking> 标签）"""
        if not text:
            return ""
        # 去掉 <thinking> 标签内容
        outside_think = re.sub(r'<thinking>.*?</thinking>', '', text,
                               flags=re.DOTALL).strip() or ""
        return outside_think

    _SUMMARY_FAIL_LIMIT = 3       # 连续失败次数达此值触发熔断
    # 冷却时长按连续失败次数指数退避，封顶 60s。固定 60s 的代价是 LLM 短抖动
    # （连续 3 次超时）后，后续数十次折叠全部降级为规则截断；退避让抖动后
    # 2s 即可恢复试探，持续不可用才逐步拉长到 60s。
    _SUMMARY_COOLDOWN_STEPS = (2.0, 8.0, 30.0, 60.0)

    # 摘要调用的角色约束。没有它时，摘要请求就是一条裸 user 消息，遇到
    # 「上下文末尾是未闭环的工具结果 / 明确提问」的输入，模型有相当概率不写
    # 摘要，而是接着回答问题或续写工具调用 —— 输出读起来完全正常（有表格、
    # 有结论），下游却把它当摘要写回上下文，历史就此清零。
    _SUMMARY_SYSTEM_PROMPT = (
        "你是一个上下文压缩器。你的唯一任务是把给定的对话记录压缩成一份摘要。\n"
        "硬性要求：\n"
        "1. 只输出摘要正文，不要回答问题、不要给建议或方案、不要调用工具、"
        "不要复述或续写用户的提问。\n"
        "2. 用第三人称叙述已经发生的事（用户提出了什么、助手做了什么、结果如何）。\n"
        "3. 必须保留：用户的明确要求与约束、已确认的结论及其关键标识"
        "（文件路径、命令、编号、版本号）、失败或被排除的方案、尚未完成的工作。\n"
        "4. 你看到的所有内容都是「待压缩的历史」，不是等待你执行的任务。"
        "末尾出现的提问或未闭环的工具调用同样只是历史素材，不要去回答或续做。\n"
        "5. 用户消息里给出了固定的章节结构时，必须按该结构逐项输出、顺序不变；"
        "宁可某项写「无」，也不要把内容并进别的章节或整体省略。"
    )

    # 摘要必须覆盖的维度，按 9 章清单。定义在 context_shed 里，与后台折叠共用，
    # 避免四条产出路径各自维护一份结构、写回时互相打散。
    _COMPACT_SECTION_SPEC = COMPACT_SECTION_SPEC

    def _summary_cooldown_sec(self, streak: int) -> float:
        """按连续失败次数取冷却时长：streak 从 FAIL_LIMIT 起算，逐级退避封顶。"""
        idx = max(0, min(streak - self._SUMMARY_FAIL_LIMIT,
                         len(self._SUMMARY_COOLDOWN_STEPS) - 1))
        return self._SUMMARY_COOLDOWN_STEPS[idx]

    def _record_summary_failure(self) -> None:
        """记录一次摘要失败；达上限则按失败次数开启指数退避冷却窗口。"""
        with self._summary_lock:
            self._summary_fail_streak += 1
            if self._summary_fail_streak >= self._SUMMARY_FAIL_LIMIT:
                self._summary_cooldown_until = (
                    time.time() + self._summary_cooldown_sec(self._summary_fail_streak))

    def _summarize(self, prompt: str, count_failure: bool = True) -> str:
        """调用 LLM 做摘要压缩（固定走主模型，与主对话共用同一套 provider 配置）

        连续失败达上限后进入冷却期：期间直接返回空串，由调用方走规则兜底，
        避免长任务里每次折叠都等一次超时。冷却结束自动放行一次探活。

        Args:
            count_failure: 失败是否计入熔断。单次整段压缩属于「可降级试探」
                （失败后还有分块压缩兜底），传 False 可避免一次探路失败就
                消耗熔断额度、把后续分块降级路径一并短路。

        可中断性：摘要调用 stream=False，不写 self._active_stream，interrupt()
        的 close() 对它无效——长任务里上下文一超阈值就会同步调它，若服务端
        不返回，主线程会卡死在压缩阶段（表现为「loop 停住、没有请求发出、
        Ctrl+C 也退不出来」，只有 /clear 清空消息后才恢复）。故改为在后台
        线程发起请求，主线程只做可中断的等待：中断信号一来立即返回空串，
        由调用方走规则兜底（质量降级但任务不死）。
        """
        if self._summary_fail_streak >= self._SUMMARY_FAIL_LIMIT \
                and time.time() < self._summary_cooldown_until:
            self._summary_exc_tls.exc = None
            return ""
        # 软中断：摘要属于旁路辅助调用，用户请求打断时不再发起新的模型请求
        if self._interrupt_event.is_set():
            self._summary_exc_tls.exc = None
            return ""

        # 每次调用开始先清空上一次的异常：调用方（compress_with_shedding 的
        # should_shed）要靠它判断「本次失败是否与输入体积有关」，残留的旧异常
        # 会让判据错位。
        self._summary_exc_tls.exc = None
        # 本次摘要请求的估算 token（system + prompt），供通用 4xx 的溢出判定兜底
        self._summary_exc_tls.tokens = (
            len(self._SUMMARY_SYSTEM_PROMPT.encode("utf-8"))
            + len(prompt.encode("utf-8")) + 3) // 4
        box: Dict[str, Any] = {}

        def _call():
            try:
                box["resp"] = self.model_client.chat(
                    messages=[
                        {"role": "system", "content": self._SUMMARY_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    tool_schemas=[],
                    model=self.config.model,
                    stream=False,
                    # 摘要 prompt 每次唯一、永不命中缓存，打 cache_control 只会
                    # 让 Anthropic 官方按 1.25x 收取缓存写入费，故跳过断点注入
                    disable_prompt_cache=True,
                    # 摘要有规则兜底 + 熔断，超时按配置（默认 2 × 120s）。
                    # 单次 120s 覆盖实测的最长整段/合并压缩耗时（约 93s）；
                    # 万一超时，第二次尝试仍有机会成功，两次都失败则走规则
                    # 兜底，不影响任务继续。
                    retry_timeout_seq=(float(self.config.summary_timeout),) * 2,
                )
            except BaseException as e:  # noqa: BLE001 - 后台线程：任何异常都不能逃逸
                box["err"] = e

        worker = threading.Thread(target=_call, daemon=True)
        worker.start()
        # 可中断等待：轮询中断信号，避免 Ctrl+C 后仍被摘要请求挂住
        while worker.is_alive():
            if self._interrupt_event.is_set():
                if count_failure:
                    self._record_summary_failure()
                return ""
            worker.join(timeout=0.2)

        # Ctrl+C 可能直接打断 start/join 之间的等待，此时 worker 仍活着
        if "err" in box:
            err = box["err"]
            self._summary_exc_tls.exc = err
            if count_failure:
                self._record_summary_failure()
            # 键盘中断属于用户主动行为，计失败（触发熔断避免反复卡）后原样上抛
            if isinstance(err, KeyboardInterrupt):
                raise err
            return ""
        resp = box.get("resp")
        text = getattr(resp, "content", "") or ""
        if not text:
            self._summary_exc_tls.exc = None
            if count_failure:
                self._record_summary_failure()
            return ""
        with self._summary_lock:
            self._summary_fail_streak = 0
            self._summary_cooldown_until = 0.0
        return text

    _SUMMARY_CHUNK_INSTRUCTION = (
        "请压缩总结以下对话片段，重点保留：用户意图、关键结果、文件路径、"
        "函数/类名、已尝试且失败的方案、正在进行还未完成的工作：\n\n"
    )

    def _summarize_long(self, text: str, instruction: str = None,
                        allow_rule_fallback: bool = True,
                        allow_chunking: bool = True) -> str:
        """压缩超长文本：单次整段优先，失败才降级为分块（map-reduce）。

        默认认为模型窗口足够容纳整段折叠文本，故先整段一次压缩——分段会把
        一条连续的因果链切在两块各自独立的摘要里（map 阶段互不知全局任务），
        跨块的「改这里 / 还是不行」类指代会被各自提炼成互相矛盾的结论。
        整段压缩保住完整上下文，也省掉 map 的并行等待与 reduce 的同步调用。

        整段失败（超窗口/超时/空返回）时才降级分块：块边界优先在 '\\\\n['
        消息头处切开，逐块摘要后 reduce 合并一次。降级路径的失败正常计入
        熔断；整段试探本身不计（见 _summarize 的 count_failure）。全部失败
        时退化为规则式截断（_rule_based_fold），确定性产出非空结果。

        Args:
            text: 待压缩正文
            instruction: 自定义压缩指令前缀（默认通用对话摘要指令，
                工具结果压缩可传入专用指令）
            allow_rule_fallback: LLM 失败时是否允许规则截断兜底。历史折叠
                必须收敛故为 True；工具结果压缩应为 False——LLM 失败时返回
                空串，由调用方降级为硬截断（保留原文头尾，优于行级规则截断）。
            allow_chunking: 整段失败后是否允许降级为分块压缩。压缩阶梯用
                False——分块是最后手段，必须在清理工具结果之类更省的手段
                试完之后才轮到它，否则分块一旦成功就会静默吞掉那些阶梯
                （它对外总是返回非空，调用方再也拿不到失败信号）。
        """
        chunk = max(self.config.summary_chunk_chars, 1000)
        prefix = instruction if instruction is not None else self._SUMMARY_CHUNK_INSTRUCTION

        # 整段单次压缩（默认路径）：失败不计熔断，留出降级空间
        r = self._summarize(prefix + text, count_failure=False)
        if r:
            return r

        # 调用方禁止分块（压缩阶梯的前几级）→ 如实返回失败，让外层继续
        # 尝试清理工具结果等更省的手段
        if not allow_chunking:
            return ""

        if len(text) <= chunk:
            return self._rule_based_fold(text) if allow_rule_fallback else ""

        # 分块压缩：近乎兜底路径，正常不会走到这里。
        #
        # 只在「整段压缩失败」且调用方允许分块时才走。压缩阶梯会传
        # allow_chunking=False，先尝试清理工具结果这类更省的手段，全部失败
        # 后才回头用它做最后一搏——否则分块一旦成功就会静默吞掉那些阶梯。
        #
        # 策略：块数从 2 起逐级翻倍，最多两轮（2 块、4 块）。每多一个断点就
        # 多断一条跨块因果链（map 阶段各块互不知全局任务，「改这里/还是不行」
        # 类指代会被切成互相矛盾的结论），故优先用最少块数。
        #
        # 不再往下细分：按阈值派生关系，2 块每块必然小于窗口的 90%，理论上
        # 一轮就该成功；连续两轮都失败说明模型本身不可用，切更多块无意义，
        # 退规则截断保证收敛即可。
        n_parts = 2
        partials: List[str] = []
        for _ in range(2):
            chunks = self._split_text(text, n_parts)
            # 分块阶段失败不计熔断：块仍过大与「模型不可用」是两回事，
            # 计入会让逐级细分被熔断短路，退不到本可成功的更小块数。
            partials = [p for p in self._map_summarize(
                chunks, prefix, count_failure=False) if p]
            if partials:
                break
            n_parts *= 2

        if not partials:
            return self._rule_based_fold(text) if allow_rule_fallback else ""

        merged = "\n\n".join(partials)
        if len(merged) <= chunk:
            # reduce 是一次无进度的同步 LLM 调用，耗时与 map 单块同量级；
            # 不报进度时用户看到「摘要进度 N/N」后会误以为已完成并卡死。
            self._notify(f"[compact] 正在合并 {len(partials)} 段分段摘要"
                         f"（同步调用模型，可能需要数十秒）...")
            final = self._summarize(
                "以下是同一对话按时间先后切分的分段摘要，请按时间顺序理顺因果关系，"
                "合并为一份连贯摘要，保留全部关键信息（用户意图、关键结果、文件路径、"
                "函数名、已失败的尝试、未完成工作）：\n\n" + merged)
            if final:
                return final
        # reduce 失败或合并后仍超长：分段摘要本身已是压缩态，直接使用
        return merged

    def _split_text(self, text: str, n_parts: int) -> List[str]:
        """把 text 均分成 n_parts 块，边界优先落在消息头（'\\n['）处。

        均分而非按固定大小切：调用方按「最少块数」策略逐级细分，这里只需
        保证每块长度接近、且不在一条消息中间断开。
        """
        n = max(1, int(n_parts))
        if len(text) <= n or n == 1:
            return [text]
        chunks: List[str] = []
        start = 0
        total = len(text)
        for i in range(1, n):
            target = start + (total - start) // (n - i + 1)
            cut = text.rfind("\n[", start + 1, target)
            # 切点需落在目标点前半段内，否则块会失衡
            if cut > start + (target - start) // 2:
                target = cut + 1
            chunks.append(text[start:target])
            start = target
        chunks.append(text[start:])
        return [c for c in chunks if c]

    def _map_summarize(self, chunks: List[str], prefix: str,
                       count_failure: bool = True) -> List[str]:
        """并行压缩各分块，返回与 chunks 顺序一致的摘要列表（失败块为空串）。

        map 阶段的各块彼此独立，串行会在同一次折叠里叠加 N 倍单次延迟（实测
        387K 折叠 7 块即 7 次串行等待）。并发度由 summary_parallel_workers 控制，
        为 1 时退回串行。_summarize 内部已吞掉异常并返回空串，故并发不引入
        map 侧的异常传播；熔断计数由 _summary_lock 串行化，行为与串行一致。

        每完成一块通过 event_bus 报进度：大上下文折叠是同步 LLM 调用（单块
        可达分钟级），无进度反馈时用户无法区分「正在压缩」与「卡死」。
        """
        workers = min(max(int(self.config.summary_parallel_workers or 1), 1), len(chunks))
        if workers <= 1:
            out = []
            for i, c in enumerate(chunks, 1):
                out.append(self._summarize(prefix + c, count_failure=count_failure))
                self._notify(f"[compact] 摘要进度 {i}/{len(chunks)}")
            return out
        # 预热 client：lru_cache 不做 single-flight，并发首次创建会重复构造客户端
        self.model_client
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self._summarize, prefix + c, count_failure): i
                       for i, c in enumerate(chunks)}
            out: List[str] = [""] * len(chunks)
            done = 0
            for fut in concurrent.futures.as_completed(futures):
                out[futures[fut]] = fut.result()
                done += 1
                self._notify(f"[compact] 摘要进度 {done}/{len(chunks)}")
            return out

    def _summary_total_cap(self) -> int:
        """摘要总量上限：与 ContextManager 的二次压缩判据同源。

        两处都用 config.max_summary_chars（由窗口派生、夹在 [8k, 250k]），
        这里再按压缩阈值的一半收一次——阈值极小（小窗口）时摘要不得超过
        阈值本身，否则注回序列立刻又超窗。正常窗口下窗口派生的值已经更小，
        min 取的就是它。
        """
        return max(2000, min(self.config.max_summary_chars,
                             self.config.context_compress_threshold // 2))

    def _rule_based_fold(self, text: str) -> str:
        """规则式截断兜底：LLM 摘要不可用时保证折叠仍可进行（质量降级但不失败）。

        按行处理：'[role] ...' 消息行保留前 500 字符，其余行保留前 200 字符；
        总量超上限时尾部优先保留（最新迭代信息价值更高），且上限与压缩阈值
        挂钩，确保产出大小相对阈值有界、后续折叠可收敛。
        """
        kept = []
        for line in text.split("\n"):
            if not line:
                continue
            kept.append(line[:500] if line.startswith("[") else line[:200])
        result = "\n".join(kept)
        cap = max(min(self.config.summary_chunk_chars,
                      self.config.context_compress_threshold // 4), 1000)
        if len(result) > cap:
            result = "[...前文截断...]\n" + result[-cap:]
        return result or "[空轨迹]"

    @staticmethod
    def _format_tool_calls_text(tool_calls: List[Dict]) -> str:
        """将 tool_calls 列表转为可读文本描述，用于保存对话时替代原始 tool_calls 字段。

        输出格式:
            [工具调用] read_file
            [工具调用] exec (15s)
            [工具调用] patch_file
        """
        lines = []
        for tc in tool_calls:
            fn = tc.get("function", {}) if isinstance(tc, dict) else {}
            name = fn.get("name", "unknown")
            lines.append(f"[工具调用] {name}")
        return "\n".join(lines)

    def _on_model_retry(self, attempt: int, max_attempts: int, exc: Exception) -> None:
        """chat() 层重试回调：首次可重试失败时给前端一条提示。

        只报第一次（后续重试不刷屏）：一条「连接失败，正在重试」已足以解释
        为什么状态停在「思考中」。CLI 走 console.notify 直接打印，
        桌面端走 event_bus MESSAGE → note 一条，两端同一入口 _notify。
        """
        if attempt > 1:
            return
        reason = str(exc) or type(exc).__name__
        reason = reason.splitlines()[0][:120]
        self._notify(
            f"模型调用失败（{reason}），正在重试（最多 {max_attempts} 次，"
            f"每次超时 20-30s）。期间请勿重复发送。", error=True)

    def _notify(self, message: str, error: bool = False) -> None:
        """运行期进度提示（压缩等同步长耗时操作）。

        走 console.notify 而非直接 event_bus：CLI 在 run 期间没有 event_bus
        消费者，事件会积压到下一轮流开始才批量刷出，用户全程看不到进度，
        只能感受到「卡住不动」。
        """
        console = getattr(self, "_console", None)
        if console is not None and hasattr(console, "notify"):
            try:
                console.notify(message, error=error)
                return
            except Exception:
                pass
        event_bus.put(UIEvent("MESSAGE", message, error=error))

    # 后台完成事件单条输出尾部预算：事件是「通知」不是「结果搬运」，
    # 全文留在日志文件里，模型需要时用 read_file/exec cat 取。
    _BG_EVENT_TAIL_CHARS = 1500

    def _inject_background_events(self) -> None:
        """drain 后台完成事件，包成一条 system-reminder 的 user 消息注入。

        两类事件共用同一个注入点（都在迭代开头，tool_calls 已全部配对，协议安全）：
          - exec 软超时转后台的命令
          - /back 转入后台的对话
        合并成**一条** user 消息而不是各发一条：连续两条 user 消息在部分网关
        上会被当作非法序列或合并成一条，语义反而更模糊。

        无事件时 no-op，不产生任何消息。
        """
        from tools.builtin.exec_tool import drain_background_events
        from background_chat import drain_completed_chats, injection_text

        # 只取自己发起的那部分：后台对话里转后台的 exec 属于那一轮，若它比
        # 对话本身跑得久（硬超时才收尾），事件不能落到前台会话里，否则模型
        # 会看到一条自己没执行过的命令结果。按 owner 摘取而非全量取走再过滤，
        # 避免两边互相吞掉对方的通知。
        events = drain_background_events(self._bg_owner)
        # 后台对话（本实例）不接收别的 /back 的结果：那些属于前台会话。
        chats = [] if self._quiet else drain_completed_chats()
        if not events and not chats:
            return

        blocks: List[str] = []
        if events:
            lines = []
            for ev in events:
                status = ("被硬超时强制终止" if ev.get("hard_killed")
                          else f"已退出（exit {ev.get('exit_code')}）")
                tail = ""
                try:
                    with open(ev["log_path"], "r", errors="replace") as f:
                        content = f.read()
                    tail = content[-self._BG_EVENT_TAIL_CHARS:].strip()
                except Exception:
                    tail = "(日志读取失败)"
                lines.append(
                    f"- 命令: {ev.get('command', '')}\n"
                    f"  状态: {status}，pid={ev.get('pid')}\n"
                    f"  完整输出: {ev.get('log_path')}\n"
                    f"  输出尾部:\n{tail}"
                )
            blocks.append(
                "<system-reminder>\n"
                "以下后台 exec 命令已完成（此前因软超时转入后台）。这是系统事件通知，"
                "不是用户的新指令。请结合你转后台时的意图继续推进任务；"
                "输出尾部仅供参考，需要全文时读取日志文件。\n"
                + "\n".join(lines) +
                "\n</system-reminder>"
            )
        if chats:
            blocks.append(injection_text(chats))

        text = "\n".join(blocks)
        self.messages.append(Message(role="user", content=text))
        self.messages[-1]._stream_id = self._persist_stream("user", text)
        event_bus.put(UIEvent("Token_Send", len(text)))

    def _set_phase(self, phase: str) -> None:
        """同步状态栏 phase（如 compressing）；console 不支持时静默跳过。

        CLIConsole 经 property 转发到 OutputEngine.model_phase，动画线程每帧
        读取渲染；ws_console 为同名实例属性。压缩是同步阻塞操作（LLM 摘要
        可达数十秒），期间不设 phase 会一直停留在 idle（显示 offline），
        用户无法区分「正在压缩」与「卡死」。
        """
        console = getattr(self, "_console", None)
        if console is None:
            return
        try:
            setattr(console, "_model_phase", phase)
        except Exception:
            pass


    # 摘要消息构造（含召回补偿）
    _RECALL_HINT_HEADER = SUMMARY_HEADER
    # 低于此阈值时不附带召回提示：提示本身约 200 字符，在小阈值配置下
    # 足以把刚压下去的上下文重新顶回阈值以上，压缩元信息的价值不抵成本。
    _RECALL_HINT_MIN_THRESHOLD = 10000

    def _summary_message_text(self, summary: str,
                              tail_preserved: bool = False) -> str:
        """把摘要包装成注入序列的合成消息文本，附带召回补偿与续做指令。

        Args:
            tail_preserved: 摘要之后跟着原样保留的最近轮次原文。此时要说明
                摘要没见过这些消息，否则模型会把「摘要说还没做」与「正文里
                已经做了」当成矛盾。
        """
        text = self._summary_message_text_with_hints(summary)
        if tail_preserved:
            text += "\n\n" + self._TAIL_PRESERVED_NOTE
        return text + "\n\n" + self._RESUME_DIRECTIVE

    def _summary_message_text_with_hints(self, summary: str) -> str:
        """摘要正文 + 召回补偿信息（不含续做指令）。

        设计理由：摘要必然会磨平细节（路径、函数名、报错原文），
        所以摘要消息里必须给出「原文在哪、怎么取回」，否则模型只能重跑一遍
        已经做过的探查。Jify 的 stream 表是 append-only 的完整存档，
        session_search 可直接检索，这是比重新读文件成本更低的召回通道。

        附带「压缩前最近读取过的文件」清单：这些路径是模型自己确认过有价
        值的，直接在提示里列出可以显著减少折叠后的重复 read_file。

        提示本身受长度预算约束（压缩阈值的 1/10）：压缩阈值很小说明上下文
        处于紧凑状态，此时再塞长提示反而会把刚压下去的上下文顶回阈值以上。
        预算不足时按优先级裁剪——检索指引优先，路径清单按最近优先逐个加。
        """
        text = self._RECALL_HINT_HEADER + "\n" + summary
        if self.config.context_compress_threshold < self._RECALL_HINT_MIN_THRESHOLD:
            return text
        budget = int(self.config.context_compress_threshold * 0.1) - len(text)
        if budget <= 0:
            return text

        hints = []
        if self._session_id:
            hint = (
                f"完整历史原文已存档，可用 session_search 按关键词检索"
                f"（session_id={self._session_id}）。摘要会丢失精确的行号、"
                f"报错原文与代码片段，需要这些细节时优先检索而非重跑工具。"
            )
            if len(hint) <= budget:
                hints.append(hint)
                budget -= len(hint)

        if self._recent_read_paths and budget > 40:
            header = "压缩前最近读取过的文件（可直接 read_file 复读，无需重新搜索）："
            picked = []
            left = budget - len(header)
            # 最近优先：deque 尾部是最新
            for p in reversed(self._recent_read_paths):
                line = f"- {p}"
                if len(line) + 1 > left:
                    break
                picked.append(line)
                left -= len(line) + 1
            if picked:
                hints.append(header + "\n" + "\n".join(picked))

        if hints:
            text += "\n\n" + RECALL_HINT_SEP + "\n" + "\n\n".join(hints)
        return text

    def _strip_summary_wrappers(self, content: str) -> str:
        """从注入的摘要消息里剥出纯摘要正文。

        摘要消息由 `_summary_message_text` 拼装：header + 正文 + 可选召回提示
        + 可选「保留段说明」+ 续做指令。resume 回灌时必须只留正文，否则这些
        包装会随合并压缩反复嵌套、越滚越长。

        裁切顺序自尾向头：续做指令在最后，其次是保留段说明，最后是召回提示
        （后两者位置由是否保留尾部决定，用 rfind 逐个剥掉）。
        """
        text = content or ""
        for marker in (self._RESUME_DIRECTIVE, self._TAIL_PRESERVED_NOTE):
            pos = text.rfind(marker)
            if pos > 0:
                text = text[:pos]
        pos = text.rfind(RECALL_HINT_SEP)
        if pos > 0:
            text = text[:pos]
        text = text.strip()
        if text.startswith(SUMMARY_HEADER):
            text = text[len(SUMMARY_HEADER):].strip()
        return text

    def _adopt_resume_context(self) -> None:
        """resume 后把历史接管进 ctx：回灌旁路摘要 + 登记未压缩轮次。

        必须在 `_repair_dangling_tool_calls` 之后调用（它会插入缺失的 tool 消息、
        改变下标），且在本轮 user 追加之前（否则本轮提问会被当成一组历史）。

        历史分组以一条真实 user 消息为起点，与 `_keep_tail_start` 的判定同源：
        跳过 system-reminder（后台事件注入，不是真实提问）。组起点不落在
        assistant/tool 上，压缩时按 boundary 裁剪才不会切断 tool 配对。
        """
        head_len = 0
        while head_len < len(self.messages) and self.messages[head_len].role == "system":
            head_len += 1
        if head_len >= len(self.messages):
            return

        body_start = head_len
        summary_text = ""
        first = self.messages[head_len]
        if (first.role == "user"
                and str(first.content or "").startswith(SUMMARY_HEADER)):
            summary_text = self._strip_summary_wrappers(str(first.content or ""))
            body_start = head_len + 1

        pending: List[TurnRecord] = []
        start = None
        for i in range(body_start, len(self.messages)):
            m = self.messages[i]
            if m.role != "user":
                continue
            content = str(m.content or "")
            if content.startswith("<system-reminder>"):
                continue
            if start is not None:
                pending.append(self._turn_record(start, i))
            start = i
        if start is not None:
            pending.append(self._turn_record(start, len(self.messages)))

        self.ctx.adopt_resume(summary_text, pending)

    def _restore_resume_context_anchor(self, pre_count: int = 0,
                                       pre_tokens: int = 0) -> None:
        """把保存会话时记录的用量设为 usage 锚点。注入条数少于记录时不设。

        pre_count / pre_tokens 是注入历史前既有消息的条数与用量（会话进行中
        /resume 时存在）：两者相加后锚定整个拼接序列。注入后条数可能多于
        记录（_repair_dangling_tool_calls 补了中断占位），多出的按增量估算。
        """
        tokens = self._resume_context_tokens
        count = self._resume_context_msg_count
        self._resume_context_tokens = 0
        self._resume_context_msg_count = 0
        if tokens <= 0 or count <= 0:
            return
        if len(self.messages) - pre_count < count:
            return
        self._usage_anchor_tokens = pre_tokens + tokens
        self._usage_anchor_count = len(self.messages)

    def _turn_record(self, start: int, end: int) -> TurnRecord:
        """把 [start, end) 这段消息折叠成一条 TurnRecord（只取 user/assistant 文本）。"""
        user_msg = str(self.messages[start].content or "")
        assistant_parts = [str(self.messages[i].content or "")
                           for i in range(start + 1, min(end, len(self.messages)))
                           if self.messages[i].role == "assistant"
                           and self.messages[i].content]
        return TurnRecord(user_msg=user_msg,
                          assistant_msg="\n".join(assistant_parts),
                          start_idx=start)

    # 摘要之后跟着原样保留的最近轮次原文时，必须点明摘要没见过它们 ——
    # 否则模型会把「摘要说下一步要做 X」与「正文里 X 已经做完」当成矛盾，
    # 转而重做一遍（kept-verbatim 说明）。
    _TAIL_PRESERVED_NOTE = (
        "摘要之后的消息是压缩前最近的一段原文，按原样保留。"
        "摘要是在没有看到这些消息的情况下写的，"
        "所以摘要里说「尚未发生」的事，可能已经在这些消息里发生了。"
    )

    # 压缩注入语尾部的续做指令：压缩后序列前端是合成摘要消息，模型容易把它
    # 当成「上一个模型的交接」而先复述一遍再干活。明确要求直接续做可省掉这一轮。
    _RESUME_DIRECTIVE = (
        "从上次中断的地方直接继续，不要再向用户追问。"
        "不要复述或总结这份摘要，不要说明正在恢复上下文，"
        "也不要用「好的，我将继续」之类的开场白——就像这次中断从未发生一样接着做。"
    )

    def _collect_read_paths(self, msgs: List[Message]) -> None:
        """从消息里收集 read_file 的路径，供折叠后的召回提示使用。

        只在消息即将被折叠时调用（那之后这些消息就不在序列里了），
        用 deque 控制上限，避免长任务里无限累积。
        """
        for m in msgs:
            for tc in (m.tool_calls or []):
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
                if path:
                    self._recent_read_paths.append(str(path))

    def _maybe_compact_prefix(self, preserve_current: bool = False,
                              only_replace: bool = False) -> bool:
        """上下文超阈值时折叠前缀历史。

        统一入口，纯对话轮与工具轮均需调用，避免折叠检查点被
        `if not tool_calls: return` 提前返回路径绕过。

        Args:
            preserve_current: 发送前预检模式。True 时禁止把「本轮进行中的 user」
                随历史一并压进摘要（会丢失真实问题），只折叠本轮之前的历史。
            only_replace: 只做「用已有摘要替换已压缩正文」这一零 LLM 动作。
                紧急压缩阶梯用 True —— 其余压缩路径由 _emergency_compress
                自己按序驱动（先压历史、再压全部），避免这里顺带折叠当前轮。
                该模式下不检查阈值：调用方是「API 已明确报错超窗」的响应式
                路径，此时本地判据已被证伪（它认为没超才会让请求发出去）。

        Returns:
            True 表示本次调用改写了上下文。
        """
        # 两套度量并行判定（usage 锚定+估算 / 字符÷2），任一超阈值即压缩。
        # 紧急路径（only_replace）跳过：那时阈值已被 API 报错证伪。
        if not only_replace and not self._should_compress():
            return False

        # 阶梯按「代价从低到高」排列，任何一阶收敛即返回：
        #
        #   0. 清历史工具结果（零 LLM，但不可逆）—— 只能省工具结果，旧正文仍在
        #   1. 旁路摘要替换（零 LLM、秒级）—— 已生成好的摘要直接换掉旧正文
        #   2. LLM 压缩（数十秒，且有失真）
        #
        # 清理排在最前：它是唯一能让「上下文超阈」在不付 LLM 代价、
        # 也不牺牲正文信息的前提下收敛的一阶。工具结果是全部上下文里
        # 信息密度最低的部分，先拿它换空间，剩下的旧正文才轮得到摘要。
        # 门槛用绝对 token 数（省够才动手）而非条数/比例，贴近窗口上限时
        # 清一两条也是划算的。
        if not only_replace:
            # 阶梯 0：清历史工具结果（保留最近 N 条工作现场）
            if self._shed_tools_before_compress():
                if not self._should_compress():
                    return True

            # 阶梯 1：只做零 LLM 替换。无旁路摘要时是空操作（内部直接 return）。
            if self._compact_prefix(self._turn_start_idx,
                                    preserve_current=preserve_current,
                                    only_replace=True):
                if not self._should_compress():
                    return True

        self._set_phase("compressing")
        try:
            return self._compact_prefix(self._turn_start_idx,
                                        preserve_current=preserve_current,
                                        only_replace=only_replace)
        except KeyboardInterrupt:
            # 约定：压缩被中断即放弃本次压缩，上下文原样保留。
            # 只打开熔断 —— 下次触发压缩时 _summarize 直接走本地规则截断
            # （零网络调用），用户重发不会又卡在同一个不响应的请求上。
            self._trip_summary_breaker()
            raise
        finally:
            self._set_phase("idle")

    def _trip_summary_breaker(self) -> None:
        """立即打开摘要熔断：用户已放弃本次压缩，说明摘要通道不可用。

        后续折叠在冷却窗口内直接走规则截断，不再阻塞主线程等一次可能
        永不返回的 LLM 请求。
        """
        with self._summary_lock:
            self._summary_fail_streak = max(
                self._summary_fail_streak, self._SUMMARY_FAIL_LIMIT)
            self._summary_cooldown_until = time.time() + self._summary_cooldown_sec(
                self._SUMMARY_FAIL_LIMIT + 2)

    def _compact_prefix(self, turn_start_idx: int, preserve_current: bool = False,
                        only_replace: bool = False) -> bool:
        """超阈值折叠前缀，置于序列前端。分两条路径：

        边界 = ctx.get_compress_boundary()：session_summary **已覆盖到**的下标。

        - 路径 A（有可直接替换的旧正文）：`boundary` 之前除摘要消息外仍残留尚未折叠的
          旧轮次原文（effective > 0），直接用 session_summary 替换，【零同步 LLM 调用】。
        - 路径 B（无可直接替换内容）：`boundary` 之前只剩摘要消息本身（effective == 0），
          说明旧正文已全部摘要化，但本轮仍未压缩轮次使整体超阈值。此时把「现有摘要 + 未压缩
          轮次原文」合并压缩成一份新摘要后整体替换（**同步一次 LLM**），立即收敛，不必等攒够
          4 轮的定时周期。

        两条路径均保留 system、摘要消息与本轮进行中的尾部（turn_start_idx 之后），
        确保本轮上下文连续。

        Args:
            preserve_current: 发送前预检模式。无摘要兜底分支中，仅压缩「本轮之前的历史」并
                保留本轮 user 原文；无历史可压（如第一轮）时不动作，避免把用户真实问题摘要化。
            only_replace: 只允许「用已有摘要替换已压缩正文」这一零 LLM 动作；
                无摘要可替换时什么都不做，交由调用方按序驱动后续压缩。

        Returns:
            True 表示本次调用确实改写了上下文；False 表示没做任何改动
            （无可替换内容、或压缩失败）。调用方据此判断该阶是否值得重试。
        """
        head = [m for m in self.messages if m.role == "system"]
        summary = self.ctx.get_session_summary()

        if not summary:
            if only_replace:
                return False
            if preserve_current:
                # 发送前预检、且尚无旁路摘要：绝不能压「含本轮」的全部内容，
                # 否则用户本轮真实问题会被摘要化后发给模型。
                if turn_start_idx <= len(head):
                    # 第一轮无跨轮历史可压：整个上下文都是本轮产生的，
                    # 直接压缩全部（保留 user 原文）。压缩请求超窗时内部按
                    # 体积降序清工具结果后重试。
                    # 清理已由 _maybe_compact_prefix 的阶梯 0 先做过一轮：
                    # 能清光的场景在那一阶就收敛了，走到这里说明工具结果
                    # 已无可清（或只剩保留窗口内的现场），只能上摘要。
                    return self._compress_all_with_shedding()
                # 只压本轮之前的历史，保留本轮 user 原文
                history = self.messages[len(head):turn_start_idx]
                self._collect_read_paths(history)  # 折叠后这些消息不再存在，先记下读过的文件
                self._notify(f"[compact] 正在压缩历史上下文（{len(history)} 条消息，"
                             f"同步调用模型，可能需要数十秒）；{self._compress_trigger_detail()}")
                # 与紧急压缩共用压缩通道：压缩请求超窗时清副本里的历史 tool 后重试。
                # 此处无已有摘要，走 _summarize_compaction 分支。
                folded = self._summarize_body_with_shedding(
                    history, len(history), require_existing_summary=False)
                if not folded:
                    return False
                self.ctx.replace_summary(folded)
                head_msgs = head + [
                    Message(role="user", content=self._summary_message_text(folded)),
                ]
                self._replace_messages(head_msgs + self.messages[turn_start_idx:])
                self._turn_start_idx = len(head_msgs)
                return True

            # 兜底：尚无旁路摘要（如不足一轮压缩周期就已超阈值）。
            # 全量压缩（含本轮往返），本轮 user 原文原样保留 —— 它是任务指令
            # 锚点，摘要化会导致长任务跑偏。压缩请求超窗时内部按体积降序
            # 清工具结果后重试。
            self._notify(f"[compact] 正在全量压缩上下文（{len(self.messages)} 条消息，"
                         f"同步调用模型，可能需要数十秒）；{self._compress_trigger_detail()}")
            return self._compress_all_with_shedding()

        # 摘要消息若已存在，固定停靠在 head 之后（下标 len(head)）
        has_summary_msg = (
            len(head) < len(self.messages)
            and self.messages[len(head)].role == "user"
            and str(self.messages[len(head)].content or "").startswith(SUMMARY_HEADER)
        )
        boundary = self.ctx.get_compress_boundary(turn_start_idx)
        # 可直接替换的旧正文条数（排除摘要消息本身）
        effective = boundary - len(head) - (1 if has_summary_msg else 0)

        if effective <= 0:
            if only_replace:
                return False  # 只做零 LLM 替换，路径 B 交给调用方按序驱动
            # 路径 B：无可直接替换的旧正文 → 合并「现有摘要 + 未压缩轮次」重新压缩
            fold_start = len(head) + (1 if has_summary_msg else 0)
            if fold_start >= turn_start_idx:
                # 摘要之后到本轮之前没有正文可合并 → 只能压缩全部（含本轮往返）
                return self._compress_all_with_shedding()
            fold_msgs = self.messages[fold_start:turn_start_idx]
            self._collect_read_paths(fold_msgs)
            self._notify(f"[compact] 正在压缩历史上下文（{len(fold_msgs)} 条消息，"
                         "同步调用模型，可能需要数十秒）...")
            # 与紧急压缩共用同一条压缩通道：压缩请求本身超窗时，在副本上按体积
            # 降序清历史工具结果后重试，而不是直接退化为规则截断。
            merged = self._summarize_body_with_shedding(fold_msgs, len(fold_msgs))
            if not merged:
                return False
            self.ctx.replace_summary(merged)
            head_msgs = head + [
                Message(role="user", content=self._summary_message_text(merged)),
            ]
            tail = self.messages[turn_start_idx:]
            self._replace_messages(head_msgs + tail)
            self._turn_start_idx = len(head_msgs)
            return True

        # 路径 A：只替换「已压缩」部分，未压缩（pending）轮次保留原文
        if boundary <= len(head):
            return False  # 尚无已压缩轮次，无可替换内容（幂等）

        tail = self.messages[boundary:]
        self._collect_read_paths(self.messages[len(head):boundary])
        new_prefix_len = len(head) + 1
        shift = new_prefix_len - boundary
        self._replace_messages(head + [
            Message(role="user", content=self._summary_message_text(summary)),
        ] + tail)
        # 同步平移未压缩轮次记录的 start_idx，并前移本轮起点，避免索引错位
        self.ctx.rebase(shift)
        self._turn_start_idx = turn_start_idx + shift
        return True

    def _summarize_compaction(self, fold_msgs: List[Message],
                              allow_rule_fallback: bool = True,
                              allow_chunking: bool = True) -> str:
        """对一段消息做一次全量 LLM 压缩，返回摘要文本。

        折叠段过大时走分段压缩，而不是直接放弃：放弃等于把整段历史丢弃，
        上下文里连「这里做过什么」都不会留下。分段会切断跨块的因果指代，
        质量不如整段，但保留内容远优于丢弃内容 —— 与 _merge_summary
        保持一致的降级策略。

        不在此处判断折叠段大小：阈值由模型窗口派生，折叠段必然小于窗口，
        整段请求本就能装下；交由 _summarize_long 统一处理（先整段、失败才
        分块、全失败退规则截断），避免重复判断。
        """
        fold_text = serialize_for_summary(fold_msgs)
        prompt_prefix = (
            "以下是一段正在进行的任务的上下文，请压缩成一份摘要。\n"
            "摘要必须覆盖下列 9 项，按此顺序输出；某项确实没有内容时写「无」，"
            "但不得整项省略：\n\n"
            f"{self._COMPACT_SECTION_SPEC}\n"
        )
        prior = self.ctx.get_session_summary()
        if prior:
            prompt_prefix += (
                f"【已有摘要，须严格保留其全部关键信息，"
                f"并按同样的 9 项结构重组】\n{prior}\n\n"
            )
            fold_heading = "【新增的对话原文，需并入上述摘要】"
        else:
            # 没有旧摘要时不能沿用「并入上述摘要」的措辞：模型会据此推断
            # 「上文还有一份没给我的摘要」，在输出里专门解释这一点，
            # 既浪费篇幅又污染摘要正文。
            fold_heading = "【需要压缩的对话原文】"

        prompt = prompt_prefix + f"{fold_heading}\n{fold_text}"
        return self._summarize_long(prompt, instruction=prompt_prefix,
                                    allow_rule_fallback=allow_rule_fallback,
                                    allow_chunking=allow_chunking)

    def _merge_summary(self, existing_summary: str, fold_msgs: List[Message],
                       allow_rule_fallback: bool = True,
                       allow_chunking: bool = True,
                       count_failure: bool = True) -> str:
        """把「现有摘要」与「待并入的对话原文」合并压缩成一份新摘要（路径 B/C 共用）。

        严格保留已有摘要信息，仅追加新轮次的用户意图、关键结果、主要进展与未完成工作。
        待并入原文超长时先分段压缩，防止合并请求自身超窗；合并 LLM 失败时
        退化为「现有摘要 + 规则截断追加」，保证返回非空（折叠必须收敛）。

        Args:
            allow_rule_fallback: LLM 合并失败时是否允许规则截断兜底。常规折叠路径
                必须收敛故为 True；紧急压缩阶梯需要「失败」这个信号来决定是否继续
                清理工具结果，传 False 让失败如实返回空串。
            allow_chunking: 允许预压缩步骤降级为分块。压缩阶梯用 False，
                使分块成为所有更省手段都失败后的最后手段。
            count_failure: 失败是否计入摘要熔断。手动 /compact 传 False ——
                它靠逐次丢内容逼近窗口，连续几次整段失败是正常过程，记成
                熔断会让随后的自动压缩直接跳过 LLM。
        """
        fold_text = serialize_for_summary(fold_msgs)
        chunk = max(self.config.summary_chunk_chars, 1000)
        if len(fold_text) > chunk:
            fold_text = self._summarize_long(
                fold_text, allow_rule_fallback=allow_rule_fallback,
                allow_chunking=allow_chunking)
            if not fold_text:
                return ""
        prompt = (
            "以下是一份已有的会话摘要，请严格保留其全部关键信息：\n\n"
            f"{existing_summary}\n\n"
            "以下是尚未并入摘要的对话原文。请把其中的新信息并入上述摘要，"
            "输出一份完整的合并后摘要。\n"
            "输出必须按下列 9 项结构组织；某项确实没有内容时写「无」，"
            "但不得整项省略：\n\n"
            f"{self._COMPACT_SECTION_SPEC}\n"
            f"【待并入的对话原文】\n{fold_text}"
        )
        try:
            result = self._summarize(prompt, count_failure=count_failure)
            if result:
                return result
        except Exception:
            logger.warning("merge summary failed, falling back to rule-based fold",
                           exc_info=True)
        if not allow_rule_fallback:
            return ""
        # 合并失败兜底：保留现有摘要 + 追加规则截断文本；总量超限时
        # 尾部优先（最新折叠信息价值更高），保证 LLM 长期不可用时摘要仍有界
        merged = (existing_summary + "\n\n[追加折叠-规则截断]\n"
                  + self._rule_based_fold(fold_text))
        cap = self._summary_total_cap()
        if len(merged) > cap:
            merged = "[...更早摘要截断...]\n" + merged[-cap:]
        return merged

    @staticmethod
    def _estimate_tokens(messages) -> int:
        """按 UTF-8 字节估算 token 的原始值（未乘校准系数）。"""
        return estimate_tokens(messages)

    def _estimate_tokens_calibrated(self, messages) -> int:
        """估算并乘以在线校准系数，向该模型的实际 tokenizer 收敛。

        系数由 _calibrate_estimate_ratio 用服务端 usage 反推得到，初始 1.0
        （即原始「4 字节 = 1 token」）。样本不足或从未拿到 usage 时保持原值。
        """
        raw = estimate_tokens(messages)
        if raw <= 0 or self._estimate_ratio == 1.0:
            return raw
        return int(raw * self._estimate_ratio)

    def _record_usage_anchor(self, input_tokens: int, output_tokens: int,
                             msg_count: int) -> None:
        """记录服务端 usage 作为上下文锚点；取不到则不动（沿用旧锚点或全量估算）。

        input_tokens 是「本次请求发送的全部输入」，加上本次生成量即为截至该次
        请求的上下文总量。msg_count 是那次请求覆盖的消息条数，其后的新增内容
        由本地估算补齐。
        """
        if not input_tokens or msg_count <= 0:
            return
        # 先用本次「实际输入 / 本地估算」标定比例，再更新锚点 —— 顺序反了会
        # 用新的 msg_count 去切旧消息，比例失真。
        self._calibrate_estimate_ratio(input_tokens, msg_count)
        self._usage_anchor_tokens = int(input_tokens) + int(output_tokens or 0)
        self._usage_anchor_count = int(msg_count)

    def _calibrate_estimate_ratio(self, input_tokens: int, msg_count: int) -> None:
        """用服务端真实输入量标定本地估算的偏差系数。

        固定「4 字节 = 1 token」在不同内容上偏差可达 ±40%（实测：真实英文散文
        高估 47%、JSON 低估 40%），而 JSON 恰是工具输出的常见格式。这里用实际
        值反推比例做在线校准，误差随轮次自动收敛。

        平滑而非直接替换：单次请求可能因为缓存命中/tokenizer 边界效应出现
        离群值，直接采纳会让判定抖动。EMA 取 0.3 权重，跑几轮即可稳定。

        采样条件：估算基数太小（<500 token）时比例的信噪比很低，跳过；
        算出的比例落在 [0.5, 5.0] 之外说明这次采样异常（如网关回报口径不同），
        同样跳过，避免污染。
        """
        base = self._estimate_tokens(self.messages[:msg_count])
        if base < 500:
            return
        ratio = input_tokens / base
        if not (0.5 <= ratio <= 5.0):
            return
        if self._estimate_ratio_samples == 0:
            self._estimate_ratio = ratio
        else:
            self._estimate_ratio = 0.7 * self._estimate_ratio + 0.3 * ratio
        self._estimate_ratio_samples += 1

    def _invalidate_usage_anchor(self) -> None:
        """上下文被整体重写（压缩替换正文）后作废旧锚点。

        锚点记的是「那次请求的输入量 + 覆盖条数」，正文被摘要替换后两者都不再
        对应现有序列，继续用会严重错算。作废后退回全量估算，下次请求拿到新
        usage 自动重建。校准比例不随之作废 —— 它反映的是模型对文本的压缩率，
        与具体上下文内容无关。
        """
        self._usage_anchor_tokens = 0
        self._usage_anchor_count = 0

    def _context_tokens(self) -> int:
        """当前上下文的 token 量：服务端锚点 + 锚点之后新增内容的估算。

        无锚点时（首轮、或网关不返回 usage）退回全量估算。估算值乘以在线
        校准得到的偏差系数，使其向该模型的实际 tokenizer 收敛。
        """
        if self._usage_anchor_tokens and 0 < self._usage_anchor_count <= len(self.messages):
            fresh = self.messages[self._usage_anchor_count:]
            return self._usage_anchor_tokens + self._estimate_tokens_calibrated(fresh)
        return self._estimate_tokens_calibrated(self.messages)

    def _context_tokens_legacy(self) -> int:
        """字符口径的 token 估算（字符数 ÷ 2），与 _context_tokens 共用同一锚点。

        与 _context_tokens 并行的第二道判据。两者偏差方向相反：
          - 中文：字节/4 估 0.75 tok/字（偏低），字符/2 估 0.5 tok/字（更低）
          - 英文/代码：字节/4 估 0.25 tok/字符（准），字符/2 估 0.5（偏高）
        取两者较大值判定，任一口径认为该压就压 —— 宁可早压一次，也不要
        因为某一口径低估而撞上服务端硬限制。

        基线取服务端 usage 锚点（与 token 口径同一个），锚点之后的新增内容
        才用字符估算：锚点前是真实量，不会因字符 ÷2 的系统性偏差反复触发
        清理；锚点失效（清理工具结果、压缩替换正文）后退回全量字符估算，
        等下一次请求返回 usage 再重建。

        字符数由 estimate_chars 统计（只算上行字段），不能用 len(str(m))：
        后者把 dataclass 的字段名与 None 也算进去，短消息上虚高可达数十倍，
        会让本口径在上下文仅用掉三成窗口时就判超阈值、提前触发压缩。
        """
        if self._usage_anchor_tokens and 0 < self._usage_anchor_count <= len(self.messages):
            fresh = self.messages[self._usage_anchor_count:]
            return self._usage_anchor_tokens + estimate_chars(fresh) // 2
        return estimate_chars(self.messages) // 2

    def _should_compress(self) -> bool:
        """两套度量并行判定，任一达到各自阈值即触发压缩。

        token 口径用服务端 usage 锚定（精确）+ 增量估算；字符口径沿用项目
        既有的 ÷2 换算。两者阈值都由同一个模型窗口派生，量纲各自匹配。
        """
        cfg = self.config
        if self._context_tokens() > cfg.context_compress_threshold_tokens:
            return True
        if self._context_tokens_legacy() > cfg.context_compress_threshold_tokens:
            return True
        return False

    def _compress_trigger_detail(self) -> str:
        """压缩判定的数值快照，附在压缩提示里。

        没有这组数字时，用户只看到「正在压缩」却不知道超的是哪个口径、
        阈值是多少，只能靠猜；排障也必须先能看到这三个量。
        """
        cfg = self.config
        mc = cfg.get_model_config(cfg.active_model_name or "")
        if mc is None:
            for m in cfg.models:
                if m.model == cfg.model:
                    mc = m
                    break
        window = (mc.context_window if mc is not None else 0) or 0
        return (f"判据：估算 {self._context_tokens():,} tok / 字符口径 "
                f"{self._context_tokens_legacy():,} tok / 阈值 "
                f"{cfg.context_compress_threshold_tokens:,} tok"
                f"（窗口 {window:,}，{len(self.messages)} 条消息）")

    def _active_context_window(self) -> int:
        """当前模型窗口（token）。优先取激活模型配置；找不到时按阈值反推兜底。

        压缩阈值由窗口的 85% 派生（见 derive_compress_params），反推只是
        配置缺模型条目时的保守估计。
        """
        cfg = self.config
        mc = cfg.get_model_config(cfg.active_model_name or "")
        if mc is None:
            for m in cfg.models:
                if m.model == cfg.model:
                    mc = m
                    break
        if mc is not None and mc.context_window:
            return int(mc.context_window)
        return int(cfg.context_compress_threshold_tokens / 0.85)

    def _shed_regions(self) -> tuple:
        """返回 (摘要之后的起点, 本轮 user 下标)，用于限定工具结果的清理范围。

        起点跳过 system 与旁路摘要消息：两者都不能被工具结果清理碰到，
        摘要消息更不是 tool 消息，跳过只为让下游下标计算简单。
        """
        start = 0
        while start < len(self.messages) and self.messages[start].role == "system":
            start += 1
        if (start < len(self.messages)
                and self.messages[start].role == "user"
                and str(self.messages[start].content or "").startswith(SUMMARY_HEADER)):
            start += 1
        turn_start = self._turn_start_idx
        if not (start <= turn_start <= len(self.messages)):
            turn_start = start
        return start, turn_start

    def _shed_tools_before_compress(self) -> bool:
        """级 1 减重：把工具结果换成占位符（零 LLM、零失败风险）。

        与 compress_with_shedding 的分工：那个是「压缩请求本身超窗」时对发给
        压缩模型的快照副本做的兜底清理，清完必须接着压缩；这里作用在主上下
        文，清完若已收敛就不再调模型，直接返回，省掉一次摘要调用。

        范围是摘要消息之后的整段活上下文；最近的 tool_shed_keep_recent 条由
        函数内部按出现顺序保护，那是模型当前的工作现场，清掉会导致下一步重
        复调用同一工具。

        Returns:
            True 表示确实清空了一批内容（不代表已收敛，调用方需重新判定）。
        """
        if not self.config.tool_shed_enabled:
            return False
        start, _turn_start = self._shed_regions()
        if start >= len(self.messages):
            return False
        try:
            changed, saved = shed_tool_results(
                self.messages, start, len(self.messages),
                ratio=1.0,
                session_id=self._session_id,
                notify=self._notify,
                keep_recent=self.config.tool_shed_keep_recent,
                # 不设收益门槛：走到这里就是需要空间，能省多少是多少。
                # 保留最近 N 条工作现场由 keep_recent 负责，与收益无关。
                min_saved_tokens=self.config.tool_shed_min_saved_tokens,
            )
        except Exception:
            # 减重是旁路优化，任何异常都不能阻断主流程压缩
            logger.debug("shed tools before compress failed", exc_info=True)
            return False
        if changed:
            # 消息条数骤减，按「原输入量 + 增量条数」记的锚点不再对应现有序列
            self._invalidate_usage_anchor()
            logger.debug("shed %d chars of tool results before compress", saved)
        return changed

    def _summarize_body_with_shedding(self, body: List[Message], cur_start: int,
                                      allow_rule_fallback: bool = False,
                                      require_existing_summary: bool = True) -> str:
        """压缩 body；压缩请求本身超窗时，在【副本】上逐级清工具结果后重试。

        主上下文全程不动 —— 清理只作用于这份要发给压缩模型的快照。只有拿到
        非空摘要才由调用方写回主上下文。

        清理顺序（历史价值最低优先牺牲）：
            不清理 → 历史轮工具结果全清 → 当前轮 50% → 再一半 → 全清
        每级按体积降序挑，清完立即重试压缩。

        Args:
            body: 待压缩消息（内部会 deepcopy，调方的列表不被修改）
            cur_start: body 中当前轮往返的起始下标；其后视为「当前轮」
            allow_rule_fallback: 压缩失败时是否退化为规则截断
            require_existing_summary: True 时仅当 ctx 已有旁路摘要才用
                _merge_summary（合并旧摘要）；False 时忽略已有摘要，直接对
                body 做全量摘要（无旁路摘要的首次压缩场景）。

        Returns:
            摘要文本；所有级别都失败时返回空串。
        """
        existing = self.ctx.get_session_summary() if require_existing_summary else ""

        def _summarize(msgs, allow_chunking):
            if existing:
                return self._merge_summary(
                    existing, msgs, allow_rule_fallback=allow_rule_fallback,
                    allow_chunking=allow_chunking)
            return self._summarize_compaction(
                msgs, allow_rule_fallback=allow_rule_fallback,
                allow_chunking=allow_chunking)

        def _chunking(msgs):
            # 最后手段：允许分块降级（耗时更长但能保留内容）
            if existing:
                return self._merge_summary(
                    existing, msgs, allow_rule_fallback=allow_rule_fallback)
            return self._summarize_compaction(
                msgs, allow_rule_fallback=allow_rule_fallback)

        def _should_shed() -> bool:
            """上一次压缩失败是否由「输入超出窗口」引起。

            连接失败 / 鉴权错误 / 5xx 这类与体积无关的失败，清工具结果救不了：
            清掉的内容换不回摘要，只会白烧几十秒的多级重试，还给用户一条
            误导性的「压缩输入超窗」提示。_summarize 把最近的异常挂在
            _summary_exc_tls 上，这里按同一套判据区分。
            """
            exc = getattr(self._summary_exc_tls, "exc", None)
            if exc is None:
                # 无异常信息（空返回）时无从判断，按旧行为继续降级
                return True
            return self._looks_like_context_overflow(
                exc, getattr(self._summary_exc_tls, "tokens", 0),
                self._active_context_window())

        return compress_with_shedding(body, cur_start, _summarize,
                                      notify=self._notify,
                                      chunking_fn=_chunking,
                                      should_shed=_should_shed)

    def _compact_history_with_shedding(self) -> bool:
        """压缩「历史摘要 + 当前 user 之前的内容」，请求超限时清历史 tool 重试。

        与旧路径 B 的区别：压缩请求本身超窗时，在这份压缩输入的副本上按体积
        降序清历史轮工具结果后重试，而不是直接退化为规则截断。主上下文全程
        不动，只有拿到摘要才写回。

        当前轮的完整往返原样保留在摘要之后 —— 它还没到牺牲的时候。

        Returns:
            True 表示已生成摘要并替换上下文。
        """
        head = [m for m in self.messages if m.role == "system"]
        start, turn_start = self._shed_regions()
        body = self.messages[start:turn_start]
        if not body:
            return False
        self._collect_read_paths(body)
        summary = self._summarize_body_with_shedding(body, len(body))
        if not summary:
            return False
        self.ctx.replace_summary(summary)
        head_msgs = head + [
            Message(role="user", content=self._summary_message_text(summary)),
        ]
        self._replace_messages(head_msgs + self.messages[turn_start:])
        self._turn_start_idx = len(head_msgs)
        return True

    def _keep_tail_start(self, start: int) -> int:
        """返回压缩时应原样保留的尾部起点（最后 COMPACT_KEEP_GROUPS 组的第一条）。

        组以一条真实的 user 消息起头，其后是完整的 assistant/tool 往返，因此
        从组首切开不会破坏 assistant(tool_calls) 与 tool 的配对。
        旁路摘要消息与后台事件注入的 system-reminder 不是真实提问，不参与选点。

        Args:
            start: 搜索下界（摘要消息之后），system 与摘要本身不参与。

        Returns:
            保留段起点下标；没有真实 user 消息时返回 len(self.messages)（不保留）。
        """
        user_idx = []
        for i in range(max(0, start), len(self.messages)):
            m = self.messages[i]
            if m.role != "user":
                continue
            content = str(m.content or "")
            if content.startswith(SUMMARY_HEADER):
                continue
            if content.startswith("<system-reminder>"):
                continue
            user_idx.append(i)
        if not user_idx:
            return len(self.messages)
        keep = max(0, int(self.config.compact_keep_groups))
        if keep <= 0:
            return len(self.messages)
        return user_idx[-keep]

    def _compress_all_with_shedding(self, discard_on_overflow: bool = False) -> bool:
        """压缩「历史摘要 + 当前 user 之前 + 当前轮往返」，请求超限时清副本重试。

        按「轮次组」切成两段，最近 COMPACT_KEEP_GROUPS 组原样保留，
        其余全部送摘要。保留组的价值在于
        压缩后模型仍看得到最近一次的完整工具输出，不会立刻重跑同一条命令。

        切点落在一条真实 user 消息上；若可压部分为空（整个上下文只有一组），
        则退化为全量压缩，不保留尾部 —— 否则会压不动而陷入重复压缩。

        压缩输入超窗时，在副本上按体积降序逐级清工具结果
        （历史轮全清 → 当前轮 50% → 再一半 → 全清）后重试，主上下文全程不动。

        Args:
            discard_on_overflow: 清工具结果仍不够时，是否继续丢最旧正文。
                仅供用户显式 /compact 使用（有损授权）；自动路径必须为 False，
                静默丢历史会让模型凭空失忆。

        Returns:
            True 表示已生成摘要并替换上下文。
        """
        head = [m for m in self.messages if m.role == "system"]
        start, turn_start = self._shed_regions()

        keep_start = self._keep_tail_start(start)
        if keep_start <= start:
            keep_start = len(self.messages)   # 无可压部分：退化为全量压缩

        body = self.messages[start:keep_start]
        tail = self.messages[keep_start:]
        if not body:
            return False
        cur_in_body = max(0, min(len(body), turn_start - start))
        self._collect_read_paths(body)
        if discard_on_overflow:
            # 先走常规的「清工具结果」阶梯（零信息损失），全失败才丢正文。
            summary = self._summarize_body_with_shedding(body, cur_in_body)
            if not summary:
                summary = self._summarize_body_with_discard(body)
        else:
            summary = self._summarize_body_with_shedding(body, cur_in_body)
        if not summary:
            return False
        self.ctx.replace_summary(summary)
        # 仅当本轮往返全部并入摘要（tail 为空）时才跳过 pending。tail 非空时
        # 本轮原文仍在正文且不在摘要里，必须入 pending —— 否则下次压缩 boundary
        # 会越过它走零 LLM 路径 A，把未进摘要的原文直接删掉（内容永久丢失）。
        if not tail:
            self.ctx._skip_pending_once = True
        head_msgs = head + [
            Message(role="user",
                    content=self._summary_message_text(summary,
                                                      tail_preserved=bool(tail))),
        ]
        head_msgs.extend(tail)
        self._replace_messages(head_msgs)
        if tail:
            # 本轮 user 落在保留段内，前移下标以免索引错位
            self._turn_start_idx = (len(head) + 1
                                    + max(0, turn_start - keep_start))
        else:
            self._turn_start_idx = len(head_msgs) - 1
        return True

    def _emergency_budget_left(self) -> bool:
        """是否还有紧急压缩额度。limit <= 0（默认）表示不限制。

        不限制不等于可能死循环：_emergency_compress 内部每阶只做一次并记
        标记，全部阶梯走过仍被拒就返回 False，调用方随即 break。
        """
        limit = self.config.emergency_compress_limit
        return limit <= 0 or self._emergency_count < limit

    def _emergency_compress(self, user_message: str) -> bool:
        """上下文溢出后的反应式压缩阶梯。

        判据完全交给远程：每一阶只要确实改写了上下文就返回 True，由调用方
        立即重发主请求，用 API 的返回（成功 / 仍报超窗）验收这一阶够不够。
        本地不做「降幅够不够」的长度判断 —— 走进这个函数的前提就是本地判据
        已被证伪（它认为没超，实际却被 API 拒了），再用任何本地阈值当验收
        标准，都只是在用一把坏尺子量。

        阶梯（代价从低到高，一次调用只走一阶）：
            0. 清工具结果（零 LLM，保留最近 N 条工作现场）：改了即重发
            1. 旁路摘要替换（零 LLM）：有已生成但未替换进上下文的摘要 → 替换
            2. 压缩历史：把「已有摘要 + 当前 user 之前的内容」发压缩模型。
               压缩请求超窗 → 在副本上清历史轮工具结果后重试（全清）
            3. 压缩全部：历史已摘要化仍超窗，把当前轮往返也并入。
               压缩请求超窗 → 在副本上清当前轮工具结果后重试（50% → 25% → 0%）
            4. 全部失败 → 返回 False，由调用方如实上报，提示用户 /clear

        阶梯 2/3 各自只执行一次（_emergency_history_done / _emergency_all_done）：
        重发仍被拒说明这一阶做完还是压不下去，重复执行只会再烧一次 LLM 调用。

        Args:
            user_message: 本轮用户输入（保留签名兼容，当前未使用）

        Returns:
            True 表示上下文已被本阶改写，值得重发主请求验收；
            False 表示所有阶梯都已走过且压不动，调用方应如实上报。
        """
        self._set_phase("compressing")
        try:
            # 阶梯 0：清工具结果（零 LLM），先拿信息密度最低的部分换空间
            if self._shed_tools_before_compress():
                return True

            # 阶梯 1：旁路摘要替换（零 LLM），当前轮工作现场不动
            if self._maybe_compact_prefix(preserve_current=True, only_replace=True):
                return True

            # 阶梯 2：压缩历史，压缩请求超窗时清副本里的历史 tool 后重试
            if not self._emergency_history_done:
                start, turn_start = self._shed_regions()
                if self.messages[start:turn_start]:   # 有历史正文可压
                    self._notify("[compact] 正在压缩历史上下文"
                                 "（同步调用模型，可能需要数十秒）...")
                    if self._compact_history_with_shedding():
                        self._emergency_history_done = True
                        return True

            # 阶梯 3：历史已摘要化仍超窗 → 连当前轮往返一并压缩。
            # 做过一次仍被拒，说明摘要 + 保留尾部本身就超过真实窗口，
            # 再压没有意义，直接如实失败，不再重复烧 LLM。
            if self._emergency_all_done:
                return False
            self._notify("[compact] 历史已摘要化仍超限，"
                         "正在把当前轮往返一并压缩...")
            if self._compress_all_with_shedding():
                self._emergency_history_done = True
                self._emergency_all_done = True
                return True
            return False
        finally:
            self._set_phase("idle")

    # 可能承载「上下文溢出」的 HTTP 状态码。None 表示异常没有 status
    # （原生网络错、SDK 非 HTTP 异常、流内 error 事件），这类也要参与关键词判定。
    # 限死在 400/413/422：5xx 是服务端故障，压缩对它们毫无作用。
    _OVERFLOW_STATUS = frozenset({None, 400, 413, 422})

    # 上下文溢出的报错文案。各家措辞不同，官方与兼容端点混用，只能按文案召回。
    _OVERFLOW_KEYWORDS = (
        # 第三方 anthropic / openai 兼容端点（实测口径）
        "range of input length should be",
        # OpenAI
        "context_length_exceeded",
        "maximum context length",
        # Anthropic
        "prompt is too long",
        "input is too long",
        # Gemini
        "contextwindowexceedederror",
        "but model only supports up to",
        "exceeds the context window",
        # llama.cpp / 本地推理
        "exceeds the available context size",
        # Mistral
        "reduce the length of the messages",
        # HuggingFace TGI
        "`inputs` tokens + `max_new_tokens` must be",
        # Azure
        "context exceeds your deployment",
        # 其余厂商的常见长句
        "longer than the maximum model length",
        "exceeds the maximum number of tokens allowed",
        "input token length too long",
        "maximum prompt length",
        # 通用兜底
        "context length",
        "context too long",
        "maximum context",
        "token limit",
        "too many tokens",
        "context window",
    )

    # 误报排除：文案里常也带 length/token，但语义不是「输入超窗」，压缩对它无用。
    # 刻意不排除 max_tokens —— 部分厂商的溢出报错是
    # "input length and `max_tokens` exceed context limit"，排除它会漏报。
    _OVERFLOW_EXCLUDE = (
        "policy_blocked",
        "dlp_request_denied",
        "string too long. expected a string with maximum length",
        "expected maxlength",
    )

    # 输出上限类报错：真实原因是 max_tokens 配置过大或输出超限，压缩上下文对它
    # 没有帮助（压完照样超）。这类必须单独拦掉，否则会白烧一整轮压缩阶梯，
    # 最后仍以同样的错误失败。用户要改的是 max_tokens 或输出长度，不是历史。
    _OUTPUT_LIMIT_MARKERS = (
        "input length and `max_tokens` exceed context limit",
        "maximum allowed number of output tokens",
        "output token maximum",
    )

    @staticmethod
    def _extract_error_status(error: Exception) -> Optional[int]:
        """从异常里取 HTTP 状态码。

        不同 SDK / 中转的承载位置不一：
          - OpenAI SDK:            error.status_code
          - Anthropic SDK:         error.status_code（旧版 error.status）
          - httpx / requests 封装:  error.response.status_code
        取不到一律返回 None —— 交由关键词判定，不因缺状态码就放过。
        """
        for attr in ("status_code", "status"):
            raw = getattr(error, attr, None)
            if isinstance(raw, int):
                return raw
        resp = getattr(error, "response", None)
        if resp is not None:
            for attr in ("status_code", "status"):
                raw = getattr(resp, attr, None)
                if isinstance(raw, int):
                    return raw
        return None

    @classmethod
    def _looks_like_context_overflow(cls, error: Exception,
                                     estimated_tokens: int = 0,
                                     window_tokens: int = 0) -> bool:
        """判断 API 错误是否由上下文溢出导致。

        两道闸门，缺一不可：

        1. 状态码闸门 —— 只认 400 / 413 / 422 与「无状态码」。5xx 是服务端故障、
           429 是限流，压缩对它们没有意义，误判会白烧一整轮压缩阶梯。
        2. 关键词闸门 —— 各家报错文案不同且官方/兼容端点混用，按文案召回；
           命中排除表的一律否决，避免把 DLP、字段超长、输出上限当成溢出。

        文案闸门失手时的兜底（可选参数）：部分厂商对超窗只回通用 4xx 文案
        （如 "Invalid request parameters"），没有任何关键词可判。调用方在能
        拿到请求规模时传入估算 token 与模型窗口，估算已不小于窗口即按溢出
        处理 —— 宁可多压一次，也不要把本可恢复的超窗当普通报错抛给用户。

        刻意不把裸的 reduce / truncate / too long 放进关键词：过于宽泛，
        任何带这两词的错误都会被误吃。
        """
        status = cls._extract_error_status(error)
        if status not in cls._OVERFLOW_STATUS:
            return False

        msg = str(error).lower()
        if any(kw in msg for kw in cls._OVERFLOW_EXCLUDE):
            return False
        # 输出上限类：压缩救不了，先把信号交回给调用方，别白烧阶梯
        if any(kw in msg for kw in cls._OUTPUT_LIMIT_MARKERS):
            return False
        if any(kw in msg for kw in cls._OVERFLOW_KEYWORDS):
            return True
        return (estimated_tokens > 0 and window_tokens > 0
                and estimated_tokens >= window_tokens)

    @property
    def interrupt_requested(self) -> bool:
        """是否已收到用户中断请求（还没跑完的任务不再接受并发操作，但可短暂等待收尾）。"""
        return self._interrupt_requested

    def interrupt(self) -> None:
        """请求中断当前循环，优雅打断"""
        self._interrupt_requested = True
        self._interrupt_event.set()  # 触发中断事件
        # 关闭底层 HTTP 流，使阻塞等待首个 chunk 的迭代立即退出
        if self._active_stream is not None:
            try:
                self._active_stream.close()
            except Exception:
                pass
        # 终止正在执行的工具：置取消信号并杀掉其登记的外部资源（子进程 / 容器）。
        # 只置 Event 不够——工具线程卡在 proc.wait 时看不到它，必须 cancel()
        # 才会真正 kill。桌面端/WebUI 没有 KeyboardInterrupt 可用作打断，
        # 这条是它们唯一能停住工具的通路（CLI 的 Ctrl+C 另有一层 raise 路径）。
        with self._active_call_ctxs_lock:
            ctxs = list(self._active_call_ctxs)
        for ctx in ctxs:
            try:
                ctx.cancel()
            except Exception:
                pass
        # 传播中断到 Team 模式：中断正在执行的 Worker 任务（不关闭团队结构）
        try:
            from team import get_leader
            # 显式传本会话的 key：interrupt() 可能在事件循环线程被调用，
            # 那里不一定有工具上下文，不能让 ContextVar 决定中断哪个会话的 worker。
            leader = get_leader(self.team_key)
            if leader is not None:
                leader.interrupt()
        except Exception:
            pass


