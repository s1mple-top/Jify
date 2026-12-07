import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 打包后由 Electron 以 file:// 载入 dist/index.html，故 base 必须为相对路径
export default defineConfig({
  base: './',
  plugins: [react()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
})
