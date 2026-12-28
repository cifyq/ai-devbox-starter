import { useEffect, useState } from 'react'
import { formatDuration, isoDuration, readRunTiming, readStepTiming } from './run-result'
import { displayDate } from './api'

function useNow(enabled: boolean) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!enabled) return
    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [enabled])
  return now
}

/** Round 0 (the initial attempt) of a repair history has no chip on purpose: its time is the step's own chip above the history. */
/** The duration chip of a step or correction round: closed time, a live counter while running, or "süre bilinmiyor". */
export function StepDuration({ spans, nodeId, runActive, round }: { spans: unknown; nodeId: string; runActive: boolean; round?: number }) {
  const timing = readStepTiming(spans, nodeId, runActive, round)
  const now = useNow(Boolean(timing?.running))
  if (!timing) return null
  const live = timing.runningSince !== undefined ? Math.max(0, now - timing.runningSince) : undefined
  const parts = [live !== undefined ? `sürüyor · ${formatDuration(live)}` : timing.closed ? formatDuration(timing.durationMs) : undefined,
    timing.attempts > 1 && round === undefined ? `${timing.attempts} deneme` : undefined,
    timing.unknown ? 'süre bilinmiyor' : undefined].filter(Boolean)
  const title = [`Başladı ${displayDate(timing.startedAt)}`, timing.finishedAt && !timing.running ? `Bitti ${displayDate(timing.finishedAt)}` : undefined].filter(Boolean).join(' · ')
  return <time className="step-duration" dateTime={live === undefined && timing.closed ? isoDuration(timing.durationMs) : undefined} title={title}
    data-running={timing.running ? 'true' : undefined}>{parts.join(' · ')}</time>
}

/** "Toplam süre" and "İşlem süresi" rows of the run details. Nothing for runs recorded before spans existed. */
export function RunTotals({ spans, createdAt, active }: { spans: unknown; createdAt: string; active: boolean }) {
  const timing = readRunTiming(spans, createdAt)
  const now = useNow(Boolean(timing) && active)
  if (!timing) return null
  const end = active ? now : timing.lastFinishedMs
  return <>
    {end !== undefined && <div><dt>Toplam süre</dt><dd data-testid="run-total">{formatDuration(Math.max(0, end - timing.createdMs))}</dd></div>}
    <div><dt>İşlem süresi</dt><dd data-testid="run-work">{formatDuration(timing.workMs)}</dd></div>
  </>
}
