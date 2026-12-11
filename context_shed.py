# -*- coding: utf-8 -*-
"""工具结果摄入侧闸门。

核心原则：**巨型工具结果不应先进入上下文再被压缩**。
一旦超过单条上限，就把全文落盘，上下文里只留 preview + 文件路径。
这样：
- 上下文从一开始就不会被一条 300K 的 exec 输出撑爆
- 全文仍可从磁盘 / stream 表完整取回，不是永久丢弃
- 闸门是确定性的（纯规则、零 LLM 调用、零延迟），不受摘要可用性影响

与压缩侧（工具结果清理、摘要）的分工：
- 本模块只做「进上下文前」的形变，不改变调用语义
- 压缩侧负责「已在上下文里」的历史内容减重
"""

import copy
import json
import math
import os
import re
from datetime import datetime

# 摘要消息的统一前缀。主 agent / team worker 注入的摘要消息都以它开头，
# 压缩侧（compress_with_shedding）靠它识别并跳过，避免把摘要
# 当成普通正文再次折叠。集中定义，杜绝各处字面量漂移。
SUMMARY_HEADER = "=== 历史摘要 ==="

# 摘要必须覆盖的维度，按 9 章清单，顺序即输出顺序。
#
# 集中定义的理由：主流程压缩、合并压缩、后台增量折叠、二次压缩四条路径都会
# 产出/改写同一份 session_summary。任何一条不带这个结构，写回时就会把已有
# 结构打散成流水账。放在这里让四边共用同一份定义，改一处即全局生效。
#
# 为什么要列死：不列死时模型会自行裁掉它认为不重要的维度，而被裁掉的恰恰是
# 「失败过的方案」「用户的原话」「下一步」这三类 —— 它们对压缩当下看起来没
# 信息量，却正是接手后最易重踩坑、最易跑偏的地方。
COMPACT_SECTION_SPEC = (
    "1. 用户的核心请求与意图：按时间顺序列出，含中途改变的要求\n"
    "2. 关键技术与概念\n"
    "3. 涉及的文件与代码：文件路径、函数签名、重要代码片段，"
    "以及这个文件为什么重要\n"
    "4. 遇到的错误与修复方式，尤其是用户指出做错了并要求改的地方\n"
    "5. 已解决的问题、仍在排查的问题\n"
    "6. 用户的所有发言（只列用户角色的轮次，不含工具结果）\n"
    "7. 待办事项\n"
    "8. 当前工作：紧接压缩前正在做什么，附文件名与代码片段\n"
    "9. 下一步：只在确实属于用户最近要求时列出，"
    "并从最近对话原文引用当时正在做的事，避免后续理解漂移\n"
)

# 落盘目录（与旧版本 tool_dumps 保持同一位置，便于统一清理）
TOOL_DUMPS_DIR = os.path.expanduser("~/.jify/tool_dumps")

# 单条工具结果落盘时，上下文中保留的 preview 字符数
DEFAULT_PREVIEW_CHARS = 2000

# 落盘目录保留的文件数上限：超出后按 mtime 删最老的。
# 原文价值随时间衰减，而目录无上限会缓慢吃满磁盘；这是唯一的清理点。
MAX_DUMP_FILES = 600

# 落盘失败时的兜底：头尾各保留一段，中间标注省略，保证不丢失尾部（错误常在尾部）
_HEAD_FALLBACK = 1500
_TAIL_FALLBACK = 500


def _safe_name(s: str) -> str:
    """把工具名/调用 id 收敛成安全文件名片段。"""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", s or "unknown")[:64]


def _preview_at_boundary(content: str, limit: int) -> tuple:
    """按行边界截取 preview。

    Returns:
        (preview, has_more)：has_more 表示原文还有未展示内容
    """
    if len(content) <= limit:
        return content, False
    cut = content.rfind("\n", 0, limit)
    # 找不到合理换行点时退化为硬切，避免 preview 只剩几十字节
    if cut < limit // 2:
        cut = limit
    return content[:cut], True


def persist_large_result(session_id: str, tool_name: str, tool_call_id: str,
                         content: str, max_chars: int,
                         preview_chars: int = DEFAULT_PREVIEW_CHARS) -> str:
    """单条工具结果超限时落盘，返回用于上下文的替代文本。

    未超限时原样返回 content（零开销，不产生任何磁盘 IO）。

    Args:
        session_id: 会话标识，用于组织落盘文件
        tool_name: 工具名（写入替代文本，让模型知道这是什么结果）
        tool_call_id: 调用 id，用于文件名去重与定位
        content: 原始工具结果
        max_chars: 单条上限，<= 0 表示关闭闸门
        preview_chars: 上下文中保留的 preview 字符数

    Returns:
        未超限 -> 原文；超限 -> preview 包裹文本
    """
    if max_chars <= 0 or len(content) <= max_chars:
        return content

    original_len = len(content)
    preview, has_more = _preview_at_boundary(content, max(1, preview_chars))
    path = ""

    try:
        os.makedirs(TOOL_DUMPS_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        fname = (f"{_safe_name(session_id)}_{stamp}_"
                 f"{_safe_name(tool_name)}_{_safe_name(tool_call_id)}.txt")
        path = os.path.join(TOOL_DUMPS_DIR, fname)
        # 只写一次，不覆盖；写入失败走兜底分支
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception:
        path = ""

    if path:
        _prune_dumps()

    if not path:
        # 落盘失败：保留头尾（尾部常含报错/退出码），绝不静默丢成空串
        head = content[:_HEAD_FALLBACK]
        tail = content[-_TAIL_FALLBACK:] if original_len > _HEAD_FALLBACK + _TAIL_FALLBACK else ""
        body = head + ("\n... [中间省略] ...\n" + tail if tail else "")
        return _wrap(tool_name, original_len, "", body, False)

    return _wrap(tool_name, original_len, path, preview, has_more)


def _prune_dumps() -> None:
    """落盘目录超过上限时按 mtime 删最老的。

    只在真正落盘后调用（低频路径），清理失败不影响主流程——
    最坏情况是目录偏大，而不是工具结果丢失。
    """
    try:
        names = os.listdir(TOOL_DUMPS_DIR)
        if len(names) <= MAX_DUMP_FILES:
            return
        paths = [(p, os.path.getmtime(p)) for p in
                 (os.path.join(TOOL_DUMPS_DIR, n) for n in names)]
        paths.sort(key=lambda x: x[1])
        for p, _ in paths[:len(paths) - MAX_DUMP_FILES]:
            try:
                os.remove(p)
            except OSError:
                pass
    except Exception:
        pass


def merge_adjacent_user_messages(api_messages):
    """把相邻的 user 消息合并成一条，只作用于发往 API 的副本。

    压缩后序列前端是「摘要(user) + 本轮提问(user)」，两条连续 user 在部分
    网关会被当作非法序列直接 400。合并时补两个换行：两段文本若无分隔会粘成
    一个词（如「2+2」和「3+3」拼成「2+23+3」）。
    assistant / tool 消息原样保留，因此 assistant(tool_calls) 与 tool 的配对
    不受影响。

    返回新列表：调用方仍在用原始 messages 做索引与 usage 锚点统计。
    """
    out = []
    for m in api_messages:
        prev = out[-1] if out else None
        if (prev is not None
                and prev.get("role") == "user"
                and m.get("role") == "user"
                and "tool_calls" not in prev
                and "tool_calls" not in m
                and "tool_call_id" not in prev
                and "tool_call_id" not in m):
            prev["content"] = f"{prev.get('content') or ''}\n\n{m.get('content') or ''}"
            # user 通常不带推理/思考块，但这层不该假定调用方一定干净
            for key in ("reasoning_content", "thinking_blocks"):
                if key in m and key not in prev:
                    prev[key] = m[key]
            continue
        out.append(dict(m))
    return out


def _wrap(tool_name: str, original_len: int, path: str,
          body: str, has_more: bool) -> str:
    """组装上下文中使用的替代文本。

    取回指引必须写清整读的代价：直接 read_file 整个文件会把原文重新拉回
    上下文，随即又被本闸门截成预览并再落一份盘 —— 模型白跑一次调用，磁盘
    多一个副本，却仍旧看不到内容。只引导检索与分段读取才真的取得回原文。
    """
    if path:
        header = (
            f"[工具结果过大，已落盘] 工具: {tool_name or 'unknown'}，"
            f"原始 {original_len} 字符。\n"
            f"完整输出: {path}\n"
            f"取回方式（整读会再次因体积落盘，仍只能看到前 {len(body)} 字符预览）：\n"
            f"  - 精确检索：exec grep -n '关键词' {path}\n"
            f"  - 分段读取：read_file(path=\"{path}\", offset=N, limit=M)，"
            f"单次建议不超过 500 行\n"
            f"下方为预览（前 {len(body)} 字符）：\n"
            f"----- preview start -----\n"
        )
    else:
        header = (
            f"[工具结果过大且落盘失败] 工具: {tool_name or 'unknown'}，"
            f"原始 {original_len} 字符。下方仅保留头尾片段，"
            f"如需完整结果请缩小命令输出范围后重跑。\n"
            f"----- preview start -----\n"
        )
    tail = "\n----- preview end -----" if has_more else "\n----- end -----"
    return header + body + tail


def _get_role(m) -> str:
    """兼容 Message dataclass 与 plain dict 两种消息形态。"""
    return m.get("role", "") if isinstance(m, dict) else getattr(m, "role", "")


def _get_content(m) -> str:
    v = m.get("content") if isinstance(m, dict) else getattr(m, "content", None)
    return v or ""


def _set_content(m, value: str) -> None:
    if isinstance(m, dict):
        m["content"] = value
    else:
        m.content = value


def _get_tool_calls(m) -> list:
    v = m.get("tool_calls") if isinstance(m, dict) else getattr(m, "tool_calls", None)
    return v or []


def _get_tool_call_id(m) -> str:
    v = m.get("tool_call_id") if isinstance(m, dict) else getattr(m, "tool_call_id", None)
    return v or ""


def _get_thinking_blocks(m) -> list:
    v = m.get("thinking_blocks") if isinstance(m, dict) else getattr(m, "thinking_blocks", None)
    return v or []


def _get_reasoning_content(m) -> str:
    v = m.get("reasoning_content") if isinstance(m, dict) else getattr(m, "reasoning_content", None)
    return v or ""


_ORIGINAL_LEN_RE = re.compile(r"原始\s*(\d+)\s*字符")


def _original_length(m, fallback_len: int) -> int:
    """取该工具结果的「真实原始长度」。

    级 0 把超大结果落盘后，上下文里的正文只是 preview，真实体积记录在
    占位文本的「原始 N 字符」里。级 1 若直接量正文长度，会把这个 preview
    的体积当成原始体积写进新占位符（如真实 22 万却被记成 2226），模型会
    因此低估该结果的份量、不去召回。此处优先解析已有占位文本里的记录。
    """
    content = _get_content(m)
    match = _ORIGINAL_LEN_RE.search(content[:200]) if content else None
    if match:
        try:
            recorded = int(match.group(1))
            if recorded > fallback_len:
                return recorded
        except ValueError:
            pass
    return fallback_len


# 折叠进摘要时，单个工具调用 arguments 保留的字符数。摘要要的是「做了什么」，
# 而 write_file/patch_file 的正文可能是几万字，原样塞入会让摘要请求无谓膨胀
# （分段时切出更多块、断更多因果链）。exec 类命令几乎都远短于该值，完整保留。
FOLD_ARGS_CHARS = 500


def format_tool_calls(tool_calls) -> str:
    """把 tool_calls 渲染成摘要可读的文本（每个调用一行）。

    content 为空的 assistant 轮只能靠它说明「执行了什么」，
    故 arguments 必须带上：只给工具名等于丢掉命令与目标。

    arguments 按 FOLD_ARGS_CHARS 截断：摘要需要的是命令与目标，
    不是 write_file 的代码正文。
    """
    lines = []
    for tc in tool_calls or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        if not isinstance(fn, dict):
            fn = {}
        name = fn.get("name") or "unknown"
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            args = raw_args
        elif raw_args is None:
            args = ""
        else:
            args = json.dumps(raw_args, ensure_ascii=False)
        args = args.strip()
        if len(args) > FOLD_ARGS_CHARS:
            args = args[:FOLD_ARGS_CHARS] + "...[截断]"
        lines.append(f"[工具调用] {name} {args}".rstrip() if args
                     else f"[工具调用] {name}")
    return "\n".join(lines)


def serialize_for_summary(messages) -> str:
    """把消息序列化成给摘要模型看的文本。

    每行 `[role] content`。assistant 轮必须补上 tool_calls 的描述：
    模型调工具那一轮的 content 通常是空串，真实动作全在 tool_calls 里，
    只取 content 会得到一串空的 `[assistant] `，摘要因此丢失整条操作链路
    （不知道哪个工具结果来自哪条命令）。
    """
    lines = []
    for m in messages:
        role = _get_role(m)
        content = _get_content(m)
        if role == "assistant":
            tc_text = format_tool_calls(_get_tool_calls(m))
            if tc_text:
                content = f"{content}\n{tc_text}" if content else tc_text
        lines.append(f"[{role}] {content}")
    return "\n\n".join(lines)


def shed_tool_results(messages, start: int, end: int, ratio: float,
                      session_id=None, notify=None, keep_recent: int = 0,
                      min_saved_ratio: float = 0.0,
                      min_candidates: int = 0,
                      min_saved_tokens: int = 0) -> tuple:
    """把 [start, end) 区间内的工具结果按体积降序清理指定比例（零 LLM 调用）。

    挑选策略按体积而非时间：同样清掉 50% 的条目，清最大的那批能腾出最多
    空间，且大结果对后续推理的信息密度最低（内容多半是日志/文件全文）。

    只改 tool 消息的 content，消息本身与 tool_call_id 全部保留，因此
    assistant(tool_calls) / tool 的配对关系天然不被破坏。

    Args:
        messages: 消息列表（Message dataclass 或 plain dict）
        start: 扫描起点（含）
        end: 扫描终点（不含）
        ratio: 清理候选的比例。1.0 表示全清；0.5 表示按体积降序取一半
        session_id: 有值时把被清消息标记到 stream 表
        notify: 可选回调 (str) -> None
        keep_recent: 按出现顺序保留最近 N 条候选不碰。它们构成模型当前的
            工作现场，清掉会让下一步重复调用同一工具。0 表示不额外保护
        min_saved_ratio: 收益门槛。节省量低于全量消息体积的该比例就整体
            放弃 —— 清空会改写前缀、作废远端缓存，省得太少是净亏
        min_candidates: 条数门槛。可清候选不足此数时不动手，避免每迭代
            清一两条导致前缀被反复改写
        min_saved_tokens: 绝对收益门槛（token）。节省量不足此数则整体放弃。
            取代按比例/条数判定：贴近窗口上限时清一两条也是划算的，
            而比例门槛在小候选集上会直接拒掉这类清理

    Returns:
        (changed, saved_chars)
    """
    if ratio <= 0:
        return False, 0
    lo = max(0, int(start))
    hi = min(int(end), len(messages))
    if hi <= lo:
        return False, 0

    # tool_call_id -> 工具名，用于让占位符带上「这里查过什么」
    name_by_id = {}
    for m in messages:
        for tc in _get_tool_calls(m):
            if not isinstance(tc, dict):
                continue
            fid = tc.get("id")
            fn = tc.get("function") or {}
            if fid:
                name_by_id[fid] = fn.get("name") or "unknown"

    candidates = []
    for i in range(lo, hi):
        m = messages[i]
        if _get_role(m) != "tool":
            continue
        content = _get_content(m)
        if not content:
            continue
        if content.startswith("[旧工具结果已清理]"):
            continue  # 已清过
        candidates.append((i, len(content)))
    if not candidates:
        return False, 0

    # 条数门槛：攒够一批才动手，避免每迭代清一两条导致前缀被反复改写
    if len(candidates) < min_candidates:
        return False, 0

    # 保留最近 N 条：candidates 是按消息顺序 append 的，尾部即最新的工作现场
    pool = candidates
    if keep_recent > 0:
        keep_ids = {idx for idx, _ in candidates[-keep_recent:]}
        pool = [(i, l) for i, l in candidates if i not in keep_ids]
    if not pool:
        return False, 0

    pool.sort(key=lambda x: -x[1])  # 体积降序：先清最大的
    if ratio >= 1.0:
        picked = pool
    else:
        taken = max(1, math.ceil(len(pool) * ratio))
        picked = pool[:taken]

    # 先试算：占位符写入不可逆，收益不够门槛就一条都不改
    plan = []
    saved = 0
    saved_bytes = 0
    for idx, ln in picked:
        m = messages[idx]
        name = name_by_id.get(_get_tool_call_id(m), "tool")
        placeholder = shed_placeholder(name, _original_length(m, ln))
        gain = ln - len(placeholder)
        if gain <= 0:
            continue
        plan.append((idx, placeholder, gain))
        saved += gain
        # token 门槛按字节换算（与 estimate_tokens 口径一致），
        # 中文 1 字 3 字节，用字符数会把它低估到 1/3
        raw = _get_content(m) or ""
        gain_bytes = (len(raw.encode("utf-8"))
                      - len(placeholder.encode("utf-8")))
        saved_bytes += max(0, gain_bytes)

    if not plan or saved <= 0:
        return False, 0
    if min_saved_tokens > 0 and (saved_bytes + 3) // 4 < min_saved_tokens:
        return False, 0
    if min_saved_ratio > 0:
        total = sum(len(str(x)) for x in messages)
        if total > 0 and saved < total * min_saved_ratio:
            return False, 0

    shed_ids = []
    for idx, placeholder, _gain in plan:
        m = messages[idx]
        _set_content(m, placeholder)
        sid = getattr(m, "_stream_id", None)
        if sid:
            shed_ids.append(sid)

    # 活上下文已无原文，标记 compacted=1（原文仍在 stream 表，可检索）
    if shed_ids and session_id:
        try:
            from storage.stream import get_stream_store
            get_stream_store().mark_compacted(session_id, shed_ids)
        except Exception:
            pass

    if notify:
        notify(f"[compact] 已清理 {len(plan)} 条 tool result，"
               f"节省约 {saved} 字符")
    return True, saved



def estimate_chars(messages) -> int:
    """按「真正会进入请求体」的字符数估算上行体积。

    只统计 content / tool_calls / thinking_blocks(reasoning_content)，
    与 estimate_tokens 的字段集完全一致 —— 两套度量只差量纲（字节 vs 字符），
    方向性差异（中文：字节口径更高；英文/代码：字符口径更高）因此得以保留。

    不能用 len(str(m))：Message 是 dataclass、dict 的 repr 还会带引号与转义，
    连 role= / content= / None 这些字段名都算进去。短消息上误差可达数十倍
    （content="ok" 的 tool 消息：真实 5 字符，str(m) 是 128 字符，25.6 倍），
    折算成 token 后会让「字符口径」在上下文只用了三成窗口时就判超阈值。

    只用于压缩判定；UI 的字符计数不受影响。
    """
    total = 0
    for m in messages:
        total += len(_get_content(m))
        tcs = _get_tool_calls(m)
        if tcs:
            total += len(str(tcs))
        # 与 estimate_tokens 同样二者取其一，避免重复计数
        blocks = _get_thinking_blocks(m)
        if blocks:
            total += len(str(blocks))
        else:
            total += len(_get_reasoning_content(m) or "")
    return total


def estimate_tokens(messages) -> int:
    """按 UTF-8 字节数估算 token（4 字节 ≈ 1 token，向上取整）。

    用字节而非字符：中文 1 字 3 字节，估成 0.75 token/字，偏保守；ASCII
    4 字符 1 token，与实际接近。「字符数 ÷ 2」对中文低估近一半、对英文高估
    一倍，两头都不准。

    只用于压缩判定；UI 的字符计数不受影响。
    """
    total = 0
    for m in messages:
        content = _get_content(m)
        if content:
            total += (len(content.encode("utf-8")) + 3) // 4
        # tool_calls 的参数也是上行内容，不能只算 content
        tcs = _get_tool_calls(m)
        if tcs:
            total += (len(str(tcs).encode("utf-8")) + 3) // 4
        # 思考内容同样上行，思考型模型单条可达数万 token，漏算会让压缩判定
        # 严重低估。thinking_blocks 与 reasoning_content 二者只回传其一
        # （anthropic 走 thinking_blocks，OpenAI 兼容走 reasoning_content），
        # 故优先取 blocks，缺失时才退回 reasoning_content，避免重复计数。
        # 例外：anthropic 未开 thinking 时两者都不上行，此时算多了 —— 刻意
        # 选这个方向：高估只是早压一次，低估会直接把超窗请求发出去。
        blocks = _get_thinking_blocks(m)
        if blocks:
            total += (len(str(blocks).encode("utf-8")) + 3) // 4
        else:
            reasoning = _get_reasoning_content(m)
            if reasoning:
                total += (len(reasoning.encode("utf-8")) + 3) // 4
    return total


def shed_placeholder(tool_name: str, original_len: int) -> str:
    """历史工具结果被清空后使用的最小占位符。

    不能是空串：空 content 会让模型误判为工具执行失败并重复调用。
    带上工具名与原始体积，让模型知道「这里查过什么、有多大的结果」。
    """
    return (
        f"[旧工具结果已清理] 工具: {tool_name or 'unknown'}，"
        f"原始 {original_len} 字符。原文可用 session_search 按关键词召回。"
    )


# 压缩输入超窗时的逐级减重计划：(标签, 是否针对当前轮, 清理比例)
# 顺序即升级顺序 —— 历史轮价值最低先牺牲，之后逐级蚕食当前轮工具结果。
_SHED_PLANS = (
    ("历史轮工具结果", False, 1.0),
    ("当前轮工具结果（按体积降序，清 50%）", True, 0.5),
    ("当前轮剩余工具结果（再清一半）", True, 0.5),
    ("当前轮全部工具结果", True, 1.0),
)


def compress_with_shedding(body, cur_start: int, summarize_fn, notify=None,
                           chunking_fn=None, should_shed=None) -> str:
    """压缩一段消息；压缩请求本身超窗时，在副本上逐级清工具结果后重试。

    主 agent 与 subagent 共用。清理只作用于 `copy.deepcopy(body)` 出来的
    快照 —— 调用方的主上下文全程不动，只有拿到非空摘要才需要写回。

    为什么必须这样：清工具结果是唯一能让压缩请求装进窗口的手段（摘要模型
    的窗口与主模型同源），但它会丢信息，所以只在压缩确实失败时才降级，
    且降级不污染正在运行的主上下文。

    Args:
        body: 待压缩消息序列（内部 deepcopy，调用方列表不被修改）
        cur_start: body 中「当前轮往返」的起始下标；其后视为当前轮
        summarize_fn: (messages, allow_chunking) -> str，对给定消息序列做一次
            压缩。allow_chunking=False 表示只做单次整段压缩，失败必须如实
            返回空串（不能自行降级为分块，否则会吞掉外层阶梯）。
        notify: 可选回调 (str) -> None，通报每级清理
        chunking_fn: (messages) -> str，可选的最后手段。所有清理级别都失败后
            才调用，允许它降级为分块压缩（耗时更长但能保留内容）。
        should_shed: 可选谓词 () -> bool，返回 False 表示「上一次失败与输入
            体积无关」（如连接失败、鉴权错误）。此时继续清工具结果、分块、再
            重试都是白烧：清掉的内容换不回任何东西，还给用户误导性的「超窗」
            提示。默认 None 保持旧行为（失败一律按超窗处理）。

    Returns:
        摘要文本；所有级别都失败时返回空串。
    """
    work = copy.deepcopy(body)
    plan = [(None, None, None)] + [(label, cur, ratio)
                                   for label, cur, ratio in _SHED_PLANS]
    for label, current_turn, ratio in plan:
        if ratio is not None:
            if should_shed is not None and not should_shed():
                # 上一次失败不是体积问题 -> 清工具结果救不了，直接放弃，
                # 把失败信号如实交回调用方（它决定重试还是上报）
                return ""
            lo, hi = ((cur_start, len(work)) if current_turn else (0, cur_start))
            changed, saved = shed_tool_results(work, lo, hi, ratio)
            if not changed:
                continue
            if notify:
                notify(f"[compact] 压缩输入超窗，已清理{label}"
                       f"（约 {saved} 字符），重试压缩...")
        summary = summarize_fn(work, False)
        if summary:
            return summary
    # 所有省事的手段都失败了，才允许分块压缩这最后一搏
    if chunking_fn is not None:
        if should_shed is not None and not should_shed():
            return ""
        if notify:
            notify("[compact] 清理工具结果后仍超窗，改用分块压缩（最后手段）...")
        return chunking_fn(work) or ""
    return ""
