import { githubRepository } from '@/lib/github-source'
import { sameGitRepository } from '@/lib/workflow-source'
import type { Source } from './api'
import type { IntegrationResource } from './LifecycleActions'

export type RepoPurpose = 'checkout' | 'pull-request'

export function repositoryGrants(resources: IntegrationResource[], purpose: RepoPurpose, source?: Source) {
  return resources.filter(resource => {
    if (resource.kind !== 'repository' || !resource.source || !Array.isArray(resource.config.purposes) ||
      !resource.config.purposes.includes(purpose)) return false
    return !source || sameGitRepository(source, resource.source)
  })
}

export function repositoryLabel(source?: Source) {
  if (!source) return ''
  const github = githubRepository(source)
  return github ? `${github.owner}/${github.name}` : source.location
}

export function defaultWriteGrant(grants: IntegrationResource[], checkoutGrantId?: string) {
  return grants.find(grant => grant.id === checkoutGrantId) ?? (grants.length === 1 ? grants[0] : undefined)
}

export function RepositoryGrantField({ label, grants, value, onChange, empty }: {
  label: string; grants: IntegrationResource[]; value?: string; onChange: (grant?: IntegrationResource) => void; empty: string
}) {
  if (!grants.length && !value) return null
  return <label>{label}<select value={value ?? ''} onChange={event => onChange(grants.find(grant => grant.id === event.target.value))}>
    <option value="">{empty}</option>
    {value && !grants.some(grant => grant.id === value) && <option value={value} disabled>Depo izni kullanılamıyor</option>}
    {grants.map(grant => <option key={grant.id} value={grant.id}>
      {grant.name} · {repositoryLabel(grant.source)} ({grant.ownerId ? 'Kişisel' : 'Proje'})
    </option>)}
  </select></label>
}
