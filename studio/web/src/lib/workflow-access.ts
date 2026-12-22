import type { Bindings, Connection, GraphNode, Project, Source } from '../api'
import type { IntegrationResource } from '../LifecycleActions'
import { repositoryGrants } from '../RepositoryGrants'
import { pullRequestConnection } from '../catalog'
import { gitDeliveryProvider } from './workflow-source'

export type DeliveryAccess = { grant: IntegrationResource } | { connection: Connection }
export type MemberDeliveryBinding = { alias: string; sharedBySteps: boolean }
type DeliveryOption = { value: string; label: string; choice: DeliveryAccess }

export function eligibleRepositoryGrants(resources: IntegrationResource[], purpose: 'checkout' | 'pull-request', source: Source, issueTask: boolean) {
  const provider = gitDeliveryProvider(source)
  return repositoryGrants(resources, purpose, source).filter(grant => grant.provider === provider &&
    (!issueTask || (provider === 'github' && !grant.ownerId)))
}

export function checkoutDeliveryGrants(resources: IntegrationResource[], source: Source, issueTask: boolean, checkoutGrantId?: string) {
  const eligibleGrants = eligibleRepositoryGrants(resources, 'pull-request', source, issueTask)
  const checkoutGrant = checkoutGrantId && eligibleRepositoryGrants(resources, 'checkout', source, issueTask).find(grant => grant.id === checkoutGrantId)
  const inheritedGrant = checkoutGrant ? eligibleGrants.find(grant => grant.id === checkoutGrant.id) : undefined
  return { eligibleGrants, checkoutGrant, inheritedGrant }
}

export function canResetProjectDeliveryGrant(currentGrant?: IntegrationResource, inheritedGrant?: IntegrationResource) {
  return Boolean(currentGrant && !currentGrant.ownerId && inheritedGrant && !inheritedGrant.ownerId)
}

export function repositoryKeys(connections: Connection[], source: Source, issueTask: boolean) {
  const provider = gitDeliveryProvider(source)
  return connections.filter(connection => connection.provider === provider && connection.authMode === 'key' && !connection.endpoint &&
    (!issueTask || (provider === 'github' && connection.scope === 'project')))
}

export function resourceScope(scope: Connection['scope']) {
  return scope === 'project' ? 'Proje' : 'Kişisel'
}

export function deliveryAccessOptions({ config, source, role, issueTask, checkoutGrantId, resources, connections, bindings, memberBinding }: {
  config: GraphNode['config']; source: Source; role: Project['role']; issueTask: boolean; checkoutGrantId?: string
  resources: IntegrationResource[]; connections: Connection[]; bindings: Bindings; memberBinding?: MemberDeliveryBinding
}) {
  const { eligibleGrants, checkoutGrant, inheritedGrant } = checkoutDeliveryGrants(resources, source, issueTask, checkoutGrantId)
  const grants = role === 'owner' ? eligibleGrants : eligibleGrants.filter(grant => !grant.ownerId)
  const keys = repositoryKeys(connections, source, issueTask)
  const personalOverlay = memberBinding && !memberBinding.sharedBySteps
  const writableKeys = keys.filter(key => role === 'owner' || (personalOverlay && key.scope === 'personal'))
  const grantId = typeof config.repositoryGrantId === 'string' ? config.repositoryGrantId : ''
  const alias = typeof config.connection === 'string' ? config.connection : ''
  const boundKey = keys.find(key => key.id === bindings[alias || pullRequestConnection])
  const defaultKey = keys.find(key => key.id === bindings[pullRequestConnection])
  const unavailableCheckout = checkoutGrantId && !checkoutGrant
  const currentGrant = eligibleGrants.find(grant => grant.id === grantId)
  const hasPersonalBinding = memberBinding && boundKey?.scope === 'personal'
  const canReset = role === 'owner' || Boolean(personalOverlay && hasPersonalBinding) || canResetProjectDeliveryGrant(currentGrant, inheritedGrant)
  const keyValue = (key: Connection) => `key:${key.id}`
  const keyLabel = (key: Connection) => `${key.name} · ${resourceScope(key.scope)}`
  const grantLabel = (grant: IntegrationResource) => `${grant.name} · ${resourceScope(grant.ownerId ? 'personal' : 'project')}`
  const customAlias = alias && !boundKey && (alias !== pullRequestConnection || inheritedGrant)
  const selectedKey = (alias || hasPersonalBinding) && boundKey
  const selected = grantId || (selectedKey ? keyValue(selectedKey) : customAlias ? 'custom-alias' : '')
  const automaticName = inheritedGrant?.name ?? (unavailableCheckout ? 'Devralınan depo izni kullanılamıyor' : defaultKey?.name)
  const automatic = hasPersonalBinding ? 'Proje eşlemesini kullan' : automaticName ? `Otomatik · ${automaticName}`
    : selected ? 'Otomatik · Yazma erişimi seçilmedi' : 'Yazma erişimi seçin'
  const unavailable = grantId && !grants.some(grant => grant.id === grantId) ? currentGrant ? grantLabel(currentGrant) : 'Depo yazma izni kullanılamıyor'
    : !grantId && customAlias ? 'Akış eşlemesi · Bağlantı kullanılamıyor'
    : !grantId && selectedKey && !writableKeys.includes(selectedKey) ? keyLabel(selectedKey) : undefined
  const groups: { label: string; items: DeliveryOption[] }[] = [
    { label: 'Depo yazma izinleri', items: grants.map(grant => ({ value: grant.id, label: grantLabel(grant), choice: { grant } })) },
    { label: 'Erişim anahtarları', items: writableKeys.map(key => ({ value: keyValue(key), label: keyLabel(key), choice: { connection: key } })) },
  ]
  const options = groups.filter(group => group.items.length > 0)
  const needsProjectAccess = issueTask && !boundKey && !inheritedGrant && !options.length
  const sharedBySteps = memberBinding?.sharedBySteps && keys.some(key => key.scope === 'personal')
  return { selected, automatic, unavailable, options, needsProjectAccess, sharedBySteps, canReset }
}
