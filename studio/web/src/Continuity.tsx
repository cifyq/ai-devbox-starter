import { projectPath } from './api'
import type { Project, RunSummary } from './api'
import { directPullRequest } from './run-result'
import { useResource } from './ui'

/**
 * The flow's newest succeeded run decides whether its work is still an unmerged Studio draft PR.
 * Receipts come from the run list, so no extra provider call is needed.
 */
export function leftDraftPullRequest(runs: RunSummary[] | undefined, flowId: string) {
  const latest = (runs ?? []).filter(run => run.flowId === flowId && run.status === 'succeeded')
    .sort((a, b) => b.createdAt.localeCompare(a.createdAt))[0]
  if (latest?.outcome?.pullRequestState !== 'draft') return undefined
  return directPullRequest(latest.outcome.pullRequestUrl)
}

/** Non-blocking: it never disables starting a run. A failed run list simply hides it. */
export function DraftPullRequestNote({ project, flowId }: { project: Project; flowId: string }) {
  const runs = useResource<RunSummary[]>(projectPath(project.id, '/runs'), flowId)
  const url = leftDraftPullRequest(runs.value, flowId)
  if (!url) return null
  return <p className="muted text-sm" role="status" data-testid="draft-pr-note">
    Son görev taslak çekme isteği olarak kaldı (<a href={url} target="_blank" rel="noreferrer" className="text-button">#{url.split('/').at(-1)}</a>).
    {' '}Studio içinde birleştirilmedi. Birleştirilmeden başlatılan yeni görev bu değişiklikleri görmez.
  </p>
}
