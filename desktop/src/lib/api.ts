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

export type Part =
  | { kind: 'text'; text: string }
  | { kind: 'thinking'; text: string }
  | { kind: 'note'; text: string; error?: boolean }
  | { kind: 'diff'; text: string }
  | {
      kind: 'tool'
      id: string
      name: string
      status: 'running' | 'ok' | 'error'
      result?: string
    }

export interface Turn {
  id: string
  /** system：命令回执，不是模型发言，渲染成一条独立的窄行 */
  role: 'user' | 'assistant' | 'system'
  parts: Part[]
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

  createSession() {
    return this.request<{ id: string; title: string }>('/api/sessions', { method: 'POST' })
  }

  deleteSession(id: string) {
    return this.request<{ ok: boolean }>(`/api/sessions/${id}`, { method: 'DELETE' })
  }

  loadMessages(id: string) {
    return this.request<{ messages: { role: string; content: string }[] }>(
      `/api/sessions/${id}/messages`,
    )
  }

  listSkills() {
    return this.request<{ skills: { name: string; description: string }[] }>('/api/skills')
  }

  wsUrl(sessionId?: string) {
    const host = this.baseUrl.replace(/^http/, 'ws')
    const params = new URLSearchParams({ token: this.token })
    if (sessionId) params.set('session_id', sessionId)
    return `${host}/ws?${params.toString()}`
  }
}
