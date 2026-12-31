import { lazy, Suspense, useCallback, useEffect, useEffectEvent, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import {
  Activity, ArrowLeft, Cable, ChevronDown, ChevronRight, CircleHelp, FolderGit2, GitGraph,
  LogOut, Menu, Plus, Radio, Settings2, Sparkles, UserPlus, X,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { githubRepository } from '@/lib/github-source'
import { gitDeliveryProvider, repositoryAlias, sameGitRepository, workflowCheckout, workflowRepository } from '@/lib/workflow-source'
import type { WorkflowRepositoryChoice } from '@/lib/workflow-source'
import type { AgentProfile, Bindings, Connection, Flow, Graph, JiraIssuePreview, NativeAgent, Project, Source, User } from './api'
import { ApiError, message, projectPath, request } from './api'
import { AgentProfiles } from './AgentProfiles'
import { Auth } from './Auth'
import { githubIssueName, githubIssueTemplate, githubIssueTemplateId, isJiraTaskGraph, jiraDeliveries, jiraDeployAutomatic, jiraDeployAvailable, jiraDeployChoiceNote, jiraGraphResource, jiraDeployNote, jiraEffectiveDelivery, type JiraDelivery, jiraTaskDetail, jiraTaskGraph, jiraTaskName, jiraTaskNoActionsNote, jiraTaskNoResourceNote, jiraTaskResources, jiraWriteBackAvailable, jiraTaskStatusWarning, jiraTaskTemplateId, lifecycleDetail, lifecycleGraph, lifecycleName,
  manualTaskName, manualTaskTemplate, manualTaskTemplateId, providerNames, pullRequestConnection, pullRequestTarget,
  sampleDetail, sampleGraph, sampleName, sourceNames, templates, weatherTemplate } from './catalog'
import type { ConnectionDefaultsValue } from './ConnectionDefaults'
import type { FlowDraft } from './form-drafts'
import { clearFlowDraft, clearFlowDrafts, draftRepositoryIdentity, readFlowDraft, readLastTaskFlow, reconcileFlowDraft, saveFlowDraft, saveLastTaskFlow } from './form-drafts'
import { GitHubAppReturn } from './GitHubAppReturn'
import type { GitHubReturn } from './GitHubAppReturn'
import { GitHubConnectionSetupReturn } from './GitHubConnectionSetup'
import type { GitHubConnectionReturn } from './GitHubConnectionSetup'
import type { ActionCatalog, IntegrationResource, LifecycleAction } from './LifecycleActions'
import { ProjectSettings } from './ProjectSettings'
import { defaultWriteGrant, RepositoryGrantField, repositoryGrants } from './RepositoryGrants'
import { RunDetail, RunList, StartRun, staleLaunchMessage } from './Runs'
import type { StartRunDraft } from './Runs'
import { describeRun } from './run-setup'
import type { PublishedLaunchFlow } from './run-setup'
import { AgentCatalog, Connections, InviteDialog, ProjectDialog, Triggers } from './Settings'
import { FirstRunSetup, ProjectSetup } from './Setup'
import { DeliveryChoice, deliveryModeLabels } from './DeliveryChoice'
import { isManualTask, TaskComposer } from './TaskComposer'
import type { TaskChange } from './TaskComposer'
import { DraftPullRequestNote } from './Continuity'
import { normalizeJiraKey } from './JiraIntake'
import type { JiraIntakeState } from './JiraIntake'
import { ThemeToggle } from './Theme'
import { profileRevisionKey, readTestedAgents, rememberTestedAgents } from './profileState'
import { Brand, CompactSelectValue, Empty, Feedback, Loading, Modal, PageTitle, useAction, useResource } from './ui'
import { WorkflowLibrary } from './Workspace'
import { WorkflowRepositoryField, workflowCheckoutGrants, workflowSourceLabel } from './WorkflowRepositoryField'
import './shell.css'
import { StepForm } from './StepForm'

const Editor = lazy(async () => ({ default: (await import('./Editor')).Editor }))
const GenerateFlowDialog = lazy(async () => ({ default: (await import('./GenerateFlow')).GenerateFlowDialog }))
const IntegrationResources = lazy(async () => ({ default: (await import('./IntegrationResources')).IntegrationResources }))

const workspaceViews = [
  { id: 'flows', title: 'Akışlar', icon: GitGraph },
  { id: 'agents', title: 'Ajanlarım', icon: Sparkles },
  { id: 'runs', title: 'Çalıştırmalar', icon: Activity },
] as const
const managementViews = [
  { id: 'triggers', title: 'Tetikleyiciler', icon: Radio },
  { id: 'connections', title: 'Bağlantılar', icon: Cable },
  { id: 'resources', title: 'Proje kaynakları', icon: FolderGit2 },
  { id: 'settings', title: 'Proje ayarları', icon: Settings2 },
] as const
const views = [...workspaceViews, ...managementViews]
type View = typeof views[number]['id'] | 'catalog'
type SettingsSection = 'source' | 'github'
type Route = { project?: string; view: View; flow?: string; run?: string; settings?: SettingsSection; connect?: 'github'; form?: string; returnTo?: string }
type Navigate = (route: Route, replace?: boolean) => boolean

function settingsSection(value?: string | null): SettingsSection | undefined {
  return value === 'source' || value === 'github' ? value : undefined
}

function getRoute(): Route {
  const value = new URLSearchParams(window.location.search)
  const view = value.get('view') === 'catalog' ? 'catalog' : views.find(candidate => candidate.id === value.get('view'))?.id ?? 'flows'
  return { project: value.get('project') ?? undefined, view, flow: value.get('flow') ?? undefined, run: value.get('run') ?? undefined,
    settings: view === 'settings' ? settingsSection(value.get('settings')) : undefined,
    connect: view === 'connections' && value.get('connect') === 'github' ? 'github' : undefined,
    form: value.get('form') ?? undefined, returnTo: value.get('returnTo') ?? undefined }
}

function routeLink(route: Route) {
  const params = new URLSearchParams()
  if (route.project) params.set('project', route.project)
  if (route.view !== 'flows') params.set('view', route.view)
  if (route.flow) params.set('flow', route.flow)
  if (route.run) params.set('run', route.run)
  if (route.settings) params.set('settings', route.settings)
  if (route.connect) params.set('connect', route.connect)
  if (route.form) params.set('form', route.form)
  if (route.returnTo) params.set('returnTo', route.returnTo)
  return `${window.location.pathname}${params.size ? `?${params}` : ''}`
}

function workspaceLocation(route: Route) {
  return routeLink({ ...route, form: undefined, returnTo: undefined })
}

const historyPosition = 'studioPosition'
const currentLocation = () => window.location.pathname + window.location.search + window.location.hash

function setHistoryPosition(position: number, replace: boolean, href = currentLocation()) {
  const state = { ...window.history.state, [historyPosition]: position }
  if (replace) window.history.replaceState(state, '', href)
  else window.history.pushState(state, '', href)
}

function useStudioNavigation() {
  const [route, setRoute] = useState(getRoute)
  const current = useRef({ position: 0, href: currentLocation(), route: routeLink(route), workspace: workspaceLocation(route) })
  const draftDirty = useRef(false)
  const onDirtyChange = useCallback((dirty: boolean) => { draftDirty.current = dirty }, [])
  const confirmLeave = useCallback(() => !draftDirty.current ||
    window.confirm('Kaydedilmemiş değişiklikleriniz var. Düzenleyiciden çıkıp değişiklikleri silmek istiyor musunuz?'), [])

  useEffect(() => {
    const saved = window.history.state?.[historyPosition]
    const position = typeof saved === 'number' ? saved : 0
    setHistoryPosition(position, true)
    const initial = getRoute()
    current.current = { position, href: currentLocation(), route: routeLink(initial), workspace: workspaceLocation(initial) }

    function onHistoryChange() {
      const next = getRoute()
      const href = currentLocation()
      const target = routeLink(next)
      const workspace = workspaceLocation(next)
      const previous = current.current
      const destination = window.history.state?.[historyPosition]
      const tracked = typeof destination === 'number'
      if (previous.workspace !== workspace && !confirmLeave()) {
        if (tracked && previous.position !== destination) window.history.go(previous.position - destination)
        else setHistoryPosition(previous.position, false, previous.href)
        return
      }
      const position = tracked ? destination : previous.position + 1
      if (!tracked) setHistoryPosition(position, true)
      current.current = { position, href, route: target, workspace }
      if (previous.route !== target) setRoute(next)
    }

    function onHashChange() {
      if (current.current.route === routeLink(getRoute())) onHistoryChange()
    }

    window.addEventListener('popstate', onHistoryChange)
    // A hash-only change leaves the editor mounted but can add a history entry.
    window.addEventListener('hashchange', onHashChange)
    return () => {
      window.removeEventListener('popstate', onHistoryChange)
      window.removeEventListener('hashchange', onHashChange)
    }
  }, [confirmLeave])

  const navigate: Navigate = (next, replace = false) => {
    const href = routeLink(next)
    if (current.current.route === href) return true
    const workspace = workspaceLocation(next)
    if (current.current.workspace !== workspace && !confirmLeave()) return false
    const position = current.current.position + (replace ? 0 : 1)
    setHistoryPosition(position, replace, href)
    const moved = current.current.workspace !== workspace
    current.current = { position, href, route: href, workspace }
    setRoute(next)
    if (moved) window.scrollTo({ top: 0 })
    return true
  }

  return { route, navigate, confirmLeave, onDirtyChange }
}

function WorkspaceNav({ items, label, management, route, project, onNavigate }: {
  items: ReadonlyArray<typeof views[number]>
  label: string
  management?: boolean
  route: Route
  project: Project
  onNavigate: (route: Route) => void
}) {
  return <nav className="studio-shell-nav" aria-label={label}>
    {management && <p className="studio-shell-nav-label">{label}</p>}
    {items.map(view => {
      const next: Route = { project: project.id, view: view.id }
      const active = view.id === route.view || (view.id === 'agents' && route.view === 'catalog')
      return <Button asChild key={view.id} variant="ghost" size="sm" className="studio-shell-link">
        <a aria-label={view.title} title={view.title} data-active={active}
          aria-current={view.id === route.view ? 'page' : undefined} href={routeLink(next)} onClick={event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
            event.preventDefault()
            onNavigate(next)
          }}>
          <view.icon size={18} aria-hidden="true" /><span>{view.title}</span>
        </a>
      </Button>
    })}
  </nav>
}

export default function App({ githubReturn, githubConnectionReturn }: {
  githubReturn?: GitHubReturn; githubConnectionReturn?: GitHubConnectionReturn
}) {
  const [session, setSession] = useState<{ user?: User; error?: string }>()
  useEffect(() => {
    const controller = new AbortController()
    request<User>('/api/auth/me', 'GET', undefined, controller.signal)
      .then(user => setSession({ user }))
      .catch(error => {
        if (controller.signal.aborted) return
        setSession(error instanceof ApiError && error.status === 401 ? {} : { error: message(error) })
      })
    return () => controller.abort()
  }, [])

  if (!session) return <main className="launch"><Brand /><Loading /></main>
  if (!session.user) return <Auth serverError={session.error} onLogin={user => setSession({ user })} />
  if (githubConnectionReturn) return <GitHubConnectionSetupReturn callback={githubConnectionReturn} userId={session.user.id} />
  if (githubReturn) return <GitHubAppReturn callback={githubReturn} userId={session.user.id} />
  return <Studio user={session.user} onLogout={() => setSession({})} />
}

function Studio({ user, onLogout }: { user: User; onLogout: () => void }) {
  const { route, navigate, confirmLeave, onDirtyChange } = useStudioNavigation()
  const [showProject, setShowProject] = useState(false)
  const [showInvite, setShowInvite] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  const [newProject, setNewProject] = useState<Project>()
  const projects = useResource<Project[]>('/api/projects')
  const action = useAction()

  const selected = projects.value?.find(project => project.id === route.project) ?? (!route.project ? projects.value?.[0] : undefined)
  const project = newProject && (newProject.id === route.project || newProject.id === selected?.id) ? newProject : selected
  const viewName = route.view === 'catalog' ? 'Ajan kataloğu' : views.find(view => view.id === route.view)?.title
  const focusEditor = Boolean(project && route.view === 'flows' && route.flow)

  function navigateFromRail(next: Route) {
    const management = managementViews.some(view => view.id === next.view)
    if (!navigate(management && (!route.project || next.project === route.project) ? { ...next, returnTo: route.returnTo } : next)) return
    if (menuOpen && management) {
      document.getElementById('studio-content')?.focus({ preventScroll: true })
    }
    setMenuOpen(false)
  }

  return <div className={`studio-shell${focusEditor ? ' studio-shell-focus' : ''}`}>
    <a className="skip-link" href="#studio-content">İçeriğe geç</a>
    <aside className="studio-shell-sidebar" aria-label="Studio">
      <div className="studio-shell-brand"><Brand /></div>
      <div className="studio-shell-project">
        <span className="studio-shell-project-icon"><FolderGit2 size={17} aria-hidden="true" /></span>
        <label className="sr-only" htmlFor="project-choice">Proje</label>
        <select id="project-choice" title={project?.name ?? 'Proje seçin'} value={project?.id ?? ''} onChange={event => navigateFromRail({ project: event.target.value || undefined, view: 'flows' })}>
          <CompactSelectValue>{project?.name ?? 'Proje seçin'}</CompactSelectValue>
          {!project && <option value="">Proje seçin</option>}
          {project && !projects.value?.some(item => item.id === project.id) && <option value={project.id}>{project.name}</option>}
          {projects.value?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
        <ChevronDown className="studio-shell-project-chevron" size={14} aria-hidden="true" />
        {user.isAdmin && !!projects.value?.length && <Button type="button" variant="ghost" size="icon-sm" className="studio-shell-add-project" title="Proje oluştur" aria-label="Proje oluştur" onClick={() => setShowProject(true)}><Plus aria-hidden="true" /></Button>}
      </div>
      <Button type="button" variant="ghost" size="icon-lg" className="studio-shell-menu-toggle"
        aria-label={menuOpen ? 'Menüyü kapat' : 'Menüyü aç'} aria-controls="workspace-secondary" aria-expanded={menuOpen}
        onClick={() => setMenuOpen(open => !open)}>
        {menuOpen ? <X aria-hidden="true" /> : <Menu aria-hidden="true" />}
      </Button>
      {project && <WorkspaceNav items={workspaceViews} label="Çalışma alanı" route={route} project={project} onNavigate={navigateFromRail} />}
      <div id="workspace-secondary" className={`studio-shell-secondary${menuOpen ? ' expanded' : ''}`}>
        {project && <WorkspaceNav items={managementViews} label="Yönetim" management route={route} project={project} onNavigate={navigateFromRail} />}
        <footer className="studio-shell-footer">
          {user.isAdmin && <Button type="button" title="Ekip üyesi davet et" aria-label="Ekip üyesi davet et" variant="ghost" className="studio-shell-invite"
            onClick={() => setShowInvite(true)}><UserPlus aria-hidden="true" /><span>Ekip üyesi davet et</span></Button>}
          <div className="studio-shell-account">
            <span className="studio-shell-avatar" aria-hidden="true">{user.username.charAt(0).toLocaleUpperCase('tr-TR')}</span>
            <div className="studio-shell-account-name"><strong title={user.username}>{user.username}</strong><small>{user.isAdmin ? 'Yönetici' : 'Ekip üyesi'}</small></div>
            <ThemeToggle />
            <Button type="button" title="Oturumu kapat" aria-label="Oturumu kapat" variant="ghost" size="icon-sm" disabled={action.busy} onClick={() => {
              if (!confirmLeave()) return
              void action.act(async () => {
                await request('/api/auth/logout', 'POST')
                clearFlowDrafts(user.id)
                window.history.replaceState(null, '', window.location.pathname)
                onLogout()
              })
            }}><LogOut aria-hidden="true" /></Button>
          </div>
        </footer>
      </div>
    </aside>
    <main className="studio-main" id="studio-content" tabIndex={-1}>
      {!focusEditor && <div className="studio-shell-context">
        <div className="studio-shell-crumb" aria-label="Konum">
          {project && <><FolderGit2 size={15} aria-hidden="true" /><span title={project.name}>{project.name}</span><ChevronRight size={13} aria-hidden="true" /></>}
          <strong>{project || route.view === 'catalog' ? viewName : 'Projeler'}</strong>
        </div>
        {project && <span className="studio-shell-source">{sourceNames[project.source.kind]}</span>}
      </div>}
      <Feedback error={action.error} />
      <Feedback error={projects.error} onRetry={projects.reload} retrying={projects.pending} />
      {route.view === 'catalog' ? <AgentCatalog onBack={project ? () => navigate({ project: project.id, view: 'agents' }) : undefined} />
        : project ? <ProjectWorkspace key={`${user.id}/${project.id}`} project={project} user={user} route={route} navigate={navigate} onProject={setNewProject} onDirtyChange={onDirtyChange} />
        : projects.value ? <div className="page"><PageTitle title="Projeler" />
          {projects.value.length ? <Empty icon={<FolderGit2 size={29} />} title="Bir proje seçin">Erişebildiğiniz projeler proje menüsünde listelenir.</Empty>
            : <ProjectSetup canCreate={user.isAdmin} onCreate={() => setShowProject(true)} />}
        </div> : !projects.error && <Loading />}
    </main>
    {showProject && <ProjectDialog onClose={() => setShowProject(false)} onResult={created => {
      setNewProject(created)
      setShowProject(false)
      projects.reload()
      navigate({ project: created.id, view: 'flows' })
    }} />}
    {showInvite && <InviteDialog onClose={() => setShowInvite(false)} />}
  </div>
}

type FormJourney = { origin: Route; pending?: boolean; error?: string } & (
  { kind: 'flow'; draft: FlowDraft } |
  { kind: 'run'; flow: Flow; expectedVersion?: number; draft: StartRunDraft; refreshVersion: number; fromTask?: boolean }
)

type TaskJourney = {
  settings: FlowDraft
  launch: StartRunDraft
  launchTarget?: { id: string; version?: number | null }
  /** undefined follows the preselected task flow; '' is an explicit new flow. */
  selectedId?: string
  created?: Flow
  refreshVersion?: number
  pending?: boolean
  error?: string
  open?: boolean
  step?: string
}

const noJiraIntake = { intake: undefined, jiraKey: undefined, jiraPreview: undefined, allowActive: undefined }

function emptyTask(project: Project): TaskJourney {
  return {
    settings: { template: manualTaskTemplateId, name: '', inheritedRepository: draftRepositoryIdentity(project.source), deliveryId: '', writeGrantId: '' },
    launch: { title: '', description: '', input: '', bindings: {} },
  }
}

const genericTaskFlowName = 'Görev akışı'

function newTaskFlowName(flows: Flow[]) {
  const taken = new Set(flows.map(flow => flow.name.trim().toLocaleLowerCase('tr-TR')))
  for (let number = 1; ; number++) {
    const name = number === 1 ? genericTaskFlowName : `${genericTaskFlowName} ${number}`
    if (!taken.has(name.toLocaleLowerCase('tr-TR'))) return name
  }
}

function sameTaskFlowRevision(left: Flow, right: Flow) {
  return left.revision === right.revision && (left.publishedVersion ?? 0) === (right.publishedVersion ?? 0)
}

function connectionReturn(route: Route, projectId: string) {
  if (route.project !== projectId) return false
  const search = new URLSearchParams(window.location.search)
  return (route.view === 'connections' && (search.get('connect') === 'github' || ['linked', 'failed'].includes(search.get('oauth') ?? '')))
    || (route.view === 'settings' && route.settings === 'github' && window.location.hash === '#github-source-heading')
}

function templateName(id: string) {
  if (id === manualTaskTemplateId) return manualTaskName
  if (id === githubIssueTemplateId) return githubIssueName
  if (id === 'weather') return weatherTemplate().name
  if (id === 'lifecycle') return lifecycleName
  if (id === jiraTaskTemplateId) return jiraTaskName
  if (id === 'sample') return sampleName
  if (id === 'empty') return ''
  return templates[id]?.name ?? ''
}

function ProjectWorkspace({ project, user, route, navigate, onProject, onDirtyChange }: {
  project: Project; user: User; route: Route; navigate: Navigate; onProject: (project: Project) => void; onDirtyChange: (dirty: boolean) => void
}) {
  const [form, setForm] = useState<FormJourney | undefined>(() => {
    // History carries only a form identifier. Provider callbacks return to a scoped project instead.
    const marker = route.form ?? route.returnTo
    const fromProvider = connectionReturn(route, project.id)
    if (!marker && !fromProvider) return undefined
    const saved = readFlowDraft(user.id, project.id)
    if (!saved || (marker && marker !== saved.formId)) return undefined
    return { kind: 'flow', origin: { project: project.id, view: 'flows', form: saved.formId }, draft: saved.draft }
  })
  const pendingFormId = useRef<string | undefined>(undefined)
  const [task, setTask] = useState(() => emptyTask(project))
  const taskPending = useRef(false)
  const mounted = useRef(false)
  useLayoutEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const [generating, setGenerating] = useState(false)
  const [generationBrief, setGenerationBrief] = useState('')
  const [workflowFocus, setWorkflowFocus] = useState<{ flowId: string; nodeId?: string }>()
  const [testedAgents, setTestedAgents] = useState(() => readTestedAgents(project.id, user.id))
  const setupKey = `studio-setup/${user.id}/${project.id}`
  const [hideSetup, setHideSetup] = useState(() => {
    try { return localStorage.getItem(setupKey) === 'hidden' } catch { return false }
  })
  const flows = useResource<Flow[]>(projectPath(project.id, '/flows'))
  const inWorkflowLibrary = route.view === 'flows' && !route.flow
  const wasInWorkflowLibrary = useRef(inWorkflowLibrary)
  const revalidateLibrary = useEffectEvent(() => {
    if (!flows.pending) flows.reload()
  })
  useEffect(() => {
    const entered = inWorkflowLibrary && !wasInWorkflowLibrary.current
    wasInWorkflowLibrary.current = inWorkflowLibrary
    if (entered) revalidateLibrary()
  }, [inWorkflowLibrary])
  const connections = useResource<Connection[]>(projectPath(project.id, '/connections'))
  const profiles = useResource<AgentProfile[]>(projectPath(project.id, '/agent-profiles'))
  const actionCatalog = useResource<ActionCatalog>(route.view === 'flows' ? '/api/action-catalog' : null)
  const resources = useResource<IntegrationResource[]>(route.view === 'flows' ? projectPath(project.id, '/integrations/resources') : null)
  const returnMarker = route.returnTo ?? (form?.kind === 'flow' && connectionReturn(route, project.id) ? form.origin.form : undefined)

  useEffect(() => { rememberTestedAgents(project.id, user.id, testedAgents) }, [project.id, user.id, testedAgents])

  function go(view: View, target?: string) {
    return navigate({
      project: project.id, view, flow: view === 'flows' || view === 'triggers' ? target : undefined,
      run: view === 'runs' ? target : undefined, settings: view === 'settings' ? settingsSection(target) : undefined,
      connect: view === 'connections' && target === 'github' ? 'github' : undefined,
      returnTo: managementViews.some(item => item.id === view) ? returnMarker : undefined,
    })
  }

  // A failed reload keeps the last good list, so the composer neither forgets the selection nor names a flow from an empty list.
  const goodFlows = useRef<{ projectId: string; list: Flow[] }>(undefined)
  if (flows.value) goodFlows.current = { projectId: project.id, list: flows.value }
  const loadedFlows = flows.value ?? (goodFlows.current?.projectId === project.id ? goodFlows.current.list : undefined)
  const flowList = loadedFlows ?? []
  const savedTaskFlows = flowList.filter(flow => flow.publishedVersion && (isManualTask(flow.graph) || flow.draftDiffersFromPublished))
  const [lastTaskFlowRevision, setLastTaskFlowRevision] = useState(0)
  const lastTaskFlowId = useMemo(() => readLastTaskFlow(user.id, project.id), [user.id, project.id, lastTaskFlowRevision])
  // Whether a flow with unpublished edits still publishes a panel task, keyed by flow and published version.
  const [publishedTasks, setPublishedTasks] = useState<Record<string, boolean>>({})
  const checkKey = (flow: Flow) => `${project.id}/${flow.id}/${flow.publishedVersion}`
  const [checkFailure, setCheckFailure] = useState<{ key: string; message: string }>()
  const [checkAttempt, setCheckAttempt] = useState(0)
  // Only an owner without a draft needs a default; a draft or a member never reads published versions.
  const preselecting = task.selectedId === undefined && loadedFlows !== undefined && project.role === 'owner' && !task.created
  const maxEditedChecks = 5
  const lastTaskFlow = savedTaskFlows.find(flow => flow.id === lastTaskFlowId)
  let preselected: Flow | undefined
  let unchecked: Flow | undefined
  let editedSeen = 0
  if (preselecting) {
    // The last-used flow comes first, then the server order (newest first). Only the first usable flow is needed.
    for (const flow of lastTaskFlow ? [lastTaskFlow, ...savedTaskFlows.filter(item => item !== lastTaskFlow)] : savedTaskFlows) {
      if (flow.draftDiffersFromPublished && ++editedSeen > maxEditedChecks) break
      const known = flow.draftDiffersFromPublished ? publishedTasks[checkKey(flow)] : isManualTask(flow.graph)
      if (known === undefined) { unchecked = flow; break }
      if (known) { preselected = flow; break }
    }
  }
  const uncheckedKey = unchecked && checkKey(unchecked)
  const uncheckedId = unchecked?.id
  useEffect(() => {
    if (!uncheckedKey || !uncheckedId) return
    let current = true
    request<PublishedLaunchFlow>(projectPath(project.id, `/flows/${encodeURIComponent(uncheckedId)}/published`))
      .then(value => { if (current) setPublishedTasks(previous => ({ ...previous, [uncheckedKey]: isManualTask(value.graph) })) },
        failure => { if (current) setCheckFailure({ key: uncheckedKey, message: message(failure) }) })
    return () => { current = false }
  }, [uncheckedKey, uncheckedId, project.id, checkAttempt])
  function retryPublishedCheck() {
    setCheckFailure(undefined)
    setCheckAttempt(current => current + 1)
  }
  const preselectedId = preselected?.id ?? ''
  // A failed read is reported with a retry instead of silently defaulting to a new flow.
  const checkFailed = Boolean(uncheckedKey && checkFailure?.key === uncheckedKey)
  useEffect(() => {
    if (task.selectedId === undefined && loadedFlows && (project.role !== 'owner' || task.created)) setTask(current => current.selectedId === undefined ? { ...current, selectedId: '' } : current)
    else if (preselecting && !uncheckedKey) setTask(current => current.selectedId === undefined ? { ...current, selectedId: preselectedId } : current)
  }, [preselecting, uncheckedKey, preselectedId, task.selectedId, task.created, loadedFlows, project.role])
  const taskSelectedId = task.selectedId ?? ''
  const listedTaskFlow = flowList.find(flow => flow.id === task.created?.id)
  const taskFlow = listedTaskFlow && task.created && (listedTaskFlow.revision > task.created.revision ||
    (listedTaskFlow.publishedVersion ?? 0) > (task.created.publishedVersion ?? 0)) ? listedTaskFlow : task.created
  const connectionList = connections.value?.filter(connection => connection.authMode !== 'github_app' && connection.authMode !== 'oauth') ?? []
  const profileList = profiles.value ?? []
  const connectionIds = new Set(connectionList.filter(connection => connection.scope === 'project').map(connection => connection.id))
  const testedKeys = new Set(testedAgents)
  const coders = profileList.filter(profile => profile.role === 'coder' && connectionIds.has(profile.connectionId))
  const readyCoder = coders.find(profile => testedKeys.has(profileRevisionKey(profile)))
  const canConfigure = project.role === 'owner'
  const canEditRepository = user.isAdmin && canConfigure
  const sampleCoder = readyCoder ?? (!canConfigure ? coders[0] : undefined)
  const weather = weatherTemplate(project.source)
  const actions = actionCatalog.value?.actions ?? []
  const lifecycleAvailable = ['task.update', 'pipeline.run', 'staging.verify', 'notification.send']
    .every(id => actions.some(action => action.id === id))

  function toggleSetup(hide: boolean) {
    setHideSetup(hide)
    try { localStorage.setItem(setupKey, hide ? 'hidden' : 'shown') } catch { /* Optional storage */ }
  }

  function formOrigin(): Route {
    return { ...route, form: crypto.getRandomValues(new Uint32Array(2)).join('-'), returnTo: undefined }
  }

  function openTemplate(template: string) {
    const origin = formOrigin()
    if (!navigate(origin)) return
    clearFlowDraft(user.id, project.id)
    setForm({ kind: 'flow', origin, draft: {
      template, name: templateName(template), coderId: (sampleCoder ?? coders[0])?.id,
      inheritedRepository: draftRepositoryIdentity(project.source), deliveryId: '', writeGrantId: '',
    } })
  }

  function openRun(flow: Flow, expectedVersion?: number, taskDraft?: StartRunDraft) {
    const origin = formOrigin()
    if (navigate(origin)) setForm({
      kind: 'run', origin, flow, expectedVersion, refreshVersion: 0, fromTask: Boolean(taskDraft),
      draft: taskDraft ?? { title: '', description: '', input: '', bindings: {} },
    })
  }

  function editTask(change: (current: TaskJourney) => TaskJourney) {
    if (!taskPending.current) setTask(change)
  }

  function refreshTaskPublication() {
    setTask(current => ({ ...current, refreshVersion: (current.refreshVersion ?? 0) + 1 }))
    flows.reload()
  }

  function recoverTaskDraft(flow: Flow) {
    setTask(current => ({ ...current, created: flow, refreshVersion: (current.refreshVersion ?? 0) + 1,
      launchTarget: undefined, launch: { ...current.launch, ...noJiraIntake, bindings: {} },
      error: 'Görev akışı değişti. Devam etmeden önce güncel ayarları kontrol edin.' }))
    flows.reload()
  }

  async function prepareTask(create?: () => Promise<Flow>, selected?: Flow) {
    const launch = { ...task.launch, title: task.launch.title.trim(), description: task.launch.description.trim() }
    const origin = routeLink(route)
    if (project.role !== 'owner') return
    if (taskPending.current || !inWorkflowLibrary || route.form || origin !== routeLink(getRoute()) ||
      (form?.kind === 'run' && form.fromTask && form.pending)) return
    if (launch.intake === 'jira') {
      const preview = launch.jiraPreview
      if (!preview || preview.key !== normalizeJiraKey(launch.jiraKey ?? '') || (preview.activeRuns.length > 0 && !launch.allowActive)) {
        setTask(current => ({ ...current, error: 'Önce Jira görevini getirin.' }))
        return
      }
    } else if (!launch.title || !launch.description) {
      setTask(current => ({ ...current, error: 'Görev başlığını ve kabul ölçütlerini yazın.' }))
      return
    }
    if (selected) {
      const sameSnapshot = task.launchTarget?.id === selected.id && task.launchTarget.version === selected.publishedVersion
      const next = sameSnapshot ? launch : { ...launch, bindings: {} }
      setTask(current => ({ ...current, error: undefined, launch: next, launchTarget: { id: selected.id, version: selected.publishedVersion },
        refreshVersion: (current.refreshVersion ?? 0) + 1 }))
      openRun(selected, selected.publishedVersion ?? undefined, next)
      return
    }
    taskPending.current = true
    setTask(current => ({ ...current, pending: true, error: undefined }))
    try {
      if (taskFlow) {
        const path = projectPath(project.id, `/flows/${encodeURIComponent(taskFlow.id)}`)
        const latest = await request<Flow>(path)
        if (!sameTaskFlowRevision(latest, taskFlow)) {
          recoverTaskDraft(latest)
          return
        }
        if (!mounted.current || origin !== routeLink(getRoute()) || !isManualTask(latest.graph)) return
        let flow: Flow
        try {
          flow = await request<Flow>(`${path}/publish`, 'POST', { revision: latest.revision })
        } catch (failure) {
          if (!(failure instanceof ApiError) || failure.status !== 409) throw failure
          const changed = await request<Flow>(path)
          if (sameTaskFlowRevision(changed, latest)) throw failure
          recoverTaskDraft(changed)
          return
        }
        const next = { ...launch, bindings: {} }
        setTask(current => ({ ...current, created: flow, launch: next, launchTarget: { id: flow.id, version: flow.publishedVersion } }))
        flows.reload()
        if (mounted.current && origin === routeLink(getRoute())) openRun(flow, flow.publishedVersion ?? undefined, next)
      } else if (create) {
        const created = await create()
        setTask(current => ({ ...current, created }))
        flows.reload()
      }
    } catch (failure) {
      setTask(current => ({ ...current, error: message(failure) }))
    } finally {
      taskPending.current = false
      setTask(current => ({ ...current, pending: false }))
    }
  }

  function closeForm() {
    if (!form || !isActiveForm(form) || pendingFormId.current === form.origin.form ||
      !navigate({ ...form.origin, form: undefined }, true)) return
    if (form.kind === 'flow') clearFlowDraft(user.id, project.id, form.origin.form)
    setForm(undefined)
  }

  function detour(view: View, target?: string) {
    if (!form || !isActiveForm(form)) return
    const moved = navigate({ project: project.id, view, flow: view === 'triggers' ? target : undefined,
      settings: view === 'settings' ? settingsSection(target) : undefined, returnTo: form.origin.form })
    if (moved && form.kind === 'flow') updateForm(form, current => current.kind === 'flow'
      ? { ...current, draft: reconcileFlowDraft(current.draft, project.source) } : current)
  }

  function isActiveForm(journey: FormJourney) {
    return Boolean(journey.origin.form && activeFormId.current === journey.origin.form &&
      routeLink(getRoute()) === routeLink(journey.origin))
  }

  function updateForm(journey: FormJourney, change: (current: FormJourney) => FormJourney | undefined) {
    setForm(current => current && current.origin.form === journey.origin.form && current.kind === journey.kind ? change(current) : current)
  }

  function editForm(journey: FormJourney, change: (current: FormJourney) => FormJourney) {
    if (isActiveForm(journey) && pendingFormId.current !== journey.origin.form) updateForm(journey, change)
  }

  async function submitForm(journey: FormJourney, submit: () => Promise<Route>) {
    const formId = journey.origin.form
    if (!formId || !isActiveForm(journey) || pendingFormId.current === formId) return
    pendingFormId.current = formId
    updateForm(journey, current => ({ ...current, pending: true, error: undefined }))
    // A redirect during a pending POST must not offer the same create again.
    if (journey.kind === 'flow') clearFlowDraft(user.id, project.id, formId)
    try {
      const destination = await submit()
      updateForm(journey, () => undefined)
      if (journey.kind === 'flow') {
        clearFlowDraft(user.id, project.id, formId)
        flows.reload()
      }
      if (journey.kind === 'run' && journey.fromTask) {
        saveLastTaskFlow(user.id, project.id, journey.flow.id)
        setLastTaskFlowRevision(current => current + 1)
        setTask(emptyTask(project))
      }
      if (isActiveForm(journey) && !navigate(destination, true)) navigate({ ...journey.origin, form: undefined }, true)
    } catch (failure) {
      // A Jira key start explains its own 409 (active run, moved issue, reconnect). Those messages are shown as sent.
      const jiraPull = journey.kind === 'run' && journey.draft.intake === 'jira'
      if (jiraPull && failure instanceof ApiError && failure.status === 409) {
        // Show the server text as sent and reload the published snapshot so the next start uses the current version.
        if (journey.kind === 'run' && journey.fromTask) {
          setTask(current => ({ ...current, refreshVersion: (current.refreshVersion ?? 0) + 1 }))
          flows.reload()
        }
        updateForm(journey, current => current.kind === 'run'
          ? { ...current, pending: false, refreshVersion: current.refreshVersion + 1, error: message(failure) } : current)
        return
      }
      if (journey.kind === 'run' && journey.fromTask && failure instanceof ApiError && failure.status === 409) {
        setTask(current => ({ ...current, launch: { ...current.launch, bindings: {} },
          refreshVersion: (current.refreshVersion ?? 0) + 1,
          error: 'Yayımlanan akış değişti. Güncel ayarları kontrol edip çalıştırmayı tekrar hazırlayın.' }))
        flows.reload()
      }
      updateForm(journey, current => {
        if (current.kind === 'run' && failure instanceof ApiError && failure.status === 409) {
          return {
            ...current, pending: false, draft: { ...current.draft, bindings: {} }, refreshVersion: current.refreshVersion + 1,
            error: current.expectedVersion === undefined
              ? 'Yayımlanan akış değişti. Yeni sürümün bağlantılarını kontrol edip görevi tekrar başlatın.' : staleLaunchMessage,
          }
        }
        return { ...current, pending: false, error: message(failure) }
      })
    } finally {
      if (pendingFormId.current === formId) pendingFormId.current = undefined
    }
  }

  function addRepositoryGrant(grant: IntegrationResource) {
    resources.replace([...(resources.value ?? []).filter(item => item.id !== grant.id), grant])
    resources.reload()
  }

  const activeForm = form && form.origin.form === route.form ? form : undefined
  const returnForm = form && form.origin.form === returnMarker ? form : undefined
  const activeFormId = useRef<string | undefined>(undefined)
  const displayedFormId = activeForm?.origin.form
  useLayoutEffect(() => {
    activeFormId.current = displayedFormId
    return () => { activeFormId.current = undefined }
  }, [displayedFormId])
  useLayoutEffect(() => {
    if (form?.kind === 'flow' && form.origin.form && form.origin.form === returnMarker && !form.pending) {
      saveFlowDraft(user.id, project.id, form.origin.form, reconcileFlowDraft(form.draft, project.source))
    }
  }, [form, returnMarker, user.id, project.id, project.source])
  const resumedDraft = activeForm?.kind === 'flow' ? reconcileFlowDraft(activeForm.draft, project.source) : undefined

  return <>
    {returnForm && <div className="studio-form-return">
      <Button type="button" variant="outline" onClick={() => navigate(returnForm.origin, true)}>
        <ArrowLeft aria-hidden="true" /> {returnForm.kind === 'flow' ? 'Akış taslağına dön' : 'Görev formuna dön'}
      </Button>
    </div>}
    {route.view === 'flows' && (route.flow ? <FlowScreen key={route.flow} project={project} flowId={route.flow} connections={connectionList}
      repositoryConnections={connections.value ?? []} canEditRepository={canEditRepository} onOpenTriggers={() => go('triggers', route.flow)}
      onGitHubConnections={() => go('connections', 'github')} onOpenRun={id => go('runs', id)}
      actions={actions} resources={resources.value ?? []} onResources={() => go('resources')} onRepositoryGrant={addRepositoryGrant}
      stepFocus={workflowFocus?.flowId === route.flow ? workflowFocus : undefined} onStepFocus={() => setWorkflowFocus(undefined)}
      subflows={flowList.filter(flow => flow.publishedVersion && flow.id !== route.flow)}
      profiles={profileList} profilesError={profiles.error} onDirtyChange={onDirtyChange} onBack={() => go('flows')} onPublished={flows.reload} onRun={openRun} />
      : <WorkflowLibrary flows={flows.value} weather={weather} lifecycleAvailable={lifecycleAvailable} error={flows.error} quietError={!loadedFlows}
        pending={flows.pending} onRefresh={refreshTaskPublication} onNew={() => openTemplate(manualTaskTemplateId)} onGenerate={() => setGenerating(true)}
        onConnect={connections.value && !connectionList.length ? () => go('connections') : undefined}
        onOpen={id => go('flows', id)} onTemplate={openTemplate}
        composer={<FlowDialog project={project} draft={{ ...reconcileFlowDraft(task.settings, project.source), name: newTaskFlowName(flowList) }}
          task={{ ...task, selectedId: taskSelectedId, created: taskFlow }} taskPreviewPaused={activeForm?.kind === 'run' && activeForm.fromTask}
          savedFlows={savedTaskFlows} flowsReady={task.selectedId !== undefined && loadedFlows !== undefined}
          flowsError={loadedFlows === undefined ? flows.error : checkFailed ? checkFailure?.message : undefined}
          onReloadFlows={loadedFlows === undefined ? flows.reload : retryPublishedCheck}
          onTaskChange={change => editTask(current => ({ ...current, launch: { ...current.launch, ...change }, error: undefined }))}
          onResetTask={() => editTask(() => ({ ...emptyTask(project), open: true }))}
          onTaskDialog={change => editTask(current => ({ ...current, ...change }))} onOpenRun={id => go('runs', id)} onEditFlow={id => go('flows', id)}
          onSelectTaskFlow={selectedId => editTask(current => ({ ...current, selectedId, error: undefined, launchTarget: undefined,
            launch: { ...current.launch, ...noJiraIntake, bindings: {} } }))}
          onDraftChange={changes => editTask(current => ({ ...current, settings: { ...reconcileFlowDraft(current.settings, project.source), ...changes } }))}
          busy={Boolean(task.pending || (form?.kind === 'run' && form.fromTask && form.pending))}
          submitError={task.error} repositoryChanged={false}
          coders={coders} readyCoder={sampleCoder} connections={connections.pending ? undefined : connections.value}
          connectionsError={connections.error} profilesPending={profiles.pending} onReloadConnections={connections.reload}
          actions={actions} resources={resources.value ?? []} lifecycleAvailable={lifecycleAvailable} onRepositoryGrant={addRepositoryGrant}
          onSourceSettings={canEditRepository ? () => go('settings', 'source') : undefined}
          onConnections={() => go('connections')} onResources={() => go('resources')}
          onSubmit={create => void prepareTask(create)} onPrepare={selected => void prepareTask(undefined, selected)} />}
        setup={flows.value && !flowList.length && (hideSetup
          ? <button type="button" className="text-button setup-show" onClick={() => toggleSetup(false)}>İlk kullanım rehberini göster</button>
          : <FirstRunSetup hasProfiles={!!profileList.length} profile={sampleCoder} tested={!!readyCoder} canConfigure={canConfigure}
            onAgents={() => go('agents')}
            onGitHub={() => openTemplate(githubIssueTemplateId)} onDismiss={() => toggleSetup(true)} />)} />)}
    {route.view === 'agents' && <AgentProfiles project={project} profiles={profiles.value} connections={connectionList}
      tested={testedAgents} error={profiles.error || connections.error} pending={profiles.pending || connections.pending}
      onUpdate={profiles.reload} onConnection={connections.reload} onRetry={() => {
        if (profiles.error) profiles.reload()
        if (connections.error) connections.reload()
      }}
      onCatalog={() => go('catalog')} onTested={(key, passed) => setTestedAgents(previous => {
        const remaining = previous.filter(id => id !== key)
        return passed ? [...remaining.slice(-99), key] : remaining
      })} />}
    {route.view === 'runs' && (route.run ? <RunDetail key={route.run} project={project} user={user} runId={route.run} flows={flowList} connections={connectionList}
      onConnection={connections.reload} onRun={id => go('runs', id)} onBack={() => go('runs')}
      onSourceSettings={() => go('settings', 'source')} onGitHubSettings={() => go('settings', 'github')}
      onConnections={() => go('connections')} onFreshRun={openRun} onWorkflow={(flowId, nodeId) => {
        if (go('flows', flowId) && nodeId) setWorkflowFocus({ flowId, nodeId })
      }} />
      : <RunList project={project} flows={flowList} onRun={id => go('runs', id)} onFlows={() => go('flows')} />)}
    {route.view === 'triggers' && <Triggers key={route.flow ?? 'all'} project={project} flows={flowList} flowId={route.flow}
      connections={connections.value} flowsPending={flows.pending} flowsError={flows.error} onReloadFlows={flows.reload}
      onGitHubConnections={() => go('connections', 'github')} onTriggerSetup={id => go('triggers', id)}
      onEditFlow={id => go('flows', id)} onFlows={() => go('flows')} onRun={id => go('runs', id)} />}
    {route.view === 'connections' && <Connections project={project} userId={user.id} connections={connections.value}
      canSetUpGitHub={user.isAdmin} onChange={connections.reload}
      onGitHubSettings={() => go('settings', 'github')} onWorkflows={() => go('flows')} error={connections.error} />}
    {route.view === 'resources' && <Suspense fallback={<Loading />}><IntegrationResources project={project}
      connections={connections.value} connectionsPending={connections.pending} connectionsError={connections.error}
      onRetryConnections={connections.reload} onConnections={() => go('connections')} /></Suspense>}
    {route.view === 'settings' && <ProjectSettings key={route.settings ?? 'summary'} section={route.settings}
      project={project} user={user} onProject={onProject} onConnections={() => go('connections')} onWorkflows={() => go('flows')}
      connections={connections.value} connectionsError={connections.error} reloadConnections={connections.reload} onConnection={connection => {
        connections.replace([...(connections.value ?? []), connection])
        connections.reload()
      }} />}
    {activeForm?.kind === 'flow' && resumedDraft && <FlowDialog key={activeForm.origin.form} project={project}
      draft={resumedDraft} repositoryChanged={resumedDraft !== activeForm.draft}
      busy={Boolean(activeForm.pending)} submitError={activeForm.error}
      onDraftChange={changes => editForm(activeForm, current => current.kind === 'flow' ?
        { ...current, draft: { ...reconcileFlowDraft(current.draft, project.source), ...changes } } : current)}
      coders={coders} readyCoder={sampleCoder} connections={connections.pending ? undefined : connections.value}
      connectionsError={connections.error} profilesPending={profiles.pending} onReloadConnections={connections.reload} onClose={closeForm}
      actions={actions} resources={resources.value ?? []} lifecycleAvailable={lifecycleAvailable} onRepositoryGrant={addRepositoryGrant}
      onSourceSettings={canEditRepository ? () => detour('settings', 'source') : undefined}
      onConnections={() => detour('connections')}
      onResources={() => detour('resources')}
      onSubmit={create => void submitForm(activeForm, async () =>
        ({ project: project.id, view: 'flows', flow: (await create()).id }))} />}
    {generating && route.view === 'flows' && !route.flow && <Suspense fallback={<Loading />}><GenerateFlowDialog project={project} flows={flowList} connections={connections.value} connectionsError={connections.error}
      brief={generationBrief} onBrief={setGenerationBrief} onClose={() => setGenerating(false)}
      onContextChange={(updatedProject, updatedConnections) => { onProject(updatedProject); connections.replace(updatedConnections) }}
      onSettled={() => { flows.reload(); connections.reload() }}
      onConnections={() => { setGenerating(false); go('connections') }} onGitHubSettings={() => { setGenerating(false); go('settings', 'github') }} onCreated={flow => {
        setGenerating(false)
        setGenerationBrief('')
        flows.reload()
        go('flows', flow.id)
      }} /></Suspense>}
    {activeForm?.kind === 'run' && <StartRun key={activeForm.origin.form} project={project} flow={activeForm.flow}
      expectedVersion={activeForm.expectedVersion} startDraft={activeForm.draft} refreshVersion={activeForm.refreshVersion}
      busy={Boolean(activeForm.pending)} submitError={activeForm.error}
      onDraftChange={change => {
        editForm(activeForm, current => current.kind === 'run' ? { ...current, draft: change(current.draft) } : current)
        if (activeForm.fromTask && isActiveForm(activeForm) && pendingFormId.current !== activeForm.origin.form) {
          editTask(current => ({ ...current, launch: change(current.launch) }))
        }
      }}
      connections={connections.value} connectionsError={connections.error}
      onClose={closeForm} onConnections={() => detour('connections')}
      onSettings={canEditRepository ? () => detour('settings', 'source') : undefined}
      onResources={() => detour('resources')}
      onWorkflow={canEditRepository ? nodeId => {
        if (isActiveForm(activeForm) &&
          navigate({ project: project.id, view: 'flows', flow: activeForm.flow.id, returnTo: activeForm.origin.form })) {
          setWorkflowFocus({ flowId: activeForm.flow.id, nodeId })
        }
      } : undefined}
      onTriggers={() => detour('triggers', activeForm.flow.id)}
      onSubmit={launch => void submitForm(activeForm, async () =>
        ({ project: project.id, view: 'runs', run: (await launch()).id }))} />}
  </>
}

function FlowScreen({ project, flowId, connections, profiles, profilesError, repositoryConnections, canEditRepository, onOpenTriggers, onGitHubConnections, onOpenRun, actions, resources, onResources, onRepositoryGrant, subflows,
  stepFocus, onStepFocus, onDirtyChange, onBack, onPublished, onRun }: {
  project: Project; flowId: string; connections: Connection[]; profiles: AgentProfile[]; profilesError?: string
  repositoryConnections: Connection[]; canEditRepository: boolean; onOpenTriggers: () => void
  onGitHubConnections: () => void; onOpenRun: (id: string) => void
  actions: LifecycleAction[]; resources: IntegrationResource[]; onResources: () => void; onRepositoryGrant: (grant: IntegrationResource) => void
  subflows: Flow[]
  stepFocus?: { nodeId?: string }; onStepFocus: () => void
  onDirtyChange: (dirty: boolean) => void
  onBack: () => void; onPublished: () => void; onRun: (flow: Flow, expectedVersion?: number) => void
}) {
  const resource = useResource<Flow>(projectPath(project.id, `/flows/${encodeURIComponent(flowId)}`))
  if (resource.error) return <div className="page"><Feedback error={resource.error} /><button type="button" className="button secondary" onClick={onBack}>Akışlara dön</button></div>
  if (!resource.value) return <Loading />
  return <Suspense fallback={<Loading />}>
    <Editor project={project} flow={resource.value} connections={connections} profiles={profiles} profilesError={profilesError}
      repositoryConnections={repositoryConnections} canEditRepository={canEditRepository} onOpenTriggers={onOpenTriggers}
      onGitHubConnections={onGitHubConnections} onOpenRun={onOpenRun}
      actions={actions} resources={resources} onResources={onResources} onRepositoryGrant={onRepositoryGrant} subflows={subflows}
      stepFocus={stepFocus} onStepFocus={onStepFocus}
      onDirtyChange={onDirtyChange} onBack={onBack} onPublished={onPublished} onRun={onRun} />
  </Suspense>
}

const nativeAgents: NativeAgent[] = ['codex', 'claude', 'copilot']

function FlowDialog({ project, draft, repositoryChanged, busy, submitError, onDraftChange: edit, coders, readyCoder,
  connections: loadedConnections, connectionsError, profilesPending, onReloadConnections, actions, resources, lifecycleAvailable,
  onClose, onSourceSettings, onConnections, onResources, onRepositoryGrant, onSubmit, task, savedFlows = [],
  onTaskChange, onSelectTaskFlow, onPrepare, onResetTask, onTaskDialog, onOpenRun, onEditFlow, taskPreviewPaused, flowsReady, flowsError, onReloadFlows }: {
  project: Project; draft: FlowDraft; repositoryChanged: boolean; busy: boolean; submitError?: string
  onDraftChange: (changes: Partial<FlowDraft>) => void; profilesPending: boolean
  coders: AgentProfile[]; readyCoder?: AgentProfile; connections?: Connection[]; connectionsError?: string; onReloadConnections: () => void
  actions: LifecycleAction[]; resources: IntegrationResource[]; lifecycleAvailable: boolean
  onClose?: () => void; onSourceSettings?: () => void; onConnections: () => void; onResources: () => void
  onSubmit: (create: () => Promise<Flow>) => void
  onRepositoryGrant: (grant: IntegrationResource) => void
  task?: TaskJourney; savedFlows?: Flow[]; taskPreviewPaused?: boolean
  onTaskChange?: (change: TaskChange) => void
  onOpenRun?: (id: string) => void
  onEditFlow?: (id: string) => void
  onSelectTaskFlow?: (id: string) => void
  onPrepare?: (selected?: Flow) => void
  onResetTask?: () => void
  onTaskDialog?: (change: Pick<TaskJourney, 'open' | 'step'>) => void
  flowsReady?: boolean; flowsError?: string; onReloadFlows?: () => void
}) {
  const { template, name, linked, targetBranch, deliveryId, writeGrantId } = draft
  const selected = savedFlows.find(flow => flow.id === task?.selectedId)
  const publishedFlow = selected ?? (task?.created?.publishedVersion ? task.created : undefined)
  const published = useResource<PublishedLaunchFlow>(publishedFlow && !taskPreviewPaused ?
    projectPath(project.id, `/flows/${encodeURIComponent(publishedFlow.id)}/published`) : null,
  `${publishedFlow?.publishedVersion}/${task?.refreshVersion ?? 0}`)
  const snapshot = published.value && isManualTask(published.value.graph) ? published.value : undefined
  const pullResource = snapshot && isJiraTaskGraph(snapshot.graph) ? jiraGraphResource(snapshot.graph, resources) : undefined
  const [jiraFetch, setJiraFetch] = useState<{ pending: boolean; error?: string }>({ pending: false })
  const jiraFetchId = useRef(0)
  const invalidDraft = Boolean(task?.created && !publishedFlow && !isManualTask(task.created.graph))
  const savedError = task?.selectedId && !selected ? 'Seçilen akış artık kullanılamıyor.'
    : published.error || (published.value && !snapshot ? 'Bu sürüm panel görevini desteklemiyor.' : undefined)
      || (invalidDraft ? 'Güncel taslak panel görevini desteklemiyor.' : undefined)
  const defaults = useResource<ConnectionDefaultsValue>(publishedFlow || task?.created ? null : projectPath(project.id, '/connection-defaults'))
  const shared = defaults.value?.shared
  const personal = defaults.value?.personal
  const connections = loadedConnections ?? []
  const eligibleNative = connections.filter(connection => connection.authMode === 'key' || connection.authMode === 'device')
  const sharedNative = eligibleNative.filter(connection => connection.scope === 'project')
  const preferredAgent = nativeAgents.find(agent =>
    sharedNative.some(connection => connection.provider === agent && connection.id === shared?.[agent]))
  const codexCandidates = sharedNative.filter(connection => connection.provider === 'codex')
  const jiraTask = template === jiraTaskTemplateId
  const issueTask = template === githubIssueTemplateId || jiraTask
  const manualTask = template === manualTaskTemplateId
  const usesCoder = issueTask || manualTask || template === 'sample'
  const modelConnectionsError = connectionsError || defaults.error
  const modelConnectionsReady = Boolean(loadedConnections) && !defaults.pending && !modelConnectionsError && !profilesPending
  const issueModel = preferredAgent ? sharedNative.find(connection => connection.id === shared?.[preferredAgent])
    : codexCandidates.length === 1 ? codexCandidates[0]
    : !codexCandidates.length && sharedNative.filter(connection => nativeAgents.some(agent => agent === connection.provider)).length === 1
      ? sharedNative.find(connection => nativeAgents.some(agent => agent === connection.provider)) : undefined
  const issueAgent = nativeAgents.find(agent => agent === issueModel?.provider)
  const manualAgent = draft.manualAgent ?? nativeAgents.find(agent => eligibleNative.some(connection =>
    connection.provider === agent && connection.id === personal?.[agent]))
    ?? preferredAgent ?? nativeAgents.find(agent => eligibleNative.some(connection => connection.provider === agent)) ?? 'codex'
  const manualOptions = eligibleNative.filter(connection => connection.provider === manualAgent)
  const manualModel = manualOptions.find(connection => connection.id === personal?.[manualAgent])
    ?? manualOptions.find(connection => connection.id === shared?.[manualAgent])
    ?? (manualOptions.length === 1 ? manualOptions[0] : undefined)
  const coderId = draft.coderId ?? readyCoder?.id ?? coders[0]?.id ?? ''
  const coder = usesCoder ? coders.find(profile => profile.id === coderId) : undefined
  const reviewerConnection = coder && sharedNative.find(connection => connection.id === coder.connectionId)
  const source = linked?.source ?? project.source
  const github = githubRepository(source)
  const target = pullRequestTarget(source)
  const weather = weatherTemplate(source, targetBranch)
  const branch = targetBranch?.trim() ?? target.base
  const lifecycleDelivery = template === 'lifecycle' && gitDeliveryProvider(source)
  const githubDelivery = Boolean(github && (issueTask || manualTask || template === 'weather'))
  const candidateProvider = githubDelivery ? 'github' : lifecycleDelivery
  const sameProjectRepository = !linked || sameGitRepository(source, project.source)
  const checkoutGrants = workflowCheckoutGrants(resources, issueTask)
  const writeGrants = candidateProvider ? repositoryGrants(resources, 'pull-request', source).filter(grant => !issueTask || !grant.ownerId) : []
  const requestedWriteGrant = writeGrants.find(grant => grant.id === writeGrantId)
  const inherited = (key: string) => defaults.value?.personal?.[key] ?? defaults.value?.shared?.[key]
  const checkoutId = linked?.connectionId ?? (!linked && !source.repositoryGrantId
    ? issueTask ? shared?.['github-read'] : inherited('github-read') : undefined)
  const githubWriteConnections = candidateProvider === 'github' ? connections.filter(connection =>
    connection.provider === 'github' && connection.authMode === 'key' && !connection.endpoint && connection.id !== checkoutId) : []
  const deliveryOptions = githubWriteConnections.filter(connection =>
    issueTask ? connection.scope === 'project' && project.role === 'owner' : connection.scope === 'personal' || project.role === 'owner')
  const selectedDelivery = deliveryOptions.find(connection => connection.id === deliveryId)
  const suggestedWriteGrant = defaultWriteGrant(writeGrants, source.repositoryGrantId)
  const writeGrant = requestedWriteGrant ?? suggestedWriteGrant
  const inheritedWrite = sameProjectRepository && !writeGrant ? githubWriteConnections.find(connection =>
    connection.id === (issueTask ? shared?.['github-write'] : inherited('github-write'))) : undefined
  const inheritedModels = ['codex', 'claude'].flatMap(key => connections.find(connection => connection.id === inherited(key))?.name ?? [])
  // A pull request writer that can still be chosen is enough: draft PR is the default, and an explicit choice always wins.
  const canWritePullRequest = Boolean(github && (writeGrant || inheritedWrite || selectedDelivery || deliveryOptions.length || writeGrants.length))
  const storedManualMode = draft.manualDelivery ?? (canWritePullRequest ? 'draft-pr' : 'diff')
  const manualMode = github ? storedManualMode : 'diff'
  const manualPr = Boolean(manualTask && manualMode !== 'diff')
  const provider = manualTask && !manualPr ? undefined : candidateProvider
  const lifecycle = lifecycleAvailable || template === 'lifecycle'
    ? { name: lifecycleName, detail: lifecycleDetail, graph: lifecycleGraph(actions, resources, branch) } : undefined
  const jiraResources = jiraTaskResources(resources)
  const jiraDeployOk = jiraDeployAvailable(actions, resources)
  const jiraDelivery = jiraEffectiveDelivery(draft.jiraDelivery, actions, resources)
  const jiraResource = jiraResources.find(resource => resource.id === draft.jiraResourceId) ?? (jiraResources.length === 1 ? jiraResources[0] : undefined)
  const jiraWriteBack = jiraResources.length > 0 && jiraWriteBackAvailable(actions)
  const jiraWarning = jiraTask && jiraWriteBack ? jiraTaskStatusWarning(jiraResource, jiraDelivery) : undefined
  const jira = { name: jiraTaskName, detail: jiraTaskDetail,
      graph: jiraTaskGraph({ actions, resources, resourceId: jiraResource?.id, delivery: jiraDelivery, agent: issueAgent, profile: coder, base: branch }) }
  const jiraNote = jiraTask && !jiraWriteBack ? (jiraResources.length ? jiraTaskNoActionsNote : jiraTaskNoResourceNote) : undefined
  const jiraNeedsResource = jiraWriteBack && jiraResources.length > 1 && !jiraResource
  const choices: Record<string, { name: string; detail: string; graph: Graph }> = {
    [manualTaskTemplateId]: manualTaskTemplate(manualAgent, coder, manualMode, branch),
    [githubIssueTemplateId]: githubIssueTemplate(issueAgent, branch, coder),
    weather, ...templates, ...(lifecycle ? { lifecycle } : {}), [jiraTaskTemplateId]: jira,
  }
  const modelReady = (!manualTask && !issueTask) || modelConnectionsReady
  const issueNeedsAgent = issueTask && modelConnectionsReady && !coder && !issueModel
  const issueNeedsRepositoryGrants = issueTask && (!github || (!writeGrant && !inheritedWrite && !selectedDelivery))
  function chooseRepository(next?: WorkflowRepositoryChoice) {
    edit({ linked: next && { source: next.source, connectionId: next.connection?.id },
      inheritedRepository: draftRepositoryIdentity(project.source), targetBranch: undefined, deliveryId: '', writeGrantId: '' })
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || savedError || (task && !flowsReady)) return
    if (publishedFlow) {
      if (snapshot && !published.pending) onPrepare?.({ ...publishedFlow, publishedVersion: snapshot.version })
      return
    }
    if (task?.created) {
      onPrepare?.()
      return
    }
    if (!modelReady) return
    onSubmit(async () => {
      if (issueTask && !github) throw new Error('Bu şablon için bir GitHub deposu seçin.')
      if (jiraTask && jiraNeedsResource) throw new Error('Bu şablon için bir Jira görev kaynağı seçin.')
      if (usesCoder && coderId && !coder) throw new Error('Seçilen kodlayıcı profili artık kullanılamıyor. Başka bir profil seçin.')
      if (template === 'sample' && !coder) throw new Error('Örnek için bir Kodlayıcı profili seçin.')
      if (provider === 'github' && deliveryId && !selectedDelivery) throw new Error('Seçilen GitHub bağlantısı artık kullanılamıyor. Başka bir bağlantı seçin.')
      if (provider && writeGrantId && !requestedWriteGrant) throw new Error('Seçilen PR yazma izni bu depo için kullanılamıyor.')
      if (provider && target.required && !branch) throw new Error('Bu kaynak referansı için hedef dalı girin.')
      let graph = template === 'sample' && coder ? sampleGraph(coder) : choices[template].graph
      const bindings: Bindings = provider === 'github' && selectedDelivery ? { [pullRequestConnection]: selectedDelivery.id } : {}
      // The selected profile is expanded by the publisher. This binding supplies the separate reviewer step.
      if ((manualTask || issueTask) && coder && reviewerConnection && project.role === 'owner') {
        bindings[coder.agent] = reviewerConnection.id
      }
      if (linked) {
        const grantId = linked.source.repositoryGrantId
        const selectedCheckout = grantId && checkoutGrants.find(grant => grant.id === grantId)
        const grantedRepository = selectedCheckout ? draftRepositoryIdentity(selectedCheckout.source) : undefined
        if (grantId && (!grantedRepository || grantedRepository !== draftRepositoryIdentity(linked.source)))
          throw new Error('Seçilen depo okuma izni artık kullanılamıyor.')
        const read = linked.connectionId ? connections.find(connection => connection.id === linked.connectionId) : undefined
        if (linked.connectionId && !read) throw new Error('Seçilen depo bağlantısı artık kullanılamıyor. Depoyu yeniden seçin.')
        const alias = read && read.authMode === 'key' ? repositoryAlias(bindings, read.id) : undefined
        if (alias && read) bindings[alias] = read.id
        const checkout = workflowCheckout(linked.source, alias)
        graph = { ...graph, nodes: graph.nodes.map(node => node.type === 'trigger' ? { ...node, config: { ...node.config, ...checkout } } : node) }
      }
      if (provider && !selectedDelivery && (writeGrant || (!issueTask && source.repositoryGrantId)))
        graph = { ...graph, nodes: graph.nodes.map(node => node.type === 'deliver' ? {
          ...node, config: { ...node.config, connection: undefined,
            repositoryGrantId: requestedWriteGrant || writeGrant?.id !== source.repositoryGrantId ? writeGrant?.id : undefined },
        } : node) }
      return request<Flow>(projectPath(project.id, '/flows'), 'POST', {
        name, graph, connectionIds: Object.keys(bindings).length ? bindings : undefined,
        useSourceDefault: linked && !linked.source.repositoryGrantId && connections.find(item => item.id === linked.connectionId)?.authMode !== 'key'
          ? false : undefined,
      })
    })
  }

  const templateFields = <>
    <label>Başlangıç şablonu<select value={template} disabled={busy} onChange={event => {
      const value = event.target.value
      if (value === template) return
      edit({ template: value, name: !name || name === templateName(template) ? templateName(value) : name,
        linked: undefined, inheritedRepository: draftRepositoryIdentity(project.source), targetBranch: undefined, deliveryId: '', writeGrantId: '' })
    }}>{Object.entries(choices).map(([id, option]) => <option key={id} value={id}>{option.name}</option>)}
      {(coders.length > 0 || template === 'sample') && <option value="sample">{sampleName}</option>}
    </select></label>
    <p className="template-note"><CircleHelp size={16} aria-hidden="true" />{template === 'sample' ? sampleDetail : choices[template].detail}</p>
  </>
  const settings = <>
    {usesCoder && (coders.length > 0 || Boolean(coderId) || template === 'sample') && <label>Kodlayıcı profili<select value={coderId} disabled={busy} required={template === 'sample'}
      onChange={event => edit({ coderId: event.target.value })}>
      <option value="">{template === 'sample' ? 'Ajan profili seçin' : issueTask ? 'Proje bağlantısı kullan' : 'Sağlayıcı bağlantısı kullan'}</option>
      {coderId && !coder && <option value={coderId} disabled>Erişilemeyen profil</option>}
      {coders.map(profile => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
    </select></label>}
    {manualTask && !coder && <label>Ajan sağlayıcısı<select value={manualAgent} disabled={busy}
      onChange={event => edit({ manualAgent: event.target.value as NativeAgent })}>
      {nativeAgents.map(agent => <option key={agent} value={agent}>{providerNames[agent]}</option>)}
    </select></label>}
    {template !== 'http' && <WorkflowRepositoryField project={project} repository={linked?.source}
      preferredConnectionId={linked?.connectionId}
      canEdit={Boolean(onSourceSettings) && !busy} resources={resources} connections={connections} issueTask={issueTask} onSelect={chooseRepository}
      onRepositoryGrant={onRepositoryGrant} preferPullRequest={issueTask || manualPr || template === 'weather' || template === 'lifecycle'} />}
    {!github && (issueTask || template === 'weather') && (onSourceSettings
      ? <p className="muted text-sm">{issueTask ? 'Bu şablon bir GitHub deposu gerektirir.' : 'GitHub deposu, taslak çekme isteği teslimatını etkinleştirir.'}{' '}
        <button type="button" className="text-button" onClick={onSourceSettings}>Proje ayarları</button> bölümünde proje varsayılanını seçebilirsiniz.</p>
      : issueTask && <p className="muted text-sm">Bu şablon için proje sahibinizden bir GitHub deposu bağlamasını isteyin.</p>)}
    <fieldset disabled={busy} className="contents">
      {manualTask && <DeliveryChoice modes={['diff', 'draft-pr', 'merge-pr']} value={manualMode} disabled={busy}
        pullRequestsDisabled={!github} onChange={mode => edit({ manualDelivery: mode === 'approved-pr' ? undefined : mode })} />}
      {manualTask && !github && <p className="muted text-sm">Teslimat, indirilebilir kod farkı olarak hazırlanır.</p>}
      {manualTask && github && !canWritePullRequest && !draft.manualDelivery && <p className="muted text-sm">
        Çekme isteği açmak için bir GitHub yazma bağlantısı gerekir; şimdilik teslimat kod farkı olarak hazırlanır.{' '}
        <button type="button" className="text-button" onClick={onConnections}>Bağlantılar</button> bölümünden ekleyebilirsiniz.</p>}
      {provider && <TargetBranch source={source} branch={targetBranch ?? target.base} required={target.required}
        onChange={targetBranch => edit({ targetBranch })} />}
      {provider === 'github' && <PullRequestFields options={deliveryOptions} value={deliveryId} inheritedWrite={inheritedWrite}
        onChange={id => edit({ deliveryId: id, writeGrantId: '' })} />}
      {provider && <RepositoryGrantField label="Çekme isteği yazma izni" grants={writeGrants} value={writeGrantId}
        empty={suggestedWriteGrant && !deliveryId ? `Varsayılan · ${suggestedWriteGrant.name}` : 'Akış eşlemesini kullan'}
        onChange={grant => edit({ writeGrantId: grant?.id ?? '', ...(grant ? { deliveryId: '' } : {}) })} />}
    </fieldset>
    {(issueTask || manualTask) && <>
      {modelConnectionsError && <>
        <Feedback error={modelConnectionsError} />
        <button type="button" className="text-button justify-self-start" onClick={() => {
          if (connectionsError) onReloadConnections()
          if (defaults.error) defaults.reload()
        }}>Bağlantıları yeniden yükle</button>
      </>}
      {!modelConnectionsReady && !modelConnectionsError && <p className="muted text-sm" role="status">Ajan bağlantıları yükleniyor…</p>}
      {modelConnectionsReady && (coder
        ? <p className="muted text-sm">Kodlayıcı <strong>{coder.name}</strong> profilindeki talimatları {providerNames[coder.agent]} ile uygular.</p>
        : issueTask && (issueModel
          ? <p className="muted text-sm">Kodlama ve bağımsız inceleme için proje bağlantısı <strong>{issueModel.name}</strong></p>
          : <p className="muted text-sm">Tetikleyiciyi etkinleştirmeden önce <button type="button" className="text-button" onClick={onConnections}>Bağlantılar</button> bölümünde {codexCandidates.length > 1
          ? 'proje Codex bağlantılarından birini varsayılan olarak seçin.'
          : 'bir proje Codex bağlantısı ekleyin.'}</p>))}
      {issueTask && <p className="muted text-sm">{jiraTask ? 'Jira görevi' : 'GitHub Issue'} ile otomatik çalıştırma, kodlama ve inceleme için proje kapsamlı ajan bağlantısı kullanır.</p>}
      {issueNeedsRepositoryGrants &&
        <p className="muted text-sm">Webhook için <button type="button" className="text-button" onClick={onResources}>Proje kaynakları</button> bölümünde özel depo okuma ve çekme isteği yazma izinlerini ayrı ayrı kaydedebilirsiniz.</p>}
      {manualTask && modelConnectionsReady && !coder && (manualModel
        ? <p className="muted text-sm">Kodlama ve bağımsız inceleme için <strong>{manualModel.name}</strong> kullanılır. Çalıştırırken bağlantıyı değiştirebilirsiniz.</p>
        : <p className="muted text-sm">Görevi çalıştırmak için {providerNames[manualAgent]} bağlantısı seçin.</p>)}
      {manualPr && !writeGrant && !inheritedWrite && !selectedDelivery &&
        <p className="muted text-sm">{deliveryOptions.length || writeGrants.length
          ? 'Yazma bağlantısını yukarıdan ya da çalıştırırken seçebilirsiniz.'
          : 'Çekme isteği için bu depoya ayrı bir yazma bağlantısı veya izni ekleyin.'}</p>}
      <div className="button-row text-sm">
        {!issueNeedsAgent && <button type="button" className="text-button" onClick={onConnections}>Bağlantılar</button>}
        {!issueNeedsRepositoryGrants && <button type="button" className="text-button" onClick={onResources}>Proje kaynakları</button>}
        {onSourceSettings && (manualTask || github) && <button type="button" className="text-button" onClick={onSourceSettings}>Proje ayarları</button>}
      </div>
    </>}
    {(template === 'weather' || template === 'lifecycle') && inheritedModels.length > 0 &&
      <p className="muted text-sm">Varsayılan ajan bağlantıları <strong>{inheritedModels.join(', ')}</strong></p>}
    {jiraTask && <>
      {jiraWriteBack && <label>Jira görev kaynağı<select value={jiraResource?.id ?? ''} disabled={busy} required
        onChange={event => edit({ jiraResourceId: event.target.value })}>
        {!jiraResource && <option value="">Kaynak seçin</option>}
        {jiraResources.map(resource => <option key={resource.id} value={resource.id}>{resource.name}</option>)}
      </select></label>}
      <label>Teslimat<select value={jiraDelivery} disabled={busy}
        onChange={event => edit({ jiraDelivery: Object.hasOwn(jiraDeliveries, event.target.value) ? event.target.value as JiraDelivery : 'draft-pr' })}>
        {Object.entries(jiraDeliveries).map(([id, item]) => <option key={id} value={id} disabled={id === 'deploy' && !jiraDeployOk}>{item.option}</option>)}
      </select></label>
      {!jiraDeployOk && <p className="muted text-sm">{jiraDeployNote}</p>}
      {jiraDelivery === 'deploy' && !jiraDeployAutomatic(actions, resources) && <p className="muted text-sm" role="status">{jiraDeployChoiceNote}</p>}
      {jiraNote && <p className="muted text-sm" role="status">{jiraNote}</p>}
      {jiraWarning && <p className="muted text-sm" role="alert">{jiraWarning}</p>}
      <p className="muted text-sm">Panel görevlerinde Jira adımları atlanır. Jira’dan başlatmak için akışı yayımladıktan sonra Tetikleyiciler bölümünde sağlayıcısı Jira, olayı <code>jira:issue_created</code> olan ve bu görev kaynağına bağlı bir tetikleyici ekleyin.</p>
    </>}
    {template === 'lifecycle' && <p className="muted text-sm">Yayımlamadan önce görev kimliği eşlemesini ve işlem hattı kaynaklarını kontrol edin.</p>}
  </>

  if (task && onTaskChange && onSelectTaskFlow && onTaskDialog) {
    const savedSetup = snapshot && describeRun(snapshot, project, {}, loadedConnections)
    const createdSetup = task.created && describeRun({
      version: 0, graph: task.created.graph, connectionIds: task.created.connectionIds ?? {},
      source: workflowRepository(task.created.graph.nodes, resources) ?? project.source,
    }, project, {}, loadedConnections)
    const actual = savedSetup ?? createdSetup
    const draftCoder = task.created?.graph.nodes.find(node => node.type === 'coder')?.config
    const currentProfile = task.created
      ? coders.find(profile => profile.id === draftCoder?.profileId && profile.revision === draftCoder.profileRevision)
      : coder
    const configuredModel = snapshot?.graph.nodes.find(node => node.type === 'coder')?.config.model ??
      (!publishedFlow ? currentProfile?.model ?? draftCoder?.model : undefined)
    const model = typeof configuredModel === 'string' ? configuredModel : undefined
    const agentName = savedSetup?.agents ?? (currentProfile ? `${currentProfile.name} · ${providerNames[currentProfile.agent]}`
      : createdSetup?.agents ?? (modelConnectionsReady ? providerNames[manualAgent] : 'Yükleniyor…'))
    const unconfigured = !actual && modelConnectionsReady && !coder && !manualModel
    const agentStatus = unconfigured ? (manualOptions.length ? 'Bağlantı seçilmeli' : 'Bağlantı gerekli') : undefined
    const delivery = snapshot?.graph.nodes.find(node => node.type === 'deliver') ?? task.created?.graph.nodes.find(node => node.type === 'deliver')
    const effectiveSource = actual?.source ?? source
    const unavailable = Boolean(publishedFlow && (!snapshot || published.pending))
    const base = delivery?.config.base ?? (!actual && !publishedFlow && manualPr ? branch : undefined)
    const effectiveBranch = effectiveSource.ref === 'HEAD' ? undefined : effectiveSource.ref?.replace(/^refs\/heads\//, '')
    const branchLabel = effectiveSource.kind === 'git' && !unavailable ? effectiveBranch || 'Varsayılan dal' : undefined
    const branchSummary = typeof base === 'string' && base && base !== effectiveBranch ? `${branchLabel ?? ''} · PR hedefi ${base}` : branchLabel
    const deliverNodes = (snapshot?.graph ?? task.created?.graph)?.nodes.filter(node => node.type === 'deliver') ?? []
    const deliveryMode = deliverNodes.length === 1 ? String(deliverNodes[0].config.mode ?? 'diff') : undefined
    const deliveryLabel = deliveryMode ? deliveryModeLabels[deliveryMode] : undefined
    const preparing = Boolean(publishedFlow || task.created?.publishedVersion)
    const needsPublish = Boolean(task.created && !task.created.publishedVersion)
    const action = preparing ? 'Çalıştırmayı hazırla' : needsPublish ? 'Akışı yayımla' : 'Görev ver'
    const ownerOnly = project.role !== 'owner'
    const detail = ownerOnly ? 'Görevleri yalnızca proje sahipleri başlatabilir ve akışları yayımlayabilir.' : !flowsReady ? (flowsError ? 'Görev akışları yüklenene kadar görev verilemez.' : 'Görev akışı seçiliyor…') : published.pending ? 'Yayımlanan ayarlar yükleniyor…' : preparing
      ? snapshot ? `Başlatmadan önce yayımlanan v${snapshot.version} ayarlarını kontrol edin.` : 'Başlatmadan önce yayımlanan ayarları kontrol edin.'
      : needsPublish ? 'Taslak kaydedildi. Akışı yayımladıktan sonra çalıştırmayı onaylayın.'
        : modelConnectionsError ? 'Bağlantıları ayarlardan yeniden yükleyin.'
          : modelConnectionsReady ? 'Bir akış taslağı hazırlanır. Çalıştırmayı daha sonra onaylarsınız.' : 'Ajan bağlantıları kontrol ediliyor.'
    const launch = task.launch
    const jiraIntake = launch.intake === 'jira' && pullResource ? 'jira' : 'panel'
    const jiraBlocked = jiraIntake === 'jira' && (!launch.jiraPreview || (launch.jiraPreview.activeRuns.length > 0 && !launch.allowActive))
    const jiraState: JiraIntakeState | undefined = pullResource && publishedFlow ? {
      projectKey: typeof pullResource.config.projectKey === 'string' ? pullResource.config.projectKey : '',
      intake: jiraIntake, keyValue: launch.jiraKey ?? '', preview: launch.jiraPreview, allowActive: launch.allowActive === true,
      pending: jiraFetch.pending, error: jiraFetch.error, disabled: busy, onOpenRun,
      onIntake: intake => { jiraFetchId.current += 1; setJiraFetch({ pending: false }); onTaskChange({ intake, jiraPreview: undefined, allowActive: false }) },
      onKey: key => { jiraFetchId.current += 1; setJiraFetch({ pending: false }); onTaskChange({ jiraKey: key, jiraPreview: undefined, allowActive: false }) },
      onAllowActive: allowActive => onTaskChange({ allowActive }),
      onFetch: () => {
        const key = normalizeJiraKey(launch.jiraKey ?? '')
        const attempt = ++jiraFetchId.current
        setJiraFetch({ pending: true })
        request<JiraIssuePreview>(projectPath(project.id, `/flows/${encodeURIComponent(publishedFlow.id)}/jira-issues/${encodeURIComponent(key)}`))
          .then(preview => {
            if (attempt !== jiraFetchId.current) return
            setJiraFetch({ pending: false })
            onTaskChange({ jiraPreview: preview, allowActive: false })
          })
          .catch(failure => { if (attempt === jiraFetchId.current) setJiraFetch({ pending: false, error: message(failure) }) })
      },
    } : undefined
    return <TaskComposer jira={jiraState} notice={publishedFlow ? <DraftPullRequestNote project={project} flowId={publishedFlow.id} /> : undefined}
      title={task.launch.title} description={task.launch.description} onTaskChange={onTaskChange}
      onSubmit={submit} busy={busy} disabled={Boolean(ownerOnly || !flowsReady || savedError || unavailable || jiraBlocked || (!task.created && !publishedFlow && !modelReady))}
      canStart={!ownerOnly} open={Boolean(task.open && !taskPreviewPaused)} step={task.step}
      onOpen={() => onTaskDialog({ open: true })} onClose={() => onTaskDialog({ open: false })} onStep={step => onTaskDialog({ step })}
      blocked={Boolean(!flowsReady || savedError || unavailable || jiraBlocked)}
      action={jiraIntake === 'jira' ? 'Jira görevini çalıştır' : action} detail={detail} error={flowsError || savedError || submitError || (!task.created && !publishedFlow ? modelConnectionsError : undefined)}
      repository={unavailable ? '—' : actual?.repository ?? workflowSourceLabel(source)}
      branch={branchSummary}
      agent={unavailable ? '—' : [agentName, model, agentStatus].filter(Boolean).join(' · ')}
      onConnections={unconfigured && !manualOptions.length ? onConnections : undefined}
      onRetry={flowsError ? onReloadFlows : published.error ? published.reload : undefined}
      flowsPending={!ownerOnly && !flowsReady && !flowsError}
      delivery={unavailable ? '—' : deliveryLabel ?? actual?.delivery ?? deliveryModeLabels[manualPr ? manualMode : 'diff']}
      diffOnly={!unavailable && deliveryMode === 'diff'} onEditFlow={(publishedFlow ?? task.created) && onEditFlow ? () => onEditFlow((publishedFlow ?? task.created)!.id) : undefined}
      draftName={task.created?.name} onReset={onResetTask} savedFlows={ownerOnly ? [] : savedFlows} selectedId={task.selectedId ?? ''} onSelectFlow={onSelectTaskFlow}>
      {!publishedFlow && settings}
    </TaskComposer>
  }

  return <Modal title="Akış oluştur" wide onClose={() => onClose?.()} canClose={!busy}>
    <StepForm step={draft.step ?? 'template'} onStep={step => edit({ step })} busy={busy} onSubmit={submit} footer={<Feedback error={submitError} />}
      submit={<><Plus aria-hidden="true" /> {busy ? 'Taslak oluşturuluyor…' : 'Taslak oluştur'}</>}
      submitDisabled={!modelReady || (issueTask && !github) || (template === 'lifecycle' && !lifecycleAvailable) || (jiraTask && jiraNeedsResource)}
      steps={[
        { id: 'template', title: 'Şablon', content: <>
          {templateFields}
          <label>Akış adı<Input required maxLength={120} value={name} disabled={busy} onChange={event => edit({ name: event.target.value })} /></label>
        </> },
        // The HTTP template has nothing else to choose.
        ...(template !== 'http' ? [{ id: 'settings', title: 'Ayarlar', content: <>
          {repositoryChanged && <p className="muted text-sm" role="status">Proje deposu değişti. Teslimat ayarlarını yeniden seçebilirsiniz.</p>}
          {settings}
        </> }] : []),
      ]} />
  </Modal>
}

function PullRequestFields({ options, value, inheritedWrite, onChange }: {
  options: Connection[]; value: string; inheritedWrite?: Connection
  onChange: (value: string) => void
}) {
  const deliveryHelp = useId()
  if (!options.length && !value) return null
  return <div className="stack-compact">
    <label>GitHub yazma bağlantısı (isteğe bağlı)<select value={value} aria-describedby={deliveryHelp} onChange={event => onChange(event.target.value)}>
      <option value="">{inheritedWrite ? `Varsayılan · ${inheritedWrite.name}` : 'Daha sonra seç'}</option>
      {value && !options.some(connection => connection.id === value) && <option value={value} disabled>Erişilemeyen bağlantı</option>}
      {options.map(connection => <option key={connection.id} value={connection.id}>
        {connection.name} ({connection.scope === 'project' ? 'Proje' : 'Kişisel'})
      </option>)}
    </select></label>
    <p className="muted text-sm" id={deliveryHelp}>Bu depo için <strong>Contents</strong> ve <strong>Pull requests</strong> yazma izinli ayrı bir GitHub anahtarı seçebilirsiniz.</p>
  </div>
}

function TargetBranch({ source, branch, required, onChange }: {
  source: Source; branch: string; required: boolean; onChange: (branch: string) => void
}) {
  return <>
    <label>Hedef dal<Input value={branch} required={required} maxLength={256} placeholder="Deponun varsayılan dalı"
      onChange={event => onChange(event.target.value)} /></label>
    {required && <p className="muted text-sm">Kaynak referansı {source.ref}. Teslimat için aynı commit’i gösteren bir hedef dal girin.</p>}
  </>
}
