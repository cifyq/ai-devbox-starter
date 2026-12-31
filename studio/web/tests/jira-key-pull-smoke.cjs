const assert = require('node:assert/strict')
const { openStep, nextStep } = require('./steps.cjs')

async function jiraKeyPullSmoke(browser, base) {
  const source = { kind: 'git', location: 'https://github.com/Team/Pull-Repo.git', ref: 'refs/heads/main' }
  const project = { id: 'pull-project', name: 'Jira alma projesi', role: 'owner', source }
  const bare = { id: 'bare-project', name: 'Kaynaksız proje', role: 'owner', source }
  const codex = { id: 'project-codex', name: 'Ortak Codex', provider: 'codex', scope: 'project', authMode: 'key' }
  const writer = { id: 'project-writer', name: 'Ortak PR anahtarı', provider: 'github', scope: 'project', authMode: 'key' }
  const jiraResource = { id: 'jira-res', name: 'Ürün Jira', kind: 'task', provider: 'jira', config: { projectKey: 'OPS', statusMap: { in_review: 'In Review' } } }
  const node = (id, type, config = {}) => ({ id, type, label: id, x: 0, y: 0, config })
  const action = (id, name) => node(id, 'action', { action: name, version: 1, resourceId: jiraResource.id, inputs: {} })
  const chain = nodes => nodes.slice(1).map((target, index) => ({ source: nodes[index].id, target: target.id }))
  const base5 = [node('trigger', 'trigger'), node('coder', 'coder', { agent: 'codex', connection: 'codex', prompt: 'x' }), node('test', 'test', { recipe: 'project' }),
    node('reviewer', 'reviewer', { agent: 'codex', connection: 'codex', prompt: 'y' }), node('deliver', 'deliver', { mode: 'draft-pr', connection: 'delivery' })]
  const jiraNodes = [...base5, node('jira', 'condition', { source: 'trigger', path: 'taskId', operator: 'exists' }), action('comment', 'task.comment'), action('status', 'task.update')]
  const jiraGraph = { nodes: jiraNodes, edges: [...chain(jiraNodes.slice(0, 6)), { source: 'jira', target: 'comment', when: 'true' }, { source: 'comment', target: 'status' }] }
  const plainGraph = { nodes: base5, edges: chain(base5) }
  const flow = (id, name, graph) => ({ id, name, graph, revision: 1, publishedVersion: 1, draftDiffersFromPublished: false })
  const flows = [flow('jira-flow', 'Jira görevi → PR', jiraGraph), flow('plain-flow', 'Panel görevi', plainGraph)]
  const pr = 'https://github.com/Team/Pull-Repo/pull/12'
  const run = (id, flowId, outcome, createdAt) => ({ id, flowId, version: 1, status: 'succeeded', createdAt, updatedAt: createdAt, outcome })
  let runs = []
  let resources = [jiraResource]
  const previews = {
    'OPS-7': { key: 'OPS-7', title: 'Sepet toplamını düzelt', issueType: 'Story', status: 'To Do', url: 'https://x.atlassian.net/browse/OPS-7',
      resourceId: jiraResource.id, projectKey: 'OPS', activeRuns: [] },
    'OPS-8': { key: 'OPS-8', title: 'Kupon alanı', issueType: 'Bug', status: 'In Progress', url: 'https://x.atlassian.net/browse/OPS-8',
      resourceId: jiraResource.id, projectKey: 'OPS', activeRuns: [{ id: 'run-active', status: 'running', createdAt: '2026-12-24T09:00:00Z' }] },
  }
  // Server messages are shown as sent, one per status of the contract's error table.
  const failures = {
    'OPS-400': [400, 'Geçerli bir Jira görev numarası yazın (örneğin OPS-7).'],
    'OPS-404': [404, 'Jira’da OPS-404 bulunamadı veya bağlı hesap bu görevi göremiyor.'],
    'OPS-409': [409, 'Jira bağlantısını Proje kaynakları bölümünde yeniden bağlayın.'],
    'OPS-502': [502, 'Jira’ya şu anda ulaşılamıyor. Biraz sonra yeniden deneyin.'],
  }
  const previewCalls = []
  let publishedVersion = 1
  const starts = []
  let startFailure
  const pulledRun = { id: 'pulled-run', flowId: 'jira-flow', version: 1, status: 'succeeded', createdAt: '2026-12-24T10:00:00Z', updatedAt: '2026-12-24T10:00:00Z',
    graph: jiraGraph, steps: {}, connectionIds: {}, taskTitle: 'Kupon alanı',
    trigger: { provider: 'jira', intake: 'pull', eventId: 'pull:x', taskIdentity: { resourceId: jiraResource.id, taskId: 'OPS-8' } } }
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  page.setDefaultTimeout(8_000)
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'fixture-user', username: 'fixture', isAdmin: true })
      if (path === '/api/projects') return reply([project, bare])
      if (path === '/api/action-catalog') return reply({ actions: [] })
      const [, id, tail] = /^\/api\/projects\/([^/]+)(.*)$/.exec(path) ?? []
      if (!id) return reply({ error: path }, 404)
      if (tail === '/integrations/resources') return reply(id === project.id ? resources : [])
      if (tail === '/connections') return reply([codex, writer])
      if (tail === '/connection-defaults') return reply({ shared: { codex: codex.id, 'github-write': writer.id }, personal: {} })
      if (tail === '/flows') return reply(flows)
      if (tail === '/runs' && req.method() === 'GET') return reply(runs)
      const issue = /^\/flows\/([^/]+)\/jira-issues\/([^/]+)$/.exec(tail ?? '')
      if (issue) {
        previewCalls.push([issue[1], decodeURIComponent(issue[2])])
        const key = decodeURIComponent(issue[2])
        if (failures[key]) return reply({ error: failures[key][1] }, failures[key][0])
        return reply(previews[key])
      }
      const published = /^\/flows\/([^/]+)\/published$/.exec(tail ?? '')
      if (published) {
        const item = flows.find(candidate => candidate.id === published[1])
        return reply({ version: publishedVersion, graph: item.graph, connectionIds: { codex: codex.id, delivery: writer.id }, source })
      }
      if (tail === '/runs/jira' && req.method() === 'POST') {
        starts.push(req.postDataJSON())
        if (startFailure) return reply({ error: startFailure[1] }, startFailure[0])
        return reply(pulledRun, 201)
      }
      if (tail === '/runs/pulled-run') return reply(pulledRun)
      if (tail === '/agent-profiles' || tail === '/members' || tail === '/triggers') return reply([])
      if (tail === '/github-source') return reply({ source, connectionId: null })
      if (tail?.startsWith('/flows/')) return reply(flows.find(item => item.id === tail.split('/').at(-1)))
      return reply({ error: path }, 404)
    })
    const launcher = page.getByRole('region', { name: 'Ne yapılmasını istiyorsunuz?' })
    const composer = page.getByRole('dialog', { name: 'Görev ver', exact: true })
    const dialog = page.getByRole('dialog', { name: 'Görevi çalıştır', exact: true })
    const open = async (target = project) => {
      await page.goto(new URL(`/?project=${target.id}`, base).href)
      await launcher.getByRole('button', { name: 'Görev ver', exact: true }).click()
      await composer.waitFor()
    }
    const choose = async flowId => {
      await composer.getByRole('combobox', { name: 'Görev akışı' }).selectOption(flowId)
    }
    const jiraSource = () => composer.getByRole('radio', { name: 'Jira’dan al' })
    const proceed = () => composer.getByRole('button', { name: 'Devam', exact: true })
    const start = () => composer.getByRole('button', { name: 'Jira görevini çalıştır', exact: true })
    const keyField = () => composer.getByRole('textbox', { name: 'Jira görev numarası' })
    const fetchPreview = () => composer.getByRole('button', { name: 'Görevi getir', exact: true })

    // The toggle exists only for a jira-task flow with a Jira resource.
    await open()
    await choose('')
    assert.equal(await composer.getByRole('radio', { name: 'Panelde yaz' }).count(), 0)
    await choose('plain-flow')
    assert.equal(await composer.getByRole('radio', { name: 'Panelde yaz' }).count(), 0)
    await composer.getByRole('combobox', { name: 'Görev akışı' }).selectOption('jira-flow')
    await composer.getByRole('radio', { name: 'Panelde yaz' }).waitFor()
    resources = []
    await open()
    await choose('jira-flow')
    await composer.getByText(/Bu görev şu akışla çalışacak:/).waitFor()
    assert.equal(await composer.getByRole('radio', { name: 'Panelde yaz' }).count(), 0)
    resources = [jiraResource]

    // Start stays disabled until a preview succeeds, and each server message is shown as sent.
    await open()
    await choose('jira-flow')
    await jiraSource().check()
    assert.equal(await composer.getByRole('textbox', { name: 'Görev başlığı' }).count(), 0)
    assert.equal(await proceed().isDisabled(), true)
    await composer.getByText('Görev OPS projesinden alınır. Sonuç bu göreve yorum olarak eklenir ve durumu güncellenir.').waitFor()
    await keyField().fill('ops-400')
    assert.equal(await keyField().inputValue(), 'OPS-400')
    for (const [key, [, text]] of Object.entries(failures)) {
      await keyField().fill(key.toLowerCase())
      await fetchPreview().click()
      await composer.getByText(text, { exact: true }).waitFor()
      assert.equal(await proceed().isDisabled(), true)
    }
    await keyField().fill('ops-7')
    await fetchPreview().click()
    await composer.getByText('OPS-7 · Sepet toplamını düzelt', { exact: true }).waitFor()
    await composer.getByText('Tür: Story · Durum: To Do').waitFor()
    assert.equal(await composer.getByRole('link', { name: 'Jira’da aç' }).getAttribute('href'), 'https://x.atlassian.net/browse/OPS-7')
    assert.equal(await proceed().isEnabled(), true)
    assert.deepEqual(previewCalls.at(-1), ['jira-flow', 'OPS-7'])
    await keyField().fill('OPS-70')
    assert.equal(await composer.getByTestId('jira-preview').count(), 0)
    assert.equal(await proceed().isDisabled(), true)

    // An active run needs explicit confirmation.
    await keyField().fill('OPS-8')
    await fetchPreview().click()
    await composer.getByText('OPS-8 için devam eden bir çalıştırma var (Çalışıyor).').waitFor()
    assert.equal(await proceed().isDisabled(), true)
    await composer.getByRole('checkbox', { name: 'Yine de yeni çalıştırma başlat' }).check()
    assert.equal(await proceed().isEnabled(), true)

    // The run dialog shows the preview read-only and reuses one request id for a repeated submit.
    await nextStep(composer)
    await start().click()
    await dialog.waitFor()
    await dialog.getByText('OPS-8 · Kupon alanı', { exact: true }).waitFor()
    assert.equal(await dialog.getByRole('textbox', { name: 'Görev başlığı' }).count(), 0)
    startFailure = [409, 'OPS-8 için devam eden bir çalıştırma var.']
    const go = dialog.getByRole('button', { name: 'Çalıştır', exact: true })
    await go.click()
    await dialog.getByText('OPS-8 için devam eden bir çalıştırma var.', { exact: true }).last().waitFor()
    startFailure = undefined
    await go.click()
    await page.waitForURL(url => url.searchParams.get('run') === 'pulled-run')
    assert.equal(starts.length, 2)
    assert.equal(starts[0].requestId, starts[1].requestId)
    assert.match(starts[0].requestId, /^[0-9a-f-]{36}$/)
    assert.deepEqual({ ...starts[1], requestId: undefined }, { flowId: 'jira-flow', key: 'OPS-8', requestId: undefined, expectedVersion: 1,
      connectionIds: {}, gitHubSourceConnectionId: null, allowActive: true })
    await page.getByText('Jira’dan panelde alındı · OPS-8', { exact: true }).waitFor()

    // A new dialog opening gets a new request id.
    await open()
    await choose('jira-flow')
    await jiraSource().check()
    await keyField().fill('OPS-7')
    await fetchPreview().click()
    await nextStep(composer)
    await start().click()
    await dialog.getByRole('button', { name: 'Çalıştır', exact: true }).click()
    await page.waitForURL(url => url.searchParams.get('run') === 'pulled-run')
    assert.notEqual(starts[2].requestId, starts[1].requestId)
    assert.equal(starts[2].allowActive, false)

    // A stale-version 409 shows the server text as sent and reloads the published snapshot.
    await open()
    await choose('jira-flow')
    await jiraSource().check()
    await keyField().fill('OPS-7')
    await fetchPreview().click()
    await nextStep(composer)
    await start().click()
    await dialog.getByRole('button', { name: 'Çalıştır', exact: true }).waitFor()
    const staleText = 'Yayımlanan akış değişti. Güncel akışı yükleyip görevi yeniden başlatın.'
    startFailure = [409, staleText]
    publishedVersion = 2
    // The reload is scheduled in the same render as the error text, so wait for the request itself.
    const reloaded = page.waitForRequest(request => /published/.test(request.url()) && request.method() === 'GET')
    await dialog.getByRole('button', { name: 'Çalıştır', exact: true }).click()
    await dialog.getByText(staleText, { exact: true }).waitFor()
    await reloaded
    startFailure = undefined
    publishedVersion = 1

    // Continuity: a flow whose newest succeeded run left a draft PR gets a non-blocking note in the composer and the run dialog.
    const draft = { pullRequestUrl: pr, pullRequestState: 'draft', hasDiff: false }
    const noteText = 'Son görev taslak çekme isteği olarak kaldı'
    const noteInComposer = async () => {
      await open()
      const loaded = page.waitForResponse(response => response.url().endsWith('/runs') && response.request().method() === 'GET')
      await choose('plain-flow')
      await loaded
      // Let React render the loaded run list before a note is declared absent.
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
      await composer.getByRole('textbox', { name: 'Görev başlığı' }).fill('Not sonrası görev')
      await composer.getByRole('textbox', { name: 'Görev açıklaması ve kabul ölçütleri' }).fill('Kabul ölçütü')
      await openStep(composer, 'Onay')
      await composer.getByRole('button', { name: 'Çalıştırmayı hazırla', exact: true }).waitFor()
      return composer.getByTestId('draft-pr-note')
    }
    runs = [run('old', 'plain-flow', { pullRequestUrl: pr, pullRequestState: 'merged', hasDiff: false }, '2026-12-20T10:00:00Z'),
      run('new', 'plain-flow', draft, '2026-12-23T10:00:00Z')]
    let note = await noteInComposer()
    await note.getByText(noteText, { exact: false }).waitFor()
    assert.equal(await note.getByRole('link', { name: '#12' }).getAttribute('href'), pr)
    assert.equal(await composer.getByRole('button', { name: 'Çalıştırmayı hazırla', exact: true }).isEnabled(), true)
    await composer.getByRole('button', { name: 'Çalıştırmayı hazırla', exact: true }).click()
    await dialog.getByTestId('draft-pr-note').getByText(noteText, { exact: false }).waitFor()
    assert.equal(await dialog.getByRole('button', { name: 'Çalıştır', exact: true }).isEnabled(), true)
    for (const quiet of [
      [run('merged', 'plain-flow', { pullRequestUrl: pr, pullRequestState: 'merged', hasDiff: false }, '2026-12-23T10:00:00Z')],
      [run('diff', 'plain-flow', { hasDiff: true }, '2026-12-23T10:00:00Z')],
      [run('other', 'jira-flow', draft, '2026-12-23T10:00:00Z')],
      [{ ...run('failed', 'plain-flow', draft, '2026-12-23T10:00:00Z'), status: 'failed' }],
    ]) {
      runs = quiet
      note = await noteInComposer()
      assert.equal(await note.count(), 0)
    }
    console.log('PASS: Jira key pull toggle, preview, server errors, active-run confirmation, stable request id, run label, and draft PR continuity note.')
  } finally {
    await page.close()
  }
}

module.exports = { jiraKeyPullSmoke }
