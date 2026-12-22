import type { CSSProperties } from 'react'
import { Waypoints } from 'lucide-react'
import type { Graph, GraphNode } from './api'
import { nodeCatalog } from './catalog'

type PreviewNode = { spec: GraphNode; x: number; y: number }

function previewPositions(nodes: GraphNode[]): PreviewNode[] {
  const left = Math.min(...nodes.map(node => node.x))
  const right = Math.max(...nodes.map(node => node.x))
  const top = Math.min(...nodes.map(node => node.y))
  const bottom = Math.max(...nodes.map(node => node.y))
  const columns = Math.min(nodes.length, 4)

  if (left === right && top === bottom && nodes.length > 1) {
    const rows = Math.ceil(nodes.length / columns)
    return nodes.map((spec, index) => ({
      spec,
      x: 17 + (index % columns) * 66 / (columns - 1),
      y: rows === 1 ? 50 : 22 + Math.floor(index / columns) * 56 / (rows - 1),
    }))
  }

  return nodes.map(spec => ({
    spec,
    x: left === right ? 50 : 17 + (spec.x - left) / (right - left) * 66,
    y: top === bottom ? 50 : 22 + (spec.y - top) / (bottom - top) * 56,
  }))
}

export function WorkflowPreview({ graph }: { graph: Graph }) {
  const nodes = graph.nodes.filter(node => node && Object.hasOwn(nodeCatalog, node.type)
    && Number.isFinite(node.x) && Number.isFinite(node.y))
  if (!nodes.length) return <div className="featured-canvas preview-empty" aria-hidden="true"><Waypoints size={35} /></div>

  const points = previewPositions(nodes)
  const positions = new Map(points.map(point => [point.spec.id, point]))
  const iconOnly = points.length > 9 || points.some((point, index) =>
    points.slice(0, index).some(other => Math.abs(point.x - other.x) < 21 && Math.abs(point.y - other.y) < 24))
  const connections = graph.edges.flatMap(edge => {
    const from = edge && positions.get(edge.source)
    const to = edge && positions.get(edge.target)
    return from && to ? [{ from, to, when: edge.when }] : []
  })

  return <figure className="featured-canvas" aria-label="Akış önizlemesi">
    <div className={`preview-stage${iconOnly ? ' preview-dense' : ''}`} aria-hidden="true">
      {connections.map(({ from, to, when }, index) => <span
        key={index}
        className="workflow-preview-edge"
        data-branch={when}
        style={{ left: `${from.x}%`, top: `${from.y}%`, '--preview-dx': to.x - from.x, '--preview-dy': to.y - from.y } as CSSProperties}
      />)}
      {points.map(({ spec, x, y }) => {
        const { icon: Icon, tone, title } = nodeCatalog[spec.type]
        return <span key={spec.id} className="workflow-preview-node" title={spec.label} data-tone={tone}
          style={{ left: `${x}%`, top: `${y}%` }}>
          <Icon className="preview-node-icon" size={17} />
          <span className="preview-node-text"><small>{title}</small><strong>{spec.label || title}</strong></span>
        </span>
      })}
    </div>
    <ul className="sr-only" aria-label="Önizlemedeki adımlar ve bağlantılar">
      {nodes.map(node => {
        const outputs = connections.filter(edge => edge.from.spec.id === node.id)
        return <li key={node.id}>{node.label || nodeCatalog[node.type].title}
          {outputs.map(({ to, when }, index) => <span key={index}>
            {index ? ', ' : ' → '}{to.spec.label || nodeCatalog[to.spec.type].title}{when && (when === 'true' ? ' (doğru)' : ' (yanlış)')}
          </span>)}
        </li>
      })}
    </ul>
  </figure>
}
