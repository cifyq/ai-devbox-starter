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
    case 'coder': case 'reviewer': return { agent: 'codex', prompt: '', connection: 'codex' }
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

function codingTaskTemplate({
  issue, agent, profile, draftPullRequest, base,
}: {
  issue: boolean; agent: NativeAgent; profile?: AgentProfile; draftPullRequest: boolean; base?: string
}) {
  const task = issue ? 'GitHub görevinin' : 'Panelde girilen görevin'
  const steps: Array<[NodeType, string, GraphNode['config']]> = [
    ['trigger', issue ? 'GitHub görevi açıldı' : 'Panel görevi', issue ? { githubIssueTask: true } : {}],
    ['coder', 'Görevi uygula', {
      ...(profile ? { profileId: profile.id, profileRevision: profile.revision } : { agent, connection: agent }),
      prompt: `${task} başlığını ve açıklamasını temel alarak depodaki istenen davranışı uygula. Mevcut proje kurallarını izle. Kabul ölçütlerini doğrulayan proje testlerini ekle veya güncelle ve hangi kontrollerin çalıştırılacağını .studio/verification.json dosyasına kaydet.`,
    }],
    ['test', 'Proje kabul testleri', { recipe: 'project' }],
    ['reviewer', 'Bağımsız inceleme', {
      agent: profile?.agent ?? agent, connection: profile?.agent ?? agent,
      prompt: `${task} kabul ölçütlerine göre kod farkını ve proje testi kanıtlarını bağımsız olarak değerlendir. Somut bulguları ve kararını bildir.`,
    }],
    ['deliver', draftPullRequest ? 'Taslak çekme isteği aç' : 'Kod farkını teslim et', draftPullRequest
      ? { mode: 'draft-pr', connection: pullRequestConnection, ...(base ? { base } : {}) } : { mode: 'diff' }],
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

export function manualTaskTemplate(agent: NativeAgent = 'codex', profile?: AgentProfile, draftPullRequest = false, base?: string) {
  return codingTaskTemplate({ issue: false, agent, profile, draftPullRequest, base })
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
      agent: 'codex', connection: 'codex',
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
    ['coder', 'coder', 'Değişikliği uygula', defaults('coder')],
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
