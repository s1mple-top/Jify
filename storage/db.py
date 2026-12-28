# -*- coding: utf-8 -*-
"""
SQLite 对话持久化 - 单文件数据库，零依赖。

Schema:
  sessions  — 会话元信息（id, 时间, 身份, 模型）
  messages  — 完整消息记录（角色, 内容, tool_calls, 序号）

会话 key: 8 位 hex (uuid4 前 8 字符)，如 "a3f8b2c1"
"""

import sqlite3
import json
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

# 数据库文件放在项目根目录
_DB_PATH = Path.home() / ".jify" / "jify_history.db"


class ConversationDB:
    """对话数据库 — 会话 CRUD + 消息存取"""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = str(db_path or _DB_PATH)
        self._init_tables()


    # 初始化
    def _init_tables(self) -> None:
        with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn, conn:
            # 与 stream 表同库，必须同为 WAL，否则两套连接会在默认的 delete 日志模式下
            # 互相阻塞（stream 是逐条消息高频写入，db 保存是全量覆盖）。
            # WAL 是持久在库文件里的属性，只需设置一次。
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id            TEXT PRIMARY KEY,
                    created_at    TEXT NOT NULL,
                    ended_at      TEXT,
                    jify_name     TEXT,
                    model         TEXT,
                    message_count INTEGER DEFAULT 0,
                    context_tokens INTEGER,
                    context_message_count INTEGER
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id        TEXT NOT NULL,
                    role              TEXT NOT NULL,
                    content           TEXT NOT NULL,
                    tool_calls        TEXT,
                    tool_call_id      TEXT,
                    reasoning_content TEXT,
                    created_at        TEXT NOT NULL,
                    seq               INTEGER NOT NULL,
                    is_error          INTEGER NOT NULL DEFAULT 0,
                    thinking_blocks   TEXT,
                    FOREIGN KEY (session_id) REFERENCES sessions(id)
                )
            """)
            # 老库补列：后加的字段在已存在的库上不会走上面的 CREATE。
            # 列已存在时 ALTER 抛 OperationalError，忽略即可。
            cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
            for name, decl in (
                ("is_error", "INTEGER NOT NULL DEFAULT 0"),
                ("thinking_blocks", "TEXT"),
            ):
                if name in cols:
                    continue
                try:
                    conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {decl}")
                except sqlite3.OperationalError:
                    pass
            # sessions 表老库补列：上下文用量（恢复会话时免于全量估算）
            scols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
            for name, decl in (
                ("context_tokens", "INTEGER"),
                ("context_message_count", "INTEGER"),
            ):
                if name in scols:
                    continue
                try:
                    conn.execute(f"ALTER TABLE sessions ADD COLUMN {name} {decl}")
                except sqlite3.OperationalError:
                    pass
            # 加速按会话查询消息
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_messages_session
                ON messages(session_id, seq)
            """)
            conn.commit()


    # 会话操作
    def create_session(self, jify_name: str = "", model: str = "",
                       session_id: Optional[str] = None) -> str:
        """创建会话记录，返回 session_id。

        幂等：同一 id 重复调用不会报错也不会覆盖已有记录（INSERT OR IGNORE）。
        这样「首次真正产生内容时补建记录」可以安全地重复触发。
        """
        session_id = session_id or uuid.uuid4().hex[:8]
        now = datetime.now().isoformat()
        with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO sessions (id, created_at, jify_name, model) "
                "VALUES (?, ?, ?, ?)",
                (session_id, now, jify_name, model),
            )
            conn.commit()
        return session_id

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """获取会话元信息"""
        with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn, conn:
            row = conn.execute(
                "SELECT id, created_at, ended_at, jify_name, model, message_count, "
                "context_tokens, context_message_count "
                "FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "created_at": row[1],
            "ended_at": row[2],
            "jify_name": row[3],
            "model": row[4],
            "message_count": row[5],
            "context_tokens": row[6] or 0,
            "context_message_count": row[7] or 0,
        }

    def list_sessions(self, limit: int = 20) -> List[Dict[str, Any]]:
        """列出最近会话

        附带该会话「首条 / 末条用户输入」（first_user_message / last_user_message），
        供 /sessions 展示，便于用户凭印象回忆是哪次对话：首条定题，末条是收尾指令。
        SQL 侧只取前 200 字符，避免大段粘贴撑爆列表。
        """
        with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn, conn:
            rows = conn.execute(
                "SELECT s.id, s.created_at, s.ended_at, s.jify_name, s.model, s.message_count, "
                "  (SELECT substr(m.content, 1, 200) FROM messages m "
                "   WHERE m.session_id = s.id AND m.role = 'user' "
                "   ORDER BY m.seq ASC LIMIT 1) AS first_user_message, "
                "  (SELECT substr(m.content, 1, 200) FROM messages m "
                "   WHERE m.session_id = s.id AND m.role = 'user' "
                "   ORDER BY m.seq DESC LIMIT 1) AS last_user_message, "
                "  s.context_tokens, s.context_message_count "
                "FROM sessions s ORDER BY s.created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": r[0],
                "created_at": r[1],
                "ended_at": r[2],
                "jify_name": r[3],
                "model": r[4],
                "message_count": r[5],
                "first_user_message": r[6] or "",
                "last_user_message": r[7] or "",
                "context_tokens": r[8] or 0,
                "context_message_count": r[9] or 0,
            }
            for r in rows
        ]

    def close_session(self, session_id: str) -> None:
        """标记会话结束时间"""
        now = datetime.now().isoformat()
        with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn, conn:
            conn.execute(
                "UPDATE sessions SET ended_at = ? WHERE id = ?",
                (now, session_id),
            )
            conn.commit()

    def delete_session(self, session_id: str) -> None:
        """删除会话及其全部消息（gateway 删除会话时调用）"""
        with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn, conn:
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            conn.commit()


    # 消息存储
    def save_messages(
        self,
        session_id: str,
        messages: List[Dict[str, Any]],
        jify_name: str = "",
        model: str = "",
        context_tokens: Optional[int] = None,
    ) -> None:
        """
        批量保存消息列表。先删旧消息再全量写入（幂等）。

        messages 格式: [{"role", "content", "tool_calls"?, "tool_call_id"?, "reasoning_content"?}, ...]
        context_tokens: 保存时刻的上下文 token 估算值，恢复会话时作为估算基线；
                        传 None 表示不记录（老版本数据/无法估算时）。

        注意：本方法内部先 DELETE 该 session 的全部消息再 INSERT，是**全量覆盖**语义。
        调用方传入的必须是该会话的完整历史（当前活上下文），不能只传增量/本次新增，
        否则之前已入库的轮次会被删掉。判断「是否需要写」属于调用方职责（见
        AgentLoop.save_conversation 的 dirty 标记），不要用增量数据来驱动全量覆盖。
        """
        now = datetime.now().isoformat()
        with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn, conn:
            # 更新或创建 session
            # 会话的身份与模型可能在中途变化（换模型、/clear 后重建），
            # 落库时以本次调用的入参为准，否则 sessions 表会一直停留在首次写入的值。
            conn.execute(
                "INSERT INTO sessions (id, created_at, ended_at, jify_name, model, message_count, "
                "context_tokens, context_message_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "ended_at = excluded.ended_at, "
                "jify_name = excluded.jify_name, "
                "model = excluded.model, "
                "message_count = excluded.message_count, "
                "context_tokens = excluded.context_tokens, "
                "context_message_count = excluded.context_message_count",
                (session_id, now, now, jify_name, model, len(messages),
                 context_tokens, len(messages) if context_tokens else None),
            )
            # 清除旧消息
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            # 批量插入
            rows = []
            for i, msg in enumerate(messages):
                rows.append((
                    session_id,
                    msg.get("role", ""),
                    msg.get("content", ""),
                    json.dumps(msg["tool_calls"]) if msg.get("tool_calls") else None,
                    msg.get("tool_call_id"),
                    msg.get("reasoning_content"),
                    now,
                    i,
                    1 if msg.get("is_error") else 0,
                    json.dumps(msg["thinking_blocks"]) if msg.get("thinking_blocks") else None,
                ))
            conn.executemany(
                "INSERT INTO messages "
                "(session_id, role, content, tool_calls, tool_call_id, reasoning_content, "
                " created_at, seq, is_error, thinking_blocks) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()

    def load_messages(self, session_id: str) -> List[Dict[str, Any]]:
        """加载会话的所有消息，按 seq 排序"""
        with closing(sqlite3.connect(self.db_path, timeout=10.0)) as conn, conn:
            rows = conn.execute(
                "SELECT role, content, tool_calls, tool_call_id, reasoning_content, is_error, "
                "thinking_blocks FROM messages WHERE session_id = ? ORDER BY seq",
                (session_id,),
            ).fetchall()
        result = []
        for row in rows:
            role, content, tc_json, tc_id, reasoning, is_error, tb_json = row
            msg: Dict[str, Any] = {
                "role": role,
                "content": content,
            }
            if tc_json:
                msg["tool_calls"] = json.loads(tc_json)
            if tc_id:
                msg["tool_call_id"] = tc_id
            if reasoning:
                msg["reasoning_content"] = reasoning
            if is_error:
                msg["is_error"] = True
            if tb_json:
                try:
                    msg["thinking_blocks"] = json.loads(tb_json)
                except (ValueError, TypeError):
                    # 坏数据不该让整个会话打不开，静默丢弃这一条即可
                    pass
            result.append(msg)
        return result



# 模块级便捷函数
_db_instance: Optional[ConversationDB] = None


def get_db() -> ConversationDB:
    """获取全局数据库实例（懒加载）"""
    global _db_instance
    if _db_instance is None:
        _db_instance = ConversationDB()
    return _db_instance
