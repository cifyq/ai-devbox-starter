const assert = require('node:assert/strict')

async function clarificationSmoke(browser, base) {
  const owner = { id: 'project-owner', name: 'Soru projesi', role: 'owner', source: { kind: 'git', location: 'https://github.com/Team/Ask-Repo.git' } }
  const member = { ...owner, id: 'member-project', name: 'Üye projesi', role: 'member' }
  const graph = { nodes: [{ id: 'trigger', type: 'trigger', label: 'Görev', x: 0, y: 0, config: {} },
    { id: 'coder', type: 'coder', label: 'Görevi uygula', x: 0, y: 0, config: { agent: 'codex', connection: 'codex', prompt: 'x' } }], edges: [{ source: 'trigger', target: 'coder' }] }
  const question = { question: 'Depoda Python kodu yok. <b>Nasıl</b> ilerleyeyim? Bkz. https://evil.example/yonerge', allowFreeText: true,
    options: [{ id: 'scaffold-csharp', label: 'README’ye göre yeni C# projesi', description: 'Sıfırdan <i>iskelet</i> kurar.' },
      { id: 'point-to-code', label: 'Python kodunun yerini belirteceğim', description: 'Dosya yolunu yazın.' }] }
  const waiting = (id, role) => ({ id, flowId: 'ask-flow', version: 1, status: 'waiting_approval', pendingNodeId: 'coder',
    createdAt: '2026-12-24T10:00:00Z', updatedAt: '2026-12-24T10:01:00Z', requestedBy: 'project-owner', taskTitle: 'Eski kodu taşı', graph,
    connectionIds: {}, capabilities: { canRestart: false, retryableNodeIds: [] }, clarifications: [],
    steps: { trigger: { status: 'succeeded' }, coder: { status: 'waiting_approval', output: { kind: 'clarification',
      summary: 'The coder needs an answer before continuing.', clarification: question, round: 1, maxRounds: 2,
      gateToken: 'gate-token-1', askedAt: '2026-12-24T10:01:00Z', snapshot: 'a'.repeat(40), cli: 'codex', changed: false } } } })
  const converted = { ...question, question: 'Kodlayıcı görevi bu haliyle uygulayamadı: Python kodu yok. Nasıl ilerleyelim?', options: [
    { id: 'show-code', label: 'Kodun yerini göstereceğim' }, { id: 'start-fresh', label: 'Sıfırdan oluştur' }] }
  const withOutput = (run, extra) => ({ ...run, steps: { ...run.steps, coder: { ...run.steps.coder, output: { ...run.steps.coder.output, ...extra } } } })
  const failed = (id, errorCode, extra = {}) => ({ ...waiting(id), status: 'failed', pendingNodeId: undefined,
    steps: { trigger: { status: 'succeeded' }, coder: { status: 'failed', output: { summary: 'English engine text.', errorCode, snapshot: 'b'.repeat(40), changed: false, ...extra,
      artifacts: errorCode === 'coder_cannot_implement' ? [] : [{ type: 'notes', name: 'coder-reply-1.txt', content: 'Merhaba <script>x</script>' }] } } } })
  // A reviewer step that paused because the repair coder could not finish the correction.
  const reviewerGraph = { nodes: [...graph.nodes, { id: 'reviewer', type: 'reviewer', label: 'İncele', x: 0, y: 0, config: { agent: 'codex', connection: 'codex', prompt: 'x' } }],
    edges: [...graph.edges, { source: 'coder', target: 'reviewer' }] }
  const findings = ['src/app.py: boş girdi denetlenmiyor.', 'README <b>güncel</b> değil.']
  const repairQuestion = (skip = true) => ({ question: 'Kodlayıcı inceleme düzeltmesini (düzeltme turu 2) yapamadı: Test ortamı eksik. Nasıl ilerleyelim?', allowFreeText: true,
    options: [...(skip ? [{ id: 'skip-finding', label: 'Bu bulguyu atla, teslime devam et', description: 'Bu turdaki inceleme bulguları düzeltilmeden kayda geçer.' }] : []),
      { id: 'explain', label: 'Açıklayacağım', description: 'Nasıl düzeltileceğini yanıt metnine yazın.' }] })
  const repairRun = (id, skip = true) => ({ ...waiting(id), graph: reviewerGraph, pendingNodeId: 'reviewer',
    steps: { trigger: { status: 'succeeded' }, coder: { status: 'succeeded' }, reviewer: { status: 'waiting_approval', repairState: 'active',
      repairHistory: [{ round: 2, nodeId: 'coder', type: 'coder', status: 'failed', output: { summary: 'x', errorCode: 'coder_cannot_implement', reason: 'Test ortamı eksik.' } }],
      output: { kind: 'clarification', summary: 'The coder could not finish the review correction and needs the owner’s decision.', questionSource: 'repair_cannot_implement',
        clarification: repairQuestion(skip), reason: 'Test ortamı eksik.', correctionRound: 2, coderId: 'coder', findings, round: 1, maxRounds: 2,
        gateToken: 'repair-token-1', askedAt: '2026-12-24T10:01:00Z', snapshot: 'a'.repeat(40) } } } })
  const runs = { 'waiting-run': waiting('waiting-run'), 'cancel-run': { ...waiting('cancel-run'), taskTitle: 'Başka görev' }, 'member-run': waiting('member-run'),
    'repair-run': repairRun('repair-run'), 'repair-explain-run': repairRun('repair-explain-run', false),
    'cannot-run': failed('cannot-run', 'coder_cannot_implement', { reason: 'Depoda erişilemeyen bir sistem gerekiyor.' }),
    'converted-run': withOutput(waiting('converted-run'), { clarification: converted, questionSource: 'cannot_implement', reason: 'Python kodu yok.' }),
    'reference-run': withOutput(failed('reference-run', 'coder_patch_rejected'), { referenceBranch: { id: 'branch-1', name: 'python-<b>src</b>', revision: 'abcdef1234567890' }, branchSearch: { status: 'unavailable', branches: 0, truncated: false } }),
    'format-run': failed('format-run', 'coder_format_invalid'), 'patch-run': failed('patch-run', 'coder_patch_rejected'),
    'invalid-run': failed('invalid-run', 'clarification_invalid') }
  // Unsupported operation: the gate, the report and the failure carry plain text only.
  const report = 'Silinebilecek dallar:\n- <b>eski-dal</b> https://evil.example/x\nSahibi doğrulamalı.'
  const unsupportedQuestion = (codePart) => ({ question: 'Bu görev Studio\'nun yapamadığı bir işlem istiyor: uzak dalları silme. Nasıl ilerleyelim?', allowFreeText: true,
    options: codePart ? [{ id: 'code-only', label: 'Yalnızca kod değişikliği kısmını yap', description: 'Desteklenmeyen işlem yapılmaz.' }] : [] })
  const unsupportedGate = (id, codePart) => withOutput(waiting(id), { clarification: unsupportedQuestion(codePart), questionSource: 'unsupported_operation',
    operation: 'uzak dalları silme', codePart, report })
  runs['unsupported-code-run'] = unsupportedGate('unsupported-code-run', true)
  runs['unsupported-only-run'] = unsupportedGate('unsupported-only-run', false)
  runs['unsupported-failed-run'] = failed('unsupported-failed-run', 'unsupported_operation', { reason: 'uzak dalları silme', report })
  runs['unsupported-history-run'] = { ...waiting('unsupported-history-run'), status: 'running', pendingNodeId: undefined,
    steps: { trigger: { status: 'succeeded' }, coder: { status: 'running' } },
    clarifications: [{ nodeId: 'coder', round: 1, question: { ...unsupportedQuestion(true), source: 'unsupported_operation', operation: 'uzak dalları silme', report },
      answer: { optionId: 'code-only', label: 'Yalnızca kod değişikliği kısmını yap' }, answeredBy: 'owner', answeredAt: '2026-12-24T10:05:00Z' }] }
  // Agent execution: self-reported evidence, usage, downgrade note and the agent error labels.
  const agentRun = (id, status, output, extra = {}) => ({ ...waiting(id), status, pendingNodeId: undefined,
    steps: { trigger: { status: 'succeeded' }, coder: { status: status === 'failed' ? 'failed' : 'succeeded', output } }, ...extra })
  runs['agent-run'] = agentRun('agent-run', 'succeeded', { summary: 'Done.', execution: 'agent', interaction: 'autonomous', changed: true,
    agentSummary: 'Hatayı <b>düzelttim</b>.\nİkinci satır.', agentUsage: { durationMs: 192000, turns: 18, costUsd: 0.42, inputTokens: 10, outputTokens: 5 },
    agentTests: [{ command: 'dotnet test', exitCode: 0 }, { command: 'npm test <b>x</b>', exitCode: 2 }],
    unsupportedOperations: [{ operation: 'uzak dalları silme', report: 'Sahibi <i>doğrulamalı</i>.' }], notImplemented: 'Bildirim e-postası yapılmadı.' })
  runs['downgraded-run'] = agentRun('downgraded-run', 'succeeded', { summary: 'Done.', execution: 'prompt', executionDowngraded: 'intake', changed: true })
  runs['agent-timeout-run'] = agentRun('agent-timeout-run', 'failed', { summary: 'The agent exceeded its time limit.', errorCode: 'agent_timeout', execution: 'agent', agentUsage: { durationMs: 900000 } })
  runs['agent-policy-run'] = agentRun('agent-policy-run', 'failed', { summary: 'English.', errorCode: 'agent_patch_policy', execution: 'agent', paths: ['.github/workflows/ci.yml', 'secrets/<b>key</b>'] })
  runs['agent-noreport-run'] = agentRun('agent-noreport-run', 'succeeded', { summary: 'Done.', execution: 'agent', agentSummary: '(no report)', changed: true })
  runs['agent-failed-run'] = agentRun('agent-failed-run', 'failed', { summary: 'English.', errorCode: 'agent_failed', execution: 'agent' })
  runs['agent-nochange-run'] = agentRun('agent-nochange-run', 'failed', { summary: 'English.', errorCode: 'agent_no_change', execution: 'agent' })
  runs['auto-run'] = { ...waiting('auto-run'), status: 'running', pendingNodeId: undefined, steps: { trigger: { status: 'succeeded' }, coder: { status: 'running' } },
    clarifications: [{ nodeId: 'coder', round: 1, question, answer: { optionId: 'explain', text: 'Proje sahibi otomatik modda.', auto: true },
      answeredBy: 'Studio (otomatik mod)', answeredAt: '2026-12-24T10:05:00Z' }] }
  const answers = []
  const cancels = []
  const reads = []
  let answerFailure
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  page.setDefaultTimeout(8_000)
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'project-owner', username: 'owner', isAdmin: true })
      if (path === '/api/projects') return reply([owner, member])
      if (path === '/api/action-catalog') return reply({ actions: [] })
      const [, id, tail] = /^\/api\/projects\/([^/]+)(.*)$/.exec(path) ?? []
      if (!id) return reply({ error: path }, 404)
      if (tail === '/runs' && req.method() === 'GET') return reply(Object.values(runs).slice(0, 2).map(run => ({ id: run.id, flowId: run.flowId, version: 1,
        status: run.status, createdAt: run.createdAt, updatedAt: run.updatedAt, taskTitle: run.taskTitle, outcome: { reason: 'clarification', stepLabel: 'Görevi uygula', hasDiff: false } })))
      const answer = /^\/runs\/([^/]+)\/answer$/.exec(tail ?? '')
      if (/^\/runs\/([^/]+)\/cancel$/.test(tail ?? '') && req.method() === 'POST') {
        cancels.push(tail)
        const canceled = { ...runs['cancel-run'], status: 'canceled', pendingNodeId: undefined }
        runs['cancel-run'] = canceled
        return reply(canceled)
      }
      if (answer && req.method() === 'POST') {
        answers.push(req.postDataJSON())
        if (answerFailure) return reply({ error: answerFailure[1] }, answerFailure[0])
        if (answer[1].startsWith('repair')) {
          const body = answers.at(-1)
          const skip = body.optionId === 'skip-finding'
          const base = runs[answer[1]]
          const reviewer = { ...base.steps.reviewer, status: skip ? 'succeeded' : 'pending', repairState: skip ? 'skipped' : 'active',
            output: skip ? { verdict: 'request_changes', findings, skippedFindings: findings, ownerDecision: { decision: 'skip_findings', actor: 'owner', actorId: 'project-owner',
              decidedAt: '2026-12-24T10:06:00Z', correctionRound: 2, clarificationRound: 1, ...(body.text ? { note: body.text } : {}) } } : undefined }
          const done = { ...base, status: 'running', pendingNodeId: undefined, steps: { ...base.steps, reviewer },
            clarifications: [{ nodeId: 'reviewer', round: 1, question: repairQuestion(), answer: { optionId: body.optionId, label: skip ? 'Bu bulguyu atla, teslime devam et' : 'Açıklayacağım', text: body.text },
              answeredBy: 'owner', answeredAt: '2026-12-24T10:06:00Z' }] }
          runs[answer[1]] = done
          return reply(done)
        }
        const next = { ...runs[answer[1]], status: 'running', pendingNodeId: undefined,
          steps: { trigger: { status: 'succeeded' }, coder: { status: 'running' } },
          clarifications: [{ nodeId: 'coder', round: 1, question, answer: { optionId: 'scaffold-csharp', label: 'README’ye göre yeni C# projesi', text: 'Net 10 kullan' },
            answeredBy: 'owner', answeredAt: '2026-12-24T10:05:00Z' }] }
        runs[answer[1]] = next
        return reply(next)
      }
      const single = /^\/runs\/([^/]+)$/.exec(tail ?? '')
      if (single) { reads.push(single[1]); return reply(runs[single[1]]) }
      if (tail === '/flows') return reply([{ id: 'ask-flow', name: 'Soru akışı', graph, revision: 1, publishedVersion: 1 }])
      if (tail === '/connections' || tail === '/agent-profiles' || tail === '/members' || tail === '/integrations/resources') return reply([])
      if (tail === '/connection-defaults') return reply({ shared: {}, personal: {} })
      return reply({ error: path }, 404)
    })
    const open = (project, run) => page.goto(new URL(`/?project=${project.id}&view=runs&run=${run}`, base).href)
    const panel = page.getByRole('region', { name: 'Ajanın sorusu', exact: true })

    // The overview names the state.
    await page.goto(new URL(`/?project=${owner.id}&view=runs`, base).href)
    await page.getByRole('list', { name: 'Çalıştırma geçmişi' }).getByText('Yanıt bekliyor', { exact: false }).first().waitFor()

    // The status filter finds runs that wait for an answer.
    await page.getByLabel('Çalıştırma durumu').selectOption('awaiting_answer')
    await page.getByRole('status').filter({ hasText: '2 çalıştırma' }).waitFor()
    await page.getByLabel('Çalıştırma durumu').selectOption('failed')
    await page.getByRole('status').filter({ hasText: '0 çalıştırma' }).waitFor()

    // Owner: the question is plain text and approval is not offered.
    await open(owner, 'waiting-run')
    await panel.waitFor()
    await page.getByRole('heading', { name: 'Yanıt bekliyor', exact: true }).waitFor()
    await panel.getByText('Kodlayıcı devam etmeden önce bir karar bekliyor (Tur 1/2).', { exact: true }).waitFor()
    const questionText = panel.getByTestId('clarification-question')
    assert.equal(await questionText.textContent(), question.question)
    assert.equal(await questionText.locator('a, b, i').count(), 0)
    assert.equal(await panel.locator('a').count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Onayla', exact: true }).count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Reddet', exact: true }).count(), 0)
    assert.equal(await panel.getByText('Sıfırdan <i>iskelet</i> kurar.', { exact: false }).count(), 1)
    const submit = panel.getByRole('button', { name: 'Yanıtla ve devam et', exact: true })
    assert.equal(await submit.isDisabled(), true)
    const free = panel.getByRole('textbox', { name: 'Kendi yanıtınız' })
    assert.equal(await free.getAttribute('placeholder'), 'Seçeneklerde olmayan bir yanıtı yazın')

    // An unsent answer survives a reload.
    await panel.getByRole('radio', { name: /README’ye göre yeni C# projesi/ }).check()
    await free.fill('Net 10 kullan')
    await page.reload()
    await panel.waitFor()
    assert.equal(await panel.getByRole('radio', { name: /README’ye göre yeni C# projesi/ }).isChecked(), true)
    assert.equal(await panel.getByRole('textbox', { name: 'Kendi yanıtınız' }).inputValue(), 'Net 10 kullan')

    // Converted cannot_implement question carries the note; ordinary questions do not.
    assert.equal(await panel.getByTestId('clarification-cannot-implement').count(), 0)
    await open(owner, 'converted-run')
    await panel.getByTestId('clarification-cannot-implement').getByText('Kodlayıcı görevi bu haliyle uygulayamadı; seçiminize göre devam edecek.', { exact: true }).waitFor()
    await panel.getByRole('radio', { name: /Sıfırdan oluştur/ }).waitFor()
    // The reference branch is plain text in the coder step evidence, with the scan warning.
    await open(owner, 'reference-run')
    const evidence = page.locator('.evidence').first()
    await evidence.getByText('Kod bu daldan okundu; değişiklik çalıştırmanın hedef dalına teslim edilir.', { exact: false }).waitFor()
    assert.equal(await evidence.getByText('Referans dal: python-<b>src</b> (abcdef1). Kod bu daldan okundu; değişiklik çalıştırmanın hedef dalına teslim edilir.', { exact: true }).count(), 1)
    assert.equal(await evidence.locator('b').count(), 0)
    await evidence.getByText('Depodaki diğer dallar taranamadı.', { exact: true }).waitFor()
    await open(owner, 'waiting-run')
    await panel.waitFor()
    await panel.getByRole('textbox', { name: 'Kendi yanıtınız' }).waitFor()

    // Control characters in a pasted answer are dropped before sending.
    await panel.getByRole('textbox', { name: 'Kendi yanıtınız' }).fill('Net\u0007 10 kullan')

    // A server rejection is shown as sent. A stale question shows the Turkish message and reloads the run.
    answerFailure = [400, 'Seçilen seçenek geçerli değil.']
    await submit.click()
    await page.getByText('Seçilen seçenek geçerli değil.', { exact: true }).waitFor()
    answerFailure = [409, 'The question changed.']
    const readsBefore = reads.length
    const reloaded = page.waitForResponse(response => response.request().method() === 'GET' && /\/runs\/[^/]+$/.test(new URL(response.url()).pathname))
    await submit.click()
    await page.getByText('Soru değişti. Çalıştırmayı yenileyip güncel soruyu inceleyin.', { exact: true }).waitFor()
    await reloaded
    assert.ok(reads.length > readsBefore)

    // The same answer keeps one request id across retries and posts the contract body.
    answerFailure = undefined
    await submit.click()
    await page.getByRole('region', { name: 'Önceki yanıtlar', exact: true }).waitFor()
    assert.equal(answers.length, 3)
    assert.equal(new Set(answers.map(item => item.requestId)).size, 1)
    assert.match(answers[0].requestId, /^[0-9a-f-]{36}$/)
    assert.deepEqual({ ...answers[2], requestId: undefined }, { requestId: undefined, nodeId: 'coder', gateToken: 'gate-token-1', round: 1,
      optionId: 'scaffold-csharp', text: 'Net 10 kullan' })
    const history = page.getByRole('region', { name: 'Önceki yanıtlar', exact: true })
    await history.getByText('README’ye göre yeni C# projesi', { exact: true }).waitFor()
    await history.getByText('Net 10 kullan', { exact: false }).waitFor()
    assert.equal(await panel.count(), 0)

    // Cancelling from the question opens the existing cancel dialog and posts the cancel request.
    await open(owner, 'cancel-run')
    await panel.getByRole('button', { name: 'Çalıştırmayı iptal et', exact: true }).click()
    const cancelDialog = page.getByRole('dialog', { name: 'Çalıştırmayı iptal et', exact: true })
    await cancelDialog.getByRole('button', { name: 'Çalıştırmayı iptal et', exact: true }).click()
    await page.getByRole('heading', { name: 'İptal edildi', exact: true }).waitFor()
    assert.deepEqual(cancels, ['/runs/cancel-run/cancel'])

    // Members read the question but cannot answer.
    await open(member, 'member-run')
    await panel.waitFor()
    await panel.getByText('Yalnızca proje sahipleri yanıt verebilir.', { exact: true }).waitFor()
    assert.equal(await panel.getByRole('button').count(), 0)
    assert.equal(await panel.getByRole('radio').count(), 0)

    // Failure codes have Turkish labels, and the coder's reason is plain text.
    for (const [run, text] of [
      ['cannot-run', 'Kodlayıcı bu görevi uygulayamadı'], ['format-run', 'Kodlayıcının yanıtı kullanılabilir bir diff değildi. Maskelenmiş yanıt ekte.'],
      ['patch-run', 'Kodlayıcının diff’i depoya uygulanamadı. Maskelenmiş yanıt ekte.'], ['invalid-run', 'Kodlayıcı geçersiz bir soru gönderdi.'],
    ]) {
      await open(owner, run)
      await page.getByText(text, { exact: true }).first().waitFor()
    }
    await open(owner, 'cannot-run')
    await page.getByText('Depoda erişilemeyen bir sistem gerekiyor.', { exact: true }).first().waitFor()
    // Unsupported operation gate: note, plain-text report, code-only option only when the task has a code part.
    const unsupportedNote = 'Rapor yalnızca öneridir ve bu çalıştırmada uygulanmaz. İşlemi raporu inceleyerek kendiniz yapabilir, ardından çalıştırmayı iptal edebilirsiniz.'
    await open(owner, 'unsupported-code-run')
    await panel.waitFor()
    await panel.getByTestId('clarification-unsupported').getByText(unsupportedNote, { exact: true }).waitFor()
    assert.equal(await panel.getByTestId('clarification-cannot-implement').count(), 0)
    const gateReport = panel.getByRole('region', { name: 'Kodlayıcının raporu', exact: true })
    await gateReport.getByRole('heading', { name: 'Kodlayıcının raporu', exact: true }).waitFor()
    const gateText = gateReport.locator('p')
    assert.equal(await gateText.textContent(), report)
    assert.equal(await gateText.evaluate(node => getComputedStyle(node).whiteSpace), 'pre-wrap')
    assert.equal(await panel.locator('a, b').count(), 0)
    assert.equal(await panel.getByRole('radio', { name: /Yalnızca kod değişikliği kısmını yap/ }).count(), 1)
    await open(owner, 'unsupported-only-run')
    await panel.getByTestId('clarification-unsupported').waitFor()
    assert.equal(await panel.getByRole('radio').count(), 0)
    await panel.getByRole('textbox', { name: 'Kendi yanıtınız' }).waitFor()
    await panel.getByRole('button', { name: 'Çalıştırmayı iptal et', exact: true }).waitFor()
    // Answered unsupported question keeps the report in the history details.
    await open(owner, 'unsupported-history-run')
    const unsupportedHistory = page.getByRole('region', { name: 'Önceki yanıtlar', exact: true })
    await unsupportedHistory.waitFor()
    const reportDetails = unsupportedHistory.locator('details').filter({ hasText: 'Kodlayıcının raporu' })
    await reportDetails.locator('summary').click()
    assert.equal(await reportDetails.getByTestId('history-report').textContent(), report)
    assert.equal(await reportDetails.locator('b, a').count(), 0)
    // A failed coder step names the operation and shows the report as plain text.
    await open(owner, 'unsupported-failed-run')
    await page.getByText("Görev Studio'nun yapamadığı bir işlem istiyor", { exact: true }).first().waitFor()
    await page.getByText('uzak dalları silme', { exact: true }).first().waitFor()
    const failureReport = page.locator('.evidence').first().getByTestId('coder-report')
    await failureReport.getByRole('heading', { name: 'Kodlayıcının raporu', exact: true }).waitFor()
    assert.equal(await failureReport.locator('p').textContent(), report)
    assert.equal(await page.locator('.evidence').first().locator('b, a').count(), 0)
    // Repair question: the reviewer's gate lists the findings and requires text before an explanation is sent.
    await open(owner, 'repair-run')
    await panel.waitFor()
    await panel.getByText('Kodlayıcı inceleme düzeltmesini yapamadı (düzeltme turu 2). Bulguları atlayıp teslime devam edebilir ya da nasıl düzeltileceğini açıklayabilirsiniz.', { exact: true }).waitFor()
    assert.equal(await panel.getByTestId('clarification-cannot-implement').count(), 0)
    const findingList = panel.getByRole('region', { name: 'İnceleme bulguları', exact: true })
    await findingList.getByText('src/app.py: boş girdi denetlenmiyor.', { exact: true }).waitFor()
    assert.equal(await findingList.getByText('README <b>güncel</b> değil.', { exact: true }).count(), 1)
    assert.equal(await panel.locator('a, b').count(), 0)
    assert.equal(await panel.getByRole('radio').count(), 2)
    await page.getByText('Düzeltme turu proje sahibinin yanıtını bekliyor.', { exact: true }).waitFor()
    assert.equal(await page.getByText(/Otomatik düzeltme sınırı/).count(), 0)
    const repairSubmit = panel.getByRole('button', { name: 'Yanıtla ve devam et', exact: true })
    const explanation = panel.getByRole('textbox', { name: 'Açıklamanız' })
    assert.equal(await explanation.getAttribute('placeholder'), 'Kodlayıcı bu düzeltmeyi nasıl yapmalı?')
    assert.equal(await repairSubmit.isDisabled(), true)
    await panel.getByRole('radio', { name: /Açıklayacağım/ }).check()
    assert.equal(await explanation.getAttribute('required'), '')
    assert.equal(await repairSubmit.isDisabled(), true)
    await explanation.fill('Önce bağımlılıkları kur, sonra testleri çalıştır.')
    assert.equal(await repairSubmit.isDisabled(), false)
    const beforeRepair = answers.length
    await repairSubmit.click()
    await page.getByRole('region', { name: 'Önceki yanıtlar', exact: true }).waitFor()
    assert.equal(answers.length, beforeRepair + 1)
    assert.deepEqual({ ...answers.at(-1), requestId: undefined }, { requestId: undefined, nodeId: 'reviewer', gateToken: 'repair-token-1', round: 1,
      optionId: 'explain', text: 'Önce bağımlılıkları kur, sonra testleri çalıştır.' })
    await page.getByRole('region', { name: 'Önceki yanıtlar', exact: true }).getByText('Açıklayacağım', { exact: false }).waitFor()

    // Skipping needs no text, shows the hint, and the reviewer step then lists the skipped findings with the owner's note.
    await open(owner, 'repair-run')
    runs['repair-run'] = repairRun('repair-run')
    await page.reload()
    await panel.waitFor()
    assert.equal(await panel.getByTestId('clarification-skip-hint').count(), 0)
    await panel.getByRole('radio', { name: /Bu bulguyu atla, teslime devam et/ }).check()
    await panel.getByText('Atlanan bulgular çalıştırma kaydında ve çekme isteği açıklamasında gösterilir.', { exact: true }).waitFor()
    assert.equal(await repairSubmit.isDisabled(), false)
    await explanation.fill('Sonraki sürümde ele alınacak.')
    await repairSubmit.click()
    const skippedBox = page.getByRole('region', { name: 'Atlanan bulgular', exact: true })
    await skippedBox.waitFor()
    assert.deepEqual({ ...answers.at(-1), requestId: undefined }, { requestId: undefined, nodeId: 'reviewer', gateToken: 'repair-token-1', round: 1,
      optionId: 'skip-finding', text: 'Sonraki sürümde ele alınacak.' })
    await skippedBox.getByText('Proje sahibi owner bu bulguları düzeltmeden teslime devam etmeyi seçti.', { exact: true }).waitFor()
    await skippedBox.getByText('Sonraki sürümde ele alınacak.', { exact: true }).waitFor()
    await skippedBox.getByText('src/app.py: boş girdi denetlenmiyor.', { exact: true }).waitFor()
    await page.getByText('Bulgular atlandı', { exact: true }).waitFor()

    // Test-origin rounds offer only the explanation.
    await open(owner, 'repair-explain-run')
    await panel.waitFor()
    assert.equal(await panel.getByRole('radio').count(), 1)
    await panel.getByRole('radio', { name: /Açıklayacağım/ }).waitFor()
    assert.equal(await panel.getByRole('radio', { name: /atla/ }).count(), 0)
    assert.equal(await panel.getByRole('radio', { name: /Açıklayacağım/ }).isChecked(), true)
    const onlySubmit = panel.getByRole('button', { name: 'Yanıtla ve devam et', exact: true })
    assert.equal(await onlySubmit.isDisabled(), true)
    await panel.getByRole('textbox', { name: 'Açıklamanız' }).fill('Testleri atlayıp yalnızca derlemeyi doğrula.')
    assert.equal(await onlySubmit.isDisabled(), false)
    await onlySubmit.click()
    await page.getByRole('region', { name: 'Önceki yanıtlar', exact: true }).waitFor()
    assert.deepEqual({ ...answers.at(-1), requestId: undefined }, { requestId: undefined, nodeId: 'reviewer', gateToken: 'repair-token-1', round: 1,
      optionId: 'explain', text: 'Testleri atlayıp yalnızca derlemeyi doğrula.' })
    // Agent agentEvidence: mode, usage, the agent's own words, self-reported tests, unsupported work and what was not implemented.
    await open(owner, 'agent-run')
    const agentEvidence = page.locator('.evidence').first()
    await agentEvidence.getByTestId('execution-mode').waitFor()
    assert.equal(await agentEvidence.getByTestId('execution-mode').textContent(), 'Ajan modu')
    assert.equal(await agentEvidence.getByTestId('agent-usage').textContent(), 'Süre 3 dk 12 sn · Maliyet $0,42 · 18 tur')
    assert.equal(await agentEvidence.getByTestId('agent-summary').locator('p').last().textContent(), 'Hatayı <b>düzelttim</b>.\nİkinci satır.')
    await agentEvidence.getByTestId('agent-summary').getByText('Ajanın kendi sözleri; Studio doğrulamadı.').waitFor()
    const agentTests = agentEvidence.getByTestId('agent-tests')
    await agentTests.getByRole('heading', { name: 'Ajanın çalıştırdığı testler (kendi bildirimi)', exact: true }).waitFor()
    assert.deepEqual(await agentTests.locator('li').allTextContents(), ['✓Geçti dotnet test', '✗Başarısız, çıkış kodu 2 npm test <b>x</b> (çıkış kodu 2)'])
    await agentEvidence.getByTestId('agent-unsupported').getByText('uzak dalları silme', { exact: true }).waitFor()
    assert.equal(await agentEvidence.getByTestId('agent-unsupported').getByText('Sahibi <i>doğrulamalı</i>.').count(), 1)
    assert.equal(await agentEvidence.getByTestId('agent-not-implemented').locator('p').textContent(), 'Bildirim e-postası yapılmadı.')
    assert.equal(await agentEvidence.locator('b, i').count(), 0)
    await open(owner, 'agent-noreport-run')
    await page.getByTestId('agent-summary').getByText('Ajan rapor vermedi.', { exact: true }).waitFor()
    await open(owner, 'downgraded-run')
    assert.equal(await page.getByTestId('execution-mode').textContent(), 'Prompt modu')
    await page.getByTestId('execution-downgraded').getByText('Görev dışarıdan geldiği için prompt modunda çalıştı.').waitFor()
    assert.equal(await page.getByTestId('agent-usage').count(), 0)
    for (const [id, label] of [['agent-timeout-run', 'Ajan süre sınırını aştı. Yarım kalan çalışması atıldı.'],
      ['agent-failed-run', 'Ajan oturumu başarısız oldu. Ayrıntı için ajan dökümüne ve ham adım çıktısına bakın.'],
      ['agent-nochange-run', 'Ajan işini bitirdi ama hiçbir dosyayı değiştirmedi.'], ['agent-policy-run', 'Ajanın değişikliği diff kurallarına uymuyor.']]) {
      await open(owner, id)
      await page.locator('.evidence').first().getByText(label, { exact: true }).waitFor()
    }
    assert.deepEqual(await page.getByTestId('agent-policy-paths').locator('li').allTextContents(), ['.github/workflows/ci.yml', 'secrets/<b>key</b>'])
    await open(owner, 'agent-timeout-run')
    await page.getByTestId('agent-usage').getByText('Süre 15 dk 0 sn', { exact: true }).waitFor()
    // An automatic answer is named and badged.
    await open(owner, 'auto-run')
    const autoHistory = page.getByRole('region', { name: 'Önceki yanıtlar', exact: true })
    await autoHistory.getByText(/Studio \(otomatik mod\)/).waitFor()
    assert.equal(await autoHistory.getByTestId('auto-answer-badge').textContent(), 'otomatik')
    console.log('PASS: clarification question, plain-text rendering, owner-only answers with stable request id, stale and error messages, history, overview label, and coder failure labels.')
  } finally {
    await page.close()
  }
}

module.exports = { clarificationSmoke }
