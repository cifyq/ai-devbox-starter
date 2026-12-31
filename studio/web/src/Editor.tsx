import { useEffectEvent, useLayoutEffect, useRef, useState } from 'react'
import type { DragEvent } from 'react'
import {
  Background, BackgroundVariant, Handle, MarkerType, Position, ReactFlow, ReactFlowProvider, useEdgesState, useNodesState, useReactFlow, useViewport,
} from '@xyflow/react'
import type { Connection as CanvasConnection, Edge, Node, NodeChange, NodeProps, XYPosition } from '@xyflow/react'
import { ArrowLeft, ArrowRight, Cable, ChevronDown, Maximize, Minus, Pencil, Play, Plus, Radio, Save, Send, Settings2, Trash2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { isInsideOpenSelect } from '@/lib/utils'
import { actionProviders } from './actionSearch'
import type { AgentProfile, Bindings, Connection, Flow, Graph, GraphEdge, GraphNode, NodeType, Project, PublishedFlow, Source } from './api'
import { isPullRequestDelivery, repositoryAlias, sameGitRepository, usesGitHubIssueTask, workflowCheckout, workflowRepository } from '@/lib/workflow-source'
import type { WorkflowRepositoryChoice } from '@/lib/workflow-source'
import { canResetProjectDeliveryGrant, checkoutDeliveryGrants, eligibleRepositoryGrants } from '@/lib/workflow-access'
import type { DeliveryAccess, MemberDeliveryBinding } from '@/lib/workflow-access'
import { defaultCorrectionRoundLimit, projectPath, readObject, request } from './api'
import { branchName } from './canvasModel'
import type { Placement, StepChoice } from './canvasModel'
import { defaults, nodeCatalog, nodeTypes, pullRequestConnection, pullRequestTarget } from './catalog'
import { GitHubAutomation } from './GitHubAutomation'
import { GitHubIssueReadiness } from './GitHubIssueReadiness'
import { publishedGitHubIssueIntake } from './github-issue-intake'
import type { IntegrationResource, LifecycleAction } from './LifecycleActions'
import { BindingFields, connectionAliases, NodeSettings, textValue } from './NodeSettings'
import type { JsonBuffer } from './NodeSettings'
import { PaletteButton, StepPalette } from './StepPalette'
import { defaultWriteGrant } from './RepositoryGrants'
import { useTheme } from './Theme'
import { CompactSelectValue, Feedback, useAction, useResource } from './ui'
import '@xyflow/react/dist/style.css'
import './canvas.css'

type CanvasNode = Node<{ spec: GraphNode }, 'card'>
type CanvasEdge = Edge<{ when?: GraphEdge['when'] }>
const canBranch = (type?: NodeType) => type === 'condition' || type === 'approval'
const minZoom = 0.15
const maxZoom = 1.8
// Pixel padding keeps the steps readable on wide flows and clear of the floating toolbars.
const fitOptions = { padding: { top: '72px', right: '36px', bottom: '72px', left: '36px' }, maxZoom: 1.12 } as const

function CardNode({ data }: NodeProps<CanvasNode>) {
  const { label, type } = data.spec
  const item = nodeCatalog[type]
  return <div className={`flow-node ${item.tone}`} data-kind={type} title={label || item.title}>
    {type !== 'trigger' && <Handle type="target" position={Position.Left} id="in" />}
    <span className={`node-icon ${item.tone}`}><item.icon size={25} strokeWidth={1.8} aria-hidden="true" /></span>
    <div className="node-copy"><strong>{label || item.title}</strong>{label && label !== item.title && <span>{item.title}</span>}</div>
    {canBranch(type) ? <>
      <Handle type="source" position={Position.Right} id="true" className="branch-positive" title={branchName(type, 'true')} />
      <Handle type="source" position={Position.Right} id="false" className="branch-negative" title={branchName(type, 'false')} />
    </> : <Handle type="source" position={Position.Right} id="out" />}
  </div>
}

const nodeRenderers = { card: CardNode }
const linkColors = { true: 'var(--graph-positive)', false: 'var(--graph-negative)', default: 'var(--graph-wire)' }

function toCanvasNode(spec: GraphNode): CanvasNode {
  return { id: spec.id, type: 'card', position: { x: spec.x, y: spec.y }, data: { spec }, ariaLabel: `${nodeCatalog[spec.type].title}: ${spec.label}` }
}

function toCanvasEdge(edge: GraphEdge, nodes: GraphNode[]): CanvasEdge {
  const source = nodes.find(node => node.id === edge.source)
  const target = nodes.find(node => node.id === edge.target)
  const label = edge.when && source ? branchName(source.type, edge.when) : undefined
  const color = linkColors[edge.when ?? 'default']
  return { type: 'smoothstep', interactionWidth: 18, style: { stroke: color }, markerEnd: { type: MarkerType.ArrowClosed, color, width: 16, height: 16 },
    id: `${edge.source}/${edge.target}/${edge.when ?? ''}`, source: edge.source, target: edge.target,
    sourceHandle: canBranch(source?.type) ? edge.when ?? 'true' : 'out', targetHandle: 'in', data: { when: edge.when }, label,
    ariaLabel: `${source?.label || edge.source} → ${target?.label || edge.target}${label ? ` · ${label}` : ''}`,
    labelBgPadding: [6, 4], labelBgBorderRadius: 4 }
}

function CanvasControls({ hasNodes }: { hasNodes: boolean }) {
  const { zoom } = useViewport()
  const canvas = useReactFlow()
  return <div className="canvas-controls" role="group" aria-label="Tuval görünümü">
    <Button type="button" variant="ghost" size="icon" aria-label="Uzaklaştır" title="Uzaklaştır" disabled={zoom <= minZoom} onClick={() => void canvas.zoomOut()}><Minus aria-hidden="true" /></Button>
    <span className="canvas-zoom"><span className="sr-only">Yakınlaştırma düzeyi </span>{Math.round(zoom * 100)}%</span>
    <Button type="button" variant="ghost" size="icon" aria-label="Yakınlaştır" title="Yakınlaştır" disabled={zoom >= maxZoom} onClick={() => void canvas.zoomIn()}><Plus aria-hidden="true" /></Button>
    <Button type="button" variant="ghost" size="icon" className="canvas-fit" aria-label="Akışın tamamını göster" title="Akışın tamamını göster" disabled={!hasNodes} onClick={() => void canvas.fitView(fitOptions)}><Maximize aria-hidden="true" /></Button>
  </div>
}

function canonical(value: unknown): string {
  return JSON.stringify(value, (_key, data: unknown) => {
    if (!data || typeof data !== 'object' || Array.isArray(data)) return data
    return Object.fromEntries(Object.entries(data).sort(([first], [second]) => first.localeCompare(second)))
  })
}

function ancestors(graph: Graph, nodeId: string): GraphNode[] {
  const seen = new Set<string>([nodeId])
  const pending = [nodeId]
  while (pending.length) {
    const target = pending.pop()
    for (const edge of graph.edges) {
      if (edge.target !== target || seen.has(edge.source)) continue
      seen.add(edge.source)
      pending.push(edge.source)
    }
  }
  return graph.nodes.filter(node => node.id !== nodeId && seen.has(node.id))
}

type EditorProps = {
  project: Project; flow: Flow; connections: Connection[]; profiles: AgentProfile[]; profilesError?: string
  repositoryConnections: Connection[]; canEditRepository: boolean; onOpenTriggers: () => void
  onGitHubConnections: () => void; onOpenRun: (id: string) => void
  onRepositoryGrant: (grant: IntegrationResource) => void
  stepFocus?: { nodeId?: string }; onStepFocus: () => void
  actions: LifecycleAction[]; resources: IntegrationResource[]; onResources: () => void
  subflows: Flow[]
  onDirtyChange: (dirty: boolean) => void
  onBack: () => void; onPublished: (flow: Flow) => void; onRun: (flow: Flow, expectedVersion?: number) => void
}

function stepPosition(nodes: CanvasNode[], source?: string): XYPosition {
  const previous = nodes.find(node => node.id === source)?.position
  let position = previous ? { x: previous.x + 258, y: previous.y } : { x: 0, y: 0 }
  for (let slot = 0; nodes.some(node => Math.abs(node.position.x - position.x) < 222 && Math.abs(node.position.y - position.y) < 90); slot++) {
    position = previous ? { ...position, y: position.y + 116 } : { x: ((slot + 1) % 3) * 258, y: Math.floor((slot + 1) / 3) * 125 }
  }
  return position
}

export function Editor(props: EditorProps) {
  return <ReactFlowProvider><EditorCanvas {...props} /></ReactFlowProvider>
}

function EditorCanvas({ project, flow, connections, profiles, profilesError, repositoryConnections, canEditRepository,
  onOpenTriggers, onGitHubConnections, onOpenRun, actions, resources, onResources, onRepositoryGrant, subflows, stepFocus, onStepFocus,
  onDirtyChange, onBack, onPublished, onRun }: EditorProps) {
  const { theme } = useTheme()
  const [record, setRecord] = useState(flow)
  const [name, setName] = useState(flow.name)
  const [bindings, setBindings] = useState(flow.connectionIds ?? {})
  const [confirmedBindings, setConfirmedBindings] = useState<Bindings>({})
  const [correctionMode, setCorrectionMode] = useState(flow.graph.correctionMode)
  const [correctionRoundLimit, setCorrectionRoundLimit] = useState(flow.graph.correctionRoundLimit)
  const [nodes, setNodes, changeNodes] = useNodesState<CanvasNode>(flow.graph.nodes.map(toCanvasNode))
  const [edges, setEdges, changeEdges] = useEdgesState<CanvasEdge>(flow.graph.edges.map(edge => toCanvasEdge(edge, flow.graph.nodes)))
  const [palette, setPalette] = useState<{ placement?: Placement }>()
  const paletteTrigger = useRef<HTMLButtonElement>(null)
  const stepSelector = useRef<HTMLSelectElement>(null)
  const bindingsTrigger = useRef<HTMLButtonElement>(null)
  const inspector = useRef<HTMLElement>(null)
  const canvasElement = useRef<HTMLElement>(null)
  const [showBindings, setShowBindings] = useState(false)
  const [connectionTarget, setConnectionTarget] = useState('')
  const [branch, setBranch] = useState<GraphEdge['when']>('true')
  const [edgeError, setEdgeError] = useState<string>()
  const [jsonBuffers, setJsonBuffers] = useState<Record<string, Record<string, JsonBuffer>>>({})
  const [publishingForLaunch, setPublishingForLaunch] = useState(false)
  const mounted = useRef(false)
  const action = useAction()
  const canvas = useReactFlow<CanvasNode, CanvasEdge>()
  const selection = nodes.filter(node => node.selected)
  const selected = selection[0]
  const inspectorOpen = showBindings || Boolean(selected)
  const linkedSource = selection.length === 1 ? selected : undefined
  const selectedType = selected?.data.spec.type
  const selectedItem = selectedType && nodeCatalog[selectedType]
  const hasTrigger = nodes.some(node => node.data.spec.type === 'trigger')
  const graph: Graph = {
    nodes: nodes.map(({ data, position }) => ({ ...data.spec, ...position })),
    edges: edges.map(edge => ({ source: edge.source, target: edge.target, when: edge.data?.when })),
    correctionRoundLimit, correctionMode,
  }
  const repository = workflowRepository(graph.nodes, resources)
  const trigger = graph.nodes.find(node => node.type === 'trigger')?.config
  const checkoutGrantId = repository?.repositoryGrantId ?? (!repository && !textValue(trigger?.repositoryConnection).trim() ? project.source.repositoryGrantId : undefined)
  const draftIssueTask = usesGitHubIssueTask(graph.nodes)
  const invalidNodes = graph.nodes.filter(node => Object.values(jsonBuffers[node.id] ?? {}).some(buffer => buffer.invalid))
  const invalidJson = invalidNodes.length > 0
  const confirmedConnectionAliases = Object.keys(confirmedBindings).filter(alias => confirmedBindings[alias] === bindings[alias])
  const contentDirty = invalidJson || canonical(graph) !== canonical(record.graph)
    || canonical(bindings) !== canonical(record.connectionIds ?? {}) || confirmedConnectionAliases.length > 0
  const dirty = contentDirty || name !== record.name
  const path = projectPath(project.id, `/flows/${record.id}`)
  const published = useResource<PublishedFlow>(record.publishedVersion ? `${path}/published` : null, String(record.publishedVersion))
  const released = published.pending ? undefined : published.value
  const staleRelease = Boolean(released && released.version !== record.publishedVersion)
  const startIssueTask = record.publishedVersion ? released && usesGitHubIssueTask(released.graph.nodes) : draftIssueTask
  const publishedIssueRepository = publishedGitHubIssueIntake(record)?.repository
  const alternateLaunch = !record.publishedVersion || contentDirty || record.draftDiffersFromPublished

  function applyRepository(id: string, checkout: GraphNode['config'], nextSource: Source,
    adjustDelivery?: (config: GraphNode['config']) => GraphNode['config']) {
    const previousSource = repository ?? project.source
    const repositoryChanged = !sameGitRepository(previousSource, nextSource)
    const previousBase = pullRequestTarget(previousSource).base
    const nextBase = pullRequestTarget(nextSource).base
    const configs = new Map(graph.nodes.flatMap(spec => {
      if (spec.id === id) return [[spec.id, { ...spec.config, ...checkout }] as const]
      if (!isPullRequestDelivery(spec)) return []
      const config = adjustDelivery?.(spec.config) ?? { ...spec.config }
      if (repositoryChanged || (previousSource.ref !== nextSource.ref && (!config.base || config.base === previousBase)))
        config.base = nextBase || undefined
      return [[spec.id, config] as const]
    }))
    setNodes(previous => previous.map(node => {
      const config = configs.get(node.id)
      return config ? { ...node, data: { spec: { ...node.data.spec, config } } } : node
    }))
  }

  function setRepository(id: string, choice?: WorkflowRepositoryChoice) {
    const source = choice?.source ?? project.source
    const repositoryChanged = !sameGitRepository(repository ?? project.source, source)
    const nextBindings = { ...bindings }
    const otherNodes = graph.nodes.filter(node => node.id !== id)
    const remaining = connectionAliases({ ...graph, nodes: otherNodes.map(node =>
      repositoryChanged && isPullRequestDelivery(node) ? { ...node, config: { ...node.config, mode: undefined } } : node) }, source)
    const unchangedAliases = new Set([...remaining.aliases.keys(), ...remaining.inactiveCouncilAliases])
    const checkoutBefore = textValue(graph.nodes.find(node => node.id === id)?.config.repositoryConnection)
    if (checkoutBefore && !unchangedAliases.has(checkoutBefore)) delete nextBindings[checkoutBefore]
    const deliverySteps = graph.nodes.filter(isPullRequestDelivery)
    const fallbackInUse = unchangedAliases.has(pullRequestConnection)
    if (repositoryChanged && deliverySteps.length && !fallbackInUse) delete nextBindings[pullRequestConnection]

    const read = choice?.connection
    const checkoutAlias = read?.authMode === 'key' ? repositoryAlias(nextBindings, read.id, 'workflow-checkout', unchangedAliases) : undefined
    if (checkoutAlias && read) nextBindings[checkoutAlias] = read.id
    const availableResources = choice?.grant ? [...resources.filter(grant => grant.id !== choice.grant?.id), choice.grant] : resources
    const writeGrants = eligibleRepositoryGrants(availableResources, 'pull-request', source, draftIssueTask)
    const suggestedGrant = defaultWriteGrant(writeGrants, source.repositoryGrantId)
    let unboundDeliveryAlias: string | undefined
    if (repositoryChanged && deliverySteps.length && !suggestedGrant) {
      // Other members' personal bindings are absent from this editor's bindings.
      const suffix = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
      unboundDeliveryAlias = repositoryAlias(bindings, '', `workflow-delivery-${suffix}`, deliveryAliasesWithout())
    }
    applyRepository(id, workflowCheckout(choice?.source, checkoutAlias), source, config => {
      const namedAlias = textValue(config.connection)
      const alias = namedAlias || pullRequestConnection
      const grantId = textValue(config.repositoryGrantId)
      const customAlias = namedAlias && namedAlias !== pullRequestConnection
      if (!repositoryChanged && (grantId || customAlias || bindings[alias])) return { ...config }
      if (repositoryChanged && !unchangedAliases.has(alias) && alias !== checkoutAlias) delete nextBindings[alias]
      const sameGrant = writeGrants.find(grant => grant.id === grantId)
      if (sameGrant) return { ...config, connection: undefined }
      if (suggestedGrant) return { ...config, connection: undefined,
        repositoryGrantId: suggestedGrant.id === source.repositoryGrantId ? undefined : suggestedGrant.id }
      if (!repositoryChanged) return { ...config }
      return { ...config, repositoryGrantId: undefined, connection: unboundDeliveryAlias }
    })
    setBindings(nextBindings)
    setConfirmedBindings(previous => ({
      ...(!repositoryChanged ? previous : {}),
      ...(checkoutAlias && read ? { [checkoutAlias]: read.id } : {}),
    }))
  }

  function chooseBinding(next: Bindings, alias: string) {
    setBindings(next)
    const connection = connections.find(candidate => candidate.id === next[alias])
    const confirmedId = connection?.authMode === 'key' && (connection.provider === 'github' || connection.provider === 'azure-devops') &&
      (connection.scope === 'personal' || project.role === 'owner') ? connection.id : undefined
    setConfirmedBindings(previous => ({
      ...Object.fromEntries(Object.entries(previous).filter(([name, id]) => name !== alias && next[name] === id)),
      ...(confirmedId ? { [alias]: confirmedId } : {}),
    }))
  }

  function deliveryAliasesWithout(id?: string) {
    const remaining = connectionAliases({ ...graph, nodes: graph.nodes.map(spec => spec.id === id
      ? { ...spec, config: { ...spec.config, mode: undefined } } : spec) }, repository ?? project.source)
    return new Set([...remaining.aliases.keys(), ...remaining.inactiveCouncilAliases])
  }

  function memberDeliveryBinding(node?: GraphNode): MemberDeliveryBinding | undefined {
    if (project.role === 'owner' || !node || !isPullRequestDelivery(node) || node.config.repositoryGrantId) return
    const source = repository ?? project.source
    const { checkoutGrant, inheritedGrant } = checkoutDeliveryGrants(resources, source, draftIssueTask, checkoutGrantId)
    const canUseImplicitAlias = !checkoutGrantId || (checkoutGrant && !inheritedGrant)
    const alias = textValue(node.config.connection) || (canUseImplicitAlias ? pullRequestConnection : undefined)
    if (alias) return { alias, sharedBySteps: deliveryAliasesWithout(node.id).has(alias) }
  }

  function setDeliveryAccess(id: string, choice?: DeliveryAccess) {
    const node = graph.nodes.find(spec => spec.id === id)
    if (!node || !isPullRequestDelivery(node)) return
    const connection = choice && 'connection' in choice ? choice.connection : undefined
    const grant = choice && 'grant' in choice ? choice.grant : undefined
    if (grant && !grant.ownerId) {
      setDeliveryConfig(id, undefined, grant.id)
      return
    }
    const next = { ...bindings }
    if (project.role !== 'owner') {
      if (grant) return
      if (!choice && node.config.repositoryGrantId) {
        const { eligibleGrants, inheritedGrant } = checkoutDeliveryGrants(resources, repository ?? project.source, draftIssueTask, checkoutGrantId)
        const currentGrant = eligibleGrants.find(item => item.id === node.config.repositoryGrantId)
        if (canResetProjectDeliveryGrant(currentGrant, inheritedGrant)) setDeliveryConfig(id)
        return
      }
      const memberBinding = memberDeliveryBinding(node)
      if (!memberBinding || memberBinding.sharedBySteps) return
      const { alias } = memberBinding
      if (connection?.scope === 'personal') next[alias] = connection.id
      else if (!connection && connections.some(item => item.id === next[alias] && item.scope === 'personal')) delete next[alias]
      else return
      chooseBinding(next, alias)
      return
    }
    const previousAlias = textValue(node.config.connection)
    const reserved = deliveryAliasesWithout(id)
    const ownAlias = previousAlias && previousAlias !== pullRequestConnection && !reserved.has(previousAlias) ? previousAlias : undefined
    const alias = connection ? ownAlias ?? repositoryAlias(next, connection.id, 'workflow-delivery', reserved) : undefined
    if (connection && alias) {
      next[alias] = connection.id
      chooseBinding(next, alias)
    } else if (ownAlias && next[ownAlias]) {
      delete next[ownAlias]
      chooseBinding(next, ownAlias)
    }
    setDeliveryConfig(id, alias, grant?.id)
  }

  function setDeliveryConfig(id: string, connection?: string, repositoryGrantId?: string) {
    editNode(id, spec => ({ ...spec, config: { ...spec.config, connection, repositoryGrantId } }))
  }

  function setRepositoryRef(id: string, ref?: string) {
    if (!repository) return
    const alias = textValue(graph.nodes.find(node => node.id === id)?.config.repositoryConnection) || undefined
    const source = { ...repository, ref }
    applyRepository(id, workflowCheckout(source, alias), source)
  }

  useLayoutEffect(() => {
    if (!dirty) return
    onDirtyChange(true)
    function preventUnload(event: BeforeUnloadEvent) {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', preventUnload)
    return () => {
      window.removeEventListener('beforeunload', preventUnload)
      onDirtyChange(false)
    }
  }, [dirty, onDirtyChange])

  useLayoutEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  function chooseNode(id: string) {
    setShowBindings(false)
    if (palette?.placement && palette.placement.source.id !== id) closePalette(false)
    setNodes(previous => previous.map(node => ({ ...node, selected: node.id === id })))
    setConnectionTarget('')
    setBranch('true')
    setEdgeError(undefined)
  }

  const openStepInspector = useEffectEvent((nodeId?: string) => {
    const step = nodes.find(node => node.id === nodeId) ?? nodes.find(node => node.data.spec.type === 'trigger')
    if (step) {
      chooseNode(step.id)
      window.requestAnimationFrame(() => inspector.current?.focus({ preventScroll: true }))
    }
    onStepFocus()
  })

  useLayoutEffect(() => {
    if (stepFocus) openStepInspector(stepFocus.nodeId)
  }, [stepFocus])

  const makeRoomForInspector = useEffectEvent(() => {
    const surface = canvasElement.current?.getBoundingClientRect()
    const panel = inspector.current?.getBoundingClientRect()
    if (!surface || !panel || panel.left < surface.right || !nodes.length || !canvas.viewportInitialized) return
    const bounds = canvas.getNodesBounds(nodes)
    const view = canvas.getViewport()
    const left = view.x + bounds.x * view.zoom
    const right = left + bounds.width * view.zoom
    const margin = 18
    if (left < 0 || right > panel.right - surface.left || right <= surface.width - margin || right - left > surface.width - 2 * margin) return
    void canvas.setViewport({ ...view, x: view.x + surface.width - margin - right })
  })

  useLayoutEffect(() => {
    if (inspectorOpen) makeRoomForInspector()
  }, [inspectorOpen])

  function openPalette(trigger: HTMLButtonElement, placement?: Placement) {
    paletteTrigger.current = trigger
    setPalette({ placement })
  }

  function closePalette(restoreFocus: boolean) {
    setPalette(undefined)
    if (restoreFocus) paletteTrigger.current?.focus({ preventScroll: true })
  }

  function onNodesChange(changes: NodeChange<CanvasNode>[]) {
    if (changes.some(change => change.type === 'select')) {
      setShowBindings(false)
      if (palette?.placement) closePalette(false)
    }
    changeNodes(changes)
  }

  function addNode({ type, action, provider }: StepChoice, position?: XYPosition, when?: GraphEdge['when']) {
    if (type === 'trigger' && hasTrigger) return
    const source = position ? undefined : palette?.placement?.source.id
    if (source && source !== linkedSource?.id) {
      closePalette(false)
      return
    }
    const { x, y } = position ?? stepPosition(nodes, source)
    const id = `step-${Date.now().toString(36)}-${nodes.length}`
    const item: GraphNode = {
      id, type, x, y, label: action?.label ?? nodeCatalog[type].title,
      config: action ? { action: action.id, version: action.version, inputs: {} } : defaults(type),
      ...(provider ? { actionProvider: provider } : {}),
    }
    setNodes(previous => [...previous.map(node => ({ ...node, selected: false })), { ...toCanvasNode(item), selected: true }])
    if (source) {
      setEdges(previous => [...previous, toCanvasEdge({ source, target: id, when }, [...graph.nodes, item])])
    }
    setConnectionTarget('')
    setShowBindings(false)
    setBranch('true')
    setEdgeError(undefined)
    closePalette(!position)
    if (!position) window.requestAnimationFrame(() => {
      const surface = canvasElement.current
      if (!surface) return
      const view = canvas.getViewport()
      const left = view.x + x * view.zoom
      const top = view.y + y * view.zoom
      const margin = 18
      const panX = Math.max(0, margin - left) - Math.max(0, left + 208 * view.zoom - surface.clientWidth + margin)
      const panY = Math.max(0, 64 - top) - Math.max(0, top + 82 * view.zoom - surface.clientHeight + margin)
      if (panX || panY) void canvas.setViewport({ ...view, x: view.x + panX, y: view.y + panY })
    })
  }

  function drop(event: DragEvent) {
    event.preventDefault()
    const type = event.dataTransfer.getData('application/devbox-node') as NodeType
    if (!nodeTypes.includes(type) || (type === 'action' && !actions.length)) return
    const position = canvas.screenToFlowPosition({ x: event.clientX, y: event.clientY })
    const payload = event.dataTransfer.getData('application/devbox-action')
    if (!payload) {
      addNode({ type }, position)
      return
    }
    if (type !== 'action') return
    try {
      const { id, version, provider } = readObject(payload)
      const action = actions.find(item => item.id === id && item.version === version)
      if (!action || (provider !== undefined && (typeof provider !== 'string' || !actionProviders(action).includes(provider)))) return
      addNode({ type, action, provider }, position)
    } catch { /* Ignore invalid drag data. */ }
  }

  function validEdge(source: string, target: string, when?: GraphEdge['when']) {
    if (!source || !target || source === target || graph.nodes.find(node => node.id === target)?.type === 'trigger') return false
    if (edges.some(edge => edge.source === source && edge.target === target && edge.data?.when === when)) return false
    const pending = [target]
    const visited = new Set<string>()
    while (pending.length) {
      const current = pending.pop()!
      if (current === source) return false
      if (visited.has(current)) continue
      visited.add(current)
      pending.push(...edges.filter(edge => edge.source === current).map(edge => edge.target))
    }
    return true
  }

  function handleWhen(handle: string | null | undefined) { return handle === 'true' || handle === 'false' ? handle : undefined }

  function connect({ source, target, sourceHandle }: CanvasConnection) {
    const when = handleWhen(sourceHandle)
    if (!validEdge(source, target, when)) {
      setEdgeError('Bu bağlantı zaten var, tetikleyiciye dönüyor veya bir döngü oluşturuyor.')
      return
    }
    setEdges(previous => [...previous, toCanvasEdge({ source, target, when }, graph.nodes)])
    setConnectionTarget('')
    setEdgeError(undefined)
  }

  function editNode(id: string, update: (spec: GraphNode) => GraphNode) {
    setNodes(previous => previous.map(node => {
      if (node.id !== id) return node
      const spec = update(node.data.spec)
      return { ...node, data: { spec }, ariaLabel: `${nodeCatalog[spec.type].title}: ${spec.label}` }
    }))
  }

  function removeNode(id: string) {
    setNodes(previous => previous.filter(node => node.id !== id))
    setEdges(previous => previous.filter(edge => edge.source !== id && edge.target !== id))
    clearJsonBuffers(new Set([id]))
    if (palette?.placement?.source.id === id) closePalette(false)
  }

  function setJsonBuffer(id: string, key: string, buffer?: JsonBuffer) {
    setJsonBuffers(previous => {
      const fields = { ...previous[id] }
      if (buffer) fields[key] = buffer
      else delete fields[key]
      return { ...previous, [id]: fields }
    })
  }

  function clearJsonBuffers(ids: Set<string>) {
    setJsonBuffers(previous => Object.fromEntries(Object.entries(previous).filter(([id]) => !ids.has(id))))
  }

  async function saveDraft() {
    if (invalidJson) throw new Error('Geçersiz JSON değerlerini düzeltin.')
    const draftName = name
    if (!draftName.trim()) throw new Error('Akış adını girin.')
    const confirmations = confirmedConnectionAliases.length ? confirmedConnectionAliases : undefined
    const connectionIds = confirmations || canonical(bindings) !== canonical(record.connectionIds ?? {}) ? bindings : undefined
    const saved = await request<Flow>(`${path}/draft`, 'PUT', {
      graph, name: draftName.trim(), revision: record.revision, connectionIds, confirmedConnectionAliases: confirmations,
    })
    const savedBindings = saved.connectionIds ?? {}
    setBindings(current => {
      const next = { ...current }
      for (const alias of new Set([...Object.keys(bindings), ...Object.keys(savedBindings)])) {
        if (current[alias] !== bindings[alias]) continue
        if (savedBindings[alias]) next[alias] = savedBindings[alias]
        else delete next[alias]
      }
      return next
    })
    if (confirmations) setConfirmedBindings(current => Object.fromEntries(Object.entries(current)
      .filter(([alias, id]) => !confirmations.includes(alias) || bindings[alias] !== id)))
    const submittedNodes = new Map(graph.nodes.map(node => [node.id, node]))
    const savedNodes = new Map(saved.graph.nodes.map(node => [node.id, node]))
    setNodes(current => current.map(node => {
      const submittedConfig = submittedNodes.get(node.id)?.config
      const savedConfig = savedNodes.get(node.id)?.config
      if (!savedConfig || canonical(savedConfig) === canonical(submittedConfig) ||
        canonical(node.data.spec.config) !== canonical(submittedConfig)) return node
      return { ...node, data: { spec: { ...node.data.spec, config: savedConfig } } }
    }))
    setRecord(saved)
    setName(current => current === draftName ? saved.name : current)
    setCorrectionMode(current => current === correctionMode ? saved.graph.correctionMode : current)
    setCorrectionRoundLimit(current => current === correctionRoundLimit ? saved.graph.correctionRoundLimit : current)
    return saved
  }

  async function publishDraft() {
    const next = dirty ? await saveDraft() : record
    const version = await request<Flow>(`${path}/publish`, 'POST', { revision: next.revision })
    setRecord(version)
    onPublished(version)
    return version
  }

  function publishAndLaunch() {
    setPublishingForLaunch(true)
    void action.act(async () => {
      try {
        const version = await publishDraft()
        if (!mounted.current || !version.publishedVersion) return
        if (usesGitHubIssueTask(version.graph.nodes)) {
          onDirtyChange(false)
          onOpenTriggers()
        } else onRun(version, version.publishedVersion)
      } finally {
        setPublishingForLaunch(false)
      }
    }, 'Akış yayımlandı.')
  }

  function closeInspector() {
    if (showBindings) {
      setShowBindings(false)
      bindingsTrigger.current?.focus({ preventScroll: true })
      return
    }
    chooseNode('')
    stepSelector.current?.focus({ preventScroll: true })
  }

  return <section className="editor flow-studio" aria-label="Akış düzenleyici">
    <header className="editor-heading">
      <div className="editor-name">
        <Button variant="ghost" size="icon" title="Akışlara dön" aria-label="Akışlara dön" className="editor-back" type="button" onClick={onBack}><ArrowLeft aria-hidden="true" /></Button>
        <div className="editor-title">
          <label className="sr-only" htmlFor="flow-name">Akış adı</label>
          <div className="editor-title-input">
            <Input id="flow-name" className="flow-name" value={name} maxLength={120} disabled={publishingForLaunch} onChange={event => setName(event.target.value)} />
            <Pencil size={13} aria-hidden="true" />
          </div>
          <div className="version-line">
            <span className={`flow-version ${record.publishedVersion ? 'published' : ''}`}><span className="version-dot" aria-hidden="true" />{record.publishedVersion ? `Yayında · v${record.publishedVersion}` : 'Taslak'}</span>
            {record.draftDiffersFromPublished && <span className="flow-unsaved">Yayımlanmamış kayıtlı taslak</span>}
            {dirty && <span className="flow-unsaved">Kaydedilmemiş değişiklikler</span>}
          </div>
        </div>
      </div>
      <div className="editor-actions">
        <Button variant="ghost" className="save-action" type="button" disabled={action.busy || invalidJson || !dirty} onClick={() => void action.act(async () => { await saveDraft() }, 'Taslak kaydedildi.')}><Save aria-hidden="true" /><span>Kaydet</span></Button>
        {project.role === 'owner' && <Button variant="outline" className="publish-action" type="button" disabled={action.busy || invalidJson} onClick={() => void action.act(async () => {
          await publishDraft()
        }, 'Akış yayımlandı.')}><Send aria-hidden="true" /><span>Yayımla</span></Button>}
        {project.role !== 'owner' && alternateLaunch && <span className="muted" role="status">Yalnızca proje sahipleri yayımlayabilir.</span>}
        {published.pending ? <span className="muted" role="status">Yayımlanan sürüm yükleniyor…</span>
          : published.error ? <Button className="run-action" type="button" variant="outline" onClick={published.reload}>Yayımlanan sürümü yeniden yükle</Button>
          : staleRelease ? <Button className="run-action" type="button" variant="outline" onClick={() => window.location.reload()}>Akışı yeniden yükle</Button>
          : startIssueTask ? <Button className="run-action" type="button" variant="outline" disabled={!record.publishedVersion || action.busy}
          title={record.publishedVersion ? undefined : 'Tetikleyiciyi ayarlamak için önce yayımlayın'}
          onClick={onOpenTriggers}><Radio aria-hidden="true" /><span>Tetikleyicileri aç</span></Button>
          : project.role !== 'owner' ? <span className="muted" role="status">Görevleri yalnızca proje sahipleri başlatabilir.</span>
          : <Button className="run-action" type="button" variant={alternateLaunch ? 'outline' : 'default'} disabled={!released || action.busy}
            onClick={() => onRun(record, alternateLaunch ? released?.version : undefined)}><Play aria-hidden="true" />
            <span>{alternateLaunch && released ? `Yayımlanan v${released.version} sürümünü çalıştır` : 'Görevi çalıştır'}</span></Button>}
        {alternateLaunch && !staleRelease && project.role === 'owner' && <Button className="run-action publish-launch" type="button"
          variant={released && startIssueTask ? 'outline' : 'default'} disabled={action.busy || invalidJson}
          onClick={publishAndLaunch}>{draftIssueTask ? <Radio aria-hidden="true" /> : <Play aria-hidden="true" />}
          <span>{draftIssueTask ? 'Yayımla ve tetikleyicileri aç' : 'Yayımla ve çalıştır'}</span></Button>}
      </div>
    </header>
    <Feedback error={invalidJson ? `Geçersiz JSON içeren adımları düzeltin. ${invalidNodes.map(node => node.label || node.id).join(', ')}.` : action.error || profilesError} success={action.success} />
    {published.error && <Feedback error={`Yayımlanan sürüm yüklenemedi. ${published.error}`} />}
    {staleRelease && <Feedback error="Bu akışın yayımlanan sürümü değişti. Güncel sürümü görmek için akışı yeniden yükleyin." />}
    {startIssueTask && released && !staleRelease && <GitHubAutomation key={`${released.version}/${publishedIssueRepository ?? ''}`}
      className="editor-start" projectId={project.id} flowId={record.id} publishedVersion={released.version}
      repository={publishedIssueRepository} owner={project.role === 'owner'}
      onConnections={onGitHubConnections} onTriggers={onOpenTriggers} onRun={onOpenRun}
      onWorkflow={() => {
        const triggerNode = nodes.find(node => node.data.spec.type === 'trigger')
        if (triggerNode) {
          chooseNode(triggerNode.id)
          window.requestAnimationFrame(() => inspector.current?.focus())
        }
      }} onRefreshWorkflow={() => window.location.reload()} />}
    {startIssueTask && !record.publishedVersion && <p className="editor-start muted"><GitHubIssueReadiness flow={record} /></p>}
    {released && alternateLaunch && draftIssueTask !== startIssueTask && <p className="editor-start muted">{draftIssueTask
      ? 'Taslağı yayımladığınızda akış yeni GitHub görevleriyle başlar. Mevcut sürüm elle çalıştırılabilir.'
      : 'Taslağı yayımladığınızda akışı elle çalıştırabilirsiniz.'}</p>}
    <div className="editor-work" inert={publishingForLaunch}>
      <div className="canvas-column">
        <div className="canvas-tools">
          <div className="palette-wrap">
            <div className="canvas-add-actions">
              <PaletteButton open={!!palette && !palette.placement} onClick={event => {
                if (palette && !palette.placement) closePalette(true)
                else openPalette(event.currentTarget)
              }} />
              {linkedSource && <Button type="button" variant="outline" className="add-linked" title="Sonraki adımı ekle" aria-label="Sonraki adımı ekle"
                aria-expanded={!!palette?.placement} aria-controls={palette?.placement ? 'step-palette' : undefined}
                onClick={event => {
                  if (palette?.placement) closePalette(true)
                  else openPalette(event.currentTarget, { source: linkedSource.data.spec, when: canBranch(linkedSource.data.spec.type) ? branch : undefined })
                }}><ArrowRight aria-hidden="true" /><span>Sonraki adım</span></Button>}
            </div>
            {palette && <StepPalette key={palette.placement?.source.id ?? 'free'} hasTrigger={hasTrigger} actions={actions} placement={palette.placement}
              onPlace={(choice, when) => addNode(choice, undefined, when)} onClose={() => closePalette(true)} />}
          </div>
          <div className="canvas-step-tools">
            <label className="canvas-step-selector">
              <span className="sr-only">Adım seç</span>
              <select ref={stepSelector} value={selected?.id ?? ''} onChange={event => chooseNode(event.target.value)}>
                <CompactSelectValue>{selected ? selected.data.spec.label || nodeCatalog[selected.data.spec.type].title : 'Adım seç'}</CompactSelectValue>
                <option value="">Adım seç</option>
                {nodes.map(node => <option key={node.id} value={node.id}>{node.data.spec.label || nodeCatalog[node.data.spec.type].title}</option>)}
              </select>
              <ChevronDown size={13} aria-hidden="true" />
            </label>
            <Button ref={bindingsTrigger} type="button" variant="outline" size="icon" className="canvas-bindings"
              aria-label="Kimlik bilgisi eşlemeleri" title="Kimlik bilgisi eşlemeleri" aria-expanded={showBindings}
              aria-controls={showBindings ? 'editor-inspector' : undefined}
              onClick={() => { closePalette(false); setShowBindings(open => !open) }}><Cable aria-hidden="true" /></Button>
          </div>
        </div>
        <section ref={canvasElement} className="canvas" aria-label="Akış tuvali" onDragOver={event => { event.preventDefault(); event.dataTransfer.dropEffect = 'move' }} onDrop={drop}>
          <ReactFlow<CanvasNode, CanvasEdge> nodes={nodes} edges={edges} onNodesChange={onNodesChange} onEdgesChange={changeEdges}
            nodeTypes={nodeRenderers} onConnect={connect}
            isValidConnection={connection => validEdge(connection.source, connection.target, handleWhen(connection.sourceHandle))}
            onNodeClick={(_, node) => { chooseNode(node.id); closePalette(false) }} onPaneClick={() => { chooseNode(''); closePalette(false) }}
            onNodesDelete={deleted => {
              const ids = new Set(deleted.map(node => node.id))
              setEdges(previous => previous.filter(edge => !ids.has(edge.source) && !ids.has(edge.target)))
              clearJsonBuffers(ids)
              if (palette?.placement && ids.has(palette.placement.source.id)) closePalette(false)
            }}
            colorMode={theme} connectionLineStyle={{ stroke: 'var(--editor-accent)', strokeWidth: 2 }}
            fitView fitViewOptions={fitOptions} minZoom={minZoom} maxZoom={maxZoom} deleteKeyCode={['Delete', 'Backspace']}
            ariaLabelConfig={{ 'node.a11yDescription.default': 'Bir adım seçmek için Enter veya Boşluk tuşuna basın. Ok tuşlarıyla taşıyın ve Delete tuşuyla silin.', 'edge.a11yDescription.default': 'Bağlantıyı seçmek için Enter veya Boşluk tuşuna basın. Delete tuşuyla silin.' }}>
            <Background variant={BackgroundVariant.Dots} gap={22} size={1.3} color="var(--canvas-grid-dot)" />
          </ReactFlow>
          {!nodes.length && <p className="canvas-empty">Adım ekle menüsünden bir tetikleyici seçin.</p>}
          <CanvasControls hasNodes={nodes.length > 0} />
          <span className="canvas-count" aria-live="polite">{nodes.length} adım <span> / </span>{edges.length} bağlantı</span>
        </section>
      </div>
      {inspectorOpen && <aside ref={inspector} tabIndex={-1} className="inspector" id="editor-inspector" aria-labelledby="editor-inspector-title" onKeyDown={event => {
        if (event.key !== 'Escape' || event.defaultPrevented || isInsideOpenSelect(event.target)) return
        closeInspector()
      }}>
        <header className="inspector-heading">
          {showBindings ? <Cable size={16} aria-hidden="true" /> : <Settings2 size={16} aria-hidden="true" />}
          <h2 id="editor-inspector-title">{showBindings ? 'Bağlantı eşlemeleri' : 'Adım ayarları'}</h2>
          <Button type="button" variant="ghost" size="icon" title="Paneli kapat" aria-label="Paneli kapat" onClick={closeInspector}><X aria-hidden="true" /></Button>
        </header>
        <div className="inspector-content">
          {showBindings ? <BindingFields graph={graph} source={repository ?? project.source}
            connections={draftIssueTask ? connections.filter(connection => connection.scope === 'project') : connections}
            bindings={bindings} onChange={chooseBinding} personalOnly={project.role !== 'owner'} />
          : selected && selectedItem && <div className="stack-compact inspector-step" key={selected.id}>
            <div className="inspector-step-type"><span className={`node-icon ${selectedItem.tone}`}><selectedItem.icon size={20} aria-hidden="true" /></span><p><strong>{selectedItem.title}</strong><small>{selectedItem.detail}</small></p></div>
            <label>Adım adı<Input value={selected.data.spec.label} maxLength={100} onChange={event => editNode(selected.id, spec => ({ ...spec, label: event.target.value }))} /></label>
            {selectedType === 'reviewer' && <div className="stack-compact">
              <label>Düzeltme modu<select aria-describedby="correction-mode-help" value={correctionMode ?? 'automatic'}
                onChange={event => setCorrectionMode(event.target.value === 'manual' ? 'manual' : 'automatic')}>
                <option value="automatic">Otomatik</option>
                <option value="manual">Manuel</option>
              </select></label>
              <p id="correction-mode-help" className="muted text-sm">{correctionMode === 'manual'
                ? 'Düzeltilebilir bir test veya inceleme sonucu alındığında, ilk düzeltme dahil her yeni tur için onayınız beklenir.'
                : 'Düzeltilebilir bir test veya inceleme sonucu alındığında kodlayıcı, testler ve inceleyici belirlenen sınıra kadar otomatik çalışır.'}</p>
              <label>Otomatik düzeltme turu sınırı<select aria-describedby="correction-round-limit-help" value={correctionRoundLimit ?? defaultCorrectionRoundLimit}
                onChange={event => setCorrectionRoundLimit(Number(event.target.value))}>
                {Array.from({ length: 10 }, (_, index) => index + 1).map(limit => <option key={limit} value={limit}>{limit === defaultCorrectionRoundLimit ? `${limit} (varsayılan)` : limit}</option>)}
              </select></label>
              <p id="correction-round-limit-help" className="muted text-sm">Ayarlar tüm akış için geçerlidir. İlk uygulama, test ve inceleme sayılmaz. Manuel modda otomatik devam etmeyi seçerseniz bu sınır uygulanır. Toplam düzeltme hakkı 10 turdur.</p>
            </div>}
            <NodeSettings node={selected.data.spec} issueTask={draftIssueTask} profiles={profiles} onConfig={config => editNode(selected.id, spec => ({ ...spec, config }))}
              onActionChange={(config, actionProvider) => editNode(selected.id, spec => ({ ...spec, config, actionProvider }))}
              actions={actions} resources={resources} onResources={onResources} subflows={subflows}
              project={project} repository={repository} repositoryConnections={repositoryConnections} bindings={bindings} canEditRepository={canEditRepository}
              checkoutGrantId={checkoutGrantId} accessDisabled={action.busy} onDeliveryAccess={choice => setDeliveryAccess(selected.id, choice)}
              memberBinding={memberDeliveryBinding(selected.data.spec)}
              preferPullRequest={graph.nodes.some(isPullRequestDelivery)}
              onRepository={choice => setRepository(selected.id, choice)}
              onRepositoryRef={ref => setRepositoryRef(selected.id, ref)}
              onRepositoryGrant={onRepositoryGrant} onOpenTriggers={onOpenTriggers}
              sources={ancestors(graph, selected.id)} buffers={jsonBuffers[selected.id] ?? {}} onBuffer={(key, buffer) => setJsonBuffer(selected.id, key, buffer)} />
            <details><summary>Konum</summary><div className="two-fields">{(['x', 'y'] as const).map(axis => <label key={axis}>{axis.toUpperCase()}<input type="number" step="1" value={Math.round(selected.position[axis])} onChange={event => {
              setNodes(previous => previous.map(node => node.id === selected.id ? { ...node, position: { ...node.position, [axis]: Number(event.target.value) } } : node))
            }} /></label>)}</div></details>
            <details><summary>Adım bağlantıları</summary><div className="stack-compact">
              {edges.filter(edge => edge.target === selected.id).map(edge => <div className="link-row" key={edge.id}>
                <span>{graph.nodes.find(node => node.id === edge.source)?.label} → Bu adım{edge.label && ` · ${edge.label}`}</span>
              </div>)}
              {edges.filter(edge => edge.source === selected.id).map(edge => <div className="link-row" key={edge.id}><span>{edge.label && `${edge.label} → `}{graph.nodes.find(node => node.id === edge.target)?.label}</span><button type="button" className="icon-button" aria-label={`Bağlantıyı kaldır: ${edge.target}`} onClick={() => setEdges(previous => previous.filter(item => item.id !== edge.id))}><Trash2 size={15} /></button></div>)}
              {canBranch(selected.data.spec.type) && <label>Çıkış<select value={branch} onChange={event => setBranch(event.target.value === 'false' ? 'false' : 'true')}><option value="true">{branchName(selected.data.spec.type, 'true')}</option><option value="false">{branchName(selected.data.spec.type, 'false')}</option></select></label>}
              <label>Hedef adım<select value={connectionTarget} onChange={event => setConnectionTarget(event.target.value)}><option value="">Hedef seçin</option>{nodes.filter(node => node.id !== selected.id && node.data.spec.type !== 'trigger').map(node => <option key={node.id} value={node.id}>{node.data.spec.label}</option>)}</select></label>
              <Button type="button" variant="outline" className="justify-self-start" disabled={!connectionTarget} onClick={() => connect({ source: selected.id, target: connectionTarget, sourceHandle: canBranch(selected.data.spec.type) ? branch ?? 'true' : 'out', targetHandle: 'in' })}><Cable aria-hidden="true" /> Bağla</Button>
              <Feedback error={edgeError} />
            </div></details>
            <Button variant="ghost" className="remove-step" type="button" onClick={() => { removeNode(selected.id); stepSelector.current?.focus({ preventScroll: true }) }}><Trash2 aria-hidden="true" /> Adımı kaldır</Button>
          </div>}
        </div>
      </aside>}
    </div>
  </section>
}
