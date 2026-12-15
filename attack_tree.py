# -*- coding: utf-8 -*-
"""攻击树 —— 渗透场景的序贯探索 + 同质个体协作。

为什么是树不是基因（GA）：
- 渗透步骤强序贯，第三步能不能做取决于第二步成不成
- 中间状态可保留（拿到 shell 就在那），不需要整链重跑
- GA 变异一次要重打全程，在「状态不可重放」的靶场上既贵又蠢

结构约定：
- 节点 = 一次尝试（在这个父状态下试了什么、结果如何、留下了什么新状态）
- 边   = 父子关系：从某个状态出发试出的下一步
- 叶子 = 当前还能继续扩展的攻击面

这棵树同时是探索记录和交接文档：失败的尝试也建节点，因为「这里试过、
为什么不行」对后来者与成功同样有用。

这里不是 MCTS：渗透没有便宜的 playout（一次模拟就是真打一次靶场），
访问次数没有统计意义，所以没有 UCB、没有回溯统计。

选哪个节点往下打由模型自己决定：每批把整棵树渲染给它，它挑一个 node_id
交回来。代码不预置动作、不排优先级 —— 权重只是写在树上的参考信息。

「群体」体现在三处：
1. 并行个体：一批同时展开 k 个个体，各从树里挑自己想接的状态
   （允许两人挑同一个节点：他们可能试出不同的子方向）
2. 信息交换：同队共享黑板，进展与死路互相可读（Group.squad）
3. 选择压力：节点权重按失败次数衰减（1.0 → 0.5 → 0），
   派单按个体战绩而非轮转（Group.pick_workers）

所有个体完全同质：没有阶段分工，也没有验证者 —— 打哪个状态由它自己从树里挑，
成果是否真的成立由外部判定（提交平台拿反馈），不在队内做二次复核。

每个 group 一棵树 + 一个独立 TeamLeader，互相看不到。
"""

import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

# 选人时的探索系数：越大越偏探索（新人更容易被采样），越小越偏深挖（战绩好的优先）。
# 只影响「派谁上场」，不影响「打哪个节点」—— 后者由 worker 自己决定。
DEFAULT_C = 1.2

# 已退役：旧的「同一动作被 N 个不同个体判死才剪枝」阈值。
# 现在由节点权重表达（失败一次 0.5、两次归零），参数保留仅为兼容旧调用。
DEFAULT_FAIL_PRUNE = 2

# 单个 group 一批同时展开的节点数上限（还受实际 worker 数约束）
DEFAULT_PARALLEL = 2

# 解析 worker 返回 JSON 时的兜底：优先 ```json 块，其次裸 JSON 对象
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)

# 动作归一化：去掉空白与常见标点，用于「跨个体同一个动作」的比对与去重。
# 不做归一化时，同一件事被写成 "扫 /admin"、"扫/admin"、"扫 admin" 会被当成三个
# 不同动作，去重失效、死路也回流不到原节点。
_PUNCT_RE = re.compile(r"[\s，。、；：,.;:!?！？\"'`（）()\[\]【】<>《》/\\|]+")


def norm_action(text: str) -> str:
    """动作文本归一化（比较与去重专用）。"""
    return _PUNCT_RE.sub("", (text or "").lower())[:120]


# ── 信息素类型 ──────────────────────────────────────────────────
#
# 每条尝试的结果都往黑板写一条「信息素」，带类型和权重。类型只描述
# 「这条信号是什么」（原始发现/假设/已控/已提权/新目标/已验证/死路），
# 不对应任何角色分工。
#
# 队伍只有一种身份：执行者（同质）。
#
# 分工交给树：谁打哪个状态由 worker 自己从树里挑，不再由「你是谁」决定。
# 早先按 recon/entry/privesc/lateral 分角色，是因为没有树时只能靠身份去重；
# 现在树本身就是去重与交接的载体，角色反而成了粗粒度的替代品
# （它挡不住「同一个状态被两个人各试一遍」，树上的失败记录能）。
#
# 所有个体完全同质：没有验证者，也没有阶段角色。目标是否真的拿到，由
# 外部判定（提交平台拿反馈）确认，不在队内做二次复核。
#
# 信息素类型。每条尝试的结果都按它归类，写进黑板供他人参考。
PHEROMONES = {
    "recon":      "原始侦察发现：端口/路径/参数/版本/指纹",
    "hypothesis": "漏洞假设：某个点可能可打（还没打通）",
    "access":     "已获得访问：shell / 会话 / 可用凭据",
    "privilege":  "已提权：root / 管理员",
    "target":     "新目标：内网主机、新端点、新网段",
    "verified":   "已确认的成果：flag / 关键数据（外部平台判定通过）",
    "deadend":    "死路：这条路不通",
}

# 每个类型的半衰期（秒）。渗透里不同类型衰减速度完全不同：
#   - 端口开放状态几小时不变 → 长
#   - 漏洞假设需要尽快验证，目标可能被修 → 短
#   - 死路永不过期（打过一次打不开就是打不开）
# 0 表示不衰减。
PHEROMONE_HALF_LIFE = {
    "recon": 3600.0,
    "hypothesis": 900.0,
    "access": 600.0,
    "privilege": 1800.0,
    "target": 3600.0,
    "verified": 600.0,
    "deadend": 0.0,
}

# 动作 → 信息素类型的识别词表，仅作兜底：优先级高于它的仍然是
# worker 在 JSON 里显式声明的 type。
_PHEROMONE_WORDS = (
    ("target", ("内网", "新主机", "新网段", "跳板", "隧道", "pivot",
                "横向", "凭证复用", "复用凭证")),
    ("privilege", ("提权", "sudo", "suid", "内核漏洞", "root 权限", "管理员权限",
                   "计划任务", "服务配置", "getsystem", "令牌窃取")),
    ("access", ("shell", "回连", "会话", "登录成功", "拿到凭据", "上马", "webshell",
                "反弹", "会话已控")),
    ("hypothesis", ("注入", "sql", "ssrf", "rce", "上传", "弱口令", "爆破",
                    "exploit", "poc", "cve", "反序列化", "xss", "越权", "csrf",
                    "文件包含", "路径穿越", "任意文件读取", "疑似", "可能存在")),
    ("recon", ("扫描", "侦察", "探测", "指纹", "端口", "目录", "robots", "banner",
               "版本", "首页", "参数枚举", "nmap", "whois", "子域名", "源码")),
)


def decayed_weight(weight: float, ptype: str, age: float) -> float:
    """按半衰期算当前权重。age 是信息素写入至今的秒数。"""
    half = PHEROMONE_HALF_LIFE.get(ptype, 0.0)
    if half <= 0:
        return float(weight)
    try:
        return float(weight) * (0.5 ** (max(0.0, age) / half))
    except Exception:
        return float(weight)


def derive_pheromone(action: str, parent: str = "", default: str = "") -> str:
    """从动作描述推断信息素类型（兜底，worker 声明的 type 优先）。"""
    text = (action or "").lower()
    if text:
        for ptype, words in _PHEROMONE_WORDS:
            for w in words:
                if w in text:
                    return ptype
    if default in PHEROMONES:
        return default
    return parent if parent in PHEROMONES else "recon"


# 兼容旧名字：外部仍按 kind 调用，语义已变成信息素类型
def derive_kind(action: str, parent_kind: str = "", candidate: bool = False) -> str:
    return derive_pheromone(action, parent_kind,
                            default="hypothesis" if candidate else "")


def next_kind(kind: str) -> str:
    """保留签名，语义已不再是「下一阶段」。

    线性推进已删除，这里只做一个保守兜底，避免调用方拿到非法的类型名。
    """
    return kind if kind in PHEROMONES else "recon"


# 尝试节点的权重档位。
#
# 权重表达「这条路还值不值得再试一次」，不是「它成立不成立」：
#   1.0  未试过，或试通了
#   1 - 1/N  试失败一次，还有换输入重试的价值
#   0.0  试失败 N 次，权重归零但节点保留 —— 后来者仍能看到「这里试过什么、
#        为什么不行」，只是不再优先派活。代码不禁止重试（换字典/换思路可能
#        下次就通），排序靠后即可。
#
# N = 当前小队规模：降多少由「这队有多少人」决定，不是写死的 0.5。
# 3 人的队里，一个人说不行只降 1/3 —— 另外两个人还有机会各试一次；
# 2 人的队里降 1/2，两次就耗尽。这样「归零」等价于「全队都试过且都不行」，
# 而不是「某个人试了两次」。
WEIGHT_EXHAUSTED = 0.0
DEFAULT_SQUAD_SIZE = 2          # 没有小队信息时的默认降档分母


@dataclass
class Node:
    """攻击链节点 —— 一次尝试及其结果。

    节点就是「在父状态上试了什么、结果如何」。成功和失败都建节点：
    失败节点告诉后来者这条路走过以及为什么不通，成功节点提供继续深挖的基点。
    这样整棵树既是探索记录，也是可交接的思路图。
    """

    id: str
    parent: Optional[str]
    # 尝试了什么（动作原文，可复制复现；root 为 "起点"）
    action: str = ""
    # 为什么试这个（依据：版本、报错、目录、指纹、前人线索）
    basis: str = ""
    # 尝试后确立的状态（成功时：已控主机 / 已获凭证 / 已知服务）
    state: str = ""
    # 观察到的结果（成功与失败都写；失败时就是「为什么不通」）
    result: str = ""
    # pending=尚未尝试（root） success=拿到成果 failed=未达成
    outcome: str = "pending"
    # 这条路的当前价值，见 WEIGHT_* 常量
    weight: float = 1.0
    # 被实际攻击过几次（决定失败时的权重档位）
    attempts: int = 0
    # 每次失败降多少。节点创建时按当批小队规模定下（1/N）并保持不变 ——
    # 队伍后来加了人或走了人，也不追改这条尝试已有的降档历史，
    # 否则权重会突然跳变，历史也就不可读了。
    fail_step: float = 0.5
    # 信息素类型（recon/hypothesis/access/privilege/target/verified）。
    # 只是分类标签：写进黑板供其他 worker 参考。
    kind: str = ""
    # 兼容旧字段：pending=待执行 done=已结算
    status: str = "pending"
    # 该节点被回传的次数
    visits: int = 0
    # 子树下观察到的最好分数（fitness），不是本节点自身分数
    best: float = 0.0
    # 本节点自身这一步拿到的分数
    self_score: float = 0.0
    # 证据指针（artifact 路径），供事后核对
    evidence: str = ""
    children: List[str] = field(default_factory=list)
    # 执行这一步的个体。用于把分数记到人头上（C 阶段战绩），也便于复现。
    worker_id: str = ""
    created_at: float = field(default_factory=time.time)

    @property
    def exhausted(self) -> bool:
        """权重归零：不推荐再试，但节点保留。"""
        return self.weight <= 0.0

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "parent": self.parent,
            "action": self.action,
            "basis": self.basis,
            "state": self.state,
            "result": self.result,
            "outcome": self.outcome,
            "weight": round(self.weight, 3),
            "attempts": self.attempts,
            "kind": self.kind,
            "status": self.status,
            "visits": self.visits,
            "best": round(self.best, 3),
            "self_score": round(self.self_score, 3),
            "evidence": self.evidence,
            "children": self.children,
            "worker_id": self.worker_id,
        }

    def to_snapshot(self) -> Dict:
        """完整字段导出（持久化用）。不四舍五入权重，反序列化可无损还原。"""
        return {
            "id": self.id,
            "parent": self.parent,
            "action": self.action,
            "basis": self.basis,
            "state": self.state,
            "result": self.result,
            "outcome": self.outcome,
            "weight": self.weight,
            "attempts": self.attempts,
            "fail_step": self.fail_step,
            "kind": self.kind,
            "status": self.status,
            "visits": self.visits,
            "best": self.best,
            "self_score": self.self_score,
            "evidence": self.evidence,
            "children": list(self.children),
            "worker_id": self.worker_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_snapshot(cls, data: Dict) -> "Node":
        def _f(key: str, default: float) -> float:
            try:
                return float(data.get(key, default))
            except (TypeError, ValueError):
                return default

        def _i(key: str, default: int) -> int:
            try:
                return int(data.get(key, default))
            except (TypeError, ValueError):
                return default

        children = data.get("children") or []
        if not isinstance(children, list):
            children = []
        return cls(
            id=str(data.get("id") or ""),
            parent=data.get("parent"),
            action=str(data.get("action") or ""),
            basis=str(data.get("basis") or ""),
            state=str(data.get("state") or ""),
            result=str(data.get("result") or ""),
            outcome=str(data.get("outcome") or "pending"),
            weight=_f("weight", 1.0),
            attempts=_i("attempts", 0),
            fail_step=_f("fail_step", 0.5),
            kind=str(data.get("kind") or ""),
            status=str(data.get("status") or "pending"),
            visits=_i("visits", 0),
            best=_f("best", 0.0),
            self_score=_f("self_score", 0.0),
            evidence=str(data.get("evidence") or ""),
            children=[str(c) for c in children],
            worker_id=str(data.get("worker_id") or ""),
            created_at=_f("created_at", time.time()),
        )


def _atomic_write_json(path: Path, data: Dict) -> None:
    """原子写 JSON：同目录临时文件 → fsync → os.replace。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.",
                                    suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class Tree:
    """一棵攻击链树。**自身线程安全**：读写都在 self._lock 内完成。

    树上每个节点都是一次尝试（成功或失败），没有独立的「候选池」：
    worker 在某个节点下试了什么，就直接挂成它的子节点。于是「想过但没打」
    与「打过但不成」都留在树上，后来者读树即可接手。
    """

    def __init__(self, goal: str, squad_size: int = DEFAULT_SQUAD_SIZE,
                 store_path: Optional[Path] = None):
        self.goal = goal
        # JSON 持久化路径（None = 只在内存里）。挂上后每次节点/权重变更都会
        # 原子重写这份文件；get_tree 优先从它加载，实现跨进程/重启续用。
        self.store_path: Optional[Path] = Path(store_path) if store_path else None
        # 小队规模决定「一次失败降多少」：降 1/N，N 次归零。
        # 可在 set_squad_size 里随实际人数变化；已有节点保留自己的降档历史
        # （见 Node.fail_step），不会被后来的规模变化追改。
        self.squad_size = max(1, int(squad_size))
        # 树自己保证并发安全，不依赖调用方持有外部锁。
        # 必须用 RLock：expand 内部会调 retry_attempt，两者都要加锁。
        # 锁的临界区都很短（查重 + 建节点 / 遍历渲染），不构成瓶颈；
        # 真正长的操作（worker 跑 100 轮）在锁外。
        self._lock = threading.RLock()
        self.nodes: Dict[str, Node] = {}
        root_id = self._new_id()
        self.nodes[root_id] = Node(id=root_id, parent=None,
                                   action="起点", state=f"目标: {goal}")
        self.root_id = root_id
        # 正被某个 worker 探索的节点：选点时排除，避免同一节点被并行重复派活。
        # 兼容字段：早期用于「同一节点不重复派单」，模型自选后不再写入。
        self.active: Set[str] = set()

        # 已拿到的目标标记。挂在这里而不是 Group 上：树是跨批累积的载体，
        # 目标进度也是同一层级的事实，小队级（而非某一次运行级）拥有它。
        # 键是归一化后的值，用来去重 —— 「flag1」与「flag10」互相包含，
        # 用包含匹配会把两个目标算成一个，直接导致提前收工，所以只做全等。
        # 值保留原始写法，便于展示。
        self.marks: Dict[str, str] = {}
        self.marks_required: int = 1
        self.mark_hint: str = ""

        # 跳板通道（pivot）：多阶段/内网题的「入场券」。
        # 访问通道原本只存在于打穿边界的那个 worker 的会话里 —— 它一被回收 /
        # 崩溃 / 截断，入场券就跟着丢了。把它们物化成树上的公共资产后，
        # 任何 worker（包括换过血的）都能借道；老 worker 可以放心回收。
        # 不用 Node 表示：通道不是「一次尝试」，而是可反复使用的基础设施。
        self.pivots: List[Dict] = []
        self._pivot_seq: int = 0

    # 跳板通道
    def add_pivot(self, listen: str, proxy_type: str = "socks5",
                  via_host: str = "", cred: str = "", note: str = "",
                  worker_id: str = "") -> Dict:
        """登记一条跳板通道。同一 listen 重复登记按更新处理（幂等）。"""
        listen = (listen or "").strip()
        if not listen:
            raise ValueError("pivot 需要 listen（监听地址，如 127.0.0.1:1080）")
        fields = {
            "proxy_type": (proxy_type or "socks5").strip()[:20],
            "via_host": (via_host or "").strip()[:120],
            "cred": (cred or "").strip()[:160],
            "note": (note or "").strip()[:300],
        }
        with self._lock:
            for p in self.pivots:
                if p.get("listen") == listen[:200]:
                    p.update({k: v for k, v in fields.items() if v})
                    if worker_id:
                        p["worker_id"] = worker_id
                    self._persist_locked()
                    return dict(p)
            self._pivot_seq += 1
            pivot = {"pivot_id": f"p{self._pivot_seq}", "listen": listen[:200],
                     **fields, "worker_id": worker_id, "created_at": time.time()}
            self.pivots.append(pivot)
            self._persist_locked()
            return dict(pivot)

    def list_pivots(self) -> List[Dict]:
        with self._lock:
            return [dict(p) for p in self.pivots]

    # ── JSON 持久化 ──────────────────────────────────────────────
    def attach_store(self, path) -> None:
        """挂上持久化路径（之后每次变更都会原子写盘）。"""
        self.store_path = Path(path) if path else None

    def to_snapshot(self) -> Dict:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> Dict:
        return {
            "version": 1,
            "goal": self.goal,
            "squad_size": self.squad_size,
            "root_id": self.root_id,
            "marks": dict(self.marks),
            "marks_required": self.marks_required,
            "mark_hint": self.mark_hint,
            "pivots": [dict(p) for p in self.pivots],
            "pivot_seq": self._pivot_seq,
            "nodes": {nid: n.to_snapshot() for nid, n in self.nodes.items()},
        }

    def _persist_locked(self) -> None:
        """把当前树原子写盘。调用方必须已持有 self._lock。

        写盘失败不抛出：树的权威副本在内存里，落盘只是持久化增强，不能
        因为磁盘问题让一次尝试挂树失败。
        """
        if not self.store_path:
            return
        try:
            _atomic_write_json(self.store_path, self._snapshot_locked())
        except Exception:
            pass

    def save(self) -> None:
        with self._lock:
            self._persist_locked()

    @classmethod
    def from_snapshot(cls, data: Dict, store_path=None) -> "Tree":
        """从持久化 JSON 还原。结构不完整时尽可能还原，不抛异常给调用方。"""
        goal = str(data.get("goal") or "")
        try:
            squad_size = max(1, int(data.get("squad_size") or DEFAULT_SQUAD_SIZE))
        except (TypeError, ValueError):
            squad_size = DEFAULT_SQUAD_SIZE
        tree = cls(goal, squad_size=squad_size, store_path=store_path)
        raw_nodes = data.get("nodes") if isinstance(data.get("nodes"), dict) else {}
        tree.nodes = {}
        for nid, nd in raw_nodes.items():
            if not isinstance(nd, dict):
                continue
            node = Node.from_snapshot(nd)
            if node.id:
                tree.nodes[node.id] = node
        root_id = data.get("root_id")
        if root_id in tree.nodes:
            tree.root_id = root_id
        elif tree.nodes:
            tree.root_id = next(iter(tree.nodes))
        if tree.root_id not in tree.nodes:
            # 文件损坏到没有节点：回退到一棵空树（保留 goal）
            fresh = cls(goal, squad_size=squad_size, store_path=store_path)
            return fresh
        marks = data.get("marks")
        if isinstance(marks, dict):
            tree.marks = {str(k): str(v) for k, v in marks.items()}
        try:
            tree.marks_required = max(1, int(data.get("marks_required") or 1))
        except (TypeError, ValueError):
            tree.marks_required = 1
        tree.mark_hint = str(data.get("mark_hint") or "")
        pivots = data.get("pivots")
        if isinstance(pivots, list):
            tree.pivots = [dict(p) for p in pivots if isinstance(p, dict)]
        try:
            tree._pivot_seq = int(data.get("pivot_seq") or len(tree.pivots))
        except (TypeError, ValueError):
            tree._pivot_seq = len(tree.pivots)
        return tree

    # 基础
    @staticmethod
    def _new_id() -> str:
        return "n" + uuid.uuid4().hex[:8]

    def get(self, node_id: str) -> Optional[Node]:
        return self.nodes.get(node_id)

    def _depth(self, node: Node) -> int:
        d = 0
        cur = node
        while cur.parent:
            d += 1
            cur = self.nodes.get(cur.parent)
            if cur is None:
                break
        return d

    # 选点排序逻辑已于「把树挂到 team 小队」时退役：
    # 现在 team_broadcast(tree=True) 把整棵树渲染给 worker，由模型自己挑节点，
    # 代码不再排序、不再派单。下面两段仅为留档，不要参照它推演当前行为 ——
    # 当前的可探索判据见 has_open_branches（独立实现，不依赖它们）。
    #
    # def select(self) -> Optional[Node]:
    #     """挑下一个要扩展的节点（单路）。
    #
    #     保留这个签名是因为「先跑一步看看」仍然有用；逻辑全部走 select_batch，
    #     避免两条选点规则各自演化、出现「单路和批量选出不同节点」的分歧。
    #     """
    #     picked = self.select_batch(1)
    #     return picked[0][0] if picked else None
    #
    # def select_batch(self, k: int = 1) -> List[Tuple[Node, str]]:
    #     """按「还值不值得看」排个序，取前 k 个（第二个元素恒为空串）。
    #
    #     **这不是派单**：选哪个节点打由 worker 自己决定（树会整棵渲染进
    #     任务文本）。这里只用于两处展示 —— attack_graph 的「仍可继续的方向」、
    #     以及 has_open_branches 的同口径判断。
    #
    #     排序规则：成功节点在前（有新发现值得深挖），其次起点，最后失败节点；
    #     同档内深的优先，再按权重。
    #
    #     返回 [(节点, "")]，长度 ≤ k。
    #     """
    #     k = max(1, int(k))
    #     # 可探索 = 权重还有价值、且当前没有别人正在它下面干活。
    #     # 权重归零的节点保留在树上供人阅读，但不再派活。
    #     with self._lock:
    #         return self._select_batch_locked(k)
    #
    # def _select_batch_locked(self, k: int) -> List[Tuple[Node, str]]:
    #     ready = [n for n in self.nodes.values()
    #              if n.weight > 0 and n.status != "pruned"
    #              and n.id not in self.active]
    #     if not ready:
    #         return []
    #
    #     # 排序：成功节点优先（有新发现值得深挖），其次未开始的根，最后失败节点
    #     # （可换输入重试一次）。同组内先深的（沿着已走通的路往下）、再权重高的。
    #     def _key(n: Node) -> Tuple[int, int, float, float]:
    #         rank = (0 if n.outcome == "success"
    #                 else 1 if n.outcome == "pending" else 2)
    #         return (rank, -self._depth(n), -n.weight, n.created_at)
    #
    #     ready.sort(key=_key)
    #     # 空 hint：具体动作由 worker 在该节点下自行尝试，代码不再预置动作。
    #     return [(n, "") for n in ready[:k]]

    # 扩展与回传
    def release_node(self, node_id: str) -> None:
        """worker 结算完毕，节点不再被占用。"""
        self.active.discard(node_id)

    def expand(self, parent: Node, action: str, state: str = "",
               score: float = 0.0, *, basis: str = "", result: str = "",
               outcome: str = "", evidence: str = "",
               candidates: Optional[List[str]] = None,
               worker_id: str = "", kind: str = "") -> Node:
        """在 parent 下挂一个尝试节点。

        同一父节点下已有同名动作 → 视为重试，走权重降档；否则新建节点：
        成功得 1.0，首次失败得 1 - 1/N（N = 当批小队规模）。成功与失败都建
        节点，因为树既是探索记录也是交接文档 —— 失败节点要告诉后来者
        「这里试过、为什么不行」。

        candidates 参数仅为兼容旧调用保留，已不再使用：试什么由 worker
        自己决定，结果作为子节点挂上来。
        """
        action = (action or "").strip() or "未命名动作"
        if not outcome:
            outcome = "success" if score > 0.05 else "failed"
        key = norm_action(action)
        # 查重与新建必须在同一把锁内：否则两个线程同时判定「没有同名动作」，
        # 会各建一个节点，去重失效（实测 4 线程并发时 30 次里 16 次失效）。
        with self._lock:
            for cid in parent.children:
                child = self.nodes.get(cid)
                if child is not None and norm_action(child.action) == key:
                    return self.retry_attempt(
                        child, result=result, evidence=evidence,
                        outcome=outcome, score=score, worker_id=worker_id)
            return self._create_child(
                parent, action=action, basis=basis, state=state, result=result,
                outcome=outcome, evidence=evidence, worker_id=worker_id,
                kind=kind, score=score)

    def _create_child(self, parent: Node, *, action: str, basis: str, state: str,
                      result: str, outcome: str, evidence: str,
                      worker_id: str, kind: str, score: float) -> Node:
        """真正建节点。调用方必须已持有 self._lock。"""
        ok = outcome == "success"
        step = self.fail_step()
        child = Node(
            id=self._new_id(),
            parent=parent.id,
            action=action[:300],
            basis=basis[:600],
            state=state[:600],
            result=result[:800],
            outcome="success" if ok else "failed",
            weight=1.0 if ok else max(0.0, 1.0 - step),
            attempts=1,
            # 把「这次失败降多少」钉在节点上：队伍后来扩编/缩编都不追改
            # 这条尝试的历史，权重才不会突然跳变。
            fail_step=step,
            # Node.kind 存的是信息素类型（这条产出是什么），不是身份。
            kind=(kind if kind in PHEROMONES
                  else derive_pheromone(action, parent.kind)),
            status="done",
            self_score=max(0.0, min(1.0, float(score))),
            best=max(0.0, min(1.0, float(score))),
            evidence=evidence,
            worker_id=worker_id,
        )
        self.nodes[child.id] = child
        parent.children.append(child.id)
        if parent.status == "pending":
            parent.status = "done"
        # 父节点已被探索过：它不再是「待开始」的状态，而是「已确立」的基点。
        # 不置 success 会让起点每轮都被重新选中、反复派侦察。
        if parent.outcome == "pending":
            parent.outcome = "success"
        self._persist_locked()
        return child

    def set_squad_size(self, n: int) -> None:
        """设定当批小队规模：之后新建的失败节点按 1/n 降档。

        只影响**之后**创建的节点。已存在的节点保留自己当初的 fail_step ——
        队伍规模变化不该追改历史权重，否则同一棵树在不同批次读出来的
        权重会不一致，交接时就说不清了。
        """
        with self._lock:
            self.squad_size = max(1, int(n))
            self._persist_locked()

    def fail_step(self) -> float:
        """本次失败降多少 = 1 / 小队规模。"""
        with self._lock:
            return 1.0 / max(1, int(self.squad_size))

    def retry_attempt(self, node: Node, *, result: str = "", evidence: str = "",
                      outcome: str = "failed", score: float = 0.0,
                      worker_id: str = "") -> Node:
        """再试一次已有尝试：权重按次数降档，节点保留供后来者阅读。

        每次失败降 node.fail_step（创建时定下的 1/N），降 N 次归零。
        用 attempts × step 一次性算出，而不是「在上一次基础上减」 ——
        前者幂等，重放同一个结果不会把权重越减越低。
        归零后仍可被模型主动重试（prompt 层引导，代码不硬拦），只是排序垫底。
        """
        with self._lock:
            node.attempts += 1
            if outcome == "success":
                node.outcome = "success"
                node.weight = 1.0
            else:
                step = node.fail_step or self.fail_step()
                node.weight = max(0.0, 1.0 - node.attempts * step)
            if result:
                node.result = ((node.result + " / ") if node.result else "") + result[:600]
            if evidence:
                node.evidence = evidence
            if score:
                node.self_score = max(0.0, min(1.0, float(score)))
                node.best = max(node.best, node.self_score)
            if worker_id:
                node.worker_id = worker_id
            self._persist_locked()
            return node
    def has_open_branches(self) -> bool:
        """是否还有值得继续探索的节点（只读判「收工」用）。

        判据：权重未归零、未剪枝、且当前没被占用。这是**唯一**的可探索判定，
        与已退役的 select_batch 无调用关系。
        """
        with self._lock:
            return any(n.weight > 0 and n.status != "pruned"
                       and n.id not in self.active
                       for n in self.nodes.values())

    def open_nodes(self) -> List["Node"]:
        """可探索节点列表（与 has_open_branches 同一判据）。

        供派活时决定「本批派几个人」：可探索节点数就是天然并行上限 ——
        派出超过它的人数，多出来的人只能原地重复。返回权重降序，方便
        调用方按顺序分配首选节点。
        """
        with self._lock:
            out = [n for n in self.nodes.values()
                   if n.weight > 0 and n.status != "pruned"
                   and n.id not in self.active]
        out.sort(key=lambda n: (-n.weight, -n.created_at))
        return out

    def backpropagate(self, node: Node, score: float) -> None:
        """沿路径把分数传到根：visits+1，best 取子树最好值。"""
        with self._lock:
            self._backpropagate_locked(node, score)
            self._persist_locked()

    def _backpropagate_locked(self, node: Node, score: float) -> None:
        cur: Optional[Node] = node
        while cur is not None:
            cur.visits += 1
            if score > cur.best:
                cur.best = score
            cur = self.nodes.get(cur.parent) if cur.parent else None

    # 查询
    def best_path(self) -> List[Node]:
        """当前最优攻击链。

        有 verified 节点时从它回溯到根 —— 那是明确拿到目标的链。没有时退化
        为沿 best 最高的子节点贪心向下。
        """
        with self._lock:
            return self._best_path_locked()

    def _best_path_locked(self) -> List[Node]:
        verified = [n for n in self.nodes.values()
                    if n.kind == "verified" and n.self_score > 0]
        if verified:
            leaf = max(verified, key=lambda n: (n.best, n.self_score))
            path: List[Node] = []
            cur: Optional[Node] = leaf
            while cur is not None:
                path.append(cur)
                cur = self.nodes.get(cur.parent) if cur.parent else None
            path.reverse()
            return path

        path = []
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

    def record_mark(self, mark: str, evidence: str = "") -> bool:
        """记一个已拿到的目标，返回是否新增。
        「flag1」和「flag10」互相包含，用包含匹配会把两个目标算成一个，
        直接导致提前收工。
        同一目标的不同写法靠任务提示约束（要求用简短稳定的 id），
        不靠代码猜。
        """
        key = norm_action(mark or "")
        if not key:
            return False
        with self._lock:
            if key in self.marks:
                return False
            self.marks[key] = (mark or "").strip()[:120]
            self._persist_locked()
            return True

    def marks_done(self) -> bool:
        """目标是否拿全。单目标模式下与 score 达标等价，由调用方决定用哪个。"""
        return len(self.marks) >= max(1, int(self.marks_required))

    def marks_text(self, limit: int = 8) -> str:
        got = list(self.marks.values())
        if not got:
            return "（暂无）"
        shown = "、".join(got[:limit])
        if len(got) > limit:
            shown += f" 等 {len(got)} 个"
        return shown

    def stats(self) -> Dict:
        with self._lock:
            return self._stats_locked()

    def _stats_locked(self) -> Dict:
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
            "pivots": self.list_pivots(),
            "best_path": [
                {"action": n.action, "state": n.state[:120], "kind": n.kind,
                 "score": round(n.self_score, 2), "evidence": n.evidence}
                for n in self.best_path()
            ],
            "nodes": [n.to_dict() for n in ordered[:limit]],
        }

@dataclass
class Pheromone:
    """黑板的一条信息素。

    作用是让 worker 看到队友发现了什么。与普通日志的区别在于三件事 ——
    类型（是哪类信号）、权重（值不值得动）、半衰期（什么时候过期）。

    存在 Group 内存里而不是只靠 mailbox：mailbox 按 task_id/squad 过滤，
    而结算发生在任务结束之后（此时取不到当前任务），写进去的记录查不出来。
    内存里这份是权威数据，mailbox 只作投影。
    """

    seq: int
    ptype: str
    weight: float
    text: str
    action: str = ""
    node_id: str = ""
    sender: str = ""
    created_at: float = field(default_factory=time.time)

    def current_weight(self, now: Optional[float] = None) -> float:
        now = time.time() if now is None else now
        return decayed_weight(self.weight, self.ptype, now - self.created_at)

    def to_dict(self) -> Dict:
        return {
            "seq": self.seq,
            "type": self.ptype,
            "weight": round(self.weight, 3),
            "now": round(self.current_weight(), 3),
            "text": self.text[:160],
            "action": self.action[:80],
            "node": self.node_id,
            "sender": self.sender,
        }


class Group:
    """一个渗透小组：独立 TeamLeader + 独立树 + 独立 worker 组。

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
        self.tree = Tree(goal)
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
        # 选人时的探索系数（均值 + 探索项），只影响派谁、不影响打哪
        self.pick_c = float(c)
        # 已退役的剪枝阈值，仅为兼容保留（权重机制已取代它）
        self.fail_prune = DEFAULT_FAIL_PRUNE
        # 连续几批没有任何个体交出可归位的 node_id。用来识别「模型根本没按
        # 约定回传」这种整体失效：不代劳，但也不能无限空转烧预算，
        # 连续两批就收工并说明原因。
        self.no_progress_streak: int = 0
        # 信息素板：节点的产出信号。按写入顺序追加，
        # 每条带类型/权重/写入时间；current_weight() 按半衰期实时折算。
        self.pheromones: List[Pheromone] = []
        # 暂停（与结束分开）：预算用完/时间用完只是「这一轮没跑完」，
        # 树、黑板上的死路都还在，可以带同一个 group_id
        # 再调一次 attack_solve 接着跑。finished 才是真的没得做了。
        self.paused: bool = False
        self.pause_reason: str = ""
        # 多目标进度：真正的存储与去重规则在 Tree 上（小队级事实）。
        # marks 是同一个 dict 的引用；两个标量用 property 转发，
        # 否则「外部设置 group.marks_required」不会影响 tree 上的判定。

    # 信息素板：尝试产出的信号摘要，worker 从这里读
    def emit(self, ptype: str, weight: float, text: str, action: str = "",
             node_id: str = "", sender: str = "") -> Pheromone:
        """往信息素板写一条。类型非法时降级为 recon，权重夹到 0-1。"""
        if ptype not in PHEROMONES:
            ptype = "recon"
        try:
            w = max(0.0, min(1.0, float(weight)))
        except (TypeError, ValueError):
            w = 0.0
        ph = Pheromone(seq=len(self.pheromones) + 1, ptype=ptype, weight=w,
                       text=(text or "")[:400], action=(action or "")[:200],
                       node_id=node_id, sender=sender)
        self.pheromones.append(ph)
        return ph

    def board_snapshot(self, limit: int = 20) -> List[Dict]:
        return [p.to_dict() for p in self.pheromones[-limit:]]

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

        排序键是「均值 + 探索项」。没上过场的个体排最前
        （按声明顺序），保证每个个体都被采样一次 —— 否则一旦某个个体开局
        运气好，它就永久霸占所有派单，群体退化成单一个体。

        这就是「群体」在个体层面的选择压力：低均值的个体只能靠探索项
        抢到机会，而探索项随它的上场次数被摊薄。
        """
        pool = list(self.worker_ids)
        if not pool:
            return []
        k = max(1, min(int(k), len(pool)))
        return self._rank_workers(pool)[:k]

    def _rank_workers(self, pool: List[str]) -> List[str]:
        """按战绩 + 探索项排序候选个体（不截断）。

        与 pick_workers 共用同一套排序键：新人优先（保证每个个体都被采样
        一次），其后按「均值 + 探索项」降序。抽出来是为了让调用方能对
        任意子集用同一套标准排序。
        """
        if not pool:
            return []
        total = sum(self.worker_stats.get(w, {}).get("tasks", 0.0) for w in pool)

        def key(item: Tuple[int, str]):
            i, w = item
            st = self.worker_stats.get(w)
            if not st or st["tasks"] <= 0:
                return (0, float(i))        # 新人优先，按声明顺序
            mean = st["score_sum"] / st["tasks"]
            bonus = self.pick_c * math.sqrt(math.log(total + 1.0) / (st["tasks"] + 1.0))
            return (1, -(mean + bonus))     # 升序：均值+探索大的先出

        return [w for _, w in sorted(enumerate(pool), key=key)]

    # 目标进度转发到 Tree —— 小队级事实归树所有，Group 只是同一份数据的入口
    @property
    def marks_required(self) -> int:
        return self.tree.marks_required

    @marks_required.setter
    def marks_required(self, v: int) -> None:
        self.tree.marks_required = max(1, int(v))

    @property
    def mark_hint(self) -> str:
        return self.tree.mark_hint

    @mark_hint.setter
    def mark_hint(self, v: str) -> None:
        self.tree.mark_hint = str(v or "")

    def record_mark(self, mark: str, evidence: str = "") -> bool:
        return self.tree.record_mark(mark, evidence)

    def marks_done(self) -> bool:
        return self.tree.marks_done()

    def marks_text(self, limit: int = 8) -> str:
        return self.tree.marks_text(limit)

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
        {"attempts": [
          {"action": "扫端口", "basis": "指纹是旧版 nginx",
           "outcome": "failed", "result": "只开 80/443", "evidence": "ev/1.txt"},
          {"action": "弱口令 admin:admin", "basis": "后台无验证码",
           "outcome": "success", "state": "进入后台", "score": 0.4,
           "evidence": "ev/2.txt", "kind": "access"}
        ]}
    兼容旧格式（action/state/score/candidates/deadend）由结算侧转成一条尝试。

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
    # 统一成 "动作 || 原因" 的字符串，交由结算侧建失败节点。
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

    # 尝试列表：worker 在一次任务里试过的每条路。
    #
    # 这是树的主要输入 —— 每条尝试都在父节点下建一个子节点（成功或失败），
    # 失败节点保留原因，让后来者知道这里试过、为什么不行。
    raw_attempts = data.get("attempts")
    attempts: List[Dict] = []
    if isinstance(raw_attempts, list):
        for a in raw_attempts[:12]:
            if not isinstance(a, dict):
                continue
            act = str(a.get("action") or a.get("path") or "").strip()
            if not act:
                continue
            flag = a.get("ok")
            if isinstance(flag, bool):
                success = flag
            else:
                verdict = str(a.get("outcome") or "").strip().lower()
                success = verdict in ("success", "ok", "found", "true", "1", "成功")
            kind_a = str(a.get("kind") or a.get("type") or "").strip().lower()
            attempts.append({
                "action": act[:300],
                "basis": str(a.get("basis") or a.get("why") or "")[:600],
                "state": str(a.get("state") or a.get("finding") or "")[:600],
                "result": str(a.get("result") or a.get("observed")
                              or a.get("reason") or "")[:800],
                "outcome": "success" if success else "failed",
                "score": _score(a.get("score")),
                "evidence": str(a.get("evidence") or "")[:300],
                "kind": kind_a if kind_a in PHEROMONES else "",
            })

    return {
        "ok": bool(data.get("ok")),
        "action": str(data.get("action") or "")[:300],
        "state": str(data.get("state") or "")[:600],
        "score": _score(data.get("score")),
        "evidence": str(data.get("evidence") or "")[:300],
        # 模型自己挑的父节点：这次尝试挂在它下面。
        # 比 task_token 更可信 —— 树是共享日志，选哪个状态由模型判断。
        "node_id": str(data.get("node_id") or "").strip()[:40],
        # 已废弃：早期是「领活」模式用 token 归位，现在只认 node_id。
        # 保留解析是为了不因旧格式报错（值不会被任何地方读取）。
        "task_token": str(data.get("task_token") or "")[:40],
        "no_task": bool(data.get("no_task")),
        # 拿到了哪个目标（形态由调用方定义：flag / 凭证 / root / 数据 …）。
        # 空串表示这一步没有拿到目标。
        "mark": str(data.get("mark") or "")[:120],
        # 信息素类型：这条产出是原始发现/假设/已控/已提权/新目标/已验证。
        # 写进黑板供他人参考。
        "type": (str(data.get("type") or "").strip().lower()
                 if str(data.get("type") or "").strip().lower() in PHEROMONES else ""),
        "candidates": [str(c)[:120] for c in (data.get("candidates") or [])][:8],
        # 死路回流：worker 自己判定不可行的动作（可能带 "|| 原因"）。
        # 空串不占位，否则会被 norm_action 归一成空、在树上匹配到奇怪的节点。
        "deadend": dead_list[:8],
        # 尝试列表（新）：每条都会在父节点下建子节点
        "attempts": attempts,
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