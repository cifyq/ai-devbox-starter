import type { FormEventHandler, ReactNode } from 'react'
import { ArrowRight, Bot, GitBranch, PackageCheck } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { Flow, Graph } from './api'
import type { StartRunDraft } from './Runs'
import { Input } from '@/components/ui/input'
import { isJiraTaskGraph } from './catalog'
import { JiraKeyFields, JiraSourceToggle } from './JiraIntake'
import type { JiraIntakeState } from './JiraIntake'
import { StepForm } from './StepForm'
import type { FormStep } from './StepForm'
import { Feedback, Modal } from './ui'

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

export function TaskComposer({ title, description, onTaskChange, onSubmit, busy, disabled, blocked, action, detail, error,
  repository, branch, agent, delivery, children, savedFlows, selectedId, onSelectFlow, draftName, flowsPending, onConnections, onReset, onRetry, jira, notice, diffOnly, onEditFlow,
  canStart, open, step, onOpen, onClose, onStep }: {
  title: string; description: string; onTaskChange: (change: TaskChange) => void
  onSubmit: FormEventHandler<HTMLFormElement>; busy: boolean; disabled: boolean; blocked: boolean; action: string; detail: string; error?: string
  repository: string; branch?: string; agent: string; delivery: string; children?: ReactNode
  savedFlows: Flow[]; selectedId: string; onSelectFlow: (id: string) => void; draftName?: string; flowsPending?: boolean
  onConnections?: () => void; onReset?: () => void; onRetry?: () => void
  jira?: JiraIntakeState; notice?: ReactNode; diffOnly?: boolean; onEditFlow?: () => void
  canStart: boolean; open: boolean; step?: string; onOpen: () => void; onClose: () => void; onStep: (step: string) => void
}) {
  const selectedFlow = savedFlows.find(flow => flow.id === selectedId)
  const choosable = !draftName && (savedFlows.length > 0 || Boolean(selectedId))
  const pendingTask = title.trim() || (jira?.intake === 'jira' ? jira.preview?.title ?? jira.keyValue : '') || draftName

  const flowChoice = draftName ? <div className="task-flow-choice task-draft-name">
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
  </div>

  const steps: FormStep[] = [
    { id: 'task', title: 'Görev', blocked, content: <>
      {flowChoice}
      {jira && <JiraSourceToggle state={jira} />}
      {jira?.intake === 'jira' ? <JiraKeyFields state={jira} /> : <>
        <label>Görev başlığı<Input required maxLength={120} placeholder="Sepet toplamını düzelt"
          disabled={busy} value={title} onChange={event => onTaskChange({ title: event.target.value })} /></label>
        <label>Görev açıklaması ve kabul ölçütleri<textarea required rows={6}
          placeholder="Beklenen davranışı ve tamamlandığını nasıl doğrulayacağımızı yazın."
          disabled={busy} value={description} onChange={event => onTaskChange({ description: event.target.value })} /></label>
      </>}
    </> },
    ...(!draftName && !selectedFlow ? [{ id: 'settings', title: 'Ayarlar', content: children }] : []),
    { id: 'review', title: 'Onay', content: <>
      {jira?.intake !== 'jira' && <div className="task-review">
        <h3 className="wrap-anywhere">{title}</h3>
        <p className="wrap-anywhere">{description}</p>
      </div>}
      {jira?.intake === 'jira' && jira.preview && <p className="wrap-anywhere"><strong>{jira.preview.key}</strong> {jira.preview.title}</p>}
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
      {notice}
      <p aria-live="polite" className="muted">{detail}</p>
    </> },
  ]

  return <section className="task-composer" aria-labelledby="task-composer-title">
    <div className="task-composer-copy">
      <h2 id="task-composer-title">Ne yapılmasını istiyorsunuz?</h2>
      <p>{!canStart ? detail : pendingTask ? <>Yarım kalan görev: <strong className="wrap-anywhere">{pendingTask}</strong></>
        : 'Görevi yazın, ayarları seçin ve onaylayın. Çalıştırmadan önce her şeyi gözden geçirirsiniz.'}</p>
    </div>
    <Button type="button" size="lg" disabled={!canStart} onClick={onOpen}>{pendingTask ? 'Göreve devam et' : 'Görev ver'}<ArrowRight aria-hidden="true" /></Button>
    {!open && error && <Feedback error={error} onRetry={onRetry} />}
    {open && <Modal title="Görev ver" wide onClose={onClose} canClose={!busy}>
      <StepForm steps={steps} step={step ?? 'task'} onStep={onStep} onSubmit={onSubmit} busy={busy} submit={<>{action}<ArrowRight aria-hidden="true" /></>}
        submitDisabled={disabled} footer={<>
          {(!step || step === 'task') && blocked && !error && flowsPending && <p className="muted" role="status">{detail}</p>}
          <Feedback error={error} onRetry={onRetry} />
        </>} />
    </Modal>}
  </section>
}
