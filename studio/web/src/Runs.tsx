import { useEffect, useRef, useState } from 'react'
import { Activity, ArrowDownToLine, ArrowLeft, ArrowRight, CircleAlert, CircleCheck, CircleDot, CircleX, ExternalLink, LoaderCircle, History, Play, RotateCcw, Search, Square, Wrench } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { usesGitHubIssueTask, workflowRepository } from '@/lib/workflow-source'
import type { Artifact, Bindings, ClarificationAnswer, ClarificationRecord, JiraIssuePreview, JiraPullRequest, Connection, CorrectionRecovery, Flow, GraphNode, Operation, Project, RepairEntry, Run, RunStatus, RunSummary, Source, Step, User } from './api'
import { ApprovalDecision, DecisionCard, DecisionChoice } from './Decision'
import { ClarificationHistory, ClarificationPanel, staleQuestionMessage } from './Clarification'
import { clearAnswerDraft } from './form-drafts'
import { DraftPullRequestNote } from './Continuity'
import { ActiveRunWarning, JiraPreviewCard } from './JiraIntake'
import { ApiError, defaultCorrectionRoundLimit, newRequestId, displayDate, message, projectPath, readObject, request } from './api'
import { nodeCatalog, providerNames } from './catalog'
import { BindingFields, textValue } from './NodeSettings'
import { ConnectionDialog } from './Settings'
import { RunConfiguration } from './RunConfiguration'
import { identifyGitFailure, RunFailure, safeRunEvidence } from './RunFailure'
import { describeRun, missingGrantMessage } from './run-setup'
import type { PublishedLaunchFlow } from './run-setup'
import { activeRunStatuses as active, coderFailure, readAgentEvidence, readAgentTrace, readModelUsage, readClarification, runStatusLabels, awaitingCorrection as isAwaitingCorrection, correctionFormatError, deliveryPullRequest, directPullRequest, outputRecord, pullRequestStates, runDelivery, runRepair, reviewCorrectionLimitReached, unsuccessfulManualCorrection } from './run-result'
import { AgentTrace } from './AgentTrace'
import { RunTotals, StepDuration } from './RunTiming'
import { Empty, Feedback, Loading, Modal, PageTitle, useAction, useResource } from './ui'
import './run-history.css'

const statuses = runStatusLabels
const runStatuses = ['queued', 'running', 'waiting_approval', 'awaiting_confirmation', 'waiting_connection', 'waiting_external', 'awaiting_answer', 'succeeded', 'failed', 'canceled', 'interrupted'] as const
const operationStates: Record<string, string> = {
  ready: 'Hazır', dispatching: 'Gönderiliyor', pending: 'Sağlayıcı bekleniyor', succeeded: 'Tamamlandı',
  failed: 'Başarısız', blocked: 'Engellendi', uncertain: 'Sağlayıcı sonucu belirsiz',
}
const emptyGraph = { nodes: [], edges: [] }
type CorrectionAction = 'continue-correction' | 'continue-correction-automatic' | 'retry-correction-step'

function changedBindings(defaults: Bindings | undefined, next: Bindings) {
  return Object.fromEntries(Object.entries(next).filter(([alias, id]) => defaults?.[alias] !== id))
}

function Status({ status }: { status: string }) {
  return <span className={`status-badge status-${status}`}>{statuses[status] ?? status}</span>
}

function StateIcon({ state }: { state: string }) {
  const props = { size: 18, 'aria-hidden': true } as const
  if (state === 'succeeded') return <CircleCheck {...props} />
  if (state === 'failed' || state === 'interrupted' || state === 'rejected') return <CircleX {...props} />
  if (state === 'running' || state === 'repairing') return <LoaderCircle {...props} />
  if (state.startsWith('waiting') || state.startsWith('awaiting')) return <CircleAlert {...props} />
  return <CircleDot {...props} />
}

export type StartRunDraft = {
  title: string; description: string; input: string; bindings: Bindings
  /** `jira` starts the run from a Jira issue key through POST /runs/jira instead of the typed title and description. */
  intake?: 'panel' | 'jira'; jiraKey?: string; jiraPreview?: JiraIssuePreview; allowActive?: boolean
}
export const staleLaunchMessage = 'Yayımlanan akış değişti. Akış düzenleyicisine dönüp çalıştıracağınız sürümü tekrar seçin.'

type StartRunProps = {
  project: Project; flow: Flow; connections?: Connection[]; connectionsError?: string
  expectedVersion?: number; startDraft: StartRunDraft; refreshVersion: number; busy: boolean; submitError?: string
  onDraftChange: (change: (current: StartRunDraft) => StartRunDraft) => void
  onClose: () => void; onSubmit: (launch: () => Promise<Run>) => void; onTriggers: () => void; onConnections?: () => void
  onSettings?: () => void; onResources?: () => void; onWorkflow?: (nodeId?: string) => void
}

export function StartRun({ project, flow, expectedVersion, refreshVersion, onTriggers, ...formProps }: StartRunProps) {
  const published = useResource<PublishedLaunchFlow>(projectPath(project.id, `/flows/${flow.id}/published`), String(refreshVersion))
  const versionChanged = expectedVersion !== undefined && !!published.value && published.value.version !== expectedVersion
  const snapshot = published.pending || versionChanged ? undefined : published.value
  if (snapshot && usesGitHubIssueTask(snapshot.graph.nodes)) return <Modal title={flow.name} onClose={formProps.onClose}>
    <p className="muted">Akış, bağlı depoda yeni bir GitHub görevi açıldığında başlar.</p>
    <button type="button" className="button primary" onClick={onTriggers}>Tetikleyicileri aç</button>
  </Modal>
  return <StartRunForm {...formProps} project={project} flow={flow} snapshot={snapshot} launchVersion={expectedVersion ?? published.value?.version}
    versionChanged={versionChanged} loading={published.pending} loadError={versionChanged ? staleLaunchMessage : published.error} />
}

function StartRunForm({ project, flow, startDraft: form, onDraftChange, connections, connectionsError, onClose, onSubmit, onConnections, onSettings,
  onResources, onWorkflow, snapshot, launchVersion, versionChanged, loading, loadError, busy, submitError }:
  Omit<StartRunProps, 'onTriggers' | 'expectedVersion' | 'refreshVersion'> & {
    snapshot?: PublishedLaunchFlow; launchVersion?: number; versionChanged: boolean; loading: boolean; loadError?: string
  }) {
  const { bindings } = form
  // Created on the first Jira submit and kept for this dialog opening, so a repeated submit reuses the run the first request started.
  const requestId = useRef<string | undefined>(undefined)
  const jira = form.intake === 'jira' && form.jiraPreview ? form.jiraPreview : undefined
  const edit = (values: Partial<StartRunDraft>) => onDraftChange(current => ({ ...current, ...values }))
  const setup = snapshot && describeRun(snapshot, project, bindings, connections)
  const disabled = busy || versionChanged

  return <Modal title="Görevi çalıştır" onClose={onClose} canClose={!busy}>
    <p className="muted">{flow.name}{launchVersion ? ` · Yayımlanan v${launchVersion} sürümü` : ''}</p>
    <Feedback error={jira && submitError ? undefined : loadError} />
    {loading && <Loading />}
    <form aria-busy={busy} onSubmit={event => {
      event.preventDefault()
      if (!snapshot || !setup || setup.blocked || busy) return
      onSubmit(async () => {
        if (jira) return request<Run>(projectPath(project.id, '/runs/jira'), 'POST', {
          flowId: flow.id, key: jira.key, requestId: (requestId.current ??= newRequestId()), expectedVersion: snapshot.version, connectionIds: bindings,
          gitHubSourceConnectionId: null, allowActive: form.allowActive === true,
        } satisfies JiraPullRequest)
        const input = { ...readObject(form.input), title: form.title.trim(), description: form.description.trim() }
        return request<Run>(projectPath(project.id, '/runs'), 'POST', { flowId: flow.id, input, connectionIds: bindings, expectedVersion: snapshot.version })
      })
    }}>
      <DraftPullRequestNote project={project} flowId={flow.id} />
      {jira ? <>
        <JiraPreviewCard preview={jira} />
        <ActiveRunWarning preview={jira} allow={form.allowActive === true} />
      </> : <>
      <label>Görev başlığı<input required maxLength={200} disabled={disabled} value={form.title} onChange={event => edit({ title: event.target.value })} /></label>
      <label>Görev açıklaması<textarea rows={3} disabled={disabled} placeholder="Beklenen davranışı ve doğrulanacak durumları yazın." value={form.description} onChange={event => edit({ description: event.target.value })} /></label>
      <details>
        <summary>Ek görev girdisi (JSON)</summary>
        <textarea aria-label="Ek görev girdisi (JSON)" className="code-input" rows={3} placeholder={'{"send": true}'}
          disabled={disabled} value={form.input} onChange={event => edit({ input: event.target.value })} />
      </details></>}
      <Feedback error={versionChanged && !jira ? undefined : submitError || (setup?.choices.length ? connectionsError : undefined)} />
      {jira && submitError && <p className="muted text-sm">Durum değişmiş olabilir. Pencereyi kapatıp görevi Jira’dan yeniden getirin.</p>}
      {setup && snapshot ? <RunConfiguration key={snapshot.version} setup={setup} project={project} busy={busy}
        onConnections={onConnections} onSettings={onSettings} onResources={onResources} onWorkflow={onWorkflow}
        onChange={(alias, id) => onDraftChange(current => {
          const next = { ...current.bindings, [alias]: id }
          if (!id || id === snapshot.connectionIds[alias]) delete next[alias]
          return { ...current, bindings: next }
        })} /> : <button type="submit" className="button primary" disabled><Play size={16} aria-hidden="true" /> {busy ? 'Başlatılıyor…' : 'Çalıştır'}</button>}
    </form>
  </Modal>
}

const outcomeReasons = {
  approval: 'Adım onayı gerekiyor', clarification: 'Yanıt bekliyor', repositoryGrant: 'Depo izni gerekiyor', connection: 'Bağlantı seçilmeli',
  provider: 'Sağlayıcı sonucu bekleniyor', failed: 'Başarısız adım', interrupted: 'Kesilen adım', correction: 'Düzeltme kararı gerekiyor',
}
function runOutcome({ outcome }: RunSummary, pullRequest?: string) {
  if (!outcome) return
  if (outcome.reason && (outcome.stepLabel || !['failed', 'interrupted'].includes(outcome.reason))) {
    const reason = outcomeReasons[outcome.reason]
    return outcome.stepLabel ? `${reason} · ${outcome.stepLabel}` : reason
  }
  if (outcome.pullRequestState && pullRequest) return pullRequestStates[outcome.pullRequestState]
  if (outcome.hasDiff) return 'Kod farkı hazır'
}

function summaryStatus(run: RunSummary) {
  if (run.status === 'waiting_approval' && run.outcome?.reason === 'clarification') return 'awaiting_answer'
  return run.status === 'failed' && run.outcome?.reason === 'correction' ? 'awaiting_confirmation' : run.status
}

export function RunList({ project, flows, onRun, onFlows }: { project: Project; flows: Flow[]; onRun: (id: string) => void; onFlows: () => void }) {
  const resource = useResource<RunSummary[]>(projectPath(project.id, '/runs'))
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('')
  const flowNames = new Map(flows.map(flow => [flow.id, flow.name]))
  const terms = query.trim().toLocaleLowerCase('tr').split(/\s+/).filter(Boolean)
  const rows = (resource.value ?? []).filter(run => {
    if (status && summaryStatus(run) !== status) return false
    const issue = run.trigger?.githubIssue
    const text = [run.taskTitle, flowNames.get(run.flowId), run.id, issue?.repository, issue && `#${issue.issueNumber}`]
      .filter(Boolean).join(' ').toLocaleLowerCase('tr')
    return terms.every(term => text.includes(term))
  })
  return <div className="page">
    <PageTitle title="Çalıştırmalar" detail="Son 100 çalıştırmayı ve teslimat sonuçlarını inceleyin."
      action={<Button type="button" variant="outline" onClick={resource.reload} disabled={resource.pending}>
        <RotateCcw aria-hidden="true" /> {resource.error ? 'Tekrar dene' : 'Yenile'}
      </Button>} />
    <Feedback error={resource.error} />
    {resource.value?.length ? <>
      <div className="run-list-filters">
        <label>Geçmişte ara<span className="run-list-search"><Search size={17} aria-hidden="true" />
          <input type="search" value={query} onChange={event => setQuery(event.target.value)} placeholder="Görev, akış veya çalıştırma kimliği" />
        </span></label>
        <label>Çalıştırma durumu<select className="run-list-status" value={status} onChange={event => setStatus(event.target.value)}>
          <option value="">Tüm durumlar</option>
          {runStatuses.map(value => <option key={value} value={value}>{statuses[value]}</option>)}
        </select></label>
      </div>
      <p className="run-list-count" role="status">{rows.length} çalıştırma</p>
      {rows.length ? <div className="studio-list" aria-busy={resource.pending}>
        <div className="studio-list-head" aria-hidden="true"><span>Görev / Akış</span><span>Durum ve sonuç</span><span>Başlangıç</span></div>
        <ul aria-label="Çalıştırma geçmişi">{rows.map(run => {
          const id = run.id.slice(0, 8)
          const name = flowNames.get(run.flowId)
          const suffix = run.trigger?.githubIssue?.issueNumber ? ` · GitHub #${run.trigger.githubIssue.issueNumber}`
            : run.trigger?.intake === 'pull' && run.trigger.taskIdentity ? ` · Jira’dan panelde alındı · ${run.trigger.taskIdentity.taskId}` : ''
          const pullRequest = directPullRequest(run.outcome?.pullRequestUrl)
          const pullRequestNumber = pullRequest?.split('/').at(-1)
          const result = runOutcome(run, pullRequest)
          return <li key={run.id}>
            <Button type="button" variant="ghost" className="studio-list-open" onClick={() => onRun(run.id)}>
              <span className="studio-list-name">
                <span className="studio-list-icon"><Activity size={17} aria-hidden="true" /></span>
                <span className="min-w-0"><strong>{run.taskTitle || name || `Çalıştırma ${id}`}</strong>
                  <small>{run.taskTitle && name ? `${name} · ` : ''}v{run.version}{suffix}{name && !suffix ? ` · ${id}` : ''}</small></span>
              </span>
              <span className="run-list-result"><Status status={summaryStatus(run)} />{result && <small>{result}</small>}</span>
              <time className="studio-list-date" dateTime={run.createdAt}>{displayDate(run.createdAt)}</time>
              <ArrowRight className="studio-list-arrow" size={17} aria-hidden="true" />
            </Button>
            {pullRequest && <div className="run-list-link"><a href={pullRequest} target="_blank" rel="noreferrer" className="text-button"
              aria-label={`${run.taskTitle || name || id} · Çekme isteğini aç · #${pullRequestNumber}`}>
              Çekme isteğini aç · #{pullRequestNumber} <ExternalLink size={14} aria-hidden="true" /></a></div>}
          </li>
        })}</ul>
      </div> : <Empty icon={<Search size={24} />} title="Eşleşen çalıştırma yok"
        action={<Button type="button" variant="outline" onClick={() => { setQuery(''); setStatus('') }}>Filtreleri temizle</Button>}>Aramayı değiştirin veya başka bir durum seçin.</Empty>}
    </> : resource.value ? <Empty icon={<History size={24} />} title="Henüz çalıştırma yok"
      action={<Button type="button" onClick={onFlows}>Akışlara git</Button>}>Yayımlanmış bir akıştan görev başlattığınızda çalışma geçmişi burada görünür.</Empty>
    : !resource.error && <Loading label="Çalıştırmalar yükleniyor…" />}
  </div>
}

type RunDetailProps = {
  project: Project; user: User; runId: string; flows: Flow[]; connections: Connection[]; onConnection: () => void
  onRun: (id: string) => void; onBack: () => void; onSourceSettings: () => void; onGitHubSettings: () => void; onConnections: () => void
  onFreshRun: (flow: Flow) => void; onWorkflow: (flowId: string, nodeId?: string) => void
}

function nextRunAction(status: RunStatus, canAct: boolean, grantRequired: boolean, repairing: boolean, hasRetry: boolean, deliveryPending: boolean) {
  const decisionMaker = 'Bu çalıştırmayı başlatan kullanıcı veya proje sahibi'
  switch (status) {
    case 'queued': return repairing ? 'Sıradaki düzeltme adımı çalıştırıcıyı bekliyor.' : 'Çalıştırıcı sıradaki adımı aldığında görev ilerler.'
    case 'running': return repairing ? 'Düzeltme adımı sonuçlandığında kanıtlar güncellenir.' : 'Adım sonucu kaydedildiğinde kanıtlar güncellenir.'
    case 'waiting_approval': return canAct ? 'Devam etmesi için bekleyen adıma karar verin.' : `${decisionMaker} karar verebilir.`
    case 'waiting_connection':
      if (grantRequired) return canAct ? 'Gerekli depo izni verildiğinde izni yeniden denetleyin.' : `${decisionMaker} izni yeniden denetleyebilir.`
      return canAct ? 'Bekleyen adım için bir bağlantı seçin.' : `${decisionMaker} bağlantıyı seçebilir.`
    case 'waiting_external': return 'Sağlayıcı sonucu doğruladığında durum güncellenir.'
    case 'failed': return hasRetry ? 'Aşağıdaki seçenekle adımı yeniden denetleyin veya deneyin.' : 'Yeniden çalıştırmadan önce hata ayrıntılarını inceleyin.'
    case 'interrupted': return 'Devam etmeden önce kayıtlı adımları ve sağlayıcıdaki sonucu kontrol edin.'
    case 'canceled': return 'Tamamlanan adımları ve varsa teslimat kaydını inceleyebilirsiniz.'
    case 'succeeded': return deliveryPending ? 'Birleştirme durumunu sağlayıcıdan takip edin.' : undefined
  }
}

export function RunDetail({ project, user, runId, flows, connections, onConnection, onRun, onBack, onSourceSettings, onGitHubSettings,
  onConnections, onFreshRun, onWorkflow }: RunDetailProps) {
  const [run, setRun] = useState<Run>()
  const [error, setError] = useState<string>()
  const [refresh, setRefresh] = useState(0)
  const [addConnection, setAddConnection] = useState(false)
  const [approvalNote, setApprovalNote] = useState('')
  const [overrides, setOverrides] = useState<Record<string, string>>({})
  const [cancelDialog, setCancelDialog] = useState(false)
  const action = useAction()
  const path = projectPath(project.id, `/runs/${runId}`)

  useEffect(() => {
    const controller = new AbortController()
    let timer: number | undefined
    async function poll() {
      try {
        const current = await request<Run>(path, 'GET', undefined, controller.signal)
        if (controller.signal.aborted) return
        setRun(current)
        setError(undefined)
        if (active.has(current.status)) timer = window.setTimeout(poll, 1800)
      } catch (failure) {
        if (!controller.signal.aborted) setError(message(failure))
      }
    }
    void poll()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [path, refresh])

  async function update(operation: string, body?: unknown) {
    try {
      const updated = await request<Run>(`${path}/${operation}`, 'POST', body)
      if (updated.id !== runId) onRun(updated.id)
      else {
        setRun(current => ({ ...updated, taskTitle: updated.taskTitle ?? current?.taskTitle,
          graph: updated.graph ?? current?.graph, operations: updated.operations ?? current?.operations,
          capabilities: updated.capabilities ?? (current?.capabilities && { canRestart: false, retryableNodeIds: [] }) }))
        setRefresh(previous => previous + 1)
      }
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409 && operation === 'answer') {
        setRefresh(previous => previous + 1)
        throw new Error(staleQuestionMessage)
      }
      if (failure instanceof ApiError && failure.status === 409 && operation === 'approve') {
        setApprovalNote('')
        setRefresh(previous => previous + 1)
        throw new Error('Bekleyen adım değişti. Güncel adımı kontrol edip tekrar karar verin.')
      }
      throw failure
    }
  }

  async function restart() {
    const key = `studio-restart:${user.id}:${runId}`
    const requestId = sessionStorage.getItem(key) || newRequestId()
    sessionStorage.setItem(key, requestId)
    await update('restart', { requestId })
    sessionStorage.removeItem(key)
  }

  async function retryStep(nodeId: string) {
    const key = `studio-retry:${user.id}:${runId}:${nodeId}`
    const requestId = sessionStorage.getItem(key) || newRequestId()
    sessionStorage.setItem(key, requestId)
    await update('retry', { nodeId, requestId })
    sessionStorage.removeItem(key)
  }

  async function recoverCorrection(recovery: CorrectionRecovery, mode: CorrectionAction, connectionId?: string) {
    const { ownerId: nodeId, historyLength } = recovery
    const key = `studio-correction:${JSON.stringify([user.id, runId, nodeId, historyLength, mode, connectionId])}`
    const requestId = sessionStorage.getItem(key) || newRequestId()
    sessionStorage.setItem(key, requestId)
    try {
      await update('retry', { nodeId, requestId, mode, historyLength, connectionId })
      sessionStorage.removeItem(key)
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) {
        setRun(current => current?.capabilities ? { ...current, capabilities: { ...current.capabilities, correction: undefined, correctionAvailable: false } } : current)
        setRefresh(previous => previous + 1)
        throw new Error('Düzeltme işlemi uygulanamadı. Güncel çalıştırma bilgilerini ve seçenekleri kontrol edin.')
      }
      throw failure
    }
  }

  const flow = flows.find(item => item.id === run?.flowId)
  const graph = run?.graph ?? flow?.graph ?? emptyGraph
  const steps = run?.steps ?? {}
  const pending = graph.nodes.find(node => node.id === run?.pendingNodeId)
  const stagingHistory = Object.values(steps).find(step => step.repairKind === 'staging' && step.repairState === 'active')?.repairHistory
  const waitingRepair = run?.status === 'waiting_connection' ? Object.values(steps)
    .filter(step => step.repairState === 'active')
    .map(step => step.repairHistory?.at(-1))
    .find(entry => entry?.nodeId === run.pendingNodeId && entry?.status === 'waiting_connection') : undefined
  const originalOutput = run?.pendingNodeId ? steps[run.pendingNodeId]?.output : undefined
  const gate = outputRecord(originalOutput)
  const clarification = run?.status === 'waiting_approval' && run.pendingNodeId ? readClarification(originalOutput) : undefined
  const pinnedGrantProblem = gate?.errorCode === 'delivery_grant_required'
  const gateToken = textValue(gate?.gateToken)
  const correctionCycle = typeof gate?.stagingCorrectionCycle === 'number' ? gate.stagingCorrectionCycle : undefined
  const repair = run && runRepair(steps, run.status, run.pendingNodeId)
  const correctionRecovery = run?.capabilities?.correction
  const aliases = outputRecord(waitingRepair?.output ?? originalOutput)?.aliases
  const missingAliases = Array.isArray(aliases) ? aliases.filter((name): name is string => typeof name === 'string') : undefined
  const currentBindings = { ...run?.connectionIds, ...overrides }
  const nodeIds = new Set(graph.nodes.map(node => node.id))
  const canAct = Boolean(run && (project.role === 'owner' || run.requestedBy === user.id))
  const canRecover = canAct && (correctionRecovery?.canContinue || correctionRecovery?.canRetryStep) &&
    (run?.status === 'failed' || run?.status === 'interrupted') ? correctionRecovery : undefined
  const failedRepairEntry = canRecover && steps[canRecover.ownerId]?.repairHistory?.findLast(entry =>
    entry.nodeId === canRecover.failedNodeId && entry.status === 'failed')
  const failedRepairOutput = outputRecord(failedRepairEntry?.output)
  const failedRepairMessage = correctionFormatError(failedRepairOutput?.errorCode, failedRepairOutput?.summary ?? run?.error)
  const correctionExhausted = canRecover && steps[canRecover.ownerId]?.repairState === 'exhausted'
  const awaitingCorrection = Boolean(run && isAwaitingCorrection(run))
  const correctionPaused = run?.status === 'failed' && Object.values(steps).some(step => step.repairState === 'awaiting_confirmation')
  const manualCorrectionFailed = run?.error === unsuccessfulManualCorrection
  const hardCorrectionLimitReached = run?.error === reviewCorrectionLimitReached
  const failedRepairNode = canRecover && graph.nodes.find(node => node.id === canRecover.failedNodeId)
  const focus = failedRepairNode ?? pending ?? (run?.status === 'failed' || run?.status === 'interrupted' ? graph.nodes.findLast(node =>
    ['failed', 'interrupted', 'rejected'].includes(steps[node.id]?.status)) : run?.status === 'running' ?
    graph.nodes.find(node => steps[node.id]?.status === 'running') : undefined)
  const failedRepairType = failedRepairEntry?.type ?? failedRepairNode?.type
  const correctionConnections = canRecover?.canSwitchCoder ? connections.filter(connection => canRecover.replacementConnectionIds?.includes(connection.id) &&
    (connection.scope === 'project' || run?.requestedBy === user.id)) : []
  const correctionRoundLimit = run?.graph?.correctionRoundLimit ?? defaultCorrectionRoundLimit
  const gitFailure = run && identifyGitFailure(run)
  const hasReceipts = Boolean(run?.operations?.length) || graph.nodes.some(node => {
    const output = outputRecord(steps[node.id]?.output)
    return node.type === 'subflow' && typeof output?.runId === 'string' || node.type === 'deliver' && typeof output?.mergePolls === 'number'
  })
  const canRestart = project.role === 'owner' && (run?.capabilities?.canRestart ?? !hasReceipts)
  async function answer(body: ClarificationAnswer) {
    await update('answer', body)
    clearAnswerDraft(user.id, runId, body.nodeId, body.round)
  }
  function approve(approved: boolean) {
    if (correctionCycle && !gateToken) return
    void action.act(async () => {
      await update('approve', { nodeId: run?.pendingNodeId, approved, gateToken: gateToken || undefined,
        input: approvalNote ? { note: approvalNote } : undefined })
      setApprovalNote('')
    })
  }
  function retryLabel(node: GraphNode) {
    if (!canAct || !run) return undefined
    const step = steps[node.id]
    const staged = run.pendingNodeId === node.id ? stagingHistory?.findLast(item => item.nodeId === node.id) : undefined
    const output = outputRecord(staged?.output ?? step?.output)
    const legacy = (run.status === 'failed' || run.status === 'interrupted') && run.pendingNodeId === node.id && output?.retryable === true
    if (!(run.capabilities?.retryableNodeIds.includes(node.id) ?? legacy)) return undefined
    if (node.type === 'staff') return 'Ajan adımını yeniden dene'
    if (node.type === 'coder') return 'Kodlayıcı adımını yeniden dene'
    if (node.type === 'test') return 'Test adımını yeniden dene'
    if (node.type === 'reviewer') return 'İnceleme adımını yeniden dene'
    if (node.type === 'deliver' || node.type === 'subflow' || output?.actionState === 'uncertain' || staged?.status === 'interrupted')
      return 'Sağlayıcı durumunu yeniden kontrol et'
    return 'Bu eylemi yeniden dene'
  }
  const retryNode = focus && retryLabel(focus) ? focus : graph.nodes.find(node => retryLabel(node))
  const summaryRetry = retryNode && retryLabel(retryNode)
  const delivery = run && runDelivery(run, graph)
  const repairRound = correctionCycle ?? repair?.round
  const repairing = Boolean(repair || run?.status === 'waiting_approval' && correctionCycle)
  const runState = clarification ? 'awaiting_answer' : awaitingCorrection ? 'awaiting_confirmation' : run && repairing && (run.status === 'queued' || run.status === 'running') ? 'repairing' : run?.status
  const next = run && !canRecover && !clarification && (awaitingCorrection && !canAct
    ? 'Bu çalıştırmayı başlatan kullanıcı veya proje sahibi bir sonraki düzeltme turunu başlatabilir.'
    : correctionPaused ? 'Kayıtlı düzeltme bulgularını ve test sonuçlarını inceleyin.'
    : nextRunAction(run.status, canAct, pinnedGrantProblem, repairing, Boolean(summaryRetry), delivery?.state === 'pending'))
  const repairOwner = graph.nodes.find(node => node.id === repair?.ownerId)
  const completed = !delivery && run?.status === 'succeeded' ? graph.nodes.findLast(node => steps[node.id]?.status === 'succeeded') : undefined

  return <div className="page run-page">
    <button type="button" className="text-button back-link" onClick={onBack}><ArrowLeft size={17} /> Çalıştırmalara dön</button>
    <Feedback error={error} />
    {!run && !error && <Loading />}
    {error && <button type="button" className="button secondary" onClick={() => setRefresh(previous => previous + 1)}><RotateCcw size={16} /> Yeniden bağlan</button>}
    {run && runState && <>
      <PageTitle title={run.taskTitle || flow?.name || `Çalıştırma ${run.id.slice(0, 8)}`}
        detail={`${run.taskTitle && flow ? `${flow.name} · ` : ''}v${run.version} · ${displayDate(run.createdAt)}`} action={<div className="button-row">
        {canAct && (active.has(run.status) ? <button type="button" className="button secondary" disabled={action.busy} onClick={() => setCancelDialog(true)}><Square size={15} /> İptal et</button>
          : !gitFailure && canRestart && <button type="button" className="button secondary" disabled={action.busy} onClick={() => void action.act(restart)}><RotateCcw size={16} /> {correctionRecovery ? 'Baştan çalıştır' : 'Yeniden çalıştır'}</button>)}
      </div>} />
      <section className="run-summary" aria-label={delivery ? 'Görev durumu ve teslimat' : 'Görev durumu'}>
        <div className="run-summary-progress">
          <div role="status" aria-atomic="true" className="run-summary-status">
            <h2 className={`run-state-title run-state-${runState}`}><StateIcon state={runState} />{statuses[runState]}</h2>
            {repairing && (runState !== 'repairing' || repairRound) && <p className="run-repair-note">
              {runState !== 'repairing' && 'Düzeltiliyor'}{runState !== 'repairing' && repairRound ? ' · ' : ''}{repairRound && `Düzeltme turu ${repairRound}`}
            </p>}
            {awaitingCorrection && <p className="run-repair-note">Mevcut kod ve kanıtlar saklandı.</p>}
            {correctionPaused && !awaitingCorrection && <p className="run-repair-note">Yeni bir düzeltme turu başlatılamıyor.</p>}
            {correctionExhausted && <p className="run-repair-note">{hardCorrectionLimitReached ? 'Toplam düzeltme sınırına ulaşıldı (10 tur).' : manualCorrectionFailed ? 'Elle başlatılan düzeltme turu başarısız oldu.' :
              `Otomatik düzeltme sınırına ulaşıldı (${correctionRoundLimit} tur).`}</p>}
            {focus && !canRecover && <p className="run-summary-step">{focus.label || focus.id}</p>}
            {!focus && repairOwner && <p className="run-summary-step">Düzeltme kaydı · {repairOwner.label || repairOwner.id}</p>}
            {completed && <p className="run-summary-step">Tamamlanan adım · {completed.label || completed.id}</p>}
          </div>
          {next && <p className="run-summary-next">{next}</p>}
          {canRecover && <CorrectionActions key={`${runId}/${canRecover.ownerId}/${canRecover.historyLength}`} recovery={canRecover}
            failedType={failedRepairType} failedLabel={failedRepairNode?.label} failureMessage={failedRepairMessage}
            awaitingCorrection={awaitingCorrection} correctionRoundLimit={correctionRoundLimit} connections={correctionConnections} busy={action.busy}
            onRecover={(mode, id) => void action.act(() => recoverCorrection(canRecover, mode, id))} />}
          {summaryRetry && retryNode && <button type="button" className="button secondary" disabled={action.busy}
            onClick={() => void action.act(() => retryStep(retryNode.id))}>{summaryRetry}</button>}
        </div>
        {delivery && <div className="run-summary-delivery">
          <h2>Teslimat</h2>
          <p role="status" aria-atomic="true">{delivery.title}</p>
          {delivery.href && <a href={delivery.href} target="_blank" rel="noreferrer" className="text-button">
            Çekme isteğini aç · #{delivery.href.split('/').at(-1)} <ExternalLink size={15} aria-hidden="true" />
          </a>}
          {delivery.evidence && <a href={delivery.evidence} className="text-button">Kod farkı kanıtını aç</a>}
        </div>}
      </section>
      <Feedback error={action.error || (run.status !== 'failed' && run.status !== 'interrupted' ? correctionFormatError(undefined, run.error) ?? run.error : undefined)} />
      {(!canRecover && !correctionPaused || gitFailure) && <RunFailure run={run} graph={graph} gitFailure={gitFailure} project={project} user={user}
        onSourceSettings={onSourceSettings} onGitHubSettings={onGitHubSettings} onConnections={onConnections}
        onWorkflow={flow ? nodeId => onWorkflow(flow.id, nodeId) : undefined}
        onFreshRun={project.role === 'owner' && flow?.publishedVersion && !usesGitHubIssueTask(flow.graph.nodes) ? () => onFreshRun(flow) : undefined}
        onRetrySame={canAct && canRestart ? () => void action.act(restart) : undefined} busy={action.busy} />}
      {clarification && run.pendingNodeId && <ClarificationPanel key={`${run.id}:${run.pendingNodeId}:${clarification.round}:${clarification.gateToken}`}
        userId={user.id} runId={run.id} nodeId={run.pendingNodeId} gate={clarification} canAnswer={project.role === 'owner'} busy={action.busy}
        onCancel={() => setCancelDialog(true)} onAnswer={body => void action.act(() => answer(body))} />}
      {run.status === 'waiting_approval' && !clarification && <ApprovalDecision node={pending} graph={graph} steps={steps} prompt={textValue(pending?.config.prompt)}
        correctionCycle={correctionCycle} snapshot={textValue(gate?.snapshot)} runStep={run.pendingNodeId ?? ''} note={approvalNote} onNote={setApprovalNote}
        onDecide={approve} canDecide={canAct} disabled={action.busy || !run.pendingNodeId || Boolean(correctionCycle && !gateToken)} />}
      {run.status === 'waiting_connection' && pinnedGrantProblem && <section className="panel pending-panel">
        <h2>Depo izni gerekiyor</h2>
        <p>{missingGrantMessage(gate?.purpose)}</p>
        {canAct && <div className="button-row">
          <button type="button" className="button primary" disabled={action.busy} onClick={() => void action.act(() => update('resume', {}))}>İzni yeniden denetle</button>
          {flow && project.role === 'owner' && user.isAdmin && <button type="button" className="button secondary" onClick={() => onWorkflow(flow.id)}>Akışı düzenle</button>}
        </div>}
      </section>}
      {run.status === 'waiting_connection' && !pinnedGrantProblem && <section className="panel pending-panel"><h2>Bağlantı gerekiyor</h2>
        {canAct && <div className="stack-compact"><BindingFields graph={pending ? { nodes: [pending], edges: [] } : emptyGraph}
          source={run.source ?? workflowRepository(graph.nodes) ?? project.source}
          connections={connections.filter(item => item.scope === 'project' || run.requestedBy === user.id)} bindings={currentBindings}
          onChange={next => setOverrides(changedBindings(run.connectionIds, next))} requiredAliases={missingAliases} /><div className="button-row"><button type="button" className="button primary" disabled={action.busy || missingAliases?.some(alias => !currentBindings[alias])} onClick={() => void action.act(() => update('resume', { connectionIds: overrides }))}>Çalıştırmayı sürdür</button><button type="button" className="button secondary" onClick={() => setAddConnection(true)}>Bağlantı ekle</button></div></div>}
      </section>}
      <div className="run-layout"><section className="timeline" id="run-evidence"><h2>Adımlar ve kanıtlar</h2>
        {graph.nodes.map(node => <RunStep key={node.id} id={node.id} node={node} step={steps[node.id]} runStatus={run.status} spans={run.stepSpans} source={run.source}
          pending={run.pendingNodeId === node.id ? (clarification ? 'awaiting_answer' : run.status) : undefined}
          clarifications={run.clarifications?.filter(entry => entry.nodeId === node.id)} operations={run.operations?.filter(operation => operation.nodeId === node.id)}
          repairing={repair?.historicalFailures.has(node.id)} retryLabel={node.id === retryNode?.id ? undefined : retryLabel(node)}
          correctionRoundLimit={correctionRoundLimit} manualCorrectionFailed={manualCorrectionFailed} hardCorrectionLimitReached={hardCorrectionLimitReached}
          awaitingCorrection={awaitingCorrection} retryBusy={action.busy} onRetry={() => void action.act(() => retryStep(node.id))}
          onChildRun={node.type === 'subflow' ? onRun : undefined} />)}
        {Object.entries(steps).filter(([id]) => !nodeIds.has(id)).map(([id, step]) => <RunStep key={id} id={id} step={step}
          runStatus={run.status} spans={run.stepSpans} source={run.source} correctionRoundLimit={correctionRoundLimit}
          manualCorrectionFailed={manualCorrectionFailed} hardCorrectionLimitReached={hardCorrectionLimitReached} awaitingCorrection={awaitingCorrection} repairing={repair?.historicalFailures.has(id)} />)}
        {!graph.nodes.length && !Object.keys(steps).length && <p className="muted">Adım kayıtları henüz oluşmadı.</p>}
      </section><aside className="run-context panel"><h2>Çalıştırma bilgileri</h2><dl className="metadata">
        <div><dt>Kimlik</dt><dd className="wrap-anywhere">{run.id}</dd></div><div><dt>Son güncelleme</dt><dd>{displayDate(run.updatedAt)}</dd></div><RunTotals spans={run.stepSpans} createdAt={run.createdAt} active={active.has(run.status)} /><div><dt>Tetikleyici</dt><dd>{providerNames[run.trigger?.provider ?? ''] ?? 'Panel'}</dd></div>
        {run.trigger?.eventId && <div><dt>Olay kimliği</dt><dd className="wrap-anywhere">{run.trigger.eventId}</dd></div>}
        {run.trigger?.intake === 'pull' && run.trigger.taskIdentity && <div><dt>Kaynak</dt><dd className="wrap-anywhere">Jira’dan panelde alındı · {run.trigger.taskIdentity.taskId}</dd></div>}
        {run.trigger?.taskIdentity && <div><dt>Görev kimliği</dt><dd className="wrap-anywhere">{run.trigger.taskIdentity.taskId}</dd></div>}
        {run.parentRunId && <div><dt>Önceki çalıştırma</dt><dd><button type="button" className="text-button" onClick={() => onRun(run.parentRunId!)}>{run.parentRunId.slice(0, 8)}</button></dd></div>}
      </dl><details><summary>Görev girdisi</summary><pre>{formatOutput(run.input)}</pre></details></aside></div>
    </>}
    {addConnection && <ConnectionDialog project={project} onClose={() => setAddConnection(false)} onAdded={() => { setAddConnection(false); onConnection() }} />}
    {cancelDialog && <Modal title="Çalıştırmayı iptal et" onClose={() => setCancelDialog(false)}><p>Akışın ilerlemesi durur. Daha önce tamamlanmış adımlar geçmişte kalır.</p><Feedback error={action.error} /><button type="button" className="button danger" disabled={action.busy} onClick={() => void action.act(async () => { await update('cancel'); setCancelDialog(false) })}>Çalıştırmayı iptal et</button></Modal>}
  </div>
}

function CorrectionActions({ recovery, failedType, failedLabel, failureMessage, awaitingCorrection, correctionRoundLimit, connections, busy, onRecover }: {
  recovery: CorrectionRecovery
  failedType?: GraphNode['type']
  failedLabel?: string
  failureMessage?: string
  awaitingCorrection: boolean
  correctionRoundLimit: number
  connections: Connection[]
  busy: boolean
  onRecover: (mode: CorrectionAction, connectionId?: string) => void
}) {
  const [connectionId, setConnectionId] = useState('')
  const selected = connections.find(connection => connection.id === connectionId)?.id
  const canSwitchForRetry = recovery.canRetryStep && failedType === 'coder'
  const failedRole = failedType && nodeCatalog[failedType].title
  const remainingAutomatic = recovery.canContinueAutomatically && recovery.nextRound !== undefined
    ? Math.max(0, correctionRoundLimit - recovery.nextRound + 1) : 0

  const failedStep = failedRole && <>{awaitingCorrection ? 'Düzeltme gereken adım' : 'Başarısız adım'}: <strong>{failedRole}{failedLabel && failedLabel !== failedRole ? ` · ${failedLabel}` : ''}</strong></>
  const retryTone = recovery.canContinue ? 'secondary' : 'primary'
  return <DecisionCard labelId="correction-title" icon={<Wrench size={20} />} title={awaitingCorrection ? 'Düzeltme için kararınız gerekiyor' : 'Nasıl devam edilsin?'}
    asker={failedStep}
    context={<>
      {failureMessage && <p className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }}>{failureMessage}</p>}
      <a className="text-button" href={`#run-step-${encodeURIComponent(recovery.ownerId)}`}>Düzeltme geçmişini incele</a>
    </>}
    actions={<>
      {recovery.canContinue && <DecisionChoice tone="primary" label="Düzeltmeye devam et" disabled={busy} onClick={() => onRecover('continue-correction', selected)}
        consequence={`Saklanan kodla ${recovery.nextRound === 1 ? 'ilk düzeltme turunu' : 'tek bir yeni turu'} başlatır. Kodlayıcı çalışır; testler geçerse inceleyici sonucu değerlendirir.`} />}
      {remainingAutomatic > 0 && <DecisionChoice tone="secondary" label="Otomatik devam et" disabled={busy} onClick={() => onRecover('continue-correction-automatic', selected)}
        consequence={`Yayımlanmış sınır (${correctionRoundLimit} tur) içinde en fazla ${remainingAutomatic} düzeltme turu daha çalışır.`} />}
      {recovery.canRetryStep && <DecisionChoice tone={retryTone} label="Başarısız adımı yeniden dene" disabled={busy}
        onClick={() => onRecover('retry-correction-step', canSwitchForRetry ? selected : undefined)}
        consequence="Başarısız adım aynı turda yeniden çağrılır. Başarılı olursa akış ilerler." />}
    </>}
    note="Ek çağrılar sağlayıcı kullanımını artırabilir. Teslimat için testlerin ve incelemenin başarılı olması gerekir.">
    {connections.length > 0 && (recovery.canContinue || canSwitchForRetry) && <label>Kodlayıcı bağlantısı (isteğe bağlı)
      <select value={selected ?? ''} disabled={busy} onChange={event => setConnectionId(event.target.value)}>
        <option value="">Mevcut kodlayıcıyı kullan</option>
        {connections.map(connection => <option key={connection.id} value={connection.id}>{connection.name} · {providerNames[connection.provider]} · {connection.scope === 'project' ? 'Proje' : 'Kişisel'}</option>)}
      </select>
      {recovery.canRetryStep && !canSwitchForRetry && <span className="muted text-sm">Bu seçim yeni düzeltme turunun kodlayıcısına uygulanır.</span>}
    </label>}
  </DecisionCard>
}

function formatOutput(value: unknown) { return typeof value === 'string' ? value : JSON.stringify(value, null, 2) ?? '—' }

function RunStep({ id, node, step, runStatus, spans, pending, clarifications, source, repairing, operations, correctionRoundLimit, manualCorrectionFailed, hardCorrectionLimitReached, awaitingCorrection, retryLabel, retryBusy, onRetry, onChildRun }: {
  id: string
  node?: GraphNode
  step?: Step
  runStatus: RunStatus
  spans?: unknown
  pending?: string
  clarifications?: ClarificationRecord[]
  awaitingCorrection: boolean
  source?: Source
  repairing?: boolean
  operations?: Operation[]
  correctionRoundLimit: number
  manualCorrectionFailed: boolean
  hardCorrectionLimitReached: boolean
  retryLabel?: string
  retryBusy?: boolean
  onRetry?: () => void
  onChildRun?: (id: string) => void
}) {
  const catalog = node ? nodeCatalog[node.type] : undefined
  const childRunId = onChildRun && textValue(outputRecord(step?.output)?.runId)
  const state = step?.repairState === 'awaiting_confirmation' && !awaitingCorrection ? 'stopped' : step?.repairState
  const stepOutput = outputRecord(step?.output)
  const skipped = Array.isArray(stepOutput?.skippedFindings) ? stepOutput.skippedFindings.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())) : []
  const decision = outputRecord(stepOutput?.ownerDecision)
  const status = state === 'awaiting_confirmation' ? 'awaiting_confirmation' : pending || (repairing && (!step || step.status === 'failed' || step.status === 'pending') ? 'repairing' : step?.status) || 'pending'
  return <article className="timeline-step" id={`run-step-${id}`} data-status={status}>
    <span className={`node-icon ${catalog?.tone ?? 'blue'}`}>{catalog ? <catalog.icon size={17} aria-hidden="true" /> : <CircleDot size={16} aria-hidden="true" />}</span>
    <div className="step-content"><header><div><h3>{node?.label || id}</h3>{catalog && <p className="step-type">{catalog.title}</p>}<StepDuration spans={spans} nodeId={id} runActive={active.has(runStatus)} /></div><Status status={status} /></header>
      {(step?.actor || step?.actedAt) && <p className="muted">{[step.actor, step.actedAt ? displayDate(step.actedAt) : undefined].filter(Boolean).join(' · ')}</p>}
      {step?.repairHistory?.length
        ? <RepairHistory awaitingAnswer={pending === 'awaiting_answer'} entries={step.repairHistory} spans={spans} state={state} mode={step.repairMode} kind={step.repairKind} runStatus={runStatus}
          correctionRoundLimit={correctionRoundLimit} manualCorrectionFailed={manualCorrectionFailed} hardCorrectionLimitReached={hardCorrectionLimitReached} source={source} />
        : step?.output !== undefined && step.output !== null && <Evidence output={step.output} delivery={node?.type === 'deliver'} coder={node?.type === 'coder'} source={source} />}
      {skipped.length > 0 && <section className="skipped-findings" aria-label="Atlanan bulgular" data-testid="skipped-findings">
        <h4>Atlanan bulgular</h4>
        {decision && <p className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }}>Proje sahibi {textValue(decision.actor) || textValue(decision.actorId)} bu bulguları düzeltmeden teslime devam etmeyi seçti.</p>}
        {textValue(decision?.note) && <p className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }} data-testid="skipped-note">{textValue(decision?.note)}</p>}
        <ul className="stack-compact">{skipped.map((finding, index) => <li key={index} className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }}>{finding}</li>)}</ul>
      </section>}
      {clarifications && <ClarificationHistory entries={clarifications} />}
      {childRunId && <button type="button" className="text-button" onClick={() => onChildRun?.(childRunId)}>Alt çalıştırmayı aç</button>}
      {!!operations?.length && <details><summary>Sağlayıcı işlem geçmişi</summary><ol className="stack-compact mt-2">
        {operations.map(operation => <li key={operation.operationId}>
          <strong>Deneme {operation.attempt} · {operationStates[operation.state] ?? operation.state}</strong>
          <p className="muted wrap-anywhere">{operation.operationId} · {displayDate(operation.updatedAt)}</p>
          {operation.output !== undefined && operation.output !== null && <Evidence output={operation.output} source={source} />}
        </li>)}
      </ol></details>}
      {retryLabel && <button type="button" className="button secondary" disabled={retryBusy} onClick={onRetry}>{retryLabel}</button>}
    </div>
  </article>
}

function repairMessage(awaitingAnswer: boolean, state: Step['repairState'], runStatus: RunStatus, kind: Step['repairKind'], mode: Step['repairMode'], limit: number, manualCorrectionFailed: boolean, hardCorrectionLimitReached: boolean) {
  if (kind === 'merge-conflict' || kind === 'staging') {
    const merge = kind === 'merge-conflict'
    if (state === 'approved') return 'Düzeltilen sürüm test ve incelemeden geçti.'
    if (state === 'active' && active.has(runStatus)) return runStatus === 'waiting_connection'
      ? 'Düzeltme turu bağlantı bekliyor.' : `${merge ? 'Birleştirme' : 'Ortam doğrulama'} düzeltmesi sürüyor. En fazla iki ek tur çalıştırılır.`
    if (state === 'exhausted') return 'Bu çalıştırmanın iki düzeltme hakkı kullanıldı.'
    return `${merge ? 'Birleştirme' : 'Ortam doğrulama'} düzeltmesi durdu. Adım kanıtlarını inceleyin.`
  }
  if (awaitingAnswer) return 'Düzeltme turu proje sahibinin yanıtını bekliyor.'
  if (state === 'awaiting_confirmation') return 'Yeni bir düzeltme turu için kararınız bekleniyor.'
  if (state === 'exhausted' && hardCorrectionLimitReached) return 'Bu çalıştırmanın toplam düzeltme sınırına ulaşıldı (10 tur).'
  if (state === 'exhausted') return manualCorrectionFailed ? 'Elle başlatılan düzeltme turu başarısız oldu.' :
    `Bu çalıştırmanın otomatik düzeltme sınırına ulaşıldı (${limit} tur).`
  if (state === 'skipped') return 'Bulgular atlandı'
  if (state === 'approved') return 'İnceleyici son sürümü onayladı.'
  if (state === 'active' && active.has(runStatus)) {
    if (runStatus === 'waiting_connection') return 'Düzeltme turu bağlantı bekliyor.'
    return mode === 'manual' ? 'Manuel olarak başlatılan düzeltme turu sürüyor.' : `Düzeltme sürüyor. Otomatik düzeltme sınırı ${limit} tur.`
  }
  return 'Düzeltme turu durdu.'
}

function RepairHistory({ awaitingAnswer, entries, spans, state, kind, mode, runStatus, correctionRoundLimit, manualCorrectionFailed, hardCorrectionLimitReached, source }: {
  awaitingAnswer: boolean
  entries: RepairEntry[]
  spans?: unknown
  state?: Step['repairState']
  mode?: Step['repairMode']
  kind?: Step['repairKind']
  runStatus: RunStatus
  correctionRoundLimit: number
  manualCorrectionFailed: boolean
  hardCorrectionLimitReached: boolean
  source?: Source
}) {
  const rounds = new Map<number, RepairEntry[]>()
  for (const entry of entries) {
    const round = rounds.get(entry.round)
    if (round) round.push(entry)
    else rounds.set(entry.round, [entry])
  }
  return <section className="repair-history" aria-label={kind === 'merge-conflict' ? 'Birleştirme düzeltmesi geçmişi' : kind === 'staging' ? 'Ortam doğrulama düzeltmesi geçmişi' : mode === 'manual' ? 'Düzeltme geçmişi' : 'Otomatik düzeltme geçmişi'}>
    <p className="repair-status" role="status" aria-atomic="true">{repairMessage(awaitingAnswer, state, runStatus, kind, mode, correctionRoundLimit, manualCorrectionFailed, hardCorrectionLimitReached)}</p>
    {[...rounds].map(([round, results]) => <section className="repair-round" key={round}>
      <h4>{round > 0 ? `Düzeltme turu ${round}` : kind === 'merge-conflict' ? 'İlk teslimat' : kind === 'staging' ? 'İlk ortam doğrulaması' : results.some(result => result.type === 'reviewer') ? 'İlk uygulama ve inceleme' : 'İlk uygulama ve test'}</h4>
      <ol>
        {results.map(({ nodeId, type, status, output }, index) => <li className="repair-result" key={`${nodeId}-${index}`}>
          <header><h5>{nodeCatalog[type].title}</h5><StepDuration spans={spans} nodeId={nodeId} runActive={active.has(runStatus)} round={round} /><Status status={status} /></header>
          {output !== undefined && output !== null ? <Evidence output={output} delivery={type === 'deliver'} coder={type === 'coder'} source={source} /> : null}
        </li>)}
      </ol>
    </section>)}
  </section>
}

type ServiceItem = { name: string; kind: string; version: string; serverVersion: string; status: string; image: string; imageId: string }

function readServices(value: unknown) {
  const record = outputRecord(value)
  if (!record || !['ready', 'failed', 'skipped'].includes(String(record.status))) return undefined
  const items: ServiceItem[] = (Array.isArray(record.items) ? record.items : []).map(outputRecord).filter((item): item is Record<string, unknown> => Boolean(item))
    .map(item => ({ name: textValue(item.name), kind: textValue(item.kind), version: textValue(item.version), serverVersion: textValue(item.serverVersion),
      status: textValue(item.status), image: textValue(item.image), imageId: textValue(item.imageId) })).filter(item => item.name)
  return { status: String(record.status), items }
}

const serviceKinds: Record<string, string> = { postgres: 'PostgreSQL', redis: 'Redis', rabbitmq: 'RabbitMQ' }

function serviceLabel(item: ServiceItem) {
  const detail = item.serverVersion.replace(/^\S+\s+\(PostgreSQL\)\s+/, 'PostgreSQL ').slice(0, 120) || `${serviceKinds[item.kind] ?? item.kind}${item.version ? ` ${item.version}` : ''}`
  return `${item.name} (${detail})`
}

function ServicesEvidence({ services, coderSession }: { services: NonNullable<ReturnType<typeof readServices>>; coderSession: boolean }) {
  const broken = services.items.filter(item => item.status !== 'healthy')
  return <section aria-label="Servisler" data-testid="services-evidence">
    {services.status === 'ready' ? <p className="muted">Servisler başlatıldı ve sağlıklı: {services.items.map(serviceLabel).join(', ')}; {coderSession
      ? 'ajan oturumu bu servislere ve filtrelenmiş çıkış ağına erişebildi.'
      : 'testler yalnızca bu servislere erişebilen iç ağda çalıştı.'}</p>
      : coderSession ? <p className="muted">Ajan oturumunda servisler başlatılamadı; servisler test adımında başlatılır.</p>
      : <p>Servisler başlatılamadı: {broken.length > 0 ? broken.map(item => `${item.name} (${item.status})`).join(', ') : 'bilinmiyor'}. Ayrıntı için services.log dosyasına bakın.</p>}
    {services.items.map(item => (item.image || item.imageId) && <details key={item.name}><summary>{item.name}</summary>
      <p className="muted wrap-anywhere"><code>{item.image}</code>{item.imageId ? <> · <code>{item.imageId.replace(/^sha256:/, '').slice(0, 12)}</code></> : null}</p></details>)}
  </section>
}

function Evidence({ output, delivery, coder, source }: { output: unknown; delivery?: boolean; coder?: boolean; source?: Source }) {
  const record = outputRecord(output)
  const artifacts = Array.isArray(record?.artifacts) ? record.artifacts as Artifact[] : []
  const failure = coderFailure(record?.errorCode)
  const agent = readAgentEvidence(record)
  const trace = readAgentTrace(output)
  const modelUsage = readModelUsage(output)
  const unsupportedFailure = record?.errorCode === 'unsupported_operation'
  const report = unsupportedFailure ? textValue(record?.report) : ''
  const reason = record?.errorCode === 'coder_cannot_implement' || unsupportedFailure ? textValue(record?.reason) : ''
  const summary = failure ?? correctionFormatError(record?.errorCode, record?.summary) ?? textValue(record?.summary)
  const findings = Array.isArray(record?.findings) ? record.findings.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())) : []
  const suggestions = Array.isArray(record?.suggestions) ? record.suggestions.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())) : []
  const blocked = Array.isArray(record?.environmentBlocked) ? record.environmentBlocked.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())) : []
  const services = readServices(record?.services)
  const retry = outputRecord(record?.verificationRetry)
  const retryError = retry && typeof retry.fixed === 'boolean' ? textValue(retry.error) : ''
  const snapshot = textValue(record?.snapshot)
  const reference = outputRecord(record?.referenceBranch)
  const referenceName = textValue(reference?.name)
  const referenceRevision = textValue(reference?.revision)
  const branchScanFailed = outputRecord(record?.branchSearch)?.status === 'unavailable'
  const deployed = textValue(record?.mergeSnapshot) || textValue(record?.revision)
  const url = URL.canParse(textValue(record?.url)) ? new URL(textValue(record?.url)) : undefined
  const providerLink = !delivery && url?.protocol === 'https:' && !url.username && !url.password ? url.href : undefined
  const review = record?.verdict === 'request_changes' ? 'İnceleme: değişiklik istendi' : record?.verdict === 'approve' ? 'İnceleme: onaylandı' : undefined
  const mergeState = record?.mergeState === 'merged' ? 'Birleştirildi'
    : record?.mergeState === 'pending' ? 'Sağlayıcı denetimleri bekleniyor'
    : record?.mergeState === 'blocked' ? 'Birleştirme engellendi' : undefined
  const pullRequest = delivery ? deliveryPullRequest(output, source) : undefined
  const restore = outputRecord(record?.packageRestore)
  const restoredPackages = restore?.status === 'restored' ? Number(restore.packages) : NaN
  const restoreFailed = record?.errorCode === 'package_restore_failed'
  return <div className="evidence">
    {review ? <strong className="review-verdict">{review}</strong> : null}
    {mergeState && <strong className="review-verdict">{mergeState}</strong>}
    {pullRequest && <a href={pullRequest} target="_blank" rel="noreferrer" className="text-button">Çekme isteğini aç <ExternalLink size={15} aria-hidden="true" /></a>}
    {providerLink && providerLink !== pullRequest && <a href={providerLink} target="_blank" rel="noreferrer" className="text-button">Sağlayıcıda aç <ExternalLink size={15} aria-hidden="true" /></a>}
    {agent?.execution && <div className="agent-mode"><span className="subtle-badge" data-testid="execution-mode">{agent.execution === 'agent' ? 'Ajan modu' : 'Prompt modu'}</span>
      {agent.usageLine && <span className="muted" data-testid="agent-usage">{agent.usageLine}</span>}</div>}
    {!agent?.execution && agent?.usageLine && <p className="muted" data-testid="agent-usage">{agent.usageLine}</p>}
    {modelUsage && <p className="muted" data-testid="model-usage">{modelUsage}</p>}
    {agent?.downgraded && <p className="muted" data-testid="execution-downgraded">Görev dışarıdan geldiği için prompt modunda çalıştı.</p>}
    {summary ? <p className="wrap-anywhere">{summary}</p> : null}
    {agent && agent.paths.length > 0 && <ul className="stack-compact" aria-label="Kural dışı dosya yolları" data-testid="agent-policy-paths">
      {agent.paths.map(path => <li key={path} className="wrap-anywhere"><code>{path}</code></li>)}</ul>}
    {(agent?.summary || agent?.noReport) && <section aria-label="Ajanın özeti" data-testid="agent-summary"><h4>Ajanın özeti</h4>
      <p className="muted">Ajanın kendi sözleri; Studio doğrulamadı.</p>
      <p className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap', color: 'var(--ink)' }}>{agent.summary ?? 'Ajan rapor vermedi.'}</p></section>}
    {agent && agent.tests.length > 0 && <section aria-label="Ajanın çalıştırdığı testler" data-testid="agent-tests"><h4>Ajanın çalıştırdığı testler (kendi bildirimi)</h4>
      <ul className="stack-compact">{agent.tests.map((test, index) => <li key={index} className="wrap-anywhere">
        <span aria-hidden="true">{test.exitCode === 0 ? '✓' : '✗'}</span><span className="sr-only">{test.exitCode === 0 ? 'Geçti' : `Başarısız, çıkış kodu ${test.exitCode}`}</span> <code>{test.command}</code>
        {test.exitCode !== 0 && <span className="muted"> (çıkış kodu {test.exitCode})</span>}</li>)}</ul></section>}
    {agent && agent.unsupported.length > 0 && <section aria-label="Studio'nun yapamadığı işler" data-testid="agent-unsupported"><h4>Studio'nun yapamadığı işler</h4>
      <ul className="stack-compact">{agent.unsupported.map((item, index) => <li key={index} className="wrap-anywhere"><strong className="agent-operation">{item.operation}</strong>
        {item.report && <details><summary>Rapor</summary><p className="muted" style={{ whiteSpace: 'pre-wrap' }}>{item.report}</p></details>}</li>)}</ul></section>}
    {agent?.notImplemented && <section aria-label="Yapılamayan kısım" data-testid="agent-not-implemented"><h4>Yapılamayan kısım</h4>
      <p className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }}>{agent.notImplemented}</p></section>}
    {reason ? <p className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }}>{reason}</p> : null}
    {report ? <section aria-label="Kodlayıcının raporu" data-testid="coder-report"><h4>Kodlayıcının raporu</h4><p className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }}>{report}</p></section> : null}
    {referenceName ? <p className="wrap-anywhere">Referans dal: <code>{referenceName}</code>{referenceRevision ? ` (${referenceRevision.slice(0, 7)})` : ''}. Kod bu daldan okundu; değişiklik çalıştırmanın hedef dalına teslim edilir.</p> : null}
    {branchScanFailed ? <p>Depodaki diğer dallar taranamadı.</p> : null}
    {snapshot ? <p className="wrap-anywhere">Git sürümü <code>{snapshot}</code></p> : null}
    {deployed && deployed !== snapshot && <p className="wrap-anywhere">Doğrulanan sürüm <code>{deployed}</code></p>}
    {findings.length > 0 ? <ul className="review-findings" aria-label="İnceleyici bulguları">
      {[...new Set(findings)].map(finding => <li key={finding}>{finding}</li>)}
    </ul> : null}
    {suggestions.length > 0 ? <section aria-label="İnceleyici önerileri" data-testid="review-suggestions">
      <h4>Öneriler (engellemez)</h4>
      <p className="muted">İnceleyici bunları onayı engellemeyen iyileştirme önerileri olarak kaydetti; kodlayıcıya gönderilmez.</p>
      <ul className="stack-compact">{[...new Set(suggestions)].map(item => <li key={item} className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }}>{item}</li>)}</ul>
    </section> : null}
    {blocked.length > 0 ? <section aria-label="Ortamda doğrulanamayanlar" data-testid="review-environment-blocked">
      <h4>Ortamda doğrulanamayanlar (engellemez)</h4>
      <p className="muted">İnceleyici bu maddeleri Studio test ortamının sağlayamadığı bir yetenek gerektirdiği için ayrı kaydetti; düzeltme turunu başlatmaz ve kodlayıcıya gönderilmez.</p>
      <ul className="stack-compact">{[...new Set(blocked)].map(item => <li key={item} className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }}>{item}</li>)}</ul>
    </section> : null}
    {services ? <ServicesEvidence services={services} coderSession={coder === true} /> : null}
    {retry && typeof retry.fixed === 'boolean' ? <p className="wrap-anywhere" style={{ whiteSpace: 'pre-wrap' }} data-testid="verification-retry">{retry.fixed
      ? `Kodlayıcının test tanımı test öncesinde reddedildi ve aynı adımda bir kez düzeltildi (düzeltme turu sayılmaz): ${retryError}`
      : `Kodlayıcının test tanımı reddedildi; tek düzeltme denemesi de kullanılamadı. Ayrıntı test adımında: ${retryError}`}</p> : null}
    {Array.isArray(record?.checks) ? <><HttpChecks checks={record.checks} /><ExternalChecks checks={record.checks} /></> : null}
    {Number.isFinite(restoredPackages) && <p className="muted" data-testid="package-restore">NuGet paketleri nuget.org'dan geri yüklendi ({restoredPackages} paket){restore?.testsOffline === true ? '; testler ağsız çalıştı' : ''}.</p>}
    {restoreFailed && <p data-testid="package-restore-failed">NuGet paketleri geri yüklenemedi. Yalnızca nuget.org paketleri kullanılabilir; ayrıntı için package-restore.log dosyasına bakın.</p>}
    {record?.errorCode === 'invalid_verification' ? <p>Proje testleri çalıştırılamadı. Kodlayıcının hazırladığı test tanımını ve dosyalarını kontrol edin.</p> : null}
    {Array.isArray(record?.verification) ? <ProjectVerification checks={record.verification} /> : null}
    {artifacts.filter(artifact => artifact && (!pullRequest || artifact.type !== 'link' || artifact.content !== pullRequest))
      .map((artifact, index) => <ArtifactView key={`${artifact.name}-${index}`} artifact={artifact} delivery={delivery} source={source} />)}
    {trace && <AgentTrace trace={trace} />}
    <details><summary>Ham adım çıktısı</summary><pre>{formatOutput(safeRunEvidence(output))}</pre></details>
  </div>
}

function ExternalChecks({ checks }: { checks: unknown[] }) {
  const evidence = checks.flatMap(item => {
    const check = outputRecord(item)
    return typeof check?.id === 'string' ? [{ id: check.id, path: textValue(check.path), status: check.status,
      passed: check.passed, summary: textValue(check.summary) }] : []
  })
  return evidence.length > 0 && <ul className="stack-compact" aria-label="Ortam doğrulama kontrolleri">
    {evidence.map(check => <li key={check.id}>
      <strong>{check.id}</strong> {check.path && <code>{check.path}</code>}
      {typeof check.status === 'number' && <> · HTTP {check.status}</>}
      {typeof check.passed === 'boolean' && <> · {check.passed ? 'Başarılı' : 'Başarısız'}</>}
      {check.summary && <p>{check.summary}</p>}
    </li>)}
  </ul>
}

function ProjectVerification({ checks }: { checks: unknown[] }) {
  const results = checks.flatMap(value => {
    const check = outputRecord(value)
    const id = textValue(check?.id)
    const criterion = textValue(check?.criterion)
    const path = textValue(check?.path)
    if (!id || !criterion || !path || typeof check?.exitCode !== 'number' || typeof check.passed !== 'boolean') return []
    return [{ id, criterion, path, exitCode: check.exitCode, passed: check.passed, detail: textValue(check.detail) }]
  })
  if (!results.length) return null

  return <section className="grid gap-2" aria-label="Kabul testi sonuçları">
    <strong className="text-sm">Kabul testi sonuçları</strong>
    <ul className="grid gap-2">
      {results.map(({ id, criterion, path, exitCode, passed, detail }) => <li key={id} className="grid min-w-0 gap-1 rounded-md bg-secondary px-2.5 py-2 text-sm">
        <header><strong className="wrap-anywhere">{criterion}</strong><Status status={passed ? 'succeeded' : 'failed'} /></header>
        <p className="muted wrap-anywhere"><code>{path}</code> · Çıkış kodu {exitCode}</p>
        {detail ? <details><summary>Test çıktısı</summary><pre>{detail}</pre></details> : null}
      </li>)}
    </ul>
  </section>
}

function HttpChecks({ checks }: { checks: unknown[] }) {
  const requests = new Map<string, number>()
  const observations = checks.flatMap(value => {
    const check = outputRecord(value)
    const method = textValue(check?.method)
    const path = textValue(check?.path)
    if (!method || !path || typeof check?.status !== 'number') return []
    const request = `${method} ${path}`
    const occurrence = (requests.get(request) ?? 0) + 1
    requests.set(request, occurrence)
    const allow = Array.isArray(check.allow) ? check.allow.filter(value => typeof value === 'string').join(', ') : ''
    return [{ id: `${request}-${occurrence}`, request, status: check.status, contentType: textValue(check.contentType), allow }]
  })
  if (!observations.length) return null
  return <ul className="http-checks" aria-label="HTTP doğrulama sonuçları">
    {observations.map(({ id, request, status, contentType, allow }) => (
      <li key={id}>
        <code>{request}</code>
        <span>HTTP {status}{contentType ? ` · ${contentType}` : ''}</span>
        {allow ? <span>Allow <code>{allow}</code></span> : null}
      </li>
    ))}
  </ul>
}

function ArtifactView({ artifact, delivery, source }: { artifact: Artifact; delivery?: boolean; source?: Source }) {
  const name = artifact.name || 'Kanıt'
  const content = formatOutput(artifact.content)
  const pullRequest = delivery || name === 'pull-request' || name === 'superseded-pull-request'
  const url = artifact.type === 'link' && URL.canParse(content) ? new URL(content) : undefined
  const link = pullRequest ? source && artifact.type === 'link' && directPullRequest(content, source)
    : url?.protocol === 'https:' && !url.username && !url.password ? url.href : undefined
  return <details className="artifact"><summary>{name}</summary><div className="artifact-content">
    {link && <a href={link} target="_blank" rel="noreferrer" className="text-button">
      {pullRequest ? 'Çekme isteğini aç' : 'Sağlayıcıda aç'} <ExternalLink size={15} aria-hidden="true" />
    </a>}
    <pre>{content}</pre>
    <button type="button" className="text-button" onClick={() => {
      const url = URL.createObjectURL(new Blob([content], { type: 'text/plain;charset=utf-8' }))
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = name.replaceAll(/[\\/]/g, '-')
      anchor.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    }}><ArrowDownToLine size={15} /> İndir</button>
  </div></details>
}
