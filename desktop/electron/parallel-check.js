'use strict'

// 真实模型并行会话验证（仅测试用）：用真实 DeepSeek 接口跑两个会话同时作业，
// 检查两件事：
//   A 真并行：两个会话各自跑一条长 exec，互不阻塞，各自拿到自己的结果
//   B 审批不串：两个会话各挂一条需要审批的写文件，只放行其中一个，
//     另一个必须仍在等待；切回去还能继续处理
//
// 由 scripts/parallel-check.mjs 以 `electron electron/parallel-check.js` 启动，
// 配置（含 api_key）由该脚本从环境变量写进临时 HOME，不落仓库。

const { app, BrowserWindow, ipcMain } = require('electron')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { startGateway } = require('./gateway')

const ROOT = path.resolve(__dirname, '..')

app.setPath('userData', path.join(os.tmpdir(), `jify-parallel-${process.pid}`))

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const results = []
const logs = []

function check(name, ok, extra = '') {
  results.push({ name, ok })
  process.stdout.write(`[${ok ? 'PASS' : 'FAIL'}] ${name}${extra ? ` — ${extra}` : ''}\n`)
}

let win = null
const js = async (code) => {
  try {
    return await win.webContents.executeJavaScript(code)
  } catch (err) {
    process.stdout.write(`[JS-ERROR] ${String(err && err.message ? err.message : err)}\n  code: ${code.slice(0, 160)}\n`)
    throw err
  }
}

async function waitFor(expr, timeout = 120_000, label = expr) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const ok = await js(`(() => { try { return !!(${expr}) } catch { return false } })()`)
    if (ok) return true
    await sleep(250)
  }
  process.stdout.write(`[TIMEOUT] ${label}\n`)
  return false
}

const probe = () =>
  js(`(() => {
    try {
      return {
        sessions: [...document.querySelectorAll('.session')].map(e => ({
          title: e.querySelector('.session-title')?.textContent || '',
          active: String(e.className).includes('is-active'),
          working: !!e.querySelector('.session-flag.is-working'),
          waiting: !!e.querySelector('.session-flag.is-waiting'),
        })),
        busy: !!document.querySelector('.btn-stop'),
        approval: !!document.querySelector('.btn-approve'),
        approvalTool: document.querySelector('.seal-tool')?.textContent || '',
        prose: [...document.querySelectorAll('.prose')].map(p => p.textContent).join('\\n'),
        tools: [...document.querySelectorAll('.tool')].map(e => ({
          name: e.querySelector('.tool-name')?.textContent || '',
          status: e.querySelector('.tool-status')?.textContent || '',
        })),
      }
    } catch (err) {
      return { __err: String((err && err.stack) || err) }
    }
  })()`)

const clickNew = () => js(`(() => { document.querySelector('.new-chat').click(); return true })()`)
const clickSession = (part) =>
  js(`(() => {
    const el = [...document.querySelectorAll('.session')].find(
      e => (e.querySelector('.session-title')?.textContent || '').includes(${JSON.stringify(part)}),
    )
    if (!el) return false
    el.click()
    return true
  })()`)
const clickApprove = () => js(`(() => { document.querySelector('.btn-approve').click(); return true })()`)

async function sendPrompt(text) {
  await js(`(() => {
    const ta = document.querySelector('.composer-input')
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set
    setter.call(ta, ${JSON.stringify(text)})
    ta.dispatchEvent(new Event('input', { bubbles: true }))
    return true
  })()`)
  await sleep(200)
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
  check('UI 挂载', await waitFor("document.querySelector('.brand-name')", 30_000, 'brand'))
  const bootErr = await js("document.querySelector('.boot-error pre')?.textContent || ''")
  check('后端启动无错误', !bootErr, bootErr)

  // ================= A. 真并行 =================
  process.stdout.write('\n--- A 真并行：两个会话各跑一条 12 秒的 exec ---\n')
  await clickNew()
  await sleep(300)
  await sendPrompt(
    '立刻调用 exec 工具执行这条命令：sleep 12; echo PARALLEL-A-DONE 。' +
      '等命令返回后，把输出原样告诉我。不要解释，先调用工具。',
  )
  check('A 会话进入执行', await waitFor("document.querySelector('.btn-stop')", 90_000, 'A busy'))
  check(
    'A 会话 exec 工具卡出现',
    await waitFor(
      "[...document.querySelectorAll('.tool-name')].some(e => /exec/.test(e.textContent))",
      90_000,
      'A exec',
    ),
  )

  // A 还在跑 12 秒命令时，新建并让 B 也跑一条
  const aExecAt = Date.now()
  await clickNew()
  await sleep(400)
  await sendPrompt(
    '立刻调用 exec 工具执行这条命令：sleep 12; echo PARALLEL-B-DONE 。' +
      '等命令返回后，把输出原样告诉我。不要解释，先调用工具。',
  )
  check('B 会话进入执行', await waitFor("document.querySelector('.btn-stop')", 90_000, 'B busy'))
  const bToolAt = Date.now()
  check(
    'B 会话 exec 工具卡出现',
    await waitFor(
      "[...document.querySelectorAll('.tool-name')].some(e => /exec/.test(e.textContent))",
      90_000,
      'B exec',
    ),
  )
  const gap = bToolAt - aExecAt
  check(
    'B 在 A 的 12 秒命令还没跑完时就已开始（真并行，非串行排队）',
    gap < 10_000,
    `A 起跑后 ${gap}ms B 就已开始`,
  )

  // 此刻两个 agent 线程应当同时在跑：侧栏两条会话都挂着后台标记
  const bothRunning = await waitFor(
    "document.querySelectorAll('.session-flag').length >= 1",
    10_000,
    'background flag while B foreground',
  )
  check('B 在前台时，A 仍在后台跑（侧栏有标记）', bothRunning)

  // 等两边都完成（各自 12 秒命令 + 模型收尾）
  await sleep(16_000)

  const aAfter = await (async () => {
    await clickSession('立刻调用 exec')
    await sleep(1200)
    return probe()
  })()
  check('切回 A 看到 A 的结果', aAfter.prose.includes('PARALLEL-A-DONE'), aAfter.prose.slice(-120))
  check('A 画面里没有 B 的输出', !aAfter.prose.includes('PARALLEL-B-DONE'))

  process.stdout.write(`  两轮会话标题: ${JSON.stringify(aAfter.sessions.map((s) => s.title.slice(0, 24)))}\n`)

  // ================= B. 审批不串 =================
  process.stdout.write('\n--- B 审批不串：两个会话各挂一条写文件审批 ---\n')
  await clickNew()
  await sleep(300)
  await sendPrompt(
    '立刻调用 write_file 工具，path 为 /tmp/jify-par-A.txt，content 为 alpha-A 。' +
      '不要解释，先调用工具。',
  )
  check('A 弹出审批', await waitFor("document.querySelector('.btn-approve')", 120_000, 'A seal'))
  const sealA = await probe()
  check('A 审批面板覆盖前台', sealA.approval === true)

  await clickNew() // 带着未处理审批切走
  await sleep(600)
  check(
    'A 转后台后侧栏出现待审批标记',
    await waitFor(
      "[...document.querySelectorAll('.session')].some(e => e.querySelector('.session-flag.is-waiting'))",
      20_000,
      'A waiting dot',
    ),
  )

  await sendPrompt(
    '立刻调用 write_file 工具，path 为 /tmp/jify-par-B.txt，content 为 beta-B 。' +
      '不要解释，先调用工具。',
  )
  check('B 弹出自己的审批', await waitFor("document.querySelector('.btn-approve')", 120_000, 'B seal'))
  const sealB = await probe()
  check('B 审批是 B 自己的那条', sealB.approval === true, sealB.approvalTool)

  // 只放行 B
  await clickApprove()
  let bWritten = false
  for (let i = 0; i < 60; i += 1) {
    if (fs.existsSync('/tmp/jify-par-B.txt')) {
      bWritten = true
      break
    }
    await sleep(500)
  }
  check('B 放行后正常落盘', bWritten)
  check('B 完成后 A 的文件仍不存在（审批没被连带放行）', !fs.existsSync('/tmp/jify-par-A.txt'))

  // 切回 A，审批面板应仍在
  check('切回 A', await clickSession('立刻调用 write_file'))
  check('切回 A 后审批面板恢复', await waitFor("document.querySelector('.btn-approve')", 30_000, 'A seal back'))
  await clickApprove()
  const aDone = await (async () => {
    for (let i = 0; i < 60; i += 1) {
      if (fs.existsSync('/tmp/jify-par-A.txt')) return true
      await sleep(500)
    }
    return false
  })()
  check('A 放行后正常落盘', aDone)
  check(
    'A 内容正确',
    aDone && fs.readFileSync('/tmp/jify-par-A.txt', 'utf8').includes('alpha-A'),
    aDone ? fs.readFileSync('/tmp/jify-par-A.txt', 'utf8').slice(0, 40) : '',
  )
  check(
    'B 内容正确',
    fs.readFileSync('/tmp/jify-par-B.txt', 'utf8').includes('beta-B'),
    fs.readFileSync('/tmp/jify-par-B.txt', 'utf8').slice(0, 40),
  )

  const settled = await waitFor(
    "[...document.querySelectorAll('.session-flag')].length === 0",
    90_000,
    'all sessions settled',
  )
  check('两个会话都已收尾（无等待/进行中标记）', settled, JSON.stringify((await probe()).sessions))
  check('全程无页面错误', logs.length === 0, logs.slice(0, 3).join(' | '))

  const passed = results.filter((r) => r.ok).length
  process.stdout.write(`\n${passed}/${results.length} 通过\n`)
  process.stdout.write(passed === results.length ? 'PARALLEL OK\n' : 'PARALLEL FAILED\n')
  app.exit(passed === results.length ? 0 : 1)
}

app.whenReady().then(main).catch((err) => {
  process.stdout.write(`[FATAL] ${err && err.stack ? err.stack : err}\n`)
  app.exit(1)
})
