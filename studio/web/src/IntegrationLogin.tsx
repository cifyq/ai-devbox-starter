import { useState } from 'react'
import type { ReactNode } from 'react'
import { Button } from '@/components/ui/button'
import { githubAppInstallUrl } from '@/lib/github-source'
import type { Project } from './api'
import { projectPath, request } from './api'
import { providerNames } from './catalog'
import { GitHubConnectionSetup, githubConnectionInstallDestination } from './GitHubConnectionSetup'
import { Feedback, Loading, Modal, useAction, useResource } from './ui'

const authorizationOrigins: Record<string, string[]> = {
  'github': ['https://github.com'],
  'azure-devops': ['https://login.microsoftonline.com', 'https://app.vssps.visualstudio.com'],
  'jira': ['https://auth.atlassian.com'],
  'slack': ['https://slack.com'],
  'teams': ['https://login.microsoftonline.com'],
}

type IntegrationProvider = { provider: string; configured: boolean; reason?: string; installUrl?: string }
type IntegrationApp = IntegrationProvider & { clientId?: string; tenantId?: string; redirectUri: string }
const appsPath = '/api/integrations/oauth/apps'

export function IntegrationLogin({ project, userId, canSetUpGitHub, linkedGitHub, children }: {
  project: Project; userId: string; canSetUpGitHub: boolean; linkedGitHub?: boolean; children: ReactNode
}) {
  const base = projectPath(project.id, '/integrations')
  const providers = useResource<IntegrationProvider[]>(`${base}/providers`)
  const [selected, setSelected] = useState<IntegrationProvider>()
  const [settingUp, setSettingUp] = useState(false)
  const supported = Array.isArray(providers.value) ? providers.value.filter(info => authorizationOrigins[info.provider]) : []
  const github = supported.find(info => info.provider === 'github')
  const services = supported.filter(info => info.provider !== 'github')
  const install = github?.installUrl && safeInstallUrl(github.installUrl)

  return <>
    <section className="provider-picker-group" aria-labelledby="provider-github-source-heading">
      <div>
        <h3 id="provider-github-source-heading">GitHub depo bağlantısı</h3>
        <p className="muted">Depo seçmek ve çekme isteği açmak için GitHub’da giriş yapın.</p>
      </div>
      {providers.pending && <Loading />}
      {providers.error && <><Feedback error={providers.error} />
        <Button type="button" variant="outline" className="justify-self-start" onClick={providers.reload}>Yeniden dene</Button></>}
      {!providers.pending && !providers.error && <div className="button-row">
        {github?.configured
          ? <Button type="button" onClick={() => setSelected(github)}>
            {linkedGitHub ? 'Başka GitHub hesabı bağla' : 'GitHub hesabını bağla'}
          </Button>
          : canSetUpGitHub
            ? <Button type="button" onClick={() => setSettingUp(true)}>GitHub bağlantısını kur</Button>
            : <p className="muted">İlk kurulum için bir Studio yöneticisi GitHub uygulamasını kaydetmelidir.</p>}
        {install && <Button type="button" variant="outline" onClick={() =>
          window.location.assign(githubConnectionInstallDestination(install, project.id, userId))}>GitHub uygulamasını yükle</Button>}
      </div>}
    </section>
    {children}
    {services.length > 0 && <section className="provider-picker-group" aria-labelledby="service-providers-heading">
      <h3 id="service-providers-heading">Servis hesapları</h3>
      <div className="button-row">{services.map(info => <Button type="button" key={info.provider} variant="outline"
        title={!info.configured ? info.reason : undefined} disabled={!info.configured} onClick={() => setSelected(info)}>
        {providerNames[info.provider]} ile bağlan
      </Button>)}</div>
      {services.some(info => !info.configured) && <p className="muted">Devre dışı görünen servisler için Studio yöneticisi oturum uygulamasını ayarlayabilir.</p>}
    </section>}
    {settingUp && <GitHubConnectionSetup project={project} onClose={() => setSettingUp(false)} />}
    {selected && <IntegrationLoginDialog project={project} provider={selected.provider} onClose={() => setSelected(undefined)} />}
  </>
}

function IntegrationLoginDialog({ project, provider, onClose }: { project: Project; provider: string; onClose: () => void }) {
  const [scope, setScope] = useState<'personal' | 'project'>('personal')
  const action = useAction()
  return <Modal title={provider === 'github' ? 'GitHub depo hesabını bağla' : `${providerNames[provider]} ile bağlan`}
    onClose={onClose} canClose={!action.busy}>
    <form onSubmit={event => {
      event.preventDefault()
      void action.act(async () => {
        const path = projectPath(project.id, `/integrations/login/${provider}`)
        const result = await request<{ authorizationUrl: string }>(path, 'POST', { scope })
        const url = new URL(result.authorizationUrl)
        if (url.username || url.password || url.hash || !authorizationOrigins[provider].includes(url.origin) ||
          (provider === 'github' && url.pathname !== '/login/oauth/authorize'))
          throw new Error('Sağlayıcı oturum adresi doğrulanamadı.')
        window.location.assign(url.href)
      })
    }}>
      {project.role === 'owner' ? <label>Kapsam<select value={scope} disabled={action.busy}
        onChange={event => setScope(event.target.value === 'project' ? 'project' : 'personal')}>
        <option value="personal">Kişisel · Kendi çalıştırmalarınız</option>
        <option value="project">Proje · Ortak akışlar ve tetikleyiciler</option>
      </select></label> : <p className="muted">Bu kişisel bağlantıyı kendi çalıştırmalarınızda kullanabilirsiniz.</p>}
      <Feedback error={action.error} />
      <Button type="submit" disabled={action.busy} className="justify-self-start">
        {action.busy ? 'Sağlayıcı açılıyor…' : 'Sağlayıcıda devam et'}
      </Button>
    </form>
  </Modal>
}

function safeInstallUrl(url: string) {
  try { return githubAppInstallUrl(url).href }
  catch { return undefined }
}

export function IntegrationApps() {
  const [open, setOpen] = useState(false)
  const apps = useResource<IntegrationApp[]>(open ? appsPath : null)
  const [selected, setSelected] = useState<IntegrationApp>()
  return <details className="panel" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Servis oturum uygulamaları · Studio geneli</summary>
    <p className="muted mt-2">Sağlayıcıda bir sunucu tarafı uygulaması kaydedin. Studio’nun dönüş adresini sağlayıcının izinli adreslerine ekleyin.</p>
    {apps.pending && <Loading />}
    <Feedback error={apps.error} />
    {apps.value?.map(app => <div key={app.provider} className="button-row justify-between">
      <p><strong>{providerNames[app.provider]}</strong> · {app.configured ? 'Bağlanmaya hazır' : 'Yapılandırma gerekiyor'}</p>
      <Button type="button" variant="outline" onClick={() => setSelected(app)}>{providerNames[app.provider]} ayarları</Button>
    </div>)}
    {selected && <AppDialog key={selected.provider} app={selected} onClose={() => setSelected(undefined)}
      onSaved={() => { setSelected(undefined); apps.reload() }} />}
  </details>
}

function AppDialog({ app, onClose, onSaved }: { app: IntegrationApp; onClose: () => void; onSaved: () => void }) {
  const [clientId, setClientId] = useState(app.clientId ?? '')
  const [clientSecret, setClientSecret] = useState('')
  const [tenantId, setTenant] = useState(app.tenantId ?? '')
  const [redirectUri, setRedirectUri] = useState(app.redirectUri)
  const [disabling, setDisabling] = useState(false)
  const action = useAction()
  const microsoft = app.provider === 'azure-devops' || app.provider === 'teams'
  const path = `${appsPath}/${app.provider}`
  return <Modal title={`${providerNames[app.provider]} uygulaması`} onClose={onClose}>
    <form onSubmit={event => {
      event.preventDefault()
      void action.act(async () => {
        await request(path, 'PUT', { clientId: clientId.trim(), clientSecret: clientSecret.trim(), redirectUri: redirectUri.trim(),
          tenantId: microsoft ? tenantId.trim() : undefined })
        onSaved()
      })
    }}>
      <label>Dönüş adresi<input required type="url" value={redirectUri} onChange={event => setRedirectUri(event.target.value)} /></label>
      <label>İstemci kimliği<input required value={clientId} onChange={event => setClientId(event.target.value)} /></label>
      <label>İstemci sırrı<input required type="password" autoComplete="off" value={clientSecret} onChange={event => setClientSecret(event.target.value)} /></label>
      {microsoft && <label>Entra kiracı kimliği<input required value={tenantId} onChange={event => setTenant(event.target.value)} /></label>}
      {app.reason && <p className="muted">{app.reason}</p>}
      <Feedback error={action.error} />
      <div className="button-row">
        <Button type="submit" disabled={action.busy || disabling}>Uygulamayı kaydet</Button>
        {app.clientId && !disabling && <Button type="button" variant="outline" disabled={action.busy} onClick={() => setDisabling(true)}>Devre dışı bırak</Button>}
        {disabling && <>
          <Button type="button" variant="destructive" disabled={action.busy} onClick={() => void action.act(async () => {
            await request(path, 'DELETE')
            onSaved()
          })}>Devre dışı bırakmayı onayla</Button>
          <Button type="button" variant="ghost" onClick={() => setDisabling(false)}>Vazgeç</Button>
        </>}
      </div>
    </form>
  </Modal>
}
