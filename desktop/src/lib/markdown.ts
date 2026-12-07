import DOMPurify from 'dompurify'
import { marked } from 'marked'

const ESCAPES: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
}

const escapeHtml = (s: string) => s.replace(/[&<>"']/g, (c) => ESCAPES[c])

const renderer = new marked.Renderer()

// 复制按钮的文字由调用方注入：marked 的 renderer 是全局单例，
// 直接在这里读语言上下文拿不到，所以每次渲染前改一次。
let copyLabel = '复制'

// 代码块自带语言标签与复制按钮；按钮的行为在容器上事件委托实现（见 TurnView）
renderer.code = (code: string, lang?: string) => {
  const label = (lang || 'text').trim() || 'text'
  return (
    '<div class="code-block">' +
    `<div class="code-head"><span class="code-lang">${escapeHtml(label)}</span>` +
    `<button class="code-copy" type="button">${escapeHtml(copyLabel)}</button></div>` +
    `<pre><code>${escapeHtml(code)}</code></pre>` +
    '</div>'
  )
}

// 链接交给主进程用系统浏览器打开（主进程的 setWindowOpenHandler 已接管 target=_blank）
renderer.link = (href: string, title: string | null | undefined, text: string) => {
  const safeTitle = title ? ` title="${escapeHtml(title)}"` : ''
  return `<a href="${escapeHtml(href)}" target="_blank" rel="noreferrer"${safeTitle}>${text}</a>`
}

marked.setOptions({ gfm: true, breaks: true, renderer })

DOMPurify.addHook('afterSanitizeAttributes', (node) => {
  if (node.tagName === 'A') {
    node.setAttribute('target', '_blank')
    node.setAttribute('rel', 'noreferrer')
  }
})

/** 把 Markdown 渲染为安全 HTML。模型输出按不可信输入处理，一律过 DOMPurify。 */
export function renderMarkdown(text: string, copy = '复制'): string {
  copyLabel = copy
  return DOMPurify.sanitize(marked.parse(text) as string)
}
