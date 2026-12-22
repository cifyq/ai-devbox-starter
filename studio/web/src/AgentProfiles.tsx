import { useRef, useState } from 'react'
import { ArrowLeft, BookOpen, ChevronDown, CircleCheck, Cable, GitFork, Play, Plus, Sparkles, Terminal, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { AgentProfile, AgentProfileInput, AgentSkill, AgentTest, Connection, McpSelection, NativeAgent, Project } from './api'
import { message, projectPath, request } from './api'
import { agents, providerNames } from './catalog'
import { profileRevisionKey } from './profileState'
import { ConnectionDialog } from './Settings'
import { Empty, Feedback, Loading, Modal, PageTitle, useAction } from './ui'
import './profiles.css'

const roleNames = { coder: 'Kodlayıcı', reviewer: 'İnceleyici', staff: 'Özel ajan' }
const profileIcons = { codex: Terminal, claude: Sparkles, copilot: GitFork }

function endpoint(projectId: string) {
  return projectPath(projectId, '/agent-profiles')
}

export function AgentProfiles({ project, profiles, connections, error, pending, tested, onTested, onUpdate, onRetry, onConnection, onCatalog }: {
  project: Project
  profiles?: AgentProfile[]
  connections: Connection[]
  error?: string
  pending: boolean
  tested: string[]
  onTested: (key: string, passed: boolean) => void
  onUpdate: () => void
  onRetry: () => void
  onConnection: () => void
  onCatalog: () => void
}) {
  const [editing, setEditing] = useState<AgentProfile | 'new'>()
  const [deleting, setDeleting] = useState<AgentProfile>()
  const action = useAction()
  const owner = project.role === 'owner'
  const testKeys = new Set(tested)
  const connectionsById = new Map(connections.map(connection => [connection.id, connection]))
  if (editing && owner) {
    return <ProfileEditor key={editing === 'new' ? 'new' : profileRevisionKey(editing)} project={project} connections={connections}
      profile={editing === 'new' ? undefined : editing}
      onClose={() => setEditing(undefined)} onSaved={() => { setEditing(undefined); onUpdate() }} onConnection={onConnection} />
  }
  return <section className="page agent-profiles">
    <PageTitle title="Ajanlarım" detail="Akışlarda kullanacağınız ajan rollerini, modelleri ve araçları yönetin."
      action={<>
        {owner && <Button type="button" onClick={() => setEditing('new')}><Plus aria-hidden="true" /> Ajan oluştur</Button>}
        <Button type="button" variant="outline" onClick={onCatalog}><BookOpen aria-hidden="true" /> Ajan kataloğu</Button>
      </>} />
    <Feedback error={error} onRetry={onRetry} retrying={pending} />
    {profiles?.length ? <div className="profile-list">{profiles.map(profile => <ProfileCard key={profileRevisionKey(profile)} projectId={project.id}
      profile={profile} connection={connectionsById.get(profile.connectionId)} tested={testKeys.has(profileRevisionKey(profile))}
      onTested={passed => onTested(profileRevisionKey(profile), passed)}
      onEdit={owner ? () => setEditing(profile) : undefined}
      onDelete={owner ? () => setDeleting(profile) : undefined} />)}</div>
      : profiles ? <Empty icon={<Sparkles size={28} aria-hidden="true" />} title="Henüz bir ajan profili yok">
        {owner ? 'İlk profiliniz için Codex, Claude Code veya GitHub Copilot’u seçin.' : 'Proje sahibinin oluşturduğu profiller burada görünür.'}
      </Empty> : !error && <Loading label="Ajan profilleri yükleniyor…" />}
    {deleting && <Modal title="Ajan profilini kaldır" onClose={() => setDeleting(undefined)}>
      <p><strong>{deleting.name}</strong> yeni akışlar için listeden kaldırılacak. Yayımlanmış sürümler kayıtlı ayarlarını kullanır.</p>
      <Feedback error={action.error} />
      <Button variant="destructive" type="button" disabled={action.busy} onClick={() => void action.act(async () => {
        await request(`${endpoint(project.id)}/${deleting.id}`, 'DELETE')
        setDeleting(undefined)
        onUpdate()
      })}>Profili kaldır</Button>
    </Modal>}
  </section>
}

function ProfileCard({ projectId, profile, connection, tested, onTested, onEdit, onDelete }: {
  projectId: string
  profile: AgentProfile
  connection?: Connection
  tested: boolean
  onTested: (passed: boolean) => void
  onEdit?: () => void
  onDelete?: () => void
}) {
  const Icon = profileIcons[profile.agent]
  const [result, setResult] = useState<AgentTest>()
  const action = useAction()
  return <article className="profile-card">
    <header className="agent-card-heading">
      <span className={`agent-mark ${profile.agent}`} aria-hidden="true"><Icon size={19} /></span>
      <div><h2>{profile.name}</h2><p>{providerNames[profile.agent]} <span className="profile-role">{profile.roleTitle || roleNames[profile.role]}</span></p>
        {profile.model && <p className="profile-model">{profile.model}</p>}</div>
      {tested && connection && <span className="subtle-badge active-badge"><CircleCheck size={14} aria-hidden="true" /> Son sürüm test edildi</span>}
    </header>
    <dl className="profile-connection"><dt>Model bağlantısı</dt><dd data-connected={!!connection}>{connection?.name ?? 'Bağlantı bulunamadı'}</dd></dl>
    <div className="profile-capabilities">
      <section>
        <h3><BookOpen size={16} aria-hidden="true" /> Skill’ler</h3>
        <CapabilityList entries={profile.skills.map(skill => ({ key: skill.name, name: skill.name }))} empty="Skill eklenmedi" />
      </section>
      <section>
        <h3><Cable size={16} aria-hidden="true" /> MCP araçları</h3>
        <CapabilityList entries={profile.mcpServers.flatMap(server => server.tools.map(tool => ({ key: `${server.name}:${tool}`, name: tool })))}
          empty="Araç seçilmedi" />
      </section>
    </div>
    <ProfileDetails profile={profile} />
    {onEdit && <div className="button-row profile-actions">
      <Button type="button" variant="outline" className="profile-test" disabled={action.busy} onClick={() => {
        setResult(undefined)
        onTested(false)
        void action.act(async () => {
          const reply = await request<AgentTest>(`${endpoint(projectId)}/${profile.id}/test`, 'POST', { revision: profile.revision })
          if (reply.ok !== true) throw new Error('Ajan doğrulaması tamamlanamadı.')
          setResult(reply)
          onTested(true)
        }, 'Model yanıt verdi ve seçili MCP araçları doğrulandı.')
      }}><Play size={16} aria-hidden="true" /> {action.busy ? 'Test ediliyor…' : 'Bağlantıyı test et'}</Button>
      <Button type="button" variant="outline" onClick={onEdit}>Düzenle</Button>
      <Button type="button" size="icon" variant="ghost" className="danger-quiet" aria-label={`${profile.name} profilini kaldır`} onClick={onDelete}>
        <Trash2 size={17} aria-hidden="true" />
      </Button>
    </div>}
    <Feedback error={action.error} success={result && !profile.mcpServers.length ? 'Model test isteğine yanıt verdi.' : action.success} />
    {result && Object.entries(result.tools).map(([name, tools]) =>
      <div className="profile-tools" key={name}><strong>{name}</strong><ul>{tools.map(tool => <li key={tool}><code>{tool}</code></li>)}</ul></div>)}
  </article>
}

function CapabilityList({ entries, empty }: { entries: Array<{ key: string; name: string }>; empty: string }) {
  if (!entries.length) return <p className="muted">{empty}</p>
  return <ul className="capability-list">
    {entries.slice(0, 2).map(entry => <li key={entry.key}>{entry.name}</li>)}
    {entries.length > 2 && <li className="capability-count">{entries.length - 2} tane daha</li>}
  </ul>
}

function ProfileDetails({ profile }: { profile: AgentProfile }) {
  return <details className="agent-details"><summary>Profil ayrıntıları</summary>
    {profile.instructions && <div className="agent-detail"><h3>Talimat</h3><pre>{profile.instructions}</pre></div>}
    {!!profile.skills.length && <div className="agent-detail"><h3>Skill’ler</h3>{profile.skills.map(skill => <details key={skill.name}><summary>{skill.name}</summary><pre>{skill.content}</pre></details>)}</div>}
    {!!profile.mcpServers.length && <div className="agent-detail"><h3>MCP araçları</h3>{profile.mcpServers.map(server =>
      <div className="profile-tools" key={server.name}><strong>{server.name}</strong><ul>{server.tools.map(tool => <li key={tool}><code>{tool}</code></li>)}</ul></div>)}</div>}
    {!profile.instructions && !profile.skills.length && !profile.mcpServers.length && <p className="muted">Bu profil, seçili modelle rolün varsayılan talimatlarını kullanır.</p>}
  </details>
}

type ServerEntry = { id: string; server: McpSelection }
type SkillEntry = { id: string; skill: AgentSkill }
type ConnectionTarget = { provider: NativeAgent } | { provider: 'mcp'; serverId: string; endpoint: string }
type ProfileFields = Omit<AgentProfileInput, 'skills' | 'mcpServers'>
function initialProfile(profile?: AgentProfile): ProfileFields {
  if (!profile) return { name: '', role: 'coder', agent: 'codex', model: '', instructions: '', connectionId: '' }
  const { name, role, roleTitle, agent, model, instructions, connectionId } = profile
  return { name, role, roleTitle, agent, model, instructions, connectionId }
}

function ProfileEditor({ profile, project, connections, onClose, onSaved, onConnection }: {
  profile?: AgentProfile
  project: Project
  connections: Connection[]
  onClose: () => void
  onSaved: () => void
  onConnection: () => void
}) {
  const [fields, setFields] = useState(() => initialProfile(profile))
  const [skills, setSkills] = useState<SkillEntry[]>(() => (profile?.skills ?? []).map((skill, index) => ({ id: `saved-${index}`, skill })))
  const [servers, setServers] = useState<ServerEntry[]>(() => (profile?.mcpServers ?? []).map((server, index) => ({ id: `saved-${index}`, server })))
  const nextRowId = useRef(0)
  const [connectionTarget, setConnectionTarget] = useState<ConnectionTarget>()
  const [added, setAdded] = useState<Connection[]>([])
  const [openSkill, setOpenSkill] = useState<string>()
  const [openServer, setOpenServer] = useState<string>()
  const action = useAction()
  const shared = [...connections, ...added.filter(item => !connections.some(saved => saved.id === item.id))]
    .filter(connection => connection.scope === 'project')
  const modelConnections = shared.filter(connection => connection.provider === fields.agent)
  const canSave = modelConnections.some(connection => connection.id === fields.connectionId)
  const path = endpoint(project.id)

  function changeServer(id: string, server: McpSelection) {
    setServers(previous => previous.map(entry => entry.id === id ? { id, server } : entry))
  }

  function reserveRowId() {
    return `new-${nextRowId.current++}`
  }

  return <section className="page profile-editor">
    <button className="text-button back-link" type="button" onClick={onClose}><ArrowLeft size={17} aria-hidden="true" /> Ajanlarıma dön</button>
    <PageTitle title={profile ? 'Ajan profilini düzenle' : 'Ajan oluştur'} detail="Ajanın rolünü ve görevlerinde kullanabileceği araçları belirleyin." />
    <form className="profile-form" onSubmit={event => {
      event.preventDefault()
      void action.act(async () => {
        if (!canSave) throw new Error('Bu ajan için bir proje bağlantısı seçin.')
        const skillSizes = skills.map(({ skill }) => new TextEncoder().encode(skill.content).length)
        if (skills.some(({ skill }) => !skill.name.trim() || !skill.content.trim()))
          throw new Error('Her skill için bir ad ve yönerge girin.')
        if (skillSizes.some(size => size > 8192) || skillSizes.reduce((sum, size) => sum + size, 0) > 32768)
          throw new Error('Her skill en fazla 8 KiB, tüm skill metinleri toplam 32 KiB olabilir.')
        if (servers.some(({ server }) => !server.name.trim() || !server.url.trim() || !server.tools.length))
          throw new Error('Her MCP sunucusu için bir ad, adres ve en az bir araç seçin.')
        const body = { ...fields, revision: profile?.revision, name: fields.name.trim(), model: fields.model?.trim() ?? '',
          roleTitle: fields.role === 'staff' ? fields.roleTitle?.trim() : undefined,
          skills: skills.map(({ skill }) => ({ ...skill, name: skill.name.trim() })),
          mcpServers: servers.map(({ server }) => ({ ...server, name: server.name.trim(), url: server.url.trim() })) }
        await request(profile ? `${path}/${profile.id}` : path, profile ? 'PUT' : 'POST', body)
        onSaved()
      })
    }}>
      <fieldset className="profile-block profile-basics" disabled={action.busy}>
        <legend><span className="node-icon blue"><Sparkles size={17} aria-hidden="true" /></span> Ajan ayarları</legend>
        <label>Profil adı<Input required maxLength={120} placeholder="Örn. API Reviewer" value={fields.name} onChange={event => setFields({ ...fields, name: event.target.value })} /></label>
        <div className="two-fields">
          <label>Ajan<select value={fields.agent} onChange={event => setFields({ ...fields, agent: event.target.value as NativeAgent, connectionId: '', model: '' })}>
            {agents.filter(agent => agent.active).map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}
          </select></label>
          <label>Rol<select value={fields.role} onChange={event => setFields({ ...fields, role: event.target.value as AgentProfileInput['role'] })}>
            {Object.entries(roleNames).map(([role, name]) => <option key={role} value={role}>{name}</option>)}
          </select></label>
        </div>
        {fields.role === 'staff' && <label>Rol adı<Input required maxLength={120} placeholder="Örn. Muhasebeci" value={fields.roleTitle ?? ''}
          onChange={event => setFields({ ...fields, roleTitle: event.target.value })} /></label>}
        <div className="profile-connection-field">
          <label>Model bağlantısı<select required value={fields.connectionId} onChange={event => setFields({ ...fields, connectionId: event.target.value })}>
            <option value="">Proje bağlantısı seçin</option>
            {fields.connectionId && !canSave && <option value={fields.connectionId} disabled>Bağlantı bulunamadı</option>}
            {modelConnections.map(connection => <option key={connection.id} value={connection.id}>{connection.name}</option>)}
          </select></label>
          <Button type="button" variant="outline" onClick={() => setConnectionTarget({ provider: fields.agent })}>
            <Plus size={16} aria-hidden="true" /> Bağlantı ekle</Button>
        </div>
        <label>Model (isteğe bağlı)<Input maxLength={160} value={fields.model ?? ''} placeholder="Sağlayıcının varsayılan modeli" onChange={event => setFields({ ...fields, model: event.target.value })} /></label>
        <label>Rol talimatı (isteğe bağlı)<textarea rows={3} maxLength={16_384} value={fields.instructions} placeholder="Örn. Her bulguda dosya konumunu ve doğrulama adımını belirt." onChange={event => setFields({ ...fields, instructions: event.target.value })} /></label>
      </fieldset>
      <fieldset className="profile-block profile-skills" disabled={action.busy}>
        <legend><span className="node-icon violet"><BookOpen size={17} aria-hidden="true" /></span> Skill’ler</legend>
        <p className="muted">Ajanın görevi sırasında okuyacağı Markdown yönergeleri. Bir <code>SKILL.md</code> dosyasını metin olarak içe aktarabilirsiniz.</p>
        {skills.map(({ id, skill }, index) => <SkillEditor key={id} skill={skill} role={fields.role} index={index} open={openSkill === id}
          toggle={() => setOpenSkill(openSkill === id ? undefined : id)}
          onChange={value => setSkills(previous => previous.map(entry => entry.id === id ? { id, skill: value } : entry))}
          onRemove={() => setSkills(previous => previous.filter(entry => entry.id !== id))} />)}
        <Button type="button" variant="outline" className="profile-add" disabled={skills.length >= 8} onClick={() => {
          const rowId = reserveRowId()
          setSkills([...skills, { id: rowId, skill: { name: '', content: '' } }])
          setOpenSkill(rowId)
        }}><Plus size={16} aria-hidden="true" /> Skill ekle</Button>
      </fieldset>
      <fieldset className="profile-block profile-mcp" disabled={action.busy}>
        <legend><span className="node-icon green"><Cable size={17} aria-hidden="true" /></span> MCP sunucuları</legend>
        <p className="muted">Bir sunucunun adresini girin, araçları keşfedin ve ajan için kullanılabilecek araçları seçin.</p>
        {servers.map(({ id, server }, index) => <McpEditor key={id} projectId={project.id} server={server} connections={shared}
          index={index} open={openServer === id} toggle={() => setOpenServer(openServer === id ? undefined : id)}
          onChange={value => changeServer(id, value)} onRemove={() => setServers(previous => previous.filter(entry => entry.id !== id))}
          onConnection={() => setConnectionTarget({ provider: 'mcp', serverId: id, endpoint: server.url })} />)}
        <Button type="button" variant="outline" className="profile-add" disabled={servers.length >= 4} onClick={() => {
          const rowId = reserveRowId()
          setServers([...servers, { id: rowId, server: { name: '', url: '', tools: [] } }])
          setOpenServer(rowId)
        }}><Plus size={16} aria-hidden="true" /> MCP bağla</Button>
      </fieldset>
      <Feedback error={action.error} />
      <div className="profile-submit button-row"><Button type="submit" disabled={action.busy}>{action.busy ? 'Kaydediliyor…' : 'Profili kaydet'}</Button>
        <Button variant="outline" type="button" onClick={onClose}>Vazgeç</Button></div>
    </form>
    {connectionTarget && <ConnectionDialog project={project} forAgent={connectionTarget} onClose={() => setConnectionTarget(undefined)}
      onAdded={connection => {
        setAdded(previous => [...previous, connection])
        if (connectionTarget.provider === 'mcp') {
          setServers(previous => previous.map(entry => entry.id === connectionTarget.serverId
            ? { ...entry, server: { ...entry.server, connectionId: connection.id, tools: [] } } : entry))
        } else setFields(previous => ({ ...previous, connectionId: connection.id }))
        setConnectionTarget(undefined)
        onConnection()
      }} />}
  </section>
}

type ItemEditor<T> = {
  index: number
  open: boolean
  toggle: () => void
  onChange: (value: T) => void
  onRemove: () => void
}

const skillSamples = {
  coder: '# Değişiklik kuralları\n\n- Görev kapsamındaki dosyaları değiştir.\n- Yeni davranışın nasıl doğrulanacağını açıkça belirt.',
  reviewer: '# İnceleme ölçütleri\n\n- Kabul ölçütlerini ve geriye dönük uyumluluğu kontrol et.\n- Her bulguda konumu, gözlenen etkiyi ve düzeltmenin doğrulama adımını belirt.',
  staff: '# Rolün çalışma kuralları\n\n- Görevde belirtilen kaynakları kullan.\n- Sonucu, dayandığı kanıtları ve açık kalan soruları belirt.',
}

const mcpPresets = [
  { name: 'Microsoft Learn', url: 'https://learn.microsoft.com/api/mcp' },
  { name: 'GitHub PR (salt okunur)', url: 'https://api.githubcopilot.com/mcp/x/pull_requests/readonly' },
]

function SkillEditor({ skill, role, index, open, toggle, onChange, onRemove }: ItemEditor<AgentSkill> & { skill: AgentSkill; role: AgentProfileInput['role'] }) {
  const [showPreview, setShowPreview] = useState(false)
  const [importError, setImportError] = useState<string>()
  return <div className="profile-item">
    <div className="profile-item-heading">
      <button type="button" className="profile-disclosure" aria-expanded={open} onClick={toggle}><ChevronDown size={15} aria-hidden="true" />{skill.name || `Skill ${index + 1}`}</button>
      <button type="button" className="icon-button" aria-label={`Skill ${index + 1} kaldır`} onClick={onRemove}><Trash2 size={16} aria-hidden="true" /></button>
    </div>
    {open && <div className="stack-compact profile-item-content">
      <label>Skill adı<Input required maxLength={120} value={skill.name} onChange={event => onChange({ ...skill, name: event.target.value })} /></label>
      <label>Skill metni<textarea required className="code-input" rows={5} maxLength={8192} value={skill.content} onChange={event => onChange({ ...skill, content: event.target.value })} /></label>
      <label>Markdown dosyası içe aktar<input type="file" accept=".md,.markdown,text/markdown" onChange={event => {
        const input = event.currentTarget
        const file = input.files?.[0]
        if (!file) return
        input.value = ''
        setImportError(undefined)
        if (file.size > 8192) { setImportError('Skill dosyası en fazla 8 KiB olabilir.'); return }
        void file.text().then(content => {
          if (!content.trim() || content.includes('\0') || content.includes('\uFFFD')) throw new Error('UTF-8 kodlu bir Markdown dosyası seçin.')
          const frontmatter = /^---\r?\n[\s\S]*?\r?\n---/.exec(content)?.[0]
          const declaredName = frontmatter && /(?:^|\n)name:\s*([\w.-]+)[ \t\r]*(?:\n|$)/.exec(frontmatter)?.[1]
          const folderName = file.name.replace(/\.(md|markdown)$/i, '')
          onChange({ name: skill.name || declaredName || (folderName.toUpperCase() === 'SKILL' ? '' : folderName), content })
        }).catch(error => setImportError(message(error)))
      }} /></label>
      <Feedback error={importError} />
      <div className="button-row">
        {!skill.content && <button className="text-button" type="button" onClick={() => onChange({ name: skill.name || 'ekip-kurallari', content: skillSamples[role] })}>Örnek yönergeyi kullan</button>}
        {!!skill.content && <button className="text-button" type="button" aria-expanded={showPreview} onClick={() => setShowPreview(!showPreview)}>
          {showPreview ? 'Önizlemeyi gizle' : 'Metni önizle'}</button>}
      </div>
      {showPreview && !!skill.content && <pre aria-label="Skill önizlemesi">{skill.content}</pre>}
    </div>}
  </div>
}

function McpEditor({ projectId, server, index, open, connections, toggle, onChange, onRemove, onConnection }: ItemEditor<McpSelection> & {
  projectId: string
  server: McpSelection
  connections: Connection[]
  onConnection: () => void
}) {
  const [discovery, setDiscovery] = useState<{ key: string; tools: string[] }>()
  const action = useAction()
  const key = `${server.url}\n${server.connectionId ?? ''}`
  const availableTools = discovery?.key === key ? new Set(discovery.tools) : undefined
  const chosenTools = new Set(server.tools)
  const tools = Array.from(new Set([...chosenTools, ...(availableTools ?? [])])).sort()
  const httpConnections = connections.filter(connection => ['mcp', 'http'].includes(connection.provider) && sameOrigin(connection.endpoint, server.url))
  const preset = mcpPresets.find(entry => entry.url === server.url)

  return <div className="profile-item">
    <div className="profile-item-heading">
      <button type="button" className="profile-disclosure" aria-expanded={open} onClick={toggle}><ChevronDown size={15} aria-hidden="true" />{server.name || `MCP sunucusu ${index + 1}`}</button>
      <button type="button" className="icon-button" aria-label={`MCP sunucusu ${index + 1} kaldır`} disabled={action.busy} onClick={onRemove}>
        <Trash2 size={16} aria-hidden="true" /></button>
    </div>
    {open && <fieldset className="stack-compact profile-item-content" disabled={action.busy}>
      <legend className="sr-only">MCP sunucusu {index + 1}</legend>
      <label>Sunucu şablonu<select value={preset?.url ?? ''} onChange={event => {
        const next = mcpPresets.find(entry => entry.url === event.target.value)
        onChange({ name: next?.name ?? '', url: next?.url ?? '', tools: [] })
      }}><option value="">Özel adres</option>{mcpPresets.map(entry => <option value={entry.url} key={entry.url}>{entry.name}</option>)}</select></label>
      <label>Sunucu adı<Input required maxLength={120} value={server.name} onChange={event => onChange({ ...server, name: event.target.value })} /></label>
      <label>MCP sunucu adresi<Input required type="url" maxLength={2048} placeholder="https://servis.example/mcp" value={server.url} onChange={event => {
        if (server.url === event.target.value) return
        onChange({ ...server, url: event.target.value, tools: [], connectionId: undefined })
      }} /></label>
      <div className="profile-connection-field">
        <label>MCP bağlantısı<select value={server.connectionId ?? ''} onChange={event => onChange({ ...server, connectionId: event.target.value || undefined, tools: [] })}>
          <option value="">Kimlik bilgisi kullanma</option>
          {!!server.connectionId && !httpConnections.some(item => item.id === server.connectionId) && <option value={server.connectionId} disabled>Bağlantı bulunamadı</option>}
          {httpConnections.map(connection => <option key={connection.id} value={connection.id}>{connection.name}</option>)}
        </select></label>
        <Button type="button" variant="outline" disabled={!sameOrigin(server.url, server.url)} onClick={onConnection}>
          <Plus size={16} aria-hidden="true" /> MCP anahtarı ekle</Button>
      </div>
      {preset?.name === 'Microsoft Learn' ? <p className="muted">Microsoft Learn için erişim anahtarı gerekmez.</p>
        : preset ? <p className="muted">GitHub için PR okuma yetkisi olan bir erişim anahtarı ekleyin.</p>
          : <p className="muted">Yöneticiniz özel sunucunun kökenini <code>STUDIO_MCP_TARGETS</code> listesine ekleyebilir.</p>}
      <Button type="button" variant="outline" className="profile-add" disabled={!sameOrigin(server.url, server.url)} onClick={() => {
        setDiscovery(undefined)
        void action.act(async () => {
          const data = await request<{ tools: string[] }>(`${endpoint(projectId)}/discover`, 'POST', { url: server.url.trim(), connectionId: server.connectionId })
          setDiscovery({ key, tools: data.tools })
        })
      }}>{action.busy ? 'Araçlar aranıyor…' : 'Araçları keşfet'}</Button>
      <Feedback error={action.error} />
      {availableTools?.size === 0 && <p className="muted" role="status">Sunucu kullanılabilir araç bildirmedi.</p>}
      {!!tools.length && <fieldset className="mcp-tools">
        <legend>İzin verilen araçlar</legend>
        {tools.map(tool => {
          const allowed = chosenTools.has(tool)
          const available = !availableTools || availableTools.has(tool)
          return <label className="mcp-tool" key={tool}><input type="checkbox" checked={allowed}
            disabled={!allowed && (!available || server.tools.length >= 32)} onChange={event => onChange({
              ...server, tools: event.target.checked ? [...server.tools, tool] : server.tools.filter(name => name !== tool),
            })} /><span><code>{tool}</code>{!available && <small>Sunucunun güncel listesinde yok</small>}</span></label>
        })}
      </fieldset>}
    </fieldset>}
  </div>
}

function sameOrigin(left?: string, right?: string) {
  if (!left || !right) return false
  try {
    const leftUrl = new URL(left)
    return ['https:', 'http:'].includes(leftUrl.protocol) && !leftUrl.username && !leftUrl.password
      && leftUrl.origin === new URL(right).origin
  } catch { return false }
}
