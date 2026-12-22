import { useEffect, useRef, useState } from 'react'
import { Cable, LoaderCircle, Sparkles } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { githubRepository, sameSource } from '@/lib/github-source'
import type { GitHubSourcePreference } from '@/lib/github-source'
import { ApiError, message, projectPath, request } from './api'
import type { Connection, Flow, Project } from './api'
import { providerNames } from './catalog'
import type { ConnectionDefaultsValue } from './ConnectionDefaults'
import { Feedback, Loading, Modal, useResource } from './ui'

const modelProviders = new Set(['codex', 'claude', 'copilot'])
const publicRepository = 'public'
const savedRepository = 'saved'
const scopedRepository = 'scoped'

function repository(project: Project) {
  if (project.source.kind !== 'git') return undefined
  try {
    const url = new URL(project.source.location)
    const provider = url.origin === 'https://github.com' ? 'github' : url.origin === 'https://dev.azure.com' ? 'azure-devops' : undefined
    if (url.protocol === 'https:') return { location: url.origin + url.pathname, provider }
  } catch {
    return undefined
  }
}

function generationError(error: unknown) {
  if (!(error instanceof ApiError)) return message(error)
  switch (error.status) {
    case 400: return 'Tarifi, model kimliğini ve seçtiğiniz ajan bağlantısını kontrol edin.'
    case 404: return 'Bu projeye erişilemedi. Proje erişiminizi kontrol edin.'
    case 422: return 'Sağlayıcı bağlantıyı reddetti. Bağlantılar ekranından hesabı veya erişim anahtarını kontrol edin.'
    case 429: return 'Taslak oluşturma sınırına ulaşıldı. Biraz bekleyip tekrar deneyin.'
    case 502: return 'Taslak üretilemedi. Tarifi daraltıp tekrar deneyin. Sorun sürerse sağlayıcı bağlantısını kontrol edin.'
    case 504: return 'Ajan süre sınırında yanıt veremedi. Tarifi kısaltıp yeniden deneyin.'
    default: return message(error)
  }
}

export function GenerateFlowDialog({ project, flows, connections, connectionsError, brief, onBrief, onClose, onConnections, onGitHubSettings, onCreated, onContextChange, onSettled }: {
  project: Project
  flows: Flow[]
  connections?: Connection[]
  connectionsError?: string
  brief: string
  onBrief: (brief: string) => void
  onClose: () => void
  onConnections: () => void
  onGitHubSettings: () => void
  onCreated: (flow: Flow) => void
  onContextChange: (project: Project, connections: Connection[]) => void
  onSettled: () => void
}) {
  const [connectionId, setConnectionId] = useState<string>()
  const [existingFlowId, setExistingFlowId] = useState('')
  const [explicitSource, setSourceChoice] = useState<string>()
  const [model, setModel] = useState('')
  const [status, setStatus] = useState<{ pending: 'generation' | 'refresh' | false; error?: string; note?: string }>({ pending: false })
  const [needsRefresh, setNeedsRefresh] = useState(false)
  const inFlight = useRef<AbortController | undefined>(undefined)
  const available = connections?.filter(connection => modelProviders.has(connection.provider))
  const source = repository(project)
  const sourceProvider = source?.provider
  const sourceConnections = sourceProvider ? connections?.filter(connection => connection.provider === sourceProvider && connection.authMode === 'key') ?? [] : []
  const base = projectPath(project.id)
  const defaults = useResource<ConnectionDefaultsValue>(`${base}/connection-defaults`)
  const defaultId = (provider: string) => defaults.value?.personal?.[provider] ?? defaults.value?.shared?.[provider]
  const defaultModel = ['codex', 'claude', 'copilot'].map(defaultId).find(id => available?.some(connection => connection.id === id))
  const readDefault = sourceConnections.find(connection => connection.id === defaultId(`${sourceProvider}-read`))
  const scopedSource = Boolean(project.source.repositoryGrantId)
  const isGitHubSource = !scopedSource && Boolean(githubRepository(project.source))
  const savedAccess = useResource<GitHubSourcePreference>(isGitHubSource ? `${base}/github-source` : null,
    JSON.stringify([project.source.location, project.source.ref]))
  const preference = savedAccess.pending ? undefined : savedAccess.value
  const staleSource = Boolean(preference?.source && !sameSource(preference.source, project.source))
  const knownPreference = preference?.source && !staleSource &&
    (preference.connectionId === null || typeof preference.connectionId === 'string' && preference.connectionId.length > 0)
  const sourceDefault = scopedSource ? scopedRepository
    : isGitHubSource && !knownPreference ? '' : preference?.connectionId ? savedRepository : readDefault?.id ?? publicRepository
  const requestedSource = explicitSource ?? sourceDefault
  const selectedSource = sourceConnections.find(connection => connection.id === requestedSource)
  const lostSource = Boolean(requestedSource && requestedSource !== publicRepository && requestedSource !== savedRepository &&
    requestedSource !== scopedRepository && !selectedSource)
  const sourceChoice = selectedSource || lostSource || requestedSource === sourceDefault ? requestedSource : ''
  const mustChooseSource = project.source.kind === 'git' && (staleSource || !sourceChoice || lostSource)
  const selected = available?.find(connection => connection.id === (connectionId ?? defaultModel))
  const isLoading = connections === undefined && !connectionsError

  useEffect(() => () => { inFlight.current?.abort() }, [])

  async function refreshContext(controller: AbortController) {
    setNeedsRefresh(true)
    setConnectionId('')
    setSourceChoice('')
    setStatus({ pending: 'refresh' })
    const { signal } = controller
    try {
      const [updatedProject, authorizedConnections] = await Promise.all([
        request<Project>(base, 'GET', undefined, signal),
        request<Connection[]>(`${base}/connections`, 'GET', undefined, signal),
      ])
      if (signal.aborted) return
      onContextChange(updatedProject, authorizedConnections)
      savedAccess.reload()
      defaults.reload()
      setNeedsRefresh(false)
      setStatus({ pending: false, note: 'Planlama sırasında proje kaynağı veya seçilen bir bağlantı değişti. Güncel seçeneklerden yeniden seçim yapın.' })
    } catch {
      if (!signal.aborted) setStatus({ pending: false, error: 'Proje kaynağı veya bağlantı bilgisi değişti. Güncel ayarlar alınamadı. Yeniden yüklemeyi deneyin.' })
    }
  }

  async function reloadContext() {
    if (inFlight.current) return
    const controller = new AbortController()
    inFlight.current = controller
    try { await refreshContext(controller) }
    finally { if (inFlight.current === controller) inFlight.current = undefined }
  }

  async function generate() {
    const instruction = brief.trim()
    if (!selected || !instruction || inFlight.current || mustChooseSource || needsRefresh) return
    const controller = new AbortController()
    inFlight.current = controller
    setStatus({ pending: 'generation' })
    try {
      const flow = await request<Flow>(`${base}/flows/generate`, 'POST', {
        brief: instruction, connectionId: selected.id, model: model.trim() || undefined, sourceConnectionId: selectedSource?.id,
        existingFlowId: existingFlowId || undefined,
      }, controller.signal)
      if (!controller.signal.aborted) onCreated(flow)
    } catch (error) {
      if (!controller.signal.aborted) {
        if (error instanceof ApiError && error.status === 409) await refreshContext(controller)
        else {
          onSettled()
          setStatus({ pending: false, error: generationError(error) })
        }
      }
    } finally {
      if (inFlight.current === controller) inFlight.current = undefined
    }
  }

  function cancelRequest() {
    inFlight.current?.abort()
    inFlight.current = undefined
    onSettled()
    setStatus({ pending: false, note: needsRefresh ? 'Güncel ayarları bekleme durduruldu. Devam etmek için ayarları yeniden yükleyin.'
      : 'Yanıt bekleme durduruldu. Bu sırada bir taslak kaydedildiyse Akışlar’da görünür.' })
  }

  const pending = Boolean(status.pending)
  return <Modal title="Ajanla akış oluştur" onClose={onClose} canClose={!status.pending}>
    <p className="muted">Ajan tarifinizden düzenlenebilir bir taslak hazırlar. Akışı inceledikten sonra yayımlayabilir ve çalıştırabilirsiniz.</p>
    <Feedback error={connectionsError} />
    {isLoading && <Loading />}
    {available?.length === 0 && <div className="stack-compact">
      <p>Önce bir Codex, Claude Code veya GitHub Copilot bağlantısı ekleyin.</p>
      <Button type="button" variant="outline" className="justify-self-start" onClick={onConnections}><Cable aria-hidden="true" /> Bağlantılara git</Button>
    </div>}
    {!!available?.length && <form aria-busy={pending} onSubmit={event => { event.preventDefault(); void generate() }}>
      {flows.length > 0 && <label>Başlangıç akışı<select value={existingFlowId} disabled={pending} onChange={event => setExistingFlowId(event.target.value)}>
        <option value="">Yeni akış</option>
        {flows.map(flow => <option key={flow.id} value={flow.id}>{flow.name} taslağını genişlet</option>)}
      </select></label>}
      <label>Akış tarifi<textarea rows={5} required maxLength={4000} disabled={pending}
        placeholder="Sipariş CSV dışa aktarması ekle. Boş listenin yalnızca başlık satırı döndürdüğünü ve virgüllü değerlerin doğru kaçırıldığını doğrula."
        value={brief} onChange={event => onBrief(event.target.value)} /></label>
      <label>Ajan bağlantısı<select required disabled={pending || needsRefresh} value={selected?.id ?? ''} onChange={event => setConnectionId(event.target.value)}>
        <option value="">Bağlantı seçin</option>
        {available.map(connection => <option key={connection.id} value={connection.id}>
          {connection.name} · {providerNames[connection.provider]} · {connection.scope === 'project' ? 'Proje' : 'Kişisel'}{connection.id === defaultModel ? ' · Varsayılan' : ''}
        </option>)}
      </select></label>
      {project.source.kind === 'git' && <div className="stack-compact">
        <label>Depo okuma bağlantısı<select required disabled={pending || needsRefresh || staleSource} value={sourceChoice} onChange={event => setSourceChoice(event.target.value)}>
          {!sourceChoice && <option value="">Depo erişimini seçin</option>}
          {sourceDefault === savedRepository && <option value={savedRepository}>Projede doğrulanan GitHub bağlantısını kullan</option>}
          {sourceDefault === scopedRepository && <option value={scopedRepository}>Projenin kayıtlı depo okuma iznini kullan</option>}
          {sourceDefault === publicRepository && <option value={publicRepository}>Herkese açık depo</option>}
          {lostSource && <option value={sourceChoice} disabled>Önceki bağlantı kaldırıldı</option>}
          {sourceConnections.map(connection => <option key={connection.id} value={connection.id}>{connection.name} · {connection.scope === 'project' ? 'Proje' : 'Kişisel'}</option>)}
        </select></label>
        {source?.location && <p className="muted wrap-anywhere">Depo <code>{source.location}</code><br />Referans <code>{project.source.ref || 'Varsayılan dal (HEAD)'}</code></p>}
        {savedAccess.pending && <p className="muted" role="status">Kayıtlı depo erişimi kontrol ediliyor…</p>}
        {staleSource && <>
          <Feedback error="Kayıtlı depo erişimi güncel proje kaynağına ait. Devam etmek için proje ayarlarını yeniden yükleyin." />
          <Button type="button" variant="outline" className="justify-self-start" disabled={pending || needsRefresh} onClick={() => void reloadContext()}>Güncel proje ayarlarını yükle</Button>
        </>}
        {isGitHubSource && !savedAccess.pending && !staleSource && !knownPreference && <>
          <Feedback error={savedAccess.error || 'Kayıtlı depo erişimi okunamadı.'} />
          <Button type="button" variant="outline" className="justify-self-start" disabled={pending || needsRefresh} onClick={savedAccess.reload}>Kayıtlı erişimi yeniden yükle</Button>
        </>}
        {lostSource && <Feedback error="Depo bağlantısı artık erişilebilir değil. Kullanılacak bağlantıyı yeniden seçin." />}
        <p className="muted">{sourceChoice === savedRepository
          ? 'Bu seçim taslaktan başlattığınız yeni manuel çalıştırmalarda kişisel depo okuma bağlantınızı kullanır.'
          : 'Özel depolar için ayrı bir Git erişimi seçin. Ajan hesabı depo erişimi sağlamaz.'}</p>
        {sourceProvider && sourceDefault !== savedRepository && !sourceConnections.length && <Button type="button" variant="ghost" className="justify-self-start" disabled={pending}
          onClick={sourceProvider === 'github' ? onGitHubSettings : onConnections}>
          <Cable aria-hidden="true" /> {sourceProvider === 'github' ? 'GitHub depo erişimini ayarla' : `${providerNames[sourceProvider]} bağlantılarını aç`}
        </Button>}
      </div>}
      <details><summary>Model ayarı</summary>
        <label>Model kimliği (isteğe bağlı)<Input maxLength={160} disabled={pending} value={model} onChange={event => setModel(event.target.value)} /></label>
        <p className="muted mt-2">Boş bırakırsanız seçilen sağlayıcının varsayılan modeli kullanılır.</p>
      </details>
      <div className="button-row">
        <Button type="submit" disabled={pending || !selected || !brief.trim() || mustChooseSource || needsRefresh}>
          {status.pending === 'generation' ? <LoaderCircle className="animate-spin" aria-hidden="true" /> : <Sparkles aria-hidden="true" />}
          {status.pending === 'generation' ? 'Taslak hazırlanıyor…' : 'Taslak oluştur'}
        </Button>
      </div>
    </form>}
    <Feedback error={status.error} />
    {status.note && <p className="muted" role="status">{status.note}</p>}
    {status.pending === 'generation' && <p className="muted" role="status">Ajan taslağı hazırlıyor. Bu işlem yaklaşık bir buçuk dakika sürebilir.</p>}
    {status.pending === 'refresh' && <p className="muted" role="status">Güncel proje kaynağı ve bağlantılar alınıyor…</p>}
    {pending && <div className="button-row"><Button type="button" variant="outline" onClick={cancelRequest}>Beklemeyi iptal et</Button></div>}
    {needsRefresh && !pending && <div className="button-row"><Button type="button" variant="outline" onClick={() => void reloadContext()}>Güncel ayarları yeniden yükle</Button></div>}
    {status.error && <div className="button-row"><Button type="button" variant="ghost" onClick={onConnections}>Bağlantıları kontrol et</Button></div>}
  </Modal>
}
