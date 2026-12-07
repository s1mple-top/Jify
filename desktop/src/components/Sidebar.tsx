import { useState } from 'react'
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
  onNew: () => void
  onOpen: (id: string) => void
  onDelete: (id: string) => void
}

export default function Sidebar({ sessions, activeId, todos, onNew, onOpen, onDelete }: Props) {
  const { t } = useI18n()
  const [hovered, setHovered] = useState('')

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
        {sessions.map((s) => (
          <div
            key={s.id}
            className={`session${s.id === activeId ? ' is-active' : ''}`}
            onMouseEnter={() => setHovered(s.id)}
            onMouseLeave={() => setHovered('')}
            onClick={() => onOpen(s.id)}
            role="button"
            tabIndex={0}
            onKeyDown={(e) => e.key === 'Enter' && onOpen(s.id)}
          >
            <div className="session-body">
              <span className="session-title">{s.title || t('app.sessionUntitled')}</span>
              <span className="session-time">{stamp(s.created_at)}</span>
            </div>
            {(hovered === s.id || s.id === activeId) && (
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
            )}
          </div>
        ))}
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
