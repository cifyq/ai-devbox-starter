import type { GraphEdge, GraphNode, NodeType } from './api'
import type { LifecycleAction } from './LifecycleActions'

export type Placement = { source: GraphNode; when?: GraphEdge['when'] }
export type StepChoice = { type: NodeType; action?: LifecycleAction; provider?: string }

export function branchName(type: NodeType, branch: NonNullable<GraphEdge['when']>) {
  if (type === 'approval') return branch === 'true' ? 'Onay' : 'Ret'
  return branch === 'true' ? 'Doğru' : 'Yanlış'
}
