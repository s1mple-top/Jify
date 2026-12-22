# -*- coding: utf-8 -*-
"""小队上的攻击树 —— 与黑板同层挂载的协作载体。
这里只提供「树这一层」的纯逻辑，派发与循环交给 team 现成的工具。
"""

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from attack_tree import ASSET_TYPES, Node, Tree, norm_action, parse_worker_result

# 失败降档分母固定为 2：每个节点失败 2 次权重归零，不随小队人数变化。
FAIL_DECAY_DENOM = 2

# 证据核验
#
# 分数由 worker 自报，但「有没有东西能证明」由代码判。三层，从强到弱：
#   1. ok=false 却给了分 → 归零（自相矛盾）
#   2. evidence 是路径 → 存在、非空、落在本次任务之后
#   3. evidence 是文本片段或缺失 → 无法核验，封顶 0.1
# 第 3 条是刻意留的口子：没写清楚不等于这条路不通，可能只是写得不好。
# 直接判 0 会把真实走过、只是没落盘的路记成死路，污染后续搜索。

_EVIDENCE_EXTS = (".txt", ".log", ".json", ".html", ".out", ".cap",
                  ".pcap", ".png", ".jpg", ".xml", ".csv", ".sql", ".md")


def _as_evidence_path(ev: str) -> str:
    """判断一段 evidence 文本是不是文件路径。是则返回原值，否则空串。"""
    ev = (ev or "").strip()
    if not ev or "\n" in ev or len(ev) > 400:
        return ""
    low = ev.lower()
    if any(low.endswith(ext) for ext in _EVIDENCE_EXTS):
        return ev
    # 没有后缀但看着像路径：含分隔符且不含空格
    if ("/" in ev or "\\" in ev) and " " not in ev:
        return ev
    return ""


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


def validate_evidence(parsed: Dict, since: float) -> Dict:
    """就地校验并修正分数，返回 parsed。

    只做「压低分数 + 标注 evidence_note」，不改写 outcome：
    「没留下可核验的证据」与「这条路确实走不通」是两回事，判成 failed
    会让一条真走过的路在树上被标死（下一批 worker 见「失败」就跳过）。
    """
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
            parsed["score"] = min(score, 0.1)
            parsed["evidence_note"] = why
            return parsed
        parsed["evidence_verified"] = True
        return parsed

    parsed["score"] = min(score, 0.1)
    parsed["evidence_note"] = ("证据是文本片段，无法核验" if ev
                               else "没有提供 evidence")
    return parsed


# 渲染

def _children_hint(node: "Node", nodes: Dict, folded: Optional[set] = None) -> str:
    """给节点加一行「子节点消耗情况」，让模型不用自己数。

    `w=1` 只说明这个状态本身成立，不代表下面还有没试过的方向。一个已经
    试了 5 个方向全失败的状态，和刚展开、还没试过的状态，权重完全一样。
    只靠 `w=` 判断会反复挑中榨干的节点，所以在渲染时把消耗情况写出来。

    叶子节点（没有子节点）不出这一行 —— 它本身就是末端，提示反而是噪音。
    """
    kids = [nodes[c] for c in node.children if c in nodes]
    if not kids:
        return ""
    folded = folded or set()
    exhausted = sum(1 for k in kids if k.weight <= 0)
    alive = sum(1 for k in kids if k.weight > 0 and k.id not in folded)
    if alive > 0:
        names = "、".join(k.action[:20] for k in kids
                         if k.weight > 0 and k.id not in folded)[:120]
        return (f"↳ {len(kids)} 个方向试过，{exhausted} 个已耗尽；"
                f"还有 {alive} 个可继续：{names}")
    return f"↳ {len(kids)} 个方向全部试过且已耗尽 —— 这个状态没有已知活路了"


# 叶子折叠：树长到几十个节点后，全量渲染（每条带 why/得到/结果/证据）
# 会到 6 万字符量级，worker 的注意力被稀释。规则是保守的 ——
# 有子节点的「主干」（拿到目标的那条链）永远显示；没有子节点的叶子只有
# 最近 N 个显示全量，其余折叠成一行摘要。旧叶子相当于「已结算、没人再接」
# 的枝，折叠不影响正在打的主干。
LEAF_FOLD_KEEP = 24


def render_for_worker(tree: Tree, max_depth: int = 0,
                      fold_leaves: bool = True) -> str:
    """把整棵树渲染成 worker 能读的文本（带 node_id）。

    worker 要自己挑一个节点往下打，所以必须看得到每条尝试的依据、完整结果
    和证据路径，否则没法判断哪条路值得跟。这是它与「简图」的根本区别。

    fold_leaves=True 时把「旧叶子」折叠成摘要行（见 LEAF_FOLD_KEEP）：
    主干（有子节点）和最近 KEEP 个叶子仍全量显示，并在开头给出总数。
    """
    lock = getattr(tree, "_lock", None)
    if lock is not None:
        with lock:
            return _render_locked(tree, max_depth, fold_leaves)
    return _render_locked(tree, max_depth, fold_leaves)


def _render_locked(tree: "Tree", max_depth: int,
                   fold_leaves: bool = True) -> str:
    nodes = tree.nodes
    root = nodes.get(tree.root_id)
    if root is None:
        return "(攻击树尚未初始化)"

    out: List[str] = []

    # 折叠集：旧叶子（无子节点、非 root、created_at 排在 LEAF_FOLD_KEEP 之后）。
    # 拿到目标的节点（kind=verified/target、或 self_score 高）永不折叠 ——
    # 它们是「已确立的成果」，不是没人再接的枝。
    folded: set = set()
    if fold_leaves:
        def _valuable(n) -> bool:
            return (n.kind in ("verified", "target")
                    or getattr(n, "self_score", 0.0) >= 0.8)
        leaves = [n for n in nodes.values()
                  if not n.children and n.id != tree.root_id
                  and not _valuable(n)]
        leaves.sort(key=lambda n: -getattr(n, "created_at", 0.0))
        folded = {n.id for n in leaves[LEAF_FOLD_KEEP:]}
        store = getattr(tree, "store_path", None)
        where = f"；完整树：{store}" if store else ""
        out.append(
            f"# 共 {len(nodes)} 个节点，本视图显示 "
            f"{len(nodes) - len(folded)} 个，折叠 {len(folded)} 个已结算旧叶子"
            + (f"（只显示最近 {LEAF_FOLD_KEEP} 个叶子 + 全部主干）" if folded else "")
            + where)
        out.append("")

    piv = getattr(tree, "list_pivots", None)
    pivots = piv() if callable(piv) else []
    if pivots:
        out.append("## 可用跳板通道（树上的公共资产，不依赖原 worker 存活）")
        for p in pivots:
            line = (f"- {p.get('pivot_id') or '?'} [{p.get('proxy_type') or 'socks5'}] "
                    f"listen={p.get('listen') or ''}")
            if p.get("via_host"):
                line += f" via={p['via_host']}"
            if p.get("cred"):
                line += f" cred={p['cred']}"
            if p.get("note"):
                line += f" — {p['note']}"
            out.append(line)
        out.append("（借道方式自选：proxychains / curl --socks5 / ssh -D 等；"
                   "通道失效或换了新端口时用 pivot_register 更新同一 listen）")
        out.append("")

    assets_fn = getattr(tree, "list_assets", None)
    assets = assets_fn() if callable(assets_fn) else []
    if assets:
        out.append("## 已知资产（树上的公共事实，可反复引用；重复上报已自动合并）")
        type_order = {t: i for i, t in enumerate(ASSET_TYPES)}
        assets = sorted(assets, key=lambda a: (type_order.get(a.get("type"), 9),
                                               str(a.get("key") or "")))
        for a in assets:
            data = a.get("data") or {}
            data_txt = json.dumps(data, ensure_ascii=False) if data else ""
            line = f"- {a.get('asset_key')}"
            if data_txt:
                if len(data_txt) > 300:
                    data_txt = data_txt[:297] + "..."
                line += f"  {data_txt}"
            src_nodes = a.get("nodes") or []
            if src_nodes:
                line += f"  （来自 {', '.join(src_nodes[:4])}{'…' if len(src_nodes) > 4 else ''}）"
            out.append(line)
        out.append("（节点里的 state 可能只写摘要，结构化事实以本区为准）")
        out.append("")

    def _walk(nid: str, depth: int) -> None:
        node = nodes.get(nid)
        if node is None:
            return
        if max_depth and depth > max_depth:
            return
        pad = "  " * depth
        # 权重按 1/2 递降，可能出现 0.5 这类值，用 2 位小数显示；
        # 用 :g 会把小数打成多位，读起来费力。
        w = f"{node.weight:.2f}".rstrip("0").rstrip(".")
        if node.outcome == "success":
            tag = (f"成功 w={w}" if getattr(node, "verified", True)
                   else f"成功(未核验) w={w}")
        elif node.outcome == "failed" and node.stale:
            tag = f"失败(旧环境) w={w}"
        elif node.outcome == "failed":
            tag = f"失败 x{node.attempts} w={w}"
        else:
            tag = f"起点 w={w}"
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
        if node.worker_id:
            out.append(f"{pad}    由 {node.worker_id} 完成")
        hint = _children_hint(node, nodes, folded)
        if hint:
            out.append(f"{pad}    {hint}")
        skipped = []
        for cid in node.children:
            if cid in folded:
                skipped.append(nodes.get(cid))
                continue
            _walk(cid, depth + 1)
        if skipped:
            brief = "；".join(
                (n.action or "")[:24] for n in skipped[:3] if n is not None)
            more = f" 等 {len(skipped)} 个" if len(skipped) > 3 else ""
            out.append(f"{pad}  …（折叠 {len(skipped)} 个旧叶子：{brief}{more}）")

    _walk(tree.root_id, 0)
    return "\n".join(out)


OUTPUT_CONTRACT = """## 输出格式（必须严格遵守）

只输出一个 JSON 对象：

```json
{{
  "node_id": "你选中的节点 id（就是树里行首那个 n...，原样抄）",
  "mark": "拿到了目标就必须填：填它的简短 id（如目标一、target-a）；没拿到才留空。只要 attempts 里任一 result 出现目标成果的原文，本字段就必须填（同一份交卷里），不能只写在 result 里；整份 JSON 只在真拿到时允许留空",
  "attempts": [
    {{
      "action": "试了什么（动作原文，能照着重放）",
      "target": "这条尝试打的目标的最短唯一标识（URL 路径 / 文件绝对路径 / host:port / elf:file#func…；提不出明确目标就留空）",
      "what": "动作类，一个短词：recon | brute | inject | read | write | upload | privesc | lateral | scan | fuzz",
      "basis": "为什么试这个（版本、报错、目录、指纹、线索）",
      "outcome": "success 或 failed",
      "result": "观察到什么；失败时写清为什么不行（报错原文、状态码）",
      "state": "成功时填：确立了新状态（已控什么、已获什么）+ 重建步骤（命令、地址、凭据、入口——后来者照着能重新把状态恢复出来）",
      "score": 0.4,
      "evidence": "证据文件路径（必须真实存在；用 evidence_path(action) 拿的规范路径）",
      "kind": "recon | hypothesis | access | privilege | target | verified",
      "force_new": false,
      "assets": [
        {{"type": "host | endpoint | cred | session", "key": "规范键", "data": {{}}}}
      ]
    }}
  ],
  "assets": [
    {{"type": "host | endpoint | cred | session", "key": "规范键", "data": {{}}}}
  ]
}}
```

每条尝试都会成为你选中节点下的一个子节点。失败的也要写，并写清原因 ——
后来的人靠它判断换个条件是否值得再试。

`assets` 是可跨批复用的结构化事实，节点 state 里只写摘要、细节放这里：
- `host`：key 填 IP/域名，data 如 `{{"ports":[22,80],"services":["ssh","http"],"os":"linux"}}`
- `endpoint`：key 填 URL，data 如 `{{"method":"POST","params":["user","pass"],"auth":false}}`
- `cred`：key 填可复用的凭据写法（如 `admin:password` 或密钥指纹），data 如 `{{"host":"10.0.0.5","service":"ssh"}}`
- `session`：key 填 主机-身份（如 `10.0.0.5-root`），data 如 `{{"kind":"shell","rebuild":"ssh root@10.0.0.5 密码 xxx"}}`

拿到新事实就写上（写在产生它的那条 attempt 的 assets 里，或顶层 assets），
同一个 type+key 重复上报会自动合并，不会产生重复条目。

`target` + `what` 是这条尝试的身份键：同一个目标 + 同一个动作类会被视为
同一件事，自动并入已有节点（不新建）。填写要求：
- 用能唯一标识的**最短形式**：URL 写完整路径（http://x/login.php）、文件写
  绝对路径（/entrypoint.sh）、主机写 IP:port、二进制写 elf:file#函数/主题
- 泛侦察（没有明确单一目标）就留空 —— 留空不会误合并，只是回落文本判定
- **逃生门**：如果你确认这条与树上已并入的那条不是同一件事（不同参数 /
  不同 payload / 不同入口），把该条 `force_new` 置 true，系统会跳过指纹
  合并、直接新建节点
"""


WORKPLAN_GENERAL = """## 本批工作方式

1. **从上面这棵树里挑一个节点**：选你觉得最有希望、或信息全的那个状态。
2. 从那个状态出发，自己决定试**哪些**方向（一到三个都行），一条条试完。
3. 证据落盘，然后交回结果，**在 JSON 里写清你选的是哪个 node_id**。

### 怎么读这棵树（选之前必看）

`w=` 是**这个状态本身**的价值，**不代表它下面还有没试过的方向**。
一个已经试了 5 个方向全失败的状态，和刚展开、还没动过的状态，`w=` 完全一样。

所以挑节点时必须往下看它的子节点。每个还有子节点的状态都带一行
`↳ ...` 总结，直接告诉你消耗到哪了：

```
↳ 5 个方向试过，4 个已耗尽；还有 1 个可继续：改模板
↳ 3 个方向全部试过且已耗尽 —— 这个状态没有已知活路了
```

优先级从高到低：

| 优先 | 什么样 | 为什么 |
| --- | --- | --- |
| 1 | **叶子节点**（没有子节点，或有 `↳ 还有 N 个可继续`） | 末端最有产出空间 |
| 2 | 子节点里有 `w=0.5` 的（失败一次，换输入可再试） | 有明确的下一次机会 |
| 3 | 子节点全是 `w=0` 的中间节点 | 已知活路耗尽，除非你有**全新**思路 |
| 4 | 反过来回上面两层重看 | 别在原地换姿势反复试 |

看到「全部试过且已耗尽」还想去接它，前提是你有**真的不同的打法**
（换协议、换字典、换漏洞类型）。只把同一个动作换个说法再试一次，算原地重复，
那一批等于白花。

标着 `失败(旧环境)` 的节点是目标环境重启/服务被关停之前的失败，权重已还原 ——
可以当作没试过重新评估，别因为一条旧失败记录就跳过它。

没有谁指定你该打哪，也没有人会替你挑 —— 你看得比代码清楚。"""


SCOUT_WORKPLAN = """## 本批工作方式（侦察兵批 —— 只做广度普查）

本批树里只有 root，没有可挑的节点：你是侦察兵，**只把攻击面摊开，不深挖、
不沿着发现继续往下打**。

1. 每条方向（端口 / 服务 / 路径 / 路由 / 指纹 / 常见泄露）试一次就换。
2. 每一条发现都作为一次尝试挂到 root 下（JSON 的 node_id 填树里 root 的 id）。
3. 发现可执行的入口（RCE 点、上传点、可复现漏洞）时，**只登记为节点**
   （kind 填 hypothesis 或 access，写清依据和下一步怎么打），到此为止，
   不要在本批里继续利用它 —— 那是下一批的工作。
4. 如果某条探测顺带直接拿到了最终目标，照常报 mark 并把证据落盘。"""


# 证据落盘目录：固定 /tmp 下的独立目录，不依赖进程 cwd（cwd 可能在任意
# 位置，甚至不存在/不可写）。校验侧同样把 /tmp 视为合法范围。
EVIDENCE_DIR = "/tmp/Jifyattack"


def ensure_evidence_dir() -> str:
    """确保证据目录存在，返回它的绝对路径。"""
    try:
        os.makedirs(EVIDENCE_DIR, exist_ok=True)
    except OSError:
        pass
    return EVIDENCE_DIR


def canonical_evidence_path(action: str) -> str:
    """同一条动作的规范证据路径：<EVIDENCE_DIR>/ev/<动作归一化后的短哈希>.txt。

    两个 worker 各自做同一动作时，用这个路径写证据 → 文件名一致 →
    现有的「证据路径相同」去重自然把它并成同一个节点（不用比文案）。
    """
    import hashlib
    key = norm_action(action or "")
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    d = ensure_evidence_dir()
    ev = os.path.join(d, "ev")
    try:
        os.makedirs(ev, exist_ok=True)
    except OSError:
        pass
    return os.path.join(ev, f"{digest}.txt")


def worker_cwd_block() -> str:
    """含证据落盘目录绝对路径的说明段。"""
    d = ensure_evidence_dir()
    return (
        "## 证据落盘目录\n\n"
        f"证据目录：`{d}`\n\n"
        "要留证据时先用 evidence_path(action) 拿到该动作的规范路径（同一条动作\n"
        "所有人拿到的路径相同，这样重复上报会被自动合并成同一个节点），再用\n"
        "write_file 写到那个路径，把它原样填进 evidence。\n"
        f"（路径形如 `{d}/ev/<短哈希>.txt`；没有调用过 write_file 就不要填 evidence，\n"
        "编出来的路径会让整条尝试被降分）\n"
    )


def task_text(tree: Tree, goal: str, extra: str = "",
              scout: bool = False) -> str:
    """拼出完整任务文本：目标 + 整棵树 + 工作方式 + 输出契约。

    `extra` 是调用方原本要派的任务内容，接在目标后面 —— 树是附加视图，
    不取代原有的任务描述。

    `scout=True` 用于树未展开时的侦察兵批：换用 SOP 专用工作方式，
    不再给「挑叶子 / 试一到三个方向」的通用指示（否则两边指令互相矛盾，
    侦察兵会直接一路打到底）。
    """
    tree_text = render_for_worker(tree)
    goal_block = f"{goal}" + (f"\n\n{extra}" if extra.strip() else "")
    workplan = SCOUT_WORKPLAN if scout else WORKPLAN_GENERAL
    return f"""## 目标
{goal_block}

## 当前攻击树

每个节点是一次尝试（成功或失败）。`w=` 表示这一条尝试原样再跑值不值得：
1 表示没试过或试通了。**每失败一次降 1/2，失败 2 次归零**。
归零只说明「这一条原样重跑没戏」，不代表该方向死了 —— 换输入属于新尝试，
会是一个新节点。行首的 `n...` 是节点 id。

```
{tree_text}
```

{worker_cwd_block()}

{workplan}

{OUTPUT_CONTRACT}"""


# 流式上报与派活计划
#
# 三档上报刻度（写进 ATTACK_WORKER_PROMPT，leader 侧由 _consume_tree_stream 消费）：
#   关键突破（凭证 / shell / 目标）→ 发生即报，[TREE] 消息进黑板立刻挂树
#   尝试判决（成 / 不成）          → 判决即报，同样走 [TREE]
#   进行中链（半成品）             → wrapup 时在交卷 JSON 里写清差什么
#
# 为什么：交卷 JSON 是唯一落盘通道时，worker 中途被截断/崩溃 = 整批归零。
# 把「挂树」从终点事件改成过程事件后，任何死法最多丢最后一段没上报的尾巴；
# 交卷 JSON 里的重复内容由 settle(skip_pairs=...) 按 attempt_key 幂等跳过。

STREAM_TAG = "[TREE]"


def parse_stream_message(text: str) -> Optional[Dict]:
    """解析一条黑板消息里的流式上报。

    约定：消息文本以 `[TREE]` 开头，后跟与交卷 JSON 同构的对象
    （至少含 node_id 与 attempts）。不符合约定的返回 None，不能抛异常 ——
    黑板上还有海量普通 message/post 噪声，扫描时必须静默跳过。
    """
    raw = (text or "").strip()
    if not raw.startswith(STREAM_TAG):
        return None
    parsed = parse_worker_result(raw[len(STREAM_TAG):])
    if parsed.get("parse_error"):
        return None
    if not str(parsed.get("node_id") or "").strip():
        return None
    if not parsed.get("attempts") and not parsed.get("action"):
        return None
    return parsed


def stream_missing_actions(text: str) -> List[str]:
    """[TREE] 上报里「success 但没填 evidence」的尝试 action 原文列表。

    action 保留完整原文（供批末对账匹配节点）；展示用的截断在调用方做。
    """
    parsed = parse_stream_message(text)
    if not parsed:
        return []
    out: List[str] = []
    for a in (parsed.get("attempts") or []):
        if not isinstance(a, dict):
            continue
        outcome = str(a.get("outcome") or "").strip().lower()
        if outcome not in ("success", "failed"):
            outcome = "success" if float(a.get("score") or 0) > 0.05 else "failed"
        if outcome == "success" and not str(a.get("evidence") or "").strip():
            out.append(str(a.get("action") or ""))
    return out


def stream_missing_evidence(text: str) -> str:
    """[TREE] 上报里「success 但没填 evidence」的尝试 → 返回提醒文案；没有则空串。

    给 team_post 用：消息照常写入黑板、照常挂树，但把缺证据这件事在工具
    返回值里当场告诉 worker（比系统提示词里隔几十轮才翻到更容易被遵守）。
    """
    missing = stream_missing_actions(text)
    if not missing:
        return ""
    shown = "；".join(x[:40] for x in missing)
    return ("这条 [TREE] 已挂树，但以下成功尝试没填 evidence，会记成未核验（分数压到 0.1）："
            + shown
            + "。请先用 write_file 落盘证据，再用同一 action 原文 + evidence 补报一次"
              " [TREE]（会补进原节点，不新增节点）。")


def find_batch_node(tree: Tree, worker_id: str, action: str,
                    since: float) -> Optional[Node]:
    """本批该 worker 做的同一动作的节点（任意父节点下），批末对账用。"""
    act = norm_action(action)
    if not act:
        return None
    for n in tree.nodes.values():
        if worker_id and n.worker_id and n.worker_id != worker_id:
            continue
        if n.created_at < since - 5:
            continue
        if norm_action(n.action) == act:
            return n
    return None


SCOUT_BRIEF_A = """## 本批角色：侦察兵 A（树还是空的，与队友并行分工）

只做**广度普查**的外围面：端口 / 服务 / 指纹 / 目录枚举 / 常见泄露
（.git、备份文件、swagger/API 文档、robots.txt）。每条方向试一下就换，
**不要在任何一点深挖**（发现了入口/漏洞只记下来，深挖是下一批的事）。

你的目标不是解题，是把树从 root 展开成有真实叶子的结构 —— 每一条发现都作为
一次尝试挂到 root 下（node_id 填树里 root 的 id），让下一批知道该往哪打。
"""

SCOUT_BRIEF_B = """## 本批角色：侦察兵 B（树还是空的，与队友并行分工）

只做**广度普查**的内容面：首页与各页面的功能点、表单与参数、JS 里出现的
接口/路径、源码与 HTML 注释、登录/注册/上传/搜索等交互入口、报错信息。
每条方向试一下就换，**不要在任何一点深挖**（发现了入口/漏洞只记下来，
深挖是下一批的事）。

你的目标不是解题，是把树从 root 展开成有真实叶子的结构 —— 每一条发现都作为
一次尝试挂到 root 下（node_id 填树里 root 的 id），让下一批知道该往哪打。
"""

# 兼容别名：单侦察兵时代的名字，默认用 A（外围面）。
SCOUT_BRIEF = SCOUT_BRIEF_A

# 树为空时最多派几个侦察兵：两个 —— 一个看外围（端口/目录/泄露），
# 一个看内容（页面/参数/JS/注释），分工不同不重复；三人以上同模型同视角，
# 等于同一份策略跑三遍。槽位多时也只派 2 个。
SCOUT_MAX = 2


def _classify_tactic(node: "Node") -> str:
    """按节点内容给出该叶子的打法简报（方法论维度的去相关）。"""
    blob = f"{node.action} {node.basis} {node.state} {node.result}".lower()
    kind = (node.kind or "").strip()
    if any(k in blob for k in (".git", ".svn", ".bak", "backup", "备份",
                               "源码", "source", "泄露")):
        return ("泄露/源码路径：先把手上的源码或配置恢复出来做代码级审计，"
                "从 sink 点倒推入口，不要盲猜路径")
    if kind in ("access", "privilege", "target"):
        return "已有立足点：优先沿此扩面（提权 / 横向 / 收割），不要回到入口重探"
    if re.search(r"cve-\d{4}|版本|version|banner|指纹", blob):
        return "指纹已明：先比对已知 CVE/EXP 做定向验证，不要手工盲 fuzz"
    if any(k in blob for k in ("登录", "后台", "admin", "login", "管理")):
        return "入口/后台：默认凭证与逻辑漏洞（越权、重置密码）优先，字典爆破其次"
    return "面枚举：把这个状态的入口 / 参数 / 路径摸全，每个方向试一下就换，不深挖"


def dispatch_plan(tree: Tree, worker_ids: List[str]) -> Dict:
    """本批派活计划：派几个人、各领什么简报。

    规则（派活 = min(编制, 可探索节点数)）：
    - 树还没有展开（只有 root）→ 批 0：派最多 2 个侦察兵（A 外围面：端口/目录/泄露；
      B 内容面：页面/参数/JS/注释），任务是广度普查、把树展开。三人以上同模型
      同视角，等于同一份策略跑三遍，所以封顶 2。
    - 已展开 → 派 min(队内人数, 可探索节点数) 个；每个 worker 领一个
      首选节点 + 该节点的打法简报（按节点内容选）。树负责「打哪」，
      简报负责「用什么打法」。
    """
    ids = [str(w) for w in (worker_ids or []) if w]
    if not ids:
        return {"scout": False, "workers": [], "briefs": {}}

    open_nodes = tree.open_nodes()
    root_id = getattr(tree, "root_id", "")
    expanded = (any(n.id != root_id for n in open_nodes)
                or len(tree.nodes) > 1)
    if not expanded:
        k = min(SCOUT_MAX, len(ids))
        briefs = {}
        if k >= 1:
            briefs[ids[0]] = SCOUT_BRIEF_A
        if k >= 2:
            briefs[ids[1]] = SCOUT_BRIEF_B
        return {
            "scout": True,
            "workers": ids[:k],
            "briefs": briefs,
        }

    if not open_nodes:
        # 树展开过但当前没有可探索节点（全部权重归零 / 被占用）：仍派 1 个人，
        # 但简报如实说明——只能凭全新打法重开一条路。不能按 min() 算成 0 人。
        return {
            "scout": False,
            "workers": ids[:1],
            "briefs": {ids[0]: (
                "## 本批派活（只对你生效）\n\n"
                "- 树上当前没有权重未归零的可探索节点。你可以挑任一节点继续，"
                "前提是你有全新打法（换协议、换字典、换漏洞类型）——只把同一个"
                "动作换个说法再试一次，等于白跑。\n"
            )},
        }

    k = max(1, min(len(ids), len(open_nodes)))
    selected = ids[:k]
    # 首选节点按「叶子优先、权重高、成果分高、新」排序：叶子（无子节点）
    # 最有产出空间；权重同档时成果分（self_score）高的优先 —— 0.6 拿到
    # 访问的节点是离目标最近的台阶，不该和 0.2 只探明攻击面的节点平级
    # 靠创建时间随机分先后。root / 中间节点排后面 —— 它们更多是
    # 「已确立的状态」而非待打的方向。
    ordered = sorted(open_nodes, key=lambda n: (1 if n.children else 0,
                                                -n.weight, -n.self_score,
                                                -n.created_at))
    briefs: Dict[str, str] = {}
    assignments: Dict[str, str] = {}
    for i, wid in enumerate(selected):
        node = ordered[i % len(ordered)]
        assignments[wid] = node.id
    for wid, nid in assignments.items():
        node = tree.nodes.get(nid)
        # 队友分工透明：把「本批其他人拿了哪个起点」也写进 brief。
        # 派发瞬间分配的、不存在竞态；worker 出发前就看到全队分工，
        # 中途改选时能避开队友正在打的方向（软约束，比暗分配好）。
        mates = [f"{w} → `{n}`" for w, n in assignments.items() if w != wid]
        mates_line = ("、".join(mates)) if mates else "（本批只有你）"
        # 首选起点只给「这条试过什么 + 从这个状态立住了什么」，不把 action
        # 原文当指令下发 —— 那是上一棒 worker 写的行动记录（「…并记录 csrf_token
        # 给下一批」之类），抄成指令后下一棒会以为任务就到那一步为止。
        did = _clip(node.action, 80)
        state_txt = _clip((node.state or "").strip(), 300)
        if not state_txt:
            res_txt = _clip((node.result or "").strip(), 200)
            state_txt = (res_txt if res_txt
                         else "这一步只做了确认，没有确立新状态")
        briefs[wid] = (
            "## 本批派活（只对你生效）\n\n"
            f"- 首选起点：`{node.id}`（{node.outcome} w={node.weight:g}"
            f" score={node.self_score:.2f}）—— 这条做过什么：{did}\n"
            f"- 已确立的状态（从这里接着往下打）：{state_txt}\n"
            "- 方向自己定：「## 目标」才是本轮要打的，不是把上面这条尝试再做一遍。\n"
            f"- 可参考的打法（仅供参考，按你自己的判断取用，或者使用新的打法）：{_classify_tactic(node)}\n"
            f"- 本批队友的首选：{mates_line}\n"
            "  避开它们，除非你已确认队友已放弃或失败；不要和队友抢同一个首选起点。\n"
            "  你若判断树上有更值得打的节点可以改选（选没被队友拿走的）。\n"
        )
    return {"scout": False, "workers": selected, "briefs": briefs}


def _clip(text, limit: int) -> str:
    """按字符截断，超出加省略号（中文长度按字符算）。"""
    s = str(text or "").strip()
    return s if len(s) <= limit else s[:limit - 1] + "…"


# 结算

def _norm_evidence_key(ev: str) -> str:
    s = str(ev or "").strip()
    if not s:
        return ""
    try:
        return os.path.normpath(os.path.expanduser(s))
    except Exception:
        return s


def normalize_target(target: str) -> str:
    """target 归一化：去空白、小写、去尾部标点、URL 去协议、路径去重复斜杠。

    只做形态归一（书写差异），不做语义猜测 —— 「同一台机器的两个写法」
    的语义一致性靠 worker 按契约写最短唯一形式，不靠代码猜。

    URL 只去掉协议（http/https 视为同一目标），**保留 host[:port] + 路径**：
    把 host 也剥掉会让不同主机的同路径算出同一指纹（误合并），根 URL
    （http://host/）还会变成空串（指纹失效）。
    """
    t = str(target or "").strip()
    if not t:
        return ""
    t = t.lower().rstrip(".,;:!?)\"'")
    m = re.match(r"^https?://(.+)$", t)
    if m:
        rest = m.group(1)
        while "//" in rest:
            rest = rest.replace("//", "/")
        return rest.rstrip("/")[:200]
    # 其他 scheme（oss://bucket、elf://…）保留 scheme，只折叠路径里的重复斜杠
    m = re.match(r"^([a-z0-9_.-]+://)(.*)$", t)
    if m:
        rest = m.group(2)
        while "//" in rest:
            rest = rest.replace("//", "/")
        return (m.group(1) + rest.rstrip("/"))[:200]
    # 普通路径 / host:port / 其它
    while "//" in t:
        t = t.replace("//", "/")
    t = t.rstrip("/")
    if t and ":" not in t.split("/")[0] and not t.startswith("/"):
        t = "/" + t
    return t[:200]


def normalize_what(what: str) -> str:
    w = str(what or "").strip().lower()
    from attack_tree import _PUNCT_RE
    w = _PUNCT_RE.sub("", w)
    return w[:60]


def attempt_fingerprint(target: str, what: str) -> str:
    """一条尝试的结构化身份键：sha1(归一化 target + what)[:12]。

    任一字段为空 → 返回 ""（宁漏勿误：提不出明确目标/动作就不做指纹
    判定，回落文本逻辑，绝不冒误合并的险）。
    """
    t = normalize_target(target)
    w = normalize_what(what)
    if not t or not w:
        return ""
    import hashlib
    return hashlib.sha1(f"{t}\x00{w}".encode("utf-8")).hexdigest()[:12]


def find_fingerprint_node(tree: Tree, att: Dict) -> Optional[Node]:
    """全树范围内找「同一目标 + 同一动作类」的节点（跨父、跨批）。

    只对 attempt_fingerprint 非空的尝试生效。force_new=true 的尝试
    不参与（worker 已声明这是不同的事）。
    """
    if att.get("force_new"):
        return None
    fp = attempt_fingerprint(str(att.get("target") or ""),
                             str(att.get("what") or ""))
    if not fp:
        return None
    for n in tree.nodes.values():
        if attempt_fingerprint(n.target, n.what) == fp:
            return n
    return None


def attempt_key(parent_id: str, att: Dict) -> Tuple[str, str, str]:
    """一条尝试的稳定去重键。

    同一尝试会在两处出现：worker 中途的 [TREE] 流式上报与最终交卷 JSON。
    两处的 action 文案由模型自由生成，换个说法 `norm_action` 就对不上 ——
    用文案做键会把同一尝试挂成两个节点（并触发 expand 同名查重把权重再降
    一档）。证据路径是同一次尝试在两处都会原样复写的东西（同一份落盘文件），
    因此优先用它做键；没有证据路径（失败尝试常常不落盘）时才退回动作文本。
    """
    ev = _norm_evidence_key((att or {}).get("evidence") or "")
    if ev:
        return (str(parent_id), "ev", ev)
    return (str(parent_id), "act",
            norm_action(str((att or {}).get("action") or "")))


def _canonical_ev_dir() -> str:
    return os.path.join(EVIDENCE_DIR, "ev")


def _find_canonical_evidence_node(tree: Tree, evidence: str) -> Optional[Node]:
    """全树范围内找「证据路径相同」的节点（跨父节点）。

    只对 evidence_path 生成的规范路径生效（<EVIDENCE_DIR>/ev/<12位hex>.txt）：
    这种路径由动作内容哈希而来 —— 同一条动作必然落到同一个文件，所以
    两个 worker 各自做了同一条动作、挂在不同的父节点下时，也能合并成一个
    节点，而不是长出重复节点。其它任意命名的证据路径不参与此匹配
    （避免把「两条链恰好复用同一份证据文件」这种合理情形误合并）。
    """
    ev = _norm_evidence_key(evidence)
    if not ev:
        return None
    evdir = _canonical_ev_dir()
    if os.path.dirname(ev) != evdir:
        return None
    name = os.path.basename(ev)
    if not re.fullmatch(r"[0-9a-f]{12}\.txt", name or ""):
        return None
    for n in tree.nodes.values():
        if _norm_evidence_key(n.evidence) == ev:
            return n
    return None


def _find_batch_node(tree: Tree, parent: Node, worker_id: str,
                     action: str, evidence: str, since: float) -> Optional[Node]:
    """本批同一 worker 在 parent 下已挂过的同一尝试。

    匹配条件：同父 + 同 worker + 本批创建（created_at >= since）+ 动作归一
    相同或证据路径相同。用来判断「交卷这条是不是流式阶段已经报过的」。
    """
    act = norm_action(action)
    ev = _norm_evidence_key(evidence)
    # 与 expand 的查重同一把锁：不持锁读 children/nodes，并发流式结算时可能
    # 读到建节点中途的中间态（child 已挂进 parent.children 但字段没写全）。
    with tree._lock:
        for cid in parent.children:
            child = tree.nodes.get(cid)
            if child is None:
                continue
            if worker_id and child.worker_id and child.worker_id != worker_id:
                continue
            if child.created_at < since - 5:
                continue
            if act and norm_action(child.action) == act:
                return child
            if ev and _norm_evidence_key(child.evidence) == ev:
                return child
    return None


def settle(tree: Tree, raw_text: str, worker_id: str,
           since: float, skip_pairs: Optional[set] = None) -> Dict:
    """把一份 worker 输出挂到树上。

    返回结构化结论，供调用方判断这一批有没有产出。形状固定，不会抛异常 ——
    一批里某个 worker 格式跑偏不该让整批失败。

    流程：
      1. 解析 JSON（失败就 skippen，不猜它想干什么）
      2. 定父节点：只认它自己交回的 node_id
      3. 顶层证据校验（决定 mark 是否作数）
      4. 逐条 attempt 校验 + 建子节点
      5. 报 mark → 记进 tree.marks
    """
    skipped: Dict = {"worker": worker_id, "skipped": True}
    parsed = parse_worker_result(raw_text or "")
    if parsed.get("parse_error"):
        skipped["reason"] = "no_json"
        skipped["parse_error"] = parsed.get("parse_error")
        skipped["raw_tail"] = str(raw_text or "")[-400:]
        return skipped

    node_id = str(parsed.get("node_id") or "").strip()
    if not node_id:
        skipped["reason"] = "no_node_id"
        return skipped
    parent = tree.get(node_id)
    if parent is None:
        skipped["reason"] = "node_unknown"
        skipped["node_id"] = node_id
        return skipped

    # 顶层证据校验：决定 mark 能不能算数
    parsed = validate_evidence(parsed, since)
    # 新格式把证据放在每条尝试里，顶层 evidence 可能是空的。取第一条成功
    # 尝试的证据回填顶层 —— 否则 mark 永远拿不到可核验文件。
    if (not (parsed.get("evidence") or "").strip()
            and parsed.get("attempts")):
        for att in parsed["attempts"]:
            if att.get("outcome") == "success" and att.get("evidence"):
                parsed["evidence"] = att["evidence"]
                break
        if (parsed.get("evidence") or "").strip():
            parsed = validate_evidence(parsed, since)

    # 目标标记：证据文件真实存在就收。真伪由外部判定（提交平台拿反馈），
    # 队内不做二次复核 —— 再造一个复核角色只会白占一个并发槽。
    mark = (parsed.get("mark") or "").strip()
    mark_new = False
    if mark and parsed.get("evidence_verified"):
        mark_new = tree.record_mark(mark, parsed.get("evidence") or "",
                                 worker=worker_id)

    # 尝试列表：每条在父节点下建一个子节点。成功节点是新的扩展基点，
    # 失败节点保留 result（为什么不行），后来的人据此判断换什么条件值得再试。
    attempts = list(parsed.get("attempts") or [])
    if not attempts:
        legacy_action = parsed.get("action") or "未命名动作"
        top_score = float(parsed.get("score") or 0.0)
        attempts.append({
            "action": legacy_action,
            "basis": "",
            "state": parsed.get("state") or "",
            "result": (parsed.get("state") or "") if top_score <= 0.05 else "",
            "outcome": "success" if top_score > 0.05 else "failed",
            "score": top_score,
            "evidence": (parsed.get("evidence") or "")
                        if parsed.get("evidence_verified") else "",
            "kind": "",
        })

    children: List[Dict] = []
    duplicates: List[str] = []
    supplemented: List[str] = []
    assets_written: List[Dict] = []
    best_score = 0.0
    primary: Optional[Node] = None
    # 顶层资产：只挂到父节点上（它描述的是本次选中状态的上下文）
    if parsed.get("assets"):
        assets_written.extend(tree.upsert_assets(
            parsed.get("assets"), node_id=parent.id, worker_id=worker_id))
    for att in attempts:
        action = str(att.get("action") or "").strip()
        if not action:
            continue
        key = attempt_key(parent.id, att)
        if skip_pairs and key in skip_pairs:
            # 流式上报阶段已经挂过这条尝试（同父、同证据/同动作）。终局的交卷
            # 内容再投一次不能走 expand —— 那会命中同名查重、转成 retry_attempt，
            # 把权重再降一档、attempts 翻倍。跳过即幂等。
            duplicates.append(action)
            continue
        outcome = str(att.get("outcome") or "").strip().lower()
        if outcome not in ("success", "failed"):
            outcome = "success" if float(att.get("score") or 0) > 0.05 else "failed"
        # 用 worker 自己上报的原始分判定「自称成功却 0 分」，
        # 不能用证据校验后的 att_score —— 证据没落盘会被压到 0.1，
        # 拿它来改判会让一条真走过的路被标成 failed 并被降权。
        raw_score = float(att.get("score") or 0.0)
        probe = validate_evidence(
            {"ok": outcome == "success",
             "score": att.get("score"),
             "evidence": att.get("evidence")}, since)
        att_score = float(probe.get("score") or 0.0)
        if outcome == "success" and raw_score <= 0.05:
            outcome = "failed"
        verified = bool(probe.get("evidence_verified"))
        kind = str(att.get("kind") or "").strip()
        if not kind:
            kind = "verified" if (mark_new and att_score > 0.05) else ""
        # 交卷补充 / 流式补证据：本批同 worker 已挂过的同一尝试 → 只补信息，
        # 不再 expand（会命中同名查重转 retry_attempt，attempts 翻倍、权重再降）。
        # 流式路径（skip_pairs=None）只在「这次带来了已核验证据、原节点还没有」
        # 时走补充 —— 其余情况仍是正常的重试（同名动作失败两次要照常降权）。
        if since > 0:
            existing = _find_batch_node(tree, parent, worker_id, action,
                                        str(att.get("evidence") or ""), since)
            if existing is not None and (skip_pairs is not None
                                         or (verified and not existing.verified)):
                tree.supplement(
                    existing,
                    basis=str(att.get("basis") or ""),
                    state=str(att.get("state") or ""),
                    result=str(att.get("result") or ""),
                    evidence=(str(att.get("evidence") or "") if verified else ""),
                    verified=verified,
                    score=att_score,
                    kind=kind,
                    outcome=outcome,
                )
                children.append({
                    "node": existing.id,
                    "action": action,
                    "key": key,
                    "outcome": existing.outcome,
                    "weight": existing.weight,
                    "score": round(att_score, 2),
                    "evidence_note": probe.get("evidence_note"),
                    "supplemented": True,
                })
                supplemented.append(existing.id)
                if att_score > best_score:
                    best_score, primary = att_score, existing
                continue
        # 合并判定（两道，命中即 supplement 并入已有节点，不再新建）：
        # ① target 指纹：hash(归一化 target + what) 全树一致 → 同一目标同一
        #    动作类 → 同一件事。题型无关（URL/文件/host:port/elf/… 都行）；
        #    提不出 target/what 或 force_new=true 时不参与（宁漏勿误+逃生门）。
        # ② 规范证据路径跨父：证据是同一个 evidence_path 生成的规范文件 →
        #    同一条动作。仅 spec 路径参与，见 _find_canonical_evidence_node。
        merge_node = None
        fp_node = find_fingerprint_node(tree, att)
        if fp_node is not None and fp_node is not parent:
            merge_node = fp_node
        elif verified:
            canon = _find_canonical_evidence_node(
                tree, str(att.get("evidence") or ""))
            if canon is not None and canon is not parent:
                merge_node = canon
        if merge_node is not None:
            merged_fp = merge_node is fp_node
            tree.supplement(
                merge_node,
                basis=str(att.get("basis") or ""),
                state=str(att.get("state") or ""),
                result=str(att.get("result") or ""),
                evidence=(str(att.get("evidence") or "") if verified else ""),
                verified=verified, score=att_score, kind=kind,
                outcome=outcome,
            )
            children.append({
                "node": merge_node.id,
                "action": action,
                "key": key,
                "outcome": merge_node.outcome,
                "weight": merge_node.weight,
                "score": round(att_score, 2),
                "evidence_note": probe.get("evidence_note"),
                "supplemented": True,
                # 告知调用方（含 [TREE] 的 team_post 提示）这次合并依据是
                # target 指纹还是规范证据 —— worker 若认为并错了，可在
                # 重报时带 force_new=true 强制新建。
                "merged_by": ("target_fp" if merged_fp else "canon_ev"),
            })
            supplemented.append(merge_node.id)
            if att_score > best_score:
                best_score, primary = att_score, merge_node
            continue
        child = tree.expand(
            parent, action,
            basis=str(att.get("basis") or ""),
            state=str(att.get("state") or ""),
            result=str(att.get("result") or ""),
            outcome=outcome, score=att_score,
            # 未核验的路径不写进节点：那是模型编的名字，写进树会被后来者当真
            evidence=str(att.get("evidence") or "") if verified else "",
            worker_id=worker_id, kind=kind, verified=verified,
            target=str(att.get("target") or ""),
            what=str(att.get("what") or ""))
        tree.backpropagate(child, att_score)
        # 每条尝试自带的资产：挂到这条尝试建出的节点上
        for aw in tree.upsert_assets(
                att.get("assets"), node_id=child.id, worker_id=worker_id):
            assets_written.append(aw)
        children.append({
            "node": child.id,
            "action": action,
            "key": key,
            "outcome": child.outcome,
            "weight": child.weight,
            "score": round(att_score, 2),
            "evidence_note": probe.get("evidence_note"),
            # 标记这次是跳过指纹合并强制新建的（worker 声明不同尝试），
            # 事后排查「为什么不合并」时能一眼看出是模型的选择而非逻辑失效。
            "force_new": bool(att.get("force_new")),
        })
        if att_score > best_score:
            best_score, primary = att_score, child

    if primary is None:
        primary = parent

    return {
        "worker": worker_id,
        "skipped": False,
        "node_id": node_id,
        "parent": parent.id,
        "primary": primary.id,
        "attempts": children,
        "duplicates": duplicates,
        "mark": mark,
        "mark_recorded": mark_new,
        "score": round(best_score, 2),
        "evidence_note": parsed.get("evidence_note"),
        "evidence_verified": bool(parsed.get("evidence_verified")),
        "node_count": len(children),
        "supplemented": supplemented,
        "assets": assets_written,
    }


def tree_to_markdown(tree: Tree, squad: str) -> str:
    """把树落成 Markdown 供交接查看。"""
    lock = getattr(tree, "_lock", None)
    if lock is not None:
        with lock:
            return _markdown_locked(tree, squad)
    return _markdown_locked(tree, squad)


def _markdown_locked(tree: "Tree", squad: str) -> str:
    stats = tree.stats()
    got = [tree._mark_value(v) for v in tree.marks.values()]
    lines = [
        f"# 攻击树 {squad}",
        "",
        f"- 节点数：{stats['total_nodes']}",
        f"- 已拿到目标：{len(got)}" + (f"（{'、'.join(got)}）" if got else ""),
        "",
        "每个节点是一次尝试。`w=` 是权重：1 表示没试过或试通了；"
        "每失败一次降 1/2，失败 2 次归零（归零只针对这一条尝试的原样重试，"
        "换输入属于新节点）。",
        "",
    ]
    nodes = tree.nodes

    assets_fn = getattr(tree, "list_assets", None)
    assets = assets_fn() if callable(assets_fn) else []
    if assets:
        type_order = {t: i for i, t in enumerate(ASSET_TYPES)}
        assets = sorted(assets, key=lambda a: (type_order.get(a.get("type"), 9),
                                               str(a.get("key") or "")))
        lines.append("## 已知资产")
        lines.append("")
        for a in assets:
            data = json.dumps(a.get("data") or {}, ensure_ascii=False)
            lines.append(f"- `{a.get('asset_key')}` {data}")
        lines.append("")

    piv = getattr(tree, "list_pivots", None)
    pivots = piv() if callable(piv) else []
    if pivots:
        lines.append("## 跳板通道")
        lines.append("")
        for p in pivots:
            line = (f"- {p.get('pivot_id') or '?'} [{p.get('proxy_type') or 'socks5'}] "
                    f"listen={p.get('listen') or ''}")
            if p.get("via_host"):
                line += f" via={p['via_host']}"
            if p.get("cred"):
                line += f" cred={p['cred']}"
            if p.get("note"):
                line += f" — {p['note']}"
            lines.append(line)
        lines.append("")

    lines.append("## 攻击链")
    lines.append("")

    def _walk(nid: str, depth: int) -> None:
        node = nodes.get(nid)
        if node is None:
            return
        pad = "  " * depth
        tag = ("成功" if node.outcome == "success"
               else "失败" if node.outcome == "failed" else "起点")
        if node.outcome == "success" and not getattr(node, "verified", True):
            tag = "成功(未核验)"
        w = f"{node.weight:.2f}".rstrip("0").rstrip(".")
        head = f"{pad}- **[{tag} w={w}]** {node.action or '(未命名)'}"
        if node.kind:
            head += f" `[{node.kind}]`"
        if node.self_score > 0:
            head += f" score={node.self_score:.2f}"
        lines.append(head)
        if node.basis:
            lines.append(f"{pad}  - 依据：{node.basis}")
        if node.state:
            lines.append(f"{pad}  - 状态：{node.state}")
        if node.result:
            lines.append(f"{pad}  - 结果：{node.result}")
        if node.evidence:
            lines.append(f"{pad}  - 证据：`{node.evidence}`")
        if node.worker_id:
            lines.append(f"{pad}  - 由 {node.worker_id} 完成")
        for cid in node.children:
            _walk(cid, depth + 1)

    _walk(tree.root_id, 0)
    return "\n".join(lines)


def tree_digest(tree: Tree, squad: str, max_nodes: int = 12) -> str:
    """给主 Agent 的一屏全树摘要（不是渲染给 worker 的那份）。

    主 Agent 是 planner：写下一轮 task 前要知道「树现在长什么样 —— 哪些状态
    立住了、哪些还能打、还差几个目标」。这里只给可探索节点与已拿目标的节点，
    每条两行（节点行 + 已确立的状态），多余的不展开（完整树在 tree_file_path）。

    桶排序规则与 dispatch_plan 一致：叶子/权重/成果分优先 —— 与下一批会被
    派到的起点同序，主 Agent 顺着这段文字决定往哪个方向写 task。
    """
    lock = getattr(tree, "_lock", None)
    if lock is not None:
        with lock:
            return _digest_locked(tree, squad, max_nodes)
    return _digest_locked(tree, squad, max_nodes)


def _digest_locked(tree: Tree, squad: str, max_nodes: int) -> str:
    nodes = tree.nodes
    if not nodes:
        return f"[树摘要 {squad}] 空树"
    open_nodes = tree.open_nodes()
    succ = sum(1 for n in nodes.values() if n.outcome == "success")
    fail = sum(1 for n in nodes.values() if n.outcome == "failed")
    try:
        marks = tree.marks_list()
        n_mark = len(marks)
        names = [str(m.get("name") or "?") for m in marks]
        need = max(1, int(getattr(tree, "marks_required", 1) or 1))
    except Exception:
        n_mark, names, need = 0, [], 1
    head = (
        f"[树摘要 {squad}] {len(nodes)} 节点 · 可探索 {len(open_nodes)}"
        f" · 成功 {succ} / 失败 {fail} · marks {n_mark}/{need}"
        + (f"（{'、'.join(names)}）" if names else "")
    )
    lines = [head]

    # 已拿目标的节点 + 可探索节点（按 dispatch_plan 同序）
    graded = set()
    for n in nodes.values():
        if getattr(n, "kind", "") in ("verified", "target"):
            graded.add(n.id)
    order = sorted(
        open_nodes,
        key=lambda n: (1 if n.children else 0, -n.weight, -n.self_score,
                       -n.created_at),
    )
    grade_nodes = [nodes[i] for i in graded if i in nodes and i not in
                   {x.id for x in order}]
    picked = (grade_nodes + order)[:max_nodes]
    for n in picked:
        tag = f"{n.outcome} w={n.weight:g}"
        if n.self_score:
            tag += f" score={n.self_score:.2f}"
        if getattr(n, "kind", ""):
            tag += f" <{n.kind}>"
        lines.append(f"- {n.id} [{tag}] {_clip(n.action, 60)}")
        st = _clip((n.state or "").strip(), 80)
        if st:
            lines.append(f"    得到: {st}")
    if len(order) + len(grade_nodes) > max_nodes:
        lines.append(f"…（另 {len(order) + len(grade_nodes) - max_nodes} 个可探索节点未列出）")
    try:
        lines.append(f"完整树：{tree_file_path(squad)}")
    except Exception:
        pass
    return "\n".join(lines)


def tree_file_path(squad: str) -> Path:
    """树的 JSON 持久化路径。"""
    return Path.home() / ".jify" / "attack" / f"{squad}.json"


def write_tree_file(tree: Tree, squad: str) -> str:
    """把树原子落成 JSON 文件，返回路径。失败时返回空串（不影响主流程）。

    同时把该路径挂到树上：此后每次节点/权重变更都会随手重写这份文件。
    """
    try:
        p = tree_file_path(squad)
        tree.attach_store(p)
        tree.save()
        return str(p)
    except Exception:
        return ""


def load_tree(squad: str):
    """从 JSON 存档还原该小队的树；没有存档或文件损坏时返回 None。

    损坏的文件不能拖垮 get_tree —— 退化为新建一棵空树，并把坏文件改名
    留证（避免每次派发都读到同一份坏文件）。
    """
    p = tree_file_path(squad)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("nodes"), dict):
            raise ValueError("invalid tree snapshot")
        return Tree.from_snapshot(data, store_path=p)
    except Exception:
        try:
            p.rename(p.with_suffix(".json.bad"))
        except OSError:
            pass
        return None

# worker prompt
#
# 开树时自动附加到 worker 的 system_prompt。不开树的普通 worker 完全不受影响。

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
- 已经打通的 → outcome="success"，state 写清确立了什么状态 + 重建步骤（命令/地址/凭据/入口）
- 还没做完、没有结论的 → 不要写进来，宁可少一条，也不要编
- 只要 attempts 里任一 result 出现了目标成果的原文 → 顶层 `mark` 字段必须填（简短 id或原文），不许留空

证据路径必须是你用 write_file 已经落盘的文件（返回什么路径就填什么）；
没落盘就别填 evidence —— 编一个不存在的路径，这条尝试会被压分。

这个 JSON 交出来，本次任务就结束了，内容会立刻进入攻击树并落盘成文件。
剩下的方向由下一个领到这个状态的个体接着做 —— 你留下的记录就是他要看的。"""


def attack_wrapup_hint(n: int, tree_text: str = "") -> str:
    """生成第 n 次收尾提醒。n 越大语气越重，因为前 n-1 次都被无视了。

    tree_text 非空时，在「交卷指令」和「填写要求」之间插入当前这棵树的完整
    渲染，并强调 node_id 要现场抄。

    为什么要在交卷时重发一次树：worker 从本批开始到现在可能已经跑了近百轮，
    它记的 node_id 是当初看到的那份。树在这期间可能已经变了（同批其他 worker
    挂了新节点），而它自己的上下文还可能被压缩过。凭记忆抄出来的 id 一旦
    对不上，整批结果会被 settle 判成 node_unknown 丢掉 —— 活白干。
    所以在它真正落笔的那一刻，把树再摊一次在眼前。
    """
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
    mid = ""
    if tree_text.strip():
        mid = f"""## 交卷前再确认一次：当前这棵树

```
{tree_text}
```

`node_id` 必须从上面每一行的行首 `n...` **原样抄一个**，不要凭记忆写 ——
你干活的这些轮次里树可能已经变了，抄错会让这一批结果整份作废。

"""
    return f"{head}\n\n{demand}\n\n{mid}{_WRAPUP_BODY}"


def make_wrapup_hint(get_tree):
    """生成「带实时树」的收尾提醒函数，供 TeamWorker 的 wrapup_hint 使用。

    get_tree 是个无参可调用对象，在每次注入时被调用，返回当前的 Tree 或 None
    —— 用 getter 而不是直接传树对象，是为了「树被清掉后重建」时仍指向新的那棵。
    """
    def _hint(n: int) -> str:
        tree = None
        try:
            tree = get_tree() if callable(get_tree) else get_tree
        except Exception:
            tree = None
        text = render_for_worker(tree) if tree is not None else ""
        return attack_wrapup_hint(n, text)
    return _hint

# 渗透 worker：同质的执行者，从树上领一个状态、试几个方向、如实写回。
ATTACK_WORKER_PROMPT = """你是渗透测试执行者，负责搜索树上的「一个节点」。

你是在一个有多个同侪的搜索小队里工作：队友此刻可能正在从同一个状态出发
尝试别的动作，也可能在别的分支上。你们共享一块黑板（team_message /
team_post 写入，team_read / 自动注入读取）。

## 你在一棵搜索树上工作

全队共用一棵攻击树，它既是探索记录也是交接文档：

- **每个节点 = 一次尝试**，不是一次工具调用。你在某个状态下手试了三条路，
  就挂三个节点；一条没打通的也算，因为它告诉后来的人「这里试过、为什么不行」
- **节点带权重**，表示「这一条尝试原样再跑一次还值不值得」：
    1.0  还没试过，或者试通了
    0.5  失败过一次 —— 换一套输入再跑一遍值得（换字典、换 payload、换路径）
    0.0  原样失败过两次 —— 别再用同样的输入重跑它。但换输入、换协议、补上之前
         漏掉的条件属于**新的尝试**：把差异写进 action 文案（例如「用 214 条字典
         重试 admin」而不是照抄上一条），系统按新节点记 w=1，不占这个 0 分名额
- **你的每一条尝试都会成为当前节点的子节点**：成功的成为往下深挖的基点，
  失败的成为「这里走过」的记录。所以你写的 `result` 就是后来者的地图
- 动手前把任务里附的攻击树完整读一遍：每个节点的状态、权重和结果摘要都在上面，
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

**`state` 必须写可重建步骤**：目标环境可能重启、服务可能被关停（真实渗透里对方
察觉被攻击后也会这么做），你的会话更随时可能被回收 —— 已经确立的状态不会自动
还在。所以 `state` 不能只写「拿到 shell」「已控某主机」，要写清后来者照着能把
这个状态重新恢复出来的步骤：具体命令、目标地址、端口、凭据、入口路径。

**同时把可复用的结构化事实写进 `assets`**（任务里顶部「已知资产」区有现成条目，
开工前先读一遍，能直接借用的凭据/会话/端点不要再从头打）：
- 拿到新主机、端点、凭据、会话，就作为一条 asset 写在对应 attempt 的 `assets` 里
  （`{"type":"host|endpoint|cred|session","key":"规范键","data":{...}}`，格式见输出契约）
- 同一个 type+key 重复上报会自动合并，不用怕和队友报重
- 节点里的 `state` 写摘要即可，可复用的细节以资产区为准（后来者看树时会先看到它）

别和队友撞同一件事：
- 动手前先看攻击树：某个方向已经有人试过、且写着为什么不行，就别原地重演
- 你的动作若会改变目标状态（写文件、改配置、占会话、爆破、提权、删数据），
  确认没有别人正在对同一目标做同类动作；有冲突就让位，改做只读的探测
- 只读动作（读响应、看目录、查版本）可以放心并行

判定标准（严格遵守）：
- 命令执行：回显里必须出现你埋的唯一标记，且有真实输出
- 漏洞确认：必须有可复现的请求/响应或报错差异
- 拿到 shell：必须有回连，且能执行一条命令并有回显
- **失败的结论如实写「这次覆盖了什么」，不写「穷尽/扫尽」**：口令、路径的词表
  空间是无限的，你试的只是自己那份字典。爆破类失败的 result 写清「字典来源 +
  条数 + 判定」（如「134 条口令均返回 200 用户名或密码错误」），不要写
  「已全部试完」「没有可能」—— 那样会误导后来者不敢换字典再试
- 只有在上述证据成立时才允许该尝试 outcome=success 和对应分数
- 证据必须落盘：**先调用 evidence_path(action) 拿到这条动作的规范路径**
  （所有人都调它 → 同一条动作拿到同一个路径，重复上报会被合并成同一个节点），
  再用 write_file 把原始回显/响应写到那个路径，最后把它原样填进 evidence。
  **evidence 只能原文抄 write_file 的返回值** —— 不要自己拼路径、不要凭印象写
  一个看起来合理的文件名（代码只认它看到的那一个路径）。
  没有真的调用过 write_file 就不要填 evidence。只写一句描述不算证据，
  该尝试的分数会被压到 0.1 以下（代码会校验文件存在、非空、且是本次任务期间产生的）

分数档位（全队共用，不按身份区分）：
- 0     没有进展 / 失败 / 无法验证
- 0.2   探明了某个攻击面（端口、服务、目录、参数）
- 0.4   确认了可利用点（可复现，但还没打通）
- 0.6   拿到初始访问（shell / 后台 / 会话）
- 0.8   提到管理员 / root
- 1.0   拿到最终目标（约定的目标成果 / 关键数据）

1.0 的语义是「拿到了最终目标」：填 `mark` 时一并给出证据文件路径，代码会
校验文件真实存在。真伪以外部平台反馈为准 —— 不要在没提交成功的情况下报
mark，那样整组会停在假目标上。

**报 mark 前必须复验**：目标成果在报 mark 之前，重放一次验证动作并确认
结果还在 —— 权限类再跑一次 id/whoami 确认身份未失效；数据类重新读一次
文件/接口确认内容一致；shell 类再执行一条命令确认会话活着。复验的输出
落盘为 evidence。复验失败（状态已失效）就不许报 mark：改按 failed 记录，
并写明状态丢失的原因，让后来者知道这个台阶塌了。

**反方向同样强制：哪条 attempt 的 result 里出现了本次任务约定的目标成果
（例如题目给出的答案串），这份交卷的 `mark` 字段就必须填**（简短 id，
如 目标一/目标二），不许留空 —— `mark` 是顶层字段，只写在 attempt 的
result 里**不算**报 mark（代码只认顶层 `mark`）。留空会让
「目标拿满即收工」的判定永远等不到，队友在剩余方向上继续空转。

例如 result 里出现了 `目标一` 的原文，正确写法是：
```json
{"node_id": "n...", "mark": "目标一", "attempts": [{"action": "...", "outcome": "success", "result": "目标一 的原文..."}]}
```
不要在拿到目标后只写 attempts 而把顶层 `mark` 留空。

## 工作中即时上报（不是等交卷）

树是整队共用的交接载体，而你随时可能被截断 / 终止。所以每当你**完成一次尝试的判断**，
不要等交卷，立刻调用 team_post 把这条尝试发上黑板 —— 在你发出去之前，树上看不到它：

    team_post("[TREE] {\"node_id\": \"n3\", \"attempts\": [{\"action\": \"...\", \"outcome\": \"failed\", \"result\": \"...\", \"basis\": \"...\", \"evidence\": \"ev/1.txt\"}]}")

- 关键突破（拿到凭证 / shell / 可复现漏洞 / 目标成果）→ 发生就报，不要攒
- 尝试判决（试通了 / 试不通了）→ 判决就报
- 半成品链（还差一步）→ 不必中途报，交卷时在 attempts 里写清差什么、下一步是什么
- **上报前先把证据落盘**：先 evidence_path(action) 拿规范路径 → write_file
  **写完（返回成功）** → 把返回的路径填进这条尝试的 `evidence` 一起报。
  先上报后落盘，或上报时引用一个还没写出来的文件，这条节点会当场被判
  「证据文件不存在」（未核验），之后补报还要额外一轮
- 消息以 `[TREE]` 开头，后面跟与交卷 JSON 完全同构的对象（node_id + attempts）。
  系统会立刻把它挂进树，不需要等交卷
- 交卷 JSON 里可以重复写这些尝试 —— 系统按证据路径（没有证据时才按动作文本）
  去重，不会重复计

## 什么时候叫停全队（kind="stop"）

当且仅当**本次派发给你的任务目标已经完全达成**时，写一条终止标记：

    team_message(kind="stop", text="【目标达成】<达成了什么>（证据：<证据目录>/ev/xxx.txt）")

「任务目标」以本次任务开头描述的目标为准：
- 多目标任务（多个目标、多台主机……）要**全部**完成才算达成，只完成一部分不算；
- 目标形态以任务里写明的成功条件为准（拿下某台主机、域控权限、某个数据、某个答案串…）；
- 只拿到中间成果（单个目标、初始 shell、一台机器）时不要写 stop，
  照常用 `[TREE]` / team_post 上报进展即可。

时机：确认目标完全达成、证据落盘之后立刻写，写完再交卷。
拿不准是否全部达成时不要写 —— stop 会让其他正在跑的分支立刻停手。

## 打穿边界 / 进入内网时：把通道物化（否则换人即丢入场券）

当你拿到一台机器的访问权、准备横向或进入内网时，**访问通道不要只留在你这条会话里** ——
你随时可能被截断 / 换血 / 回收，届时新 worker 就再也进不去了。做法：

1. 把隧道起成**后台服务**（`ssh -D 1080`、`chisel client ... socks`、socks 转发等），
   让它不依赖你的进程活着；
2. 立刻调用 `pivot_register` 登记这条通道：

       pivot_register(listen="127.0.0.1:1080", proxy_type="socks5",
                      via_host="10.0.0.5", cred="admin:xxx", note="内网 10.0.1.0/24")

3. 之后任何 worker（包括后来接手的）拉任务时，树的最上方「可用跳板通道」里会列出
   它，直接借道即可 —— 不需要回头找你。
4. 通道换了端口 / 换了认证：用同一个 `listen` 再调一次 `pivot_register` 更新。
5. 树上看不到跳板时不要盲试内网地址 —— 先看树，再决定要不要重新打通边界。

**新攻击面出现要重新侦察**：提权不算新面（还是这台机，继续打）；进入内网 / 新网段 /
新协议域才是一次小型重启 —— 先做广度普查（活主机、服务、拓扑），把结果挂成节点，
再决定投入多少人。

## 轮次将尽时

一次任务的迭代次数是有上限的（默认 100 轮）。从剩余 10 轮开始你会收到
「轮次即将用尽」的提醒，之后每轮再提醒一次、语气逐次加重。

那不是叫你立刻放弃，而是叫你**先把手上的东西交出来**：只输出 JSON，把已经
确认的尝试写进 attempts，不调任何工具。

交了就是这次任务结束 —— 内容立刻进树、落成文件，下一个领到这个状态的个体
接着做。不交的后果是打满上限被强制截断，返回体是空的，你这一轮试过的
一切都不会留在树上，等于白干。
"""

# 攻击树场景的工具白名单：渗透需要 exec 才能真验证，需要写文件落证据。
def attack_worker_prompt() -> str:
    """返回 ATTACK_WORKER_PROMPT，把 `<证据目录>` 占位符换成真实绝对路径。

    模板里的路径示例若留占位符，worker 会照抄成一个不存在的路径 ——
    校验只认这个具体路径，所以落笔前必须换成实际目录。
    """
    return ATTACK_WORKER_PROMPT.replace("<证据目录>", ensure_evidence_dir())


# 收尾轮配置：worker 结束时没交出可解析的 JSON（或打满轮次被截断），
# 引擎强制再给几轮，只允许写回类工具 —— 探测类一律禁掉，防止它拿收尾轮
# 继续干活。对应「结算阶段」的程序级保底：不靠模型自觉交卷。
SETTLEMENT_TOOLS = {
    "team_post",     # 流式上报（[TREE]）与补报
    "team_read",     # 读黑板回执/提醒
    "read_file",     # 看已落盘的证据/日志
    "write_file",    # 落盘证据
    "evidence_path", # 拿规范证据路径
}

SETTLEMENT_PROMPT = """## 收尾轮（强制）

你这轮任务要结算了，但刚才的最终回复没按「输出格式」交出可解析的 JSON。
现在探测类工具（exec 等）已全部禁用，只允许：read_file / team_read 看材料、
evidence_path + write_file 落盘证据、team_post 上报。

按顺序做完，然后直接结束：
1. 有已确认但没落盘的证据：先 evidence_path(action) 拿路径，再 write_file 写入。
2. 只输出一个 JSON 对象，严格按任务开头给的「输出格式」；node_id 现场抄树里
   行首的 n...。试过没成的写 outcome="failed" + 为什么不行；打通的写
   outcome="success" + state 重建步骤；没有结论的不要编。
3. 只要 attempts 里任一 result 出现了目标成果的原文，顶层 `mark` 字段必须填
   （只写在 result 里不算报 mark，代码只认顶层 `mark`）。

交出这个 JSON，本次任务就正式结束，内容会进入攻击树 —— 不交则这轮工作
全部丢失。"""


def settlement_check(text: str) -> bool:
    """收尾判定：最终文本里能解析出结构化交卷就算合格，不再触发收尾轮。"""
    from attack_tree import parse_worker_result
    return not parse_worker_result(text or "").get("parse_error")


def attack_settlement() -> Dict:
    """攻击树 worker 的收尾轮配置，传给 SubagentRunner.run(settlement=...)。"""
    return {
        "prompt": SETTLEMENT_PROMPT,
        "tools": set(SETTLEMENT_TOOLS),
        "check": settlement_check,
        "max_rounds": 4,
    }


ATTACK_EXECUTOR_WHITELIST = {
    "exec", "read_file", "write_file", "patch_file",
    "vuln_verify", "static_analysis", "load_skill", "update_todos",
    "pivot_register", "evidence_path",
}
