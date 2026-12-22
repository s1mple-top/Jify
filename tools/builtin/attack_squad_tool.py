# -*- coding: utf-8 -*-
"""渗透小队的建队入口 —— 只负责「把人拉起来并归到同一个 squad」。

这里**不包含**任何攻击树推进逻辑：树挂在 `TeamLeader.trees` 上，由
`team_broadcast(tree=True)` 驱动（见 squad_tree.py）。本文件唯一的职责是把
「建 N 个同质执行者 + 归同一个 squad + 开树」这三件琐事合成一次调用，
免得主 Agent 连续调 N 次 team_add_worker 时漏参数（漏 tree=True 就没树，
漏 squad 就各打各的）。

为什么不做成「一键跑完」：一批多久、什么时候该停、要不要继续下一批，
都由主 Agent 按 -- 轮次预算和平台反馈 -- 判断，硬编码一个循环反而挡住了
这些判断（旧的 attack_solve 就是这么被淘汰的）。
"""

import json

from tools.registry import register_tool
from team import get_leader
from squad_tree import FAIL_DECAY_DENOM

# squad 名与 worker 名都会拼进 prompt/事件流，只允许安全字符
import re
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

MAX_SQUAD_SIZE = 4


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": msg}, ensure_ascii=False)


@register_tool(
    name="attack_squad",
    description=(
        "【此工具为渗透测试设计，非渗透测试不必使用】\n"
        "拉起一支渗透小队：一次调用建好 N 个同质 worker，归到同一个 squad 并开启\n"
        "该队的攻击树。建完后用 team_broadcast(task, squad=..., tree=True) 派任务，\n"
        "它们会在树上挑节点、把每次尝试挂成子节点。\n"
        "只建人不派活 —— 派什么、跑几批、要不要继续，由你按目标和平台反馈决定。\n"
        "worker 的 prompt 会自动附加攻击树约定（节点/权重/attempts 输出格式）和\n"
        "轮次收尾提醒，不需要你写。\n"
        "同一个 squad 重复调用只会补建缺少的人，不会重复创建已存在的 worker。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "squad": {
                "type": "string",
                "description": (
                    "小队名（也是树的标识）。同一 squad 共享一块黑板和一棵攻击树。"
                    "**同一场渗透自始至终用同一个 squad** —— 哪怕中途打到内网别的机器、"
                    "新增了目标，也继续用它（树是跨批、跨主机的连续记录，换了就断了）。"
                    "只有开启一场全新的、与上一场无关的任务时才换新的 squad 名，"
                    "否则会复用上一轮的树。"
                ),
            },
            "size": {
                "type": "number",
                "description": (
                    "建几个 worker，默认 4，上限 4。每批按可探索节点数动态派 min(人数, 节点数) 个，"
                    "其余待命。节点失败降档固定为 1/2（失败 2 次归零），与人数无关。"
                ),
                "default": 4,
            },
            "system_prompt": {
                "type": "string",
                "description": (
                    "worker 的角色说明（可选）。攻击树约定由代码自动追加，"
                    "这里只写目标相关的背景，例如目标地址、已知线索、禁止动作。"
                ),
            },
            "max_iterations": {
                "type": "number",
                "description": "每个 worker 单次任务的迭代上限，默认 100 轮",
                "default": 100,
            },
        },
        "required": ["squad"],
    },
    parallel_safe=False,
)
def attack_squad(squad: str, size: int = 4, system_prompt: str = "",
                 max_iterations: int = 100) -> str:
    # squad 会作为 dict key 与 prompt 片段，先做字符校验
    squad = (squad or "").strip()
    if not _SAFE_NAME.match(squad):
        return _err(f"squad 只能包含字母数字下划线横线且不超过32字符：{squad!r}")

    try:
        count = max(1, min(MAX_SQUAD_SIZE, int(size)))
        iters = max(10, min(200, int(max_iterations)))
    except (TypeError, ValueError):
        return _err("size / max_iterations 必须是数字")

    leader = get_leader()
    if leader is None:
        return _err("Team 模式未启动：攻击树需要一个已初始化的 TeamLeader")

    base_prompt = (system_prompt or "").strip() or "你是渗透测试执行者。"
    created, existed, failed = [], [], []

    for i in range(1, count + 1):
        wid = f"{squad}-w{i}"
        with leader._lock:
            if wid in leader._workers:
                existed.append(wid)
                continue
        try:
            leader.add_worker(
                worker_id=wid,
                system_prompt=base_prompt,
                # 空集合表示「用渗透默认工具集」——add_worker(tree=True)
                # 会在 whitelist 为空时补 ATTACK_EXECUTOR_WHITELIST。
                whitelist=set(),
                max_iterations=iters,
                squad=squad,
                tree=True,
            )
            created.append(wid)
        except ValueError as e:
            failed.append({"worker": wid, "error": str(e)})

    if not created and not existed:
        return _err(f"没有建成任何 worker：{failed[:3]}")

    # 树在这里先建出来并定好规模：worker 的交卷提醒会用 getter 读它，
    # 树不存在时提醒里就不会带树段（worker 只能凭记忆抄 node_id）。
    tree = leader.get_tree(squad)
    tree.set_squad_size(FAIL_DECAY_DENOM)
    root_id = tree.root_id

    out = {
        "ok": True,
        "squad": squad,
        "workers": created + existed,
        "created": created,
        "existed": existed,
        "tree_root": root_id,
        "tree_workers": len(created) + len(existed),
        "max_iterations": iters,
        "next": (
            f'team_delegate_squad_async(task="<目标>", squad="{squad}")'
        ),
    }
    if failed:
        out["failed"] = failed
    if existed:
        out["note"] = ("这些 worker 已存在，未重建（保留其历史上下文）；"
                       "改名或先 team_remove_worker 才能重建")
    return json.dumps(out, ensure_ascii=False, indent=2)


@register_tool(
    name="attack_squad_destroy",
    description=(
        "【此工具为渗透测试设计，非渗透测试不必使用】\n"
        "销毁一支渗透小队：关闭全部 worker 线程、清空该队黑板、丢弃该队的攻击树。\n"
        "用于「这道题打完了 / 放弃了，腾位子换下一题」—— 一队一题时，换题前必须调它，\n"
        "否则 worker_id 会撞（同名 Worker 已存在）、树会跨题复用（上一题的节点混进来）。\n"
        "与 team_disband_squad 的区别：那个只退队不关线程，worker 还活着占资源；\n"
        "本工具连线程和上下文一起释放。已发给 leader 的上报会保留，仍可用 team_collect 取走。\n"
        "幂等：对不存在的 squad 调用不报错，返回 removed=[]。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "squad": {
                "type": "string",
                "description": "要销毁的小队名",
            },
        },
        "required": ["squad"],
    },
    parallel_safe=False,
)
def attack_squad_destroy(squad: str) -> str:
    squad = (squad or "").strip()
    if not _SAFE_NAME.match(squad):
        return _err(f"squad 只能包含字母数字下划线横线且不超过32字符：{squad!r}")

    leader = get_leader()
    if leader is None:
        return _err("Team 模式未启动：攻击树需要一个已初始化的 TeamLeader")

    with leader._lock:
        members = [wid for wid, w in leader._workers.items() if w.squad == squad]

    removed, failed = [], []
    for wid in members:
        try:
            leader.remove_worker(wid)
            removed.append(wid)
        except Exception as e:                       # noqa: BLE001
            failed.append({"worker": wid, "error": str(e)[:200]})

    # remove_worker 在「队里最后一个成员被移除」时已经顺带 purge 黑板与树，
    # 这里显式再清一次只为兜底（有 failed 时队伍可能没真正清空）。
    # 报告的是**最终状态**而不是「这次调用是否真的删了东西」：正常路径上
    # remove_worker 已经删过，按返回值报 false 会让调用方以为没清干净。
    purged = leader.mailbox.purge_squad(squad)
    leader.drop_tree(squad)

    out = {
        "ok": not failed,
        "squad": squad,
        "removed": removed,
        "purged_records": purged,
        # 最终状态：该队的黑板与树现在都不存在了
        "blackboard_cleared": leader.mailbox.scope_records(squad, squad=squad) == [],
        "tree_cleared": leader.peek_tree(squad) is None,
    }
    if failed:
        out["failed"] = failed
    if not members:
        out["note"] = "该队本来就没有成员（可能是已销毁或名字写错）"
    return json.dumps(out, ensure_ascii=False, indent=2)
