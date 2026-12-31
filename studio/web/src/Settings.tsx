import { useState } from 'react'
import { ArrowLeft, CircleDot, FolderGit2, Plus, Radio, Trash2, UserPlus } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { githubRepository } from '@/lib/github-source'
import { usesGitHubIssueTask, workflowRepository } from '@/lib/workflow-source'
import type { Connection, Flow, Project, Source, Trigger, TriggerFilter } from './api'
import { projectPath, request } from './api'
import { ProviderIcon } from './ProviderIcon'
import { StepForm } from './StepForm'
import { agents, connectionProviders, providerNames, pullRequestConnection } from './catalog'
import { GitHubAutomation } from './GitHubAutomation'
import { GitHubLastEvent } from './GitHubIssueReadiness'
import { publishedGitHubIssueIntake } from './github-issue-intake'
import { GitHubReadTokenLink, NewGitHubRepository } from './GitHubSource'
import { ConnectionDefaults } from './ConnectionDefaults'
import { IntegrationLogin } from './IntegrationLogin'
import type { IntegrationResource } from './LifecycleActions'
import { repositoryGrants } from './RepositoryGrants'
import { RemoveConnectionDialog } from './RemoveConnectionDialog'
import { AgentProviderChoices, DeviceLoginDialog, NativeOnlyHint, ProviderKeyLink } from './ProviderConnect'
import type { DeviceProvider } from './ProviderConnect'
import { missingGrantMessage } from './run-setup'
import type { PublishedLaunchFlow } from './run-setup'
import { Empty, Feedback, Loading, Modal, PageTitle, useAction, useResource } from './ui'

export function SourceFields({ source, onChange }: { source: Source; onChange: (source: Source) => void }) {
  return <>
    <label>Kaynak türü<select value={source.kind} onChange={event => onChange({ kind: event.target.value as Source['kind'], location: '' })}>
      <option value="empty">Boş proje</option><option value="git">Uzak Git deposu</option><option value="local">Yerel çalışma alanı</option>
    </select></label>
    {source.kind !== 'empty' && <label>{source.kind === 'git' ? 'HTTPS depo adresi' : 'Çalışma alanına göre klasör yolu'}<Input required type={source.kind === 'git' ? 'url' : 'text'} value={source.location} placeholder={source.kind === 'git' ? 'https://github.com/ekip/depo.git' : 'weatherforecast'} onChange={event => onChange({ ...source, location: event.target.value })} /></label>}
    {source.kind === 'git' ? <label>Dal, etiket veya commit (isteğe bağlı)<input placeholder="main" value={source.ref ?? ''} onChange={event => onChange({ ...source, ref: event.target.value || undefined })} /></label>
      : source.kind === 'local' ? <p className="muted">Akış, çalışma alanındaki klasörün bir kopyasıyla çalışır.</p>
        : <p className="muted">Her çalıştırma yeni bir yerel Git deposunda başlar. Üretilen kod farkını çalıştırma çıktısından indirebilirsiniz.</p>}
  </>
}

export function ProjectDialog({ onResult, onClose }: { onResult: (project: Project) => void; onClose: () => void }) {
  const [name, setName] = useState('')
  const [source, setSource] = useState<Source>({ kind: 'empty', location: '' })
  const action = useAction()
  return <Modal title="Proje oluştur" onClose={onClose}>
    <form onSubmit={event => {
      event.preventDefault()
      void action.act(async () => onResult(await request<Project>('/api/projects', 'POST', { name, source })))
    }}>
      <label>Proje adı<input required maxLength={120} value={name} onChange={event => setName(event.target.value)} /></label>
      <SourceFields source={source} onChange={setSource} />
      <NewGitHubRepository editingGit={source.kind === 'git'} onCreate={() => {
        if (source.kind !== 'git') setSource({ kind: 'git', location: '' })
      }} />
      {githubRepository(source) && <p className="muted">Depo özelse projeyi oluşturduktan sonra Proje ayarları’ndan GitHub erişimini doğrulayın.</p>}
      <Feedback error={action.error} />
      <button type="submit" className="button primary" disabled={action.busy}><Plus size={17} /> Proje oluştur</button>
    </form>
  </Modal>
}

export function InviteDialog({ onClose }: { onClose: () => void }) {
  const [username, setUsername] = useState('')
  const [invite, setInvite] = useState<{ username: string; token: string }>()
  const action = useAction()
  return <Modal title="Ekip üyesi davet et" onClose={onClose}>
    {invite ? <div className="stack-compact"><p>{invite.username} için tek kullanımlık davet kodu oluşturuldu. Kodu üyeyle paylaşın. Hesabını oluşturduktan sonra proje erişimi ekleyin.</p><label>Davet kodu<input readOnly value={invite.token} onFocus={event => event.target.select()} /></label><button type="button" className="button secondary" onClick={onClose}>Tamam</button></div>
      : <form onSubmit={event => {
        event.preventDefault()
        void action.act(async () => setInvite(await request('/api/users/invite', 'POST', { username })))
      }}>
        <label>Kullanıcı adı<input required autoComplete="off" value={username} onChange={event => setUsername(event.target.value)} /></label>
        <Feedback error={action.error} />
        <button type="submit" className="button primary" disabled={action.busy}><UserPlus size={17} /> Davet kodu oluştur</button>
      </form>}
  </Modal>
}

export function Connections({ project, userId, connections, canSetUpGitHub, onChange, onGitHubSettings, onWorkflows, error }: {
  project: Project
  userId: string
  connections?: Connection[]
  canSetUpGitHub: boolean
  onChange: () => void
  onGitHubSettings: () => void
  onWorkflows: () => void
  error?: string
}) {
  const [addingKey, setAddingKey] = useState<string>()
  const [addingDevice, setAddingDevice] = useState<DeviceProvider>()
  const [remove, setRemove] = useState<Connection>()
  const [advanced, setAdvanced] = useState(false)
  const [choosingProvider, setChoosingProvider] = useState(() => new URLSearchParams(window.location.search).get('connect') === 'github')
  const linkedGitHub = connections?.some(connection => connection.provider === 'github' && connection.authMode === 'oauth')
  const oauthResult = new URLSearchParams(window.location.search).get('oauth')
  function refreshAfterAdd() {
    onChange()
    if (choosingProvider) {
      setChoosingProvider(false)
      window.requestAnimationFrame(() => document.getElementById('connection-provider-toggle')?.focus())
    }
  }
  return <div className="page provider-page">
    <PageTitle title="Bağlantılar" detail="GitHub, ajan ve servis hesaplarınızı yönetin."
      action={<Button id="connection-provider-toggle" type="button" variant={choosingProvider ? 'outline' : 'default'}
        aria-expanded={choosingProvider} aria-controls="connection-provider-picker"
        onClick={() => setChoosingProvider(open => !open)}><Plus aria-hidden="true" /> Bağlantı ekle</Button>} />
    <Feedback success={oauthResult === 'linked' ? 'Servis hesabı bağlandı.' : undefined}
      error={oauthResult === 'failed' ? 'Servis oturumu bağlanamadı. Sağlayıcı ayarlarını kontrol edip yeniden deneyin.' : undefined} />
    <Feedback error={error} />
    <section id="connection-provider-picker" className="panel provider-picker" aria-labelledby="connection-provider-heading" hidden={!choosingProvider}>
      {choosingProvider && <>
        <h2 id="connection-provider-heading">Sağlayıcı seçin</h2>
        <IntegrationLogin project={project} userId={userId} canSetUpGitHub={canSetUpGitHub} linkedGitHub={linkedGitHub}>
          <AgentProviderChoices onDevice={setAddingDevice} onKey={setAddingKey} />
        </IntegrationLogin>
      </>}
    </section>
    <SavedConnectionAccounts connections={connections} loading={!connections && !error}
      canRemoveShared={project.role === 'owner'} onRemove={setRemove} onWorkflows={linkedGitHub ? onWorkflows : undefined} />
    <details className="panel provider-advanced" onToggle={event => setAdvanced(event.currentTarget.open)}>
      <summary>Gelişmiş bağlantı ayarları</summary>
      <div className="button-row">
        <Button type="button" variant="outline" onClick={() => setAddingKey('codex')}><Plus aria-hidden="true" /> Erişim anahtarı ekle</Button>
        {githubRepository(project.source) && !project.source.repositoryGrantId &&
          <Button type="button" variant="outline" onClick={onGitHubSettings}><FolderGit2 aria-hidden="true" /> GitHub erişimini ayarla</Button>}
      </div>
      {advanced && <ConnectionDefaults project={project} connections={connections ?? []} />}
      <NativeOnlyHint />
    </details>
    {addingKey && <ConnectionDialog project={project} initialProvider={addingKey} onClose={() => setAddingKey(undefined)}
      onAdded={() => { setAddingKey(undefined); refreshAfterAdd() }} />}
    {addingDevice && <DeviceLoginDialog project={project} provider={addingDevice} onClose={() => setAddingDevice(undefined)}
      onAdded={() => { setAddingDevice(undefined); refreshAfterAdd() }} />}
    {remove && <RemoveConnectionDialog projectId={project.id} connection={remove} onClose={() => setRemove(undefined)}
      onRemoved={() => { setRemove(undefined); onChange() }} />}
  </div>
}

function SavedConnectionAccounts({ connections, loading, canRemoveShared, onRemove, onWorkflows }: {
  connections?: Connection[]
  loading: boolean
  canRemoveShared: boolean
  onRemove: (connection: Connection) => void
  onWorkflows?: () => void
}) {
  const hasConnections = !!connections?.length
  return <section className="panel provider-saved" aria-labelledby="saved-connections-heading">
    <header className="provider-saved-heading">
      <div>
        <h2 id="saved-connections-heading">Bağlı hesaplar ve servisler</h2>
        {hasConnections && <p className="muted">Kişisel bağlantıları yalnızca siz, proje bağlantılarını ekip üyeleri kullanabilir.</p>}
      </div>
      {onWorkflows && <Button type="button" variant="outline" onClick={onWorkflows}>Akışlarda depo seç</Button>}
    </header>
    {loading && <Loading />}
    {connections && !hasConnections && <p className="provider-no-connections">Henüz bağlantı yok.</p>}
    {hasConnections && <ul className="provider-connections">
      {connections?.map(item => {
        const githubApp = item.authMode === 'github_app'
        const browser = item.authMode === 'device' || item.authMode === 'oauth'
        return <li key={item.id}>
          <ProviderIcon provider={item.provider} />
          <div className="provider-connection-name">
            <strong>{item.name}</strong>
            <small>{githubApp ? 'GitHub depo erişimi' : providerNames[item.provider] ?? item.provider}{item.endpoint && ` · ${item.endpoint}`}</small>
          </div>
          <div className="provider-connection-scope">
            <span>{item.scope === 'project' ? 'Proje' : 'Kişisel'}</span>
            <small>{githubApp ? 'GitHub uygulaması' : browser ? 'Tarayıcı girişi' : 'Erişim anahtarı'}</small>
          </div>
          {(item.scope === 'personal' || canRemoveShared) && <Button type="button" variant="ghost" size="icon"
            aria-label={`${item.name} bağlantısını kaldır`} onClick={() => onRemove(item)}><Trash2 aria-hidden="true" /></Button>}
        </li>
      })}
    </ul>}
  </section>
}

export function ConnectionDialog({ project, onClose, onAdded, forAgent, githubSource, initialProvider = 'codex' }: {
  project: Project
  onClose: () => void
  onAdded: (connection: Connection) => void
  forAgent?: { provider: string; endpoint?: string }
  githubSource?: Source
  initialProvider?: string
}) {
  const [form, setForm] = useState({
    name: '', scope: forAgent ? 'project' : 'personal',
    provider: githubSource ? 'github' : forAgent?.provider ?? initialProvider, secret: '', endpoint: forAgent?.endpoint ?? '',
  })
  const action = useAction()
  const usesEndpoint = !['github', 'azure-devops', 'jira', 'slack', 'teams'].includes(form.provider)
  return <Modal title={githubSource ? 'GitHub bağlantısı ekle' : 'Bağlantı ekle'} onClose={onClose}>
    <form onSubmit={event => {
      event.preventDefault()
      void action.act(async () => {
        const connection = await request<Connection>(projectPath(project.id, '/connections'), 'POST', { ...form, endpoint: usesEndpoint ? form.endpoint || undefined : undefined })
        onAdded(connection)
      })
    }}>
      <label>Bağlantı adı<Input required maxLength={120} value={form.name} onChange={event => setForm({ ...form, name: event.target.value })} /></label>
      <label>Sağlayıcı<select value={form.provider} disabled={!!forAgent || !!githubSource} onChange={event => setForm({ ...form, provider: event.target.value, secret: '', endpoint: '' })}>{connectionProviders.map(provider => <option key={provider} value={provider}>{providerNames[provider]}</option>)}</select></label>
      <label>Erişim anahtarı<Input type="password" required autoComplete="off" value={form.secret} onChange={event => setForm({ ...form, secret: event.target.value })} /></label>
      {githubSource ? <GitHubReadTokenLink source={githubSource} /> : <ProviderKeyLink provider={form.provider} />}
      {usesEndpoint && (['http', 'mcp'].includes(form.provider) ? <label>Servis adresi<Input type="url" readOnly={!!forAgent?.endpoint} required placeholder="https://servis.example" value={form.endpoint} onChange={event => setForm({ ...form, endpoint: event.target.value })} /></label>
        : <details><summary>Özel model adresi (isteğe bağlı)</summary>
          <label><span className="sr-only">Özel model adresi</span><Input type="url" placeholder="https://servis.example" value={form.endpoint} onChange={event => setForm({ ...form, endpoint: event.target.value })} /></label>
        </details>)}
      {forAgent ? <p className="muted">Bu bağlantıyı projenin akışları kullanabilir.</p> : project.role === 'owner' && <label>Kapsam<select value={form.scope} onChange={event => setForm({ ...form, scope: event.target.value })}><option value="personal">Kişisel</option><option value="project">Proje</option></select></label>}
      <Feedback error={action.error} />
      <Button type="submit" className="justify-self-start" disabled={action.busy}><Plus aria-hidden="true" /> Bağlantıyı kaydet</Button>
    </form>
  </Modal>
}

export function AgentCatalog({ onBack }: { onBack?: () => void }) {
  return <div className="page">
    {onBack && <button className="text-button back-link" type="button" onClick={onBack}><ArrowLeft size={17} aria-hidden="true" /> Ajanlarıma dön</button>}
    <PageTitle title="Ajan kataloğu" />
    <ul className="studio-list" aria-label="Desteklenen ajanlar">{agents.map(agent => <li key={agent.id} className="studio-list-entry">
      <div className="studio-list-entry-head catalog-row">
        <div className="studio-list-name">
          <span className={`agent-mark ${agent.id}`} aria-hidden="true">{agent.name.slice(0, 1)}</span>
          <div><h2>{agent.name}</h2><small>{agent.vendor}</small></div>
        </div>
        <span className={`subtle-badge${agent.active ? ' active-badge' : ''}`}><CircleDot size={12} aria-hidden="true" /> {agent.active ? 'Studio ve terminal' : 'Terminal'}</span>
      </div>
    </li>)}</ul>
  </div>
}

type ListedTrigger = Trigger & { githubWebhookUrl?: string; lastAcceptedAt?: string; managedByStudio?: boolean }

export function Triggers({ project, flows, flowId, connections, flowsPending, flowsError, onReloadFlows, onEditFlow, onFlows, onRun,
  onGitHubConnections, onTriggerSetup }: {
  project: Project; flows: Flow[]; flowId?: string; connections?: Connection[]; flowsPending: boolean; flowsError?: string
  onReloadFlows: () => void; onEditFlow: (id: string) => void; onFlows: () => void; onRun: (id: string) => void
  onGitHubConnections: () => void; onTriggerSetup: (id: string) => void
}) {
  const resource = useResource<ListedTrigger[]>(projectPath(project.id, '/triggers'))
  const [adding, setAdding] = useState<boolean>()
  const [taskTrigger, setTaskTrigger] = useState<Trigger>()
  const published = flows.filter(flow => flow.publishedVersion)
  const visibleFlows = flowId ? published.filter(flow => flow.id === flowId) : published
  const visibleTriggers = flowId ? resource.value?.filter(trigger => trigger.flowId === flowId) : resource.value
  const owner = project.role === 'owner'
  const scopedFlow = flows.find(flow => flow.id === flowId)
  const scopedIntake = publishedGitHubIssueIntake(scopedFlow)
  const canAdd = owner && visibleFlows.length > 0
  const showForm = canAdd && (adding ?? Boolean(flowId && !scopedIntake && visibleTriggers && !visibleTriggers.length))
  const resources = useResource<IntegrationResource[]>(showForm || visibleTriggers?.some(item => item.taskResourceId)
    ? projectPath(project.id, '/integrations/resources') : null)
  const empty = visibleTriggers?.length === 0 && !flowsPending && !flowsError
  const addButton = <Button type="button" variant={scopedIntake ? 'outline' : 'default'} onClick={() => setAdding(true)}>
    <Plus aria-hidden="true" /> {scopedIntake ? 'Manuel tetikleyici ekle' : 'Tetikleyici ekle'}
  </Button>
  const publishHint = scopedFlow ? 'Bu akışa tetikleyici bağlamak için önce akışı yayımlayın.' : 'Tetikleyici eklemek için önce bir akış yayımlayın.'
  return <div className="page">
    <PageTitle title="Tetikleyiciler" detail={scopedFlow?.name ?? 'Yayımlanan akışları görev veya webhook olaylarıyla başlatın.'}
      action={canAdd && (!empty || scopedIntake) && addButton} />
    <Feedback error={resource.error} onRetry={resource.reload} retrying={resource.pending} />
    <Feedback error={flowsError} onRetry={onReloadFlows} retrying={flowsPending} />
    {scopedFlow && scopedIntake && <GitHubAutomation key={`${scopedIntake.version}/${scopedIntake.repository ?? ''}`}
      className="panel" projectId={project.id} flowId={scopedFlow.id} publishedVersion={scopedIntake.version}
      repository={scopedIntake.repository} owner={owner}
      onConnections={onGitHubConnections} onWorkflow={() => onEditFlow(scopedFlow.id)}
      onRefreshWorkflow={() => window.location.reload()}
      onTriggers={visibleTriggers?.length ? () => document.getElementById('registered-triggers')?.focus() : undefined} onRun={onRun}
      onChanged={() => { resource.reload(); onReloadFlows() }} />}
    {visibleTriggers?.length ? <ul id="registered-triggers" tabIndex={-1} className="studio-list"
      aria-label="Kayıtlı tetikleyiciler" aria-busy={resource.pending}>
      {visibleTriggers.map(trigger => <TriggerRow key={trigger.id} trigger={trigger}
        flow={flows.find(flow => flow.id === trigger.flowId)}
        taskResource={resources.value?.find(item => item.id === trigger.taskResourceId)}
        onTask={project.role === 'owner' ? () => setTaskTrigger(trigger) : undefined} />)}
    </ul> : empty && scopedIntake ? null : empty ? <Empty icon={<Radio size={24} />} title="Henüz tetikleyici yok"
      action={canAdd ? addButton : !visibleFlows.length && <Button type="button" variant="outline"
        onClick={scopedFlow ? () => onEditFlow(scopedFlow.id) : onFlows}>{scopedFlow ? 'Akışa dön' : 'Akışlara git'}</Button>}>
      {!owner ? 'Proje sahibi tetikleyici eklediğinde burada görünür.'
        : canAdd ? 'Bir görev veya webhook olayıyla akış başlatmak için tetikleyici ekleyin.' : publishHint}
    </Empty> : !resource.error && !flowsError && <Loading label="Tetikleyiciler yükleniyor…" />}
    {showForm && <TriggerDialog project={project} flows={visibleFlows} resources={resources.value} connections={connections}
      onSetUpAutomation={flowId ? undefined : onTriggerSetup}
      onEditFlow={onEditFlow} onClose={() => setAdding(false)} onAdded={() => { setAdding(false); resource.reload(); onReloadFlows() }} />}
    {taskTrigger && <TaskTriggerDialog project={project} trigger={taskTrigger} onClose={() => setTaskTrigger(undefined)} onRun={onRun} />}
  </div>
}

function TriggerRow({ trigger, flow, taskResource, onTask }: {
  trigger: ListedTrigger; flow?: Flow; taskResource?: IntegrationResource; onTask?: () => void
}) {
  const intake = publishedGitHubIssueIntake(flow)
  const mismatch = intake && !matchesPublishedIssue(trigger, intake.repository, taskResource?.config.repository)
  return <li className="studio-list-entry trigger-card">
    <div className="studio-list-entry-head">
      <div className="studio-list-name">
        <span className="studio-list-icon"><Radio size={17} aria-hidden="true" /></span>
        <div><h2>{trigger.name}</h2><small>{providerNames[trigger.provider] ?? trigger.provider} · {flow?.name ?? trigger.flowId}</small></div>
      </div>
      {trigger.provider === 'task' && !intake && onTask &&
        <Button type="button" variant="outline" onClick={onTask}>Görev gönder</Button>}
    </div>
    {mismatch ? <p className="muted">Bu tetikleyici yayımlanan akışın beklediği GitHub Issue olayıyla eşleşmiyor.</p>
      : trigger.managedByStudio ? <p className="muted">Webhook Studio tarafından kuruldu.</p>
      : <TriggerEndpoint trigger={trigger} />}
    {trigger.provider === 'github' && <p className="muted"><GitHubLastEvent acceptedAt={trigger.lastAcceptedAt} /></p>}
    {trigger.filter && <TriggerFilters provider={trigger.provider} filter={trigger.filter} />}
    {trigger.taskResourceId && <p className="muted">Görev kaynağı <strong>{taskResource?.name ?? trigger.taskResourceId}</strong></p>}
  </li>
}

function matchesPublishedIssue(trigger: Trigger, publishedRepository?: string, boundRepository?: unknown) {
  if (trigger.provider !== 'github' || !publishedRepository || (trigger.filter?.event ?? 'opened') !== 'opened') return false
  const repository = publishedRepository.toLowerCase()
  const filter = trigger.filter?.repository
  return (!filter || filter.toLowerCase() === repository) &&
    (typeof boundRepository !== 'string' || boundRepository.toLowerCase() === repository)
}

function TriggerEndpoint({ trigger }: { trigger: ListedTrigger }) {
  const github = trigger.provider === 'github'
  const url = github ? trigger.githubWebhookUrl : new URL(trigger.url, window.location.origin).href
  if (!url) return <p className="muted">GitHub’un erişebildiği bir HTTPS adresi gerekli. Studio yöneticinizden halka açık HTTPS adresini ayarlamasını ve <code>STUDIO_PUBLIC_URL</code> değerini bu adrese tanımlamasını isteyin.</p>
  return <>
    <label>{github ? 'GitHub webhook adresi' : 'Webhook adresi'}<input readOnly value={url} onFocus={event => event.target.select()} /></label>
    <p className="muted">{triggerInstructions[trigger.provider]}</p>
  </>
}

const triggerInstructions: Record<string, string> = {
  github: 'Depoda Settings → Webhooks → Add webhook yolunu açın. Bu adresi, application/json içerik türünü ve aynı imza anahtarını girin. Olaylardan Issues’ı seçin.',
  jira: 'Jira Cloud yönetici webhook’unda ilgili issue olayını seçin ve aynı HMAC anahtarını girin.',
  azure: 'Azure Boards Service Hooks’ta ilgili Work item olayını seçin. Basic kimlik doğrulamada kullanıcı adı studio ve parola webhook anahtarıdır.',
  task: 'Panelden görev gönderin veya Authorization: Bearer anahtarı ve benzersiz X-Studio-Event-Id ile aynı uç noktayı çağırın.',
  generic: 'JSON gönderin. Authorization: Bearer anahtarı ve benzersiz X-Studio-Event-Id başlığı kullanılır.',
}

const triggerFields = { event: 'Olay', repository: 'Depo', type: 'Tür', state: 'Durum', label: 'Etiket' } as const
const triggerEvents: Record<string, ReadonlyArray<readonly [string, string]>> = {
  github: [['opened', 'Issue açıldı'], ['labeled', 'Issue etiketlendi'], ['reopened', 'Issue yeniden açıldı']],
  jira: [['jira:issue_created', 'Issue oluşturuldu'], ['jira:issue_updated', 'Issue güncellendi']],
  azure: [['workitem.created', 'İş öğesi oluşturuldu'], ['workitem.updated', 'İş öğesi güncellendi']],
}
const triggerFieldNames = Object.keys(triggerFields) as Array<keyof TriggerFilter>
const triggerFieldLabel = (field: keyof TriggerFilter, provider: string) => field === 'repository' && (provider === 'jira' || provider === 'azure') ? 'Proje' : triggerFields[field]

function TriggerFilters({ provider, filter }: { provider: string; filter: TriggerFilter }) {
  const fields = triggerFieldNames.filter(field => filter[field])
  return fields.length > 0 && <dl className="metadata" aria-label="Olay filtreleri">
    {fields.map(field => <div key={field}><dt>{triggerFieldLabel(field, provider)}</dt><dd>{filter[field]}</dd></div>)}
  </dl>
}

function issueTriggerProblem(published: PublishedLaunchFlow, checkout: Source, connections?: Connection[], resources?: IntegrationResource[]) {
  const { graph, connectionIds } = published
  if (!githubRepository(checkout)) return 'Akışın yayımlanan sürümüne bir GitHub deposu bağlayın.'
  const missingGrant = published.repositoryGrantRequired?.[0]
  if (missingGrant) return missingGrantMessage(missingGrant.purpose)
  const trigger = graph.nodes.find(node => node.type === 'trigger')?.config
  const checkoutAlias = typeof trigger?.repositoryConnection === 'string' ? trigger.repositoryConnection.trim() : ''
  if (checkoutAlias && !connections?.some(connection =>
    connection.id === connectionIds[checkoutAlias] && connection.scope === 'project' &&
    connection.provider === 'github' && connection.authMode === 'key' && !connection.endpoint))
    return `Kimlik bilgisi eşlemelerinde ${checkoutAlias} için proje kapsamlı bir GitHub depo okuma anahtarı seçip akışı yeniden yayımlayın.`
  const checkoutGrantId = trigger?.repositoryGrantId ?? (checkoutAlias ? undefined : checkout.repositoryGrantId)
  const shared = (alias: string, provider: string) => connections?.some(connection =>
    connection.id === connectionIds[alias] && connection.provider === provider && connection.scope === 'project' &&
    (!connection.authMode || connection.authMode === 'key') && (provider !== 'github' || !connection.endpoint))
  const missingAgent = graph.nodes.find(node => {
    if ((node.type !== 'coder' && node.type !== 'reviewer') || node.config.profileId) return false
    const agent = typeof node.config.agent === 'string' ? node.config.agent : 'codex'
    const alias = typeof node.config.connection === 'string' ? node.config.connection : agent
    return !shared(alias, agent)
  })
  if (missingAgent) {
    const provider = typeof missingAgent.config.agent === 'string' ? missingAgent.config.agent : 'codex'
    return `Bağlantılar bölümünde proje kapsamlı bir ${providerNames[provider] ?? provider} bağlantısı ekleyin. Birden fazla bağlantı varsa proje varsayılanını seçin. Akışta sabit eşleme yoksa varsayılan yayımlanan sürümde de geçerli olur.`
  }
  const hasGrant = (id: unknown, purpose: 'checkout' | 'pull-request') =>
    repositoryGrants(resources ?? [], purpose, checkout).some(grant => grant.id === id && !grant.ownerId)
  if (checkoutGrantId && !hasGrant(checkoutGrantId, 'checkout'))
    return 'Akışın tetikleyicisinde bir proje depo okuma izni seçip akışı yeniden yayımlayın.'
  if (graph.nodes.some(node => {
    if (node.type !== 'deliver' || !['draft-pr', 'approved-pr', 'merge-pr'].includes(String(node.config.mode))) return false
    const alias = typeof node.config.connection === 'string' ? node.config.connection : pullRequestConnection
    if (node.config.repositoryGrantId) return !hasGrant(node.config.repositoryGrantId, 'pull-request')
    if (!node.config.connection && hasGrant(checkoutGrantId, 'pull-request')) return false
    return !shared(alias, 'github')
  })) return 'Teslimat adımına proje kapsamlı bir çekme isteği yazma izni veya bağlantısı ekleyip akışı yeniden yayımlayın.'
}

function TriggerDialog({ project, flows, resources, connections, onEditFlow, onClose, onAdded, onSetUpAutomation }: {
  project: Project; flows: Flow[]; resources?: IntegrationResource[]; connections?: Connection[]
  onEditFlow: (id: string) => void; onClose: () => void; onAdded: () => void
  onSetUpAutomation?: (id: string) => void
}) {
  const [form, setForm] = useState({ name: undefined as string | undefined, flowId: flows[0]?.id ?? '', secret: '', provider: 'generic', taskResourceId: '' })
  const [filter, setFilter] = useState<TriggerFilter>({})
  const action = useAction()
  const flow = flows.find(flow => flow.id === form.flowId)
  const published = useResource<PublishedLaunchFlow>(flow ? projectPath(project.id, `/flows/${flow.id}/published?scope=project`) : null, String(flow?.publishedVersion))
  const graph = published.value?.graph
  const issueTask = Boolean(graph && usesGitHubIssueTask(graph.nodes))
  const source = published.value?.source ?? (graph && workflowRepository(graph.nodes, resources)) ?? project.source
  const repository = issueTask ? githubRepository(source) : undefined
  const repositoryName = repository && `${repository.owner}/${repository.name}`
  const issueProblem = issueTask && published.value ? issueTriggerProblem(published.value, source, connections, resources) : undefined
  const name = form.name ?? (issueTask ? 'GitHub görevi açıldı' : '')
  const provider = issueTask ? 'github' : form.provider
  const events = triggerEvents[provider]
  const destinations = issueTask ? [] : (resources ?? []).filter(item => item.kind === 'task' && !item.ownerId &&
    item.provider === (form.provider === 'azure' ? 'azure-devops' : form.provider) && (item.provider !== 'jira' || item.config.siteUrl))
  const chooseFlow = <label>Akış<select required value={form.flowId} onChange={event => {
    setForm({ ...form, flowId: event.target.value, provider: 'generic', taskResourceId: '' })
    setFilter({})
  }}>{flows.map(flow => <option value={flow.id} key={flow.id}>{flow.name}</option>)}</select></label>
  if (onSetUpAutomation && (issueTask || publishedGitHubIssueIntake(flow))) return <Modal title="Tetikleyici ekle" onClose={onClose}>
    <div className="stack-compact">
      {chooseFlow}
      <Button type="button" onClick={() => onSetUpAutomation(form.flowId)}>GitHub otomasyonunu aç</Button>
    </div>
  </Modal>
  function save() {
    void action.act(async () => {
      if (!published.value || published.pending || issueProblem) return
      const selected = issueTask ? { event: 'opened', repository: repositoryName, label: filter.label?.trim() || undefined }
        : Object.fromEntries(triggerFieldNames.flatMap(field => filter[field]?.trim() ? [[field, filter[field]?.trim()]] : []))
      await request(projectPath(project.id, '/triggers'), 'POST', {
        ...form, name, provider, taskResourceId: issueTask ? undefined : form.taskResourceId || undefined, filter: selected,
      })
      onAdded()
    })
  }

  return <Modal title="Tetikleyici ekle" onClose={onClose} canClose={!action.busy}>
    <StepForm busy={action.busy} onSubmit={save} submit="Tetikleyiciyi kaydet" submitDisabled={!published.value || published.pending || Boolean(issueProblem)}
      footer={<Feedback error={action.error || published.error} />} steps={[
        { id: 'flow', title: 'Akış ve kaynak', blocked: !published.value || published.pending, content: <>
          <label>Tetikleyici adı<input required value={name} onChange={event => setForm({ ...form, name: event.target.value })} /></label>
          {chooseFlow}
          {published.pending && <Loading />}
          {graph && <label>Kaynak<select value={provider} disabled={issueTask}
            onChange={event => { setForm({ ...form, provider: event.target.value, taskResourceId: '' }); setFilter({}) }}>
            {(issueTask ? ['github'] : ['generic', 'task', 'github', 'jira', 'azure']).map(provider => <option value={provider} key={provider}>{providerNames[provider]}</option>)}
          </select></label>}
          {destinations.length > 0 && <label>Görev kaynağı (isteğe bağlı)<select value={form.taskResourceId} onChange={event => setForm({ ...form, taskResourceId: event.target.value })}>
            <option value="">Sağlayıcı göreviyle eşleme yapma</option>
            {destinations.map(item => <option value={item.id} key={item.id}>{item.name}</option>)}
          </select></label>}
        </> },
        { id: 'event', title: 'Olay ve anahtar', content: <>
          {issueTask ? <>
            <p className="muted wrap-anywhere">Depo <strong>{repositoryName}</strong> · Olay <strong>Issue açıldı</strong></p>
            <p className="muted">Tetikleyiciyi kaydettikten sonra Tetikleyiciler sayfasındaki GitHub kurulum adımlarını izleyin.</p>
            <label>Etiket (isteğe bağlı)<input value={filter.label ?? ''} maxLength={200} onChange={event => setFilter({ label: event.target.value })} /></label>
            {issueProblem && <><Feedback error={issueProblem} /><button type="button" className="text-button justify-self-start"
              onClick={() => onEditFlow(form.flowId)}>Akış düzenleyicisini aç</button></>}
          </> : graph && <details><summary>Olay filtreleri</summary><div className="stack-compact mt-2">
            <p className="muted">Doldurduğunuz alanlar olay verisiyle birebir eşleşmelidir.</p>
            {triggerFieldNames.map(field => <label key={field}>{triggerFieldLabel(field, form.provider)}{field === 'event' && events
              ? <select value={filter.event ?? ''} onChange={event => setFilter({ ...filter, event: event.target.value })}>
                <option value="">{events[0][1]} (varsayılan)</option>
                {events.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
              </select>
              : <input value={filter[field] ?? ''} maxLength={200} onChange={event => setFilter({ ...filter, [field]: event.target.value })} />}</label>)}
          </div></details>}
          <label>Webhook anahtarı<input required minLength={16} type="password" autoComplete="off" value={form.secret} onChange={event => setForm({ ...form, secret: event.target.value })} /></label>
          <p className="muted">En az 16 karakter kullanın ve aynı anahtarı olay kaynağına tanımlayın.</p>
        </> },
      ]} />
  </Modal>
}

function TaskTriggerDialog({ project, trigger, onClose, onRun }: { project: Project; trigger: Trigger; onClose: () => void; onRun: (id: string) => void }) {
  const [eventId, setEventId] = useState(`task-${Date.now()}`)
  const [text, setText] = useState('{\n  "title": "",\n  "description": ""\n}')
  const action = useAction()
  const [filtered, setFiltered] = useState(false)
  return <Modal title="Tetikleyiciye görev gönder" onClose={onClose}><form onSubmit={event => {
    event.preventDefault()
    setFiltered(false)
    void action.act(async () => {
      const result = await request<{ runId: string } | undefined>(projectPath(project.id, `/triggers/${trigger.id}/fire`), 'POST', { eventId, input: JSON.parse(text) })
      if (result) onRun(result.runId)
      else setFiltered(true)
    })
  }}><label>Olay kimliği<input required value={eventId} onChange={event => setEventId(event.target.value)} /></label><label>Görev girdisi (JSON)<textarea required className="code-input" rows={5} value={text} onChange={event => setText(event.target.value)} /></label><Feedback error={action.error} success={filtered ? 'Görev filtrelerle eşleşmedi. Çalıştırma başlatılmadı.' : undefined} /><button type="submit" className="button primary" disabled={action.busy}>Görev gönder</button></form></Modal>
}
