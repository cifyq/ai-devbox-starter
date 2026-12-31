import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { AlertCircle, Check, LoaderCircle, Workflow, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogClose, DialogContent, DialogTitle } from '@/components/ui/dialog'
import { isInsideOpenSelect } from '@/lib/utils'
import { message, request } from './api'

export function useResource<T>(path: string | null, scope?: string) {
  const [state, setState] = useState<{ path: string; scope?: string; version: number; value?: T; error?: string }>()
  const [version, setVersion] = useState(0)
  const pending = useRef<AbortController | undefined>(undefined)
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    pending.current = controller
    request<T>(path, 'GET', undefined, controller.signal)
      .then(value => { if (!controller.signal.aborted) setState({ path, scope, version, value }) })
      .catch(error => {
        if (!controller.signal.aborted) setState({ path, scope, version, error: message(error) })
      })
    return () => controller.abort()
  }, [path, scope, version])
  const current = state?.path === path && state.scope === scope ? state : undefined
  return {
    value: current?.value,
    error: current?.error,
    pending: path !== null && current?.version !== version,
    reload: () => setVersion(previous => previous + 1),
    replace: (value: T) => {
      if (!path) return
      pending.current?.abort()
      setState({ path, scope, version, value })
    },
  }
}

export function useAction() {
  const [state, setState] = useState<{ busy: boolean; error?: string; success?: string }>({ busy: false })
  async function act(action: () => Promise<void>, success?: string) {
    setState({ busy: true })
    try {
      await action()
      setState({ busy: false, success })
    } catch (error) {
      setState({ busy: false, error: message(error) })
    }
  }
  return { ...state, act }
}

export function Brand() {
  return <div className="brand"><span className="brand-mark"><Workflow size={19} strokeWidth={2.15} aria-hidden="true" /></span><span className="brand-name">Devbox <strong>Studio</strong></span></div>
}

export function Feedback({ error, success, onRetry, retrying }: {
  error?: string; success?: string; onRetry?: () => void; retrying?: boolean
}) {
  if (error) return <div className="feedback error">
    <p role="alert"><AlertCircle size={17} aria-hidden="true" />{error}</p>
    {onRetry && <Button type="button" variant="outline" size="sm" onClick={onRetry} disabled={retrying}>
      {retrying ? 'Yükleniyor…' : 'Tekrar dene'}
    </Button>}
  </div>
  if (success) return <p className="feedback success" role="status"><Check size={17} aria-hidden="true" />{success}</p>
  return null
}

export function Loading({ label = 'Yükleniyor…' }: { label?: string }) {
  return <div className="loading" role="status"><LoaderCircle size={18} aria-hidden="true" /> {label}</div>
}

export function Empty({ icon, title, children, action }: { icon: ReactNode; title: string; children?: ReactNode; action?: ReactNode }) {
  return <section className="empty-state">
    <span className="empty-icon" aria-hidden="true">{icon}</span>
    <h2>{title}</h2>
    {children && <p>{children}</p>}
    {action && <div className="empty-actions">{action}</div>}
  </section>
}

export function PageTitle({ title, detail, action }: { title: string; detail?: string; action?: ReactNode }) {
  return <header className="page-title">
    <div className="page-title-copy"><h1>{title}</h1>{detail && <p>{detail}</p>}</div>
    {action && <div className="page-title-actions">{action}</div>}
  </header>
}

export function CompactSelectValue({ children }: { children: string }) {
  if (!CSS.supports('(appearance: base-select) and selector(::picker(select))')) return null
  return <button type="button" className="select-current-value">{children}</button>
}

export function Modal({ title, onClose, children, canClose = true, wide }: { title: string; onClose: () => void; children: ReactNode; canClose?: boolean; wide?: boolean }) {
  const [returnFocus] = useState(() => document.activeElement)
  const content = useRef<HTMLDivElement>(null)
  useEffect(() => {
    function keepPickerEscape(event: KeyboardEvent) {
      if (event.key === 'Escape' && event.target instanceof Node && content.current?.contains(event.target) && isInsideOpenSelect(event.target)) {
        // Let the browser dismiss the picker before Radix's document listener can dismiss the dialog.
        event.stopPropagation()
      }
    }
    window.addEventListener('keydown', keepPickerEscape, true)
    return () => window.removeEventListener('keydown', keepPickerEscape, true)
  }, [])
  return <Dialog open onOpenChange={open => { if (!open && canClose) onClose() }}>
    <DialogContent ref={content} className={`studio-dialog bg-card${wide ? ' sm:max-w-2xl' : ''}`} aria-describedby={undefined} showCloseButton={false}
      onInteractOutside={event => event.preventDefault()}
      onEscapeKeyDown={event => { if (!canClose) event.preventDefault() }}
      onCloseAutoFocus={event => {
        event.preventDefault()
        if (returnFocus instanceof HTMLElement && returnFocus.isConnected) returnFocus.focus({ preventScroll: true })
      }}>
      <DialogTitle className="studio-dialog-title">{title}</DialogTitle>
      <DialogClose asChild><Button type="button" variant="ghost" size="icon" className="absolute right-3 top-3" aria-label="Pencereyi kapat" disabled={!canClose}><X aria-hidden="true" /></Button></DialogClose>
      {children}
    </DialogContent>
  </Dialog>
}
