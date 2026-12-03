# -*- coding: utf-8 -*-
"""MCTS 群体搜索树 —— 渗透场景的序贯决策搜索 + 同构个体协作。

为什么是树不是基因（GA）：
- 渗透步骤强序贯，第三步能不能做取决于第二步成不成
- 中间状态可保留（拿到 shell 就在那），不需要整链重跑
- GA 变异一次要重打全程，在「状态不可重放」的靶场上既贵又蠢

结构约定：
- 节点 = 攻击状态（已控资产 / 已获凭证 / 已知服务）
- 边   = 一个动作（打某个漏洞 / 爆破某个服务 / 复用某个凭证）
- 叶子 = 当前还能继续扩展的攻击面

「群体」体现在三处，缺一不可：
1. 并行个体：一批同时展开 k 个分支，分给 k 个不同个体执行（select_batch）
2. 信息交换：同队共享黑板，deadend / progress 互相可读（Group.squad）
3. 选择压力：判死需要多个**不同**个体（Node.failed_by），
   派单按个体战绩而非轮转（Group.pick_workers）

选点用 UCB，回传取子树最好成绩（找一条能通的链，不是求平均）。
每个 group 一棵树 + 一个独立 TeamLeader，互相看不到。
"""

import json
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

# UCB 探索系数：越大越偏探索，越小越偏深挖
DEFAULT_C = 1.2

# 同一动作被多少个不同个体判死，才从树上剪掉。
# 1 太小（一个个体一次失败就否决，等于串行），3 太大（浪费预算在明显不通的路上）。
DEFAULT_FAIL_PRUNE = 2

# 单个 group 一批同时展开的分支数上限（还受实际 worker 数约束）
DEFAULT_PARALLEL = 2

# 同一节点在一批里最多贡献几个并发分支。
# 只允许 1 个会让并行度在「树上只有一个有候选的节点」时退化成 1；
# 不设上限则一个高分节点会霸占全部槽位，丢掉广度。
DEFAULT_SAME_PARENT = 2

# 解析 worker 返回 JSON 时的兜底：优先 ```json 块，其次裸 JSON 对象
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)

# 动作归一化：去掉空白与常见标点，用于「跨个体同一个动作」的比对与去重。
# 不做归一化时，同一件事被写成 "扫 /admin"、"扫/admin"、"扫 admin" 会被当成三个
# 不同动作，去重失效、死路也回流不到原节点。
_PUNCT_RE = re.compile(r"[\s，。、；：,.;:!?！？\"'`（）()\[\]【】<>《》/\\|]+")


def norm_action(text: str) -> str:
    """动作文本归一化（比较与去重专用）。"""
    return _PUNCT_RE.sub("", (text or "").lower())[:120]


@dataclass
class Node:
    """搜索树节点 —— 一个攻击状态。"""

    id: str
    parent: Optional[str]
    # 到达本状态所做的那一步（root 为 "起点"）
    action: str = ""
    # 执行这一步之后的状态摘要（已控主机 / 已获凭证 / 已知服务）
    state: str = ""
    # pending=待执行 running=执行中 done=已执行 failed=执行失败 pruned=不再扩展
    status: str = "pending"
    # 该节点被回传的次数
    visits: int = 0
    # 子树下观察到的最好分数（fitness），不是本节点自身分数
    best: float = 0.0
    # 本节点自身这一步拿到的分数（代码按证据算，不由 LLM 自评）
    self_score: float = 0.0
    # 证据指针（artifact 路径），供复核
    evidence: str = ""
    # 候选下一步动作（worker 交回，代码只记录不执行）
    candidates: List[str] = field(default_factory=list)
    children: List[str] = field(default_factory=list)
    # 判死过这一步的个体 → 它给出的原因（B 阶段回落的落点）。
    # 用 dict 而不是计数器：同一个人重复报同一条死路只该算一次，否则一个
    # 谨慎的个体反复上报就能把节点剪掉，等于单人否决权，群体性就没了。
    #
    # 存原因（而不只是「谁判死的」）是为了让后来的个体读到「为什么不通」：
    # 只留动作名的话，第 20 步的个体和第 1 步一样只知道「此路不通」，
    # 群体记忆没有累积。这是树作为群体知识载体唯一能真正变聪明的地方。
    fail_notes: Dict[str, str] = field(default_factory=dict)
    # 执行这一步的个体。用于把分数记到人头上（C 阶段战绩），也便于复现。
    worker_id: str = ""
    created_at: float = field(default_factory=time.time)

    @property
    def failed_by(self) -> Set[str]:
        return set(self.fail_notes)

    @property
    def fail_count(self) -> int:
        return len(self.fail_notes)

    def reasons(self, limit: int = 3) -> List[str]:
        """去重后的失败原因（按首次出现顺序），供拼进任务文本。"""
        out: List[str] = []
        for r in self.fail_notes.values():
            r = (r or "").strip()
            if not r or r in out:
                continue
            out.append(r[:160])
            if len(out) >= limit:
                break
        return out

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "parent": self.parent,
            "action": self.action,
            "state": self.state,
            "status": self.status,
            "visits": self.visits,
            "best": round(self.best, 3),
            "self_score": round(self.self_score, 3),
            "evidence": self.evidence,
            "candidates": self.candidates,
            "children": self.children,
            "fail_count": self.fail_count,
            "failed_by": sorted(self.failed_by),
            "fail_reasons": self.reasons(),
            "worker_id": self.worker_id,
        }


class Tree:
    """一棵攻击搜索树。非线程安全，由 Group 的锁保护。"""

    def __init__(self, goal: str, c: float = DEFAULT_C):
        self.goal = goal
        self.c = c
        self.nodes: Dict[str, Node] = {}
        root_id = self._new_id()
        self.nodes[root_id] = Node(id=root_id, parent=None,
                                   action="起点", state=f"目标: {goal}")
        self.root_id = root_id
        # 全局「已封禁动作」的归一化集合。跨节点共享：同一个动作从不同父状态
        # 出发，成功率并不独立（扫同一个路径、爆同一个口令都一样），
        # 因此去重表是树级而不是节点级。
        self.tried_actions: Set[str] = set()
        # 失败台账：归一化动作 -> 失败过的个体集合。
        #
        # 为什么要这个而不是「执行一次就封」：worker 是 LLM，它报的失败可能是
        # 真的走不通，也可能只是自己这一次的输入不够（字典没覆盖这款密码、
        # payload 没绕过这个 WAF）。一次失败就永久封禁，等于让单点幻觉或单次
        # 劣质输入把一条可行的路判死，且无法恢复。
        #
        # 因此改成「多个不同个体都失败才封」，与 prune_on_fails 用同一套多人
        # 判据：换个个体换套输入再试一次，两个人都撞墙才认定此路不通。
        self.action_fails: Dict[str, Set[str]] = {}
        # 几个不同个体失败才封禁。默认沿用 DEFAULT_FAIL_PRUNE，
        # Group 会按实际个体数下调（见 Group.__init__）—— 单工位的小队没有
        # 第二个人可以复核，若还要求两票就永远不会封，会在一条死路上打转。
        self.action_prune_at: int = DEFAULT_FAIL_PRUNE

    # 基础
    @staticmethod
    def _new_id() -> str:
        return "n" + uuid.uuid4().hex[:8]

    def get(self, node_id: str) -> Optional[Node]:
        return self.nodes.get(node_id)

    def _ucb(self, node: Node) -> float:
        """UCB1 —— 父亲的访问次数做归一，节点自身的最好成绩做利用项。"""
        parent = self.nodes.get(node.parent or "")
        p_visits = parent.visits if parent else 1
        # 未访问过的节点不需要 UCB，select 会先挑它们
        return node.best + self.c * math.sqrt(math.log(p_visits + 1) / (node.visits + 1))

    def _depth(self, node: Node) -> int:
        d = 0
        cur = node
        while cur.parent:
            d += 1
            cur = self.nodes.get(cur.parent)
            if cur is None:
                break
        return d

    # 选点
    def select(self) -> Optional[Node]:
        """挑下一个要扩展的节点（单路）。

        保留这个签名是因为「先跑一步看看」仍然有用；逻辑全部走 select_batch，
        避免两条选点规则各自演化、出现「单路和批量选出不同节点」的分歧。
        """
        picked = self.select_batch(1)
        return picked[0][0] if picked else None

    def select_batch(self, k: int = 1) -> List[Tuple[Node, str]]:
        """一次挑 k 个待扩展点，每个带一个本轮指定动作。

        这里不是教科书 MCTS：渗透没有便宜的 playout（一次模拟就是真打一次
        靶场），所以「访问次数」并不具备统计意义，UCB 退化为一个带探索项
        的排序键，而不是收敛保证。

        实际规则：
        - 某个节点手里还有**未消费的候选动作** → 消费它
        - 同层优先（广度），同层内按 UCB 键排序（best 高的先做，
          但 visits 少的会得到探索加成，避免一条高分链独占所有预算）
        - 候选动作若已在全局去重表里（别人试过），跳过它换下一个

        返回 [(节点, 指定动作)]，长度 ≤ k。空列表 = 所有链都已走到底。
        注意动作的消费权在代码侧：从 candidates 里 pop 掉，而不是等 worker
        在返回里复述 —— 否则 worker 改写了 action 文案，候选永远消费不掉，
        select 会反复返回同一张牌。

        同一节点在一批里最多出 DEFAULT_SAME_PARENT 个动作：渗透最早的几步
        树上往往只有一个有候选的节点，若限制「每节点每批一个」，并行度会
        退化成 1；但完全不限，一个高分节点又会霸占全部 K 个槽位、丢掉广度。
        """
        k = max(1, int(k))
        root = self.nodes[self.root_id]
        if root.status == "pending":
            # 根节点还没有候选。此时最需要的是「各有各的想法」——
            # 只派一路等于把整个搜索的初始假设压到单点：那一个个体没想到
            # 的方向，后续所有分支都不会出现。所以这里派出 k 路，各自从零
            # 侦察，候选池合并去重后由下一批统一消费。
            #
            # 返回的空 hint 不作为动作名使用（调用方会换成「侦察」语义），
            # 因此不写进 dispatched / tried_actions：它们只约束具体动作。
            return [(root, "") for _ in range(k)]

        ready = [
            n for n in self.nodes.values()
            if n.status != "pruned" and n.candidates
        ]
        if not ready:
            return []
        ready.sort(key=lambda n: (self._depth(n), -self._ucb(n)))

        max_same = max(1, min(k, DEFAULT_SAME_PARENT))
        picked: List[Tuple[Node, str]] = []
        counts: Dict[str, int] = {}
        exhausted: Set[str] = set()
        # 本批已派发的动作。只用于防止同一批里两个分支撞同一个动作，
        # 不能写进 tried_actions —— 那个集合的语义是「已封禁」，
        # 派发即封禁会让首次尝试就永久断链，多人验证无从发生。
        dispatched: Set[str] = set()
        while len(picked) < k:
            added = False
            for n in ready:
                if len(picked) >= k:
                    break
                if n.id in exhausted:
                    continue
                if counts.get(n.id, 0) >= max_same:
                    exhausted.add(n.id)
                    continue
                hint = self._pop_fresh_candidate(n, dispatched)
                if not hint:
                    exhausted.add(n.id)
                    continue
                counts[n.id] = counts.get(n.id, 0) + 1
                dispatched.add(norm_action(hint))
                picked.append((n, hint))
                added = True
            if not added:
                break
        return picked

    def _pop_fresh_candidate(self, node: Node, skip: Optional[Set[str]] = None) -> str:
        """从节点的候选里弹出一个没被封禁的动作（没有就返回空串）。

        skip 是本批已派发的动作集合 —— 只做批内去重，不影响持久状态。
        已封禁（tried_actions）的动作在这里跳过：那是多人验证后的结论。
        仅失败一次的动作不在此列，允许换个体换输入重试。
        """
        skip = skip or set()
        guard = 0
        while node.candidates and guard < 16:
            guard += 1
            cand = node.candidates.pop(0)
            key = norm_action(cand)
            if not key:
                continue
            if key in self.tried_actions or key in skip:
                continue
            return cand
        return ""

    # 扩展与回传
    def record_failure(self, action_text: str, who: str = "") -> bool:
        """登记一次「某个个体把某个动作做失败了」，返回该动作是否已封禁。

        封禁条件是「失败过的不同个体数 >= action_prune_at」，不是「失败了」。
        这样单个个体的一次失败（哪怕它自己觉得打包票）不足以永久封路，
        另一个个体会拿到同一动作换套输入再试一次 —— 这正是把「多方验证」
        落到动作维度上，和 prune_on_fails 对节点的多人判据一致。

        同一个 who 重复登记只算一次：它反复失败不能累积成票。
        """
        key = norm_action(action_text)
        if not key:
            return False
        if key in self.tried_actions:
            return True
        who = who or "anon"
        fails = self.action_fails.setdefault(key, set())
        fails.add(who)
        if len(fails) >= max(1, int(self.action_prune_at)):
            self.tried_actions.add(key)
            return True
        return False

    def failure_count(self, action_text: str) -> int:
        """某个动作已被多少个不同个体做失败（0=没试过或都成功了）。"""
        return len(self.action_fails.get(norm_action(action_text), ()))

    def expand(self, parent: Node, action: str, state: str,
               score: float, evidence: str = "",
               candidates: Optional[List[str]] = None,
               worker_id: str = "") -> Node:
        """在 parent 下挂一个新节点，代表「做了 action 到达 state」。"""
        # 候选合并去重：已封禁的动作不再进池。尚未封禁（失败票数不够）的
        # 允许重新进池 —— 这是「换个个体换套输入再试」的入口，
        # 若这里一并滤掉，第一次失败就等同于永久封禁，等于回到旧行为。
        fresh: List[str] = []
        seen = set()
        for c in (candidates or []):
            key = norm_action(c)
            if not key or key in self.tried_actions or key in seen:
                continue
            seen.add(key)
            fresh.append(str(c)[:120])

        child = Node(
            id=self._new_id(),
            parent=parent.id,
            action=action,
            state=state,
            status="done",
            self_score=max(0.0, min(1.0, float(score))),
            best=max(0.0, min(1.0, float(score))),
            evidence=evidence,
            candidates=fresh,
            worker_id=worker_id,
        )
        self.nodes[child.id] = child
        parent.children.append(child.id)
        if parent.status == "pending":
            parent.status = "done"
        # 失败才记账；成功的动作不必封，它已经在 best_path 上了。
        # 归因由 worker 的分数决定：拿不到证据/无进展就是失败。
        if child.self_score <= 0.05:
            self.record_failure(action, who=worker_id)
        return child

    def mark_deadend(self, action_text: str, who: str = "",
                     reason: str = "") -> Optional[str]:
        """把一条「此路不通」的描述映射回树上的节点，记「谁判死的 + 为什么」。

        这是 B 阶段回流的核心：队友在黑板写下 deadend，代码据此给对应节点
        记一笔。判死的个体数达到阈值即剪枝，于是「别人踩过的坑」真的改变了
        后续扩展的选择，而不只是进上下文当参考资料。

        action_text 里若含 "||"，前半是被判死的动作、后半是原因 —— 黑板只有
        一个自由文本字段，靠这个分隔符同时承载两件事。没有 "||" 时整段当动
        作，原因留空（此时节点只记「不通」，不记「为什么」）。

        同一 who 重复上报同一节点只覆盖它自己的原因，不增加计数，
        因此一个个体反复报也剪不掉节点 —— 剪枝必须来自多个独立个体。

        匹配用归一化后的「相等 / 互相包含」两级。做不到严格相等是现实约束：
        个体对同一动作的自由文字描述不会完全一致。包含匹配要求双方都够长，
        避免「扫」这种短词把一堆无关动作误判成同一条死路。
        """
        raw = (action_text or "").strip()
        if "||" in raw:
            head, _, tail = raw.partition("||")
            action_text = head.strip()
            reason = (reason or tail).strip()
        elif not reason:
            reason = ""

        key = norm_action(action_text)
        if not key:
            return None
        hit: Optional[Node] = None
        for n in self.nodes.values():
            a = norm_action(n.action)
            if not a:
                continue
            if key == a:
                hit = n
                break
            if hit is None and len(key) >= 6 and len(a) >= 6 and (key in a or a in key):
                hit = n
        who = who or "anon"
        # 动作维度的封禁同样走多人判据：一个人说「不通」只降权，不封路。
        # 这里不直接 add tried_actions —— 那会让单个个体的判断拥有否决权。
        self.record_failure(action_text, who=who)
        if hit is None:
            return None
        # 已有产出的动作不算死路：别人说它不通，但它确实拿到过分。
        # 不设这条，一个走过成功链的节点会被几句误报剪掉，把最好的分支毁掉。
        if hit.status == "pruned" or hit.self_score > 0.05:
            return None
        # 不覆盖已有原因：先到的那条往往信息量最大，后来的重复上报不该把它
        # 冲掉。空原因也不该把有原因的槽位抹平。
        if who not in hit.fail_notes or (reason and not hit.fail_notes[who]):
            hit.fail_notes[who] = reason[:200]
        return hit.id

    def pending_retry(self, limit: int = 5) -> List[Dict]:
        """列出「失败过一次、但还没被封禁」的动作，供告知 worker 可以换输入重试。

        为什么要单独列出来：tried_actions 里的是多人验证过的死路，不该再试；
        而只差一票的动作如果只写进「已知死路」，worker 会当成已封禁直接略过，
        多人验证的第二票就永远拿不到 —— 这个功能靠 worker 主动重试才能成立，
        不告知等于没有。

        返回按失败票数降序（票数高的更接近被封，优先复核），同票数按首次
        失败顺序。每条带失败者与原因，便于 worker 判断「换什么输入」。
        """
        at = max(1, int(self.action_prune_at))
        rows: List[Dict] = []
        for key, failers in self.action_fails.items():
            n = len(failers)
            if n <= 0 or n >= at or key in self.tried_actions:
                continue
            # 找回对应节点，取当时的失败状态与原因
            node: Optional[Node] = None
            for cand in self.nodes.values():
                if norm_action(cand.action) == key:
                    node = cand
                    break
            if node is None or node.self_score > 0.05:
                continue        # 有产出的动作不算待复核
            rows.append({
                "action": node.action,
                "fails": n,
                "by": sorted(failers),
                "reasons": node.reasons(limit=2),
                "state": (node.state or "")[:120],
            })
        rows.sort(key=lambda r: -r["fails"])
        return rows[:max(1, int(limit))]

    def prune_on_fails(self, threshold: int = DEFAULT_FAIL_PRUNE) -> List[str]:
        """把失败计数达到阈值的节点剪掉，返回被剪的节点 id。"""
        pruned: List[str] = []
        for n in self.nodes.values():
            if n.status == "pruned" or n.fail_count < threshold:
                continue
            n.status = "pruned"
            n.candidates.clear()
            pruned.append(n.id)
        return pruned

    def has_open_branches(self) -> bool:
        """是否还有可扩展的候选（只读，不消费候选）。

        与 select_batch 分开是因为它用来判「收工」，而 select_batch 会真的
        把候选 pop 掉 —— 判定动作不该有副作用，否则一次探测就吃掉一张牌。
        """
        root = self.nodes[self.root_id]
        if root.status == "pending":
            return True
        return any(n.status != "pruned" and n.candidates
                   for n in self.nodes.values())

    def backpropagate(self, node: Node, score: float) -> None:
        """沿路径把分数传到根：visits+1，best 取子树最好值。"""
        cur: Optional[Node] = node
        while cur is not None:
            cur.visits += 1
            if score > cur.best:
                cur.best = score
            cur = self.nodes.get(cur.parent) if cur.parent else None

    # 查询
    def best_path(self) -> List[Node]:
        """从根沿 best 最高的子节点走到叶子，即当前最优攻击链。"""
        path: List[Node] = []
        cur = self.nodes[self.root_id]
        path.append(cur)
        while cur.children:
            kids = [self.nodes[c] for c in cur.children if c in self.nodes]
            if not kids:
                break
            nxt = max(kids, key=lambda k: (k.best, k.self_score))
            path.append(nxt)
            cur = nxt
        return path

    def stats(self) -> Dict:
        done = sum(1 for n in self.nodes.values() if n.status == "done")
        pruned = sum(1 for n in self.nodes.values() if n.status == "pruned")
        root = self.nodes[self.root_id]
        return {
            "total_nodes": len(self.nodes),
            "done": done,
            "pruned": pruned,
            "best_score": round(root.best, 3),
        }

    def to_dict(self, limit: int = 80) -> Dict:
        """紧凑导出，供工具返回给模型看（不返回全部节点，避免撑爆上下文）。"""
        ordered = sorted(self.nodes.values(), key=lambda n: (n.created_at, n.id))
        return {
            "goal": self.goal,
            "stats": self.stats(),
            "best_path": [
                {"action": n.action, "state": n.state[:120],
                 "score": round(n.self_score, 2), "evidence": n.evidence}
                for n in self.best_path()
            ],
            "nodes": [n.to_dict() for n in ordered[:limit]],
        }


class Group:
    """一个渗透小组：独立 TeamLeader + 独立树 + 独立 worker 池。

    隔离是物理的 —— 两组之间没有共享的 mailbox、没有共享的树节点，
    也看不到对方的 worker。符合「三个靶场各跑一组、互不影响」的需求。

    组内的形态是「同构个体 + 共享黑板 + 共享树」：
    - squad 就是 gid，所有 worker 同队，因此彼此能读到 progress/deadend；
    - 一批任务共用同一个黑板作用域（scope_id=gid），跨批次也能看到；
    - worker 的战绩记在 worker_stats，下一批按战绩而非轮转挑人。
    """

    def __init__(self, gid: str, goal: str, leader, c: float = DEFAULT_C,
                 done_at: float = 1.0, max_parallel: int = DEFAULT_PARALLEL,
                 squad: Optional[str] = None):
        self.gid = gid
        self.goal = goal
        self.leader = leader
        self.tree = Tree(goal, c=c)
        self.worker_ids: List[str] = []
        self.lock = threading.Lock()
        self.created_at = time.time()
        self.step_count = 0
        self.finished = False
        self.stop_reason = ""
        # 终止阈值：单节点得分达到它即收工。默认 1.0 适合单 flag 题；
        # 多 flag 题要显式调高（如 4 个 flag 设 4.0），否则拿到第一个就停。
        self.done_at = max(0.1, float(done_at))
        # 一批最多并发几个分支（实际还受 worker 数约束）
        self.max_parallel = max(1, int(max_parallel))
        # 队名 = 组名：worker 加到 leader 时用同一个 squad，
        # 这样队内记录天然互通，不需要额外配对。
        self.squad = squad or gid
        # 黑板作用域：所有批次共用，避免「上一批写下 deadend，下一批读不到」。
        self.scope_id = gid
        # 在途分支（node_id -> worker_id）。_stepping 防并发推进整组，
        # in_flight 用于诊断「哪些分支被判死时还没回来」。
        self.in_flight: Dict[str, str] = {}
        # 个体战绩：wid -> {tasks, score_sum, best, fails}
        self.worker_stats: Dict[str, Dict[str, float]] = {}
        # 选人时的探索系数，与树上的 UCB 同构
        self.pick_c = float(c)
        # 几个不同个体判死同一动作后剪枝（mcts_start 可按题目覆盖）
        self.fail_prune = DEFAULT_FAIL_PRUNE

    # 个体战绩
    def record_worker(self, worker_id: str, score: float) -> None:
        """把一次执行的得分记到个体头上。"""
        if not worker_id:
            return
        st = self.worker_stats.setdefault(
            worker_id, {"tasks": 0.0, "score_sum": 0.0, "best": 0.0, "fails": 0.0})
        st["tasks"] += 1
        st["score_sum"] += max(0.0, min(1.0, float(score)))
        st["best"] = max(st["best"], max(0.0, min(1.0, float(score))))
        if score <= 0.05:
            st["fails"] += 1

    def pick_workers(self, k: int) -> List[str]:
        """按战绩挑 k 个个体，而不是按 step_count 轮转。

        排序键与树上的 UCB 同构：均值 + 探索项。没上过场的个体排最前
        （按声明顺序），保证每个个体都被采样一次 —— 否则一旦某个个体开局
        运气好，它就永久霸占所有派单，群体退化成单一个体。

        这就是「群体」在个体层面的选择压力：低均值的个体只能靠探索项
        抢到机会，而探索项随它的上场次数被摊薄。
        """
        pool = list(self.worker_ids)
        if not pool:
            return []
        k = max(1, min(int(k), len(pool)))
        total = sum(self.worker_stats.get(w, {}).get("tasks", 0.0) for w in pool)

        def key(item: Tuple[int, str]):
            i, w = item
            st = self.worker_stats.get(w)
            if not st or st["tasks"] <= 0:
                return (0, float(i))        # 新人优先，按声明顺序
            mean = st["score_sum"] / st["tasks"]
            bonus = self.pick_c * math.sqrt(math.log(total + 1.0) / (st["tasks"] + 1.0))
            return (1, -(mean + bonus))     # 升序：均值+探索大的先出

        ordered = sorted(enumerate(pool), key=key)
        return [w for _, w in ordered[:k]]

    def stats(self) -> Dict:
        return {
            "group": self.gid,
            "steps": self.step_count,
            "finished": self.finished,
            "stop_reason": self.stop_reason,
            "tree": self.tree.stats(),
            "workers": {
                w: {
                    "tasks": int(s["tasks"]),
                    "avg": round(s["score_sum"] / s["tasks"], 3) if s["tasks"] else 0.0,
                    "best": round(s["best"], 3),
                    "fails": int(s["fails"]),
                }
                for w, s in self.worker_stats.items()
            },
        }


# worker 返回解析
def parse_worker_result(raw: str) -> Dict:
    """从 worker 的文本返回里抽出结构化结果。

    约定格式（写进 task_content，不改 worker 的全局 system_prompt）：
        {"ok": true, "action": "弱口令 admin:admin",
         "state": "拿到 manager 权限", "score": 0.4,
         "evidence": "ev/n12.txt", "candidates": ["deploy_war", "cve_1938"]}

    解析失败不抛异常：当作「执行了但没拿到证据」，分数 0，
    这是刻意的 —— 宁可低估一次，也不让坏格式污染整棵树。
    """
    if not raw:
        return {"ok": False, "score": 0.0, "parse_error": "empty"}
    text = raw.strip()
    candidate = None
    m = _JSON_BLOCK_RE.search(text)
    if m:
        candidate = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            candidate = text[start:end + 1]
    if not candidate:
        return {"ok": False, "score": 0.0, "parse_error": "no_json",
                "raw_tail": text[-300:]}
    try:
        data = json.loads(candidate)
    except Exception as e:
        return {"ok": False, "score": 0.0, "parse_error": f"{type(e).__name__}",
                "raw_tail": text[-300:]}
    if not isinstance(data, dict):
        return {"ok": False, "score": 0.0, "parse_error": "not_object"}

    def _score(v) -> float:
        try:
            return max(0.0, min(1.0, float(v)))
        except (TypeError, ValueError):
            return 0.0

    # deadend 允许三种写法：字符串、"动作 || 原因"、{"action":..., "reason":...}。
    # 统一成 "动作 || 原因" 的字符串，mark_deadend 只认这一种格式。
    # 直接 for 一个 str 会按字符拆开，把一条死路变成一堆垃圾记录。
    raw_dead = data.get("deadend")
    if isinstance(raw_dead, str):
        raw_dead = [raw_dead]
    elif not isinstance(raw_dead, list):
        raw_dead = []
    dead_list: List[str] = []
    for d in raw_dead:
        if isinstance(d, dict):
            act = str(d.get("action") or d.get("path") or "").strip()
            why = str(d.get("reason") or d.get("why") or "").strip()
            if act:
                dead_list.append(f"{act} || {why}" if why else act)
            continue
        s = str(d).strip()
        if s:
            dead_list.append(s[:200])

    return {
        "ok": bool(data.get("ok")),
        "action": str(data.get("action") or "")[:300],
        "state": str(data.get("state") or "")[:600],
        "score": _score(data.get("score")),
        "evidence": str(data.get("evidence") or "")[:300],
        "candidates": [str(c)[:120] for c in (data.get("candidates") or [])][:8],
        # 死路回流：worker 自己判定不可行的动作（可能带 "|| 原因"）。
        # 空串不占位，否则会被 norm_action 归一成空、在树上匹配到奇怪的节点。
        "deadend": dead_list[:8],
    }


# 组注册表
_groups: Dict[str, Group] = {}
_groups_lock = threading.Lock()


def get_group(gid: str) -> Optional[Group]:
    with _groups_lock:
        return _groups.get(gid)


def put_group(group: Group) -> None:
    with _groups_lock:
        _groups[group.gid] = group


def drop_group(gid: str) -> Optional[Group]:
    with _groups_lock:
        return _groups.pop(gid, None)


def list_groups() -> List[Dict]:
    with _groups_lock:
        return [
            {
                "group": g.gid,
                "goal": g.goal,
                "workers": len(g.worker_ids),
                "steps": g.step_count,
                "finished": g.finished,
                "stats": g.tree.stats(),
            }
            for g in _groups.values()
        ]