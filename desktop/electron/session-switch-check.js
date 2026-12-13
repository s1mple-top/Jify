'use strict'

// 会话切换验证（仅测试用）：真实拉起 gateway + 渲染层，用慢速假模型
// 在流式过程中切走会话，检查连接保活、后台收尾、切回还原三条路径。
// 由 scripts/switch-check.mjs 以 `electron electron/session-switch-check.js` 启动。
//
// 覆盖：
//   A 交互中切走 -> 连接不断、侧栏出 working 点 -> 跑完自动断开
//   B 切回已收尾的会话 -> 从后台条目还原出完整回答
//   C 交互中切走再立刻切回 -> 复用同一条连接，继续上屏
//   D 空闲时切走 -> 直接断开；再切回从 DB 恢复

const { app, BrowserWindow, ipcMain } = require('electron')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { startGateway } = require('./gateway')

const ROOT = path.resolve(__dirname, '..')

app.setPath('userData', path.join(os.tmpdir(), `jify-switch-${process.pid}`))

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const results = []
const logs = []

function check(name, ok, extra = '') {
  results.push({ name, ok })
  process.stdout.write(`[${ok ? 'PASS' : 'FAIL'}] ${name}${extra ? ` — ${extra}` : ''}\n`)
}

const ASK_A = '慢速测试甲：验证交互中切走会话时连接保持与内容还原'
const ASK_B = '慢速测试乙：验证切回正在回答的会话时继续接收流式内容'

let win = null
const js = (code) => win.webContents.executeJavaScript(code)

async function waitFor(expr, timeout = 30_000, label = expr) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const ok = await js(`(() => { try { return !!(${expr}) } catch { return false } })()`)
    if (ok) return true
    await sleep(200)
  }
  process.stdout.write(`[TIMEOUT] ${label}\n`)
  return false
}

const probe = () =>
  js(`(() => ({
    activeTitles: [...document.querySelectorAll('.session.is-active .session-title')].map(e => e.textContent),
    sessions: [...document.querySelectorAll('.session')].map(e => ({
      title: e.querySelector('.session-title')?.textContent || '',
      working: !!e.querySelector('.session-flag.is-working'),
      waiting: !!e.querySelector('.session-flag.is-waiting'),
    })),
    busy: !!document.querySelector('.btn-stop'),
    prose: [...document.querySelectorAll('.prose')].map(p => p.textContent).join('\\n'),
    topbar: document.querySelector('.topbar-session')?.textContent || '',
  }))()`)

const clickSession = (part) =>
  js(`(() => {
    const el = [...document.querySelectorAll('.session')].find(
      e => (e.querySelector('.session-title')?.textContent || '').includes(${JSON.stringify(part)}),
    )
    if (!el) return false
    el.click()
    return true
  })()`)

const clickNew = () => js(`(() => { document.querySelector('.new-chat').click(); return true })()`)

async function sendPrompt(text) {
  await js(`(() => {
    const ta = document.querySelector('.composer-input')
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set
    setter.call(ta, ${JSON.stringify(text)})
    ta.dispatchEvent(new Event('input', { bubbles: true }))
    return true
  })()`)
  await sleep(150)
  await js(`(() => { document.querySelector('.btn-send').click(); return true })()`)
}

async function main() {
  const handle = await startGateway()
  ipcMain.handle('jify:bootstrap', async () => ({
    baseUrl: handle.baseUrl,
    token: handle.token,
    platform: process.platform,
  }))
  ipcMain.handle('jify:theme', () => ({ ok: true }))

  win = new BrowserWindow({
    width: 1180,
    height: 800,
    show: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })
  win.webContents.on('console-message', (_e, level, message) => {
    if (level >= 2) logs.push(`console(${level}): ${message}`)
  })

  await win.loadFile(path.join(ROOT, 'dist', 'index.html'))
  check('UI 挂载', await waitFor("document.querySelector('.brand-name')", 15_000, 'brand-name'))

  // 启动即建连：侧栏应当有一条「新会话」作为默认空对话
  await sleep(900)
  const atBoot = await probe()
  check(
    '启动即建立默认空对话',
    atBoot.activeTitles.length === 1 && atBoot.activeTitles[0] === '新会话',
    JSON.stringify(atBoot.activeTitles),
  )
  check('启动无页面错误', logs.length === 0, logs.join(' | '))

  // ---- A. 交互中切走，连接保活 ----
  await clickNew()
  await sleep(200)
  await sendPrompt(ASK_A)
  check('A 进入流式', await waitFor("document.querySelector('.btn-stop')", 20_000, 'streaming A'))
  await sleep(2200) // 累积若干段，确认有内容后再切走
  const midA = await probe()
  check('A 切走前已有输出', midA.prose.includes('第 1 段'), String(midA.prose.length))

  await clickNew() // 切走：A 转后台，前台换成一个新的空对话
  await sleep(600)
  const afterDetach = await probe()
  check(
    '切走后前台是一个新的空对话',
    afterDetach.activeTitles.length === 1 && afterDetach.activeTitles[0] === '新会话',
    JSON.stringify(afterDetach.activeTitles),
  )
  check('切走后前台无残留正文', !afterDetach.prose.includes('第 1 段'), String(afterDetach.prose.length))
  check('切走后前台不再 busy', afterDetach.busy === false)

  const sawWorking = await waitFor(
    "[...document.querySelectorAll('.session')].some(e => e.querySelector('.session-flag.is-working'))",
    15_000,
    'detached working dot',
  )
  check('侧栏标出后台仍在跑', sawWorking)

  // 后台继续收到内容：侧栏的 working 点应当在本轮结束后消失
  const doneDetached = await waitFor(
    "[...document.querySelectorAll('.session')].every(e => !e.querySelector('.session-flag.is-working'))",
    40_000,
    'background finished',
  )
  check('后台跑完后自动断开（working 点消失）', doneDetached)

  // ---- B. 切回已收尾的会话 ----
  check('侧栏找到已切走的会话', await clickSession('慢速测试甲'))
  await waitFor("document.querySelectorAll('.prose').length > 0", 10_000, 'restore prose')
  await sleep(500)
  const restored = await probe()
  const fullA = restored.prose.includes('第 40 段')
  check('切回还原出完整回答', fullA, `len=${restored.prose.length}`)
  check('切回后状态为空闲', restored.busy === false)

  // ---- C. 交互中切走再立刻切回，复用连接继续上屏 ----
  // 注意：标题只在会话首条消息时生成，所以始终按 A 的标题定位
  await sendPrompt(ASK_B)
  check('C 进入流式', await waitFor("document.querySelector('.btn-stop')", 20_000, 'streaming C'))
  await sleep(2500)
  const beforeLeave = await probe()
  const segBefore = (beforeLeave.prose.match(/第 \d+ 段/g) || []).length

  await clickNew() // 切走
  await sleep(600)
  check('C 切走', await clickSession('慢速测试甲'))
  await sleep(700)
  const backC = await probe()
  check('切回正在跑的会话仍在 busy', backC.busy === true)
  const segBack = (backC.prose.match(/第 \d+ 段/g) || []).length
  check('切回立即还原后台期间累积的内容', segBack >= segBefore, `${segBefore} -> ${segBack}`)

  await sleep(2200)
  const later = await probe()
  const segLater = (later.prose.match(/第 \d+ 段/g) || []).length
  check('切回后继续接收流式内容', segLater > segBack, `${segBack} -> ${segLater}`)

  check(
    'C 本轮正常收尾',
    await waitFor("!(document.querySelector('.btn-stop'))", 40_000, 'C finished'),
  )

  // ---- D. 空闲时切走直接断连，再切回从 DB 恢复 ----
  await sleep(400)
  const beforeLeaveD = await probe()
  const segBeforeD = (beforeLeaveD.prose.match(/第 \d+ 段/g) || []).length
  await clickNew()
  await sleep(600)
  const dDetach = await probe()
  check(
    'D 切走后前台是一个新的空对话',
    dDetach.activeTitles.length === 1 && dDetach.activeTitles[0] === '新会话',
    JSON.stringify(dDetach.activeTitles),
  )
  check('D 切回该会话', await clickSession('慢速测试甲'))
  await waitFor("document.querySelectorAll('.prose').length > 0", 10_000, 'restore D')
  await sleep(500)
  const restoredD = await probe()
  const segRestoredD = (restoredD.prose.match(/第 \d+ 段/g) || []).length
  check(
    'D 空闲切走再切回仍能还原全部内容',
    segRestoredD === segBeforeD && segBeforeD > 40,
    `${segBeforeD} -> ${segRestoredD}`,
  )

  // ---- E. 后台弹审批：红点提示，切回能点，放行后跑完 ----
  await sendPrompt('审批测试：这条会调用需要审批的写文件工具')
  check('E 审批面板在前台弹出', await waitFor("document.querySelector('.btn-approve')", 20_000, 'E seal'))
  await clickNew() // 带着未处理的审批切走
  await sleep(500)
  check('切走后前台审批面板收起', (await js("!!document.querySelector('.btn-approve')")) === false)
  const waitingSeen = await waitFor(
    "[...document.querySelectorAll('.session')].some(e => e.querySelector('.session-flag.is-waiting'))",
    15_000,
    'waiting dot',
  )
  check('侧栏标出后台在等审批', waitingSeen)

  check('E 切回该会话', await clickSession('慢速测试甲'))
  check('切回后审批面板恢复，可以继续点', await waitFor("document.querySelector('.btn-approve')", 10_000, 'seal back'))
  await js(`(() => { document.querySelector('.btn-approve').click(); return true })()`)
  check(
    '放行后本轮正常跑完',
    await waitFor(
      "(() => { const p = [...document.querySelectorAll('.prose')].map(e => e.textContent).join(''); return p.includes('审批后第 5 段') })()",
      30_000,
      'E finished',
    ),
  )
  check('E 收尾后不再有等审批标记', (await probe()).sessions.every((s) => !s.waiting))

  // ---- F. 连点「新对话」不应堆出一串空会话 ----
  // 前置：前台是 E 那个有内容的会话
  await clickSession('审批测试')
  await sleep(600)
  await clickNew() // 第一次：从有内容的会话切走，应当建一个空对话
  await sleep(700)
  const firstNew = await probe()
  const countAfterFirst = firstNew.sessions.length
  check(
    '从有内容会话点新对话，产生一个空对话',
    firstNew.activeTitles.length === 1 && firstNew.activeTitles[0] === '新会话',
    JSON.stringify(firstNew.activeTitles),
  )

  for (let i = 0; i < 5; i += 1) {
    await clickNew()
    await sleep(250)
  }
  const afterSpam = await probe()
  check(
    '空对话上连点新对话不再新增会话',
    afterSpam.sessions.length === countAfterFirst,
    `${countAfterFirst} -> ${afterSpam.sessions.length}`,
  )
  check(
    '连点后仍停在一个空对话上',
    afterSpam.activeTitles.length === 1 && afterSpam.activeTitles[0] === '新会话',
    JSON.stringify(afterSpam.activeTitles),
  )

  check('全程无页面错误', logs.length === 0, logs.slice(0, 3).join(' | '))

  const passed = results.filter((r) => r.ok).length
  process.stdout.write(`\n${passed}/${results.length} 通过\n\n`)
  const failed = results.length - passed
  process.stdout.write(failed === 0 ? 'SWITCH OK\n' : 'SWITCH FAILED\n')
  app.exit(failed === 0 ? 0 : 1)
}

app.whenReady().then(main).catch((err) => {
  process.stdout.write(`[FATAL] ${err && err.stack ? err.stack : err}\n`)
  app.exit(1)
})
