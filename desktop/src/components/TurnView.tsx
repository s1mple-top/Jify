import { memo, useMemo, useRef, useState, type CSSProperties } from 'react'
import type { Part, Turn } from '../lib/api'
import { renderMarkdown } from '../lib/markdown'
import { useI18n } from '../lib/i18nContext'
import DiffPart from './DiffPart'
import { fmtSize } from './Composer'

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

function ToolPart({ part }: { part: Extract<Part, { kind: 'tool' }> }) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const result = part.result || ''
  const args = part.args || ''
  const clipped = result.length > 1200 && !open ? `${result.slice(0, 1200)}\n…` : result
  const argsClipped = args.length > 400 && !open ? `${args.slice(0, 400)}…` : args
  const expandable = result.length > 1200 || args.length > 400

  return (
    <div className={`tool is-${part.status}`}>
      <div className="tool-head">
        <span className="tool-node" aria-hidden />
        <span className="tool-name">{part.name}</span>
        <span className="tool-status">{t(`tool.${part.status}`)}</span>
        {expandable && (
          <button className="tool-more" onClick={() => setOpen((v) => !v)}>
            {open
              ? t('tool.collapse')
              : t('tool.expand', { n: Math.max(result.length, args.length) })}
          </button>
        )}
      </div>
      {argsClipped && <pre className="tool-args">{argsClipped}</pre>}
      {result && <pre className="tool-result">{clipped}</pre>}
    </div>
  )
}

function ThinkingPart({
  part,
  live,
}: {
  part: Extract<Part, { kind: 'thinking' }>
  live: boolean
}) {
  const { t } = useI18n()
  const chars = part.text.length
  // null = 未手动干预，跟着直播状态走（直播展开、收尾自动收拢）；
  // 一旦点过头部，以用户的选择为准，之后直播状态不再替用户翻面。
  const [override, setOverride] = useState<boolean | null>(null)
  const open = override ?? live
  return (
    <div className={`thinking${open ? ' is-open' : ''}${live ? ' is-live' : ''}`}>
      <button
        type="button"
        className="thinking-head"
        aria-expanded={open}
        onClick={() => setOverride(!open)}
      >
        <span className="thinking-caret" aria-hidden />
        <span className="thinking-label">{t('thinking.summary')}</span>
        <span className="thinking-meta">{t('thinking.chars', { n: chars })}</span>
      </button>
      <div className="thinking-fold">
        <div className="thinking-body">{part.text}</div>
      </div>
    </div>
  )
}

function NotePart({
  part,
  onReconnect,
}: {
  part: Extract<Part, { kind: 'note' }>
  onReconnect?: () => void
}) {
  const { t } = useI18n()
  return (
    <p className={`note${part.error ? ' is-error' : ''}${part.ok ? ' is-ok' : ''}`}>
      {part.text}
      {part.action === 'reconnect' && (
        <button className="note-action" onClick={onReconnect}>
          {t('msg.reconnect')}
        </button>
      )}
    </p>
  )
}

function TurnView({
  turn,
  streaming,
  anchorLast = false,
  onReconnect,
}: {
  turn: Turn
  streaming: boolean
  /** 是否最后一条回答：为真时把滚动锚点打在本轮最末端那一段上 */
  anchorLast?: boolean
  /** 断线提示上「重新连接」按钮的回调 */
  onReconnect?: () => void
}) {
  // 交错入场只给「挂载时就已存在」的分片（历史回填 / 切会话一次性铺开）；
  // 流式期间新到的分片必须立即出现，不能排在它们后面。
  // ref 必须在 role 早退分支之前声明（hooks 不得条件调用）。
  const settled = useRef(turn.parts.length)
  if (settled.current > turn.parts.length) settled.current = turn.parts.length

  if (turn.role === 'user') {
    const text = turn.parts.map((p) => ('text' in p ? p.text : '')).join('')
    const files = turn.parts.filter((p): p is Extract<Part, { kind: 'file' }> => p.kind === 'file')
    return (
      <div className="turn turn-user">
        <div className="ask">
          {text}
          {files.length > 0 && (
            <div className="ask-files">
              {files.map((f, i) => (
                <span key={f.path || i} className="ask-file" title={f.path}>
                  <span className="ask-file-glyph" aria-hidden />
                  {f.name}
                  <span className="ask-file-size">{fmtSize(f.size)}</span>
                </span>
              ))}
            </div>
          )}
        </div>
      </div>
    )
  }

  // 命令回执：与模型发言区分开，不进上下文，只做界面反馈
  if (turn.role === 'system') {
    return (
      <div className="turn turn-system">
        {turn.parts.map((part, i) =>
          part.kind === 'note' ? (
            <NotePart key={i} part={part} onReconnect={onReconnect} />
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
        const stagger = i < settled.current ? Math.min(i, 8) * 28 : 0
        return (
          <div
            key={i}
            className="part"
            style={stagger ? ({ animationDelay: `${stagger}ms` } as CSSProperties) : undefined}
          >
            {(() => {
              switch (part.kind) {
                case 'text':
                  return <Prose text={part.text} anchor={anchor} />
                case 'thinking':
                  return <ThinkingPart part={part} live={streaming && i === tail} />
                case 'tool':
                  return <ToolPart part={part} />
                case 'diff':
                  return <DiffPart text={part.text} />
                case 'note':
                  return <NotePart part={part} onReconnect={onReconnect} />
                default:
                  return null
              }
            })()}
          </div>
        )
      })}
      {streaming && <span className="caret" aria-hidden />}
    </div>
  )
}

// 流式时每个 chunk 都会 setTurns，但只有最后一条 turn 的对象引用会变；
// 历史 turn 的 turn / streaming / anchorLast 三个 prop 全部稳定，memo 让它们
// 整轮跳过 render 与 DOM reconcile，长对话下每次吐字的成本从 O(轮数) 降到 O(1)。
export default memo(TurnView)
