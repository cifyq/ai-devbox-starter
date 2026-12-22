import { useId, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { githubRepository } from '@/lib/github-source'
import { gitDeliveryProvider, sameGitRepository } from '@/lib/workflow-source'
import type { WorkflowRepositoryChoice } from '@/lib/workflow-source'
import type { Connection, Project, Source } from './api'
import { GitHubOAuthRepositoryChoices } from './GitHubOAuthRepositoryChoices'
import { GitHubRepositoryChoices, githubRepositoryAccounts } from './GitHubRepositoryPicker'
import type { IntegrationResource } from './LifecycleActions'
import { RepositoryGrantField, repositoryGrants, repositoryLabel } from './RepositoryGrants'

export function workflowSourceLabel(source: Source) {
  return repositoryLabel(source) || (source.repositoryGrantId ? 'Kayıtlı depo' : 'Boş proje')
}

export function workflowCheckoutGrants(resources: IntegrationResource[], issueTask: boolean) {
  return repositoryGrants(resources, 'checkout').filter(grant =>
    !issueTask || (!grant.ownerId && grant.source && githubRepository(grant.source)))
}

function workflowGitHubAccounts(connections: Connection[], issueTask: boolean) {
  const oauthAccounts = connections.filter(connection => connection.provider === 'github' && connection.authMode === 'oauth' && !connection.endpoint)
  const legacyAccounts = githubRepositoryAccounts(connections)
  const eligible = (connection: Connection) => !issueTask || connection.scope === 'project'
  const oauth = oauthAccounts.filter(eligible)
  const legacy = legacyAccounts.filter(eligible)
  const canBrowse = Boolean(oauth.length || legacy.length)
  const personalOnly = issueTask && !canBrowse && Boolean(oauthAccounts.length || legacyAccounts.length)
  return { oauth, legacy, personalOnly, showConnectionHint: !canBrowse && !personalOnly }
}

export function WorkflowRepositoryField({ project, repository, canEdit, onSelect, connections, issueTask, ...choices }: {
  project: Project; repository?: Source; canEdit: boolean
  onSelect: (choice?: WorkflowRepositoryChoice) => void
} & Options) {
  const [open, setOpen] = useState(false)
  const optionsId = useId()
  const hintId = useId()
  const button = useRef<HTMLButtonElement>(null)
  const effectiveSource = repository ?? project.source
  const { personalOnly, ...accountOptions } = workflowGitHubAccounts(connections, issueTask)
  const hasRepository = effectiveSource.repositoryGrantId || (issueTask ? githubRepository(effectiveSource) : gitDeliveryProvider(effectiveSource))
  function choose(choice?: WorkflowRepositoryChoice) {
    onSelect(choice && sameGitRepository(effectiveSource, choice.source)
      ? { ...choice, source: { ...choice.source, ref: effectiveSource.ref } }
      : choice)
    setOpen(false)
    button.current?.focus()
  }

  return <section className="stack-compact" aria-label="Akış deposu">
    <div className="button-row">
      <p className="muted wrap-anywhere"><strong>{workflowSourceLabel(effectiveSource)}</strong>
        {' · '}{repository ? 'Akışa özel depo' : 'Proje varsayılanı'}</p>
      {canEdit && <Button ref={button} variant="outline" type="button" aria-expanded={open} aria-controls={optionsId}
        aria-describedby={personalOnly ? hintId : undefined} onClick={() => setOpen(value => !value)}>
        {hasRepository ? 'Değiştir' : 'Depo seç'}</Button>}
    </div>
    {canEdit && personalOnly && <p id={hintId} className="muted">GitHub Issue ile otomatik başlayan akışlar proje kapsamlı bir GitHub bağlantısı gerektirir.
      Bu bağlantıyı Bağlantılar bölümünde ekleyebilirsiniz.</p>}
    {canEdit && <div id={optionsId} className={open ? 'stack-compact' : undefined} hidden={!open}>
      {open && <RepositoryOptions {...choices} {...accountOptions} project={project} repository={repository} issueTask={issueTask} onSelect={choose} />}
    </div>}
  </section>
}

type Options = {
  issueTask: boolean; connections: Connection[]; resources: IntegrationResource[]
  preferredConnectionId?: string
  onRef?: (ref?: string) => void
  onRepositoryGrant: (grant: IntegrationResource) => void
  preferPullRequest: boolean
}

function RepositoryOptions({ project, repository, issueTask, oauth, legacy, showConnectionHint, resources, onSelect, onRef, onRepositoryGrant,
  preferPullRequest, preferredConnectionId }: Omit<Options, 'connections'> & {
  project: Project; repository?: Source; onSelect: (choice?: WorkflowRepositoryChoice) => void
  oauth: Connection[]; legacy: Connection[]; showConnectionHint: boolean
}) {
  const [address, setAddress] = useState(repository?.repositoryGrantId ? '' : repository?.location ?? '')
  const source = { kind: 'git' as const, location: address.trim() }
  const valid = issueTask ? githubRepository(source) : gitDeliveryProvider(source)
  const preferredSource = repository ?? project.source
  const legacyChoices = legacy.length > 0 && <GitHubRepositoryChoices project={project} connections={legacy}
    preferredSource={preferredSource} preferredConnectionId={preferredConnectionId} onSelect={(source, connection) => onSelect({ source, connection })} />
  return <>
    {oauth.length > 0 && <GitHubOAuthRepositoryChoices project={project} connections={oauth} resources={resources}
      preferredSource={preferredSource} preferPullRequest={preferPullRequest}
      onSelect={grant => {
        if (!grant.source) return
        onRepositoryGrant(grant)
        onSelect({ source: { ...grant.source, repositoryGrantId: grant.id }, grant })
      }} />}
    {showConnectionHint && <p className="muted">{issueTask
      ? 'Listeden depo seçmek için Bağlantılar bölümünde GitHub’da proje kapsamında oturum açın.'
      : 'Listeden depo seçmek için Bağlantılar bölümünde GitHub’da oturum açın.'}</p>}
    <RepositoryGrantField label="Depo okuma izni" grants={workflowCheckoutGrants(resources, issueTask)}
      value={repository?.repositoryGrantId} empty="Depo izni seçin"
      onChange={grant => { if (grant?.source) onSelect({ source: { ...grant.source, repositoryGrantId: grant.id } }) }} />
    {legacyChoices && (oauth.length > 0
      ? <details><summary>GitHub anahtarı veya salt okunur uygulama kullan</summary>
        {legacyChoices}
      </details>
      : legacyChoices)}
    <details><summary>{issueTask ? 'GitHub adresi gir' : 'GitHub veya Azure DevOps adresi gir'}</summary>
      <div className="stack-compact mt-2">
        <label>Akışın HTTPS depo adresi<input type="url" value={address} onChange={event => setAddress(event.target.value)} /></label>
        <Button type="button" variant="outline" className="justify-self-start" disabled={!valid}
          onClick={() => { if (valid) onSelect({ source }) }}>Bu adresi kullan</Button>
      </div>
    </details>
    {repository && <>
      {onRef && <label>Akışın dalı, etiketi veya commit’i<input value={repository.ref ?? ''} placeholder="Varsayılan dal"
        onChange={event => onRef(event.target.value || undefined)} /></label>}
      <button type="button" className="text-button justify-self-start" onClick={() => onSelect()}>Proje kaynağını kullan</button>
    </>}
  </>
}
