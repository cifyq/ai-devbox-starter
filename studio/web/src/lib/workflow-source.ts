import type { Bindings, Connection, GraphNode, Source } from '../api'
import type { IntegrationResource } from '../LifecycleActions'
import { githubRepository } from './github-source'

export type WorkflowRepositoryChoice = { source: Source; connection?: Connection; grant?: IntegrationResource }

export function usesGitHubIssueTask(nodes: GraphNode[]) {
  return nodes.some(node => node.type === 'trigger' && node.config.githubIssueTask === true)
}

export function workflowRepository(nodes: GraphNode[], resources: IntegrationResource[] = []): Source | undefined {
  const config = nodes.find(node => node.type === 'trigger')?.config
  const repositoryGrantId = typeof config?.repositoryGrantId === 'string' ? config.repositoryGrantId : undefined
  const grant = repositoryGrantId ? resources.find(resource => resource.kind === 'repository' && resource.id === repositoryGrantId) : undefined
  const value = config?.repository
  const saved = value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined
  const reference = config?.repositoryRef ?? saved?.ref
  const ref = typeof reference === 'string' && reference ? reference : undefined
  if (saved?.kind === 'git' && typeof saved.location === 'string' && saved.location)
    return { kind: 'git', location: saved.location, ref, repositoryGrantId }
  if (grant?.source) return { ...grant.source, repositoryGrantId: grant.id, ref }
  if (repositoryGrantId) return { kind: 'git', location: '', repositoryGrantId, ref }
}

export function workflowCheckout(source?: Source, alias?: string): GraphNode['config'] {
  return {
    repository: source && !source.repositoryGrantId ? { kind: source.kind, location: source.location, ref: source.ref } : undefined,
    repositoryConnection: source?.repositoryGrantId ? undefined : alias,
    repositoryGrantId: source?.repositoryGrantId,
    repositoryRef: source?.repositoryGrantId ? source.ref : undefined,
  }
}

export function isPullRequestDelivery(node: GraphNode) {
  return node.type === 'deliver' &&
    (node.config.mode === 'draft-pr' || node.config.mode === 'approved-pr' || node.config.mode === 'merge-pr')
}

function canonicalRepository(source: Source) {
  if (source.kind !== 'git' || !URL.canParse(source.location)) return undefined
  const url = new URL(source.location)
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash) return undefined
  return (url.origin + decodeURI(url.pathname).replace(/\/+$/, '').replace(/\.git$/i, '')).toLowerCase()
}

export function sameGitRepository(left: Source, right: Source) {
  try {
    const location = canonicalRepository(left)
    return Boolean(location && location === canonicalRepository(right))
  } catch {
    return false
  }
}

export function repositoryAlias(bindings: Bindings, connectionId: string, base = 'workflow-checkout', reserved?: ReadonlySet<string>) {
  let suffix = 1
  let alias = base
  while (reserved?.has(alias) || (bindings[alias] && bindings[alias] !== connectionId)) alias = `${base}-${++suffix}`
  return alias
}

export function gitDeliveryProvider(source?: Source) {
  if (!source || source.kind !== 'git') return undefined
  if (githubRepository(source)) return 'github'
  const url = URL.canParse(source.location) ? new URL(source.location) : undefined
  if (url?.origin === 'https://dev.azure.com' && !url.username && !url.password && !url.search && !url.hash &&
    /^\/[^/]+\/[^/]+\/_git\/[^/]+\/?$/.test(url.pathname)) return 'azure-devops'
}
