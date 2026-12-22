import type { Flow } from './api'

export function publishedGitHubIssueIntake(flow?: Flow) {
  const intake = flow?.githubIssueIntake
  return intake?.version === flow?.publishedVersion ? intake : undefined
}
