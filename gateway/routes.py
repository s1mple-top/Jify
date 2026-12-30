"""FastAPI routes / WebSocket / 聊天处理 —— 从 gateway.py 提取。"""

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
import threading
from urllib.parse import unquote
from pathlib import Path
from typing import Optional, Dict, Any
from dataclasses import dataclass, field

import yaml
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Query, Depends, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from agent_loop import AgentLoop, AgentConfig, EFFORT_LEVELS
from jify_tool import registry
from tools.registry import build_tool_schemas
from version_check import get_current_version

from .auth import (
    _create_token,
    _validate_token,
    _revoke_token,
    get_admin_token,
    register_token,
    AdminLoginRequest,
    is_login_rate_limited,
    record_login_failure,
    clear_login_failures,
)
from .ws_console import WebSocketConsole
from config.system_prompt import _discover_skills
from plugins.loader import PluginLoader
from plugins.hook_manager import trigger_session_start, trigger_session_end
from tools.approval import ApprovalBridge, set_web_bridge

logger = logging.getLogger(__name__)

# 应用初始化

app = FastAPI(title="Jify")

def _resolve_static_dir() -> Path:
    """定位 gateway_web 静态资源目录。

    pip 安装后 gateway_web 与 gateway 同级（都在 site-packages 下），
    源码运行时同样同级，因此优先用相对路径；不可用时回退到包内路径。
    """
    candidate = Path(__file__).parent.parent / "gateway_web"
    if candidate.is_dir():
        return candidate
    try:
        from importlib.resources import files
        return Path(str(files("gateway_web")))
    except Exception:
        return candidate


static_dir = _resolve_static_dir()

# 静态资源（如 vendored 的 marked.js）本地挂载，避免依赖外部 CDN 可达性
try:
    from fastapi.staticfiles import StaticFiles
    _vendor_dir = static_dir / "vendor"
    if _vendor_dir.is_dir():
        app.mount("/static/vendor", StaticFiles(directory=_vendor_dir), name="vendor")
except Exception:
    pass

# Web 审批桥（gateway 单人模式，进程级全局单例）：工具审批改走浏览器弹窗，而非进程 stdin
_approval_bridge = ApprovalBridge()
set_web_bridge(_approval_bridge)

# 桌面端：Electron 主进程启动 gateway 时生成随机 token 经环境变量传入，桌面壳
# 直接带上该 token 连 WS / REST，不必走浏览器登录页。服务仍只监听回环地址，
# token 只存在于本进程内存与 Electron 内存中。
_desktop_token = os.environ.get("JIFY_DESKTOP_TOKEN", "").strip()
if _desktop_token:
    register_token(_desktop_token, username="admin", user_id="admin")

# 插件加载（启动时一次性加载，注册到全局 registry）
#
# _gw_config 必须先有模块级兜底：它原先只在 try 内赋值，config.yaml 解析失败时
# 变量从未被创建，而模块仍能导入成功。之后 _create_session 的 deepcopy、
# api_reload_config 的 global 赋值全都会抛 NameError —— 且用户把 YAML 改好再点
# 「重新加载」也一样炸，没有任何恢复出口。给一份默认配置起步，坏 YAML 只降级
# 不崩，修好配置后 reload 即可原地恢复。
_gw_config: AgentConfig = AgentConfig()
try:
    _gw_config = AgentConfig.load_from_yaml()
except Exception:
    # 配置读不出来不能让网关起不来：用默认配置继续，用户修好 config.yaml 后
    # 走 POST /api/config/reload 原地恢复。
    logger.warning("gateway config load failed, falling back to defaults",
                   exc_info=True)

# 插件加载单独一段：插件目录/单个插件出错不该把配置也一起拖下水，
# 反过来配置坏了也不该让插件完全不加载（目录走默认值即可）。
try:
    _plugin_loader = PluginLoader(plugins_dir=_gw_config.plugins_dir)
    _plugin_loader.load_all(enabled_only=_gw_config.enabled_plugins)
except Exception:
    logger.warning("gateway plugin load failed", exc_info=True)
    _plugin_loader = None

# MCP 加载（后台线程：逐个 server 建连可能耗时数十秒，不能阻塞 uvicorn 启动）。
# 工具注册进 registry 后即可用，因为工具 schema 在每条 chat 消息处理时实时构建，
# 加载完成前已建立的 WebSocket 连接也能看到新工具。
try:
    from tools.mcp.manager import mcp_manager

    if mcp_manager.load_servers() > 0:
        mcp_manager.load_async()
except Exception:
    pass

# 会话管理

@dataclass
class GatewaySession:
    session_id: str
    user_id: str
    agent: AgentLoop
    console: Any
    title: str = ""
    messages: list = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    resumed: bool = False  # 是否从 DB 恢复的历史会话（供 session_start hook 使用）

    @property
    def active(self) -> bool:
        """是否有 WS 连接正在使用。活跃会话不参与回收，否则会打断正在进行的对话。"""
        return self.console is not None


_sessions: Dict[str, GatewaySession] = {}
_sessions_lock = threading.Lock()
# 正在由空闲唤醒起轮的会话：同一会话可能同时连着多个连接（多标签页），
# 事件是进程内共享的，不设闸会让多个连续接到同一批事件、并发起两轮。
_waking: set = set()
_waking_lock = threading.Lock()

# 内存会话回收参数（环境变量可覆盖，便于部署时按机器内存调整）
# 单个会话常驻的资源不是上下文大小（实测 5 个会话 RSS 增量 < 1MB），而是
# ContextManager 构造时就启动的那条后台压缩线程。上限按桌面端实际形态定：
# 前台 1 条 + 后台最多 6 条（前端 detachedRef 的上限：超过 5 条才挤掉
# 最早一条已收尾的，全在跑时可到 6 条）再留 1 条余量。
_SESSION_MAX = int(os.environ.get("JIFY_GATEWAY_MAX_SESSIONS", "8"))
# 闲置这么久就释放会话。重建成本实测很低（AgentLoop 构造 0ms，
# 300 条消息 load_conversation 2ms），故取 5 分钟，让闲置会话尽快交还线程。
_SESSION_IDLE_TTL = float(os.environ.get("JIFY_GATEWAY_SESSION_TTL", str(5 * 60)))
_SWEEP_INTERVAL = float(os.environ.get("JIFY_GATEWAY_SWEEP_INTERVAL", "60"))
_sweeper_started = False
_sweeper_lock = threading.Lock()


def _sweep_sessions_locked() -> list:
    """回收超限或超时的内存会话，返回被移除的会话列表。

    调用方必须持有 _sessions_lock。被移除的会话需由调用方在**锁外**落库后丢弃
    （见 _flush_evicted），避免持锁做 SQLite IO 拖住其他请求。

    跳过 active 会话（有 WS 连接）；正在跑的会话 console 必然存在，因此天然受保护。
    """
    now = time.time()
    evicted: list = []

    # 1) 空闲超时：长时间没被访问的直接移除
    for sid, s in list(_sessions.items()):
        if s.active:
            continue
        if now - s.last_used > _SESSION_IDLE_TTL:
            _sessions.pop(sid, None)
            evicted.append(s)

    # 2) 数量上限：按最近使用时间淘汰最久未用的（LRU）
    overflow = len(_sessions) - _SESSION_MAX
    if overflow > 0:
        candidates = sorted(
            (s for s in _sessions.values() if not s.active),
            key=lambda s: s.last_used,
        )
        for s in candidates[:overflow]:
            _sessions.pop(s.session_id, None)
            evicted.append(s)

    return evicted


def _flush_evicted(evicted: list) -> None:
    """锁外把被淘汰的会话落库并释放后台线程。会话数据在 SQLite 里，之后用户点回来会走 DB 恢复重建。

    落库失败不影响回收：会话本身已从内存移除，DB 里仍是上次保存的状态。
    必须同时 shutdown ctx：每个会话的 ContextManager 都有一条常驻的后台压缩线程
    （daemon，阻塞在 queue.get()），不投哨兵就永不退出，会话开得越多漏得越多。
    """
    for s in evicted:
        try:
            s.agent.save_conversation()
        except Exception:
            logger.warning("evict save failed: %s", s.session_id, exc_info=True)
        # Hook session_end：会话离开内存（TTL 过期 / LRU 淘汰）
        try:
            trigger_session_end(s.session_id, list(s.agent.messages),
                                source="gateway", reason="evict")
        except Exception:
            logger.debug("evict session_end hook failed: %s", s.session_id, exc_info=True)
        # 会话已离开内存，不会再有 drain_loop 为本会话轮询审批；
        # 不清掉在途请求，工具线程要空等到 120s 超时才收到 ApprovalBreak。
        try:
            _approval_bridge.purge(s.session_id)
        except Exception:
            logger.debug("evict purge approval failed: %s", s.session_id, exc_info=True)
        # 放在保存之后：shutdown 只投哨兵不阻塞，但保存必须先生效
        s.agent.ctx.shutdown()
        # 本会话独占的 worker 池：会话已离开内存，线程没有继续留着的理由
        try:
            _release_team(getattr(s.agent, "team_key", ""))
        except Exception:
            logger.debug("evict team release failed: %s", s.session_id, exc_info=True)


_uploads_sweep_ts = 0.0


def _sweep_uploads(now: float) -> None:
    """孤儿附件目录清理（内部节流：一天最多跑一次）。

    孤儿 = 目录名既不是存活会话、DB 里也没有该会话。判据用「内存 + DB 双查」
    而不是纯 mtime：可恢复的历史会话附件必须留着——resume 后 agent 仍可能
    重读。目录内取最新 mtime（目录自身 mtime 不随子文件写入冒泡），7 天没动
    才删，给「上传了还没发出去」的在途附件留足窗口。
    """
    global _uploads_sweep_ts
    if now - _uploads_sweep_ts < 86400:
        return
    _uploads_sweep_ts = now
    try:
        if not os.path.isdir(UPLOAD_ROOT):
            return
        with _sessions_lock:
            live = set(_sessions.keys())
        try:
            from storage.db import get_db
            known = {str(r.get("id") or "") for r in get_db().list_sessions(limit=100000)}
        except Exception:
            known = set()
        cutoff = now - 7 * 86400
        for name in os.listdir(UPLOAD_ROOT):
            folder = os.path.join(UPLOAD_ROOT, name)
            if name in live or name in known:
                continue
            try:
                if not os.path.isdir(folder):
                    continue
                mtimes = [os.path.getmtime(os.path.join(folder, f)) for f in os.listdir(folder)]
                if not mtimes or max(mtimes) >= cutoff:
                    continue
            except OSError:
                continue
            shutil.rmtree(folder, ignore_errors=True)
            logger.debug("uploads sweep removed: %s", name)
    except Exception:
        logger.debug("uploads sweep failed", exc_info=True)


def _start_sweeper() -> None:
    """启动后台回收线程（懒启动，仅 gateway 进程内会触发）。让空闲 TTL 不依赖新会话创建。"""
    global _sweeper_started
    with _sweeper_lock:
        if _sweeper_started:
            return
        _sweeper_started = True

    def _loop():
        while True:
            time.sleep(_SWEEP_INTERVAL)
            try:
                with _sessions_lock:
                    evicted = _sweep_sessions_locked()
                _flush_evicted(evicted)
                _sweep_uploads(time.time())
            except Exception:
                logger.debug("session sweep failed", exc_info=True)

    threading.Thread(target=_loop, name="jify-session-sweeper", daemon=True).start()


def _create_session(user_id: str, session_id: Optional[str] = None) -> GatewaySession:
    # 从模块级配置深拷贝出本会话独享的一份：共享同一对象会让某个标签页切换模型时
    # 连带改掉其他会话的模型。深拷贝避免每建会话都重新解析 YAML（含磁盘 IO）。
    # 配置文件的手工改动需经 /api/config/reload 生效，与 CLI 的 /refresh_config 一致。
    import copy
    config = copy.deepcopy(_gw_config)
    agent = AgentLoop(agent_config=config)
    restored = None
    if session_id:
        # 从 DB 恢复历史会话：注入 resume 上下文并接管 DB session_id，
        # 后续保存走全量覆盖语义，恢复前的轮次不会丢
        try:
            restored = agent.load_conversation(session_id)
        except Exception:
            restored = None
            session_id = None  # 恢复失败（DB 无此会话/损坏）降级为全新会话
    if not session_id:
        # 新建会话：统一使用 DB 8-hex 会话 id（_ensure_session 幂等，失败降级 uuid）
        session_id = agent._ensure_session() or uuid.uuid4().hex[:8]
    # 后台 exec 完成事件的归属：按会话 id 收口，多会话并发时完成后只唤醒发起者
    agent._bg_owner = session_id
    # team 必须等会话 id 定下来再初始化：它就是隔离 worker 池的 key
    _ensure_team_initialized(agent, config, session_id)
    session = GatewaySession(
        session_id=session_id,
        user_id=user_id,
        agent=agent,
        console=None,
    )
    if restored:
        first_user = next((m.content for m in restored if m.role == "user"), "")
        session.title = (first_user or "").strip().replace("\n", " ")[:20] or "历史会话"
    _sessions[session_id] = session
    session.resumed = bool(restored)
    return session


def _get_or_create_session(user_id: str, session_id: Optional[str] = None) -> GatewaySession:
    evicted: list = []
    created = None
    with _sessions_lock:
        if session_id and session_id in _sessions:
            session = _sessions[session_id]
            if session.user_id == user_id:
                # 刷新活跃时间，避免正在用的会话被 TTL 误回收
                session.last_used = time.time()
                return session
        session = None
        if session_id:
            # 进程重启/页面刷新后内存无此会话，但 DB 有 → 恢复
            from storage.db import get_db
            try:
                if get_db().get_session(session_id) is not None:
                    session = _create_session(user_id, session_id)
            except Exception:
                pass  # DB 不可用时降级为新建
        if session is None:
            session = _create_session(user_id)
        created = session
        evicted = _sweep_sessions_locked()
    # 落库放锁外：SQLite 写入不应阻塞其他会话操作
    _flush_evicted(evicted)
    # Hook session_start 放锁外：插件可能耗时，不能带着 _sessions_lock 执行
    if created is not None:
        trigger_session_start(created.session_id, source="gateway", resumed=created.resumed)
    _start_sweeper()
    return session


def _list_sessions(user_id: str) -> list:
    with _sessions_lock:
        items = [s for s in _sessions.values() if s.user_id == user_id]
        items.sort(key=lambda s: s.created_at)
        return items


def _ensure_team_initialized(agent: AgentLoop, config, team_key: str) -> None:
    """为本会话初始化一套独立的 Team 模式（worker 池 + 黑板按会话隔离）。

    改造前这里是进程级单例：只有第一个会话能注册 leader，之后所有会话共用同一
    批 worker。worker 的 _history 跨任务保留，于是会话 A 的内容会被会话 B 读到；
    event_bus 又只有一个队列，两个连接还会抢同一批进度事件。现在按 team_key
    分槽位注册，各会话各拿自己那套。

    team_key 用会话 id，同时写进 agent.team_key —— 工具执行时由
    AgentLoop._dispatch_with_config 放进上下文，team_* 工具据此取到本会话的
    leader（工具内部统一无参调用 get_leader()，无法逐个改签名）。
    """
    from team import TeamOrchestrator, set_leader, get_leader

    if get_leader(team_key) is not None:
        return
    try:
        orch = TeamOrchestrator(lambda: agent.model_client, config)
        set_leader(orch.leader, key=team_key)
        agent.team_key = team_key
    except Exception:
        # 与顶部 plugin loader 一致：team 初始化失败不应阻断 gateway 启动
        pass


def _release_team(team_key: str) -> None:
    """回收某会话的 leader：关掉它的 worker 线程并从注册表摘除。

    工作线程是 daemon，不显式 shutdown 就会一直挂在邮箱等待上；会话被 TTL/LRU
    淘汰或用户删除后没有理由再留着它们。
    """
    if not team_key:
        return
    from team import set_leader, get_leader

    leader = get_leader(team_key)
    if leader is None:
        return
    try:
        leader.shutdown()
    except Exception:
        logger.debug("team shutdown failed: %s", team_key, exc_info=True)
    finally:
        set_leader(None, key=team_key)
    try:
        from event_bus import event_bus
        event_bus.release(team_key)
    except Exception:
        logger.debug("event release failed: %s", team_key, exc_info=True)


# 鉴权依赖

def _require_user(token: str = Query("")) -> str:
    """校验 query 中的 token，返回 user_id。

    走 Query 而非 Header 是为了与前端现有 fetch 调用保持一致（无需改动请求头）。
    缺省空串时返回 401 而非 422，便于前端统一处理未登录。
    """
    user_id = _validate_token(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="未授权：无效或过期的 token")
    return user_id


# 页面路由

@app.get("/")
async def index():
    html_path = static_dir / "login.html"
    if html_path.exists():
        # footer 版本号随 pyproject 走，避免硬编码过期
        html = html_path.read_text(encoding="utf-8").replace("__VERSION__", get_current_version())
        return HTMLResponse(html)
    return HTMLResponse("<h1>Jify Gateway</h1><p>gateway_web/login.html not found</p>")


@app.get("/chat")
async def chat_page():
    html_path = static_dir / "index.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Jify Gateway</h1><p>gateway_web/index.html not found</p>")


@app.get("/api/skills")
async def api_skills(user_id: str = Depends(_require_user)):
    skills = _discover_skills()
    result = []
    for skill in skills:
        for name, desc in skill.items():
            result.append({"name": name, "description": desc})
    return {"skills": result}


@app.get("/api/plugins")
async def api_plugins(user_id: str = Depends(_require_user)):
    loader = _plugin_loader or PluginLoader(plugins_dir="~/.jify/plugins")
    candidates = loader.discover()
    result = []
    for plugin_path in candidates:
        try:
            manifest = json.loads((plugin_path / "plugin.json").read_text(encoding="utf-8"))
            name = manifest.get("name", plugin_path.name)
            version = manifest.get("version", "")
            ptype = manifest.get("type", [])
            desc = manifest.get("description", "")
            loaded = loader.is_loaded(name)
            result.append({
                "name": name,
                "version": version,
                "type": ptype,
                "description": desc,
                "directory": plugin_path.name,
                "loaded": loaded,
            })
        except Exception:
            result.append({
                "name": plugin_path.name,
                "version": "",
                "type": [],
                "description": "",
                "directory": plugin_path.name,
                "loaded": False,
                "error": "failed to read manifest",
            })
    return {"plugins": result}


# 配置 API

CONFIG_PATH = os.path.expanduser("~/.jify/config.yaml")


def _mask_sensitive(value: str) -> str:
    """对敏感值做部分脱敏显示"""
    if not value or len(value) <= 8:
        return "***" if value else ""
    return value[:4] + "***" + value[-4:]


@app.get("/api/config")
async def api_get_config(user_id: str = Depends(_require_user)):
    """读取当前 config.yaml 并以结构化形式返回（敏感值只返回脱敏标记）。"""
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                raw = yaml.safe_load(f) or {}
        else:
            raw = {}
    except Exception:
        raw = {}

    # 敏感值一律不返回明文，只给 *_masked 供前端展示
    # models 列表中的 api_key 同样移除，仅保留 api_key_masked
    models_raw = raw.get("models", [])
    models_masked = []
    for m in (models_raw if isinstance(models_raw, list) else []):
        if isinstance(m, dict):
            masked = dict(m)
            key = masked.pop("api_key", "")
            if key:
                masked["api_key_masked"] = _mask_sensitive(key)
            models_masked.append(masked)

    fields = {
        "provider": raw.get("provider", ""),
        "model": raw.get("model", ""),
        "base_url": raw.get("base_url", ""),
        "api_key_masked": _mask_sensitive(raw.get("api_key", "")),
        "max_iterations": raw.get("max_iterations", 500),
        "tool_delay": raw.get("tool_delay", 0.0),
        "max_workers": raw.get("max_workers", 8),
        "tool_timeout": raw.get("tool_timeout", 120.0),
        "SelfEvolutionModel": raw.get("SelfEvolutionModel", ""),
        "SelfEvolutionTurn": raw.get("SelfEvolutionTurn", 8),
        "context_compress_threshold": raw.get("context_compress_threshold", 1800000),
        "plugins_dir": raw.get("plugins_dir", "~/.jify/plugins"),
        "enabled_plugins": raw.get("enabled_plugins", None),
        "models": models_masked,
    }
    return {"config": fields}


class ConfigUpdateRequest(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    max_iterations: Optional[int] = None
    tool_delay: Optional[float] = None
    max_workers: Optional[int] = None
    tool_timeout: Optional[float] = None
    SelfEvolutionModel: Optional[str] = None
    SelfEvolutionTurn: Optional[int] = None
    context_compress_threshold: Optional[int] = None
    plugins_dir: Optional[str] = None
    enabled_plugins: Optional[list] = None
    models: Optional[list] = None


# 敏感字段：提交值为空或带脱敏标记时一律跳过，避免用占位符覆盖真实密钥
_SECRET_FIELDS = ("api_key",)
_MASK_MARK = "***"


def _is_secret_placeholder(value) -> bool:
    """判断提交的敏感字段值是否为占位符（空串或含脱敏标记）。"""
    return not isinstance(value, str) or value == "" or _MASK_MARK in value


@app.post("/api/config")
async def api_save_config(req: ConfigUpdateRequest, user_id: str = Depends(_require_user)):
    """保存配置到 config.yaml"""
    # 读取现有配置作为基础
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                current = yaml.safe_load(f) or {}
        else:
            current = {}
    except Exception:
        current = {}

    # 仅覆盖传入的非 None 字段
    updates = req.dict(exclude_none=True)

    # 敏感字段回写保护：占位符跳过
    for key in _SECRET_FIELDS:
        if key in updates and _is_secret_placeholder(updates[key]):
            del updates[key]

    # models 列表中每个模型的 api_key 同样做占位符保护：
    # 前端只回传 api_key_masked，真实密钥按原列表位置保留
    models_update = updates.get("models")
    if isinstance(models_update, list):
        old_models = current.get("models") or []
        cleaned = []
        for i, m in enumerate(models_update):
            if not isinstance(m, dict):
                cleaned.append(m)
                continue
            item = dict(m)
            item.pop("api_key_masked", None)
            if _is_secret_placeholder(item.get("api_key")):
                item.pop("api_key", None)
                old_key = old_models[i].get("api_key") if i < len(old_models) and isinstance(old_models[i], dict) else None
                if old_key:
                    item["api_key"] = old_key
            cleaned.append(item)
        updates["models"] = cleaned

    current.update(updates)

    # 写回
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.dump(current, f, allow_unicode=True, default_flow_style=False, sort_keys=False)
    # 配置含明文 API Key，收紧为仅属主可读写
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass

    return {"ok": True, "message": "配置已保存，重启 Gateway 生效"}


def _apply_config_inplace(target: "AgentConfig", new_cfg: "AgentConfig") -> None:
    """把新配置逐字段写进 target，保持对象引用不变。

    原地改写而非替换对象：AgentLoop / TeamOrchestrator / 摘要器闭包持有的都是
    同一个 config 引用，替换对象会让它们继续指向旧配置。
    """
    import dataclasses
    for f in dataclasses.fields(AgentConfig):
        # 运行时选择的思考强度不来自 config.yaml，reload 时保留当前会话已选档位
        if f.name == "reasoning_effort_override":
            continue
        setattr(target, f.name, getattr(new_cfg, f.name))


@app.post("/api/config/reload")
async def api_reload_config(user_id: str = Depends(_require_user)):
    """重新读取 config.yaml 并原地更新运行中会话的配置，无需重启进程。

    对应 CLI 的 /refresh_config。只覆盖内存中的配置项；plugins_dir /
    enabled_plugins 的改动仍需重启（插件在启动时加载，热重载未实现）。
    """
    global _gw_config
    path = os.path.expanduser("~/.jify/config.yaml")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"配置文件不存在: {path}")
    try:
        new_cfg = AgentConfig.load_from_yaml(path)
    except Exception as exc:
        logger.warning("config reload failed", exc_info=True)
        raise HTTPException(status_code=400, detail=f"配置加载失败: {str(exc).splitlines()[0]}")

    with _sessions_lock:
        targets = [(s.agent.config, s.agent) for s in _sessions.values()]
    # 配置对象可能被多个会话共享，按 id 去重后只改写一次
    seen = set()
    updated = 0
    for cfg, agent in targets:
        if id(cfg) in seen:
            continue
        seen.add(id(cfg))
        prev_active = cfg.active_model_name
        prev_key = (cfg.provider, cfg.model)
        _apply_config_inplace(cfg, new_cfg)
        # 模型列表变了，原激活项可能已不存在：仍在则继续用它，否则回退到首个
        if prev_active and cfg.activate_model(prev_active):
            pass
        if prev_key != (cfg.provider, cfg.model):
            # 换了供应商/模型，上一轮的思考签名不再有效，回传会被网关拒绝
            agent.clear_reasoning_content()
        updated += 1

    # 模块级配置同步，供之后新建的会话取到最新值
    if id(_gw_config) not in seen:
        prev_active = _gw_config.active_model_name
        _apply_config_inplace(_gw_config, new_cfg)
        if prev_active:
            _gw_config.activate_model(prev_active)

    return {
        "ok": True,
        "updated": updated,
        "model": new_cfg.model,
        "provider": new_cfg.provider,
        "models": [m.name for m in new_cfg.models],
    }


@app.post("/api/admin_login")
async def api_admin_login(req: AdminLoginRequest, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    if is_login_rate_limited(client_ip):
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")

    admin_token = get_admin_token()
    if not admin_token:
        raise HTTPException(status_code=500,
                            detail="网关未生成管理员 token（请通过 jify gateway 启动）")
    if req.token != admin_token:
        record_login_failure(client_ip)
        raise HTTPException(status_code=401, detail="管理员 token 错误")

    clear_login_failures(client_ip)
    token = _create_token("admin", "admin")
    return {"token": token, "user_id": "admin", "username": "admin"}


# 退出登录

@app.post("/api/logout")
async def api_logout(token: str = __import__('fastapi').Query(...)):
    ok = _revoke_token(token)
    return {"ok": ok}


# 会话管理 REST API（按 user 隔离；列表合并内存 live 会话与 DB 持久会话）

@app.get("/api/sessions")
async def api_list_sessions(token: str = Query(...)):
    user_id = _validate_token(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="未授权：无效或过期的 token")

    # DB 持久会话（标题取首条用户输入；message_count=0 的空壳会话不展示）
    db_sessions = []
    try:
        from storage.db import get_db
        db_sessions = [s for s in get_db().list_sessions(limit=50) if s["message_count"]]
    except Exception:
        db_sessions = []

    # 合并：live 会话的标题优先（含未保存的最新一轮），DB 补充进程重启前的历史
    seen = set()
    merged = []
    for s in _list_sessions(user_id):
        seen.add(s.session_id)
        merged.append({"id": s.session_id, "title": s.title or "新会话", "created_at": s.created_at, "live": True})
    for s in db_sessions:
        if s["id"] not in seen:
            title = (s["first_user_message"] or "").strip().replace("\n", " ")[:20] or "历史会话"
            merged.append({"id": s["id"], "title": title, "created_at": s["created_at"], "live": False})

    return {"sessions": merged}


@app.get("/api/sessions/{session_id}/messages")
async def api_get_session_messages(session_id: str, token: str = Query(...)):
    """返回 DB 中该会话的消息记录（刷新/切换会话时前端渲染历史用）"""
    user_id = _validate_token(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="未授权：无效或过期的 token")
    from storage.db import get_db
    try:
        messages = get_db().load_messages(session_id)
    except Exception:
        messages = []
    return {
        "messages": [
            {
                "role": m["role"],
                "content": m["content"],
                # tool_calls / tool_call_id 供前端还原工具卡片，缺了它们历史里就只剩
                # 一段没有出处的正文（模型侧靠 AgentLoop.load_conversation 同理还原）
                **({"tool_calls": m["tool_calls"]} if m.get("tool_calls") else {}),
                **({"tool_call_id": m["tool_call_id"]} if m.get("tool_call_id") else {}),
                **({"is_error": True} if m.get("is_error") else {}),
                # 思考痕迹：前端按折叠段落展示，模型侧由 load_conversation 还原
                **({"reasoning_content": m["reasoning_content"]}
                   if m.get("reasoning_content") else {}),
                **({"thinking_blocks": m["thinking_blocks"]}
                   if m.get("thinking_blocks") else {}),
            }
            for m in messages
        ]
    }


@app.post("/api/sessions")
async def api_create_session(token: str = Query(...)):
    user_id = _validate_token(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="未授权：无效或过期的 token")
    with _sessions_lock:
        session = _create_session(user_id)
        evicted = _sweep_sessions_locked()
    # Hook session_start 放锁外：插件可能耗时，不能带着 _sessions_lock 执行
    trigger_session_start(session.session_id, source="gateway", resumed=session.resumed)
    # 落库丢线程池：新建会话路径上不做同步 SQLite 写，避免冻结事件循环
    if evicted:
        await asyncio.to_thread(_flush_evicted, evicted)
    _start_sweeper()
    return {"id": session.session_id, "title": session.title or "新会话"}


# 空闲唤醒轮的驱动输入：真实的事件内容由 agent 的注入点在迭代开头以
# system-reminder 补上，这条只是让 run() 正常起轮的占位说明（不进用户气泡）。
_BG_WAKE_PROMPT = (
    "<system-reminder>后台任务完成事件已到达，事件详情见后续注入的通知。"
    "请查看完成结果并继续推进此前转入后台的任务；若无后续工作，简要汇报结果即可。"
    "这不是用户的新指令。</system-reminder>"
)

# 附件落盘根：~/.jify/uploads/<session_id>/（会话隔离，删会话整目录回收）。
# 网页图、截图这类附件本地没有实际文件，到手只是内存字节——必须先落盘
# 成文件才有路径给 agent 读；有原路径的拖拽附件直接引用原地，不走这里。
UPLOAD_ROOT = os.path.expanduser("~/.jify/uploads")
_UPLOAD_MAX_BYTES = 50 * 1024 * 1024


def _write_upload(target: str, raw: bytes) -> None:
    with open(target, "wb") as f:
        f.write(raw)


@app.post("/api/upload")
async def api_upload(request: Request, token: str = Query(...)):
    """前端拖拽 / 粘贴 / 选择器送来的文件，存进本会话工作目录并返回绝对路径。

    文件名与 session id 都来自请求头，按不可信输入处理：文件名剥掉路径成分
    与不可打印字符再截长，session id 只允许字母数字下划线连字符（拼路径前
    校验），不接受任何「存到指定位置」的指示——目录名永远由服务端自己拼。
    """
    user_id = _validate_token(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="未授权：无效或过期的 token")
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="空文件")
    if len(raw) > _UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="文件超过大小上限（50 MB）")
    sid = (request.headers.get("x-session-id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid):
        raise HTTPException(status_code=400, detail="无效会话 id")
    name = os.path.basename(unquote(request.headers.get("x-filename") or "file").replace("\\", "/")).strip()
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '/\\:*?"<>|')[:80] or "file"
    folder = os.path.join(UPLOAD_ROOT, sid)
    os.makedirs(folder, exist_ok=True)
    # 同名冲突递增序号，不覆盖既有文件（历史附件路径因此始终有效）
    stem, ext = os.path.splitext(name)
    target = os.path.join(folder, name)
    n = 1
    while os.path.exists(target):
        target = os.path.join(folder, f"{stem}-{n}{ext}")
        n += 1
    await asyncio.to_thread(_write_upload, target, raw)
    return {"ok": True, "path": target, "name": os.path.basename(target), "size": len(raw)}


@app.delete("/api/sessions/{session_id}")
async def api_delete_session(session_id: str, token: str = Query(...)):
    user_id = _validate_token(token)
    if not user_id:
        raise HTTPException(status_code=401, detail="未授权：无效或过期的 token")
    with _sessions_lock:
        session = _sessions.get(session_id)
        if session and session.user_id != user_id:
            session = None
        if session:
            del _sessions[session_id]
    # 删除前保存，避免丢消息。先从字典摘除再在锁外写库：
    # 锁内只做字典操作，写 SQLite 的耗时 IO 丢进线程池，不冻结事件循环
    # 在途审批先判中断：本会话的连接/会话都已消失，不会有人再来点按钮，
    # 留着只会让工具线程空等到 120s 超时。
    try:
        _approval_bridge.purge(session_id)
    except Exception:
        logger.debug("delete-session purge approval failed: %s", session_id, exc_info=True)
    if session:
        try:
            await asyncio.to_thread(session.agent.save_conversation)
        except Exception:
            logger.warning("delete-session save failed: %s", session_id, exc_info=True)
        # Hook session_end：仅对内存中存活的会话触发（已淘汰的会话在 evict 时已触发过）
        try:
            await asyncio.to_thread(
                trigger_session_end, session.session_id,
                list(session.agent.messages), "gateway", "delete",
            )
        except Exception:
            logger.warning("delete-session session_end hook failed: %s", session_id, exc_info=True)
        # 释放该会话常驻的后台压缩线程；不投哨兵则线程永不退出
        session.agent.ctx.shutdown()
        # 连同该会话独占的 worker 线程一起回收
        await asyncio.to_thread(_release_team, getattr(session.agent, "team_key", ""))
    # 持久会话同步清 DB（非 live 会话只有 DB 记录；live 会话已保存，一并删除）
    try:
        from storage.db import get_db
        await asyncio.to_thread(get_db().delete_session, session_id)
    except Exception:
        logger.warning("delete-session db removal failed: %s", session_id, exc_info=True)
        raise HTTPException(status_code=500, detail="删除会话失败")
    # 附件目录随会话一起删：附件的语义就是「属于这段对话」，会话删了引用即断，
    # 留着的只是磁盘垃圾。失败不阻塞删除流程（目录可能本来就没有）
    try:
        shutil.rmtree(os.path.join(UPLOAD_ROOT, session_id), ignore_errors=True)
    except Exception:
        logger.debug("delete-session uploads cleanup failed: %s", session_id, exc_info=True)

    # 同步清历史流：stream 表是 append-only 的原文存档，session_search 靠它检索。
    # 不清会留下「删除后仍能搜到原文」的残留——用户点删除就是要彻底扔掉，
    # 压缩路径的「只标记不删除」语义在这里不适用。
    try:
        from storage.stream import get_stream_store
        await asyncio.to_thread(get_stream_store().delete_session, session_id)
    except Exception:
        logger.warning("delete-session stream removal failed: %s", session_id, exc_info=True)
    return {"ok": True}


# WebSocket 端点
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    token = ws.query_params.get("token", "")
    user_id = _validate_token(token)
    if not user_id:
        # 必须先 accept 再 close：未 accept 就 close 时 Starlette 回 HTTP 403，
        # 浏览器侧只能看到 close code 1006，前端无法区分「token 失效」与「网络断开」。
        # 那样网关重启（内存 token 丢失）后前端会一直重连、一直失败，也不会提示重新登录。
        # accept 后立即 close 不交换任何业务数据，不影响安全性。
        await ws.accept()
        await ws.close(code=4001, reason="未授权：无效或过期的 token")
        return
    await ws.accept()
    session_id = ws.query_params.get("session_id", "")
    # 恢复路径含 SQLite 读取 + AgentLoop 构造（磁盘 IO），丢线程池避免冻结事件循环
    session = await asyncio.to_thread(_get_or_create_session, user_id, session_id)
    # console 必须在会话确定后才能建：它的 session_key 决定从公共 event_bus
    # 里只取本会话的事件（多会话时否则会互相抢进度）
    console = WebSocketConsole(ws, session_key=session.session_id)
    session.console = console
    agent = session.agent

    # 通知前端当前绑定会话（首次连接无 session_id 时由后端新建并回传 id）
    # 同时回传模型列表与当前激活项，供输入框模型选择栏使用
    await ws.send_json({
        "type": "session_ready",
        "session_id": session.session_id,
        "title": session.title or "新会话",
        "models": [m.name for m in agent.config.models],
        "active_model": agent.config.active_model_name or (agent.config.models[0].name if agent.config.models else ""),
        "effort": agent.config.reasoning_effort_override or "",
    })

    def _usage_payload() -> dict | None:
        """上下文用量快照（token 口径，与 CLI 状态栏同一数据源）。

        window<=0 说明配置里没这个模型的窗口标注，宁可不推也不给假基准。
        """
        try:
            window = int(agent._active_context_window())
            used = int(agent._context_tokens())
        except Exception:
            return None
        if window <= 0 or used <= 0:
            return None
        return {"type": "usage", "used": used, "window": window}

    # 建连先推一次当前值（含 resume 场景：锚点从持久化恢复，直接有真实量）
    _usage_init = _usage_payload()
    if _usage_init:
        await ws.send_json(_usage_init)

    system_prompt = _build_system_prompt()

    # 工具 schema 不在此处定快照：MCP 工具是后台线程加载的，可能在连接建立
    # 之后才注册完成。改为每处理一条 chat 消息时用 build_tool_schemas() 实时
    # 构建，使已建立的连接也能拿到新工具。

    # 多会话下每个会话保留独立历史，连接时不再 clear_history；
    # 仅清空上一会话残留的 event_bus 事件（todo/diff/message 等），避免跨会话泄漏
    console.drain_events()

    # 上一步把断线期间积压的 team_update 一并丢了。事件是单向流，丢了不会补发，
    # 右栏会一直空白直到该 worker 下次上报 —— 若它此时已经收尾，就永久空着。
    # 故建连后排一次全量快照：拿到的是各 worker 最后一次投递的状态。
    try:
        from team import get_leader
        leader = get_leader(session.agent.team_key)
        if leader is not None:
            snap = leader.snapshot()
            # 空快照也要发：前端是「替换」语义，不发的话断线前残留的面板
            # （worker 已销毁/已收尾）会一直留在界面上。
            await ws.send_json({"type": "team_snapshot", "workers": snap})
    except Exception:
        logger.debug("team snapshot failed: %s", session.session_id, exc_info=True)

    _drain_stop = threading.Event()

    async def _drain_loop():
        # (ContextManager 实例, (版本号, 长度))：带实例本身是为了 /clear 重建 ctx
        # 后必推一次，不靠 id() 复用与否来判定。
        last_summary_mark = None
        # 上下文用量的推送指纹：消息条数 + usage 锚点 + 窗口。三者任一变化
        # 才重算（发消息/工具结果追加、压缩重写、切模型缩放窗口），空转轮次
        # 零估算成本；used 的计算沿 CLI 状态栏同一口径（锚点 + 增量估算）。
        last_usage_mark: tuple | None = None
        # 已推给本连接的在途交互请求：id -> kind（"approval" / "question"）。
        # poll 不消费请求（同一会话的多个连接都要能看到弹窗，谁先点谁生效），
        # 靠这个集合去重；请求从 live_ids 消失后（其它连接点了 / 超时 / 被清理）
        # 补发对应的 *_resolved 关掉弹窗。
        pushed_approvals: dict = {}
        while not _drain_stop.is_set():
            # 轮询 Web 审批桥：只取本会话的请求，避免多标签页/多会话时弹窗串台
            live = _approval_bridge.live_ids(session.session_id)
            for gone in sorted(set(pushed_approvals) - live):
                kind = pushed_approvals.pop(gone)
                ev = "user_question_resolved" if kind == "question" else "approval_resolved"
                await ws.send_json({"type": ev, "id": gone})
            req = _approval_bridge.poll(session.session_id, seen=pushed_approvals)
            while req is not None:
                kind = req.get("kind") or "approval"
                pushed_approvals[req.get("id")] = kind
                ev = "user_question" if kind == "question" else "approval_request"
                await ws.send_json({"type": ev, **req})
                req = _approval_bridge.poll(session.session_id, seen=pushed_approvals)
            await console.drain_outgoing()
            # 旁路摘要同步：后台压缩线程随时可能改写 session_summary，
            # 右栏要跟着变。先比指纹再取正文 —— 摘要可能上十万字符，
            # 每 50ms 无脑拷贝一遍没有必要。
            ctx = session.agent.ctx
            mark = (ctx, ctx.summary_revision())
            if mark != last_summary_mark:
                last_summary_mark = mark
                await ws.send_json({
                    "type": "summary",
                    "content": ctx.get_session_summary(),
                })
            # 上下文用量同步：与摘要同款「先比指纹再取值」的推送节奏。
            # used 的计算可能要遍历锚点后的新增消息，指纹不变时零成本。
            try:
                _window = int(agent._active_context_window())
                _usage_mark = (len(agent.messages),
                               int(getattr(agent, "_usage_anchor_tokens", 0) or 0),
                               _window)
            except Exception:
                _usage_mark = None
            if _usage_mark is not None and _usage_mark != last_usage_mark:
                last_usage_mark = _usage_mark
                _usage = _usage_payload()
                if _usage:
                    await ws.send_json(_usage)
            await asyncio.sleep(0.05)

    drain_task = asyncio.create_task(_drain_loop())
    run_task: Optional[asyncio.Task] = None

    async def _settle_after_interrupt() -> None:
        """用户刚点过停止时，给收尾中的任务一个短暂窗口再判定忙闲。

        点停止只置中断标记，正在阻塞的那一次 HTTP 请求（连接超时）无法中途
        掐断，run() 还要一点时间才返回。没有这个窗口，「刚停就切模型 / 清空」
        会被误判成任务运行中而直接拒绝。
        """
        if not (run_task and not run_task.done() and agent.interrupt_requested):
            return
        try:
            # shield：超时只放弃等待，绝不取消仍在自己收尾的任务
            await asyncio.wait_for(asyncio.shield(run_task), timeout=3.0)
        except asyncio.TimeoutError:
            pass
        except Exception:
            pass  # 任务自身异常与本次操作无关，下面按 run_task 状态判断

    async def _start_round(user_message: str) -> None:
        """起一轮模型执行（用户消息与空闲唤醒共用同一个入口）。

        调用方负责前置校验（忙闲、附件拼装）；这里只做与「这一轮」绑定的
        公共动作：清中断标记、取工具集、建任务。
        """
        nonlocal run_task
        from tools.approval import clear_break
        # 显式传会话 id：此处 WS 处理端还没设置审批归属 contextvar，
        # 不带参数会清掉「无归属」桶，本会话残留的中断标记反而留下。
        clear_break(session.session_id)

        # 每条 chat 消息实时取一次工具集：MCP 工具若在连接建立后才加载
        # 完成，本轮即可用上，无需用户重连。单轮内 agent.run 用同一份
        # 传入的列表，工具不会中途变化。
        tool_schemas = build_tool_schemas()

        async def _run(_msg=user_message, _schemas=tool_schemas):
            nonlocal run_task
            # 标注审批归属：asyncio.to_thread 会传播 contextvars，
            # 工具线程里发起的审批因此带上本会话 id，只推给本连接
            from tools.approval import set_approval_owner, reset_approval_owner
            owner_token = set_approval_owner(session.session_id)
            try:
                result = await asyncio.to_thread(
                    agent.run,
                    message_id=str(uuid.uuid4()),
                    user_message=_msg,
                    system_prompt=system_prompt,
                    console=console,
                    tool_schemas=_schemas,
                )
                await console.drain_outgoing()
                await ws.send_json({
                    "type": "done",
                    "content": result.get("final_response", "") if result else "",
                })
            except Exception as e:
                await ws.send_json({"type": "error", "content": str(e)})
            finally:
                reset_approval_owner(owner_token)
                with _waking_lock:
                    _waking.discard(session.session_id)
                await ws.send_json({"type": "status", "phase": "idle", "text": "就绪"})
                run_task = None

        run_task = asyncio.create_task(_run())

    async def _bg_wake_loop() -> None:
        """空闲唤醒：本会话的后台 exec 命令完成后自动起一轮续做。

        没有它的话，完成事件只在下一轮 run() 迭代开头被注入（用户得再
        发一条消息才看得到「后台已执行完毕」），与 CLI 的空闲唤醒不对称。
        只在完全空闲（无在途轮次）时起轮，避免打断进行中的对话。
        """
        from tools.builtin.exec_tool import has_background_events
        while not _drain_stop.is_set():
            await asyncio.sleep(0.5)
            try:
                if run_task is not None and not run_task.done():
                    continue
                if not has_background_events(session.session_id):
                    continue
                # 同一会话多连接共用一批事件：抢占式认领，避免并发起两轮
                with _waking_lock:
                    if session.session_id in _waking:
                        continue
                    _waking.add(session.session_id)
                # 先告诉前端「这一轮不是用户发的」：前端要开一个新气泡，
                # 否则流式内容会并进上一条回答里
                await ws.send_json({"type": "bg_wake"})
                await _start_round(_BG_WAKE_PROMPT)
            except Exception:
                logger.debug("bg wake loop failed: %s", session.session_id, exc_info=True)
                with _waking_lock:
                    _waking.discard(session.session_id)

    bg_wake_task = asyncio.create_task(_bg_wake_loop())

    try:
        while True:
            data = await ws.receive_json()
            msg_type = data.get("type", "")

            if msg_type == "chat":
                # 刚点过停止时同样给收尾窗口：否则 run_task 尚未清空，
                # 「停止 → 切模型 → 立刻发消息」会被误判成「已有任务运行中」
                await _settle_after_interrupt()
                if run_task and not run_task.done():
                    await ws.send_json({"type": "error", "content": "已有任务运行中"})
                    continue

                user_message = data.get("content", "").strip()
                raw_attachments = data.get("attachments") or []
                if not user_message and not raw_attachments:
                    continue

                # 首次消息时生成会话标题（取用户原话，不含下面拼的附件清单）
                if not session.title:
                    session.title = (user_message or raw_attachments[0].get("name", ""))[:20]

                # 附件路径两种来源：拖拽文件直接引用用户本机的原路径（与手打路径
                # 同一能力，不做目录限制），粘贴/无路径拖拽经 /api/upload 落进会话
                # 目录。校验统一为「必须已存在」——不存在的路径进上下文只会让
                # 模型一次白跑。文件夹（拖拽整个目录）同样放行并标注「目录」，
                # agent 拿到路径后用 exec 自行列内容。消息里只拼名称与路径，
                # 内容不内联：让 agent 按需用 read_file 读，用户消息与历史保持紧凑。
                if raw_attachments:
                    kept = []
                    for a in raw_attachments:
                        try:
                            # 先判原始串再 realpath：realpath("") 会解析成当前
                            # 工作目录，不拦会把空路径附件错当成一个目录
                            raw_path = str(a.get("path") or "").strip()
                            if not raw_path:
                                continue
                            real = os.path.realpath(raw_path)
                            if not os.path.exists(real):
                                continue
                            kept.append((str(a.get("name") or os.path.basename(real))[:80], real,
                                         int(a.get("size") or 0), os.path.isdir(real)))
                        except Exception:
                            continue
                    if kept:
                        block = "\n".join(
                            f"- {n}（目录）：{p}" if is_dir else f"- {n}（{sz:,} 字节）：{p}"
                            for n, p, sz, is_dir in kept
                        )
                        user_message = f"{user_message}\n\n[附件]\n{block}" if user_message else f"[附件]\n{block}"
                if not user_message:
                    continue
                    await ws.send_json({"type": "session_title", "session_id": session.session_id, "title": session.title})

                await _start_round(user_message)

            elif msg_type == "approval_response":
                aid = data.get("id", "")
                approved = bool(data.get("approved", False))
                break_loop = bool(data.get("break", False))
                # 先回填，再按成败决定是否开启「本轮全放行」：弹窗超时后
                # 请求已不在 _pending 里，respond 返回 False。若先置位 auto，
                # 这次已失效的点击会把本会话后续审批全部放行。
                ok = _approval_bridge.respond(aid, approved, break_loop)
                # 本轮全放行：本会话本轮后续审批直接通过，不再逐个弹窗。
                # 显式传会话 id，避免多会话互相影响。
                if ok and data.get("auto"):
                    from tools.approval import set_auto_approve
                    set_auto_approve(True, owner=session.session_id)

            elif msg_type == "question_response":
                # 提问弹窗回传：index 为选项下标，null 表示跳过/Esc
                aid = data.get("id", "")
                idx = data.get("index")
                if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                    idx = None
                _approval_bridge.respond_question(aid, idx)

            elif msg_type == "switch_model":
                # 运行时切换当前会话使用的模型配置（不写盘，仅影响本 AgentLoop 实例）
                name = data.get("name", "")
                await _settle_after_interrupt()
                if run_task and not run_task.done():
                    await ws.send_json({"type": "error", "content": "任务运行中，无法切换模型"})
                    continue
                if agent.config.activate_model(name):
                    agent.clear_reasoning_content()
                    await ws.send_json({"type": "model_switched", "name": name, "model": agent.config.model})
                else:
                    await ws.send_json({"type": "error", "content": f"未找到模型配置: {name}"})

            elif msg_type == "switch_effort":
                # 运行时切换思考强度档位（不写盘，仅影响本 AgentLoop 实例）
                raw_effort = str(data.get("effort", "") or "").strip().lower()
                effort = "" if raw_effort in ("", "default") else raw_effort
                await _settle_after_interrupt()
                if run_task and not run_task.done():
                    await ws.send_json({"type": "error", "content": "任务运行中，无法切换思考强度"})
                    continue
                if effort not in EFFORT_LEVELS:
                    await ws.send_json({"type": "error", "content": f"无效的思考强度档位: {raw_effort}"})
                    continue
                agent.config.reasoning_effort_override = effort or None
                # 思考记录/签名与档位绑定，切换后旧思考块不再回传，避免网关拒收
                agent.clear_reasoning_content()
                await ws.send_json({"type": "effort_switched", "effort": effort})

            elif msg_type == "interrupt":
                agent.interrupt()
                await ws.send_json({"type": "interrupted"})

            elif msg_type == "clear":
                # clear_history 会清空 messages 并重建 ctx，全程无锁。
                # 若此时 agent 线程正在 _run_impl 里读写 self.messages，
                # 消息序列会断裂、_turn_start_idx 失效。故与 switch_model 一致，
                # 任务运行中拒绝清空；但用户刚点过停止时同样给收尾窗口。
                await _settle_after_interrupt()
                if run_task and not run_task.done():
                    await ws.send_json({"type": "error", "content": "任务运行中，无法清空会话"})
                    continue
                _old_sid = getattr(agent, "_session_id", None)
                _old_msgs = list(agent.messages)
                agent.clear_history()
                # Hook：清空 = 旧会话结束 + 新会话开始（新会话 id 在首次发言时才分配）
                trigger_session_end(_old_sid, _old_msgs, source="gateway", reason="clear")
                trigger_session_start(getattr(agent, "_session_id", None), source="gateway")
                await ws.send_json({"type": "cleared"})
                await ws.send_json({"type": "status", "phase": "idle", "text": "就绪"})

    except WebSocketDisconnect:
        pass
    finally:
        _drain_stop.set()
        if drain_task and not drain_task.done():
            drain_task.cancel()
        if bg_wake_task and not bg_wake_task.done():
            bg_wake_task.cancel()
        if run_task and not run_task.done():
            run_task.cancel()
        # 解除活跃标记：active 为 True 的会话不参与回收，不清就会永远驻留内存。
        # 仅当仍是本连接的 console 时才清 —— 同一会话可能被另一个标签页接管，
        # 此时 session.console 已指向新连接的 console，不能被本连接清掉。
        if session.console is console:
            session.console = None
            # 本会话没有活跃连接了，没人会再点审批按钮。把在途请求判为中断，
            # 让阻塞的工具线程立刻返回，而不是空等到 120s 超时。
            # 只在「确实是本连接」时做：被别的标签页接管时会话仍有主人。
            try:
                _approval_bridge.purge(session.session_id)
            except Exception:
                logger.debug("disconnect purge approval failed: %s",
                             session.session_id, exc_info=True)
        # 断开时保存会话：写库丢进线程池，避免长会话序列化+全量重写冻结事件循环
        session_id = None
        try:
            session_id = await asyncio.to_thread(agent.save_conversation)
        except asyncio.CancelledError:
            # 服务关停/任务取消时线程池 await 无法完成，退回同步保存兜底一次，
            # 代价是关停瞬间阻塞（此时已无并发请求），换取最后一轮不丢
            try:
                session_id = agent.save_conversation()
            except Exception:
                logger.warning("shutdown save (sync fallback) failed: %s",
                               session.session_id, exc_info=True)
                session_id = None
        except Exception:
            # ws 已断开时后续 send 会失败，但保存失败必须留痕，否则是静默丢数据
            logger.warning("disconnect save failed: %s", session.session_id, exc_info=True)
        if session_id:
            try:
                await ws.send_json({
                    "type": "session_saved",
                    "session_id": session_id,
                    "content": f"本次全程对话已保存，session_id: {session_id}",
                })
            except Exception:
                pass  # ws 已断开，通知发不出去属正常



# 构建 system prompt
def _build_system_prompt() -> str:
    """统一 system prompt 构建。Gateway 为单人模式，不按 user_id 隔离。"""
    from config.system_prompt import SystemPromptBuilder
    builder = SystemPromptBuilder()
    return builder.build()


if __name__ == "__main__":
    # 唯一启动入口是 cli/app.py 的 gateway 子命令。此块仅作提示。
    import sys
    print("请使用 Jify 的 gateway 子命令启动服务：\n"
          "  jify gateway [--port 9090] [--host 127.0.0.1]", file=sys.stderr)
    sys.exit(1)
