/**
 * 界面主题。挂在 <html data-theme> 上，'paper' 是基线，不写属性。
 *
 * 与 i18n 同样的分工：这里只管"是哪个主题"和"怎么落到 DOM"，
 * 显示用的名字走 t('theme.<id>')，样式值全在 styles.css 的 token 里。
 */
export type Theme = 'paper' | 'gray' | 'night'

export const THEMES: Theme[] = ['paper', 'gray', 'night']

const STORAGE_KEY = 'jify.theme'

/**
 * 每档的窗口底色。Electron 主进程创建窗口时就要用（首帧还没有渲染进程，
 * 拿不到 localStorage），所以主进程里有一份同样的常量，改这里要一起改
 * electron/main.js 的 THEME_BG。
 */
export const THEME_BG: Record<Theme, string> = {
  paper: '#faf7f2',
  gray: '#f7f7f8',
  night: '#1a1815',
}

export function detectTheme(): Theme {
  const saved = localStorage.getItem(STORAGE_KEY) as Theme | null
  if (saved && THEMES.includes(saved)) return saved
  return 'paper'
}

/**
 * 落到 DOM 并同步给主进程：窗口底色与原生控件（下拉菜单、滚动条）
 * 由主进程决定，不同步的话暗色主题下原生的白底下拉会格外刺眼。
 */
export function applyTheme(theme: Theme): void {
  const root = document.documentElement
  if (theme === 'paper') root.removeAttribute('data-theme')
  else root.dataset.theme = theme
  window.jify?.setTheme?.(theme)
}

export function saveTheme(theme: Theme): void {
  localStorage.setItem(STORAGE_KEY, theme)
  applyTheme(theme)
}
