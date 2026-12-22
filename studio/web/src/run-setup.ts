import { githubRepository } from '@/lib/github-source'
import { gitDeliveryProvider, workflowRepository } from '@/lib/workflow-source'
import type { Bindings, Connection, Graph, Project, PublishedFlow, Source } from './api'
import { providerNames, sourceNames } from './catalog'

interface DeliveryConnection { nodeId: string; alias: string; provider: string }
interface MissingRepositoryGrant { nodeId: string; purpose: 'checkout' | 'pull-request'; provider: string }

export interface PublishedLaunchFlow extends PublishedFlow {
  source?: Source
  deliveryConnections?: DeliveryConnection[]
  deliveryConnectionRequired?: DeliveryConnection[]
  repositoryGrantRequired?: MissingRepositoryGrant[]
}

type ConnectionUse = 'agent' | 'checkout' | 'delivery' | 'http' | 'model'

interface RunConnectionField {
  alias: string
  use: ConnectionUse
  providers: string[]
  required: boolean
  purpose?: string
  label: string
}

const nativeAgents = new Set(['codex', 'claude', 'copilot'])
const checkoutSteps = new Set(['council', 'coder', 'reviewer', 'test', 'deliver'])
const deliveryModes: Record<string, string> = {
  'draft-pr': 'Taslak çekme isteği',
  'approved-pr': 'Onaylı çekme isteği',
  'merge-pr': 'Çekme isteğini birleştir',
}

function text(value: unknown) {
  return typeof value === 'string' && value.trim() ? value : undefined
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function alwaysReached({ nodes, edges }: Graph) {
  const types = new Map(nodes.map(node => [node.id, node.type]))
  const outgoing = new Map<string, Graph['edges']>()
  for (const edge of edges) {
    const next = outgoing.get(edge.source)
    if (next) next.push(edge)
    else outgoing.set(edge.source, [edge])
  }
  const triggers = nodes.filter(node => node.type === 'trigger')
  const reachable = nodes.filter(target => {
    const memo = new Map<string, boolean>()
    function reaches(from: string): boolean {
      if (from === target.id) return true
      const known = memo.get(from)
      if (known !== undefined) return known
      const type = types.get(from)
      const next = outgoing.get(from) ?? []
      memo.set(from, false)
      const guaranteed = type !== 'approval' && (next.some(edge => !edge.when && reaches(edge.target)) || (type === 'condition' &&
        next.some(edge => edge.when === 'true' && reaches(edge.target)) && next.some(edge => edge.when === 'false' && reaches(edge.target))))
      memo.set(from, guaranteed)
      return guaranteed
    }
    return triggers.some(trigger => reaches(trigger.id))
  })
  return new Set(reachable.map(node => node.id))
}

function sourceLabel(source: Source) {
  if (source.kind === 'git') {
    const github = githubRepository(source)
    if (github) return `${github.owner}/${github.name}`
    const url = URL.canParse(source.location) ? new URL(source.location) : undefined
    return url?.hostname ? `${url.hostname}${url.pathname.replace(/\.git\/?$/, '').replace(/\/$/, '')}` : sourceNames.git
  }
  return source.kind === 'local' && source.location ? source.location : sourceNames[source.kind]
}

export function describeRun(published: PublishedLaunchFlow, project: Project, overrides: Bindings, connections?: Connection[]) {
  const { graph, connectionIds, deliveryConnections, deliveryConnectionRequired } = published
  const source = published.source ?? workflowRepository(graph.nodes) ?? project.source
  const provider = gitDeliveryProvider(source)
  const gitProviders = provider ? [provider] : ['github', 'azure-devops']
  const reached = alwaysReached(graph)
  const trigger = graph.nodes.find(node => node.type === 'trigger')?.config
  const checkoutAlias = text(trigger?.repositoryConnection)
  const checkoutGrant = text(trigger?.repositoryGrantId) ?? (!trigger?.repository && !checkoutAlias ? source.repositoryGrantId : undefined)
  const fields = new Map<string, RunConnectionField>()
  const agents = new Set<string>()
  const delivery = new Set<string>()
  let sourceMissing = false

  function field(alias: string, use: ConnectionUse, providers: string[], required = false, purpose?: string) {
    const previous = fields.get(alias)
    if (previous) {
      previous.required ||= required
      previous.providers = [...new Set([...previous.providers, ...providers])]
      if (previous.purpose !== purpose) previous.purpose = undefined
      return
    }
    const label = {
      agent: `${providerNames[providers[0]] ?? providers[0]} bağlantısı`, checkout: 'Depo okuma bağlantısı',
      delivery: 'Çekme isteği yazma bağlantısı', http: alias, model: 'Model API bağlantısı',
    }[use]
    fields.set(alias, { alias, use, providers, required, purpose, label })
  }

  for (const { id, type, config } of graph.nodes) {
    const required = reached.has(id)
    const explicit = text(config.connection)
    if (type === 'coder' || type === 'reviewer' || type === 'staff') {
      const agent = text(config.agent)
      const profileName = text(record(config.profile).name)
      if (profileName) agents.add(profileName)
      else if (agent) agents.add(providerNames[agent] ?? agent)
      if (type !== 'staff' && !profileName && !text(config.profileId) && agent && nativeAgents.has(agent))
        field(explicit ?? agent, 'agent', [agent], required, agent)
    }
    if (type === 'council') {
      const aliases = record(config.connections)
      const participants = config.mode === 'codex-only' ? ['codex'] : ['codex', 'claude']
      for (const agent of participants) {
        agents.add(providerNames[agent])
        field(text(aliases[agent]) ?? agent, 'agent', [agent], required, agent)
      }
    }
    if (type === 'agent') {
      agents.add('Model ajanı')
      field(explicit ?? 'openai', 'model', ['openai', 'anthropic'])
    }
    if (type === 'http' && explicit) field(explicit, 'http', ['http'])
    if (source.kind === 'git' && checkoutSteps.has(type)) {
      const alias = text(config.sourceConnection) ?? (!checkoutGrant ? checkoutAlias : undefined)
      if (alias) field(alias, 'checkout', gitProviders, required, provider && `${provider}-read`)
    }
    if (type === 'deliver') {
      const mode = text(config.mode) ?? 'diff'
      if (!Object.hasOwn(deliveryModes, mode)) {
        if (mode === 'diff') delivery.add('Kod farkı')
        continue
      }
      delivery.add(deliveryModes[mode])
      if (required && (source.kind !== 'git' || !source.location && !checkoutGrant)) sourceMissing = true
      // Older projections do not describe named delivery slots. Avoid guessing when a grant could supply access.
      if (deliveryConnections === undefined && !text(config.repositoryGrantId) && (explicit || !checkoutGrant)) {
        const legacyMissing = deliveryConnectionRequired === undefined && required && Boolean(provider)
        field(explicit ?? 'delivery', 'delivery', gitProviders, legacyMissing, provider && `${provider}-write`)
      }
    }
  }
  for (const { alias, provider } of deliveryConnections ?? [])
    field(alias, 'delivery', [provider], false, `${provider}-write`)
  for (const { alias, provider } of deliveryConnectionRequired ?? [])
    field(alias, 'delivery', [provider], true, `${provider}-write`)

  const missingDelivery = new Set(deliveryConnectionRequired?.map(item => item.alias))
  const grants = published.repositoryGrantRequired ?? []
  const labelCounts = new Map<string, number>()
  for (const { label } of fields.values()) labelCounts.set(label, (labelCounts.get(label) ?? 0) + 1)
  const choices = Array.from(fields.values(), item => {
    const inherited = Object.hasOwn(connectionIds, item.alias) ? connectionIds[item.alias] : undefined
    const override = Object.hasOwn(overrides, item.alias) ? overrides[item.alias] : undefined
    const value = override ?? inherited ?? ''
    const options = connections?.filter(connection => runConnectionEligible(connection, item))
    const missing = item.required && (!value || Boolean(options && !options.some(connection => connection.id === value)) ||
      (!override && missingDelivery.has(item.alias)))
    return { ...item, value, inherited, options, missing,
      label: (labelCounts.get(item.label) ?? 0) > 1 ? `${item.label} · ${item.alias}` : item.label }
  })

  return { source, repository: sourceLabel(source), agents: [...agents].join(', ') || 'Ajan adımı yok',
    delivery: [...delivery].join(', ') || 'Teslimat adımı yok', choices, sourceMissing, grants,
    usesRepository: graph.nodes.some(node => checkoutSteps.has(node.type)), blocked: sourceMissing || grants.length > 0 || choices.some(field => field.missing) }
}

export function missingGrantMessage(purpose: unknown) {
  const permission = purpose === 'checkout' ? 'depo okuma' : 'çekme isteği yazma'
  return `Yayımlanan akışın ${permission} izni kullanılamıyor. İzni güncelleyip akışı yeniden yayımlayın.`
}

function runConnectionEligible(connection: Connection, field: RunConnectionField) {
  if (!field.providers.includes(connection.provider) || connection.authMode === 'oauth' || connection.authMode === 'github_app') return false
  if (field.use === 'agent') return !connection.authMode || connection.authMode === 'device' || connection.authMode === 'key'
  if (field.use === 'checkout' || field.use === 'delivery') return !connection.endpoint && (!connection.authMode || connection.authMode === 'key')
  return !connection.authMode || connection.authMode === 'key'
}
