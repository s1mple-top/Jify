import { useEffect, useRef, useState } from 'react'
import type { TeamWorker } from '../lib/api'
import { useI18n } from '../lib/i18nContext'

interface Props {
  summary: string
  workers: Record<string, TeamWorker>
}

// 与 CLI 状态栏同一套符号，跨端看起来是同一个东西
const GLYPH: Record<string, string> = {
  pending: '○',
  running: '◐',
  completed: '●',
  failed: '×',
  limit_hit: '⚡',
  interrupted: '⊘',
  stopped: '■',
}

// 上一次出手的终态，标在 ×N 后面，用于区分「复用」与「重建」
const RUN_MARK: Record<string, string> = {
  completed: '●',
  failed: '×',
  limit_hit: '⚡',
  interrupted: '⊘',
  stopped: '■',
}

/** 耗时按秒格式：超过一分钟落到 m:ss。 */
function elapsedText(sec: number): string {
  const s = Math.max(0, Math.floor(sec))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  return `${m}:${String(s % 60).padStart(2, '0')}`
}

/** 右栏：上半协作状态，下半旁路摘要。 */
export default function Inspector({ summary, workers }: Props) {
  const { t } = useI18n()
  const bodyRef = useRef<HTMLDivElement | null>(null)
  // 摘要整体被替换时贴到底：内容总是往末尾追加，看不到新段落就没意义。
  // 但用户手动往上翻时不再强行拽回去，回到接近底部才恢复跟随。
  const pinnedRef = useRef(true)
  // 只用来驱动耗时数字走动，状态本身仍来自 ws 推送
  const [, setTick] = useState(0)

  const list = Object.entries(workers).sort(([a], [b]) => a.localeCompare(b))
  const hasRunning = list.some(([, w]) => (w.status || 'running') === 'running')

  useEffect(() => {
    if (!hasRunning) return
    const id = window.setInterval(() => setTick((n) => n + 1), 1000)
    return () => window.clearInterval(id)
  }, [hasRunning])

  useEffect(() => {
    const el = bodyRef.current
    if (!el || !pinnedRef.current) return
    el.scrollTop = el.scrollHeight
  }, [summary])

  const onScroll = () => {
    const el = bodyRef.current
    if (!el) return
    pinnedRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24
  }

  const now = Date.now() / 1000

  return (
    <aside className="inspector">
      <section className="team-block">
        <div className="pane-head">
          <span className="pane-title">{t('app.teamHeading')}</span>
          {list.length > 0 && <span className="pane-count">{list.length}</span>}
        </div>
        <div className="team-body">
          {list.length === 0 ? (
            <p className="pane-empty">{t('app.teamEmpty')}</p>
          ) : (
            list.map(([wid, w]) => {
              const status = w.status || 'running'
              const runs = w.runs || 0
              const prev = RUN_MARK[w.last_status || '']
              const secs = w._start ? now - w._start : w.elapsed || 0
              const task = (w.task || '').replace(/\s+/g, ' ').trim()
              // 思考跑马灯只留尾部：推理的最新一步比开头有用，也给 CSS 省一次裁切判断
              const thinkRaw = (w.think || '').replace(/\s+/g, ' ').trim()
              const think = thinkRaw.length > 80 ? `…${thinkRaw.slice(-80)}` : thinkRaw
              return (
                <div key={wid} className={`worker is-${status}`}>
                  <div className="worker-head">
                    <span className="worker-glyph">{GLYPH[status] || '○'}</span>
                    <span className="worker-id">{wid}</span>
                    {runs > 1 && (
                      <span className="worker-runs">
                        ×{runs}
                        {prev}
                      </span>
                    )}
                    {(w.inbox || 0) > 0 && <span className="worker-inbox">+{w.inbox}</span>}
                  </div>
                  {task && <p className="worker-task">{task}</p>}
                  <div className="worker-meta">
                    {elapsedText(secs)} · {w.tool_uses || 0} {t('app.teamTools')}
                    {w.last_tool && <span className="worker-tool"> · {w.last_tool}</span>}
                  </div>
                  {think && <p className="worker-think">{think}</p>}
                </div>
              )
            })
          )}
        </div>
      </section>
      <section className="summary-block">
        <div className="pane-head">
          <span className="pane-title">{t('app.summaryHeading')}</span>
        </div>
        <div className="summary-body" ref={bodyRef} onScroll={onScroll}>
          {summary ? (
            <p className="summary-text">{summary}</p>
          ) : (
            <p className="pane-empty">{t('app.summaryEmpty')}</p>
          )}
        </div>
      </section>
    </aside>
  )
}
