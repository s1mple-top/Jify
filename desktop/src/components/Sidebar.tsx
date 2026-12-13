import type { SessionMeta, TodoItem } from '../lib/api'
import { useI18n } from '../lib/i18nContext'

const GLYPH: Record<string, string> = {
  pending: '○',
  in_progress: '◐',
  completed: '●',
  cancelled: '×',
}

function stamp(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const now = new Date()
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  if (sameDay) {
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  }
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

interface Props {
  sessions: SessionMeta[]
  activeId: string
  todos: TodoItem[]
  /** 在后台跑着的会话：切走过但这一轮还没收尾 */
  busyIds: Set<string>
  /** 后台在等审批的会话：红点，切回去才能处理 */
  approvalIds: Set<string>
  onNew: () => void
  onOpen: (id: string) => void
  onDelete: (id: string) => void
}

export default function Sidebar({
  sessions,
  activeId,
  todos,
  busyIds,
  approvalIds,
  onNew,
  onOpen,
  onDelete,
}: Props) {
  const { t } = useI18n()

  return (
    <aside className="sidebar">
      <div className="brand">
        <span className="brand-name">Jify</span>
        <span className="brand-note">{t('app.brandNote')}</span>
      </div>

      <button className="new-chat" onClick={onNew}>
        {t('app.newChat')}
      </button>

      <nav className="session-list">
        {sessions.length === 0 && <p className="session-empty">{t('app.noSessions')}</p>}
        {sessions.map((s) => {
          // 后台在跑的气泡点表示「还在干活」，待审批用红点单独标出来
          const waiting = approvalIds.has(s.id)
          const working = busyIds.has(s.id)
          return (
            <div
              key={s.id}
              className={`session${s.id === activeId ? ' is-active' : ''}`}
              onClick={() => onOpen(s.id)}
              role="button"
              tabIndex={0}
              onKeyDown={(e) => e.key === 'Enter' && onOpen(s.id)}
            >
              <div className="session-body">
                <span className="session-title">{s.title || t('app.sessionUntitled')}</span>
                <span className="session-time">{stamp(s.created_at)}</span>
              </div>
              {waiting ? (
                <span className="session-flag is-waiting" />
              ) : working ? (
                <span className="session-flag is-working" />
              ) : null}
              <button
                className="session-del"
                title={t('app.deleteSession')}
                onClick={(e) => {
                  e.stopPropagation()
                  onDelete(s.id)
                }}
              >
                ×
              </button>
            </div>
          )
        })}
      </nav>

      {todos.length > 0 && (
        <div className="todo-block">
          <div className="todo-head">{t('app.todosHeading')}</div>
          <ul className="todo-list">
            {todos.map((t, i) => (
              <li key={`${t.content}-${i}`} className={`todo-item is-${t.status}`}>
                <span className="todo-glyph">{GLYPH[t.status] || '○'}</span>
                <span className="todo-text">{t.content}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </aside>
  )
}
