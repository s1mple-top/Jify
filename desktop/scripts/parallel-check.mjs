// 真实模型并行会话验证：用真实模型接口跑两个会话同时作业。
//   JIFY_TEST_KEY=... node scripts/parallel-check.mjs
// 配置写进临时 HOME，api_key 只从环境变量读，不落仓库。

import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

for (const stream of [process.stdout, process.stderr]) {
  stream.on('error', () => {})
}

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.resolve(here, '..')

const key = process.env.JIFY_TEST_KEY
if (!key) {
  process.stderr.write('缺少 JIFY_TEST_KEY\n')
  process.exit(2)
}

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'jify-parallel-'))
fs.mkdirSync(path.join(home, '.jify'), { recursive: true })
fs.writeFileSync(
  path.join(home, '.jify', 'config.yaml'),
  [
    'models:',
    '  - name: deepseek-flash',
    '    provider: anthropic',
    '    model: deepseek-flash',
    '    base_url: https://api.deepseek.com/anthropic',
    `    api_key: "${key}"`,
    '',
  ].join('\n'),
  { mode: 0o600 },
)

// 清掉上一轮的落盘产物，避免误判
for (const f of ['/tmp/jify-par-A.txt', '/tmp/jify-par-B.txt']) {
  try {
    fs.unlinkSync(f)
  } catch {}
}

process.stdout.write(`[parallel] 隔离 HOME=${home}\n`)

const electron = spawn(
  path.join(root, 'node_modules', '.bin', 'electron'),
  ['electron/parallel-check.js'],
  { cwd: root, stdio: 'inherit', env: { ...process.env, HOME: home } },
)
electron.on('exit', (code) => process.exit(code ?? 1))
