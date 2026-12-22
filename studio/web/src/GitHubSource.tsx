import { useEffect, useRef, useState } from 'react'
import { ArrowUpRight, FolderGit2, Plus } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { githubAppInstallUrl, githubRepository, openGitHubAppInstall, sameSource, submitGitHubAppManifest } from '@/lib/github-source'
import type { GitHubAppCompletion, GitHubAppStart, GitHubAppStatus, GitHubOwnerType, GitHubSourcePreference } from '@/lib/github-source'
import type { Connection, Project, Source } from './api'
import { message, projectPath, request } from './api'
import { RemoveConnectionDialog } from './RemoveConnectionDialog'
import { Feedback, Loading, Modal, useAction, useResource } from './ui'

type VerifiedSource = { repository: string; revision: string }
type Verification = { status: 'pending' }
  | { status: 'verified'; result: VerifiedSource; saved: boolean }
  | { status: 'failed'; error: string }
const anonymous = 'public'
type AddConnection = (onAdded: (connection: Connection) => void) => void

export function NewGitHubRepository({ editingGit, onCreate }: { editingGit: boolean; onCreate: () => void }) {
  return <div className="stack-compact gap-1.5">
    <Button asChild variant="outline" className="justify-self-start">
      <a href="https://github.com/new?visibility=private&owner=%40me" rel="noopener noreferrer" target="_blank" onClick={onCreate}>
        GitHub’da depo oluştur <ArrowUpRight aria-hidden="true" />
      </a>
    </Button>
    {editingGit && <p className="muted">GitHub’da <strong>Add README</strong> ile ilk commit’i oluşturun. Ardından deponun HTTPS adresini buraya yapıştırın.</p>}
  </div>
}

export function GitHubReadTokenLink({ source }: { source: Source }) {
  const repository = githubRepository(source)
  if (!repository) return null
  const params = new URLSearchParams({ name: `Devbox Studio ${repository.name}`, target_name: repository.owner, contents: 'read' })
  return <div className="provider-key-link">
    <a href={`https://github.com/settings/personal-access-tokens/new?${params}`} target="_blank" rel="noopener noreferrer">
      GitHub okuma anahtarı oluştur <ArrowUpRight size={14} aria-hidden="true" />
    </a>
    <p>GitHub’da <strong>{repository.owner}/{repository.name}</strong> deposunu ve <strong>Contents → Read-only</strong> iznini seçin.</p>
  </div>
}

export function GitHubSourceAccess({ project, userId, connections, connectionsError, onAdd, onConnections, reloadConnections,
  onPreferenceChanged, initiallyOpen = false }: {
  project: Project
  userId: string
  connections?: Connection[]
  connectionsError?: string
  onAdd: AddConnection
  onConnections: () => void
  reloadConnections: () => void
  onPreferenceChanged: () => void
  initiallyOpen?: boolean
}) {
  const path = projectPath(project.id, '/github-source')
  const preference = useResource<GitHubSourcePreference>(path)
  const [expanded, setExpanded] = useState(initiallyOpen)
  const summary = useRef<HTMLElement>(null)
  const repository = githubRepository(project.source)
  const matchesSource = preference.value && sameSource(preference.value.source, project.source)
  const saved = matchesSource ? connections?.find(item => item.id === preference.value?.connectionId) : undefined
  useEffect(() => {
    if (initiallyOpen) summary.current?.focus()
  }, [initiallyOpen])
  if (!repository) return null

  function savePreference(connectionId: string | null) {
    preference.replace({ source: project.source, connectionId })
    onPreferenceChanged()
  }

  return <section className="panel col-span-full" aria-labelledby="github-source-heading">
    <header className="panel-heading">
      <FolderGit2 size={20} aria-hidden="true" />
      <div>
        <h2 id="github-source-heading">GitHub depo erişimi</h2>
        <p className="wrap-anywhere">{repository.owner}/{repository.name} · {project.source.ref || 'Varsayılan dal'}</p>
      </div>
    </header>
    <Feedback error={preference.error} />
    {!preference.error && !preference.value && <Loading />}
    {preference.value && !matchesSource && <Feedback error="Proje kaynağı değişti. Güncel kaynağı görmek için sayfayı yenileyin." />}
    {matchesSource && <p className="muted wrap-anywhere">{saved
      ? <>Manuel çalıştırmalarınız için kayıtlı okuma bağlantısı <strong>{saved.name}</strong>.</>
      : preference.value?.connectionId ? 'Manuel çalıştırmalarınız için bu depoya özel bir okuma bağlantısı kayıtlı.'
        : 'Manuel çalıştırmalarınız için isteğe bağlı bir okuma bağlantısı seçebilirsiniz.'}</p>}
    <details open={expanded} onToggle={event => setExpanded(event.currentTarget.open)}>
      <summary ref={summary}>GitHub uygulaması, anahtar veya açık depo kullan</summary>
      {expanded && <>
        {matchesSource && <GitHubAppAccess project={project} userId={userId} path={`${path}/app`} repository={repository} onConnections={onConnections}
          savedApp={saved?.authMode === 'github_app' ? saved : undefined} savedId={preference.value?.connectionId} onSaved={connectionId => {
            savePreference(connectionId)
            reloadConnections()
          }} onRemoved={() => {
            savePreference(null)
            preference.reload()
            reloadConnections()
          }} />}
        <details className="mt-3 border-t border-border">
          <summary>Anahtar kullan veya herkese açık depoyu seç</summary>
          <Feedback error={connectionsError} />
          {!preference.error && !connectionsError && (!preference.value || !connections) && <Loading />}
          {preference.value && matchesSource && connections && !connectionsError && <GitHubAccessForm
            source={project.source} path={path} preference={preference.value} connections={connections} onAdd={onAdd}
            onSaved={savePreference} />}
        </details>
      </>}
    </details>
  </section>
}

type AppVerification = { status: 'pending' } | { status: 'verified'; result: GitHubAppCompletion } | { status: 'failed'; error: string }

function GitHubAppAccess({ project, userId, path, repository, savedApp, savedId, onConnections, onSaved, onRemoved }: {
  project: Project
  userId: string
  path: string
  repository: { owner: string; name: string }
  savedApp?: Connection
  savedId?: string | null
  onConnections: () => void
  onSaved: (connectionId: string) => void
  onRemoved: () => void
}) {
  const app = useResource<GitHubAppStatus>(path)
  const [ownerType, setOwnerType] = useState<GitHubOwnerType>('personal')
  const [verification, setVerification] = useState<AppVerification>()
  const [resetOpen, setResetOpen] = useState(false)
  const [removing, setRemoving] = useState<Connection>()
  const action = useAction()
  const reset = useAction()
  const installUrl = app.value?.installUrl
  const confirmed = verification?.status === 'verified' && verification.result.connectionId === savedId ? verification.result : undefined
  const isSaved = Boolean(savedApp || confirmed)
  const verifying = verification?.status === 'pending'
  const verificationError = verification?.status === 'failed' ? verification.error : undefined
  const registeredAppNeedsRecovery = Boolean(verificationError && installUrl && !app.value?.canReset)
  const busy = action.busy || verifying

  async function start() {
    const result = await request<GitHubAppStart>(`${path}/start`, 'POST', { source: project.source, ownerType })
    if ('installUrl' in result) {
      if (result.installUrl) githubAppInstallUrl(result.installUrl)
      app.replace(result)
    } else {
      submitGitHubAppManifest(result.action, result.manifest, ownerType, repository.owner)
    }
  }

  async function verify() {
    if (busy || !installUrl) return
    setVerification({ status: 'pending' })
    try {
      const result = await request<GitHubAppCompletion>(`${path}/finish`, 'POST', { source: project.source })
      setVerification({ status: 'verified', result })
      app.replace({ installUrl })
      onSaved(result.connectionId)
    } catch (error) {
      setVerification({ status: 'failed', error: message(error) })
    }
  }

  return <div className="stack-compact max-w-xl" aria-busy={busy}>
    {isSaved && installUrl && !verifying && !verificationError && !app.error && <Feedback success={confirmed
      ? `${confirmed.repository} erişimi doğrulandı ve kaydedildi (${confirmed.revision.slice(0, 12)}). Yeni manuel çalıştırmalarınız bu bağlantıyı kullanır.`
      : `GitHub uygulaması bağlı. ${repository.owner}/${repository.name} için yeni manuel çalıştırmalarınız bu bağlantıyı kullanır.`} />}
    {!isSaved && !verifying && !verificationError && <p className="muted">Özel deponuzu GitHub’da onaylayın. Studio, seçtiğiniz deponun içeriğini salt okunur olarak alır.</p>}
    <Feedback error={app.error || action.error || verificationError} />
    {verificationError && isSaved && <p className="muted">GitHub’da uygulamanın bu depoya erişimini kontrol edip yeniden doğrulayın. Uygulama GitHub’dan silindiyse Studio bağlantısını kaldırıp yeniden bağlayın.</p>}
    {registeredAppNeedsRecovery && !savedApp && <p className="muted wrap-anywhere">GitHub’da uygulamanın depo erişimini kontrol edin. Uygulama GitHub’dan silindiyse bu projenin Bağlantılar sayfasında <strong>{repository.owner}/{repository.name}</strong> için kayıtlı GitHub uygulaması bağlantısını kaldırıp bu ekrandan yeniden bağlayın.</p>}
    {app.error && <Button type="button" variant="outline" className="justify-self-start" onClick={app.reload}>Yeniden yükle</Button>}
    {!app.value && !app.error && <Loading />}
    {app.value && !installUrl && <form onSubmit={event => { event.preventDefault(); void action.act(start) }}>
      <label>GitHub’da deponun sahibi kim?
        <select disabled={busy} value={ownerType} onChange={event => setOwnerType(event.target.value === 'organization' ? 'organization' : 'personal')}>
          <option value="personal">Kişisel hesap</option>
          <option value="organization">Kuruluş</option>
        </select>
      </label>
      <p className="muted wrap-anywhere">Özel uygulamayı deponun sahibi olan <strong>{repository.owner}</strong> hesabında oluşturun. Kuruluşta uygulama kaydına yetkiniz olmalı.</p>
      <div className="button-row">
        <Button type="submit" disabled={busy}>GitHub ile bağlan <ArrowUpRight aria-hidden="true" /></Button>
      </div>
    </form>}
    {installUrl && <>
      <p className="muted wrap-anywhere">GitHub’da <strong>{repository.owner}</strong> hesabını ve <strong>Only select repositories</strong> seçeneğini seçin. Listeye yalnızca <strong>{repository.name}</strong> deposunu ekleyin.</p>
      <p className="muted">GitHub’da kurulum bitince Studio’ya geri dönün. Gerekirse <strong>Bağlantıyı tamamla</strong> ile depo erişimini doğrulayın.</p>
      <div className="button-row">
        <Button type="button" variant={isSaved && !verificationError ? 'outline' : 'default'} disabled={busy} onClick={() => void action.act(async () => {
          openGitHubAppInstall(githubAppInstallUrl(installUrl), project.id, userId, project.source)
        })}>{isSaved ? 'GitHub’da kurulumu yönet' : 'GitHub’da yükle'} <ArrowUpRight aria-hidden="true" /></Button>
        <Button type="button" variant="outline" disabled={busy} onClick={() => void verify()}>
          {isSaved ? 'Erişimi yeniden doğrula' : 'Bağlantıyı tamamla'}
        </Button>
      </div>
      {app.value?.canReset && <Button type="button" variant="ghost" className="justify-self-start" disabled={busy}
        onClick={() => setResetOpen(true)}>Kurulumu yeniden başlat</Button>}
      {resetOpen && <Modal title="GitHub kurulumunu yeniden başlat" onClose={() => setResetOpen(false)} canClose={!reset.busy}>
        <p>Studio bu bekleyen kaydı kaldıracak. GitHub’daki uygulamaları GitHub ayarlarından yönetebilirsiniz.</p>
        <Feedback error={reset.error} />
        <Button type="button" disabled={reset.busy} onClick={() => void reset.act(async () => {
          await request(`${path}/reset`, 'POST', { source: project.source, installUrl })
          app.replace({ installUrl: null })
          setVerification(undefined)
          setResetOpen(false)
        })}>Kurulumu sıfırla</Button>
      </Modal>}
    </>}
    {verificationError && savedApp && <Button type="button" variant="ghost" className="justify-self-start" disabled={busy}
      onClick={() => setRemoving(savedApp)}>Studio bağlantısını kaldır</Button>}
    {registeredAppNeedsRecovery && !savedApp && <Button type="button" variant="outline" className="justify-self-start" disabled={busy}
      onClick={onConnections}>GitHub uygulama bağlantılarını aç</Button>}
    {removing && <RemoveConnectionDialog projectId={project.id} connection={removing} onClose={() => setRemoving(undefined)} onRemoved={() => {
      setRemoving(undefined)
      setVerification(undefined)
      app.replace({ installUrl: null })
      onRemoved()
    }} />}
    {busy && <p className="muted" role="status">GitHub bağlantısı kontrol ediliyor…</p>}
    <a className="text-button justify-self-start" href="https://docs.github.com/en/apps/using-github-apps/installing-your-own-github-app"
      target="_blank" rel="noopener noreferrer">GitHub uygulaması yükleme rehberi <ArrowUpRight size={14} aria-hidden="true" /></a>
  </div>
}

function GitHubAccessForm({ source, path, preference, connections, onAdd, onSaved }: {
  source: Source
  path: string
  preference: GitHubSourcePreference
  connections: Connection[]
  onAdd: AddConnection
  onSaved: (connectionId: string | null) => void
}) {
  const [selection, setSelection] = useState<string>()
  const [verification, setVerification] = useState<Verification>()
  const options = connections.filter(item => item.provider === 'github' && item.authMode !== 'device' && item.authMode !== 'github_app' && !item.endpoint)
  const saved = preference.connectionId
  const choice = selection ?? saved ?? ''
  const validChoice = choice === anonymous || options.some(item => item.id === choice)
  const savedConnection = options.find(item => item.id === saved)
  const busy = verification?.status === 'pending'
  const success = verification?.status === 'verified' ? verification : undefined
  const nextAction = success?.saved
    ? choice === anonymous ? 'Yeni manuel çalıştırmalar anahtarsız erişimi kullanacak.' : 'Seçiminiz yeni manuel çalıştırmalarınıza uygulanacak.'
    : 'Uygulamak için seçimi kaydedin.'

  async function verify(save: boolean) {
    if (!validChoice || busy) return
    setVerification({ status: 'pending' })
    const connectionId = choice === anonymous ? null : choice
    try {
      const result = await request<VerifiedSource>(save ? path : `${path}/check`, save ? 'PUT' : 'POST', { source, connectionId })
      if (save) onSaved(connectionId)
      setVerification({ status: 'verified', result, saved: save })
    } catch (error) {
      setVerification({ status: 'failed', error: message(error) })
    }
  }

  return <form className="max-w-xl" onSubmit={event => {
    event.preventDefault()
    void verify(true)
  }}>
    <label>Depo okuma bağlantısı
      <select value={validChoice ? choice : ''} onChange={event => {
        setSelection(event.target.value)
        setVerification(undefined)
      }} disabled={busy}>
        <option value="">Bağlantı seçin</option>
        <option value={anonymous}>Herkese açık depo · Anahtarsız erişim</option>
        {options.map(item => <option key={item.id} value={item.id}>
          {item.name} · {item.scope === 'personal' ? 'Kişisel' : 'Proje'}
        </option>)}
      </select>
    </label>
    {savedConnection && <p className="muted"><strong>{savedConnection.name}</strong> bu depo için kayıtlı okuma bağlantınız.</p>}
    {success && <Feedback success={`${success.result.repository} erişimi doğrulandı (${success.result.revision.slice(0, 12)}). ${nextAction}`} />}
    {verification?.status === 'failed' && <Feedback error={verification.error} />}
    {busy && <p className="muted" role="status">GitHub erişimi doğrulanıyor…</p>}
    <div className="button-row">
      <Button type="submit" disabled={!validChoice || busy}>Doğrula ve kaydet</Button>
      <Button type="button" variant="outline" disabled={!validChoice || busy} onClick={() => void verify(false)}>Erişimi sına</Button>
      <Button type="button" variant="ghost" disabled={busy} onClick={() => onAdd(connection => {
        setSelection(connection.id)
        setVerification(undefined)
      })}><Plus aria-hidden="true" /> GitHub bağlantısı ekle</Button>
    </div>
  </form>
}
