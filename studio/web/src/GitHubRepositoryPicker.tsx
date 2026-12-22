import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { githubRepository, sameSource } from '@/lib/github-source'
import type { GitHubSourcePreference } from '@/lib/github-source'
import { sameGitRepository } from '@/lib/workflow-source'
import { projectPath } from './api'
import type { Connection, Project, Source } from './api'
import { Feedback, Loading, useResource } from './ui'

type Repository = { fullName: string; defaultBranch: string }
type RepositoryPage = { repositories: Repository[]; hasMore: boolean }

function sourceFor(fullName: string): Source | undefined {
  const source: Source = { kind: 'git', location: `https://github.com/${fullName}.git` }
  const repository = githubRepository(source)
  if (repository && `${repository.owner}/${repository.name}` === fullName) return source
}

type PickerProps = {
  project: Project
  connections: Connection[]
  onSelect: (source: Source, connection: Connection) => void
}

type ChoicesProps = PickerProps & { preferredSource?: Source; preferredConnectionId?: string }

export function GitHubRepositoryPicker(props: PickerProps) {
  const [open, setOpen] = useState(false)
  return <details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>GitHub deposu seç</summary>
    {open && <GitHubRepositoryChoices {...props} />}
  </details>
}

export function githubRepositoryAccounts(connections: Connection[]) {
  return connections.filter(connection => connection.provider === 'github' &&
    (connection.authMode === 'key' || connection.authMode === 'github_app') && !connection.endpoint)
}

export function GitHubRepositoryChoices({ project, connections, onSelect, preferredSource, preferredConnectionId }: ChoicesProps) {
  const [accountId, setAccountId] = useState<string>()
  const accounts = githubRepositoryAccounts(connections)
  const preferredAccount = accounts.find(connection => connection.id === preferredConnectionId)
  const useProjectPreference = !preferredSource || sameGitRepository(preferredSource, project.source)
  const preference = useResource<GitHubSourcePreference>(accounts.length > 1 && githubRepository(project.source) && useProjectPreference && !preferredAccount
    ? projectPath(project.id, '/github-source') : null)
  const savedId = preference.value && sameSource(preference.value.source, project.source) ? preference.value.connectionId : undefined
  const defaultAccount = preferredAccount ?? accounts.find(connection => connection.id === savedId) ?? (accounts.length === 1 ? accounts[0] : undefined)
  const account = accountId === undefined ? defaultAccount : accounts.find(connection => connection.id === accountId)
  const repo = preferredSource && githubRepository(preferredSource)
  const preferredRepository = repo && `${repo.owner}/${repo.name}`.toLowerCase()
  if (!accounts.length) return <p className="muted">Bağlantılar bölümünde bir GitHub depo erişim anahtarı kaydedin.</p>
  return <div className="stack-compact mt-2">
    <label>GitHub depo bağlantısı<select value={account?.id ?? ''} onChange={event => setAccountId(event.target.value)}>
      <option value="">Bağlantı seçin</option>
      {accounts.map(item => <option key={item.id} value={item.id}>
        {item.name} ({item.scope === 'project' ? 'Proje' : 'Kişisel'}{item.authMode === 'github_app' ? ' · Salt okunur uygulama' : ''})
      </option>)}
    </select></label>
    {account && <RepositoryPages key={`${project.id}:${account.id}`} projectId={project.id} connection={account}
      preferredRepository={preferredRepository} onSelect={source => onSelect(source, account)} />}
  </div>
}

function RepositoryPages({ projectId, connection, preferredRepository, onSelect }: {
  projectId: string; connection: Connection; preferredRepository?: string; onSelect: (source: Source) => void
}) {
  const [page, setPage] = useState(1)
  const [choices, setChoices] = useState<Record<number, string>>({})
  const query = new URLSearchParams({ connectionId: connection.id, page: String(page) })
  const repositories = useResource<RepositoryPage>(projectPath(projectId, `/github-repositories?${query}`))
  const options = repositories.value?.repositories.filter(repository => sourceFor(repository.fullName)) ?? []
  const exact = preferredRepository && options.find(option => option.fullName.toLowerCase() === preferredRepository)
  const sole = page === 1 && repositories.value?.hasMore === false && options.length === 1 ? options[0] : undefined
  const selected = Object.keys(choices).length ? options.find(option => option.fullName === choices[page]) : exact || sole
  const source = selected && sourceFor(selected.fullName)
  return <>
    {repositories.pending && <Loading />}
    <Feedback error={repositories.error} />
    {repositories.error && <Button type="button" variant="outline" onClick={repositories.reload}>Yeniden dene</Button>}
    {repositories.value && !repositories.pending && <>
      {options.length ? <label>GitHub deposu<select value={selected?.fullName ?? ''} onChange={event => {
        const name = event.target.value
        setChoices(previous => ({ ...previous, [page]: name }))
      }}>
        <option value="">Depo seçin</option>
        {options.map(repository => <option key={repository.fullName} value={repository.fullName}>{repository.fullName}</option>)}
      </select></label> : <p className="muted">Bu sayfada erişilebilir depo yok.</p>}
      {selected?.defaultBranch && <p className="muted text-sm">Varsayılan dal <strong>{selected.defaultBranch}</strong></p>}
      <div className="button-row">
        <Button type="button" variant="outline" disabled={!source} onClick={() => { if (source) onSelect(source) }}>Bu depoyu kullan</Button>
        {page > 1 && <Button type="button" variant="ghost" onClick={() => setPage(page - 1)}>Önceki sayfa</Button>}
        {repositories.value.hasMore && <Button type="button" variant="ghost" onClick={() => setPage(page + 1)}>Sonraki sayfa</Button>}
      </div>
    </>}
  </>
}
