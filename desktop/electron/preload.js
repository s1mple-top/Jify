'use strict'

const { contextBridge, ipcRenderer } = require('electron')

// 渲染进程需要的全部主进程能力：只有后端地址与 token，其余一律不经由 preload 暴露
contextBridge.exposeInMainWorld('jify', {
  bootstrap: () => ipcRenderer.invoke('jify:bootstrap'),
})
