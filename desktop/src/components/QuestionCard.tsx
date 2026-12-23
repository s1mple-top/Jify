import type { UserQuestion } from '../lib/api'
import { useI18n } from '../lib/i18nContext'

interface Props {
  request: UserQuestion
  queued: number
  onPick: (index: number) => void
  onDismiss: () => void
}

/** ask_user 的提问卡片：选项一行一个，占满整行，点击即回传下标。 */
export default function QuestionCard({ request, queued, onPick, onDismiss }: Props) {
  const { t } = useI18n()
  const options = request.options || []
  return (
    <div className="seal q-card">
      <div className="seal-head">
        <span className="seal-stamp">{t('question.stamp')}</span>
        {queued > 0 && (
          <span className="seal-note q-queued">{t('question.queued', { n: queued })}</span>
        )}
      </div>
      <div className="q-text">{request.question}</div>
      <div className="q-opts">
        {options.map((opt, i) => (
          <button key={i} className="q-opt" type="button" onClick={() => onPick(i)}>
            {opt}
          </button>
        ))}
      </div>
      <div className="seal-actions">
        <button className="btn btn-reject" onClick={onDismiss}>
          {t('question.skip')}
          <span className="key">Esc</span>
        </button>
      </div>
    </div>
  )
}
