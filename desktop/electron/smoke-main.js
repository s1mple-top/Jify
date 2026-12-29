'use strict'

// 冒烟入口（仅测试用）：真实拉起 gateway + 真实加载渲染层，检查首屏与一轮对话。
// 由 scripts/smoke.mjs 以 `electron electron/smoke-main.js` 启动。

const { app, BrowserWindow, ipcMain } = require('electron')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { startGateway, stopGateway } = require('./gateway')

const ROOT = path.resolve(__dirname, '..')

// 每次冒烟用全新的 userData：localStorage 里会残留上次选的主题，
// 不复位的话「默认主题为纸」这条断言会随机失败
app.setPath('userData', path.join(os.tmpdir(), `jify-smoke-${process.pid}`))
const SHOT = process.env.JIFY_SMOKE_SHOT || '/tmp/jify-desktop.png'
const RUN_CHAT = process.env.JIFY_SMOKE_CHAT === '1'

// 输出管道被截断（如 `npm run smoke | head`）时，向 stdout 写入会抛 EPIPE。
// Node 把它当未捕获异常直接杀掉主进程，before-quit 不执行，gateway 就成孤儿。
// 写不出去只是测试日志丢了，收尾逻辑必须照常跑完，所以显式忽略。
for (const stream of [process.stdout, process.stderr]) {
  stream.on('error', () => {})
}

const logs = []
const results = []
let handle = null

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

function check(name, ok, extra = '') {
  results.push({ name, ok, extra })
  process.stdout.write(`[${ok ? 'PASS' : 'FAIL'}] ${name}${extra ? ` — ${extra}` : ''}\n`)
}

async function waitFor(win, expr, timeout = 30_000, label = expr) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const ok = await win.webContents.executeJavaScript(`(() => { try { return !!(${expr}) } catch { return false } })()`)
    if (ok) return true
    await sleep(250)
  }
  process.stdout.write(`[TIMEOUT] ${label}\n`)
  return false
}

async function main() {
  handle = await startGateway()
  ipcMain.handle('jify:bootstrap', async () => ({
    baseUrl: handle.baseUrl,
    token: handle.token,
    platform: process.platform,
  }))
  // 模仿真实主进程的主题通道，只记录调用，便于断言渲染层确实同步过去了
  const themeCalls = []
  ipcMain.handle('jify:theme', (_e, theme) => {
    themeCalls.push(theme)
    return { ok: true, theme }
  })

  const win = new BrowserWindow({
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
  win.webContents.on('render-process-gone', (_e, details) => {
    logs.push(`render-process-gone: ${JSON.stringify(details)}`)
  })

  await win.loadFile(path.join(ROOT, 'dist', 'index.html'))

  check('UI 挂载', await waitFor(win, "document.querySelector('.brand-name')", 15_000, 'brand-name'))

  const bootErr = await win.webContents.executeJavaScript(
    "document.querySelector('.boot-error pre')?.textContent || ''",
  )
  check('后端 bootstrap 完成', !bootErr, bootErr)

  // 会话列表是异步拉的。启动建的是空会话连接，没发过消息就不落库、不进侧栏，
  // 所以这里只断言侧栏渲染完成：有历史会话就列出来，没有就给空态提示，两者都算正常
  const gotSidebar = await waitFor(
    win,
    "document.querySelector('.session-list')",
    15_000,
    'session list',
  )
  const sideState = await win.webContents.executeJavaScript(`(() => ({
    count: document.querySelectorAll('.session').length,
    empty: document.querySelector('.session-empty')?.textContent || '',
  }))()`)
  check(
    '侧栏渲染完成（无预建会话）',
    gotSidebar && (sideState.count > 0 || sideState.empty.length > 0),
    JSON.stringify(sideState),
  )
  check('首屏无页面错误', logs.length === 0, logs.join(' | '))

  // 模型下拉的选项来自启动时的 /api/config（不再靠建连时的 session_ready），
  // 是异步填充的，取样布局前先等它落屏
  await waitFor(win, "document.querySelector('.model-select')", 15_000, 'model select')

  // 用真实布局/计算样式代替肉眼看图：尺寸、字体、颜色都要对得上设计
  const layout = await win.webContents.executeJavaScript(`(() => {
    const pick = (sel) => {
      const el = document.querySelector(sel)
      if (!el) return null
      const cs = getComputedStyle(el)
      const r = el.getBoundingClientRect()
      return {
        w: Math.round(r.width),
        h: Math.round(r.height),
        font: cs.fontFamily.split(',')[0].replace(/"/g, ''),
        size: cs.fontSize,
        color: cs.color,
        bg: cs.backgroundColor,
        lh: cs.lineHeight,
      }
    }
    return {
      viewport: [window.innerWidth, window.innerHeight],
      sidebar: pick('.sidebar'),
      inspector: pick('.inspector'),
      teamBlock: pick('.team-block'),
      summaryBlock: pick('.summary-block'),
      brand: pick('.brand-name'),
      brandNote: pick('.brand-note'),
      brandNoteText: document.querySelector('.brand-note')?.textContent || '',
      sessionItem: pick('.session-title') || pick('.new-chat'),
      stream: pick('.stream-inner') || pick('.composer'),
      composer: pick('.composer'),
      emptyLine: pick('.empty-line'),
      sessionCount: document.querySelectorAll('.session').length,
      activeTitle: document.querySelector('.topbar-session')?.textContent || '',
      modelOptions: [...document.querySelectorAll('.model-select option')].map((o) => o.value),
      themeOptions: [...document.querySelectorAll('.theme-select option')].map((o) => o.value),
      selectOrder: [...document.querySelector('.topbar-right').children].map((el) => el.className),
      text: document.body.innerText.replace(/\\n{2,}/g, '\\n').slice(0, 900),
    }
  })()`)
  process.stdout.write(`\nLAYOUT ${JSON.stringify(layout, null, 2)}\n\n`)

  check('侧栏宽度固定 252', layout.sidebar && layout.sidebar.w === 252, String(layout.sidebar?.w))
  check('正文用宋体', layout.emptyLine && /Songti|STSong|Georgia/.test(layout.emptyLine.font), layout.emptyLine?.font)
  check(
    '界面件用系统无衬线',
    layout.sessionItem && /-apple-system|Helvetica/.test(layout.sessionItem.font),
    layout.sessionItem?.font,
  )
  check(
    '纸色底未被覆盖',
    layout.composer && layout.composer.bg === 'rgb(255, 253, 248)',
    layout.composer?.bg,
  )
  check(
    '主栏宽度收敛（≤764 内容列）',
    layout.stream && layout.stream.w <= 764,
    String(layout.stream?.w),
  )
  check('模型下拉已填充', layout.modelOptions.length > 0, layout.modelOptions.join(','))

  // 三栏骨架：右栏与左栏同宽，上下两块各占一半（等高）
  check('右栏宽度与左栏一致', layout.inspector && layout.inspector.w === layout.sidebar.w,
    `${layout.inspector?.w} vs ${layout.sidebar?.w}`)
  const halfDiff = Math.abs((layout.teamBlock?.h || 0) - (layout.summaryBlock?.h || 0))
  check('右栏上下两块等高', layout.teamBlock && layout.summaryBlock && halfDiff <= 2,
    `${layout.teamBlock?.h} / ${layout.summaryBlock?.h}`)
  check('品牌副标题为自进化 Harness',
    /self-evolving harness/i.test(layout.brandNoteText || ''),
    String(layout.brandNoteText))

  // 主题：三档都要真的落到 <html data-theme> 上，底色与前景随之改变，
  // 并且每次切换都同步给主进程（窗口底色/原生控件外观靠它）
  const probeTheme = () =>
    win.webContents.executeJavaScript(`(() => {
      const cs = getComputedStyle(document.body)
      const prose = document.querySelector('.empty-line')
      const side = document.querySelector('.sidebar')
      return {
        attr: document.documentElement.getAttribute('data-theme'),
        bg: cs.backgroundColor,
        color: cs.color,
        proseColor: prose ? getComputedStyle(prose).color : '',
        sideBg: side ? getComputedStyle(side).backgroundImage : '',
      }
    })()`)

  const pickTheme = async (id) => {
    await win.webContents.executeJavaScript(`(() => {
      const sel = document.querySelector('.theme-select')
      const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set
      setter.call(sel, ${JSON.stringify(id)})
      sel.dispatchEvent(new Event('change', { bubbles: true }))
      return true
    })()`)
    await sleep(150)
    return probeTheme()
  }

  // computed style 只能证明变量生效了，证明不了"看起来对"。这里直接抓屏幕
  // 统计亮暗分布：纸/灰白应当整屏偏亮，墨夜应当整屏偏暗且几乎没有亮块
  // （亮块残留 = 某处底色没跟着换）。JIFY_SMOKE_THEME_SHOTS=1 时同时存图。
  const shotStats = {}
  const snap = async (id) => {
    const image = await win.webContents.capturePage()
    const { width, height } = image.getSize()
    const bmp = image.toBitmap()
    let sum = 0
    let n = 0
    let light = 0
    for (let y = 0; y < height; y += 9) {
      for (let x = 0; x < width; x += 9) {
        const i = (y * width + x) * 4
        const l = 0.2126 * bmp[i + 2] + 0.7152 * bmp[i + 1] + 0.0722 * bmp[i]
        sum += l
        n += 1
        if (l > 200) light += 1
      }
    }
    shotStats[id] = { avg: Math.round(sum / n), lightPct: +((light / n) * 100).toFixed(1) }
    if (process.env.JIFY_SMOKE_THEME_SHOTS === '1') {
      fs.writeFileSync(`/tmp/jify-theme-${id}.png`, image.toPNG())
    }
  }

  check('主题选择器有纸/灰白/墨夜三档',
    layout.themeOptions.join(',') === 'paper,gray,night', layout.themeOptions.join(','))
  check('主题选择器在语言选择左边',
    layout.selectOrder.indexOf('theme-select') >= 0 &&
      layout.selectOrder.indexOf('theme-select') < layout.selectOrder.indexOf('lang-select'),
    layout.selectOrder.join(' | '))

  const tPaper = await probeTheme()
  check('默认主题为纸（不写 data-theme）',
    tPaper.attr === null && tPaper.bg === 'rgb(250, 247, 242)', JSON.stringify(tPaper))

  const tGray = await pickTheme('gray')
  check('灰白：属性生效且底色转冷灰',
    tGray.attr === 'gray' && tGray.bg === 'rgb(247, 247, 248)', JSON.stringify(tGray))
  check('灰白：侧栏渐变一并换掉', tGray.sideBg !== tPaper.sideBg, tGray.sideBg.slice(0, 60))

  const tNight = await pickTheme('night')
  check('墨夜：底色转深且正文反白',
    tNight.attr === 'night' && tNight.bg === 'rgb(26, 24, 21)' && tNight.color === 'rgb(232, 226, 214)',
    JSON.stringify(tNight))
  check('墨夜：正文色不再是深墨（不是简单反相）',
    tNight.proseColor !== tPaper.proseColor, `${tPaper.proseColor} -> ${tNight.proseColor}`)
  // 首次渲染就会同步一次当前主题（否则上次存的是墨夜时，主进程底色会残留），
  // 所以这里期望是 paper 打头
  check('主题切换已同步主进程', themeCalls.join(',') === 'paper,gray,night', themeCalls.join(','))

  // 三档都要真的成形：按顺序回到 纸 再抓三张，避免切换动画/重排影响取样
  await pickTheme('paper')
  await snap('paper')
  await pickTheme('gray')
  await snap('gray')
  await pickTheme('night')
  await snap('night')
  process.stdout.write(`\nTHEME_SHOTS ${JSON.stringify(shotStats)}\n\n`)
  check('纸档整屏偏亮', shotStats.paper.avg > 200, JSON.stringify(shotStats.paper))
  check('灰白档整屏偏亮', shotStats.gray.avg > 200, JSON.stringify(shotStats.gray))
  check('墨夜档整屏偏暗且无亮块残留',
    shotStats.night.avg < 70 && shotStats.night.lightPct < 5, JSON.stringify(shotStats.night))

  const tBack = await pickTheme('paper')
  check('切回纸后属性被移除', tBack.attr === null && tBack.bg === 'rgb(250, 247, 242)', JSON.stringify(tBack))

  if (RUN_CHAT) {
    const prompt = process.env.JIFY_SMOKE_PROMPT || '只回一句话：桌面端已连通。不要调用任何工具。'
    await win.webContents.executeJavaScript(`(() => {
      const ta = document.querySelector('.composer-input')
      const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set
      setter.call(ta, ${JSON.stringify(prompt)})
      ta.dispatchEvent(new Event('input', { bubbles: true }))
      return true
    })()`)
    await sleep(120)
    await win.webContents.executeJavaScript(`document.querySelector('.btn-send').click()`)

    const started = await waitFor(win, "document.querySelector('.btn-stop')", 20_000, 'streaming start')
    check('消息已提交并进入流式', started)

    // 输出中的提示：旋转圆环必须真的在转，且整行可见（等淡入过渡完成再取样）
    await sleep(450)
    const running = await win.webContents.executeJavaScript(`(() => {
      const row = document.querySelector('.run-state')
      const sp = document.querySelector('.run-spinner')
      if (!row || !sp) return { ok: false }
      const cs = getComputedStyle(sp)
      const rs = getComputedStyle(row)
      const r = row.getBoundingClientRect()
      return {
        ok: true,
        busy: row.dataset.busy,
        anim: cs.animationName,
        dur: cs.animationDuration,
        iter: cs.animationIterationCount,
        opacity: rs.opacity,
        text: row.textContent.trim(),
        aboveComposer: r.bottom <= document.querySelector('.composer').getBoundingClientRect().top + 1,
      }
    })()`)
    process.stdout.write(`\nRUNSTATE ${JSON.stringify(running)}\n\n`)
    check('输出中提示行可见', running.ok && running.busy === 'true' && running.opacity === '1', JSON.stringify(running))
    check('圆环在旋转', running.anim === 'spin' && running.iter === 'infinite', `${running.anim} ${running.iter}`)
    check('提示行位于输入框上方', running.aboveComposer === true)

    let sawApproval = false
    let sawTool = false
    let sealDiff = null
    let lastProse = ''
    let stable = 0
    const deadline = Date.now() + 180_000
    while (Date.now() < deadline) {
      const state = await win.webContents.executeJavaScript(`(() => ({
        approval: !!document.querySelector('.btn-approve'),
        toolName: document.querySelector('.tool-name')?.textContent || '',
        busy: !!document.querySelector('.btn-stop'),
        prose: [...document.querySelectorAll('.prose')].map((p) => p.textContent).join('|'),
      }))()`)
      if (state.approval) {
        if (!sealDiff) {
          sealDiff = await win.webContents.executeJavaScript(`(() => {
            const seal = document.querySelector('.seal')
            if (!seal) return null
            const pick = (cls) => {
              const el = seal.querySelector('.diff-line.' + cls)
              if (!el) return null
              const cs = getComputedStyle(el)
              const [r, g, b] = cs.color.match(/\\d+/g).map(Number)
              return { color: cs.color, bg: cs.backgroundColor, greenish: g > r && g > b, reddish: r > g && r > b }
            }
            return {
              isDiff: !!seal.querySelector('.seal-preview.is-diff'),
              lines: seal.querySelectorAll('.diff-line').length,
              add: pick('is-add'),
              del: pick('is-del'),
              hunk: pick('is-hunk'),
            }
          })()`)
        }
        sawApproval = true
        if (process.env.JIFY_SMOKE_APPROVE === '1') {
          await win.webContents.executeJavaScript(`document.querySelector('.btn-approve').click()`)
        }
        await sleep(400)
        continue
      }
      if (state.toolName) sawTool = true
      // 审批放行到下一轮文本之间有短暂空窗，只看 busy 会误判收尾；
      // 以不忙且正文连续两次不变作为本轮真正结束
      stable = !state.busy && state.prose === lastProse && state.prose ? stable + 1 : 0
      lastProse = state.prose
      if (stable >= 2) {
        check('流式回答已落屏', true, lastProse.slice(0, 80).replace(/\\s+/g, ' '))
        break
      }
      await sleep(300)
    }

    if (process.env.JIFY_SMOKE_TOOLS === '1') {
      check('审批面板弹出并已放行', sawApproval)
      // write_file 的 preview 是纯文本，不应被染成 diff；patch_file 才逐行上色
      check('非 diff 的审批预览不误染', sealDiff && !sealDiff.isDiff, JSON.stringify(sealDiff))
      check('工具卡片出现', sawTool)
      const tooling = await win.webContents.executeJavaScript(`(() => ({
        thinking: document.querySelector('.thinking-body')?.textContent || '',
        thinkingOpen: !!document.querySelector('.thinking[open]'),
        name: document.querySelector('.tool-name')?.textContent || '',
        status: document.querySelector('.tool-status')?.textContent || '',
        result: (document.querySelector('.tool-result')?.textContent || '').slice(0, 120),
        seals: document.querySelectorAll('.seal').length,
        notes: [...document.querySelectorAll('.note')].map((n) => n.textContent).join(' | '),
      }))()`)
      process.stdout.write(`\nTOOL ${JSON.stringify(tooling, null, 2)}\n\n`)
      check('工具状态为完成', tooling.status === '完成', `${tooling.name} / ${tooling.status}`)

      // update_todos 只在侧栏底部展示，对话流里不应出现重复清单
      const todos = await win.webContents.executeJavaScript(`(() => {
        const items = [...document.querySelectorAll('.todo-item')]
        return {
          sidebar: items.length,
          texts: items.map((el) => el.querySelector('.todo-text')?.textContent || ''),
          glyphs: items.map((el) => el.querySelector('.todo-glyph')?.textContent || '').join(''),
          inlineCards: document.querySelectorAll('.todo-card').length,
          visible: items.length
            ? getComputedStyle(items[0].closest('.todo-block')).display !== 'none'
            : false,
        }
      })()`)
      process.stdout.write(`\nTODOS ${JSON.stringify(todos, null, 2)}\n\n`)
      check('侧栏底部渲染任务清单', todos.sidebar === 3 && todos.visible, JSON.stringify(todos.texts))
      check('任务状态符号正确', todos.glyphs === '●◐○', todos.glyphs)

      // 执行中的那一步必须用绿色突出：字色绿、淡绿底、左绿线、加粗。
      // 侧栏只有 12.5px 小字，不靠颜色几乎扫不到当前进度。
      const accent = await win.webContents.executeJavaScript(`(() => {
        const el = document.querySelector('.todo-item.is-in_progress')
        if (!el) return null
        const cs = getComputedStyle(el)
        const [r, g, b] = cs.color.match(/\\d+/g).map(Number)
        return {
          greenish: g > r + 6 && g > b + 6,
          color: cs.color,
          bg: cs.backgroundColor,
          border: cs.borderLeftColor,
          weight: cs.fontWeight,
          glyphColor: getComputedStyle(el.querySelector('.todo-glyph')).color,
        }
      })()`)
      process.stdout.write(`\nACCENT ${JSON.stringify(accent, null, 2)}\n\n`)
      check('执行中步骤用绿色文字', accent && accent.greenish, accent?.color)
      check('执行中步骤有绿底与左绿线', accent && accent.bg !== 'rgba(0, 0, 0, 0)', accent?.bg)
      check('执行中步骤加粗', accent && Number(accent.weight) >= 600, accent?.weight)
      check('对话流内没有重复的清单卡', todos.inlineCards === 0, String(todos.inlineCards))

      const pin = await win.webContents.executeJavaScript(`(() => {
        const el = document.querySelector('.stream')
        const a = el.querySelector('[data-anchor="1"]')
        if (!a) return { found: false }
        const cr = el.getBoundingClientRect()
        return {
          found: true,
          kind: a.className,
          head: Math.round(a.getBoundingClientRect().top - cr.top),
          top: Math.round(el.scrollTop),
          max: Math.round(el.scrollHeight - el.clientHeight),
        }
      })()`)
      process.stdout.write(`\nANCHOR ${JSON.stringify(pin)}\n\n`)
      check('滚动锚点跟着末段（正文）走', pin.found && /prose/.test(pin.kind), pin.kind)
      // 内容不足一屏时 max=0，滚不动，head 是元素在文档里的原始位置，无意义；
      // 只有当确实能滚（max>0）时，才要求锚点被顶到窗口上沿
      check(
        '锚点贴着窗口顶部而非停在工具结果处',
        pin.max <= 0 || (pin.head >= 0 && pin.head <= 20),
        `head=${pin.head} max=${pin.max}`,
      )
    }

    const final = await win.webContents.executeJavaScript(`(() => ({
      busy: !!document.querySelector('.btn-stop'),
      proseLen: (document.querySelector('.prose')?.textContent || '').length,
      errors: [...document.querySelectorAll('.note')].map((n) => n.textContent).join(' | '),
    }))()`)
    check('一轮对话收尾（无残留忙碌态）', !final.busy, `proseLen=${final.proseLen} ${final.errors}`)
    // 只看 visibility：opacity 走过渡，窗口被遮挡时过渡会被 Chromium 暂停，
    // 拿它做断言会随机失败（visibility 是离散属性，不受调度影响）
    const idle = await win.webContents.executeJavaScript(`(() => {
      const row = document.querySelector('.run-state')
      const cs = getComputedStyle(row)
      const r = row.getBoundingClientRect()
      return { busy: row.dataset.busy, visibility: cs.visibility, h: Math.round(r.height) }
    })()`)
    check(
      '收尾后提示行隐藏（且仍占位不跳版）',
      idle.busy === 'false' && idle.visibility === 'hidden' && idle.h === 16,
      JSON.stringify(idle),
    )
  }

  const image = await win.webContents.capturePage()
  fs.writeFileSync(SHOT, image.toPNG())
  check('截图已保存', fs.existsSync(SHOT), SHOT)

  // 像素级抽查：暖纸底需占主要面积，且画面不是空白。
  // 不使用单点采样，页面滚动后右边缘可能压在内容块上，读数不可信。
  const { width, height } = image.getSize()
  const bmp = image.toBitmap() // BGRA
  const at = (x, y) => {
    const i = (y * width + x) * 4
    return [bmp[i + 2], bmp[i + 1], bmp[i]]
  }
  let paper = 0
  let total = 0
  let ink = 0
  for (let y = 0; y < height; y += 7) {
    for (let x = 0; x < width; x += 7) {
      const [r, g, b] = at(x, y)
      total += 1
      if (Math.abs(r - 250) <= 6 && Math.abs(g - 247) <= 6 && Math.abs(b - 242) <= 6) paper += 1
      if (r < 140 && g < 140 && b < 140) ink += 1
    }
  }
  const ratio = paper / total
  check('底色为暖纸色', ratio > 0.3, `纸色占比 ${(ratio * 100).toFixed(0)}%`)
  check('画面有实际内容（非空白）', ink > 40, `深色像素采样=${ink}`)
  process.stdout.write(`\nSHOT ${width}x${height} ${SHOT}\n`)

  const failed = results.filter((r) => !r.ok)
  process.stdout.write(`\nSMOKE ${failed.length === 0 ? 'OK' : 'FAILED'}\n`)
  if (logs.length) process.stdout.write(`页面告警：\n${logs.join('\n')}\n`)

  // 等 gateway 真正退出再收尾，否则子进程会变成孤儿继续占端口
  if (handle) {
    await new Promise((resolve) => {
      // SIGTERM 后 gateway 还要保存会话，给足时间；超时由 SIGKILL 兜底（见 gateway.js）
      const timer = setTimeout(resolve, 7000)
      handle.child.once('exit', () => {
        clearTimeout(timer)
        resolve()
      })
      stopGateway(handle)
    })
  }
  app.exit(failed.length === 0 ? 0 : 1)
}

app.whenReady().then(() =>
  main().catch((err) => {
    process.stdout.write(`SMOKE ERROR: ${err && err.stack ? err.stack : err}\n`)
    stopGateway(handle)
    app.exit(2)
  }),
)

// 输出管道被 head 之类截断会触发 SIGPIPE 直接杀进程，before-quit 不跑，
// 子进程就成孤儿。exit 阶段只做同步的 kill 调用兜底。
process.on('exit', () => {
  if (handle) {
    try {
      handle.child.kill('SIGTERM')
    } catch {
      /* 已退出 */
    }
  }
})
