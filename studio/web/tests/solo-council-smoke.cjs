const assert = require('node:assert/strict')
const { openStep } = require('./steps.cjs')

async function soloCouncilSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  page.setDefaultTimeout(8_000)
  const project = { id: 'solo-project', name: 'WeatherForecast', source: { kind: 'local', location: 'weatherforecast' }, role: 'owner' }
  const user = { id: 'solo-user', username: 'solo', isAdmin: true }
  const device = { id: 'work-device', name: 'İş Codex’i', provider: 'codex', scope: 'personal', authMode: 'device' }
  const backupDevice = { ...device, id: 'backup-device', name: 'Yedek Codex' }
  const projectPath = `/api/projects/${project.id}`
  const flowId = 'weather'
  const flowPath = `${projectPath}/flows/${flowId}`
  const runPath = `${projectPath}/runs/weather-run`
  const preferredBindings = { 'paired-design': 'retired-claude', codex: device.id }
  const design = graph => graph.nodes.find(node => node.id === 'council')
  const reviewer = graph => graph.nodes.find(node => node.id === 'reviewer')
  let draft, published, run, savedDesign
  const starts = []
  const resumes = []

  try {
    await page.route('**/api/**', route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      const method = request.method()
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply(user)
      if (path === '/api/projects') return reply([project])
      if (path === `${projectPath}/connections`) return reply([device, backupDevice])
      if (path === `${projectPath}/agent-profiles`) return reply([])
      if (path === `${projectPath}/flows` && method === 'GET') return reply(draft ? [draft] : [])
      if (path === `${projectPath}/flows` && method === 'POST') {
        const { name, graph } = request.postDataJSON()
        assert.equal(name, 'WeatherForecast .NET')
        assert.equal(design(graph).label, 'Tasarım konseyi')
        assert.equal(Object.hasOwn(design(graph).config, 'mode'), false)
        assert.equal(reviewer(graph).config.agent, 'claude')
        const council = design(graph)
        savedDesign = { ...council.config, connections: { codex: 'design-codex', claude: 'paired-design' }, codexModel: 'design-model', claudeModel: 'peer-model' }
        council.config = savedDesign
        reviewer(graph).config.connection = 'paired-design'
        draft = { id: flowId, revision: 1, name, graph, connectionIds: preferredBindings }
        return reply(draft, 201)
      }
      if (path === flowPath) return reply(draft)
      if (path === `${flowPath}/draft` && method === 'PUT') {
        const update = request.postDataJSON()
        assert.equal(update.revision, draft.revision)
        draft = { ...draft, ...update, revision: draft.revision + 1 }
        return reply(draft)
      }
      if (path === `${flowPath}/publish` && method === 'POST') {
        assert.equal(request.postDataJSON().revision, draft.revision)
        published = { version: 1, graph: draft.graph, connectionIds: draft.connectionIds }
        draft = { ...draft, publishedVersion: published.version }
        return reply(draft)
      }
      if (path === `${flowPath}/published`) return reply(published)
      if (path === `${projectPath}/runs` && method === 'POST') {
        const input = request.postDataJSON()
        starts.push(input)
        run = {
          id: 'weather-run', flowId, requestedBy: user.id, version: published.version, status: 'waiting_connection',
          createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z', graph: published.graph,
          connectionIds: { ...published.connectionIds, ...input.connectionIds }, pendingNodeId: 'council',
          steps: { council: { status: 'waiting_connection', output: { aliases: ['design-codex'] } } },
        }
        return reply(run, 201)
      }
      if (path === runPath) return reply(run)
      if (path === `${runPath}/resume` && method === 'POST') {
        resumes.push(request.postDataJSON())
        run = { ...run, status: 'succeeded', pendingNodeId: undefined, steps: { council: { status: 'succeeded', output: {
          mode: 'codex-only', participant: 'codex', decision: 'Yayınlanan uç noktayı iki HTTP isteğiyle doğrula.',
          blockingObjections: [], summary: 'Codex returned an advisory design recommendation.',
          artifacts: [{ type: 'council', name: 'codex-recommendation.json', content: '{"recommendation":"Yayınlanan uç noktayı iki HTTP isteğiyle doğrula.","blocking_objections":[]}' }],
        } } } }
        return reply(run)
      }
      return reply({ error: `Unexpected fixture request ${method} ${path}` }, 500)
    })

    const button = name => page.getByRole('button', { name, exact: true })
    const choose = label => page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption({ label })
    const inspector = page.locator('#editor-inspector')
    const participant = inspector.getByRole('combobox', { name: 'Katılımcılar', exact: true })
    const bindings = page.getByRole('complementary', { name: 'Bağlantı eşlemeleri', exact: true })
    const binding = (region, name) => region.getByRole('combobox', { name, exact: true })
    const editorUrl = new URL(`/?project=${project.id}&flow=${flowId}`, base).href

    await page.goto(new URL(`/?project=${project.id}`, base).href)
    await page.getByRole('button', { name: 'Akış oluştur', exact: true }).click()
    await page.getByLabel('Başlangıç şablonu').selectOption('weather')
    await openStep(page.getByRole('dialog', { name: 'Akış oluştur' }), 'Ayarlar')
    await button('Taslak oluştur').click()
    await choose('Tasarım konseyi')
    assert.equal(await participant.inputValue(), 'pair')
    assert.deepEqual(await participant.getByRole('option').allTextContents(), ['Codex ve Claude Code', 'Yalnızca Codex'])
    await inspector.getByText('Model ve depo erişimi', { exact: true }).click()
    assert.equal(await inspector.getByLabel('Claude modeli', { exact: true }).inputValue(), 'peer-model')
    assert.equal(await inspector.getByLabel('Claude Code bağlantı adı', { exact: true }).inputValue(), 'paired-design')
    await participant.selectOption({ label: 'Yalnızca Codex' })
    await inspector.getByText('Codex tek bir tasarım önerisi hazırlar.', { exact: true }).waitFor()
    assert.equal(await inspector.getByLabel('Claude Code bağlantı adı', { exact: true }).count(), 0)
    assert.equal(await inspector.getByLabel('Claude modeli', { exact: true }).count(), 0)
    assert.equal(await inspector.getByLabel('Codex modeli', { exact: true }).inputValue(), 'design-model')
    assert.equal(await inspector.getByLabel('Codex bağlantı adı', { exact: true }).inputValue(), 'design-codex')
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)

    await button('Kimlik bilgisi eşlemeleri').click()
    assert.equal(await binding(bindings, 'paired-design').inputValue(), 'retired-claude', 'The Claude reviewer still uses this alias.')
    assert.equal(await binding(bindings, 'paired-design').getByRole('option', { name: /Codex/ }).count(), 0)
    await choose('Bağımsız inceleme')
    await binding(inspector, 'Ajan').selectOption({ label: 'Codex' })
    await button('Kimlik bilgisi eşlemeleri').click()
    await binding(bindings, 'design-codex').selectOption({ label: 'İş Codex’i · Codex (Kişisel)' })
    assert.equal(await binding(bindings, 'paired-design').count(), 0, 'A binding used only by the dormant Claude participant is hidden.')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(design(draft.graph).config, { ...savedDesign, mode: 'codex-only' })
    assert.equal(design(draft.graph).label, 'Tasarım konseyi')
    assert.deepEqual(draft.connectionIds, { ...preferredBindings, 'design-codex': device.id })
    await button('Yayımla').click()
    await page.getByText('Akış yayımlandı.', { exact: true }).waitFor()

    await page.reload()
    await choose('Tasarım konseyi')
    assert.equal(await participant.inputValue(), 'codex-only')
    assert.equal(await inspector.getByRole('textbox', { name: 'Konsey istemi', exact: true }).inputValue(), savedDesign.prompt)
    await button('Görevi çalıştır').click()
    const start = page.getByRole('dialog', { name: 'Görevi çalıştır', exact: true })
    await start.getByRole('button', { name: 'Değiştir', exact: true }).click()
    const designChoice = binding(start, 'Codex bağlantısı · design-codex')
    assert.equal(await designChoice.inputValue(), device.id)
    assert.equal(await binding(start, 'Codex bağlantısı · codex').inputValue(), device.id)
    assert.equal(await start.getByRole('combobox', { name: /paired-design|Claude Code/ }).count(), 0)
    await designChoice.selectOption(backupDevice.id)
    await start.getByLabel('Görev başlığı').fill('Tasarımı doğrula')
    await start.getByRole('button', { name: 'Çalıştır', exact: true }).click()
    await page.getByRole('heading', { name: 'Bağlantı gerekiyor', exact: true }).waitFor()
    assert.deepEqual(starts, [{ flowId, input: { title: 'Tasarımı doğrula', description: '' }, connectionIds: { 'design-codex': backupDevice.id }, expectedVersion: 1 }])
    assert.equal(await binding(page, 'paired-design').count(), 0)
    await binding(page, 'design-codex').selectOption(device.id)
    await button('Çalıştırmayı sürdür').click()
    await page.getByText('Codex returned an advisory design recommendation.', { exact: true }).waitFor()
    await page.getByText('codex-recommendation.json', { exact: true }).waitFor()
    assert.deepEqual(resumes, [{ connectionIds: { 'design-codex': device.id } }])

    await page.goto(editorUrl)
    await choose('Tasarım konseyi')
    await participant.selectOption({ label: 'Codex ve Claude Code' })
    await inspector.getByText('Model ve depo erişimi', { exact: true }).click()
    assert.equal(await inspector.getByLabel('Claude modeli', { exact: true }).inputValue(), 'peer-model')
    assert.equal(await inspector.getByLabel('Claude Code bağlantı adı', { exact: true }).inputValue(), 'paired-design')
    await button('Kimlik bilgisi eşlemeleri').click()
    assert.equal(await binding(bindings, 'paired-design').inputValue(), 'retired-claude')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(design(draft.graph).config, savedDesign, 'Switching to two participants restores the legacy config shape.')
    assert.equal(design(published.graph).config.mode, 'codex-only', 'Changing the draft leaves the published version intact.')
    console.log('PASS: council participant selection, inactive and shared aliases, named Codex device, save, publish, reopen, start and resume, and legacy round trip.')
  } finally {
    await page.close()
  }
}

module.exports = { soloCouncilSmoke }
