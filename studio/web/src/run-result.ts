import { githubRepository } from '@/lib/github-source'
import type { Graph, Run, Source, Step } from './api'

export const activeRunStatuses = new Set(['queued', 'running', 'waiting_approval', 'waiting_connection', 'waiting_external'])

export const pullRequestStates = {
  merged: 'Çekme isteği birleştirildi', pending: 'Birleştirme denetimleri bekleniyor', blocked: 'Birleştirme engellendi',
  draft: 'Taslak çekme isteği açıldı', open: 'Çekme isteği açıldı',
}

export function outputRecord(value: unknown) {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : undefined
}

/** The coder's open question on a paused step, or nothing when the output is not a clarification gate. */
export function readClarification(output: unknown) {
  const record = outputRecord(output)
  const question = outputRecord(record?.clarification)
  if (record?.kind !== 'clarification' || !question || typeof question.question !== 'string') return undefined
  const options = (Array.isArray(question.options) ? question.options : []).flatMap(item => {
    const option = outputRecord(item)
    return typeof option?.id === 'string' && typeof option.label === 'string'
      ? [{ id: option.id, label: option.label, description: typeof option.description === 'string' ? option.description : undefined }] : []
  })
  const round = record.round
  const maxRounds = record.maxRounds
  if (typeof round !== 'number' || typeof maxRounds !== 'number' || typeof record.gateToken !== 'string') return undefined
  const findings = Array.isArray(record.findings) ? record.findings.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())) : []
  return { question: question.question, options, allowFreeText: question.allowFreeText === true, round, maxRounds, gateToken: record.gateToken,
    questionSource: typeof record.questionSource === 'string' ? record.questionSource : undefined,
    operation: typeof record.operation === 'string' ? record.operation : undefined,
    report: typeof record.report === 'string' && record.report.trim() ? record.report : undefined,
    findings, correctionRound: typeof record.correctionRound === 'number' ? record.correctionRound : undefined }
}

/** Turkish text for the coder failure codes. The coder's own reason, when sent, is shown as plain text next to it. */
export function coderFailure(code: unknown) {
  switch (code) {
    case 'coder_cannot_implement': return 'Kodlayıcı bu görevi uygulayamadı'
    case 'unsupported_operation': return "Görev Studio'nun yapamadığı bir işlem istiyor"
    case 'coder_format_invalid': return 'Kodlayıcının yanıtı kullanılabilir bir diff değildi. Maskelenmiş yanıt ekte.'
    case 'coder_patch_rejected': return 'Kodlayıcının diff’i depoya uygulanamadı. Maskelenmiş yanıt ekte.'
    case 'clarification_invalid': return 'Kodlayıcı geçersiz bir soru gönderdi.'
    case 'agent_timeout': return 'Ajan süre sınırını aştı. Yarım kalan çalışması atıldı.'
    case 'agent_failed': return 'Ajan oturumu başarısız oldu. Ayrıntı için ajan dökümüne ve ham adım çıktısına bakın.'
    case 'agent_no_change': return 'Ajan işini bitirdi ama hiçbir dosyayı değiştirmedi.'
    case 'agent_patch_policy': return 'Ajanın değişikliği diff kurallarına uymuyor.'
  }
}

const number = (value: unknown) => typeof value === 'number' && Number.isFinite(value) ? value : undefined

/** "3 dk 12 sn", "45 sn". */
export function formatDuration(ms: number) {
  const seconds = Math.max(0, Math.round(ms / 1000))
  const minutes = Math.floor(seconds / 60)
  return minutes ? `${minutes} dk ${seconds % 60} sn` : `${seconds} sn`
}

const costFormat = new Intl.NumberFormat('tr-TR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

/** What the agent run of a coder step reports about itself. Every part is optional. */
export function readAgentEvidence(record?: Record<string, unknown>) {
  if (!record) return undefined
  const usage = outputRecord(record.agentUsage)
  const duration = number(usage?.durationMs)
  const cost = number(usage?.costUsd)
  const turns = number(usage?.turns)
  const usageLine = [duration !== undefined && `Süre ${formatDuration(duration)}`, cost !== undefined && `Maliyet $${costFormat.format(cost)}`,
    turns !== undefined && `${turns} tur`].filter(Boolean).join(' · ')
  const tests = (Array.isArray(record.agentTests) ? record.agentTests : []).flatMap(item => {
    const test = outputRecord(item)
    return typeof test?.command === 'string' && typeof test.exitCode === 'number' ? [{ command: test.command, exitCode: test.exitCode }] : []
  })
  const unsupported = (Array.isArray(record.unsupportedOperations) ? record.unsupportedOperations : []).flatMap(item => {
    const entry = outputRecord(item)
    return typeof entry?.operation === 'string' ? [{ operation: entry.operation, report: typeof entry.report === 'string' ? entry.report : '' }] : []
  })
  const text = (value: unknown) => typeof value === 'string' && value.trim() ? value : undefined
  const execution = record.execution === 'agent' || record.execution === 'prompt' ? record.execution : undefined
  const paths = (Array.isArray(record.paths) ? record.paths : []).filter((item): item is string => typeof item === 'string')
  return { execution, downgraded: record.executionDowngraded === 'intake', summary: text(record.agentSummary) === '(no report)' ? undefined : text(record.agentSummary), noReport: record.agentSummary === '(no report)', usageLine, tests, unsupported,
    notImplemented: text(record.notImplemented), paths: record.errorCode === 'agent_patch_policy' ? paths : [] }
}

export function correctionFormatError(code: unknown, summary: unknown) {
  if (code === 'correction_format_invalid' || summary === 'correction_format_invalid' ||
      typeof summary === 'string' && summary.includes('Provide a bounded Git diff or an explicit evidence-only correction reason.'))
    return 'Düzeltme çıktısı geçersiz. Kodlayıcı, kapsamı sınırlı bir Git farkı veya neden yalnızca kanıt sunduğunu açıklayan bir gerekçe vermeli.'
}

export const unsuccessfulManualCorrection = 'The manually requested correction round did not pass. Review its findings and test results.'
export const reviewCorrectionLimitReached = 'The run has used its review correction limit of 10 rounds. Review the remaining findings and test results.'

export function awaitingCorrection(run: Run) {
  return run.status === 'failed' &&
    Boolean(run.capabilities?.correctionAvailable ?? run.capabilities?.correction?.canContinue) &&
    Object.values(run.steps ?? {}).some(step => step.repairState === 'awaiting_confirmation')
}

// Run history URLs have already been matched to the saved source by RunOverview.SafePullRequest.
export function directPullRequest(candidate: unknown, source?: Source) {
  if (typeof candidate !== 'string' || candidate.length > 2048 || !URL.canParse(candidate)) return
  const url = new URL(candidate)
  if (url.href.toLowerCase() !== candidate.toLowerCase() || url.username || url.password || url.search || url.hash) return
  if (url.origin === 'https://github.com') {
    const github = /^\/([A-Za-z0-9][A-Za-z0-9-]{0,38}\/[A-Za-z0-9_.-]{1,100})\/pull\/[1-9][0-9]{0,19}$/.exec(url.pathname)
    if (!github) return
    if (!source) return url.href
    const repository = githubRepository(source)
    if (repository && `${repository.owner}/${repository.name}`.toLowerCase() === github[1].toLowerCase()) return url.href
    return
  }
  if (url.origin !== 'https://dev.azure.com') return
  const path = url.pathname.split('/')
  const segments = [path[1], path[2], path[4]]
  if (path.length !== 7 || path[3] !== '_git' || path[5] !== 'pullrequest' ||
      !/^[1-9][0-9]{0,19}$/.test(path[6]) || !segments.every(validAzureSegment)) return
  if (!source) return url.href
  const location = source.kind === 'git' && URL.canParse(source.location) ? new URL(source.location) : undefined
  if (location?.origin !== url.origin || location.username || location.password || location.search || location.hash ||
      !/^https:\/\/dev\.azure\.com\//i.test(source.location)) return
  try {
    const expected = decodeURIComponent(location.pathname.replace(/\/+$/, ''))
    if (expected.toLowerCase() === decodeURIComponent(path.slice(0, 5).join('/')).toLowerCase()) return url.href
  } catch { /* The saved source contains malformed escapes. */ }
}

function validAzureSegment(value?: string) {
  return Boolean(value && /^(?:[A-Za-z0-9_.-]|%20)+$/.test(value) && value !== '.' && value !== '..' &&
    !value.startsWith('%20') && !value.endsWith('%20'))
}

export function deliveryPullRequest(output: unknown, source?: Source) {
  if (!source) return
  const record = outputRecord(output)
  const artifact = Array.isArray(record?.artifacts) && record.artifacts.map(outputRecord)
    .find(item => item?.type === 'link' && item.name === 'pull-request')
  return directPullRequest(record?.pullRequestUrl ?? (artifact ? artifact.content : undefined), source)
}

export function runDelivery(run: Run, graph: Graph) {
  const deliveries = graph.nodes.filter(node => node.type === 'deliver')
  if (!deliveries.length) return run.graph ? undefined : { title: 'Teslimat bilgisi yok' }
  const saved = deliveries.findLast(node => {
    const status = run.steps?.[node.id]?.status
    return status && status !== 'skipped' && status !== 'pending'
  })
  const node = deliveries.find(node => node.id === run.pendingNodeId) ?? saved
  const step = node && run.steps?.[node.id]
  const evidence = node && `#run-step-${encodeURIComponent(node.id)}`
  const output = outputRecord(step?.output)
  const state = output?.mergeState
  const blocked = run.status === 'failed' && step?.status === 'failed' && state === 'blocked'
  const pending = step?.status === 'waiting_external' && state === 'pending' && typeof output?.mergePolls === 'number'
  if (step?.status === 'succeeded' || blocked || pending) {
    const href = deliveryPullRequest(output, run.source)
    if (href) {
      const label = state === 'merged' || state === 'pending' || state === 'blocked' ? state : output?.draft === true ? 'draft' : 'open'
      return { title: pullRequestStates[label], href, state: label }
    }
  }
  if (step?.status === 'succeeded' && (!node?.config.mode || node.config.mode === 'diff') &&
      Array.isArray(output?.artifacts) && output.artifacts.some(value => {
        const artifact = outputRecord(value)
        return artifact?.type === 'diff' && artifact.name === 'studio.patch' && typeof artifact.content === 'string' && Boolean(artifact.content.trim())
      })) return { title: 'Kod farkı hazır', evidence }
  if (node && node.id === run.pendingNodeId) {
    if (run.status === 'waiting_approval') return { title: 'Teslimat onay bekliyor' }
    if (run.status === 'waiting_connection') return { title: 'Teslimat bağlantı veya izin bekliyor' }
    if (run.status === 'waiting_external') return { title: 'Teslimat sonucu sağlayıcıdan bekleniyor' }
  }
  if (run.status === 'succeeded' && deliveries.every(node => run.steps?.[node.id]?.status === 'skipped'))
    return { title: 'Teslimat adımı atlandı' }
  if ((!step || step.status === 'pending') && awaitingCorrection(run)) return { title: 'Düzeltme ve inceleme bekleniyor' }
  if (step?.status === 'succeeded' || !activeRunStatuses.has(run.status))
    return { title: 'Teslimat doğrulanamadı' }
  return { title: 'Teslimat henüz hazır değil' }
}

export function runRepair(steps: Record<string, Step>, status: Run['status'], pendingNodeId?: string) {
  if (!activeRunStatuses.has(status)) return
  const repair = Object.entries(steps).find(([, step]) => step.repairState === 'active')
  if (!repair) return
  const [ownerId, step] = repair
  const last = step.repairHistory?.at(-1)
  const blocked = status === 'waiting_connection' || status === 'waiting_external'
  const current = blocked && last?.status === status && last.nodeId === pendingNodeId ? last : undefined
  // An in-flight round can advance before its first result appears in the history.
  const round = current?.round ?? (last?.status === 'succeeded' ? last.round : undefined)
  const historicalFailures = new Set([ownerId, ...(step.repairHistory ?? []).filter(entry => entry.status === 'failed').map(entry => entry.nodeId)])
  return { round: round && round > 0 ? round : undefined, ownerId, historicalFailures }
}

export const runStatusLabels: Record<string, string> = {
  queued: 'Sırada', running: 'Çalışıyor', waiting_approval: 'Onay bekliyor', waiting_connection: 'Bağlantı bekliyor',
  waiting_external: 'Sağlayıcı bekleniyor',
  succeeded: 'Tamamlandı', failed: 'Başarısız', canceled: 'İptal edildi', interrupted: 'Kesintiye uğradı',
  awaiting_answer: 'Yanıt bekliyor', pending: 'Bekliyor', skipped: 'Atlandı', rejected: 'Reddedildi', repairing: 'Düzeltiliyor', awaiting_confirmation: 'Düzeltme bekliyor',
}
