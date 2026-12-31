const assert = require('node:assert/strict')
const { nextStep } = require('./steps.cjs')

async function runConfigurationSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  page.setDefaultTimeout(8_000)
  const project = { id: 'launch-project', name: 'Görevler', role: 'owner', source: { kind: 'empty', location: '' } }
  const model = { id: 'shared-model', name: 'Ortak Codex', provider: 'codex', scope: 'project', authMode: 'key' }
  const device = { ...model, id: 'device-model', name: 'Kişisel Codex', scope: 'personal', authMode: 'device' }
  const writer = { id: 'write-key', name: 'PR anahtarı', provider: 'github', scope: 'personal', authMode: 'key' }
  const app = { ...writer, id: 'checkout-app', name: 'GitHub App', authMode: 'github_app' }
  const source = { kind: 'git', location: 'https://github.com/team/published.git', ref: 'main' }
  const flowId = 'launch-flow'
  const path = `/api/projects/${project.id}`
  const node = (type, config, label = type) => ({ id: type, type, label, x: 0, y: 0, config })
  const trigger = node('trigger', {})
  const coder = node('coder', { agent: 'codex', connection: 'coding' })
  const test = node('test', { recipe: 'project' })
  const reviewer = node('reviewer', { agent: 'claude', profileId: 'pinned', profile: { name: 'Bağımsız İnceleme' } })
  const deliver = mode => node('deliver', { mode })
  const chain = (...nodes) => ({ nodes, edges: nodes.slice(1).map((target, index) => ({ source: nodes[index].id, target: target.id })) })
  const main = mode => chain(trigger, coder, test, reviewer, deliver(mode))
  const deliveryNeeded = [{ nodeId: 'deliver', alias: 'delivery', provider: 'github' }]
  const defaults = { personal: { 'github-read': 'other-read-key' }, shared: {} }
  const saves = []
  const starts = []
  const scopeRequests = []
  const hooks = []
  const rechecks = []
  let published = { version: 2, graph: main('diff'), source, connectionIds: { coding: model.id }, deliveryConnectionRequired: [] }
  let sharedView
  let choices = [model, app]

  try {
    await page.route('**/api/**', route => {
      const request = route.request()
      const url = new URL(request.url())
      const reply = (json, status = 200) => route.fulfill({ status, json })
      const flow = { id: flowId, name: 'Yayımlanmış görev', graph: published.graph, revision: 1, publishedVersion: published.version }
      if (url.pathname === '/api/auth/me') return reply({ id: 'owner', username: 'owner', isAdmin: true })
      if (url.pathname === '/api/projects') return reply([project])
      if (url.pathname === `${path}/flows`) return reply([flow])
      if (url.pathname === `${path}/flows/${flowId}`) return reply(flow)
      if (url.pathname === `${path}/flows/${flowId}/published`) {
        const scope = url.searchParams.get('scope')
        scopeRequests.push(scope)
        return reply(scope === 'project' && sharedView ? sharedView : published)
      }
      if (url.pathname === `${path}/connections`) return reply(choices)
      if (url.pathname === `${path}/connection-defaults` && request.method() === 'PATCH') {
        const update = request.postDataJSON()
        saves.push(update)
        if (update.expectedSourceLocation && update.expectedSourceLocation !== project.source.location)
          return reply({ error: 'Proje deposu değişti.' }, 409)
        const bindings = update.scope === 'project' ? defaults.shared : defaults.personal
        Object.assign(bindings, update.bindings)
        for (const purpose of update.clearPurposes ?? []) delete bindings[purpose]
        return reply(defaults)
      }
      if (url.pathname === `${path}/connection-defaults`) return reply(defaults)
      if (url.pathname === `${path}/runs` && request.method() === 'POST') {
        starts.push(request.postDataJSON())
        return reply({ id: 'launched' }, 201)
      }
      if (url.pathname === `${path}/runs/launched`) return reply({ id: 'launched', status: 'succeeded', version: published.version,
        flowId, graph: published.graph, createdAt: '2026-01-01T00:00:00Z', steps: {} })
      if (url.pathname === `${path}/runs/grant-blocked` || url.pathname === `${path}/runs/grant-blocked/resume`) {
        if (request.method() === 'POST') rechecks.push(request.postDataJSON())
        return reply({ id: 'grant-blocked', flowId, status: 'waiting_connection', version: published.version, graph: published.graph,
          pendingNodeId: 'deliver', requestedBy: 'owner', createdAt: '2026-01-01T00:00:00Z', steps: {
            deliver: { status: 'waiting_connection', output: { errorCode: 'delivery_grant_required', purpose: 'pull-request' } },
          } })
      }
      if (url.pathname === `${path}/triggers` && request.method() === 'POST') {
        const hook = { ...request.postDataJSON(), id: 'issue-hook', url: '/api/hooks/issue-hook' }
        hooks.push(hook)
        return reply(hook, 201)
      }
      if (url.pathname === `${path}/triggers`) return reply(hooks)
      return reply([])
    })
    const dialog = page.getByRole('dialog', { name: 'Görevi çalıştır', exact: true })
    const start = dialog.getByRole('button', { name: 'Çalıştır', exact: true })
    const edit = dialog.getByRole('button', { name: 'Değiştir', exact: true })
    const summary = dialog.getByRole('group', { name: 'Çalıştırma özeti', exact: true })
    const open = async () => {
      await page.goto(new URL(`/?project=${project.id}&flow=${flowId}`, base).href)
      await page.getByRole('button', { name: 'Görevi çalıştır', exact: true }).click()
      await summary.waitFor()
      await dialog.getByLabel('Görev başlığı').fill('Görevi uygula')
    }
    const submit = async () => {
      await start.click()
      await page.waitForURL(url => url.searchParams.get('run') === 'launched')
    }

    await open()
    await summary.getByText(/team\/published/).waitFor()
    assert.match(await summary.innerText(), /Codex, Bağımsız İnceleme[\s\S]*Kod farkı/)
    assert.equal(await edit.getAttribute('aria-expanded'), 'false')
    assert.equal(await dialog.getByRole('combobox').count(), 0)
    assert.equal(await dialog.getByRole('textbox', { name: 'Ek görev girdisi (JSON)', exact: true }).count(), 0)
    const summaryBox = await summary.boundingBox()
    const editBox = await edit.boundingBox()
    assert.ok(summaryBox.y + summaryBox.height <= editBox.y || summaryBox.x + summaryBox.width < editBox.x)
    await edit.click()
    await dialog.getByRole('button', { name: 'Akış deposunu düzenle', exact: true }).click()
    await dialog.waitFor({ state: 'hidden' })
    await page.getByRole('region', { name: 'Akış deposu', exact: true }).waitFor()
    assert.equal(await page.getByRole('combobox', { name: 'Adım seç', exact: true }).inputValue(), 'trigger')
    await open()
    await submit()
    assert.deepEqual(starts[0], { flowId, expectedVersion: 2, input: { title: 'Görevi uygula', description: '' }, connectionIds: {} })

    choices = [model, device, writer, app]
    published = { ...published, graph: main('draft-pr'), connectionIds: {}, deliveryConnectionRequired: deliveryNeeded }
    await open()
    await summary.getByText(/Taslak çekme isteği/).waitFor()
    const problems = dialog.getByRole('alert')
    assert.match(await problems.innerText(), /Codex bağlantısı.*Çekme isteği yazma bağlantısı/)
    assert.equal(await start.isDisabled(), true)
    await dialog.getByLabel('Görev başlığı').press('Enter')
    assert.equal(starts.length, 1)
    await edit.focus()
    await page.keyboard.press('Enter')
    assert.equal(await edit.getAttribute('aria-expanded'), 'true')
    assert.equal(await dialog.locator(`[id="${await edit.getAttribute('aria-controls')}"]`).isVisible(), true)
    const modelChoice = dialog.getByRole('combobox', { name: 'Codex bağlantısı', exact: true })
    await modelChoice.selectOption(model.id)
    assert.equal(await start.isDisabled(), true)
    await dialog.getByRole('button', { name: 'Kişisel varsayılan yap', exact: true }).click()
    await dialog.getByRole('status').getByText('Kişisel varsayılan kaydedildi.').waitFor()
    assert.deepEqual(saves, [{ scope: 'personal', bindings: { codex: model.id } }])
    assert.deepEqual(defaults.personal, { 'github-read': 'other-read-key', codex: model.id })
    await modelChoice.selectOption(device.id)
    const deliveryChoice = dialog.getByRole('combobox', { name: 'Çekme isteği yazma bağlantısı', exact: true })
    assert.equal(await deliveryChoice.getByRole('option', { name: /GitHub App/ }).count(), 0)
    assert.equal(await deliveryChoice.getByRole('option', { name: /PR anahtarı/ }).count(), 1)
    await deliveryChoice.selectOption(writer.id)
    await dialog.getByText('Ek görev girdisi (JSON)', { exact: true }).click()
    await dialog.getByRole('textbox', { name: 'Ek görev girdisi (JSON)', exact: true }).fill('{"priority":2}')
    assert.equal(await start.isEnabled(), true)
    assert.equal(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth), true)
    await submit()
    assert.deepEqual(starts[1].connectionIds, { coding: device.id, delivery: writer.id })
    assert.deepEqual(starts[1].input, { title: 'Görevi uygula', description: '', priority: 2 })

    published = { ...published, connectionIds: { coding: defaults.personal.codex }, deliveryConnectionRequired: [],
      graph: chain(trigger, coder, test, reviewer, node('deliver', { mode: 'draft-pr', repositoryGrantId: 'pr-grant' })) }
    await open()
    assert.equal(await start.isEnabled(), true)
    await edit.click()
    assert.equal(await modelChoice.inputValue(), model.id)
    assert.equal(await deliveryChoice.count(), 0)
    await submit()
    assert.deepEqual(starts[2].connectionIds, {})

    published.repositoryGrantRequired = [{ nodeId: 'deliver', purpose: 'pull-request', provider: 'github' }]
    await open()
    await dialog.getByRole('alert').getByText(/çekme isteği yazma izni kullanılamıyor/).waitFor()
    assert.equal(await start.isDisabled(), true)
    await edit.click()
    assert.equal(await deliveryChoice.count(), 0)
    await dialog.getByRole('button', { name: 'Teslimat adımını düzenle', exact: true }).click()
    await dialog.waitFor({ state: 'hidden' })
    await page.getByRole('combobox', { name: 'Adım seç', exact: true }).locator('option:checked').filter({ hasText: 'deliver' }).waitFor({ state: 'attached' })
    await page.goto(new URL(`/?project=${project.id}&view=runs&run=grant-blocked`, base).href)
    const paused = page.locator('.pending-panel')
    await paused.getByRole('heading', { name: 'Depo izni gerekiyor', exact: true }).waitFor()
    assert.equal(await paused.getByRole('combobox').count(), 0)
    await Promise.all([page.waitForResponse(response => response.url().endsWith('/grant-blocked/resume')),
      paused.getByRole('button', { name: 'İzni yeniden denetle', exact: true }).click()])
    assert.deepEqual(rechecks, [{}])

    published = { ...published, source: project.source, graph: main('draft-pr'), repositoryGrantRequired: [] }
    await open()
    await dialog.getByRole('alert').getByText('Çekme isteği teslimatı için bir Git deposu bağlayın.').waitFor()
    assert.equal(await start.isDisabled(), true)
    assert.equal(await dialog.getByRole('button', { name: 'Akış deposunu düzenle', exact: true }).isVisible(), true)
    assert.equal(starts.length, 3)

    const condition = node('condition', { operator: 'truthy' })
    published = { ...published, graph: chain(trigger, condition, coder, test, reviewer, deliver('draft-pr')), connectionIds: {} }
    published.graph.edges[1].when = 'true'
    published.graph.edges.push({ ...published.graph.edges[1], when: 'false' })
    await open()
    assert.equal(await start.isDisabled(), true)
    await dialog.getByRole('alert').getByText(/Codex bağlantısı/).waitFor()
    published.graph.edges.pop()
    await open()
    assert.equal(await start.isEnabled(), true)
    await submit()

    const webhook = page.getByRole('dialog', { name: 'Tetikleyici ekle' })
    const openWebhook = () => page.goto(new URL(`/?project=${project.id}&flow=${flowId}&view=triggers`, base).href)
    await openWebhook()
    await webhook.getByRole('combobox', { name: 'Kaynak', exact: true }).waitFor()
    assert.equal(scopeRequests.at(-1), 'project')
    const projectWriter = { ...writer, id: 'shared-write', scope: 'project' }
    choices = [model, device, projectWriter]
    const issue = node('trigger', { githubIssueTask: true })
    published = { ...published, source, graph: chain(issue, coder, test, reviewer, deliver('draft-pr')),
      connectionIds: { coding: device.id, delivery: projectWriter.id } }
    sharedView = { ...published, connectionIds: { delivery: projectWriter.id } }
    await openWebhook()
    await nextStep(webhook)
    await webhook.getByRole('alert').getByText(/proje kapsamlı bir Codex bağlantısı ekleyin/).waitFor()
    await webhook.getByText('team/published', { exact: true }).waitFor()
    const saveWebhook = webhook.getByRole('button', { name: 'Tetikleyiciyi kaydet' })
    assert.equal(await saveWebhook.isDisabled(), true)
    sharedView.connectionIds.coding = model.id
    sharedView.repositoryGrantRequired = [{ nodeId: 'deliver', purpose: 'checkout', provider: 'github' }]
    await openWebhook()
    await nextStep(webhook)
    await webhook.getByRole('alert').getByText(/depo okuma izni kullanılamıyor/).waitFor()
    assert.equal(await saveWebhook.isDisabled(), true)
    sharedView.repositoryGrantRequired = []
    await openWebhook()
    await nextStep(webhook)
    await webhook.getByLabel('Webhook anahtarı').fill('fixture-webhook-key')
    await saveWebhook.click()
    await page.getByRole('heading', { name: 'GitHub görevi açıldı' }).waitFor()
    assert.equal(hooks[0].filter.repository, 'team/published')
    assert.equal(scopeRequests.at(-1), 'project')

    const readKey = { ...writer, id: 'other-read-key', name: 'Okuma anahtarı' }
    choices = [model, device, readKey, writer, projectWriter, app]
    const management = page.getByRole('region', { name: 'Varsayılan bağlantılar', exact: true })
    const managedModel = management.getByRole('combobox', { name: 'Codex', exact: true })
    const scope = management.getByRole('combobox', { name: 'Kapsam', exact: true })
    const openManagement = async () => {
      await page.goto(new URL(`/?project=${project.id}&view=connections`, base).href)
      await page.getByText('Gelişmiş bağlantı ayarları', { exact: true }).click()
      await managedModel.waitFor()
    }
    await openManagement()
    assert.equal(await managedModel.inputValue(), model.id)
    assert.match(await managedModel.locator('option:checked').innerText(), /Ortak Codex/)
    assert.equal(await managedModel.getByRole('option', { name: /Kişisel Codex/ }).count(), 1)
    await scope.selectOption('project')
    assert.equal(await managedModel.getByRole('option', { name: /Ortak Codex/ }).count(), 1)
    assert.equal(await managedModel.getByRole('option', { name: /Kişisel Codex/ }).count(), 0)
    await scope.selectOption('personal')
    await managedModel.selectOption(device.id)
    await management.getByRole('button', { name: 'Varsayılanları kaydet', exact: true }).click()
    await management.getByText('Varsayılan bağlantılar kaydedildi.', { exact: true }).waitFor()
    await managedModel.selectOption(model.id)
    await Promise.all([page.waitForResponse(response => response.request().method() === 'PATCH'),
      management.getByRole('button', { name: 'Varsayılanları kaydet', exact: true }).click()])
    assert.deepEqual(saves.slice(1), [{ scope: 'personal', bindings: { codex: device.id } }, { scope: 'personal', bindings: { codex: model.id } }])
    assert.equal(defaults.personal['github-read'], readKey.id)

    const differentSource = { ...source, location: 'https://github.com/team/another-repo.git' }
    project.source = differentSource
    published = { ...published, graph: main('draft-pr'), source: { ...source, repositoryGrantId: 'checkout-only' },
      connectionIds: { coding: model.id, delivery: writer.id }, deliveryConnections: deliveryNeeded }
    await open()
    assert.equal(await start.isEnabled(), true)
    await edit.click()
    assert.equal(await deliveryChoice.inputValue(), writer.id)
    const writerSetting = dialog.locator('.run-configuration-choice').filter({
      has: page.getByRole('combobox', { name: 'Çekme isteği yazma bağlantısı', exact: true }),
    })
    const rememberWriter = writerSetting.getByRole('button', { name: 'Kişisel varsayılan yap', exact: true })
    assert.equal(await rememberWriter.count(), 0)
    await deliveryChoice.selectOption(projectWriter.id)
    await submit()
    assert.deepEqual(starts.at(-1).connectionIds, { delivery: projectWriter.id })

    project.source = { ...source, location: 'https://github.com/Team/published' }
    await open()
    await edit.click()
    await rememberWriter.click()
    await dialog.getByRole('status').getByText('Kişisel varsayılan kaydedildi.').waitFor()
    assert.deepEqual(saves.at(-1), { scope: 'personal', bindings: { 'github-write': writer.id },
      expectedSourceLocation: project.source.location })

    published = { ...published, source: { ...source, repositoryGrantId: 'checkout-and-write' }, deliveryConnections: [] }
    await open()
    await edit.click()
    assert.equal(await deliveryChoice.count(), 0)
    await submit()
    assert.deepEqual(starts.at(-1).connectionIds, {})

    const managedRead = management.getByRole('combobox', { name: 'GitHub depo okuma', exact: true })
    const managedWrite = management.getByRole('combobox', { name: 'GitHub çekme isteği yazma', exact: true })
    const saveDefaults = management.getByRole('button', { name: 'Varsayılanları kaydet', exact: true })
    const savedDefaults = management.getByText('Varsayılan bağlantılar kaydedildi.', { exact: true })

    project.source = source
    defaults.personal['github-write'] = writer.id
    await openManagement()
    await management.getByText('team/published', { exact: true }).waitFor()
    assert.equal(await management.getByRole('combobox', { name: 'Azure DevOps depo okuma', exact: true }).count(), 0)
    await scope.selectOption('project')
    await managedWrite.selectOption(projectWriter.id)
    await scope.selectOption('personal')
    await managedModel.selectOption(device.id)
    project.source = differentSource
    defaults.personal['github-read'] = writer.id
    defaults.personal['github-write'] = projectWriter.id
    await saveDefaults.click()
    await savedDefaults.waitFor()
    assert.deepEqual(saves.at(-1), { scope: 'personal', bindings: { codex: device.id } })
    assert.deepEqual(defaults.personal, { 'github-read': writer.id, 'github-write': projectWriter.id, codex: device.id })
    assert.deepEqual(defaults.shared, {})

    project.source = source
    defaults.personal['github-write'] = writer.id
    await openManagement()
    await managedWrite.selectOption(projectWriter.id)
    project.source = differentSource
    await saveDefaults.click()
    await management.getByRole('alert').getByText(/Proje deposu değişti/).waitFor()
    assert.deepEqual(saves.at(-1), { scope: 'personal', bindings: { 'github-write': projectWriter.id }, expectedSourceLocation: source.location })
    assert.equal(defaults.personal['github-write'], writer.id)

    delete defaults.personal['github-read']
    await Promise.all([page.waitForEvent('load'), management.getByRole('button', { name: 'Sayfayı yenile', exact: true }).click()])
    await page.getByText('Gelişmiş bağlantı ayarları', { exact: true }).click()
    await management.getByText('team/another-repo', { exact: true }).waitFor()
    assert.equal(await managedRead.inputValue(), '')
    await managedRead.selectOption(readKey.id)
    await managedModel.selectOption(model.id)
    await saveDefaults.click()
    await savedDefaults.waitFor()
    assert.deepEqual(saves.at(-1), { scope: 'personal', bindings: { 'github-read': readKey.id, codex: model.id },
      expectedSourceLocation: differentSource.location })
    await managedRead.selectOption('')
    await Promise.all([page.waitForResponse(response => response.request().method() === 'PATCH'), saveDefaults.click()])
    assert.deepEqual(saves.at(-1), { scope: 'personal', bindings: {}, clearPurposes: ['github-read'], expectedSourceLocation: differentSource.location })
    assert.equal(defaults.personal['github-write'], writer.id)

    project.role = 'member'
    await openManagement()
    assert.equal(await scope.count(), 0)
    assert.equal(await managedModel.inputValue(), model.id)
    assert.match(await managedModel.locator('option:checked').innerText(), /Ortak Codex/)
    console.log('PASS: launch summary, scoped default edits and repository conflict recovery, named PR overrides, pinned grant repair, conditional paths, optional JSON and shared webhooks.')
  } finally {
    await page.close()
  }
}

module.exports = { runConfigurationSmoke }
