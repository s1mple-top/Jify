/**
 * unified diff 的逐行渲染，供对话流里的 diff 卡片与审批弹窗共用。
 *
 * 输入格式为 `-12 原行内容` / `+13 新行内容`（行号紧跟符号），
 * 因此前缀判断顺序不能颠倒：`--- a/x` 同样以 `-` 开头，必须先识别文件头再判增删。
 */
type DiffKind = 'file' | 'hunk' | 'add' | 'del' | 'meta' | 'ctx'

function classifyDiffLine(line: string): DiffKind {
  if (line.startsWith('--- ') || line.startsWith('+++ ')) return 'file'
  if (line.startsWith('@@')) return 'hunk'
  if (line.startsWith('+')) return 'add'
  if (line.startsWith('-')) return 'del'
  if (line.startsWith('\\')) return 'meta'
  return 'ctx'
}

/**
 * 判断一段文本是否 unified diff。
 *
 * 只看是否有 + 或 - 开头的行不够，普通文本（尤其代码片段）也会命中。
 * 这里要求同时出现 hunk 头 `@@` 且至少一行增删才当作 diff，
 * 否则审批弹窗会把 write_file 正文或 vuln_verify 字段列表误染成红绿。
 */
export function looksLikeUnifiedDiff(text: string): boolean {
  const lines = text.split('\n')
  const hasHunk = lines.some((l) => l.startsWith('@@'))
  const hasChange = lines.some((l) => /^[+-]/.test(l) && !/^(---|\+\+\+)\s/.test(l))
  return hasHunk && hasChange
}

export default function DiffPart({
  text,
  anchor,
  variant = 'card',
}: {
  text: string
  anchor?: boolean
  /** card：对话流里的独立卡片；embedded：塞进审批面板，去掉外框与底色 */
  variant?: 'card' | 'embedded'
}) {
  const lines = text.replace(/\n+$/, '').split('\n')
  return (
    <div className={`diff${variant === 'embedded' ? ' is-embedded' : ''}`} data-anchor={anchor ? '1' : undefined}>
      {lines.map((line, i) => (
        <div key={i} className={`diff-line is-${classifyDiffLine(line)}`}>
          {/* 空行也要占一个行高，否则 hunk 里会被压扁 */}
          {line || ' '}
        </div>
      ))}
    </div>
  )
}
