// 开发模式（electron .）下，macOS Dock 悬停名与菜单栏名取自
// node_modules/electron/dist/Electron.app 的 Info.plist，默认值为 Electron。
// 本脚本把 CFBundleDisplayName / CFBundleName 改为 Jify，并挂到 postinstall，
// 重装依赖后自动重写。plist 变更由 LaunchServices 感知，下次启动即生效，
// 无需额外注册。仅 macOS 需要。
import { execFileSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

if (process.platform !== 'darwin') process.exit(0)

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)))
const plist = path.join(root, 'node_modules', 'electron', 'dist', 'Electron.app', 'Contents', 'Info.plist')
if (!existsSync(plist)) process.exit(0)

execFileSync('/usr/libexec/PlistBuddy', [
  '-c', 'Set :CFBundleDisplayName Jify',
  '-c', 'Set :CFBundleName Jify',
  plist,
], { stdio: 'inherit' })
