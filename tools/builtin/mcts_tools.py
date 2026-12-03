# -*- coding: utf-8 -*-
"""MCTS 群体智能工具 —— 暴露给主 Agent 的 mcts_* 工具。

设计约束（重要）：
- 只新增入口，不插进 agent_loop，普通 team 模式完全不受影响
- 每个 group 独立 TeamLeader 实例：独立 worker 池、独立黑板、独立树
- 选点由代码（UCB）决定，模型只负责触发「下一步」
"""

import json
import re
import threading
import time
import uuid
from typing import Dict, List, Optional

from tools.registry import register_tool
from team import TeamLeader, get_leader, get_output_engine, _emit_team_update
from mcts import (
    Group,
    parse_worker_result,
    put_group,
    get_group,
    drop_group,
    list_groups,
    norm_action as mcts_norm,
    DEFAULT_PARALLEL,
    DEFAULT_FAIL_PRUNE,
)

# group id / worker id 会拼进 prompt 与事件流，只允许安全字符
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# 渗透 worker 的角色：只做一个动作，不规划整链
MCTS_WORKER_PROMPT = """你是渗透测试执行者，负责搜索树上的「一个节点」。

你是在一个有多个同侪的搜索小队里工作：队友此刻可能正在从同一个状态出发
尝试别的动作，也可能在别的分支上。你们共享一块黑板（team_message /
team_post 写入，team_read / 自动注入读取）。

职责边界：
- 你只执行一次动作：从给定状态出发，做一件事，然后如实报告结果
- 不要规划整条攻击链，不要重复已经做过的事（任务里会列出禁区）
- 不要臆造成功：没有可复核证据的结论一律按失败上报

与队友协作（这是硬要求，不是建议）：
- 动手前先看黑板上队友已报的进展与死路，别人判死的路不要再试
- 你的动作若会改变目标状态（写文件、改配置、占会话、爆破、提权、删数据），
  先确认没有队友正在对同一目标做同类动作；有冲突就让位，改做只读的侦察
- 只读动作（读响应、看目录、查版本）可以放心并行
- 你发现某条路走不通时，必须用 team_message 写一条 kind="deadend"，
  text 写成「动作 || 原因」——前半是那条动作的原文，后半用一句话说清为什么不通
  （如 "爆破 ssh || 密码策略 3 次即锁，admin 除外"）。原因比动作名更重要：
  后来的人要据此判断「换个条件是否可行」

判定标准（严格遵守）：
- 命令执行：回显里必须出现你埋的唯一标记，且有真实输出
- 漏洞确认：必须有可复现的请求/响应或报错差异
- 拿到 shell：必须有回连，且能执行一条命令并有回显
- 只有在上述证据成立时才允许 ok=true 和对应分数

评分口径（0.0 - 1.0）：
- 0    没有进展 / 失败 / 无法验证
- 0.2  探明了某个攻击面（端口、服务、目录、参数）
- 0.4  确认了可利用点（可复现，但还没打通）
- 0.6  拿到普通权限 shell（含回显）
- 0.8  拿到管理员/root 权限
- 1.0  拿到最终目标（flag / 关键数据）
"""

# 渗透场景的白名单：需要 exec 才能真正验证
MCTS_WHITELIST = {
    "exec", "read_file", "write_file", "patch_file",
    "vuln_verify", "static_analysis", "load_skill", "update_todos",
}


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": msg}, ensure_ascii=False)


def _unwrap_delegate(raw: str) -> tuple:
    """拆 delegate() 的返回包装，拿到 worker 的真实输出。

    delegate 成功与失败都返回 JSON 包装：
        {"status": "completed", "result": "<worker 原文>", "iterations": 12, ...}
    mcts 需要的是 result 里的东西；包装本身交给树去解析会把 status/iterations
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
        # 没有 result 字段：任务失败/超时，把错误信息当输出，让上层记 0 分
        return "", meta
    return str(result), meta


def _build_task(group: Group, node, hint: str = "",
                peers: Optional[List[str]] = None,
                time_budget: int = 0) -> str:
    """把「选中的节点」翻译成一次可执行的委派任务。

    格式要求写在这里而不是 worker 的 system_prompt —— 避免污染普通 team 任务。
    hint 是代码从节点候选里挑出的「本轮指定动作」，非空时必须照做。
    peers 是同批并发分支的描述：让个体知道「此刻还有谁在干什么」，
    这是个体间协作的起点（剩下靠共享黑板，它们写上去彼此都能读到）。
    """
    path = []
    cur = node
    while cur is not None:
        if cur.action:
            path.append(f"- {cur.action} → {cur.state or '(无描述)'}")
        cur = group.tree.get(cur.parent) if cur.parent else None
    path.reverse()

    # 死路清单：分成两档，因为「试过一次不成功」和「多人确认此路不通」
    # 是两个完全不同的结论，混在一起会让人误判。
    #   已封禁（多人验证）→ 不要再试
    #   只差一票          → 可以换输入再试，这正是第二票的来源
    #
    # 票数必须取树级的 action_fails（tree.failure_count），不能用节点的
    # fail_count —— 后者只统计 mark_deadend 写入的死路记录，不包含
    # expand 时按 0 分自动记的那一票，两者不是同一个维度。
    banned = []
    sealed_keys = group.tree.tried_actions
    retry_nodes = []
    seen_actions = set()
    for n in group.tree.nodes.values():
        if not n.action or n.action == "起点" or n.self_score > 0.05:
            continue
        key = mcts_norm(n.action)
        if not key or key in seen_actions:
            continue
        seen_actions.add(key)
        votes = group.tree.failure_count(n.action)
        if key in sealed_keys:
            why = n.reasons()
            if why:
                banned.append(f"- {n.action} —— 多人确认不通：{'；'.join(why)}")
            else:
                banned.append(f"- {n.action}（{max(1, votes)} 人确认不通，别再试）")
        elif votes > 0:
            # 只差一票：这是第二票的来源，必须显式告知，否则 worker 会
            # 当成已封禁直接略过，多人验证永远凑不齐。
            retry_nodes.append((n, votes))
    banned.sort(key=lambda s: len(s))
    banned = banned[:8]

    retry_nodes.sort(key=lambda item: -item[1])
    retry_lines = []
    for n, votes in retry_nodes[:3]:
        why = n.reasons()
        who = "、".join(sorted(n.failed_by)) or "某个个体"
        tail = f"（{who} 报：{'；'.join(why)}）" if why else ""
        retry_lines.append(
            f"- {n.action} —— 只失败了 {votes} 次、尚未被第二人验证{tail}。"
            f"上次状态：{(n.state or '无描述')[:80]}"
        )

    candidates = node.candidates or []
    cand_text = "\n".join(f"  {i+1}. {c}" for i, c in enumerate(candidates)) or "  （无，自行判断）"

    peer_text = "\n".join(f"- {p}" for p in (peers or [])) or "- （本轮只有你一个分支）"

    # 根节点批次：多路各自从零侦察。必须明确「你是独立采样、不必覆盖全部」，
    # 否则三个同构体会交出三份高度雷同的候选，合并去重后等于只采样了一次。
    recon = ""
    if node.parent is None:
        recon = (
            "\n**本轮是开局侦察**：你和队友正在**各自独立**从零探测目标，"
            "彼此看不到对方这一轮的结果。请给出你认为**最有价值**的攻击面，"
            "不必追求覆盖全面 —— 多样性比完整度更重要，队友会补齐其他方向。\n"
        )


    # 只有确实存在「待复核」项时才解释这套规则：没有待复核时这段是纯噪音，
    # 而它每轮都会随任务文本重发，常驻会白占上下文。
    retry_hint = ""
    if retry_lines:
        retry_hint = (
            "\n**关于「待复核的失败」**：那些动作只失败过一次，还不能断定目标侧"
            "不可行 —— 常见原因是前一个人用的输入不够（字典没覆盖、payload 不匹配"
            "该 WAF、路径猜错）。你可以换一套思路重试；重试失败也不会立刻封路，"
            "但要换**实质不同的输入**，不要原样重复。若你确认是目标侧真的不存在，"
            "写 deadend 并说明判断依据。\n"
        )

    time_hint = ""
    if time_budget > 0:
        time_hint = (
            f"\n## 时限\n本任务总时限约 {time_budget} 秒（含全部工具耗时），到点你的最终 JSON 会作废。\n"
            "如果你已经拿到证据但还没走完，**必须在动作进行中就**用 team_message 写一条\n"
            "kind=\"progress\"，text 里写清「已确认什么 + 证据在哪」。超时后这是唯一能救回来的东西——\n"
            "控制器会从黑板捞回它，判成有进展而不是死路。\n"
        )

    return f"""## 目标
{group.goal}

## 已走过的路径（当前状态）
{chr(10).join(path) if path else "- (起点，尚未开始)"}

## 已确认的死路（多人验证，不要再试）
{chr(10).join(banned) if banned else "- (暂无)"}

## 待复核的失败（换套输入可以再试）
{chr(10).join(retry_lines) if retry_lines else "- (暂无)"}

## 上游给出的候选动作
{cand_text}

## 本轮指定动作（必须照做）
{('- ' + hint) if hint else '（无指定，自行判断当前状态最该做什么）'}

## 同批并发分支（队友此刻在做的）
{peer_text}
{recon}
动手前先看一遍黑板（队友已写的进展与死路会自动注入，也可用 team_read 取全文）。
你的动作若会改变目标状态，先确认没人正在对同一目标做同类动作；有冲突就让位。
{retry_hint}{time_hint}
## 你要做的
从当前状态出发，执行**一个**动作（有指定动作就做指定的那个），
拿到可复核的证据，然后结束。不要尝试走完整条链，不要一次做多步。

## 输出格式（必须严格遵守，否则本次结果作废）
只输出一个 JSON 对象，不要其他文字：

```json
{{
  "ok": true,
  "action": "你执行的那一个动作（一句话）",
  "state": "执行之后的状态：已控什么、已获什么、已知什么",
  "score": 0.4,
  "evidence": "证据文件路径或关键响应片段",
  "deadend": [
    {{"action": "你判定不可行的动作原文", "reason": "为什么不通（一句话，说清判断依据）"}}
  ],
  "candidates": ["下一步可选动作1", "下一步可选动作2"]
}}
```

score 按 0/0.2/0.4/0.6/0.8/1.0 六档给，拿不到证据就给 0 并 ok=false。
deadend 里没东西就给空数组。**reason 必须写具体依据**（报错原文、策略限制、
版本不符），不要写「尝试失败」这种没有信息量的话 —— 后续个体只能靠它判断
换个条件是否值得再试。

同时记得把这些 deadend 用 team_message(kind="deadend") 写到黑板上，
text 用「动作 || 原因」的格式，队友和树都要用。
"""


def mcts_start(goal: str, group_id: str = None, worker_count: int = 3,
               max_parallel: int = DEFAULT_PARALLEL,
               max_iterations: int = 60, ucb_c: float = 1.2,
               done_at: float = 1.0,
               fail_prune: int = DEFAULT_FAIL_PRUNE) -> str:
    """建组：独立 worker 池 + 独立搜索树 + 独立黑板。

    内部函数，不注册为工具。对外只暴露 mcts_solve / mcts_solve_batch ——
    它们负责把组跑到结束。若把建组单独暴露给模型，模型会停在建组就返回，
    或者自己反复调 mcts_step 把代码的循环搬进对话，这正是要避免的。
    """
    base = get_leader()
    if base is None:
        return _err("Team 模式未启动：mcts 需要一个已初始化的 TeamLeader 作为模板")

    gid = group_id or ("g" + uuid.uuid4().hex[:6])
    if not _SAFE_NAME.match(gid):
        return _err(f"group_id 只能包含字母数字下划线横线且不超过32字符：{gid!r}")
    if get_group(gid) is not None:
        return _err(f"group '{gid}' 已存在，请换一个 group_id 或先 mcts_stop")

    try:
        count = max(1, min(8, int(worker_count)))
        iters = max(10, min(200, int(max_iterations)))
        parallel = max(1, min(int(max_parallel), count))
        prune_at = max(1, min(5, int(fail_prune)))
    except (TypeError, ValueError):
        return _err("worker_count / max_parallel / max_iterations / fail_prune 必须是数字")

    # 独立 TeamLeader：model_client / config 从模板继承，但池与黑板各自独立
    leader = TeamLeader(base.model_client, base.config)
    group = Group(gid, goal, leader, c=float(ucb_c), done_at=float(done_at),
                  max_parallel=parallel, squad=gid)
    group.fail_prune = prune_at

    try:
        for i in range(count):
            wid = f"{gid}_w{i + 1}"
            leader.add_worker(
                worker_id=wid,
                system_prompt=MCTS_WORKER_PROMPT,
                whitelist=set(MCTS_WHITELIST),
                max_iterations=iters,
                # squad = gid：组内所有个体同队，因此彼此能读到黑板上的
                # progress / deadend。这是「信息交换」的通道，
                # 没有它，多个个体只是各跑各的，谈不上群体。
                squad=gid,
            )
            group.worker_ids.append(wid)
    except ValueError as e:
        leader.shutdown()
        return _err(f"创建 worker 失败：{e}")

    # 动作封禁阈值按实际个体数下调：单工位小队没有第二个人可以复核，
    # 若仍要求两票就永远不会封禁，会在一条死路上反复打转。
    group.tree.action_prune_at = min(group.fail_prune, count)

    put_group(group)
    return json.dumps({
        "ok": True,
        "group": gid,
        "goal": goal,
        "workers": group.worker_ids,
        "squad": group.squad,
        "max_parallel": group.max_parallel,
        "fail_prune": group.fail_prune,
        "action_prune_at": group.tree.action_prune_at,
        "tree_root": group.tree.root_id,
        "hint": (
            "调用 mcts_solve(group_id) 逐步推进；每个 step 并行展开一批分支。"
            "同队个体共享黑板，deadend 会回流到树上参与剪枝。"
        ),
    }, ensure_ascii=False)


def mcts_step(group_id: str, parallel: int = None, timeout: float = 300) -> str:
    """推进一批分支：选点 → 并行派单 → 解析 → 回传树 → 死路回流剪枝。

    内部函数，不注册为工具。由 _drive_group 在代码里循环调用；
    直接暴露给模型会让它逐步触发，等于把代码的循环搬进对话。
    """
    group = get_group(group_id)
    if group is None:
        return _err(f"group '{group_id}' 不存在，先调 mcts_start")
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
        return _step_locked(group, group_id, parallel, timeout)
    finally:
        with group.lock:
            group._stepping = False
            group.in_flight.clear()


def _step_locked(group: Group, group_id: str, parallel: Optional[int],
                 timeout: float) -> str:
    """mcts_step 的主体（调用前已置 _stepping）。"""
    # 1. 选点：一批 k 个分支
    try:
        k = int(parallel) if parallel is not None else group.max_parallel
    except (TypeError, ValueError):
        return _err("parallel 必须是数字")
    k = max(1, min(k, len(group.worker_ids) or 1))

    with group.lock:
        batch = group.tree.select_batch(k)

    if not batch:
        with group.lock:
            group.finished = True
            group.stop_reason = "无可扩展分支"
        return json.dumps({
            "ok": True, "finished": True, "reason": "无可扩展分支",
            "stats": group.stats(),
        }, ensure_ascii=False)

    # 2. 选人：按战绩而非轮转
    workers = group.pick_workers(len(batch))
    if not workers:
        return _err("本组没有可用 worker")

    # 3. 组任务：同批之间互相告知
    # 先把「谁做哪个分支」定下来，peers 描述才写得出人名。
    # 分支数 ≤ worker 数时一人一个；超了（parallel 显式调大）才轮转复用。
    assign = [workers[i % len(workers)] for i in range(len(batch))]
    peers_all = [
        f"{assign[j]} 从「{(node.state or node.action or '起点')[:60]}」"
        f"尝试「{hint or '自行判断'}」"
        for j, (node, hint) in enumerate(batch)
    ]
    items: List[Dict[str, str]] = []
    for i, (node, hint) in enumerate(batch):
        peers = [p for j, p in enumerate(peers_all) if j != i]
        items.append({
            "content": _build_task(group, node, hint=hint, peers=peers,
                                  time_budget=int(timeout)),
            "worker_id": assign[i],
        })
        with group.lock:
            group.in_flight[node.id] = assign[i]

    # 4. 执行：一批共享黑板作用域，一路达标即叫停其余
    parsed_by_task: Dict[str, Dict] = {}
    stop_fired = {"v": False}

    def _on_result(rec: Dict) -> None:
        """某个分支一完成就解析；若已达标，立刻给全组写 stop。

        D 阶段的关键点：必须「一完成就判断」，不能等整批收齐 —— 否则
        其余队友各自跑满 max_iterations，白白烧掉全部预算才发现目标已拿到。
        """
        text, meta = _unwrap_delegate(rec.get("result"))
        parsed = parse_worker_result(text)
        parsed["_exec"] = meta
        parsed["_worker"] = rec.get("worker_id")
        parsed_by_task[rec.get("task_id")] = parsed
        score = float(parsed.get("score") or 0.0)
        if score >= group.done_at and not stop_fired["v"]:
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
        items, group.scope_id, timeout=float(timeout),
        stop_scope="delegation", on_result=_on_result,
    )

    # 没走 on_result 的记录（入队失败 / 超时）补解析，保证每个分支都有结论
    for rec in records:
        tid = rec.get("task_id")
        if tid in parsed_by_task:
            continue
        text, meta = _unwrap_delegate(rec.get("result"))
        parsed = parse_worker_result(text)
        parsed["_exec"] = meta
        parsed["_worker"] = rec.get("worker_id")
        if rec.get("error"):
            parsed["parse_error"] = parsed.get("parse_error") or rec.get("error")
        parsed_by_task[tid] = parsed

    # 5. 回填：扩展 + 回传 + 战绩 + 死路回流
    results: List[Dict] = []
    any_goal = False
    with group.lock:
        for i, (node, hint) in enumerate(batch):
            wid = workers[i % len(workers)]
            rec = records[i] if i < len(records) else {}
            parsed = parsed_by_task.get(rec.get("task_id"), {})
            score = float(parsed.get("score") or 0.0)

            # 超时/失败分支的保底：worker 可能已经把证据写到黑板上了，
            # 只是最终 JSON 因为到点没来得及返回。此时判 0 分会把一条
            # 真实走过的路当成死路剪掉（比自评偏差更糟，因为它不可复核）。
            # 只在这条任务确实没有产出时才兜底，避免给真失败的分支送分。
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

            action = hint or parsed.get("action") or f"扩展 {node.id}"
            state = parsed.get("state") or ""
            evidence = parsed.get("evidence") or ""
            candidates = parsed.get("candidates") or []

            child = group.tree.expand(node, action, state, score,
                                      evidence=evidence, candidates=candidates,
                                      worker_id=wid)
            group.tree.backpropagate(child, score)
            group.record_worker(wid, score)
            group.in_flight.pop(node.id, None)

            # 本分支自报的死路：立即记到「谁判死的」集合里
            for dead in (parsed.get("deadend") or []):
                group.tree.mark_deadend(str(dead), who=wid)

            if score >= group.done_at:
                any_goal = True

            results.append({
                "node": child.id,
                "parent": node.id,
                "worker": wid,
                "action": action,
                "state": state[:300],
                "score": round(score, 2),
                "evidence": evidence,
                "candidates": candidates,
                "parsed_ok": parsed.get("ok", False),
                "rescued": bool(parsed.get("rescued")),
                "parse_error": parsed.get("parse_error"),
                "exec": parsed.get("_exec"),
                "raw_tail": None if parsed.get("ok") else str(rec.get("result") or "")[-800:],
            })

        group.step_count += 1

        # 队友写在黑板上的 deadend 一并回流：这是「别人的失败改变我的行为」
        # 的主通道 —— 本分支自己的死路由 JSON 交了，队友的是靠黑板传过来的。
        feedback: List[Dict] = []
        try:
            recs = group.leader.mailbox.scope_records(
                group.scope_id, squad=group.squad, kinds={"deadend"})
            for m in recs:
                node_id = group.tree.mark_deadend(m.text, who=m.sender)
                if node_id:
                    feedback.append({"node": node_id, "by": m.sender,
                                     "text": m.text[:120]})
        except Exception:
            pass

        pruned = group.tree.prune_on_fails(group.fail_prune)

        if any_goal:
            group.finished = True
            group.stop_reason = (
                f"达成目标（本批最高 {max(r['score'] for r in results)}）")
        elif not group.tree.has_open_branches():
            group.finished = True
            group.stop_reason = "所有链已走到底" if not pruned else "剩余链已全部剪枝"

        stats = group.stats()

    return json.dumps({
        "ok": True,
        "group": group_id,
        "batch": len(batch),
        "results": results,
        "deadend_feedback": feedback,
        "pruned": pruned,
        "stop_sent": stop_fired["v"],
        "finished": group.finished,
        "stop_reason": group.stop_reason,
        "stats": stats,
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
        "steps": group.step_count,
        "best_score": best,
        "best_path": path,
        "stats": group.stats()["tree"],
        "workers": group.stats()["workers"],
    }


def _drive_group(gid: str, timeout: float, max_steps: int,
                 deadline: float) -> Dict:
    """把一个组跑到结束，全程在代码里推进，不把中间态交给模型。

    这是「主 Agent 不参与小队内部」的落点：组内每推进一步都要选点、派单、
    解析、回流，这些决策本来就由代码定（见 _step_locked），模型若还要为
    每一步单独发一次工具调用，等于把代码的循环搬进了对话，上下文以步数
    倍增长，而模型一步也决策不了。

    终止条件三个，任一命中即停：组自己判定完成、步数上限、时间上限。
    """
    errors: List[str] = []
    while True:
        group = get_group(gid)
        if group is None:
            return {"group": gid, "error": "组已不存在", "finished": False}
        if group.finished:
            break
        if group.step_count >= max_steps:
            with group.lock:
                group.finished = True
                group.stop_reason = f"达到步数上限 {max_steps}"
            break
        if time.time() >= deadline:
            with group.lock:
                group.finished = True
                group.stop_reason = "达到时间上限，提前收工"
            break

        # 单步等待时间收缩到剩余预算：否则 deadline 只剩 1s 时，这一步仍可能
        # 按 step_timeout（最多几百秒）跑满，总耗时突破 max_seconds。
        remaining = deadline - time.time()
        step_wait = min(float(timeout), max(1.0, remaining))
        raw = mcts_step(gid, timeout=step_wait)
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


@register_tool(
    name="mcts_solve",
    description=(
        "拉起一个群体智能小分队，由它自己把问题解到底，返回结论。\n"
        "调用方（主 Agent）只需发一次：内部分支选取、并行派单、死路回流、"
        "收敛判定全部由代码驱动，不需要逐步触发。\n"
        "组内是多个同构个体的群体搜索：并行展开分支、共享黑板、按战绩派单。\n"
        "完成后组仍保留，可用 mcts_status 看完整搜索树，mcts_stop 释放。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "要解决的问题/目标，写清验收条件"},
            "group_id": {"type": "string", "description": "组标识，不传自动生成"},
            "worker_count": {"type": "number", "description": "队内个体数，默认 3", "default": 3},
            "max_parallel": {"type": "number", "description": "一批同时展开几个分支，默认 2", "default": DEFAULT_PARALLEL},
            "max_steps": {"type": "number", "description": "最多推进几批，默认 10", "default": 10},
            "max_seconds": {"type": "number", "description": "整组时间上限（秒），默认 900", "default": 900},
            "step_timeout": {"type": "number", "description": "单批等待个体的秒数，默认 600", "default": 600},
            "done_at": {"type": "number", "description": "单节点得分达到它即收工，默认 1.0", "default": 1.0},
            "max_iterations": {"type": "number", "description": "个体每次任务的迭代上限，默认 60", "default": 60},
        },
        "required": ["goal"],
    },
    parallel_safe=False,
    timeout=3600,
)
def mcts_solve(goal: str, group_id: str = None, worker_count: int = 3,
               max_parallel: int = DEFAULT_PARALLEL, max_steps: int = 10,
               max_seconds: float = 900, step_timeout: float = 600,
               done_at: float = 1.0, max_iterations: int = 60) -> str:
    started = mcts_start(goal=goal, group_id=group_id,
                         worker_count=worker_count, max_parallel=max_parallel,
                         max_iterations=max_iterations, done_at=done_at)
    head = json.loads(started)
    if not head.get("ok"):
        return started
    gid = head["group"]

    try:
        steps = max(1, min(100, int(max_steps)))
        seconds = max(1.0, float(max_seconds))
    except (TypeError, ValueError):
        mcts_stop(gid)
        return _err("max_steps / max_seconds 必须是数字")

    deadline = time.time() + seconds
    try:
        out = _drive_group(gid, float(step_timeout), steps, deadline)
    except Exception as e:
        mcts_stop(gid)
        return _err(f"驱动小分队失败：{type(e).__name__}: {e}")

    out["ok"] = not out.get("error")
    return json.dumps(out, ensure_ascii=False)


@register_tool(
    name="mcts_solve_batch",
    description=(
        "一次拉起多个群体智能小分队，各自解决一个问题，并行推进后汇总。\n"
        "每个小分队内含多个同构个体的群体搜索（并行分支、共享黑板、按战绩派单）。\n"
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
            "max_steps": {"type": "number", "description": "每队最多推进几批，默认 10", "default": 10},
            "max_seconds": {"type": "number", "description": "整批时间上限（秒），默认 1200", "default": 1200},
            "step_timeout": {"type": "number", "description": "单批等待个体的秒数，默认 600", "default": 600},
            "done_at": {"type": "number", "description": "单节点得分达到它即收工，默认 1.0", "default": 1.0},
            "max_iterations": {"type": "number", "description": "个体每次任务的迭代上限，默认 60", "default": 60},
        },
        "required": ["tasks"],
    },
    parallel_safe=False,
    timeout=3600,
)
def mcts_solve_batch(tasks, worker_count: int = 2,
                     max_parallel: int = DEFAULT_PARALLEL, max_steps: int = 10,
                     max_seconds: float = 1200, step_timeout: float = 600,
                     done_at: float = 1.0, max_iterations: int = 60) -> str:
    if not isinstance(tasks, list) or not tasks:
        return _err("tasks 必须是非空数组")

    try:
        seconds = max(1.0, float(max_seconds))
        steps = max(1, min(100, int(max_steps)))
    except (TypeError, ValueError):
        return _err("max_steps / max_seconds 必须是数字")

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
        head = json.loads(mcts_start(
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

    deadline = time.time() + seconds
    results: Dict[str, Dict] = {}

    def _worker(entry: Dict) -> None:
        try:
            results[entry["gid"]] = _drive_group(
                entry["gid"], float(step_timeout), steps, deadline)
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
                              name=f"mcts-drive-{entry['gid']}", daemon=True)
        th.start()
        threads.append(th)
    for th in threads:
        th.join(timeout=max(1.0, deadline - time.time()) + 30)

    out_groups = []
    for entry in groups:
        rec = results.get(entry["gid"])
        if rec is None:
            group = get_group(entry["gid"])
            rec = _group_summary(group) if group else {
                "group": entry["gid"], "finished": False,
                "error": "未在时限内完成"}
            rec["timed_out"] = True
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
    name="mcts_status",
    description=(
        "查看 MCTS 组的状态：不传 group_id 列出所有组；传了则返回该组的树结构、"
        "最优攻击链、各节点的死路计数与个体战绩。只观测，不推进。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "description": "组标识，不传则列出所有组"},
        },
    },
    parallel_safe=True,
)
def mcts_status(group_id: str = None) -> str:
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
    data["workers"] = group.worker_ids
    data["squad"] = group.squad
    data["max_parallel"] = group.max_parallel
    # 个体战绩：看得到「选择和淘汰」是否真的发生了 —— 若每个个体的
    # tasks 完全均等且 avg 一致，说明调度退化成了轮转。
    data["worker_stats"] = group.stats()["workers"]
    return json.dumps(data, ensure_ascii=False)


@register_tool(
    name="mcts_stop",
    description=(
        "关掉指定的一个 MCTS 组：中断它的 worker、销毁它的搜索树。\n"
        "必须显式给出 group_id —— 不支持\"清空全部\"，避免误伤其他组。\n"
        "只影响该组，不影响其他组，也不影响普通 team 模式。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "description": "要关掉的组标识（mcts_start 返回的那个）"},
            "keep_tree": {"type": "boolean", "description": "true=返回树结构快照以便查看，默认 false", "default": False},
        },
        "required": ["group_id"],
    },
    parallel_safe=False,
)
def mcts_stop(group_id: str, keep_tree: bool = False) -> str:
    if not isinstance(group_id, str) or not group_id.strip():
        return _err("必须指定 group_id：不支持清空全部，请逐个关闭。"
                    f"当前存在的组：{[g['group'] for g in list_groups()]}")
    group = drop_group(group_id)
    if group is None:
        return _err(f"group '{group_id}' 不存在")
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
    }, ensure_ascii=False)
