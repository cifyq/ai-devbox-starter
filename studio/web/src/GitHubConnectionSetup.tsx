import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { githubAppInstallUrl, submitGitHubAppManifest } from '@/lib/github-source'
import type { GitHubOwnerType } from '@/lib/github-source'
import { message, projectPath, request } from './api'
import type { Project } from './api'
import { Brand, Feedback, Loading, Modal, useAction, useResource } from './ui'

type SetupStart = { action: string; manifest: Record<string, unknown> }
type SetupComplete = { installUrl: string }

function setupPath(projectId: string) {
  return projectPath(projectId, '/integrations/github/setup')
}

export function GitHubConnectionSetup({ project, onClose }: { project: Project; onClose: () => void }) {
  const [ownerType, setOwnerType] = useState<GitHubOwnerType>('personal')
  const [organization, setOrganization] = useState('')
  const action = useAction()
  return <Modal title="GitHub depo bağlantısını kur" onClose={onClose} canClose={!action.busy}>
    <form onSubmit={event => {
      event.preventDefault()
      void action.act(async () => {
        const owner = ownerType === 'organization' ? organization.trim() : ''
        const setup = await request<SetupStart>(`${setupPath(project.id)}/start`, 'POST', {
          ownerType, organization: owner || undefined,
        })
        submitGitHubAppManifest(setup.action, setup.manifest, ownerType, owner)
      })
    }}>
      <p className="muted">GitHub’da Studio uygulamasını kaydedin. Yükleme sırasında erişim vereceğiniz depoları seçin. Studio, seçtiğiniz depoda iş akışını GitHub sorunlarıyla başlatmak için Webhooks yazma iznini kullanır.</p>
      <label>GitHub uygulama sahibi<select value={ownerType} onChange={event => setOwnerType(event.target.value === 'organization' ? 'organization' : 'personal')}>
        <option value="personal">Kişisel hesap</option>
        <option value="organization">Kuruluş</option>
      </select></label>
      {ownerType === 'organization' && <label>GitHub kuruluş adı<input required maxLength={39}
        value={organization} onChange={event => setOrganization(event.target.value)} /></label>}
      <Feedback error={action.error} />
      <Button type="submit" className="justify-self-start" disabled={action.busy}>GitHub’da uygulamayı oluştur</Button>
    </form>
  </Modal>
}

export function captureGitHubConnectionReturn() {
  const { pathname, search } = window.location
  const match = /^\/github-connect\/return\/([^/]+)\/?$/.exec(pathname)
  const installed = /^\/github-connect\/installed\/?$/.test(pathname)
  if (!match && !installed) return
  const params = new URLSearchParams(search)
  window.history.replaceState(window.history.state, '', pathname)
  if (!match) return { kind: 'installation' as const, state: params.get('state') }
  try {
    return { kind: 'registration' as const, projectId: decodeURIComponent(match[1]), state: params.get('state'), code: params.get('code') }
  } catch { /* An invalid project identifier does not match an active setup. */ }
}

export type GitHubConnectionReturn = NonNullable<ReturnType<typeof captureGitHubConnectionReturn>>

const installationKey = 'studio-github-connection-installation'
const installationLifetime = 60 * 60 * 1000
type Installation = { projectId: string; userId: string; state: string; started: number }

function githubConnectionPage(projectId: string) {
  return `/?${new URLSearchParams({ project: projectId, view: 'connections', connect: 'github' })}`
}

export function githubConnectionInstallDestination(rawUrl: string, projectId: string, userId: string) {
  const url = githubAppInstallUrl(rawUrl)
  try {
    const state = Array.from(window.crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
    const intent: Installation = { projectId, userId, state, started: Date.now() }
    sessionStorage.setItem(installationKey, JSON.stringify(intent))
    url.searchParams.set('state', state)
  } catch { /* Installation can continue with project selection on return. */ }
  return url.href
}

function readInstallationIntent(state: string | null, userId: string): Installation | undefined {
  if (!state) return
  try {
    const raw = sessionStorage.getItem(installationKey)
    if (!raw) return
    const intent: Installation = JSON.parse(raw)
    const age = Date.now() - intent.started
    if (intent.state === state && intent.userId === userId && age >= 0 && age <= installationLifetime)
      return intent
  } catch { /* A malformed intent requires choosing the project on return. */ }
}

export function GitHubConnectionSetupReturn({ callback, userId }: { callback: GitHubConnectionReturn; userId: string }) {
  return callback.kind === 'registration'
    ? <RegistrationReturn callback={callback} userId={userId} />
    : <InstallationReturn state={callback.state} userId={userId} />
}

function RegistrationReturn({ callback, userId }: { callback: Extract<GitHubConnectionReturn, { kind: 'registration' }>; userId: string }) {
  const started = useRef(false)
  const [error, setError] = useState<string>()
  const { state, code, projectId } = callback
  useEffect(() => {
    if (started.current || !state || !code) return
    started.current = true
    void request<SetupComplete>(`${setupPath(projectId)}/complete`, 'POST', { state, code })
      .then(result => window.location.replace(githubConnectionInstallDestination(result.installUrl, projectId, userId)))
      .catch(error => setError(message(error)))
  }, [code, projectId, state, userId])

  const problem = error ?? ((!state || !code) ? 'GitHub kayıt bilgisi bulunamadı. Kurulumu Bağlantılar bölümünden sürdürebilirsiniz.' : undefined)
  return <main className="launch p-4">
    <section className="panel stack-compact max-w-xl" aria-labelledby="github-connect-return-heading">
      <Brand />
      <h1 id="github-connect-return-heading" className="text-lg font-semibold">GitHub depo bağlantısı</h1>
      {problem ? <>
        <Feedback error={problem} />
        <Button asChild className="justify-self-start"><a href={githubConnectionPage(projectId)}>Bağlantılara dön</a></Button>
      </> : <p className="muted" role="status">GitHub uygulaması hazırlanıyor…</p>}
    </section>
  </main>
}

function InstallationReturn({ state, userId }: { state: string | null; userId: string }) {
  const [intent] = useState(() => readInstallationIntent(state, userId))
  const projects = useResource<Project[]>('/api/projects')
  const project = projects.value?.find(project => project.id === intent?.projectId)
  useEffect(() => {
    if (!project) return
    try { sessionStorage.removeItem(installationKey) } catch { /* Storage is optional. */ }
    window.location.replace(githubConnectionPage(project.id))
  }, [project])

  return <main className="launch p-4">
    <section className="panel stack-compact max-w-xl" aria-labelledby="github-install-return-heading">
      <Brand />
      <h1 id="github-install-return-heading" className="text-lg font-semibold">GitHub depo bağlantısı</h1>
      {projects.pending || project ? <Loading /> : <>
        <Feedback error={projects.error} />
        <p className="muted">GitHub hesabını bağlamak istediğiniz projeyi seçin.</p>
        <div className="stack-compact">
          {projects.value?.map(item => <Button key={item.id} asChild variant="outline"><a href={githubConnectionPage(item.id)}>{item.name}</a></Button>)}
          {projects.error && <Button type="button" variant="outline" onClick={projects.reload}>Yeniden dene</Button>}
          <a href="/" className="text-button">Studio’ya dön</a>
        </div>
      </>}
    </section>
  </main>
}
