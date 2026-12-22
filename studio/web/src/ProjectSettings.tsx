import { useId, useRef, useState } from 'react'
import { FolderGit2, Pencil } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { githubRepository, sameSource } from '@/lib/github-source'
import { sameGitRepository } from '@/lib/workflow-source'
import type { Connection, Project, Source, User } from './api'
import { message, projectPath, request } from './api'
import { sourceNames } from './catalog'
import { GitHubOAuthRepositoryChoices } from './GitHubOAuthRepositoryChoices'
import { GitHubRepositoryPicker } from './GitHubRepositoryPicker'
import { GitHubSourceAccess, NewGitHubRepository } from './GitHubSource'
import { IntegrationApps } from './IntegrationLogin'
import type { IntegrationResource } from './LifecycleActions'
import { ProjectMembers } from './ProjectMembers'
import { RepositoryGrantField, repositoryGrants, repositoryLabel } from './RepositoryGrants'
import { ConnectionDialog, SourceFields } from './Settings'
import { Feedback, Loading, PageTitle, useAction, useResource } from './ui'
import './project-settings.css'

type Props = {
  project: Project
  user: User
  section?: 'source' | 'github'
  connections?: Connection[]
  connectionsError?: string
  onConnection: (connection: Connection) => void
  onProject: (project: Project) => void
  onConnections: () => void
  onWorkflows: () => void
  reloadConnections: () => void
}

type SourceDraft = { source: Source; connection?: Connection }
type Resources = ReturnType<typeof useResource<IntegrationResource[]>>

type VerificationTarget = { source: Source; connection: Connection }
type Verification = { phase: 'pending'; target: VerificationTarget }
  | { phase: 'failed'; target: VerificationTarget; error: string }
  | { phase: 'verified' }

export function ProjectSettings(props: Props) {
  return <div className="page project-settings-page">
    <PageTitle title="Proje ayarları" />
    <ProjectSourceSettings {...props} />
    <ProjectMembers project={props.project} user={props.user} />
    {props.user.isAdmin && <IntegrationApps />}
  </div>
}

function ProjectSourceSettings({ project, user, section, connections, connectionsError, onConnection, onProject,
  onConnections, onWorkflows, reloadConnections }: Props) {
  const canEdit = user.isAdmin && project.role === 'owner'
  const [editing, setEditing] = useState(canEdit && section === 'source')
  const [draft, setDraft] = useState<SourceDraft>({ source: project.source })
  const [preparingGrant, setPreparingGrant] = useState(false)
  const [verification, setVerification] = useState<Verification>()
  const [addingGitHub, setAddingGitHub] = useState<{ select: (connection: Connection) => void }>()
  const editorId = useId()
  const sourceHeading = useRef<HTMLHeadingElement>(null)
  const sourceAction = useAction()
  const resources = useResource<IntegrationResource[]>(canEdit || project.source.repositoryGrantId ? projectPath(project.id, '/integrations/resources') : null)
  const current = project.source
  const grantLabel = current.repositoryGrantId && sourceGrantLabel(current.repositoryGrantId, resources)
  const legacy = githubRepository(current) && !current.repositoryGrantId
  const busy = sourceAction.busy || verification?.phase === 'pending'
  async function verify(target: VerificationTarget) {
    setVerification({ phase: 'pending', target })
    try {
      await request(projectPath(project.id, '/github-source'), 'PUT', { source: target.source, connectionId: target.connection.id })
      setVerification({ phase: 'verified' })
    } catch (error) {
      setVerification({ phase: 'failed', target, error: message(error) })
    }
  }

  async function saveSource() {
    const { source, connection } = draft
    const updated = await request<Project>(projectPath(project.id, '/source'), 'PUT', source.repositoryGrantId
      ? { kind: 'git', repositoryGrantId: source.repositoryGrantId, ref: source.ref } : source)
    setDraft({ source: updated.source })
    setVerification(undefined)
    onProject(updated)
    setEditing(false)
    sourceHeading.current?.focus({ preventScroll: true })
    if (connection) await verify({ source: updated.source, connection })
  }

  return <>
    <section className="panel project-settings-source" aria-labelledby="project-source-heading">
      <header className="project-settings-source-header">
        <div className="project-settings-source-title">
          <span className="project-settings-source-icon"><FolderGit2 size={21} aria-hidden="true" /></span>
          <div>
            <h2 id="project-source-heading" ref={sourceHeading} tabIndex={-1}>Varsayılan kod kaynağı</h2>
            <p className="project-settings-repository">{repositoryLabel(current) || sourceNames[current.kind]}</p>
          </div>
        </div>
        {canEdit && <Button type="button" variant={editing ? 'outline' : 'default'} aria-expanded={editing} aria-controls={editorId}
          disabled={busy || preparingGrant} onClick={() => setEditing(previous => !previous)}>
          {!editing && <Pencil aria-hidden="true" />}{editing ? 'Düzenlemeyi kapat' : 'Kaynağı değiştir'}
        </Button>}
      </header>
      <dl className="project-settings-source-meta">
        {current.kind !== 'empty' && <div><dt>Kaynak türü</dt><dd>{sourceNames[current.kind]}</dd></div>}
        {current.kind === 'git' && <div><dt>Dal veya sürüm</dt><dd>{current.ref || 'Varsayılan dal'}</dd></div>}
        {grantLabel && <div><dt>Depo okuma izni</dt><dd>{grantLabel}</dd></div>}
      </dl>
      {current.kind === 'empty' && <p className="muted">Kaynak deposu seçilmedi. Bu kaynağı kullanan çalıştırmalar yeni bir yerel Git deposuyla başlar.</p>}
      <div className="project-settings-workflow-note">
        <p>Akışlar bu kaynağı varsayılan olarak kullanır. Akışın tetikleyici adımından o akışa özel bir depo seçebilirsiniz.</p>
        <button type="button" className="text-button" onClick={onWorkflows}>Akışları aç</button>
      </div>
      {!canEdit && <p className="muted">Varsayılan kaynağı değiştirmek için Studio yöneticisi ve proje sahibi olmak gerekir.</p>}
      <Feedback success={sourceAction.success} />
      {verification?.phase === 'pending' && <p className="muted" role="status">GitHub depo erişimi doğrulanıyor…</p>}
      {verification?.phase === 'verified' && <Feedback success="GitHub depo erişimi doğrulandı ve kaydedildi." />}
      {verification?.phase === 'failed' && <div className="stack-compact">
        <Feedback error={`GitHub erişimi doğrulanamadı. ${verification.error}`} />
        <Button type="button" variant="outline" className="justify-self-start" disabled={busy}
          onClick={() => {
            sourceHeading.current?.focus({ preventScroll: true })
            void verify(verification.target)
          }}>GitHub erişimini yeniden doğrula</Button>
      </div>}
      {canEdit && <div id={editorId} hidden={!editing}>
        {editing && <SourceEditor project={project} draft={draft} onDraft={setDraft} resources={resources}
          connections={connections} connectionsError={connectionsError} onConnections={onConnections}
          openManual={section === 'source' && current.kind === 'git' && !current.repositoryGrantId}
          busy={busy} preparingGrant={preparingGrant} onGrantPendingChange={setPreparingGrant} saving={sourceAction.busy} error={sourceAction.error}
          onSave={() => { if (!busy && !preparingGrant) void sourceAction.act(saveSource, 'Kod kaynağı güncellendi.') }} />}
      </div>}
    </section>
    {legacy && !editing && verification?.phase !== 'pending' && <GitHubSourceAccess key={JSON.stringify([current.location, current.ref])}
      project={project} userId={user.id} reloadConnections={reloadConnections} initiallyOpen={section === 'github' || window.location.hash === '#github-source-heading'}
      connections={connections} connectionsError={connectionsError} onConnections={onConnections} onAdd={select => setAddingGitHub({ select })}
      onPreferenceChanged={() => setVerification(undefined)} />}
    {addingGitHub && legacy && <ConnectionDialog project={project} githubSource={current}
      onClose={() => setAddingGitHub(undefined)} onAdded={connection => {
        addingGitHub.select(connection)
        setAddingGitHub(undefined)
        onConnection(connection)
      }} />}
  </>
}

function sourceGrantLabel(grantId: string, resources: Resources) {
  const grant = repositoryGrants(resources.value ?? [], 'checkout').find(item => item.id === grantId)
  if (grant) return `${grant.name} · ${grant.ownerId ? 'Kişisel' : 'Proje'}`
  if (resources.pending) return 'İzin bilgisi yükleniyor…'
  if (resources.error) return 'İzin bilgisi yüklenemedi'
  return 'İzin bu hesapta görünmüyor'
}

function SourceEditor({ project, draft, onDraft, resources, connections, connectionsError, onConnections, openManual, busy, preparingGrant,
  onGrantPendingChange, saving, error, onSave }: {
  draft: SourceDraft; onDraft: (draft: SourceDraft) => void; resources: Resources; busy: boolean; preparingGrant: boolean
  openManual: boolean; onGrantPendingChange: (pending: boolean) => void; saving: boolean; error?: string; onSave: () => void
} & Pick<Props, 'project' | 'connections' | 'connectionsError' | 'onConnections'>) {
  const { source, connection } = draft
  const checkoutGrants = repositoryGrants(resources.value ?? [], 'checkout')
  const browserAccounts = connections?.filter(item => item.provider === 'github' && item.authMode === 'oauth' && !item.endpoint) ?? []

  function selectGrant(selected?: IntegrationResource) {
    if (!selected?.source) {
      onDraft({ source: { ...source, repositoryGrantId: undefined } })
      return
    }
    const ref = sameGitRepository(source, selected.source) ? source.ref : selected.source.ref
    onDraft({ source: { ...selected.source, repositoryGrantId: selected.id, ref } })
  }

  return <form className="project-settings-source-editor" onSubmit={event => {
    event.preventDefault()
    onSave()
  }}>
    <fieldset className="stack-compact" disabled={busy}>
      <div className="stack-compact">
        <h3>GitHub hesabından depo seç</h3>
        {browserAccounts.length > 0 ? <GitHubOAuthRepositoryChoices project={project} connections={browserAccounts}
          resources={checkoutGrants} preferPullRequest={false} onGrantPendingChange={onGrantPendingChange} onSelect={selected => {
            resources.replace([...(resources.value ?? []).filter(item => item.id !== selected.id), selected])
            resources.reload()
            selectGrant(selected)
          }} /> : <>
          <Feedback error={connectionsError} />
          {connections || connectionsError ? <div className="stack-compact">
            <p className="muted">GitHub’da oturum açarak hesabınızın erişebildiği depoları seçebilirsiniz.</p>
            <Button type="button" variant="outline" className="justify-self-start" onClick={onConnections}>Bağlantıları aç</Button>
          </div> : <Loading />}
        </>}
      </div>
      <fieldset className="stack-compact" disabled={preparingGrant}>
        <Feedback error={resources.error} />
        {resources.error && <Button type="button" variant="outline" className="justify-self-start" onClick={resources.reload}>Depo izinlerini yeniden yükle</Button>}
        <RepositoryGrantField label="Kayıtlı depo okuma izni" grants={checkoutGrants} value={source.repositoryGrantId}
          empty="Depo izni seçin" onChange={selectGrant} />
        {source.repositoryGrantId && <>
          <p className="muted wrap-anywhere">Seçilen depo <strong>{repositoryLabel(source)}</strong></p>
          <label>Dal, etiket veya commit (isteğe bağlı)<input value={source.ref ?? ''} placeholder="Varsayılan dal" onChange={event => {
            onDraft({ source: { ...source, ref: event.target.value || undefined } })
          }} /></label>
        </>}
        <details className="project-settings-advanced" open={openManual} inert={preparingGrant}>
          <summary>HTTPS adresi, yerel klasör veya eski GitHub bağlantısı</summary>
          {source.repositoryGrantId ? <Button type="button" variant="outline" onClick={() => selectGrant()}>Kaynağı elle seç</Button>
            : <div className="stack-compact">
              <GitHubRepositoryPicker project={project} connections={connections ?? []} onSelect={(selected, connection) => {
                onDraft({ source: selected, connection })
              }} />
              <SourceFields source={source} onChange={value => onDraft({ source: value,
                connection: value.location === source.location && value.kind === source.kind ? connection : undefined,
              })} />
              <NewGitHubRepository editingGit={source.kind === 'git'} onCreate={() => {
                if (!busy && !preparingGrant && source.kind !== 'git') onDraft({ source: { kind: 'git', location: '' } })
              }} />
            </div>}
        </details>
      </fieldset>
    </fieldset>
    {connection ? <p className="muted">Kaynak kaydedildikten sonra <strong>{connection.name}</strong> bağlantısının depoyu okuyabildiği doğrulanacak.</p>
      : !sameSource(source, project.source) && !source.repositoryGrantId && githubRepository(source) &&
        <p className="muted">Bu deponun GitHub erişimini sınamak için önce kaynağı kaydedin.</p>}
    <Feedback error={error} />
    <Button type="submit" className="justify-self-start" disabled={busy || preparingGrant}>{saving ? 'Kaydediliyor…' : 'Kaynağı kaydet'}</Button>
  </form>
}
