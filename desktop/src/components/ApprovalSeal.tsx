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

export default function ApprovalSeal({ request, queued, onApprove, onApproveAll, onReject, onBreak }: Props) {
  const { t } = useI18n()
  const preview = previewOf(request)
  // patch_file 的 preview 是 unified diff，按行上色显示改动；
  // 其他工具的 preview（write_file 正文、vuln_verify 字段列表）不是 diff，
  // 一律保持纯文本，避免误染成红绿。
  const isDiff = preview ? looksLikeUnifiedDiff(preview) : false

  return (
    <div className="seal">
      <div className="seal-head">
        <span className="seal-stamp">{t('seal.stamp')}</span>
        <span className="seal-tool">{request.tool_name}</span>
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
