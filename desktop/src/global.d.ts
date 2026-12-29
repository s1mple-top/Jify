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
    /** 导出对话为 Markdown：主进程弹保存对话框并写文件，返回保存路径或 null（用户取消） */
    saveMarkdown?: (filename: string, content: string) => Promise<string | null>
    /** 拖拽文件的本机原路径；拿不到时返回空串（粘贴/无路径来源） */
    getPathForFile?: (file: File) => string
  }
}
