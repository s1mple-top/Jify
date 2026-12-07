import { createContext, useContext } from 'react'
import { detectLang, translate, type Lang } from './i18n'

export interface I18n {
  lang: Lang
  /** t('seal.approve') 或 t('status.tool', {name: 'exec'}) */
  t: (key: string, vars?: Record<string, string | number>) => string
}

export const I18nContext = createContext<I18n>({
  lang: detectLang(),
  t: (key, vars) => translate(detectLang(), key, vars),
})

export function useI18n(): I18n {
  return useContext(I18nContext)
}
