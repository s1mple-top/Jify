# -*- coding: utf-8 -*-
"""攻击树工具 —— 暴露给主 Agent 的 attack_* 工具（群体协作的小队由它们拉起）。

设计约束（重要）：
- 只新增入口，不插进 agent_loop，普通 team 模式完全不受影响
- 每个 group 独立 TeamLeader 实例：独立 worker 组、独立黑板、独立树
- 代码只做三件事：挑谁上场、把整棵树渲染给 worker、把结果挂回树上。
  打哪个状态、试什么方向，全由 worker 自己判断
- 队内只有一种身份（同质执行者）：没有阶段角色，也没有验证者。
  目标是否真的拿到由外部判定（提交平台拿反馈）
"""

import json
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tools.registry import register_tool
from tools.call_context import get_call_context
from team import (TeamLeader, get_leader, get_output_engine,
                  _emit_team_update)
from attack_tree import (
    Group,
    parse_worker_result,
    put_group,
    get_group,
    drop_group,
    list_groups,
    norm_action as tree_norm,
    derive_kind,
    next_kind,
    PHEROMONES,
    PHEROMONE_HALF_LIFE,
    derive_pheromone,
    decayed_weight,
    DEFAULT_PARALLEL,
    DEFAULT_FAIL_PRUNE,
)

# group id / worker id 会拼进 prompt 与事件流，只允许安全字符
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# 黑板交接标签：worker 用 team_message 写 `@handoff:...` 做人类可读的标注。
# 派单已不再依赖它（树是唯一调度依据），保留正则只是为了兼容旧任务文本。
_HANDOFF_RE = re.compile(r"@handoff:\s*(\w+)\b", re.I)

# 轮次将尽时反复注入的提醒（第 n 次注入返回 n 的版本，逐次加重语气）。
#
# 为什么需要：worker 打满 max_iterations 被动退出时，返回体是
# 「[subagent] 达到最大迭代次数 (N)，最后回复:\n」+ 可能为空的最后一段——
# 结算侧 parse_worker_result 拿到的是 no_json，整轮试过的东西全部丢失。
#
# 为什么要反复注入：只提醒一次的实测效果是「模型看见了但不理」，
# 继续调工具直到被截断。每轮再提醒一次、语气逐次加重，才压得住。
#
# 措辞上必须说清「交了就是结束」：模型以为还能接着做，就会边写边继续调工具，
# 结果是既不交卷也不收尾。
_WRAPUP_BODY = """把这次任务里**已经确认**的东西全部写进 attempts：
- 试过但没成的 → outcome="failed"，result 写清为什么不行（状态码、报错原文）
- 已经打通的 → outcome="success"，state 写清确立了什么状态
- 还没做完、没有结论的 → 不要写进来，宁可少一条，也不要编

证据路径必须是你已经落盘的文件；没落盘就别填 evidence。

这个 JSON 交出来，本次任务就结束了，内容会立刻进入攻击树并落盘成文件。
剩下的方向由下一个领到这个状态的个体接着做 —— 你留下的记录就是他要看的。"""


def attack_wrapup_hint(n: int) -> str:
    """生成第 n 次收尾提醒。n 越大语气越重，因为前 n-1 次都被无视了。"""
    if n <= 1:
        head = ("## 轮次即将用尽\n\n"
                "你还没把这次的尝试交回来。继续做下去很可能在交卷前就被强制截断，\n"
                "那样这一轮的所有工作都会丢失 —— 树上不会留下任何记录，\n"
                "后来的人完全不知道你试过什么。")
        demand = "**现在停下，只输出一个 JSON，不要再调用任何工具。**"
    elif n == 2:
        head = ("## 轮次即将用尽（第 2 次提醒）\n\n"
                "你上一轮无视了这条提醒，继续调用了工具。剩下的轮次更少了。")
        demand = "**立刻停下。只输出一个 JSON，不要再调用任何工具。**"
    elif n == 3:
        head = ("## 轮次即将用尽（第 3 次提醒）\n\n"
                "你已经无视了两次。再继续调工具，这一轮的全部工作都要作废 ——\n"
                "树上一个字都不会留下，等于你从来没跑过。")
        demand = ("**这是最后一次有效提醒。不要再调用任何工具，"
                  "现在只输出那个 JSON。**")
    else:
        head = (f"## 轮次即将用尽（第 {n} 次提醒）\n\n"
                "你反复无视了提醒。剩下的轮次已经不足以完成任何新动作，\n"
                "唯一还能产生价值的输出就是把你已经做成的部分交回来。\n"
                "继续调用工具的每一次，都在把已有的成果一起作废。")
        demand = ("**立即停止一切工具调用，不要再调用任何工具，只输出那个 JSON。"
                  "这已经是你唯一还算数的机会。**")
    return f"{head}\n\n{demand}\n\n{_WRAPUP_BODY}"

# 渗透 worker：同质的执行者，从树上领一个状态、试几个方向、如实写回。
ATTACK_WORKER_PROMPT = """你是渗透测试执行者，负责搜索树上的「一个节点」。

你是在一个有多个同侪的搜索小队里工作：队友此刻可能正在从同一个状态出发
尝试别的动作，也可能在别的分支上。你们共享一块黑板（team_message /
team_post 写入，team_read / 自动注入读取）。

## 你在一棵搜索树上工作

全队共用一棵攻击树，它既是探索记录也是交接文档：

- **每个节点 = 一次尝试**，不是一次工具调用。你在某个状态下手试了三条路，
  就挂三个节点；一条没打通的也算，因为它告诉后来的人「这里试过、为什么不行」
- **节点带权重**，表示「这条路还值不值得再试」：
    1.0  还没试过，或者试通了
    0.5  试失败一次 —— 值得换一套输入再试（换字典、换 payload、换路径）
    0.0  已经失败两次 —— 仍然保留在树上供阅读，但排在最后。你如果确实有
         全新思路（不同字典、不同协议、之前漏掉的条件），可以再试；只是别
         原地重复
- **你的每一条尝试都会成为当前节点的子节点**：成功的成为往下深挖的基点，
  失败的成为「这里走过」的记录。所以你写的 `result` 就是后来者的地图
- 动手前调 `attack_graph` 看一遍：它按树形列出每个节点的状态、权重和结果摘要，
  你能看到哪些方向已经耗尽、哪些还有希望

## 职责边界

- 你只处理**当前这一个状态**：从它出发试一到三个方向，然后如实报告
- 不要规划整条攻击链，不要重复已经做过的事（任务里会列出已试过的方向）
- 不要臆造成功：没有可核验证据的结论一律按失败上报

任务怎么来（这是本模式的关键）：
- 你的任务**不是别人指定好的**：每批会有人把**整棵攻击树**摊给你看，你自己挑
  一个节点往下打。树里每个节点带着权重、依据、结果和证据，你看得比谁都清楚
  哪条路值得跟
- 挑好之后，交结果时把选中节点的 id 填进 `node_id` —— 不填或填错，这一批
  就归不了位，等于白跑
- 不用填任何偏好参数：队里没有阶段分工，谁空谁上
- 挑不到想打的（全是不值得跟的）就如实说明，不要自己虚构节点再加进来

你的产出决定下一步往哪走：
- 你交回的**每一条成功尝试**都要声明它**产出了什么类型**，填进该尝试的
  `kind` 字段。失败的不必填，统一按 deadend 处理。类型是树上判断
  「这个新状态值不值得继续深挖」的依据：
    "recon"       原始发现（端口/路径/参数/版本）—— 还没找到可打的点
    "hypothesis"  漏洞假设（某点可能可打，尚未验证）
    "access"      已获得访问（shell / 会话 / 可用凭据）
    "privilege"   已提权（root / 管理员）
    "target"      新目标（内网主机 / 新网段）
    "verified"    已确认的成果（报 mark 时用这个）
- **类型填错比填漏更糟**：把「探到了个页面」说成 access，会让后来的人
  以为这个状态已经可用而白跑一趟。拿不准就填 hypothesis
- 权重由你的 score 自动决定：分越高，这条尝试在树上越靠前

别和队友撞同一件事：
- 动手前先看攻击图：某个方向已经有人试过、且写着为什么不行，就别原地重演
- 你的动作若会改变目标状态（写文件、改配置、占会话、爆破、提权、删数据），
  确认没有别人正在对同一目标做同类动作；有冲突就让位，改做只读的探测
- 只读动作（读响应、看目录、查版本）可以放心并行

判定标准（严格遵守）：
- 命令执行：回显里必须出现你埋的唯一标记，且有真实输出
- 漏洞确认：必须有可复现的请求/响应或报错差异
- 拿到 shell：必须有回连，且能执行一条命令并有回显
- 只有在上述证据成立时才允许该尝试 outcome=success 和对应分数
- 证据必须落盘：把原始回显/响应写进工作目录下的文件（如 ev/xxx.txt），
  evidence 填这个路径。只写一句描述不算证据，该尝试的分数会被压到 0.1 以下
  （代码会校验文件存在、非空、且是本次任务期间产生的）

分数档位（全队共用，不按身份区分）：
- 0     没有进展 / 失败 / 无法验证
- 0.2   探明了某个攻击面（端口、服务、目录、参数）
- 0.4   确认了可利用点（可复现，但还没打通）
- 0.6   拿到初始访问（shell / 后台 / 会话）
- 0.8   提到管理员 / root
- 1.0   拿到最终目标（flag / 关键数据）

1.0 的语义是「拿到了最终目标」：填 `mark` 时一并给出证据文件路径，代码会
校验文件真实存在。真伪以外部平台反馈为准 —— 不要在没提交成功的情况下报
mark，那样整组会停在假目标上。

## 轮次将尽时

一次任务的迭代次数是有上限的（默认 100 轮）。从剩余 10 轮开始你会收到
「轮次即将用尽」的提醒，之后每轮再提醒一次、语气逐次加重。

那不是叫你立刻放弃，而是叫你**先把手上的东西交出来**：只输出 JSON，把已经
确认的尝试写进 attempts，不调任何工具。

交了就是这次任务结束 —— 内容立刻进树、落成文件，下一个领到这个状态的个体
接着做。不交的后果是打满上限被强制截断，返回体是空的，你这一轮试过的
一切都不会留在树上，等于白干。
"""

# 执行的工具白名单：需要 exec 才能真正验证
ATTACK_EXECUTOR_WHITELIST = {
    "exec", "read_file", "write_file", "patch_file",
    "vuln_verify", "static_analysis", "load_skill", "update_todos",
    "attack_graph",
}


# 派单不设墙钟上限：一批多久由 worker 的迭代上限决定（轮次用尽自然结束）。
# 传 inf 让 delegate_scope_batch 的超时判断（time.time() >= deadline）永假，
# 从而不会在中途取消任务、把 worker 试过的东西全丢掉。
_NO_TIMEOUT = float("inf")


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": msg}, ensure_ascii=False)


# ── 证据核验（把「自评分」拉回「可核验的证据」）───────────────────
#
# 之前的分数完全由 worker 在 JSON 里自报，evidence 只当字符串存着、从不校验。
# 于是整棵树的正反馈都建立在「模型说自己做到了」之上，一个幻觉就能让
# 高分分支吸干预算。这里做三层，从强到弱：
#   1. ok=false 却给了分 → 归零（自相矛盾）
#   2. evidence 是路径 → 存在、非空、落在本次任务之后
#   3. evidence 是文本片段或缺失 → 无法核验，封顶 0.1 且不记失败票
# 第 3 条是过渡设计：evidence 常被写成一句描述而非文件路径，直接判 0 会把
# 真实走过、只是没落盘的路当成死路。封顶 0.1 只降权，不判死。

_EVIDENCE_EXTS = (".txt", ".log", ".json", ".html", ".out", ".cap",
                  ".png", ".jpg", ".md", ".csv", ".xml")


def _as_evidence_path(ev: str) -> str:
    """判断 evidence 是不是一个路径（而不是一句描述）。"""
    if not ev or len(ev) > 300 or "\n" in ev:
        return ""
    ev = ev.strip()
    if " " in ev:                 # 带空格的多半是描述句
        return ""
    low = ev.lower()
    if "/" not in ev and "\\" not in ev and not low.endswith(_EVIDENCE_EXTS):
        return ""
    return ev


def _check_evidence_file(path: str, since: float) -> Tuple[bool, str]:
    """物证校验：文件在、非空、且是本次任务期间产生的。"""
    try:
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = Path.cwd() / p
        p = p.resolve()
    except (OSError, ValueError) as e:
        return False, f"证据路径无效（{type(e).__name__}）"
    # 只接受工作目录与系统临时目录下的文件，避免把系统文件当成自己的产出。
    # 用 gettempdir() 而不是硬编码 /tmp：macOS 的临时目录在 /var/folders 下。
    cwd = Path.cwd().resolve()
    tmps = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
    inside = cwd in p.parents or p == cwd
    if not inside and not any(t in p.parents for t in tmps):
        return False, "证据文件必须在工作目录或临时目录下"
    if not p.exists():
        return False, "证据文件不存在"
    if not p.is_file():
        return False, "证据不是普通文件"
    try:
        st = p.stat()
    except OSError:
        return False, "证据文件不可读"
    if st.st_size <= 0:
        return False, "证据文件为空"
    # 5 秒容差：文件系统与进程时钟不完全一致，且 worker 可能在本批开始瞬间落盘
    if st.st_mtime < since - 5:
        return False, "证据文件早于本次任务（引用旧文件）"
    return True, "ok"


def _validate_evidence(parsed: Dict, since: float) -> Dict:
    """就地校验并修正分数，返回 parsed。"""
    score = float(parsed.get("score") or 0.0)
    ev = (parsed.get("evidence") or "").strip()

    if not parsed.get("ok") and score > 0:
        parsed["score"] = 0.0
        parsed["evidence_note"] = "ok=false 但给了分，已归零"
        return parsed

    path = _as_evidence_path(ev)
    if path:
        ok, why = _check_evidence_file(path, since)
        if not ok:
            parsed["score"] = 0.0
            parsed["evidence_note"] = why
            return parsed
        parsed["evidence_verified"] = True
        return parsed

    parsed["score"] = min(score, 0.1)
    parsed["evidence_note"] = ("证据是文本片段，无法核验" if ev
                               else "没有提供 evidence")
    return parsed


_FLAG_RE = re.compile(
    r"[A-Za-z0-9_]{0,12}\{(?:[A-Za-z0-9_!@#$%^&*.\-]{6,120})\}")


def _snapshot_tmp(root: str = "/tmp", depth: int = 2) -> Dict[str, float]:
    """记录 /tmp 下文件的 mtime 快照，用于事后判断「哪些是本批新写的」。

    为什么需要快照：worker 的产出目录由它自己决定（实测里它写过 /tmp/ev、
    /tmp/evx、/tmp/recon 三个不同的地方），代码没法预先知道。只能事后对比
    文件时间，把这一批真正产生的东西捞出来。
    """
    out: Dict[str, float] = {}
    base = Path(root)
    try:
        paths = list(base.iterdir())
    except Exception:
        return out
    for p in paths:
        try:
            if p.is_file():
                out[str(p)] = p.stat().st_mtime
            elif p.is_dir() and depth > 1:
                for c in list(p.iterdir())[:400]:
                    if c.is_file():
                        out[str(c)] = c.stat().st_mtime
        except Exception:
            continue
    return out


def _salvage_evidence(before: Dict[str, float], since: float) -> Optional[Dict]:
    """JSON 解析失败时，从这一批新写的证据文件里把成果捡回来。

    为什么必须有这一步：实测里有个体已经确认了可复现的 LFI（连续 3 次读到
    /etc/passwd），但它把结论写成了 markdown，没输出 JSON —— 于是 score=0，
    树把它记成死路，整组在侦察阶段反复打转。**成功被当成失败，还污染了
    后续搜索**。判定层不该因为格式问题丢掉真实存在的证据。

    返回 None 表示这一批确实什么都没产出。
    """
    newest = None
    fresh = []
    for path in _snapshot_tmp():
        try:
            st = Path(path).stat()
        except Exception:
            continue
        if st.st_mtime < since - 5:
            continue
        if path in before and abs(before[path] - st.st_mtime) < 1e-6:
            continue
        if st.st_size < 24:
            continue
        fresh.append((st.st_mtime, path, st.st_size))
    if not fresh:
        return None
    fresh.sort(reverse=True)
    _ts, newest, _size = fresh[0]

    # 在这批新文件里找 flag
    flag = ""
    for _ts, path, size in fresh:
        if size > 4 * 1024 * 1024:
            continue
        try:
            text = Path(path).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        m = _FLAG_RE.search(text)
        if m:
            flag = m.group(0)
            newest = path
            break

    try:
        body = Path(newest).read_text(encoding="utf-8", errors="ignore")
    except Exception:
        body = ""
    return {
        "path": newest,
        "flag": flag,
        "text": body[:400],
        "files": len(fresh),
    }


def _claim_task_text(group: Group) -> str:
    """下发给个体的任务：把整棵攻击树摊开，由它自己挑一个状态往下走。

    这里刻意不指定「打哪个节点」：树是共享日志，选哪个由模型判断 ——
    权重、失败原因、证据都在树里摊开着，它比代码更清楚哪条路值得跟。
    代码只负责把树渲染完整、把结果收回归位。

    不设墙钟预算：这批多久由它自己的迭代上限决定，没有「还剩多少秒」这回事。
    """
    tree_text = render_tree_for_worker(group)
    return f"""## 目标
{group.goal}

## 当前攻击树

每个节点是一次尝试（成功或失败）。`w=` 是这条路还值不值得再试：
1 表示没试过或试通了，0.5 表示失败过一次（值得换输入再试），0 表示失败两次
（保留在树上供参考，通常不必再试）。行首的 `n...` 是节点 id。

```
{tree_text}
```

## 本批工作方式

1. **从上面这棵树里挑一个节点**：选你觉得最有希望、或信息最全的那个状态；
   权重高的优先，但如果你看到某条失败记录换个条件就能通，也可以回去接它
2. 从那个状态出发，自己决定试**哪些**方向（一到三个都行），一条条试完
3. 证据落盘，然后交回结果，**在 JSON 里写清你选的是哪个 node_id**

没有谁指定你该打哪，也没有人会替你挑 —— 你看得比代码清楚。

## 输出格式（必须严格遵守）

只输出一个 JSON 对象：

```json
{{
  "node_id": "你选中的节点 id（就是树里行首那个 n...，原样抄）",
  "mark": "如果这一步拿到了目标，填它的简短 id（没拿到留空）",
  "attempts": [
    {{
      "action": "试了什么（动作原文，能照着重放）",
      "basis": "为什么试这个（版本、报错、目录、指纹、线索）",
      "outcome": "success 或 failed",
      "result": "观察到什么；失败时写清为什么不行（报错原文、状态码）",
      "state": "成功时填：确立了新状态（已控什么、已获什么）",
      "score": 0.4,
      "evidence": "证据文件路径（必须真实存在）",
      "kind": "recon | hypothesis | access | privilege | target | verified"
    }}
  ]
}}
```

每条尝试都会成为你选中节点下的一个子节点。失败的也要写，并写清原因 ——
后来的人靠它判断换个条件是否值得再试。
"""


def _unwrap_delegate(raw: str) -> tuple:
    """拆 delegate() 的返回包装，拿到 worker 的真实输出。

    delegate 成功与失败都返回 JSON 包装：
        {"status": "completed", "result": "<worker 原文>", "iterations": 12, ...}
    树需要的是 result 里的东西；包装本身交给树去解析会把 status/iterations
    当成 worker 的字段，导致永远 0 分。

    Returns:
        (worker_text, meta) —— meta 记录 status/iterations/limit_hit 等，
        便于诊断「worker 是没做出来还是被截断了」。
    """
    text = raw or ""
    meta = {}
    try:
        wrapper = json.loads(text)
    except Exception:
        # 不是 JSON：某些路径（如校验失败）会返回别的形状，原样当文本用
        return text, {"unwrapped": False}
    if not isinstance(wrapper, dict):
        return text, {"unwrapped": False}

    # 只有真正的 delegate 包装才解包：它一定带 task_id（成功与失败路径都有）。
    # worker 自己交回的 JSON 不会有这个字段，必须原样交给解析器，
    # 否则会把 worker 的 {"score": 1.0} 当成包装、取 result 得空 → 误判 0 分。
    if "task_id" not in wrapper:
        return text, {"unwrapped": False}

    meta = {
        "unwrapped": True,
        "status": wrapper.get("status"),
        "iterations": wrapper.get("iterations"),
        "limit_hit": wrapper.get("limit_hit"),
        "stopped": wrapper.get("stopped"),
        "stop_reason": wrapper.get("stop_reason"),
        "error": wrapper.get("error"),
    }
    result = wrapper.get("result")
    if result is None:
        # 没有 result 字段：任务失败/被取消，把错误信息当输出，让上层记 0 分
        return "", meta
    return str(result), meta


def attack_start(goal: str, group_id: str = None, worker_count: int = 2,
               max_parallel: int = DEFAULT_PARALLEL,
               max_iterations: int = 100, ucb_c: float = 1.2,
               done_at: float = 1.0,
               fail_prune: int = DEFAULT_FAIL_PRUNE,
               marks_required: int = 1, mark_hint: str = "") -> str:
    """建组：独立 worker 组 + 独立攻击树 + 独立黑板。

    内部函数，不注册为工具。对外只暴露 attack_solve / attack_solve_batch ——
    它们负责把组跑到结束。若把建组单独暴露给模型，模型会停在建组就返回，
    或者自己反复调 attack_step 把代码的循环搬进对话，这正是要避免的。
    """
    base = get_leader()
    if base is None:
        return _err("Team 模式未启动：攻击树需要一个已初始化的 TeamLeader 作为模板")

    gid = group_id or ("g" + uuid.uuid4().hex[:6])
    if not _SAFE_NAME.match(gid):
        return _err(f"group_id 只能包含字母数字下划线横线且不超过32字符：{gid!r}")
    if get_group(gid) is not None:
        return _err(f"group '{gid}' 已存在，请换一个 group_id 或先 attack_stop")

    try:
        count = max(1, min(8, int(worker_count)))
        iters = max(10, min(200, int(max_iterations)))
        parallel = max(1, min(int(max_parallel), count))
        prune_at = max(1, min(5, int(fail_prune)))
    except (TypeError, ValueError):
        return _err("worker_count / max_parallel / max_iterations / fail_prune 必须是数字")

    # 独立 TeamLeader：model_client / config 从模板继承，但树与黑板各自独立
    leader = TeamLeader(base.model_client, base.config)
    group = Group(gid, goal, leader, c=float(ucb_c), done_at=float(done_at),
                  max_parallel=parallel, squad=gid)
    group.fail_prune = prune_at
    # 多目标：要拿几个、一个目标算什么，都由调用方定义。
    # marks_required=1 时行为与之前完全一致（达标即收工）。
    try:
        group.marks_required = max(1, min(50, int(marks_required)))
    except (TypeError, ValueError):
        group.marks_required = 1
    group.mark_hint = str(mark_hint or "").strip()[:200]

    # 队里只有一种身份：执行者。全部同质，没有阶段角色，也没有验证者。
    #
    # 分工交给树 —— 打哪个状态由 worker 自己从树里挑，比「你是谁」精确
    # （角色挡不住同一个状态被两个人各试一遍，树上的记录能）。
    #
    # 成果是否真的成立不做队内二次复核：拿到 flag 直接提交平台，以平台
    # 反馈为准。队内再造一个复核角色只会白占一个并发槽。
    try:
        for i in range(count):
            wid = f"{gid}_w{i + 1}"
            leader.add_worker(
                worker_id=wid,
                system_prompt=ATTACK_WORKER_PROMPT,
                whitelist=set(ATTACK_EXECUTOR_WHITELIST),
                max_iterations=iters,
                # 轮次将尽时每轮注入一次提醒，语气逐次加重：只提醒一次时
                # 模型会看见但不理，继续调工具直到被截断（整轮结果全丢）。
                # 提前 10 轮开始，max_iterations=100 时即第 90 轮。
                wrapup_hint=attack_wrapup_hint,
                wrapup_margin=10,
                # squad = gid：组内所有个体同队，因此彼此能读到黑板上的
                # progress / deadend。这是「信息交换」的通道，
                # 没有它，多个个体只是各跑各的，谈不上群体。
                squad=gid,
            )
            group.worker_ids.append(wid)
    except ValueError as e:
        leader.shutdown()
        return _err(f"创建 worker 失败：{e}")

    # 旧的「多人判死」阈值已退役：节点的首次失败记权重 0.5、第二次归零，
    # 由权重本身表达「这条路还值不值得再试」。fail_prune 参数保留仅为兼容。

    put_group(group)
    return json.dumps({
        "ok": True,
        "group": gid,
        "goal": goal,
        "workers": group.worker_ids,
        "squad": group.squad,
        "max_parallel": group.max_parallel,
        "fail_prune": group.fail_prune,
        "tree_root": group.tree.root_id,
        "tree_file": write_tree_file(group),
        "hint": (
            "调用 attack_solve(group_id) 逐步推进；每个 step 挑一批可探索节点并行派活。"
            "同队个体共享黑板，每条尝试都会挂成该状态下的子节点。"
        ),
    }, ensure_ascii=False)


def attack_step(group_id: str, parallel: int = None) -> str:
    """推进一批：选点 → 并行派单 → 解析 → 每条尝试挂成子节点。

    内部函数，不注册为工具。由 _drive_group 在代码里循环调用；
    直接暴露给模型会让它逐步触发，等于把代码的循环搬进对话。
    """
    group = get_group(group_id)
    if group is None:
        return _err(f"group '{group_id}' 不存在，先调 attack_start")
    if group.finished:
        return json.dumps({
            "ok": True, "finished": True, "reason": group.stop_reason,
            "stats": group.stats(),
        }, ensure_ascii=False)

    with group.lock:
        if getattr(group, "_stepping", False):
            return _err(f"group '{group_id}' 正在执行上一步，请等待其返回")
        group._stepping = True

    try:
        return _step_locked(group, group_id, parallel)
    finally:
        with group.lock:
            group._stepping = False
            group.in_flight.clear()


def _assign_workers(group: Group, k: int) -> List[str]:
    """决定这一批谁上场：按战绩排序，新人优先被采样一次。

    不区分身份 —— 队里全都是同质执行者，谁上都是一样的活。
    """
    return group.pick_workers(k)


def _build_round_items(group: Group, assign: List[str]) -> List[Dict[str, str]]:
    """给这批上场的个体各自下发任务文本：整棵树，自己挑节点。

    不预置动作 —— 代码不替模型决定打哪里。
    """
    items: List[Dict[str, str]] = []
    for wid in assign:
        content = _claim_task_text(group)
        items.append({"content": content, "worker_id": wid})
        with group.lock:
            group.in_flight[f"round:{wid}"] = wid
    return items


def _parse_rec(rec: Dict) -> Dict:
    """把 delegate 的返回包装拆成 worker 的结构化结果。"""
    text, meta = _unwrap_delegate(rec.get("result"))
    parsed = parse_worker_result(text)
    parsed["_exec"] = meta
    parsed["_worker"] = rec.get("worker_id")
    if rec.get("error"):
        parsed["parse_error"] = parsed.get("parse_error") or rec.get("error")
    return parsed


def _run_round(group: Group, items: List[Dict], batch_started: float):
    """并行派发并即时解析。

    返回 (records, parsed_by_worker, 是否已广播 stop)。
    达标判断在这里做，因为它必须「一完成就判断」—— 等整批收齐，
    其余队友早已各自跑满 max_iterations。
    """
    parsed_by_worker: Dict[str, Dict] = {}
    stop_fired = {"v": False}

    def _on_result(rec: Dict) -> None:
        parsed = _parse_rec(rec)
        parsed_by_worker[rec.get("worker_id")] = parsed
        score = float(parsed.get("score") or 0.0)
        # 早停也必须过证据校验：否则一个幻觉的 1.0 会把全队叫停
        if score > 0:
            score = float(_validate_evidence(
                dict(parsed), batch_started)["score"] or 0.0)
        if score >= group.done_at and not stop_fired["v"] \
                and group.marks_required <= 1:
            # 多目标模式下不广播 stop：一个分支拿到一个目标，不代表剩下
            # 的目标不用拿了，叫停会让队友把在途成果一起丢掉。
            stop_fired["v"] = True
            try:
                # leader 写 stop 且 target=队名 → 只有本组个体收到，
                # 不误伤主 team 或其他组。task_id 为 None 表示全局水位，
                # 因此不受各任务 delegation 基线限制。
                group.leader.post_message(
                    sender="leader",
                    text=f"目标已达成（{score}）：{parsed.get('evidence') or '见黑板'}",
                    kind="stop",
                    target=group.squad,
                )
            except Exception:
                pass

    records = group.leader.delegate_scope_batch(
        items, group.scope_id, timeout=_NO_TIMEOUT,
        stop_scope="delegation", on_result=_on_result,
    )

    # 没走 on_result 的记录（入队失败 / 被取消）补解析，保证每个个体都有结论
    for rec in records:
        wid = rec.get("worker_id")
        if wid not in parsed_by_worker:
            parsed_by_worker[wid] = _parse_rec(rec)

    return records, parsed_by_worker, stop_fired["v"]


def _resolve_claim(group: Group, wid: str, parsed: Dict):
    """把一条结果归位到它该挂的父节点。

    只认一个来源：worker 交回的 node_id —— 它自己挑的父状态（树是共享
    日志，选哪个由它判断，不是代码派的）。为空或不存在于树上都算没交，
    这一批就归不了位。

    返回 (node, 失败原因)。node 非空即可建节点。
    """
    node_id = str(parsed.get("node_id") or "").strip()
    if not node_id:
        return None, "no_node_id"
    node = group.tree.get(node_id)
    if node is None:
        return None, "node_unknown"
    return node, ""


def _settle_one(group: Group, rec: Dict, parsed: Dict,
                batch_started: float, tags: Optional[Dict[str, str]] = None,
                tmp_before: Optional[Dict[str, float]] = None) -> Dict:
    """一条结果的归宿：跳过 或 建节点。所有分支都返回同一个形状的 dict。"""
    wid = rec.get("worker_id")
    # 失败也把终态摊出来：主 Agent 要能分辨「它没做出来」和「它打满轮次
    # 被截断了」—— 后者该调大 max_iterations，前者该换方向。
    exec_meta = parsed.get("_exec") or {}
    skipped: Dict = {
        "worker": wid, "skipped": True,
        "limit_hit": bool(exec_meta.get("limit_hit")),
        "iterations": exec_meta.get("iterations"),
        "status": exec_meta.get("status"),
    }

    node, why = _resolve_claim(group, wid, parsed)
    if node is None:
        skipped.update({
            "reason": why,
            "parse_error": parsed.get("parse_error"),
            "raw_tail": None if parsed.get("ok") else str(
                rec.get("result") or "")[-400:],
        })
        return skipped

    score = float(parsed.get("score") or 0.0)

    # 异常结束个体的保底：它可能已经把证据写到黑板上了，只是最终 JSON
    # 因为到点没来得及返回。判 0 分会把真实走过的路记成失败，还会让它的
    # 权重降一档，等于冤枉一次。
    if score <= 0.0 and not parsed.get("ok"):
        tid = rec.get("task_id")
        if tid:
            try:
                msgs = group.leader.mailbox.scope_records(
                    tid, squad=group.squad,
                    kinds={"progress", "conclusion"})
            except Exception:
                msgs = []
            if msgs:
                last = msgs[-1]
                parsed["score"] = 0.15
                parsed["state"] = last.text[:400]
                parsed["evidence"] = (
                    parsed.get("evidence") or f"mailbox:seq{last.seq}")
                parsed["rescued"] = True
                score = 0.15

    # 格式失败但活干成了的保底：worker 把结论写成了 markdown 而非 JSON，
    # 解析失败 → 0 分 → 树记成死路。实测里个体已经拿到可复现的 LFI，
    # 却因此被判 0，整组在侦察阶段反复打转。
    #
    # 这里不猜它的意图，只做一件事：看这一批它在磁盘上真正写出了什么。
    # 有 flag 就按拿到 flag 记（仍需外部平台确认），有证据文件就按「探明了
    # 某个点」记 0.3 —— 证据在，就不该判成什么都没发生。
    if score <= 0.0 and parsed.get("parse_error"):
        salv = _salvage_evidence(tmp_before or {}, batch_started)
        if salv:
            parsed["evidence"] = salv["path"]
            parsed["rescued"] = True
            parsed["salvaged"] = salv["files"]
            if salv["flag"]:
                parsed["score"] = 1.0
                parsed["ok"] = True
                parsed["mark"] = salv["flag"]
                parsed["type"] = "access"        # 仍需外部平台确认
                parsed["state"] = (f"从证据文件捡回 flag {salv['flag']}；"
                                   f"{salv['text'][:200]}")
            else:
                parsed["score"] = 0.3
                parsed["ok"] = True
                parsed["type"] = "hypothesis"
                parsed["state"] = (f"JSON 格式失败，但从 {salv['files']} 个新证据"
                                   f"文件捞回产出：{salv['text'][:200]}")
            score = float(parsed["score"])

    # 执行失败（worker 崩溃 / 被取消）：不建节点，留给下一批重试。
    # 建一个 0 分空节点等于把没跑完的链记成失败，而且它没有证据可核验。
    #
    # 这里不再有「超时」这一种：批与批之间没有墙钟预算，一批只会因为
    # worker 自己的迭代上限或异常而提前结束。
    if rec.get("error") and not parsed.get("rescued"):
        skipped.update({"reason": "exec_error",
                        "error": str(rec.get("error"))[:200]})
        return skipped

    if not parsed.get("rescued"):
        parsed = _validate_evidence(parsed, batch_started)
        score = float(parsed.get("score") or 0.0)
        # 新格式把证据放在每条尝试里，顶层 evidence 可能是空的。取第一条
        # 成功尝试的证据回填顶层 —— 否则 mark 校验永远拿不到可核验文件，
        # 单兵场景签发不出 verified，整组无法收工。
        if (not (parsed.get("evidence") or "").strip()
                and parsed.get("attempts")):
            for att in parsed["attempts"]:
                if att.get("outcome") == "success" and att.get("evidence"):
                    parsed["evidence"] = att["evidence"]
                    break
            if (parsed.get("evidence") or "").strip():
                parsed = _validate_evidence(parsed, batch_started)
                score = float(parsed.get("score") or 0.0)

    # 目标标记：worker 报的 mark 直接收，前提是证据文件真实存在（代码校验
    # 过路径、非空、本批产生）。真伪由外部判定 —— 拿到 flag 直接提交平台，
    # 平台给反馈，队内不再做二次复核。
    mark = (parsed.get("mark") or "").strip()
    mark_new = False
    if mark and parsed.get("evidence_verified"):
        mark_new = group.record_mark(mark, parsed.get("evidence") or "")

    # 顶层信息素类型：worker 显式声明 > 文本推断。
    # 多条尝试时各自推断，顶层这份只作单条情形的兜底与 verified 修正。
    action = parsed.get("action") or "未命名动作"
    ptype = (parsed.get("type") if parsed.get("type") in PHEROMONES else "")
    ptype = ptype or derive_pheromone(action, node.kind or "", default="recon")
    # 分数 >= 0.6 的语义就是「拿到初始访问」，类型至少是 access。
    if score >= 0.6 and ptype in ("recon", "hypothesis", "deadend"):
        parsed["type_corrected_from"] = ptype
        ptype = "access"
    # 报了 mark 就记成 verified（谁报谁负责，外部平台兜底）。
    if mark and mark_new:
        ptype = "verified"

    # 尝试列表：新格式直接用；旧格式（单 action + deadend）转成对应的尝试。
    #
    # 每条尝试都会在 node 下建一个子节点。成功节点是新的扩展基点，
    # 失败节点保留 result（为什么不行），后来的人据此判断换什么条件值得再试。
    attempts = list(parsed.get("attempts") or [])
    if not attempts:
        legacy_action = parsed.get("action") or "未命名动作"
        attempts.append({
            "action": legacy_action,
            "basis": "",
            "state": parsed.get("state") or "",
            "result": parsed.get("state") or "" if score <= 0.05 else "",
            "outcome": "success" if score > 0.05 else "failed",
            "score": score,
            "evidence": parsed.get("evidence") or "",
            "kind": "",
        })
        for dead in (parsed.get("deadend") or []):
            head, _, tail = str(dead).partition("||")
            attempts.append({
                "action": head.strip() or str(dead)[:120],
                "basis": "",
                "state": "",
                "result": tail.strip(),
                "outcome": "failed",
                "score": 0.0,
                "evidence": "",
                "kind": "",
            })

    children: List[Dict] = []
    best_score = 0.0
    primary_child = None
    for index, att in enumerate(attempts):
        # 逐条过证据闸：声称成功却拿不出可核验文件的，降级为失败。
        probe = _validate_evidence(
            {"ok": att["outcome"] == "success",
             "score": att["score"],
             "evidence": att["evidence"]}, batch_started)
        att_score = float(probe.get("score") or 0.0)
        outcome = att["outcome"]
        if outcome == "success" and att_score <= 0.05:
            outcome = "failed"
        # 信息素类型：attempt 自己声明的优先；单条时沿用顶层的（含 verified 修正）
        att_kind = att.get("kind") or ""
        if not att_kind:
            att_kind = ptype if len(attempts) == 1 else derive_pheromone(
                att["action"], node.kind or "", default="recon")
        # 报了 mark 时顶层 ptype 已升级为 verified；
        # 这条尝试的 kind 要跟着升级，否则整组达不成目标。
        if len(attempts) == 1 and ptype == "verified":
            att_kind = "verified"
        child = group.tree.expand(
            node, att["action"],
            basis=att.get("basis") or "",
            state=att.get("state") or "",
            result=att.get("result") or "",
            outcome=outcome, score=att_score,
            evidence=att.get("evidence") or "",
            worker_id=wid, kind=att_kind)
        group.tree.backpropagate(child, att_score)
        # 每条尝试都发一条信息素：失败的发 deadend（半衰期无穷），
        # 成功的按产出类型发，权重就是它的得分。
        group.emit(
            ptype="deadend" if outcome == "failed" else child.kind,
            weight=0.0 if outcome == "failed" else att_score,
            text=(att.get("result") or att.get("state") or att["action"]),
            action=att["action"], node_id=child.id, sender=wid)
        children.append({
            "node": child.id,
            "action": att["action"],
            "outcome": child.outcome,
            "weight": child.weight,
            "score": round(att_score, 2),
            "evidence_note": probe.get("evidence_note"),
        })
        if att_score > best_score:
            best_score, primary_child = att_score, child

    if primary_child is None:
        primary_child = children and group.tree.get(children[0]["node"]) or node

    group.record_worker(wid, best_score)
    group.in_flight.pop(f"round:{wid}", None)

    return {
        "node": primary_child.id if primary_child is not None else node.id,
        "parent": node.id,
        "worker": wid,
        "action": action,
        "kind": primary_child.kind if primary_child is not None else "",
        "state": (primary_child.state[:300] if primary_child is not None else ""),
        "score": round(best_score, 2),
        "attempts": children,
        "parsed_ok": parsed.get("ok", False),
        "mark": mark,
        "mark_recorded": mark_new,
        "rescued": bool(parsed.get("rescued")),
        "violation": parsed.get("violation"),
        "score_capped_from": parsed.get("score_capped_from"),
        "evidence_note": parsed.get("evidence_note"),
        "evidence_verified": bool(parsed.get("evidence_verified")),
        "parse_error": parsed.get("parse_error"),
        "exec": parsed.get("_exec"),
        "raw_tail": None if parsed.get("ok") else str(
            rec.get("result") or "")[-800:],
    }



def _settle_round(group: Group, records: List[Dict],
                  parsed_by_worker: Dict[str, Dict],
                  batch_started: float,
                  tags: Optional[Dict[str, str]] = None,
                  tmp_before: Optional[Dict[str, float]] = None):
    """回填整批：逐条归位，返回 (结果清单, 是否达成目标)。"""
    results: List[Dict] = []
    any_goal = False
    for rec in records:
        wid = rec.get("worker_id")
        parsed = parsed_by_worker.get(wid) or {}
        out = _settle_one(group, rec, parsed, batch_started, tags=tags,
                          tmp_before=tmp_before)
        results.append(out)
        # 达成只认 verified：worker 报 mark 且证据文件通过代码校验。
        # 真伪由外部平台判定，队内不设二次复核。
        if out.get("kind") == "verified" and out.get("score", -1) >= group.done_at:
            any_goal = True
    return results, any_goal


def _fold_deadends(group: Group) -> List[Dict]:
    """把队友写在黑板上的 deadend 并入树。

    黑板 deadend 只有「动作 || 原因」，没有父状态信息，因此挂到根节点下 ——
    它保住的是「试过、为什么不行」这条记录，位置精度以 worker 自己返回的
    attempts 为准（那条路径上建的是准确父节点的子节点）。

    同一动作重复上报会走 retry，权重按次数降档，正好符合「失败多次价值递减」。
    """
    feedback: List[Dict] = []
    try:
        recs = group.leader.mailbox.scope_records(
            group.scope_id, squad=group.squad, kinds={"deadend"})
        root = group.tree.get(group.tree.root_id)
        if root is None:
            return feedback
        for m in recs:
            head, _, tail = str(m.text).partition("||")
            action = head.strip()
            if not action:
                continue
            child = group.tree.expand(
                root, action, result=tail.strip(), outcome="failed",
                worker_id=m.sender)
            feedback.append({"node": child.id, "by": m.sender,
                             "text": m.text[:120]})
    except Exception:
        pass
    return feedback


def _finalize_round(group: Group, results: List[Dict], any_goal: bool,
                    pruned: List[str]) -> None:
    """判定本组是否收工。"""
    # 多目标：只认「拿全 N 个」，单点高分不能收工 —— 否则拿到第一个
    # 就把剩下的目标全放弃了。
    if group.marks_required > 1:
        if group.marks_done():
            group.finished = True
            group.stop_reason = (
                f"目标拿全（{len(group.marks)}/{group.marks_required}）")
            return
    elif any_goal or group.marks_done():
        group.finished = True
        top = max((r.get("score", 0.0) for r in results), default=0.0)
        group.stop_reason = (f"达成目标（本批最高 {top}）" if any_goal
                             else "拿到目标标记")
        return

    # 整批都没交回合法结果：不代劳，但也不能无限空转。
    # 判据是「没人交出可归位的 node_id」——模型自选节点后，这是它没在干活的
    # 唯一信号。
    all_skipped = bool(results) and all(r.get("skipped") for r in results)
    group.no_progress_streak = (group.no_progress_streak + 1
                                if all_skipped else 0)
    if group.no_progress_streak >= 2:
        group.finished = True
        group.stop_reason = "连续两批无人交出可归位的 node_id（未按格式回传）"
        return

    if not group.tree.has_open_branches():
        group.finished = True
        group.stop_reason = ("所有链已走到底" if not pruned
                             else "剩余链已全部剪枝")


def _step_locked(group: Group, group_id: str,
                 parallel: Optional[int]) -> str:
    """attack_step 的主体（调用前已置 _stepping）。

    一步 = 判定 → 派发 → 执行 → 结算。选哪个节点打由 worker 自己决定，
    代码这里只做两件事：挑谁上场、把树渲染给它。
    """
    # 1. 本批宽度
    try:
        k = int(parallel) if parallel is not None else group.max_parallel
    except (TypeError, ValueError):
        return _err("parallel 必须是数字")
    k = max(1, min(k, len(group.worker_ids) or 1))

    # 2. 判空：树上一个可探索节点都没有 → 真没得做了
    with group.lock:
        open_branches = group.tree.has_open_branches()
    if not open_branches:
        with group.lock:
            group.finished = True
            group.stop_reason = "所有链已走到底"
        return json.dumps({
            "ok": True, "finished": True,
            "reason": group.stop_reason,
            "stats": group.stats(),
        }, ensure_ascii=False)

    batch_started = time.time()
    # 记一份 /tmp 快照：JSON 解析失败时靠它判断这一批到底产出了什么
    tmp_before = _snapshot_tmp()

    # 3. 决定谁上场（按战绩）。
    assign = _assign_workers(group, k)
    if not assign:
        return _err("本组没有可用 worker")

    # 4. 派发任务并执行（每个人拿到的是整棵树）
    items = _build_round_items(group, assign)
    records, parsed_by_worker, stop_sent = _run_round(
        group, items, batch_started)

    # 5. 结算（会往信息素板写新的信息素）
    with group.lock:
        group.paused = False
        group.pause_reason = ""
        results, any_goal = _settle_round(
            group, records, parsed_by_worker, batch_started,
            tmp_before=tmp_before)
        group.step_count += 1
        feedback = _fold_deadends(group)
        pruned: List[str] = []
        _finalize_round(group, results, any_goal, pruned)
        stats = group.stats()
        board = group.board_snapshot(8)

    # 落盘必须在锁外：tree_to_markdown 自己要拿 group.lock，而它是不可重入的
    tree_file = write_tree_file(group)

    return json.dumps({
        "ok": True,
        "group": group_id,
        "batch": len(records),
        "assigned": len(assign),
        "results": results,
        "deadend_feedback": feedback,
        "pruned": pruned,
        "stop_sent": stop_sent,
        "board": board,
        "finished": group.finished,
        "stop_reason": group.stop_reason,
        "stats": stats,
        "tree_file": tree_file,
    }, ensure_ascii=False)


# 自主驱动：主 Agent 只拉起一次，组内自己跑到底
def _group_summary(group: Group) -> Dict:
    """给主 Agent 看的单组结论（不含节点明细，避免撑爆上下文）。"""
    path = [
        {"action": n.action, "state": n.state[:160],
         "score": round(n.self_score, 2), "evidence": n.evidence}
        for n in group.tree.best_path()
    ]
    best = path[-1]["score"] if path else 0.0
    return {
        "group": group.gid,
        "goal": group.goal,
        "finished": group.finished,
        "stop_reason": group.stop_reason,
        "paused": group.paused,
        "pause_reason": group.pause_reason,
        # 可以带同一个 group_id 再调一次 attack_solve 接着跑
        "resumable": (not group.finished) and bool(group.worker_ids),
        "marks": {
            "required": group.marks_required,
            "got": len(group.marks),
            "items": list(group.marks.values()),
            "done": group.marks_done(),
        },
        "steps": group.step_count,
        "best_score": best,
        "best_path": path,
        "stats": group.stats()["tree"],
        "workers": group.stats()["workers"],
        # 完整攻击树已落盘为 Markdown，这里是它的路径。
        # 主 Agent 不需要读全文，把这个路径转给人或后来的 agent 即可。
        "tree_file": write_tree_file(group),
    }


def _drive_group(gid: str, max_steps: int) -> Dict:
    """把一个组推进到「本轮该停的地方」，全程在代码里推进。

    终止条件分两类，语义完全不同：
    - finished：真的没得做了（达标 / 树无分支 / 连续无人交出 node_id），不可续
    - paused：本次调用的批数用完，树与黑板都还在，带同一个
      group_id 再调一次 attack_solve 就能接着跑

    max_steps 是「本次调用最多推进几批」，不是组的累计批数 —— 否则续跑
    时第一步就会因为历史步数超限而立刻停。

    这里没有任何时间预算：一批多久由 worker 的迭代上限（max_iterations）
    决定，轮次用尽它自己会结束。用墙钟时间去掐会在成果来不及落盘时把整批
    丢掉（worker 试过的东西全都不进树）。
    """
    errors: List[str] = []
    start = get_group(gid)
    if start is None:
        return {"group": gid, "error": "组已不存在", "finished": False}
    base_step = start.step_count

    while True:
        group = get_group(gid)
        if group is None:
            return {"group": gid, "error": "组已不存在", "finished": False}
        if group.finished:
            break
        if group.step_count - base_step >= max_steps:
            with group.lock:
                group.paused = True
                group.pause_reason = f"本次调用已推进 {max_steps} 批"
            break

        raw = attack_step(gid)
        try:
            r = json.loads(raw)
        except Exception:
            errors.append(f"步骤返回不是 JSON: {raw[:200]}")
            break
        if not r.get("ok"):
            errors.append(str(r.get("error")))
            break
        if r.get("finished"):
            break

    group = get_group(gid)
    if group is None:
        return {"group": gid, "error": "组已不存在", "finished": False}
    out = _group_summary(group)
    if errors:
        out["errors"] = errors[:5]
    return out


def _drive_auto(gid: str, max_steps: int, auto_continue: bool) -> Dict:
    """把组推进到「真的没得做」。

    auto_continue=False 时就是一次 _drive_group（跑完本轮就交回）；
    True 时遇到 paused 自动再进一轮，直到 finished / 出错。

    批数耗尽只是 paused，不写任何持久副作用，所以反复进入是安全的。
    """
    rounds = 0
    out: Dict = {"group": gid}
    while True:
        out = _drive_group(gid, max_steps)
        rounds += 1
        if not auto_continue or out.get("finished") or out.get("error"):
            break
        if rounds >= 200:
            out["error"] = "自动续跑超过 200 轮，已停止"
            break
    out["rounds"] = rounds
    return out


@register_tool(
    name="attack_solve",
    description=(
        "【此工具为渗透测试设计，非渗透测试不必使用】\n"
        "拉起一个渗透小分队，推进到本轮该停的地方（达标 / 批数用完 / 无路可走）。\n"
        "没有任何墙钟时间预算：一批跑多久由个体的迭代上限（max_iterations，默认 100 "
        "轮）决定，轮次用尽它自己收尾。\n"
        "每批把整棵攻击树渲染给每个 worker，由它们自己挑节点往下打；"
        "代码只负责挑谁上场、把结果挂回树上、判定收敛。\n"
        "树上的每个节点都是一次尝试（成功或失败，带权重与原因），后来者可据此接手。\n"
        "预算用完只是 paused，返回 resumable=true：带同一个 group_id 再调一次就接着跑，"
        "树、尝试记录、证据都保留；finished=true 才是真的没得做了。\n"
        "auto_continue=true 时由代码自动续跑，一次调用直接跑到没得做或时间耗尽。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "要解决的问题/目标，写清验收条件"},
            "group_id": {"type": "string", "description": "组标识，不传自动生成"},
            "worker_count": {"type": "number", "description": "队内个体数，默认 2", "default": 2},
            "max_parallel": {"type": "number", "description": "一批同时展开几个分支，默认 2", "default": DEFAULT_PARALLEL},
            "max_steps": {"type": "number", "description": "本次调用最多推进几批，默认 10", "default": 10},
            "done_at": {"type": "number", "description": "单节点得分达到它即收工，默认 1.0", "default": 1.0},
            "max_iterations": {"type": "number", "description": "个体每次任务的迭代上限，默认 100", "default": 100},
            "auto_continue": {
                "type": "boolean",
                "description": ("true = 批数用完（paused）后自动接着推进，直到真的没得做"
                                "或触发自动续跑保护上限；全程无需再次调用。默认 false"),
                "default": False,
            },
            "marks_required": {
                "type": "number",
                "description": ("要拿到几个目标标记。>1 时只认「拿全」——单点高分不会收工。"
                                "默认 1（拿到一个即收工）"),
                "default": 1,
            },
            "mark_hint": {
                "type": "string",
                "description": ("一个 mark 算什么，例如「一条可用凭证」「一台机器的 root」"
                                "「一个 flag」。不填用默认说明"),
            },
        },
        "required": ["goal"],
    },
    parallel_safe=False,
    timeout=3600,
)
def attack_solve(goal: str, group_id: str = None, worker_count: int = 2,
               max_parallel: int = DEFAULT_PARALLEL, max_steps: int = 10,
               done_at: float = 1.0, max_iterations: int = 100,
               auto_continue: bool = False,
               marks_required: int = 1, mark_hint: str = "") -> str:
    try:
        steps = max(1, min(100, int(max_steps)))
    except (TypeError, ValueError):
        return _err("max_steps 必须是数字")

    # 续跑：同一个 group_id 还在，就接着推进原树，而不是新建一个。
    # 这是「方向对但预算用完」的出口 —— 上一轮的尝试记录、证据都还在，
    # 不需要从头再来。
    existing = get_group(group_id) if group_id else None
    if existing is not None:
        if existing.finished:
            return json.dumps({
                "ok": False, "group": group_id, "finished": True,
                "error": f"组已结束，不能续跑：{existing.stop_reason}",
                "stats": existing.stats(),
            }, ensure_ascii=False)
        try:
            out = _drive_auto(group_id, steps, auto_continue)
        except Exception as e:
            return _err(f"续跑失败：{type(e).__name__}: {e}")
        out["ok"] = not out.get("error")
        out["resumed"] = True
        return json.dumps(out, ensure_ascii=False)

    started = attack_start(goal=goal, group_id=group_id,
                         worker_count=worker_count, max_parallel=max_parallel,
                         max_iterations=max_iterations, done_at=done_at,
                         marks_required=marks_required, mark_hint=mark_hint)
    head = json.loads(started)
    if not head.get("ok"):
        return started
    gid = head["group"]

    try:
        out = _drive_auto(gid, steps, auto_continue)
    except Exception as e:
        attack_stop(gid)
        return _err(f"驱动小分队失败：{type(e).__name__}: {e}")

    out["ok"] = not out.get("error")
    return json.dumps(out, ensure_ascii=False)


@register_tool(
    name="attack_solve_batch",
    description=(
        "【此工具为渗透测试设计，非渗透测试不必使用】\n"
        "一次拉起多个群体智能小分队，各自解决一个问题，并行推进后汇总。\n"
        "每个小分队内含若干同质执行者，共享攻击树与黑板。\n"
        "主 Agent 只负责下发与汇总，不参与任何一支小队的内部决策。\n"
        "注意：同时运行的小队数 × 每队并发分支数 = 同时在跑的大模型请求数，"
        "队数多时要相应调小 worker_count / max_parallel。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "tasks": {
                "type": "array",
                "description": "任务列表，每项是一句话目标（或 {goal, group_id, worker_count} 对象）",
                "items": {"type": "string"},
            },
            "worker_count": {"type": "number", "description": "每队个体数，默认 2", "default": 2},
            "max_parallel": {"type": "number", "description": "每队一批并发分支数，默认 2", "default": DEFAULT_PARALLEL},
            "max_steps": {"type": "number", "description": "每队本次调用最多推进几批，默认 10", "default": 10},
            "done_at": {"type": "number", "description": "单节点得分达到它即收工，默认 1.0", "default": 1.0},
            "max_iterations": {"type": "number", "description": "个体每次任务的迭代上限，默认 100", "default": 100},
        },
        "required": ["tasks"],
    },
    parallel_safe=False,
    timeout=3600,
)
def attack_solve_batch(tasks, worker_count: int = 2,
                     max_parallel: int = DEFAULT_PARALLEL, max_steps: int = 10,
                     done_at: float = 1.0, max_iterations: int = 100) -> str:
    if not isinstance(tasks, list) or not tasks:
        return _err("tasks 必须是非空数组")

    try:
        steps = max(1, min(100, int(max_steps)))
    except (TypeError, ValueError):
        return _err("max_steps 必须是数字")

    # 先逐队建组。建组失败就跳过该队，不让一队拖垮整批。
    groups: List[Dict] = []
    failed: List[Dict] = []
    for i, item in enumerate(tasks):
        if isinstance(item, dict):
            goal = str(item.get("goal") or "").strip()
            gid = item.get("group_id")
            wc = item.get("worker_count", worker_count)
        else:
            goal = str(item or "").strip()
            gid = None
            wc = worker_count
        if not goal:
            failed.append({"index": i, "error": "目标为空"})
            continue
        head = json.loads(attack_start(
            goal=goal, group_id=gid, worker_count=wc,
            max_parallel=max_parallel, max_iterations=max_iterations,
            done_at=done_at))
        if not head.get("ok"):
            failed.append({"index": i, "goal": goal,
                           "error": head.get("error")})
            continue
        groups.append({"index": i, "gid": head["group"], "goal": goal})

    if not groups:
        return json.dumps({"ok": False, "error": "没有建成任何小队",
                           "failed": failed}, ensure_ascii=False)

    results: Dict[str, Dict] = {}

    def _worker(entry: Dict) -> None:
        try:
            results[entry["gid"]] = _drive_group(entry["gid"], steps)
        except Exception as e:
            results[entry["gid"]] = {
                "group": entry["gid"], "goal": entry["goal"],
                "error": f"{type(e).__name__}: {e}", "finished": False,
            }

    # 用 daemon 线程而不是 ThreadPoolExecutor：后者把 worker 注册进 atexit，
    # 若有某队卡在长工具里，进程退出时会被 join 住（CLI 卡住不退）。
    threads = []
    for entry in groups:
        th = threading.Thread(target=_worker, args=(entry,),
                              name=f"attack-drive-{entry['gid']}", daemon=True)
        th.start()
        threads.append(th)
    # 无上限 join：各队的时长由各自的轮次决定，这里等它们自然收尾。
    for th in threads:
        th.join()

    out_groups = []
    for entry in groups:
        rec = results.get(entry["gid"])
        if rec is None:
            group = get_group(entry["gid"])
            rec = _group_summary(group) if group else {
                "group": entry["gid"], "finished": False,
                "error": "驱动线程异常退出"}
        rec["index"] = entry["index"]
        out_groups.append(rec)

    out_groups.sort(key=lambda r: r.get("index", 0))
    return json.dumps({
        "ok": True,
        "count": len(out_groups),
        "groups": out_groups,
        "failed": failed,
    }, ensure_ascii=False)


@register_tool(
    name="attack_graph",
    description=(
        "【此工具为渗透测试设计，非渗透测试不必使用】\n"
        "查看本组共享的攻击图（群体搜索小队成员专用，只读）。\n"
        "返回整棵树：每个节点试了什么、成功还是失败、权重是多少、结果摘要，"
        "以及哪些方向还可以继续。\n"
        "什么时候该看：动手前（避免重演队友试过且写着不行的方向）、"
        "以及不确定自己在整体流程里处于什么位置时。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "description": "组标识，不传则按调用上下文推断"},
        },
    },
    parallel_safe=True,
)
def attack_graph(group_id: str = "") -> str:
    """把树渲染成人能读的攻击图，供 worker 判断「自己在整条链的哪一步」。

    与 attack_status 的区别：status 是给主 Agent 看的完整 JSON（含战绩、
    统计），信息量大但噪；这里只给 worker 决策需要的最小集 —— 树形结构、
    权重、结果摘要、还能往哪走。上下文是稀缺资源，图必须一眼能扫完。
    """
    ctx = get_call_context()
    labels = getattr(ctx, "labels", None) or {}
    gid = group_id or labels.get("task_scope", "")
    if not gid:
        return _err("无法确定所属组：attack_graph 只能由群体搜索小队的成员调用")
    group = get_group(gid)
    if group is None:
        return _err(f"group '{gid}' 不存在（可能已被 attack_stop 释放）")
    return render_attack_graph(group)


def _fmt_ts(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except (ValueError, OSError):
        return ""


def tree_to_markdown(group: Group) -> str:
    """把整棵树渲染成交接文档（Markdown）。

    与 attack_graph 的区别：那个是给 worker 定位用的简图（结果截到 100 字、
    只有一行摘要），这个是**完整存档**——每条尝试的依据、结果、证据路径、
    权重、尝试次数、由谁做的，全都不截断。它要能脱离进程被后来者读懂。
    """
    with group.lock:
        tree = group.tree
        nodes = tree.nodes
        root = nodes.get(tree.root_id)
        if root is None:
            return f"# 攻击树 {group.gid}\n\n(树尚未初始化)\n"

        out: List[str] = []
        out.append(f"# 攻击树 {group.gid}")
        out.append("")
        out.append(f"- 目标：{group.goal}")
        out.append(f"- 生成时间：{_fmt_ts(time.time())}")
        out.append(f"- 创建时间：{_fmt_ts(group.created_at)}")
        out.append(f"- 已推进批次：{group.step_count}")
        out.append(f"- 节点数：{len(nodes)}")
        if group.finished:
            out.append(f"- 状态：已收工（{group.stop_reason}）")
        else:
            out.append("- 状态：进行中")
        if group.marks_required > 1 or group.marks:
            out.append(f"- 已拿到目标：{len(group.marks)}/{group.marks_required} "
                       f"{group.marks_text()}")
        out.append("")
        out.append("每个节点是一次尝试。`成功` 表示在该状态下拿到了新东西，"
                   "`失败` 表示试过但没成。`w=` 是权重：1 表示还没试过或试通了，"
                   "0.5 表示失败过一次（值得换输入再试），0 表示失败两次（保留但不再推荐）。")
        out.append("")
        out.append("## 攻击链")
        out.append("")

        def _walk(nid: str, depth: int) -> None:
            node = nodes.get(nid)
            if node is None:
                return
            pad = "  " * depth
            if node.outcome == "success":
                tag = "成功"
            elif node.outcome == "failed":
                tag = f"失败 x{node.attempts}"
            else:
                tag = "起点"
            head = f"{pad}- **[{tag} w={node.weight:g}]** {node.action or '(未命名)'}"
            if node.kind:
                head += f" `[{node.kind}]`"
            if node.self_score > 0:
                head += f" score={node.self_score:.2f}"
            out.append(head)
            if node.basis:
                out.append(f"{pad}  - 依据：{node.basis}")
            if node.state:
                out.append(f"{pad}  - 状态：{node.state}")
            if node.result:
                out.append(f"{pad}  - 结果：{node.result}")
            if node.evidence:
                out.append(f"{pad}  - 证据：`{node.evidence}`")
            meta = []
            if node.worker_id:
                meta.append(f"由 {node.worker_id} 完成")
            if node.created_at:
                meta.append(_fmt_ts(node.created_at))
            if meta:
                out.append(f"{pad}  - {' / '.join(meta)}")
            for cid in node.children:
                _walk(cid, depth + 1)

        _walk(tree.root_id, 0)
        out.append("")

        # 仍可继续：与 select_batch 同口径，但把节点的完整动作和结果都写出来
        ready = [n for n in nodes.values()
                 if n.weight > 0 and n.status != "pruned" and n.id not in tree.active]
        ready.sort(key=lambda n: (0 if n.outcome == "success"
                                  else 1 if n.outcome == "pending" else 2,
                                  -n.weight))
        out.append("## 仍可继续的方向")
        out.append("")
        if ready:
            for n in ready[:15]:
                out.append(f"- [w={n.weight:g}] {n.action} "
                           f"（{n.state or n.result or '未探索'}）")
        else:
            out.append("- 无（权重全部归零或都被占用）")
        out.append("")

        if group.pheromones:
            out.append("## 信息素板（最近 20 条）")
            out.append("")
            now = time.time()
            for ph in group.pheromones[-20:]:
                out.append(f"- `[{ph.ptype}]` {ph.weight:.2f}"
                           f"→{ph.current_weight(now):.2f} {ph.action}")
            out.append("")

        if group.worker_stats:
            out.append("## 个体战绩")
            out.append("")
            out.append("| 个体 | 任务数 | 平均分 | 最高分 | 失败 |")
            out.append("| --- | --- | --- | --- | --- |")
            for w, s in sorted(group.worker_stats.items()):
                tasks = int(s.get("tasks", 0))
                avg = (s.get("score_sum", 0.0) / tasks) if tasks else 0.0
                out.append(f"| {w} | {tasks} | {avg:.2f} | "
                           f"{s.get('best', 0.0):.2f} | {int(s.get('fails', 0))} |")
            out.append("")

    return "\n".join(out)


def render_tree_for_worker(group: Group, max_depth: int = 0) -> str:
    """把整棵树渲染成 worker 能读的文本（带 node_id，全量、不截断）。

    与 attack_graph 的分工：那个是「我该干什么」的简图（结果截 100 字），
    这个是决策依据 —— worker 要自己挑一个节点往下打，所以必须看得到
    每条尝试的依据、完整结果和证据路径，否则没法判断哪条路值得跟。

    与 tree_to_markdown 的分工：那个是给人看的交接文档（带收敛状态、
    战绩表），这个是给模型看的任务上下文（更紧凑，突出 node_id 与权重）。
    """
    with group.lock:
        tree = group.tree
        nodes = tree.nodes
        root = nodes.get(tree.root_id)
        if root is None:
            return "(攻击树尚未初始化)"

        out: List[str] = []

        def _walk(nid: str, depth: int) -> None:
            node = nodes.get(nid)
            if node is None:
                return
            if max_depth and depth > max_depth:
                return
            pad = "  " * depth
            if node.outcome == "success":
                tag = f"成功 w={node.weight:g}"
            elif node.outcome == "failed":
                tag = f"失败 x{node.attempts} w={node.weight:g}"
            else:
                tag = f"起点 w={node.weight:g}"
            head = f"{pad}- {node.id} [{tag}] {node.action or '(未命名)'}"
            if node.kind:
                head += f" <{node.kind}>"
            if node.self_score > 0:
                head += f" score={node.self_score:.2f}"
            out.append(head)
            if node.basis:
                out.append(f"{pad}    why: {node.basis}")
            if node.state:
                out.append(f"{pad}    得到: {node.state}")
            if node.result:
                out.append(f"{pad}    结果: {node.result}")
            if node.evidence:
                out.append(f"{pad}    证据: {node.evidence}")
            for cid in node.children:
                _walk(cid, depth + 1)

        _walk(tree.root_id, 0)

    return "\n".join(out)


def tree_file_path(group: Group) -> Path:
    return Path.home() / ".jify" / "attack" / f"{group.gid}.md"


def write_tree_file(group: Group) -> str:
    """把树落成 Markdown 文件，返回路径。失败时返回空串（不影响主流程）。"""
    try:
        text = tree_to_markdown(group)
        path = tree_file_path(group)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)
    except OSError:
        return ""


def render_attack_graph(group: Group) -> str:
    """纯渲染：不碰调用上下文，便于离线验证。attack_graph 只负责定位组。"""
    gid = group.gid
    with group.lock:
        tree = group.tree
        root = tree.nodes.get(tree.root_id)
        if root is None:
            return _err("树尚未初始化")

        # 只渲染定位所需的信息：动作、阶段、权重、结果摘要。
        # 结果截到 100 字 —— 图的作用是定位，不是替代节点详情。
        lines: List[str] = []

        def _walk(nid: str, depth: int) -> None:
            node = tree.nodes.get(nid)
            if node is None:
                return
            if node.outcome == "success":
                mark = ""
                tag = "成功"
            elif node.outcome == "failed":
                tag = f"失败 x{node.attempts}"
                mark = " [权重0，可不采]" if node.weight <= 0 else ""
            else:
                tag = "起点"
                mark = ""
            weight = "" if node.parent is None else f" w={node.weight:g}"
            stage = f" [{node.kind}]" if node.kind else ""
            act = node.action or "(未命名)"
            lines.append(f"{'  ' * depth}- [{tag}]{weight} {act}{stage}{mark}")
            detail = (node.result or node.state or "").strip()
            if detail:
                lines.append(f"{'  ' * depth}  · {detail[:100]}")
            for cid in node.children:
                _walk(cid, depth + 1)

        _walk(tree.root_id, 0)

        stats = tree.stats()
        # 仍可继续的节点：权重未归零且没被占用，按选点顺序列出
        pending = [f"{node.action[:40]}（w={node.weight:g}）"
                   for node, _hint in tree.select_batch(5)]
        top = max((n.self_score for n in tree.nodes.values()), default=0.0)

    head = (f"[攻击图] group={gid} 节点={stats['total_nodes']} "
            f"最高分={top:.2f}")
    tail = []
    tail.append("仍可继续的方向：" + ("、".join(pending) if pending else "无"))
    if group.marks:
        tail.append("已拿到的目标：" + "、".join(group.marks.values()))
    # 信息素板：节点产出信号的摘要，让 worker 看得到队友发现了什么
    if group.pheromones:
        tail.append("最近的信息素（类型/权重/当前有效权重）：")
        for ph in group.pheromones[-6:]:
            tail.append(f"  [{ph.ptype} {ph.weight:.2f}→{ph.current_weight():.2f}] "
                        f"{ph.action[:60]}")
    return head + "\n" + "\n".join(lines) + "\n" + "\n".join(tail)


@register_tool(
    name="attack_status",
    description=(
        "【此工具为渗透测试设计，非渗透测试不必使用】\n"
        "查看攻击树组的状态：不传 group_id 列出所有组；传了则返回该组的树结构、"
        "最优攻击链、各节点的尝试权重与个体战绩。只观测，不推进。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "description": "组标识，不传则列出所有组"},
        },
    },
    parallel_safe=True,
)
def attack_status(group_id: str = None) -> str:
    if not group_id:
        return json.dumps({"groups": list_groups()}, ensure_ascii=False)
    group = get_group(group_id)
    if group is None:
        return _err(f"group '{group_id}' 不存在")
    with group.lock:
        data = group.tree.to_dict()
    data["group"] = group_id
    data["finished"] = group.finished
    data["stop_reason"] = group.stop_reason
    data["paused"] = group.paused
    data["pause_reason"] = group.pause_reason
    data["resumable"] = (not group.finished) and bool(group.worker_ids)
    data["marks"] = {
        "required": group.marks_required,
        "got": len(group.marks),
        "items": list(group.marks.values()),
        "done": group.marks_done(),
    }
    data["workers"] = group.worker_ids
    data["squad"] = group.squad
    data["max_parallel"] = group.max_parallel
    # 个体战绩：看得到「选择和淘汰」是否真的发生了 —— 若每个个体的
    # tasks 完全均等且 avg 一致，说明调度退化成了轮转。
    data["worker_stats"] = group.stats()["workers"]
    return json.dumps(data, ensure_ascii=False)


@register_tool(
    name="attack_stop",
    description=(
        "【此工具为渗透测试设计，非渗透测试不必使用】\n"
        "关掉指定的一个攻击树组：中断它的 worker、销毁它的树。"
        "关组前会把整棵树落盘成 Markdown，返回值里的 tree_file 是路径。"
        "必须显式给出 group_id —— 不支持清空全部，避免误伤其他组。"
        "只影响该组，不影响其他组，也不影响普通 team 模式。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "description": "要关掉的组标识（attack_start 返回的那个）"},
            "keep_tree": {"type": "boolean", "description": "true=返回树结构快照以便查看，默认 false", "default": False},
        },
        "required": ["group_id"],
    },
    parallel_safe=False,
)
def attack_stop(group_id: str, keep_tree: bool = False) -> str:
    if not isinstance(group_id, str) or not group_id.strip():
        return _err("必须指定 group_id：不支持清空全部，请逐个关闭。"
                    f"当前存在的组：{[g['group'] for g in list_groups()]}")
    group = drop_group(group_id)
    if group is None:
        return _err(f"group '{group_id}' 不存在")
    # 关组前落最后一次：这是唯一能留下来的东西，组一销毁树就没了。
    final_file = write_tree_file(group)
    snapshot = group.tree.to_dict() if keep_tree else None
    # 并行分支会同时挂多个状态行，而 remove_worker 不负责清 UI，
    # 不清就会把已销毁组的 worker 行留在状态栏上。
    engine = get_output_engine()
    for wid in group.worker_ids:
        try:
            if engine:
                engine.clear_team_worker(wid)
            _emit_team_update(wid, None, clear=True)
        except Exception:
            pass
    try:
        group.leader.interrupt()
        group.leader.shutdown()
    except Exception:
        pass
    return json.dumps({
        "ok": True,
        "group": group.gid,
        "tree": snapshot,
        "stats": group.stats(),
        "tree_file": final_file,
    }, ensure_ascii=False)
