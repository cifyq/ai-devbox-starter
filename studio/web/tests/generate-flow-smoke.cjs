const assert = require('node:assert/strict')

async function generateFlowSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  try {
    const gitProject = { id: 'git', name: 'Mevcut Git projesi', role: 'owner', source: { kind: 'git', location: 'https://github.com/team/repo' } }
    const project = { id: 'empty', name: 'Yeni API', role: 'owner', source: { kind: 'empty', location: '' } }
    const model = { id: 'model', name: 'Kişisel Claude', scope: 'personal', provider: 'claude' }
    const github = { id: 'repo', name: 'GitHub okuma', scope: 'project', provider: 'github', authMode: 'key' }
    const azure = { id: 'azure', name: 'Azure okuma', scope: 'project', provider: 'azure-devops', authMode: 'key' }
    const http = { id: 'http', name: 'HTTP anahtarı', scope: 'project', provider: 'http' }
    const describe = 'Minimal API geliştirme ve HTTP doğrulaması için akış oluştur.'
    const drafts = {}
    const calls = []
    let projects = []
    let accessible = []
    let allowFirstRequest
    const heldFirstRequest = new Promise(resolve => { allowFirstRequest = resolve })
    await page.route('**/api/**', async route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (path === '/api/auth/me') return reply({ id: 'admin', username: 'admin', isAdmin: true })
      if (path === '/api/projects' && req.method() === 'POST') {
        assert.deepEqual(req.postDataJSON(), { name: project.name, source: project.source })
        projects = [project, gitProject]
        return reply(project, 201)
      }
      if (path === '/api/projects') return reply(projects)
      if (path === '/api/projects/git/github-source') return reply({ source: gitProject.source, connectionId: null })
      if (path.endsWith('/connections')) return reply(path.includes('/git/') ? [model, github, azure, http] : accessible)
      if (path.endsWith('/agent-profiles')) return reply([])
      const id = path.split('/')[3]
      if (path.endsWith('/flows/generate')) {
        calls.push(req.postDataJSON())
        if (calls.length === 1) {
          await heldFirstRequest
          return reply({ error: 'Provider rejected the connection.' }, 422)
        }
        const output = {
          id: `draft-${id}`, name: 'Ajan taslağı', revision: 1, publishedVersion: null,
          graph: {
            nodes: [{ id: 'girdi', type: 'trigger', x: 0, y: 0, label: 'Görev', config: {} }],
            edges: [],
          },
        }
        drafts[id] = output
        return reply(output, 201)
      }
      if (path.endsWith('/flows')) return reply(drafts[id] ? [drafts[id]] : [])
      if (path.endsWith(`/flows/draft-${id}`)) return reply(drafts[id])
      return reply({ error: `Unexpected fixture request ${path}` }, 500)
    })

    await page.goto(String(base))
    const button = name => page.getByRole('button', { name, exact: true })
    const dialog = page.getByRole('dialog')
    await button('Proje oluştur').click()
    assert.equal(await dialog.getByLabel('Kaynak türü').inputValue(), 'empty')
    assert.equal(await dialog.getByLabel('HTTPS depo adresi').count(), 0)
    await dialog.getByLabel('Proje adı').fill(project.name)
    await dialog.getByRole('button', { name: 'Proje oluştur', exact: true }).click()
    await button('Ajanla akış oluştur').click()
    await dialog.getByText('Önce bir Codex, Claude Code veya GitHub Copilot bağlantısı ekleyin.').waitFor()
    await dialog.getByRole('button', { name: 'Bağlantılara git' }).click()
    await page.getByRole('heading', { name: 'Bağlantılar', exact: true }).waitFor()

    accessible = [model, http]
    await page.reload()
    await page.getByRole('link', { name: 'Akışlar', exact: true }).click()
    await button('Ajanla akış oluştur').click()
    const brief = dialog.getByLabel('Akış tarifi')
    const chooser = dialog.getByLabel('Ajan bağlantısı')
    const submit = dialog.getByRole('button', { name: 'Taslak oluştur', exact: true })
    await brief.fill(describe)
    assert.equal(await submit.isDisabled(), true)
    assert.deepEqual(await chooser.getByRole('option').allTextContents(), ['Bağlantı seçin', 'Kişisel Claude · Claude Code · Kişisel'])
    await chooser.selectOption(model.id)
    await submit.click()
    await dialog.getByText(/yaklaşık bir buçuk dakika/).waitFor()
    await page.keyboard.press('Escape')
    await dialog.getByRole('button', { name: 'Beklemeyi iptal et' }).waitFor()
    await dialog.locator('form').evaluate(form => { form.requestSubmit(); form.requestSubmit() })
    allowFirstRequest()
    await dialog.getByRole('alert').getByText(/Sağlayıcı bağlantıyı reddetti/).waitFor()
    assert.equal(await brief.inputValue(), describe)
    assert.equal(calls.length, 1)
    await submit.click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'draft-empty')
    assert.equal(await page.getByLabel('Akış adı', { exact: true }).inputValue(), 'Ajan taslağı')
    assert.equal(await button('Görevi çalıştır').isDisabled(), true)
    assert.deepEqual(calls, [{ brief: describe, connectionId: model.id }, { brief: describe, connectionId: model.id }])

    await page.getByLabel('Proje', { exact: true }).selectOption(gitProject.id)
    await button('Ajanla akış oluştur').click()
    await dialog.getByLabel('Akış tarifi').fill(describe)
    await dialog.getByLabel('Ajan bağlantısı').selectOption(model.id)
    const source = dialog.getByLabel('Depo okuma bağlantısı')
    await source.getByRole('option', { name: 'Herkese açık depo', exact: true }).waitFor({ state: 'attached' })
    assert.deepEqual(await source.getByRole('option').allTextContents(), ['Herkese açık depo', 'GitHub okuma · Proje'])
    await source.selectOption(github.id)
    await dialog.getByText('Model ayarı', { exact: true }).click()
    await dialog.getByLabel('Model kimliği (isteğe bağlı)').fill('model-fixture')
    await dialog.getByRole('button', { name: 'Taslak oluştur', exact: true }).click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'draft-git')
    assert.deepEqual(calls[2], { brief: describe, connectionId: model.id, model: 'model-fixture', sourceConnectionId: github.id })
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    console.log('PASS: blank project setup, provider recovery, explicit model and source grants, no repeated submission, retained failing brief and editable unpublished generated draft.')
  } finally {
    await page.close()
  }
  await sourceConflictSmoke(browser, base)
}

async function sourceConflictSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  try {
    const original = { id: 'edit-project', name: 'GitHub projesi', role: 'owner', source: { kind: 'git', location: 'https://github.com/team/original' } }
    const updated = { ...original, name: 'Güncel Azure projesi', source: { kind: 'git', location: 'https://dev.azure.com/team/_git/updated', ref: 'main' } }
    const originalModel = { id: 'old-model', name: 'Eski Codex', scope: 'personal', provider: 'codex', authMode: 'device' }
    const newModel = { id: 'new-model', name: 'Yeni Codex', scope: 'personal', provider: 'codex', authMode: 'device' }
    const github = { id: 'old-source', name: 'Eski GitHub', scope: 'project', provider: 'github', authMode: 'key' }
    const azure = { id: 'new-source', name: 'Güncel Azure DevOps', scope: 'project', provider: 'azure-devops', authMode: 'key' }
    const draft = { id: 'azure-draft', name: 'Azure API denemesi', revision: 1, publishedVersion: null,
      graph: { nodes: [{ id: 'start', type: 'trigger', label: 'Görev', x: 0, y: 0, config: {} }], edges: [] } }
    const pathBase = `/api/projects/${original.id}`
    const briefText = 'Yeni API için kodlama ve test adımları hazırla.'
    const generateCalls = []
    let refreshed = false
    let directProjectReads = 0
    let authReads = 0

    await page.route('**/api/**', async route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (path === '/api/auth/me') {
        authReads += 1
        return reply({ id: 'admin', username: 'admin', isAdmin: true })
      }
      if (path === '/api/projects' && req.method() === 'POST') {
        assert.deepEqual(req.postDataJSON(), { name: original.name, source: original.source })
        return reply(original, 201)
      }
      if (path === '/api/projects') return reply([]) // Keep the create response as the app's active project overlay.
      if (path === pathBase) {
        directProjectReads += 1
        return reply(refreshed ? updated : original)
      }
      if (path === `${pathBase}/connections`) return reply(refreshed ? [newModel, azure] : [originalModel, github])
      if (path === `${pathBase}/github-source`) return reply({ source: (refreshed ? updated : original).source, connectionId: null })
      if (path === `${pathBase}/agent-profiles` || path === `${pathBase}/flows`) return reply([])
      if (path === `${pathBase}/flows/generate`) {
        generateCalls.push(req.postDataJSON())
        if (!refreshed) {
          refreshed = true
          return reply({ error: 'The project source changed while planning. Check the current source and generate again.' }, 409)
        }
        return reply(draft, 201)
      }
      if (path === `${pathBase}/flows/${draft.id}`) return reply(draft)
      return reply({ error: `Unexpected fixture request ${path}` }, 500)
    })

    await page.goto(String(base))
    const dialog = page.getByRole('dialog')
    const button = name => page.getByRole('button', { name, exact: true })
    await button('Proje oluştur').click()
    await dialog.getByLabel('Kaynak türü').selectOption('git')
    await dialog.getByLabel('HTTPS depo adresi').fill(original.source.location)
    await dialog.getByLabel('Proje adı').fill(original.name)
    await dialog.getByRole('button', { name: 'Proje oluştur', exact: true }).click()
    await button('Ajanla akış oluştur').click()
    const brief = dialog.getByLabel('Akış tarifi')
    const source = dialog.getByLabel('Depo okuma bağlantısı')
    const model = dialog.getByLabel('Ajan bağlantısı')
    const submit = dialog.getByRole('button', { name: 'Taslak oluştur', exact: true })
    await brief.fill(briefText)
    await model.selectOption(originalModel.id)
    await source.getByRole('option', { name: 'Herkese açık depo', exact: true }).waitFor({ state: 'attached' })
    assert.equal(await source.inputValue(), 'public')
    const initialAuthReads = authReads
    await submit.click()
    await dialog.getByText(/Planlama sırasında proje kaynağı veya seçilen bir bağlantı değişti/).waitFor()
    assert.equal(await brief.inputValue(), briefText)
    assert.equal(await source.inputValue(), '')
    assert.deepEqual(await source.getByRole('option').allTextContents(), ['Depo erişimini seçin', 'Herkese açık depo', 'Güncel Azure DevOps · Proje'])
    assert.equal(await model.getByRole('option', { name: /Eski Codex/ }).count(), 0)
    await dialog.getByText(updated.source.location, { exact: true }).waitFor()
    await model.selectOption(newModel.id)
    assert.equal(await submit.isDisabled(), true)
    await source.selectOption('public')
    assert.equal(await submit.isEnabled(), true)
    await source.selectOption(azure.id)
    await submit.click()
    await page.waitForURL(url => url.searchParams.get('flow') === draft.id)
    assert.equal(await page.getByLabel('Akış adı', { exact: true }).inputValue(), draft.name)
    assert.equal(await page.getByLabel('Proje', { exact: true }).getByRole('option', { name: updated.name, exact: true }).count(), 1)
    assert.deepEqual(generateCalls, [
      { brief: briefText, connectionId: originalModel.id },
      { brief: briefText, connectionId: newModel.id, sourceConnectionId: azure.id },
    ])
    assert.equal(directProjectReads, 1)
    assert.equal(authReads, initialAuthReads)
    console.log('PASS: source conflict refreshes the locally created project and usable grants, preserves the brief, and requires a fresh public or private choice before retry.')
  } finally {
    await page.close()
  }
}

module.exports = { generateFlowSmoke }
