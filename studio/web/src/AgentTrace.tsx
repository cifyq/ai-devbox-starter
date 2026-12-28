import { useState } from 'react'
import { AlertTriangle } from 'lucide-react'
import type { AgentTrace as Trace, TraceEvent } from './api'
import { formatDuration, usageParts } from './run-result'
import './agent-trace.css'

const number = new Intl.NumberFormat('tr-TR')
const fileLabels: Record<string, string> = { read: 'Dosya okundu', search: 'Dosya arandı', add: 'Dosya eklendi', update: 'Dosya değiştirildi', change: 'Dosya değiştirildi', delete: 'Dosya silindi' }
const statusLabels: Record<string, string> = { completed: 'tamamlandı', failed: 'başarısız', declined: 'reddedildi', incomplete: 'yarım kaldı', unknown: 'bilinmiyor' }
const stopReasons: Record<string, string> = {
  error_max_budget_usd: 'Ajan maliyet sınırına ulaştı.', error_max_turns: 'Ajan tur sınırına ulaştı.', error_during_execution: 'Ajan çalışırken hata aldı.',
}
const phaseLabels: Record<string, string> = { commentary: 'ara not', final_answer: 'son yanıt' }

/** m:ss since the agent started. */
function offset(ms: number | null) {
  if (ms === null) return undefined
  const seconds = Math.floor(ms / 1000)
  return `+${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
}

function eventLabel(event: TraceEvent) {
  switch (event.kind) {
    case 'turn': return event.index !== undefined ? `Tur ${event.index}` : 'Tur'
    case 'message': return 'Ajan mesajı'
    case 'reasoning': return 'Düşünce'
    case 'command': return 'Komut'
    case 'file': return fileLabels[event.action ?? ''] ?? 'Dosya işlemi'
    case 'tool': return 'Araç'
    case 'error': return event.severity === 'warning' ? 'Uyarı' : 'Hata'
    case 'log': return event.level === 'error' ? 'Günlük · hata' : event.level === 'warning' ? 'Günlük · uyarı' : 'Günlük'
    case 'gap': return `${event.omitted ?? 0} olay gösterilmiyor`
  }
}

const severityWord = { error: 'Hata', warning: 'Uyarı', info: '' }

function EventBody({ event }: { event: TraceEvent }) {
  const meta = [event.status && event.status !== 'completed' ? statusLabels[event.status] ?? event.status : undefined,
    event.exitCode !== undefined && event.exitCode !== null ? `çıkış kodu ${event.exitCode}` : undefined,
    event.durationMs !== undefined ? formatDuration(event.durationMs) : undefined].filter(Boolean)
  switch (event.kind) {
    case 'turn': return <>
      {usageParts(event.inputTokens, event.outputTokens).map(part => <span key={part} className="trace-meta">{part}</span>)}
      {event.reasoningTokens ? <span className="trace-meta">{number.format(event.reasoningTokens)} akıl yürütme token</span> : null}
      {meta.length > 0 && <span className="trace-meta">{meta.join(' · ')}</span>}
      {event.text && <p className="trace-text">{stopReasons[event.text] ?? event.text}</p>}
    </>
    case 'message': return <>
      {event.phase && <span className="trace-meta">{phaseLabels[event.phase] ?? event.phase}</span>}
      {event.text && <p className="trace-text">{event.text}</p>}
    </>
    case 'command': return <>
      {event.command && <code className="trace-code">{event.command}</code>}
      {meta.length > 0 && <span className="trace-meta">{meta.join(' · ')}</span>}
      {event.output && <details className="trace-output"><summary>Komut çıktısı</summary><pre>{event.output}</pre></details>}
    </>
    case 'tool': return <>
      {event.name && <code className="trace-code">{event.name}</code>}
      {meta.length > 0 && <span className="trace-meta">{meta.join(' · ')}</span>}
      {event.input && <code className="trace-code">{event.input}</code>}
      {event.text && <p className="trace-text">{event.text}</p>}
    </>
    case 'file': return <>
      {event.paths?.map((path, index) => <code key={index} className="trace-code">{path}</code>)}
      {event.pattern && <code className="trace-code">{event.pattern}</code>}
    </>
    case 'error': return <>
      {event.source && <span className="trace-meta">{event.source === 'tool' ? 'araç' : 'ajan'}</span>}
      {event.text && <p className="trace-text">{stopReasons[event.text] ?? event.text}</p>}
    </>
    case 'log': return <>
      {event.target && <code className="trace-code">{event.target}</code>}
      {event.repeat && event.repeat > 1 ? <span className="trace-meta">× {event.repeat}</span> : null}
      {event.text && <p className="trace-text">{event.text}</p>}
    </>
    case 'reasoning': return event.text ? <p className="trace-text">{event.text}</p> : null
    case 'gap': return null
  }
}

/** The agent session of a coder step. Everything is rendered as plain text: no links, no markup, no ANSI. */
export function AgentTrace({ trace }: { trace: Trace }) {
  const [problemsOnly, setProblemsOnly] = useState(false)
  const { totals } = trace
  const summary = [`Ajan oturumu`, `${number.format(totals.events)} olay`, totals.commands > 0 && `${number.format(totals.commands)} komut`,
    totals.errors > 0 && `${number.format(totals.errors)} hata`,
    ...usageParts(totals.inputTokens || totals.outputTokens ? totals.inputTokens : undefined, totals.inputTokens || totals.outputTokens ? totals.outputTokens : undefined, totals.costUsd)]
    .filter(Boolean).join(' · ')
  const shown = problemsOnly ? trace.events.filter(event => event.severity !== 'info' || event.kind === 'gap') : trace.events
  const stats = [['Tur', totals.turns], ['Komut', totals.commands], ['Başarısız komut', totals.failedCommands], ['Değişen dosya', totals.filesChanged],
    ['Hata', totals.errors], ['Uyarı', totals.warnings]].filter(([, value]) => Number(value) > 0)
  return <details className="agent-trace" data-testid="agent-trace">
    <summary><span className="trace-summary-text">{summary}</span>
      {totals.errors > 0 && <span className="trace-badge" data-testid="agent-trace-error"><AlertTriangle size={14} aria-hidden="true" /> Hata</span>}</summary>
    <div className="trace-body">
      <dl className="trace-stats">
        {trace.cli && <div><dt>Ajan</dt><dd>{trace.cli}{trace.model ? ` · ${trace.model}` : ''}</dd></div>}
        {trace.durationMs !== undefined && <div><dt>Süre</dt><dd>{formatDuration(trace.durationMs)}</dd></div>}
        {stats.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{number.format(Number(value))}</dd></div>)}
      </dl>
      {trace.truncated && <p className="muted" data-testid="agent-trace-truncated">Kayıt sınırlar nedeniyle kısaltıldı.</p>}
      <button type="button" className="button secondary trace-filter" aria-pressed={problemsOnly} onClick={() => setProblemsOnly(value => !value)}>
        Yalnızca hatalar ve uyarılar</button>
      <ol aria-label="Ajan oturumu olayları" className="trace-events">
        {shown.map((event, index) => <li key={`${event.seq}-${index}`} className="trace-event" data-severity={event.severity} data-kind={event.kind}>
          {event.kind === 'gap' ? <span className="trace-label">{eventLabel(event)}</span> : <>
            <div className="trace-head">
              {offset(event.t) && <span className="trace-offset">{offset(event.t)}</span>}
              {event.severity !== 'info' && <><AlertTriangle size={14} aria-hidden="true" /><span className="sr-only">{severityWord[event.severity]}: </span></>}
              <span className="trace-label">{eventLabel(event)}</span>
            </div>
            <div className="trace-content"><EventBody event={event} /></div></>}
        </li>)}
        {!shown.length && <li className="muted">Gösterilecek olay yok.</li>}
      </ol>
    </div>
  </details>
}
