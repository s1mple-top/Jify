'use strict'

const { contextBridge, ipcRenderer, webUtils } = require('electron')

// 渲染进程需要的全部主进程能力：后端地址与 token、主题同步，其余一律不经由
// preload 暴露
contextBridge.exposeInMainWorld('jify', {
  bootstrap: () => ipcRenderer.invoke('jify:bootstrap'),
  // 主题决定窗口底色与原生控件（下拉菜单、滚动条）的外观，必须由主进程接手，
  // 否则暗色主题下每次启动都会先闪一下纸色，原生下拉也停在白底。
  // 主进程没注册这个通道时（如冒烟壳）静默失败，不影响渲染层换主题。
  setTheme: (theme) => ipcRenderer.invoke('jify:theme', theme).catch(() => {}),
  // 导出对话为 Markdown：主进程弹原生保存对话框并落盘，返回路径或 null（取消）
  saveMarkdown: (filename, content) => ipcRenderer.invoke('jify:save-markdown', filename, content),
  // 拖拽文件的原路径：新版 Electron 渲染层拿不到 File.path，只有 preload 的
  // webUtils 能解。拿不到（粘贴、无路径拖拽）返回空串，调用方走落盘兜底
  getPathForFile: (file) => webUtils.getPathForFile(file),
})
