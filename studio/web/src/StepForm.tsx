import { useEffect, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { flushSync } from 'react-dom'
import { ArrowLeft, ArrowRight, Check } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Feedback } from './ui'
import './step-form.css'

export type FormStep = {
  id: string
  title: string
  content: ReactNode
  /** Keeps the person on this step, for example while data it depends on is loading. */
  blocked?: boolean
  /** Returns what is still missing when the fields' own validation cannot express it. */
  check?: () => string | undefined
}

/**
 * A form split into steps inside a Modal. Every step stays mounted, so its fields keep their state,
 * and each one is validated before the next opens and again before the form is submitted.
 */
export function StepForm({ steps, step, onStep, onSubmit, busy, submit, submitDisabled, footer }: {
  steps: FormStep[]
  /** Pass step and onStep together to keep the position outside the form. */
  step?: string
  onStep?: (id: string) => void
  onSubmit: (event: FormEvent<HTMLFormElement>) => void
  busy: boolean
  submit: ReactNode
  submitDisabled?: boolean
  footer?: ReactNode
}) {
  const [ownStep, setOwnStep] = useState<string>()
  const [problem, setProblem] = useState<string>()
  const form = useRef<HTMLFormElement>(null)
  const current = Math.max(0, steps.findIndex(item => item.id === (step ?? ownStep)))
  const last = current === steps.length - 1
  const shown = useRef(current)
  const panel = (index: number) => form.current?.querySelector<HTMLElement>(`[data-step="${steps[index].id}"]`)

  useEffect(() => {
    if (shown.current === current) return
    shown.current = current
    const target = form.current?.querySelector<HTMLElement>('[data-step]:not([hidden])')
    // A field that failed validation already has focus.
    if (!target?.contains(document.activeElement)) target?.focus()
    if (target) target.scrollTop = 0
  }, [current])

  function show(index: number) {
    setProblem(undefined)
    setOwnStep(steps[index].id)
    onStep?.(steps[index].id)
  }

  /** Opens the first incomplete step in the range and explains it. Returns whether the range is complete. */
  function complete(from: number, to: number) {
    for (let index = from; index < to; index++) {
      const invalid = [...panel(index)?.querySelectorAll<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>('input, select, textarea') ?? []]
        .find(field => !field.checkValidity())
      const missing = invalid ? undefined : steps[index].check?.()
      if (!invalid && !missing && !steps[index].blocked) continue
      if (index !== current) flushSync(() => show(index))
      setProblem(missing)
      if (invalid) {
        for (let details = invalid.closest('details'); details; details = details.parentElement?.closest('details') ?? null) details.open = true
        invalid.reportValidity()
      }
      return false
    }
    return true
  }

  function goTo(index: number) {
    if (index < current || complete(current, index)) show(index)
  }

  return <form ref={form} className="step-form" noValidate aria-busy={busy} onChange={() => setProblem(undefined)} onSubmit={event => {
    event.preventDefault()
    if (busy) return
    if (!last) goTo(current + 1)
    else if (!submitDisabled && complete(0, steps.length)) onSubmit(event)
  }}>
    {steps.length > 1 && <ol className="step-list" aria-label="Adımlar">
      {steps.map((item, index) => <li key={item.id} data-done={index < current || undefined}>
        <button type="button" aria-current={index === current ? 'step' : undefined} disabled={busy} onClick={() => goTo(index)}>
          <span className="step-number" aria-hidden="true">{index < current ? <Check size={13} /> : index + 1}</span>{item.title}
        </button>
      </li>)}
    </ol>}
    {steps.map((item, index) => <div key={item.id} className="step-panel" data-step={item.id} hidden={index !== current}
      role="group" aria-label={steps.length > 1 ? `Adım ${index + 1} / ${steps.length}: ${item.title}` : item.title} tabIndex={-1}>{item.content}</div>)}
    <div className="step-footer">
      {footer}
      <Feedback error={problem} />
      <div className="step-actions">
        {current > 0 && <Button type="button" variant="outline" disabled={busy} onClick={() => show(current - 1)}><ArrowLeft aria-hidden="true" /> Geri</Button>}
        {last ? <Button type="submit" disabled={busy || submitDisabled}>{submit}</Button>
          : <Button type="submit" disabled={busy || steps[current].blocked}>Devam <ArrowRight aria-hidden="true" /></Button>}
      </div>
    </div>
  </form>
}
