export interface SessionMeta {
  id: string
  title: string
  created_at: string
  live?: boolean
}

export interface TodoItem {
  content: string
  status: string
  priority?: string
  id?: string
}

export interface ApprovalRequest {
  id: string
  tool_name: string
  args?: unknown
  preview?: string | null
}

/** ask_user 发起的提问：options 二选一起步，回传选中下标或 null（跳过）。 */
export interface UserQuestion {
  id: string
  question: string
  options: string[]
}

/** 一个 Worker 的实时状态。字段与 team.py 的 _emit_team_update 一一对应，
 *  缺失项（如刚预注册时的 elapsed）由渲染侧兜底。 */
export interface TeamWorker {
  task?: string
  status?: string
  tool_uses?: number
  last_tool?: string
  think?: string
  inbox?: number
  runs?: number
  /** 上一次出手的终态：completed / failed / limit_hit / interrupted / stopped */
  last_status?: string
  /** 起始时间戳（秒）。有它才算得出实时耗时，否则用 elapsed。 */
  _start?: number
  elapsed?: number
  sent_est?: number
  recv_est?: number
}

export type Part =
  | { kind: 'text'; text: string }
  | { kind: 'thinking'; text: string }
  /** action：该提示后面挂一个操作按钮。reconnect = 连接断开，点击重连。
   *  ok：成功态回执（绿色），与 error 互斥。
   *  tag：提示的分类标记。conn = 连接状态，重连成功时原地改写这一条而不是再堆一条。 */
  | { kind: 'note'; text: string; error?: boolean; action?: 'reconnect'; ok?: boolean; tag?: 'conn' }
  /** 用户消息附带的文件（发送时上传后的回显；历史回填不会产生该分片） */
  | { kind: 'file'; name: string; size: number; path?: string }
  | { kind: 'diff'; text: string }
  | {
      kind: 'tool'
      id: string
      name: string
      status: 'running' | 'ok' | 'error'
      /** 调用参数（JSON 文本预览）：实时流来自 tool_start.args，历史回填来自 tool_calls.arguments */
      args?: string
      result?: string
    }

export interface Turn {
  id: string
  /** system：命令回执，不是模型发言，渲染成一条独立的窄行 */
  role: 'user' | 'assistant' | 'system'
  parts: Part[]
}

/** 历史消息（DB 里存的完整形态，含工具调用与结果，用于回填界面） */
export interface HistoryMessage {
  role: string
  content: string
  /** assistant 本次发起的工具调用，结构与模型侧一致 */
  tool_calls?: {
    id?: string
    type?: string
    function?: { name?: string; arguments?: string }
  }[]
  /** tool 消息回指哪一次调用 */
  tool_call_id?: string
  is_error?: boolean
  /** OpenAI 兼容思考模型的思考原文 */
  reasoning_content?: string
  /** Anthropic thinking 块（含 signature），必须原样回传 */
  thinking_blocks?: { type: string; thinking?: string; signature?: string; data?: string }[]
}

/** 一个已上传到会话工作目录的附件（/api/upload 的返回形态） */
export interface Attachment {
  name: string
  size: number
  path: string
}

/** gateway 的 REST 客户端。token 由 Electron 主进程经 preload 交给渲染进程。 */
export class Api {
  constructor(
    private readonly baseUrl: string,
    private readonly token: string,
  ) {}

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    const url = `${this.baseUrl}${path}${path.includes('?') ? '&' : '?'}token=${this.token}`
    const res = await fetch(url, init)
    if (!res.ok) throw new Error(`${res.status} ${await res.text()}`)
    return (await res.json()) as T
  }

  listSessions() {
    return this.request<{ sessions: SessionMeta[] }>('/api/sessions')
  }

  deleteSession(id: string) {
    return this.request<{ ok: boolean }>(`/api/sessions/${id}`, { method: 'DELETE' })
  }

  loadMessages(id: string) {
    return this.request<{ messages: HistoryMessage[] }>(`/api/sessions/${id}/messages`)
  }

  listSkills() {
    return this.request<{ skills: { name: string; description: string }[] }>('/api/skills')
  }

  /** 附件上传：原始字节体 + 会话 id / 文件名走请求头。返回落盘后的绝对路径。 */
  async upload(sessionId: string, filename: string, body: ArrayBuffer): Promise<Attachment> {
    const res = await fetch(`${this.baseUrl}/api/upload?token=${this.token}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/octet-stream',
        'X-Session-Id': sessionId,
        // 文件名带中文/空格：头部只放 ASCII，名称做百分号编码，服务端 unquote
        'X-Filename': encodeURIComponent(filename),
      },
      body,
    })
    if (!res.ok) throw new Error(`${res.status} ${await res.text()}`)
    const data = (await res.json()) as { ok: boolean; path: string; name: string; size: number }
    return { name: data.name, size: data.size, path: data.path }
  }

  /** 读当前配置（含模型列表）。桌面端进入界面前先建了 WS，但 session_ready 还没回，
   *  故靠它提前填顶栏的模型选择栏（建连后 session_ready 会再对齐一次）。 */
  getConfig() {
    return this.request<{ config: { model: string; models: { name?: string }[] } }>('/api/config')
  }

  /** 重新读取 config.yaml 并原地更新运行中的配置（对应 CLI 的 /refresh_config） */
  reloadConfig() {
    return this.request<{ ok: boolean; updated: number; model: string; provider: string; models: string[] }>(
      '/api/config/reload',
      { method: 'POST' },
    )
  }

  wsUrl(sessionId?: string) {
    const host = this.baseUrl.replace(/^http/, 'ws')
    const params = new URLSearchParams({ token: this.token })
    if (sessionId) params.set('session_id', sessionId)
    return `${host}/ws?${params.toString()}`
  }
}
