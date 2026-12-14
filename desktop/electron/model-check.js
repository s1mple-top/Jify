'use strict'

// 验证：启动后空状态（没有建连、没有会话）也能选模型，且选择真的作用于
// 随后创建的会话。
//
// 判定依据不是 UI 显示，而是假模型收到的请求里 model 字段是什么。
// 配置里两个模型指向同一个假模型，只是 model 名不同：alpha-model / beta-model。

const { app, BrowserWindow, ipcMain } = require('electron')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { startGateway } = require('./gateway')

const ROOT = path.resolve(__dirname, '..')
const LOG = process.env.MODEL_LOG || '/tmp/jify-model-log.txt'

app.setPath('userData', path.join(os.tmpdir(), `jify-model-${process.pid}`))

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const results = []
const logs = []

function check(name, ok, extra = '') {
  results.push({ name, ok })
  process.stdout.write(`[${ok ? 'PASS' : 'FAIL'}] ${name}${extra ? ` — ${extra}` : ''}\n`)
}

let win = null
const js = (code) => win.webContents.executeJavaScript(code)

async function waitFor(expr, timeout = 60_000, label = expr) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const ok = await js(`(() => { try { return !!(${expr}) } catch { return false } })()`)
    if (ok) return true
    await sleep(200)
  }
  process.stdout.write(`[TIMEOUT] ${label}\n`)
  return false
}

const modelState = () =>
  js(`(() => {
    const sel = document.querySelector('.model-select')
    return {
      exists: !!sel,
      disabled: sel ? sel.disabled : null,
      value: sel ? sel.value : null,
      options: sel ? [...sel.options].map(o => o.value) : [],
      activeSessions: document.querySelectorAll('.session.is-active').length,
    }
  })()`)

const pickModel = (name) =>
  js(`(() => {
    const sel = document.querySelector('.model-select')
    if (!sel) return false
    const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set
    setter.call(sel, ${JSON.stringify(name)})
    sel.dispatchEvent(new Event('change', { bubbles: true }))
    return true
  })()`)

const effortState = () =>
  js(`(() => {
    const sel = document.querySelector('.effort-select')
    return {
      exists: !!sel,
      disabled: sel ? sel.disabled : null,
      value: sel ? sel.value : null,
      options: sel ? [...sel.options].map(o => o.value) : [],
    }
  })()`)

const pickEffort = (value) =>
  js(`(() => {
    const sel = document.querySelector('.effort-select')
    if (!sel) return false
    const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set
    setter.call(sel, ${JSON.stringify(value)})
    sel.dispatchEvent(new Event('change', { bubbles: true }))
    return true
  })()`)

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

const readLog = () => {
  try {
    return fs.readFileSync(LOG, 'utf8').trim().split('\n').filter(Boolean)
  } catch {
    return []
  }
}

async function main() {
  try {
    fs.unlinkSync(LOG)
  } catch {}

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
  check('UI 挂载', await waitFor("document.querySelector('.brand-name')", 20_000, 'brand'))
  await waitFor("document.querySelector('.model-select')", 20_000, 'model select')
  await sleep(400)

  // ---- 启动即建连：默认空对话 ----
  const boot0 = await modelState()
  check('启动即建连（已有一个活动会话）', boot0.activeSessions === 1, `activeSessions=${boot0.activeSessions}`)
  check('模型下拉已填充', boot0.options.length >= 2, boot0.options.join(','))
  check('模型下拉可用', boot0.disabled === false, `disabled=${boot0.disabled}`)

  // ---- 思考强度选择器：默认档位 + 可切换 ----
  const effort0 = await effortState()
  check('思考强度下拉存在', effort0.exists)
  check(
    '思考强度档位齐全',
    effort0.options.join(',') === ',none,low,medium,high',
    effort0.options.join(','),
  )
  check('思考强度默认档位为空', effort0.value === '', effort0.value)
  check('能切换思考强度', await pickEffort('high'))
  await sleep(200)
  check('选择栏显示已选强度', (await effortState()).value === 'high', (await effortState()).value)

  // ---- 空对话直接选模型，应立刻作用于本会话 ----
  check('空对话能选中第二个模型', await pickModel('beta-model'))
  await sleep(300)
  const picked = await modelState()
  check('选择栏显示已选模型', picked.value === 'beta-model', picked.value)

  // ---- 发第一条消息，会话应当用选中的模型 ----
  await sendPrompt('空状态选的模型要生效')
  check('消息已提交', await waitFor("document.querySelector('.btn-stop') || document.querySelector('.prose')", 40_000, 'sent'))
  await waitFor("document.querySelector('.prose')", 40_000, 'reply')

  const seen = readLog()
  check('假模型收到请求', seen.length > 0, JSON.stringify(seen))
  check(
    '会话实际用的是空状态下选中的模型',
    seen.length > 0 && seen[seen.length - 1] === 'beta-model',
    `收到 ${JSON.stringify(seen)}，期望 beta-model`,
  )

  // ---- 建连后仍能切模型 ----
  check('有会话后能切回第一个模型', await pickModel('alpha-model'))
  await sleep(500)
  const after = await modelState()
  check('切回后选择栏同步', after.value === 'alpha-model', after.value)

  await sendPrompt('切模型后再问一次')
  const deadline = Date.now() + 40_000
  while (Date.now() < deadline && readLog().length < 2) await sleep(300)
  const seen2 = readLog()
  check(
    '第二次请求用的是切换后的模型',
    seen2.length >= 2 && seen2[seen2.length - 1] === 'alpha-model',
    JSON.stringify(seen2),
  )

  check('全程无页面错误', logs.length === 0, logs.slice(0, 3).join(' | '))

  const passed = results.filter((r) => r.ok).length
  process.stdout.write(`\n${passed}/${results.length} 通过\n`)
  process.stdout.write(passed === results.length ? 'MODEL OK\n' : 'MODEL FAILED\n')
  app.exit(passed === results.length ? 0 : 1)
}

app.whenReady().then(main).catch((err) => {
  process.stdout.write(`[FATAL] ${err && err.stack ? err.stack : err}\n`)
  app.exit(1)
})
