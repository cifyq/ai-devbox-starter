const assert = require('node:assert/strict')
const { openStep } = require('./steps.cjs')

async function weatherTemplateSmoke(browser, base) {
  const name = 'WeatherForecast .NET'
  const owner = { id: 'weather-github', name: 'GitHub projesi', role: 'owner',
    source: { kind: 'git', location: 'https://github.com/acme/forecast.git', ref: 'refs/heads/release/weather' } }
  const member = { ...owner, id: 'weather-member', name: 'Paylaşılan GitHub projesi', role: 'member',
    source: { kind: 'git', location: 'https://github.com/acme/shared', ref: 'HEAD' } }
  const local = { ...owner, id: 'weather-local', name: 'Yerel proje', source: { kind: 'local', location: 'weatherforecast' } }
  const empty = { ...owner, id: 'weather-empty', name: 'Boş proje', source: { kind: 'empty', location: '' } }
  const shortRef = { ...owner, id: 'weather-short', source: { ...owner.source, ref: 'release/short' } }
  const tagRef = { ...owner, id: 'weather-tag', source: { ...owner.source, ref: 'refs/tags/v1.0' } }
  const projects = [owner, member, local, empty, shortRef, tagRef]
  const credentials = [
    { id: 'checkout-app', name: 'GitHub depo erişimi', provider: 'github', scope: 'personal', authMode: 'github_app' },
    { id: 'checkout-key', name: 'GitHub okuma anahtarı', provider: 'github', scope: 'personal', authMode: 'key' },
    { id: 'personal-write', name: 'GitHub yazma anahtarım', provider: 'github', scope: 'personal', authMode: 'key' },
    { id: 'shared-write', name: 'GitHub ekip anahtarı', provider: 'github', scope: 'project', authMode: 'key' },
    { id: 'azure', name: 'Azure DevOps', provider: 'azure-devops', scope: 'project', authMode: 'key' },
  ]
  const submissions = new Map(projects.map(project => [project.id, []]))
  const page = await browser.newPage({ viewport: { width: 1330, height: 875 } })
  page.setDefaultTimeout(8_000)

  try {
    await page.route('**/api/**', route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'weather-user', username: 'weather-user', isAdmin: true })
      if (path === '/api/projects') return reply(projects)
      const project = projects.find(project => path.startsWith(`/api/projects/${project.id}/`))
      const resource = path.split('/').at(-1)
      if (resource === 'connections') return reply(credentials)
      if (resource === 'agent-profiles' || resource === 'members') return reply([])
      if (project) {
        const drafts = submissions.get(project.id)
        if (resource === 'flows') {
          if (request.method() !== 'POST') return reply(drafts)
          const flow = { ...request.postDataJSON(), id: `${project.id}-${drafts.length + 1}`, revision: 1 }
          drafts.push(flow)
          return reply(flow, 201)
        }
        const draft = drafts.find(flow => flow.id === resource)
        if (draft) return reply(draft)
      }
      return reply({ error: `Unexpected fixture request ${request.method()} ${path}` }, 500)
    })

    const dialog = page.getByRole('dialog', { name: 'Akış oluştur', exact: true })
    const chooser = dialog.getByRole('combobox', { name: 'Başlangıç şablonu' })
    const writeConnection = dialog.getByRole('combobox', { name: 'GitHub yazma bağlantısı (isteğe bağlı)', exact: true })
    const library = page.getByRole('link', { name: 'Akışlar', exact: true })
    const draftPR = 'Taslak çekme isteği aç'
    const diff = 'Farkı teslim et'
    const chooseProject = project => page.getByLabel('Proje', { exact: true }).selectOption(project.id)
    const openDialog = async () => {
      await page.getByRole('button', { name: 'Akış oluştur', exact: true }).click()
      await chooser.selectOption({ label: name })
      await openStep(dialog, 'Ayarlar')
    }
    const submit = async (project, mode, config, binding) => {
      const drafts = submissions.get(project.id)
      const nextId = `${project.id}-${drafts.length + 1}`
      await dialog.getByRole('button', { name: 'Taslak oluştur', exact: true }).click()
      await page.waitForURL(url => url.searchParams.get('flow') === nextId)
      const flow = drafts.at(-1)
      const deliver = flow.graph.nodes.find(node => node.type === 'deliver')
      assert.equal(flow.name, name)
      assert.equal(deliver.label, mode === 'draft-pr' ? draftPR : diff)
      assert.deepEqual(deliver.config, { mode, ...config })
      assert.deepEqual(flow.graph.nodes.map(node => node.type), ['trigger', 'council', 'coder', 'test', 'reviewer', 'deliver'])
      assert.deepEqual(flow.graph.edges, [
        { source: 'trigger', target: 'council' }, { source: 'council', target: 'coder' },
        { source: 'coder', target: 'test' }, { source: 'test', target: 'reviewer' },
        { source: 'reviewer', target: 'deliver' },
      ])
      assert.ok(flow.graph.nodes.every(node => !Object.hasOwn(node.config, 'sourceConnection')))
      assert.deepEqual(flow.connectionIds, binding ? { delivery: binding } : undefined)
    }

    await page.goto(new URL(`/?project=${owner.id}`, base).href)
    const templateCard = page.getByRole('button', { name: /WeatherForecast .NET.*GitHub’da taslak çekme isteği açar/ })
    await templateCard.click()
    await dialog.getByText(/GitHub’da taslak çekme isteği açar/).waitFor()
    await openStep(dialog, 'Ayarlar')
    assert.equal(await writeConnection.inputValue(), '')
    assert.ok((await writeConnection.getByRole('option').allTextContents()).includes('GitHub ekip anahtarı (Proje)'))
    assert.equal(await writeConnection.getByRole('option', { name: /depo erişimi|Azure DevOps/ }).count(), 0)
    await submit(owner, 'draft-pr', { connection: 'delivery', base: 'release/weather' })
    await page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption({ label: draftPR })
    assert.equal(await page.getByLabel('Hedef dal', { exact: true }).inputValue(), 'release/weather')

    await library.click()
    await page.getByText('Başlangıç şablonları', { exact: true }).click()
    await templateCard.click()
    assert.equal(await chooser.inputValue(), 'weather')
    await openStep(dialog, 'Ayarlar')
    await writeConnection.selectOption('shared-write')
    await submit(owner, 'draft-pr', { connection: 'delivery', base: 'release/weather' }, 'shared-write')

    await chooseProject(member)
    await openDialog()
    assert.equal(await writeConnection.inputValue(), '')
    assert.equal(await writeConnection.getByRole('option', { name: /depo erişimi|ekip anahtarı|Azure DevOps/ }).count(), 0)
    await writeConnection.selectOption('personal-write')
    await submit(member, 'draft-pr', { connection: 'delivery' }, 'personal-write')

    await chooseProject(shortRef)
    await openDialog()
    assert.equal(await dialog.getByLabel('Hedef dal', { exact: true }).inputValue(), 'release/short')
    await submit(shortRef, 'draft-pr', { connection: 'delivery', base: 'release/short' })

    await chooseProject(tagRef)
    await openDialog()
    const targetBranch = dialog.getByLabel('Hedef dal', { exact: true })
    assert.equal(await targetBranch.getAttribute('required'), '')
    assert.equal(await targetBranch.inputValue(), '')
    await dialog.getByRole('button', { name: 'Taslak oluştur', exact: true }).click()
    assert.equal(submissions.get(tagRef.id).length, 0)
    await targetBranch.fill('release/v1')
    await submit(tagRef, 'draft-pr', { connection: 'delivery', base: 'release/v1' })

    await chooseProject(local)
    await page.getByRole('button', { name: /WeatherForecast .NET.*indirilebilir kod farkı üretir/ }).click()
    await dialog.getByText(/indirilebilir kod farkı üretir/).waitFor()
    await openStep(dialog, 'Ayarlar')
    assert.equal(await writeConnection.count(), 0)
    await submit(local, 'diff')

    await chooseProject(empty)
    await openDialog()
    await dialog.getByRole('button', { name: 'Proje ayarları', exact: true }).click()
    await page.waitForURL(url => url.searchParams.get('view') === 'settings' && url.searchParams.get('settings') === 'source')
    const source = page.getByRole('dialog', { name: 'Kod kaynağını değiştir', exact: true })
    await source.getByText('HTTPS adresi, yerel klasör veya eski GitHub bağlantısı', { exact: true }).click()
    assert.equal(await source.getByRole('combobox', { name: 'Kaynak türü', exact: true }).inputValue(), 'empty')
    assert.equal(await dialog.count(), 0)
    await source.getByRole('button', { name: 'Pencereyi kapat' }).click()
    const summary = page.getByRole('region', { name: 'Varsayılan kod kaynağı', exact: true })
    await summary.getByRole('paragraph').and(summary.getByText('Boş proje', { exact: true })).waitFor()
    await library.click()
    await openDialog()
    await submit(empty, 'diff')
    console.log('PASS: GitHub draft PR preview and template POST, explicit personal binding, branch targeting, and local/empty diff delivery.')
  } finally {
    await page.close()
  }
}

module.exports = { weatherTemplateSmoke }
