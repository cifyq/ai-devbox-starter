import type { AgentProfile } from './api'

export function profileRevisionKey(profile: AgentProfile) {
  return `${profile.id}@${profile.revision}`
}

export function readTestedAgents(projectId: string, userId: string): string[] {
  try {
    const stored: unknown = JSON.parse(sessionStorage.getItem(`studio-tested/${userId}/${projectId}`) ?? '[]')
    return Array.isArray(stored) ? stored.filter((id): id is string => typeof id === 'string') : []
  } catch { return [] }
}

export function rememberTestedAgents(projectId: string, userId: string, tested: string[]) {
  try { sessionStorage.setItem(`studio-tested/${userId}/${projectId}`, JSON.stringify(tested)) } catch { /* Optional storage */ }
}
