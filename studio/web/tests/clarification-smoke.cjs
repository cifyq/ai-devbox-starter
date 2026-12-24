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
  const runs = { 'waiting-run': waiting('waiting-run'), 'cancel-run': { ...waiting('cancel-run'), taskTitle: 'Başka görev' }, 'member-run': waiting('member-run'),
    'cannot-run': failed('cannot-run', 'coder_cannot_implement', { reason: 'Depoda erişilemeyen bir sistem gerekiyor.' }),
    'converted-run': withOutput(waiting('converted-run'), { clarification: converted, questionSource: 'cannot_implement', reason: 'Python kodu yok.' }),
    'reference-run': withOutput(failed('reference-run', 'coder_patch_rejected'), { referenceBranch: { id: 'branch-1', name: 'python-<b>src</b>', revision: 'abcdef1234567890' }, branchSearch: { status: 'unavailable', branches: 0, truncated: false } }),
    'format-run': failed('format-run', 'coder_format_invalid'), 'patch-run': failed('patch-run', 'coder_patch_rejected'),
    'invalid-run': failed('invalid-run', 'clarification_invalid') }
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
    await submit.click()
    await page.getByText('Soru değişti. Çalıştırmayı yenileyip güncel soruyu inceleyin.', { exact: true }).waitFor()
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
    console.log('PASS: clarification question, plain-text rendering, owner-only answers with stable request id, stale and error messages, history, overview label, and coder failure labels.')
  } finally {
    await page.close()
  }
}

module.exports = { clarificationSmoke }
