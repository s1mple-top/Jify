/**
 * 斜杠命令表。name 是协议，不翻译；label 走 i18n 的 cmd.<name>.label。
 *
 * 只收录桌面端能真正执行的命令。命令一旦被识别就不会发给模型，
 * 所以后端不支持的（/approve、/back、/exit）不列出，
 * 避免用户以为已经生效。未知命令会明确回执，不会当作普通提问送出。
 */

export interface SlashCommand {
  name: string
  /** 是否需要参数（决定补全后是否补一个空格） */
  arg?: 'model' | 'session' | 'none'
  run: 'clear' | 'new' | 'model' | 'resume' | 'sessions' | 'skill' | 'help' | 'prompt' | 'reload'
}

export const SLASH_COMMANDS: SlashCommand[] = [
  { name: 'help', arg: 'none', run: 'help' },
  { name: 'clear', arg: 'none', run: 'clear' },
  { name: 'new', arg: 'none', run: 'new' },
  { name: 'model', arg: 'model', run: 'model' },
  { name: 'sessions', arg: 'none', run: 'sessions' },
  { name: 'resume', arg: 'session', run: 'resume' },
  { name: 'skill', arg: 'none', run: 'skill' },
  { name: 'refresh_config', arg: 'none', run: 'reload' },
  { name: 'jify', arg: 'none', run: 'prompt' },
  { name: 'learn', arg: 'none', run: 'prompt' },
]

/** 命令触发时要发给模型的原话（与 CLI 的 /jify、/learn 保持一致） */
export const PROMPT_COMMANDS: Record<string, string> = {
  jify: '浏览当前目录下的项目，了解下整体的架构，把最终的理解生成Jify.md写在当前目录下',
  learn: '请对本次会话进行学习评估，把可复用的经验沉淀为 skill。',
}

/**
 * 解析输入框内容是否处于命令补全状态。
 * 只有以 / 开头且尚未输入空格才算；有空格说明在填参数，不应再弹列表。
 */
export function matchCommands(text: string): SlashCommand[] {
  if (!text.startsWith('/') || text.includes(' ') || text.includes('\n')) return []
  const prefix = text.slice(1).toLowerCase()
  return SLASH_COMMANDS.filter((c) => c.name.startsWith(prefix))
}
