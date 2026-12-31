const assert = require('node:assert/strict')
const { openStep, nextStep } = require('./steps.cjs')

async function repositoryGrantsSmoke(browser, base) {
  const project = { id: 'grants', name: 'Depo izinleri', role: 'owner', source: { kind: 'empty', location: '' } }
  const repo = { kind: 'git', location: 'https://github.com/fixture/catalog.git' }
  const oauth = { id: 'oauth', name: 'Tarayıcı hesabı', provider: 'github', scope: 'project', authMode: 'oauth' }
  const secondAccount = { ...oauth, id: 'other-oauth', name: 'Diğer GitHub hesabı' }
  const catalog = 'fixture/catalog'
  const longRepository = `${'O'.repeat(39)}/${'r'.repeat(100)}`
  const another = { id: 'wrong-repo', name: 'Başka depo', kind: 'repository', provider: 'github', connectionId: oauth.id,
    source: { kind: 'git', location: 'https://github.com/fixture/other.git' }, config: { purposes: ['pull-request'] } }
  const readOnly = { id: 'only-read', name: 'Yalnızca okuma', kind: 'repository', provider: 'github', connectionId: oauth.id,
    source: repo, config: { purposes: ['checkout'] } }
  const resources = [another, readOnly], drafts = [], sourceSaves = [], resourceSaves = [], graphSaves = []
  const page = await browser.newPage({ viewport: { width: 1250, height: 850 } })
  page.setDefaultTimeout(10_000)
  try {
    await page.route('**/api/**', route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'admin', username: 'fixture-admin', isAdmin: true })
      if (path === '/api/projects') return reply([project])
      if (path.endsWith('/connections')) return reply([oauth, secondAccount])
      if (path.endsWith('/integrations/discover') && request.method() === 'POST') {
        assert.deepEqual(request.postDataJSON(), { connectionId: oauth.id, kind: 'repositories', context: {} })
        return reply({ items: [catalog, longRepository].map(repository => ({ id: repository, label: repository, config: { repository } })), hasMore: false })
      }
      if (path.endsWith('/integrations/resources')) {
        if (request.method() === 'GET') return reply(resources)
        const saved = request.postDataJSON()
        resourceSaves.push(saved)
        resources.push({ ...saved, id: resourceSaves.length === 1 ? 'catalog-grant' : `grant-${resourceSaves.length}`,
          source: { kind: 'git', location: `https://github.com/${saved.config.repository}.git` } })
        return reply(resources.at(-1), 201)
      }
      if (path.endsWith('/source') && request.method() === 'PUT') {
        sourceSaves.push(request.postDataJSON())
        project.source = { ...repo, repositoryGrantId: sourceSaves.at(-1).repositoryGrantId }
        return reply(project)
      }
      if (path.endsWith('/flows')) {
        if (request.method() === 'GET') return reply(drafts)
        graphSaves.push(request.postDataJSON())
        drafts.push({ ...graphSaves.at(-1), id: `weather-${drafts.length + 1}`, revision: 1 })
        return reply(drafts.at(-1), 201)
      }
      if (path.includes('/flows/weather-')) return reply(drafts.find(draft => draft.id === path.split('/').at(-1)))
      if (path.endsWith('/connection-defaults')) return reply({ personal: {}, shared: {} })
      return reply([])
    })
    const button = name => page.getByRole('button', { name, exact: true })
    const link = name => page.getByRole('link', { name, exact: true })
    const chooseWeather = async () => {
      await button('Akış oluştur').click()
      await page.getByRole('combobox', { name: 'Başlangıç şablonu' }).selectOption('weather')
      await openStep(page.getByRole('dialog', { name: 'Akış oluştur' }), 'Ayarlar')
    }
    await page.goto(new URL(`/?project=${project.id}&view=resources`, base).href)
    const form = page.getByRole('dialog', { name: 'Proje kaynağı ekle' })
    const select = name => form.getByRole('combobox', { name, exact: true })
    const name = form.getByRole('textbox', { name: 'Kaynak adı', exact: true })
    const repository = form.getByRole('textbox', { name: 'Depo', exact: true })
    const picker = select('GitHub deposu bul')
    const writePermission = form.getByRole('checkbox', { name: /çekme isteği yazmaya/ })
    const openGrant = async () => {
      await button('Kaynak ekle').click()
      await select('Kaynak türü').selectOption('repository')
      await select('Bağlantı').selectOption(oauth.id)
      await nextStep(form)
    }
    await openGrant()
    await button('GitHub deposu bul').click()
    await picker.selectOption(catalog)
    assert.equal(await name.inputValue(), catalog)
    await picker.selectOption(longRepository)
    assert.equal(await name.inputValue(), longRepository.slice(0, 120))
    await openStep(form, 'Kaynak')
    await select('Bağlantı').selectOption(secondAccount.id)
    await nextStep(form)
    assert.equal(await name.inputValue(), '')
    assert.equal(await repository.inputValue(), '')
    assert.equal(await picker.count(), 0)
    await openStep(form, 'Kaynak')
    await select('Bağlantı').selectOption(oauth.id)
    await nextStep(form)
    await button('GitHub deposu bul').click()
    await picker.selectOption(catalog)
    await repository.fill('Fixture/Manual')
    assert.equal(await name.inputValue(), 'Fixture/Manual')
    assert.equal(await picker.inputValue(), '')
    await picker.selectOption(catalog)
    assert.equal(await name.inputValue(), catalog)
    assert.equal(resourceSaves.length, 0)
    assert.equal(await writePermission.isChecked(), false)
    await writePermission.check()
    await button('Kaynağı kaydet').click()
    await page.getByRole('heading', { name: catalog, exact: true }).waitFor()
    assert.deepEqual(resourceSaves[0], { name: catalog, kind: 'repository', provider: 'github', connectionId: oauth.id,
      config: { repository: catalog, purposes: ['checkout', 'pull-request'] } })

    await openGrant()
    await button('GitHub deposu bul').click()
    await picker.selectOption(longRepository)
    await name.fill('Geçici ad')
    await name.clear()
    assert.equal(await name.getAttribute('placeholder'), longRepository.slice(0, 120))
    await button('Kaynağı kaydet').click()
    await page.getByRole('heading', { name: longRepository.slice(0, 120), exact: true }).waitFor()
    assert.deepEqual(resourceSaves[1], { name: longRepository.slice(0, 120), kind: 'repository', provider: 'github', connectionId: oauth.id,
      config: { repository: longRepository, purposes: ['checkout'] } })

    await openGrant()
    await repository.fill('Fixture/Manual')
    await openStep(form, 'Kaynak')
    await select('Sağlayıcı').selectOption('azure-devops')
    // The name is on the next step, which stays closed until a connection is chosen.
    const hiddenName = form.getByLabel('Kaynak adı', { exact: true })
    assert.equal(await hiddenName.inputValue(), '')
    assert.equal(await hiddenName.getAttribute('required'), '')
    await select('Sağlayıcı').selectOption('github')
    await select('Bağlantı').selectOption(oauth.id)
    await nextStep(form)
    await name.fill('Elle girilen depo')
    await button('GitHub deposu bul').click()
    await picker.selectOption(catalog)
    assert.equal(await name.inputValue(), 'Elle girilen depo')
    await repository.fill('Fixture/Manual')
    await button('Kaynağı kaydet').click()
    await page.getByRole('heading', { name: 'Elle girilen depo', exact: true }).waitFor()
    assert.deepEqual(resourceSaves[2], { name: 'Elle girilen depo', kind: 'repository', provider: 'github', connectionId: oauth.id,
      config: { repository: 'Fixture/Manual', purposes: ['checkout'] } })

    await link('Akışlar').click()
    await chooseWeather()
    await button('Depo seç').click()
    await page.getByRole('combobox', { name: 'Depo okuma izni', exact: true }).selectOption('catalog-grant')
    const write = page.getByRole('combobox', { name: 'Çekme isteği yazma izni', exact: true })
    assert.equal(await write.getByRole('option', { name: /Başka depo/ }).count(), 0)
    assert.equal(await write.getByRole('option', { name: /Yalnızca okuma/ }).count(), 0)
    await button('Taslak oluştur').click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'weather-1')
    assert.deepEqual(graphSaves[0].graph.nodes[0].config, { repositoryGrantId: 'catalog-grant' })
    assert.deepEqual(graphSaves[0].graph.nodes.at(-1).config, { mode: 'draft-pr' })
    assert.equal(graphSaves[0].connectionIds, undefined)

    await link('Proje ayarları').click()
    await button('Kaynağı değiştir').click()
    await page.getByRole('combobox', { name: 'Kayıtlı depo okuma izni', exact: true }).selectOption('catalog-grant')
    assert.equal(await page.getByRole('textbox', { name: 'HTTPS depo adresi', exact: true }).count(), 0)
    await button('Kaynağı kaydet').click()
    await page.getByText('Kod kaynağı güncellendi.', { exact: true }).waitFor()
    assert.deepEqual(sourceSaves, [{ kind: 'git', repositoryGrantId: 'catalog-grant' }])
    await link('Akışlar').click()
    await chooseWeather()
    await button('Taslak oluştur').click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'weather-2')
    assert.deepEqual(graphSaves[1].graph.nodes[0].config, {})
    assert.deepEqual(graphSaves[1].graph.nodes.at(-1).config, { mode: 'draft-pr' })
    console.log('PASS: GitHub repository resource names, OAuth discovery, separate purposes, matching write grant and URL-free workflow/project inheritance.')
  } finally {
    await page.close()
  }
}

module.exports = { repositoryGrantsSmoke }
