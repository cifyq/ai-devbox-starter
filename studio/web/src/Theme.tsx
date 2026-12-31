import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'
import { Moon, Sun } from 'lucide-react'
import { Button } from '@/components/ui/button'

type Theme = 'light' | 'dark'
const key = 'studio-theme'
const colorQuery = '(prefers-color-scheme: dark)'
const ThemeContext = createContext<{ theme: Theme; toggle: () => void } | null>(null)

function preference(value: string | null): Theme | undefined {
  return value === 'light' || value === 'dark' ? value : undefined
}

function readPreference() {
  try { return preference(localStorage.getItem(key)) } catch { return undefined }
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [choice, setChoice] = useState<Theme | undefined>(readPreference)
  const [system, setSystem] = useState<Theme>(() => matchMedia(colorQuery).matches ? 'dark' : 'light')
  const theme = choice ?? system

  useEffect(() => {
    const media = matchMedia(colorQuery)
    const syncSystem = () => setSystem(media.matches ? 'dark' : 'light')
    const syncPreference = (event: StorageEvent) => {
      if (event.key === key || event.key === null) setChoice(readPreference())
    }
    media.addEventListener('change', syncSystem)
    window.addEventListener('storage', syncPreference)
    return () => {
      media.removeEventListener('change', syncSystem)
      window.removeEventListener('storage', syncPreference)
    }
  }, [])

  useLayoutEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark')
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', theme === 'dark' ? '#0f0f11' : '#ffffff')
  }, [theme])

  const toggle = useCallback(() => {
    const next = theme === 'dark' ? 'light' : 'dark'
    try { localStorage.setItem(key, next) } catch { /* Persist only when storage is available. */ }
    setChoice(next)
  }, [theme])

  const value = useMemo(() => ({ theme, toggle }), [theme, toggle])
  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>
}

export function useTheme() {
  const context = useContext(ThemeContext)
  if (!context) throw new Error('ThemeProvider is required.')
  return context
}

export function ThemeToggle() {
  const { theme, toggle } = useTheme()
  const Icon = theme === 'dark' ? Moon : Sun
  return <Button type="button" variant="ghost" size="icon" className="theme-toggle" aria-label="Koyu tema"
    aria-pressed={theme === 'dark'} title={theme === 'dark' ? 'Açık temaya geç' : 'Koyu temaya geç'} onClick={toggle}>
    <Icon aria-hidden="true" />
  </Button>
}
