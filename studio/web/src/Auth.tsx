import { useState } from 'react'
import { ArrowRight, Copy, Terminal, Workflow } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { request } from './api'
import type { User } from './api'
import { githubIssuePreview, nodeCatalog } from './catalog'
import { ThemeToggle } from './Theme'
import { Brand, Feedback, useAction } from './ui'
import './auth.css'

const bootstrapCommand = 'docker compose exec studio dotnet Studio.Server.dll bootstrap admin'

const stepIO = {
  trigger: ['İmzalı GitHub Issues webhook’u', 'Görev başlığı ve açıklaması'],
  coder: ['GitHub görevi ve bağlı depo', 'Depo çalışma kopyasındaki değişiklikler'],
  test: ['Kod değişikliği ve proje testleri', 'Kabul ölçütlerinin doğrulama sonuçları'],
  reviewer: ['Kod farkı ve test sonuçları', 'Bağımsız inceleme ve varsa bulgular'],
  deliver: ['İncelenen çalışma kopyası', 'Aynı GitHub deposunda taslak çekme isteği'],
} as const

function SampleWorkflow() {
  const template = githubIssuePreview
  const [active, setActive] = useState(0)
  const selected = template.graph.nodes[active]
  const current = nodeCatalog[selected.type]
  const io = stepIO[selected.id as keyof typeof stepIO]
  return <section className="auth-preview-pane" aria-label="Örnek akış">
    <figure className="auth-board">
      <figcaption className="auth-board-caption">
        <Workflow size={18} aria-hidden="true" />
        <span>{template.name}</span>
        <span className="auth-example-label">Etkileşimli örnek</span>
      </figcaption>
      <ol className="sample-graph" aria-label={`${template.name} örnek akış adımları`}>
        {template.graph.nodes.map((node, index) => {
          const item = nodeCatalog[node.type]
          return <li className="sample-node" key={node.id} data-active={active === index}>
            <button type="button" aria-pressed={active === index} onClick={() => setActive(index)}>
              <span className={`node-icon ${item.tone}`}><item.icon size={17} aria-hidden="true" /></span>
              <span><strong>{node.label}</strong><small>{item.title}</small></span>
            </button>
          </li>
        })}
      </ol>
      <div className="auth-step-detail" aria-live="polite">
        <div className="auth-step-name">
          <span className={`node-icon ${current.tone}`}><current.icon size={19} aria-hidden="true" /></span>
          <div><h2>{selected.label}</h2>{selected.type !== 'trigger' && <p>{current.detail}</p>}</div>
        </div>
        <dl>
          <div><dt>Girdi</dt><dd>{io[0]}</dd></div>
          <div><dt>Çıktı</dt><dd>{io[1]}</dd></div>
        </dl>
      </div>
    </figure>
  </section>
}

export function Auth({ onLogin, serverError }: { onLogin: (user: User) => void; serverError?: string }) {
  const [acceptInvite, setAcceptInvite] = useState(false)
  const [credentials, setCredentials] = useState({ username: '', password: '', token: '' })
  const login = useAction()
  const invitation = useAction()
  const copy = useAction()
  const action = acceptInvite ? invitation : login

  return <main className="auth-layout">
    <section className="auth-access" aria-labelledby="auth-title">
      <header className="auth-header"><Brand /><ThemeToggle /></header>
      <div className="auth-form">
        <h1 id="auth-title">{acceptInvite ? 'Daveti kabul edin' : 'Studio’ya giriş yapın'}</h1>
        {acceptInvite && <p>Davet kodunuzla parolanızı belirleyin.</p>}
        <Feedback error={action.error || serverError} />
        <form aria-busy={action.busy} onSubmit={event => {
          event.preventDefault()
          void action.act(async () => {
            const { username, password, token } = credentials
            const user = acceptInvite
              ? await request<User>('/api/auth/accept', 'POST', { token: token.trim(), password })
              : await request<User>('/api/auth/login', 'POST', { username: username.trim(), password })
            onLogin(user)
          })
        }}>
          {acceptInvite ? <label>Davet kodu<Input className="bg-white" autoComplete="off" required value={credentials.token} onChange={event => setCredentials({ ...credentials, token: event.target.value })} /></label>
            : <label>Kullanıcı adı<Input className="bg-white" autoComplete="username" required value={credentials.username} onChange={event => setCredentials({ ...credentials, username: event.target.value })} /></label>}
          <label>{acceptInvite ? 'Parola (en az 12 karakter)' : 'Parola'}<Input className="bg-white" type="password" autoComplete={acceptInvite ? 'new-password' : 'current-password'} required minLength={acceptInvite ? 12 : undefined} maxLength={1024} value={credentials.password} onChange={event => setCredentials({ ...credentials, password: event.target.value })} /></label>
          <Button type="submit" size="lg" className="mt-1 w-full justify-between" disabled={action.busy}>
            {action.busy ? (acceptInvite ? 'Hesap oluşturuluyor…' : 'Giriş yapılıyor…') : (acceptInvite ? 'Hesabı oluştur' : 'Giriş yap')}
            <ArrowRight aria-hidden="true" />
          </Button>
        </form>
        <div className="auth-invite-row">
          <Button variant="outline" type="button" className="w-full" disabled={action.busy} onClick={() => {
            setCredentials(previous => ({ ...previous, password: '' }))
            setAcceptInvite(previous => !previous)
          }}>{acceptInvite ? 'Giriş ekranına dön' : 'Davet kodum var'}</Button>
        </div>
        <details className="auth-setup">
          <summary><Terminal size={16} aria-hidden="true" /> İlk yönetici hesabını nasıl açarım?</summary>
          <p>Devbox klasöründe komutu çalıştırın. Üretilen tek kullanımlık kodu burada kullanın.</p>
          <code>{bootstrapCommand}</code>
          <Button className="mt-2" variant="outline" size="sm" type="button" onClick={() => void copy.act(async () => {
            try { await navigator.clipboard.writeText(bootstrapCommand) } catch { throw new Error('Komutu seçip elle kopyalayabilirsiniz.') }
          }, 'Komut kopyalandı.')}><Copy aria-hidden="true" /> Komutu kopyala</Button>
          <Feedback error={copy.error} success={copy.success} />
        </details>
      </div>
    </section>
    <SampleWorkflow />
  </main>
}
