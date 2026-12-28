import { useState } from 'react'
import type { FormEventHandler, ReactNode } from 'react'
import { ArrowRight, Bot, GitBranch, PackageCheck } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { Flow, Graph } from './api'
import type { StartRunDraft } from './Runs'
import { Input } from '@/components/ui/input'
import { isJiraTaskGraph } from './catalog'
import { JiraKeyFields, JiraSourceToggle } from './JiraIntake'
import type { JiraIntakeState } from './JiraIntake'
import { Feedback } from './ui'

export function isManualTask(graph: Graph) {
  return isStrictManualTask(graph) || isJiraTaskGraph(graph)
}

function isStrictManualTask(graph: Graph) {
  const types = ['trigger', 'coder', 'test', 'reviewer', 'deliver']
  const steps = types.map(type => graph.nodes.find(node => node.type === type))
  const [trigger, , , , delivery] = steps
  return graph.nodes.length === steps.length && graph.edges.length === steps.length - 1 &&
    Boolean(trigger && !trigger.config.githubIssueTask && delivery &&
      ['draft-pr', 'merge-pr', 'diff'].includes(String(delivery.config.mode))) &&
    steps.every((step, index) => step && (index === 0 || graph.edges.some(edge =>
      edge.source === steps[index - 1]?.id && edge.target === step.id && !edge.when)))
}

export type TaskChange = Partial<Pick<StartRunDraft, 'title' | 'description' | 'intake' | 'jiraKey' | 'jiraPreview' | 'allowActive'>>

export function TaskComposer({ title, description, onTaskChange, onSubmit, busy, disabled, action, detail, error,
  repository, branch, agent, delivery, children, savedFlows, selectedId, onSelectFlow, draftName, flowsPending, onConnections, onReset, onRetry, jira, notice, diffOnly, onEditFlow }: {
  title: string; description: string; onTaskChange: (change: TaskChange) => void
  onSubmit: FormEventHandler<HTMLFormElement>; busy: boolean; disabled: boolean; action: string; detail: string; error?: string
  repository: string; branch?: string; agent: string; delivery: string; children?: ReactNode
  savedFlows: Flow[]; selectedId: string; onSelectFlow: (id: string) => void; draftName?: string; flowsPending?: boolean
  onConnections?: () => void; onReset?: () => void; onRetry?: () => void
  jira?: JiraIntakeState; notice?: ReactNode; diffOnly?: boolean; onEditFlow?: () => void
}) {
  const [settingsOpen, setSettingsOpen] = useState(false)
  const selectedFlow = savedFlows.find(flow => flow.id === selectedId)
  const choosable = !draftName && (savedFlows.length > 0 || Boolean(selectedId))
  return <section className="task-composer" aria-labelledby="task-composer-title">
    <h2 id="task-composer-title">Ne yapılmasını istiyorsunuz?</h2>
    <form className="task-composer-form" aria-busy={busy} onSubmit={onSubmit}>
      {draftName ? <div className="task-flow-choice task-draft-name">
        <p>Taslak akış: <strong>{draftName}</strong></p>
        {onReset && <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={onReset}>Başka görev hazırla</Button>}
      </div> : flowsPending ? <div className="task-flow-choice" data-testid="task-flow-loading">
        <p role="status">Görev akışları yükleniyor…</p>
      </div> : choosable && <div className="task-flow-choice" data-testid="task-flow-choice">
        <label>Görev akışı<select value={selectedId} disabled={busy} onChange={event => onSelectFlow(event.target.value)}>
          <option value="">Yeni görev akışı</option>
          {selectedId && !selectedFlow && <option value={selectedId} disabled>Seçilen akış kullanılamıyor</option>}
          {savedFlows.map(flow => <option value={flow.id} key={flow.id}>{flow.name} · v{flow.publishedVersion}</option>)}
        </select></label>
        <p className="task-flow-state" role="status">{selectedFlow
          ? <>Bu görev şu akışla çalışacak: <strong>{selectedFlow.name} · v{selectedFlow.publishedVersion}</strong></>
          : 'Bu görev için yeni bir görev akışı oluşturulacak.'}</p>
        {selectedFlow && onEditFlow && <button type="button" className="text-button" disabled={busy} onClick={onEditFlow}>Akışı düzenle</button>}
      </div>}
      <div className="task-composer-inputs">
        {jira && <JiraSourceToggle state={jira} />}
        {jira?.intake === 'jira' ? <JiraKeyFields state={jira} /> : <>
        <label>Görev başlığı<Input required maxLength={120} placeholder="Sepet toplamını düzelt"
          disabled={busy} value={title} onChange={event => onTaskChange({ title: event.target.value })} /></label>
        <label>Görev açıklaması ve kabul ölçütleri<textarea required rows={4}
          placeholder="Beklenen davranışı ve tamamlandığını nasıl doğrulayacağımızı yazın."
          disabled={busy} value={description} onChange={event => onTaskChange({ description: event.target.value })} /></label>
        </>}
      </div>
      <div className="task-composer-options">
        <dl className="task-composer-summary" aria-label="Görev ayarları özeti">
          <div><GitBranch aria-hidden="true" /><dt>Depo</dt><dd>{repository}{branch &&
            <small><span className="sr-only"> Dal </span><span>{branch}</span></small>}</dd></div>
          <div><Bot aria-hidden="true" /><dt>Ajan</dt><dd>{agent}
            {onConnections && <small><button type="button" className="text-button" onClick={onConnections}>Bağlantıları aç</button></small>}
          </dd></div>
          <div><PackageCheck aria-hidden="true" /><dt>Teslimat</dt><dd>{delivery}</dd></div>
        </dl>
        {diffOnly && <p className="muted text-sm task-delivery-note" role="status" data-testid="diff-delivery-note">
          <span>Bu akış depoya bir şey göndermez; yalnızca indirilebilir kod farkı hazırlar. Değiştirmek için akışın Teslim adımını düzenleyin.</span>
          {!selectedFlow && onEditFlow && <button type="button" className="text-button" disabled={busy} onClick={onEditFlow}>Akışı düzenle</button>}
        </p>}
        {!draftName && !selectedFlow && <details className="task-composer-settings" open={settingsOpen} onToggle={event => setSettingsOpen(event.currentTarget.open)}>
          <summary>Ayarları değiştir</summary>
          {settingsOpen && <div className="task-composer-fields">{children}</div>}
        </details>}
      </div>
      <div className="task-composer-footer">
        {notice}
        <Feedback error={error} onRetry={onRetry} />
        <p aria-live="polite" className="muted">{detail}</p>
        <Button type="submit" size="lg" disabled={busy || disabled}>{action}<ArrowRight aria-hidden="true" /></Button>
      </div>
    </form>
  </section>
}
