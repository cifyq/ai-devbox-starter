import { gitDeliveryProvider } from '@/lib/workflow-source'
import { githubRepository } from '@/lib/github-source'
import type { NativeAgent, Source } from './api'
import { githubIssueTemplateId, jiraDeliveries, type JiraDelivery, jiraTaskTemplateId, manualTaskTemplateId, templates } from './catalog'

export type FlowRepositoryDraft = { source: Source; connectionId?: string }
export type FlowDraft = {
  template: string
  name: string
  linked?: FlowRepositoryDraft
  inheritedRepository?: string
  targetBranch?: string
  coderId?: string
  manualAgent?: NativeAgent
  manualDelivery?: 'diff' | 'draft-pr' | 'merge-pr'
  jiraDelivery?: JiraDelivery
  jiraResourceId?: string
  deliveryId: string
  writeGrantId: string
  /** The open step of the creation dialog, so returning from another page resumes there. */
  step?: string
}

const lifetime = 60 * 60 * 1000
const templateIds = new Set([manualTaskTemplateId, githubIssueTemplateId, 'sample', 'weather', 'lifecycle', jiraTaskTemplateId, ...Object.keys(templates)])
const userPrefix = (userId: string) => `studio-flow-draft/v1/${encodeURIComponent(userId)}/`
const storageKey = (userId: string, projectId: string) => userPrefix(userId) + encodeURIComponent(projectId)

function object(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function field(value: unknown, length: number) {
  return typeof value === 'string' && value.length <= length && !/[\x00-\x1f\x7f]/.test(value) ? value : undefined
}

function id(value: unknown) {
  return value === '' || (typeof value === 'string' && /^[a-z\d_.-]{1,128}$/i.test(value)) ? value : undefined
}

export function draftRepositoryIdentity(source?: Source) {
  if (!source) return undefined
  const github = githubRepository(source)
  if (github) return `https://github.com/${github.owner}/${github.name}.git`.toLowerCase()
  if (gitDeliveryProvider(source) === 'azure-devops') {
    try {
      const url = new URL(source.location)
      const parts = url.pathname.split('/').filter(Boolean)
      const identity = parts.map(part => encodeURIComponent(decodeURIComponent(part).toLowerCase())).join('/')
      return `${url.origin}/${identity}`
    } catch { /* An invalid repository cannot retain delivery settings. */ }
  }
}

function resetDelivery(draft: FlowDraft): FlowDraft {
  return { ...draft, targetBranch: undefined, manualDelivery: undefined, deliveryId: '', writeGrantId: '' }
}

export function reconcileFlowDraft(draft: FlowDraft, projectSource: Source) {
  if (draft.linked) return draft
  const inheritedRepository = draftRepositoryIdentity(projectSource)
  return draft.inheritedRepository === inheritedRepository ? draft : { ...resetDelivery(draft), inheritedRepository }
}

function safeDraft(value: unknown): FlowDraft | undefined {
  const saved = object(value)
  const template = typeof saved.template === 'string' && templateIds.has(saved.template) ? saved.template : undefined
  const name = field(saved.name, 120)
  if (!template || name === undefined) return undefined

  const linked = object(saved.linked)
  const repository = object(linked.source)
  const location = field(repository.location, 2048)
  const grantId = id(repository.repositoryGrantId)
  const connectionId = id(linked.connectionId)
  const source: Source | undefined = repository.kind === 'git' && location ? {
    kind: 'git', location, ref: field(repository.ref, 256), repositoryGrantId: grantId,
  } : undefined
  const manualAgent = saved.manualAgent
  const manualDelivery = saved.manualDelivery
  const repositoryIdentity = field(saved.inheritedRepository, 2048)
  const inheritedRepository = repositoryIdentity && draftRepositoryIdentity({ kind: 'git', location: repositoryIdentity })
  const validBindingIds = (repository.repositoryGrantId === undefined || grantId) && (linked.connectionId === undefined || connectionId)
  const linkedRepository = source && gitDeliveryProvider(source) && validBindingIds ? { source, connectionId } : undefined

  const draft: FlowDraft = {
    template, name, inheritedRepository, linked: linkedRepository,
    targetBranch: field(saved.targetBranch, 256), coderId: id(saved.coderId),
    manualAgent: manualAgent === 'codex' || manualAgent === 'claude' || manualAgent === 'copilot' ? manualAgent : undefined,
    manualDelivery: manualDelivery === 'diff' || manualDelivery === 'draft-pr' || manualDelivery === 'merge-pr' ? manualDelivery : undefined,
    jiraDelivery: typeof saved.jiraDelivery === 'string' && Object.hasOwn(jiraDeliveries, saved.jiraDelivery) ? saved.jiraDelivery as JiraDelivery : undefined,
    jiraResourceId: id(saved.jiraResourceId) || undefined,
    deliveryId: id(saved.deliveryId) ?? '', writeGrantId: id(saved.writeGrantId) ?? '', step: id(saved.step),
  }
  return saved.linked !== undefined && !linkedRepository ? resetDelivery(draft) : draft
}

export function saveFlowDraft(userId: string, projectId: string, formId: string, value: FlowDraft) {
  const draft = safeDraft(value)
  if (!draft) return
  try { sessionStorage.setItem(storageKey(userId, projectId), JSON.stringify({ formId, savedAt: Date.now(), draft })) }
  catch { /* The same-page return still works when storage is unavailable. */ }
}

export function readFlowDraft(userId: string, projectId: string) {
  try {
    const raw = sessionStorage.getItem(storageKey(userId, projectId))
    if (!raw) return undefined
    const { formId, savedAt, draft: stored } = object(JSON.parse(raw))
    const age = typeof savedAt === 'number' ? Date.now() - savedAt : NaN
    if (typeof formId === 'string' && /^\d{1,10}-\d{1,10}$/.test(formId) && age >= 0 && age <= lifetime) {
      const draft = safeDraft(stored)
      if (draft) return { formId, draft }
    }
    clearFlowDraft(userId, projectId)
  } catch { /* Invalid or unavailable storage leaves the form closed. */ }
}

export function clearFlowDraft(userId: string, projectId: string, formId?: string) {
  try {
    const key = storageKey(userId, projectId)
    if (formId) {
      const current = sessionStorage.getItem(key)
      if (!current || object(JSON.parse(current)).formId !== formId) return
    }
    sessionStorage.removeItem(key)
  } catch { /* Storage is optional. */ }
}

export function clearFlowDrafts(userId: string) {
  try {
    for (let index = sessionStorage.length - 1; index >= 0; index--) {
      const key = sessionStorage.key(index)
      if (key?.startsWith(userPrefix(userId))) sessionStorage.removeItem(key)
    }
  } catch { /* Storage is optional. */ }
}

export type AnswerDraft = { optionId?: string; text: string; requestId?: string; gateToken?: string }

const answerKey = (userId: string, runId: string, nodeId: string, round: number) =>
  `${userPrefix(userId)}answer/${encodeURIComponent(`${runId}:${nodeId}:${round}`)}`

/** The owner's unsent answer survives a reload. It is keyed by run, node and round, so a new question starts empty. */
export function readAnswerDraft(userId: string, runId: string, nodeId: string, round: number): AnswerDraft | undefined {
  try {
    const raw = sessionStorage.getItem(answerKey(userId, runId, nodeId, round))
    if (!raw) return undefined
    const saved = object(JSON.parse(raw))
    const age = typeof saved.savedAt === 'number' ? Date.now() - saved.savedAt : NaN
    const text = typeof saved.text === 'string' && saved.text.length <= 2000 && !/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(saved.text) ? saved.text : undefined
    if (text === undefined || !(age >= 0 && age <= lifetime)) return undefined
    const optionId = typeof saved.optionId === 'string' && /^[a-z0-9][a-z0-9-]{0,31}$/.test(saved.optionId) ? saved.optionId : undefined
    const requestId = typeof saved.requestId === 'string' && /^[0-9a-f-]{36}$/i.test(saved.requestId) ? saved.requestId : undefined
    return { optionId, text, requestId, gateToken: id(saved.gateToken) || undefined }
  } catch { return undefined }
}

export function saveAnswerDraft(userId: string, runId: string, nodeId: string, round: number, draft: AnswerDraft) {
  try { sessionStorage.setItem(answerKey(userId, runId, nodeId, round), JSON.stringify({ ...draft, savedAt: Date.now() })) }
  catch { /* Storage is optional. */ }
}

export function clearAnswerDraft(userId: string, runId: string, nodeId: string, round: number) {
  try { sessionStorage.removeItem(answerKey(userId, runId, nodeId, round)) } catch { /* Storage is optional. */ }
}

const lastTaskFlowKey = (userId: string, projectId: string) =>
  `studio-task-flow/v1/${encodeURIComponent(userId)}/${encodeURIComponent(projectId)}`

/** The task flow this user last ran in this project. It is only a preference; the caller checks it is still available. */
export function readLastTaskFlow(userId: string, projectId: string) {
  try { return localStorage.getItem(lastTaskFlowKey(userId, projectId)) || undefined }
  catch { return undefined }
}

export function saveLastTaskFlow(userId: string, projectId: string, flowId: string) {
  try { localStorage.setItem(lastTaskFlowKey(userId, projectId), flowId) }
  catch { /* Storage is optional. */ }
}
