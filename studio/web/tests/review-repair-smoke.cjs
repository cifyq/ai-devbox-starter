const assert = require('node:assert/strict')
const { readFile } = require('node:fs/promises')

async function reviewRepairSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  page.setDefaultTimeout(8_000)
  const user = { id: 'member', username: 'review-repair', isAdmin: true }
  const project = { id: 'repair-project', name: 'WeatherForecast', role: 'owner', source: { kind: 'empty', location: '' } }
  const connection = { id: 'codex', name: 'İş Codex’i', scope: 'project', provider: 'codex' }
  const graph = {
    nodes: [
      { id: 'coder', type: 'coder', label: 'API uygulaması', x: 0, y: 0, config: { agent: 'codex', connection: 'repair-codex' } },
      { id: 'test', type: 'test', label: 'API testi', x: 240, y: 0, config: { recipe: 'weatherforecast' } },
      { id: 'review', type: 'reviewer', label: 'Bağımsız inceleme', x: 480, y: 0, config: {} },
    ],
    edges: [{ source: 'coder', target: 'test' }, { source: 'test', target: 'review' }],
  }
  const flow = { id: 'weather', name: 'Hava tahmini', graph, revision: 1, publishedVersion: 1 }
  const runPath = `/api/projects/${project.id}/runs/review-run`
  const initialSnapshot = '3f7f6805c33a71e4f403babf02e999aa618e5c3c'
  const repairedSnapshot = 'd281f4aeaccefb45efe4c679b8be84dea398b953'
  const requestedChange = { verdict: 'request_changes', findings: ['POST yanıtına ait kanıtı kaydedin.'], snapshot: initialSnapshot }
  const reviewStep = (round, status, output) => ({ round, nodeId: 'review', type: 'reviewer', status, output })
  const originalReview = reviewStep(0, 'failed', requestedChange)
  const fixed = { round: 1, nodeId: 'coder', type: 'coder', status: 'succeeded', output: { summary: 'Güncel kod farkı hazır.', snapshot: repairedSnapshot } }
  const checks = [
    { method: 'GET', path: '/weatherforecast', status: 200, contentType: 'application/json' },
    { method: 'POST', path: '/weatherforecast', status: 405, allow: ['GET'] },
  ]
  const retest = { round: 1, nodeId: 'test', type: 'test', status: 'succeeded',
    output: { snapshot: repairedSnapshot, checks, artifacts: [{ type: 'http', name: 'weatherforecast-http.json', content: JSON.stringify(checks) }] } }
  const initialHistory = [
    { ...fixed, round: 0, output: { snapshot: initialSnapshot } },
    { ...retest, round: 0, output: { snapshot: initialSnapshot, checks: [checks[0], checks[0]] } },
    originalReview,
  ]
  const run = {
    id: 'review-run', status: 'running', flowId: flow.id, graph, version: 1, requestedBy: user.id, connectionIds: {},
    createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z',
    steps: {
      coder: { status: 'succeeded', output: { snapshot: initialSnapshot } },
      review: { status: 'failed', output: requestedChange, repairState: 'active', repairHistory: initialHistory },
    },
  }
  let resumed
  const browserErrors = []
  page.on('console', entry => { if (entry.type() === 'error') browserErrors.push(entry.text()) })
  try {
    await page.route('**/api/**', route => {
      const path = new URL(route.request().url()).pathname
      const reply = json => route.fulfill({ json })
      if (path === '/api/auth/me') return reply(user)
      if (path === '/api/projects') return reply([project])
      if (path.endsWith('/flows')) return reply([flow])
      if (path.endsWith('/connections')) return reply([connection])
      if (path === runPath) return reply(run)
      if (path === `${runPath}/resume`) {
        resumed = route.request().postDataJSON()
        run.status = 'succeeded'
        run.pendingNodeId = undefined
        run.steps.review = { status: 'succeeded', repairState: 'approved',
          repairHistory: [...initialHistory, fixed, retest, reviewStep(1, 'succeeded', { verdict: 'approve', snapshot: repairedSnapshot })] }
        return reply(run)
      }
      return reply([])
    })

    const runUrl = new URL(`/?project=${project.id}&view=runs&run=${run.id}`, base).href
    await page.goto(runUrl)
    const result = page.getByRole('region', { name: 'Görev durumu', exact: true })
    await result.getByRole('heading', { name: 'Düzeltiliyor', exact: true }).waitFor()
    assert.equal(await result.getByText('Düzeltme turu 1', { exact: true }).count(), 0)
    const history = page.getByRole('region', { name: 'Otomatik düzeltme geçmişi' })
    await history.getByText('Düzeltme sürüyor. Otomatik düzeltme sınırı 2 tur.', { exact: true }).waitFor()
    await history.getByText('POST yanıtına ait kanıtı kaydedin.', { exact: true }).waitFor()
    assert.equal(await page.locator('#run-step-review .step-content > header .status-badge').textContent(), 'Düzeltiliyor')
    assert.equal(await history.getByText('Başarısız', { exact: true }).count(), 1)

    run.status = 'waiting_connection'
    run.pendingNodeId = 'coder'
    run.steps.review.repairHistory = [...initialHistory,
      { round: 1, nodeId: 'coder', type: 'coder', status: 'waiting_connection', output: { aliases: ['repair-codex'] } }]
    await history.getByText('Düzeltme turu bağlantı bekliyor.').waitFor()
    await result.getByRole('heading', { name: 'Bağlantı bekliyor' }).waitFor()
    await result.getByText('Düzeltiliyor · Düzeltme turu 1', { exact: true }).waitFor()
    await result.getByText('API uygulaması', { exact: true }).waitFor()
    const resume = page.getByRole('button', { name: 'Çalıştırmayı sürdür' })
    assert.ok(await resume.isDisabled())
    await page.locator('.pending-panel').getByRole('combobox').selectOption(connection.id)
    await resume.click()
    assert.deepEqual(resumed, { connectionIds: { 'repair-codex': connection.id } })

    await history.getByText('İnceleyici son sürümü onayladı.').waitFor()
    await result.getByRole('heading', { name: 'Tamamlandı' }).waitFor()
    assert.equal(await result.getByRole('heading', { name: 'Teslimat' }).count(), 0)
    assert.deepEqual(await history.getByRole('heading', { level: 4 }).allTextContents(), ['İlk uygulama ve inceleme', 'Düzeltme turu 1'])
    assert.deepEqual(await history.getByRole('heading', { level: 5 }).allTextContents(), ['Kodlayıcı', 'Test', 'İnceleyici', 'Kodlayıcı', 'Test', 'İnceleyici'])
    const http = history.getByRole('list', { name: 'HTTP doğrulama sonuçları' }).last()
    assert.match(await http.getByRole('listitem').nth(0).innerText(), /GET \/weatherforecast\s+HTTP 200/)
    assert.match(await http.getByRole('listitem').nth(1).innerText(), /POST \/weatherforecast\s+HTTP 405\s+Allow GET/)
    await history.getByText('weatherforecast-http.json', { exact: true }).click()
    const [download] = await Promise.all([page.waitForEvent('download'), history.getByRole('button', { name: 'İndir' }).click()])
    assert.equal(download.suggestedFilename(), 'weatherforecast-http.json')
    assert.deepEqual(JSON.parse(await readFile(await download.path(), 'utf8')), checks)

    const projectHistory = [
      initialHistory[0],
      { ...initialHistory[1], status: 'failed', output: {
        summary: 'The project verification manifest is missing.', errorCode: 'invalid_verification', snapshot: initialSnapshot,
      } },
    ]
    run.status = 'running'
    run.steps.review = { status: 'pending', output: null, repairState: 'active', repairHistory: projectHistory }
    await page.reload()
    await history.getByRole('heading', { name: 'İlk uygulama ve test' }).waitFor()
    await history.getByText('Proje testleri çalıştırılamadı.', { exact: false }).waitFor()
    assert.equal(await history.getByRole('heading', { name: 'İnceleyici', exact: true }).count(), 0)
    assert.equal(await history.getByRole('region', { name: 'Kabul testi sonuçları' }).count(), 0)

    const assertion = {
      id: 'missing-route', criterion: 'Tanımsız rota 404 döndürür', path: 'tests/Acceptance.csproj', kind: 'dotnet-run',
      exitCode: 0, passed: false, detail: 'The verifier exited without running any tests.',
    }
    run.status = 'succeeded'
    run.steps.review = { status: 'succeeded', repairState: 'approved', repairHistory: [
      ...projectHistory, fixed, { ...retest, status: 'failed', output: { snapshot: repairedSnapshot, verification: [assertion] } },
      { ...fixed, round: 2 }, { ...retest, round: 2, output: { snapshot: repairedSnapshot, verification: [
        { ...assertion, passed: true, detail: 'GET /__verification_missing returned HTTP 404' },
      ] } },
      reviewStep(2, 'succeeded', { verdict: 'approve', snapshot: repairedSnapshot }),
    ] }
    await page.reload()
    const acceptance = history.getByRole('region', { name: 'Kabul testi sonuçları' })
    await acceptance.first().getByText('Tanımsız rota 404 döndürür', { exact: true }).waitFor()
    assert.match(await acceptance.first().innerText(), /Başarısız\s+tests\/Acceptance.csproj · Çıkış kodu 0/)
    assert.match(await acceptance.last().innerText(), /Tamamlandı\s+tests\/Acceptance.csproj · Çıkış kodu 0/)
    await acceptance.last().getByText('Test çıktısı', { exact: true }).click()
    await acceptance.last().getByText('GET /__verification_missing returned HTTP 404', { exact: true }).waitFor()

    // Non-blocking suggestions and the verification retry note are plain text, in an approved step and in the repair history.
    const suggestions = ['<b>Önbellek</b> süresini ayarlanabilir yapın.', 'Hata günlüğüne\nistek kimliğini ekleyin.']
    const retryError = 'Verification criterion must be nonempty text of at most 240 characters: check-1 has 251.'
    const suggestionNote = 'İnceleyici bunları onayı engellemeyen iyileştirme önerileri olarak kaydetti; kodlayıcıya gönderilmez.'
    run.status = 'succeeded'
    run.steps.coder = { status: 'succeeded', output: { snapshot: repairedSnapshot, verificationRetry: { error: retryError, fixed: true } } }
    run.steps.review = { status: 'succeeded', output: { verdict: 'approve', findings: [], suggestions, snapshot: repairedSnapshot } }
    await page.reload()
    const stepSuggestions = page.locator('#run-step-review').getByTestId('review-suggestions')
    await stepSuggestions.waitFor()
    assert.equal(await stepSuggestions.getByRole('heading', { name: 'Öneriler (engellemez)', exact: true }).count(), 1)
    await stepSuggestions.getByText(suggestionNote, { exact: true }).waitFor()
    const items = stepSuggestions.getByRole('listitem')
    assert.deepEqual(await items.allTextContents(), suggestions)
    assert.equal(await items.first().evaluate(node => getComputedStyle(node).whiteSpace), 'pre-wrap')
    assert.equal(await stepSuggestions.locator('b').count(), 0)
    const retryLine = page.locator('#run-step-coder').getByTestId('verification-retry')
    assert.equal(await retryLine.textContent(), `Kodlayıcının test tanımı test öncesinde reddedildi ve aynı adımda bir kez düzeltildi (düzeltme turu sayılmaz): ${retryError}`)
    run.steps.coder.output.verificationRetry.fixed = false
    await page.reload()
    assert.equal(await page.locator('#run-step-coder').getByTestId('verification-retry').textContent(),
      `Kodlayıcının test tanımı reddedildi; tek düzeltme denemesi de kullanılamadı. Ayrıntı test adımında: ${retryError}`)
    run.steps.review = { status: 'succeeded', repairState: 'approved', repairHistory: [
      { ...fixed, round: 0, output: { snapshot: initialSnapshot } }, reviewStep(0, 'succeeded', { verdict: 'approve', findings: [], suggestions, snapshot: initialSnapshot }) ] }
    await page.reload()
    const historySuggestions = history.getByTestId('review-suggestions')
    await historySuggestions.getByText(suggestionNote, { exact: true }).waitFor()
    assert.deepEqual(await historySuggestions.getByRole('listitem').allTextContents(), suggestions)
    run.steps.review.repairHistory[1].output.suggestions = []
    await page.reload()
    await history.getByText('İnceleyici son sürümü onayladı.').waitFor()
    assert.equal(await page.getByTestId('review-suggestions').count(), 0)

    // A reviewer that recorded environment limits shows them separately on the decision screen.
    const decisionGraph = { nodes: [graph.nodes[0], graph.nodes[2], { id: 'deliver', type: 'deliver', label: 'Kod teslimatı', x: 720, y: 0, config: { mode: 'approved-pr' } }],
      edges: [{ source: 'coder', target: 'review' }, { source: 'review', target: 'deliver' }] }
    const before = { graph: run.graph, status: run.status, steps: run.steps, pendingNodeId: run.pendingNodeId }
    Object.assign(run, { graph: decisionGraph, status: 'waiting_approval', pendingNodeId: 'deliver', steps: {
      coder: { status: 'succeeded', output: { snapshot: repairedSnapshot } },
      review: { status: 'succeeded', output: { verdict: 'approve', findings: [], snapshot: repairedSnapshot, environmentBlocked: ['Gerçek RabbitMQ yok.', 'Bulut kimlik bilgisi yok.'] } },
      deliver: { status: 'waiting_approval', output: { summary: 'Prepared the delivery.' } } } })
    await page.reload()
    await page.getByTestId('decision-environment-blocked').getByText('İnceleyici 2 maddeyi ortam kısıtı olarak işaretledi.', { exact: true }).waitFor()
    run.steps.review.output.environmentBlocked = []
    await page.reload()
    await page.getByRole('heading', { name: 'Onay gerekiyor' }).waitFor()
    assert.equal(await page.getByTestId('decision-environment-blocked').count(), 0)
    Object.assign(run, before)

    run.status = 'failed'
    const unresolved = { ...requestedChange, findings: ['İnceleme bulgusu devam ediyor.'], snapshot: repairedSnapshot }
    run.steps.review = { status: 'failed', output: unresolved, repairState: 'exhausted',
      repairHistory: [...initialHistory, fixed, retest, reviewStep(1, 'failed', unresolved),
        { ...fixed, round: 2 }, { ...retest, round: 2 }, reviewStep(2, 'failed', unresolved)] }
    await page.reload()
    await page.getByRole('heading', { name: 'Otomatik düzeltme sınırına ulaşıldı' }).waitFor()
    await result.getByRole('heading', { name: 'Başarısız' }).waitFor()
    assert.equal(await page.getByRole('link', { name: 'Düzeltme geçmişini incele' }).getAttribute('href'), '#run-step-review')
    assert.equal(await history.getByText('İnceleme bulgusu devam ediyor.', { exact: true }).count(), 2)

    const failedRetest = { ...retest, round: 2, status: 'failed', output: { summary: 'POST yanıtı sözleşmeyle uyuşmadı.' } }
    run.steps.review.repairHistory = [...initialHistory, fixed, retest, reviewStep(1, 'failed', unresolved),
      { ...fixed, round: 2 }, failedRetest]
    await page.reload()
    await page.getByText('Düzeltme turu 2 sırasında doğrulama başarısız oldu.', { exact: false }).waitFor()
    assert.equal(await history.getByRole('status').textContent(), 'Bu çalıştırmanın otomatik düzeltme sınırına ulaşıldı (2 tur).')
    const lastRound = history.locator('.repair-round').filter({ has: page.getByRole('heading', { name: 'Düzeltme turu 2' }) })
    await lastRound.getByText('POST yanıtı sözleşmeyle uyuşmadı.', { exact: true }).waitFor()
    assert.equal(await lastRound.getByRole('heading', { name: 'İnceleyici' }).count(), 0)

    const laterReview = { ...graph.nodes[2], id: 'later-review', label: 'Son inceleme' }
    run.graph = { nodes: [...graph.nodes, laterReview], edges: [...graph.edges, { source: 'review', target: laterReview.id }] }
    run.steps = {
      ...run.steps,
      review: { status: 'succeeded', repairState: 'approved',
        repairHistory: [...initialHistory, fixed, retest, reviewStep(1, 'failed', unresolved),
          { ...fixed, round: 2 }, { ...retest, round: 2 }, reviewStep(2, 'succeeded', { verdict: 'approve' })] },
      [laterReview.id]: { status: 'failed', repairState: 'exhausted', output: { verdict: 'request_changes', findings: ['Son inceleme yeni kanıt istedi.'] } },
    }
    await page.reload()
    const findingsLink = page.getByRole('link', { name: 'İnceleme bulgularını aç' })
    await findingsLink.click()
    assert.equal(new URL(page.url()).hash, '#run-step-later-review')
    await page.getByText('Son inceleme yeni kanıt istedi.', { exact: true }).waitFor()
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    assert.ok(!browserErrors.some(error => error.includes('same key')))
    console.log('PASS: automatic review status, connection resume, HTTP proof download, review and test exhaustion, and later review after both rounds.')
  } finally {
    await page.close()
  }
}

async function correctionRecoverySmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 360, height: 800 } })
  page.setDefaultTimeout(8_000)
  const user = { id: 'member', username: 'correction-recovery', isAdmin: true }
  const project = { id: 'correction-project', name: 'Düzeltme', role: 'owner', source: { kind: 'empty', location: '' } }
  const shared = { id: '815468bc-68e8-4e3a-8e62-510991295375', name: 'Claude proje bağlantısı', provider: 'claude', scope: 'project' }
  const personal = { id: '6c2896dd-7bb1-4406-949d-f631a2c38422', name: 'Kişisel Copilot', provider: 'copilot', scope: 'personal' }
  const current = { id: '35fc4ddb-2449-4801-bd42-0643fa8b471f', name: 'Mevcut Codex', provider: 'codex', scope: 'project' }
  const api = `/api/projects/${project.id}`
  const flowPath = `${api}/flows/weather`
  const runPath = `${api}/runs/correction-run`
  let flow = { id: 'weather', name: 'Hava tahmini', revision: 1, graph: {
    nodes: [
      { id: 'trigger', type: 'trigger', label: 'Görev', x: 0, y: 0, config: {} },
      { id: 'coder', type: 'coder', label: 'Uygulama', x: 200, y: 0, config: { agent: 'codex' } },
      { id: 'test', type: 'test', label: 'API testi', x: 400, y: 0, config: { recipe: 'weatherforecast' } },
      { id: 'review', type: 'reviewer', label: 'Bağımsız inceleme', x: 600, y: 0, config: {} },
    ],
    edges: [{ source: 'trigger', target: 'coder' }, { source: 'coder', target: 'test' }, { source: 'test', target: 'review' }],
  } }
  let published
  const drafts = []
  const run = { id: 'correction-run', flowId: flow.id, status: 'failed', requestedBy: user.id, version: 1,
    createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z', steps: {} }
  const coderFailure = { round: 1, nodeId: 'coder', type: 'coder', status: 'failed',
    output: { summary: 'Provide a bounded Git diff or an explicit evidence-only correction reason.' } }
  const reviewerFailure = { round: 0, nodeId: 'review', type: 'reviewer', status: 'failed',
    output: { verdict: 'request_changes', findings: ['API doğrulamasını ekleyin.'] } }
  const testFailure = { round: 1, nodeId: 'test', type: 'test', status: 'failed', output: { summary: 'API denetlenemedi.' } }
  function stopped(history, state = 'stopped') {
    const last = history.at(-1)
    run.status = 'failed'
    run.steps.review = { status: 'failed', repairState: state, repairHistory: history }
    run.capabilities = { canRestart: true, retryableNodeIds: [], correction: {
      ownerId: 'review', failedNodeId: last.nodeId, canRetryStep: true, canContinue: true, round: last.round,
      historyLength: history.length, canSwitchCoder: true, replacementConnectionIds: [shared.id, personal.id],
    } }
  }

  const recoveries = []
  const duplicates = []
  page.on('console', entry => { if (entry.text().includes('same key')) duplicates.push(entry.text()) })
  try {
    await page.route('**/api/**', route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (path === '/api/auth/me') return reply(user)
      if (path === '/api/projects') return reply([project])
      if (path === `${api}/connections`) return reply([shared, personal, current])
      if (path === `${api}/flows`) return reply([flow])
      if (path === flowPath) return reply(flow)
      if (path === `${flowPath}/draft`) {
        const { graph, revision } = request.postDataJSON()
        assert.equal(revision, flow.revision)
        drafts.push(graph)
        flow = { ...flow, graph, revision: revision + 1 }
        return reply(flow)
      }
      if (path === `${flowPath}/publish`) {
        assert.equal(request.postDataJSON().revision, flow.revision)
        published = { version: 1, graph: flow.graph, connectionIds: {} }
        flow = { ...flow, publishedVersion: published.version }
        return reply(flow)
      }
      if (path === `${flowPath}/published`) return reply(published)
      if (path === `${api}/runs`) return reply([{ ...run, outcome: { reason: run.capabilities.correctionAvailable ? 'correction' : 'failed', stepLabel: 'Bağımsız inceleme', hasDiff: false } }])
      if (path === runPath) return reply(run)
      if (path === `${runPath}/retry`) {
        recoveries.push(request.postDataJSON())
        if (recoveries.length === 1) return route.abort('failed')
        if (recoveries.length === 2) {
          stopped([reviewerFailure, coderFailure, { ...coderFailure, output: { errorCode: 'correction_format_invalid' } }, testFailure])
          return reply({ error: 'Stale history' }, 409)
        }
        run.status = 'queued'
        run.steps.review.repairState = 'active'
        if (run.steps.review.repairMode) run.steps.review.repairMode = recoveries.at(-1).mode === 'continue-correction-automatic' ? 'automatic' : 'manual'
        run.capabilities = { canRestart: false, retryableNodeIds: [] }
        return reply(run)
      }
      return reply([])
    })

    const editorUrl = new URL(`/?project=${project.id}&flow=${flow.id}`, base).href
    const chooseReviewer = () => page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption('review')
    const limit = page.getByRole('combobox', { name: 'Otomatik düzeltme turu sınırı' })
    const mode = page.getByRole('combobox', { name: 'Düzeltme modu' })
    const button = name => page.getByRole('button', { name, exact: true })
    await page.goto(editorUrl)
    await chooseReviewer()
    assert.equal(await limit.inputValue(), '2')
    assert.equal(await mode.inputValue(), 'automatic')
    assert.deepEqual(await limit.getByRole('option').allTextContents(), ['1', '2 (varsayılan)', '3', '4', '5', '6', '7', '8', '9', '10'])
    assert.ok(await button('Kaydet').isDisabled())
    await page.getByLabel('Adım adı', { exact: true }).fill('İnceleme')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    assert.ok(!Object.hasOwn(drafts[0], 'correctionMode'))
    assert.ok(!Object.hasOwn(drafts[0], 'correctionRoundLimit'))
    await page.getByLabel('Adım adı', { exact: true }).fill('Bağımsız inceleme')
    await mode.selectOption('manual')
    await limit.selectOption('5')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    await page.reload()
    await chooseReviewer()
    assert.equal(await limit.inputValue(), '5')
    assert.equal(await mode.inputValue(), 'manual')
    await button('Yayımla').click()
    await page.getByText('Akış yayımlandı.', { exact: true }).waitFor()
    assert.equal(published.graph.correctionRoundLimit, 5)
    assert.equal(published.graph.correctionMode, 'manual')
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)

    const runUrl = new URL(`/?project=${project.id}&view=runs&run=${run.id}`, base).href
    run.graph = published.graph
    stopped([reviewerFailure, coderFailure])
    const keepGoing = button('Düzeltmeye devam et')
    const retry = button('Başarısız adımı yeniden dene')
    const choices = page.getByRole('combobox', { name: 'Kodlayıcı bağlantısı (isteğe bağlı)' })
    await page.goto(runUrl)
    await button('Baştan çalıştır').waitFor()
    await keepGoing.waitFor()
    await retry.waitFor()
    const history = page.getByRole('region', { name: 'Otomatik düzeltme geçmişi' })
    await history.getByText('Düzeltme çıktısı geçersiz.', { exact: false }).waitFor()
    const result = page.getByRole('region', { name: 'Görev durumu', exact: true })
    await result.getByText('Düzeltme çıktısı geçersiz.', { exact: false }).waitFor()
    assert.equal(await result.getByText('Uygulama', { exact: true }).count(), 0)
    assert.equal(await page.getByRole('heading', { name: 'Çalıştırma tamamlanamadı' }).count(), 0)
    assert.deepEqual(await choices.getByRole('option').allTextContents(), ['Mevcut kodlayıcıyı kullan', `${shared.name} · Claude Code · Proje`, `${personal.name} · GitHub Copilot · Kişisel`])
    assert.equal(await choices.inputValue(), '')
    await choices.selectOption(personal.id)
    await retry.click()
    await page.getByRole('alert').getByText('Studio sunucusuna ulaşılamadı.', { exact: false }).waitFor()
    await retry.click()
    await page.getByRole('alert').getByText('Düzeltme işlemi uygulanamadı.', { exact: false }).waitFor()
    await page.getByText('Test · API testi', { exact: true }).waitFor()
    assert.deepEqual(recoveries[0], { nodeId: 'review', requestId: recoveries[0].requestId, mode: 'retry-correction-step', historyLength: 2, connectionId: personal.id })
    assert.match(recoveries[0].requestId, /^[0-9a-f-]{36}$/)
    assert.deepEqual(recoveries[1], recoveries[0])
    assert.equal(await history.getByText('Düzeltme çıktısı geçersiz.', { exact: false }).count(), 2)
    assert.deepEqual(duplicates, [])

    run.requestedBy = 'other-user'
    await page.reload()
    await choices.waitFor()
    assert.deepEqual(await choices.getByRole('option').allTextContents(), ['Mevcut kodlayıcıyı kullan', `${shared.name} · Claude Code · Proje`])
    await choices.selectOption(shared.id)
    await retry.click()
    await page.getByRole('heading', { name: 'Düzeltiliyor', exact: true }).waitFor()
    assert.deepEqual(recoveries[2], { nodeId: 'review', requestId: recoveries[2].requestId, mode: 'retry-correction-step', historyLength: 4 })
    assert.notEqual(recoveries[2].requestId, recoveries[0].requestId)
    assert.equal(await history.getByRole('status').innerText(), 'Düzeltme sürüyor. Otomatik düzeltme sınırı 5 tur.')
    assert.equal(await page.getByText('Düzeltme kaydı · Bağımsız inceleme', { exact: true }).count(), 1)
    assert.equal(await keepGoing.count(), 0)

    stopped([reviewerFailure, { ...reviewerFailure, round: 5 }], 'exhausted')
    run.capabilities.correction.canRetryStep = false
    await page.reload()
    await history.getByRole('status').getByText('Bu çalıştırmanın otomatik düzeltme sınırına ulaşıldı (5 tur).', { exact: true }).waitFor()
    await page.getByText('İnceleyici · Bağımsız inceleme', { exact: true }).waitFor()
    assert.equal(await retry.count(), 0)
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    await choices.selectOption(shared.id)
    await keepGoing.click()
    await page.getByRole('heading', { name: 'Düzeltiliyor', exact: true }).waitFor()
    assert.deepEqual(recoveries[3], { nodeId: 'review', requestId: recoveries[3].requestId, mode: 'continue-correction', historyLength: 2, connectionId: shared.id })
    assert.equal(await page.getByText('Düzeltme turu 6', { exact: true }).count(), 0)
    assert.deepEqual(duplicates, [])
    // A manual flow stops before the first coder repair for either an initial test or review failure.
    const auto = button('Otomatik devam et')
    const manualHistory = page.getByRole('region', { name: 'Düzeltme geçmişi', exact: true })
    function awaiting(history, nextRound, canContinueAutomatically = true) {
      stopped(history, 'awaiting_confirmation')
      run.steps.review.repairMode = 'manual'
      Object.assign(run.capabilities.correction, { nextRound, canContinueAutomatically, canRetryStep: false })
      run.capabilities.correctionAvailable = true
    }
    awaiting([{ ...testFailure, round: 0 }], 1)
    run.requestedBy = user.id
    await page.reload()
    await result.getByRole('heading', { name: 'Düzeltme bekliyor', exact: true }).waitFor()
    await manualHistory.getByRole('heading', { name: 'İlk uygulama ve test' }).waitFor()
    await result.getByText('Test · API testi', { exact: true }).waitFor()
    assert.equal(await result.getByText('en fazla 5 düzeltme turu daha çalışır.', { exact: false }).count(), 1)
    assert.equal(await retry.count(), 0)
    assert.equal(await page.getByRole('heading', { name: 'Çalıştırma tamamlanamadı' }).count(), 0)
    await keepGoing.click()
    await manualHistory.getByText('Manuel olarak başlatılan düzeltme turu sürüyor.', { exact: true }).waitFor()
    assert.equal(recoveries[4].mode, 'continue-correction')
    assert.equal(recoveries[4].historyLength, 1)

    awaiting([reviewerFailure, { ...reviewerFailure, round: 1 }], 2)
    await page.reload()
    await result.getByRole('heading', { name: 'Düzeltme bekliyor', exact: true }).waitFor()
    await result.getByText('en fazla 4 düzeltme turu daha çalışır.', { exact: false }).waitFor()
    await choices.selectOption(shared.id)
    await auto.click()
    await history.getByText('Düzeltme sürüyor. Otomatik düzeltme sınırı 5 tur.', { exact: true }).waitFor()
    assert.deepEqual(recoveries[5], { nodeId: 'review', requestId: recoveries[5].requestId, mode: 'continue-correction-automatic', historyLength: 2, connectionId: shared.id })

    awaiting([reviewerFailure, { ...reviewerFailure, round: 5 }], 6, false)
    await page.reload()
    await keepGoing.waitFor()
    assert.equal(await auto.count(), 0)
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)

    // An unattempted delivery is waiting for correction; an existing successful delivery remains visible.
    run.graph = { ...published.graph, nodes: [...published.graph.nodes,
      { id: 'deliver', type: 'deliver', label: 'Teslim et', x: 800, y: 0, config: {} }],
      edges: [...published.graph.edges, { source: 'review', target: 'deliver' }] }
    await page.reload()
    const delivery = page.getByRole('region', { name: 'Görev durumu ve teslimat' })
    await delivery.getByText('Düzeltme ve inceleme bekleniyor', { exact: true }).waitFor()
    run.steps.deliver = { status: 'succeeded', output: { artifacts: [{ type: 'diff', name: 'studio.patch', content: 'diff --git a b' }] } }
    await page.reload()
    await delivery.getByText('Kod farkı hazır', { exact: true }).waitFor()
    delete run.steps.deliver

    // A recorded pause can outlive recoverability; the viewer-safe flag controls the current state.
    run.capabilities = { canRestart: true, retryableNodeIds: [], correctionAvailable: false }
    await page.reload()
    await delivery.getByRole('heading', { name: 'Başarısız', exact: true }).waitFor()
    await delivery.getByText('Yeni bir düzeltme turu başlatılamıyor.', { exact: true }).waitFor()
    await delivery.getByText('Teslimat doğrulanamadı', { exact: true }).waitFor()
    await manualHistory.getByText('Düzeltme turu durdu.', { exact: true }).waitFor()
    assert.equal(await page.locator('#run-step-review .step-content > header .status-badge').textContent(), 'Başarısız')
    assert.equal(await delivery.getByText('Mevcut kod ve kanıtlar saklandı.', { exact: true }).count(), 0)
    assert.equal(await delivery.getByText('Bu çalıştırmayı başlatan kullanıcı veya proje sahibi', { exact: false }).count(), 0)
    assert.equal(await keepGoing.count(), 0)
    assert.equal(await auto.count(), 0)

    // Non-acting viewers can see a valid pause without being offered mutation actions.
    project.role = 'member'
    run.requestedBy = 'other-user'
    run.capabilities = { canRestart: false, retryableNodeIds: [], correctionAvailable: true }
    await page.reload()
    await delivery.getByRole('heading', { name: 'Düzeltme bekliyor', exact: true }).waitFor()
    await delivery.getByText('Bu çalıştırmayı başlatan kullanıcı veya proje sahibi', { exact: false }).waitFor()
    await delivery.getByText('Düzeltme ve inceleme bekleniyor', { exact: true }).waitFor()
    assert.equal(await keepGoing.count(), 0)
    run.capabilities.correctionAvailable = false
    await page.reload()
    await delivery.getByRole('heading', { name: 'Başarısız', exact: true }).waitFor()
    await manualHistory.getByText('Düzeltme turu durdu.', { exact: true }).waitFor()
    assert.equal(await delivery.getByText('Bu çalıştırmayı başlatan kullanıcı veya proje sahibi', { exact: false }).count(), 0)
    project.role = 'owner'
    run.requestedBy = user.id
    run.graph = { ...published.graph, correctionRoundLimit: 2 }

    stopped([reviewerFailure, { ...reviewerFailure, round: 10 }], 'exhausted')
    run.steps.review.repairMode = 'manual'
    run.error = 'The run has used its review correction limit of 10 rounds. Review the remaining findings and test results.'
    run.capabilities = { canRestart: true, retryableNodeIds: [] }
    await page.reload()
    await page.getByRole('heading', { name: 'Toplam düzeltme sınırına ulaşıldı' }).waitFor()
    await manualHistory.getByText('Bu çalıştırmanın toplam düzeltme sınırına ulaşıldı (10 tur).').waitFor()
    assert.equal(await auto.count(), 0)
    assert.equal(await keepGoing.count(), 0)

    // The tenth round exhausted the total budget, but its failed step may still be retried.
    stopped([reviewerFailure, { ...reviewerFailure, round: 10 }], 'exhausted')
    run.steps.review.repairMode = 'manual'
    Object.assign(run.capabilities.correction, { canContinue: false, canContinueAutomatically: false, nextRound: 11 })
    await page.reload()
    await retry.waitFor()
    await result.getByText('Toplam düzeltme sınırına ulaşıldı (10 tur).', { exact: true }).waitFor()
    await manualHistory.getByText('Bu çalıştırmanın toplam düzeltme sınırına ulaşıldı (10 tur).', { exact: true }).waitFor()
    assert.equal(await result.getByText('Otomatik düzeltme sınırına ulaşıldı (2 tur).', { exact: true }).count(), 0)
    assert.equal(await auto.count(), 0)
    assert.equal(await keepGoing.count(), 0)

    // The manual pause also appears in the history list rather than as a failed run.
    awaiting([reviewerFailure], 1)
    delete run.error
    await page.goto(new URL(`/?project=${project.id}&view=runs`, base).href)
    await page.getByRole('list', { name: 'Çalıştırma geçmişi' }).getByText('Düzeltme bekliyor', { exact: true }).waitFor()
    await page.getByRole('combobox', { name: 'Çalıştırma durumu' }).selectOption('awaiting_confirmation')
    assert.equal(await page.getByRole('list', { name: 'Çalıştırma geçmişi' }).getByRole('listitem').count(), 1)
    run.capabilities = { canRestart: true, retryableNodeIds: [], correctionAvailable: false }
    await page.reload()
    await page.getByRole('list', { name: 'Çalıştırma geçmişi' }).getByText('Başarısız', { exact: true }).waitFor()
    assert.equal(await page.getByRole('list', { name: 'Çalıştırma geçmişi' }).getByText('Düzeltme bekliyor', { exact: true }).count(), 0)
    console.log('PASS: correction mode and limit save, reopen and publish, coder choice, idempotent step retry, conflict refresh, manual pause, automatic continuation, and history on a narrow screen.')
  } finally {
    await page.close()
  }
}

module.exports = { reviewRepairSmoke, correctionRecoverySmoke }
