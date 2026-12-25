import {
  Braces, CircleCheck, CodeXml, GitBranch, GitPullRequest, Globe, Merge, MessageSquare, ScanSearch, Sparkles, TestTubeDiagonal, Workflow, Zap,
} from 'lucide-react'
import { githubRepository } from '@/lib/github-source'
import type { AgentProfile, Graph, GraphNode, NativeAgent, NodeType, Source } from './api'
import type { IntegrationResource, LifecycleAction } from './LifecycleActions'

export const sourceNames: Record<Source['kind'], string> = {
  empty: 'Boş proje',
  git: 'Git deposu',
  local: 'Yerel çalışma alanı',
}

export const agents = [
  { id: 'codex', name: 'Codex', vendor: 'OpenAI', active: true },
  { id: 'claude', name: 'Claude Code', vendor: 'Anthropic', active: true },
  { id: 'copilot', name: 'GitHub Copilot', vendor: 'GitHub', active: true },
  { id: 'cursor', name: 'Cursor Agent', vendor: 'Cursor', active: false },
  { id: 'gemini', name: 'Gemini CLI', vendor: 'Google', active: false },
  { id: 'qwen', name: 'Qwen Code', vendor: 'Alibaba', active: false },
  { id: 'kimi', name: 'Kimi Code', vendor: 'Moonshot AI', active: false },
  { id: 'opencode', name: 'OpenCode', vendor: 'Anomaly', active: false },
  { id: 'kilo', name: 'Kilo Code', vendor: 'Kilo', active: false },
]

export const nodeCatalog = {
  trigger: { title: 'Tetikleyici', detail: 'Panel veya webhook girdisi', icon: Zap, tone: 'gold' },
  council: { title: 'Ajan Konseyi', detail: 'Tasarım ve doğrulama planı', icon: MessageSquare, tone: 'violet' },
  coder: { title: 'Kodlayıcı', detail: 'Çalışma alanında düzenler', icon: CodeXml, tone: 'blue' },
  test: { title: 'Test', detail: 'Kabul ölçütlerini doğrular', icon: TestTubeDiagonal, tone: 'green' },
  reviewer: { title: 'İnceleyici', detail: 'Değişiklikleri değerlendirir', icon: ScanSearch, tone: 'violet' },
  staff: { title: 'Özel ajan', detail: 'Kayıtlı bir rolü ve araçlarını kullanır', icon: Sparkles, tone: 'blue' },
  action: { title: 'Servis eylemi', detail: 'Kayıtlı proje kaynağında eylem çalıştırır', icon: Globe, tone: 'blue' },
  join: { title: 'Dalları birleştir', detail: 'Etkin paralel adımların bitmesini bekler', icon: Merge, tone: 'gold' },
  subflow: { title: 'Alt akış', detail: 'Yayımlanmış bir akış sürümünü çalıştırır ve sonucunu bekler', icon: Workflow, tone: 'violet' },
  deliver: { title: 'Teslimat', detail: 'Fark veya çekme isteği', icon: GitPullRequest, tone: 'blue' },
  transform: { title: 'Dönüştür', detail: 'Girdiyi seçer veya değer üretir', icon: Braces, tone: 'blue' },
  condition: { title: 'Koşul', detail: 'Sonuca göre dal seçer', icon: GitBranch, tone: 'gold' },
  approval: { title: 'Onay', detail: 'Ekip kararı için bekler', icon: CircleCheck, tone: 'green' },
  http: { title: 'HTTP İsteği', detail: 'Bir uç noktayı çağırır', icon: Globe, tone: 'blue' },
  agent: { title: 'Model Ajanı', detail: 'Bağlı modele istem gönderir', icon: Sparkles, tone: 'violet' },
} satisfies Record<NodeType, { title: string; detail: string; icon: typeof Zap; tone: string }>

export const nodeTypes = Object.keys(nodeCatalog) as NodeType[]
export const connectionProviders = ['codex', 'claude', 'copilot', 'openai', 'anthropic', 'github', 'azure-devops', 'jira', 'slack', 'teams', 'http', 'mcp']
export const providerNames: Record<string, string> = {
  codex: 'Codex', claude: 'Claude Code', copilot: 'GitHub Copilot', openai: 'OpenAI API',
  anthropic: 'Anthropic API', github: 'GitHub', 'azure-devops': 'Azure DevOps', http: 'HTTP', mcp: 'MCP (Bearer)',
  jira: 'Jira', azure: 'Azure Boards', slack: 'Slack', teams: 'Microsoft Teams', task: 'Görev', generic: 'Genel webhook',
}

export function defaults(type: NodeType): Record<string, unknown> {
  switch (type) {
    case 'council': return { prompt: '', connections: { codex: 'codex', claude: 'claude' } }
    case 'coder': return { agent: 'codex', prompt: '', connection: 'codex', ...coderMode('codex') }
    case 'reviewer': return { agent: 'codex', prompt: '', connection: 'codex' }
    case 'staff': return { prompt: '' }
    case 'subflow': return { inputs: {} }
    case 'test': return { recipe: 'project' }
    case 'deliver': return { mode: 'diff' }
    case 'approval': return { prompt: 'Bu adımdan sonra akış devam etsin mi?' }
    case 'http': return { method: 'GET', url: '', expectedStatus: 200 }
    case 'agent': return { prompt: '', model: '', connection: 'api' }
    case 'condition': return { operator: 'equals' }
    default: return {}
  }
}

/**
 * New coders run as an agent without asking the owner. Tasks that start from outside text (GitHub issue, Jira, task trigger)
 * and agents that cannot run as an agent keep prompt execution, matching what the server generates.
 */
export function coderMode(agent: string, intake = false): Record<string, unknown> {
  return { execution: !intake && (agent === 'codex' || agent === 'claude') ? 'agent' : 'prompt', interaction: 'autonomous' }
}

export const sampleName = 'Tek ajan denemesi'
export const sampleDetail = 'Kodlayıcı, deneme dosyası için bir çalışma farkı üretir. Sonucu Çalıştırmalar bölümünden görebilirsiniz.'

export function sampleGraph(profile: AgentProfile): Graph {
  return {
    nodes: [
      { id: 'trigger', type: 'trigger', label: 'Panel görevi', x: 0, y: 0, config: {} },
      { id: 'coder', type: 'coder', label: profile.name, x: 280, y: 0,
        config: { profileId: profile.id, profileRevision: profile.revision,
          prompt: 'Küçük bir deneme değişikliği yap. Depo kökünde studio-demo.txt dosyasına Devbox Studio çalışıyor. satırını ekle. Dosya varsa mevcut içeriğini koru ve gerekirse satırı ekle. Satır zaten varsa, studio-demo-ikinci.txt adlı yeni bir deneme dosyası kullan. Başka dosyayı değiştirme.' } },
    ],
    edges: [{ source: 'trigger', target: 'coder' }],
  }
}

export const githubIssueTemplateId = 'github-issue'
export const githubIssueName = 'GitHub görevinden taslak PR’a'
export const githubIssueDetail = 'GitHub’da açılan görevi uygular, proje testlerini çalıştırır ve bağımsız incelemeden sonra aynı depoda taslak çekme isteği açar.'
export const pullRequestConnection = 'delivery'
export const manualTaskTemplateId = 'manual-task'
export const manualTaskName = 'Panel görevi'
export const manualTaskDetail = 'Başlığı ve kabul ölçütlerini Studio’da girin. Kodlayıcı değişikliği uygular, testler ve bağımsız inceleme tamamlandığında kod farkı veya taslak PR teslim edilir.'

export function pullRequestTarget(source?: Source) {
  const ref = source?.ref
  if (!ref || ref === 'HEAD') return { base: '', required: false }
  if (ref.startsWith('refs/heads/')) return { base: ref.slice('refs/heads/'.length), required: false }
  if (ref.startsWith('refs/') || /^[0-9a-f]{4,64}$/i.test(ref)) return { base: '', required: true }
  return { base: ref, required: false }
}

function codingSteps(task: string, agent: NativeAgent, profile?: AgentProfile, inputs = `${task} başlığını ve açıklamasını`, intake = false): Array<[NodeType, string, GraphNode['config']]> {
  return [
    ['coder', 'Görevi uygula', {
      ...(profile ? { profileId: profile.id, profileRevision: profile.revision } : { agent, connection: agent, ...coderMode(agent, intake) }),
      prompt: `${inputs} temel alarak depodaki istenen davranışı uygula. Mevcut proje kurallarını izle. Kabul ölçütlerini doğrulayan proje testlerini ekle veya güncelle ve hangi kontrollerin çalıştırılacağını .studio/verification.json dosyasına kaydet.`,
    }],
    ['test', 'Proje kabul testleri', { recipe: 'project' }],
    ['reviewer', 'Bağımsız inceleme', {
      agent: profile?.agent ?? agent, connection: profile?.agent ?? agent,
      prompt: `${task} kabul ölçütlerine göre kod farkını ve proje testi kanıtlarını bağımsız olarak değerlendir. Somut bulguları ve kararını bildir.`,
    }],
  ]
}

function codingTaskTemplate({
  issue, agent, profile, draftPullRequest, base, mode: mode_,
}: {
  issue: boolean; agent: NativeAgent; profile?: AgentProfile; draftPullRequest: boolean; base?: string
  mode?: 'diff' | 'draft-pr' | 'merge-pr'
}) {
  const mode = draftPullRequest ? mode_ ?? 'draft-pr' : 'diff'
  const task = issue ? 'GitHub görevinin' : 'Panelde girilen görevin'
  const steps: Array<[NodeType, string, GraphNode['config']]> = [
    ['trigger', issue ? 'GitHub görevi açıldı' : 'Panel görevi', issue ? { githubIssueTask: true } : {}],
    ...codingSteps(task, agent, profile, undefined, issue),
    ['deliver', mode === 'merge-pr' ? 'Hedef dala birleştir' : mode === 'draft-pr' ? 'Taslak çekme isteği aç' : 'Kod farkını teslim et',
      mode === 'diff' ? { mode: 'diff' } : { mode, connection: pullRequestConnection, ...(base ? { base } : {}) }],
  ]
  return {
    name: issue ? githubIssueName : manualTaskName,
    detail: issue ? githubIssueDetail : manualTaskDetail,
    graph: {
      nodes: steps.map(([type, label, config], index) => ({
        id: type, type, label, config, x: (index % 3) * 270, y: Math.floor(index / 3) * 190,
      })),
      edges: steps.slice(1).map(([target], index) => ({ source: steps[index][0], target })),
    } satisfies Graph,
  }
}

export function githubIssueTemplate(agent: NativeAgent = 'codex', base?: string, profile?: AgentProfile) {
  return codingTaskTemplate({ issue: true, agent, profile, draftPullRequest: true, base })
}

export function manualTaskTemplate(agent: NativeAgent = 'codex', profile?: AgentProfile,
  mode: 'diff' | 'draft-pr' | 'merge-pr' = 'diff', base?: string) {
  return codingTaskTemplate({ issue: false, agent, profile, draftPullRequest: mode !== 'diff', base, mode })
}

export const githubIssuePreview = githubIssueTemplate()
export const manualTaskPreview = manualTaskTemplate()

const weatherContract = 'GET /weatherforecast HTTP 200 ile {"location":"Sample City","temperatureC":18,"summary":"Clear"} dönmeli. POST /weatherforecast HTTP 405 dönmeli ve Allow başlığı GET içermeli.'

export function weatherTemplate(source?: Source, target?: string) {
  const draftPullRequest = Boolean(source && githubRepository(source))
  const base = target?.trim() ?? pullRequestTarget(source).base
  const steps: Pick<GraphNode, 'type' | 'label' | 'config'>[] = [
    { type: 'trigger', label: 'Panel görevi', config: {} },
    { type: 'council', label: 'Tasarım konseyi', config: {
      prompt: `Bir .NET 10 Minimal API projesi öner. ${weatherContract} Bu davranışları ve görevdeki ek kabul ölçütlerini yayımlanan uygulamada doğrulayacak bir test planı hazırla.`,
      connections: { codex: 'codex', claude: 'claude' },
    } },
    { type: 'coder', label: 'Hava tahmini API’si', config: {
      agent: 'codex', connection: 'codex', ...coderMode('codex'),
      prompt: `Konsey kararını uygulayan bir .NET 10 Minimal API projesi oluştur. ${weatherContract} Paneldeki kabul ölçütlerini uygula.`,
    } },
    { type: 'test', label: 'API testleri', config: { recipe: 'project' } },
    { type: 'reviewer', label: 'Bağımsız inceleme', config: {
      agent: 'claude', connection: 'claude', prompt: 'Kod farkını ve test kanıtlarını değerlendir. Somut bulguları ve kararını bildir.',
    } },
    { type: 'deliver', label: draftPullRequest ? 'Taslak çekme isteği aç' : 'Farkı teslim et', config: draftPullRequest
      ? { mode: 'draft-pr', connection: pullRequestConnection, ...(base ? { base } : {}) }
      : { mode: 'diff' } },
  ]
  return {
    name: 'WeatherForecast .NET',
    detail: draftPullRequest
      ? 'Başarılı test ve bağımsız incelemeden sonra GitHub’da taslak çekme isteği açar.'
      : 'Başarılı test ve bağımsız incelemeden sonra indirilebilir kod farkı üretir.',
    draftPullRequest,
    graph: {
      nodes: steps.map((step, index) => ({
        ...step, id: step.type, x: (index % 3) * 270, y: Math.floor(index / 3) * 190,
      })),
      edges: steps.slice(1).map((step, index) => ({ source: steps[index].type, target: step.type })),
    } satisfies Graph,
  }
}

export const lifecycleName = 'Görevden dağıtıma'
export const lifecycleDetail = 'Görevi günceller, incelenen değişikliği birleştirir ve onaydan sonra kayıtlı işlem hattında doğrular.'

export function lifecycleGraph(actions: LifecycleAction[], resources: IntegrationResource[], base?: string): Graph {
  function action(id: string, inputs: Record<string, unknown>) {
    const item = actions.find(action => action.id === id)
    const matches = resources.filter(resource => item?.resourceKinds.includes(resource.kind))
    return { action: id, version: item?.version ?? 1, resourceId: matches.length === 1 ? matches[0].id : undefined, inputs,
      ...(id === 'staging.verify' ? { repairOnFailure: true } : {}) }
  }
  const taskIdentity = { from: 'trigger', path: 'taskId' }
  const steps: Array<[string, NodeType, string, GraphNode['config']]> = [
    ['trigger', 'trigger', 'Görev', {}],
    ['start', 'action', 'Görevi başlat', action('task.update', { taskId: taskIdentity, status: 'in_progress' })],
    ['coder', 'coder', 'Değişikliği uygula', { ...defaults('coder'), ...coderMode('codex', true) }],
    ['test', 'test', 'Kabul testleri', defaults('test')],
    ['reviewer', 'reviewer', 'Bağımsız inceleme', defaults('reviewer')],
    ['deliver', 'deliver', 'Birleştir', { mode: 'merge-pr', connection: 'delivery', ...(base ? { base } : {}) }],
    ['merged', 'condition', 'Birleştirme tamamlandı mı?', { source: 'deliver', path: 'mergeState', operator: 'equals', value: 'merged' }],
    ['approve', 'approval', 'Dağıtım onayı', { prompt: 'Birleştirilen sürümü seçili ortama dağıtmak ister misiniz?' }],
    ['pipeline', 'action', 'Dağıtım işlem hattı', action('pipeline.run', { revision: { from: 'deliver', path: 'mergeSnapshot' }, ref: { from: 'deliver', path: 'targetRef' } })],
    ['verify', 'action', 'Ortamı doğrula', action('staging.verify', { revision: { from: 'pipeline', path: 'revision' } })],
    ['notify', 'action', 'Sonucu bildir', action('notification.send', { text: { from: 'verify', path: 'summary' },
      taskUrl: { from: 'start', path: 'url' }, revision: { from: 'verify', path: 'revision' }, pullRequestUrl: { from: 'deliver', path: 'pullRequestUrl' } })],
  ]
  if (actions.some(item => item.id === 'task.comment')) {
    steps.push(['comment', 'action', 'Sonucu göreve ekle', action('task.comment', {
      taskId: taskIdentity, revision: { from: 'verify', path: 'revision' },
      testSummary: { from: 'verify', path: 'summary' }, pullRequestUrl: { from: 'deliver', path: 'pullRequestUrl' },
    })])
  }
  steps.push(['done', 'action', 'Görevi tamamla', action('task.update', { taskId: taskIdentity, status: 'done' })])
  return {
    nodes: steps.map(([id, type, label, config], index) => ({ id, type, label, config, x: index % 4 * 266, y: Math.floor(index / 4) * 186 })),
    edges: steps.slice(1).map(([target], index) => ({ source: steps[index][0], target, ...(target === 'approve' || target === 'pipeline' ? { when: 'true' as const } : {}) })),
  }
}

export const jiraTaskTemplateId = 'jira-task'
export const jiraTaskName = 'Jira görevi → PR'
export const jiraTaskDetail = 'Jira’da açılan görevi veya panelde girdiğiniz görevi uygular, proje testlerini çalıştırır ve bağımsız incelemeden sonra çekme isteği açar. Jira kaynaklı çalıştırmalarda sonucu göreve yorum olarak ekler ve görevi günceller.'
export const jiraTaskNoResourceNote = 'Jira’ya sonuç yazma ve Jira tetikleyicisi için projede sağlayıcısı Jira olan bir görev kaynağı gerekir. Kaynak olmadan akış yalnızca panelde girilen görevlerle çalışır.'
export const jiraTaskNoActionsNote = 'Jira’ya sonuç yazmak için Göreve sonuç ekle ve Görevi güncelle eylemleri gerekir. Bu eylemler olmadan akış yalnızca panelde girilen görevlerle çalışır.'

/**
 * Delivery modes of the jira-task template. A new mode needs an entry here and, if it adds nodes, a branch in `jiraTailIds`.
 * `deliver` is the deliver node's own mode: the deploy mode merges first and then continues with the lifecycle nodes.
 */
export const jiraDeliveries = {
  'draft-pr': { option: 'Taslak çekme isteği aç, ardından İncelemede', deliver: 'Taslak çekme isteği aç', deliverMode: 'draft-pr',
    status: 'in_review', statusLabel: 'Görevi incelemeye al' },
  'merge-pr': { option: 'Birleştir, ardından Tamamlandı', deliver: 'Birleştir', deliverMode: 'merge-pr',
    status: 'done', statusLabel: 'Görevi tamamla' },
  'deploy': { option: 'Birleştir ve dağıt, staging doğrulandıktan sonra Tamamlandı', deliver: 'Birleştir', deliverMode: 'merge-pr',
    status: 'done', statusLabel: 'Görevi tamamla' },
} as const
export type JiraDelivery = keyof typeof jiraDeliveries
export const jiraDeployNote = 'Birleştir ve dağıt için Proje kaynakları bölümünde bir işlem hattı ve bir staging kaynağı kaydedin.'
const mergedGate = { source: 'deliver', path: 'mergeState', operator: 'equals', value: 'merged' }

export const jiraDeployChoiceNote = 'Birden fazla işlem hattı veya staging kaynağı var. Yayımlamadan önce tuvalde Pipeline çalıştır ve Staging’i doğrula adımlarında kaynağı seçin.'

/** Deploy can be chosen when both actions exist and at least one pipeline and one staging resource are registered. */
export function jiraDeployAvailable(actions: LifecycleAction[], resources: IntegrationResource[]) {
  return ['pipeline.run', 'staging.verify'].every(id => actions.some(action => action.id === id)) &&
    ['pipeline', 'staging'].every(kind => resources.some(resource => resource.kind === kind))
}

/** The template can fill both deploy resources itself only when there is exactly one of each. */
export function jiraDeployAutomatic(actions: LifecycleAction[], resources: IntegrationResource[]) {
  return jiraDeployAvailable(actions, resources) &&
    ['pipeline', 'staging'].every(kind => resources.filter(resource => resource.kind === kind).length === 1)
}

/** The mode a new jira-task draft starts with, and the mode a stored choice falls back to. */
export function jiraDefaultDelivery(actions: LifecycleAction[], resources: IntegrationResource[]): JiraDelivery {
  return jiraDeployAutomatic(actions, resources) ? 'deploy' : 'merge-pr'
}

export function jiraEffectiveDelivery(chosen: JiraDelivery | undefined, actions: LifecycleAction[], resources: IntegrationResource[]): JiraDelivery {
  const fallback = jiraDefaultDelivery(actions, resources)
  return !chosen ? fallback : chosen === 'deploy' && !jiraDeployAvailable(actions, resources) ? fallback : chosen
}

export function jiraTaskResources(resources: IntegrationResource[]) {
  return resources.filter(resource => resource.kind === 'task' && resource.provider === 'jira')
}

export function jiraWriteBackAvailable(actions: LifecycleAction[]) {
  return ['task.comment', 'task.update'].every(id => actions.some(action => action.id === id))
}

/** Internal statuses the flow moves the issue to. They must be mapped on the Jira task resource. */
export function jiraTaskStatuses(delivery: JiraDelivery) {
  return [jiraDeliveries[delivery].status]
}

export function jiraTaskStatusWarning(resource: IntegrationResource | undefined, delivery: JiraDelivery) {
  if (!resource) return undefined
  const map = resource.config.statusMap
  const mapped = map && typeof map === 'object' && !Array.isArray(map) ? map as Record<string, unknown> : {}
  const missing = jiraTaskStatuses(delivery).filter(status => typeof mapped[status] !== 'string' || !(mapped[status] as string).trim())
  if (!missing.length) return undefined
  const example = missing.map(status => `"${status}":"${status === 'done' ? 'Done' : 'In Review'}"`).join(', ')
  return `“${resource.name}” kaynağının durum eşlemesinde ${missing.map(status => `\`${status}\``).join(', ')} yok. `
    + `Proje kaynakları bölümünde statusMap alanına Jira karşılığını ekleyin (örneğin ${example}); aksi halde görev durumu güncellenemez.`
}

const jiraCore = ['trigger', 'coder', 'test', 'reviewer', 'deliver']

/** Node ids after `deliver`, in graph order. */
function jiraTailIds(delivery: JiraDelivery, writeBack: boolean) {
  return [
    ...(delivery === 'deploy' ? ['merged', 'approve', 'pipeline', 'verify'] : delivery === 'merge-pr' && writeBack ? ['merged'] : []),
    ...(writeBack ? ['jira', 'comment', 'status'] : []),
  ]
}

/** True for jira-task graphs the panel task composer can also start (any Jira delivery mode, with or without write-back). */
export function isJiraTaskGraph(graph: Graph) {
  const ids = graph.nodes.map(node => node.id)
  const deliver = graph.nodes.find(node => node.id === 'deliver')
  const trigger = graph.nodes.find(node => node.id === 'trigger')
  if (deliver?.type !== 'deliver' || trigger?.type !== 'trigger' || trigger.config.githubIssueTask) return false
  const types = (id: string) => graph.nodes.find(node => node.id === id)?.type
  return (Object.keys(jiraDeliveries) as JiraDelivery[]).some(delivery => jiraDeliveries[delivery].deliverMode === deliver.config.mode &&
    [false, true].some(writeBack => {
      const expected = [...jiraCore, ...jiraTailIds(delivery, writeBack)]
      return ids.length === expected.length && expected.every(id => ids.includes(id)) &&
        (!writeBack || (types('jira') === 'condition' && types('comment') === 'action' && types('status') === 'action')) &&
        (delivery !== 'deploy' || (types('merged') === 'condition' && types('approve') === 'approval' && types('pipeline') === 'action' && types('verify') === 'action'))
    }))
}

/** The Jira task resource a jira-task graph writes back to, when it has one. */
export function jiraGraphResource(graph: Graph, resources: IntegrationResource[]) {
  const ids = new Set(graph.nodes.filter(node => node.type === 'action' && ['task.comment', 'task.update'].includes(String(node.config.action)))
    .map(node => node.config.resourceId))
  if (ids.size !== 1) return undefined
  return jiraTaskResources(resources).find(resource => ids.has(resource.id))
}

export function jiraTaskGraph({ actions, resources, resourceId, delivery, agent = 'codex', profile, base }: {
  actions: LifecycleAction[]; resources: IntegrationResource[]; resourceId?: string; delivery: JiraDelivery
  agent?: NativeAgent; profile?: AgentProfile; base?: string
}): Graph {
  const jira = jiraTaskResources(resources)
  const chosen = jira.find(resource => resource.id === resourceId) ?? (jira.length === 1 ? jira[0] : undefined)
  const writeBack = Boolean(chosen) && jiraWriteBackAvailable(actions)
  const mode = jiraDeliveries[delivery]
  const deploy = delivery === 'deploy'
  const action = (id: string, inputs: Record<string, unknown>, extra: Record<string, unknown> = {}): GraphNode['config'] => {
    const item = actions.find(candidate => candidate.id === id)
    const own = id.startsWith('task.') ? (chosen ? [chosen] : [])
      : resources.filter(resource => item?.resourceKinds.includes(resource.kind))
    return { action: id, version: item?.version ?? 1, resourceId: own.length === 1 ? own[0].id : undefined, inputs, ...extra }
  }
  const taskId = { from: 'trigger', path: 'taskId' }
  // Jira runs send { task, description } and panel runs send { title, description }.
  const coding = codingSteps('Görevin', agent, profile, 'Görevin başlığını (`task` veya `title` alanı) ve açıklamasını (`description` alanı)', true)
  type Step = [string, NodeType, string, GraphNode['config']]
  const steps: Step[] = [
    ['trigger', 'trigger', 'Görev', {}],
    ...coding.map(([type, label, config]): Step => [type, type, label, config]),
    ['deliver', 'deliver', mode.deliver, { mode: mode.deliverMode, connection: pullRequestConnection, ...(base ? { base } : {}) }],
  ]
  if (deploy || (delivery === 'merge-pr' && writeBack)) steps.push(['merged', 'condition', 'Birleştirme tamamlandı mı?', mergedGate])
  if (deploy) steps.push(
    // Same chain as the lifecycle template. Write-back follows verify so staging repair stays available.
    ['approve', 'approval', 'Dağıtım onayı', { prompt: 'Birleştirilen sürümü seçili ortama dağıtmak ister misiniz?' }],
    ['pipeline', 'action', 'Dağıtım işlem hattı', action('pipeline.run', { revision: { from: 'deliver', path: 'mergeSnapshot' }, ref: { from: 'deliver', path: 'targetRef' } })],
    ['verify', 'action', 'Ortamı doğrula', action('staging.verify', { revision: { from: 'pipeline', path: 'revision' } }, { repairOnFailure: true })])
  if (writeBack) steps.push(
    // Panel tasks carry no task identity, so the Jira write-back is skipped for them.
    ['jira', 'condition', 'Jira görevi mi?', { source: 'trigger', path: 'taskId', operator: 'exists' }],
    ['comment', 'action', 'Sonucu Jira’ya ekle', action('task.comment', deploy ? {
      taskId, text: { from: 'verify', path: 'summary' }, revision: { from: 'verify', path: 'revision' },
      testSummary: { from: 'test', path: 'summary' }, pullRequestUrl: { from: 'deliver', path: 'pullRequestUrl' },
    } : {
      taskId, revision: { from: 'deliver', path: 'snapshot' },
      testSummary: { from: 'test', path: 'summary' }, pullRequestUrl: { from: 'deliver', path: 'pullRequestUrl' },
    })],
    ['status', 'action', mode.statusLabel, action('task.update', { taskId, status: mode.status })])
  const gated = new Set(steps.filter(([, type]) => type === 'condition' || type === 'approval').map(([id]) => id))
  return {
    nodes: steps.map(([id, type, label, config], index) => ({ id, type, label, config, x: index % 4 * 266, y: Math.floor(index / 4) * 186 })),
    edges: steps.slice(1).map(([target], index) => ({ source: steps[index][0], target,
      ...(gated.has(steps[index][0]) ? { when: 'true' as const } : {}) })),
  }
}

export const templates: Record<string, { name: string; detail: string; graph: Graph }> = {
  http: {
    name: 'Onaylı HTTP otomasyonu', detail: 'Bir görev veya webhook ile başlayın, ekibin onayından sonra uç noktayı çağırın.',
    graph: {
      nodes: [
        { id: 'trigger', type: 'trigger', label: 'Görev veya webhook', x: 0, y: 0, config: {} },
        { id: 'condition', type: 'condition', label: 'Gönderim istendi mi?', x: 260, y: 0, config: { path: 'send', operator: 'equals', value: true } },
        { id: 'approval', type: 'approval', label: 'Ekip onayı', x: 520, y: 0, config: { prompt: 'HTTP isteği gönderilsin mi?' } },
        { id: 'http', type: 'http', label: 'Uç noktayı çağır', x: 520, y: 155, config: { ...defaults('http'), connection: 'http' } },
        { id: 'skip', type: 'transform', label: 'Gönderimi atla', x: 260, y: 155, config: { value: { sent: false } } },
      ],
      edges: [{ source: 'trigger', target: 'condition' }, { source: 'condition', target: 'approval', when: 'true' }, { source: 'condition', target: 'skip', when: 'false' }, { source: 'approval', target: 'http', when: 'true' }],
    },
  },
  empty: {
    name: 'Boş akış', detail: 'Tetikleyici ile başlayıp adımlarınızı ekleyin.',
    graph: { nodes: [{ id: 'trigger', type: 'trigger', label: 'Panel görevi', x: 0, y: 0, config: {} }], edges: [] },
  },
}
