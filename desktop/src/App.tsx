import { useCallback, useEffect, useLayoutEffect, useReducer, useRef, useState } from 'react'
import { Api, type ApprovalRequest, type Attachment, type Part, type SessionMeta, type TeamWorker, type TodoItem, type Turn, type UserQuestion } from './lib/api'
import { PROMPT_COMMANDS, SLASH_COMMANDS } from './lib/commands'
import { detectLang, saveLang, translate, LANGS, type Lang } from './lib/i18n'
import { detectTheme, saveTheme, THEMES, type Theme } from './lib/theme'
import { I18nContext } from './lib/i18nContext'
import Sidebar from './components/Sidebar'
import Inspector from './components/Inspector'
import TurnView from './components/TurnView'
import Composer from './components/Composer'
import ApprovalSeal from './components/ApprovalSeal'
import QuestionCard from './components/QuestionCard'

const uid = () => Math.random().toString(36).slice(2, 10)

/** 围栏长度随内容自适应：正文里出现 ``` 时升级为四个反引号，避免截断围栏 */
function fencedBlock(body: string, lang = ''): string {
  const fence = body.includes('```') ? '````' : '```'
  return `${fence}${lang}\n${body}\n${fence}`
}

/** 工具结果超长截断（与屏幕上的裁剪同理，导出文件不该被单个结果撑爆） */
function clipToolResult(text: string, t: (k: string, v?: Record<string, string | number>) => string): string {
  return text.length > 2000 ? `${text.slice(0, 2000)}\n${t('export.truncated', { n: text.length })}` : text
}

/** 把对话流组装成 Markdown，按屏幕语义结构化：用户/Jify 分节，思考收进可
 *  折叠 details（阅读器里默认收起，与界面行为一致），工具调用带参数与结果，
 *  diff 标 diff 语言围栏，系统回执不导出（界面反馈，非对话内容）。 */
function buildMarkdown(
  turns: Turn[],
  meta: { title: string; model: string; t: (k: string, v?: Record<string, string | number>) => string },
): string {
  const { t } = meta
  const pad = (n: number) => String(n).padStart(2, '0')
  const now = new Date()
  const when = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())}`
  const lines: string[] = [`# ${meta.title || t('app.sessionUntitled')}`, '', `> ${meta.model} · ${when}`, '']
  for (const turn of turns) {
    if (turn.role === 'user') {
      const text = turn.parts.map((p) => ('text' in p ? p.text : '')).join('').trim()
      if (!text) continue
      lines.push(`## ${t('export.user')}`, '', text, '')
    } else if (turn.role === 'assistant') {
      lines.push('## Jify', '')
      for (const part of turn.parts) {
        if (part.kind === 'text') {
          if (part.text.trim()) lines.push(part.text.trim(), '')
        } else if (part.kind === 'thinking') {
          if (part.text.trim()) {
            lines.push(
              `<details><summary>${t('export.thinking')} · ${t('thinking.chars', { n: part.text.length })}</summary>`,
              '',
              part.text.trim(),
              '',
              '</details>',
              '',
            )
          }
        } else if (part.kind === 'tool') {
          const suffix = part.status === 'error' ? ` · ${t('tool.error')}` : ''
          lines.push(`**${t('export.tool')}：\`${part.name}\`${suffix}**`, '')
          if (part.args) lines.push(fencedBlock(part.args), '')
          if (part.result) lines.push(fencedBlock(clipToolResult(part.result, t)), '')
        } else if (part.kind === 'diff') {
          if (part.text.trim()) lines.push(fencedBlock(part.text, 'diff'), '')
        } else if (part.kind === 'note') {
          lines.push(`> ${part.text}`, '')
        }
      }
    }
  }
  return lines.join('\n')
}

/** 国内模型中无法关闭思考的型号：桌面端「关闭」档位不提供。
 *  GLM-5.3 起思考强制开启（实测传 disabled 仍可能输出 thinking）；其余国内厂商实测可关。 */
const cannotDisableThinking = (name: string) => {
  const m = (name || '').toLowerCase()
  return /glm-5\.(?:[3-9]|[1-9]\d)/.test(m)
}

/** 一个会话的运行状态。前台会话同步落到 React state，后台会话只留在这里。 */
type RunState = {
  busy: boolean
  status: { key: string; vars?: Record<string, string | number> }
  phase: string
}

/**
 * 转入后台的会话。
 * ws 非 null 表示这一轮还在跑、连接仍在收流（切回时直接提回前台，不新建连接）；
 * ws 为 null 表示本轮已收尾，只留屏幕内容等切回时还原。
 */
type Detached = {
  ws: WebSocket | null
  turns: Turn[]
  run: RunState
  approvals: ApprovalRequest[]
  questions: UserQuestion[]
  title: string
  models: string[]
  model: string
  effort: string
  summary: string
  /** 上下文用量快照（token 口径，顶栏计量条）；null = 后端未知（无窗口标注） */
  usage: { used: number; window: number } | null
  workers: Record<string, TeamWorker>
  todos: TodoItem[]
}

const IDLE_RUN: RunState = { busy: false, status: { key: 'status.idle' }, phase: 'idle' }

export default function App() {
  const [boot, setBoot] = useState<JifyBootstrap | null>(null)
  const [fatal, setFatal] = useState<string | null>(null)
  const [sessions, setSessions] = useState<SessionMeta[]>([])
  const [sessionId, setSessionId] = useState('')
  const [title, setTitle] = useState('')
  const [turns, setTurns] = useState<Turn[]>([])
  const [todos, setTodos] = useState<TodoItem[]>([])
  // 旁路摘要：后端每轮 drain 会推当前 session_summary（是否已替换进上下文都推）
  const [summary, setSummary] = useState('')
  // 上下文用量：{used, window}，token 口径，与 CLI 状态栏同一数据源
  const [usage, setUsage] = useState<{ used: number; window: number } | null>(null)

  // 待发送附件：添加时立即上传到会话工作目录（chips 上挂的是已落盘的路径），
  // 发送后清空；切会话/断开时也清（路径属于原会话目录，跨会话发送会被
  // 网关的目录校验丢弃，留着只会让用户以为还能用）
  const [attachments, setAttachments] = useState<Attachment[]>([])
  const [dragOver, setDragOver] = useState(false)
  // team worker 实时状态：worker_id -> info。clear 事件按 id 或整体清空。
  const [workers, setWorkers] = useState<Record<string, TeamWorker>>({})
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([])
  const [questions, setQuestions] = useState<UserQuestion[]>([])
  const [models, setModels] = useState<string[]>([])
  const [model, setModel] = useState('')
  const [effort, setEffort] = useState('')
  const [busy, setBusy] = useState(false)
  const [lang, setLang] = useState<Lang>(detectLang)
  const [theme, setTheme] = useState<Theme>(detectTheme)
  // 状态存文案键 + 变量而不是成品字符串，切语言时已有状态也要跟着变
  const [status, setStatus] = useState<{ key: string; vars?: Record<string, string | number> }>({
    key: 'status.idle',
  })
  // 后端上报的执行阶段：idle / executing / compressing。
  // 压缩是同步阻塞的摘要调用，可能长达数十秒，界面上必须有痕迹。
  const [phase, setPhase] = useState('idle')

  const wsRef = useRef<WebSocket | null>(null)
  const apiRef = useRef<Api | null>(null)
  // 前台会话 id 与它的屏幕内容镜像：切走时要把这两样原样移交给后台条目，
  // 而 React state 在回调里读不到最新值，故各留一份 ref。
  const activeSidRef = useRef('')
  const turnsRef = useRef<Turn[]>([])
  // 每个会话的运行状态（busy / status / phase）。后台会话不落到 React state 上，
  // 只留在这里，切回时整体还原。
  const runRef = useRef<Map<string, RunState>>(new Map())
  // 已转入后台的会话：交互中切走时连接不断，本轮收尾后才断。
  // 每转入一条新的，若总数超过 5 条，就按转入顺序删掉最早一条已收尾的
  // （正在跑的连接不能丢，故全在跑时会短暂到 6 条）。被删的条目切回时重新建连。
  const detachedRef = useRef<Map<string, Detached>>(new Map())
  // 后台条目的变化没有 React state 可通知，用它强制重渲染（侧栏标记要跟着变）
  const [, bumpDetached] = useReducer((n: number) => n + 1, 0)
  // 本次建连是不是「用户点了重新连接」：用来区分「连上了又断」和「根本没连上」，
  // 后者不能再让用户点一次，直接给重启兜底提示
  const retryingRef = useRef(false)
  // 无会话（或连接未就绪）时用户发出的第一条消息：等连接建立后补投，
  // 否则这条输入只能丢掉，用户会以为发送失败了。存完整载荷（含附件清单），
  // 断线排队的那条不能把附件悄悄丢掉
  const pendingChatRef = useRef<{ content: string; attachments?: { name: string; path: string; size: number }[] } | null>(null)
  const streamRef = useRef<HTMLDivElement | null>(null)
  // 是否由程序接管滚动：用户一动就置 false，下次发送重新接管
  const pinnedRef = useRef(true)
  // 程序上一次写入的滚动位置，用于区分用户手动滚动
  const lastSetRef = useRef(0)

  const t = useCallback(
    (key: string, vars?: Record<string, string | number>) => translate(lang, key, vars),
    [lang],
  )

  const changeLang = useCallback((next: Lang) => {
    setLang(next)
    saveLang(next)
  }, [])

  const changeTheme = useCallback((next: Theme) => {
    setTheme(next)
    saveTheme(next)
  }, [])

  /** 写屏幕内容：前台写 React state，后台写进该会话的后台条目。 */
  const writeTurns = useCallback((sid: string, fn: (prev: Turn[]) => Turn[]) => {
    if (sid === activeSidRef.current) {
      const next = fn(turnsRef.current)
      turnsRef.current = next
      setTurns(next)
      return
    }
    const entry = detachedRef.current.get(sid)
    if (!entry) return
    entry.turns = fn(entry.turns)
    bumpDetached()
  }, [])

  /** 写运行状态：前台同步到 React state，后台只记在条目里。 */
  const setRun = useCallback((sid: string, patch: Partial<RunState>) => {
    const cur = runRef.current.get(sid) || IDLE_RUN
    const next = { ...cur, ...patch }
    runRef.current.set(sid, next)
    if (sid === activeSidRef.current) {
      if (patch.busy !== undefined) setBusy(patch.busy)
      if (patch.status !== undefined) setStatus(patch.status)
      if (patch.phase !== undefined) setPhase(patch.phase)
      return
    }
    const entry = detachedRef.current.get(sid)
    if (entry) {
      entry.run = next
      bumpDetached()
    }
  }, [])

  /** 后台条目的非屏幕字段（摘要、协作面板、任务清单、待审批）。 */
  const patchDetached = useCallback((sid: string, patch: Partial<Detached>) => {
    const entry = detachedRef.current.get(sid)
    if (!entry) return
    detachedRef.current.set(sid, { ...entry, ...patch })
    bumpDetached()
  }, [])

  // 消息落位：把流式片段写进最后一个 assistant turn

  const updateLastAssistant = useCallback(
    (sid: string, fn: (turn: Turn) => Turn) => {
      writeTurns(sid, (prev) => {
        const next = [...prev]
        for (let i = next.length - 1; i >= 0; i -= 1) {
          if (next[i].role === 'assistant') {
            next[i] = fn(next[i])
            return next
          }
        }
        next.push(fn({ id: uid(), role: 'assistant', parts: [] }))
        return next
      })
    },
    [writeTurns],
  )

  const appendText = useCallback(
    (sid: string, kind: 'text' | 'thinking' | 'note' | 'diff', text: string) => {
      updateLastAssistant(sid, (turn) => {
        const parts = [...turn.parts]
        const last = parts[parts.length - 1]
        if (last && last.kind === kind) {
          parts[parts.length - 1] = { ...last, text: last.text + text } as Part
        } else {
          parts.push({ kind, text } as Part)
        }
        return { ...turn, parts }
      })
    },
    [updateLastAssistant],
  )

  const upsertTool = useCallback(
    (sid: string, id: string, patch: Partial<Extract<Part, { kind: 'tool' }>> & { name?: string }) => {
      updateLastAssistant(sid, (turn) => {
        const parts = [...turn.parts]
        const idx = parts.findIndex((p) => p.kind === 'tool' && p.id === id)
        if (idx >= 0) {
          parts[idx] = { ...(parts[idx] as Extract<Part, { kind: 'tool' }>), ...patch } as Part
        } else {
          parts.push({ kind: 'tool', id, name: patch.name || 'tool', status: 'running', ...patch } as Part)
        }
        return { ...turn, parts }
      })
    },
    [updateLastAssistant],
  )

  // 一条 API 错误会同时以 error 事件与最终文本两种形态到达，这里只留一份
  const appendNote = useCallback(
    (sid: string, text: string, error = false, action?: 'reconnect', tag?: 'conn') => {
      updateLastAssistant(sid, (turn) => {
        const parts = [...turn.parts]
        const tail = parts[parts.length - 1]
        if (tail && tail.kind === 'note' && tail.text.trim() === text.trim()) {
          // 同一条提示重复到达：文本没变就不重画。但按钮可能变过（重连失败后要把
          // 按钮重新挂回去让用户再试），所以 action 不同时仍替换这一条。
          if (tail.action === action && tail.tag === tag) return turn
          parts[parts.length - 1] = { kind: 'note', text, error, action, tag }
          return { ...turn, parts }
        }
        if (tail && tail.kind === 'text' && tail.text.trim() === text.trim()) parts.pop()
        parts.push({ kind: 'note', text, error, action, tag })
        return { ...turn, parts }
      })
    },
    [updateLastAssistant],
  )

  /**
   * 连接状态提示只有一条：新状态先摘掉旧的，再落一条。
   * 反复断连不该在对话流里堆一列红字，用户要看到的是「现在连上没有」。
   */
  const setConnNote = useCallback(
    (sid: string, text: string, error: boolean, action?: 'reconnect') => {
      writeTurns(sid, (prev) =>
        prev
          .map((turn) => {
            if (!turn.parts.some((p) => p.kind === 'note' && p.tag === 'conn')) return turn
            return {
              ...turn,
              parts: turn.parts.filter((p) => !(p.kind === 'note' && p.tag === 'conn')),
            }
          })
          .filter((turn) => turn.parts.length > 0),
      )
      appendNote(sid, text, error, action, 'conn')
    },
    [appendNote, writeTurns],
  )

  /**
   * 重连成功：把那条红色的「连接已断开」原地改写成绿色回执。
   * 不另起一条，是因为提示表达的是「当前连接状态」，两条并存会让用户看不出
   * 到底连上没有——重连成功却仍留着红色的断开提示，等于没反馈。
   */
  const markReconnected = useCallback(
    (sid: string) => {
      const text = t('msg.reconnected')
      writeTurns(sid, (prev) => {
        const next = prev.map((turn) => ({ ...turn, parts: [...turn.parts] }))
        for (let i = next.length - 1; i >= 0; i -= 1) {
          const parts = next[i].parts
          for (let j = parts.length - 1; j >= 0; j -= 1) {
            const part = parts[j]
            if (part.kind !== 'note' || part.tag !== 'conn') continue
            parts[j] = { kind: 'note', text, ok: true, tag: 'conn' }
            return next
          }
        }
        // 没有可改写的连接提示（例如中途清空过会话）：在末尾补一条
        return [
          ...next,
          { id: uid(), role: 'assistant', parts: [{ kind: 'note', text, ok: true, tag: 'conn' }] },
        ]
      })
    },
    [t, writeTurns],
  )

  // 滚动跟随
  // 目标：有正文时把正文首行顶到窗口最上方，输出再长视线起点也停在开头。
  // 思考 / 工具这些段落没有锚点，跟随逻辑对它们贴底，边吐边往下滚；
  // 一段还没占满一屏时，目标位置会被 clamp 到最大滚动量，自然退化为贴底，
  // 因此从短回答过渡到长回答是连续的，不会跳变。

  const ANSWER_HEAD_INSET = 14 // 首行与窗口顶边留一点呼吸，贴边太挤
  const FOLLOW_RESTORE_EPS = 8 // 用户滚回跟随目标位置这个距离内就恢复跟随

  /** 跟随模式下 StreamView 的滚动目标：有正文锚点时对齐首行，否则贴底。 */
  const followTarget = useCallback((el: HTMLDivElement) => {
    const max = el.scrollHeight - el.clientHeight
    const head = el.querySelector<HTMLElement>('[data-anchor="1"]')
    if (!head) return max
    const headTop = el.scrollTop + head.getBoundingClientRect().top - el.getBoundingClientRect().top
    return Math.max(0, Math.min(headTop - ANSWER_HEAD_INSET, max))
  }, [])

  const pinToAnswerHead = useCallback((el: HTMLDivElement) => {
    el.scrollTop = followTarget(el)
  }, [followTarget])

  // 「回到底部」按钮的显隐：未跟随（用户已上滑）且离跟随目标 80px 以上。
  // setState 同值时 React 会跳过重渲染，滚动事件里高频调用没有成本。
  const [showJump, setShowJump] = useState(false)
  const syncJump = useCallback((el: HTMLDivElement) => {
    setShowJump(followTarget(el) - el.scrollTop > 80)
  }, [followTarget])

  /** 点「回到底部」：流式中目标随时在动，平滑滚动永远追不上，直接落位并
   *  重挂跟随（与 rAF 循环同一节奏）；空闲时内容静止，平滑滑过去，
   *  到位那一刻 scroll 处理器的 EPS 分支会自然恢复跟随。 */
  const jumpToBottom = useCallback(() => {
    const el = streamRef.current
    if (!el) return
    if (busy) {
      pinnedRef.current = true
      pinToAnswerHead(el)
      lastSetRef.current = el.scrollTop
    } else {
      el.scrollTo({ top: followTarget(el), behavior: 'smooth' })
    }
    setShowJump(false)
  }, [busy, followTarget, pinToAnswerHead])

  useEffect(() => {
    const el = streamRef.current
    if (!el) return
    // 用户滚动就交还控制权（滚轮、翻页键、拖滚动条都走 scroll 事件）。
    // 但滚回跟随目标位置（贴底时就是最底部，正文锚点时是首行）要重新接管，
    // 否则上滑看历史 thinking 后就再也回不到跟随状态，直到下次发送。
    const onScroll = () => {
      if (Math.abs(el.scrollTop - followTarget(el)) <= FOLLOW_RESTORE_EPS) {
        pinnedRef.current = true
        lastSetRef.current = el.scrollTop
        syncJump(el)
        return
      }
      if (Math.abs(el.scrollTop - lastSetRef.current) > 6) pinnedRef.current = false
      syncJump(el)
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      el.removeEventListener('scroll', onScroll)
    }
  }, [boot, followTarget, FOLLOW_RESTORE_EPS, syncJump])

  // 流式期间逐帧跟随：文本几十毫秒一批到达，靠 React 渲染时机去定位会漏帧，
  // 每帧同步一次位置最稳（一帧几次布局读取，可忽略）。
  useEffect(() => {
    const el = streamRef.current
    if (!el || !busy) return
    let raf = 0
    const tick = () => {
      if (pinnedRef.current) {
        pinToAnswerHead(el)
        lastSetRef.current = el.scrollTop
      } else {
        // 失跟状态下内容仍在生长，目标被推远——用户没滚动也要让按钮亮出来
        syncJump(el)
      }
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(raf)
  }, [busy, boot, pinToAnswerHead, syncJump])

  // 非流式的内容变化（发送瞬间、审批面板收起、历史回填）也定位一次
  useLayoutEffect(() => {
    const el = streamRef.current
    if (!el || !pinnedRef.current) return
    pinToAnswerHead(el)
    lastSetRef.current = el.scrollTop
  }, [turns, approvals.length, pinToAnswerHead])

  // 会话列表

  const refreshSessions = useCallback(async () => {
    const api = apiRef.current
    if (!api) return
    try {
      const { sessions: list } = await api.listSessions()
      setSessions(list)
    } catch {
      /* 列表刷新失败不影响对话本身 */
    }
  }, [])

  // WebSocket 生命周期

  const connect = useCallback(
    (sid?: string) => {
      const api = apiRef.current
      if (!api) return
      // 调用方负责先把前台连接移交出去（见 detachForeground）；这里出现残留
      // 说明有漏移交，直接断开 —— 两条连接同时收一个会话会互抢事件与审批
      wsRef.current?.close()

      const ws = new WebSocket(api.wsUrl(sid))
      wsRef.current = ws
      // 会话 id 要等 session_ready 才确定（新建会话时入参为空），消息落位一律按它走
      let connSid = sid || ''
      // 前台 = 本连接仍是 wsRef 指向的那条。切走后为 false：内容照常累积到
      // 后台条目里，只是不上屏。
      const fg = () => wsRef.current === ws

      ws.onmessage = (event) => {
        const msg = JSON.parse(event.data as string) as Record<string, any>
        switch (msg.type) {
          case 'session_ready': {
            connSid = msg.session_id
            activeSidRef.current = msg.session_id
            setSessionId(msg.session_id)
            setTitle(msg.title || '')
            setModels(msg.models || [])
            setModel(msg.active_model || '')
            setEffort(msg.effort || '')
            // 握手真的成功才算重连成功，之后若再断按「新断线」处理，继续给按钮
            {
              const wasRetrying = retryingRef.current
              retryingRef.current = false
              // 手工点过重连并成功：把断开提示改写成绿色回执
              if (wasRetrying) markReconnected(msg.session_id)
            }
            refreshSessions()
            break
          }
          case 'session_title':
            setTitle(msg.title)
            refreshSessions()
            break
          case 'bg_wake':
            // 服务端空闲唤醒（后台命令完成后自动起轮）：开一个新气泡，否则流式
            // 内容会并进上一条回答里。本条只建空壳，正文随流式事件到达。
            writeTurns(connSid, (prev) => [...prev, { id: uid(), role: 'assistant', parts: [] }])
            setRun(connSid, { busy: true, status: { key: 'status.thinking' } })
            break
          case 'text_chunk':
            // 提示行反映真实阶段：开始吐字即算输出中，不再一直显示思考中
            setRun(connSid, { busy: true, status: { key: 'status.outputting' } })
            appendText(connSid, 'text', msg.content)
            break
          case 'thinking':
            appendText(connSid, 'thinking', msg.content)
            break
          case 'tool_start':
            setRun(connSid, {
              busy: true,
              status: { key: 'status.tool', vars: { name: String(msg.tool_name) } },
            })
            upsertTool(connSid, msg.tool_id, {
              name: msg.tool_name,
              status: 'running',
              args: String(msg.args ?? ''),
            })
            break
          case 'tool_result':
            upsertTool(connSid, msg.tool_id, { status: 'ok', result: String(msg.result ?? '') })
            break
          case 'tool_error':
            upsertTool(connSid, msg.tool_id, { status: 'error', result: String(msg.error ?? '') })
            break
          case 'approval_request':
            // 后台弹审批没人能点，只挂标记（侧栏红点），切回来再处理
            if (fg()) setApprovals((prev) => [...prev, msg as ApprovalRequest])
            else {
              const entry = detachedRef.current.get(connSid)
              if (entry) {
                patchDetached(connSid, { approvals: [...entry.approvals, msg as ApprovalRequest] })
              }
            }
            break
          case 'approval_resolved': {
            // 请求已有结果（别的标签页点了 / 超时 / 被清理）：关掉本页残留弹窗
            const id = String(msg.id ?? '')
            if (!id) break
            if (fg()) setApprovals((prev) => prev.filter((a) => a.id !== id))
            else {
              const entry = detachedRef.current.get(connSid)
              if (entry) {
                patchDetached(connSid, {
                  approvals: entry.approvals.filter((a) => a.id !== id),
                })
              }
            }
            break
          }
          case 'user_question':
            // 后台弹提问没人能答，只挂标记（侧栏红点），切回来再处理
            if (fg()) setQuestions((prev) => [...prev, msg as UserQuestion])
            else {
              const entry = detachedRef.current.get(connSid)
              if (entry) {
                patchDetached(connSid, { questions: [...entry.questions, msg as UserQuestion] })
              }
            }
            break
          case 'user_question_resolved': {
            const id = String(msg.id ?? '')
            if (!id) break
            if (fg()) setQuestions((prev) => prev.filter((q) => q.id !== id))
            else {
              const entry = detachedRef.current.get(connSid)
              if (entry) {
                patchDetached(connSid, {
                  questions: entry.questions.filter((q) => q.id !== id),
                })
              }
            }
            break
          }
          case 'todo_update':
            // 任务清单只更新侧栏底部那份概览，对话流里不重复渲染
            if (fg()) setTodos((msg.todos as TodoItem[]) || [])
            else patchDetached(connSid, { todos: (msg.todos as TodoItem[]) || [] })
            break
          case 'summary':
            if (fg()) setSummary(String(msg.content ?? ''))
            else patchDetached(connSid, { summary: String(msg.content ?? '') })
            break
          case 'usage': {
            // 上下文用量快照：建连推一次 + 每轮指纹变化增量推（见 gateway drain 循环）
            const used = Number(msg.used ?? 0)
            const window = Number(msg.window ?? 0)
            const snap = window > 0 && used > 0 ? { used, window } : null
            if (fg()) setUsage(snap)
            else patchDetached(connSid, { usage: snap })
            break
          }
          case 'team_update': {
            const wid = msg.worker_id as string | null
            const info = msg.info as TeamWorker | null
            const apply = (prev: Record<string, TeamWorker>) => {
              if (msg.clear) {
                // worker_id 为空表示清空全部（一轮 team 任务收尾），否则只清该成员
                if (!wid) return {}
                const next = { ...prev }
                delete next[wid]
                return next
              }
              return wid && info ? { ...prev, [wid]: info } : prev
            }
            if (fg()) setWorkers(apply)
            else
              patchDetached(connSid, {
                workers: apply(detachedRef.current.get(connSid)?.workers || {}),
              })
            break
          }
          case 'team_snapshot':
            // 建连时后端补发的全量快照：替换而非合并。
            // drain_events 已把断线期间的事件丢掉，本地残留的只能是更早的旧值，
            // 合并会让已收尾的 worker 留在面板上。
            if (fg()) setWorkers((msg.workers as Record<string, TeamWorker>) || {})
            else
              patchDetached(connSid, { workers: (msg.workers as Record<string, TeamWorker>) || {} })
            break
          case 'diff':
            appendText(connSid, 'diff', String(msg.content ?? ''))
            break
          case 'text':
            appendNote(connSid, String(msg.content ?? ''))
            break
          case 'message':
            // 运行期提示（压缩进度 / 工具结果清理 / 上下文溢出等），与 'text' 同样
            // 落成一条 note。此前没有这个 case，gateway 发来的 MESSAGE 全被静默丢弃。
            if (msg.content) appendNote(connSid, String(msg.content), Boolean(msg.error))
            break
          case 'status':
            if (msg.phase === 'idle') setRun(connSid, { status: { key: 'status.idle' } })
            break
          case 'phase':
            setRun(connSid, { phase: String(msg.phase ?? 'idle') })
            break
          case 'done':
            if (msg.content) {
              // 流式已经落屏时不再追加 done 里的最终文本，否则整段回答会重复一遍
              updateLastAssistant(connSid, (turn) => {
                const text = String(msg.content)
                const seen = turn.parts.some(
                  (p) => (p.kind === 'text' || p.kind === 'note') && p.text.trim() === text.trim(),
                )
                if (seen) return turn
                return { ...turn, parts: [...turn.parts, { kind: 'text', text }] }
              })
            }
            setRun(connSid, { busy: false, status: { key: 'status.idle' } })
            if (fg()) {
              setApprovals([])
              setQuestions([])
            } else {
              patchDetached(connSid, { approvals: [], questions: [] })
              // 后台跑到本轮结束：主动断开，后端在断连时落库，同时释放该会话的
              // 活跃名额。屏幕内容留在后台条目里，切回即还原。
              patchDetached(connSid, { ws: null })
              ws.close()
            }
            refreshSessions()
            break
          case 'error':
            appendNote(connSid, String(msg.content ?? ''), true)
            setRun(connSid, { busy: false, status: { key: 'status.idle' } })
            if (!fg()) {
              patchDetached(connSid, { ws: null })
              ws.close()
            }
            break
          case 'interrupted':
            setRun(connSid, { busy: false, status: { key: 'status.interrupted' } })
            if (!fg()) {
              patchDetached(connSid, { ws: null })
              ws.close()
            }
            break
          case 'model_switched':
            if (fg()) setModel(msg.name)
            break
          case 'effort_switched':
            if (fg()) setEffort(msg.effort || '')
            break
          case 'session_saved':
            refreshSessions()
            break
          default:
            break
        }
      }

      ws.onopen = async () => {
        // 连接建立前排队的那条消息先投递：后端在 accept 之后才进入接收循环，
        // 此刻写入的消息会留在缓冲里等它读到，不会丢
        const queued = pendingChatRef.current
        if (queued !== null) {
          pendingChatRef.current = null
          ws.send(JSON.stringify({ type: 'chat', content: queued.content, attachments: queued.attachments }))
        }
        if (!sid) return
        // 切回历史会话：把已落库的对话铺回屏幕
        try {
          const { messages } = await api.loadMessages(sid)
          // 期间用户又切了会话：这条连接已被替换，丢弃结果，否则会把 A 的
          // 历史写进 B 的画面。
          if (wsRef.current !== ws) return
          const restored: Turn[] = []
          // 工具结果在 messages 里是独立一条 role="tool"，按 tool_call_id 回填到
          // 对应调用的卡片上，否则历史里只能看到「调用过」，看不到调用出了什么
          const resultsById = new Map<string, { content: string; isError: boolean }>()
          for (const m of messages) {
            if (m.role === 'tool' && m.tool_call_id) {
              resultsById.set(m.tool_call_id, {
                content: m.content || '',
                isError: !!m.is_error,
              })
            }
          }
          for (const m of messages) {
            if (m.role !== 'user' && m.role !== 'assistant') continue
            const parts: Part[] = []
            // 思考段落排在正文之前：与实时流里 thinking 先于 text 的顺序一致
            const think =
              m.reasoning_content ||
              (m.thinking_blocks || [])
                .filter((b) => b.type === 'thinking')
                .map((b) => b.thinking || '')
                .join('\n')
            if (think.trim()) parts.push({ kind: 'thinking', text: think })
            const text = (m.content || '').trim()
            if (text) parts.push({ kind: 'text', text })
            for (const tc of m.tool_calls || []) {
              const id = tc.id || uid()
              const hit = resultsById.get(id)
              parts.push({
                kind: 'tool',
                id,
                name: tc.function?.name || 'tool',
                args: tc.function?.arguments || '',
                // 没有结果说明这一轮被中断，调用没跑完，按失败呈现而不是伪装成完成
                status: hit ? (hit.isError ? 'error' : 'ok') : 'error',
                result: hit?.content || '',
              })
            }
            if (!parts.length) continue
            restored.push({ id: uid(), role: m.role, parts })
          }
          // 期间用户已经在本会话里发出消息：保留屏幕上已有内容。历史回填是
          // 补历史，不能反过来覆盖刚发出的提问。
          writeTurns(connSid, (prev) => (prev.length > 0 ? prev : restored))
        } catch {
          // 回填失败只是没历史铺开，不影响继续对话，保持当前画面
        }
      }

      ws.onclose = (event) => {
        // 主动切换会话（或本条已转后台）时旧连接会先关，此时 wsRef 已指向别处，
        // 不该把断线提示打到前台画面上
        if (wsRef.current !== ws) return
        setRun(connSid, { busy: false, status: { key: 'status.disconnected' } })
        const expired = event.code === 4001
        const failedRetry = retryingRef.current
        retryingRef.current = false
        // token 失效重连也没用，只提示重启；重连本身没连上换成「重试仍失败」的
        // 文案并保留按钮（用户可能只是赶上了内核还在启动的空窗）；
        // 其余断连是普通断线提示 + 重连按钮
        if (expired) setConnNote(connSid, t('msg.tokenExpired'), true)
        else if (failedRetry) setConnNote(connSid, t('msg.reconnectFailed'), true, 'reconnect')
        else setConnNote(connSid, t('msg.wsClosed'), true, 'reconnect')
      }
    },
    [
      appendNote,
      appendText,
      markReconnected,
      patchDetached,
      refreshSessions,
      setConnNote,
      setRun,
      t,
      updateLastAssistant,
      upsertTool,
      writeTurns,
    ],
  )

  /**
   * 断开连接并回到「无会话」状态。
   * 删除会话、新建会话都走这里：不再立刻连出一个空壳会话，
   * 用户敲下第一条消息时才真正建会话（见 sendToModel）。
   */
  const disconnect = useCallback(() => {
    const ws = wsRef.current
    // 先摘引用再 close：onclose 里靠 wsRef 是否为同一实例判断要不要提示断线
    wsRef.current = null
    ws?.close()
    pendingChatRef.current = null
    const sid = activeSidRef.current
    activeSidRef.current = ''
    turnsRef.current = []
    if (sid) runRef.current.delete(sid)
    setSessionId('')
    setTitle('')
    setTurns([])
    setTodos([])
    setApprovals([])
    setQuestions([])
    setBusy(false)
    setSummary('')
    setUsage(null)
    setAttachments([])
    setWorkers({})
    setPhase('idle')
    setStatus({ key: 'status.idle' })
    pinnedRef.current = true
  }, [])

  /**
   * 断线后手动重连。
   * 先把提示上的按钮摘掉，避免连点重复建连；连接再断时 onclose 会重新挂一条。
   * 注意：断连那一刻后端已对本轮 run_task 执行 cancel，重连只恢复连接，不恢复那一轮回答。
   */
  const reconnect = useCallback(() => {
    const sid = activeSidRef.current
    // 所有挂在提示上的按钮一并摘掉：重连失败会换一条兜底提示，留旧的会让用户看不出点没点上
    writeTurns(sid, (prev) =>
      prev.map((turn) => {
        if (!turn.parts.some((p) => p.kind === 'note' && p.action)) return turn
        const parts = turn.parts.map((p) => {
          if (p.kind !== 'note' || !p.action) return p
          // 只摘按钮，其余字段（tag / ok）必须原样带走：tag 是重连成功时
          // 定位「要改写哪一条」的锚点，丢了就只能再堆一条新提示。
          const { action: _drop, ...rest } = p
          return rest
        })
        return { ...turn, parts }
      }),
    )
    retryingRef.current = true
    connect(sid || undefined)
  }, [connect, writeTurns])

  // 启动：取后端地址与配置，并建一条默认的空会话连接。
  // 空会话（一条消息都没发）不落库，所以重启后侧栏不会多出空壳，第一条消息才落成会话。

  useEffect(() => {
    let cancelled = false
    ;(async () => {
      try {
        if (!window.jify) throw new Error(t('boot.noPreload'))
        const info = await window.jify.bootstrap()
        if (cancelled) return
        const api = new Api(info.baseUrl, info.token)
        apiRef.current = api
        setBoot(info)
        document.body.classList.toggle('is-darwin', info.platform === 'darwin')
        await refreshSessions()
        // 模型选择栏原先靠 session_ready 填，但那时还没连；先取一次配置，
        // 建连后 session_ready 会再对齐一次
        try {
          const { config } = await api.getConfig()
          setModels((config.models || []).map((m) => m.name || '').filter(Boolean))
          setModel(config.model || '')
        } catch {
          // 配置读不到只影响选择栏，不阻塞进入界面
        }
        if (cancelled) return
        connect()
      } catch (err) {
        setFatal(err instanceof Error ? err.message : String(err))
      }
    })()
    return () => {
      cancelled = true
      wsRef.current?.close()
      detachedRef.current.forEach((d) => d.ws?.close())
      detachedRef.current.clear()
    }
    // 只在首次挂载时跑一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 用户动作

  /** 命令回执：落在对话流里的一条窄行，不参与模型上下文 */
  const showNotice = useCallback(
    (text: string, error = false) => {
      writeTurns(activeSidRef.current, (prev) => [
        ...prev,
        { id: uid(), role: 'system', parts: [{ kind: 'note', text, error }] },
      ])
    },
    [writeTurns],
  )

  /** 导出当前对话为 Markdown：主进程弹原生保存对话框并落盘。
   *  取消（返回 null）保持安静——用户自己关的，不需要回执。 */
  const exportMarkdown = useCallback(async () => {
    const list = turnsRef.current
    if (!list.length) return
    const pad = (n: number) => String(n).padStart(2, '0')
    const now = new Date()
    const when = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}`
    const base = (title || t('app.sessionUntitled')).replace(/[/\\:*?"<>|\n]/g, ' ').trim().slice(0, 40) || 'conversation'
    const content = buildMarkdown(list, { title, model, t })
    try {
      const saved = (await window.jify?.saveMarkdown?.(`${base}-${when}.md`, content)) ?? null
      if (saved) showNotice(t('export.done', { path: saved }))
    } catch (err) {
      showNotice(t('export.failed', { err: err instanceof Error ? err.message : String(err) }), true)
    }
  }, [model, showNotice, t, title])

  /** 附件入口两条路：拿得到原路径（拖拽）直接引用零拷贝；拿不到的
   *  （粘贴的网页图/截图，本地没有实际文件）落盘成文件才有路径可读。 */
  const addFiles = useCallback(
    async (files: File[]) => {
      const sid = activeSidRef.current
      const api = apiRef.current
      const pathOf = (file: File) => {
        try {
          return window.jify?.getPathForFile?.(file) || ''
        } catch {
          return ''
        }
      }
      for (const file of files) {
        const origin = pathOf(file)
        if (origin) {
          setAttachments((prev) => [...prev, { name: file.name, size: file.size, path: origin }])
          continue
        }
        if (!sid || !api) {
          showNotice(t('attach.noSession'), true)
          return
        }
        if (file.size > 50 * 1024 * 1024) {
          showNotice(t('attach.tooLarge', { name: file.name }), true)
          continue
        }
        try {
          const saved = await api.upload(sid, file.name, await file.arrayBuffer())
          setAttachments((prev) => [...prev, saved])
        } catch (err) {
          showNotice(
            t('attach.failed', { name: file.name, err: err instanceof Error ? err.message : String(err) }),
            true,
          )
        }
      }
    },
    [showNotice, t],
  )

  const removeAttachment = useCallback((path: string) => {
    setAttachments((prev) => prev.filter((f) => f.path !== path))
  }, [])

  /** 真正发一轮提问给模型 */
  const sendToModel = useCallback(
    (content: string) => {
      if (busy) return
      // 主动提问一定回到跟随状态：哪怕刚才正在翻历史，也要看到新回答
      pinnedRef.current = true
      const sid = activeSidRef.current
      const ws = wsRef.current
      const files = attachments
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(
          JSON.stringify({
            type: 'chat',
            content,
            attachments: files.length ? files.map((f) => ({ name: f.name, path: f.path, size: f.size })) : undefined,
          }),
        )
      } else {
        // 无会话（刚删/刚新建）或连接未就绪：先排队，连接一建立就投递。
        // 带 sid 是断线恢复，空则让后端新建会话。
        pendingChatRef.current = {
          content,
          attachments: files.length ? files.map((f) => ({ name: f.name, path: f.path, size: f.size })) : undefined,
        }
        connect(sid || undefined)
      }
      writeTurns(sid, (prev) => [
        ...prev,
        {
          id: uid(),
          role: 'user',
          parts: [
            { kind: 'text', text: content },
            // 附件在气泡里以 chips 回显，不把路径灌进正文
            ...files.map((f) => ({ kind: 'file' as const, name: f.name, size: f.size, path: f.path })),
          ],
        },
        { id: uid(), role: 'assistant', parts: [] },
      ])
      setRun(sid, { busy: true, status: { key: 'status.thinking' } })
      if (files.length) setAttachments([])
    },
    [attachments, busy, connect, setRun, writeTurns],
  )

  const respondApproval = (approved: boolean, breakLoop = false, allowAll = false) => {
    if (!approvals.length) return
    const ws = wsRef.current
    // 全放行时把已弹出的这一批一并结清：后端这些请求已在等 respond，
    // 只回当前一条会让其余请求超时被判中断。
    const batch = allowAll ? approvals : approvals.slice(0, 1)
    batch.forEach((req, i) => {
      ws?.send(
        JSON.stringify({
          type: 'approval_response',
          id: req.id,
          approved,
          break: breakLoop,
          auto: allowAll && i === 0,
        }),
      )
    })
    setApprovals((prev) => (allowAll ? [] : prev.slice(1)))
  }

  const respondQuestion = (index: number | null) => {
    if (!questions.length) return
    const req = questions[0]
    const ws = wsRef.current
    ws?.send(JSON.stringify({ type: 'question_response', id: req.id, index }))
    setQuestions((prev) => prev.slice(1))
  }

  /**
   * 把前台连接移交后台（本轮还在跑）或直接断开（空闲）。
   *
   * 交互中切走必须保住连接：断连会让后端 finally 里的 run_task.cancel() 掐掉
   * 正在回答的这一轮，工具审批也会一并作废。空闲时切走直接断，后端在断连时保存。
   */
  const detachForeground = useCallback(() => {
    const ws = wsRef.current
    const sid = activeSidRef.current
    wsRef.current = null
    if (!ws) return
    const run = runRef.current.get(sid) || IDLE_RUN
    if (!sid || !run.busy) {
      ws.close()
      return
    }
    detachedRef.current.set(sid, {
      ws,
      turns: turnsRef.current,
      run,
      approvals,
      questions,
      title,
      models,
      model,
      effort,
      summary,
      usage,
      workers,
      todos,
    })
    // 只清已收尾的条目：正在跑的连接不能丢，否则切回时会另建一条，
    // 两条连接同时收同一会话会互抢事件与审批。删的是最早转入的那一条。
    if (detachedRef.current.size > 5) {
      for (const [key, entry] of detachedRef.current) {
        if (key !== sid && entry.ws === null) {
          detachedRef.current.delete(key)
          break
        }
      }
    }
    bumpDetached()
  }, [approvals, questions, title, models, model, effort, summary, usage, workers, todos])

  /** 装载某个会话的界面：有后台条目就原样还原（含把连接提回前台），否则重新建连。 */
  const attachView = useCallback(
    (id: string) => {
      const cached = id ? detachedRef.current.get(id) : undefined
      if (id) {
        detachedRef.current.delete(id)
        bumpDetached()
      }
      // 先清空上一位前台的画面
      turnsRef.current = []
      setTurns([])
      setTodos([])
      setApprovals([])
      setQuestions([])
      setSummary('')
      setUsage(null)
      setAttachments([])
      setWorkers({})
      setTitle('')
      setModels([])
      setModel('')
      setEffort('')
      setBusy(false)
      setStatus({ key: 'status.idle' })
      setPhase('idle')
      pinnedRef.current = true
      activeSidRef.current = id
      setSessionId(id)

      if (cached) {
        turnsRef.current = cached.turns
        setTurns(cached.turns)
        setTitle(cached.title)
        setModels(cached.models)
        setModel(cached.model)
        setEffort(cached.effort)
        setSummary(cached.summary)
        setUsage(cached.usage)
        setWorkers(cached.workers)
        setTodos(cached.todos)
        setApprovals(cached.approvals)
        setQuestions(cached.questions)
        runRef.current.set(id, cached.run)
        setBusy(cached.run.busy)
        setStatus(cached.run.status)
        setPhase(cached.run.phase)
        if (cached.ws) {
          // 这一轮还在跑：把连接提回前台，后续流式直接上屏，不新建连接
          wsRef.current = cached.ws
          return
        }
      }
      connect(id)
    },
    [connect],
  )

  const newChat = useCallback(() => {
    // 当前就是一个空对话（还没发过消息）：不新建，否则侧栏会堆一串「新会话」。
    // 用 turns 是否为空判断 —— 空会话没有任何轮次，发过消息的至少有一条。
    // 注意排除正在跑的情况：那种会话有轮次，本来也不会命中这里。
    if (activeSidRef.current && turnsRef.current.length === 0 && !busy) return
    // 交互中也能新建：当前连接按同样规则移交后台，等它自己收尾。
    // 然后立刻建一条新的空会话连接，用户拿到的是一个可以直接交互的空对话。
    detachForeground()
    disconnect()
    connect()
  }, [busy, connect, detachForeground, disconnect])

  const openSession = (id: string) => {
    if (id === activeSidRef.current) return
    detachForeground()
    attachView(id)
  }

  const deleteSession = async (id: string) => {
    // 删当前会话而它正在跑：后端会 shutdown 掉上下文，agent 线程会跑在
    // 已关闭的上下文上，先拒绝
    if (id === activeSidRef.current && busy) {
      showNotice(t('msg.busyDelete'), true)
      return
    }
    // 后台条目里也要摘掉，否则会留着一条指向已删会话的连接
    const entry = detachedRef.current.get(id)
    if (entry) {
      detachedRef.current.delete(id)
      entry.ws?.close()
      bumpDetached()
    }
    await apiRef.current?.deleteSession(id)
    // 删掉的正是当前会话：回到空状态等用户开新话题，
    // 不顺手建一个新会话（那样侧栏会立刻冒出一个空壳）
    if (id === activeSidRef.current) disconnect()
    refreshSessions()
  }

  const switchModel = (name: string) => {
    wsRef.current?.send(JSON.stringify({ type: 'switch_model', name }))
  }

  const switchEffort = (value: string) => {
    wsRef.current?.send(JSON.stringify({ type: 'switch_effort', effort: value }))
  }

  const interrupt = () => wsRef.current?.send(JSON.stringify({ type: 'interrupt' }))

  /** 斜杠命令分发。命令一律不经模型，避免 "/clear" 被当成提问发出去 */
  const runCommand = useCallback(
    async (raw: string) => {
      const [head, ...rest] = raw.trim().split(/\s+/)
      const name = head.slice(1)
      const arg = rest.join(' ')
      const spec = SLASH_COMMANDS.find((c) => c.name === name)
      const ws = wsRef.current

      if (!spec) {
        showNotice(t('msg.unknownCommand', { name }), true)
        return
      }

      switch (spec.run) {
        case 'help':
          showNotice(SLASH_COMMANDS.map((c) => `/${c.name} — ${t(`cmd.${c.name}.label`)}`).join('\n'))
          break

        case 'clear':
          if (busy) return showNotice(t('msg.busyClear'), true)
          if (!ws || ws.readyState !== WebSocket.OPEN) return showNotice(t('msg.disconnected'), true)
          ws.send(JSON.stringify({ type: 'clear' }))
          writeTurns(activeSidRef.current, () => [])
          setTodos([])
          // 不落「已清屏」回执：清空后屏幕回到居中空态，画面本身就是反馈；
          // 回执会作为一条 turn 残留，把输入框钉在底部回不了中央
          break

        case 'new':
          if (busy) return showNotice(t('msg.busyNew'), true)
          newChat()
          break

        case 'sessions':
          showNotice(
            sessions.length === 0
              ? t('msg.noSessions')
              : sessions.map((s) => `${s.id}  ${s.title}`).join('\n'),
          )
          break

        case 'resume':
          if (!arg) return showNotice(t('msg.resumeUsage'), true)
          if (!sessions.some((s) => s.id === arg)) return showNotice(t('msg.sessionNotFound', { id: arg }), true)
          openSession(arg)
          break

        case 'skill': {
          const api = apiRef.current
          if (!api) return
          try {
            const { skills } = await api.listSkills()
            showNotice(
              skills.length === 0
                ? t('msg.noSkills')
                : skills
                    .map((s) => `${s.name} — ${s.description || t('msg.skillNoDesc')}`)
                    .join('\n'),
            )
          } catch (err) {
            showNotice(t('msg.skillFailed', { err: err instanceof Error ? err.message : String(err) }), true)
          }
          break
        }

        case 'reload': {
          const api = apiRef.current
          if (!api) return
          if (busy) return showNotice(t('msg.busyReload'), true)
          try {
            const res = await api.reloadConfig()
            // 模型列表可能变了，同步顶部选择栏，否则切换栏仍显示旧模型
            setModels(res.models || [])
            showNotice(
              t('msg.configReloaded', { model: res.model, provider: res.provider, count: String(res.updated) }),
            )
          } catch (err) {
            showNotice(t('msg.reloadFailed', { err: err instanceof Error ? err.message : String(err) }), true)
          }
          break
        }

        case 'prompt': {
          const prompt = PROMPT_COMMANDS[name]
          if (!prompt) return showNotice(t('msg.noPrompt', { name }), true)
          sendToModel(prompt)
          break
        }

        default:
          break
      }
    },
    [busy, newChat, openSession, sessions, sendToModel, showNotice, t, writeTurns],
  )

  const send = (content: string) => {
    if (content.startsWith('/')) {
      runCommand(content)
      return
    }
    sendToModel(content)
  }

  // 审批在前台时，Enter 放行 / Shift+Enter 本轮全放行 / Esc 拒绝
  // （输入框有焦点时也生效，与终端快捷键对齐）
  useEffect(() => {
    if (!approvals.length) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Enter' && e.shiftKey) {
        e.preventDefault()
        respondApproval(true, false, true)
      } else if (e.key === 'Enter') {
        e.preventDefault()
        respondApproval(true)
      } else if (e.key === 'Escape') {
        e.preventDefault()
        respondApproval(false)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  })

  // 提问在前台时，Esc 表示跳过（不回答）
  useEffect(() => {
    if (!questions.length) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        respondQuestion(null)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  })

  if (fatal) {
    return (
      <div className="boot-error">
        <h1>{t('boot.errorTitle')}</h1>
        <pre>{fatal}</pre>
      </div>
    )
  }

  if (!boot) {
    return (
      <div className="boot">
        <span className="boot-mark">Jify</span>
        <span className="boot-note">{t('boot.starting')}</span>
      </div>
    )
  }

  // 提示行文案：压缩阶段优先展示，否则用当前状态
  const runLabel = phase === 'compressing' ? t('status.compressing') : t(status.key, status.vars)
  const running = busy || phase !== 'idle'

  // 侧栏标记：哪些会话在后台跑着、哪些在等审批（后台弹窗没人点，只挂红点）
  const detachedBusy = new Set<string>()
  const detachedApproval = new Set<string>()
  detachedRef.current.forEach((d, sid) => {
    if (d.run.busy) detachedBusy.add(sid)
    if (d.approvals.length || d.questions.length) detachedApproval.add(sid)
  })

  // 滚动锚点挂在最新一条回答上，它的首行就是窗口顶部要停的位置
  const lastAssistantId = turns.reduceRight(
    (found, t) => (found || t.role !== 'assistant' ? found : t.id),
    '',
  )

  return (
    <I18nContext.Provider value={{ lang, t }}>
      <div className="app">
        <Sidebar
        sessions={sessions}
        activeId={sessionId}
        todos={todos}
        busyIds={detachedBusy}
        approvalIds={detachedApproval}
        onNew={newChat}
        onOpen={openSession}
        onDelete={deleteSession}
      />
      <main
        className={`main${dragOver ? ' is-drag' : ''}`}
        data-empty={turns.length === 0}
        onDragOver={(e) => {
          // 只对文件拖拽亮高亮：拖选文本等其它类型不接管
          if (e.dataTransfer.types.includes('Files')) {
            e.preventDefault()
            setDragOver(true)
          }
        }}
        onDragLeave={(e) => {
          // 子元素间移动会反复触发 dragleave，只有真正离开主栏才收高亮
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragOver(false)
        }}
        onDrop={(e) => {
          e.preventDefault()
          setDragOver(false)
          const files = [...e.dataTransfer.files]
          if (files.length) addFiles(files)
        }}
      >
        <header className="topbar">
          <div className="topbar-title">
            <span className="topbar-session">{title || t('app.sessionUntitled')}</span>
            <span className="topbar-dot" data-busy={busy} />
            {/* 上下文用量计量条：token 口径，≥85%（压缩阈值）转朱砂提醒。
                精确数值放 title，悬停可查；unknown（无窗口标注）时整条隐藏 */}
            {usage && (
              <span
                className={`ctx-meter${usage.used / usage.window >= 0.85 ? ' is-high' : ''}`}
                title={`${usage.used.toLocaleString()} / ${usage.window.toLocaleString()} tok`}
              >
                <span className="ctx-bar" aria-hidden>
                  <i
                    className="ctx-fill"
                    style={{ width: `${Math.min(100, (usage.used / usage.window) * 100)}%` }}
                  />
                </span>
                <span className="ctx-pct">
                  {Math.max(1, Math.min(100, Math.round((usage.used / usage.window) * 100)))}%
                </span>
              </span>
            )}
          </div>
          <div className="topbar-right">
            {turns.length > 0 && (
              <button className="export-btn" onClick={exportMarkdown} title={t('export.name')} disabled={busy}>
                {t('export.label')}
              </button>
            )}
            <select
              className="theme-select"
              value={theme}
              title={t('theme.name')}
              onChange={(e) => changeTheme(e.target.value as Theme)}
            >
              {THEMES.map((id) => (
                <option key={id} value={id}>
                  {t(`theme.${id}`)}
                </option>
              ))}
            </select>
            <select
              className="lang-select"
              value={lang}
              title={t('lang.name')}
              onChange={(e) => changeLang(e.target.value as Lang)}
            >
              {LANGS.map((l) => (
                <option key={l.id} value={l.id}>
                  {l.label}
                </option>
              ))}
            </select>
            {models.length > 0 && (
              <select
                className="model-select"
                value={model}
                disabled={busy}
                onChange={(e) => switchModel(e.target.value)}
              >
                {models.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            )}
            {models.length > 0 && (
              <select
                className="effort-select"
                value={effort}
                title={t('effort.name')}
                disabled={busy}
                onChange={(e) => switchEffort(e.target.value)}
              >
                <option value="">{t('effort.default')}</option>
                {!cannotDisableThinking(model) && (
                  <option value="none">{t('effort.none')}</option>
                )}
                <option value="low">{t('effort.low')}</option>
                <option value="medium">{t('effort.medium')}</option>
                <option value="high">{t('effort.high')}</option>
              </select>
            )}
          </div>
        </header>

        {/* 配重：空态撑开把「问候+输入框」顶到屏幕中央，发送后收拢让输入框落底。
            见 styles.css 的 .lift —— flex-grow 可插值，「中央→底部」是连续过渡 */}
        <div className="lift" aria-hidden />

        <div className="stream" ref={streamRef}>
          {/* key 跟会话走：切会话时整列重挂，历史轮次带分片交错入场（见 TurnView），
              而不是旧内容瞬间消失换新内容 */}
          {turns.length > 0 && (
            <div className="stream-inner" key={sessionId}>
              {turns.map((turn, i) => (
                <TurnView
                  key={turn.id}
                  turn={turn}
                  streaming={busy && i === turns.length - 1}
                  anchorLast={turn.id === lastAssistantId}
                  onReconnect={reconnect}
                />
              ))}
            </div>
          )}
        </div>

        {/* 回到底部：失跟且离目标 80px+ 时浮在内容列右缘。审批/提问卡在场时
            避让（位置重叠），连接态由 syncJump 维护 */}
        {showJump && approvals.length === 0 && questions.length === 0 && (
          <div className="jump-anchor">
            <button className="jump-btn" onClick={jumpToBottom} title={t('jump.bottom')} aria-label={t('jump.bottom')}>
              <span className="jump-caret" aria-hidden />
            </button>
          </div>
        )}

        {/* 空态问候：和输入框相邻，随配重一起居中 */}
        {turns.length === 0 && (
          <div className="empty">
            <p className="empty-line">{t('empty.line')}</p>
            <p className="empty-hint">{t('empty.hint')}</p>
          </div>
        )}

        {approvals.length > 0 && (
          <ApprovalSeal
            key={approvals[0].id}
            request={approvals[0]}
            queued={approvals.length - 1}
            onApprove={() => respondApproval(true)}
            onApproveAll={() => respondApproval(true, false, true)}
            onReject={() => respondApproval(false)}
            onBreak={() => respondApproval(false, true)}
          />
        )}

        {questions.length > 0 && (
          <QuestionCard
            request={questions[0]}
            queued={questions.length - 1}
            onPick={(i) => respondQuestion(i)}
            onDismiss={() => respondQuestion(null)}
          />
        )}

        <Composer
          busy={busy}
          running={running}
          status={runLabel}
          attachments={attachments}
          onAddFiles={addFiles}
          onRemoveAttachment={removeAttachment}
          onSend={send}
          onInterrupt={interrupt}
        />
        <div className="lift" aria-hidden />
        </main>
        <Inspector summary={summary} workers={workers} />
      </div>
    </I18nContext.Provider>
  )
}
