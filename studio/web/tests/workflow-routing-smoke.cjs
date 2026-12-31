const assert = require('node:assert/strict')
const { openStep, nextStep } = require('./steps.cjs')

async function workflowRoutingSmoke(browser, base) {
  const project = { id: 'routing', name: 'Akış projesi', role: 'owner', source: { kind: 'empty', location: '' } }
  const reader = { id: 'reader', name: 'Depo okuyucu', provider: 'github', scope: 'personal', authMode: 'key' }
  const writer = { ...reader, id: 'writer', name: 'PR yazarı', scope: 'project' }
  const model = { id: 'model', name: 'Proje Codex', provider: 'codex', scope: 'project', authMode: 'device' }
  const app = { ...reader, id: 'app', name: 'Depo uygulaması', authMode: 'github_app' }
  const primary = { kind: 'git', location: 'https://github.com/team/workflow.git' }
  const alternative = { kind: 'git', location: 'https://github.com/team/alternative.git' }
  const oldWrite = { id: 'old-write', name: 'İlk depo yazma izni', kind: 'repository', provider: 'github',
    source: primary, config: { purposes: ['pull-request'] } }
  const alternativeGrant = { ...oldWrite, id: 'alternative-grant', name: 'İkinci depo izni', source: alternative,
    config: { purposes: ['checkout', 'pull-request'] } }
  const flow = { id: 'routing-draft', name: 'Eski taslak', revision: 1, graph: {
    nodes: [{ id: 'start', type: 'trigger', label: 'Görev', x: 0, y: 0, config: {} }], edges: [],
  } }
  const published = { ...flow, id: 'published', name: 'Yayımlanmış akış', publishedVersion: 1 }
  const scopedDefault = { kind: 'git', location: 'https://github.com/team/project-a.git' }
  const scopedFlow = { id: 'scoped-git', name: 'Depo kimlik bilgileri', revision: 1, publishedVersion: null, graph: {
    nodes: [
      { id: 'start', type: 'trigger', label: 'Görev', x: 0, y: 0, config: { repository: alternative } },
      { id: 'deliver', type: 'deliver', label: 'Teslimat', x: 260, y: 0, config: { mode: 'draft-pr', connection: 'delivery' } },
    ], edges: [{ source: 'start', target: 'deliver' }],
  }, connectionIds: { codex: model.id, delivery: writer.id } }
  const flows = [flow, published]
  const profiles = [], triggers = []
  const projectPath = `/api/projects/${project.id}`
  const repoCalls = [], draftPosts = []
  const taskCalls = []
  const scopedWrites = []
  let scopedVersion, scopedOrigin, legacyConfirmed = false
  function visibleScoped(item) {
    const connectionIds = { ...item.connectionIds }
    const deliveryAlias = item.graph.nodes[1].config.connection
    if (!legacyConfirmed || (scopedOrigin && project.source.location !== scopedOrigin)) delete connectionIds[deliveryAlias]
    if (scopedOrigin && project.source.location !== scopedOrigin) delete connectionIds['github-read']
    return { ...item, connectionIds }
  }
  let savedSource, savedAccess
  const page = await browser.newPage({ viewport: { width: 1320, height: 880 } })
  page.setDefaultTimeout(8_000)
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const url = new URL(req.url())
      const path = url.pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'routing-user', username: 'routing-user', isAdmin: true })
      if (path === '/api/projects') return reply([project])
      if (path === `${projectPath}/members`) return reply([])
      if (path === `${projectPath}/connections`) return reply([reader, writer, model, app])
      if (path === `${projectPath}/connection-defaults`) return reply({ personal: {}, shared: {} })
      if (path === `${projectPath}/integrations/resources`) return reply([oldWrite, alternativeGrant])
      if (path === `${projectPath}/github-repositories`) {
        const key = url.searchParams.get('connectionId')
        repoCalls.push(key)
        const name = key === reader.id ? 'team/workflow' : key === app.id ? 'team/app-only' : 'team/different'
        return reply({ repositories: [{ fullName: name, defaultBranch: 'main' }], hasMore: false })
      }
      if (path === `${projectPath}/source`) {
        savedSource = req.postDataJSON()
        project.source = savedSource
        return reply(project)
      }
      if (path === `${projectPath}/github-source`) {
        if (req.method() === 'PUT') {
          savedAccess = req.postDataJSON()
          return reply({ repository: 'team/workflow', revision: 'a'.repeat(40) })
        }
        return reply({ source: project.source, connectionId: savedAccess?.connectionId ?? null })
      }
      if (path === `${projectPath}/github-source/app`) return reply({ installUrl: null })
      if (path === `${projectPath}/agent-profiles`) {
        if (req.method() === 'GET') return reply(profiles)
        const created = { ...req.postDataJSON(), id: 'staff-accountant', revision: 1 }
        profiles.push(created, { ...created, id: 'coder-profile', role: 'coder', roleTitle: undefined, name: 'Kayıtlı kodlayıcı', agent: 'codex', revision: 1 })
        return reply(created, 201)
      }
      if (path === `${projectPath}/flows`) {
        if (req.method() === 'GET') return reply(flows)
        const payload = req.postDataJSON()
        draftPosts.push(payload)
        flows.push({ ...payload, id: `weather-${draftPosts.length}`, revision: 1 })
        return reply(flows.at(-1), 201)
      }
      const scopedPath = `${projectPath}/flows/${scopedFlow.id}`
      if (path === scopedPath) return reply(visibleScoped(scopedFlow))
      if (path === `${scopedPath}/draft`) {
        const payload = req.postDataJSON()
        scopedWrites.push(payload)
        if (payload.confirmedConnectionAliases?.includes('delivery') &&
          payload.connectionIds?.delivery === scopedFlow.connectionIds.delivery) legacyConfirmed = true
        const restoringProject = scopedFlow.graph.nodes[0].config.repository && !payload.graph.nodes[0].config.repository
        Object.assign(scopedFlow, { ...structuredClone(payload), revision: scopedFlow.revision + 1 })
        if (restoringProject) {
          scopedOrigin = project.source.location
          scopedFlow.graph.nodes[0].config.repositoryConnection = 'github-read'
          const deliveryAlias = scopedFlow.graph.nodes[1].config.connection
          scopedFlow.connectionIds = { ...scopedFlow.connectionIds, 'github-read': reader.id, [deliveryAlias]: writer.id }
        }
        return reply(visibleScoped(scopedFlow))
      }
      if (path === `${scopedPath}/publish`) {
        assert.equal(req.postDataJSON().revision, scopedFlow.revision)
        scopedFlow.publishedVersion = (scopedFlow.publishedVersion ?? 0) + 1
        scopedVersion = structuredClone(scopedFlow)
        return reply(visibleScoped(scopedFlow))
      }
      if (path === `${scopedPath}/published`) return reply({
        version: scopedVersion.publishedVersion, graph: scopedVersion.graph, connectionIds: visibleScoped(scopedVersion).connectionIds,
        source: scopedVersion.graph.nodes[0].config.repository ?? project.source,
      })
      const current = flows.find(item => path === `${projectPath}/flows/${item.id}` || path === `${projectPath}/flows/${item.id}/draft`)
      if (current) {
        if (req.method() === 'PUT') Object.assign(current, { ...req.postDataJSON(), revision: current.revision + 1 })
        return reply(current)
      }
      if (path === `${projectPath}/flows/${published.id}/published`)
        return reply({ version: published.publishedVersion, graph: published.graph, connectionIds: {} })
      if (path === `${projectPath}/triggers`) {
        if (req.method() === 'GET') return reply(triggers)
        const { secret, ...payload } = req.postDataJSON()
        assert.equal(secret, 'fixture-trigger-key')
        triggers.push({ ...payload, id: 'filtered', url: '/api/hooks/filtered' })
        return reply(triggers.at(-1), 201)
      }
      if (path === `${projectPath}/triggers/filtered/fire`) {
        const data = req.postDataJSON()
        taskCalls.push(data)
        return data.input.event === 'ready' ? reply({ runId: 'merge' }, 202) : route.fulfill({ status: 204 })
      }
      if (path === `${projectPath}/runs/merge`) return reply({
        id: 'merge', flowId: published.id, version: 1, status: 'succeeded', createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z',
        source: primary,
        graph: { nodes: [{ id: 'deliver', type: 'deliver', label: 'Birleştirme', config: { mode: 'merge-pr' } }], edges: [] },
        steps: { deliver: { status: 'succeeded', repairKind: 'merge-conflict', repairState: 'approved',
          repairHistory: ['blocked', 'pending', 'merged'].map((mergeState, index) => ({
            round: index ? 1 : 0, type: 'deliver', nodeId: `deliver-${index}`, status: index ? 'succeeded' : 'failed',
            output: { mergeState, pullRequestUrl: 'https://github.com/team/workflow/pull/12',
              artifacts: [{ name: 'studio.patch', type: 'diff', content: 'fixture-patch' }] },
          })) } },
      })
      return reply({ error: `Unexpected fixture request ${req.method()} ${path}` }, 500)
    })
    const side = name => page.getByRole('link', { name, exact: true })
    const choose = label => page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption({ label })
    const button = name => page.getByRole('button', { name, exact: true })
    const inspector = page.locator('#editor-inspector')
    const useReader = async (area, projectDefault = false) => {
      if (projectDefault) {
        await button('Kaynağı değiştir').click()
        await area.getByText('HTTPS adresi, yerel klasör veya eski GitHub bağlantısı', { exact: true }).click()
        await area.getByText('GitHub deposu seç', { exact: true }).click()
      }
      else await area.getByRole('button', { name: 'Depo seç', exact: true }).click()
      await area.getByRole('combobox', { name: 'GitHub depo bağlantısı', exact: true }).selectOption(reader.id)
      await area.getByRole('combobox', { name: 'GitHub deposu', exact: true }).waitFor()
      assert.equal(await area.getByRole('combobox', { name: 'GitHub deposu', exact: true }).inputValue(), 'team/workflow')
      await area.getByRole('button', { name: 'Bu depoyu kullan', exact: true }).click()
    }

    await page.goto(new URL(`/?project=${project.id}`, base).href)
    await button('Akış oluştur').click()
    const create = page.getByRole('dialog', { name: 'Akış oluştur' })
    await create.getByLabel('Başlangıç şablonu').selectOption('weather')
    await openStep(create, 'Ayarlar')
    await useReader(create)
    await create.getByText('team/workflow', { exact: true }).last().waitFor()
    assert.equal(await create.getByLabel('GitHub yazma bağlantısı (isteğe bağlı)').getByRole('option', { name: /Depo okuyucu|uygulaması/ }).count(), 0)
    await create.getByLabel('GitHub yazma bağlantısı (isteğe bağlı)').selectOption(writer.id)
    await create.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'weather-1')
    const weatherDraft = draftPosts[0]
    assert.deepEqual(weatherDraft.graph.nodes[0].config, {
      repository: { kind: 'git', location: 'https://github.com/team/workflow.git' }, repositoryConnection: 'workflow-checkout',
    })
    assert.deepEqual(weatherDraft.connectionIds, { delivery: writer.id, 'workflow-checkout': reader.id })
    assert.deepEqual(project.source, { kind: 'empty', location: '' })

    await side('Ajanlarım').click()
    await button('Ajan oluştur').click()
    await page.getByLabel('Profil adı').fill('Muhasebe uzmanı')
    await page.getByRole('combobox', { name: 'Rol', exact: true }).selectOption('staff')
    await page.getByLabel('Rol adı').fill('Muhasebeci')
    await page.getByLabel('Rol talimatı (isteğe bağlı)').fill('Toplamları incele.')
    await page.getByRole('combobox', { name: 'Model bağlantısı', exact: true }).selectOption(model.id)
    const profileEditor = page.getByRole('dialog', { name: 'Ajan oluştur' })
    await openStep(profileEditor, 'MCP araçları')
    await button('Profili kaydet').click()
    await page.getByRole('heading', { name: 'Muhasebe uzmanı', exact: true }).waitFor()
    assert.deepEqual([profiles[0].role, profiles[0].roleTitle, profiles[0].instructions], ['staff', 'Muhasebeci', 'Toplamları incele.'])

    await side('Akışlar').click()
    await button(flow.name).click()
    await choose('Görev')
    await inspector.getByRole('button', { name: 'Tetikleyicileri ayarla' }).click()
    await page.getByText('Bu akışa tetikleyici bağlamak için önce akışı yayımlayın.', { exact: true }).waitFor()
    assert.equal(await page.getByRole('dialog', { name: 'Tetikleyici ekle' }).count(), 0)
    await page.goBack()
    await choose('Görev')
    await useReader(inspector)
    await button('Adım ekle').click()
    await page.getByRole('button', { name: /Özel ajan Kayıtlı bir rolü/ }).click()
    await inspector.getByLabel('Ajan profili').selectOption(profiles[0].id)
    await inspector.getByLabel('Görev istemi').fill('Güncel toplamı hesapla.')
    await button('Adım ekle').click()
    await page.getByRole('button', { name: /Teslimat Fark veya çekme isteği/ }).click()
    await inspector.getByRole('radio', { name: 'Hedef dala birleştir', exact: true }).check()
    await inspector.getByText('team/workflow', { exact: true }).waitFor()
    await inspector.getByText(/Çakışmada iki ek düzeltme turuna kadar/).waitFor()
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(flow.graph.nodes.find(node => node.type === 'staff').config, {
      profileId: profiles[0].id, profileRevision: 1, prompt: 'Güncel toplamı hesapla.',
    })
    assert.deepEqual(flow.graph.nodes.find(node => node.type === 'deliver').config, { mode: 'merge-pr' })
    assert.deepEqual(flow.connectionIds, { 'workflow-checkout': reader.id })
    // Coder settings: a new coder is an agent that never asks; the agent card and the ask choice are disabled when they cannot apply.
    await button('Adım ekle').click()
    await page.getByRole('button', { name: /Kodlayıcı Çalışma alanında düzenler/ }).click()
    const agentSelect = inspector.locator('select').filter({ has: page.locator('option[value="copilot"]') })
    const agentCard = inspector.getByRole('radio', { name: 'Ajan modu', exact: true })
    const promptCard = inspector.getByRole('radio', { name: 'Prompt modu', exact: true })
    const never = inspector.getByRole('radio', { name: 'Soru sormadan', exact: true })
    const ask = inspector.getByRole('radio', { name: 'Gerektiğinde sor', exact: true })
    assert.equal(await agentCard.isChecked(), true)
    assert.equal(await never.isChecked(), true)
    assert.equal(await ask.isDisabled(), true)
    await inspector.getByText('Ajan modunda kodlayıcı soru soramaz.', { exact: true }).waitFor()
    await inspector.getByText("Codex'te yalnızca süre sınırı uygulanır.", { exact: true }).waitFor()
    assert.equal(await inspector.getByLabel('Maliyet sınırı ($)').count(), 0)
    await inspector.getByLabel('Süre sınırı (dakika)').fill('30')
    await inspector.getByText('2 ile 25 arasında olmalı.', { exact: true }).waitFor()
    await inspector.getByLabel('Süre sınırı (dakika)').fill('20')
    await inspector.getByLabel('Dışarıdan gelen görevlerde de ajan modu').check()
    await inspector.getByText(/Bu görevlerin metnini dışarıdan biri yazabilir\./).waitFor()
    await agentSelect.selectOption('claude')
    await inspector.getByLabel('Maliyet sınırı ($)').fill('7,5')
    await inspector.getByLabel('Uygulama istemi').fill('Hatayı düzelt.')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(flow.graph.nodes.find(node => node.type === 'coder').config, {
      agent: 'claude', connection: 'claude', prompt: 'Hatayı düzelt.', execution: 'agent', interaction: 'autonomous',
      agentLimits: { timeoutSeconds: 1200, maxBudgetUsd: 7.5 }, agentOnIntake: true })
    await promptCard.check()
    // Leaving agent mode keeps the current interaction; the owner may then ask explicitly.
    assert.equal(await never.isChecked(), true)
    assert.equal(await ask.isEnabled(), true)
    await ask.check()
    assert.equal(await inspector.getByLabel('Süre sınırı (dakika)').count(), 0)
    assert.equal(await inspector.getByLabel('Dışarıdan gelen görevlerde de ajan modu').count(), 0)
    await agentSelect.selectOption('copilot')
    assert.equal(await agentCard.isDisabled(), true)
    await inspector.getByText('Ajan modu yalnızca Codex ve Claude ile kullanılabilir.').waitFor()
    await agentSelect.selectOption('codex')
    await agentCard.check()
    await inspector.getByLabel('Ajan profili').selectOption('coder-profile')
    assert.equal(await never.isChecked(), true)
    assert.equal(await promptCard.isChecked(), true)
    assert.equal(await agentCard.isDisabled(), true)
    await inspector.getByText('Ajan profili seçiliyken ajan modu kullanılamaz.').waitFor()
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(flow.graph.nodes.find(node => node.type === 'coder').config, {
      profileId: 'coder-profile', profileRevision: 1, prompt: 'Hatayı düzelt.', execution: 'prompt', interaction: 'autonomous' })
    await choose('Görev')
    await inspector.getByRole('button', { name: 'Değiştir', exact: true }).click()
    assert.equal(await inspector.getByRole('combobox', { name: 'GitHub depo bağlantısı', exact: true }).inputValue(), reader.id)

    await side('Proje ayarları').click()
    await useReader(page, true)
    await button('Kaynağı kaydet').click()
    await page.getByText('Kod kaynağı güncellendi.', { exact: true }).waitFor()
    assert.deepEqual(savedSource, { kind: 'git', location: 'https://github.com/team/workflow.git' })
    assert.deepEqual(savedAccess, { source: savedSource, connectionId: reader.id })
    assert.ok(repoCalls.length >= 3 && repoCalls.every(id => id === reader.id))

    await side('Akışlar').click()
    await button('WeatherForecast .NET').click()
    const weatherFlow = flows.find(item => item.id === 'weather-1')
    await choose('Taslak çekme isteği aç')
    await inspector.getByLabel('Hedef dal', { exact: true }).fill('eski-dal')
    await inspector.getByRole('combobox', { name: 'Çekme isteği yazma izni', exact: true }).selectOption(oldWrite.id)
    await choose('Panel görevi')
    await inspector.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await inspector.getByRole('combobox', { name: 'Depo okuma izni', exact: true }).selectOption(alternativeGrant.id)
    await inspector.getByText('team/alternative', { exact: true }).waitFor()
    await choose('Taslak çekme isteği aç')
    assert.equal(await inspector.getByLabel('Hedef dal', { exact: true }).inputValue(), '')
    assert.equal(await inspector.getByRole('option', { name: /İlk depo yazma izni/ }).count(), 0)
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(weatherFlow.graph.nodes[0].config, { repositoryGrantId: alternativeGrant.id })
    assert.deepEqual(weatherFlow.graph.nodes.at(-1).config, { mode: 'draft-pr' })
    assert.deepEqual(weatherFlow.connectionIds, {})
    assert.deepEqual(project.source, primary)

    await choose('Panel görevi')
    await inspector.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await inspector.getByRole('button', { name: 'Proje kaynağını kullan' }).click()
    await inspector.getByText('team/workflow', { exact: true }).waitFor()
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(weatherFlow.graph.nodes[0].config, {})
    assert.deepEqual(weatherFlow.graph.nodes.at(-1).config, { mode: 'draft-pr', repositoryGrantId: oldWrite.id })

    await side('Akışlar').click()
    await button(published.name).click()
    await choose('Görev')
    await inspector.getByRole('button', { name: 'Tetikleyicileri ayarla' }).click()
    const trigger = page.getByRole('dialog', { name: 'Tetikleyici ekle' })
    const triggerFlow = trigger.getByRole('combobox', { name: 'Akış', exact: true })
    assert.equal(await triggerFlow.inputValue(), published.id)
    assert.deepEqual(await triggerFlow.getByRole('option').allTextContents(), [published.name])
    await trigger.getByLabel('Tetikleyici adı').fill('Görev filtresi')
    await trigger.getByRole('combobox', { name: 'Kaynak', exact: true }).selectOption('github')
    await nextStep(trigger)
    await trigger.getByText('Olay filtreleri', { exact: true }).click()
    await trigger.getByRole('combobox', { name: 'Olay', exact: true }).selectOption('labeled')
    await openStep(trigger, 'Akış ve kaynak')
    await trigger.getByRole('combobox', { name: 'Kaynak', exact: true }).selectOption('task')
    await nextStep(trigger)
    await trigger.getByLabel('Olay', { exact: true }).fill('ready')
    await trigger.getByLabel('Etiket', { exact: true }).fill('doğrula')
    await trigger.getByLabel('Webhook anahtarı').fill('fixture-trigger-key')
    await button('Tetikleyiciyi kaydet').click()
    await page.getByRole('heading', { name: 'Görev filtresi' }).waitFor()
    assert.deepEqual(triggers[0].filter, { event: 'ready', label: 'doğrula' })
    await button('Görev gönder').click()
    const task = page.getByRole('dialog', { name: 'Tetikleyiciye görev gönder' })
    await task.getByRole('button', { name: 'Görev gönder' }).click()
    await task.getByText('Görev filtrelerle eşleşmedi. Çalıştırma başlatılmadı.', { exact: true }).waitFor()
    assert.equal(new URL(page.url()).searchParams.get('run'), null)
    await task.getByLabel('Görev girdisi (JSON)').fill('{"event":"ready","label":"doğrula"}')
    await task.getByRole('button', { name: 'Görev gönder' }).click()
    await page.waitForURL(url => url.searchParams.get('run') === 'merge')
    const repair = page.getByRole('region', { name: 'Birleştirme düzeltmesi geçmişi' })
    for (const text of ['Birleştirme engellendi', 'Sağlayıcı denetimleri bekleniyor', 'Birleştirildi']) await repair.getByText(text, { exact: true }).waitFor()
    assert.equal(await repair.getByRole('link', { name: 'Çekme isteğini aç' }).first().getAttribute('href'), 'https://github.com/team/workflow/pull/12')
    assert.equal(taskCalls.length, 2)
    console.log('PASS: linked project and workflow repositories, separated grants, staff profile pinning, trigger filters, and protected merge evidence.')

    flows.push(scopedFlow)
    project.source = scopedDefault
    const openScoped = () => page.goto(new URL(`/?project=${project.id}&flow=${scopedFlow.id}`, base).href)
    const bindingButton = button('Kimlik bilgisi eşlemeleri')
    const deliveryBinding = inspector.getByRole('combobox', { name: 'delivery', exact: true })
    await openScoped()
    await bindingButton.click()
    assert.equal(await deliveryBinding.inputValue(), '')
    await deliveryBinding.selectOption(writer.id)
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(scopedWrites[0].confirmedConnectionAliases, ['delivery'])
    assert.deepEqual(scopedWrites[0].connectionIds, { codex: model.id, delivery: writer.id })
    await button('Yayımla').click()
    await button('Görevi çalıştır').click()
    const start = page.getByRole('dialog', { name: 'Görevi çalıştır' })
    await start.getByRole('button', { name: 'Değiştir', exact: true }).click()
    assert.equal(await start.getByRole('combobox', { name: 'Çekme isteği yazma bağlantısı', exact: true }).inputValue(), writer.id)
    await page.keyboard.press('Escape')

    await choose('Görev')
    await inspector.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await inspector.getByRole('button', { name: 'Proje kaynağını kullan' }).click()
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.deepEqual(scopedWrites[1].graph.nodes[0].config, {})
    assert.deepEqual(scopedWrites[1].connectionIds, { codex: model.id })
    assert.equal(scopedWrites[1].confirmedConnectionAliases, undefined)
    const restoredAlias = scopedWrites[1].graph.nodes[1].config.connection
    assert.match(restoredAlias, /^workflow-delivery-[0-9a-f]{32}$/)
    const restoredDeliveryBinding = inspector.getByRole('combobox', { name: restoredAlias, exact: true })
    await bindingButton.click()
    assert.equal(await restoredDeliveryBinding.inputValue(), writer.id)
    assert.equal(await inspector.getByRole('combobox', { name: 'github-read', exact: true }).inputValue(), reader.id)
    await button('Yayımla').click()
    await page.getByText('Yayında · v2', { exact: true }).waitFor()

    project.source = alternative
    await openScoped()
    await bindingButton.click()
    assert.equal(await restoredDeliveryBinding.inputValue(), '')
    assert.equal(await inspector.getByRole('combobox', { name: 'github-read', exact: true }).inputValue(), '')
    assert.equal(await inspector.getByRole('combobox', { name: 'codex', exact: true }).inputValue(), model.id)
    console.log('PASS: reselected Git key survives save and publish, fallback sends no copied defaults, and changing the project repo hides inherited keys.')
  } finally {
    await page.close()
  }
  await deliveryAccessSmoke(browser, base)
}

async function deliveryAccessSmoke(browser, base) {
  const source = { kind: 'git', location: 'https://github.com/team/connected.git' }
  const project = { id: 'delivery-access', name: 'Teslimat erişimi', source, role: 'owner' }
  const key = { id: 'named-pat', name: 'Kişisel GitHub anahtarım', scope: 'personal', provider: 'github', authMode: 'key' }
  const projectKey = { ...key, id: 'project-pat', name: 'Proje GitHub anahtarı', scope: 'project' }
  const app = { ...key, id: 'read-app', name: 'Salt okunur uygulama', authMode: 'github_app' }
  const endpointKey = { ...key, id: 'endpoint', name: 'Özel uç nokta', endpoint: 'https://example.test' }
  const azureKey = { ...key, id: 'azure-key', name: 'Azure anahtarı', provider: 'azure-devops' }
  const write = { id: 'manual-write', name: 'Kişisel yazma izni', source, kind: 'repository', provider: 'github', ownerId: 'owner',
    config: { purposes: ['pull-request'] } }
  const inherited = { ...write, id: 'inherited', name: 'Proje depo izni', ownerId: undefined, config: { purposes: ['checkout', 'pull-request'] } }
  const projectWrite = { ...write, id: 'project-write', name: 'Proje yazma izni', ownerId: undefined }
  const wrongRepo = { ...inherited, id: 'wrong', name: 'Farklı depo', source: { ...source, location: 'https://github.com/team/other.git' } }
  const issue = { id: 'issue', name: 'Görev akışı', revision: 1, graph: { nodes: [
    { id: 'start', type: 'trigger', label: 'Görev', x: 0, y: 0, config: { githubIssueTask: true } },
    { id: 'deliver', type: 'deliver', label: 'Teslimat', x: 250, y: 0, config: { mode: 'draft-pr', connection: 'delivery' } },
  ], edges: [{ source: 'start', target: 'deliver' }] } }
  const manual = { ...structuredClone(issue), id: 'manual', name: 'Elle çalıştırılan akış' }
  manual.graph.nodes[0].config = {}
  manual.graph.nodes.push({ id: 'legacy', type: 'deliver', label: 'Eski teslimat', x: 250, y: 140,
    config: { mode: 'draft-pr', connection: 'workflow-delivery' } })
  const sameRepo = { ...structuredClone(issue), id: 'same-repo', name: 'Bağlı repo akışı' }
  sameRepo.graph.nodes[0].config = {}
  const draftWithWriter = id => ({ ...structuredClone(sameRepo), id, name: id, connectionIds: { delivery: projectKey.id } })
  const staleKey = draftWithWriter('changed-key')
  staleKey.graph.nodes[1].config.connection = 'named-writer'
  staleKey.connectionIds['named-writer'] = key.id
  const staleGrant = draftWithWriter('changed-grant')
  staleGrant.graph.nodes[1].config = { mode: 'draft-pr', repositoryGrantId: write.id }
  staleGrant.graph.nodes.push({ id: 'use-delivery', type: 'test', label: 'Eski depo erişimi', x: 250, y: 140,
    config: { recipe: 'project', sourceConnection: 'delivery' } })
  const memberFlow = draftWithWriter('member-overlay')
  const sharedSteps = draftWithWriter('shared-alias')
  sharedSteps.graph.nodes.push({ ...structuredClone(sharedSteps.graph.nodes[1]), id: 'other-deliver', y: 140 })
  const memberGrantFlow = draftWithWriter('member-grant')
  memberGrantFlow.graph.nodes[1].config = { mode: 'draft-pr' }
  memberGrantFlow.graph.nodes.push({ id: 'member-checkout', type: 'test', label: 'Kişisel depo erişimi', x: 250, y: 140,
    config: { recipe: 'project', sourceConnection: 'member-source' } })
  const flows = [manual, issue, sameRepo, staleKey, staleGrant, memberFlow, sharedSteps, memberGrantFlow]
  let resources = [write, wrongRepo]
  let actor = 'owner'
  const personalBindings = new Map([[memberFlow.id, {}], [memberGrantFlow.id, { 'member-source': key.id }]])
  let projectKeyAvailable = true
  const saves = []
  const page = await browser.newPage({ viewport: { width: 1320, height: 880 } })
  page.setDefaultTimeout(8_000)
  try {
    await page.addInitScript(() => Object.defineProperty(Crypto.prototype, 'randomUUID', { configurable: true, value: undefined }))
    await page.route('**/api/**', route => {
      const { pathname } = new URL(route.request().url())
      const root = `/api/projects/${project.id}`
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (pathname === '/api/auth/me') return reply({ id: actor, username: actor, isAdmin: actor === 'owner' })
      if (pathname === '/api/projects') return reply([{ ...project, role: actor === 'owner' ? 'owner' : 'member' }])
      if (pathname === `${root}/flows`) return reply(flows)
      if (pathname === `${root}/connections`) return reply([key, app, endpointKey, azureKey, ...(projectKeyAvailable ? [projectKey] : [])])
      if (pathname === `${root}/github-source`) return reply({ source: project.source, connectionId: app.id })
      if (pathname === `${root}/integrations/resources`) return reply(resources)
      if (pathname === '/api/action-catalog') return reply({ actions: [] })
      if ([`${root}/members`, `${root}/agent-profiles`].includes(pathname)) return reply([])
      const flow = flows.find(item => [`${root}/flows/${item.id}`, `${root}/flows/${item.id}/draft`].includes(pathname))
      if (!flow) return reply({ error: `Unexpected fixture request ${pathname}` }, 500)
      if (route.request().method() === 'PUT') {
        const draft = route.request().postDataJSON()
        saves.push(draft)
        if (actor === 'member' && personalBindings.has(flow.id) && draft.connectionIds) {
          personalBindings.set(flow.id, Object.fromEntries(Object.entries(draft.connectionIds).filter(([, id]) => id === key.id)))
          Object.assign(flow, { graph: draft.graph, revision: flow.revision + 1 })
        } else Object.assign(flow, { ...draft, revision: flow.revision + 1 })
      }
      if (actor === 'member' && personalBindings.has(flow.id)) {
        return reply({ ...flow, connectionIds: { ...flow.connectionIds, ...personalBindings.get(flow.id) } })
      }
      return reply(flow)
    })
    const open = flow => page.goto(new URL(`/?project=${project.id}&flow=${flow.id}`, base).href)
    const choose = id => page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption(id)
    const inspector = page.locator('#editor-inspector')
    const writer = inspector.getByRole('combobox', { name: 'Çekme isteği yazma izni', exact: true })
    const save = async () => {
      await page.getByRole('button', { name: 'Kaydet', exact: true }).click()
      await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    }
    const chooseTypedRepo = async url => {
      await choose('start')
      await inspector.getByRole('button', { name: 'Değiştir', exact: true }).click()
      await inspector.getByText('GitHub veya Azure DevOps adresi gir', { exact: true }).click()
      await inspector.getByLabel('Akışın HTTPS depo adresi').fill(url)
      await inspector.getByRole('button', { name: 'Bu adresi kullan', exact: true }).click()
    }

    await open(manual)
    await choose('start')
    await inspector.getByText(app.name, { exact: true }).waitFor()
    await choose('deliver')
    assert.equal(await inspector.getByRole('textbox', { name: 'Yazma bağlantısı adı (isteğe bağlı)', exact: true }).count(), 0)
    assert.equal(await inspector.getByRole('textbox', { name: 'Özel depo bağlantı adı (isteğe bağlı)', exact: true }).count(), 0)
    await writer.getByRole('option', { name: `${key.name} · Kişisel`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.locator('option:checked').textContent(), 'Yazma erişimi seçin')
    assert.equal(await writer.getByRole('option', { name: /Salt okunur|Özel uç nokta|Azure anahtarı|Farklı depo/ }).count(), 0)
    await writer.selectOption({ label: `${key.name} · Kişisel` })
    await save()
    assert.deepEqual(saves[0].graph.nodes[1].config, { mode: 'draft-pr', connection: 'workflow-delivery-2' })
    assert.deepEqual(saves[0].graph.nodes[2].config, { mode: 'draft-pr', connection: 'workflow-delivery' })
    assert.deepEqual(saves[0].connectionIds, { 'workflow-delivery-2': key.id })
    assert.deepEqual(saves[0].confirmedConnectionAliases, ['workflow-delivery-2'])
    await open(manual)
    await choose('legacy')
    await inspector.getByText('Gelişmiş depo erişimi', { exact: true }).click()
    assert.equal(await inspector.getByRole('textbox', { name: 'Yazma bağlantısı adı (isteğe bağlı)', exact: true }).inputValue(), 'workflow-delivery')
    await choose('deliver')
    await writer.getByRole('option', { name: `${key.name} · Kişisel`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.inputValue(), `key:${key.id}`)
    await writer.selectOption(write.id)
    await save()
    assert.deepEqual(saves[1].graph.nodes[1].config, { mode: 'draft-pr', repositoryGrantId: write.id })
    assert.deepEqual(saves[1].connectionIds, {})

    resources = [...resources, inherited]
    await open(sameRepo)
    await choose('start')
    await inspector.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await inspector.getByRole('combobox', { name: 'Depo okuma izni', exact: true }).selectOption(inherited.id)
    await choose('deliver')
    assert.equal(await writer.locator('option:checked').textContent(), `Otomatik · ${inherited.name}`)
    await save()
    assert.deepEqual(saves[2].graph.nodes[0].config, { repositoryGrantId: inherited.id })
    assert.deepEqual(saves[2].graph.nodes[1].config, { mode: 'draft-pr' })

    project.source = { ...source, repositoryGrantId: inherited.id }
    await open(manual)
    await choose('start')
    await inspector.getByText(inherited.name, { exact: true }).waitFor()
    await choose('deliver')
    await writer.selectOption({ label: `Otomatik · ${inherited.name}` })
    await save()
    assert.deepEqual(saves[3].graph.nodes[1].config, { mode: 'draft-pr' })
    await open(manual)
    await choose('deliver')
    await writer.getByRole('option', { name: `Otomatik · ${inherited.name}`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.locator('option:checked').textContent(), `Otomatik · ${inherited.name}`)

    project.source = source
    resources = [write, wrongRepo]
    for (const flow of [staleKey, staleGrant]) {
      await open(flow)
      const expectedPreviousWriter = flow === staleKey ? `key:${key.id}` : write.id
      await choose('deliver')
      await writer.locator(`option[value="${expectedPreviousWriter}"]`).waitFor({ state: 'attached' })
      assert.equal(await writer.inputValue(), expectedPreviousWriter)
      await chooseTypedRepo('https://github.com/team/unverified.git')
      await choose('deliver')
      await writer.getByRole('option', { name: 'Akış eşlemesi · Bağlantı kullanılamıyor', exact: true }).waitFor({ state: 'attached' })
      await save()
      const moved = saves.at(-1)
      const movedAlias = moved.graph.nodes[1].config.connection
      assert.match(movedAlias, /^workflow-delivery-[0-9a-f]{32}$/)
      assert.equal(moved.graph.nodes[1].config.repositoryGrantId, undefined)
      assert.deepEqual(moved.connectionIds, flow === staleKey ? {} : undefined)
      if (flow === staleGrant) {
        assert.equal(moved.graph.nodes[2].config.sourceConnection, 'delivery')
        assert.equal(flow.connectionIds.delivery, projectKey.id)
      }

      await open(flow)
      await choose('deliver')
      assert.equal(await writer.locator('option:checked').textContent(), 'Akış eşlemesi · Bağlantı kullanılamıyor')
      await writer.selectOption({ label: `${key.name} · Kişisel` })
      await save()
      assert.equal(saves.at(-1).graph.nodes[1].config.connection, movedAlias)
      assert.equal(saves.at(-1).connectionIds[movedAlias], key.id)
    }

    projectKeyAvailable = false
    await open(issue)
    await choose('deliver')
    await inspector.getByText(/Bağlantılar bölümünde proje kapsamlı bir GitHub erişim anahtarı ekleyin/).waitFor()
    assert.equal(await writer.isDisabled(), true)
    assert.deepEqual(await writer.getByRole('option').allTextContents(), ['Yazma erişimi seçin'])
    projectKeyAvailable = true

    actor = 'member'
    resources = [{ ...write, ownerId: actor }, wrongRepo]
    const sharedGraph = structuredClone(memberFlow.graph)
    await open(memberFlow)
    await choose('deliver')
    await writer.getByRole('option', { name: `${projectKey.name} · Proje`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.inputValue(), `key:${projectKey.id}`)
    assert.equal(await writer.getByRole('option', { name: `${write.name} · Kişisel`, exact: true }).count(), 0)
    await writer.selectOption({ label: `${key.name} · Kişisel` })
    await save()
    assert.deepEqual(saves.at(-1).graph, sharedGraph)
    assert.deepEqual(saves.at(-1).connectionIds, { delivery: key.id })
    assert.deepEqual(saves.at(-1).confirmedConnectionAliases, ['delivery'])

    await open(memberFlow)
    await choose('deliver')
    await writer.getByRole('option', { name: 'Proje eşlemesini kullan', exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.inputValue(), `key:${key.id}`)
    actor = 'owner'
    await open(memberFlow)
    await choose('deliver')
    await writer.getByRole('option', { name: `${projectKey.name} · Proje`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.inputValue(), `key:${projectKey.id}`)

    actor = 'member'
    await open(memberFlow)
    await choose('deliver')
    await writer.selectOption({ label: 'Proje eşlemesini kullan' })
    await save()
    assert.deepEqual(saves.at(-1).graph, sharedGraph)
    assert.deepEqual(saves.at(-1).connectionIds, {})
    await open(memberFlow)
    await choose('deliver')
    await writer.getByRole('option', { name: `${projectKey.name} · Proje`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.inputValue(), `key:${projectKey.id}`)

    await writer.selectOption({ label: `${key.name} · Kişisel` })
    await save()
    actor = 'owner'
    await open(memberFlow)
    await chooseTypedRepo('https://github.com/team/new-member-repo.git')
    await save()
    const replacedAlias = saves.at(-1).graph.nodes[1].config.connection
    assert.match(replacedAlias, /^workflow-delivery-[0-9a-f]{32}$/)
    assert.deepEqual(saves.at(-1).connectionIds, {})
    await open(memberFlow)
    await choose('deliver')
    assert.equal(await writer.locator('option:checked').textContent(), 'Akış eşlemesi · Bağlantı kullanılamıyor')
    await choose('start')
    await inspector.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await inspector.getByLabel('Akışın dalı, etiketi veya commit’i').fill('release')
    await save()
    assert.equal(saves.at(-1).graph.nodes[1].config.connection, replacedAlias)

    actor = 'member'
    await open(memberFlow)
    await choose('deliver')
    assert.deepEqual(personalBindings.get(memberFlow.id), { delivery: key.id })
    assert.equal(await writer.locator('option:checked').textContent(), 'Akış eşlemesi · Bağlantı kullanılamıyor')

    await open(sharedSteps)
    await choose('deliver')
    await inspector.getByText(/Bu eşlemeyi birden fazla adım kullanır/).waitFor()
    assert.equal(await writer.getByRole('option', { name: `${key.name} · Kişisel`, exact: true }).count(), 0)
    assert.equal(await writer.inputValue(), `key:${projectKey.id}`)

    project.source = { ...source, repositoryGrantId: inherited.id }
    resources = [inherited, projectWrite, wrongRepo]
    await open(memberGrantFlow)
    await choose('deliver')
    await writer.getByRole('option', { name: `Otomatik · ${inherited.name}`, exact: true }).waitFor({ state: 'attached' })
    await writer.selectOption(projectWrite.id)
    await save()
    assert.deepEqual(saves.at(-1).graph.nodes[1].config, { mode: 'draft-pr', repositoryGrantId: projectWrite.id })
    assert.equal(saves.at(-1).connectionIds, undefined)

    resources = [{ ...inherited, config: { purposes: ['checkout'] } }, projectWrite, wrongRepo]
    await open(memberGrantFlow)
    await choose('deliver')
    await writer.getByRole('option', { name: `${projectWrite.name} · Proje`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.locator('option[value=""]').isDisabled(), true)

    resources = [inherited, projectWrite, wrongRepo]
    await open(memberGrantFlow)
    await choose('deliver')
    await writer.getByRole('option', { name: `${projectWrite.name} · Proje`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.inputValue(), projectWrite.id)
    await writer.selectOption({ label: `Otomatik · ${inherited.name}` })
    await save()
    assert.deepEqual(saves.at(-1).graph.nodes[1].config, { mode: 'draft-pr' })
    assert.equal(saves.at(-1).connectionIds, undefined)
    await open(memberGrantFlow)
    await choose('deliver')
    await writer.getByRole('option', { name: `Otomatik · ${inherited.name}`, exact: true }).waitFor({ state: 'attached' })
    assert.equal(await writer.locator('option:checked').textContent(), `Otomatik · ${inherited.name}`)
    await page.getByRole('button', { name: 'Kimlik bilgisi eşlemeleri', exact: true }).click()
    assert.equal(await inspector.getByRole('combobox', { name: 'member-source', exact: true }).inputValue(), key.id)
    console.log('PASS: delivery persistence, fresh repository aliases, protected member bindings, and automatic project grants restored after explicit selection.')
  } finally {
    await page.close()
  }
}

module.exports = { workflowRoutingSmoke }
