import { ExternalLink } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { JiraIssuePreview } from './api'
import { runStatusLabels } from './run-result'
import { Feedback } from './ui'

export const jiraKeyPattern = '[A-Z][A-Z0-9_]*-[1-9][0-9]*'
export const normalizeJiraKey = (value: string) => value.trim().toUpperCase()
export const validJiraKey = (value: string) => new RegExp(`^${jiraKeyPattern}$`).test(value)

export type JiraIntakeState = {
  projectKey: string
  intake: 'panel' | 'jira'
  keyValue: string
  preview?: JiraIssuePreview
  allowActive: boolean
  pending: boolean
  error?: string
  disabled: boolean
  onIntake: (intake: 'panel' | 'jira') => void
  onKey: (key: string) => void
  onFetch: () => void
  onAllowActive: (allow: boolean) => void
  onOpenRun?: (id: string) => void
}

export function JiraPreviewCard({ preview }: { preview: JiraIssuePreview }) {
  return <div className="jira-preview" data-testid="jira-preview">
    <strong>{preview.key} · {preview.title}</strong>
    <p className="muted text-sm">Tür: {preview.issueType || '—'} · Durum: {preview.status || '—'}</p>
    <a href={preview.url} target="_blank" rel="noreferrer" className="text-button">Jira’da aç <ExternalLink size={14} aria-hidden="true" /></a>
  </div>
}

export function ActiveRunWarning({ preview, allow, disabled, onAllow, onOpenRun }: {
  preview: JiraIssuePreview; allow: boolean; disabled?: boolean; onAllow?: (allow: boolean) => void; onOpenRun?: (id: string) => void
}) {
  if (!preview.activeRuns.length) return null
  return <div role="alert" className="muted text-sm">
    {preview.activeRuns.map(run => <p key={run.id}>{preview.key} için devam eden bir çalıştırma var ({runStatusLabels[run.status] ?? run.status}).{' '}
      {onOpenRun && <button type="button" className="text-button" onClick={() => onOpenRun(run.id)}>Çalıştırmayı aç</button>}</p>)}
    {onAllow ? <label className="checkbox-row"><input type="checkbox" checked={allow} disabled={disabled} onChange={event => onAllow(event.target.checked)} />
      Yine de yeni çalıştırma başlat</label> : allow && <p>Yine de yeni çalıştırma başlatılacak.</p>}
  </div>
}

export function JiraSourceToggle({ state }: { state: JiraIntakeState }) {
  return <fieldset className="segmented-field" disabled={state.disabled}>
    <legend>Görev kaynağı</legend>
    <div className="segmented">
    <label><input type="radio" name="jira-source" checked={state.intake === 'panel'} onChange={() => state.onIntake('panel')} /> Panelde yaz</label>
    <label><input type="radio" name="jira-source" checked={state.intake === 'jira'} onChange={() => state.onIntake('jira')} /> Jira’dan al</label>
    </div>
  </fieldset>
}

export function JiraKeyFields({ state }: { state: JiraIntakeState }) {
  const key = normalizeJiraKey(state.keyValue)
  return <div className="jira-key-fields">
    <label>Jira görev numarası<Input required placeholder="OPS-7" maxLength={64} pattern={jiraKeyPattern}
      disabled={state.disabled} value={state.keyValue} onChange={event => state.onKey(event.target.value.toUpperCase())} /></label>
    <p className="muted text-sm">Görev {state.projectKey} projesinden alınır. Sonuç bu göreve yorum olarak eklenir ve durumu güncellenir.</p>
    <Button type="button" variant="outline" disabled={state.disabled || state.pending || !validJiraKey(key)} onClick={state.onFetch}>
      {state.pending ? 'Jira’dan alınıyor…' : 'Görevi getir'}</Button>
    <Feedback error={state.error} />
    {state.preview && <>
      <JiraPreviewCard preview={state.preview} />
      <ActiveRunWarning preview={state.preview} allow={state.allowActive} disabled={state.disabled}
        onAllow={state.onAllowActive} onOpenRun={state.onOpenRun} />
    </>}
  </div>
}
