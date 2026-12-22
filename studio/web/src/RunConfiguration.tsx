import { useId, useState } from 'react'
import { Play } from 'lucide-react'
import { gitDeliveryProvider, sameGitRepository } from '@/lib/workflow-source'
import type { Bindings, Project, Source } from './api'
import { projectPath, request } from './api'
import type { ConnectionDefaultsValue } from './ConnectionDefaults'
import { missingGrantMessage } from './run-setup'
import type { describeRun } from './run-setup'
import { Feedback, useAction } from './ui'
import './run-configuration.css'

interface ConfigurationProps {
  setup: ReturnType<typeof describeRun>
  project: Project
  busy: boolean
  onChange: (alias: string, id: string) => void
  onConnections?: () => void
  onSettings?: () => void
  onResources?: () => void
  onWorkflow?: (nodeId?: string) => void
}

function matchesProjectRepository(source: Source, projectSource: Source) {
  const provider = gitDeliveryProvider(source)
  if (!provider || provider !== gitDeliveryProvider(projectSource)) return false
  if (provider === 'github') return sameGitRepository(source, projectSource)
  try {
    // Azure repository names can end in .git, which is part of their identity.
    const left = decodeURIComponent(new URL(source.location).pathname).replace(/\/$/, '').toLowerCase()
    const right = decodeURIComponent(new URL(projectSource.location).pathname).replace(/\/$/, '').toLowerCase()
    return left === right
  } catch {
    return false
  }
}

export function RunConfiguration({ setup, project, busy, onChange, onConnections,
  onSettings, onResources, onWorkflow }: ConfigurationProps) {
  const [open, setOpen] = useState(false)
  const [remembered, setRemembered] = useState<Bindings>({})
  const defaultsAction = useAction()
  const settingsId = useId()
  const { source, repository, agents, delivery, choices, sourceMissing, usesRepository, grants, blocked } = setup
  const missing = choices.filter(field => field.missing)
  const checkoutGrant = grants.find(grant => grant.purpose === 'checkout')
  const missingGrants = grants.filter(grant => grant.purpose === 'pull-request')
  if (checkoutGrant) missingGrants.unshift(checkoutGrant)
  const workflowSettings = usesRepository && onWorkflow
  const repoFix = workflowSettings || onSettings
  const repoSettings = usesRepository && onSettings
  const grantSettings = usesRepository && source.kind === 'git' && onResources
  const editable = choices.length > 0 || workflowSettings || repoSettings || grantSettings
  const sameRepo = matchesProjectRepository(source, project.source)

  function remember(purpose: string, id: string, git: boolean) {
    void defaultsAction.act(async () => {
      const saved = await request<ConnectionDefaultsValue>(projectPath(project.id, '/connection-defaults'), 'PATCH', {
        scope: 'personal', bindings: { [purpose]: id }, expectedSourceLocation: git ? project.source.location : undefined,
      })
      setRemembered(saved.personal)
    }, 'Kişisel varsayılan kaydedildi.')
  }

  return <>
    {blocked && <div className="run-configuration-problems">
      {sourceMissing && <>
        <Feedback error="Çekme isteği teslimatı için bir Git deposu bağlayın." />
        {repoFix && <button type="button" className="text-button" onClick={() => repoFix()}>
          {workflowSettings ? 'Akış deposunu düzenle' : 'Proje ayarlarını aç'}
        </button>}
      </>}
      {missingGrants.map(grant =>
        <div key={`${grant.purpose}:${grant.nodeId}`}>
          <Feedback error={missingGrantMessage(grant.purpose)} />
          {onWorkflow && <button type="button" className="text-button" onClick={() => onWorkflow(grant.purpose === 'pull-request' ? grant.nodeId : undefined)}>
            {grant.purpose === 'checkout' ? 'Akış deposunu düzenle' : 'Teslimat adımını düzenle'}
          </button>}
        </div>)}
      {missing.length > 0 && <>
        <Feedback error={`Başlatmak için bağlantı seçin: ${missing.map(item => item.label).join(', ')}.`} />
        {onConnections && missing.some(item => !item.options?.length) && <button type="button" className="text-button" onClick={onConnections}>Bağlantıları aç</button>}
      </>}
    </div>}
    <div className="run-configuration">
      <div className="run-configuration-overview">
        <span className="run-configuration-summary" role="group" aria-label="Çalıştırma özeti">
          <span><span className="sr-only">Depo </span>{repository}</span>
          <span aria-hidden="true"> · </span>
          <span><span className="sr-only">Ajanlar </span>{agents}</span>
          <span aria-hidden="true"> · </span>
          <span><span className="sr-only">Teslimat </span>{delivery}</span>
        </span>
        {editable && <button type="button" className="text-button run-configuration-toggle" aria-expanded={open} aria-controls={settingsId}
          onClick={() => setOpen(!open)}>Değiştir</button>}
      </div>
      {editable && <div id={settingsId} hidden={!open} className="run-configuration-settings">
        {open && <>
          {(workflowSettings || repoSettings || grantSettings) && <div className="button-row">
            {workflowSettings && !sourceMissing && !checkoutGrant &&
              <button type="button" className="button secondary" onClick={() => workflowSettings()}>Akış deposunu düzenle</button>}
            {repoSettings && <button type="button" className="text-button" onClick={repoSettings}>Proje ayarlarını aç</button>}
            {grantSettings && <button type="button" className="text-button" onClick={grantSettings}>Depo izinlerini aç</button>}
          </div>}
          {choices.map(field => <ConnectionChoice key={field.alias} field={field} busy={busy || defaultsAction.busy}
            remembered={field.purpose ? remembered[field.purpose] : undefined}
            onRemember={field.use === 'agent' || sameRepo ? (purpose, id) => remember(purpose, id, field.use !== 'agent') : undefined}
            onChange={id => onChange(field.alias, id)} />)}
          <Feedback error={defaultsAction.error} success={defaultsAction.success} />
        </>}
      </div>}
      <button type="submit" className="button primary run-configuration-submit" disabled={busy || blocked}>
        <Play size={16} aria-hidden="true" /> {busy ? 'Başlatılıyor…' : 'Çalıştır'}
      </button>
    </div>
  </>
}

interface ChoiceProps {
  field: ReturnType<typeof describeRun>['choices'][number]
  busy: boolean
  remembered?: string
  onChange: (id: string) => void
  onRemember?: (purpose: string, id: string) => void
}

function ConnectionChoice({ field, busy, remembered, onChange, onRemember }: ChoiceProps) {
  const { value, inherited, purpose, options } = field
  const selected = options?.find(connection => connection.id === value)
  return <div className="run-configuration-choice">
    <label>{field.label}<select value={value} aria-invalid={field.missing || undefined} disabled={busy || !options}
      onChange={event => onChange(event.target.value)}>
      <option value="" disabled={field.required || Boolean(inherited)}>{field.required ? 'Bağlantı seçin' : 'Akışın varsayılanını kullan'}</option>
      {value && !selected && <option value={value} disabled>{options ? 'Erişilemeyen bağlantı' : 'Bağlantı yükleniyor…'}</option>}
      {options?.map(connection => <option value={connection.id} key={connection.id}>
        {connection.name} · {connection.scope === 'project' ? 'Proje' : 'Kişisel'}
      </option>)}
    </select></label>
    {onRemember && purpose && selected && <button type="button" className="text-button" disabled={busy || remembered === selected.id}
      onClick={() => onRemember(purpose, selected.id)}>Kişisel varsayılan yap</button>}
  </div>
}
