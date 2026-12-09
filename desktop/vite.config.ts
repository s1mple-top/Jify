import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 生产构建收紧后的 CSP：去掉 dev 专用的 Vite 来源，并移除 script-src 的
// 'unsafe-inline' —— dev 下 React Refresh 需要内联 preamble，产物里没有内联脚本。
// style-src 的 'unsafe-inline' 保留：内联样式是常态，去掉会打散现有布局写法。
const PROD_CSP = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "connect-src 'self' ws://127.0.0.1:* http://127.0.0.1:*",
].join('; ')

// 打包后由 Electron 以 file:// 载入 dist/index.html，故 base 必须为相对路径
export default defineConfig({
  base: './',
  plugins: [
    react(),
    {
      name: 'jify-csp-prod',
      apply: 'build',
      transformIndexHtml: {
        order: 'post',
        handler(html: string) {
          return html.replace(
            /<meta http-equiv="Content-Security-Policy"[\s\S]*?\/>/,
            `<meta http-equiv="Content-Security-Policy" content="${PROD_CSP}" />`,
          )
        },
      },
    },
  ],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
})
