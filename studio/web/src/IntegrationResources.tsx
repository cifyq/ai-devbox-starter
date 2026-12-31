import { useState } from 'react'
import { Cable, Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { Connection, Project } from './api'
import { projectPath, readObject, request } from './api'
import { providerNames } from './catalog'
import type { IntegrationResource } from './LifecycleActions'
import { StepForm } from './StepForm'
import { Empty, Feedback, Loading, Modal, PageTitle, useAction, useResource } from './ui'

const kinds = {
  repository: { label: 'Depo izni', providers: ['github', 'azure-devops'] },
  task: { label: 'Görev takibi', providers: ['github', 'azure-devops', 'jira'] },
  pipeline: { label: 'CI/CD işlem hattı', providers: ['github', 'azure-devops'] },
  deployment: { label: 'Dağıtım ortamı', providers: ['github', 'azure-devops'] },
  staging: { label: 'Canlı doğrulama', providers: ['http'] },
  notification: { label: 'Bildirim hedefi', providers: ['slack', 'teams'] },
} as const
type Kind = keyof typeof kinds
const modes = { kubernetes: 'Kubernetes', compose: 'Docker Compose', ssh: 'SSH dağıtımı' } as const

function resourceLabel(kind: string) {
  return kinds[kind as Kind]?.label ?? kind
}

export function IntegrationResources({ project, connections, connectionsPending, connectionsError, onRetryConnections, onConnections }: {
  project: Project; connections?: Connection[]; connectionsPending: boolean; connectionsError?: string
  onRetryConnections: () => void; onConnections: () => void
}) {
  const path = projectPath(project.id, '/integrations/resources')
  const resources = useResource<IntegrationResource[]>(path)
  const [adding, setAdding] = useState(false)
  const [removing, setRemoving] = useState<IntegrationResource>()
  const action = useAction()
  const owner = project.role === 'owner'
  const canAdd = owner || connections?.some(connection => connection.scope === 'personal' && !connection.endpoint &&
    (connection.authMode === 'key' || connection.authMode === 'oauth') &&
    Object.entries(kinds).some(([kind, item]) => kind !== 'staging' && item.providers.some(provider => provider === connection.provider)))
  const empty = resources.value?.length === 0
  const needsConnection = connections !== undefined && !canAdd
  const addButton = <Button type="button" onClick={() => setAdding(true)}><Plus aria-hidden="true" /> Kaynak ekle</Button>
  return <div className="page">
    <PageTitle title="Proje kaynakları" detail="Görev sistemlerini, bildirim hedeflerini ve dağıtım ortamlarını akışlarda yeniden kullanın."
      action={!(empty && needsConnection) && <>
        {canAdd && !empty && addButton}
        <Button type="button" variant="outline" onClick={onConnections}><Cable aria-hidden="true" /> Bağlantılar</Button>
      </>} />
    <Feedback error={resources.error} onRetry={resources.reload} retrying={resources.pending} />
    <Feedback error={connectionsError} onRetry={onRetryConnections} retrying={connectionsPending} />
    {!connections && connectionsPending && !connectionsError && <Loading label="Bağlantılar yükleniyor…" />}
    {resources.value?.length ? <ul className="studio-list" aria-label="Kayıtlı proje kaynakları" aria-busy={resources.pending}>
      {resources.value.map(resource => <ResourceRow key={resource.id} resource={resource}
        connection={connections?.find(connection => connection.id === resource.connectionId)}
        onRemove={owner || resource.ownerId ? () => setRemoving(resource) : undefined} />)}
    </ul> : empty ? <Empty icon={<Cable size={24} />} title="Henüz proje kaynağı yok"
      action={canAdd ? addButton : needsConnection && <Button type="button" variant="outline" onClick={onConnections}>Bağlantılara git</Button>}>
      {canAdd ? 'Akış adımlarında kullanmak için bir kaynak ekleyin.'
        : needsConnection ? 'Kaynak eklemek için desteklenen bir kişisel bağlantı oluşturun.' : undefined}
    </Empty> : !resources.error && <Loading label="Proje kaynakları yükleniyor…" />}
    {adding && <ResourceDialog path={path} connections={connections} connectionsPending={connectionsPending} connectionsError={connectionsError}
      onRetryConnections={onRetryConnections} owner={owner} onClose={() => setAdding(false)}
      onSaved={() => { setAdding(false); resources.reload() }} />}
    {removing && <Modal title="Proje kaynağını kaldır" onClose={() => setRemoving(undefined)}>
      <p>{removing.name} kaynağını kaldırmak istediğinizi onaylayın.</p>
      <Feedback error={action.error} />
      <Button variant="destructive" type="button" disabled={action.busy} onClick={() => void action.act(async () => {
        await request(`${path}/${encodeURIComponent(removing.id)}`, 'DELETE')
        setRemoving(undefined)
        resources.reload()
      })}>Kaynağı kaldır</Button>
    </Modal>}
  </div>
}

function resourceFields(resource: IntegrationResource, connection?: Connection) {
  const { config } = resource
  const purposes = resource.kind === 'repository' && Array.isArray(config.purposes)
    ? config.purposes.map(purpose => purpose === 'checkout' ? 'Depo okuma' : 'PR yazma').join(', ') : undefined
  const entries: [string, unknown][] = [
    ['Depo', config.repository],
    ['Depo izinleri', purposes],
    ['Dağıtım yöntemi', modes[config.mode as keyof typeof modes]],
    ['Git referansı', config.ref],
    ['Adres', config.url],
    ['Bağlantı', resource.connectionId ? connection?.name ?? 'Bağlantı' : undefined],
  ]
  return entries.flatMap(([label, value]) => typeof value === 'string' && value ? [{ label, value }] : [])
}

function ResourceRow({ resource, connection, onRemove }: { resource: IntegrationResource; connection?: Connection; onRemove?: () => void }) {
  const fields = resourceFields(resource, connection)
  return <li className="studio-list-entry">
    <div className="studio-list-entry-head">
      <div className="studio-list-name">
        <span className="studio-list-icon"><Cable size={17} aria-hidden="true" /></span>
        <div><h2>{resource.name}</h2><small>{resourceLabel(resource.kind)} · {providerNames[resource.provider] ?? resource.provider}</small></div>
      </div>
      {onRemove && <Button type="button" variant="ghost" size="icon" aria-label={`${resource.name} kaynağını kaldır`} onClick={onRemove}><Trash2 aria-hidden="true" /></Button>}
    </div>
    {!!fields.length && <dl className="metadata resource-metadata">{fields.map(({ label, value }) =>
      <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>}
  </li>
}

const resourceNameLimit = 120
type ResourceForm = { name?: string; kind: Kind; provider: string; connectionId: string; config: Record<string, string | boolean> }
type DiscoveryStep = { kind: string; label: string; keys: string[]; needs?: string[] }
type DiscoveryItem = { id: string; label: string; config: Record<string, unknown> }
type DiscoveryResult = { items: DiscoveryItem[]; hasMore: boolean; nextCursor?: string }

function discoverySteps(provider: string, kind: Kind): DiscoveryStep[] {
  if (provider === 'github') return [
    { kind: 'repositories', label: 'GitHub deposu bul', keys: kind === 'task' || kind === 'repository' ? ['repository'] : ['repository', 'ref'] },
    ...(kind === 'pipeline' ? [{ kind: 'workflows', label: 'GitHub iş akışını bul', keys: ['workflow'], needs: ['repository'] }] : []),
  ]
  if (provider === 'azure-devops') return [
    { kind: 'organizations', label: 'Azure kuruluşunu bul', keys: ['organization'] },
    { kind: 'projects', label: 'Azure projesini bul', keys: ['project'], needs: ['organization'] },
    ...(kind === 'pipeline' ? [{ kind: 'workflows', label: 'İşlem hattını bul', keys: ['pipelineId'], needs: ['organization', 'project'] }] : []),
    ...(kind === 'deployment' || kind === 'repository' ? [{ kind: 'repositories', label: 'Azure deposunu bul', keys: ['repository'], needs: ['organization', 'project'] }] : []),
  ]
  if (provider === 'jira') return [
    { kind: 'sites', label: 'Jira sitesini bul', keys: ['cloudId', 'siteUrl'] },
    { kind: 'projects', label: 'Jira projesini bul', keys: ['projectKey'], needs: ['cloudId'] },
  ]
  if (provider === 'slack') return [{ kind: 'channels', label: 'Slack kanalını bul', keys: ['channelId'] }]
  if (provider === 'teams') return [
    { kind: 'teams', label: 'Ekibi bul', keys: ['teamId'] },
    { kind: 'channels', label: 'Teams kanalını bul', keys: ['channelId'], needs: ['teamId'] },
    { kind: 'chats', label: 'Teams sohbetini bul', keys: ['chatId'] },
  ]
  return []
}

function updateResourceConfig(config: ResourceForm['config'], values: ResourceForm['config'], discovery: DiscoveryStep[]) {
  const next = { ...config }
  const changed = new Set(Object.keys(values).filter(key => values[key] !== config[key]))
  if (changed.has('repository') && !Object.hasOwn(values, 'ref')) delete next.ref
  for (const step of discovery) {
    if (step.needs?.some(key => changed.has(key))) {
      for (const key of step.keys) {
        delete next[key]
        changed.add(key)
      }
    }
  }
  if (changed.has('chatId') && values.chatId) { delete next.teamId; delete next.channelId }
  if ((changed.has('teamId') && values.teamId) || (changed.has('channelId') && values.channelId)) delete next.chatId
  if (changed.has('mode')) {
    for (const key of ['kubeContext', 'namespace', 'composeProject', 'composeService', 'sshHost', 'sshUser', 'sshHostKey', 'sshSecret', 'sshPort', 'path'])
      delete next[key]
  }
  return { ...next, ...values }
}

function ResourceDialog({ path, connections, connectionsPending, connectionsError, onRetryConnections, onClose, onSaved, owner }: {
  path: string; connections?: Connection[]; connectionsPending: boolean; connectionsError?: string; onRetryConnections: () => void
  onClose: () => void; onSaved: () => void; owner: boolean
}) {
  const [form, setForm] = useState<ResourceForm>({ kind: 'task', provider: 'github', connectionId: '', config: {} })
  const [purposes, setPurposes] = useState({ checkout: true, 'pull-request': false })
  const action = useAction()
  const suitable = connections?.filter(connection => connection.provider === form.provider && !connection.endpoint &&
    (form.kind === 'repository' ? connection.authMode === 'oauth' : connection.authMode === 'key' || connection.authMode === 'oauth') &&
    (owner || connection.scope === 'personal')) ?? []
  const discovery = discoverySteps(form.provider, form.kind)
  const setValues = (values: ResourceForm['config']) => setForm(previous => ({
    ...previous, config: updateResourceConfig(previous.config, values, discovery),
  }))
  const setValue = (key: string, value: string | boolean) => setValues({ [key]: value })
  const value = (key: string) => typeof form.config[key] === 'string' ? form.config[key] as string : ''
  const githubRepository = form.kind === 'repository' && form.provider === 'github' ? value('repository').trim() : undefined
  const defaultName = githubRepository?.slice(0, resourceNameLimit) ?? ''
  const field = (key: string, label: string, required = true, type = 'text', placeholder?: string) =>
    <label>{label}<input type={type} required={required} min={type === 'number' ? 1 : undefined} value={value(key)} placeholder={placeholder} onChange={event => setValue(key, event.target.value)} /></label>
  const needsRepository = form.kind === 'repository' || (form.kind === 'task' || form.kind === 'pipeline' || form.kind === 'deployment') && form.provider === 'github' ||
    form.kind === 'deployment' && form.provider === 'azure-devops'
  const teams = form.provider === 'teams'
  const mode = value('mode') || 'kubernetes'
  const [jiraIssue, setJiraIssue] = useState('')
  const [jiraStatus, setJiraStatus] = useState('done')

  function save() {
    void action.act(async () => {
      const config = Object.fromEntries(Object.entries(form.config).filter(([, item]) => typeof item === 'boolean' || item.trim()))
      const encoded: Record<string, unknown> = {}
      for (const [key, item] of Object.entries(config)) {
        encoded[key] = key === 'statusMap' ? readObject(String(item))
          : key === 'checks' || key === 'browserChecks' ? JSON.parse(String(item)) : ['expectedStatus', 'pipelineId', 'sshPort'].includes(key) ? Number(item)
          : typeof item === 'string' ? item.trim() : item
      }
      if (form.kind === 'deployment' && !encoded.mode) encoded.mode = 'kubernetes'
      if (form.kind === 'repository') {
        encoded.purposes = Object.entries(purposes).filter(([, enabled]) => enabled).map(([purpose]) => purpose)
        if (!(encoded.purposes as string[]).length) throw new Error('En az bir depo amacı seçin.')
      }
      const name = githubRepository === undefined ? form.name ?? '' : form.name?.trim() || defaultName
      await request(path, 'POST', { name, kind: form.kind, provider: form.provider, connectionId: form.connectionId || undefined, config: encoded })
      onSaved()
    })
  }

  return <Modal title="Proje kaynağı ekle" wide onClose={onClose} canClose={!action.busy}>
    <StepForm busy={action.busy} onSubmit={save} submit="Kaynağı kaydet" footer={<Feedback error={action.error} />} steps={[
      { id: 'source', title: 'Kaynak', content: <>
          <label>Kaynak türü<select value={form.kind} onChange={event => {
            const kind = event.target.value as Kind
            setForm({ ...form, kind, provider: kinds[kind].providers[0], connectionId: '', config: {} })
            setPurposes({ checkout: true, 'pull-request': false })
          }}>{Object.entries(kinds).filter(([kind]) => owner || kind !== 'staging').map(([kind, item]) => <option key={kind} value={kind}>{item.label}</option>)}</select></label>
          <label>Sağlayıcı<select value={form.provider} onChange={event => setForm({ ...form, provider: event.target.value, connectionId: '', config: {} })}>
            {kinds[form.kind].providers.map(provider => <option key={provider} value={provider}>{providerNames[provider] ?? provider}</option>)}
          </select></label>
          {form.kind !== 'staging' && <label>Bağlantı<select value={form.connectionId} required onChange={event => setForm({ ...form, connectionId: event.target.value, config: {} })}>
            <option value="">Bağlantı seçin</option>
            {suitable.map(item => <option key={item.id} value={item.id}>{item.name} ({item.scope === 'project' ? 'Proje' : 'Kişisel'})</option>)}
          </select></label>}
          {form.kind !== 'staging' && <>
            <Feedback error={connectionsError} onRetry={onRetryConnections} retrying={connectionsPending} />
            {!connections && connectionsPending && !connectionsError && <Loading label="Bağlantılar yükleniyor…" />}
            {connections && !suitable.length && <p className="muted">Önce Bağlantılar bölümünde bu sağlayıcıya yetkili bir bağlantı kaydedin.</p>}
          </>}
      </> },
      { id: 'details', title: 'Ayrıntılar', content: <>
          {form.connectionId && discovery.map(step => {
            const context = Object.fromEntries((step.needs ?? []).flatMap(key => value(key) ? [[key, value(key)]] : []))
            if (Object.keys(context).length !== (step.needs?.length ?? 0)) return null
            return <DiscoveryPicker key={JSON.stringify([form.connectionId, step.kind, context])}
              path={path.replace(/\/resources$/, '/discover')} connectionId={form.connectionId} step={step} context={context}
              selectedRepository={githubRepository}
              onChoose={item => setValues(Object.fromEntries(step.keys.flatMap(key => {
                const found = item.config[key]
                return typeof found === 'string' || typeof found === 'number' ? [[key, String(found)]] : []
              })))} />
          })}
          {form.provider === 'azure-devops' && <>{field('organization', 'Azure DevOps kuruluşu')}{field('project', 'Azure DevOps projesi')}</>}
          {form.provider === 'jira' && <>{field('cloudId', 'Jira Cloud kimliği')}{field('projectKey', 'Jira proje anahtarı')}{field('siteUrl', 'Jira site adresi', false, 'url')}</>}
          {needsRepository && field('repository', 'Depo', true, 'text', form.provider === 'github' ? 'sahip/depo' : 'depo adı')}
          {form.kind === 'repository' && <>
            <label className="flex items-center gap-2"><input type="checkbox" checked={purposes.checkout}
              onChange={event => setPurposes({ ...purposes, checkout: event.target.checked })} /> Bu depoyu okumaya izin ver</label>
            <label className="flex items-center gap-2"><input type="checkbox" checked={purposes['pull-request']}
              onChange={event => setPurposes({ ...purposes, 'pull-request': event.target.checked })} /> Bu depoya çekme isteği yazmaya izin ver</label>
          </>}
          {form.kind === 'task' && <label>Durum ve geçiş eşlemeleri (JSON)<textarea required rows={4} value={value('statusMap')} placeholder={'{"in_progress":"In Progress","done":"Done"}'} onChange={event => setValue('statusMap', event.target.value)} /></label>}
          {form.provider === 'jira' && form.connectionId && value('cloudId') && <details><summary>Örnek Jira işinin geçişlerini bul</summary><div className="stack-compact mt-2">
            <label>Örnek Jira iş anahtarı<input value={jiraIssue} onChange={event => setJiraIssue(event.target.value)} placeholder="OPS-42" /></label>
            <label>Akıştaki durum adı<input value={jiraStatus} onChange={event => setJiraStatus(event.target.value)} placeholder="done" /></label>
            {jiraIssue.trim() && jiraStatus.trim() && <DiscoveryPicker key={JSON.stringify([form.connectionId, value('cloudId'), jiraIssue])}
              path={path.replace(/\/resources$/, '/discover')} connectionId={form.connectionId}
              step={{ kind: 'transitions', label: 'Jira geçişini bul', keys: ['status'] }} context={{ cloudId: value('cloudId'), issueKey: jiraIssue.trim() }}
              onChoose={item => {
                if (typeof item.config.status !== 'string') return
                void action.act(async () => {
                  const current = readObject(value('statusMap'))
                  setValue('statusMap', JSON.stringify({ ...current, [jiraStatus.trim()]: item.config.status }, null, 2))
                })
              }} />}
          </div></details>}
          {form.kind === 'pipeline' && field(form.provider === 'github' ? 'workflow' : 'pipelineId',
            form.provider === 'github' ? 'İş akışı dosyası veya kimliği' : 'İşlem hattı kimliği', true, form.provider === 'github' ? 'text' : 'number')}
          {(form.kind === 'pipeline' || form.kind === 'deployment') && field('ref', 'Tam Git referansı', true, 'text', 'refs/heads/main')}
          {form.kind === 'deployment' && <>
            <label>Dağıtım yöntemi<select value={mode} onChange={event => setValue('mode', event.target.value)}>
              {Object.entries(modes).map(([mode, label]) => <option key={mode} value={mode}>{label}</option>)}
            </select></label>
            {field('path', mode === 'ssh' ? 'Sunucudaki dağıtım betiğinin mutlak yolu' : 'Depodaki dağıtım dosyası')}
            {field('runner', 'Sağlayıcı çalışma ortamı veya ajan havuzu')}
            {mode === 'kubernetes' && <>{field('kubeContext', 'Kubernetes bağlamı')}{field('namespace', 'Kubernetes namespace')}</>}
            {mode === 'compose' && <>{field('composeProject', 'Compose proje adı')}{field('composeService', 'Compose servisi', false)}</>}
            {mode === 'ssh' && <>{field('sshHost', 'SSH sunucusu')}{field('sshUser', 'SSH kullanıcısı')}
              {field('sshHostKey', 'Sunucunun açık SSH anahtarı')}{field('sshSecret', 'CI sistemindeki özel anahtar sırrının adı')}
              {field('sshPort', 'SSH portu', false, 'number', '22')}</>}
            <p className="muted">Dağıtımı kayıtlı sağlayıcının işlem hattı çalıştırır. Ortam erişimini o sağlayıcıda yapılandırın.</p>
          </>}
          {form.kind === 'staging' && <>
            {field('url', 'Doğrulanacak adres', true, 'url', 'https://staging.example')}
            {field('expectedStatus', 'Beklenen HTTP durum kodu', false, 'number', '200')}
            {field('titleContains', 'Sayfa başlığında beklenen metin', false)}
            {field('bodyContains', 'Sayfada beklenen metin', false)}
            <label className="flex items-center gap-2"><input type="checkbox" checked={form.config.browser === true} onChange={event => setValue('browser', event.target.checked)} /> Sayfayı tarayıcıda doğrula</label>
            <details><summary>Ek HTTP ve tarayıcı kontrolleri</summary><div className="stack-compact mt-2">
              <label>HTTP kontrolleri (JSON)<textarea rows={3} value={value('checks')} placeholder={'[{"id":"health","path":"/health","method":"GET","status":200}]'} onChange={event => setValue('checks', event.target.value)} /></label>
              <label>Tarayıcı kontrolleri (JSON)<textarea rows={4} value={value('browserChecks')} onChange={event => setValue('browserChecks', event.target.value)} /></label>
            </div></details>
          </>}
          {form.kind === 'notification' && <>
            {(!teams || !value('chatId')) && field('channelId', 'Kanal kimliği', !teams)}
            {teams && !value('chatId') && field('teamId', 'Ekip kimliği', false)}
            {teams && !value('channelId') && !value('teamId') && field('chatId', 'Sohbet kimliği', false)}
          </>}
          <label>Kaynak adı<input required={githubRepository === undefined} maxLength={resourceNameLimit}
            value={form.name ?? defaultName} placeholder={defaultName || undefined} onChange={event => setForm({ ...form, name: event.target.value })} /></label>
      </> },
    ]} />
  </Modal>
}

function DiscoveryPicker({ path, connectionId, step, context, selectedRepository, onChoose }: {
  path: string; connectionId: string; step: DiscoveryStep; context: Record<string, string>; selectedRepository?: string; onChoose: (item: DiscoveryItem) => void
}) {
  const action = useAction()
  const [page, setPage] = useState<DiscoveryResult>()
  const [selected, setSelected] = useState('')
  const selection = selectedRepository === undefined ? selected : page?.items.find(item => item.config.repository === selectedRepository)?.id ?? ''
  async function load(cursor?: string) {
    const result = await request<DiscoveryResult>(path, 'POST', { connectionId, kind: step.kind, context, cursor })
    setPage(previous => cursor && previous ? { ...result, items: [...previous.items, ...result.items] } : result)
  }
  return <div className="stack-compact">
    {!page && <Button type="button" variant="outline" className="justify-self-start" disabled={action.busy} onClick={() => void action.act(() => load())}>{step.label}</Button>}
    {page && <label>{step.label}<select value={selection} onChange={event => {
      if (selectedRepository === undefined) setSelected(event.target.value)
      const item = page.items.find(item => item.id === event.target.value)
      if (item) onChoose(item)
    }}>
      <option value="" disabled={selectedRepository !== undefined}>Sonuç seçin</option>
      {page.items.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
    </select></label>}
    {page?.hasMore && page.nextCursor && <Button type="button" variant="ghost" className="justify-self-start" disabled={action.busy}
      onClick={() => void action.act(() => load(page.nextCursor))}>Daha fazla sonuç</Button>}
    {page?.items.length === 0 && <p className="muted">Erişilebilir sonuç bulunamadı.</p>}
    <Feedback error={action.error} />
  </div>
}
