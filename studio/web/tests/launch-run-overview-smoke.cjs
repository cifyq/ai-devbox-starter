const assert = require('node:assert/strict')

async function launchRunOverviewSmoke(browser, base) {
  const project = { id: 'release-project', name: 'Sürüm denemesi', role: 'owner', source: { kind: 'git', location: 'https://github.com/acme/demo.git' } }
  const user = { id: 'release-user', username: 'operator', isAdmin: true }
  const root = `/api/projects/${project.id}`
  const id = 'release-flow'
  const path = `${root}/flows/${id}`
  const makeGraph = (label, config = {}) => ({ nodes: [{ id: 'trigger', type: 'trigger', label, x: 0, y: 0, config }], edges: [] })
  const manual = makeGraph('Görev girdisi')
  const issue = makeGraph('Issue açıldı', { githubIssueTask: true })
  let flow = { id, name: 'Teslimat akışı', graph: makeGraph('Düzenlenen girdi'), revision: 2, publishedVersion: 1,
    connectionIds: {}, draftDiffersFromPublished: true }
  let released = { version: 1, graph: manual, connectionIds: {}, source: project.source }
  const attempts = []
  const date = '2026-03-10T10:16:00Z'
  const summary = { flowId: id, version: 1, createdAt: date, updatedAt: date }
  const rows = [
    { ...summary, id: 'pr-run', taskTitle: 'Gerçek GitHub görevi', status: 'succeeded',
      outcome: { hasDiff: false, pullRequestUrl: 'https://github.com/acme/demo/pull/42', pullRequestState: 'draft' },
      trigger: { provider: 'github', githubIssue: { repository: 'acme/demo', issueNumber: 14 } } },
    { ...summary, id: 'approval-run', taskTitle: 'Elle başlatılan görev', status: 'waiting_approval',
      outcome: { reason: 'approval', stepLabel: 'Dağıtım onayı', hasDiff: false } },
    { ...summary, id: 'failure-run', taskTitle: 'Testi düzelt', status: 'failed',
      outcome: { reason: 'failed', stepLabel: 'Kabul testleri', hasDiff: false, pullRequestUrl: 'javascript:alert(1)' } },
    { ...summary, id: 'older-run', status: 'succeeded' },
  ]
  const delivery = (mode, output, stepStatus = 'succeeded', source = project.source) => ({
    ...summary, source, requestedBy: user.id, capabilities: { canRestart: false, retryableNodeIds: [] },
    graph: { nodes: [{ id: 'deliver', type: 'deliver', label: 'Kod teslimatı', x: 0, y: 0, config: { mode } }], edges: [] },
    steps: { deliver: { status: stepStatus, output } },
  })
  const patch = { type: 'diff', name: 'studio.patch', content: 'diff --git a/example b/example' }
  const azureSource = { kind: 'git', location: 'https://dev.azure.com/acme/Demo%20Project/_git/Demo%20Repo' }
  const azureLink = `${azureSource.location}/pullrequest/73`
  const blockedDelivery = (id, pullRequestUrl) => ({
    ...delivery('merge-pr', { mergeState: 'blocked', pullRequestUrl, artifacts: [patch] }, 'failed'), id, status: 'failed',
  })
  const node = (id, type, label, config = {}) => ({ id, type, label, x: 0, y: 0, config })
  const coderStep = { status: 'succeeded', output: { snapshot: 'c'.repeat(40), agentSummary: 'Giriş formuna parola doğrulaması eklendi. '.repeat(14),
    agentTests: [{ command: 'npm test', exitCode: 0 }],
    artifacts: [{ type: 'diff', name: 'coder.patch', content: 'diff --git a/src/login.ts b/src/login.ts\n+x\ndiff --git a/tests/login.test.ts b/tests/login.test.ts\n+y' }] } }
  const reviewStep = { status: 'succeeded', output: { verdict: 'approve', findings: [] } }
  const upstream = [node('coder', 'coder', 'Görevi uygula'), node('review', 'reviewer', 'Bağımsız inceleme')]
  const chain = [{ source: 'coder', target: 'review' }, { source: 'review', target: 'gate' }]
  const decisionRuns = {
    'prompt-coder-approval': { pendingNodeId: 'gate', graph: { nodes: [node('coder', 'coder', 'Görevi uygula'), node('gate', 'approval', 'Ekip onayı')], edges: [{ source: 'coder', target: 'gate' }] },
      steps: { coder: { status: 'succeeded', output: { execution: 'prompt', summary: 'codex implemented and committed the proposed patch.', artifacts: [] } }, gate: { status: 'waiting_approval' } } },
    'plain-approval': { pendingNodeId: 'gate', graph: { nodes: [...upstream, node('gate', 'approval', 'Ekip onayı', { prompt: 'Yayın için onaylıyor musunuz?' })], edges: chain },
      steps: { coder: coderStep, review: reviewStep, gate: { status: 'waiting_approval' } } },
    'branching-approval': { pendingNodeId: 'gate', graph: { nodes: [...upstream, node('gate', 'approval', 'Ekip onayı', { prompt: 'Yayın için onaylıyor musunuz?' }), node('fallback', 'transform', 'Ret yolu')],
      edges: [...chain, { source: 'gate', target: 'fallback', when: 'false' }] }, steps: { coder: coderStep, review: reviewStep, gate: { status: 'waiting_approval' } } },
    'delivery-approval': { pendingNodeId: 'deliver', graph: { nodes: [...upstream, node('deliver', 'deliver', 'Kod teslimatı', { mode: 'approved-pr' })],
      edges: [{ source: 'coder', target: 'review' }, { source: 'review', target: 'deliver' }] },
      steps: { coder: coderStep, review: reviewStep, deliver: { status: 'waiting_approval', output: { summary: 'Prepared the delivery for pull request creation.' } } } },
    'correction-approval': { pendingNodeId: 'gate', graph: { nodes: [node('gate', 'approval', 'Ortam onayı'), node('fallback', 'transform', 'Ret yolu')], edges: [{ source: 'gate', target: 'fallback', when: 'false' }] },
      steps: { gate: { status: 'waiting_approval', output: { stagingCorrectionCycle: 2, gateToken: 'gate-token', snapshot: 'd'.repeat(40) } } } },
  }
  const details = {
    'pr-run': { ...delivery('draft-pr', { draft: true, artifacts: [{ type: 'link', name: 'pull-request', content: 'https://github.com/acme/demo/pull/42' }] }),
      id: 'pr-run', status: 'succeeded', taskTitle: rows[0].taskTitle },
    'diff-run': { ...delivery('diff', { artifacts: [patch] }), id: 'diff-run', status: 'succeeded' },
    'approval-run': { ...delivery('approved-pr', { artifacts: [patch] }, 'waiting_approval'), id: 'approval-run', status: 'waiting_approval', pendingNodeId: 'deliver' },
    ...Object.fromEntries(Object.entries(decisionRuns).map(([key, value]) => [key, { ...summary, id: key, status: 'waiting_approval', requestedBy: user.id, source: project.source,
      capabilities: { canRestart: false, retryableNodeIds: [] }, ...value }])),
    'azure-run': { ...delivery('merge-pr', { pullRequestUrl: azureLink, mergeState: 'merged' }, 'succeeded', azureSource), id: 'azure-run', status: 'succeeded' },
    'provider-run': { ...delivery('merge-pr', { pullRequestUrl: azureLink, mergeState: 'pending', mergePolls: 1 }, 'waiting_external', azureSource),
      id: 'provider-run', status: 'waiting_external', pendingNodeId: 'deliver' },
    'foreign-run': { ...delivery('draft-pr', { pullRequestUrl: 'https://github.com/acme/other/pull/42', draft: true, artifacts: [patch] }),
      id: 'foreign-run', status: 'succeeded' },
    'unverified-run': { ...delivery('merge-pr', { pullRequestUrl: 'https://github.com/acme/demo/pull/42?token=secret', mergeState: 'merged' }),
      id: 'unverified-run', status: 'succeeded' },
    'blocked-run': blockedDelivery('blocked-run', 'https://github.com/acme/demo/pull/47'),
    'blocked-no-url': blockedDelivery('blocked-no-url'),
    'blocked-malformed-url': blockedDelivery('blocked-malformed-url', 'https://github.com/acme/demo/pull/47?token=secret'),
    'blocked-foreign-url': blockedDelivery('blocked-foreign-url', 'https://github.com/acme/other/pull/47'),
  }
  let rejectPublish = true
  const page = await browser.newPage({ viewport: { width: 1260, height: 900 } })
  await page.route('**/api/**', route => {
    const request = route.request()
    const url = new URL(request.url())
    const reply = (json, status = 200) => route.fulfill({ json, status })
    if (url.pathname === '/api/auth/me') return reply(user)
    if (url.pathname === '/api/projects') return reply([project])
    if (url.pathname === `${root}/flows`) return reply([flow])
    if (url.pathname === path) return reply(flow)
    if (url.pathname === `${path}/published`) return reply(released)
    if (url.pathname === `${path}/publish`) {
      assert.equal(request.postDataJSON().revision, flow.revision)
      if (rejectPublish) return reply({ error: 'Taslak başka bir oturumda değişti.' }, 409)
      released = { ...released, graph: flow.graph, version: released.version + 1 }
      flow = { ...flow, publishedVersion: released.version, draftDiffersFromPublished: false }
      if (released.graph.nodes[0].config.githubIssueTask)
        flow.githubIssueIntake = { version: released.version, repository: 'acme/demo', triggerCount: 0, repositoryMismatch: false }
      return reply(flow)
    }
    if (url.pathname === `${root}/runs` && request.method() === 'POST') {
      const body = request.postDataJSON()
      attempts.push(body)
      if (body.expectedVersion !== released.version) return reply({ error: 'Sürüm değişti.' }, 409)
      rows.unshift({ ...summary, id: `new-run-${attempts.length}`, version: body.expectedVersion, taskTitle: body.input.title, status: 'succeeded' })
      return reply(rows[0], 201)
    }
    if (url.pathname === `${root}/runs`) return reply(rows)
    if (url.pathname.startsWith(`${root}/runs/`)) {
      const detail = details[url.pathname.split('/').at(-1)]
      if (detail) return reply(detail)
      const row = rows.find(item => url.pathname.endsWith(`/${item.id}`))
      return reply({ ...row, graph: manual, steps: {} })
    }
    if (url.pathname === '/api/action-catalog') return reply({ actions: [] })
    if (['/connections', '/integrations/resources', '/agent-profiles', '/triggers'].some(suffix => url.pathname === root + suffix)) return reply([])
    return reply({ error: `Unexpected fixture endpoint: ${request.method()} ${url.pathname}` }, 500)
  })

  const open = view => page.goto(new URL(`/?project=${project.id}&${view}`, base).href)
  const button = name => page.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog', { name: 'Görevi çalıştır' })
  const savedDraft = page.getByText('Yayımlanmamış kayıtlı taslak', { exact: true })

  try {
    await open(`flow=${id}`)
    await savedDraft.waitFor()
    await page.reload()
    await savedDraft.waitFor()
    await button('Yayımlanan v1 sürümünü çalıştır').click()
    await dialog.getByText(/Yayımlanan v1 sürümü/).waitFor()
    await dialog.getByLabel('Görev başlığı').fill('Mevcut sürümü dene')
    await dialog.getByText('Ek görev girdisi (JSON)', { exact: true }).click()
    await dialog.getByRole('textbox', { name: 'Ek görev girdisi (JSON)' }).fill('{"title":"Farklı başlık","send":true}')
    await button('Çalıştır').click()
    await page.getByRole('heading', { name: 'Mevcut sürümü dene' }).waitFor()
    assert.deepEqual(attempts.map(item => [item.expectedVersion, item.input.title, item.input.send]), [[1, 'Mevcut sürümü dene', true]])

    await open(`flow=${id}`)
    await button('Yayımla ve çalıştır').click()
    await page.getByText('Taslak başka bir oturumda değişti.').waitFor()
    assert.equal(await dialog.count(), 0)
    assert.equal(attempts.length, 1)

    rejectPublish = false
    await button('Yayımla ve çalıştır').click()
    await dialog.getByText(/Yayımlanan v2 sürümü/).waitFor()
    await dialog.getByLabel('Görev başlığı').fill('Yeni sürümü dene')
    released = { ...released, version: 3 }
    flow = { ...flow, publishedVersion: 3 }
    await button('Çalıştır').click()
    await dialog.getByText('Yayımlanan akış değişti.', { exact: false }).waitFor()
    assert.ok(await button('Çalıştır').isDisabled())
    assert.deepEqual(attempts.map(item => item.expectedVersion), [1, 2])
    await button('Pencereyi kapat').click()
    await page.reload()
    await page.getByText('Yayında · v3', { exact: true }).waitFor()
    assert.equal(await savedDraft.count(), 0)
    await button('Görevi çalıştır').waitFor()

    flow = { ...flow, graph: makeGraph('Yeni görev girdisi'), revision: flow.revision + 1, draftDiffersFromPublished: true }
    await page.reload()
    await button('Yayımla ve çalıştır').click()
    await dialog.getByText(/Yayımlanan v4 sürümü/).waitFor()
    await dialog.getByLabel('Görev başlığı').fill('Yeni sürümü çalıştır')
    await button('Çalıştır').click()
    await page.getByRole('heading', { name: 'Yeni sürümü çalıştır' }).waitFor()
    assert.deepEqual(attempts.map(item => item.expectedVersion), [1, 2, 4])

    flow = { ...flow, graph: issue, revision: flow.revision + 1, draftDiffersFromPublished: true }
    await open(`flow=${id}`)
    await button('Yayımlanan v4 sürümünü çalıştır').waitFor()
    await page.getByText(/Taslağı yayımladığınızda akış yeni GitHub görevleriyle başlar/).waitFor()
    await button('Yayımla ve tetikleyicileri aç').click()
    await page.waitForURL(url => url.searchParams.get('view') === 'triggers' && url.searchParams.get('flow') === id)
    assert.equal(await dialog.count(), 0)
    assert.equal(attempts.length, 3)

    await page.setViewportSize({ width: 390, height: 844 })
    await open('view=runs')
    const history = page.getByRole('list', { name: 'Çalıştırma geçmişi' })
    await history.getByText('Gerçek GitHub görevi', { exact: true }).waitFor()
    assert.equal(await history.getByRole('link', { name: /Çekme isteğini aç/ }).count(), 1)
    assert.equal(await history.getByRole('link', { name: 'Gerçek GitHub görevi · Çekme isteğini aç · #42' }).getAttribute('href'), 'https://github.com/acme/demo/pull/42')
    assert.equal(await history.getByText('Taslak çekme isteği açıldı', { exact: true }).count(), 1)
    assert.equal(await history.getByText('Adım onayı gerekiyor · Dağıtım onayı', { exact: true }).count(), 1)
    assert.equal(await history.getByText('Başarısız adım · Kabul testleri', { exact: true }).count(), 1)
    assert.equal(await history.getByText('Teslimat akışı', { exact: true }).count(), 1)
    const search = page.getByRole('searchbox', { name: 'Geçmişte ara' })
    const status = page.getByRole('combobox', { name: 'Çalıştırma durumu' })
    await search.fill('github #14')
    assert.equal(await history.getByRole('listitem').count(), 1)
    await status.selectOption('failed')
    await page.getByRole('heading', { name: 'Eşleşen çalıştırma yok' }).waitFor()
    await button('Filtreleri temizle').click()
    assert.equal(await search.inputValue(), '')
    assert.equal(await status.inputValue(), '')
    assert.equal(await history.getByRole('listitem').count(), rows.length)
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth))
    await history.getByRole('button', { name: /Gerçek GitHub görevi/ }).click()
    await page.getByRole('heading', { name: 'Gerçek GitHub görevi' }).waitFor()
    const result = page.getByRole('region', { name: 'Görev durumu ve teslimat' })
    await result.getByText('Taslak çekme isteği açıldı', { exact: true }).waitFor()
    assert.equal(await result.getByRole('link', { name: 'Çekme isteğini aç · #42' }).getAttribute('href'), 'https://github.com/acme/demo/pull/42')
    await open('view=runs&run=diff-run')
    await result.getByText('Kod farkı hazır').waitFor()
    assert.equal(await result.getByRole('link', { name: 'Kod farkı kanıtını aç' }).getAttribute('href'), '#run-step-deliver')
    await open('view=runs&run=approval-run')
    await result.getByRole('heading', { name: 'Onay bekliyor' }).waitFor()
    await result.getByText('Kod teslimatı', { exact: true }).waitFor()
    await result.getByText('Teslimat onay bekliyor').waitFor()
    assert.ok(await button('Onayla').isEnabled())
    const shot = async (name) => {
      for (const [width, height, suffix] of [[390, 844, '390'], [1260, 900, 'wide']]) {
        await page.setViewportSize({ width, height })
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), `${name} fits ${width}px`)
        if (process.env.DECISION_SHOTS) await page.getByRole('region', { name: 'Onay gerekiyor', exact: true }).screenshot({ path: `${process.env.DECISION_SHOTS}/decision2-${name}-${suffix}.png` })
      }
    }
    const cases = [
      ['plain-approval', 'Akış sonraki adıma geçer.', 'Çalıştırma iptal edilir.'],
      ['branching-approval', 'Akış onay yolundan devam eder.', 'Akış ret yolundan devam eder.'],
      ['delivery-approval', 'Çekme isteği açılır.', 'Çalıştırma iptal edilir.'],
      ['correction-approval', 'Düzeltilen sürüm kabul edilir ve akış devam eder.', 'Çalıştırma iptal edilir.'],
    ]
    for (const [id, approve, reject] of cases) {
      await open(`view=runs&run=${id}`)
      const decision = page.getByRole('region', { name: 'Onay gerekiyor', exact: true })
      await decision.getByText('Karar bekleyen adım:').waitFor()
      assert.equal(await decision.locator('.decision-consequence').allTextContents().then(items => items.join('|')), `${approve}|${reject}`, id)
      assert.equal(await decision.getByRole('button', { name: 'Onayla', exact: true }).getAttribute('aria-describedby') !== null, true)
      if (id === 'correction-approval') {
        await decision.getByText('Düzeltme turu 2 · Git sürümü', { exact: false }).waitFor()
        assert.equal(await decision.getByRole('list', { name: 'Kanıt özeti' }).count(), 0, 'No evidence, no link to the empty step')
      } else {
        const evidence = decision.getByRole('list', { name: 'Kanıt özeti' })
        await evidence.getByText('2 dosya değişti', { exact: true }).waitFor()
        await evidence.getByText('1 test geçti', { exact: true }).waitFor()
        assert.equal(await evidence.getByRole('link', { name: 'Görevi uygula kanıtlarını incele' }).getAttribute('href'), '#run-step-coder')
        assert.equal(await evidence.getByRole('link', { name: 'Bağımsız inceleme kanıtlarını incele' }).getAttribute('href'), '#run-step-review')
        await evidence.getByText('İnceleme: onaylandı', { exact: true }).waitFor()
        await decision.getByText('Giriş formuna parola doğrulaması eklendi.', { exact: false }).waitFor()
        assert.equal(await decision.getByText('Prepared the delivery', { exact: false }).count(), 0, 'Engine summary is not the agent proposal')
      }
      await shot(id)
      await page.setViewportSize({ width: 1260, height: 900 })
    }
    await open('view=runs&run=plain-approval')
    const decision = page.getByRole('region', { name: 'Onay gerekiyor', exact: true })
    await decision.getByText('Yayın için onaylıyor musunuz?', { exact: true }).waitFor()
    await decision.getByRole('button', { name: 'Tamamını göster', exact: true }).click()
    assert.equal(await decision.getByRole('button', { name: 'Daha az göster', exact: true }).getAttribute('aria-expanded'), 'true')
    await open('view=runs&run=prompt-coder-approval')
    const promptCard = page.getByRole('region', { name: 'Onay gerekiyor', exact: true })
    await promptCard.getByText('Karar bekleyen adım:').waitFor()
    assert.equal(await promptCard.getByText('codex implemented', { exact: false }).count(), 0, 'Runner summary is not the agent proposal')
    assert.equal(await promptCard.getByText('Ajanın önerisi', { exact: false }).count(), 0)
    await open('view=runs&run=approval-run')
    await page.getByRole('region', { name: 'Onay gerekiyor', exact: true }).getByText('Çekme isteği açılır.', { exact: true }).waitFor()
    await open('view=runs&run=azure-run')
    await result.getByText('Çekme isteği birleştirildi').waitFor()
    assert.equal(await result.getByRole('link', { name: 'Çekme isteğini aç · #73' }).getAttribute('href'), azureLink)
    await open('view=runs&run=provider-run')
    await result.getByRole('heading', { name: 'Sağlayıcı bekleniyor' }).waitFor()
    await result.getByText('Birleştirme denetimleri bekleniyor').waitFor()
    assert.equal(await result.getByRole('link', { name: 'Çekme isteğini aç · #73' }).getAttribute('href'), azureLink)
    await open('view=runs&run=blocked-run')
    await result.getByRole('heading', { name: 'Başarısız' }).waitFor()
    await result.getByText('Birleştirme engellendi', { exact: true }).waitFor({ timeout: 5000 })
    assert.equal(await result.getByRole('link', { name: 'Çekme isteğini aç · #47' }).getAttribute('href'), 'https://github.com/acme/demo/pull/47')
    for (const runId of ['foreign-run', 'unverified-run', 'blocked-no-url', 'blocked-malformed-url', 'blocked-foreign-url']) {
      await open(`view=runs&run=${runId}`)
      await result.getByText('Teslimat doğrulanamadı').waitFor()
      assert.equal(await page.getByRole('link', { name: /Çekme isteğini aç/ }).count(), 0)
    }
    console.log('PASS: saved/released choices, stale publication fence, GitHub intake routing, filtered run history, and verified PR, diff, approval, blocked merge, and provider results.')
  } finally {
    await page.close()
  }
}

module.exports = { launchRunOverviewSmoke }
