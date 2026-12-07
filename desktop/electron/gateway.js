'use strict'

// 拉起本地 gateway 子进程的公共逻辑：主进程与冒烟脚本共用。

const { spawn } = require('node:child_process')
const crypto = require('node:crypto')
const fs = require('node:fs')
const http = require('node:http')
const net = require('node:net')
const path = require('node:path')

const REPO_ROOT = path.resolve(__dirname, '..', '..')

function pickPython() {
  if (process.env.JIFY_PYTHON) return process.env.JIFY_PYTHON
  const venv = path.join(REPO_ROOT, '.venv', 'bin', 'python')
  if (fs.existsSync(venv)) return venv
  return 'python3'
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer()
    srv.unref()
    srv.on('error', reject)
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address()
      srv.close(() => resolve(port))
    })
  })
}

function ping(url) {
  return new Promise((resolve) => {
    const req = http.get(url, (res) => {
      res.resume()
      resolve(res.statusCode || 0)
    })
    req.on('error', () => resolve(0))
    req.setTimeout(1500, () => {
      req.destroy()
      resolve(0)
    })
  })
}

/**
 * 启动 gateway，返回 { baseUrl, token, child, output() }。
 * 端口随机、只监听回环地址；token 每次启动随机生成，经环境变量交给后端登记。
 */
async function startGateway({ onExit, onSpawn } = {}) {
  const port = await freePort()
  const token = crypto.randomBytes(32).toString('hex')

  let output = ''
  const child = spawn(
    pickPython(),
    ['-m', 'cli', 'gateway', '--host', '127.0.0.1', '--port', String(port)],
    {
      cwd: REPO_ROOT,
      env: {
        ...process.env,
        JIFY_DESKTOP_TOKEN: token,
        PYTHONUNBUFFERED: '1',
        TERM: 'dumb',
        NO_COLOR: '1',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    },
  )

  // 立刻回传子进程句柄：从 spawn 到端口探测通过之间还有一两秒，这期间用户
  // 关窗口的话，调用方若不认识这个刚起的子进程，它就成孤儿继续占着端口。
  if (onSpawn) onSpawn(child)

  const tail = (buf) => {
    output = (output + buf.toString()).slice(-4000)
  }
  child.stdout.on('data', tail)
  child.stderr.on('data', tail)

  let exited = false
  child.on('exit', (code, signal) => {
    exited = true
    if (onExit) onExit(code, signal, output)
  })

  const baseUrl = `http://127.0.0.1:${port}`
  const deadline = Date.now() + 90_000
  while (Date.now() < deadline) {
    if (exited) throw new Error(`gateway 启动失败：\n${output.slice(-1200)}`)
    if ((await ping(`${baseUrl}/`)) === 200) {
      return { baseUrl, token, child, output: () => output }
    }
    await new Promise((r) => setTimeout(r, 300))
  }
  child.kill('SIGKILL')
  throw new Error(`gateway 启动超时（90s）：\n${output.slice(-1200)}`)
}

function stopGateway(handle) {
  if (!handle) return
  const { child } = handle
  // 判断进程是否存活不能用 child.killed：它在 kill() 调用时就置 true，
  // 只表示信号已发出，不表示进程已退出。用它当条件会让 SIGKILL 永不触发，
  // 退出时需要写会话库、收尾较慢的 gateway 就会一直不退出。
  const alive = () => child.exitCode === null && child.signalCode === null
  if (!alive()) return
  child.kill('SIGTERM')
  setTimeout(() => {
    if (alive()) child.kill('SIGKILL')
  }, 4000).unref()
}

module.exports = { REPO_ROOT, startGateway, stopGateway }
