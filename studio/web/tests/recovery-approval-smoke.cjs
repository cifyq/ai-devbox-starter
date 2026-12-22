const assert = require('node:assert/strict')

async function recoveryApprovalSmoke(browser, base) {
  const project = { id: 'recovery-approval', name: 'Düzeltme', role: 'owner', source: { kind: 'empty', location: '' } }
  const nodes = [
    { id: 'deliver', type: 'deliver', label: 'Birleştirme', config: {} },
    { id: 'gate', type: 'approval', label: 'Dağıtım onayı', config: { prompt: 'Bu sürümü dağıt?' } },
    { id: 'pipeline', type: 'action', label: 'Dağıtım', config: {} },
    { id: 'verify', type: 'action', label: 'Doğrulama', config: {} },
  ]
  const common = { flowId: 'flow', version: 1, graph: { nodes, edges: [] },
    createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-01T00:00:00Z' }
  const approvals = [], retries = []
  const gate = (cycle, token) => ({ status: 'waiting_approval', output: { stagingCorrectionCycle: cycle,
    gateToken: token, snapshot: (cycle === 1 ? 'a' : 'b').repeat(40) } })
  const run = { ...common, id: 'correcting', status: 'waiting_approval', pendingNodeId: 'gate',
    capabilities: { canRestart: false, retryableNodeIds: [] }, steps: { gate: gate(1, 'gate-before') } }
  const merge = { ...common, id: 'merge', status: 'succeeded', source: { kind: 'git', location: 'https://github.com/fixture/depot.git' },
    capabilities: { canRestart: false, retryableNodeIds: ['deliver'] },
    steps: { deliver: { status: 'succeeded', output: { mergeState: 'pending', pullRequestUrl: 'https://github.com/fixture/depot/pull/12' } } } }
  const stopped = { ...common, id: 'stopped', status: 'failed', pendingNodeId: 'verify', capabilities: { canRestart: false, retryableNodeIds: [] },
    steps: { verify: { status: 'failed', repairKind: 'staging', repairState: 'exhausted', output: { retryable: true } } } }
  const page = await browser.newPage({ viewport: { width: 1100, height: 830 } })
  page.setDefaultTimeout(10_000)
  try {
    await page.route('**/api/**', route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'owner', username: 'fixture-owner', isAdmin: true })
      if (path === '/api/projects') return reply([project])
      if (path.endsWith('/correcting/approve')) {
        const input = request.postDataJSON()
        approvals.push(input)
        if (input.gateToken === 'gate-before') {
          run.steps.gate = gate(2, 'gate-current')
          return reply({ error: 'The pending correction approval has changed.' }, 409)
        }
        assert.equal(input.gateToken, 'gate-current')
        Object.assign(run, { status: 'interrupted', pendingNodeId: 'pipeline',
          capabilities: { canRestart: false, retryableNodeIds: ['pipeline'] },
          steps: { pipeline: { status: 'succeeded', output: { runId: 'original-pipeline' } },
            verify: { status: 'failed', repairKind: 'staging', repairState: 'active', repairHistory: [
              { round: 2, nodeId: 'pipeline', type: 'action', status: 'interrupted', output: { actionState: 'uncertain', operationId: 'existing-attempt' } },
            ] } },
          operations: [{ nodeId: 'pipeline', operationId: 'existing-attempt', attempt: 2, state: 'uncertain', updatedAt: common.updatedAt }],
        })
        return reply(run)
      }
      if (path.endsWith('/correcting/retry') || path.endsWith('/merge/retry')) {
        const input = request.postDataJSON()
        const current = path.endsWith('/merge/retry') ? merge : run
        retries.push([current.id, input])
        current.capabilities.retryableNodeIds = []
        if (current === run) current.status = 'waiting_external'
        if (current === merge) current.steps.deliver.output.mergeState = 'merged'
        return reply(current)
      }
      if (path.endsWith('/runs/correcting')) return reply(run)
      if (path.endsWith('/runs/merge')) return reply(merge)
      if (path.endsWith('/runs/stopped')) return reply(stopped)
      return reply([])
    })
    const view = id => new URL(`/?project=${project.id}&view=runs&run=${id}`, base).href
    const button = name => page.getByRole('button', { name, exact: true })
    await page.goto(view('correcting'))
    await page.getByText(/Düzeltme turu 1 · Git sürümü/).waitFor()
    await button('Onayla').click()
    await page.getByText(/Düzeltme turu 2 · Git sürümü/).waitFor()
    await button('Onayla').click()
    await page.getByRole('button', { name: 'Sağlayıcı durumunu yeniden kontrol et', exact: true }).waitFor()
    assert.equal(await button('Yeniden çalıştır').count(), 0)
    await button('Sağlayıcı durumunu yeniden kontrol et').click()
    await page.getByText('Sağlayıcı bekleniyor', { exact: true }).first().waitFor()
    assert.deepEqual(approvals.map(input => [input.nodeId, input.gateToken]), [['gate', 'gate-before'], ['gate', 'gate-current']])
    assert.equal(run.operations[0].operationId, 'existing-attempt')
    assert.equal(run.operations.length, 1)

    await page.goto(view('merge'))
    await page.getByRole('link', { name: 'Çekme isteğini aç', exact: true }).waitFor()
    await button('Sağlayıcı durumunu yeniden kontrol et').click()
    await page.getByText('Birleştirildi', { exact: true }).waitFor()

    await page.goto(view('stopped'))
    await page.getByRole('heading', { name: 'Doğrulama', exact: true }).waitFor()
    assert.equal(await page.getByRole('button', { name: /yeniden dene|yeniden kontrol et|Yeniden çalıştır/ }).count(), 0)
    assert.deepEqual(retries.map(([id, input]) => [id, input.nodeId]), [['correcting', 'pipeline'], ['merge', 'deliver']])
    assert.ok(retries.every(([, input]) => /^[0-9a-f-]{36}$/.test(input.requestId)))
    console.log('PASS: snapshot-specific staged approval, targeted pipeline and first-merge reconciliation, and no exhausted retry.')
  } finally {
    await page.close()
  }
}

module.exports = { recoveryApprovalSmoke }
