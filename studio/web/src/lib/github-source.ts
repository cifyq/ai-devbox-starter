import type { Source } from '../api'

export function githubRepository(source: Source) {
  if (source.kind !== 'git') return undefined
  let url: URL
  try {
    url = new URL(source.location)
  } catch {
    return undefined
  }
  if (url.origin !== 'https://github.com' || url.username || url.password || url.search || url.hash) return undefined
  const match = /^\/([A-Za-z0-9][A-Za-z0-9-]{0,38})\/([A-Za-z0-9_.-]{1,100}?)(?:\.git)?\/?$/i.exec(url.pathname)
  if (match && match[2] !== '.' && match[2] !== '..') return { owner: match[1], name: match[2] }
}

export function sameSource(left: Source, right: Source) {
  return left.kind === right.kind && left.location === right.location && (left.ref ?? '') === (right.ref ?? '') &&
    (left.repositoryGrantId ?? '') === (right.repositoryGrantId ?? '')
}

export type GitHubOwnerType = 'personal' | 'organization'
export type GitHubSourcePreference = { source: Source; connectionId: string | null }
export type GitHubAppStatus = { installUrl: string | null; canReset?: boolean }
export type GitHubAppStart = { action: string; manifest: Record<string, unknown> } | GitHubAppStatus
export type GitHubAppCompletion = { connectionId: string; repository: string; revision: string }

type GitHubAppReturn = { projectId: string } & (
  { kind: 'registration'; code: string | null; state: string | null } |
  { kind: 'installation'; state: string | null }
)

function githubUrl(value: string) {
  const url = URL.canParse(value) ? new URL(value) : undefined
  if (url?.origin === 'https://github.com' && !url.username && !url.password && !url.hash) return url
  throw new Error('GitHub bağlantı adresi doğrulanamadı.')
}

export function submitGitHubAppManifest(action: string, manifest: Record<string, unknown>, ownerType: GitHubOwnerType, owner: string) {
  const url = githubUrl(action)
  const path = ownerType === 'personal' ? '/settings/apps/new' : `/organizations/${owner}/settings/apps/new`
  const params = [...url.searchParams]
  if (url.pathname.toLowerCase() !== path.toLowerCase() || params.length !== 1 || !url.searchParams.get('state')) {
    throw new Error('GitHub uygulama kayıt adresi doğrulanamadı.')
  }
  const form = document.createElement('form')
  form.method = 'POST'
  form.action = url.href
  form.hidden = true
  const field = document.createElement('input')
  field.type = 'hidden'
  field.name = 'manifest'
  field.value = JSON.stringify(manifest)
  form.append(field)
  document.body.append(form)
  form.submit()
  form.remove()
}

export function githubAppInstallUrl(value: string) {
  const url = githubUrl(value)
  if (!/^\/apps\/[a-z0-9-]+\/installations\/new$/.test(url.pathname) || url.search) {
    throw new Error('GitHub uygulama yükleme adresi doğrulanamadı.')
  }
  return url
}

type InstallationAttempt = { userId: string; source: Source; state: string; started: number }
const attemptKey = (projectId: string) => `studio-github-install/${projectId}`
const attemptLifetime = 60 * 60 * 1000

export function openGitHubAppInstall(url: URL, projectId: string, userId: string, source: Source) {
  const destination = new URL(url)
  try {
    const state = Array.from(window.crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
    const attempt: InstallationAttempt = { userId, source, state, started: Date.now() }
    sessionStorage.setItem(attemptKey(projectId), JSON.stringify(attempt))
    destination.searchParams.set('state', state)
  } catch { /* Installation can still be completed explicitly when storage is unavailable. */ }
  window.location.assign(destination.href)
}

export function takeGitHubAppInstallation(projectId: string, userId: string, state: string | null): Source | undefined {
  if (!state) return
  const key = attemptKey(projectId)
  try {
    const saved = sessionStorage.getItem(key)
    if (!saved) return
    const attempt: InstallationAttempt = JSON.parse(saved)
    if (attempt.state !== state) return
    sessionStorage.removeItem(key)
    const age = Date.now() - attempt.started
    if (attempt.userId === userId && age >= 0 && age <= attemptLifetime && githubRepository(attempt.source)) return attempt.source
  } catch { /* An invalid or unavailable attempt requires explicit completion. */ }
}

export function captureGitHubAppReturn(): GitHubAppReturn | undefined {
  const { pathname, search } = window.location
  const match = /^\/github-app\/(return|installed)\/([^/]+)\/?$/.exec(pathname)
  if (!match) return
  const params = new URLSearchParams(search)
  // Keep the temporary registration code in memory and out of subsequent browser requests and history.
  window.history.replaceState(window.history.state, '', pathname)
  try {
    const projectId = decodeURIComponent(match[2])
    const state = params.get('state')
    return match[1] === 'return'
      ? { kind: 'registration', projectId, state, code: params.get('code') }
      : { kind: 'installation', projectId, state }
  } catch { return undefined }
}
