import { useId, useState } from 'react'
import type { ReactNode } from 'react'
import { Check, FileDiff, ShieldCheck, X } from 'lucide-react'
import type { Artifact, Graph, GraphNode, Step } from './api'
import { nodeCatalog } from './catalog'
import { outputRecord, readAgentEvidence } from './run-result'
import './decision.css'

const plain = { whiteSpace: 'pre-wrap' } as const
const summaryLimit = 320

/**
 * One layout for every question the run asks its owner: header (icon, title, who is asking), context, the decision and its actions.
 * `labelId` is the id of the title, so the region has an accessible name.
 */
export function DecisionCard({ labelId, icon, title, asker, context, children, actions, note }: {
  labelId: string; icon: ReactNode; title: string; asker?: ReactNode; context?: ReactNode; children?: ReactNode; actions?: ReactNode; note?: ReactNode
}) {
  return <section className="decision-card" aria-labelledby={labelId}>
    <header className="decision-header">
      <span className="decision-icon" aria-hidden="true">{icon}</span>
      <div className="decision-heading"><h2 id={labelId}>{title}</h2>{asker && <p className="decision-asker">{asker}</p>}</div>
    </header>
    {context && <div className="decision-context">{context}</div>}
    {(children || actions) && <div className="decision-body">
      {children}
      {actions && <div className="decision-actions">{actions}</div>}
    </div>}
    {note && <p className="decision-note">{note}</p>}
  </section>
}

/** A decision button with the one-line consequence of choosing it, read out together with the button. */
export function DecisionChoice({ consequence, tone = 'secondary', icon, label, disabled, onClick, type = 'button' }: {
  consequence: string; tone?: 'primary' | 'secondary' | 'danger'; icon?: ReactNode; label: string; disabled?: boolean; onClick?: () => void; type?: 'button' | 'submit'
}) {
  const id = useId()
  return <div className="decision-choice" data-tone={tone}>
    <button type={type} className={`button ${tone}`} disabled={disabled} aria-describedby={id} onClick={onClick}>{icon}{label}</button>
    <p id={id} className="decision-consequence">{consequence}</p>
  </div>
}

const reviewVerdicts = { request_changes: 'İnceleme: değişiklik istendi', approve: 'İnceleme: onaylandı' } as const

/** Facts one step's own output holds. Nothing here is requested from the server. */
export function readProposal(output: unknown) {
  const record = outputRecord(output)
  const agent = readAgentEvidence(record)
  const artifacts = Array.isArray(record?.artifacts) ? record.artifacts as Artifact[] : []
  const diffs = artifacts.filter(artifact => artifact && (artifact.type === 'diff' || artifact.name?.endsWith('.patch')) && typeof artifact.content === 'string')
  const files = new Set<string>()
  for (const diff of diffs) for (const line of (diff.content as string).split('\n')) {
    const named = /^diff --git a\/(.+?) b\//.exec(line)
    if (named) files.add(named[1])
  }
  const verification = (Array.isArray(record?.verification) ? record.verification : []).flatMap(item => {
    const check = outputRecord(item)
    return typeof check?.passed === 'boolean' ? [check.passed] : []
  })
  const checks = [...(agent?.tests ?? []).map(test => test.exitCode === 0), ...verification]
  const verdict = record?.verdict === 'request_changes' || record?.verdict === 'approve' ? reviewVerdicts[record.verdict] : undefined
  return { summary: agent?.summary, hasDiff: diffs.length > 0, files,
    passed: checks.filter(Boolean).length, failed: checks.filter(passed => !passed).length, verdict }
}

/** The nearest coder, test and reviewer steps the waiting step depends on, found by walking the graph edges backwards. */
export function upstreamEvidence(graph: Graph, steps: Record<string, Step>, pendingId: string) {
  const byId = new Map(graph.nodes.map(node => [node.id, node]))
  const seen = new Set([pendingId])
  const found: GraphNode[] = []
  for (let queue = [pendingId]; queue.length;) {
    const next: string[] = []
    for (const id of queue) for (const edge of graph.edges) {
      if (edge.target !== id || seen.has(edge.source)) continue
      seen.add(edge.source)
      const node = byId.get(edge.source)
      if (!node) continue
      if ((node.type === 'coder' || node.type === 'test' || node.type === 'reviewer') && steps[node.id]?.output != null) found.push(node)
      next.push(node.id)
    }
    queue = next
  }
  return found.sort((a, b) => graph.nodes.indexOf(a) - graph.nodes.indexOf(b))
}

/** Bounded text with a toggle, so a long proposal never pushes the decision off the screen. */
function Expandable({ text }: { text: string }) {
  const [open, setOpen] = useState(false)
  const id = useId()
  const long = text.length > summaryLimit || text.split('\n').length > 5
  return <div className="decision-summary">
    <p id={id} className="wrap-anywhere" data-clamped={long && !open ? 'true' : undefined} style={plain}>{text}</p>
    {long && <button type="button" className="text-button" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>{open ? 'Daha az göster' : 'Tamamını göster'}</button>}
  </div>
}

const cancels = 'Çalıştırma iptal edilir.'

/** What Onayla and Reddet do. A rejection only branches on a plain approval node with a false edge outside a correction round. */
export function approvalConsequences(node: GraphNode | undefined, graph: Graph, correctionCycle?: number) {
  if (correctionCycle) return { approve: 'Düzeltilen sürüm kabul edilir ve akış devam eder.', reject: cancels }
  if (node?.type === 'deliver') return { approve: node.config.mode === 'approved-pr' ? 'Çekme isteği açılır.' : 'Teslimat adımı çalışır.', reject: cancels }
  if (node?.type === 'approval' && graph.edges.some(edge => edge.source === node.id && edge.when === 'false'))
    return { approve: 'Akış onay yolundan devam eder.', reject: 'Akış ret yolundan devam eder.' }
  return { approve: 'Akış sonraki adıma geçer.', reject: cancels }
}

export function ApprovalDecision({ node, graph, steps, prompt, correctionCycle, snapshot, runStep, note, onNote, onDecide, canDecide, disabled }: {
  node?: GraphNode; graph: Graph; steps: Record<string, Step>; prompt: string; correctionCycle?: number; snapshot: string
  runStep: string; note: string; onNote: (value: string) => void; onDecide: (approved: boolean) => void; canDecide: boolean; disabled: boolean
}) {
  const catalog = node && nodeCatalog[node.type]
  const label = node?.label || runStep
  const consequences = approvalConsequences(node, graph, correctionCycle)
  const own = readProposal(steps[runStep]?.output)
  const sources = [...(node && (node.type === 'coder' || node.type === 'test' || node.type === 'reviewer') ? [node] : []), ...upstreamEvidence(graph, steps, runStep)]
    .map(source => ({ node: source, ...readProposal(steps[source.id]?.output) }))
  // Only the coder's own report is a proposal. A delivery or approval step's summary is the engine's, not the agent's.
  const summary = sources.find(source => source.node.type === 'coder' && source.summary)
  const files = new Set([...own.files, ...sources.flatMap(source => [...source.files])])
  const passed = sources.reduce((sum, source) => sum + source.passed, 0)
  const failed = sources.reduce((sum, source) => sum + source.failed, 0)
  const verdict = sources.find(source => source.node.type === 'reviewer')?.verdict
  const blockedCount = sources.filter(source => source.node.type === 'reviewer').reduce((sum, source) => {
    const items = (steps[source.node.id]?.output as { environmentBlocked?: unknown } | null | undefined)?.environmentBlocked
    return sum + (Array.isArray(items) ? items.filter(item => typeof item === 'string' && item.trim()).length : 0)
  }, 0)
  const evidence = [
    files.size > 0 && `${files.size} dosya değişti`,
    passed + failed > 0 && (failed ? `${passed} test geçti, ${failed} test başarısız` : `${passed} test geçti`),
    verdict,
  ].filter((item): item is string => Boolean(item))
  const links = [...(own.hasDiff ? [{ id: runStep, text: 'Kod farkını incele' }] : []),
    ...sources.filter(source => source.node.id !== runStep).map(source => ({ id: source.node.id, text: `${source.node.label || source.node.id} kanıtlarını incele` }))]
  const sha = snapshot
  return <DecisionCard labelId="approval-title" icon={<ShieldCheck size={20} />} title="Onay gerekiyor"
    asker={<>Karar bekleyen adım: <strong>{catalog ? `${catalog.title}${label !== catalog.title ? ` · ${label}` : ''}` : label}</strong></>}
    context={<>
      {prompt && <p className="wrap-anywhere" style={plain}>{prompt}</p>}
      {summary?.summary ? <section aria-label="Önerilen değişikliğin özeti"><h3>Ajanın önerisi · {summary.node.label || summary.node.id}</h3><Expandable text={summary.summary} /></section>
        : !prompt && evidence.length + links.length === 0 && <p className="muted">Bu adım karar için bir özet bırakmadı.</p>}
      {evidence.length + links.length > 0 && <ul className="decision-evidence" aria-label="Kanıt özeti">
        {evidence.map(item => <li key={item} data-failed={item.includes('başarısız') ? 'true' : undefined}>{item}</li>)}
        {links.map(link => <li key={link.id}><a className="text-button" href={`#run-step-${encodeURIComponent(link.id)}`}>
          <FileDiff size={15} aria-hidden="true" />{link.text}</a></li>)}
      </ul>}
      {blockedCount > 0 && <p className="muted" data-testid="decision-environment-blocked">İnceleyici {blockedCount} maddeyi ortam kısıtı olarak işaretledi.</p>}
      {(correctionCycle || sha) && <p className="decision-meta wrap-anywhere">{correctionCycle ? `Düzeltme turu ${correctionCycle}` : ''}{correctionCycle && sha ? ' · ' : ''}{sha && <>Git sürümü <code>{sha}</code></>}</p>}
    </>}
    note={!canDecide && 'Bu çalıştırmayı başlatan kullanıcı veya proje sahibi karar verebilir.'}
    actions={canDecide && <>
      <DecisionChoice tone="primary" icon={<Check size={17} aria-hidden="true" />} label="Onayla" consequence={consequences.approve} disabled={disabled} onClick={() => onDecide(true)} />
      <DecisionChoice tone="secondary" icon={<X size={17} aria-hidden="true" />} label="Reddet" consequence={consequences.reject} disabled={disabled} onClick={() => onDecide(false)} />
    </>}>
    {canDecide && <label className="decision-note-field">Karar notu (isteğe bağlı)<textarea rows={2} value={note} onChange={event => onNote(event.target.value)} /></label>}
  </DecisionCard>
}
