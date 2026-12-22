import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { gitDeliveryProvider } from '@/lib/workflow-source'
import type { Bindings, Connection, Project } from './api'
import { ApiError, projectPath, request } from './api'
import { repositoryLabel } from './RepositoryGrants'
import { Feedback, Loading, useAction, useResource } from './ui'

export interface ConnectionDefaultsValue {
  personal: Bindings
  shared: Bindings
}

const purposes = [
  ['codex', 'Codex', 'codex'], ['claude', 'Claude Code', 'claude'], ['copilot', 'GitHub Copilot', 'copilot'],
  ['github-read', 'GitHub depo okuma', 'github'], ['github-write', 'GitHub çekme isteği yazma', 'github'],
  ['azure-devops-read', 'Azure DevOps depo okuma', 'azure-devops'], ['azure-devops-write', 'Azure DevOps çekme isteği yazma', 'azure-devops'],
] as const

type DefaultsProps = { project: Project; connections: Connection[] }

export function ConnectionDefaults(props: DefaultsProps) {
  const { id, role, source } = props.project
  return <DefaultsForm key={JSON.stringify([id, role, source.kind, source.location])} {...props} />
}

function DefaultsForm({ project, connections }: DefaultsProps) {
  const path = projectPath(project.id, '/connection-defaults')
  const defaults = useResource<ConnectionDefaultsValue>(path)
  const [scope, setScope] = useState<'personal' | 'project'>('personal')
  const [edits, setEdits] = useState<Bindings>({})
  const [sourceChanged, setSourceChanged] = useState(false)
  const action = useAction()
  const saved = (scope === 'project' ? defaults.value?.shared : defaults.value?.personal) ?? {}
  const changes = Object.entries(edits)
  const repoProvider = gitDeliveryProvider(project.source)
  const busy = action.busy || defaults.pending || sourceChanged
  return <section className="panel" aria-labelledby="connection-defaults">
    <h2 id="connection-defaults">Varsayılan bağlantılar</h2>
    <p className="muted">Ajan varsayılanları yeni akışlarda ve bağlantısı eşlenmemiş mevcut akışların sonraki çalıştırmalarında kullanılır.
      Depo anahtarları yeni akışlar içindir. Kişisel seçimler kendi çalıştırmalarınıza uygulanır.</p>
    {repoProvider && <p className="muted wrap-anywhere">Depo anahtarları <strong>{repositoryLabel(project.source)}</strong> için kaydedilir.</p>}
    {defaults.pending && <Loading />}
    <Feedback error={defaults.error} />
    {defaults.value?.personal && defaults.value?.shared && <form onSubmit={event => {
      event.preventDefault()
      if (busy || !changes.length) return
      void action.act(async () => {
        const bindings = Object.fromEntries(changes.filter(([, connectionId]) => connectionId))
        const clearPurposes = changes.filter(([, connectionId]) => !connectionId).map(([purpose]) => purpose)
        const modifiesRepository = repoProvider && changes.some(([purpose]) => purpose.startsWith(`${repoProvider}-`))
        try {
          const updated = await request<ConnectionDefaultsValue>(path, 'PATCH', {
            scope, bindings, clearPurposes: clearPurposes.length ? clearPurposes : undefined,
            expectedSourceLocation: modifiesRepository ? project.source.location : undefined,
          })
          defaults.replace(updated)
          setEdits({})
        } catch (failure) {
          if (modifiesRepository && failure instanceof ApiError && failure.status === 409) {
            setSourceChanged(true)
            throw new Error('Proje deposu değişti. Güncel depoyu görmek için sayfayı yenileyin.')
          }
          throw failure
        }
      }, 'Varsayılan bağlantılar kaydedildi.')
    }}>
      {project.role === 'owner' && <label>Kapsam<select value={scope} disabled={busy} onChange={event => {
        setScope(event.target.value === 'project' ? 'project' : 'personal')
        setEdits({})
      }}><option value="personal">Kişisel</option><option value="project">Proje</option></select></label>}
      <div className="two-fields">{purposes.map(([key, label, provider]) => {
        const git = provider === 'github' || provider === 'azure-devops'
        if (git && provider !== repoProvider) return null
        const available = connections.filter(connection => connection.provider === provider && (scope === 'personal' || connection.scope === 'project') &&
          (git
            ? connection.authMode === 'key' && !connection.endpoint
            : connection.authMode === 'key' || connection.authMode === 'device'))
        const current = edits[key] ?? saved[key] ?? ''
        const shared = scope === 'personal' && connections.find(connection => connection.id === defaults.value?.shared?.[key])
        return <label key={key}>{label}<select value={current} disabled={busy} onChange={event => {
          const next = { ...edits, [key]: event.target.value }
          if (event.target.value === (saved[key] ?? '')) delete next[key]
          setEdits(next)
        }}>
          <option value="">{shared ? `Proje varsayılanı · ${shared.name}` : 'Bağlantı seçilmedi'}</option>
          {current && !available.some(connection => connection.id === current) && <option value={current}>Erişilemeyen bağlantı</option>}
          {available.map(connection => <option key={connection.id} value={connection.id}>
            {connection.name}{scope === 'personal' && ` · ${connection.scope === 'project' ? 'Proje' : 'Kişisel'}`}
          </option>)}
        </select></label>
      })}</div>
      <Feedback error={action.error} success={action.success} />
      {sourceChanged ? <Button type="button" variant="outline" onClick={() => window.location.reload()} className="justify-self-start">Sayfayı yenile</Button>
        : <Button type="submit" disabled={busy || !changes.length} className="justify-self-start">Varsayılanları kaydet</Button>}
    </form>}
  </section>
}
