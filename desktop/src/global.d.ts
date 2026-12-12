/// <reference types="vite/client" />

interface JifyBootstrap {
  baseUrl: string
  token: string
  platform: NodeJS.Platform
}

interface Window {
  jify?: {
    bootstrap: () => Promise<JifyBootstrap>
    /** 把主题同步给主进程（窗口底色与原生控件外观），不关心结果 */
    setTheme?: (theme: string) => void
  }
}
