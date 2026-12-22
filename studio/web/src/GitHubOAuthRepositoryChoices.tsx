import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { githubRepository } from '@/lib/github-source'
import { ApiError, projectPath, request } from './api'
import type { Connection, Project, Source } from './api'
import type { IntegrationResource } from './LifecycleActions'
import { Feedback, Loading } from './ui'

interface Props {
  project: Project
  connections: Connection[]
  resources: IntegrationResource[]
  preferredSource?: Source
  preferPullRequest: boolean
  onSelect: (grant: IntegrationResource) => void
  onGrantPendingChange?: (pending: boolean) => void
}

interface DiscoveryPage {
  items: Array<{ config: { repository?: string } }>
  hasMore: boolean
  nextCursor?: string
}

const checkout = 'checkout'
const pullRequest = 'pull-request'

export function GitHubOAuthRepositoryChoices({ project, connections, preferredSource, onGrantPendingChange, ...props }: Props) {
  const [accountId, setAccountId] = useState<string>()
  const [grantPending, setGrantPending] = useState(false)
  const accounts = connections.filter(connection => connection.provider === 'github' && connection.authMode === 'oauth' && !connection.endpoint)
  const preferredRepository = repositoryName(preferredSource)
  const account = accounts.length === 1 ? accounts[0] : accountId !== undefined ? accounts.find(connection => connection.id === accountId)
    : preferredRepository ? matchingAccount(accounts, props.resources, preferredRepository, preferredSource?.repositoryGrantId) : undefined

  if (!accounts.length) return null
  return <section className="stack-compact" aria-label="GitHub hesabından depo seç">
    {accounts.length > 1 ? <label>GitHub hesabı<select value={account?.id ?? ''} disabled={grantPending} onChange={event => setAccountId(event.target.value)}>
      <option value="">Hesap seçin</option>
      {accounts.map(connection => <option key={connection.id} value={connection.id}>
        {connection.name} · {connection.scope === 'project' ? 'Proje' : 'Kişisel'}
      </option>)}
    </select></label> : <p className="muted wrap-anywhere">{account?.name} · {account?.scope === 'project' ? 'Proje hesabı' : 'Kişisel hesap'}</p>}
    {account && <AccountRepositories key={`${project.id}:${account.id}:${props.preferPullRequest}`}
      {...props} project={project} account={account} preferredRepository={preferredRepository} suggestRepository={Boolean(preferredSource)}
      onGrantPendingChange={pending => {
        setGrantPending(pending)
        onGrantPendingChange?.(pending)
      }} />}
  </section>
}

function repositoryName(source?: Source) {
  const parsed = source && githubRepository(source)
  return parsed && `${parsed.owner}/${parsed.name}`
}

function asRepository(value?: string) {
  if (typeof value !== 'string') return
  if (repositoryName({ kind: 'git', location: `https://github.com/${value}.git` }) === value) return value
}

async function discover(path: string, connectionId: string, signal: AbortSignal, cursor?: string) {
  const result = await request<DiscoveryPage>(path, 'POST', { connectionId, kind: 'repositories', context: {}, cursor }, signal)
  if (result.hasMore && !result.nextCursor) throw new Error('Missing repository discovery cursor')
  const repositories = (result.items ?? []).flatMap(item => asRepository(item.config?.repository) ?? [])
  return { repositories: [...new Set(repositories)], hasMore: result.hasMore, cursor: result.hasMore ? result.nextCursor : undefined }
}

function permits(grant: IntegrationResource, purpose: string) {
  return Array.isArray(grant.config.purposes) && grant.config.purposes.includes(purpose)
}

function matchingGrant(resources: IntegrationResource[], account: Connection, repository: string, needsWrite: boolean) {
  const matches = resources.filter(grant => {
    const scopeMatches = Boolean(grant.ownerId) === (account.scope === 'personal')
    return grant.kind === 'repository' && grant.provider === 'github' && grant.connectionId === account.id && scopeMatches &&
      repositoryName(grant.source)?.toLowerCase() === repository.toLowerCase() &&
      permits(grant, checkout) && (!needsWrite || permits(grant, pullRequest))
  })
  return matches.find(grant => !needsWrite && !permits(grant, pullRequest)) ?? matches[0]
}

function matchingAccount(accounts: Connection[], resources: IntegrationResource[], repository: string, grantId?: string) {
  const currentGrant = grantId && resources.find(grant => grant.id === grantId)
  const bound = currentGrant && accounts.find(account => matchingGrant([currentGrant], account, repository, false))
  if (bound) return bound
  const candidates = accounts.filter(account => matchingGrant(resources, account, repository, false))
  if (candidates.length === 1) return candidates[0]
}

type AccountProps = Omit<Props, 'connections' | 'preferredSource'> & {
  account: Connection; preferredRepository?: string; suggestRepository: boolean
}

function AccountRepositories({ project, account, resources, preferredRepository, suggestRepository, preferPullRequest, onSelect, onGrantPendingChange }: AccountProps) {
  const discoveryPath = projectPath(project.id, '/integrations/discover')
  const resourcePath = projectPath(project.id, '/integrations/resources')
  const [list, setList] = useState<Awaited<ReturnType<typeof discover>>>()
  const [repositoryChoice, setRepositoryChoice] = useState<string>()
  const [listError, setListError] = useState<string>()
  const [refresh, setRefresh] = useState(0)
  const [loadingMore, setLoadingMore] = useState(false)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string>()
  const [used, setUsed] = useState<IntegrationResource>()
  const pagination = useRef<AbortController>(undefined)
  const confirmation = useRef<AbortController>(undefined)
  const repositories = list?.repositories ?? []
  const exact = preferredRepository && repositories.find(repository => repository.toLowerCase() === preferredRepository.toLowerCase())
  const suggested = exact ?? (suggestRepository && list?.hasMore === false && repositories.length === 1 ? repositories[0] : '')
  const selected = repositoryChoice === undefined ? suggested : repositories.find(repository => repository === repositoryChoice) ?? ''
  const grant = selected ? matchingGrant(used ? [...resources, used] : resources, account, selected, preferPullRequest) : undefined
  const canCreate = account.scope === 'personal' || project.role === 'owner'

  useEffect(() => {
    const controller = new AbortController()
    queueMicrotask(() => {
      if (controller.signal.aborted) return
      void discover(discoveryPath, account.id, controller.signal)
        .then(result => { if (!controller.signal.aborted) setList(result) })
        .catch(error => { if (!controller.signal.aborted) setListError(discoveryError(error)) })
    })
    return () => {
      controller.abort()
      pagination.current?.abort()
      confirmation.current?.abort()
    }
  }, [discoveryPath, account.id, refresh])

  async function loadMore() {
    if (!list?.cursor || pagination.current) return
    const controller = new AbortController()
    pagination.current = controller
    setLoadingMore(true)
    setListError(undefined)
    try {
      const next = await discover(discoveryPath, account.id, controller.signal, list.cursor)
      if (!controller.signal.aborted) setList({ ...next, repositories: [...new Set([...list.repositories, ...next.repositories])] })
    } catch (error) {
      if (!controller.signal.aborted) setListError(discoveryError(error))
    } finally {
      pagination.current = undefined
      setLoadingMore(false)
    }
  }

  async function confirm() {
    if (!selected || confirmation.current || (!grant && !canCreate)) return
    const controller = new AbortController()
    confirmation.current = controller
    setSaving(true)
    onGrantPendingChange?.(true)
    setSaveError(undefined)
    try {
      // Recheck after confirmation so a stale picker or a retry can reuse a grant saved elsewhere.
      const current = await request<IntegrationResource[]>(resourcePath, 'GET', undefined, controller.signal)
      let choice = matchingGrant(current, account, selected, preferPullRequest)
      if (controller.signal.aborted) return
      if (!choice) {
        if (!canCreate || grant) {
          setSaveError('Kayıtlı depo izni artık kullanılabilir değil. Depo seçeneklerini yeniden açın.')
          return
        }
        const purposes = preferPullRequest ? [checkout, pullRequest] : [checkout]
        choice = await request<IntegrationResource>(resourcePath, 'POST', {
          name: selected.slice(0, 120), kind: 'repository', provider: 'github', connectionId: account.id,
          config: { repository: selected, purposes },
        }, controller.signal)
      }
      if (controller.signal.aborted) return
      if (!matchingGrant([choice], account, selected, preferPullRequest)) {
        setSaveError('Depo izni seçilen hesap ve depoyla eşleşmiyor. Depo seçeneklerini yeniden açın.')
        return
      }
      setUsed(choice)
      onSelect(choice)
    } catch {
      if (!controller.signal.aborted) setSaveError('Depo izni kaydedilemedi. GitHub bağlantısını kontrol edip tekrar deneyin.')
    } finally {
      confirmation.current = undefined
      setSaving(false)
      onGrantPendingChange?.(false)
    }
  }

  const usesWrite = grant ? permits(grant, pullRequest) : preferPullRequest
  const permission = usesWrite ? 'Depo okuma ve çekme isteği yazma' : 'Depo okuma'
  return <>
    {!list && !listError && <Loading label="GitHub depoları yükleniyor…" />}
    {list && <>
      {list.repositories.length ? <label>GitHub deposu<select value={selected} disabled={saving} onChange={event => {
        setRepositoryChoice(event.target.value)
        setSaveError(undefined)
      }}>
        <option value="">Depo seçin</option>
        {list.repositories.map(repository => <option value={repository} key={repository}>{repository}</option>)}
      </select></label> : <p className="muted" role="status">{list.hasMore ? 'Bu sayfada listelenen depo yok.' : 'Bu hesapta listelenen depo yok.'}</p>}
      {list.cursor && <Button type="button" variant="outline" className="justify-self-start" disabled={loadingMore || saving}
        onClick={() => { void loadMore() }}>{loadingMore ? 'Depolar yükleniyor…' : 'Daha fazla depo göster'}</Button>}
    </>}
    <Feedback error={listError} />
    {listError && <button type="button" className="text-button justify-self-start" disabled={saving} onClick={() => {
      setList(undefined)
      setListError(undefined)
      setSaveError(undefined)
      setRefresh(previous => previous + 1)
    }}>Depoları yeniden listele</button>}
    {selected && <>
      <p className="muted">{permission} · {account.scope === 'project' ? 'Proje kapsamı' : 'Kişisel kapsam'}</p>
      {!grant && !canCreate ? <Feedback error="Proje kapsamlı depo iznini proje sahibi kaydedebilir." />
        : <Button type="button" variant="outline" className="justify-self-start" disabled={saving || Boolean(used && grant?.id === used.id)}
          onClick={() => { void confirm() }}>{saving ? 'İzin hazırlanıyor…' : grant ? 'Kayıtlı depo iznini kullan' : 'Depo izni oluştur ve seç'}</Button>}
    </>}
    <Feedback error={saveError} />
  </>
}

function discoveryError(error: unknown) {
  if (error instanceof ApiError && error.status === 409) return 'GitHub hesabının erişimini kontrol edip depoları yeniden listeleyin.'
  return 'GitHub depoları listelenemedi. Tekrar deneyin.'
}
