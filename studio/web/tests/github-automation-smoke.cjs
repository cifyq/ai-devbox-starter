const assert = require('node:assert/strict')

async function githubAutomationSmoke(browser, base) {
  const project = { id: 'automation-project', name: 'GitHub otomasyon denemesi', role: 'owner',
    source: { kind: 'git', location: 'https://github.com/team/project-default' } }
  const repository = 'team/published-repo'
  const source = { kind: 'git', location: `https://github.com/${repository}` }
  const issueGraph = checkout => ({
    nodes: [{ id: 'trigger', type: 'trigger', label: 'GitHub görevi', x: 0, y: 0,
      config: { githubIssueTask: true, repository: checkout } }], edges: [],
  })
  const published = { version: 4, graph: issueGraph(source), connectionIds: {} }
  const flow = { id: 'issue-automation', name: 'Issue otomasyonu', publishedVersion: published.version,
    graph: issueGraph({ kind: 'git', location: 'https://github.com/team/new-draft' }), revision: 5,
    draftDiffersFromPublished: true,
    githubIssueIntake: { version: published.version, repository, triggerCount: 0, repositoryMismatch: false } }
  const run = { id: 'first-issue-run', flowId: flow.id, version: published.version, status: 'queued', graph: published.graph,
    createdAt: '2026-03-10T12:05:00Z' }
  const projectPath = `/api/projects/${project.id}`
  const flowPath = `${projectPath}/flows/${flow.id}`
  const triggers = []
  const attempts = []
  let reads = 0
  let navigations = 0
  let failNextRead = false
  let postStatus = 403
  let webhookPermission = true
  let repairResponse
  let status = { state: 'ready', repository }
  const permissionError = 'GitHub’da Webhooks yazma iznini onaylayın.'
  const page = await browser.newPage({ viewport: { width: 1180, height: 860 } })
  page.setDefaultTimeout(8_000)
  page.on('framenavigated', frame => { if (frame === page.mainFrame()) navigations += 1 })

  try {
    await page.route('**/api/**', route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (path === '/api/auth/me') return reply({ id: 'fixture-admin', username: 'admin', isAdmin: true })
      if (path === '/api/projects') return reply([project])
      if (path === '/api/action-catalog') return reply({ actions: [] })
      if (path === `${projectPath}/flows`) return reply([flow])
      if (path === flowPath) return reply(flow)
      if (path === `${flowPath}/published`) return reply(published)
      if (path === `${flowPath}/github-automation`) {
        if (request.method() === 'GET') {
          reads += 1
          if (failNextRead) {
            failNextRead = false
            return reply({ error: 'GitHub otomasyon durumu geçici olarak alınamadı.' }, 503)
          }
          return reply(status)
        }
        const body = request.postDataJSON()
        attempts.push(body)
        if (postStatus === 403) return reply({ error: 'Project owner access is required.' }, 403)
        const result = () => !webhookPermission
          ? reply({ state: 'blocked', repository, action: 'connections', reason: permissionError })
          : reply(status)
        if (body.repair) return repairResponse ? repairResponse.then(result) : result()
        if (!webhookPermission) return result()
        status = { state: 'registered', repository, canRepair: true }
        triggers.push({ id: 'studio-hook', name: 'Studio GitHub webhook’u', provider: 'github', flowId: flow.id,
          managedByStudio: true, url: '/api/hooks/studio-hook', githubWebhookUrl: 'https://studio.example.com/api/hooks/studio-hook' })
        return reply(status)
      }
      if (path === `${projectPath}/triggers` && request.method() === 'GET') return reply(triggers)
      if (path === `${projectPath}/runs/${run.id}`) return reply(run)
      if (['/agent-profiles', '/connections', '/integrations/resources', '/integrations/providers', '/runs']
        .some(tail => path === projectPath + tail)) return reply([])
      return reply({ error: `Unexpected fixture request ${request.method()} ${path}` }, 500)
    })
    const open = view => page.goto(new URL(`/?project=${project.id}&flow=${flow.id}&view=${view}`, base).href)
    const panel = page.getByRole('region', { name: 'GitHub otomasyonu', exact: true })
    const activate = panel.getByRole('button', { name: 'GitHub otomasyonunu etkinleştir', exact: true })
    const repair = panel.getByRole('button', { name: 'GitHub kaydını onar', exact: true })
    const repairNotice = panel.getByText('GitHub kaydı onarıldı.', { exact: true })
    const firstIssue = panel.getByText(/İlk GitHub görevi \(#23\) alındı/)
    const activationBody = { publishedVersion: published.version, repository }
    const repairBody = { ...activationBody, repair: true }

    await open('flows')
    await activate.waitFor()
    await panel.getByText(repository, { exact: true }).waitFor()
    assert.equal(await panel.locator('input').count(), 0)
    assert.equal(attempts.length, 0)
    assert.equal(await repair.count(), 0)
    await activate.click()
    await panel.getByRole('alert').getByText('Bu işlem için proje sahibi yetkisi gerekiyor.').waitFor()
    assert.deepEqual(attempts, [activationBody])

    status = { state: 'blocked', repository, action: 'connections', reason: 'GitHub için proje kapsamlı bir bağlantı ekleyin.' }
    await open('flows')
    await panel.getByText(status.reason, { exact: true }).waitFor()
    assert.equal(await activate.count(), 0)
    await panel.getByRole('button', { name: 'GitHub bağlantılarını aç' }).click()
    await page.waitForURL(url => url.searchParams.get('view') === 'connections' && url.searchParams.get('connect') === 'github')
    await page.getByRole('region', { name: 'GitHub depo bağlantısı' }).waitFor()

    status = { state: 'ready', repository }
    project.role = 'member'
    await open('triggers')
    await panel.getByText('GitHub otomasyonunu yalnızca proje sahibi etkinleştirebilir.').waitFor()
    await panel.getByText('Otomasyon etkinleştiğinde bu depoda açılan yeni GitHub görevleri akışı başlatır.').waitFor()
    assert.equal(await activate.count(), 0)
    assert.equal(attempts.length, 1)

    project.role = 'owner'
    status = { state: 'blocked', repository, action: 'triggers', reason: 'GitHub’da bu adresle kayıtlı bir webhook var.' }
    await open('triggers')
    assert.equal(await panel.getByRole('link', { name: 'GitHub webhook’larını aç' }).getAttribute('href'),
      `https://github.com/${repository}/settings/hooks`)
    assert.equal(await activate.count(), 0)

    status = { state: 'blocked', repository, action: 'publicUrl', reason: 'GitHub için genel HTTPS adresi gerekli.' }
    await open('triggers')
    await panel.getByText('HTTPS adresini nasıl ayarlarım?', { exact: true }).click()
    await panel.getByText('STUDIO_PUBLIC_URL', { exact: true }).waitFor()
    await panel.getByText('docker compose up -d --wait studio', { exact: true }).waitFor()
    assert.equal(await page.getByRole('dialog').count(), 0)
    status = { state: 'ready', repository: 'team/different-publication' }
    await panel.getByRole('button', { name: 'Adresi yeniden kontrol et' }).click()
    await panel.getByText(/Yayımlanan depo değişti/).waitFor()
    assert.equal(await activate.count(), 0)
    assert.equal(attempts.length, 1)

    status = { state: 'ready', repository }
    postStatus = 200
    webhookPermission = false
    await open('triggers')
    await activate.waitFor()
    const activationReads = reads
    const activationNavigations = navigations
    await activate.click()
    await panel.getByRole('alert').getByText(permissionError).waitFor()
    assert.equal(await activate.count(), 0)
    assert.equal(await repair.count(), 0)
    assert.equal(await repairNotice.count(), 0)
    webhookPermission = true
    await panel.getByRole('button', { name: 'Etkinleştirmeyi tekrar dene', exact: true }).click()
    await panel.getByRole('status').getByText(/Studio ilk GitHub görevini bekliyor/).waitFor()
    assert.deepEqual(attempts, [activationBody, activationBody, activationBody])
    assert.equal(navigations, activationNavigations)
    assert.equal(reads, activationReads)
    assert.equal(await panel.getByRole('link', { name: 'GitHub’da görev aç' }).getAttribute('href'),
      `https://github.com/${repository}/issues/new`)
    await page.getByText('Webhook Studio tarafından kuruldu.').waitFor()
    assert.equal(await page.getByLabel('GitHub webhook adresi').count(), 0)
    assert.equal(await page.getByRole('dialog').count(), 0)

    await repair.click()
    await repairNotice.waitFor()
    assert.deepEqual(attempts.at(-1), repairBody)
    assert.equal(triggers.length, 1)

    failNextRead = true
    await panel.getByRole('alert').getByText('GitHub otomasyon durumu geçici olarak alınamadı.').waitFor()
    const registeredUrl = page.url()
    const received = { state: 'received', repository, firstIssueNumber: 23, lastAcceptedAt: run.createdAt, runId: run.id }
    status = { ...received, canRepair: true }
    await firstIssue.waitFor()
    assert.equal(page.url(), registeredUrl)
    assert.equal(await panel.locator('time').getAttribute('datetime'), run.createdAt)
    assert.equal(await panel.getByRole('alert').count(), 0)

    project.role = 'member'
    await open('triggers')
    await firstIssue.waitFor()
    assert.equal(await repair.count(), 0)
    project.role = 'owner'
    status = received
    await open('triggers')
    await firstIssue.waitFor()
    assert.equal(await repair.count(), 0)

    status = { ...received, canRepair: true }
    await open('flows')
    await firstIssue.waitFor()
    const repairReads = reads
    const repairNavigations = navigations
    webhookPermission = false
    let releaseRepair
    repairResponse = new Promise(resolve => { releaseRepair = resolve })
    await repair.click()
    await panel.getByText('GitHub kaydı onarılıyor…', { exact: true }).waitFor()
    assert.equal(await firstIssue.count(), 0)
    assert.equal(await repairNotice.count(), 0)
    releaseRepair()
    await panel.getByRole('alert').getByText(permissionError).waitFor()
    assert.equal(await firstIssue.count(), 0)
    assert.equal(await repairNotice.count(), 0)
    assert.equal(await activate.count(), 0)

    webhookPermission = true
    repairResponse = undefined
    await panel.getByRole('button', { name: 'Onarmayı tekrar dene', exact: true }).click()
    await repairNotice.waitFor()
    await firstIssue.waitFor()
    assert.equal(navigations, repairNavigations)
    assert.equal(reads, repairReads)
    assert.equal(triggers.length, 1)
    assert.deepEqual(attempts, [activationBody, activationBody, activationBody, repairBody, repairBody, repairBody])

    const capturedReads = reads
    await panel.getByRole('button', { name: 'Çalıştırmayı aç' }).click()
    await page.waitForURL(url => url.searchParams.get('run') === run.id)
    assert.equal(reads, capturedReads)
    console.log('PASS: published GitHub automation uses the displayed repository, owner-only setup, recovery links and live receipt.')
    console.log('PASS: owners can repair managed GitHub automation and retry a denied activation or repair without navigation or a status GET.')
  } finally {
    await page.close()
  }
}

module.exports = { githubAutomationSmoke }
