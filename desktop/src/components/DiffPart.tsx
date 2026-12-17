/**
 * unified diff 的逐行渲染，供对话流里的 diff 卡片与审批弹窗共用。
 *
 * 输入格式为 `-12 原行内容` / `+13 新行内容`（行号紧跟符号），
 * 因此前缀判断顺序不能颠倒：`--- a/x` 同样以 `-` 开头，必须先识别文件头再判增删。
 *
 * 文件头两行（--- a/x 与 +++ b/x）渲染成一行纯路径标题：信息重复，
 * 两行都画在卡片里既占高度又不美观；`+++ b/` 行与上一 `--- a/` 行
 * 指向同一文件时直接吞掉。审批面板（embedded）头部本来就展示了目标
 * 文件名，重复的路径行也省去。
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

type DiffRow = { text: string; kind: DiffKind }

/** 预处理成渲染行：文件头压成一行纯路径，跳过重复的 +++ b/ 行。 */
function toRows(lines: string[], showFileName: boolean): DiffRow[] {
  const rows: DiffRow[] = []
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    if (line.startsWith('--- ') && i + 1 < lines.length && lines[i + 1].startsWith('+++ ')) {
      if (showFileName) {
        // 去掉 a/ 前缀只留路径（含绝对路径时的 a//var → /var）
        rows.push({ text: line.slice(4).replace(/^a\//, ''), kind: 'file' })
      }
      i++ // +++ b/ 行与 --- a/ 同一文件，吞掉
      continue
    }
    if (line.startsWith('--- ') || line.startsWith('+++ ')) {
      // 缺成对的单个文件头行：原样按 file 渲染，不丢信息
      if (showFileName) rows.push({ text: line, kind: 'file' })
      continue
    }
    rows.push({ text: line, kind: classifyDiffLine(line) })
  }
  return rows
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
  variant = 'card',
}: {
  text: string
  /** card：对话流里的独立卡片；embedded：塞进审批面板，去掉外框与底色 */
  variant?: 'card' | 'embedded'
}) {
  const lines = text.replace(/\n+$/, '').split('\n')
  // 审批面板头部已展示文件名，diff 内不再重复路径行
  const rows = toRows(lines, variant !== 'embedded')
  return (
    <div className={`diff${variant === 'embedded' ? ' is-embedded' : ''}`}>
      {rows.map((row, i) => (
        <div key={i} className={`diff-line is-${row.kind}`}>
          {/* 空行也要占一个行高，否则 hunk 里会被压扁 */}
          {row.text || ' '}
        </div>
      ))}
    </div>
  )
}
