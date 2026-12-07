// 冒烟测试：真实拉起 gateway 与渲染层，跑完自动退出。
//   npm run smoke                      首屏、布局、历史会话
//   JIFY_SMOKE_CHAT=1 npm run smoke    额外跑一轮真实对话（需要可用模型）
//   npm run smoke:tools                用假模型跑通工具调用、审批、工具结果全链路
//
// 第二种模式会把 HOME 指到临时目录（独立的 config.yaml 与历史库），不会动到真实配置。

import { spawn } from 'node:child_process'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

// 输出被截断时（如 `npm run smoke | head`）写 stdout 会抛 EPIPE，Node 默认
// 将其视为未捕获异常并终止本进程。本进程退出后 electron 子进程成孤儿，
// 它拉起的 gateway 也无人回收，因此这里必须忽略写失败，让收尾逻辑继续执行。
for (const stream of [process.stdout, process.stderr]) {
  stream.on('error', () => {})
}

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.resolve(here, '..')
const repo = path.resolve(root, '..')
const python = process.env.JIFY_PYTHON || path.join(repo, '.venv', 'bin', 'python')

const children = []
const env = { ...process.env }

const freePort = () =>
  new Promise((resolve, reject) => {
    const srv = net.createServer()
    srv.unref()
    srv.on('error', reject)
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address()
      srv.close(() => resolve(port))
    })
  })

async function waitPort(port, timeout = 20_000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const ok = await new Promise((resolve) => {
      const sock = net.connect(port, '127.0.0.1')
      sock.on('connect', () => {
        sock.destroy()
        resolve(true)
      })
      sock.on('error', () => resolve(false))
    })
    if (ok) return
    await new Promise((r) => setTimeout(r, 200))
  }
  throw new Error(`端口 ${port} 未就绪`)
}

function shutdown(code) {
  for (const child of children) {
    if (!child.killed) child.kill('SIGTERM')
  }
  process.exit(code)
}

if (process.env.JIFY_SMOKE_TOOLS === '1') {
  const mockPort = await freePort()
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'jify-smoke-'))
  fs.mkdirSync(path.join(home, '.jify'), { recursive: true })
  fs.writeFileSync(
    path.join(home, '.jify', 'config.yaml'),
    [
      'models:',
      '  - name: smoke',
      '    provider: openai',
      '    model: smoke-model',
      `    base_url: http://127.0.0.1:${mockPort}/v1`,
      '    api_key: smoke',
      '',
    ].join('\n'),
  )

  const mock = spawn(python, [path.join(root, 'tests', 'mock_model.py')], {
    cwd: root,
    stdio: 'inherit',
    env: { ...process.env, MOCK_PORT: String(mockPort) },
  })
  children.push(mock)
  await waitPort(mockPort)

  Object.assign(env, {
    HOME: home,
    JIFY_SMOKE_TOOLS: '1',
    JIFY_SMOKE_APPROVE: '1',
    JIFY_SMOKE_CHAT: '1',
    JIFY_SMOKE_PROMPT: '写一个探针文件，然后告诉我结果。',
  })
  process.stdout.write(`[smoke] 假模型端口 ${mockPort}，隔离 HOME=${home}\n`)
}

const electron = spawn(path.join(root, 'node_modules', '.bin', 'electron'), ['electron/smoke-main.js'], {
  cwd: root,
  stdio: 'inherit',
  env,
})
children.push(electron)
electron.on('exit', (code) => shutdown(code ?? 1))
