import { useEffect, useMemo, useRef, useState } from 'react'
import { matchCommands, type SlashCommand } from '../lib/commands'
import { useI18n } from '../lib/i18nContext'

interface Props {
  busy: boolean
  /** 是否正在跑（含后端上报的压缩阶段），决定提示行显隐 */
  running: boolean
  status: string
  onSend: (text: string) => void
  onInterrupt: () => void
}

export default function Composer({ busy, running, status, onSend, onInterrupt }: Props) {
  const { t } = useI18n()
  const [text, setText] = useState('')
  const [active, setActive] = useState(0)
  // Esc 关掉列表后，在文本再次变化前不再弹出（否则一按 Esc 又立刻弹回来）
  const [dismissed, setDismissed] = useState(false)
  const areaRef = useRef<HTMLTextAreaElement | null>(null)

  const matches = useMemo(() => (dismissed ? [] : matchCommands(text)), [text, dismissed])
  const open = matches.length > 0

  // 输入框随内容长高，最多 8 行（超出后内部滚动）。
  // 高度过渡（styles.css）只在「增长」分支成立：固定高度下 scrollHeight 直接
  // 就是内容高，写目标值即可从旧高度连续过渡过去。「收缩」必须先归 auto 再测
  // ——这一步的强制回流会把过渡基线刷成内容高，随后的写入成等值替换，
  // 过渡不可能成立，所以收缩是直落（删行/发送清空时的落位，直落不刺眼）。
  useEffect(() => {
    const el = areaRef.current
    if (!el) return
    if (el.scrollHeight > el.offsetHeight) {
      el.style.height = `${Math.min(el.scrollHeight, 200)}px`
    } else {
      el.style.height = 'auto'
      el.style.height = `${Math.min(el.scrollHeight, 200)}px`
    }
  }, [text])

  useEffect(() => {
    if (active >= matches.length) setActive(0)
  }, [matches.length, active])

  const submit = () => {
    const value = text.trim()
    if (!value || busy) return
    onSend(value)
    setText('')
    setDismissed(false)
  }

  const accept = (cmd: SlashCommand) => {
    const next = cmd.arg === 'none' ? `/${cmd.name}` : `/${cmd.name} `
    setText(next)
    // 无参命令补全完就收起列表，让 Enter 直接执行；带参的留着列表会挡住参数输入
    setDismissed(cmd.arg === 'none')
    areaRef.current?.focus()
  }

  return (
    <div className="composer-wrap">
      {/* 输出中的提示：旋转圆环 + 当前阶段，放在输入框上方，视线不离开输入区。
          文案 key 跟内容走：阶段切换时重挂一次，配 rise-in 做交叉淡化 */}
      <div className="run-state" data-busy={running}>
        <span className="run-spinner" aria-hidden />
        <span key={running ? status : 'idle'} className="run-text">
          {running ? status : ''}
        </span>
      </div>

      {open && (
        <ul className="slash-menu" role="listbox">
          {matches.map((cmd, i) => (
            <li
              key={cmd.name}
              role="option"
              aria-selected={i === active}
              className={`slash-item${i === active ? ' is-active' : ''}`}
              onMouseEnter={() => setActive(i)}
              // mousedown 先于 blur，用它可以避免点选时输入框失焦把列表收掉
              onMouseDown={(e) => {
                e.preventDefault()
                accept(cmd)
              }}
            >
              <span className="slash-name">/{cmd.name}</span>
              <span className="slash-label">{t(`cmd.${cmd.name}.label`)}</span>
            </li>
          ))}
        </ul>
      )}

      <div className="composer">
        <textarea
          ref={areaRef}
          className="composer-input"
          value={text}
          rows={1}
          placeholder={t('composer.placeholder')}
          onChange={(e) => {
            setText(e.target.value)
            setDismissed(false)
            setActive(0)
          }}
          onKeyDown={(e) => {
            if (open) {
              if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault()
                const step = e.key === 'ArrowDown' ? 1 : -1
                setActive((i) => (i + step + matches.length) % matches.length)
                return
              }
              // 已完整敲出命令名时 Enter 直接执行，不带参数也算合法调用
              // （如 /resume 空参给用法）；Tab 只做补全并等待参数
              const submitNow = matches.length === 1 && text === `/${matches[0].name}`
              if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing)) {
                e.preventDefault()
                if (submitNow) {
                  submit()
                } else {
                  accept(matches[active])
                }
                return
              }
              if (e.key === 'Escape') {
                e.preventDefault()
                setDismissed(true)
                return
              }
            }
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              submit()
            }
          }}
        />
        <div className="composer-bar">
          <div className="composer-actions">
            {/* key 互异：忙碌切换时按钮重挂，配 CSS 入场动画交叉淡换 */}
            {busy ? (
              <button key="stop" className="btn btn-stop" onClick={onInterrupt}>
                {t('composer.stop')}
              </button>
            ) : (
              <button
                key="send"
                className="btn btn-send"
                onClick={submit}
                disabled={!text.trim()}
              >
                {t('composer.send')}
              </button>
            )}
          </div>
        </div>
      </div>
      <p className="composer-hint">{t('composer.hint')}</p>
    </div>
  )
}
