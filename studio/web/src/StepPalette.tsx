import { useEffect, useRef, useState } from 'react'
import type { KeyboardEvent, MouseEventHandler } from 'react'
import { Plus, Search, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { isInsideOpenSelect } from '@/lib/utils'
import { isPullRequestSearch, matchesSearch, searchTerms, serviceActionMatches } from './actionSearch'
import type { GraphEdge, NodeType } from './api'
import { branchName } from './canvasModel'
import type { Placement, StepChoice } from './canvasModel'
import { nodeCatalog, providerNames } from './catalog'
import type { LifecycleAction } from './LifecycleActions'

const groups = [
  { label: 'Başlangıç ve karar', types: ['trigger', 'condition', 'approval', 'join', 'subflow'] },
  { label: 'Ajanlar', types: ['council', 'coder', 'reviewer', 'staff', 'agent'] },
  { label: 'Veri ve teslimat', types: ['transform', 'http', 'test', 'deliver', 'action'] },
] satisfies { label: string; types: NodeType[] }[]

interface StepPaletteProps {
  hasTrigger: boolean
  actions: LifecycleAction[]
  placement?: Placement
  onPlace: (choice: StepChoice, when?: GraphEdge['when']) => void
  onClose: () => void
}

export function StepPalette({ hasTrigger, actions, placement, onPlace, onClose }: StepPaletteProps) {
  const [query, setQuery] = useState('')
  const [when, setWhen] = useState(placement?.when)
  const search = useRef<HTMLInputElement>(null)
  const results = useRef<HTMLDivElement>(null)

  useEffect(() => search.current?.focus({ preventScroll: true }), [])

  const terms = searchTerms(query)
  const deliveryIntent = isPullRequestSearch(terms)
  const available = groups.map(group => ({
    label: group.label,
    choices: group.types.filter(type => {
      if (type === 'trigger' && (hasTrigger || placement)) return false
      if (type === 'action' && !actions.length) return false
      if (type === 'deliver' && deliveryIntent) return true
      const item = nodeCatalog[type]
      const keywords = type === 'deliver' ? 'pr pull request' : ''
      return matchesSearch(terms, `${item.title} ${item.detail} ${type} ${keywords}`)
    }).map((type): StepChoice => ({ type })),
  })).filter(group => group.choices.length)
  const concrete = { label: 'Servis eylemleri', choices: serviceActionMatches(actions, terms).map(({ action, provider }): StepChoice => ({ type: 'action', action, provider })) }
  const sections = [...available]
  if (concrete.choices.length) {
    if (terms.length && !deliveryIntent) sections.unshift(concrete)
    else sections.push(concrete)
  }

  function keyNavigate(event: KeyboardEvent<HTMLDialogElement>) {
    if (event.key === 'Escape') {
      if (isInsideOpenSelect(event.target)) return
      event.preventDefault()
      event.stopPropagation()
      onClose()
    } else if (event.target === search.current && event.key === 'Enter') {
      const first = sections[0]?.choices[0]
      if (!first || event.nativeEvent.isComposing) return
      event.preventDefault()
      onPlace(first, when)
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      const options = Array.from(results.current?.querySelectorAll('button') ?? [])
      const index = event.target instanceof HTMLButtonElement ? options.indexOf(event.target) : -1
      if (index === -1 && event.target !== search.current) return
      if (!options.length) return
      event.preventDefault()
      if (event.key === 'ArrowUp' && index === 0) {
        search.current?.focus()
        return
      }
      const next = index === -1
        ? (event.key === 'ArrowDown' ? 0 : options.length - 1)
        : Math.min(index + (event.key === 'ArrowDown' ? 1 : -1), options.length - 1)
      options[next]?.focus()
    }
  }

  return <dialog open className="step-palette" id="step-palette" aria-label="Adım türleri" onKeyDown={keyNavigate}>
    <header className="step-palette-heading">
      <div><strong>Adım ekle</strong>{placement && <p>{placement.source.label || nodeCatalog[placement.source.type].title} adımından sonra</p>}</div>
      <Button variant="ghost" size="icon" type="button" onClick={onClose} aria-label="Adım menüsünü kapat"><X aria-hidden="true" /></Button>
    </header>
    {placement && when && <label className="palette-branch">Çıkış dalı<select value={when} onChange={event => setWhen(event.target.value === 'false' ? 'false' : 'true')}>
      <option value="true">{branchName(placement.source.type, 'true')}</option>
      <option value="false">{branchName(placement.source.type, 'false')}</option>
    </select></label>}
    <label className="step-palette-search">
      <Search size={16} aria-hidden="true" />
      <span className="sr-only">Adım ara</span>
      <Input type="search" ref={search} value={query} onChange={event => setQuery(event.target.value)} placeholder="Adım, servis veya eylem ara…" aria-controls="step-palette-results" />
    </label>
    <div className="step-palette-results" id="step-palette-results" ref={results}>
      {sections.length === 0 && <p className="palette-empty" role="status">Aramana uyan adım bulunamadı.</p>}
      {sections.map(group => <section key={group.label} className="palette-group">
        <h3>{group.label}</h3>
        {group.choices.map(choice => {
          const { type, action, provider } = choice
          const item = nodeCatalog[type]
          const title = action ? `${provider ? `${providerNames[provider] ?? provider} · ` : ''}${action.label}` : item.title
          const detail = type === 'deliver' ? `${item.detail} (PR)` : action?.description ?? item.detail
          return <button key={action ? `${action.id}:${action.version}:${provider ?? ''}` : type} type="button" draggable={!placement} onDragStart={event => {
            event.dataTransfer.setData('application/devbox-node', type)
            if (action) event.dataTransfer.setData('application/devbox-action', JSON.stringify({ id: action.id, version: action.version, provider }))
            event.dataTransfer.effectAllowed = 'move'
          }} onClick={() => onPlace(choice, when)}>
            <span className={`node-icon ${item.tone}`}><item.icon size={17} aria-hidden="true" /></span>
            <span><strong>{title}</strong><small>{detail}</small></span>
          </button>
        })}
      </section>)}
    </div>
  </dialog>
}

export function PaletteButton({ open, onClick }: { open: boolean; onClick: MouseEventHandler<HTMLButtonElement> }) {
  return <Button type="button" className="palette-button" aria-expanded={open} aria-controls={open ? 'step-palette' : undefined} onClick={onClick}>
    <Plus aria-hidden="true" /> Adım ekle
  </Button>
}
