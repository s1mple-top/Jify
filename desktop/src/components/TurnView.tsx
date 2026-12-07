import { useMemo, useState } from 'react'
import type { Part, Turn } from '../lib/api'
import { renderMarkdown } from '../lib/markdown'
import { useI18n } from '../lib/i18nContext'
import DiffPart from './DiffPart'

function copyFromButton(btn: HTMLElement, copied: string, normal: string) {
  const block = btn.closest('.code-block')
  const code = block?.querySelector('code')
  if (!code) return
  navigator.clipboard.writeText(code.textContent || '').then(() => {
    btn.textContent = copied
    setTimeout(() => {
      btn.textContent = normal
    }, 1200)
  })
}

function Prose({ text, anchor }: { text: string; anchor?: boolean }) {
  const { t } = useI18n()
  const html = useMemo(() => renderMarkdown(text, t('code.copy')), [text, t])
  return (
    <div
      className="prose"
      data-anchor={anchor ? '1' : undefined}
      dangerouslySetInnerHTML={{ __html: html }}
      onClick={(e) => {
        const target = (e.target as HTMLElement).closest('.code-copy')
        if (target) copyFromButton(target as HTMLElement, t('code.copied'), t('code.copy'))
      }}
    />
  )
}

function ToolPart({
  part,
  anchor,
}: {
  part: Extract<Part, { kind: 'tool' }>
  anchor?: boolean
}) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const result = part.result || ''
  const clipped = result.length > 1200 && !open ? `${result.slice(0, 1200)}\n…` : result

  return (
    <div className={`tool is-${part.status}`} data-anchor={anchor ? '1' : undefined}>
      <div className="tool-head">
        <span className="tool-node" aria-hidden />
        <span className="tool-name">{part.name}</span>
        <span className="tool-status">{t(`tool.${part.status}`)}</span>
        {result.length > 1200 && (
          <button className="tool-more" onClick={() => setOpen((v) => !v)}>
            {open ? t('tool.collapse') : t('tool.expand', { n: result.length })}
          </button>
        )}
      </div>
      {result && <pre className="tool-result">{clipped}</pre>}
    </div>
  )
}

function ThinkingPart({
  part,
  live,
  anchor,
}: {
  part: Extract<Part, { kind: 'thinking' }>
  live: boolean
  anchor?: boolean
}) {
  const { t } = useI18n()
  const chars = part.text.length
  return (
    <details className="thinking" open={live} data-anchor={anchor ? '1' : undefined}>
      <summary>
        {t('thinking.summary')}
        <span className="thinking-meta">{t('thinking.chars', { n: chars })}</span>
      </summary>
      <div className="thinking-body">{part.text}</div>
    </details>
  )
}

export default function TurnView({
  turn,
  streaming,
  anchorLast = false,
}: {
  turn: Turn
  streaming: boolean
  /** 是否最后一条回答：为真时把滚动锚点打在本轮最末端那一段上 */
  anchorLast?: boolean
}) {
  if (turn.role === 'user') {
    const text = turn.parts.map((p) => ('text' in p ? p.text : '')).join('')
    return (
      <div className="turn turn-user">
        <div className="ask">{text}</div>
      </div>
    )
  }

  // 命令回执：与模型发言区分开，不进上下文，只做界面反馈
  if (turn.role === 'system') {
    return (
      <div className="turn turn-system">
        {turn.parts.map((part, i) =>
          part.kind === 'note' ? (
            <p key={i} className={`note${part.error ? ' is-error' : ''}`}>
              {part.text}
            </p>
          ) : null,
        )}
      </div>
    )
  }

  // 锚点只打在正文上：正文再长，视线起点也停在它的首行。
  // 思考不设锚点：思考时视野贴着末尾往下滚，最新吐出的字始终可见；
  // 不给锚点，跟随逻辑就退化为贴底。
  const tail = turn.parts.length - 1

  return (
    <div className={`turn turn-assistant${streaming ? ' is-live' : ''}`}>
      {turn.parts.map((part, i) => {
        // 只有正文（text）把锚点打在首行；思考 / 工具 / diff / note 不设锚点，
        // 跟随逻辑会对它们贴底，让最新内容持续往下滚。
        const anchor = anchorLast && i === tail && part.kind === 'text'
        switch (part.kind) {
          case 'text':
            return <Prose key={i} text={part.text} anchor={anchor} />
          case 'thinking':
            return (
              <ThinkingPart
                key={i}
                part={part}
                live={streaming && i === tail}
                anchor={anchor}
              />
            )
          case 'tool':
            return <ToolPart key={part.id || i} part={part} anchor={anchor} />
          case 'diff':
            return <DiffPart key={i} text={part.text} anchor={anchor} />
          case 'note':
            return (
              <p
                key={i}
                className={`note${part.error ? ' is-error' : ''}`}
                data-anchor={anchor ? '1' : undefined}
              >
                {part.text}
              </p>
            )
          default:
            return null
        }
      })}
      {streaming && <span className="caret" aria-hidden />}
    </div>
  )
}
