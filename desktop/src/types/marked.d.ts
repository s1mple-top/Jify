// marked 4.x 自身不带类型，且 @types/marked 已停止维护。
// 这里只声明本项目用到的那部分 API，够用且不引入额外依赖。
declare module 'marked' {
  export class Renderer {
    code(code: string, infostring?: string, escaped?: boolean): string
    link(href: string, title?: string | null, text?: string): string
  }

  export interface MarkedOptions {
    gfm?: boolean
    breaks?: boolean
    renderer?: Renderer
  }

  export function parse(src: string, options?: MarkedOptions): string
  export function setOptions(options: MarkedOptions): void
  export const marked: {
    parse(src: string, options?: MarkedOptions): string
    setOptions(options: MarkedOptions): void
    Renderer: typeof Renderer
  }
}
