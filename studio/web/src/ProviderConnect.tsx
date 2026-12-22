import { useEffect, useEffectEvent, useRef, useState } from 'react'
import { ArrowUpRight, CodeXml, Copy, GitPullRequest, RefreshCw, Sparkles, Terminal } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ApiError, message, projectPath, request } from './api'
import type { Connection, Project } from './api'
import { providerNames } from './catalog'
import { Feedback, Modal, useAction } from './ui'
import './provider-connect.css'

export type DeviceProvider = 'codex' | 'copilot'

type DeviceLogin = {
  id: string
  status: 'pending' | 'connected' | 'expired' | 'failed'
  verificationUrl?: string
  userCode?: string
  connection?: Connection
}

const deviceProviders = {
  codex: {
    account: 'ChatGPT',
    url: 'https://auth.openai.com/codex/device',
  },
  copilot: {
    account: 'GitHub',
    url: 'https://github.com/login/device',
  },
} as const

const openAIKeys = { href: 'https://platform.openai.com/api-keys', label: 'OpenAI API anahtarları' }
const claudeKeys = { href: 'https://platform.claude.com/keys/api-keys', label: 'Claude Console’u aç' }
const githubKeys = { href: 'https://github.com/settings/personal-access-tokens', label: 'GitHub erişim anahtarları' }
const keyLinks: Record<string, { href: string; label: string; detail?: string }> = {
  codex: openAIKeys,
  openai: openAIKeys,
  claude: claudeKeys,
  anthropic: claudeKeys,
  copilot: { ...githubKeys, detail: 'Fine-grained anahtarınıza Copilot Requests izni verin.' },
  github: githubKeys,
  'azure-devops': {
    href: 'https://learn.microsoft.com/azure/devops/organizations/accounts/use-personal-access-tokens-to-authenticate',
    label: 'Azure DevOps anahtar rehberi',
  },
}

export function ProviderKeyLink({ provider }: { provider: string }) {
  const link = keyLinks[provider]
  if (!link) return null
  return <div className="provider-key-link">
    <a href={link.href} target="_blank" rel="noopener noreferrer">{link.label}<ArrowUpRight size={14} aria-hidden="true" /></a>
    {link.detail && <p>{link.detail}</p>}
  </div>
}

export function AgentProviderChoices({ onDevice, onKey }: {
  onDevice: (provider: DeviceProvider) => void
  onKey: (provider: string) => void
}) {
  return <section aria-labelledby="native-providers-heading" className="provider-picker-group">
    <h3 id="native-providers-heading">Ajan hesapları</h3>
    <div className="provider-choice-grid">
      <article className="provider-choice">
        <span className="provider-icon provider-icon-codex"><CodeXml size={21} aria-hidden="true" /></span>
        <h4>Codex</h4>
        <Button type="button" variant="outline" onClick={() => onDevice('codex')}>ChatGPT ile bağlan</Button>
      </article>
      <article className="provider-choice">
        <span className="provider-icon provider-icon-copilot"><GitPullRequest size={21} aria-hidden="true" /></span>
        <h4>GitHub Copilot</h4>
        <Button type="button" variant="outline" onClick={() => onDevice('copilot')}>Copilot hesabını bağla</Button>
      </article>
      <article className="provider-choice">
        <span className="provider-icon provider-icon-claude"><Sparkles size={21} aria-hidden="true" /></span>
        <h4>Claude Code</h4>
        <Button type="button" variant="outline" onClick={() => onKey('claude')}>Claude API anahtarı ekle</Button>
      </article>
    </div>
  </section>
}

function verificationLink(provider: DeviceProvider, raw?: string) {
  if (!raw) return undefined
  try {
    const url = new URL(raw)
    return url.href === deviceProviders[provider].url ? url.href : undefined
  } catch {
    return undefined
  }
}

export function DeviceLoginDialog({ project, provider, onClose, onAdded }: {
  project: Project
  provider: DeviceProvider
  onClose: () => void
  onAdded: (connection: Connection) => void
}) {
  const account = deviceProviders[provider].account
  const endpoint = projectPath(project.id, '/device-logins')
  const [name, setName] = useState(`Kişisel ${providerNames[provider]}`)
  const [login, setLogin] = useState<DeviceLogin>()
  const [pollError, setPollError] = useState<string>()
  const [pollAttempt, setPollAttempt] = useState(0)
  const activeId = useRef<string | undefined>(undefined)
  const active = useRef(false)
  const startAction = useAction()
  const copyAction = useAction()
  const pendingId = login?.status === 'pending' ? login.id : undefined
  const consentLink = verificationLink(provider, login?.verificationUrl)

  useEffect(() => {
    active.current = true
    return () => {
      active.current = false
      const id = activeId.current
      activeId.current = undefined
      if (id) void request(`${endpoint}/${encodeURIComponent(id)}`, 'DELETE').catch(() => {})
    }
  }, [endpoint])

  function receive(next: DeviceLogin) {
    if (next.status === 'connected' && next.connection) {
      activeId.current = undefined
      onAdded(next.connection)
      return
    }
    if (next.status === 'connected') throw new Error('Giriş tamamlandı ancak bağlantı kaydı alınamadı.')
    if (next.verificationUrl && !verificationLink(provider, next.verificationUrl))
      throw new Error('Sağlayıcı doğrulama adresi tanınamadı. Girişi yeniden başlatın.')
    activeId.current = next.status === 'pending' ? next.id : undefined
    setLogin(previous => next.status === 'pending' && previous?.id === next.id ? {
      ...next,
      verificationUrl: next.verificationUrl ?? previous.verificationUrl,
      userCode: next.userCode ?? previous.userCode,
    } : next)
  }

  const receivePoll = useEffectEvent(receive)
  useEffect(() => {
    if (!pendingId) return
    const id = pendingId
    const controller = new AbortController()
    let timer: number
    async function poll() {
      try {
        const next = await request<DeviceLogin>(`${endpoint}/${encodeURIComponent(id)}/poll`, 'POST', undefined, controller.signal)
        if (controller.signal.aborted) return
        receivePoll(next)
        if (next.status === 'pending') timer = window.setTimeout(poll, 3000)
      } catch (error) {
        if (controller.signal.aborted) return
        if (error instanceof ApiError && (error.status === 404 || error.status === 410)) {
          activeId.current = undefined
          setLogin({ id, status: 'expired' })
          return
        }
        setPollError(message(error))
      }
    }
    timer = window.setTimeout(poll, pollAttempt ? 0 : 3000)
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [endpoint, pendingId, pollAttempt])

  return <Modal title={`${account} hesabını bağla`} onClose={onClose}>
    <p className="muted">Kişisel bağlantı · Kendi çalıştırmalarınız için.</p>
    {pendingId ? <div className="device-login-status">
      {login?.userCode && consentLink ? <>
        <p>Tek kullanımlık kodu kopyalayın, ardından {account} girişini açıp kodu sağlayıcının sayfasına girin.</p>
        <div className="device-login-code">
          <code aria-label="Tek kullanımlık giriş kodu">{login.userCode}</code>
          <Button type="button" variant="outline" size="sm" onClick={() => void copyAction.act(async () => {
            await navigator.clipboard.writeText(login.userCode!)
          }, 'Kod kopyalandı.')}><Copy aria-hidden="true" /> Kodu kopyala</Button>
        </div>
        <Button asChild><a href={consentLink} target="_blank" rel="noopener noreferrer">{account} girişini aç<ArrowUpRight aria-hidden="true" /></a></Button>
        <Feedback error={copyAction.error} success={copyAction.success} />
      </> : <p role="status">Sağlayıcıdan giriş kodu bekleniyor…</p>}
      {pollError ? <>
        <Feedback error={pollError} />
        <Button type="button" variant="outline" onClick={() => { setPollError(undefined); setPollAttempt(attempt => attempt + 1) }}>
          <RefreshCw aria-hidden="true" /> Durumu tekrar kontrol et
        </Button>
      </> : login?.userCode && consentLink && <p className="muted" role="status">Tarayıcıdaki onayınız bekleniyor…</p>}
    </div> : <form onSubmit={event => {
      event.preventDefault()
      setPollError(undefined)
      setPollAttempt(0)
      void startAction.act(async () => {
        const next = await request<DeviceLogin>(endpoint, 'POST', { provider, name: name.trim() })
        if (next.status === 'pending') activeId.current = next.id
        if (!active.current) {
          if (next.status === 'pending') await request(`${endpoint}/${encodeURIComponent(next.id)}`, 'DELETE')
          return
        }
        try { receive(next) }
        catch (error) {
          if (activeId.current) {
            activeId.current = undefined
            void request(`${endpoint}/${encodeURIComponent(next.id)}`, 'DELETE').catch(() => {})
          }
          throw error
        }
      })
    }}>
      {login?.status === 'expired' && <Feedback error="Giriş kodunun süresi doldu. Yeni bir kod alın." />}
      {login?.status === 'failed' && <Feedback error="Sağlayıcı girişi tamamlayamadı. Hesap erişimini kontrol edin ve yeni bir kod alın." />}
      {provider === 'codex' && <p className="muted">Kod üretilmiyorsa ChatGPT güvenlik ayarlarında Codex cihaz kodu girişini etkinleştirin.</p>}
      <label>Bağlantı adı<Input required maxLength={120} value={name} onChange={event => setName(event.target.value)} /></label>
      <Feedback error={startAction.error} />
      <Button type="submit" disabled={startAction.busy}>{startAction.busy ? 'Giriş kodu alınıyor…' : 'Giriş kodu al'}</Button>
    </form>}
    {!pendingId && <details>
      <summary>Çalıştırmada hangi bağlantı kullanılır?</summary>
      <p className="muted mt-2">Akışta bir bağlantı eşlenmemişse Studio varsayılan bağlantıyı veya tek uygun bağlantıyı kullanır.
        Başka bir bağlantı seçmek için çalıştırma özetinde <strong>Değiştir</strong> düğmesini kullanın.</p>
    </details>}
    <div className="flex justify-end">
      <Button type="button" variant="ghost" onClick={onClose}>Vazgeç</Button>
    </div>
  </Modal>
}

export function NativeOnlyHint() {
  return <p className="native-provider-hint"><Terminal size={16} aria-hidden="true" /> Cursor, Gemini, Qwen, Kimi, OpenCode ve Kilo oturumlarını Devbox terminalinden açın.</p>
}
