const assert = require('node:assert/strict')

async function memberTaskSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 1180, height: 860 } })
  page.setDefaultTimeout(8_000)
  try {
    const project = { id: 'member-task', name: 'Üye projesi', source: { kind: 'local', location: 'fixture' }, role: 'member' }
    const flow = {
      id: 'member-flow', name: 'Üye taslağı', revision: 1,
      graph: { nodes: [{ id: 'first', type: 'trigger', x: 0, y: 0, label: 'Girdi', config: {} }], edges: [] },
    }
    const released = { ...flow, id: 'released-flow', name: 'Yayımlanmış', publishedVersion: 1, draftDiffersFromPublished: false }
    const failedRun = {
      id: 'failed-run', flowId: released.id, status: 'failed', version: 1, source: project.source, graph: released.graph,
      createdAt: '2026-12-09T10:00:00Z', updatedAt: '2026-12-09T10:01:00Z', requestedBy: 'member', steps: {},
      error: 'The test command failed.', connectionIds: {}, capabilities: { canRestart: true, retryableNodeIds: [] },
    }
    const taskTrigger = { id: 'task-trigger', name: 'Panel görevi', provider: 'task', flowId: released.id, url: '/api/hooks/task-trigger' }
    const writes = []
    await page.route('**/api/**', route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      if (request.method() !== 'GET') writes.push(`${request.method()} ${path}`)
      if (path === '/api/auth/me') return route.fulfill({ json: { id: 'member', username: 'member', isAdmin: false } })
      if (path === '/api/projects') return route.fulfill({ json: [project] })
      if (path === `/api/projects/${project.id}/flows`) return route.fulfill({ json: [flow, released] })
      if (path === `/api/projects/${project.id}/flows/${flow.id}`) return route.fulfill({ json: flow })
      if (path === `/api/projects/${project.id}/flows/${released.id}`) return route.fulfill({ json: released })
      if (path === `/api/projects/${project.id}/flows/${released.id}/published`) {
        return route.fulfill({ json: { version: 1, graph: released.graph, connectionIds: {}, source: project.source } })
      }
      if (path === `/api/projects/${project.id}/triggers`) return route.fulfill({ json: [taskTrigger] })
      if (path === `/api/projects/${project.id}/runs/${failedRun.id}`) return route.fulfill({ json: failedRun })
      return route.fulfill({ json: [] })
    })

    await page.goto(new URL(`/?project=${project.id}`, base).href)
    const composer = page.getByRole('region', { name: 'Ne yapılmasını istiyorsunuz?' })
    await composer.waitFor()
    await composer.getByText('Görevleri yalnızca proje sahipleri başlatabilir ve akışları yayımlayabilir.').waitFor()
    await composer.getByLabel('Görev başlığı').fill('Bir görev')
    await composer.getByLabel('Görev açıklaması ve kabul ölçütleri').fill('Kabul ölçütü')
    assert.equal(await composer.getByRole('button', { name: 'Görev ver', exact: true }).isDisabled(), true, 'A member cannot start a task.')

    await page.goto(new URL(`/?project=${project.id}&flow=${flow.id}`, base).href)
    await page.getByRole('button', { name: 'Kaydet', exact: true }).waitFor()
    await page.getByText('Yalnızca proje sahipleri yayımlayabilir.', { exact: true }).waitFor()
    assert.equal(await page.getByRole('button', { name: 'Yayımla', exact: true }).count(), 0)
    assert.equal(await page.getByRole('button', { name: /^Yayımla ve/ }).count(), 0)
    assert.equal(await page.getByRole('button', { name: /çalıştır/ }).count(), 0, 'An unpublished draft offers no run button to a member.')
    await page.getByText('Görevleri yalnızca proje sahipleri başlatabilir.', { exact: true }).waitFor()

    await page.goto(new URL(`/?project=${project.id}&flow=${released.id}`, base).href)
    await page.getByRole('button', { name: 'Kaydet', exact: true }).waitFor()
    await page.getByText('Görevleri yalnızca proje sahipleri başlatabilir.', { exact: true }).waitFor()
    assert.equal(await page.getByRole('button', { name: /çalıştır/ }).count(), 0, 'A published flow offers no run button to a member.')
    // Run detail for a run the member requested: recovery actions stay, but nothing starts a new run.
    await page.goto(new URL(`/?project=${project.id}&view=runs&run=${failedRun.id}`, base).href)
    await page.getByRole('region', { name: 'Görev durumu', exact: true }).waitFor()
    assert.equal(await page.getByRole('button', { name: 'Yeni çalıştırma başlat', exact: true }).count(), 0)
    assert.equal(await page.getByRole('button', { name: /Baştan çalıştır|Yeniden çalıştır/ }).count(), 0, 'A member cannot restart a run.')

    await page.goto(new URL(`/?project=${project.id}&view=triggers`, base).href)
    await page.getByRole('heading', { name: taskTrigger.name }).waitFor()
    assert.equal(await page.getByRole('button', { name: 'Görev gönder', exact: true }).count(), 0)
    assert.deepEqual(writes, [], 'A member issues no publish or draft writes.')
    console.log('PASS: members cannot start tasks or publish flows from the composer or editor.')
  } finally {
    await page.close()
  }
}

module.exports = { memberTaskSmoke }
