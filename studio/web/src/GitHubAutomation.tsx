import { useEffect, useEffectEvent, useId, useState } from 'react'
import { Button } from '@/components/ui/button'
import { ApiError, displayDate, message, projectPath, request } from './api'
import { Feedback, Loading } from './ui'

interface AutomationStatus {
  state: 'ready' | 'registered' | 'received' | 'blocked'
  repository?: string
  reason?: string
  action?: 'connections' | 'workflow' | 'publicUrl' | 'triggers'
  lastAcceptedAt?: string
  firstIssueNumber?: number
  runId?: string
  canRepair?: boolean
}

type Operation = 'activate' | 'repair'
type Attempt =
  | { operation: Operation; outcome: 'pending' | 'succeeded' }
  | { operation: Operation; outcome: 'failed'; result?: AutomationStatus; error: string }

interface Props {
  projectId: string
  flowId: string
  publishedVersion: number
  repository?: string
  owner: boolean
  className: string
  onConnections: () => void
  onWorkflow: () => void
  onRefreshWorkflow: () => void
  onTriggers?: () => void
  onRun: (id: string) => void
  onChanged?: () => void
}

const checkInterval = 5_000

export function GitHubAutomation({
  projectId, flowId, publishedVersion, repository, owner, className,
  onConnections, onWorkflow, onRefreshWorkflow, onTriggers, onRun, onChanged,
}: Props) {
  const heading = useId()
  const path = projectPath(projectId, `/flows/${encodeURIComponent(flowId)}/github-automation`)
  const [savedStatus, setStatus] = useState<AutomationStatus>()
  const [readError, setReadError] = useState<string>()
  const [refresh, setRefresh] = useState(0)
  const [attempt, setAttempt] = useState<Attempt>()
  const failed = attempt?.outcome === 'failed' ? attempt : undefined
  const busy = attempt?.outcome === 'pending'
  const repairing = busy && attempt.operation === 'repair'
  const status = failed ? failed.result : savedStatus
  const { state, reason, action, lastAcceptedAt, firstIssueNumber, runId, canRepair }: Partial<AutomationStatus> = status ?? {}
  const differentRepository = Boolean(status?.repository && repository?.toLowerCase() !== status.repository.toLowerCase())
  const pauseChecks = busy || Boolean(failed)
  const notifyReceipt = useEffectEvent(() => onChanged?.())

  useEffect(() => {
    if (pauseChecks || differentRepository || (state && state !== 'registered')) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const polling = state === 'registered'

    function scheduleCheck() {
      timer = setTimeout(() => {
        if (document.hidden) scheduleCheck()
        else void checkStatus()
      }, checkInterval)
    }

    async function checkStatus() {
      try {
        const next = await request<AutomationStatus>(path, 'GET', undefined, controller.signal)
        if (controller.signal.aborted) return
        setStatus(next)
        setReadError(undefined)
        if (polling && next.state === 'received') notifyReceipt()
        if (polling && next.state === 'registered') scheduleCheck()
      } catch (error) {
        if (controller.signal.aborted) return
        setReadError(error instanceof ApiError && error.status === 403 ? 'GitHub otomasyonunu görmek için proje erişimi gerekiyor.' : message(error))
        if (polling && !(error instanceof ApiError && [401, 403, 404].includes(error.status))) scheduleCheck()
      }
    }

    if (polling) scheduleCheck()
    else void checkStatus()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [differentRepository, path, pauseChecks, refresh, state])

  function retryStatus() {
    setStatus(undefined)
    setReadError(undefined)
    setRefresh(previous => previous + 1)
  }

  async function submit(operation: Operation) {
    if (!owner || !repository || busy || differentRepository) return
    setAttempt({ operation, outcome: 'pending' })
    try {
      const body = operation === 'repair' ? { publishedVersion, repository, repair: true } : { publishedVersion, repository }
      const result = await request<AutomationStatus>(path, 'POST', body)
      if (result.state === 'registered' || result.state === 'received') {
        setStatus(result)
        setReadError(undefined)
        setAttempt({ operation, outcome: 'succeeded' })
        onChanged?.()
        return
      }

      setAttempt({ operation, outcome: 'failed', result, error: result.reason ?? (
        operation === 'repair' ? 'GitHub kaydı onarılamadı.' : 'GitHub otomasyonu etkinleştirilemedi.'
      ) })
    } catch (error) {
      setAttempt({ operation, outcome: 'failed', error: automationError(error) })
    }
  }

  const remedy = differentRepository ? 'workflow' : action
  const allowed = owner && repository && !differentRepository
  const retryOperation = remedy !== 'workflow' ? failed?.operation : undefined
  const offerActivation = allowed && (failed ? retryOperation === 'activate' : state === 'ready')
  const offerRepair = allowed && (failed ? retryOperation === 'repair' : canRepair && (state === 'registered' || state === 'received'))
  const confirmedRepair = !differentRepository && attempt?.outcome === 'succeeded' && attempt.operation === 'repair' &&
    (state === 'registered' || state === 'received')
  const repoParts = repository?.split('/')
  const repositoryUrl = repoParts?.length === 2 ? `https://github.com/${repoParts.map(encodeURIComponent).join('/')}` : undefined

  return <section className={`github-automation ${className}`} aria-labelledby={heading}>
    <div className="github-automation-main">
      <div>
        <h2 id={heading}>GitHub otomasyonu</h2>
        <p className="muted">Yayımlanan v{publishedVersion}{repository && <> · <strong>{repository}</strong></>}</p>
        {!state && !readError && !failed && <Loading label="GitHub otomasyonu kontrol ediliyor…" />}
        {repairing ? <p role="status">GitHub kaydı onarılıyor…</p>
          : differentRepository ? <p role="status">Yayımlanan depo değişti. Devam etmek için akışı yenileyin.</p>
          : failed ? null
          : state === 'registered' ? <p role="status">GitHub webhook’u kaydedildi. Studio ilk GitHub görevini bekliyor.</p>
          : state === 'received' ? <p role="status">İlk GitHub görevi{firstIssueNumber ? ` (#${firstIssueNumber})` : ''} alındı.
            {lastAcceptedAt && <> Son olay <time dateTime={lastAcceptedAt}>{displayDate(lastAcceptedAt)}</time>.</>}
            {reason && <> {reason}</>}
          </p>
          : state === 'ready' && repository ? <p>Otomasyon etkinleştiğinde bu depoda açılan yeni GitHub görevleri akışı başlatır.</p>
          : state === 'ready' ? <p role="status">Yayımlanan depo bilgisi alınamadı. Devam etmek için akışı yenileyin.</p>
          : state === 'blocked' && <p role="status">{reason ?? 'GitHub otomasyonu şu anda etkinleştirilemiyor.'}</p>}
        {!owner && <p className="muted">GitHub otomasyonunu yalnızca proje sahibi etkinleştirebilir.</p>}
      </div>
      <div className="button-row">
        {offerActivation && <Button type="button" disabled={busy} onClick={() => void submit('activate')}>
          {busy ? 'Etkinleştiriliyor…' : failed ? 'Etkinleştirmeyi tekrar dene' : 'GitHub otomasyonunu etkinleştir'}
        </Button>}
        {!failed && !repairing && !differentRepository && state === 'registered' && repositoryUrl && <Button asChild variant="outline">
          <a href={`${repositoryUrl}/issues/new`} target="_blank" rel="noreferrer">GitHub’da görev aç</a>
        </Button>}
        {!failed && !repairing && !differentRepository && state === 'received' && runId && <Button type="button" variant="outline" onClick={() => onRun(runId)}>
          Çalıştırmayı aç
        </Button>}
        {offerRepair && <Button type="button" variant="outline" disabled={busy} onClick={() => void submit('repair')}>
          {failed ? 'Onarmayı tekrar dene' : 'GitHub kaydını onar'}
        </Button>}
        {remedy === 'connections' && <Button type="button" variant="outline" onClick={onConnections}>GitHub bağlantılarını aç</Button>}
        {remedy === 'workflow' && !differentRepository && <Button type="button" variant="outline" onClick={onWorkflow}>Akış düzenleyicisini aç</Button>}
        {(remedy === 'workflow' || (state === 'ready' && !repository)) &&
          <Button type="button" variant="outline" onClick={onRefreshWorkflow}>Yayımlanan akışı yenile</Button>}
        {remedy === 'triggers' && onTriggers && <Button type="button" variant="outline" onClick={onTriggers}>Kayıtlı tetikleyicileri aç</Button>}
        {remedy === 'triggers' && repositoryUrl && <Button asChild variant="outline">
          <a href={`${repositoryUrl}/settings/hooks`} target="_blank" rel="noreferrer">GitHub webhook’larını aç</a>
        </Button>}
        {remedy === 'publicUrl' && !failed && <Button type="button" variant="outline" onClick={retryStatus}>Adresi yeniden kontrol et</Button>}
      </div>
    </div>
    {remedy === 'publicUrl' && <details>
      <summary>HTTPS adresini nasıl ayarlarım?</summary>
      <p className="muted">GitHub’un erişebildiği bir HTTPS alan adını Studio’ya yönlendirin.
        Compose için <code>.env</code> dosyasında <code>STUDIO_PUBLIC_URL</code> değerini bu adrese ayarlayın.
        Değişikliği <code>docker compose up -d --wait studio</code> ile uygulayın.</p>
    </details>}
    <Feedback error={failed?.error ?? (!busy ? readError ?? (state === 'ready' ? reason : undefined) : undefined)}
      success={confirmedRepair ? 'GitHub kaydı onarıldı.' : undefined}
      onRetry={!failed && !busy && readError ? retryStatus : undefined} />
  </section>
}

function automationError(error: unknown) {
  if (error instanceof ApiError && error.status === 403) return 'Bu işlem için proje sahibi yetkisi gerekiyor.'
  return message(error)
}
