# -*- coding: utf-8 -*-
"""
用户画像模块

从对话中自动检测用户偏好，结构化存储，注入 system prompt。

检测维度：
  命名风格、代码风格、简洁度偏好、技术栈偏好、交互节奏

存储：~/.jify/self_evolution/user_profile.json
"""

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any
from datetime import datetime

from json_store import atomic_write_json



# 数据模型
@dataclass
class UserProfile:
    """用户画像数据结构"""
    naming_style: str = ""              # snake_case / camelCase / PascalCase
    code_style: str = ""                # 类型注解偏好、注释风格等
    verbosity: str = ""                 # concise / detailed / balanced
    tech_stack: List[str] = field(default_factory=list)   # 偏好技术栈
    interaction: str = ""               # batch / step_by_step / auto
    raw_preferences: List[str] = field(default_factory=list)  # 自由格式偏好列表

    def to_dict(self) -> dict:
        return {
            "naming_style": self.naming_style,
            "code_style": self.code_style,
            "verbosity": self.verbosity,
            "tech_stack": self.tech_stack,
            "interaction": self.interaction,
            "raw_preferences": self.raw_preferences,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "UserProfile":
        return cls(
            naming_style=d.get("naming_style", ""),
            code_style=d.get("code_style", ""),
            verbosity=d.get("verbosity", ""),
            tech_stack=d.get("tech_stack", []),
            interaction=d.get("interaction", ""),
            raw_preferences=d.get("raw_preferences", []),
        )



# 画像提取器
class UserProfileExtractor:
    """从对话中提取用户偏好，管理持久化存储"""

    STORAGE_DIR = os.path.join(os.path.expanduser("~"), ".jify", "self_evolution")
    STORAGE_FILENAME = "user_profile.json"

    def __init__(self, summarizer=None, user_id: str = "cli_user"):
        """
        Args:
            summarizer: Callable(prompt: str) -> str，LLM 调用接口
            user_id: 用户唯一标识（保留参数兼容性，不再影响文件名）
        """
        self.summarizer = summarizer
        self._storage_path = os.path.join(self.STORAGE_DIR, self.STORAGE_FILENAME)
        os.makedirs(self.STORAGE_DIR, exist_ok=True)
        self.profile = self._load()


    # 持久化
    def _ensure_dir(self):
        os.makedirs(os.path.dirname(self._storage_path), exist_ok=True)

    def _load(self) -> UserProfile:
        if not os.path.exists(self._storage_path):
            return UserProfile()
        try:
            with open(self._storage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return UserProfile.from_dict(data)
        except (json.JSONDecodeError, IOError):
            return UserProfile()

    def save(self):
        self._ensure_dir()
        atomic_write_json(self._storage_path, self.profile.to_dict())


    # 协作准则提取
    EXTRACTION_PROMPT = """你是一个「协作方式提炼器」。你的产出不是用户画像，而是写给助手的行为准则。

目标：从对话历史里提炼出「这个用户希望助手怎么做事、怎么答话」，让助手下次直接照着做，不必等用户重复交代一遍。一条合格的准则，能让助手下一次回复变得更省用户的心力；做不到这一点的，一律不要写。

最近对话历史:
{conversation}

已有准则（仅用于避免重复，其写法不代表标准，尤其不要模仿其中「用户会……」式的观察记录）:
{existing}

请用 JSON 格式输出新增准则（只输出 JSON，不要任何其他文字）:
{{
  "naming_style": "snake_case / camelCase / PascalCase / 空字符串(未检测到)",
  "code_style": "偏好描述 / 空字符串(未检测到)",
  "verbosity": "concise / detailed / balanced / 空字符串(未检测到)",
  "tech_stack": ["偏好技术1", "偏好技术2"],
  "interaction": "batch / step_by_step / auto / 空字符串(未检测到)",
  "raw_preferences": ["行为准则1", "行为准则2"]
  }}

== 硬判据（不满足即丢弃，宁缺勿滥）==

【判据 0】可执行性测试（先做这一条，不通过直接丢弃）

操作：想象把这条准则贴在一个全新会话的最前面，助手读完，下一次回复会具体改变什么？

必须能说出「改什么」，例如：先说结论还是先给过程、要不要举例、一次给几个方案、要不要先反问确认、用什么格式呈现、讲到哪儿停手、什么时候必须回头核实。

- 通过：「先给结论，再分层拆解依据」→ 下次回复第一段就是结论。
- 通过：「给出多个备选方案时，一并说明各方案的差异、能否组合、有什么副作用」→ 下次给方案时自动补齐这三点。
- 不通过：「面对多个备选方案时，会追问各方案是否等价、能否组合及有无副作用」→ 这是对用户行为的观察，助手拿到后不知道自己要做什么。应改写成上面那条。
- 不通过：「用户对表述歧义敏感」→ 用户特质，助手无从执行。若确实影响到答复方式，改写成「表述有歧义时先澄清再动手」；改不出来就丢弃。

【判据 1】主语必须是助手的动作，用祈使句

禁止句式：「用户会……」「用户偏好……」「用户倾向……」「用户对……敏感」「习惯……」「偏好助手……」「认为……」。凡是描述用户是个什么样的人、而不描述助手该干什么的，全部丢弃或改写。

- 通过：「答核心问题后再展开机制」「改动前先说清影响范围」「报结论时附上证据出处」「发现前提不成立就直接说，不要硬答」
- 不通过：「被指出错误时先承认并修正」→ 主语是用户，改成「被指出错误时直接承认并修正，不辩解」
- 不通过：「确认关键结论时会用简短反问反复核实」→ 用户的确认习惯，不是助手规则。改写：「关键结论给出后，用一个短句复述结论请用户确认」
- 不通过：「用极简指令下达执行确认」→ 描述用户说话方式，助手无需也不该因此改变行为，丢弃。
- 不通过：「认为算子在 Django ORM 里更优」→ 技术立场，不是协作准则，丢弃。

【判据 2】去任务化测试

操作：把该条里所有具体实体（文件名、函数名、库名、字段名、项目名、话题名、报错文本等）替换成「X」，句子必须仍然成立且有意义。

- 通过：「技术术语先给一句定义再用」
- 不通过：「偏好考虑实际数据规模（如TB级）的内存限制」→ 「TB级」是某次任务细节，替换成 X 后约束力归零。改写：「方案要考虑真实数据规模，避免默认一次性全量加载」。

【判据 3】证据门槛

只提炼两类：用户明确表态或明确纠正过的（不要/以后都这样/每次都要/不是这样，应该……）；或同一模式在近期多轮中反复出现至少两次且不限于同一任务。

- 助手自己做得不错、用户既没夸也没反对的，不算证据。
- 只出现过一次的一次性要求，不算准则。
- 不许把某次具体任务里的行为，拔高成长期准则。
- 用户自己的说话方式不构成对助手的偏好证据。「用户只用一两个字回复」「用户用极简指令确认」「用户不重复背景」描述的是用户的输入习惯，不能据此推断「助手该少说废话、别追问、直接执行」。除非用户明确就助手的回复提过要求（如「别解释那么多」「不用确认直接改」），否则一律丢弃。

【判据 4】形式约束

raw_preferences 每条不超过 40 字；一条只讲一件事（不要用「并且/同时/另外」串两件事）；不含括号举例、不含「如'……'」；不绑定具体领域。code_style 与 tech_stack 同样只写结论，不要在括号里补充说明或理由。

== 其他规则 ==
- 判断的落脚点始终是「助手该怎么配合」，不是「用户是个怎样的人」
- 用户的认知立场、技术观点（如\"觉得某方案很挫\"）默认不沉淀；只有当它直接决定了做事方式，才翻成行为准则
- 忽略一次性、针对某个具体问题的要求，不要沉淀具体任务内容（如\"把 xx 文件改名\"这类单次指令）
- 忽略基础设施/协调类工具的使用（如 team 多智能体协作、subagent 子任务、任务跟踪 update_todos、mcp 管理等），不要把\"使用 team 模式\"这类框架机制当作用户偏好沉淀
- 只输出新增的、与已有准则不重复的内容，未检测到的字段留空
- tech_stack 只列出用户明确表达过\"偏好使用\"的技术，而非本次任务碰巧用到的技术
- raw_preferences 输出前逐条自检，三问全过才保留：换成另一个完全不同的任务还成立吗？助手照着做下一次回复会不一样吗？用户会因此少追问一轮吗？
- 上面判据中的例子仅用于说明标准，不要把示例原样当作本次提取结果
- 如果对话中没有值得沉淀的协作方式，输出空 JSON: {{}}"""

    def extract(self, conversation: str) -> Optional[dict]:
        """从多轮对话上下文中提取用户偏好

        Args:
            conversation: 调用方预构建的多轮对话文本（已格式化）

        Returns:
            提取到的新偏好 dict，无新偏好返回 None
        """
        if not self.summarizer:
            return None

        existing = json.dumps(self.profile.to_dict(), ensure_ascii=False, indent=2)

        prompt = self.EXTRACTION_PROMPT.format(
            conversation=conversation,
            existing=existing,
        )

        try:
            result = self.summarizer(prompt)
            # 提取 JSON（LLM 可能包裹在 ```json ... ``` 中）
            result = result.strip()
            if result.startswith("```"):
                lines = result.split("\n")
                result = "\n".join(lines[1:-1]) if len(lines) > 2 else result
            parsed = json.loads(result)

            if not parsed or all(not v for v in parsed.values() if v != []):
                return None  # 空偏好，无新增

            return parsed
        except (json.JSONDecodeError, Exception):
            return None

    def apply(self, new_prefs: dict) -> bool:
        """将提取到的偏好合并到画像中

        Returns:
            True 表示画像有变化
        """
        changed = False

        for key in ["naming_style", "code_style", "verbosity", "interaction"]:
            if new_prefs.get(key) and new_prefs[key] != getattr(self.profile, key):
                setattr(self.profile, key, new_prefs[key])
                changed = True

        if new_prefs.get("tech_stack"):
            existing = set(self.profile.tech_stack)
            for tech in new_prefs["tech_stack"]:
                if tech and tech not in existing:
                    self.profile.tech_stack.append(tech)
                    changed = True

        if new_prefs.get("raw_preferences"):
            for pref in new_prefs["raw_preferences"]:
                if pref and pref not in self.profile.raw_preferences:
                    self.profile.raw_preferences.append(pref)
                    changed = True

        if changed:
            self.save() # 落盘
        return changed


    # System Prompt 注入
    def build_prompt_section(self) -> str:
        """构建注入 system prompt 的用户偏好段落"""
        p = self.profile
        parts = []

        if p.naming_style:
            parts.append(f"- 命名规范：统一使用 {p.naming_style}")
        if p.code_style:
            parts.append(f"- 代码风格：{p.code_style}")
        if p.verbosity:
            verb_map = {"concise": "偏好简短回复，不要过度解释", 
                       "detailed": "偏好详细解释，可以展开说明",
                       "balanced": "偏好适中详细度的回复"}
            parts.append(f"- 回复风格：{verb_map.get(p.verbosity, p.verbosity)}")
        if p.tech_stack:
            parts.append(f"- 技术栈：优先使用 {', '.join(p.tech_stack)}")
        if p.interaction:
            inter_map = {"batch": "偏好批量操作，一次确认多个",
                        "step_by_step": "偏好逐步确认，每次一个操作",
                        "auto": "偏好自动执行，不需确认"}
            parts.append(f"- 交互节奏：{inter_map.get(p.interaction, p.interaction)}")
        if p.raw_preferences:
            for pref in p.raw_preferences:
                parts.append(f"- {pref}")

        if not parts:
            return ""

        return "\n".join(parts)
