"""JifyCLI - CLI Agent + Slash commands + REPL loop."""

from __future__ import annotations

import argparse
import locale
import time
import json
import os
import queue
import random
import re
import shutil
import subprocess
import textwrap
import threading
import sys
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application
from prompt_toolkit.completion import Completer, WordCompleter, Completion
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.keys import Keys
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout, ScrollablePane
from prompt_toolkit.layout.containers import HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style as PTStyle
from rich.console import Console
from rich.padding import Padding
from rich.rule import Rule
from rich.text import Text

from agent_loop import AgentLoop, AgentConfig
from self_evolution import SelfEvolutionEngine, EvolutionTask
from model_client import get_model_client
from agent_p2p import (
    init_p2p, stop_p2p, set_request_handler,
    build_prompt_from_message,
)
from output_engine import JifyTheme
from cli.console import CLIConsole
from .bootstrap import ensure_jify_home
from version_check import check_update

try:
    from importlib.metadata import version as _pkg_version
    _VERSION = _pkg_version("jify")
except Exception:
    _VERSION = "0.0.0"

console = JifyTheme.create_console()


# Slash 命令系统 — 输入 "/" 自动补全
SLASH_COMMANDS: Dict[str, str] = {
    "model": "切换模型 (switch model)  —  /model <model_name>",
    "refresh_config": "重载 config.yaml (reload config)  —  /refresh_config",
    "approve": "审批开关 (toggle approval)  —  /approve <yes|no>",
    "tools": "工具参数完整展示开关 (toggle full tool args)  —  /tools <full|brief>",
    "compact": "压缩上下文为摘要 (compact context now)  —  /compact [force]",
    "resume": "加载历史对话 (load session)  —  /resume <session_id>",
    "sessions": "列出最近对话会话 (list sessions)  —  /sessions",
    "clear": "清除对话历史 (clear history)  —  /clear",
    "back": "后台执行一条提问，完成后结果并入对话 (run in background)  —  /back <prompt>",
    "help": "显示帮助信息 (show help)  —  /help",
    "hook": "显示hook信息 (show hooks)  —  /hook",
    "skill": "列出所有可用 skill (list skills)  —  /skill | /skill remove <name>",
    "learn": "学习当前会话，沉淀为 skill (learn from session)  —  /learn",
    "jify": "分析当前目录下的项目，生成Jify.md (analyze project)  —  /jify",
    "exit": "退出程序 (exit)  —  /exit",
}


class SlashCompleter(Completer):
    """
    专为 / 命令设计的补全器。

    WordCompleter 默认 WORD=False，会把 /model 的 / 当作分隔符，
    只拿到 "model" 去匹配，导致 /m 无法补全 /model。
    这里用 sentence=True 模式，直接对整段文本做前缀匹配。


    A completer designed specifically for `/` commands.

    By default, `WordCompleter` sets `WORD=False`, treating the `/` in `/model` as a delimiter;
    it only uses "model" for matching, meaning `/m` fails to complete `/model`.
    Here, the `sentence=True` mode is used to perform prefix matching against the entire text string.
    """

    def __init__(self, commands: Dict[str, str]) -> None:
        self._words = ["/" + cmd for cmd in commands]
        self._wc = WordCompleter(self._words, sentence=True)

    def get_completions(self, document, complete_event):
        text = document.text
        # /model <name> 子命令补全：输入空格后列出可用模型名，直接 Tab 选择
        if text.startswith("/model"):
            rest = text[len("/model"):]
            if rest.startswith(" "):
                prefix = rest[1:].lstrip()
                for name in _get_model_names():
                    if name.startswith(prefix):
                        yield Completion(name, start_position=-len(prefix))
                return
        # /approve <yes|no> 子命令补全
        if text.startswith("/approve"):
            rest = text[len("/approve"):]
            if rest.startswith(" "):
                prefix = rest[1:].lstrip()
                for name in ("yes", "no"):
                    if name.startswith(prefix):
                        yield Completion(name, start_position=-len(prefix))
                return
        # /tools <full|brief> 子命令补全
        if text.startswith("/tools"):
            rest = text[len("/tools"):]
            if rest.startswith(" "):
                prefix = rest[1:].lstrip()
                for name in ("full", "brief"):
                    if name.startswith(prefix):
                        yield Completion(name, start_position=-len(prefix))
                return
        # /compact <force> 子命令补全
        if text.startswith("/compact"):
            rest = text[len("/compact"):]
            if rest.startswith(" "):
                prefix = rest[1:].lstrip()
                for name in ("force",):
                    if name.startswith(prefix):
                        yield Completion(name, start_position=-len(prefix))
                return
        if text.startswith("/"):
            yield from self._wc.get_completions(document, complete_event)


# 动态提供可用模型名（由 main_loop 在加载配置后注入），供 /model 补全使用
_model_names_provider: Optional[Callable[[], List[str]]] = None


def _set_model_names_provider(fn: Optional[Callable[[], List[str]]]) -> None:
    global _model_names_provider
    _model_names_provider = fn


def _get_model_names() -> List[str]:
    if _model_names_provider is None:
        return []
    try:
        return list(_model_names_provider())
    except Exception:
        return []


# 粘贴遮蔽全局缓冲区
_paste_buffers: list = []  # 按粘贴顺序保存 (占位符, 原始内容)


def _create_cli_keybindings() -> KeyBindings:
    """创建带粘贴遮蔽的 KeyBindings：BracketedPaste → 占位符，Enter → 还原"""
    kb = KeyBindings()

    @kb.add(Keys.Enter)
    def _submit(event):
        global _paste_buffers
        buffer = event.app.current_buffer
        user_input = buffer.text

        # 按顺序还原所有粘贴占位符
        for placeholder, content in _paste_buffers:
            user_input = user_input.replace(placeholder, content, 1)

        _paste_buffers = []
        # 写入历史，否则上键无法回溯之前输入
        buffer.append_to_history()
        event.app.exit(result=user_input)

    @kb.add(Keys.BracketedPaste)
    def _on_paste(event):
        global _paste_buffers
        paste_data = event.data
        if not paste_data:
            return

        buffer = event.app.current_buffer
        if buffer.selection_state:
            buffer.cut_selection()

        if len(paste_data) > 100 or '\n' in paste_data:
            idx = len(_paste_buffers)
            placeholder = f"[Parse text {idx}:{len(paste_data)}]"
            _paste_buffers.append((placeholder, paste_data))
            buffer.insert_text(placeholder)
        else:
            buffer.insert_text(paste_data)

    return kb


_cli_session = PromptSession(
    completer=SlashCompleter(SLASH_COMMANDS),
    key_bindings=_create_cli_keybindings(),
    history=InMemoryHistory(),
    style=PTStyle.from_dict({
        "": "#cdd6f4",
        "completion-menu.completion": "bg:#1e1e2e #cdd6f4",
        "completion-menu.completion.current": "bg:#45475a #cdd6f4",
        # 覆盖 prompt_toolkit 默认的 bottom-toolbar=reverse，否则整个 toolbar
        # 行（含填充空格）都是反色块。注意必须写 noreverse：空字符串不产生
        # 任何属性覆盖，合并 default_ui_style 后 reverse 仍为 True。
        "bottom-toolbar": "noreverse",
        "bg-toolbar": "noreverse #f5d6a8",
        "bg-toolbar.rule": "noreverse #45475a",
    }),
)


# Jify CLI Agent — 封装 AgentLoop

# 基础架构 / 协调工具：不应被自进化视为用户偏好
_INFRA_TOOLS = {
    "team_delegate", "team_delegate_parallel", "team_broadcast",
    "team_add_worker", "team_remove_worker", "team_status", "team_collect",
    "team_message", "team_post", "team_wait",
    "team_delegate_async", "team_delegate_squad_async", "team_wait_any", "subagent_run",
    # 攻击树推进工具暂时注销（见 tools/builtin/__init__.py）
    # "attack_solve", "attack_solve_batch", "attack_status", "attack_stop",
    # "attack_graph",
    "attack_squad", "attack_squad_destroy",
    "update_todos", "mcp_reload", "mcp_list",
    "load_skill", "skill_create",
}

# P2P 可用名称列表（每次启动随机选取，无需文件持久化，crash 安全）

P2P_AGENT_NAMES = [
    "Jify_Alice", "Jify_Bob", "Jify_Charlie", "Jify_David",
    "Jify_Eva", "Jify_Frank", "Jify_Grace", "Jify_Henry",
    "Jify_Jack", "Jify_Kevin", "Jify_Lisa", "Jify_Mike",
    "Jify_Nina", "Jify_Oscar", "Jify_Paul", "Jify_Quinn",
    "Jify_Rose", "Jify_Sam", "Jify_Tina",
]


class JifyCLI:
    """CLI 风格 Jify Agent"""

    def __init__(self, think_stream: bool = False, safe_exec: bool = False,
                 show_think: bool = True, no_approve: bool = False) -> None:
        # 设置白名单模式开关
        from tools.builtin.allowlist import set_safe_exec
        set_safe_exec(safe_exec)

        # 设置免审批模式（--no-approve 启动参数）
        from tools.approval import set_no_approve
        set_no_approve(no_approve)

        # 加载配置
        self.config = AgentConfig.load_from_yaml()

        # 加载内置工具（import jify_tool 的执行副作用触发 tools.builtin 的 @register_tool）
        import jify_tool  # noqa: F401

        # 插件系统-加载插件
        try:
            from plugins.loader import PluginLoader
            self.plugin_loader = PluginLoader(plugins_dir=self.config.plugins_dir)
            self.plugin_loader.load_all(enabled_only=self.config.enabled_plugins)
        except Exception:
            self.plugin_loader = None

        # 加载MCP 配置（快捷路径，仅加载配置不建连）
        self._mcp_loaded = False
        try:
            from tools.mcp.manager import mcp_manager
            n = mcp_manager.load_servers()
            self._mcp_manager = mcp_manager if n > 0 else None
        except Exception:
            self._mcp_manager = None

        # 工具 schema 由 tools property 从 registry 实时构建（含插件工具与
        # 异步加载的 MCP 工具），此处无需预先收集快照。

        # 自进化引擎（后台线程，不阻塞主对话）
        self.evolution = SelfEvolutionEngine(
            summarizer=self._create_summarizer(),
            profile_interval=self.config.SelfEvolutionTurn,
        )

        # 统一 system prompt 构建（与 gateway 共享 SystemPromptBuilder）
        from config.system_prompt import SystemPromptBuilder
        self._prompt_builder = SystemPromptBuilder(evolution_engine=self.evolution)
        self.system_prompt = self._prompt_builder.build()
        # 保留 skills 引用以兼容旧调用
        self.skills = self._prompt_builder.skills


        # AgentLoop
        # 关闭「放弃等待」：CLI 的 run() 在主线程跑，Ctrl+C 能让 KeyboardInterrupt
        # 直接从阻塞读里抛出，socket 当场断开。若改走后台线程，中断只会让主线程
        # 撒手，连接要等自身超时才释放——CLI 没有必要付这个代价。
        self.agent = AgentLoop(agent_config=self.config, abortable_request=False)
        # CLIConsole
        self.cli_console = CLIConsole(think_stream, show_think)

        # Team Mode: 初始化 TeamOrchestrator（仅注册 leader，不启动 Worker）
        # 传入 callable 延迟解析 client，使 Worker 跟随主 Agent 当前切换的模型/provider
        from team import TeamOrchestrator, set_leader, set_output_engine
        from tools.approval import set_approval_engine
        self._team_orch = TeamOrchestrator(lambda: self.agent.model_client, self.config)
        # 每个 CLI 实例一套自己的 worker 池/黑板，key 用 cli_<随机>：
        # 多个 CLI 各自独立进程本就天然隔离，用随机 key 是为了同进程内若出现
        # 第二个 CLI（或同进程内的复刻场景）时不至于互相踩到对方的 worker。
        # 同时写默认槽位：/back 的后台 AgentLoop、P2P 消费线程等没有会话上下文
        # 的路径仍靠 get_leader() 拿 leader，保持改造前的行为不变。
        self._team_key = f"cli_{uuid.uuid4().hex[:8]}"
        self.agent.team_key = self._team_key
        set_leader(self._team_orch.leader, key=self._team_key)
        set_leader(self._team_orch.leader)
        set_output_engine(self.cli_console._output)
        set_approval_engine(self.cli_console._output)

        # Agent 互斥锁：串行化 CLI chat 与 P2P 请求，防止并发使用 AgentLoop/CLIConsole
        self._agent_lock = threading.Lock()

        # P2P FIFO 队列 + 单消费者线程：保证多个智能体同时请求时的公平处理
        self._p2p_queue: queue.Queue = queue.Queue()
        self._p2p_consumer_thread = threading.Thread(
            target=self._p2p_consumer, daemon=True, name="p2p-consumer"
        )
        self._p2p_consumer_thread.start()

        # P2P 初始化：随机选取一个可用名称，socket 冲突时自动尝试下一个
        try:
            available = list(P2P_AGENT_NAMES)
            random.shuffle(available)
            name = ""
            for candidate in available:
                try:
                    init_p2p(candidate) # 开启监听
                    name = candidate
                    break
                except OSError:
                    continue
            if not name:
                raise RuntimeError("无可用jify name（所有 socket 已被占用）")
            self._p2p_name = name
            self.system_prompt = self.system_prompt.replace("你是Jify，", f"你是{name}，")

            # 注册 P2P 请求处理器：将 P2P 请求路由到 CLI 的 AgentLoop + CLIConsole
            _cli_ref = self  # 闭包捕获

            def _p2p_handler(p2p_msg):
                """P2P 请求处理器：入队 + 阻塞等待结果（FIFO 公平调度）。

                多个智能体同时请求时，按到达顺序排队处理，等待当前用户 chat 结束后再执行。
                不打断用户正在进行的对话。
                运行在 AutoAgent 的线程池中。
                """
                reply_event = threading.Event()
                reply_container: Dict[str, str] = {}

                _cli_ref._p2p_queue.put((p2p_msg, reply_event, reply_container))

                if reply_event.wait(timeout=300): # 等待 p2p 执行 5min
                    return reply_container.get('response', '')
                else:
                    return '[超时] P2P 请求处理超时，请稍后重试'

            set_request_handler(_p2p_handler)
        except Exception as e:
            meta(f"  P2P: init failed — {e}")
        self._interrupt = threading.Event()


    def _p2p_consumer(self) -> None:
        """FIFO 消费者线程：从队列依次取出 P2P 请求并处理。

        不打断用户 chat，等待当前对话结束后再获取锁执行。
        保证多个智能体同时请求时的公平调度（先到先处理）。
        """
        while True:
            try:
                p2p_msg, reply_event, reply_container = self._p2p_queue.get(timeout=1)
            except queue.Empty:
                continue

            # 阻塞等待当前用户 chat 结束释放锁，不打断当前的chat，因为用户同时使用p2p和chat的概率极低
            self._agent_lock.acquire()

            self.cli_console.stop_p2p_listener()
            try:
                prompt = build_prompt_from_message(p2p_msg)
                result = self.agent.run( # 底层走同一套 loop engine
                    message_id=str(uuid.uuid4()),
                    user_message=prompt,
                    system_prompt=self.system_prompt,
                    console=self.cli_console,
                    tool_schemas=self.tools,
                )

                # 提交自进化任务
                tools_used: List[str] = []
                if result and result.get('messages'):
                    for msg in result['messages']:
                        if hasattr(msg, 'tool_calls') and msg.tool_calls:
                            for tc in msg.tool_calls:
                                tname = tc.function.name if hasattr(tc.function, 'name') else str(tc)
                                if tname and tname not in tools_used and tname not in _INFRA_TOOLS:
                                    tools_used.append(tname)
                final_resp = result.get('final_response', '') if result else ''
                self.evolution.submit(EvolutionTask(
                    user_msg=prompt,
                    assistant_msg=final_resp,
                    tools_used=tools_used,
                    outcome=final_resp[:5000],
                ))

                reply_container['response'] = result.get('final_response', '') if result else ''

            except Exception as e:
                reply_container['response'] = f'[处理异常] {e}'
            finally:
                # 与 chat() 同理：p2p 轮次结束时也要清空事件队列，
                # 否则积压的 todo_update 会泄漏到下一轮用户对话的首帧
                self.cli_console.drain_events()
                self.cli_console.finalize()
                self.cli_console.start_p2p_listener()
                self._agent_lock.release()
                reply_event.set() # 执行完毕set信号

    def _create_summarizer(self):
        """为自进化引擎创建一个独立的 model client

        优先级：
          1. SelfEvolutionModel 非空且命中 models 列表 → 用该条目建独立 client
          2. 未命中或为空 → 回退到当前激活模型
        """
        se_model_name = self.config.SelfEvolutionModel
        if se_model_name:
            mc = self.config.get_model_config(se_model_name)
            if mc is not None:
                client = get_model_client(
                    provider=mc.provider or self.config.provider,
                    api_key=mc.api_key or self.config.api_key,
                    base_url=mc.base_url or self.config.base_url,
                )
                model = mc.model

                def summarize(prompt: str) -> str:
                    response = client.chat(
                        messages=[{"role": "user", "content": prompt}],
                        tool_schemas=[],
                        model=model,
                        temperature=0.3,
                        max_tokens=1024,
                        # 一次性摘要：prompt 每次唯一、永不命中缓存，
                        # 打 cache_control 只会多付写入费
                        disable_prompt_cache=True,
                    )
                    return response.content

                return summarize

        # 回退到当前激活模型
        client = get_model_client(
            provider=self.config.provider,
            api_key=self.config.api_key,
            base_url=self.config.base_url,
        )
        model = self.config.model

        def summarize(prompt: str) -> str:
            response = client.chat(
                messages=[{"role": "user", "content": prompt}],
                tool_schemas=[],
                model=model,
                temperature=0.3,
                max_tokens=1024,
                # 一次性摘要：prompt 每次唯一、永不命中缓存，
                # 打 cache_control 只会多付写入费
                disable_prompt_cache=True,
            )
            return response.content

        return summarize

    def refresh_config(self) -> List[str]:
        """重新加载 config.yaml，并原地更新运行中的配置（无需重启进程）。

        原地改写 self.config 的字段：AgentLoop / TeamOrchestrator / 摘要器
        持有的是同一个对象引用，改字段即整体生效。
        当前已激活的模型若在新配置中仍存在则继续保留，否则回退到首个模型。

        Returns:
            供终端展示的结果行
        """
        import dataclasses
        path = os.path.expanduser("~/.jify/config.yaml")
        if not os.path.exists(path):
            return [f"  ✗ 配置文件不存在: {path}"]
        try:
            new_cfg = AgentConfig.load_from_yaml(path)
        except Exception as e:
            return [f"  ✗ 加载失败: {str(e).splitlines()[0]}"]

        prev_active = self.config.active_model_name
        for f in dataclasses.fields(AgentConfig):
            setattr(self.config, f.name, getattr(new_cfg, f.name))

        lines: List[str] = []
        if prev_active and self.config.activate_model(prev_active):
            lines.append(f"  当前模型: {prev_active}")
        else:
            if prev_active:
                lines.append(f"  ⚠ 原模型 {prev_active} 已不在配置中，回退到 {self.config.model}")
            else:
                lines.append(f"  当前模型: {self.config.model}")
        lines.append(f"    provider: {self.config.provider}")
        lines.append(f"    base_url: {self.config.base_url}")
        lines.append(f"  可用模型: {', '.join(self.config.model_names) or '(无)'}")

        # 自进化摘要器是用旧模型客户端闭包创建的，配置变更后需重建
        try:
            self.evolution.summarizer = self._create_summarizer()
        except Exception:
            pass
        return lines

    def chat(self, user_input: str) -> None:
        """处理一轮对话（think 状态栏由 CLIConsole.consume_stream 内部渲染）"""
        # 尝试获取锁，对话任务完成之后释放掉，主chat和p2p
        acquired = self._agent_lock.acquire(timeout=30)
        if not acquired:
            meta("  [智能体正忙，请稍候]")
            return

        try:
            self._interrupt.clear()
            self.cli_console.last_reasoning_content = ""
            self.cli_console._stream_count = 0
            self.cli_console._pending_sent_tokens = 0
            # 上一轮被中断的 subagent 可能残留统计记录（无消费者 pop），轮次边界统一清掉
            from subagent import reset_subagent_stats
            reset_subagent_stats()

            # 开始执行的时候暂停监听
            self.cli_console.stop_p2p_listener()

            result = None
            try:
                result = self.agent.run(
                    message_id="cli",
                    user_message=user_input,
                    system_prompt=self.system_prompt,
                    console=self.cli_console,
                    tool_schemas=self.tools,
                )

                # 过滤基础架构工具，避免自进化误将"团队模式"等视为用户偏好
                tools_used = []
                if result and result.get('messages'):
                    for msg in result['messages']:
                        if hasattr(msg, 'tool_calls') and msg.tool_calls:
                            for tc in msg.tool_calls:
                                if isinstance(tc, dict):
                                    name = tc.get("function", {}).get("name", str(tc))
                                elif hasattr(tc, 'function') and hasattr(tc.function, 'name'):
                                    name = tc.function.name
                                else:
                                    name = str(tc)
                                if name and name not in tools_used and name not in _INFRA_TOOLS:
                                    tools_used.append(name)

                final_resp = result.get('final_response', '') if result else ''
                # 后台唤醒轮不是用户交互，不参与自进化（避免把系统事件当用户偏好）
                if user_input != _BG_WAKE_PROMPT:
                    self.evolution.submit(EvolutionTask(
                        user_msg=user_input,
                        assistant_msg=final_resp,
                        tools_used=tools_used,
                        outcome=final_resp[:5000],
                    ))

            finally:
                # 事件队列必须在 finalize 前清空：Ctrl+C 让 agent.run() 抛异常时
                # 下方 drain 走不到，积压的 todo_update 会留到下一轮首帧被取出，
                # 表现为「上一轮的 todos 又冒出来」。
                self.cli_console.drain_events()
                self.cli_console.finalize()

            self.cli_console.start_p2p_listener()

            console.print()

            if result:
                # 不给 Text 设基础 style，避免子段继承斜体
                is_en = _system_lang() == "en"
                iters, elapsed, tokens = (result.get('iterations', 0), result.get('elapsed', 0),
                                          result.get('total_tokens', 0) // 2)
                line = Text()
                if is_en:
                    line.append(f"✓ Done — {iters} iteration{'s' if iters != 1 else ''}, "
                                f"{elapsed:.1f}s elapsed, {tokens:,} tokens used",
                                style=f"italic {JifyTheme.SUBTLE}")
                else:
                    line.append(f"✓ 完成 — {iters} 轮迭代, 总耗时 {elapsed:.1f}s, 总消耗 token {tokens}",
                                style=f"italic {JifyTheme.SUBTLE}")
                hour = datetime.now().hour
                if hour >= 23 or hour < 5:
                    line.append("  It's late, get some rest" if is_en else "  夜深了，注意休息",
                                style=JifyTheme.YELLOW)
                console.print(line)
        finally:
            self._agent_lock.release()

    def interrupt(self) -> None:
        self._interrupt.set()
        self.agent.interrupt()

    @staticmethod
    def cleanup_p2p() -> None:
        try:
            stop_p2p()
        except Exception:
            pass

    @property
    def tools(self) -> list:
        """从 registry 实时构建工具 schema 列表。

        不缓存快照：mcp_reload 会注销并重新注册 MCP 工具，沿用启动时的
        快照会让新工具在 registry 里可 dispatch、mcp_list 也列得出，但模型
        拿到的 schema 里没有它，从而永远不会主动调用。
        """
        from tools.registry import build_tool_schemas

        return build_tool_schemas()

    def start_mcp_async(self) -> None:
        """后台线程连接 MCP server，不阻塞主线程。

        MCP 工具注册进 registry 后即对模型可见：tools 是 property，
        每次构造请求时都从 registry 实时读取，无需在此刷新快照。
        """
        if self._mcp_loaded or self._mcp_manager is None:
            return
        self._mcp_loaded = True

        # 连接与工具发现的具体实现在 MCPManager.load_async()，gateway 启动路径
        # 复用同一份实现，避免两处各写一套后台线程逻辑。
        self._mcp_manager.load_async()

    @staticmethod
    def _get_skills() -> list:
        """遍历 skills 目录，解析 skill 的 name 和 description。

        委托到 config.system_prompt._discover_skills()，消除重复实现。
        Returns:
            List[Dict[str, str]]: [{"skill_name": "description"}, ...]
        """
        from config.system_prompt import _discover_skills
        return _discover_skills()



# 辅助函数
def divider() -> None:
    console.print(Rule(style="dim #585b70", characters="─"))


def meta(text: str) -> None:
    console.print(Text(text, style=f"italic {JifyTheme.SUBTLE}"))


def _system_lang() -> str:
    """系统语言代码（如 'zh'/'en'），按 POSIX 优先级 LC_ALL > LC_MESSAGES > LANG > getlocale；无法判定返回 ''"""
    for c in (os.environ.get("LC_ALL"), os.environ.get("LC_MESSAGES"),
              os.environ.get("LANG"), locale.getlocale()[0]):
        if not c:
            continue
        code = c.split(".")[0].split("@")[0]           # zh_CN.UTF-8 -> zh_CN；C.UTF-8 -> C
        if code not in ("C", "POSIX"):
            return code.split("_")[0].lower()
    return ""


# /learn：学习当前会话，沉淀为 skill
_LEARN_PROMPT = """请对下面的会话历史进行学习评估，把可复用的经验沉淀为 skill。

## 会话历史
{history}

## 学习任务

### 1. 沉淀可复用范式为新 skill
分析会话中出现的、具备复用价值的操作范式（workflow：批量重构、部署流程、数据处理流水线、项目初始化等）或方法论（methodology：仅限漏洞挖掘/安全审计类的可迁移思路）。
对每个值得沉淀的范式：
- 先用 load_skill 检查是否已存在类似 skill，避免重复
- 调用 skill_create(action="create", name=<英文slug>, content=<完整 SKILL.md>) 创建新 skill
- content 必须包含 YAML frontmatter（name + description），正文包含「触发场景」「执行步骤」「使用工具」等章节
- 只沉淀可复用的范式；一次性临时操作、纯问答、单次 bug 修复不要沉淀

### 2. 沉淀漏洞挖掘经验到 security-audit
如果会话涉及漏洞挖掘/安全审计，且挖掘结论已被确认（confirmed）且合理：
- 先用 load_skill("security-audit") 读取其 SKILL.md 内容与所在目录路径
- 用 patch_file 在该 SKILL.md 的合适位置追加「挖掘思路与经验」章节，内容为本次确认有效的挖掘思路、判定方法、经验教训
- 未确认（not confirmed）、误报、一次性技巧一律不要写入

## 注意
- 所有落盘动作（skill_create / patch_file / write_file）都会触发审批，请直接调用并等待用户审批
- 本次任务只做「总结 + 落盘」，禁止重新执行任何本地部署、vuln_verify 测试或其他工具调用，不得发起新的安全测试
- 如果会话中没有可沉淀的内容，请明确回复用户「本次会话没有可沉淀的内容」，并简要说明原因，不要强行创建"""


def _extract_session_history(agent) -> str:
    """从 agent 会话历史中提取完整对话文本（供 /learn 学习）。

    数据源为 agent._session_messages（跨轮累积的 user/assistant/tool 消息），
    过滤 system，保留工具调用记录与工具结果，逐条截断避免超长。
    """
    with agent._session_messages_lock:
        messages = list(agent._session_messages)

    lines = []
    for m in messages:
        content = m.content or ""
        tc = getattr(m, "tool_calls", None)
        if m.role == "assistant" and tc:
            tc_text = agent._format_tool_calls_text(tc)
            content = f"{content}\n{tc_text}" if content else tc_text
        if not content.strip():
            continue
        if len(content) > 3000:
            content = content[:3000] + "\n...[内容过长已截断]"
        lines.append(f"[{m.role}] {content}")
    return "\n\n".join(lines)


# Skill 低使用率检测
_LOW_USAGE_DAYS = 5
_LOW_USAGE_THRESHOLD = 7
_USAGE_FILE = Path(os.path.expanduser("~/.jify/skills/usage.json"))


def _check_low_usage_skills() -> List[str]:
    """检查使用量过低的 skill。

    判定条件：
      - skill 首次加载距今超过 _LOW_USAGE_DAYS 天
      - 且加载次数 < _LOW_USAGE_THRESHOLD

    对于从未被加载过的 skill（usage.json 中无记录），以目录创建时间作为"首次可用"时间。
    仅统计可加载的 skill（走 discover_skills，与启动扫描 / load_skill 同一集合）。

    Returns:
        低使用率的 skill 名称列表
    """
    from tools.skill_paths import discover_skills

    now = datetime.now()
    low_skills: List[str] = []

    # 读取使用量数据
    usage_data: Dict = {}
    if _USAGE_FILE.exists():
        try:
            usage_data = json.loads(_USAGE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, IOError):
            pass

    for entry in discover_skills():
        skill_name = entry.name

        if skill_name in usage_data:
            rec = usage_data[skill_name]
            first_str = rec.get("first_loaded")
            load_count = rec.get("load_count", 0)
            # first_loaded 为 null（同步后从未 load 过），以目录 mtime 作为可用起始
            if not first_str:
                first_str = datetime.fromtimestamp(entry.dir.stat().st_mtime).isoformat()
        else:
            # 兜底：usage.json 中不存在（理论上 sync 后不会走到这里）
            first_str = datetime.fromtimestamp(entry.dir.stat().st_mtime).isoformat()
            load_count = 0

        try:
            first_dt = datetime.fromisoformat(first_str)
        except (ValueError, TypeError):
            continue

        days_since = (now - first_dt).days
        if days_since >= _LOW_USAGE_DAYS and load_count < _LOW_USAGE_THRESHOLD:
            low_skills.append(skill_name)

    return low_skills


def _sync_usage_file() -> None:
    """确保 usage.json 包含所有已安装 skill，未使用的 skill 以 load_count=0 占位。

    在 Jify 启动时调用，保证 usage.json 是 skill 目录的完整镜像。
    """
    from config.system_prompt import _discover_skills

    # 发现所有已安装 skill 的名称
    discovered = _discover_skills()
    discovered_names: set = set()
    for d in discovered:
        discovered_names.update(d.keys())

    # 读取现有 usage.json
    usage: Dict = {}
    if _USAGE_FILE.exists():
        try:
            usage = json.loads(_USAGE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, IOError):
            pass

    changed = False

    # 新 skill：添加占位条目
    for name in sorted(discovered_names):
        if name not in usage:
            usage[name] = {
                "first_loaded": None,
                "last_loaded": None,
                "load_count": 0,
            }
            changed = True

    # 已删除的 skill：清理
    removed = [name for name in usage if name not in discovered_names]
    for name in removed:
        del usage[name]
        changed = True

    if changed:
        _USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _USAGE_FILE.write_text(
            json.dumps(usage, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def _remove_skill(target_name: str) -> List[str]:
    """删除一个已安装 skill，返回给用户看的消息行。

    在所有 skill 根目录中查找同名（目录名或规范名）skill：
    命中 0 个 -> 提示未找到；命中多个 -> 拒绝并要求手动处理，避免误删；
    命中 1 个 -> 校验其直接位于已知根目录后 rmtree，并清理 usage.json。
    """
    from tools.skill_paths import canonical_skill_name, skill_roots

    roots = skill_roots()
    matches: List[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for d in root.iterdir():
            if not d.is_dir() or not (d / "SKILL.md").is_file():
                continue
            if d.name == target_name or canonical_skill_name(d) == target_name:
                matches.append(d)

    if not matches:
        return [f"  ⚠ 未找到 skill: {target_name}"]

    if len(matches) > 1:
        lines = [f"  ✗ {target_name} 在多处重名，请手动删除其一："]
        lines.extend(f"    • {d}" for d in matches)
        return lines

    skill_dir = matches[0]
    # rmtree 前确认目标直接位于已知 skill 根目录下
    if skill_dir.parent not in roots:
        return [f"  ✗ 拒绝删除 skill 根目录之外的路径: {skill_dir}"]

    try:
        shutil.rmtree(skill_dir)
    except OSError as e:
        return [f"  ⚠ 删除失败: {e}"]

    _sync_usage_file()

    lines = [f"  ✓ 已删除 skill: {target_name}  ({skill_dir})"]
    # 自进化沉淀的 skill 还需摘掉 approved 标记，否则 /skill 列表仍会显示它
    if _forget_approved_skill(target_name):
        lines.append(f"  ✓ 已从自进化 approved 名单移除: {target_name}")
    return lines


def _forget_approved_skill(name: str) -> bool:
    """从自进化 skill 的 approved 名单中移除 name，成功移除返回 True。"""
    path = Path(os.path.expanduser("~")) / ".jify" / "self_evolution" / "skills" / "cli_user.json"
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        approved = set(data.get("approved", []))
        if name not in approved:
            return False
        approved.discard(name)
        data["approved"] = sorted(approved)
        path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return True
    except (json.JSONDecodeError, OSError):
        return False


def _show_low_usage_warning() -> None:
    """在启动时展示低使用率 skill 提醒"""
    low = _check_low_usage_skills()
    if not low:
        return

    console.print()
    console.print(
        Text(" Low-usage skill warning:", style=f"bold #f0a040"),
    )
    console.print(
        Text(f"   (less than {_LOW_USAGE_THRESHOLD} uses in {_LOW_USAGE_DAYS} days)", style=JifyTheme.SUBTLE),
    )
    for name in sorted(low):
        console.print(
            Text(f"   - {name}", style=JifyTheme.ACCENT),
        )
    console.print(
        Text("   Run /skill to review; /skill remove <name> deletes the ones you no longer need.", style=JifyTheme.SUBTLE),
    )
    console.print()


def _hard_exit() -> None:
    """
    退出统一收口：显式清理全部完成后，绕过 atexit 的线程 join 直接终止进程。

    Python 线程无法强杀。中断遗留的工具线程/流读取线程在正常退出路径会被
    threading._shutdown join 卡死（表现为退出时挂起，需二次 Ctrl+C）。
    调用前提：会话保存、P2P 关闭、evolution 关闭、MCP 子进程关闭等关键清理
    已在 finally 里显式执行完毕，此处只补 stdio flush。
    """
    try:
        from tools.mcp.manager import mcp_manager
        mcp_manager.shutdown()
    except Exception:
        pass
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(0)


def _fmt_elapsed(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    return f"{sec // 60}m{sec % 60:02d}s"


def _bg_toolbar():
    """输入态 bottom_toolbar：上方一条隔离横线，下方显示后台任务状态。

    两类后台任务共用这块区域：exec 转后台的命令、/back 转入后台的对话。
    无后台任务且无待取事件时返回 None（整块不渲染，输入体验与原先一致）。
    两行内容都必须按终端宽度裁剪：横线多一列就会折行，状态行超宽同样折行，
    都会撑高输入区。
    """
    try:
        from tools.builtin.exec_tool import background_snapshot, _bg_events, _live_lock
        tasks = background_snapshot()
        with _live_lock:
            # 只数前台（owner 为空）的命令：后台对话名下的命令若比对话本身
            # 跑得久，它的完成事件不会有人回注，提示会永远挂着清不掉。
            n_done = len([e for e in _bg_events if not e.get("owner")])
    except Exception:
        return None
    chats, n_chat_done = [], 0
    try:
        from background_chat import chat_snapshot, pending_print_count
        chats = chat_snapshot()
        n_chat_done = pending_print_count()
    except Exception:
        pass
    if not tasks and not n_done and not chats and not n_chat_done:
        return None
    parts = []
    if tasks:
        t = tasks[0]
        cmd = " ".join(t["command"].split())
        parts.append(f"⧗ bash: {cmd} · {_fmt_elapsed(t['elapsed'])}")
        if len(tasks) > 1:
            parts.append(f"(共{len(tasks)}个)")
    if chats:
        c = chats[0]
        task = " ".join(c["prompt"].split())
        parts.append(f"⧗ back: {task} · {_fmt_elapsed(c['elapsed'])}")
        if len(chats) > 1:
            parts.append(f"(共{len(chats)}个)")
    if n_chat_done:
        parts.append(f"✓ {n_chat_done} 个后台对话已完成")
    if n_done:
        parts.append(f"✓ {n_done} 个后台命令已完成，发送任意消息后查看结果")
    width = max(shutil.get_terminal_size().columns - 1, 10)
    text = _fit("  " + "  ".join(parts), width)
    return [
        ("class:bg-toolbar.rule", "─" * width + "\n"),
        ("class:bg-toolbar", text),
    ]


# 空闲唤醒哨兵：read_input 检测到后台完成事件且输入框为空时返回此对象，
# main_loop 据此发起事件驱动轮（不渲染用户气泡，只渲染模型回复）。
_BG_WAKE = object()

# 审批唤醒哨兵：prompt 存活期间出现待审批请求，需要主线程退出 prompt、
# 独占终端渲染面板再回到输入框。与 _BG_WAKE 分开是因为处理方式不同 ——
# 审批只渲染一次面板，不发起模型轮次。
_APPROVAL_WAKE = object()

# 唤醒宽限期：本次 prompt 期间 buffer 有过文字即视为「用户在组织输入」，
# 删空后 _WAKE_GRACE 秒内仍不抢占；超过宽限期（人走开了）恢复可唤醒。
_prompt_had_text = False
_last_text_seen = 0.0
_wake_after = 0.0
_WAKE_GRACE = 3.0
# 首帧保护：prompt 刚启动的一小段内不唤醒。终端 typeahead 会把用户抢跑
# 敲的字延迟喂进 buffer，立刻退出会吞掉这些输入。
_WAKE_START_DELAY = 0.8
_prompt_started = 0.0

# 唤醒轮的驱动输入：真实的事件内容由 _inject_background_events 在迭代开头
# 以 system-reminder 注入，这条只是让 run() 正常起轮的占位说明（model-only，
# CLI 不渲染它）。
_BG_WAKE_PROMPT = (
    "<system-reminder>后台任务完成事件已到达，事件详情见后续注入的通知。"
    "请查看完成结果并继续推进此前转入后台的任务；若无后续工作，简要汇报结果即可。"
    "这不是用户的新指令。</system-reminder>"
)


def _has_bg_events() -> bool:
    """是否有待消费的后台完成物（前台的 exec 事件 / 待打印的后台对话）。

    只看 owner 为空的 exec 事件：后台对话名下的命令完成事件由那一轮自己
    回注，前台既不展示也不处理；若把它算进来，唤醒后无事可做会立刻再唤醒，
    形成空转。
    """
    try:
        from tools.builtin.exec_tool import _bg_events, _live_lock
        with _live_lock:
            if any(not e.get("owner") for e in _bg_events):
                return True
    except Exception:
        pass
    try:
        from background_chat import has_pending_prints
        return has_pending_prints()
    except Exception:
        return False


def _bg_wake_watcher(app) -> None:
    """prompt 存活期间的轻量 watcher：有完成事件且输入框为空时退出 prompt。

    半截输入不抢占：buffer 非空（用户在打字）时只让 toolbar 提示，
    等用户提交后事件自然搭车注入。refresh_interval=0.5 驱动重绘，
    这里借用同一节奏由 toolbar 回调触发检查，无需独立线程。
    """
    try:
        global _last_text_seen, _wake_after
        # 首帧保护期：typeahead 里可能有用户抢跑敲的字，先让它们进 buffer
        if time.monotonic() - _prompt_started < _WAKE_START_DELAY:
            return
        if app.current_buffer.text:
            _last_text_seen = time.monotonic()
            # 用户在打字：事件到达也不抢占，把唤醒推迟到停笔后宽限期结束
            _wake_after = _last_text_seen + _WAKE_GRACE
            return
        # 打过字且仍在宽限期内（含打字期间事件已到达的情形）：等用户提交
        if _prompt_had_text and time.monotonic() < _wake_after:
            return
        # 审批优先于后台事件：它会阻塞工具线程，尽快让主线程接管终端处理
        from tools.approval import has_pending_approval
        if has_pending_approval():
            app.exit(result=_APPROVAL_WAKE)
            return
        if _has_bg_events():
            app.exit(result=_BG_WAKE)
    except Exception:
        pass


def _bg_toolbar_with_wake():
    """toolbar 渲染回调兼职唤醒检查：每 0.2s 重绘时顺带看一眼。

    prompt_toolkit 的 bottom_toolbar 回调在 app 线程内执行，
    在这里调 app.exit 是安全的（与 keybinding 同线程）。
    """
    from prompt_toolkit.application.current import get_app
    try:
        _bg_wake_watcher(get_app())
    except Exception:
        pass
    return _bg_toolbar()


# 主 REPL
def read_input(prompt: str = "> "):
    global _paste_buffers, _prompt_had_text
    # 进 prompt 前已有积压事件（上一轮 chat 期间完成）：先让 toolbar 亮出来，
    # 由 0.2s 重绘节奏触发唤醒检查——用户至少能看到一眼「任务完成」提示，
    # 而不是提示符闪都不闪就被拿走。打字场景 watcher 自会放行。
    _prompt_had_text = False
    global _wake_after, _prompt_started
    _wake_after = 0.0
    _prompt_started = time.monotonic()
    buf = _cli_session.default_buffer

    def _on_text_changed(_buf):
        global _prompt_had_text
        if _buf.text:
            _prompt_had_text = True

    buf.on_text_changed += _on_text_changed
    # 无后台任务时才不挂 toolbar：prompt_toolkit 的 bottom_toolbar 区域在
    # 传了 callable 后会恒定占据至少 1 行（filter 只判断入参是否为 None，
    # 不看回调返回值），空内容会留下一行空白。exec 只在 chat 轮内运行，
    # 进入 prompt 时状态不会中途「从无到有」，所以只需在进入前判断一次：
    # 有任务（运行中或待取事件）才挂 toolbar + 定时重绘，否则完全走原始布局。
    need_toolbar = _bg_toolbar() is not None
    # 有待审批时也必须挂 toolbar：审批要靠 refresh_interval 驱动的
    # _bg_wake_watcher 才能唤醒主线程退出 prompt 去渲染
    if not need_toolbar:
        try:
            from tools.approval import has_pending_approval
            need_toolbar = has_pending_approval()
        except Exception:
            need_toolbar = False
    try:
        if need_toolbar:
            return _cli_session.prompt(prompt, wrap_lines=True,
                                       bottom_toolbar=_bg_toolbar_with_wake,
                                       refresh_interval=0.2)
        return _cli_session.prompt(prompt, wrap_lines=True)
    except (EOFError, KeyboardInterrupt):
        _paste_buffers = []
        return ""
    finally:
        buf.on_text_changed -= _on_text_changed


def _start_back_chat(agent_cli: JifyCLI, prompt: str) -> None:
    """把一条提问转入后台执行（/back）。

    历史快照在这里同步取：只是传列表引用，deepcopy 在 start_background_chat
    里做，保证后台线程拿到的是「此刻」的上下文。
    """
    from background_chat import start_background_chat, chat_snapshot
    try:
        tid = start_background_chat(
            prompt=prompt,
            history=agent_cli.agent.messages,
            config=agent_cli.config,
            system_prompt=agent_cli.system_prompt,
            tool_schemas=agent_cli.tools,
        )
    except Exception as e:
        meta(f"  ⚠ 启动后台对话失败: {e}")
        return
    meta(f"  ⧗ 已转入后台 [{tid}] · {prompt}")
    n = len(chat_snapshot())
    meta(f"    后台对话 {n} 个在跑；完成后结果会自动带到对话里，现在可以继续提问")


def _flush_bg_chat_prints(agent_cli: "JifyCLI") -> bool:
    """打印已完成的后台对话结果（读走即弃）。返回是否打印了内容。"""
    from background_chat import take_pending_prints
    items = take_pending_prints()
    if not items:
        return False
    engine = agent_cli.cli_console._output
    for ev in items:
        meta(f"Jify · {datetime.now().strftime('%H:%M')} · 后台对话 [{ev['id']}]")
        console.print(Text(f"> {ev['prompt']}", style=JifyTheme.SUBTLE))
        if ev.get("error") and not ev.get("answer"):
            console.print(Text(f"⚠ {ev['error']}", style=JifyTheme.RED))
        # 走 OutputEngine 的最终回答管线：分隔线/表格/ANSI 与正常回复一致
        engine.print_answer(ev.get("answer") or "")
        if ev.get("error") and ev.get("answer"):
            console.print(Text(f"⚠ {ev['error']}", style=JifyTheme.RED))
        meta(f"✓ {ev.get('iterations', 0)} 轮迭代 · "
             f"{ev.get('elapsed', 0.0):.1f}s · ≈{ev.get('tokens', 0)} tokens")
        # 与正常轮一致：一轮回答结束后打一条全宽分隔线收尾。
        # 每个事件各打一条，多条同时完成时不会糊成一段。
        divider()
    return True


def _cli_approval_renderer(req: dict) -> str:
    """主线程渲染一个审批请求并读取用户选择。

    由 tools.approval.service_pending_approval 调用，调用时已保证：
    当前是主线程，且它此刻独占终端（rich Live 已停或本就未启动、
    prompt_toolkit 已退出）。工具线程永远不经过这里。

    Returns:
        "approve" / "reject" / "break"
    """
    from tools.approval import (
        _render_approval_panel, _read_approval_choice,
        ApprovalBreak, _engine, pending_approval_count,
    )

    engine = _engine
    # 只在 Live 原本活跃时才恢复它：prompt 期间 Live 必然已停，
    # 贸然 restart_live 会凭空在 prompt 之上开一个 Live，又把终端搞乱。
    was_live = bool(getattr(engine, "_live_active", False)) if engine is not None else False
    if was_live:
        engine.stop_live()
    try:
        # 排除掉当前这一个，只报后面还在排队的人数（与原 consumer 的 qsize 语义一致）
        _render_approval_panel(req, queue_len=pending_approval_count())
        # 略短于工具线程的 f.result(timeout)：让渲染侧先超时返回，
        # 避免工具线程已经放弃、主线程还卡在读键盘上。
        total = float(req.get("timeout") or 120.0)
        try:
            approved = _read_approval_choice(req.get("tool_name", ""),
                                             timeout=max(1.0, total - 0.5))
        except ApprovalBreak:
            return "break"
        return "approve" if approved else "reject"
    finally:
        if was_live:
            engine.restart_live()


def _install_cli_approval_renderer() -> None:
    """把主线程渲染器注册进审批模块（CLI 启动时调用一次）。"""
    from tools.approval import set_cli_renderer
    set_cli_renderer(_cli_approval_renderer)


def _chat_with_interrupt(agent_cli: JifyCLI, user_input: str) -> None:
    """执行一轮对话，统一处理 Ctrl+C。

    KeyboardInterrupt 是 BaseException 的子类，只有显式 except 才能接住；
    任何直接调用 chat() 的入口若只写 except Exception，中断会穿透到
    main_loop 最外层，变成「保存会话并退出程序」而不是回到输入框。

    chat() 的 finally 已经 drain+finalize，但中断也可能落在 finalize
    内部（连续 Ctrl+C、rich Live 停摆中抛异常），此时 status 会残留。
    中断路径在这里再兜底 finalize 一次（幂等）。
    """
    try:
        agent_cli.chat(user_input)
    except KeyboardInterrupt:
        agent_cli.interrupt()
        try:
            agent_cli.cli_console.finalize()
        except Exception:
            pass
        console.print()
        meta("  [已中断]")


def _disp_width(s: str) -> int:
    """计算字符串的终端显示宽度（东亚宽字符按 2 列，其余按 1 列）。"""
    w = 0
    for ch in s:
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def _fit(content: str, width: int) -> str:
    """按显示宽度将 content 截断到 width，超出部分以 "..." 收尾，保证不顶破边框。"""
    if _disp_width(content) <= width:
        return content
    suffix = "..."
    target = width - _disp_width(suffix)
    out = []
    w = 0
    for ch in content:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw > target:
            break
        out.append(ch)
        w += cw
    return "".join(out) + suffix


def _short_time(ts: str) -> str:
    """ISO 时间戳压成 'YYYY-MM-DD HH:MM'，格式不符则原样返回。"""
    if isinstance(ts, str) and "T" in ts and len(ts) >= 16:
        return f"{ts[:10]} {ts[11:16]}"
    return ts


def _show_trust_prompt(cwd: str) -> bool:
    """启动 banner 前的风险提示：上下键选择，回车确认。

    Jify 内部包含 exec 等敏感工具，AI 可能存在幻觉，启动前需用户明确授权。

    Returns:
        True  — 用户选择 "Yes, proceed"（继续启动 Jify）
        False — 用户选择 "No, exit" 或按 Esc/Ctrl+C（退出）
    """
    options = ["是，继续 (Yes, proceed)", "否，退出 (No, exit)"]
    selected = 0
    term_cols, term_lines = shutil.get_terminal_size()
    # 边框内部宽度：跟随终端宽度动态调整，最少 40 保证可读，最多 78 避免过宽，
    # 预留 4 列给边框与边距，避免窄终端触发 "Window too small"。
    W = max(40, min(78, term_cols - 4))

    body_lines = [
        "  你信任这个文件夹里的文件吗？",
        f"  {cwd}",
        "  Jify 可能读取并执行其中的文件、运行 shell 命令；",
        "  运行不受信任的代码存在风险。",
        "",
        "  Do you trust the files in this folder?",
        f"  {cwd}",
        "  Jify may read files and run shell commands here.",
        "  Executing untrusted code is unsafe.",
        "",
    ]
    hint = "  Enter to confirm · Esc to exit"

    kb = KeyBindings()

    @kb.add(Keys.Up)
    @kb.add("k")
    def _up(event):
        nonlocal selected
        selected = (selected - 1) % len(options)

    @kb.add(Keys.Down)
    @kb.add("j")
    def _down(event):
        nonlocal selected
        selected = (selected + 1) % len(options)

    @kb.add(Keys.Enter)
    def _confirm(event):
        event.app.exit(result=selected)

    @kb.add(Keys.Escape)
    @kb.add("q")
    def _cancel(event):
        event.app.exit(result=1)

    def _row(content: str) -> str:
        content = _fit(content, W)
        pad = W - _disp_width(content)
        return "│" + content + " " * max(pad, 0) + "│"

    def _render():
        top = "╭" + "─" * W + "╮"
        bottom = "╰" + "─" * W + "╯"
        fragments = [("class:border", top + "\n")]
        for line in body_lines:
            fragments.append(("", _row(line) + "\n"))
        for i, opt in enumerate(options):
            marker = "❯ " if i == selected else "  "
            style = "class:selected" if i == selected else ""
            fragments.append((style, _row(f"   {marker}{i + 1}. {opt}") + "\n"))
        fragments.append(("", _row("") + "\n"))
        fragments.append(("class:hint", _row(hint) + "\n"))
        fragments.append(("class:border", bottom + "\n"))
        return fragments

    n_lines = 1 + len(body_lines) + len(options) + 3  # top + body + options + (blank/hint/bottom)
    content_window = Window(content=FormattedTextControl(_render), height=n_lines)
    scrollable = ScrollablePane(content_window, show_scrollbar=False)
    layout = Layout(HSplit([
        Window(height=1),
        scrollable,
        Window(height=1),
    ]))

    @kb.add(Keys.PageDown)
    @kb.add("c-d")
    def _scroll_down(event):
        scrollable.vertical_scroll = min(scrollable.vertical_scroll + 3, n_lines)
        event.app.invalidate()

    @kb.add(Keys.PageUp)
    @kb.add("c-u")
    def _scroll_up(event):
        scrollable.vertical_scroll = max(scrollable.vertical_scroll - 3, 0)
        event.app.invalidate()

    app = Application(
        layout=layout,
        key_bindings=kb,
        style=PTStyle.from_dict({
            "selected": "reverse",
            "border": JifyTheme.ACCENT,
            "hint": JifyTheme.SUBTLE,
        }),
        full_screen=True,
        mouse_support=True,
    )

    try:
        result = app.run()
    except KeyboardInterrupt:
        return False
    return result == 0


def main_loop(think_stream: bool = False, safe_exec: bool = False,
              show_think: bool = True, no_approve: bool = False) -> None:
    console.clear()

    # 启动风险提示：banner 输出前要求用户确认授权
    if not _show_trust_prompt(os.getcwd()):
        console.print(Text("  已取消启动，Jify 未运行。", style=JifyTheme.SUBTLE))
        return


    # 初始化 Agent
    agent_cli = JifyCLI(think_stream, safe_exec, show_think, no_approve)
    agent_cli.start_mcp_async()

    # 注入可用模型名，供 /model 命令 Tab 补全
    _set_model_names_provider(lambda: agent_cli.config.model_names)

    # 同步 skill 使用记录（启动时确保 usage.json 覆盖所有已安装 skill）
    _sync_usage_file()

    # Banner
    name = getattr(agent_cli, '_p2p_name', 'Jify')
    cwd = os.getcwd()
    config = agent_cli.config
    W = 49  # content width inside box borders

    # 版本更新检测（同步）
    latest_version = check_update()

    # 读取 skill 使用统计 (逐条列出)
    skill_usage_lines: List[str] = []
    if _USAGE_FILE.exists():
        try:
            usage_data = json.loads(_USAGE_FILE.read_text(encoding="utf-8"))
            for skill_name in sorted(usage_data.keys()):
                count = usage_data[skill_name].get("load_count", 0)
                skill_usage_lines.append(f"{skill_name} : {count}")
        except (json.JSONDecodeError, IOError):
            pass

    def _box(content="", indent=3, style=JifyTheme.ACCENT) -> Text:
        content = _fit(f"{' ' * indent}{content}", W)
        line = content + " " * (W - _disp_width(content))
        return Text(f"│{line}│", style=style)

    console.print(Text(f"╭{'─' * W}╮", style=JifyTheme.ACCENT))
    console.print(_box(f"✳ Welcome to {name} Agent!", indent=1))
    console.print(_box())
    console.print(_box("/help for help"))
    console.print(_box())
    console.print(_box(f"cwd: {cwd}"))
    console.print(_box())
    console.print(_box("─" * (W - 5)))
    console.print(_box())
    console.print(_box(f"Model: {config.model}"))
    console.print(_box())
    console.print(_box("• API Base URL:"))
    console.print(_box(config.base_url or "(not set)", indent=3))
    console.print(_box())
    console.print(_box("Skills:", indent=1))
    if skill_usage_lines:
        for line in skill_usage_lines:
            console.print(_box(line, indent=5))
    else:
        console.print(_box("(none)", indent=5))
    console.print(Text(f"╰{'─' * W}╯", style=JifyTheme.ACCENT))
    console.print()

    # 低使用率 skill 提醒
    _show_low_usage_warning()

    console.print(Text(" Tips for getting started:", style=f"bold {JifyTheme.ACCENT}"))
    console.print()
    console.print(Text(" 1. Use Jify to help with vibecoding", style=JifyTheme.SUBTLE))
    console.print(Text(" 2. Run /resume to resume your conversation", style=JifyTheme.SUBTLE))
    console.print(Text(" 3. Jify can evolve on its own. Please experience it as time goes by", style=JifyTheme.SUBTLE))
    console.print(Text(" 4. Run /jify to analyze the project in your current directory and generate a Jify.md file", style=JifyTheme.SUBTLE))
    if latest_version:
        console.print()
        console.print(Text(f"New version v{latest_version} available! Run \"jify update\" to use the newest version", style=JifyTheme.YELLOW))
    console.print()
    divider()

    # 启动 JifyP 协议后台监听output展示
    agent_cli.cli_console.start_p2p_listener()

    # 注册主线程审批渲染器：此后 CLI 的审批面板只会由主线程在独占终端时渲染，
    # 工具线程不再直接写终端（避免与 prompt_toolkit / rich Live 抢屏）。
    _install_cli_approval_renderer()

    # REPL
    _conversation_saved = False  # 防止 finally 重复保存
    _back_pending = False  # /back 已输入、等待下一条 prompt
    try:
        while True:
            # console.print()
            sys.stdout.flush()
            time.sleep(0.1)

            # 后台对话（/back）结果：在上一次 round 进行期间完成的，在进入
            # 输入框前先展示（prompt_toolkit 运行中 print 会打乱输入区渲染）。
            _flush_bg_chat_prints(agent_cli)

            # 自进化 Skill 审批弹窗
            pending = agent_cli.evolution.get_pending_skills()
            # skill 提示被唤醒打断时暂存哨兵，交给下方主循环统一处理。
            # 不能就地 continue：skill 列表还没选，而唤醒事件未经主循环消费，
            # 下一次 read_input 会立刻再次唤醒，表现为列表被无限重复打印。
            _early_wake = None
            if pending:
                console.print()
                meta("  [自进化] 检测到可沉淀的工作流模式：")
                for i, s in enumerate(pending):
                    console.print(
                        Text(f"    [{i + 1}] {s.name}", style=f"bold {JifyTheme.ACCENT}"),
                        Text(f"        {s.description}", style=JifyTheme.SUBTLE),
                        sep="\n",
                    )
                    if s.steps:
                        console.print(Text(f"        步骤: {s.steps[:200]}", style=JifyTheme.SUBTLE))
                    if s.tools_used:
                        console.print(Text(f"        工具: {', '.join(s.tools_used)}", style=JifyTheme.SUBTLE))
                console.print()
                console.print(Text("  [A]ccept  [R]eject  [D]efer (跳过)", style=JifyTheme.SUBTLE))
                agent_cli.cli_console.set_input_active(True)
                agent_cli.cli_console.prepare_for_input()
                choice = read_input("  skill >     ")
                agent_cli.cli_console.set_input_active(False)
                if not isinstance(choice, str):
                    # 非字符串 = 审批 / 后台事件唤醒。skill 提示尚未作答，这里不处理，
                    # 把哨兵交给下方主循环（那里才有消费事件的逻辑）。
                    _early_wake = choice
                else:
                    choice = choice.strip().lower()
                    if choice == "a":
                        for s in pending:
                            agent_cli.evolution.approve_skill(s.name)
                        meta(f"  ✓ 已沉淀 {len(pending)} 个 skill")
                    elif choice == "r":
                        for s in pending:
                            agent_cli.evolution.reject_skill(s.name)
                        meta(f"  ✗ 已拒绝 {len(pending)} 个 skill")
                    else:
                        meta("  ⏳ 已推迟，下次对话前会再次提醒")
                    divider()

            if _early_wake is not None:
                # 直接复用哨兵，跳过本次输入：下方分支会处理审批或消费后台事件
                user_input = _early_wake
            else:
                agent_cli.cli_console.set_input_active(True)
                agent_cli.cli_console.prepare_for_input()
                user_input = read_input("> ")
                agent_cli.cli_console.set_input_active(False)

            # 审批唤醒：prompt 已退出，此刻主线程独占终端，可以安全渲染面板。
            # 处理完一个就回到输入框；队列里若还有，下一次 read_input 会立刻
            # 再次被 _bg_wake_watcher 唤醒，逐个处理。
            if user_input is _APPROVAL_WAKE:
                from tools.approval import service_pending_approval, clear_break
                if service_pending_approval() == "break":
                    # 此刻没有在跑的 agent loop 可供中断，别让标记影响下一轮
                    clear_break()
                continue

            # 空闲唤醒：后台命令完成且输入框为空。不渲染用户气泡（model-only），
            # 只发起一轮事件驱动的 chat，用户看到的是模型回复多了一段。
            if user_input is _BG_WAKE:
                console.print()
                # 打字期间完成的后台对话：先展示结果，再看是否还有需要模型
                # 接着处理的 exec 事件
                _flush_bg_chat_prints(agent_cli)
                if not _has_bg_events():
                    # 只有后台对话完成（结果已打印，分隔线也已由 flush 打掉），
                    # 没有需要模型接着处理的 exec 事件：不唤起一轮模型调用。
                    continue
                meta(f"Jify · {datetime.now().strftime('%H:%M')} · 后台任务完成")
                _chat_with_interrupt(agent_cli, _BG_WAKE_PROMPT)
                divider()
                continue

            if not user_input.strip():
                continue

            # /back 无参数时挂起，下一条输入作为后台 prompt；若下一条是斜杠
            # 命令则视为取消，按原命令继续处理
            if _back_pending:
                _back_pending = False
                if not user_input.strip().startswith("/"):
                    console.print()
                    _start_back_chat(agent_cli, user_input.strip())
                    divider()
                    continue

            # Slash 命令处理
            if user_input.strip().startswith("/"):
                parts = user_input.strip().split(maxsplit=1)
                cmd = parts[0][1:]  # 去掉 "/"
                arg = parts[1] if len(parts) > 1 else ""

                if cmd == "exit":
                    divider()
                    # 退出前把在途审批判为中断，否则等审批的工具线程会一直挂到超时
                    try:
                        from tools.approval import cancel_pending_approvals
                        cancel_pending_approvals()
                    except Exception:
                        pass
                    session_id = agent_cli.agent.save_conversation()
                    _conversation_saved = True
                    if session_id:
                        meta(f"  再见！本次全程对话已保存，使用 /resume {session_id} 可恢复")
                    else:
                        meta("  再见！")
                    console.print()
                    break
                elif cmd == "clear":
                    console.clear()
                    # 清空前把在途审批判为中断：/clear 之后不会再有人渲染它们
                    try:
                        from tools.approval import cancel_pending_approvals
                        cancel_pending_approvals()
                    except Exception:
                        pass
                    agent_cli.agent.clear_history()
                    meta("  对话历史已清除")
                    divider()
                    continue
                elif cmd == "back":
                    if arg.strip():
                        _start_back_chat(agent_cli, arg.strip())
                    else:
                        _back_pending = True
                        meta("  下一条输入将转入后台执行（输入 / 开头的命令可取消）")
                    divider()
                    continue
                elif cmd == "help":
                    items = []
                    for name, desc in SLASH_COMMANDS.items():
                        label, _, usage = desc.partition("—")
                        items.append((name, label.rstrip(), usage.strip()))
                    width = max(_disp_width(label) for _, label, _ in items)
                    for name, label, usage in items:
                        pad = " " * (width - _disp_width(label) + 2)
                        meta(f"  /{name:<15} {label}{pad}—  {usage}")
                    divider()
                    continue
                elif cmd == "hook":
                    from plugins.hook_manager import hook_manager
                    hooks = hook_manager.list_hooks()
                    meta("  📦 已注册 Hook:")
                    if any(hooks.values()):
                        for hook_point, count in hooks.items():
                            meta(f"    • {hook_point}  —  {count} 个")
                    else:
                        meta("    (无)")
                    # 补充显示已加载的 hook 类型插件
                    if agent_cli.plugin_loader:
                        hook_plugins = [
                            name for name, info in agent_cli.plugin_loader.loaded.items()
                            if "hook" in info.get("manifest", {}).get("type", [])
                        ]
                        if hook_plugins:
                            console.print()
                            meta("  🔌 Hook 插件:")
                            for p in hook_plugins:
                                meta(f"    • {p}")
                    divider()
                    continue
                elif cmd == "skill":
                    # 子命令: /skill remove <name>（delete 为别名）
                    sub, _, sub_arg = arg.partition(" ")
                    if sub.strip() in ("remove", "delete"):
                        target_name = sub_arg.strip()
                        if not target_name:
                            meta("  用法: /skill remove <name>")
                        else:
                            for line in _remove_skill(target_name):
                                meta(line)
                        divider()
                        continue

                    # 列出所有 skill
                    skills_list = JifyCLI._get_skills()
                    meta("  📦 已安装 Skill:")
                    if skills_list:
                        for s in skills_list:
                            if isinstance(s, dict):
                                for name, desc in s.items():
                                    desc_text = desc if desc else "(无描述)"
                                    meta(f"    • {name}  —  {desc_text}")
                    else:
                        meta("    (无)")

                    # 自进化沉淀 skill
                    suggestion_path = Path(os.path.expanduser("~")) / ".jify" / "self_evolution" / "skills" / "cli_user.json"
                    console.print()
                    meta("  🧬 自进化沉淀 Skill:")
                    if suggestion_path.exists():
                        try:
                            raw = suggestion_path.read_text(encoding="utf-8").strip()
                            data = json.loads(raw) if raw else {}
                            suggestions = data.get("suggestions", [])
                            approved = set(data.get("approved", []))
                            approved_skills = [s for s in suggestions if s.get("name") in approved]
                            if approved_skills:
                                for s in approved_skills:
                                    name = s.get("name", "?")
                                    desc = s.get("description", "(无描述)")
                                    freq = s.get("frequency", 0)
                                    meta(f"    • {name}  —  {desc}  (触发 {freq} 次)")
                            else:
                                meta("    (无)")
                        except (json.JSONDecodeError, IOError) as e:
                            meta(f"    ⚠ 读取失败: {e}")
                    else:
                        meta("    (无)")
                    divider()
                    continue
                elif cmd == "model":
                    if not arg:
                        meta(f"  当前模型: {agent_cli.config.model}")
                        names = agent_cli.config.model_names
                        if names:
                            # active_model_name 仅在 /model 切换后才有值；启动时为 None，
                            # 此时实际用的是 models[0]，需回退到首项才能标出当前。
                            active = agent_cli.config.active_model_name or names[0]
                            meta("  已配置模型:")
                            for n in names:
                                mc = agent_cli.config.get_model_config(n)
                                # 按 name 判定而非 model 字段：不同配置项可能指向同一个
                                # 实际模型 ID（如两个 glm-5.4 走不同 base_url），
                                # 按 model 比较会让多项同时显示为当前
                                marker = " ← 当前" if n == active else ""
                                meta(f"    {n}  ({mc.provider if mc else '?'}){marker}")
                        else:
                            meta("  (未配置多模型，使用顶层 provider/model 字段)")
                        meta(f"  用法: /model <model_name>")
                        divider()
                        continue
                    # 先校验模型名：不存在的名字不该闪一下 spinner
                    if not agent_cli.config.get_model_config(arg):
                        names = agent_cli.config.model_names
                        if names:
                            meta(f"  ✗ 未找到模型配置: {arg}")
                            meta(f"  可用: {', '.join(names)}")
                        else:
                            meta(f"  ✗ 未配置多模型列表，无法切换")
                            meta(f"  请在 config.yaml 的 models 字段中配置模型")
                        divider()
                        continue
                    # 先同步确认目标模型此刻可连通，通了才真的切：切到一个连不通
                    # 的端点上，当前这轮对话直接废掉，派生参数也一起被改成错的。
                    # 这一步只判连通性（单次、极小输出），不推断窗口 —— 窗口
                    # 只来自 name 标注与系列映射。
                    with console.status(
                        "  正在检查模型连通性... (checking connectivity)",
                        spinner="dots",
                        spinner_style=JifyTheme.SUBTLE,
                    ):
                        ok = agent_cli.config.activate_model(arg, verify=True)
                    if not ok:
                        reason = (agent_cli.config.last_activate_error
                                  or "连通性检查失败 (connectivity check failed)")
                        meta(f"  ✗ 未切换，仍使用当前模型 (not switched, keeping current model)")
                        meta(f"    {reason}")
                        divider()
                        continue
                    agent_cli.agent.clear_reasoning_content()
                    meta(f"  已切换模型 → {arg}")
                    meta(f"    provider: {agent_cli.config.provider}")
                    meta(f"    base_url: {agent_cli.config.base_url}")
                    divider()
                    continue
                elif cmd == "refresh_config":
                    for line in agent_cli.refresh_config():
                        meta(line)
                    divider()
                    continue
                elif cmd == "approve":
                    from tools.approval import set_no_approve, is_no_approve
                    val = arg.strip().lower()
                    if val == "no":
                        set_no_approve(True)
                        meta("  ✓ 已关闭审批（免审批模式，工具直接放行）")
                        meta("    重新开启: /approve yes")
                    elif val == "yes":
                        set_no_approve(False)
                        meta("  ✓ 已开启审批（工具调用前需确认）")
                        meta("    重新关闭: /approve no")
                    else:
                        state = "关闭（免审批）" if is_no_approve() else "开启"
                        meta(f"  当前审批: {state}")
                        meta("  用法: /approve no  关闭审批")
                        meta("        /approve yes 重新开启")
                    divider()
                    continue
                elif cmd == "tools":
                    engine = agent_cli.cli_console._output
                    val = arg.strip().lower()
                    if val in ("full", "on", "yes"):
                        engine.show_tool_full = True
                        meta("  ✓ 工具参数完整展示（不截断）")
                        meta("    切回摘要: /tools brief")
                    elif val in ("brief", "off", "no"):
                        engine.show_tool_full = False
                        meta("  ✓ 工具参数摘要展示（长参数折成短预览）")
                        meta("    切回完整: /tools full")
                    else:
                        state = "完整（不截断）" if engine.show_tool_full else "摘要（截断）"
                        meta(f"  当前工具展示: {state}")
                        meta("  用法: /tools full   参数完整展示")
                        meta("        /tools brief  参数折成短预览")
                    divider()
                    continue
                elif cmd == "compact":
                    # 手动压缩：不检查阈值，用户要求压就压。同步调用摘要模型，
                    # 大历史下可能数十秒，故用 spinner 提示而不是静默等待。
                    # force = 允许丢弃最旧内容：只在压缩请求本身超窗时生效，
                    # 这是「宁可有损也要压下」的显式授权。
                    force = arg.strip().lower() in ("force", "-f", "--force", "yes", "on")
                    with console.status(
                        "  正在压缩上下文..." + ("（允许丢弃最旧内容）" if force else ""),
                        spinner="dots",
                        spinner_style=JifyTheme.SUBTLE,
                    ):
                        try:
                            info = agent_cli.agent.compact_now(force=force)
                        except KeyboardInterrupt:
                            meta("  ✗ 压缩已取消，上下文保持原样")
                            divider()
                            continue
                        except Exception as e:
                            meta(f"  ✗ 压缩失败: {e}")
                            divider()
                            continue
                    if not info["ok"]:
                        meta(f"  ✗ 未压缩: {info['reason']}")
                        divider()
                        continue
                    saved = info["before_tokens"] - info["after_tokens"]
                    pct = (saved / info["before_tokens"] * 100
                           if info["before_tokens"] else 0)
                    suffix = "（已丢弃最旧内容）" if info.get("forced") else ""
                    meta(f"  ✓ 已压缩上下文{suffix}"
                         f"  {info['before_messages']} → {info['after_messages']} 条消息")
                    meta(f"    估算 token: {info['before_tokens']:,} → "
                         f"{info['after_tokens']:,}（省 {saved:,}, 约 {pct:.0f}%）")
                    if info["after_tokens"] >= info["before_tokens"]:
                        meta("    注: 摘要比原文更长，历史已折叠但总量未降")
                    divider()
                    continue
                elif cmd == "sessions":
                    try:
                        sessions = agent_cli.agent.list_sessions(limit=20)
                        if not sessions:
                            meta("  (无历史会话)")
                        else:
                            meta(f"  最近 {len(sessions)} 个会话:")
                            for s in sessions:
                                sid = s.get("id", "?")
                                created = _short_time(s.get("created_at", "?"))
                                model = s.get("model", "?")
                                count = s.get("message_count", 0)
                                meta(f"    {sid}  {created}  {model}  ({count} 条消息)")
                                # 预览：首条定题 → 末条收尾。压成单行后按显示宽度截断。
                                first = " ".join(
                                    (s.get("first_user_message") or "").split())
                                last = " ".join(
                                    (s.get("last_user_message") or "").split())
                                if not first and not last:
                                    meta("        (无用户输入)")
                                elif first == last:
                                    meta(f"        {_fit(first, 68)}")
                                else:
                                    meta(f"        {_fit(first, 44)} → "
                                         f"{_fit(last, 24)}")
                    except Exception as e:
                        meta(f"  ⚠ 加载失败: {e}")
                    divider()
                    continue
                elif cmd == "resume":
                    if not arg:
                        meta("  用法: /resume <session_id>")
                        meta("  先用 /sessions 查看可用会话")
                        divider()
                        continue
                    try:
                        agent_cli.agent.load_conversation(arg)
                        meta(f"  已加载会话 {arg}")
                    except Exception as e:
                        meta(f"  ⚠ 加载失败: {e}")
                    divider()
                    continue
                elif cmd == "learn":
                    history = _extract_session_history(agent_cli.agent)
                    if not history.strip():
                        meta("  当前会话暂无内容可学习")
                        divider()
                        continue
                    _chat_with_interrupt(
                        agent_cli, _LEARN_PROMPT.format(history=history))
                    divider()
                    continue
                elif cmd == "jify":
                    try:
                        _chat_with_interrupt(
                            agent_cli,
                            "浏览当前目录下的项目，了解下整体的架构，把最终的理解生成Jify.md写在当前目录下")
                    except Exception as e:
                        meta(f"  ⚠ 了解项目失败: {e}")
                    divider()
                    continue

                else:
                    meta(f"  未知命令: /{cmd}，输入 /help 查看可用命令")
                    divider()
                    continue

            console.print() # 空行

            # 显示用户消息
            meta(f"You · {datetime.now().strftime('%H:%M')}")
            console.print(Text(f"{user_input.strip()}", style="bold"))

            # AI 回复
            meta(f"Jify · {datetime.now().strftime('%H:%M')}")
            _chat_with_interrupt(agent_cli, user_input)
            divider()

    except (EOFError, KeyboardInterrupt):
        console.print()
        divider()
        session_id = agent_cli.agent.save_conversation()
        _conversation_saved = True
        if session_id:
            meta(f"  再见！本次全程对话已保存，使用 /resume {session_id} 可恢复")
        else:
            meta("  再见！")
        console.print()
    except Exception as e:
        console.print()
        console.print(Text(f"  ⚠ 错误: {e}", style=JifyTheme.RED))
    finally:
        if not _conversation_saved:
            try:
                agent_cli.agent.save_conversation()
            except Exception:
                pass  # 静默忽略保存失败
        agent_cli.cli_console.stop_p2p_listener()
        JifyCLI.cleanup_p2p()
        agent_cli.evolution.shutdown(wait=False)
        _hard_exit()


def single_turn(user_input: str, think_stream: bool = False, safe_exec: bool = False,
                show_think: bool = True, no_approve: bool = False) -> None:
    """
    单轮快速提问模式（python cli.py -q "你好"）
    """
    agent_cli = JifyCLI(think_stream, safe_exec, show_think, no_approve)

    # 单轮模式同样需要主线程审批渲染器，否则工具审批会一直等到超时
    _install_cli_approval_renderer()

    console.print()
    meta(f"Jify · {datetime.now().strftime('%H:%M')}")
    try:
        agent_cli.chat(user_input)
    except KeyboardInterrupt:
        agent_cli.interrupt()
        console.print()
        meta("  [已中断]")
    finally:
        agent_cli.cli_console.stop_p2p_listener()
        JifyCLI.cleanup_p2p()
        agent_cli.evolution.shutdown(wait=False)
        _hard_exit()

def main() -> None:
    ensure_jify_home()

    parser = argparse.ArgumentParser(description="Jify CLI", allow_abbrev=False)
    subparsers = parser.add_subparsers(dest="command", help="子命令")

    # 默认 CLI 模式（无子命令时走这里）
    parser.add_argument("-q", "--quick", type=str, default=None,
                        help="单轮快速提问，执行完毕后自动退出")
    parser.add_argument("--think-stream", action="store_true", default=False,
                        help="流式输出思考内容；开启后思考内容实时分段显示")
    parser.add_argument("--no-think", action="store_false", dest="show_think", default=True,
                        help="不在终端输出模型思考内容，仅显示工具调用与最终回答")
    parser.add_argument("--safe-exec", action="store_true", default=False,
                        help="启用 exec 命令白名单模式，拦截危险命令")
    parser.add_argument("--no-approve", action="store_true", default=False,
                        help="免审批模式：工具调用不再等待用户审批，适合长程无人值守任务")
    parser.add_argument("--version", action="store_true", default=False,
                        help="输出版本号后退出")

    # gateway 子命令
    gw_parser = subparsers.add_parser("gateway", help="启动 Jify Gateway 服务",
                                     allow_abbrev=False)
    gw_parser.add_argument("--port", type=int, default=9090,
                           help="监听端口（默认 9090）")
    gw_parser.add_argument("--host", type=str, default="127.0.0.1",
                           help="监听地址（默认 127.0.0.1）")

    # update 子命令
    subparsers.add_parser("update", help="拉取远程最新版本并更新依赖环境")

    args, unknown = parser.parse_known_args()

    if unknown:
        _reject_unknown_args(unknown)

    # 输出版本号
    if args.version:
        print(f"jify {_VERSION}")
        return

    # 子命令路由
    if args.command == "gateway":
        _run_gateway(args)
        return
    if args.command == "update":
        _run_update()
        return

    # 默认 CLI 模式
    if args.quick:
        single_turn(args.quick, args.think_stream, args.safe_exec, args.show_think,
                    args.no_approve)
    else:
        main_loop(args.think_stream, args.safe_exec, args.show_think,
                  args.no_approve)


def _reject_unknown_args(unknown: List[str]) -> None:
    """未知参数直接报错退出，避免拼写错误（如 --thnk-stream）被静默忽略。"""
    unknown_opts = [u for u in unknown if u.startswith("-")]
    extras = [u for u in unknown if not u.startswith("-")]

    err = Console(stderr=True, theme=JifyTheme.MARKDOWN)
    if unknown_opts:
        err.print(Text(f"参数错误: 无法识别的选项 {' '.join(unknown_opts)}", style=JifyTheme.SUBTLE))
    if extras:
        err.print(Text(f"参数错误: 多余的参数 {' '.join(extras)}", style=JifyTheme.SUBTLE))
    err.print(Text("使用 jify --help 查看全部可用参数", style=JifyTheme.SUBTLE))
    sys.exit(2)


def _run_gateway(args: argparse.Namespace) -> None:
    """启动 Jify Gateway 服务。"""
    from gateway import app as gw_app
    import uvicorn

    print(f"\n  Jify Gateway 启动中...")
    print(f"  登录: http://localhost:{args.port}")
    print(f"  聊天: http://localhost:{args.port}/chat\n")
    uvicorn.run(gw_app, host=args.host, port=args.port, log_level="info")


def _run_update() -> None:
    """拉取远程最新版本并更新依赖环境。"""
    if not _has_uv():
        print("  jify update 仅支持使用 uv 更新，请先安装 uv 后再试")
        return
    if not _has_git():
        print("  jify update 需要 git，请先安装 git 后再试")
        print("  仅通过 git clone 方式下载的项目才可执行 jify update 更新")
        return

    project_root = Path(__file__).resolve().parent.parent
    print(f"\n  拉取远程最新版本: {project_root}")
    if subprocess.run(["git", "pull"], cwd=project_root).returncode != 0:
        print("  git pull 失败，请检查网络连接或本地未提交的改动")
        print("  仅通过 git clone 方式下载的项目才可执行 jify update 更新")
        return

    cmd = ["uv", "sync"]
    print(f"  更新依赖环境: {' '.join(cmd)}")
    if subprocess.run(cmd, cwd=project_root).returncode != 0:
        print("  环境更新失败")
        return
    print("  更新完成，请重启 jify 以加载新版本")


def _has_uv() -> bool:
    """检测 uv 命令是否可用。"""
    return shutil.which("uv") is not None


def _has_git() -> bool:
    """检测 git 命令是否可用。"""
    return shutil.which("git") is not None


if __name__ == "__main__":
    main()
