import type { GraphNode, Source } from './api'
import { actionProviders } from './actionSearch'
import { providerNames } from './catalog'
import type { JsonBuffer } from './NodeSettings'

const textValue = (value: unknown) => typeof value === 'string' ? value : ''

export type ActionField = {
  name: string; label: string; type: string; required?: boolean; maxLength?: number
}
export type LifecycleAction = {
  id: string; version: number; label: string; description: string; resourceKinds: string[]; inputs: ActionField[]; outputs: ActionField[]
}
export type ActionCatalog = { version: number; actions: LifecycleAction[] }
export type IntegrationResource = {
  id: string; name: string; kind: string; provider: string; connectionId?: string; ownerId?: string
  config: Record<string, unknown>; source?: Source
}

type Output = { nodeId: string; step: string; path: string; label: string; type: string }

const outputsByType: Partial<Record<GraphNode['type'], ActionField[]>> = {
  trigger: [
    { name: 'taskId', label: 'Görev kimliği', type: 'string' },
    { name: 'title', label: 'Görev başlığı', type: 'string' },
    { name: 'description', label: 'Görev açıklaması', type: 'string' },
    { name: 'issue.number', label: 'GitHub issue numarası', type: 'number' },
    { name: 'issue.key', label: 'Jira issue anahtarı', type: 'string' },
    { name: 'resource.id', label: 'Azure Boards öğe kimliği', type: 'number' },
  ],
  staff: [{ name: 'text', label: 'Ajan yanıtı', type: 'string' }],
  agent: [{ name: 'text', label: 'Model yanıtı', type: 'string' }],
  coder: [{ name: 'snapshot', label: 'Git sürümü', type: 'string' }],
  reviewer: [{ name: 'snapshot', label: 'İncelenen Git sürümü', type: 'string' }],
  test: [{ name: 'summary', label: 'Test özeti', type: 'string' }],
  deliver: [{ name: 'snapshot', label: 'İncelenen Git sürümü', type: 'string' }, { name: 'mergeSnapshot', label: 'Birleştirilen Git sürümü', type: 'string' },
    { name: 'targetRef', label: 'Birleştirme dalı', type: 'string' }, { name: 'pullRequestUrl', label: 'Çekme isteği', type: 'string' }],
  subflow: [{ name: 'runId', label: 'Alt çalıştırma kimliği', type: 'string' }, { name: 'status', label: 'Alt çalıştırma durumu', type: 'string' }],
}

function actionOutputs(nodes: GraphNode[], catalog: LifecycleAction[]): Output[] {
  return nodes.flatMap(node => {
    const action = catalog.find(candidate => candidate.id === node.config.action && candidate.version === node.config.version)
    const fields = node.type === 'action' ? action?.outputs : node.type === 'transform' && node.config.parseJson === true
      ? [{ name: 'checks', label: 'HTTP kontrolleri', type: 'array' }, { name: 'browserChecks', label: 'Tarayıcı kontrolleri', type: 'array' }]
      : outputsByType[node.type]
    return fields?.map(field => ({
      nodeId: node.id, step: node.label, path: field.name, label: field.label, type: field.type,
    })) ?? []
  })
}

function isReference(value: unknown): value is { from: string; path: string } {
  return Boolean(value && typeof value === 'object' && 'from' in value && typeof value.from === 'string' && 'path' in value && typeof value.path === 'string')
}

export function ActionSettings({ node, actions, resources, sources, buffers, onBuffer, onChange, onResources }: {
  node: GraphNode; actions: LifecycleAction[]; resources: IntegrationResource[]; sources: GraphNode[]
  buffers: Record<string, JsonBuffer>; onBuffer: (key: string, buffer?: JsonBuffer) => void
  onChange: (config: GraphNode['config'], provider?: string) => void; onResources: () => void
}) {
  const config = node.config
  const actionKey = (action: LifecycleAction) => `${action.id}:${action.version}`
  const action = actions.find(action => action.id === config.action && action.version === config.version)
  const savedAction = config.action && `${textValue(config.action)}:${String(config.version)}`
  const providers = action ? actionProviders(action) : []
  const provider = node.actionProvider ?? ''
  const options = resources.filter(resource => action?.resourceKinds.includes(resource.kind) && (!provider || provider === resource.provider))
  const values = config.inputs && typeof config.inputs === 'object' && !Array.isArray(config.inputs) ? config.inputs as Record<string, unknown> : {}
  const outputs = actionOutputs(sources, actions)
  const resourceId = textValue(config.resourceId)
  const savedResource = resources.find(resource => resource.id === resourceId)
  const unavailableResource = resourceId && !options.some(resource => resource.id === resourceId)
  const serviceName = (id: string) => providerNames[id] ?? id
  const resourceLabel = (resource: IntegrationResource) => `${resource.name} · ${serviceName(resource.provider)} · ${resource.ownerId ? 'Kişisel' : 'Proje'}`
  const updateConfig = (next: GraphNode['config']) => onChange(next, node.actionProvider)
  return <>
    <label>Eylem<select value={action ? actionKey(action) : textValue(savedAction)} onChange={event => {
      const selected = actions.find(item => actionKey(item) === event.target.value)
      for (const key of Object.keys(buffers)) onBuffer(key)
      onChange(selected ? { action: selected.id, version: selected.version, inputs: {} } : {},
        selected && actionProviders(selected).includes(provider) ? provider : undefined)
    }}>
      <option value="">Eylem seçin</option>
      {!!savedAction && !action && <option value={textValue(savedAction)} disabled>Eylem sürümü kullanılamıyor</option>}
      {actions.map(item => <option key={actionKey(item)} value={actionKey(item)}>{item.label}</option>)}
    </select></label>
    {action && <>
      <p className="muted">{action.description}</p>
      {(providers.length > 1 || provider) && <label>Sağlayıcı<select value={provider} onChange={event => {
        const next = event.target.value || undefined
        const needsNewResource = resourceId && next && savedResource?.provider !== next
        onChange(needsNewResource ? { ...config, resourceId: undefined } : config, next)
      }}>
        <option value="">Tüm uyumlu sağlayıcılar</option>
        {provider && !providers.includes(provider) && <option value={provider} disabled>{serviceName(provider)}</option>}
        {providers.map(id => <option key={id} value={id}>{serviceName(id)}</option>)}
      </select></label>}
      <label>Proje kaynağı<select value={resourceId} onChange={event => updateConfig({ ...config, resourceId: event.target.value || undefined })}>
        <option value="">Kaynak seçin</option>
        {unavailableResource && <option value={resourceId} disabled>{savedResource ? resourceLabel(savedResource) : 'Kaynak kullanılamıyor'}</option>}
        {options.map(resource => <option key={resource.id} value={resource.id}>{resourceLabel(resource)}</option>)}
      </select></label>
      {unavailableResource && savedResource && <p className="muted">Kayıtlı kaynak bu eylem veya sağlayıcı seçimiyle eşleşmiyor.</p>}
      {!options.length && <>
        <p className="muted">{provider ? `Bu eylem için kullanılabilir ${serviceName(provider)} kaynağı bulunamadı.` : 'Bu eylem için kullanılabilir kaynak bulunamadı.'}</p>
        <button className="text-button justify-self-start" type="button" onClick={onResources}>Proje kaynaklarını ayarla</button>
      </>}
      {action.inputs.map(field => <ActionInput key={field.name} field={field} value={values[field.name]} outputs={outputs}
        buffer={buffers[field.name]} onBuffer={buffer => onBuffer(field.name, buffer)}
        onChange={value => updateConfig({ ...config, inputs: { ...values, [field.name]: value } })} />)}
      {action.id === 'staging.verify' && <label className="flex items-center gap-2">
        <input type="checkbox" checked={config.repairOnFailure === true} onChange={event =>
          updateConfig({ ...config, repairOnFailure: event.target.checked || undefined })} />
        Doğrulama başarısızsa düzeltmeyi dene
      </label>}
      {config.repairOnFailure === true && <p className="muted">Etkin geliştirme yolunda iki ek düzeltme turuna kadar kodlayıcı, test ve inceleme yeniden çalışabilir.</p>}
    </>}
  </>
}

function ActionInput({ field, value, outputs, buffer, onBuffer, onChange }: {
  field: ActionField; value: unknown; outputs: Output[]; buffer?: JsonBuffer; onBuffer: (buffer?: JsonBuffer) => void
  onChange: (value: unknown) => void
}) {
  const reference = isReference(value) ? value : undefined
  const key = (from: string, path: string) => JSON.stringify([from, path])
  const candidates = outputs.filter(output => output.type === field.type)
  const current = reference ? key(reference.from, reference.path) : ''
  return <fieldset className="stack-compact">
    <legend>{field.label}{field.required ? ' (zorunlu)' : ''}</legend>
    {(candidates.length > 0 || reference) && <label>{field.label} kaynağı<select value={current} onChange={event => {
      const selected = candidates.find(output => key(output.nodeId, output.path) === event.target.value)
      onBuffer()
      onChange(selected ? { from: selected.nodeId, path: selected.path } : undefined)
    }}>
      <option value="">Sabit değer</option>
      {reference && !candidates.some(output => key(output.nodeId, output.path) === current) && <option value={current} disabled>Önceki çıktı kullanılamıyor</option>}
      {candidates.map(output => <option key={key(output.nodeId, output.path)} value={key(output.nodeId, output.path)}>{output.step} · {output.label}</option>)}
    </select></label>}
    {!reference && (field.type === 'array'
      ? <label>{field.label} (JSON)<textarea rows={3} aria-invalid={buffer?.invalid || undefined}
        value={buffer?.text ?? (Array.isArray(value) ? JSON.stringify(value, null, 2) : '')} onChange={event => {
          const text = event.target.value
          try {
            const next: unknown = text.trim() ? JSON.parse(text) : undefined
            if (next !== undefined && !Array.isArray(next)) throw new Error()
            onChange(next)
            onBuffer({ text, invalid: false })
          } catch { onBuffer({ text, invalid: true }) }
        }} /></label>
      : <label>{field.label}<input value={typeof value === 'number' ? value : textValue(value)} maxLength={field.maxLength}
        onChange={event => onChange(event.target.value || undefined)} /></label>)}
  </fieldset>
}
