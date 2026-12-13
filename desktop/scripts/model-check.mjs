// 空状态选模型验证：拉起记录 model 的假模型 + 隔离 HOME 的 gateway。
//   node scripts/model-check.mjs

import { spawn } from 'node:child_process'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

for (const stream of [process.stdout, process.stderr]) {
  stream.on('error', () => {})
}

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.resolve(here, '..')
const repo = path.resolve(root, '..')
const python = process.env.JIFY_PYTHON || path.join(repo, '.venv', 'bin', 'python')

const children = []
const LOG = path.join(os.tmpdir(), `jify-model-log-${process.pid}.txt`)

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

const mockPort = await freePort()
const home = fs.mkdtempSync(path.join(os.tmpdir(), 'jify-model-'))
fs.mkdirSync(path.join(home, '.jify'), { recursive: true })
fs.writeFileSync(
  path.join(home, '.jify', 'config.yaml'),
  [
    'models:',
    '  - name: alpha-model',
    '    provider: openai',
    '    model: alpha-model',
    `    base_url: http://127.0.0.1:${mockPort}/v1`,
    '    api_key: test',
    '  - name: beta-model',
    '    provider: openai',
    '    model: beta-model',
    `    base_url: http://127.0.0.1:${mockPort}/v1`,
    '    api_key: test',
    '',
  ].join('\n'),
)

const mock = spawn(python, [path.join(root, 'tests', 'mock_model_ids.py')], {
  cwd: root,
  stdio: 'inherit',
  env: { ...process.env, MOCK_PORT: String(mockPort), MODEL_LOG: LOG },
})
children.push(mock)
await waitPort(mockPort)

process.stdout.write(`[model] 假模型 ${mockPort}，隔离 HOME=${home}\n`)

const electron = spawn(
  path.join(root, 'node_modules', '.bin', 'electron'),
  ['electron/model-check.js'],
  { cwd: root, stdio: 'inherit', env: { ...process.env, HOME: home, MODEL_LOG: LOG } },
)
children.push(electron)
electron.on('exit', (code) => shutdown(code ?? 1))
