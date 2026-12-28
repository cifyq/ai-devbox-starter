import { CircleAlert, FolderGit2, Play, RotateCcw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { githubRepository } from '@/lib/github-source'
import { workflowRepository } from '@/lib/workflow-source'
import type { Graph, Project, Run, User } from './api'
import { defaultCorrectionRoundLimit } from './api'
import { correctionFormatError, reviewCorrectionLimitReached, unsuccessfulManualCorrection } from './run-result'

const legacyGitPrefix = 'The registered Git reference could not be fetched'
const gitFailures = {
  git_ref_not_found: {
    title: 'Git referansı bulunamadı',
    help: 'Dal, etiket veya commit’i uzak deponuzla karşılaştırın. Varsayılan dalı kullanmak için referans alanını boş bırakabilirsiniz.',
    source: true,
    connection: false,
  },
  git_access_denied: {
    title: 'Git deposuna erişilemedi',
    help: 'Depo adresini ve hesabın okuma iznini kontrol edin. Özel depolar için okuma yetkili bir GitHub veya Azure DevOps bağlantısı seçin.',
    source: true,
    connection: true,
  },
  git_unavailable: {
    title: 'Git hizmetine ulaşılamadı',
    help: 'Çalıştırma servisinin ağ erişimini ve Git sağlayıcısının durumunu kontrol edin. Erişim düzeldiğinde aynı kaynakla tekrar deneyebilirsiniz.',
    source: false,
    connection: false,
  },
  git_fetch_failed: {
    title: 'Git kaynağı alınamadı',
    help: 'Depo adresi, dal veya etiket ve özel depo için seçilen bağlantının okuma iznini kontrol edin.',
    source: true,
    connection: true,
  },
} as const

type GitFailureCode = keyof typeof gitFailures

const gitHubAccessHelp = {
  anonymous: 'Studio bu istekte GitHub bağlantısı kullanmadı. Depo özelse bir okuma bağlantısı seçin. Herkese açıksa depo adresini doğrulayın.',
  connection: 'Seçili GitHub bağlantısıyla depoya erişilemedi. Adresi ve anahtarın bu depo için Contents okuma iznini doğrulayın.',
  revoked: 'Bu çalıştırmanın GitHub bağlantısı artık kullanılamıyor. Geçerli bir depo okuma bağlantısı seçin.',
} as const

function asRecord(value: unknown) {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : undefined
}

function isLegacyGit(value: unknown) {
  return typeof value === 'string' && value.startsWith(legacyGitPrefix)
}

function gitCode(value: unknown): GitFailureCode | undefined {
  if (typeof value === 'string' && Object.hasOwn(gitFailures, value)) return value as GitFailureCode
  if (isLegacyGit(value)) return 'git_fetch_failed'
  return undefined
}

export function identifyGitFailure(run: Run) {
  if (run.status !== 'failed') return undefined
  const outputs = Object.values(run.steps ?? {}).filter(step => step.status === 'failed').map(step => asRecord(step.output))
  const detail = outputs.find(output => gitCode(output?.errorCode))
  const legacy = outputs.find(output => isLegacyGit(output?.summary))
  const code = gitCode(detail?.errorCode) ?? gitCode(legacy?.summary) ?? gitCode(run.error)
  if (!code) return undefined
  const source = asRecord(detail?.source) ?? asRecord(legacy?.source) ?? asRecord(run.source)
  const access = detail?.repoAccess
  const repoAccess = typeof access === 'string' && Object.hasOwn(gitHubAccessHelp, access) ? access as keyof typeof gitHubAccessHelp : undefined
  return { code, source, repoAccess }
}

function safeGitLocation(source?: Record<string, unknown>) {
  if (source?.kind !== 'git' || typeof source.location !== 'string') return undefined
  try {
    const url = new URL(source.location)
    return url.protocol === 'https:' && url.pathname !== '/' ? `${url.origin}${url.pathname}` : undefined
  } catch {
    return undefined
  }
}

function safeGitRef(source?: Record<string, unknown>) {
  if (typeof source?.ref === 'string' && /^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,199}$/.test(source.ref)) return source.ref
}

export function safeRunEvidence(value: unknown) {
  const evidence = withoutTraceBody(value)
  const output = asRecord(evidence)
  const source = asRecord(output?.source)
  if (source?.kind !== 'git' || (!gitCode(output?.errorCode) && !isLegacyGit(output?.summary))) return evidence
  return { ...output, source: { kind: 'git', location: safeGitLocation(source), ref: safeGitRef(source) } }
}

/** The agent session has its own section; the raw view only says how many events it holds. */
function withoutTraceBody(value: unknown) {
  const output = asRecord(value)
  if (!output || !('agentTrace' in output)) return value
  const events = asRecord(output.agentTrace)?.events
  return { ...output, agentTrace: `[${Array.isArray(events) ? events.length : 0} olay — Ajan oturumu bölümünde]` }
}

export function RunFailure({ run, graph, gitFailure, project, user, onSourceSettings, onGitHubSettings, onConnections, onWorkflow, onFreshRun, onRetrySame, busy }: {
  run: Run
  graph: Graph
  gitFailure?: ReturnType<typeof identifyGitFailure>
  project: Project
  user: User
  onSourceSettings: () => void
  onGitHubSettings: () => void
  onConnections: () => void
  onWorkflow?: (nodeId?: string) => void
  onFreshRun?: () => void
  onRetrySame?: () => void
  busy: boolean
}) {
  if (gitFailure) {
    const { code, source, repoAccess } = gitFailure
    const guidance = gitFailures[code]
    const location = safeGitLocation(source)
    const ref = safeGitRef(source)
    const canFixSource = project.role === 'owner' && user.isAdmin
    const usesGitHub = Boolean(location?.startsWith('https://github.com/') && githubRepository(project.source))
    const workflowSource = workflowRepository(graph.nodes)
    const projectGitHubAccess = usesGitHub && !workflowSource && !project.source.repositoryGrantId
    const sourceNode = workflowSource ? graph.nodes.find(node => node.type === 'trigger') : undefined
    const hasStepGitConnection = graph.nodes.some(({ config }) =>
      typeof config.sourceConnection === 'string' && config.sourceConnection.trim() !== '')
    const help = usesGitHub && code === 'git_access_denied' && repoAccess ? gitHubAccessHelp[repoAccess] : guidance.help
    return <section className="run-diagnostic mb-5 rounded-lg border border-amber-200 bg-amber-50 p-4 text-amber-950" aria-labelledby="run-diagnostic-title">
      <header className="mb-2 flex items-center gap-2"><FolderGit2 size={19} aria-hidden="true" /><h2 id="run-diagnostic-title">{guidance.title}</h2></header>
      <p className="max-w-[78ch] text-sm">{help}</p>
      {location && <dl className="my-3 grid gap-2 rounded-md border border-amber-200 bg-white/60 px-3 py-2 text-sm">
        <div><dt className="text-xs font-medium text-amber-900">Denenen depo</dt><dd className="wrap-anywhere">{location}</dd></div>
        {(!source?.ref || ref) && <div><dt className="text-xs font-medium text-amber-900">Referans</dt><dd>{ref ?? 'Varsayılan dal (HEAD)'}</dd></div>}
      </dl>}
      {guidance.source && !canFixSource && <p className="mt-2 text-sm">{workflowSource ? 'Akış deposunu' : 'Proje kaynağını'} güncellemek için projenin sahibi olan Studio yöneticinize başvurun.</p>}
      {guidance.connection && (projectGitHubAccess
        ? <p className="mt-2 max-w-[78ch] text-sm">Özel GitHub deposunu okumak için <strong>Proje ayarları → GitHub depo erişimi</strong> bölümünde depo okuma bağlantınızı doğrulayın ve kaydedin. Codex ve Copilot oturumları ayrı birer ajan bağlantısıdır.</p>
        : workflowSource ? <p className="mt-2 max-w-[78ch] text-sm">Akışın tetikleyici adımında kullanılan depo bağlantısını veya okuma iznini kontrol edin.</p>
        : <p className="mt-2 max-w-[78ch] text-sm">Depoyu okuma yetkili bir bağlantı ekleyin. Akışta depo kullanan adımların <strong>Özel depo bağlantı adı</strong> alanını ayarlayıp yayımlayın.</p>)}
      {guidance.connection && projectGitHubAccess && hasStepGitConnection && <p className="mt-2 text-sm">Bu akışta adım için ayrıca seçilmiş depo bağlantıları var. O adımlarda seçilen bağlantı kullanılır.</p>}
      <p className="mt-2 text-sm">Bu çalıştırma, başlatıldığı andaki kaynak ve bağlantı seçimlerini kullanır. Bunları güncellediyseniz yeni bir çalıştırma başlatın.</p>
      <div className="mt-3 flex flex-wrap gap-2">
        {guidance.source && canFixSource && (workflowSource
          ? onWorkflow && <Button type="button" variant="outline" onClick={() => onWorkflow(sourceNode?.id)}>Akış deposunu düzenle</Button>
          : <Button type="button" variant="outline" onClick={onSourceSettings}>Proje kaynağını düzenle</Button>)}
        {guidance.connection && (projectGitHubAccess
          ? <Button type="button" variant="outline" onClick={onGitHubSettings}>GitHub erişimini ayarla</Button>
          : <Button type="button" variant="outline" onClick={onConnections}>Bağlantıları kontrol et</Button>)}
        {guidance.connection && (!projectGitHubAccess || hasStepGitConnection) && onWorkflow && !(workflowSource && canFixSource) &&
          <Button type="button" variant="outline" onClick={() => onWorkflow()}>Akışı düzenle</Button>}
        {onFreshRun && <Button type="button" onClick={onFreshRun}><Play aria-hidden="true" /> Yeni çalıştırma başlat</Button>}
        {code === 'git_unavailable' && onRetrySame && <Button type="button" variant="outline" disabled={busy} onClick={onRetrySame}><RotateCcw aria-hidden="true" /> Aynı kaynakla yeniden dene</Button>}
      </div>
      {run.error && <details className="mt-3"><summary>Teknik hata özeti</summary><pre>{run.error}</pre></details>}
    </section>
  }
  if (run.status !== 'failed' && run.status !== 'interrupted') return null

  const exhaustedReview = run.status === 'failed' ? graph.nodes.find(node =>
    node.type === 'reviewer' && run.steps?.[node.id]?.repairState === 'exhausted') : undefined
  const failedTest = graph.nodes.find(node => node.type === 'test' && run.steps?.[node.id]?.status === 'failed')
  let title = 'Çalıştırma tamamlanamadı'
  let help = 'Başarısız adımın çıktısını ve teknik hata özetini inceleyin.'
  let evidenceLabel = 'Adımları ve kanıtları incele'
  const evidenceNode = exhaustedReview ?? failedTest
  const correction = run.capabilities?.correction
  const correctionError = correctionFormatError(undefined, run.error)
  if (run.status === 'interrupted') {
    title = 'Çalıştırma kesintiye uğradı'
    help = 'Yeniden başlatmadan önce tamamlanan adımları ve varsa teslimat çıktısını kontrol edin.'
  } else if (exhaustedReview) {
    const history = run.steps?.[exhaustedReview.id]?.repairHistory
    const lastResult = history?.at(-1)
    const limit = run.graph?.correctionRoundLimit ?? defaultCorrectionRoundLimit
    const manuallyFailed = run.error === unsuccessfulManualCorrection
    const totalLimitReached = run.error === reviewCorrectionLimitReached
    title = totalLimitReached ? 'Toplam düzeltme sınırına ulaşıldı' : manuallyFailed ? 'Elle başlatılan düzeltme başarısız' : 'Otomatik düzeltme sınırına ulaşıldı'
    if (lastResult?.type === 'test' && lastResult.status === 'failed') {
      help = `Düzeltme turu ${lastResult.round} sırasında doğrulama başarısız oldu. Düzeltme geçmişindeki test çıktısını kontrol edin.`
    } else if (totalLimitReached) {
      help = 'Bu çalıştırmada toplam 10 düzeltme turu kullanıldı. Kalan inceleme bulgularını ve test sonuçlarını değerlendirin.'
    } else if (manuallyFailed) {
      help = 'Düzeltme geçmişindeki inceleme bulgularını ve test sonuçlarını kontrol edin.'
    } else {
      help = `Bu çalıştırmada otomatik düzeltme sınırı ${limit} tur. İnceleme bulgularını düzeltme geçmişinde değerlendirin.`
    }
    evidenceLabel = history?.length ? 'Düzeltme geçmişini incele' : 'İnceleme bulgularını aç'
  } else if (failedTest) {
    title = 'Doğrulama adımı başarısız'
    help = 'Başarısız adımın komut çıktısını ve kanıtlarını inceleyin.'
    evidenceLabel = 'Başarısız testi incele'
  }
  const repairEvidence = correction && run.steps?.[correction.ownerId]?.repairHistory?.length ? correction.ownerId : undefined
  const evidenceId = repairEvidence ?? evidenceNode?.id
  return <section className="run-diagnostic mb-5 grid justify-items-start gap-2 rounded-lg border bg-card p-4" aria-labelledby="run-diagnostic-title">
    <header className="flex items-center gap-2"><CircleAlert size={18} aria-hidden="true" /><h2 id="run-diagnostic-title">{title}</h2></header>
    <p className="muted">{correctionError || help}</p>
    <Button asChild variant="outline" size="sm"><a href={evidenceId ? `#run-step-${encodeURIComponent(evidenceId)}` : '#run-evidence'}>
      {repairEvidence ? 'Düzeltme geçmişini incele' : evidenceLabel}
    </a></Button>
    {run.error && <details className="w-full"><summary>Teknik hata özeti</summary><pre>{run.error}</pre></details>}
  </section>
}
