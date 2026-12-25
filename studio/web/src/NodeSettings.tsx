import { useId, useState } from 'react'
import type { AgentProfile, Bindings, Connection, Flow, Graph, GraphNode, NodeType, Project, Source } from './api'
import { projectPath } from './api'
import { sameSource } from '@/lib/github-source'
import type { GitHubSourcePreference } from '@/lib/github-source'
import { DeliveryChoice } from './DeliveryChoice'
import { gitDeliveryProvider, isPullRequestDelivery } from '@/lib/workflow-source'
import type { WorkflowRepositoryChoice } from '@/lib/workflow-source'
import { deliveryAccessOptions, eligibleRepositoryGrants, repositoryKeys, resourceScope } from '@/lib/workflow-access'
import type { DeliveryAccess, MemberDeliveryBinding } from '@/lib/workflow-access'
import { ActionSettings } from './LifecycleActions'
import type { IntegrationResource, LifecycleAction } from './LifecycleActions'
import { agents, providerNames, pullRequestConnection } from './catalog'
import { Feedback, useResource } from './ui'
import { WorkflowRepositoryField, workflowSourceLabel } from './WorkflowRepositoryField'

export interface JsonBuffer { text: string; invalid: boolean }
type JsonFields = { buffers: Record<string, JsonBuffer>; onBuffer: (key: string, buffer?: JsonBuffer) => void }
type SourceFields = { sources: GraphNode[] }

export function textValue(value: unknown) { return typeof value === 'string' ? value : '' }

function councilAlias(config: GraphNode['config'], provider: 'codex' | 'claude') {
  const aliases = config.connections as Record<string, unknown> | undefined
  return textValue(aliases?.[provider]) || provider
}

function JsonValue({ label, value, onChange, buffer, onBuffer }: { label: string; value: unknown; onChange: (value: unknown) => void; buffer?: JsonBuffer; onBuffer: (buffer: JsonBuffer) => void }) {
  const text = buffer?.text ?? (value === undefined ? '' : JSON.stringify(value, null, 2))
  return <div><label>{label}<textarea className="code-input" rows={3} value={text} onChange={event => {
    const next = event.target.value
    try {
      onChange(next.trim() ? JSON.parse(next) : undefined)
      onBuffer({ text: next, invalid: false })
    } catch { onBuffer({ text: next, invalid: true }) }
  }} aria-invalid={buffer?.invalid || undefined} /></label><Feedback error={buffer?.invalid ? 'Geçerli bir JSON değeri girin.' : undefined} /></div>
}

function SourceSelect({ value, onChange, sources }: { value?: string; onChange: (source?: string) => void } & SourceFields) {
  return <label>Kaynak adım<select value={value ?? ''} onChange={event => onChange(event.target.value || undefined)}>
    <option value="">Görev girdisi</option>
    {value && !sources.some(source => source.id === value) && <option value={value}>Bağlı olmayan adım ({value})</option>}
    {sources.map(source => <option key={source.id} value={source.id}>{source.label || source.type} ({source.id})</option>)}
  </select></label>
}

type RepositoryFields = {
  project: Project; repository?: Source; repositoryConnections: Connection[]; bindings: Bindings; canEditRepository: boolean
  checkoutGrantId?: string; accessDisabled: boolean
  onRepository: (choice?: WorkflowRepositoryChoice) => void; onOpenTriggers: () => void
  onRepositoryRef: (ref?: string) => void
  onRepositoryGrant: (grant: IntegrationResource) => void
  preferPullRequest: boolean
}

function useProjectCheckoutConnection(project: Project, source: Source, connections: Connection[], inherit: boolean) {
  const saved = useResource<GitHubSourcePreference>(inherit && gitDeliveryProvider(source) === 'github' && sameSource(source, project.source)
    ? projectPath(project.id, '/github-source') : null).value
  if (!saved?.source || !sameSource(source, saved.source)) return
  return connections.find(connection => connection.id === saved.connectionId && connection.provider === 'github' &&
    (connection.authMode === 'key' || connection.authMode === 'github_app') && !connection.endpoint)
}

function TriggerRepository({ project, repository, repositoryConnections, bindings, canEditRepository, onRepository, onRepositoryRef, onRepositoryGrant, onOpenTriggers,
  checkoutGrantId, accessDisabled, preferPullRequest, resources, config, onConfig }: RepositoryFields & {
  resources: IntegrationResource[]; config: GraphNode['config']; onConfig: (config: GraphNode['config']) => void
}) {
  const issueTask = config.githubIssueTask === true
  const source = repository ?? project.source
  const alias = textValue(config.repositoryConnection)
  const grant = eligibleRepositoryGrants(resources, 'checkout', source, issueTask).find(item => item.id === checkoutGrantId)
  const inherited = useProjectCheckoutConnection(project, source, repositoryConnections, !issueTask && !checkoutGrantId && !alias)
  const selected = repositoryKeys(repositoryConnections, source, issueTask).find(connection => connection.id === bindings[alias]) ?? inherited
  return <>
    <p className="muted">{issueTask ? 'Bağlı depoda açılan GitHub görevi bu adımı başlatır.' : 'Panel görevi veya bağlı webhook olayı bu adımı başlatır.'}</p>
    <WorkflowRepositoryField project={project} repository={repository} canEdit={canEditRepository}
      resources={resources} connections={repositoryConnections} issueTask={issueTask} onSelect={onRepository}
      onRef={onRepositoryRef} onRepositoryGrant={onRepositoryGrant} preferPullRequest={preferPullRequest}
      preferredConnectionId={selected?.authMode === 'key' && selected.provider === 'github' ? selected.id : undefined} />
    {checkoutGrantId ? <p className="muted wrap-anywhere">Depo okuma izni <strong>{grant?.name ?? 'Kullanılamıyor'}</strong>
      {grant && <> · {resourceScope(grant.ownerId ? 'personal' : 'project')}</>}</p>
      : selected ? <p className="muted wrap-anywhere">Depo okuma bağlantısı <strong>{selected.name}</strong> · {resourceScope(selected.scope)}</p>
      : alias && <p className="muted">Depo okuma bağlantısı kullanılamıyor.</p>}
    {canEditRepository && !checkoutGrantId && (repository || alias || (issueTask && !project.source.repositoryGrantId)) &&
      <details><summary>Gelişmiş depo erişimi</summary><label>Depo okuma bağlantı adı (isteğe bağlı)<input value={alias} disabled={accessDisabled}
        onChange={event => onConfig({ ...config, repositoryConnection: event.target.value || undefined })} /></label></details>}
    {project.role === 'owner' && <button type="button" className="text-button justify-self-start" onClick={onOpenTriggers}>Tetikleyicileri ayarla</button>}
  </>
}

function DeliveryAccessField({ config, source, project, issueTask, checkoutGrantId, resources, repositoryConnections, bindings,
  accessDisabled, memberBinding, onChange }: Pick<RepositoryFields, 'project' | 'checkoutGrantId' | 'repositoryConnections' | 'bindings' | 'accessDisabled'> & {
  config: GraphNode['config']; source: Source; issueTask: boolean; resources: IntegrationResource[]
  memberBinding?: MemberDeliveryBinding; onChange: (choice?: DeliveryAccess) => void
}) {
  const { selected, automatic, unavailable, options, needsProjectAccess, sharedBySteps, canReset } = deliveryAccessOptions({
    config, source, role: project.role, issueTask, checkoutGrantId, resources, connections: repositoryConnections, bindings, memberBinding,
  })
  const disabled = accessDisabled || (!options.length && !(selected && canReset))
  return <>
    <label>Çekme isteği yazma izni<select value={selected} disabled={disabled} onChange={event =>
      onChange(options.flatMap(group => group.items).find(item => item.value === event.target.value)?.choice)}>
      <option value="" disabled={Boolean(selected && !canReset)}>{automatic}</option>
      {unavailable && <option value={selected} disabled>{unavailable}</option>}
      {options.map(group => <optgroup key={group.label} label={group.label}>{group.items.map(item =>
        <option key={item.value} value={item.value}>{item.label}</option>)}</optgroup>)}
    </select></label>
    {needsProjectAccess &&
      <p className="muted">Bağlantılar bölümünde proje kapsamlı bir GitHub erişim anahtarı ekleyin veya bu depo için proje kapsamlı yazma izni oluşturun.</p>}
    {sharedBySteps && <p className="muted">Bu eşlemeyi birden fazla adım kullanır. Kişisel anahtarınızı Kimlik bilgisi eşlemeleri bölümünde seçebilirsiniz.</p>}
  </>
}

const agentCapable = (provider: string) => provider === 'codex' || provider === 'claude'
const timeoutRange = { min: 2, max: 25, fallback: 15 }
const budgetRange = { min: 0.5, max: 50, fallback: 5 }

/** Prompt execution: the agent-only fields are removed, the owner may be asked again. */
function promptMode(): GraphNode['config'] {
  return { execution: 'prompt', agentLimits: undefined, agentOnIntake: undefined }
}

function LimitField({ label, unit, value, min, max, onCommit }: {
  label: string; unit: string; value: number; min: number; max: number; onCommit: (value: number) => void
}) {
  const [draft, setDraft] = useState<string>()
  const text = draft ?? String(value).replace('.', ',')
  const parsed = Number(text.replace(',', '.'))
  const invalid = draft !== undefined && !(text.trim() && parsed >= min && parsed <= max)
  const hint = useId()
  return <label>{label} ({unit})
    <input type="text" inputMode="decimal" value={text} aria-invalid={invalid || undefined}
      aria-describedby={invalid ? hint : undefined}
      onChange={event => {
        setDraft(event.target.value)
        const next = Number(event.target.value.replace(',', '.'))
        if (event.target.value.trim() && next >= min && next <= max) onCommit(next)
      }} onBlur={() => setDraft(undefined)} />
    {invalid && <span id={hint} className="field-error" role="alert">{min} ile {max} arasında olmalı.</span>}
  </label>
}

function CoderMode({ config, profileSelected, onConfig }: { config: GraphNode['config']; profileSelected: boolean; onConfig: (config: GraphNode['config']) => void }) {
  const name = useId()
  const hint = `${name}-hint`
  const provider = textValue(config.agent) || 'codex'
  const agent = config.execution === 'agent'
  const reason = profileSelected ? 'Ajan profili seçiliyken ajan modu kullanılamaz.'
    : !agentCapable(provider) ? 'Ajan modu yalnızca Codex ve Claude ile kullanılabilir.' : undefined
  const interaction = textValue(config.interaction) || (agent ? 'autonomous' : 'ask')
  const limits = (config.agentLimits ?? {}) as { timeoutSeconds?: number; maxBudgetUsd?: number }
  const setLimit = (key: 'timeoutSeconds' | 'maxBudgetUsd', value: number) =>
    onConfig({ ...config, agentLimits: { ...limits, [key]: value } })
  const modes = [
    { id: 'agent', title: 'Ajan modu', unavailable: reason, description: 'Kodlayıcı deponun kopyasında dosyaları kendisi okur, düzenler ve testleri çalıştırır. Yalnızca Codex ve Claude.' },
    { id: 'prompt', title: 'Prompt modu', description: 'Studio ilgili dosyaları modele gönderir, model bir değişiklik farkı döner.' },
  ]
  return <>
    <fieldset className="delivery-choice">
      <legend>Çalışma şekli</legend>
      <div className="delivery-choice-cards">
        {modes.map(mode => {
          const id = `${name}-${mode.id}`
          const selected = (mode.id === 'agent') === agent
          return <label className="delivery-card" key={mode.id} data-selected={selected ? 'true' : undefined} data-unavailable={mode.unavailable && !selected ? 'true' : undefined}>
            <input type="radio" name={name} value={mode.id} checked={selected} disabled={Boolean(mode.unavailable) && !selected}
              aria-labelledby={`${id}-title`} aria-describedby={`${id}-description`}
              onChange={() => onConfig(mode.id === 'agent'
                ? { ...config, execution: 'agent', interaction: 'autonomous', agent: provider, connection: textValue(config.connection) || provider }
                : { ...config, ...promptMode() })} />
            <span className="delivery-card-body"><strong id={`${id}-title`}>{mode.title}</strong>
              <span id={`${id}-description`}>{mode.description}{mode.unavailable && !selected && <em> {mode.unavailable}</em>}</span></span>
          </label>
        })}
      </div>
    </fieldset>
    <fieldset className="segmented-field">
      <legend>Etkileşim</legend>
      <div className="segmented">
        {[['autonomous', 'Soru sormadan'], ['ask', 'Gerektiğinde sor']].map(([value, label]) => <label key={value}>
          <input type="radio" name={`${name}-interaction`} value={value} checked={interaction === value} disabled={agent && value === 'ask'}
            aria-describedby={agent && value === 'ask' ? hint : undefined}
            onChange={() => onConfig({ ...config, interaction: value })} />{label}</label>)}
      </div>
      {agent && <p className="muted" id={hint}>Ajan modunda kodlayıcı soru soramaz.</p>}
    </fieldset>
    {agent && <>
      <LimitField label="Süre sınırı" unit="dakika" min={timeoutRange.min} max={timeoutRange.max}
        value={(limits.timeoutSeconds ?? timeoutRange.fallback * 60) / 60} onCommit={minutes => setLimit('timeoutSeconds', Math.round(minutes * 60))} />
      {provider === 'claude' && <LimitField label="Maliyet sınırı" unit="$" min={budgetRange.min} max={budgetRange.max}
        value={limits.maxBudgetUsd ?? budgetRange.fallback} onCommit={dollars => setLimit('maxBudgetUsd', dollars)} />}
      {provider !== 'claude' && <p className="muted">Codex'te yalnızca süre sınırı uygulanır.</p>}
      <label className="checkbox-row"><input type="checkbox" checked={config.agentOnIntake === true}
        onChange={event => onConfig({ ...config, agentOnIntake: event.target.checked ? true : undefined })} /> Dışarıdan gelen görevlerde de ajan modu</label>
      <p className="muted">Jira, GitHub issue ve webhook ile başlayan çalıştırmalar varsayılan olarak prompt moduna geçer. Bu görevlerin metnini dışarıdan biri yazabilir.</p>
    </>}
  </>
}

export function NodeSettings({ node, issueTask, profiles, onConfig, onActionChange, onDeliveryAccess, memberBinding, buffers, onBuffer, sources, actions, resources, onResources, subflows, ...repositoryFields }: {
  node: GraphNode; issueTask: boolean; profiles: AgentProfile[]; onConfig: (config: GraphNode['config']) => void
  onActionChange: (config: GraphNode['config'], provider?: string) => void
  onDeliveryAccess: (choice?: DeliveryAccess) => void; memberBinding?: MemberDeliveryBinding
  actions: LifecycleAction[]; resources: IntegrationResource[]; onResources: () => void
  subflows: Flow[]
} & JsonFields & SourceFields & RepositoryFields) {
  const config = node.config
  const stepDescription = useId()
  function change(key: string, value: unknown) { onConfig({ ...config, [key]: value }) }
  function text(label: string, key: string, placeholder?: string) { return <label>{label}<input value={textValue(config[key])} placeholder={placeholder} onChange={event => change(key, event.target.value || undefined)} /></label> }
  function area(label: string, key: string) { return <label>{label}<textarea rows={3} value={textValue(config[key])} onChange={event => change(key, event.target.value)} /></label> }
  function json(label: string, key: string) { return <JsonValue label={label} value={config[key]} onChange={value => change(key, value)} buffer={buffers[key]} onBuffer={buffer => onBuffer(key, buffer)} /> }
  function select(label: string, key: string, options: Record<string, string>, fallback: string, onSelect = (value: string) => change(key, value)) {
    return <label>{label}<select value={textValue(config[key]) || fallback} onChange={event => onSelect(event.target.value)}>{Object.entries(options).map(([value, name]) => <option key={value} value={value}>{name}</option>)}</select></label>
  }

  switch (node.type) {
    case 'trigger': return <TriggerRepository {...repositoryFields} resources={resources} config={config} onConfig={onConfig} />
    case 'action': return <ActionSettings node={node} actions={actions} resources={resources} sources={sources} buffers={buffers} onBuffer={onBuffer} onChange={onActionChange} onResources={onResources} />
    case 'join': return <p className="muted">Bağlanan etkin dallar tamamlandığında sonraki adımlar çalışır.</p>
    case 'subflow': {
      const flowId = textValue(config.flowId)
      const target = subflows.find(flow => flow.id === flowId)
      return <>
        <label>Yayımlanmış alt akış<select value={flowId} onChange={event => {
          const next = subflows.find(flow => flow.id === event.target.value)
          onConfig({ flowId: next?.id, version: next?.publishedVersion, inputs: config.inputs ?? {} })
        }}>
          <option value="">Akış seçin</option>
          {flowId && !target && <option value={flowId}>Mevcut alt akış · {flowId}</option>}
          {subflows.map(flow => <option value={flow.id} key={flow.id}>{flow.name} · son yayımlanan v{flow.publishedVersion}</option>)}
        </select></label>
        {flowId && <label>Sabit alt akış sürümü<input type="number" min={1} max={target?.publishedVersion ?? undefined}
          value={typeof config.version === 'number' ? config.version : ''} onChange={event =>
            change('version', Number.isInteger(event.target.valueAsNumber) ? event.target.valueAsNumber : undefined)} /></label>}
        {json('Alt akış girdileri (JSON)', 'inputs')}
        <p className="muted">Önceki adım çıktısı için girdi alanına <code>{'{"from":"adım-kimliği","path":"alan"}'}</code> yazabilirsiniz.</p>
      </>
    }
    case 'council': {
      const solo = config.mode === 'codex-only'
      const aliases = config.connections as Record<string, unknown> | undefined
      return <>
        <div className="grid gap-1.5">
          <label>Katılımcılar<select aria-describedby={stepDescription} value={solo ? 'codex-only' : 'pair'} onChange={event => {
            change('mode', event.target.value === 'codex-only' ? 'codex-only' : undefined)
          }}>
            <option value="pair">Codex ve Claude Code</option>
            <option value="codex-only">Yalnızca Codex</option>
          </select></label>
          <p className="muted" id={stepDescription}>{solo ? 'Codex tek bir tasarım önerisi hazırlar.' : 'Codex ve Claude Code tasarımı tartışır ve ortak karar arar.'}</p>
        </div>
        {area('Konsey istemi', 'prompt')}
        {(solo ? ['codex'] : ['codex', 'claude']).map(provider => <label key={provider}>{providerNames[provider]} bağlantı adı<input
          value={textValue(aliases?.[provider])} placeholder={provider} onChange={event => {
            change('connections', { ...aliases, [provider]: event.target.value || undefined })
          }} />
        </label>)}
        <details><summary>Model ve depo erişimi</summary><div className="stack-compact">
          {text('Codex modeli', 'codexModel')}{!solo && text('Claude modeli', 'claudeModel')}{text('Özel depo bağlantı adı', 'sourceConnection')}
        </div></details>
      </>
    }
    case 'coder': case 'reviewer': case 'staff': {
      const staff = node.type === 'staff'
      const profileId = textValue(config.profileId)
      const options = profiles.filter(profile => profile.role === node.type)
      const selected = options.find(profile => profile.id === profileId)
      function selectProfile(profile?: AgentProfile) {
        onConfig({ ...config, ...(node.type === 'coder' ? promptMode() : {}), profile: undefined, profileId: profile?.id, profileRevision: profile?.revision,
          agent: profile || staff ? undefined : 'codex', connection: profile || staff ? undefined : 'codex', model: undefined })
      }
      return <>
        <label>Ajan profili<select value={profileId} onChange={event => selectProfile(options.find(profile => profile.id === event.target.value))}>
          <option value="">{staff ? 'Özel ajan profili seçin' : 'Elle yapılandır'}</option>
          {profileId && !selected && <option value={profileId} disabled>Profil bulunamadı</option>}
          {options.map(profile => <option key={profile.id} value={profile.id}>{profile.name} ({staff ? profile.roleTitle || 'Özel ajan' : providerNames[profile.agent]})</option>)}
        </select></label>
        {!options.length && !profileId && <p className="muted">Bu rol için Ajanlarım bölümünden bir profil oluşturabilirsiniz.</p>}
        {selected && selected.revision !== config.profileRevision && <div>
          <p className="muted">Profilin yeni sürümü var. Yayımlamadan önce güncel sürümü seçin.</p>
          <button type="button" className="text-button" onClick={() => selectProfile(selected)}>Güncel profili seç</button>
        </div>}
        {!staff && !profileId && <label>Ajan<select value={textValue(config.agent) || 'codex'} onChange={event => {
          const provider = event.target.value
          onConfig({ ...config, ...(node.type === 'coder' && !agentCapable(provider) ? promptMode() : {}), agent: provider, connection: provider })
        }}>{agents.filter(agent => agent.active).map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}</select></label>}
        {node.type === 'coder' && <CoderMode config={config} profileSelected={Boolean(profileId)} onConfig={onConfig} />}
        {area(node.type === 'coder' ? 'Uygulama istemi' : staff ? 'Görev istemi' : 'İnceleme istemi', 'prompt')}
        {!staff && !profileId && text('Bağlantı adı', 'connection', 'codex')}
        {!staff && <details><summary>{profileId ? 'Depo erişimi' : 'Model ve depo erişimi'}</summary><div className="stack-compact">
          {!profileId && text('Model kimliği (isteğe bağlı)', 'model')}{text('Özel depo bağlantı adı', 'sourceConnection')}
        </div></details>}
      </>
    }
    case 'agent': return <>{text('Model kimliği', 'model', 'gpt-4.1-mini')}{area('Model istemi', 'prompt')}{text('Bağlantı adı', 'connection', 'api')}</>
    case 'test': {
      const recipe = textValue(config.recipe)
      return <>
        <label>Test türü<select aria-describedby={recipe === 'project' || recipe === 'weatherforecast' ? stepDescription : undefined}
          value={recipe || 'command'} onChange={event => {
          const mode = event.target.value
          onBuffer('command')
          onConfig({ sourceConnection: config.sourceConnection, ...(mode === 'command' ? { command: '' } : { recipe: mode }) })
        }}>
          <option value="project">Proje kabul testleri</option>
          <option value="weatherforecast">WeatherForecast HTTP doğrulaması</option>
          <option value="command">Komut</option>
          {recipe && recipe !== 'project' && recipe !== 'weatherforecast' && <option value={recipe} disabled>Desteklenmeyen tarif ({recipe})</option>}
        </select></label>
        {recipe === 'project' ? <p className="muted text-sm" id={stepDescription}>Kodlayıcı, görev ve konseyin kabul ölçütlerine göre proje testlerini hazırlar. Studio, bu testleri kodun son sürümünde çalıştırır.</p> : null}
        {recipe === 'weatherforecast' ? <>
          <p className="muted text-sm" id={stepDescription}>Hazır GET ve POST kontrolleri çalışır. Projede ek kabul testleri varsa onlar da doğrulanır.</p>
          {text('Proje yolu', 'project', 'src/WeatherForecast.csproj')}
        </> : null}
        {!recipe ? Array.isArray(config.command) || buffers.command ? json('Komut ve argümanlar (JSON)', 'command') : text('Test komutu', 'command', 'dotnet test') : null}
        {text('Özel depo bağlantı adı (isteğe bağlı)', 'sourceConnection')}
      </>
    }
    case 'deliver': {
      const source = repositoryFields.repository ?? repositoryFields.project.source
      const pullRequest = isPullRequestDelivery(node)
      return <>
      <DeliveryChoice legend="Teslimat türü" modes={['diff', 'draft-pr', 'approved-pr', 'merge-pr']} value={textValue(config.mode) || 'diff'}
        onChange={mode => onConfig({ ...config, mode, repositoryGrantId: mode === 'diff' ? undefined : config.repositoryGrantId })} />
      {pullRequest && <>
        <p className="muted wrap-anywhere">Teslimat deposu <strong>{workflowSourceLabel(source)}</strong></p>
        <DeliveryAccessField {...repositoryFields} config={config} source={source} resources={resources} issueTask={issueTask}
          memberBinding={memberBinding} onChange={onDeliveryAccess} />
        {config.mode === 'merge-pr' && <p className="muted">Studio başarılı test ve incelemeden sonra birleştirmeyi dener. Dal koruması ve sağlayıcı denetimleri uygulanır. Çakışmada iki ek düzeltme turuna kadar kodlayıcı, test ve inceleme yeniden çalışabilir.</p>}
        {text('Başlık', 'title')}{text('Hedef dal', 'base', 'Deponun varsayılan dalı')}{area('Açıklama', 'body')}
      </>}
      <details><summary>Gelişmiş depo erişimi</summary><div className="stack-compact">
        {pullRequest && !config.repositoryGrantId && <label>Yazma bağlantısı adı (isteğe bağlı)<input value={textValue(config.connection)}
          placeholder={pullRequestConnection} disabled={repositoryFields.accessDisabled}
          onChange={event => change('connection', event.target.value || undefined)} /></label>}
        {text('Özel depo bağlantı adı (isteğe bağlı)', 'sourceConnection')}
      </div></details>
      </>
    }
    case 'transform': return <>
      <SourceSelect sources={sources} value={textValue(config.source)} onChange={value => change('source', value)} />
      {text('Girdi alanı yolu', 'path', 'task.title')}{json('Sabit değer (JSON)', 'value')}
      <label className="flex items-center gap-2"><input type="checkbox" checked={config.parseJson === true}
        onChange={event => change('parseJson', event.target.checked || undefined)} /> Metin çıktısını JSON olarak ayrıştır</label>
    </>
    case 'condition': return <>
      {text('Alan yolu', 'path', 'task.priority')}
      {select('Karşılaştırma', 'operator', { equals: 'Eşitse', notEquals: 'Eşit değilse', exists: 'Alan varsa', truthy: 'Değer doğruysa' }, 'equals', operator => {
        if (operator === 'exists' || operator === 'truthy') onBuffer('value')
        change('operator', operator)
      })}
      <SourceSelect sources={sources} value={textValue(config.source)} onChange={value => change('source', value)} />
      {config.operator !== 'exists' && config.operator !== 'truthy' && json('Karşılaştırılacak değer (JSON)', 'value')}
    </>
    case 'approval': return <>{area('Onay sorusu', 'prompt')}<p className="muted">Onay ve ret yollarını tuvalde ayrı çıkışlara bağlayabilirsiniz.</p></>
    case 'http': return <>
      {text('Uç nokta adresi', 'url', 'https://…')}
      {select('Yöntem', 'method', { GET: 'GET', POST: 'POST', PUT: 'PUT', PATCH: 'PATCH', DELETE: 'DELETE', HEAD: 'HEAD', OPTIONS: 'OPTIONS' }, 'GET')}
      <label>Beklenen durum kodu<input type="number" min="100" max="599" value={typeof config.expectedStatus === 'number' ? config.expectedStatus : ''} onChange={event => change('expectedStatus', event.target.value ? Number(event.target.value) : undefined)} /></label>
      {text('HTTP bağlantı adı (isteğe bağlı)', 'connection', 'http')}
      <HttpBody config={config} onConfig={onConfig} buffers={buffers} onBuffer={onBuffer} sources={sources} />
    </>
  }
}

function HttpBody({ config, onConfig, buffers, onBuffer, sources }: { config: GraphNode['config']; onConfig: (config: GraphNode['config']) => void } & JsonFields & SourceFields) {
  const bodyFrom = config.bodyFrom as { path?: string; source?: string } | undefined
  const [mode, setMode] = useState(bodyFrom ? 'input' : config.body !== undefined || buffers.body ? 'json' : 'none')
  return <div className="stack-compact">
    <label>İstek gövdesi<select value={mode} onChange={event => {
      const next = event.target.value
      setMode(next)
      onBuffer('body')
      onConfig({ ...config, body: next === 'json' ? {} : undefined, bodyFrom: next === 'input' ? {} : undefined })
    }}><option value="none">Gövde gönderme</option><option value="json">Sabit JSON</option><option value="input">Akış verisinden seç</option></select></label>
    {mode === 'json' && <JsonValue label="Sabit istek gövdesi (JSON)" value={config.body} onChange={value => onConfig({ ...config, body: value, bodyFrom: undefined })} buffer={buffers.body} onBuffer={buffer => onBuffer('body', buffer)} />}
    {mode === 'input' && <>
      <SourceSelect sources={sources} value={bodyFrom?.source} onChange={source => onConfig({ ...config, body: undefined, bodyFrom: { ...bodyFrom, source } })} />
      <label>Girdi alanı yolu (isteğe bağlı)<input value={bodyFrom?.path ?? ''} placeholder="Boşsa verinin tamamı" onChange={event => onConfig({ ...config, body: undefined, bodyFrom: { ...bodyFrom, path: event.target.value || undefined } })} /></label>
    </>}
  </div>
}

function providersFor(type: NodeType, config: GraphNode['config'], source?: Source) {
  switch (type) {
    case 'coder': case 'reviewer': return [textValue(config.agent) || 'codex']
    case 'deliver': {
      const provider = gitDeliveryProvider(source)
      return provider ? [provider] : ['github', 'azure-devops']
    }
    case 'http': return ['http']
    case 'agent': return ['openai', 'anthropic']
    default: return []
  }
}

export function connectionAliases(graph: Graph, source?: Source) {
  const aliases = new Map<string, Set<string>>()
  const inactiveCouncilAliases = new Set<string>()
  function add(name: string, providers: string[]) {
    if (!name) return
    const set = aliases.get(name) ?? new Set<string>()
    for (const provider of providers) set.add(provider)
    aliases.set(name, set)
  }
  for (const { type, config } of graph.nodes) {
    const explicit = textValue(config.connection)
    if ((type === 'coder' || type === 'reviewer') && !textValue(config.profileId))
      add(explicit || textValue(config.agent) || 'codex', providersFor(type, config))
    if (type === 'agent') add(explicit || 'openai', providersFor(type, config))
    if (type === 'http') add(explicit, providersFor(type, config))
    if (type === 'deliver' && !textValue(config.repositoryGrantId) &&
      (config.mode === 'draft-pr' || config.mode === 'approved-pr' || config.mode === 'merge-pr')) add(explicit || 'delivery', providersFor(type, config, source))
    const repositoryConnection = textValue(config.repositoryConnection)
    if (type === 'trigger' && repositoryConnection.trim()) {
      const provider = gitDeliveryProvider(source)
      add(repositoryConnection, provider ? [provider] : ['github', 'azure-devops'])
    }
    const sourceConnection = textValue(config.sourceConnection)
    if (sourceConnection.trim()) add(sourceConnection, ['github', 'azure-devops'])
    if (type === 'council') {
      add(councilAlias(config, 'codex'), ['codex'])
      const claude = councilAlias(config, 'claude')
      if (config.mode === 'codex-only') inactiveCouncilAliases.add(claude)
      else add(claude, ['claude'])
    }
  }
  return { aliases, inactiveCouncilAliases }
}

export function BindingFields({ graph, source, connections, bindings, onChange, personalOnly = false, requiredAliases }: { graph: Graph; source?: Source; connections: Connection[]; bindings: Bindings; onChange: (bindings: Bindings, alias: string) => void; personalOnly?: boolean; requiredAliases?: string[] }) {
  const { aliases, inactiveCouncilAliases } = connectionAliases(graph, source)
  const fallbackAliases = requiredAliases ?? Object.keys(bindings).filter(alias => !inactiveCouncilAliases.has(alias))
  for (const alias of fallbackAliases) if (!aliases.has(alias)) aliases.set(alias, new Set())
  if (!aliases.size) return <p className="muted">Akışta bir bağlantı adı tanımlandığında burada görünecek.</p>
  return <div className="stack-compact">{Array.from(aliases, ([alias, providers]) => {
    const options = connections.filter(connection => (!providers.size || providers.has(connection.provider))
      && (!personalOnly || connection.scope === 'personal' || connection.id === bindings[alias]))
    return <label key={alias}>{alias}<select value={bindings[alias] ?? ''} onChange={event => {
      const next = { ...bindings }
      if (event.target.value) next[alias] = event.target.value
      else delete next[alias]
      onChange(next, alias)
    }}>
      <option value="">{requiredAliases?.includes(alias) ? 'Bağlantı seçin' : 'Varsayılan bağlantıyı kullan'}</option>
      {bindings[alias] && !options.some(connection => connection.id === bindings[alias]) && <option value={bindings[alias]}>Erişilemeyen bağlantı</option>}
      {options.map(connection => <option key={connection.id} value={connection.id}>{connection.name} · {providerNames[connection.provider] ?? connection.provider} ({connection.scope === 'project' ? 'Proje' : 'Kişisel'})</option>)}
    </select></label>
  })}</div>
}
