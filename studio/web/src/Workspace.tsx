import { useId, useState } from 'react'
import type { ReactNode } from 'react'
import { ArrowDownRight, ArrowRight, Cable, ChevronDown, GitGraph, Globe, Plus, RefreshCw, Search, Sparkles, Terminal } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { usesGitHubIssueTask } from '@/lib/workflow-source'
import type { Flow } from './api'
import { displayDate } from './api'
import { githubIssuePreview, githubIssueTemplateId, jiraTaskDetail, jiraTaskName, jiraTaskTemplateId, lifecycleDetail, lifecycleName, manualTaskPreview, manualTaskTemplateId, templates } from './catalog'
import type { weatherTemplate } from './catalog'
import { GitHubIssueReadiness } from './GitHubIssueReadiness'
import { publishedGitHubIssueIntake } from './github-issue-intake'
import { Empty, Feedback, Loading } from './ui'
import { WorkflowPreview } from './WorkflowPreview'
import './workspace.css'

function Publication({ id, version }: { id: string; version?: number | null }) {
  return <span id={id} className={`status-badge${version ? ' active-badge' : ''}`}>
    {version ? `Yayında · v${version}` : 'Taslak'}
  </span>
}

type WeatherTemplate = ReturnType<typeof weatherTemplate>

function FeaturedFlow({ onTemplate }: { onTemplate: (id: string) => void }) {
  return <section className="workflow-feature" aria-labelledby="featured-flow-title">
    <div className="workflow-feature-copy">
      <p className="feature-context"><GitGraph size={15} aria-hidden="true" />Başlangıç şablonu</p>
      <h2 id="featured-flow-title">{githubIssuePreview.name}</h2>
      <p className="feature-detail">{githubIssuePreview.detail}</p>
      <Button type="button" variant="outline" className="feature-action" onClick={() => onTemplate(githubIssueTemplateId)}>
        Şablonu kullan <ArrowRight aria-hidden="true" />
      </Button>
    </div>
    <WorkflowPreview graph={githubIssuePreview.graph} />
  </section>
}

function WorkflowRow({ flow, onOpen }: { flow: Flow; onOpen: () => void }) {
  const detailsId = useId()
  const githubIssue = publishedGitHubIssueIntake(flow) || (!flow.publishedVersion && usesGitHubIssueTask(flow.graph.nodes))
  const details = [`${detailsId}-steps`, `${detailsId}-publication`,
    ...(githubIssue ? [`${detailsId}-github`] : []), ...(flow.updatedAt ? [`${detailsId}-date`] : [])].join(' ')
  return <li className="workflow-row">
    <Button type="button" variant="ghost" className="studio-list-open" onClick={onOpen} aria-label={flow.name}
      aria-describedby={details}>
      <span className="studio-list-name">
        <span className="studio-list-icon"><GitGraph size={17} aria-hidden="true" /></span>
        <span className="min-w-0"><strong>{flow.name}</strong><small id={`${detailsId}-steps`}>{flow.graph.nodes.length} adım</small>
          {githubIssue && <small><GitHubIssueReadiness flow={flow} id={`${detailsId}-github`} /></small>}
        </span>
      </span>
      <Publication id={`${detailsId}-publication`} version={flow.publishedVersion} />
      {flow.updatedAt && <time id={`${detailsId}-date`} className="studio-list-date" dateTime={flow.updatedAt}>{displayDate(flow.updatedAt)}</time>}
      <ArrowRight className="studio-list-arrow" size={17} aria-hidden="true" />
    </Button>
  </li>
}

function TemplateLibrary({ hasFlows, weather, lifecycleAvailable, onTemplate }: {
  hasFlows: boolean
  weather: WeatherTemplate
  lifecycleAvailable: boolean
  onTemplate: (template: string) => void
}) {
  const http = templates.http
  return <details className="workflow-templates" open={!hasFlows}>
    <summary><span>Başlangıç şablonları</span><ChevronDown size={18} aria-hidden="true" /></summary>
    {hasFlows && <FeaturedFlow onTemplate={onTemplate} />}
    <div className="workflow-template-grid">
      <Button className="workflow-template" variant="ghost" type="button" onClick={() => onTemplate(manualTaskTemplateId)}>
        <span className="template-icon"><Terminal size={20} aria-hidden="true" /></span>
        <span className="template-copy"><strong>{manualTaskPreview.name}</strong><small>{manualTaskPreview.detail}</small></span>
        <ArrowDownRight size={17} aria-hidden="true" />
      </Button>
      <Button className="workflow-template" variant="ghost" type="button" onClick={() => onTemplate('weather')}>
        <span className="template-icon"><Terminal size={20} aria-hidden="true" /></span>
        <span className="template-copy"><strong>{weather.name}</strong><small>{weather.detail}</small></span>
        <ArrowDownRight size={17} aria-hidden="true" />
      </Button>
      <Button className="workflow-template" variant="ghost" type="button" onClick={() => onTemplate('http')}>
        <span className="template-icon http-template"><Globe size={20} aria-hidden="true" /></span>
        <span className="template-copy"><strong>{http.name}</strong><small>{http.detail}</small></span>
        <ArrowDownRight size={17} aria-hidden="true" />
      </Button>
      {lifecycleAvailable && <Button className="workflow-template" variant="ghost" type="button" onClick={() => onTemplate('lifecycle')}>
        <span className="template-icon"><GitGraph size={20} aria-hidden="true" /></span>
        <span className="template-copy"><strong>{lifecycleName}</strong><small>{lifecycleDetail}</small></span>
        <ArrowDownRight size={17} aria-hidden="true" />
      </Button>}
      <Button className="workflow-template" variant="ghost" type="button" onClick={() => onTemplate(jiraTaskTemplateId)}>
        <span className="template-icon"><GitGraph size={20} aria-hidden="true" /></span>
        <span className="template-copy"><strong>{jiraTaskName}</strong><small>{jiraTaskDetail}</small></span>
        <ArrowDownRight size={17} aria-hidden="true" />
      </Button>
    </div>
  </details>
}

export function WorkflowLibrary({ flows, weather, lifecycleAvailable, error, quietError, pending, setup, composer, onRefresh, onNew, onGenerate, onOpen, onTemplate, onConnect }: {
  flows?: Flow[]
  weather: WeatherTemplate
  lifecycleAvailable: boolean
  error?: string
  /** The error is shown elsewhere (the composer), so this list only stops loading. */
  quietError?: boolean
  pending: boolean
  setup?: ReactNode
  composer: ReactNode
  onRefresh: () => void
  onNew: () => void
  onGenerate: () => void
  onOpen: (id: string) => void
  onTemplate: (template: string) => void
  onConnect?: () => void
}) {
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('all')
  const search = query.trim().toLocaleLowerCase('tr-TR')
  const results = flows?.filter(flow =>
    flow.name.toLocaleLowerCase('tr-TR').includes(search) &&
    (status === 'all' || Boolean(flow.publishedVersion) === (status === 'published')))

  return <div className="page flows-page flow-library">
    <h1 className="sr-only">Akışlar</h1>
    {composer}
    <div className="flow-library-header">
      {!!flows?.length && <div className="workflow-list-title"><h2 id="flow-list-title">Tüm akışlar</h2>
        <span className="flow-library-count" aria-live="polite">{results?.length ?? 0} akış</span>
      </div>}
      <div className="flow-library-tools" role="group" aria-label="Akış işlemleri">
        <Button type="button" variant="ghost" onClick={onRefresh} disabled={pending} aria-busy={pending}>
          <RefreshCw aria-hidden="true" /> Akışları yenile
        </Button>
        <Button type="button" variant="outline" onClick={onGenerate}><Sparkles aria-hidden="true" /> Ajanla akış oluştur</Button>
        <Button type="button" variant="outline" onClick={onNew}><Plus aria-hidden="true" /> Akış oluştur</Button>
      </div>
    </div>
    <Feedback error={quietError ? undefined : error} />
    {flows ? <>
      {flows.length ? <section className="flow-library-results" aria-labelledby="flow-list-title">
        <div className="flow-library-filters">
          <label className="flow-library-search">
            <span className="sr-only">Akış ara</span>
            <Search size={16} aria-hidden="true" />
            <Input type="search" value={query} placeholder="Akış ara" onChange={event => setQuery(event.target.value)} />
          </label>
          <label>
            <span className="sr-only">Yayın durumu</span>
            <select value={status} onChange={event => setStatus(event.target.value)}>
              <option value="all">Tüm durumlar</option>
              <option value="published">Yayında</option>
              <option value="draft">Taslak</option>
            </select>
          </label>
        </div>
        {results?.length ? <div className="studio-list">
          <div className="studio-list-head workflow-table-head" aria-hidden="true"><span>Akış adı</span><span>Durum</span><span>Son düzenleme</span></div>
          <ul aria-label="Akışlar">
            {results.map(flow => <WorkflowRow key={flow.id} flow={flow} onOpen={() => onOpen(flow.id)} />)}
          </ul>
        </div> : <Empty icon={<Search size={23} aria-hidden="true" />} title="Aramaya uygun akış yok"
          action={<Button type="button" variant="outline" onClick={() => { setQuery(''); setStatus('all') }}>Filtreleri temizle</Button>} />}
      </section> : <>
        {setup}
        <FeaturedFlow onTemplate={onTemplate} />
        {onConnect && <Button type="button" className="workflow-connect" variant="outline" onClick={onConnect}><Cable aria-hidden="true" /> Sağlayıcıları bağla</Button>}
      </>}
      <TemplateLibrary hasFlows={!!flows.length} weather={weather} lifecycleAvailable={lifecycleAvailable} onTemplate={onTemplate} />
    </> : !error && <Loading label="Akışlar yükleniyor…" />}
  </div>
}
