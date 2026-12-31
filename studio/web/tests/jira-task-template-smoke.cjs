const assert = require('node:assert/strict')
const catalog = require('../../engine/actions.json')
const { openStep } = require('./steps.cjs')

async function jiraTaskTemplateSmoke(browser, base) {
  const name = 'Jira görevi → PR'
  const source = { kind: 'git', location: 'https://github.com/Team/Jira-Repo.git', ref: 'refs/heads/main' }
  const withJira = { id: 'jira-project', name: 'Jira projesi', role: 'owner', source }
  const withoutJira = { id: 'plain-project', name: 'Jirasız proje', role: 'owner', source }
  const withDeploy = { id: 'deploy-project', name: 'Dağıtım projesi', role: 'owner', source }
  const manyPipelines = { id: 'many-project', name: 'Çok işlem hatlı proje', role: 'owner', source }
  const projects = [withJira, withoutJira, withDeploy, manyPipelines]
  const model = { id: 'shared-codex', name: 'Ortak Codex', provider: 'codex', scope: 'project', authMode: 'key' }
  const resources = {
    [withJira.id]: [
      { id: 'github-tasks', name: 'GitHub işleri', kind: 'task', provider: 'github', config: { statusMap: { in_review: 'x', done: 'y' } } },
      { id: 'jira-ready', name: 'Jira hazır', kind: 'task', provider: 'jira', config: { statusMap: { in_review: 'In Review' } } },
      { id: 'jira-bare', name: 'Jira eksik', kind: 'task', provider: 'jira', config: { statusMap: { in_progress: 'In Progress' } } },
    ],
    [withDeploy.id]: [
      { id: 'jira-ready', name: 'Jira hazır', kind: 'task', provider: 'jira', config: { statusMap: { in_review: 'In Review' } } },
      { id: 'pipe', name: 'Staging işlem hattı', kind: 'pipeline', provider: 'github', config: {} },
      { id: 'probe', name: 'Staging doğrulama', kind: 'staging', provider: 'http', config: {} },
    ],
    [manyPipelines.id]: [
      { id: 'jira-ready', name: 'Jira hazır', kind: 'task', provider: 'jira', config: { statusMap: { in_review: 'In Review', done: 'Done' } } },
      { id: 'pipe-a', name: 'İşlem hattı A', kind: 'pipeline', provider: 'github', config: {} },
      { id: 'pipe-b', name: 'İşlem hattı B', kind: 'pipeline', provider: 'github', config: {} },
      { id: 'probe', name: 'Staging doğrulama', kind: 'staging', provider: 'http', config: {} },
    ],
    [withoutJira.id]: [{ id: 'github-only', name: 'GitHub işleri', kind: 'task', provider: 'github', config: {} }],
  }
  let actions = catalog.actions
  let listed = []
  const publishedReads = []
  const created = []
  const version = id => catalog.actions.find(action => action.id === id).version
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
  page.setDefaultTimeout(8_000)
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'fixture-user', username: 'fixture', isAdmin: true })
      if (path === '/api/projects') return reply(projects)
      if (path === '/api/action-catalog') return reply({ ...catalog, actions })
      const [, id, tail] = /^\/api\/projects\/([^/]+)(.*)$/.exec(path) ?? []
      if (!id) return reply({ error: path }, 404)
      if (tail === '/integrations/resources') return reply(resources[id])
      if (tail === '/connections') return reply([model])
      if (tail === '/connection-defaults') return reply({ shared: { codex: model.id }, personal: {} })
      if (tail === '/flows' && req.method() === 'POST') {
        const draft = req.postDataJSON()
        created.push(draft)
        return reply({ ...draft, id: `jira-flow-${created.length}`, revision: 1 }, 201)
      }
      const published = /^\/flows\/([^/]+)\/published$/.exec(tail ?? '')
      if (published) {
        publishedReads.push(published[1])
        const flow = listed.find(item => item.id === published[1])
        return reply({ version: flow.publishedVersion, graph: flow.graph, connectionIds: {}, source })
      }
      if (tail?.startsWith('/flows/')) return reply({ ...created.at(-1), id: tail.split('/').at(-1), revision: 1 })
      if (tail === '/flows' && req.method() === 'GET') return reply(listed)
      if (tail === '/runs' || tail === '/agent-profiles' || tail === '/members') return reply([])
      if (tail === '/github-source') return reply({ source, connectionId: null })
      return reply({ error: path }, 404)
    })
    const library = () => page.getByRole('button', { name: new RegExp(`^${name}`) })
    const open = async project => {
      await page.goto(new URL(`/?project=${project.id}`, base).href)
      await page.getByRole('button', { name: 'Akış oluştur', exact: true }).waitFor()
    }
    const dialog = page.getByRole('dialog', { name: 'Akış oluştur', exact: true })
    const template = () => dialog.getByRole('combobox', { name: 'Başlangıç şablonu' })
    const openDialog = async () => {
      await page.getByRole('button', { name: 'Akış oluştur', exact: true }).click()
      await template().selectOption('jira-task')
      await openStep(dialog, 'Ayarlar')
    }

    // Without a Jira task resource (or without the task actions) the template is panel-only and explains why.
    const manualOnly = async () => {
      await open(withoutJira)
      await library().waitFor()
      await openDialog()
      await dialog.getByText('Jira’ya sonuç yazma ve Jira tetikleyicisi için', { exact: false }).waitFor()
      assert.equal(await dialog.getByRole('combobox', { name: 'Jira görev kaynağı' }).count(), 0)
      await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
      await page.waitForURL(url => url.searchParams.get('flow') === `jira-flow-${created.length}`)
      const graph = created.at(-1).graph
      assert.deepEqual(graph.nodes.map(node => node.id), ['trigger', 'coder', 'test', 'reviewer', 'deliver'])
      // Jira text comes from outside, so the coder keeps prompt execution.
      assert.deepEqual([graph.nodes[1].config.execution, graph.nodes[1].config.interaction], ['prompt', 'autonomous'])
    }
    await manualOnly()
    actions = catalog.actions.filter(action => action.id !== 'task.update')
    await open(withJira)
    await openDialog()
    await dialog.getByRole('status').filter({ hasText: 'Jira’ya sonuç yazmak için Göreve sonuç ekle ve Görevi güncelle eylemleri gerekir' }).waitFor()
    // Write-back is impossible, so neither the resource choice nor the statusMap warning applies.
    assert.equal(await dialog.getByRole('combobox', { name: 'Jira görev kaynağı' }).count(), 0)
    assert.equal(await dialog.getByRole('alert').count(), 0)
    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === `jira-flow-${created.length}`)
    assert.equal(created.at(-1).graph.nodes.some(node => node.id === 'comment'), false)
    actions = catalog.actions
    created.length = 0

    await open(withJira)
    await openDialog()
    assert.equal(await dialog.getByText('Jira’ya sonuç yazma ve Jira tetikleyicisi için', { exact: false }).count(), 0)
    // Only Jira resources are offered, and an unmapped status explains what to add.
    const resource = dialog.getByRole('combobox', { name: 'Jira görev kaynağı' })
    const delivery = dialog.getByRole('combobox', { name: 'Teslimat' })
    // Without pipeline and staging resources deploy is listed but disabled, and the default is the merge mode.
    assert.equal(await delivery.inputValue(), 'merge-pr')
    assert.equal(await delivery.locator('option[value="deploy"]').isDisabled(), true)
    await dialog.getByText('Birleştir ve dağıt için Proje kaynakları bölümünde bir işlem hattı ve bir staging kaynağı kaydedin.').waitFor()
    assert.deepEqual(await delivery.locator('option').allTextContents(), [
      'Taslak çekme isteği aç, ardından İncelemede', 'Birleştir, ardından Tamamlandı', 'Birleştir ve dağıt, staging doğrulandıktan sonra Tamamlandı'])
    await delivery.selectOption('draft-pr')
    assert.deepEqual(await resource.locator('option').allTextContents(), ['Kaynak seçin', 'Jira hazır', 'Jira eksik'])
    assert.equal(await dialog.getByRole('button', { name: 'Taslak oluştur' }).isDisabled(), true)
    await resource.selectOption('jira-bare')
    const warning = dialog.getByRole('alert')
    assert.match(await warning.textContent(), /`in_review`.*statusMap/)
    await resource.selectOption('jira-ready')
    assert.equal(await warning.count(), 0)
    await dialog.getByRole('combobox', { name: 'Teslimat' }).selectOption('merge-pr')
    assert.match(await warning.textContent(), /`done`/)
    await dialog.getByRole('combobox', { name: 'Teslimat' }).selectOption('draft-pr')

    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'jira-flow-1')
    const draft = created[0].graph
    assert.deepEqual(draft.nodes.map(node => node.id), ['trigger', 'coder', 'test', 'reviewer', 'deliver', 'jira', 'comment', 'status'])
    assert.deepEqual(draft.edges.map(edge => [edge.source, edge.target, edge.when]), [
      ['trigger', 'coder'], ['coder', 'test'], ['test', 'reviewer'], ['reviewer', 'deliver'], ['deliver', 'jira'], ['jira', 'comment', 'true'], ['comment', 'status'],
    ].map(edge => [edge[0], edge[1], edge[2]]))
    // Panel tasks have no task identity, so the gate skips write-back for them.
    assert.deepEqual(draft.nodes.find(item => item.id === 'jira').config, { source: 'trigger', path: 'taskId', operator: 'exists' })
    const prompt = id => draft.nodes.find(item => item.id === id).config.prompt
    assert.match(prompt('coder'), /^Görevin başlığını \(`task` veya `title` alanı\) ve açıklamasını \(`description` alanı\) temel alarak depodaki/)
    assert.match(prompt('reviewer'), /^Görevin kabul ölçütlerine göre kod farkını/)
    assert.ok(!prompt('coder').includes('alanlarını başlığını'))
    const node = id => draft.nodes.find(item => item.id === id).config
    assert.deepEqual(node('test'), { recipe: 'project' })
    assert.deepEqual(node('deliver'), { mode: 'draft-pr', connection: 'delivery', base: 'main' })
    assert.deepEqual(node('comment'), { action: 'task.comment', version: version('task.comment'), resourceId: 'jira-ready', inputs: {
      taskId: { from: 'trigger', path: 'taskId' }, revision: { from: 'deliver', path: 'snapshot' },
      testSummary: { from: 'test', path: 'summary' }, pullRequestUrl: { from: 'deliver', path: 'pullRequestUrl' },
    } })
    assert.deepEqual(node('status'), { action: 'task.update', version: version('task.update'), resourceId: 'jira-ready',
      inputs: { taskId: { from: 'trigger', path: 'taskId' }, status: 'in_review' } })

    await open(withJira)
    await openDialog()
    await dialog.getByRole('combobox', { name: 'Jira görev kaynağı' }).selectOption('jira-ready')
    assert.equal(await dialog.getByRole('combobox', { name: 'Teslimat' }).inputValue(), 'merge-pr')
    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'jira-flow-2')
    const merge = created[1].graph
    assert.deepEqual(merge.nodes.map(item => item.id), ['trigger', 'coder', 'test', 'reviewer', 'deliver', 'merged', 'jira', 'comment', 'status'])
    const mergeNode = id => merge.nodes.find(item => item.id === id).config
    assert.equal(mergeNode('deliver').mode, 'merge-pr')
    assert.deepEqual(mergeNode('merged'), { source: 'deliver', path: 'mergeState', operator: 'equals', value: 'merged' })
    assert.equal(merge.edges.find(edge => edge.target === 'jira').when, 'true')
    assert.equal(merge.edges.find(edge => edge.target === 'comment').when, 'true')
    assert.deepEqual(mergeNode('comment'), node('comment'))
    assert.equal(mergeNode('status').inputs.status, 'done')
    // Deploy is the default when pipeline and staging resources exist, and reuses the lifecycle chain with write-back after verify.
    await open(withDeploy)
    await openDialog()
    await dialog.getByRole('combobox', { name: 'Teslimat' }).waitFor()
    assert.equal(await dialog.getByRole('combobox', { name: 'Teslimat' }).inputValue(), 'deploy')
    assert.match(await dialog.getByRole('alert').textContent(), /`done`/)
    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'jira-flow-3')
    const deploy = created[2].graph
    assert.deepEqual(deploy.nodes.map(item => item.id), ['trigger', 'coder', 'test', 'reviewer', 'deliver', 'merged', 'approve', 'pipeline', 'verify', 'jira', 'comment', 'status'])
    assert.deepEqual(deploy.edges.map(edge => [edge.source, edge.target, edge.when ?? null]), [
      ['trigger', 'coder'], ['coder', 'test'], ['test', 'reviewer'], ['reviewer', 'deliver'], ['deliver', 'merged'],
      ['merged', 'approve', 'true'], ['approve', 'pipeline', 'true'], ['pipeline', 'verify'], ['verify', 'jira'],
      ['jira', 'comment', 'true'], ['comment', 'status'],
    ].map(edge => [edge[0], edge[1], edge[2] ?? null]))
    const deployNode = id => deploy.nodes.find(item => item.id === id).config
    assert.equal(deployNode('deliver').mode, 'merge-pr')
    assert.equal(deploy.nodes.find(item => item.id === 'approve').label, 'Dağıtım onayı')
    assert.deepEqual(deployNode('pipeline'), { action: 'pipeline.run', version: version('pipeline.run'), resourceId: 'pipe',
      inputs: { revision: { from: 'deliver', path: 'mergeSnapshot' }, ref: { from: 'deliver', path: 'targetRef' } } })
    assert.deepEqual(deployNode('verify'), { action: 'staging.verify', version: version('staging.verify'), resourceId: 'probe',
      inputs: { revision: { from: 'pipeline', path: 'revision' } }, repairOnFailure: true })
    assert.deepEqual(deployNode('comment').inputs, {
      taskId: { from: 'trigger', path: 'taskId' }, text: { from: 'verify', path: 'summary' }, revision: { from: 'verify', path: 'revision' },
      testSummary: { from: 'test', path: 'summary' }, pullRequestUrl: { from: 'deliver', path: 'pullRequestUrl' } })
    assert.equal(deployNode('status').inputs.status, 'done')
    // With several pipeline resources deploy stays selectable but is not the default, and the user is told to choose on the canvas.
    await open(manyPipelines)
    await openDialog()
    const manyDelivery = dialog.getByRole('combobox', { name: 'Teslimat' })
    assert.equal(await manyDelivery.inputValue(), 'merge-pr')
    assert.equal(await manyDelivery.locator('option[value="deploy"]').isDisabled(), false)
    const choiceNote = 'Birden fazla işlem hattı veya staging kaynağı var. Yayımlamadan önce tuvalde Pipeline çalıştır ve Staging’i doğrula adımlarında kaynağı seçin.'
    assert.equal(await dialog.getByText(choiceNote, { exact: true }).count(), 0)
    await manyDelivery.selectOption('deploy')
    await dialog.getByText(choiceNote, { exact: true }).waitFor()
    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'jira-flow-4')
    const manyDeploy = created[3].graph
    assert.equal(manyDeploy.nodes.find(item => item.id === 'pipeline').config.resourceId, undefined)
    assert.equal(manyDeploy.nodes.find(item => item.id === 'verify').config.resourceId, 'probe')
    // A deploy choice restored without pipeline and staging resources falls back to the merge mode.
    await page.addInitScript(() => sessionStorage.setItem('studio-flow-draft/v1/fixture-user/jira-project', JSON.stringify({
      formId: '11-22', savedAt: Date.now(), draft: { template: 'jira-task', name: 'Jira görevi → PR', jiraDelivery: 'deploy', deliveryId: '', writeGrantId: '' } })))
    await page.goto(new URL('/?project=jira-project&form=11-22', base).href)
    await openStep(dialog, 'Ayarlar')
    await dialog.getByRole('combobox', { name: 'Teslimat' }).waitFor()
    assert.equal(await dialog.getByRole('combobox', { name: 'Teslimat' }).inputValue(), 'merge-pr')

    // Every generated shape is startable from the composer; lifecycle and GitHub issue flows are not.
    const flowFor = (id, label, graph) => ({ ...graph, id, name: label, revision: 1, publishedVersion: 1 })
    const lifecycleLike = { graph: { nodes: ['trigger', 'start', 'coder', 'test', 'reviewer', 'deliver', 'merged', 'approve', 'pipeline', 'verify', 'notify', 'comment', 'done']
      .map(id => ({ id, type: id === 'trigger' ? 'trigger' : id === 'deliver' ? 'deliver' : 'action', label: id, x: 0, y: 0, config: id === 'deliver' ? { mode: 'merge-pr' } : {} })), edges: [] } }
    const githubIssue = { graph: { nodes: [{ id: 'trigger', type: 'trigger', label: 'GitHub', x: 0, y: 0, config: { githubIssueTask: true } }], edges: [] } }
    listed = [flowFor('jira-flow-1', 'Jira taslak PR', created[0]), flowFor('jira-flow-2', 'Jira birleştir', created[1]),
      flowFor('jira-flow-3', 'Jira dağıt', created[2]), flowFor('life', 'Yaşam döngüsü', lifecycleLike), flowFor('gh', 'GitHub görevi', githubIssue)]
    await open(withJira)
    await page.getByRole('button', { name: 'Görev ver', exact: true }).click()
    const composer = page.getByRole('dialog', { name: 'Görev ver', exact: true })
    await page.getByRole('combobox', { name: 'Görev akışı' }).waitFor()
    // With published task flows the composer opens on one of them instead of the new-flow settings.
    assert.equal(await page.getByRole('combobox', { name: 'Görev akışı' }).inputValue(), 'jira-flow-1')
    const offered = await page.getByRole('combobox', { name: 'Görev akışı' }).locator('option').allTextContents()
    assert.deepEqual(offered.filter(text => text !== 'Yeni görev akışı'), ['Jira taslak PR · v1', 'Jira birleştir · v1', 'Jira dağıt · v1'])
    // Choosing the merge variant loads a snapshot that can be prepared for launch.
    await page.getByRole('combobox', { name: 'Görev akışı' }).selectOption('jira-flow-2')
    await composer.getByLabel('Görev başlığı').fill('Kupon alanı')
    await composer.getByLabel('Görev açıklaması ve kabul ölçütleri').fill('Kupon uygulanır.')
    await openStep(composer, 'Onay')
    await page.getByRole('button', { name: 'Çalıştırmayı hazırla', exact: true }).waitFor()
    assert.equal(await page.getByRole('button', { name: 'Çalıştırmayı hazırla', exact: true }).isEnabled(), true)
    assert.ok(publishedReads.includes('jira-flow-2'))
    console.log('PASS: Jira task template gating, Jira-only resources, status warnings and all three graphs, deploy default and fallback, composer listing, and panel-only mode.')
  } finally {
    await page.close()
  }
}

module.exports = { jiraTaskTemplateSmoke }
