const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const path = require('node:path')
const { canvasSmoke } = require('./canvas-smoke.cjs')
const { workspaceSmoke } = require('./workspace-smoke.cjs')
const { weatherTemplateSmoke } = require('./weather-template-smoke.cjs')
const { githubIssueTemplateSmoke } = require('./github-issue-template-smoke.cjs')
const { jiraTaskTemplateSmoke } = require('./jira-task-template-smoke.cjs')
const { jiraKeyPullSmoke } = require('./jira-key-pull-smoke.cjs')
const { clarificationSmoke } = require('./clarification-smoke.cjs')
const { githubAutomationSmoke } = require('./github-automation-smoke.cjs')
const { workflowRoutingSmoke } = require('./workflow-routing-smoke.cjs')
const { lifecycleSmoke } = require('./lifecycle-smoke.cjs')
const { recoveryApprovalSmoke } = require('./recovery-approval-smoke.cjs')
const { repositoryGrantsSmoke } = require('./repository-grants-smoke.cjs')
const { providerSmoke } = require('./provider-smoke.cjs')
const { dirtyNavigationSmoke } = require('./dirty-navigation-smoke.cjs')
const { generateFlowSmoke } = require('./generate-flow-smoke.cjs')
const { runFailureSmoke } = require('./run-failure-smoke.cjs')
const { githubSourceSmoke } = require('./github-source-smoke.cjs')
const { githubAppSmoke } = require('./github-app-smoke.cjs')
const { soloCouncilSmoke } = require('./solo-council-smoke.cjs')
const { reviewRepairSmoke, correctionRecoverySmoke } = require('./review-repair-smoke.cjs')
const { runConfigurationSmoke } = require('./run-configuration-smoke.cjs')
const { launchRunOverviewSmoke } = require('./launch-run-overview-smoke.cjs')
const { githubOAuthRepositorySmoke } = require('./github-oauth-repository-smoke.cjs')
const { githubConnectionSetupSmoke } = require('./github-connection-setup-smoke.cjs')
const { projectSettingsSmoke } = require('./project-settings-smoke.cjs')
const { runTraceSmoke } = require('./run-trace-smoke.cjs')
const { firstTaskSmoke } = require('./first-task-smoke.cjs')
const { memberTaskSmoke } = require('./member-task-smoke.cjs')
const { openStep, nextStep } = require('./steps.cjs')

function playwrightPath() {
  const npmEnv = { ...process.env }
  delete npmEnv.npm_config_prefix
  delete npmEnv.NPM_CONFIG_PREFIX
  const moduleDir = process.env.STUDIO_PLAYWRIGHT_MODULE_DIR
    || execFileSync('npm', ['root', '--global'], { encoding: 'utf8', env: npmEnv }).trim()
  try {
    return require.resolve(path.join(moduleDir, 'playwright'))
  } catch {
    throw new Error('Use the Playwright installation in Devbox or set STUDIO_PLAYWRIGHT_MODULE_DIR to the directory containing playwright.')
  }
}

const { chromium } = require(playwrightPath())
const base = new URL(process.env.STUDIO_TEST_URL || 'http://127.0.0.1:4176')
assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(base.hostname), 'Run this smoke against a local dev server.')

const project = { id: 'smoke-project', name: 'Smoke project', source: { kind: 'git', location: 'https://example.test/repo' }, role: 'owner' }
const user = { id: 'smoke-user', username: 'smoke', isAdmin: true }
const connection = { id: 'smoke-connection', name: 'Published HTTP credential', scope: 'project', provider: 'http' }
const projectPath = `/api/projects/${project.id}`
const flowPath = `${projectPath}/flows/smoke-flow`
const graph = {
  nodes: [
    { id: 'trigger', type: 'trigger', label: 'Görev girdisi', x: 0, y: 0, config: {} },
    { id: 'condition', type: 'condition', label: 'Gönderim kontrolü', x: 260, y: 0, config: { path: 'send', operator: 'equals', value: true } },
    { id: 'http', type: 'http', label: 'HTTP gönderimi', x: 520, y: 0, config: { url: 'https://example.test/', method: 'POST', connection: 'draft-only' } },
    { id: 'skip', type: 'transform', label: 'Diğer dal', x: 520, y: 150, config: { value: false } },
  ],
  edges: [{ source: 'trigger', target: 'condition' }, { source: 'condition', target: 'http', when: 'true' }, { source: 'condition', target: 'skip', when: 'false' }],
}
let draft = { id: 'smoke-flow', name: 'Onaylı otomasyon', graph, revision: 2, publishedVersion: 1, connectionIds: {} }
const publishedGraph = structuredClone(graph)
publishedGraph.nodes.find(node => node.id === 'http').config.connection = 'published-http'
let published = { graph: publishedGraph, version: 1, connectionIds: { 'published-http': connection.id } }
const attempts = []
const sharedModel = { id: 'studio-model', name: 'Projeye ait Codex', scope: 'project', provider: 'codex' }
const profileRequests = []
let profileScenario = false
let testFailed = false
let profiles = []
let sample

async function serveFixture(route) {
  const request = route.request()
  const url = new URL(request.url())
  const reply = (json, status = 200) => route.fulfill({ status, json })
  if (url.pathname === '/api/auth/me') return reply(user)
  if (url.pathname === '/api/projects') return reply([project])
  if (url.pathname === `${projectPath}/flows` && request.method() === 'POST') {
    const { name, graph } = request.postDataJSON()
    sample = { id: 'sample-flow', name, graph, revision: 1, connectionIds: {} }
    return reply(sample, 201)
  }
  if (url.pathname === `${projectPath}/flows`) return reply(profileScenario ? sample ? [sample] : [] : [draft])
  if (url.pathname === `${projectPath}/flows/sample-flow`) return reply(sample)
  if (url.pathname === `${projectPath}/connections` && request.method() === 'POST') {
    const added = request.postDataJSON()
    assert.deepEqual(added, { name: sharedModel.name, scope: 'project', provider: 'codex', secret: 'local-fixture-token' })
    return reply(sharedModel, 201)
  }
  if (url.pathname === `${projectPath}/connections`) {
    return reply(profileScenario ? [connection, sharedModel, { id: 'personal-model', name: 'Kişisel Codex', provider: 'codex', scope: 'personal' }] : [connection])
  }
  if (url.pathname === `${projectPath}/agent-profiles` && request.method() === 'POST') {
    profiles = [{ ...request.postDataJSON(), id: 'smoke-agent', revision: 1 }]
    return reply(profiles[0], 201)
  }
  if (url.pathname === `${projectPath}/agent-profiles`) return reply(profiles)
  if (url.pathname === `${projectPath}/agent-profiles/discover`) {
    assert.deepEqual(request.postDataJSON(), { url: 'https://learn.microsoft.com/api/mcp' })
    return reply({ tools: ['microsoft_docs_search', 'microsoft_docs_fetch'] })
  }
  if (url.pathname === `${projectPath}/agent-profiles/smoke-agent/test`) {
    profileRequests.push(request.postDataJSON())
    return testFailed ? reply({ error: 'Test fixture refused the selected credentials.' }, 422)
      : reply({ ok: true, tools: { 'Microsoft Learn': ['microsoft_docs_search'] } })
  }
  if (url.pathname === `${projectPath}/agent-profiles/smoke-agent` && request.method() === 'PUT') {
    const update = request.postDataJSON()
    assert.equal(update.revision, profiles[0].revision)
    profiles = [{ ...update, id: 'smoke-agent', revision: update.revision + 1 }]
    return reply(profiles[0])
  }
  if (url.pathname === `${projectPath}/agent-profiles/smoke-agent` && request.method() === 'DELETE') {
    profiles = []
    return route.fulfill({ status: 204, body: '' })
  }
  if (url.pathname === flowPath) return reply(draft)
  if (url.pathname === `${flowPath}/published`) return reply(published)
  if (url.pathname === `${flowPath}/draft` && request.method() === 'PUT') {
    const update = request.postDataJSON()
    assert.equal(update.revision, draft.revision)
    draft = { ...draft, graph: update.graph, revision: draft.revision + 1 }
    return reply(draft)
  }
  if (url.pathname === `${projectPath}/runs` && request.method() === 'POST') {
    const input = request.postDataJSON()
    attempts.push(input)
    if (input.expectedVersion !== published.version) return reply({ error: 'The published workflow version changed.' }, 409)
    return reply({ id: 'smoke-run' }, 201)
  }
  if (url.pathname === `${projectPath}/runs/smoke-run`) {
    return reply({ id: 'smoke-run', flowId: draft.id, status: 'succeeded', version: published.version, graph: published.graph, steps: {}, createdAt: '2026-01-01T00:00:00Z' })
  }
  return reply({ error: `Unexpected fixture request ${request.method()} ${url.pathname}` }, 500)
}

async function smoke() {
  const browser = await chromium.launch({ executablePath: process.env.STUDIO_CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ viewport: { width: 1360, height: 900 } })
    await page.route('**/api/**', serveFixture)
    await page.goto(new URL(`/?project=${project.id}&flow=${draft.id}`, base).href)
    const choose = label => page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption({ label })
    const button = name => page.getByRole('button', { name, exact: true })

    await choose('Gönderim kontrolü')
    const input = page.getByRole('textbox', { name: 'Karşılaştırılacak değer (JSON)', exact: true })
    await input.fill('{broken')
    assert.ok(await button('Kaydet').isDisabled())
    assert.ok(await button('Yayımla').isDisabled())
    await choose('HTTP gönderimi')
    assert.ok(await button('Yayımla').isDisabled())
    await choose('Gönderim kontrolü')
    assert.equal(await input.inputValue(), '{broken')
    await input.fill('false')
    assert.ok(await button('Kaydet').isEnabled())

    await choose('HTTP gönderimi')
    await page.getByRole('combobox', { name: 'İstek gövdesi', exact: true }).selectOption('input')
    const upstream = page.getByRole('combobox', { name: 'Kaynak adım', exact: true })
    assert.deepEqual(await upstream.getByRole('option').allTextContents(), ['Görev girdisi', 'Görev girdisi (trigger)', 'Gönderim kontrolü (condition)'])
    await upstream.selectOption('condition')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.equal(draft.graph.nodes.find(node => node.id === 'condition').config.value, false)
    assert.deepEqual(draft.graph.nodes.find(node => node.id === 'http').config.bodyFrom, { source: 'condition' })

    await button('Görevi çalıştır').click()
    const run = page.getByRole('dialog')
    const bindings = run.getByRole('button', { name: 'Değiştir', exact: true })
    await bindings.click()
    assert.equal(await run.getByRole('combobox', { name: 'published-http', exact: true }).inputValue(), connection.id)
    assert.equal(await run.getByRole('combobox', { name: 'draft-only', exact: true }).count(), 0)
    await run.getByLabel('Görev başlığı').fill('Sürüm kontrolü')
    published = { graph: draft.graph, version: 2, connectionIds: {} }
    await button('Çalıştır').click()
    await run.getByText('Yayımlanan akış değişti.', { exact: false }).waitFor()
    await bindings.click()
    await run.getByRole('combobox', { name: 'draft-only', exact: true }).waitFor()
    await button('Çalıştır').click()
    await page.waitForURL(url => url.searchParams.get('run') === 'smoke-run')
    await page.getByRole('heading', { name: 'Adımlar ve kanıtlar', exact: true }).waitFor()
    assert.deepEqual(attempts.map(attempt => attempt.expectedVersion), [1, 2])
    assert.deepEqual(attempts.map(attempt => attempt.input.title), ['Sürüm kontrolü', 'Sürüm kontrolü'])
    console.log('PASS: invalid JSON retention, upstream selection, published bindings and version-conflict retry.')
    await profileSmoke(browser)
    await authSmoke(browser)
    await workspaceSmoke(browser, base.href)
    await githubIssueTemplateSmoke(browser, base)
    await jiraTaskTemplateSmoke(browser, base)
    await jiraKeyPullSmoke(browser, base)
    await clarificationSmoke(browser, base)
    await githubAutomationSmoke(browser, base)
    await firstTaskSmoke(browser, base)
    await memberTaskSmoke(browser, base)
    await weatherTemplateSmoke(browser, base)
    await workflowRoutingSmoke(browser, base)
    await lifecycleSmoke(browser, base)
    await recoveryApprovalSmoke(browser, base)
    await repositoryGrantsSmoke(browser, base)
    await canvasSmoke(browser, base)
    await soloCouncilSmoke(browser, base)
    await providerSmoke(browser, base)
    await dirtyNavigationSmoke(browser, base)
    await generateFlowSmoke(browser, base)
    await runFailureSmoke(browser, base)
    await runConfigurationSmoke(browser, base)
    await launchRunOverviewSmoke(browser, base)
    await githubOAuthRepositorySmoke(browser, base)
    await githubConnectionSetupSmoke(browser, base)
    await reviewRepairSmoke(browser, base)
    await correctionRecoverySmoke(browser, base)
    await githubSourceSmoke(browser, base)
    await githubAppSmoke(browser, base)
    await projectSettingsSmoke(browser, base)
    await runTraceSmoke(browser, base)
  } finally {
    await browser.close()
  }
}

async function profileSmoke(browser) {
  profileScenario = true
  const page = await browser.newPage({ viewport: { width: 390, height: 860 } })
  page.setDefaultTimeout(8_000)
  await page.route('**/api/**', serveFixture)
  await page.goto(base.href)
  const button = name => page.getByRole('button', { name, exact: true })
  const profilePage = () => page.getByRole('link', { name: 'Ajanlarım', exact: true }).click()
  await page.getByRole('heading', { name: 'İlk kullanım rehberi' }).waitFor()
  await button('Rehberi gizle').click()
  await button('İlk kullanım rehberini göster').click()
  await button('Ajanımı hazırla').click()
  await button('Ajan oluştur').click()
  await page.getByLabel('Profil adı').fill('İlk Kodlayıcı')
  const modelSelector = page.getByRole('combobox', { name: 'Model bağlantısı', exact: true })
  assert.equal(await modelSelector.getByRole('option', { name: 'Kişisel Codex' }).count(), 0)
  await button('Bağlantı ekle').click()
  const connectionDialog = page.getByRole('dialog').filter({ has: page.getByLabel('Erişim anahtarı') })
  await connectionDialog.getByLabel('Bağlantı adı').fill(sharedModel.name)
  await connectionDialog.getByLabel('Erişim anahtarı').fill('local-fixture-token')
  await connectionDialog.getByRole('button', { name: 'Bağlantıyı kaydet' }).click()
  await connectionDialog.waitFor({ state: 'hidden' })
  assert.equal(await modelSelector.inputValue(), sharedModel.id)
  const profileEditor = page.getByRole('dialog', { name: 'Ajan oluştur' })
  await nextStep(profileEditor)
  await button('Skill ekle').click()
  await page.getByLabel('Markdown dosyası içe aktar').setInputFiles({
    name: 'SKILL.md', mimeType: 'text/markdown', buffer: Buffer.from('---\nname: local-checks\n---\n# Yerel yönerge\nTest kanıtını kontrol et.')
  })
  await button('Metni önizle').click()
  assert.match(await page.getByLabel('Skill önizlemesi').textContent(), /Test kanıtını kontrol et/)
  await nextStep(profileEditor)
  await button('MCP bağla').click()
  const preset = page.getByRole('combobox', { name: 'Sunucu şablonu', exact: true })
  await preset.selectOption({ label: 'GitHub PR (salt okunur)' })
  await button('MCP anahtarı ekle').click()
  const mcpDialog = page.getByRole('dialog').filter({ has: page.getByLabel('Servis adresi') })
  assert.equal(await mcpDialog.getByRole('combobox', { name: 'Sağlayıcı' }).inputValue(), 'mcp')
  assert.equal(await mcpDialog.getByLabel('Servis adresi').inputValue(), 'https://api.githubcopilot.com/mcp/x/pull_requests/readonly')
  await mcpDialog.getByRole('button', { name: 'Pencereyi kapat' }).click()
  await preset.selectOption({ label: 'Microsoft Learn' })
  await button('Araçları keşfet').click()
  const search = page.getByRole('checkbox', { name: 'microsoft_docs_search' })
  await search.waitFor()
  assert.equal(await search.isChecked(), false)
  await search.check()
  await button('Profili kaydet').click()
  await page.getByRole('heading', { name: 'İlk Kodlayıcı' }).waitFor()
  assert.deepEqual(profiles[0].mcpServers[0].tools, ['microsoft_docs_search'])
  assert.match(profiles[0].skills[0].content, /Test kanıtını kontrol et/)
  assert.equal(profiles[0].skills[0].name, 'local-checks')
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
  await button('Bağlantıyı test et').click()
  await page.getByText('Son sürüm test edildi', { exact: true }).waitFor()
  await page.reload()
  await page.getByText('Son sürüm test edildi', { exact: true }).waitFor()
  testFailed = true
  await button('Bağlantıyı test et').click()
  await page.getByRole('alert').getByText('Test fixture refused the selected credentials.').waitFor()
  assert.equal(await page.getByText('Son sürüm test edildi', { exact: true }).count(), 0)
  testFailed = false
  await button('Bağlantıyı test et').click()
  await page.getByText('Son sürüm test edildi', { exact: true }).waitFor()
  await page.getByRole('link', { name: 'Akışlar', exact: true }).click()
  await button('Akış oluştur').click()
  await page.getByLabel('Başlangıç şablonu').selectOption('sample')
  await openStep(page.getByRole('dialog', { name: 'Akış oluştur' }), 'Ayarlar')
  await button('Taslak oluştur').click()
  await page.getByRole('combobox', { name: 'Adım seç' }).selectOption('coder')
  assert.equal(await page.getByLabel('Ajan profili').inputValue(), profiles[0].id)
  assert.deepEqual(sample.graph.nodes.find(node => node.type === 'coder').config.profileRevision, 1)
  await profilePage()
  const retainedSkill = { name: 'retained-skill', content: '# Bu skill korunmalı' }
  const retainedServer = { name: 'Retained MCP', url: 'https://learn.microsoft.com/api/mcp', tools: ['microsoft_docs_fetch'] }
  profiles[0].skills.push(retainedSkill)
  profiles[0].mcpServers.push(retainedServer)
  await page.reload()
  await button('Düzenle').click()
  await page.getByLabel('Profil adı').fill('Sürüm 2')
  const editProfile = page.getByRole('dialog', { name: 'Ajan profilini düzenle' })
  await nextStep(editProfile)
  await button('Skill 1 kaldır').click()
  await button('Skill ekle').click()
  await page.getByLabel('Skill adı', { exact: true }).fill('replacement-skill')
  await page.getByLabel('Skill metni', { exact: true }).fill('# Yeni yönerge')
  await nextStep(editProfile)
  await button('MCP sunucusu 1 kaldır').click()
  await button('MCP bağla').click()
  await preset.selectOption({ label: 'Microsoft Learn' })
  await button('Araçları keşfet').click()
  await search.check()
  await button('Profili kaydet').click()
  await page.getByRole('heading', { name: 'Sürüm 2' }).waitFor()
  assert.deepEqual(profiles[0].skills, [retainedSkill, { name: 'replacement-skill', content: '# Yeni yönerge' }])
  assert.deepEqual(profiles[0].mcpServers, [retainedServer,
    { name: 'Microsoft Learn', url: 'https://learn.microsoft.com/api/mcp', tools: ['microsoft_docs_search'] }])
  assert.equal(await page.getByText('Son sürüm test edildi', { exact: true }).count(), 0)
  assert.deepEqual(profileRequests, [{ revision: 1 }, { revision: 1 }, { revision: 1 }])
  await page.getByRole('link', { name: 'Akışlar', exact: true }).click()
  await button(sample.name).click()
  await page.getByRole('combobox', { name: 'Adım seç' }).selectOption('coder')
  await button('Güncel profili seç').click()
  assert.equal(await page.getByRole('button', { name: 'Kaydet', exact: true }).isEnabled(), true)
  page.once('dialog', dialog => dialog.accept())
  await profilePage()
  await button('Sürüm 2 profilini kaldır').click()
  await button('Profili kaldır').click()
  await page.getByRole('heading', { name: 'Henüz bir ajan profili yok' }).waitFor()
  console.log('PASS: mobile setup, shared credentials, Markdown import, explicit MCP tool selection, profile tests, independent rows after removal, workflow revisions and removal.')
  await page.close()
}

async function authSmoke(browser) {
  const context = await browser.newContext({ permissions: ['clipboard-read', 'clipboard-write'] })
  try {
    const page = await context.newPage()
    await page.setViewportSize({ width: 390, height: 860 })
    await page.route('**/api/auth/me', route => route.fulfill({ status: 401, json: {} }))
    await page.goto(base.href)
    const preview = page.getByRole('list', { name: 'GitHub görevinden taslak PR’a örnek akış adımları' })
    const login = page.getByRole('heading', { name: 'Studio’ya giriş yapın' })
    await preview.waitFor()
    assert.equal(await preview.getByRole('listitem').count(), 5)
    assert.ok((await login.boundingBox()).y < (await preview.boundingBox()).y)
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
    const review = preview.getByRole('button', { name: 'Bağımsız inceleme İnceleyici' })
    await review.focus()
    await review.press('Enter')
    assert.equal(await review.getAttribute('aria-pressed'), 'true')
    await page.getByRole('heading', { name: 'Bağımsız inceleme' }).waitFor()
    await page.getByText('Kod farkı ve test sonuçları', { exact: true }).waitFor()
    await page.getByText('İlk yönetici hesabını nasıl açarım?', { exact: true }).click()
    await page.getByRole('button', { name: 'Komutu kopyala' }).click()
    await page.getByText('Komut kopyalandı.', { exact: true }).waitFor()
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), 'docker compose exec studio dotnet Studio.Server.dll bootstrap admin')
    await page.getByRole('button', { name: 'Davet kodum var' }).click()
    await page.getByLabel('Davet kodu', { exact: true }).waitFor()
    console.log('PASS: interactive responsive GitHub workflow preview, first-admin instructions, copyable bootstrap and invitation form.')
  } finally { await context.close() }
}

smoke().catch(error => { console.error(error); process.exitCode = 1 })
