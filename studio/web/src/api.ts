export interface User { id: string; username: string; isAdmin: boolean }
export interface Source { kind: 'empty' | 'local' | 'git'; location: string; ref?: string; repositoryGrantId?: string }
export interface Project { id: string; name: string; source: Source; role?: 'owner' | 'member' }
export interface Member { id?: string; username: string; role: 'owner' | 'member' }
export interface Connection { id: string; name: string; provider: string; scope: 'personal' | 'project'; endpoint?: string; authMode?: 'device' | 'key' | 'github_app' | 'oauth' }
export type AgentRole = 'coder' | 'reviewer' | 'staff'
export type NativeAgent = 'codex' | 'claude' | 'copilot'
export interface AgentSkill { name: string; content: string }
export interface McpSelection { name: string; url: string; connectionId?: string; tools: string[] }
export interface AgentProfileInput {
  name: string
  role: AgentRole
  roleTitle?: string
  agent: NativeAgent
  model?: string
  instructions: string
  connectionId: string
  skills: AgentSkill[]
  mcpServers: McpSelection[]
}
export interface AgentProfile extends AgentProfileInput { id: string; revision: number }
export interface AgentTest { ok: true; tools: Record<string, string[]> }
export type Bindings = Record<string, string>
export type NodeType = 'trigger' | 'council' | 'coder' | 'test' | 'reviewer' | 'staff' | 'deliver' | 'transform' | 'condition' | 'approval' | 'http' | 'agent' | 'action' | 'join' | 'subflow'
export interface GraphNode {
  id: string; type: NodeType; label: string; x: number; y: number; config: Record<string, unknown>
  /** Editor resource filter. Execution uses config.resourceId. */
  actionProvider?: string
}
export interface GraphEdge { source: string; target: string; when?: 'true' | 'false' }
export type CorrectionMode = 'automatic' | 'manual'
export interface Graph { nodes: GraphNode[]; edges: GraphEdge[]; correctionRoundLimit?: number; correctionMode?: CorrectionMode }
export const defaultCorrectionRoundLimit = 2
export interface Flow {
  id: string; name: string; graph: Graph; revision: number; connectionIds?: Bindings; publishedVersion?: number | null; updatedAt?: string
  draftDiffersFromPublished?: boolean
  githubIssueIntake?: { version: number; repository?: string; repositoryMismatch: boolean; triggerCount: number; lastAcceptedAt?: string }
}
export interface PublishedFlow { version: number; graph: Graph; connectionIds: Bindings }
export type RunStatus = 'queued' | 'running' | 'waiting_approval' | 'waiting_connection' | 'waiting_external' | 'succeeded' | 'failed' | 'canceled' | 'interrupted'
export interface Artifact { name?: string; type?: string; content?: unknown }
export interface RepairEntry {
  round: number
  nodeId: string
  type: NodeType
  status: string
  output?: unknown
}
export interface Step {
  status: string
  output?: unknown
  actor?: string
  actedAt?: string
  repairState?: 'active' | 'approved' | 'exhausted' | 'stopped' | 'awaiting_confirmation' | 'skipped'
  repairMode?: CorrectionMode
  repairKind?: 'merge-conflict' | 'staging'
  repairHistory?: RepairEntry[]
}
export interface Operation { nodeId: string; operationId: string; attempt: number; state: string; output?: unknown; updatedAt: string }
export interface TaskIdentity { resourceId: string; taskId: string }
export interface CorrectionRecovery {
  ownerId: string; failedNodeId: string; canRetryStep: boolean; canContinue: boolean
  round: number; historyLength: number; canSwitchCoder: boolean; replacementConnectionIds: string[]
  canContinueAutomatically?: boolean; nextRound?: number
}
export interface RecoveryCapabilities { canRestart: boolean; retryableNodeIds: string[]; correction?: CorrectionRecovery; correctionAvailable?: boolean }
export interface RunSummary {
  id: string; flowId: string; version: number; status: RunStatus; createdAt: string; updatedAt: string; pendingNodeId?: string; parentRunId?: string
  requestedBy?: string; taskTitle?: string; trigger?: { provider: string; eventId?: string; intake?: string; taskIdentity?: TaskIdentity; githubIssue?: { repository: string; issueNumber: number } }
  outcome?: {
    reason?: 'approval' | 'clarification' | 'repositoryGrant' | 'connection' | 'provider' | 'failed' | 'interrupted' | 'correction'
    stepLabel?: string; pullRequestUrl?: string; pullRequestState?: 'merged' | 'pending' | 'blocked' | 'draft' | 'open'; hasDiff: boolean
  }
}
/** Preview of a Jira issue the panel can start a run from: GET /flows/{flow}/jira-issues/{key}. */
export interface JiraIssuePreview {
  key: string; title: string; issueType?: string; status?: string; url: string; resourceId: string; projectKey: string
  activeRuns: { id: string; status: string; createdAt: string }[]
}
/** Body of POST /runs/jira. `requestId` makes a repeated submit return the run it already started. */
export interface JiraPullRequest {
  flowId: string; key: string; requestId: string; expectedVersion: number; connectionIds: Bindings
  gitHubSourceConnectionId: string | null; allowActive: boolean
}
/** Coder output: the branch whose files were read as context, and the outcome of the repository branch scan. */
export interface ReferenceBranch { id: string; name: string; revision: string }
export interface BranchSearch { status: 'ok' | 'none' | 'unavailable' | 'absent'; branches: number; truncated: boolean }
export interface ClarificationOption { id: string; label: string; description?: string }
export interface ClarificationQuestion { question: string; options: ClarificationOption[]; allowFreeText: boolean; source?: string; operation?: string; report?: string; correctionRound?: number; findings?: string[]; reason?: string }
/** One answered question of a coder step. The server stores them per run, node and round. */
export interface ClarificationRecord {
  nodeId: string; round: number; question: ClarificationQuestion
  answer: { optionId?: string; label?: string; text?: string; auto?: boolean }; answeredBy?: string; answeredAt?: string
}
/** Body of POST /runs/{run}/answer. `requestId` makes a repeated submit a no-op. */
export interface ClarificationAnswer { requestId: string; nodeId: string; gateToken: string; round: number; optionId?: string; text?: string }
/** One timed execution of a node, recorded by the server from Postgres time. A span without finishedAt is not closed. */
export interface StepSpan { node: string; kind: 'step' | 'correction' | 'staging' | 'staff'; round?: number; startedAt: string; finishedAt?: string; status: string }
export type TraceKind = 'turn' | 'message' | 'reasoning' | 'command' | 'tool' | 'file' | 'error' | 'log' | 'gap'
export type TraceSeverity = 'info' | 'warning' | 'error'
/** Display-safe agent session event. Fields other than seq, t, kind and severity depend on the kind. */
export interface TraceEvent {
  seq: number; t: number | null; kind: TraceKind; severity: TraceSeverity
  index?: number; status?: string; inputTokens?: number; cachedInputTokens?: number; outputTokens?: number; reasoningTokens?: number
  durationMs?: number; text?: string; phase?: string; command?: string; exitCode?: number | null; output?: string
  name?: string; input?: string; action?: string; paths?: string[]; pattern?: string; source?: string; level?: string; target?: string
  repeat?: number; omitted?: number
}
export interface AgentTrace {
  cli: string; model?: string; durationMs?: number
  totals: { turns: number; inputTokens: number; cachedInputTokens: number; outputTokens: number; reasoningTokens: number; costUsd?: number
    commands: number; failedCommands: number; filesChanged: number; errors: number; warnings: number; events: number }
  events: TraceEvent[]; truncated: boolean
}
export interface Run extends RunSummary { stepSpans?: StepSpan[]; clarifications?: ClarificationRecord[]; input?: unknown; steps?: Record<string, Step>; connectionIds?: Bindings; error?: string; graph?: Graph; source?: Source; operations?: Operation[]; capabilities?: RecoveryCapabilities; approvals?: Record<string, { approved: boolean; input?: unknown; actor?: string; actedAt?: string; gateToken?: string; snapshot?: string; stagingCorrectionCycle?: number }> }
export type TriggerFilter = Partial<Record<'event' | 'repository' | 'type' | 'state' | 'label', string>>
export interface Trigger { id: string; name: string; flowId: string; provider: string; url: string; filter?: TriggerFilter; taskResourceId?: string }

export class ApiError extends Error {
  constructor(message: string, public status: number) { super(message) }
}

export async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, {
    method, signal, credentials: 'same-origin',
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!response.ok) {
    const data = await response.json().catch(() => ({}))
    throw new ApiError(typeof data.error === 'string' ? data.error : `İstek başarısız oldu (${response.status}).`, response.status)
  }
  return response.status === 204 ? undefined as T : response.json() as Promise<T>
}

export function projectPath(projectId: string, suffix = '') {
  return `/api/projects/${encodeURIComponent(projectId)}${suffix}`
}

export function message(error: unknown) {
  if (error instanceof ApiError && error.status === 401) return 'Oturum açılamadı veya oturum süresi doldu. Bilgilerinizi kontrol edin.'
  if (error instanceof ApiError && error.status === 409) return error.message
  if (error instanceof TypeError) return 'Studio sunucusuna ulaşılamadı. Bağlantıyı kontrol edip tekrar deneyin.'
  return error instanceof Error ? error.message : 'Bir hata oluştu.'
}

const dateFormatter = new Intl.DateTimeFormat('tr-TR', { dateStyle: 'medium', timeStyle: 'short' })

export function displayDate(value?: string) {
  const date = value ? new Date(value) : undefined
  if (!date || Number.isNaN(date.getTime())) return '—'
  return dateFormatter.format(date)
}

export function readObject(value: string): Record<string, unknown> {
  let result: unknown
  try { result = JSON.parse(value || '{}') }
  catch { throw new Error('Geçerli bir JSON nesnesi girin.') }
  if (typeof result !== 'object' || result === null || Array.isArray(result)) throw new Error('Bir JSON nesnesi girin.')
  return result as Record<string, unknown>
}

/** A random v4 UUID. `crypto.randomUUID` exists only in secure contexts, so plain HTTP on a LAN address needs the fallback. */
export function newRequestId() {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}
