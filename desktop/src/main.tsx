import React from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { applyTheme, detectTheme } from './lib/theme'
import './styles.css'

// 主题必须在首次渲染前落到 <html> 上：晚一拍就是一次暖白闪烁。
applyTheme(detectTheme())

createRoot(document.getElementById('root') as HTMLElement).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
)
