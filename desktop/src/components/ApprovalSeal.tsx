import type { ApprovalRequest } from '../lib/api'
import { useI18n } from '../lib/i18nContext'
import DiffPart, { looksLikeUnifiedDiff } from './DiffPart'

interface Props {
  request: ApprovalRequest
  queued: number
  onApprove: () => void
  onApproveAll: () => void
  onReject: () => void
  onBreak: () => void
}

function previewOf(request: ApprovalRequest): string {
  if (request.preview) return request.preview
  if (request.args == null) return ''
  try {
    return typeof request.args === 'string' ? request.args : JSON.stringify(request.args, null, 2)
  } catch {
    return String(request.args)
  }
}

/** 审批目标：文件类工具取 path，命令类取 command，都没有则不显示。
 *  只用于在标题行点出「这次要动哪个对象」，不改动预览内容。 */
function targetOf(request: ApprovalRequest): string {
  const args = request.args
  if (args == null || typeof args !== 'object') return ''
  const record = args as Record<string, unknown>
  for (const key of ['path', 'command', 'workdir']) {
    const value = record[key]
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return ''
}

/** 拆出目录与文件名：目录可以被省略号吃掉，文件名必须完整可见。 */
function splitTarget(target: string): { dir: string; name: string } {
  const cut = target.lastIndexOf('/')
  if (cut < 0) return { dir: '', name: target }
  return { dir: target.slice(0, cut), name: target.slice(cut + 1) }
}

export default function ApprovalSeal({ request, queued, onApprove, onApproveAll, onReject, onBreak }: Props) {
  const { t } = useI18n()
  const preview = previewOf(request)
  const target = targetOf(request)
  const parts = target ? splitTarget(target) : null
  // patch_file 的 preview 是 unified diff，按行上色显示改动；
  // 其他工具的 preview（write_file 正文、vuln_verify 字段列表）不是 diff，
  // 一律保持纯文本，避免误染成红绿。
  const isDiff = preview ? looksLikeUnifiedDiff(preview) : false

  return (
    <div className="seal">
      <div className="seal-head">
        <span className="seal-stamp">{t('seal.stamp')}</span>
        <span className="seal-tool">{request.tool_name}</span>
        {parts && (
          <span className="seal-target" title={target}>
            {parts.dir && <span className="seal-dir">{parts.dir}/</span>}
            <span className="seal-name">{parts.name}</span>
          </span>
        )}
        <span className="seal-note">
          {t('seal.request')}
          {queued > 0 ? ` · ${t('seal.queued', { n: queued })}` : ''}
        </span>
      </div>
      {preview &&
        (isDiff ? (
          <div className="seal-preview is-diff">
            <DiffPart text={preview} variant="embedded" />
          </div>
        ) : (
          <pre className="seal-preview">{preview}</pre>
        ))}
      <div className="seal-actions">
        <button className="btn btn-approve" onClick={onApprove}>
          {t('seal.approve')}
          <span className="key">Enter</span>
        </button>
        <button className="btn btn-allow" onClick={onApproveAll} title={t('seal.allowAllHint')}>
          {t('seal.allowAll')}
          <span className="key">Shift+Enter</span>
        </button>
        <button className="btn btn-reject" onClick={onReject}>
          {t('seal.reject')}
          <span className="key">Esc</span>
        </button>
        <button className="btn btn-break" onClick={onBreak}>
          {t('seal.break')}
        </button>
      </div>
    </div>
  )
}
