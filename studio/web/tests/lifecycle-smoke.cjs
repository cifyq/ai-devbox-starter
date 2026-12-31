const assert = require('node:assert/strict')
const catalog = require('../../engine/actions.json')
const { openStep, nextStep } = require('./steps.cjs')

async function actionSearchSmoke(browser, base) {
  const project = { id: 'action-search', name: 'Servis eylemleri', role: 'owner', source: { kind: 'empty' } }
  const flow = { id: 'action-search-draft', name: 'Eylem taslağı', revision: 1, graph: {
    nodes: [
      { id: 'start', type: 'trigger', label: 'Görev', config: {}, x: 0, y: 0 },
      { id: 'condition', type: 'condition', label: 'Koşul', config: {}, x: 258, y: 0 },
    ], edges: [{ source: 'start', target: 'condition' }],
  } }
  const resources = [
    { id: 'slack-team', name: 'Takım bildirimi', kind: 'notification', provider: 'slack', connectionId: 'slack-key', ownerId: 'member', config: {} },
    { id: 'github-pipeline', name: 'Build', kind: 'pipeline', provider: 'github', connectionId: 'github-key', config: {} },
  ]
  const mutations = []
  const draftUrl = new URL(`/?project=${project.id}&flow=${flow.id}`, base).href
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: 'dark' })
  page.setDefaultTimeout(10_000)
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (req.method() !== 'GET') mutations.push([req.method(), path])
      if (path === '/api/auth/me') return reply({ id: 'member', username: 'member', isAdmin: false })
      if (path === '/api/projects') return reply([project])
      if (path === '/api/action-catalog') return reply(catalog)
      if (path.endsWith('/integrations/resources')) return reply(resources)
      if (path.endsWith('/flows')) return reply([flow])
      if (path.endsWith(`/flows/${flow.id}`)) return reply(flow)
      if (path.endsWith(`/flows/${flow.id}/draft`) && req.method() === 'PUT') {
        Object.assign(flow, req.postDataJSON(), { revision: flow.revision + 1 })
        return reply(flow)
      }
      if (path.endsWith('/connections') || path.endsWith('/agent-profiles')) return reply([])
      return reply([], 404)
    })
    await page.goto(draftUrl)
    const button = name => page.getByRole('button', { name, exact: true })
    const palette = page.getByRole('dialog', { name: 'Adım türleri' })
    const search = palette.getByRole('searchbox', { name: 'Adım ara' })
    const result = name => palette.locator('#step-palette-results').getByRole('button', { name })
    const selector = page.getByRole('combobox', { name: 'Adım seç', exact: true })
    const inspector = page.getByRole('complementary', { name: 'Adım ayarları' })
    const action = inspector.getByRole('combobox', { name: 'Eylem', exact: true })
    const provider = inspector.getByRole('combobox', { name: 'Sağlayıcı', exact: true })
    const resource = inspector.getByRole('combobox', { name: 'Proje kaynağı', exact: true })
    const version = id => catalog.actions.find(item => item.id === id).version
    const config = id => ({ action: id, version: version(id), inputs: {} })

    await button('Adım ekle').click()
    for (const [query, name] of [
      ['GitHub deploy', /^GitHub · Dağıtım değişikliği öner/], ['GitHub', /^GitHub · Pipeline çalıştır/],
      ['jira yorum', /^Jira · Göreve sonuç ekle/],
      ['Azure pipeline', /^Azure DevOps · Pipeline çalıştır/], ['deploy', /^Dağıtım değişikliği öner/],
      ['staging', /^Staging’i doğrula/], ['Bildirim', /^Bildirim gönder/],
    ]) {
      await search.fill(query)
      await result(name).waitFor()
    }
    for (const query of ['PR', 'pull request', 'çekme isteği', 'GitHub PR', 'GitHub pull request', 'Azure DevOps PR']) {
      await search.fill(query)
      assert.match(await result(/./).first().textContent(), /^Teslimat.*çekme isteği \(PR\)/)
    }
    await search.press('Enter')
    const deliveryId = await selector.inputValue()
    assert.equal(await inspector.getByRole('group', { name: 'Teslimat türü' }).getByRole('radio', { name: 'Yalnızca kod farkı', exact: true }).isChecked(), true)

    await button('Adım ekle').click()
    await search.fill('servis eylemi')
    await result(/^Servis eylemi/).click()
    const genericId = await selector.inputValue()
    assert.equal(await action.inputValue(), '')

    await selector.selectOption('condition')
    await button('Sonraki adımı ekle').click()
    await palette.getByLabel('Çıkış dalı').selectOption('false')
    await search.fill('Slack’e mesaj gönder')
    await result(/^Slack · Bildirim gönder/).waitFor()
    assert.equal(await result(/Microsoft Teams/).count(), 0)
    await search.press('Enter')
    const slackId = await selector.inputValue()
    assert.equal(await action.inputValue(), `notification.send:${version('notification.send')}`)
    assert.equal(await provider.inputValue(), 'slack')
    assert.equal(await resource.inputValue(), '', 'Choosing a service action must leave the destination unbound')
    await resource.selectOption({ label: 'Takım bildirimi · Slack · Kişisel' })

    await button('Adım ekle').click()
    await search.fill('Microsoft Teams bildirimi')
    await search.press('ArrowDown')
    const teamsResult = result(/^Microsoft Teams · Bildirim gönder/)
    assert.ok(await teamsResult.evaluate(node => node === document.activeElement))
    await teamsResult.press('Enter')
    const teamsId = await selector.inputValue()
    assert.equal(await provider.inputValue(), 'teams')
    assert.equal(await resource.getByRole('option').count(), 1)
    await inspector.getByText('Bu eylem için kullanılabilir Microsoft Teams kaynağı bulunamadı.').waitFor()
    await inspector.getByRole('button', { name: 'Proje kaynaklarını ayarla' }).waitFor()
    await provider.selectOption('')
    await resource.getByRole('option', { name: /Slack/ }).waitFor({ state: 'attached' })
    await provider.selectOption('teams')
    assert.equal(await resource.getByRole('option', { name: /Slack/ }).count(), 0)

    await button('Adım ekle').click()
    await search.fill('Azure pipeline')
    const canvas = page.getByRole('region', { name: 'Akış tuvali' })
    await result(/^Azure DevOps · Pipeline çalıştır/).dragTo(canvas, { targetPosition: { x: 630, y: 245 } })
    const azureId = await selector.inputValue()
    assert.equal(await action.inputValue(), `pipeline.run:${version('pipeline.run')}`)
    assert.equal(await provider.inputValue(), 'azure-devops')
    assert.equal(await resource.getByRole('option', { name: /GitHub/ }).count(), 0)

    assert.deepEqual(mutations, [], 'Adding catalog actions must not change integrations or launch a run')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    const getNode = id => flow.graph.nodes.find(node => node.id === id)
    assert.deepEqual(getNode(deliveryId).config, { mode: 'diff' })
    assert.deepEqual(getNode(genericId).config, {})
    assert.deepEqual(getNode(slackId).config, { ...config('notification.send'), resourceId: 'slack-team' })
    assert.equal(getNode(slackId).actionProvider, 'slack')
    assert.deepEqual(flow.graph.edges.find(edge => edge.target === slackId), { source: 'condition', target: slackId, when: 'false' })
    assert.deepEqual(getNode(teamsId).config, config('notification.send'))
    assert.equal(getNode(teamsId).actionProvider, 'teams')
    assert.deepEqual(getNode(azureId).config, config('pipeline.run'))
    assert.equal(getNode(azureId).actionProvider, 'azure-devops')
    assert.equal(mutations.length, 1)

    await page.reload()
    await selector.selectOption(teamsId)
    assert.equal(await action.inputValue(), `notification.send:${version('notification.send')}`)
    assert.equal(await provider.inputValue(), 'teams')
    assert.equal(await resource.getByRole('option').count(), 1)
    await selector.selectOption(slackId)
    assert.equal(await resource.inputValue(), 'slack-team')
    await action.selectOption(`staging.verify:${version('staging.verify')}`)
    assert.equal(await provider.count(), 0, 'Changing action kind must clear an incompatible provider preference')
    assert.equal(await resource.inputValue(), '')
    console.log('PASS: active lifecycle action search, scoped resources, branch insertion, keyboard and drag, and reload.')
  } finally {
    await page.close()
  }
}

async function lifecycleSmoke(browser, base) {
  await actionSearchSmoke(browser, base)
  const github = { id: 'github-life', name: 'GitHub Yaşam Döngüsü', role: 'owner',
    source: { kind: 'git', location: 'https://github.com/studio/catalog.git', ref: 'refs/heads/release' } }
  const azure = { id: 'azure-life', name: 'Azure Yaşam Döngüsü', role: 'owner',
    source: { kind: 'git', location: 'https://dev.azure.com/studio/product/_git/catalog', ref: 'refs/tags/v1' } }
  const visible = [{ id: 'gh', name: 'GitHub servisi', provider: 'github', scope: 'project', authMode: 'oauth' },
    { id: 'az', name: 'Azure servisi', provider: 'azure-devops', scope: 'project', authMode: 'oauth' }]
  const graph = { nodes: [{ id: 'start', type: 'trigger', label: 'Görev', config: {}, x: 0, y: 0 }], edges: [] }
  const original = { id: 'business', name: 'Fatura onayı', graph, revision: 2, publishedVersion: 2 }
  const existingDraft = { id: 'unpublished', name: 'Yayımlanmamış taslak', graph, revision: 1 }
  const rows = [original, existingDraft]
  const resources = [
    { id: 'tasks', name: 'Ürün işleri', kind: 'task', provider: 'github', connectionId: 'gh', config: {} },
    { id: 'pipe', name: 'Staging işlem hattı', kind: 'pipeline', provider: 'github', connectionId: 'gh', config: {} },
    { id: 'probe', name: 'Staging doğrulama', kind: 'staging', provider: 'http', config: {} },
    { id: 'notice', name: 'Takım bildirimi', kind: 'notification', provider: 'slack', config: {} },
  ]
  const created = []
  const discoveries = []
  const retryCalls = []
  const oauthCalls = []
  const apps = ['github', 'azure-devops', 'jira', 'teams', 'slack'].map(provider => ({
    provider, configured: false, redirectUri: `https://studio.example.test/api/integrations/oauth/callback/${provider}`,
  }))
  const attempt = { nodeId: 'verify', operationId: 'attempt-1', attempt: 1, state: 'uncertain', updatedAt: '2026-01-01T00:00:00Z',
    output: { summary: 'Denetim yanıtı belirsiz.', url: 'https://staging.example.test/report', revision: 'a'.repeat(40),
      checks: [{ id: 'health', path: '/health', status: 200, passed: true }] } }
  const result = { id: 'run-life', flowId: original.id, version: 2, status: 'interrupted', pendingNodeId: 'verify',
    createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z', requestedBy: 'admin',
    trigger: { provider: 'github', taskIdentity: { resourceId: 'tasks', taskId: '42' } },
    graph: { nodes: [{ id: 'verify', type: 'action', label: 'Ortam kanıtı', x: 0, y: 0, config: {} }], edges: [] },
    steps: { verify: { status: 'interrupted', output: { ...attempt.output, actionState: 'uncertain', retryable: true } } },
    operations: [attempt],
  }
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: 'light' })
  page.setDefaultTimeout(10_000)
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const url = new URL(req.url())
      const path = url.pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'admin', username: 'admin', isAdmin: true })
      if (path === '/api/projects') return reply([github, azure])
      if (path === '/api/action-catalog') return reply(catalog)
      if (path === '/api/integrations/oauth/apps') return reply(apps)
      if (path === '/api/integrations/oauth/apps/teams' && req.method() === 'PUT') {
        oauthCalls.push(req.postDataJSON())
        Object.assign(apps[3], { configured: true, clientId: oauthCalls.at(-1).clientId })
        return reply(apps[3])
      }
      if (path.endsWith('/members')) return reply([])
      if (path.endsWith('/github-source')) return reply({ source: github.source, connectionId: null })
      if (path.endsWith('/github-source/app')) return reply({ installUrl: null })
      if (path.endsWith('/connections')) return reply(visible)
      if (path.endsWith('/agent-profiles')) return reply([])
      if (path.endsWith('/connection-defaults')) return reply({ personal: {}, shared: {} })
      if (path.endsWith('/integrations/resources')) return reply(resources)
      if (path.endsWith('/integrations/discover')) {
        const body = req.postDataJSON()
        discoveries.push(body)
        const endpoint = body.connectionId === 'az'
          ? [{ id: '74', label: 'Azure pipeline 74', config: { pipelineId: 74 } }]
          : [{ id: 'build', label: 'GitHub staging', config: { workflow: 'staging.yml' } }]
        return reply({ items: endpoint, hasMore: false })
      }
      if (path.endsWith('/flows')) {
        if (req.method() === 'GET') return reply(rows)
        const payload = req.postDataJSON()
        created.push(payload)
        const flow = { ...payload, id: `lifecycle-${created.length}`, revision: 1 }
        rows.push(flow)
        return reply(flow, 201)
      }
      if (path.endsWith('/draft') && req.method() === 'PUT') {
        const id = path.split('/').at(-2)
        const row = rows.find(row => row.id === id)
        Object.assign(row, req.postDataJSON(), { revision: row.revision + 1 })
        return reply(row)
      }
      if (path.includes('/flows/')) return reply(rows.find(row => row.id === path.split('/').at(-1)))
      if (path.endsWith('/runs/run-life')) return reply(result)
      if (path.endsWith('/runs/run-life/retry')) {
        retryCalls.push(req.postDataJSON())
        result.status = 'waiting_external'
        result.steps.verify.status = 'waiting_external'
        return reply(result)
      }
      return reply([], 404)
    })
    const button = name => page.getByRole('button', { name, exact: true })
    const link = name => page.getByRole('link', { name, exact: true })
    const create = page.getByRole('dialog', { name: 'Akış oluştur', exact: true })
    const editor = page.locator('#editor-inspector')
    const chooseStep = label => page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption({ label })
    const openLifecycle = async () => {
      await button('Akış oluştur').click()
      await create.getByRole('combobox', { name: 'Başlangıç şablonu' }).selectOption('lifecycle')
      await openStep(create, 'Ayarlar')
    }

    await page.goto(new URL(`/?project=${github.id}`, base).href)
    await page.locator('.workflow-table-head').waitFor()
    const readContrast = () => page.locator('.workflow-table-head').evaluate(element => {
      const styles = getComputedStyle(element)
      const luminance = color => color.match(/[\d.]+/g).slice(0, 3).map(Number)
        .map(channel => channel / 255).map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4)
        .reduce((sum, value, index) => sum + value * [.2126, .7152, .0722][index], 0)
      const values = [luminance(styles.color), luminance(styles.backgroundColor)].sort((a, b) => b - a)
      return (values[0] + .05) / (values[1] + .05)
    })
    assert.ok(await readContrast() >= 4.5)
    await button('Koyu tema').click()
    assert.ok(await readContrast() >= 4.5)
    await page.reload()
    await page.locator('.workflow-table-head').waitFor()
    assert.equal(await button('Koyu tema').getAttribute('aria-pressed'), 'true')
    await openLifecycle()
    assert.equal(await create.getByLabel('Hedef dal', { exact: true }).inputValue(), 'release')
    await create.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'lifecycle-1')
    assert.equal(created[0].graph.nodes.find(node => node.id === 'deliver').config.base, 'release')
    assert.deepEqual(created[0].graph.nodes.find(node => node.id === 'pipeline').config.inputs, {
      revision: { from: 'deliver', path: 'mergeSnapshot' }, ref: { from: 'deliver', path: 'targetRef' },
    })
    assert.deepEqual(created[0].graph.nodes.find(node => node.id === 'start').config.inputs.taskId, { from: 'trigger', path: 'taskId' })
    assert.equal(created[0].graph.nodes.find(node => node.id === 'verify').config.repairOnFailure, true)
    assert.equal(await page.locator('.react-flow').evaluate(root => root.classList.contains('dark')), true)
    await chooseStep('Görevi başlat')
    const taskOutputOptions = await editor.getByRole('combobox', { name: 'Görev kimliği kaynağı' }).getByRole('option').allTextContents()
    assert.ok(taskOutputOptions.includes('Görev · Görev kimliği'))
    assert.ok(taskOutputOptions.every(text => !text.includes('GitHub issue numarası') && !text.includes('Azure Boards öğe kimliği')))
    await chooseStep('Ortamı doğrula')
    const checks = [{ id: 'details', path: '/orders/sample', steps: [
      { kind: 'click', selector: 'button.details' }, { kind: 'expectText', selector: '#details', text: 'Visible' },
    ] }]
    const browserChecks = editor.getByRole('textbox', { name: 'Göreve bağlı tarayıcı senaryoları (JSON)', exact: true })
    await browserChecks.fill('{"invalid":"not an array"}')
    assert.equal(await button('Kaydet').isDisabled(), true)
    await browserChecks.fill(JSON.stringify(checks))
    await editor.getByRole('checkbox', { name: 'Doğrulama başarısızsa düzeltmeyi dene' }).check()
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    const verification = rows.at(-1).graph.nodes.find(node => node.id === 'verify').config
    assert.deepEqual(verification.inputs.browserChecks, checks)
    assert.equal(verification.repairOnFailure, true)

    await page.getByRole('combobox', { name: 'Proje', exact: true }).selectOption(azure.id)
    await openLifecycle()
    const target = create.getByLabel('Hedef dal', { exact: true })
    assert.equal(await target.getAttribute('required'), '')
    assert.equal(await target.inputValue(), '')
    await create.getByRole('button', { name: 'Taslak oluştur' }).click()
    assert.equal(created.length, 1)
    await target.fill('release/v1')
    await create.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'lifecycle-2')
    assert.equal(created[1].graph.nodes.find(node => node.id === 'deliver').config.base, 'release/v1')
    await button('Adım ekle').click()
    await page.getByRole('button', { name: /Alt akış Yayımlanmış/ }).click()
    const subflow = editor.getByRole('combobox', { name: 'Yayımlanmış alt akış' })
    await subflow.selectOption(original.id)
    assert.equal(await subflow.getByRole('option', { name: /Yayımlanmamış/ }).count(), 0)
    await editor.getByLabel('Sabit alt akış sürümü').fill('1')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(rows.at(-1).graph.nodes.find(node => node.type === 'subflow').config, { flowId: original.id, version: 1, inputs: {} })

    await link('Proje kaynakları').click()
    await button('Kaynak ekle').click()
    const resource = page.getByRole('dialog', { name: 'Proje kaynağı ekle' })
    const select = name => resource.getByRole('combobox', { name, exact: true })
    await select('Kaynak türü').selectOption('pipeline')
    await select('Sağlayıcı').selectOption('azure-devops')
    await select('Bağlantı').selectOption('az')
    await nextStep(resource)
    await resource.getByLabel('Azure DevOps kuruluşu').fill('studio')
    await resource.getByLabel('Azure DevOps projesi').fill('first')
    await button('İşlem hattını bul').click()
    await select('İşlem hattını bul').selectOption('74')
    const pipeline = resource.getByLabel('İşlem hattı kimliği')
    assert.equal(await pipeline.inputValue(), '74')
    await resource.getByLabel('Azure DevOps projesi').fill('other')
    assert.equal(await pipeline.inputValue(), '')
    await pipeline.fill('91')
    await resource.getByLabel('Azure DevOps kuruluşu').fill('another-unit')
    assert.equal(await resource.getByLabel('Azure DevOps projesi').inputValue(), '')
    assert.equal(await pipeline.inputValue(), '')
    await openStep(resource, 'Kaynak')
    await select('Sağlayıcı').selectOption('github')
    await select('Bağlantı').selectOption('gh')
    await nextStep(resource)
    await resource.getByLabel('Depo', { exact: true }).fill('studio/first')
    await button('GitHub iş akışını bul').click()
    await select('GitHub iş akışını bul').selectOption('build')
    const workflow = resource.getByLabel('İş akışı dosyası veya kimliği')
    assert.equal(await workflow.inputValue(), 'staging.yml')
    await resource.getByLabel('Depo', { exact: true }).fill('studio/other')
    assert.equal(await workflow.inputValue(), '')
    assert.deepEqual(discoveries.map(body => [body.kind, body.context]), [
      ['workflows', { organization: 'studio', project: 'first' }], ['workflows', { repository: 'studio/first' }],
    ])

    await page.goto(new URL(`/?project=${github.id}&view=settings`, base).href)
    await page.getByText('Servis oturum uygulamaları · Studio geneli', { exact: true }).click()
    for (const title of ['GitHub', 'Azure DevOps', 'Jira', 'Microsoft Teams', 'Slack']) await button(`${title} ayarları`).waitFor()
    await button('Microsoft Teams ayarları').click()
    const app = page.getByRole('dialog', { name: 'Microsoft Teams uygulaması' })
    await app.getByLabel('İstemci kimliği').fill('teams-fixture')
    await app.getByLabel('İstemci sırrı').fill('fixture-only')
    await app.getByLabel('Entra kiracı kimliği').fill('9a03fac1-ef6f-4532-8522-0c8c0a8d03ce')
    await button('Uygulamayı kaydet').click()
    await app.waitFor({ state: 'hidden' })
    assert.equal(oauthCalls[0].redirectUri, apps[3].redirectUri)
    assert.equal(oauthCalls[0].tenantId, '9a03fac1-ef6f-4532-8522-0c8c0a8d03ce')

    await page.goto(new URL(`/?project=${github.id}&view=runs&run=run-life`, base).href)
    await page.getByRole('heading', { name: 'Ortam kanıtı' }).waitFor()
    await page.getByRole('link', { name: 'Sağlayıcıda aç' }).first().waitFor()
    await page.getByText('Sağlayıcı işlem geçmişi', { exact: true }).click()
    await page.getByText('Deneme 1 · Sağlayıcı sonucu belirsiz', { exact: true }).waitFor()
    assert.equal(await button('Yeniden çalıştır').count(), 0)
    await button('Sağlayıcı durumunu yeniden kontrol et').click()
    await page.getByText('Sağlayıcı bekleniyor', { exact: true }).first().waitFor()
    assert.equal(retryCalls[0].nodeId, 'verify')
    assert.match(retryCalls[0].requestId, /^[0-9a-f-]{36}$/)
    console.log('PASS: lifecycle branch refs, typed mappings, subflow pinning, discovery invalidation, dark contrast and targeted receipt recheck.')
  } finally {
    await page.close()
  }
}

module.exports = { actionSearchSmoke, lifecycleSmoke }
