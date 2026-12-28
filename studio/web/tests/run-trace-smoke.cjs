const assert = require('node:assert/strict')

// Step timing, run totals and the agent session trace. Fixtures follow .devbox-workflow/trace-design.md (2.1, 2.3, 2.4).
async function runTraceSmoke(browser, base) {
  const owner = { id: 'trace-project', name: 'İz projesi', role: 'owner', source: { kind: 'git', location: 'https://github.com/Team/Trace-Repo.git' } }
  const graph = { nodes: [{ id: 'trigger', type: 'trigger', label: 'Görev', x: 0, y: 0, config: {} },
    { id: 'coder', type: 'coder', label: 'Görevi uygula', x: 0, y: 0, config: { agent: 'codex', connection: 'codex', prompt: 'x' } },
    { id: 'reviewer', type: 'reviewer', label: 'İncele', x: 0, y: 0, config: { agent: 'codex', connection: 'codex', prompt: 'x' } }],
  edges: [{ source: 'trigger', target: 'coder' }, { source: 'coder', target: 'reviewer' }] }
  const created = '2026-12-28T06:50:00Z'
  const base1 = { flowId: 'trace-flow', version: 1, createdAt: created, updatedAt: '2026-12-28T06:52:00Z', requestedBy: 'trace-user', taskTitle: 'İz görevi', graph,
    connectionIds: {}, capabilities: { canRestart: false, retryableNodeIds: [] }, clarifications: [] }
  const span = (node, from, to, status = 'succeeded', extra = {}) => ({ node, kind: 'step', startedAt: `2026-12-28T${from}Z`, ...(to ? { finishedAt: `2026-12-28T${to}Z` } : {}), status, ...extra })
  const run = (id, status, steps, extra = {}) => ({ ...base1, id, status, steps: { trigger: { status: 'succeeded' }, ...steps }, ...extra })
  const event = (seq, t, kind, severity, rest = {}) => ({ seq, t, kind, severity, ...rest })

  // The live codex failure: three exec calls the host refused, a warning, messages and one turn with tokens.
  const codex = { version: 1, cli: 'codex', model: 'gpt-5-codex', durationMs: 62000,
    totals: { turns: 1, inputTokens: 30695, cachedInputTokens: 100, outputTokens: 323, reasoningTokens: 50, costUsd: null, commands: 2, failedCommands: 1,
      filesChanged: 0, errors: 5, warnings: 1, events: 130 },
    events: [
      event(0, 0, 'error', 'warning', { text: 'Under-development features enabled: code_mode', source: 'cli' }),
      event(1, 300, 'message', 'info', { text: 'Depoyu inceliyorum.', phase: 'commentary' }),
      event(2, 900, 'tool', 'error', { name: 'exec', status: 'failed', error: 'code-mode host is disabled' }),
      event(3, 1100, 'tool', 'error', { name: 'exec', status: 'failed', error: 'code-mode host is disabled' }),
      event(4, 1300, 'tool', 'error', { name: 'exec', status: 'failed', error: 'code-mode host is disabled' }),
      event(5, 1400, 'log', 'error', { level: 'error', target: 'codex_core::tools::router', text: 'error=code-mode host is disabled', repeat: 3 }),
      event(6, 1500, 'gap', 'info', { omitted: 120 }),
      event(7, 12000, 'command', 'error', { command: 'npm test', exitCode: 2, status: 'failed', durationMs: 4200, output: 'FAIL src/a.test.ts\n  expected 1 got 2' }),
      event(8, 17000, 'command', 'info', { command: 'git status', exitCode: 0, status: 'completed', durationMs: 90 }),
      event(9, 18000, 'file', 'info', { action: 'read', paths: ['src/a.ts', 'src/b.ts'] }),
      event(10, 61000, 'message', 'info', { text: 'Uygulayamadım.', phase: 'final_answer' }),
      event(11, 62000, 'turn', 'info', { index: 1, status: 'completed', inputTokens: 30695, cachedInputTokens: 100, outputTokens: 323, reasoningTokens: 50, durationMs: 62000 }),
    ], truncated: { events: 120 } }
  const claude = { version: 1, cli: 'claude', model: 'claude-sonnet', durationMs: 5000,
    totals: { turns: 1, inputTokens: 900, cachedInputTokens: 0, outputTokens: 50, reasoningTokens: 0, costUsd: 0.42, commands: 0, failedCommands: 0, filesChanged: 1, errors: 1, warnings: 0, events: 3 },
    events: [event(0, 0, 'reasoning', 'info', { text: 'Önce dosyayı okuyayım.' }), event(1, 1000, 'file', 'info', { action: 'update', paths: ['src/app.ts'] }),
      event(2, 5000, 'error', 'error', { text: 'error_max_budget_usd', source: 'cli' })] }
  const long = 'x'.repeat(1000)
  const hostile = { version: 1, cli: 'codex', durationMs: 1,
    totals: { turns: 0, inputTokens: 0, outputTokens: 0, costUsd: null, commands: 1, failedCommands: 1, errors: 1, warnings: 0, events: 3 },
    events: [event(0, 0, 'message', 'info', { text: '<img src=x onerror=alert(1)> javascript:alert(1) https://evil.example/x [link](https://evil.example)' }),
      event(1, 10, 'command', 'error', { command: long, exitCode: 1, status: 'failed', output: '\u001b[31mkırmızı\u001b[0m <script>x</script> ' + long }),
      event(2, 20, 'error', 'error', { text: '\u001b[1mkalın\u001b[0m', source: 'tool' })] }
  const clean = (value) => JSON.parse(JSON.stringify(value))
  const runs = {
    'trace-run': run('trace-run', 'failed', { coder: { status: 'failed', output: { summary: 'English.', errorCode: 'agent_failed', execution: 'agent', agentTrace: codex } } }, {
      stepSpans: [span('trigger', '06:50:00', '06:50:01'), span('coder', '06:50:01', '06:50:21', 'failed'), span('coder', '06:50:30', '06:51:15', 'failed')] }),
    'claude-run': run('claude-run', 'failed', { coder: { status: 'failed', output: { summary: 'English.', errorCode: 'agent_failed', execution: 'agent', agentTrace: claude } } }),
    'hostile-run': run('hostile-run', 'failed', { coder: { status: 'failed', output: { summary: 'English.', errorCode: 'agent_failed', execution: 'agent', agentTrace: hostile } } }),
    'malformed-run': run('malformed-run', 'failed', {
      coder: { status: 'failed', output: { summary: 'English.', agentTrace: { version: 1, cli: 7, totals: 'x', events: [null, 4, 'x', { kind: 'nope' }, { kind: 'command', command: 5, exitCode: 'a', severity: 'loud', t: 'later' }, { kind: 'turn', index: {}, inputTokens: 'many' }] } } },
      reviewer: { status: 'failed', output: { summary: 'English.', agentTrace: 'bozuk' } } },
    { stepSpans: [null, 5, 'x', { node: 1 }, { node: 'coder', startedAt: 'dün' }, { node: 'coder', startedAt: created, finishedAt: 'yarın' }] }),
    'array-run': run('array-run', 'failed', { coder: { status: 'failed', output: { summary: 'English.', agentTrace: { events: {} } } } }, { stepSpans: { node: 'coder' } }),
    'old-run': run('old-run', 'succeeded', { coder: { status: 'succeeded', output: { summary: 'Done.', execution: 'agent', agentUsage: { durationMs: 192000 } } } }),
    'running-run': run('running-run', 'running', { coder: { status: 'running' } }, { createdAt: new Date(Date.now() - 605_000).toISOString(),
      stepSpans: [{ node: 'coder', kind: 'step', startedAt: new Date(Date.now() - 900_000).toISOString(), status: 'interrupted' }, { node: 'trigger', kind: 'step', startedAt: new Date(Date.now() - 605_000).toISOString(), finishedAt: new Date(Date.now() - 604_000).toISOString(), status: 'succeeded' },
        { node: 'coder', kind: 'step', startedAt: new Date(Date.now() - 600_000).toISOString(), status: 'unknown' }] }),
    'unclosed-run': run('unclosed-run', 'failed', { coder: { status: 'failed', output: { summary: 'English.' } } }, {
      stepSpans: [span('trigger', '06:50:00', '06:50:01'), span('coder', '06:50:01', undefined, 'interrupted')] }),
    'usage-run': run('usage-run', 'succeeded', { coder: { status: 'succeeded', output: { summary: 'Done.', execution: 'prompt',
      modelUsage: { calls: 3, durationMs: 45000, inputTokens: 12300, outputTokens: 800, costUsd: 0.12 } } },
    reviewer: { status: 'succeeded', output: { summary: 'ok', modelUsage: { calls: 1, durationMs: 1000 } } } }),
    'repair-run': run('repair-run', 'succeeded', { coder: { status: 'succeeded' }, reviewer: { status: 'succeeded', repairState: 'approved',
      repairHistory: [{ round: 1, nodeId: 'coder', type: 'coder', status: 'succeeded', output: { summary: 'x' } },
        { round: 1, nodeId: 'reviewer', type: 'reviewer', status: 'succeeded', output: { summary: 'y' } }], output: { verdict: 'approve' } } }, {
      stepSpans: [span('trigger', '06:50:00', '06:50:01'), span('coder', '06:50:01', '06:50:11'), span('reviewer', '06:50:11', '06:50:20'),
        span('coder', '06:50:20', '06:50:50', 'succeeded', { kind: 'correction', round: 1 }), span('reviewer', '06:50:50', '06:51:20', 'succeeded', { kind: 'correction', round: 1 })] }),
  }
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 }, colorScheme: 'light' })
  page.setDefaultTimeout(8_000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const wire = async target => target.route('**/api/**', route => {
    const path = new URL(route.request().url()).pathname
    const reply = (json, status = 200) => route.fulfill({ status, json })
    if (path === '/api/auth/me') return reply({ id: 'trace-user', username: 'owner', isAdmin: true })
    if (path === '/api/projects') return reply([owner])
    if (path === '/api/action-catalog') return reply({ actions: [] })
    const [, , tail] = /^\/api\/projects\/([^/]+)(.*)$/.exec(path) ?? []
    const single = /^\/runs\/([^/]+)$/.exec(tail ?? '')
    if (single && runs[single[1]]) return reply(runs[single[1]])
    if (tail === '/flows') return reply([{ id: 'trace-flow', name: 'İz akışı', graph, revision: 1, publishedVersion: 1 }])
    if (tail === '/connections' || tail === '/agent-profiles' || tail === '/members' || tail === '/integrations/resources') return reply([])
    if (tail === '/connection-defaults') return reply({ shared: {}, personal: {} })
    return reply({ error: path }, 404)
  })
  const open = (target, id) => target.goto(new URL(`/?project=${owner.id}&view=runs&run=${id}`, base).href)
  const step = (target, id) => target.locator(`#run-step-${id}`)
  const overflow = target => target.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  try {
    await wire(page)

    // AC-TR-WEB-1: totals, step durations and attempts.
    await open(page, 'trace-run')
    await page.getByTestId('run-total').waitFor()
    assert.equal(await page.getByTestId('run-total').textContent(), '1 dk 15 sn')
    assert.equal(await page.getByTestId('run-work').textContent(), '1 dk 6 sn')
    assert.equal(await step(page, 'coder').locator('.step-duration').textContent(), '1 dk 5 sn · 2 deneme')
    assert.equal(await step(page, 'coder').locator('.step-duration').getAttribute('datetime'), 'PT65S')
    assert.equal(await step(page, 'trigger').locator('.step-duration').textContent(), '1 sn')

    // AC-TR-WEB-3: summary, error badge, closed by default, filter, collapsible command output, severity text.
    const trace = page.getByTestId('agent-trace')
    assert.equal(await trace.evaluate(node => node.open), false)
    const summary = await trace.locator('> summary').textContent()
    assert.match(summary, /^Ajan oturumu · 130 olay · 2 komut · 5 hata · 30\.695 giriş \/ 323 çıkış token\s*Hata$/)
    await trace.getByTestId('agent-trace-error').waitFor()
    await trace.locator('> summary').click()
    await trace.getByText('Kayıt sınırlar nedeniyle kısaltıldı.').waitFor()
    const list = trace.getByRole('list', { name: 'Ajan oturumu olayları' })
    assert.equal(await list.locator('> li').count(), 12)
    assert.equal(await list.getByText('code-mode host is disabled').count(), 4)
    assert.equal(await list.getByText('× 3').count(), 1)
    await list.getByText('120 olay gösterilmiyor').waitFor()
    for (const label of ['Tur 1', 'Ajan mesajı', 'Komut', 'Araç', 'Dosya okundu']) assert.ok(await list.getByText(label, { exact: true }).count() > 0, label)
    assert.deepEqual(await list.locator('li[data-kind="turn"] .trace-meta').allTextContents(), ['30.695 giriş / 323 çıkış token', '50 akıl yürütme token', '1 dk 2 sn'])
    assert.equal(await list.locator('li[data-kind="turn"] .trace-offset').textContent(), '+1:02')
    assert.equal(await list.locator('li[data-severity="error"] .sr-only').first().textContent(), 'Hata: ')
    assert.equal(await list.locator('li[data-severity="warning"] .sr-only').textContent(), 'Uyarı: ')
    assert.equal(await list.locator('li[data-severity="warning"] .trace-label').textContent(), 'Uyarı')
    assert.equal(await list.locator('li[data-severity="error"][data-kind="tool"] .trace-label').first().textContent(), 'Araç')
    const output = list.locator('li[data-kind="command"][data-severity="error"] details.trace-output')
    assert.equal(await output.evaluate(node => node.open), false)
    await output.locator('summary', { hasText: 'Komut çıktısı' }).click()
    assert.equal(await output.locator('pre').textContent(), 'FAIL src/a.test.ts\n  expected 1 got 2')
    assert.equal(await list.locator('li[data-kind="command"] .trace-code').first().textContent(), 'npm test')
    assert.equal(await list.locator('li[data-kind="command"] .trace-meta').first().textContent(), 'başarısız · çıkış kodu 2 · 4 sn')
    const filter = trace.getByRole('button', { name: 'Yalnızca hatalar ve uyarılar' })
    assert.equal(await filter.getAttribute('aria-pressed'), 'false')
    await filter.click()
    assert.equal(await filter.getAttribute('aria-pressed'), 'true')
    assert.equal(await list.locator('> li').count(), 7)
    assert.equal(await list.locator('li[data-severity="info"]:not([data-kind="gap"])').count(), 0)
    await filter.click()
    assert.equal(await list.locator('> li').count(), 12)
    // SHOT light

    // AC-TR-WEB-6: the raw view hides the trace body and keeps the rest.
    const raw = await step(page, 'coder').locator('details', { hasText: 'Ham adım çıktısı' }).last().locator('pre').last().textContent()
    assert.ok(raw.includes('[12 olay — Ajan oturumu bölümünde]'), raw.slice(0, 300))
    assert.ok(!raw.includes('code-mode host') && !raw.includes('npm test'))
    assert.ok(raw.includes('agent_failed'))

    // Dark mode uses the theme variables.
    const errorBackground = () => list.locator('li[data-severity="error"]').first().evaluate(node => getComputedStyle(node).backgroundColor)
    const lightBackground = await errorBackground()
    await page.emulateMedia({ colorScheme: 'dark' })
    await page.waitForFunction(() => document.documentElement.classList.contains('dark'))
    const darkBackground = await errorBackground()
    assert.notEqual(darkBackground, lightBackground)
    assert.equal(darkBackground, 'rgb(65, 39, 46)')
    // SHOT dark
    await page.emulateMedia({ colorScheme: 'light' })

    // Claude: cost, translated stop reason, reasoning and file kinds.
    await open(page, 'claude-run')
    const claudeTrace = page.getByTestId('agent-trace')
    assert.match(await claudeTrace.locator('> summary').textContent(), /^Ajan oturumu · 3 olay · 1 hata · 900 giriş \/ 50 çıkış token · \$0,42\s*Hata$/)
    await claudeTrace.locator('> summary').click()
    await claudeTrace.getByText('Ajan maliyet sınırına ulaştı.').waitFor()
    await claudeTrace.getByText('Düşünce', { exact: true }).waitFor()
    await claudeTrace.getByText('Dosya değiştirildi', { exact: true }).waitFor()
    assert.equal(await page.getByTestId('model-usage').count(), 0)

    // AC-TR-WEB-4 and 5: hostile text stays literal, nothing becomes a link, and 390px does not scroll sideways.
    await page.setViewportSize({ width: 390, height: 800 })
    await open(page, 'hostile-run')
    const hostileTrace = page.getByTestId('agent-trace')
    await hostileTrace.locator('> summary').click()
    await hostileTrace.locator('details.trace-output summary').click()
    const hostileList = hostileTrace.getByRole('list', { name: 'Ajan oturumu olayları' })
    assert.equal(await hostileList.locator('li[data-kind="message"] .trace-text').textContent(),
      '<img src=x onerror=alert(1)> javascript:alert(1) https://evil.example/x [link](https://evil.example)')
    assert.equal(await hostileList.locator('li[data-kind="command"] pre').textContent(), '\u001b[31mkırmızı\u001b[0m <script>x</script> ' + long)
    assert.equal(await hostileList.locator('li[data-kind="error"] .trace-text').textContent(), '\u001b[1mkalın\u001b[0m')
    assert.equal(await hostileTrace.locator('a, img, script, b, i, [onerror]').count(), 0)
    assert.ok(await overflow(page) <= 0, `horizontal overflow ${await overflow(page)}px`)
    assert.ok(await hostileTrace.evaluate(node => node.scrollWidth <= node.clientWidth + 1), 'trace overflows its box')
    // SHOT mobile
    await page.setViewportSize({ width: 1280, height: 900 })

    // AC-TR-WEB-7: malformed traces and spans never crash the page.
    await open(page, 'malformed-run')
    await step(page, 'coder').waitFor()
    assert.equal(await page.getByTestId('run-total').count(), 0)
    assert.equal(await step(page, 'reviewer').getByTestId('agent-trace').count(), 0)
    const malformedTrace = step(page, 'coder').getByTestId('agent-trace')
    await malformedTrace.locator('> summary').click()
    assert.equal(await malformedTrace.locator('li[data-kind]').count(), 2)
    assert.equal(await page.locator('.step-duration').count(), 0)
    await open(page, 'array-run')
    await step(page, 'coder').waitFor()
    assert.equal(await page.locator('.step-duration, [data-testid="agent-trace"]').count(), 0)

    // AC-TR-WEB-1: runs recorded before spans existed look as before.
    await open(page, 'old-run')
    await page.getByTestId('agent-usage').waitFor()
    assert.equal(await page.locator('.step-duration, [data-testid="run-total"], [data-testid="run-work"], [data-testid="agent-trace"]').count(), 0)
    assert.equal(await page.getByText('Toplam süre').count(), 0)

    // AC-TR-WEB-2: an unclosed span is never guessed.
    await open(page, 'unclosed-run')
    await step(page, 'coder').locator('.step-duration').waitFor()
    assert.equal(await step(page, 'coder').locator('.step-duration').textContent(), 'süre bilinmiyor')
    assert.equal(await page.getByTestId('run-work').textContent(), '1 sn')
    assert.equal(await page.getByTestId('run-total').textContent(), '1 sn')

    // AC-TR-WEB-6: prompt-mode usage.
    await open(page, 'usage-run')
    assert.equal(await step(page, 'coder').getByTestId('model-usage').textContent(), 'Model kullanımı: 3 çağrı · 45 sn · 12.300 giriş / 800 çıkış token · $0,12')
    assert.equal(await step(page, 'reviewer').getByTestId('model-usage').textContent(), 'Model kullanımı: 1 çağrı · 1 sn')

    // Repair rounds show their own span.
    await open(page, 'repair-run')
    const rounds = page.locator('.repair-result .step-duration')
    await rounds.first().waitFor()
    assert.deepEqual(await rounds.allTextContents(), ['30 sn', '30 sn'])
    assert.equal(await step(page, 'coder').locator('header .step-duration').textContent(), '10 sn')

    // AC-TR-WEB-2: the running step counts up with the clock.
    const live = await browser.newPage({ viewport: { width: 1280, height: 900 } })
    live.setDefaultTimeout(8_000)
    try {
      await live.clock.install()
      await wire(live)
      await open(live, 'running-run')
      const chip = step(live, 'coder').locator('.step-duration')
      await chip.waitFor()
      assert.match(await chip.textContent(), /^sürüyor · 10 dk \d+ sn · 2 deneme$/)
      assert.ok(!(await chip.textContent()).includes('bilinmiyor'))
      assert.match(await live.getByTestId('run-total').textContent(), /^10 dk \d+ sn$/)
      await live.clock.fastForward(120_000)
      await live.getByText(/^sürüyor · 12 dk \d+ sn · 2 deneme$/).waitFor()
      assert.match(await live.getByTestId('run-total').textContent(), /^12 dk \d+ sn$/)
    } finally { await live.close() }

    assert.deepEqual(errors, [])
    console.log('PASS: run trace durations, attempts, live and unknown spans, agent trace summary, filter, output, severity text, literal hostile text, 390px, dark theme, malformed data, raw view and model usage')
  } finally {
    await page.close()
  }
}

module.exports = { runTraceSmoke }
