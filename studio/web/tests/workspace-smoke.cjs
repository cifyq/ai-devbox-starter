const assert = require('node:assert/strict')
const { assertOpenPicker, supportsSelectPicker } = require('./select-picker.cjs')
const { openStep } = require('./steps.cjs')

async function workspaceSmoke(browser, base) {
  const sources = { kind: 'git', location: 'https://example.test/repo' }
  const projects = [
    { id: 'platform', name: 'Platform Mühendisliği', role: 'member', source: sources },
    { id: 'support', name: 'Destek', role: 'member', source: sources },
    { id: 'new', name: 'Yeni ürün', role: 'member', source: sources },
  ]
  const connection = { id: 'shared', name: 'Paylaşılan Codex', provider: 'codex', scope: 'project' }
  const personal = { id: 'github-personal', name: 'Mevcut GitHub hesabım', provider: 'github', scope: 'personal', authMode: 'oauth' }
  const profile = { id: 'coder', name: 'Ekip kodlayıcısı', agent: 'codex', role: 'coder', connectionId: connection.id, revision: 3, skills: [], mcpServers: [] }
  const graph = {
    nodes: [
      { id: 'trigger', type: 'trigger', label: 'Başlangıç', x: 10, y: 80, config: {} },
      { id: 'if', type: 'condition', label: 'Koşul', x: 240, y: 80, config: {} },
      { id: 'http', type: 'http', label: 'İstek', x: 460, y: 30, config: {} },
      { id: 'skip', type: 'transform', label: 'Atla', x: 460, y: 130, config: {} },
    ],
    edges: [
      { source: 'trigger', target: 'if' },
      { source: 'if', target: 'http', when: 'true' },
      { source: 'if', target: 'skip', when: 'false' },
    ],
  }
  const platformFlows = [
    { id: 'api', name: 'API doğrulama', graph, revision: 7, publishedVersion: 2, updatedAt: '2026-12-08T19:00:00Z' },
    { id: 'approval', name: 'Ekip onayı', graph, revision: 1, updatedAt: '2026-12-08T18:00:00Z' },
  ]
  const run = {
    id: 'api-check-run', flowId: 'api', version: 2, status: 'waiting_external', requestedBy: 'member',
    createdAt: '2026-12-08T19:00:00Z', updatedAt: '2026-12-08T19:00:00Z', graph, steps: {},
  }
  const resourceName = 'UzunDepoErişimi'.repeat(7)
  const triggerName = 'Yayımlanan akış için webhook'
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } })
  try {
    const page = await context.newPage()
    const supportsPicker = await supportsSelectPicker(page)
    let created, fromTemplate, runRequests = 0, runUnavailable = true
    let connectionDiscovery = 'none'
    let finishConnectionLookup
    const pendingConnectionLookup = new Promise(resolve => { finishConnectionLookup = resolve })
    await page.route('**/api/**', route => {
      const request = route.request()
      const pathname = new URL(request.url()).pathname
      const reply = json => route.fulfill({ json })
      if (pathname === '/api/auth/me') return reply({ id: 'member', username: 'üye', isAdmin: false })
      if (pathname === '/api/projects') return reply(projects)
      if (pathname === '/api/projects/new/connections') {
        if (connectionDiscovery === 'delayed') return pendingConnectionLookup.then(() =>
          route.fulfill({ status: 503, json: { error: 'Bağlantılar geçici olarak yüklenemedi.' } }))
        return reply(connectionDiscovery === 'ready' ? [personal] : [])
      }
      if (pathname === '/api/projects/new/agent-profiles') return reply([])
      if (pathname.endsWith('/agent-profiles')) return reply([profile])
      if (pathname.endsWith('/connections')) return reply([connection])
      if (pathname === '/api/projects/platform/flows') return reply(platformFlows)
      if (pathname === '/api/projects/platform/flows/api') return reply(platformFlows[0])
      if (pathname === '/api/projects/platform/flows/approval') return reply(platformFlows[1])
      if (pathname === '/api/projects/platform/runs') {
        runRequests += 1
        return runUnavailable ? route.fulfill({ status: 503, json: { error: 'Çalıştırma geçmişine ulaşılamadı.' } }) : reply([run])
      }
      if (pathname === `/api/projects/platform/runs/${run.id}`) return reply(run)
      if (pathname === '/api/projects/platform/triggers') return reply([
        { id: 'hook', name: triggerName, flowId: 'api', provider: 'generic', url: '/api/hooks/fixture' },
      ])
      if (pathname === '/api/projects/platform/integrations/resources') return reply([
        { id: 'repository', name: resourceName, kind: 'repository', provider: 'github', config: { repository: `team/${resourceName}`, purposes: ['checkout'] } },
      ])
      if (pathname === '/api/projects/new/integrations/resources' || pathname === '/api/projects/new/runs') return reply([])
      if (pathname === '/api/projects/new/flows') {
        if (request.method() !== 'POST') return reply(fromTemplate ? [fromTemplate] : [])
        fromTemplate = { ...request.postDataJSON(), id: 'weather', revision: 1 }
        return reply(fromTemplate)
      }
      if (pathname === '/api/projects/new/flows/weather') return reply(fromTemplate)
      if (pathname === '/api/projects/support/flows') {
        if (request.method() !== 'POST') return reply(created ? [created] : [])
        created = { ...request.postDataJSON(), id: 'sample', revision: 1 }
        return reply(created)
      }
      if (pathname === '/api/projects/support/flows/sample') return reply(created)
      return route.fulfill({ status: 404, json: { error: `Unexpected request ${pathname}` } })
    })
    await page.goto(base)
    const apiRow = page.locator('.workflow-row').filter({ hasText: 'API doğrulama' })
    const feature = page.getByRole('region', { name: 'GitHub görevinden taslak PR’a', exact: true })
    await apiRow.getByText('Yayında · v2', { exact: true }).waitFor()
    assert.equal(await page.getByRole('button', { name: 'Görev ver', exact: true }).count(), 1)
    const composerTitle = page.getByRole('heading', { name: 'Ne yapılmasını istiyorsunuz?' })
    assert.ok((await composerTitle.boundingBox()).y < (await apiRow.boundingBox()).y)
    assert.equal(await feature.count(), 0, 'Existing workflows are visible before starter templates')
    await page.getByText('Başlangıç şablonları', { exact: true }).click()
    await feature.waitFor()
    assert.equal(await feature.locator('.workflow-preview-node').count(), 5)
    assert.equal(await feature.locator('.workflow-preview-edge').count(), 4)
    assert.match(await feature.getByRole('list', { name: 'Önizlemedeki adımlar ve bağlantılar' }).innerText(),
      /GitHub görevi açıldı.*Görevi uygula.*Proje kabul testleri.*Bağımsız inceleme.*Taslak çekme isteği aç/s)
    await apiRow.getByRole('button').click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'api')
    await page.goBack()
    await apiRow.waitFor()
    assert.equal(await page.getByRole('button', { name: 'Sağlayıcıları bağla' }).count(), 0)

    const status = page.getByLabel('Yayın durumu')
    if (supportsPicker) {
      await status.click()
      await assertOpenPicker(status)
      await page.keyboard.press('End')
      await page.keyboard.press('Escape')
      assert.equal(await status.inputValue(), 'all', 'Cancel without changing the filter')
      assert.ok(await status.evaluate(select => !select.matches(':open') && select === document.activeElement))

      await page.keyboard.press('Space')
      await page.keyboard.press('End')
      await page.keyboard.press('Enter')
      assert.equal(await status.inputValue(), 'draft', 'Commit the new filter with the keyboard')
    } else {
      await status.selectOption('draft')
    }
    await page.getByRole('button', { name: 'Ekip onayı', exact: true }).waitFor()
    assert.equal(await apiRow.count(), 0)
    await page.getByRole('searchbox', { name: 'Akış ara' }).fill('xyz')
    await page.getByRole('heading', { name: 'Aramaya uygun akış yok' }).waitFor()
    await page.getByRole('button', { name: 'Filtreleri temizle' }).click()
    await apiRow.waitFor()

    const expand = page.getByRole('button', { name: 'Menüyü aç' })
    assert.equal(await page.getByRole('link', { name: 'Bağlantılar', exact: true }).count(), 0)
    await expand.focus()
    await page.keyboard.press('Enter')
    await page.getByRole('link', { name: 'Bağlantılar', exact: true }).focus()
    await page.keyboard.press('Enter')
    await page.getByRole('heading', { name: 'Bağlantılar', exact: true }).waitFor()
    assert.equal(new URL(page.url()).searchParams.get('project'), 'platform')
    assert.equal(await expand.getAttribute('aria-expanded'), 'false')

    await page.getByLabel('Proje', { exact: true }).selectOption('support')
    await page.getByText('projenizle paylaşılıyor.', { exact: false }).waitFor()
    assert.equal(await page.getByText('bağlantı testinden geçti.', { exact: false }).count(), 0)
    const openExample = page.getByRole('button', { name: 'Akış oluştur', exact: true })
    await openExample.click()
    const dialog = page.getByRole('dialog', { name: 'Akış oluştur' })
    const createDraft = dialog.getByRole('button', { name: 'Taslak oluştur', exact: true })
    const continueButton = dialog.getByRole('button', { name: 'Devam', exact: true })
    const createBounds = await continueButton.boundingBox()
    assert.ok(createBounds && createBounds.y + createBounds.height <= 844, 'Creation action fits the initial mobile dialog viewport')
    const template = dialog.getByLabel('Başlangıç şablonu')
    assert.equal(await template.inputValue(), 'manual-task')
    if (supportsPicker) {
      const name = dialog.getByRole('textbox', { name: 'Akış adı' })
      await name.fill('Henüz kaydedilmemiş akış adı')
      await template.click()
      await assertOpenPicker(template)
      await page.keyboard.press('ArrowDown')
      await page.keyboard.press('Escape')
      assert.equal(await dialog.count(), 1, 'The first Escape should dismiss only the picker')
      assert.equal(await template.inputValue(), 'manual-task')
      assert.ok(await template.evaluate(select => !select.matches(':open') && select === document.activeElement))
      assert.equal(await name.inputValue(), 'Henüz kaydedilmemiş akış adı')
      await page.keyboard.press('Escape')
      await dialog.waitFor({ state: 'hidden' })
      await openExample.click()
    }
    await template.selectOption('sample')
    assert.equal(await page.getByLabel('Kodlayıcı profili').inputValue(), profile.id)
    await openStep(dialog, 'Ayarlar')
    await createDraft.click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'sample')
    assert.equal(created.graph.nodes.find(node => node.type === 'coder').config.profileRevision, 3)
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
    await page.getByLabel('Proje', { exact: true }).selectOption('new')
    const starter = page.getByRole('region', { name: 'GitHub görevinden taslak PR’a', exact: true })
    await starter.getByRole('button', { name: 'Şablonu kullan' }).waitFor()
    assert.equal(await starter.locator('.workflow-preview-node').count(), 5)
    await page.getByRole('button', { name: 'Sağlayıcıları bağla' }).click()
    await page.getByRole('heading', { name: 'Bağlantılar', exact: true }).waitFor()
    assert.equal(new URL(page.url()).searchParams.get('project'), 'new')
    await page.getByRole('link', { name: 'Akışlar', exact: true }).click()
    await starter.getByRole('button', { name: 'Şablonu kullan' }).click()
    await template.selectOption('weather')
    await openStep(dialog, 'Ayarlar')
    await createDraft.click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'weather')
    assert.deepEqual(fromTemplate.graph.nodes.map(node => node.type), ['trigger', 'council', 'coder', 'test', 'reviewer', 'deliver'])
    assert.deepEqual(fromTemplate.graph.nodes.find(node => node.type === 'test').config, { recipe: 'project' })
    assert.deepEqual(fromTemplate.graph.nodes.find(node => node.type === 'deliver').config, { mode: 'diff' })
    assert.ok(fromTemplate.graph.edges.some(edge => edge.source === 'reviewer' && edge.target === 'deliver'))
    assert.equal(fromTemplate.connectionIds, undefined)

    await page.setViewportSize({ width: 320, height: 850 })
    const narrowRoute = async (project, view, heading) => {
      await page.goto(new URL(`/?project=${project}&view=${view}`, base).href)
      await page.getByRole('heading', { name: heading, exact: true }).waitFor()
    }
    const assertFits = async () => {
      const overflow = await page.evaluate(() => [
        document.documentElement, ...document.querySelectorAll('.studio-list, .studio-list-open, .studio-list-entry'),
      ].filter(element => element.scrollWidth > element.clientWidth + 1).map(element => element.className || element.tagName))
      assert.deepEqual(overflow, [], `320px overflow on ${page.url()}`)
    }
    await narrowRoute('platform', 'flows', 'Akışlar')
    await apiRow.waitFor()
    await assertFits()

    await narrowRoute('platform', 'runs', 'Çalıştırmalar')
    assert.equal(await page.getByRole('alert').innerText(), 'Çalıştırma geçmişine ulaşılamadı.')
    const failedRequests = runRequests
    runUnavailable = false
    await page.getByRole('button', { name: 'Tekrar dene' }).click()
    const history = page.getByRole('list', { name: 'Çalıştırma geçmişi' })
    const runRow = history.getByRole('button', { name: /API doğrulama.*Sağlayıcı bekleniyor/ })
    await runRow.waitFor()
    assert.equal(runRequests, failedRequests + 1)
    await assertFits()
    const statusContrast = () => history.getByText('Sağlayıcı bekleniyor').evaluate(badge => {
      const { color, backgroundColor } = getComputedStyle(badge)
      const luminance = value => value.match(/[\d.]+/g).slice(0, 3).map(Number)
        .map(channel => channel / 255).map(channel => channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4)
        .reduce((sum, channel, index) => sum + channel * [.2126, .7152, .0722][index], 0)
      const [dark, light] = [color, backgroundColor].map(luminance).sort((a, b) => a - b)
      return (light + .05) / (dark + .05)
    })
    assert.ok(await statusContrast() >= 4.5)
    await page.getByRole('button', { name: 'Menüyü aç' }).click()
    const theme = page.getByRole('button', { name: 'Koyu tema' })
    await theme.click()
    assert.equal(await theme.getAttribute('aria-pressed'), 'true')
    assert.ok(await statusContrast() >= 4.5)
    await assertFits()
    await runRow.focus()
    await page.keyboard.press('Enter')
    await page.waitForURL(url => url.searchParams.get('run') === run.id)
    await page.goBack()
    await runRow.waitFor()

    await narrowRoute('platform', 'agents', 'Ajanlarım')
    await page.getByRole('heading', { name: profile.name }).waitFor()
    await assertFits()
    await page.getByRole('button', { name: 'Ajan kataloğu' }).click()
    const catalogRow = page.getByRole('list', { name: 'Desteklenen ajanlar' }).getByRole('listitem').filter({ hasText: 'Claude Code' })
    const catalogName = await catalogRow.getByRole('heading', { name: 'Claude Code', exact: true }).boundingBox()
    const catalogStatus = await catalogRow.getByText('Studio ve terminal', { exact: true }).boundingBox()
    assert.ok(catalogStatus.y > catalogName.y && Math.abs(catalogStatus.x - catalogName.x) <= 1, 'Catalog status is below and aligned with its agent name')
    await assertFits()
    await page.getByRole('button', { name: 'Ajanlarıma dön' }).click()
    await page.getByRole('heading', { name: 'Ajanlarım' }).waitFor()

    await narrowRoute('platform', 'triggers', 'Tetikleyiciler')
    await page.getByRole('heading', { name: triggerName }).waitFor()
    assert.ok((await page.getByLabel('Webhook adresi').inputValue()).endsWith('/api/hooks/fixture'))
    assert.equal(await page.getByRole('button', { name: 'Tetikleyici ekle' }).count(), 0)
    await assertFits()

    await narrowRoute('platform', 'resources', 'Proje kaynakları')
    await page.getByRole('heading', { name: resourceName }).waitFor()
    await assertFits()
    await narrowRoute('new', 'resources', 'Proje kaynakları')
    await page.getByRole('button', { name: 'Bağlantılara git' }).click()
    await page.waitForURL(url => url.searchParams.get('view') === 'connections')

    connectionDiscovery = 'delayed'
    await narrowRoute('new', 'resources', 'Proje kaynakları')
    const addResource = page.getByRole('button', { name: 'Kaynak ekle', exact: true })
    const reconnectHint = page.getByText('Kaynak eklemek için desteklenen bir kişisel bağlantı oluşturun.', { exact: true })
    await page.getByRole('heading', { name: 'Henüz proje kaynağı yok', exact: true }).waitFor()
    await page.getByRole('status').filter({ hasText: 'Bağlantılar yükleniyor…' }).waitFor()
    assert.equal(await addResource.count(), 0)
    assert.equal(await reconnectHint.count(), 0)
    finishConnectionLookup()
    const retryConnection = page.getByRole('button', { name: 'Tekrar dene', exact: true })
    await retryConnection.waitFor()
    assert.equal(await page.getByRole('alert').innerText(), 'Bağlantılar geçici olarak yüklenemedi.')
    assert.equal(await reconnectHint.count(), 0)
    connectionDiscovery = 'ready'
    const resourcesUrl = page.url()
    await retryConnection.click()
    await addResource.click()
    const resourceDialog = page.getByRole('dialog', { name: 'Proje kaynağı ekle', exact: true })
    const resourceConnection = resourceDialog.getByRole('combobox', { name: 'Bağlantı', exact: true })
    await resourceConnection.waitFor()
    assert.deepEqual(await resourceConnection.locator('option').allTextContents(),
      ['Bağlantı seçin', 'Mevcut GitHub hesabım (Kişisel)'])
    assert.equal(page.url(), resourcesUrl)
    await page.keyboard.press('Escape')

    await narrowRoute('new', 'runs', 'Çalıştırmalar')
    await page.getByRole('button', { name: 'Akışlara git' }).click()
    await page.getByRole('heading', { name: 'Akışlar', exact: true }).waitFor()
    console.log('PASS: workflow library and onboarding, 320px workspace lists, run retry and navigation, theme contrast, and in-place resource connection recovery.')
  } finally {
    await context.close()
  }
}

module.exports = { workspaceSmoke }
