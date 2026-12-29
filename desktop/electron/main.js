'use strict'

// Jify 桌面端主进程：拉起本地 gateway 子进程，窗口再连接它。
// 端口随机且只监听回环地址，token 每次启动随机生成并通过环境变量交给后端登记。
// 前端从 preload 取得 {baseUrl, token} 后直接连 WS / REST，无需登录页。

const { app, BrowserWindow, ipcMain, nativeTheme, shell, dialog } = require('electron')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { startGateway, stopGateway } = require('./gateway')

const DEV_SERVER_URL = process.env.VITE_DEV_SERVER_URL || ''
// 生产页面只允许停在打包产物目录内：放行任意 file:// 等于允许页面跳到磁盘上
// 任何一份本地 HTML，没有任何必要留这个口子。
const DIST_DIR = path.join(__dirname, '..', 'dist')
const DIST_URL = pathToFileURL(DIST_DIR + path.sep).href

// 从终端启动时（如 `npm start | head`），输出管道被截断会让写 stdout 抛 EPIPE，
// 主进程随之退出，before-quit 不会执行，gateway 变成孤儿继续占用端口。
// 界面本身不依赖 stdout，因此写失败直接忽略。
for (const stream of [process.stdout, process.stderr]) {
  stream.on('error', () => {})
}

let gateway = null
let bootstrap = null // Promise<{baseUrl, token, platform}>
let mainWindow = null

// 与 src/lib/theme.ts 的 THEME_BG 一一对应（主进程拿不到 localStorage，
// 首帧底色只能在这里定）。改主题色要两边一起改。
const THEME_BG = { paper: '#faf7f2', gray: '#f7f7f8', night: '#1a1815' }

const themeFile = () => path.join(app.getPath('userData'), 'theme.json')

/** 上次选的主题；文件缺失或内容不认识都退回 paper。 */
function readTheme() {
  try {
    const name = JSON.parse(fs.readFileSync(themeFile(), 'utf8')).theme
    return Object.prototype.hasOwnProperty.call(THEME_BG, name) ? name : 'paper'
  } catch {
    return 'paper'
  }
}

/** 原生控件外观跟着主题走：暗色下若不设 dark，select 的下拉面板会是白的。 */
function applyNativeTheme(theme) {
  nativeTheme.themeSource = theme === 'night' ? 'dark' : 'light'
}

function createWindow() {
  const theme = readTheme()
  applyNativeTheme(theme)
  const win = new BrowserWindow({
    width: 1180,
    height: 800,
    minWidth: 900,
    minHeight: 560,
    show: false,
    backgroundColor: THEME_BG[theme],
    titleBarStyle: 'hiddenInset',
    trafficLightPosition: { x: 14, y: 16 },
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })

  win.once('ready-to-show', () => win.show())

  // 只允许留在自身页面内；外链一律交给系统浏览器
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/i.test(url)) shell.openExternal(url)
    return { action: 'deny' }
  })
  win.webContents.on('will-navigate', (event, url) => {
    const allowed = DEV_SERVER_URL ? url.startsWith(DEV_SERVER_URL) : url.startsWith(DIST_URL)
    if (!allowed) event.preventDefault()
  })

  if (DEV_SERVER_URL) {
    win.loadURL(DEV_SERVER_URL)
  } else {
    win.loadFile(path.join(DIST_DIR, 'index.html'))
  }

  mainWindow = win
  win.on('closed', () => {
    if (mainWindow === win) mainWindow = null
  })
}

// 主题切换：只做三件事 —— 记到磁盘供下次启动的首帧用、改窗口底色、
// 同步原生控件外观。theme 来自渲染进程，按不可信输入校验。
ipcMain.handle('jify:theme', (_event, theme) => {
  const name = Object.prototype.hasOwnProperty.call(THEME_BG, theme) ? theme : 'paper'
  applyNativeTheme(name)
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.setBackgroundColor(THEME_BG[name])
  try {
    fs.writeFileSync(themeFile(), JSON.stringify({ theme: name }))
  } catch {
    // 写不进去只影响下次启动的首帧底色，本次切换照常生效
  }
  return { ok: true, theme: name }
})

// 导出对话：原生保存对话框由主进程弹（渲染层拿不到原生对话框），
// 文件名来自渲染层按会话标题生成，按不可信输入做最小净化。
// 返回实际保存路径；用户取消返回 null。
ipcMain.handle('jify:save-markdown', async (_event, filename, content) => {
  const safe = String(filename || '')
    .replace(/[/\\:*?"<>|]/g, '')
    .trim()
    .slice(0, 80) || 'conversation.md'
  const { canceled, filePath } = await dialog.showSaveDialog(mainWindow, {
    defaultPath: safe.endsWith('.md') ? safe : `${safe}.md`,
    filters: [{ name: 'Markdown', extensions: ['md'] }],
  })
  if (canceled || !filePath) return null
  fs.writeFileSync(filePath, String(content || ''), 'utf-8')
  return filePath
})

ipcMain.handle('jify:bootstrap', async () => {
  if (!bootstrap) {
    bootstrap = startGateway({
      // 握手完成前就需持有子进程句柄：端口探测需要 1-2 秒，期间关窗口会留下孤儿
      onSpawn: (child) => {
        gateway = { child }
      },
      onExit: (code, signal, output) => {
        if (mainWindow && !mainWindow.isDestroyed() && (code ?? 0) !== 0) {
          dialog.showErrorBox(
            'Jify 后端已退出',
            `gateway 退出码 ${code ?? signal}\n\n${output.slice(-1200)}`,
          )
        }
      },
    }).then((handle) => {
      gateway = handle
      return { baseUrl: handle.baseUrl, token: handle.token, platform: process.platform }
    })

    bootstrap.catch((err) => {
      bootstrap = null
      dialog.showErrorBox('Jify 启动失败', String(err && err.message ? err.message : err))
      app.quit()
    })
  }
  return bootstrap
})

app.whenReady().then(() => {
  // 开发模式（electron .）下 Dock 显示的是 Electron 默认图标，这里手动替换。
  // 打包后由 bundle 的 icns 接管，setIcon 只是无害的覆盖。
  if (process.platform === 'darwin' && app.dock) {
    app.dock.setIcon(path.join(__dirname, '..', 'assets', 'icon-512.png'))
  }
  createWindow()
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow()
  })
})

app.on('window-all-closed', () => app.quit())

// 退出时必须等子进程结束，它在退出时保存会话。直接 app.exit 会让 gateway
// 变成孤儿继续监听端口，所以先拦截 quit，结束子进程后再退出。
let quitting = false
app.on('before-quit', (event) => {
  if (quitting) return
  event.preventDefault()
  quitting = true
  const handle = gateway
  if (!handle) {
    app.exit(0)
    return
  }
  let released = false
  const finish = () => {
    if (released) return
    released = true
    app.exit(0)
  }
  handle.child.once('exit', finish)
  stopGateway(handle)
  setTimeout(() => {
    try {
      handle.child.kill('SIGKILL')
    } catch {
      /* 已退出 */
    }
    finish()
  }, 5000)
})

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => app.quit())
}

// 兜底：进程被信号直接终止（如输出管道被截断引发 SIGPIPE）时 before-quit
// 不会执行，gateway 会变成孤儿进程占用端口。exit 阶段只允许同步操作，
// child.kill 是同步系统调用，足以把信号发出。
process.on('exit', () => {
  if (gateway) {
    try {
      gateway.child.kill('SIGTERM')
    } catch {
      /* 子进程已不在 */
    }
  }
})
