import { usesGitHubIssueTask } from '@/lib/workflow-source'
import type { Flow } from './api'
import { displayDate } from './api'
import { publishedGitHubIssueIntake } from './github-issue-intake'

export function GitHubIssueReadiness({ flow, id }: { flow: Flow; id?: string }) {
  const intake = publishedGitHubIssueIntake(flow)
  if (!intake) {
    if (flow.publishedVersion || !usesGitHubIssueTask(flow.graph.nodes)) return null
    return <span id={id}>GitHub Issue için önce akışı yayımlayın.</span>
  }

  return <span id={id}>
    {intake.repository ? <>
      {intake.triggerCount > 0 ? 'GitHub tetikleyicisi Studio’da kayıtlı' : 'GitHub tetikleyicisi eksik'} · {intake.repository}
      {intake.repositoryMismatch && <><br />Eski bir tetikleyici yayımlanan depoyla eşleşmiyor.</>}
      {intake.triggerCount > 0 && <><br /><GitHubLastEvent acceptedAt={intake.lastAcceptedAt} /></>}
    </> : 'Yayımlanan sürüm için bir GitHub deposu seçin.'}
  </span>
}

export function GitHubLastEvent({ acceptedAt }: { acceptedAt?: string }) {
  return <span>{acceptedAt
    ? <>Studio’nun kabul ettiği son GitHub olayı <time dateTime={acceptedAt}>{displayDate(acceptedAt)}</time></>
    : 'Henüz kabul edilen GitHub olayı yok.'}</span>
}
