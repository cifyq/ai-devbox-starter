import { useState } from 'react'
import { Check, X } from 'lucide-react'
import { displayDate, newRequestId } from './api'
import type { ClarificationAnswer, ClarificationRecord } from './api'
import { readAnswerDraft, saveAnswerDraft } from './form-drafts'
import type { readClarification } from './run-result'

export const staleQuestionMessage = 'Soru değişti. Çalıştırmayı yenileyip güncel soruyu inceleyin.'
const plain = { whiteSpace: 'pre-wrap' } as const

type Gate = NonNullable<ReturnType<typeof readClarification>>

/**
 * The coder's question and the owner's answer form. Everything the model wrote is plain text:
 * React escapes it and it is never turned into markup or links.
 */
export function ClarificationPanel({ userId, runId, nodeId, gate, cannotImplement, canAnswer, busy, onAnswer, onCancel }: {
  userId: string; runId: string; nodeId: string; gate: Gate; cannotImplement?: boolean; canAnswer: boolean; busy: boolean
  onAnswer: (answer: ClarificationAnswer) => void; onCancel: () => void
}) {
  const stored = readAnswerDraft(userId, runId, nodeId, gate.round)
  const [optionId, setOptionId] = useState(stored?.optionId && gate.options.some(option => option.id === stored.optionId) ? stored.optionId : undefined)
  const [text, setText] = useState(stored?.text ?? '')
  // Control characters other than newline and tab are never sent, so the server's text rule cannot reject a pasted answer.
  const trimmed = text.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, '').trim()
  const ready = Boolean(optionId || (gate.allowFreeText && trimmed))
  // The request id is created once per answer form and survives a reload, so a repeated submit is the same answer.
  const [requestId] = useState(() => stored?.requestId && stored.gateToken === gate.gateToken ? stored.requestId : newRequestId())

  function remember(next: { optionId?: string; text: string }) {
    saveAnswerDraft(userId, runId, nodeId, gate.round, { ...next, requestId, gateToken: gate.gateToken })
  }

  return <section className="panel pending-panel" aria-labelledby="clarification-title">
    <h2 id="clarification-title">Ajanın sorusu</h2>
    <p className="muted">Kodlayıcı devam etmeden önce bir karar bekliyor (Tur {gate.round}/{gate.maxRounds}).</p>
    {cannotImplement && <p className="muted" data-testid="clarification-cannot-implement">Kodlayıcı görevi bu haliyle uygulayamadı; seçiminize göre devam edecek.</p>}
    <p className="wrap-anywhere" style={plain} data-testid="clarification-question">{gate.question}</p>
    {canAnswer ? <form className="stack-compact" onSubmit={event => {
      event.preventDefault()
      if (!ready || busy) return
      onAnswer({ requestId, nodeId, gateToken: gate.gateToken, round: gate.round,
        ...(optionId ? { optionId } : {}), ...(gate.allowFreeText && trimmed ? { text: trimmed } : {}) })
    }}>
      {gate.options.length > 0 && <fieldset className="stack-compact" disabled={busy}>
        <legend className="sr-only">Seçenekler</legend>
        {gate.options.map(option => <label key={option.id} className="checkbox-row">
          <input type="radio" name="clarification-option" checked={optionId === option.id}
            onChange={() => { setOptionId(option.id); remember({ optionId: option.id, text }) }} />
          <span><strong style={plain}>{option.label}</strong>
            {option.description && <small className="muted wrap-anywhere" style={plain}> {option.description}</small>}</span>
        </label>)}
      </fieldset>}
      {gate.allowFreeText && <label>Kendi yanıtınız
        <textarea rows={3} maxLength={2000} disabled={busy} placeholder="Seçeneklerde olmayan bir yanıtı yazın" value={text}
          onChange={event => { setText(event.target.value); remember({ optionId, text: event.target.value }) }} /></label>}
      <div className="button-row">
        <button type="submit" className="button primary" disabled={busy || !ready}><Check size={17} aria-hidden="true" /> Yanıtla ve devam et</button>
        <button type="button" className="button secondary" disabled={busy} onClick={onCancel}><X size={17} aria-hidden="true" /> Çalıştırmayı iptal et</button>
      </div>
    </form> : <p className="muted">Yalnızca proje sahipleri yanıt verebilir.</p>}
  </section>
}

/** Answered questions of one coder step, oldest first. */
export function ClarificationHistory({ entries }: { entries: ClarificationRecord[] }) {
  if (!entries.length) return null
  return <section className="clarification-history" aria-label="Önceki yanıtlar">
    <h4>Önceki yanıtlar</h4>
    <ol className="stack-compact">
      {[...entries].sort((a, b) => a.round - b.round).map(entry => <li key={`${entry.nodeId}-${entry.round}`}>
        <p className="muted">Tur {entry.round}{entry.answeredBy ? ` · ${entry.answeredBy}` : ''}{entry.answeredAt ? ` · ${displayDate(entry.answeredAt)}` : ''}</p>
        <p className="wrap-anywhere" style={plain}>{entry.question.question}</p>
        <p className="wrap-anywhere" style={plain}><strong>{entry.answer.label ?? entry.answer.optionId}</strong>
          {entry.answer.text && <>{entry.answer.label || entry.answer.optionId ? ' · ' : ''}{entry.answer.text}</>}</p>
      </li>)}
    </ol>
  </section>
}
