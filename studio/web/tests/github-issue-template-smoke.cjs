const assert = require('node:assert/strict')
const { openStep, nextStep } = require('./steps.cjs')

async function githubIssueTemplateSmoke(browser, base) {
  const name = 'GitHub görevinden taslak PR’a'
  const githubSource = { kind: 'git', location: 'https://github.com/Team/Issue-Repo.git', ref: 'refs/heads/main' }
  const linkedSource = { kind: 'git', location: 'https://github.com/Team/Other-Repo.git' }
  const fresh = { id: 'issue-fresh', name: 'Yeni proje', role: 'owner', source: { kind: 'empty', location: '' } }
  const existing = { id: 'issue-existing', name: 'Bağlı proje', role: 'owner', source: githubSource }
  const local = { id: 'issue-local', name: 'Yerel proje', role: 'owner', source: { kind: 'local', location: 'local-repo' } }
  const model = { id: 'shared-codex', name: 'Ortak Codex', provider: 'codex', scope: 'project', authMode: 'key' }
  const personalModel = { ...model, id: 'personal-codex', name: 'Kişisel Codex', scope: 'personal' }
  const anotherModel = { ...model, id: 'another-codex', name: 'İkinci ortak Codex' }
  const sharedClaude = { ...model, id: 'shared-claude', name: 'Ortak Claude Code', provider: 'claude' }
  const reader = { id: 'shared-reader', name: 'Ortak GitHub okuma', provider: 'github', scope: 'project', authMode: 'key' }
  const writer = { ...reader, id: 'shared-writer', name: 'Ortak GitHub yazma' }
  const personalWriter = { ...reader, id: 'personal-writer', name: 'Kişisel PR anahtarı', scope: 'personal' }
  const readGrant = { id: 'read-other', name: 'Ortak okuma izni', kind: 'repository', provider: 'github', config: { purposes: ['checkout'] }, source: linkedSource }
  const writeGrant = { ...readGrant, id: 'write-other', name: 'Ortak PR yazma izni', config: { purposes: ['pull-request'] } }
  const anotherWrite = { ...writeGrant, id: 'write-wrong-repo', name: 'Farklı depo izni', source: githubSource }
  const personalRead = { ...readGrant, id: 'read-personal', name: 'Kişisel depo izni', ownerId: 'fixture-user' }
  const azureRead = { ...readGrant, id: 'read-azure', name: 'Azure deposu', provider: 'azure-devops',
    source: { kind: 'git', location: 'https://dev.azure.com/team/project/_git/repo' } }
  const grants = [readGrant, writeGrant, anotherWrite, personalRead, azureRead]
  const legacy = { id: 'issue-legacy', name: 'WeatherForecast .NET', revision: 1, publishedVersion: 1,
    graph: { nodes: [{ id: 'trigger', type: 'trigger', label: 'Panel görevi', x: 0, y: 0, config: {} }], edges: [] } }
  const projects = [existing, local, fresh]
  const flows = new Map([[existing.id, [legacy]], [local.id, []], [fresh.id, []]])
  const publishedViews = new Map()
  const submissions = new Map()
  const triggers = [{ id: 'legacy-trigger', flowId: legacy.id, name: 'Önceki görev', provider: 'task', url: '/api/hooks/legacy-trigger' }]
  const triggerPosts = []
  const freshConnections = [personalModel, personalWriter]
  let freshDefaults = {}
  let freshConnectionHold
  let existingFlowReads = 0
  let failNextFlowRead = false
  const page = await browser.newPage({ viewport: { width: 1180, height: 860 } })
  page.setDefaultTimeout(8_000)
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'fixture-user', username: 'fixture', isAdmin: true })
      if (path === '/api/projects') return reply(projects)
      if (path === '/api/action-catalog') return reply({ actions: [] })
      const [, id, tail] = /^\/api\/projects\/([^/]+)(.*)$/.exec(path) ?? []
      if (!id || !flows.has(id)) return reply({ error: `Unknown fixture request ${path}` }, 404)
      if (tail === '/connections') {
        if (id !== fresh.id) return reply([model, personalModel, reader, writer, personalWriter])
        if (freshConnectionHold) {
          return freshConnectionHold.then(() => reply({ error: 'Bağlantı listesi geçici olarak alınamadı.' }, 503))
        }
        return reply(freshConnections)
      }
      if (tail === '/connection-defaults') return reply({
        shared: id === fresh.id ? freshDefaults : { codex: model.id, 'github-read': reader.id },
        personal: { codex: personalModel.id, 'github-write': personalWriter.id },
      })
      if (tail === '/agent-profiles' || tail === '/members') return reply([])
      if (tail === '/integrations/resources') return reply(id === local.id ? grants : [])
      if (tail === '/github-source') return reply({ source: githubSource, connectionId: reader.id })
      if (tail === '/github-repositories') return reply({
        repositories: [{ fullName: 'Team/Other-Repo', defaultBranch: 'develop' }], hasMore: false,
      })
      if (tail === '/flows' && req.method() === 'GET') {
        if (id === existing.id) {
          existingFlowReads += 1
          if (failNextFlowRead) {
            failNextFlowRead = false
            return reply({ error: 'Akışlar geçici olarak alınamadı.' }, 503)
          }
        }
        return reply(flows.get(id))
      }
      if (tail === '/runs') return reply([])
      if (tail === '/flows' && req.method() === 'POST') {
        const draft = req.postDataJSON()
        submissions.set(id, draft)
        const graph = structuredClone(draft.graph)
        if (graph.nodes[0].config.repositoryGrantId === readGrant.id) graph.nodes[0].config.repository = linkedSource
        const flow = { ...draft, id: draft.name === 'Farklı depo görevi' ? 'other-issue-draft' : `${id}-draft`,
          revision: 1, graph, connectionIds: { codex: model.id, ...draft.connectionIds } }
        flows.get(id).unshift(flow)
        return reply(flow, 201)
      }
      const flow = flows.get(id).find(flow => tail.startsWith(`/flows/${flow.id}`))
      if (flow && tail.endsWith('/publish')) {
        flow.publishedVersion = 1
        if (flow.graph.nodes.some(node => node.config.githubIssueTask)) {
          const checkout = flow.graph.nodes[0].config.repository ?? githubSource
          flow.githubIssueIntake = { version: 1, repository: new URL(checkout.location).pathname.slice(1).replace(/\.git$/, ''),
            triggerCount: 0, repositoryMismatch: false }
        }
        return reply(flow)
      }
      if (flow && tail.endsWith('/published')) return reply({
        version: flow.publishedVersion, graph: publishedViews.get(flow.id) ?? flow.graph, connectionIds: flow.connectionIds ?? {},
      })
      if (flow && tail.endsWith('/github-automation')) return reply({
        state: 'ready', repository: flow.githubIssueIntake?.repository,
      })
      if (flow && tail.endsWith(flow.id)) return reply(flow)
      if (tail === '/triggers') {
        if (req.method() === 'GET') return reply(triggers)
        const input = req.postDataJSON()
        triggerPosts.push(input)
        const flow = flows.get(id).find(flow => flow.id === input.flowId)
        const trigger = { name: input.name, provider: input.provider, flowId: input.flowId, filter: input.filter,
          id: `${input.flowId}-hook`, url: `/api/hooks/${input.flowId}-hook` }
        triggers.push(trigger)
        if (flow.githubIssueIntake) flow.githubIssueIntake.triggerCount += 1
        return reply(trigger, 201)
      }
      return reply({ error: `Unexpected fixture request ${req.method()} ${path}` }, 500)
    })
    const openProject = project => page.goto(new URL(`/?project=${project.id}`, base).href)
    const button = text => page.getByRole('button', { name: text, exact: true })
    const create = page.getByRole('dialog', { name: 'Akış oluştur' })
    const chooser = create.getByLabel('Başlangıç şablonu')
    const trigger = page.getByRole('dialog', { name: 'Tetikleyici ekle' })
    const openManualTrigger = () => button('Manuel tetikleyici ekle').click()
    const useTemplate = page.getByRole('region', { name, exact: true }).getByRole('button', { name: 'Şablonu kullan' })

    await openProject(fresh)
    await useTemplate.click()
    assert.equal(await chooser.inputValue(), 'github-issue')
    await openStep(create, 'Ayarlar')
    assert.equal(await button('Taslak oluştur').isEnabled(), false)
    await create.getByText(/bir proje Codex bağlantısı ekleyin/).waitFor()
    await create.getByRole('button', { name: 'Proje kaynakları' }).waitFor()
    await create.getByRole('button', { name: 'Proje ayarları', exact: true }).click()
    await page.getByRole('heading', { name: 'Kod kaynağı' }).waitFor()

    freshConnections.push(model)
    await openProject(fresh)
    await useTemplate.click()
    await openStep(create, 'Ayarlar')
    await create.getByText(model.name, { exact: true }).waitFor()
    assert.equal(await create.getByText(/bir proje Codex bağlantısı ekleyin|Codex bağlantılarından birini/).count(), 0)
    assert.equal(await create.getByText(personalModel.name, { exact: true }).count(), 0)

    freshConnections.push(anotherModel)
    await openProject(fresh)
    await useTemplate.click()
    await openStep(create, 'Ayarlar')
    await create.getByText(/proje Codex bağlantılarından birini varsayılan olarak seçin/).waitFor()
    assert.equal(await create.getByText(model.name, { exact: true }).count(), 0)
    assert.equal(await create.getByText(anotherModel.name, { exact: true }).count(), 0)

    freshConnections.splice(freshConnections.indexOf(anotherModel), 1, sharedClaude)
    freshDefaults = { claude: sharedClaude.id }
    fresh.source = githubSource
    let releaseConnections
    freshConnectionHold = new Promise(resolve => { releaseConnections = resolve })
    await openProject(fresh)
    const defaultsReply = page.waitForResponse(response => new URL(response.url()).pathname.endsWith('/connection-defaults'))
    await useTemplate.click()
    await defaultsReply
    await openStep(create, 'Ayarlar')
    await create.getByText('Ajan bağlantıları yükleniyor…').waitFor()
    assert.equal(await button('Taslak oluştur').isEnabled(), false)
    assert.equal(submissions.has(fresh.id), false)
    freshConnectionHold = undefined
    releaseConnections()
    await create.getByRole('alert').getByText('Bağlantı listesi geçici olarak alınamadı.').waitFor()
    assert.equal(await button('Taslak oluştur').isEnabled(), false)
    await create.getByRole('button', { name: 'Bağlantıları yeniden yükle' }).click()
    await create.getByText(sharedClaude.name, { exact: true }).waitFor()
    assert.equal(await create.getByText(model.name, { exact: true }).count(), 0)
    assert.equal(await create.getByText(/Codex bağlantılarından birini/).count(), 0)
    await button('Taslak oluştur').click()
    await page.waitForURL(url => url.searchParams.get('flow') === `${fresh.id}-draft`)
    assert.deepEqual(submissions.get(fresh.id).graph.nodes.filter(node => node.type === 'coder' || node.type === 'reviewer')
      .map(node => [node.config.agent, node.config.connection]), [['claude', 'claude'], ['claude', 'claude']])
    // The GitHub issue text is untrusted, so the issue template's coder keeps prompt execution and never asks.
    assert.deepEqual(submissions.get(fresh.id).graph.nodes.find(node => node.type === 'coder').config.execution, 'prompt')
    assert.equal(submissions.get(fresh.id).graph.nodes.find(node => node.type === 'coder').config.interaction, 'autonomous')

    await openProject(existing)
    await button(legacy.name).waitFor()
    await button('Akış oluştur').click()
    await chooser.selectOption('github-issue')
    assert.equal(await chooser.inputValue(), 'github-issue')
    await openStep(create, 'Ayarlar')
    await create.getByText(model.name, { exact: true }).waitFor()
    assert.equal(await create.getByLabel('Hedef dal', { exact: true }).inputValue(), 'main')
    assert.equal(await create.getByRole('option', { name: /Kişisel PR|Ortak GitHub okuma/ }).count(), 0)
    await button('Taslak oluştur').click()
    await button('Yayımla').click()
    await button('Tetikleyicileri aç').click()
    await openManualTrigger()
    const triggerProvider = trigger.getByRole('combobox', { name: 'Kaynak', exact: true })
    assert.equal(await triggerProvider.inputValue(), 'github')
    await nextStep(trigger)
    await trigger.getByText(/proje kapsamlı bir çekme isteği yazma izni/).waitFor()
    assert.equal(await button('Tetikleyiciyi kaydet').isEnabled(), false)
    assert.deepEqual(submissions.get(existing.id).graph.nodes.at(-1).config,
      { mode: 'draft-pr', base: 'main', connection: 'delivery' })
    assert.equal(submissions.get(existing.id).connectionIds, undefined)
    const markedGraph = submissions.get(existing.id).graph

    await openProject(existing)
    await page.getByText('Başlangıç şablonları', { exact: true }).click()
    await useTemplate.click()
    await openStep(create, 'Ayarlar')
    const change = create.getByRole('button', { name: 'Değiştir', exact: true })
    const repo = create.getByRole('region', { name: 'Akış deposu' })
    await repo.getByText('Team/Issue-Repo', { exact: true }).waitFor()
    assert.equal(await change.getAttribute('aria-expanded'), 'false')
    await change.focus()
    await change.press('Enter')
    assert.equal(await repo.getByRole('option', { name: /Kişisel/ }).count(), 0)
    const chooseOther = async () => {
      await repo.getByRole('combobox', { name: 'GitHub depo bağlantısı', exact: true }).selectOption(reader.id)
      await repo.getByRole('button', { name: 'Bu depoyu kullan', exact: true }).click()
      await repo.getByText('Team/Other-Repo', { exact: true }).waitFor()
    }
    await chooseOther()
    assert.equal(await change.getAttribute('aria-expanded'), 'false')
    assert.equal(await create.getByLabel('Hedef dal', { exact: true }).inputValue(), '')
    await change.click()
    await repo.getByRole('button', { name: 'Proje kaynağını kullan' }).click()
    assert.equal(await create.getByLabel('Hedef dal', { exact: true }).inputValue(), 'main')
    await change.click()
    await chooseOther()
    await openStep(create, 'Şablon')
    await create.getByLabel('Akış adı').fill('Farklı depo görevi')
    await openStep(create, 'Ayarlar')
    await button('Taslak oluştur').click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'other-issue-draft')
    const override = submissions.get(existing.id)
    assert.deepEqual(override.graph.nodes[0].config, {
      githubIssueTask: true, repository: linkedSource, repositoryConnection: 'workflow-checkout',
    })
    assert.deepEqual(override.connectionIds, { 'workflow-checkout': reader.id })
    assert.deepEqual(override.graph.nodes.at(-1).config, { mode: 'draft-pr', connection: 'delivery' })
    assert.deepEqual(existing.source, githubSource)

    await openProject(local)
    await useTemplate.click()
    await openStep(create, 'Ayarlar')
    await create.getByRole('button', { name: 'Depo seç', exact: true }).click()
    const checkout = create.getByRole('combobox', { name: 'Depo okuma izni', exact: true })
    await checkout.waitFor()
    assert.deepEqual(await checkout.getByRole('option').allTextContents(),
      ['Depo izni seçin', 'Ortak okuma izni · Team/Other-Repo (Proje)'])
    await checkout.selectOption(readGrant.id)
    const write = create.getByRole('combobox', { name: 'Çekme isteği yazma izni', exact: true })
    assert.deepEqual(await write.getByRole('option').allTextContents(),
      ['Varsayılan · Ortak PR yazma izni', 'Ortak PR yazma izni · Team/Other-Repo (Proje)'])
    await button('Taslak oluştur').click()
    await page.waitForURL(url => url.searchParams.get('flow') === `${local.id}-draft`)
    const { graph } = submissions.get(local.id)
    assert.deepEqual(graph.nodes.map(node => node.type), ['trigger', 'coder', 'test', 'reviewer', 'deliver'])
    assert.deepEqual([graph.nodes[1].config.execution, graph.nodes[1].config.interaction], ['prompt', 'autonomous'])
    assert.deepEqual(graph.edges.map(edge => [edge.source, edge.target]), [
      ['trigger', 'coder'], ['coder', 'test'], ['test', 'reviewer'], ['reviewer', 'deliver'],
    ])
    assert.deepEqual(graph.nodes[0].config, { githubIssueTask: true, repositoryGrantId: readGrant.id })
    for (const index of [1, 3]) {
      assert.equal(graph.nodes[index].config.agent, 'codex')
      assert.equal(graph.nodes[index].config.connection, 'codex')
    }
    assert.deepEqual(graph.nodes[2].config, { recipe: 'project' })
    assert.deepEqual(graph.nodes[4].config, { mode: 'draft-pr', repositoryGrantId: writeGrant.id })
    assert.equal(await button('Görevi çalıştır').count(), 0)
    assert.equal(await button('Tetikleyicileri aç').isEnabled(), false)
    await button('Yayımla').click()
    await button('Tetikleyicileri aç').click()
    await page.waitForURL(url => url.searchParams.get('view') === 'triggers' && url.searchParams.get('flow') === `${local.id}-draft`)
    await openManualTrigger()
    assert.equal(await trigger.getByRole('combobox', { name: 'Akış', exact: true }).inputValue(), `${local.id}-draft`)
    assert.equal(await triggerProvider.inputValue(), 'github')
    assert.equal(await triggerProvider.isEnabled(), false)
    await nextStep(trigger)
    await trigger.getByText('Team/Other-Repo', { exact: true }).waitFor()
    await trigger.getByText('Issue açıldı', { exact: true }).waitFor()
    await trigger.getByLabel('Webhook anahtarı').fill('fictional-test-secret')
    await button('Tetikleyiciyi kaydet').click()
    await page.getByRole('heading', { name: 'GitHub görevi açıldı' }).waitFor()
    assert.deepEqual(triggerPosts, [{
      name: 'GitHub görevi açıldı', flowId: `${local.id}-draft`, provider: 'github', secret: 'fictional-test-secret',
      filter: { event: 'opened', repository: 'Team/Other-Repo' },
    }])
    await page.getByText(/GitHub’un erişebildiği bir HTTPS adresi gerekli/).waitFor()
    assert.equal(await page.getByLabel('GitHub webhook adresi').count(), 0)
    assert.equal(await page.getByLabel('Webhook adresi', { exact: true }).count(), 0)
    const savedHook = triggers.find(item => item.flowId === `${local.id}-draft`)
    savedHook.githubWebhookUrl = `https://hooks.example.com${savedHook.url}`
    savedHook.lastAcceptedAt = '2026-03-10T10:16:00Z'
    await page.reload()
    assert.equal(await page.getByLabel('GitHub webhook adresi').inputValue(), savedHook.githubWebhookUrl)
    const recordedEvent = page.locator('.trigger-card time')
    await recordedEvent.waitFor()
    assert.equal(await recordedEvent.getAttribute('datetime'), savedHook.lastAcceptedAt)
    assert.equal(await page.getByRole('heading', { name: 'Önceki görev' }).count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Görev gönder', exact: true }).count(), 0)
    console.log('PASS: default GitHub workflow on empty and existing projects, shared Codex, separate project grants, and same-repository Issues trigger setup.')

    const manualGraph = legacy.graph
    function addPublished(id, publishedGraph, draftGraph, connectionIds = {}) {
      const flow = { id, name: id, revision: 2, publishedVersion: 1, graph: draftGraph, connectionIds }
      if (publishedGraph.nodes.some(node => node.config.githubIssueTask)) {
        flow.githubIssueIntake = { version: 1, repository: 'Team/Issue-Repo', triggerCount: 0, repositoryMismatch: false }
      }
      flows.get(existing.id).push(flow)
      publishedViews.set(id, publishedGraph)
      return id
    }
    const openFlow = (id, view = 'flows') => page.goto(new URL(`/?project=${existing.id}&view=${view}&flow=${id}`, base).href)
    const publishedIssue = addPublished('published-issue', markedGraph, manualGraph, { codex: model.id, delivery: writer.id })
    const draftIssue = addPublished('draft-issue', manualGraph, markedGraph, { codex: model.id, delivery: writer.id })
    const publishedRecord = flows.get(existing.id).find(flow => flow.id === publishedIssue)
    publishedRecord.githubIssueIntake.repositoryMismatch = true
    await openProject(existing)
    const workspaceRow = id => page.locator('.workflow-row').filter({ has: button(id) })
    const publishedRow = workspaceRow(publishedIssue)
    await publishedRow.getByText('Yayında · v1', { exact: true }).waitFor()
    await publishedRow.getByText(/GitHub tetikleyicisi eksik.*Team\/Issue-Repo/).waitFor()
    await publishedRow.getByText(/yayımlanan depoyla eşleşmiyor/).waitFor()
    assert.equal(await workspaceRow(draftIssue).getByText(/GitHub tetikleyicisi/).count(), 0)
    publishedRecord.githubIssueIntake.repositoryMismatch = false
    await openFlow(publishedIssue)
    await button('Tetikleyicileri aç').waitFor()
    assert.equal(await button('Tetikleyicileri aç').isEnabled(), true)
    await page.getByRole('region', { name: 'GitHub otomasyonu' }).getByText('Team/Issue-Repo', { exact: true }).waitFor()
    assert.equal(await button('Görevi çalıştır').count(), 0)
    await page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption('trigger')
    await page.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await page.getByText('GitHub veya Azure DevOps adresi gir', { exact: true }).waitFor()
    await button('Tetikleyicileri aç').click()
    await page.waitForURL(url => url.searchParams.get('view') === 'triggers' && url.searchParams.get('flow') === publishedIssue)
    await openManualTrigger()
    await nextStep(trigger)
    await trigger.getByLabel('Webhook anahtarı').fill('fictional-test-secret')
    await button('Tetikleyiciyi kaydet').click()
    await page.getByRole('heading', { name: 'GitHub görevi açıldı' }).waitFor()
    assert.equal(triggerPosts.at(-1).flowId, publishedIssue, 'A GitHub source without an explicit checkout alias can register a webhook.')
    await openProject(existing)
    await publishedRow.getByText(/GitHub tetikleyicisi Studio’da kayıtlı/).waitFor()
    await publishedRow.getByText('Henüz kabul edilen GitHub olayı yok.', { exact: true }).waitFor()
    const refresh = button('Akışları yenile')
    await page.getByRole('link', { name: 'Çalıştırmalar', exact: true }).click()
    await page.getByRole('heading', { name: 'Çalıştırmalar', exact: true }).waitFor()
    const readsBeforeBack = existingFlowReads
    publishedRecord.githubIssueIntake.lastAcceptedAt = savedHook.lastAcceptedAt
    await page.goBack()
    await publishedRow.getByText(/Studio’nun kabul ettiği son GitHub olayı/).waitFor()
    assert.equal(await publishedRow.locator('time').getAttribute('datetime'), savedHook.lastAcceptedAt)
    assert.equal(existingFlowReads, readsBeforeBack + 1, 'Returning to the library revalidates the flow list once')

    await page.getByRole('link', { name: 'Çalıştırmalar', exact: true }).click()
    await button('Akışlara git').waitFor()
    failNextFlowRead = true
    await button('Akışlara git').click()
    await page.getByRole('alert').getByText('Akışlar geçici olarak alınamadı.').waitFor()
    const recoveredAt = '2026-03-10T11:00:00Z'
    publishedRecord.githubIssueIntake.lastAcceptedAt = recoveredAt
    await refresh.click()
    await publishedRow.locator(`time[datetime="${recoveredAt}"]`).waitFor()
    assert.equal(await page.getByRole('alert').count(), 0)
    const readsBeforeRefresh = existingFlowReads
    const latestAt = '2026-03-10T11:05:00Z'
    publishedRecord.githubIssueIntake.lastAcceptedAt = latestAt
    await refresh.click()
    await publishedRow.locator(`time[datetime="${latestAt}"]`).waitFor()
    assert.equal(existingFlowReads, readsBeforeRefresh + 1, 'Explicit refresh revalidates the flow list once')

    triggers.push({ id: 'stale-hook', flowId: publishedIssue, name: 'Eski depo webhook’u', provider: 'github',
      filter: { event: 'opened', repository: 'Team/Previous-Repo' }, url: '/api/hooks/stale-hook',
      githubWebhookUrl: 'https://hooks.example.com/api/hooks/stale-hook' })
    await openFlow(publishedIssue, 'triggers')
    const stale = page.locator('.trigger-card').filter({ hasText: 'Eski depo webhook’u' })
    await stale.getByText(/beklediği GitHub Issue olayıyla eşleşmiyor/).waitFor()
    assert.equal(await stale.getByLabel('GitHub webhook adresi').count(), 0)

    await openFlow(draftIssue)
    assert.equal(await button('Görevi çalıştır').isEnabled(), true)
    assert.equal(await button('Tetikleyicileri aç').count(), 0)
    assert.equal(await page.getByText(/GitHub tetikleyicisi eksik/).count(), 0)
    await page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption('trigger')
    await page.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await page.getByText('GitHub adresi gir', { exact: true }).waitFor()
    await button('Görevi çalıştır').click()
    await page.getByRole('dialog', { name: 'Görevi çalıştır' }).getByLabel('Görev başlığı').waitFor()

    for (const [state, connectionId] of [['missing', undefined], ['revoked', 'revoked-key'], ['personal', personalWriter.id], ['valid', reader.id]]) {
      const configured = structuredClone(markedGraph)
      configured.nodes[0].config.repositoryConnection = 'github-checkout'
      const id = addPublished(`checkout-${state}`, configured, configured,
        { codex: model.id, delivery: writer.id, 'github-checkout': connectionId })
      await openFlow(id, 'triggers')
      await openManualTrigger()
      await nextStep(trigger)
      if (state === 'valid') {
        await trigger.getByLabel('Webhook anahtarı').fill('fictional-test-secret')
        await button('Tetikleyiciyi kaydet').click()
        await page.getByRole('heading', { name: 'GitHub görevi açıldı' }).waitFor()
        assert.equal(triggerPosts.at(-1).flowId, id)
      } else {
        await trigger.getByText(/github-checkout için proje kapsamlı bir GitHub depo okuma anahtarı/).waitFor()
        assert.equal(await button('Tetikleyiciyi kaydet').isEnabled(), false)
        assert.equal(triggerPosts.some(post => post.flowId === id), false)
        await button('Akış düzenleyicisini aç').click()
        await page.waitForURL(url => !url.searchParams.has('view') && url.searchParams.get('flow') === id)
        await button('Kimlik bilgisi eşlemeleri').waitFor()
      }
    }
    console.log('PASS: published start action follows its published graph and explicit GitHub checkout requires a usable shared connection.')
  } finally {
    await page.close()
  }
}

module.exports = { githubIssueTemplateSmoke }
