import { useState } from 'react'
import { Check, MessageSquareText, X } from 'lucide-react'
import { DecisionCard, DecisionChoice } from './Decision'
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
export function ClarificationPanel({ userId, runId, nodeId, gate, canAnswer, busy, onAnswer, onCancel }: {
  userId: string; runId: string; nodeId: string; gate: Gate; canAnswer: boolean; busy: boolean
  onAnswer: (answer: ClarificationAnswer) => void; onCancel: () => void
}) {
  const stored = readAnswerDraft(userId, runId, nodeId, gate.round)
  const repair = gate.questionSource === 'repair_cannot_implement'
  const unsupported = gate.questionSource === 'unsupported_operation'
  // A repair question with a single option (explain only) has nothing to choose, so that option starts selected.
  const [optionId, setOptionId] = useState(stored?.optionId && gate.options.some(option => option.id === stored.optionId) ? stored.optionId
    : repair && gate.options.length === 1 ? gate.options[0].id : undefined)
  const [text, setText] = useState(stored?.text ?? '')
  // Control characters other than newline and tab are never sent, so the server's text rule cannot reject a pasted answer.
  const trimmed = text.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, '').trim()
  // Typed text without a selection is an explanation. An explanation without text would send the coder nothing new.
  const chosen = repair ? optionId ?? (trimmed ? 'explain' : undefined) : optionId
  const ready = repair ? chosen === 'skip-finding' || (chosen === 'explain' && Boolean(trimmed))
    : Boolean(optionId || (gate.allowFreeText && trimmed))
  // The request id is created once per answer form and survives a reload, so a repeated submit is the same answer.
  const [requestId] = useState(() => stored?.requestId && stored.gateToken === gate.gateToken ? stored.requestId : newRequestId())

  const consequence = repair && chosen === 'skip-finding' ? 'Bulgular düzeltilmeden kaydedilir ve akış teslime doğru devam eder.'
    : repair && chosen === 'explain' ? 'Kodlayıcı açıklamanızla düzeltmeyi yeniden dener.'
    : ready ? 'Kodlayıcı yanıtınızla kaldığı yerden devam eder.'
    : gate.options.length ? 'Bir seçenek seçin; kodlayıcı buna göre devam eder.' : 'Yanıtınızı yazın; kodlayıcı buna göre devam eder.'

  function remember(next: { optionId?: string; text: string }) {
    saveAnswerDraft(userId, runId, nodeId, gate.round, { ...next, requestId, gateToken: gate.gateToken })
  }

  const unsupportedReport = unsupported && gate.report
  return <DecisionCard labelId="clarification-title" icon={<MessageSquareText size={20} />} title="Ajanın sorusu"
    asker={`Kodlayıcı devam etmeden önce bir karar bekliyor (Tur ${gate.round}/${gate.maxRounds}).`}
    context={<>
      {gate.questionSource === 'cannot_implement' && <p className="muted" data-testid="clarification-cannot-implement">Kodlayıcı görevi bu haliyle uygulayamadı; seçiminize göre devam edecek.</p>}
      {repair && <p className="muted" data-testid="clarification-repair-note">Kodlayıcı inceleme düzeltmesini yapamadı (düzeltme turu {gate.correctionRound ?? '?'}). Bulguları atlayıp teslime devam edebilir ya da nasıl düzeltileceğini açıklayabilirsiniz.</p>}
      {unsupported && <p className="muted" data-testid="clarification-unsupported">Rapor yalnızca öneridir ve bu çalıştırmada uygulanmaz. İşlemi raporu inceleyerek kendiniz yapabilir, ardından çalıştırmayı iptal edebilirsiniz.</p>}
      <p className="wrap-anywhere clarification-question" style={plain} data-testid="clarification-question">{gate.question}</p>
      {unsupportedReport && <section aria-label="Kodlayıcının raporu" className="clarification-report" data-testid="clarification-report">
        <h3>Kodlayıcının raporu</h3>
        <p className="wrap-anywhere" style={plain}>{gate.report}</p>
      </section>}
      {repair && gate.findings.length > 0 && <section aria-label="İnceleme bulguları" className="clarification-report" data-testid="clarification-findings">
        <h3>İnceleme bulguları</h3>
        <ul className="stack-compact">{gate.findings.map((finding, index) => <li key={index} className="wrap-anywhere" style={plain}>{finding}</li>)}</ul>
      </section>}
    </>}
    note={!canAnswer && 'Yalnızca proje sahipleri yanıt verebilir.'}>
    {canAnswer && <form className="decision-body" onSubmit={event => {
      event.preventDefault()
      if (!ready || busy) return
      onAnswer({ requestId, nodeId, gateToken: gate.gateToken, round: gate.round,
        ...(chosen ? { optionId: chosen } : {}), ...(gate.allowFreeText && trimmed ? { text: trimmed } : {}) })
    }}>
      {gate.options.length > 0 && <fieldset className="decision-options clarification-options" disabled={busy}>
        <legend className="sr-only">Seçenekler</legend>
        {gate.options.map(option => <label key={option.id} className="delivery-card" data-selected={optionId === option.id ? 'true' : undefined}>
          <input type="radio" name="clarification-option" checked={optionId === option.id}
            onChange={() => { setOptionId(option.id); remember({ optionId: option.id, text }) }} />
          <span className="delivery-card-body"><strong style={plain}>{option.label}</strong>
            {option.description && <span className="wrap-anywhere" style={plain}> {option.description}</span>}</span>
        </label>)}
      </fieldset>}
      {gate.allowFreeText && <label>{repair ? 'Açıklamanız' : 'Kendi yanıtınız'}
        <textarea rows={3} maxLength={2000} disabled={busy} required={repair && chosen === 'explain'}
          placeholder={repair ? 'Kodlayıcı bu düzeltmeyi nasıl yapmalı?' : 'Seçeneklerde olmayan bir yanıtı yazın'} value={text}
          onChange={event => { setText(event.target.value); remember({ optionId, text: event.target.value }) }} /></label>}
      {repair && optionId === 'skip-finding' && <p className="muted" data-testid="clarification-skip-hint">Atlanan bulgular çalıştırma kaydında ve çekme isteği açıklamasında gösterilir.</p>}
      <div className="decision-actions">
        <DecisionChoice type="submit" tone="primary" icon={<Check size={17} aria-hidden="true" />} label="Yanıtla ve devam et" disabled={busy || !ready}
          consequence={consequence} />
        <DecisionChoice tone="secondary" icon={<X size={17} aria-hidden="true" />} label="Çalıştırmayı iptal et" disabled={busy} onClick={onCancel}
          consequence="Çalıştırma iptal edilir. Tamamlanan adımlar geçmişte kalır." />
      </div>
    </form>}
  </DecisionCard>
}

/** Answered questions of one coder step, oldest first. */
export function ClarificationHistory({ entries }: { entries: ClarificationRecord[] }) {
  if (!entries.length) return null
  return <section className="clarification-history" aria-label="Önceki yanıtlar">
    <h4>Önceki yanıtlar</h4>
    <ol className="stack-compact">
      {[...entries].sort((a, b) => a.round - b.round).map(entry => <li key={`${entry.nodeId}-${entry.round}`}>
        <p className="muted">Tur {entry.round}{entry.answeredBy ? ` · ${entry.answeredBy}` : ''}{entry.answeredAt ? ` · ${displayDate(entry.answeredAt)}` : ''}
          {entry.answer.auto && <> <span className="subtle-badge" data-testid="auto-answer-badge">otomatik</span></>}</p>
        <p className="wrap-anywhere" style={plain}>{entry.question.question}</p>
        {entry.question.report && <details><summary>Kodlayıcının raporu</summary><p className="wrap-anywhere" style={plain} data-testid="history-report">{entry.question.report}</p></details>}
        <p className="wrap-anywhere" style={plain}><strong>{entry.answer.label ?? entry.answer.optionId}</strong>
          {entry.answer.text && <>{entry.answer.label || entry.answer.optionId ? ' · ' : ''}{entry.answer.text}</>}</p>
      </li>)}
    </ol>
  </section>
}
