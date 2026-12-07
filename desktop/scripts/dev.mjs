// dev 启动器：先启动 Vite，就绪后再启动 Electron，任一退出则一并收尾。
// 只使用 node 内置模块，不引入 concurrently / wait-on / cross-env。

import { spawn } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.resolve(here, '..')
const bin = (name) => path.join(root, 'node_modules', '.bin', name)
const PORT = 5173
const devUrl = `http://localhost:${PORT}`

let electron = null
let vite = null

function shutdown(code) {
  if (electron && !electron.killed) electron.kill('SIGTERM')
  if (vite && !vite.killed) vite.kill('SIGTERM')
  process.exit(code)
}

vite = spawn(bin('vite'), ['--port', String(PORT), '--strictPort'], {
  cwd: root,
  stdio: ['ignore', 'pipe', 'pipe'],
})
vite.stderr.on('data', (b) => process.stderr.write(b))

vite.stdout.on('data', (buf) => {
  process.stdout.write(buf)
  if (electron || !buf.toString().includes('Local:')) return

  electron = spawn(bin('electron'), ['.'], {
    cwd: root,
    stdio: 'inherit',
    env: { ...process.env, VITE_DEV_SERVER_URL: devUrl },
  })
  electron.on('exit', (code) => shutdown(code ?? 0))
})

vite.on('exit', (code) => {
  if (!electron) shutdown(code ?? 1)
})
