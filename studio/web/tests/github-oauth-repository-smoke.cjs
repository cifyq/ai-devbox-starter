const assert = require('node:assert/strict')
const { openStep } = require('./steps.cjs')

async function githubOAuthRepositorySmoke(browser, base) {
  const project = { id: 'github-oauth-picker', name: 'Depo seçimi', role: 'owner', source: { kind: 'empty', location: '' } }
  const account = { id: 'browser-account', name: 'GitHub ekip hesabı', provider: 'github', scope: 'project', authMode: 'oauth' }
  const secondAccount = { ...account, id: 'second-account', name: 'Diğer GitHub hesabı' }
  const personalAccount = { ...account, id: 'personal-account', name: 'Kişisel GitHub hesabı', scope: 'personal' }
  const projectKey = { ...account, id: 'project-key', name: 'Proje deposunun anahtarı', authMode: 'key' }
  const workflowKey = { ...projectKey, id: 'workflow-key', name: 'Akış deposunun anahtarı' }
  const path = `/api/projects/${project.id}`
  const saves = []
  const discovery = []
  let connections = [account]
  let listSingleRepository = false
  let holdLegacyPage
  const source = repository => ({ kind: 'git', location: `https://github.com/${repository}.git` })
  const grant = (id, repository, options = {}) => ({ id, name: repository, kind: 'repository', provider: 'github',
    connectionId: account.id, config: { repository, purposes: ['checkout', 'pull-request'] }, source: source(repository), ...options })
  const readOnly = grant('read', 'team/widgets', { config: { repository: 'team/widgets', purposes: ['checkout'] } })
  const unrelated = [grant('wrong-repo', 'team/other'), grant('wrong-account', 'team/widgets', { connectionId: 'other-account' }),
    grant('wrong-scope', 'team/widgets', { ownerId: 'owner' })]
  const resources = [readOnly, ...unrelated]
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  page.setDefaultTimeout(8_000)
  try {
    await page.route('**/api/**', async route => {
      const request = route.request()
      const url = new URL(request.url())
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (url.pathname === '/api/auth/me') return reply({ id: 'owner', username: 'owner', isAdmin: true })
      if (url.pathname === '/api/projects') return reply([project])
      if (url.pathname === `${path}/connections`) return reply(connections)
      if (url.pathname === `${path}/connection-defaults`) return reply({ personal: {}, shared: {} })
      if (url.pathname === `${path}/github-source`) return reply({ source: project.source, connectionId: projectKey.id })
      if (url.pathname === `${path}/github-repositories`) {
        const projectAccount = url.searchParams.get('connectionId') === projectKey.id
        const firstPage = url.searchParams.get('page') === '1'
        const entry = fullName => ({ fullName, defaultBranch: 'main' })
        if (projectAccount) return reply({ repositories: [entry('team/another'), entry('team/project')], hasMore: false })
        if (firstPage) return reply({ repositories: [entry('team/first-page')], hasMore: true })
        await holdLegacyPage
        return reply({ repositories: [entry('team/other'), entry('team/workflow')], hasMore: false })
      }
      if (url.pathname === `${path}/integrations/discover`) {
        const data = request.postDataJSON()
        discovery.push(data)
        const item = repository => ({ id: repository, label: repository, config: { repository } })
        if (data.connectionId === secondAccount.id) return reply({ items: [], hasMore: false })
        if (listSingleRepository) return reply({ items: [item('team/single')], hasMore: false })
        return data.cursor ? reply({ items: [item('team/widgets'), item('team/new')], hasMore: false })
          : reply({ items: [item('team/widgets'), item('../not-a-repository')], hasMore: true, nextCursor: 'opaque-next' })
      }
      if (url.pathname === `${path}/integrations/resources` && request.method() === 'POST') {
        const data = request.postDataJSON()
        saves.push(data)
        const saved = grant('added', data.config.repository, data)
        resources.push(saved)
        return reply(saved, 201)
      }
      if (url.pathname === `${path}/integrations/resources`) return reply(resources)
      return reply([])
    })

    const openWorkflow = async (templateId = 'github-issue') => {
      await page.goto(new URL(`/?project=${project.id}`, base).href)
      await page.getByRole('button', { name: 'Akış oluştur', exact: true }).click()
      await page.getByLabel('Başlangıç şablonu').selectOption(templateId)
      if (templateId === 'empty') await page.getByLabel('Akış adı').fill('Boş akış')
      await openStep(page.getByRole('dialog', { name: 'Akış oluştur' }), 'Ayarlar')
    }
    const dialog = page.getByRole('dialog', { name: 'Akış oluştur' })
    const sourceField = dialog.getByRole('region', { name: 'Akış deposu', exact: true })
    const chooser = sourceField.getByRole('region', { name: 'GitHub hesabından depo seç', exact: true })
    const repo = chooser.getByRole('combobox', { name: 'GitHub deposu', exact: true })
    const change = sourceField.getByRole('button', { name: 'Değiştir', exact: true })
    const chooseRepository = sourceField.getByRole('button', { name: 'Depo seç', exact: true })
    const accountSelect = chooser.getByRole('combobox', { name: 'GitHub hesabı', exact: true })
    const create = chooser.getByRole('button', { name: 'Depo izni oluştur ve seç' })
    const useSaved = chooser.getByRole('button', { name: 'Kayıtlı depo iznini kullan' })
    await openWorkflow()
    await chooseRepository.click()
    await repo.waitFor()
    assert.equal(await accountSelect.count(), 0)
    assert.deepEqual(discovery, [{ connectionId: account.id, kind: 'repositories', context: {} }])
    assert.equal(await repo.inputValue(), '', 'A single repository on a partial page is not a default.')
    assert.equal(await repo.getByRole('option', { name: /not-a-repository/ }).count(), 0)
    await repo.selectOption('team/widgets')
    await chooser.getByRole('button', { name: 'Daha fazla depo göster' }).click()
    await repo.getByRole('option', { name: 'team/new', exact: true }).waitFor({ state: 'attached' })
    assert.deepEqual(discovery[1], { connectionId: account.id, kind: 'repositories', context: {}, cursor: 'opaque-next' })
    assert.equal(await repo.getByRole('option', { name: 'team/widgets', exact: true }).count(), 1)
    assert.equal(await repo.inputValue(), 'team/widgets', 'Pagination keeps a repository selected by the user.')
    assert.equal(saves.length, 0)
    await chooser.getByText('Depo okuma ve çekme isteği yazma · Proje kapsamı').waitFor()
    await create.evaluate(element => { element.click(); element.click() })
    await sourceField.getByText('team/widgets', { exact: true }).waitFor()
    assert.deepEqual(saves, [{ name: 'team/widgets', kind: 'repository', provider: 'github', connectionId: account.id,
      config: { repository: 'team/widgets', purposes: ['checkout', 'pull-request'] } }])
    assert.deepEqual(readOnly.config.purposes, ['checkout'])

    await change.click()
    await repo.waitFor()
    assert.equal(await repo.inputValue(), 'team/widgets', 'The existing workflow repository is preselected on reopening.')
    await useSaved.click()
    await chooser.waitFor({ state: 'hidden' })
    assert.equal(saves.length, 1)

    await change.click()
    await chooser.getByRole('button', { name: 'Daha fazla depo göster' }).click()
    await repo.selectOption('team/new')
    await create.waitFor()
    resources.push(grant('saved-elsewhere', 'team/new'))
    await create.click()
    await sourceField.getByText('team/new', { exact: true }).waitFor()
    assert.equal(saves.length, 1)

    listSingleRepository = true
    await openWorkflow()
    await chooseRepository.click()
    await repo.waitFor()
    assert.equal(await repo.inputValue(), 'team/single', 'A sole repository in a complete list is preselected.')
    await sourceField.getByText('Boş proje', { exact: true }).waitFor()
    await create.waitFor()
    assert.equal(saves.length, 1, 'A preselection never creates a grant.')
    await repo.selectOption('')
    await create.waitFor({ state: 'hidden' })
    assert.equal(await repo.inputValue(), '')

    listSingleRepository = false
    connections = [secondAccount, account, personalAccount]
    await openWorkflow('empty')
    await chooseRepository.click()
    await accountSelect.getByRole('option', { name: /Kişisel GitHub hesabı/ }).waitFor({ state: 'attached' })
    assert.equal(await accountSelect.inputValue(), '', 'Several eligible accounts require a choice when there is no matching grant.')
    assert.equal(await repo.count(), 0)

    project.source = { ...source('TEAM/Widgets'), ref: 'refs/heads/release', repositoryGrantId: 'added' }
    resources.push(grant('alternative-grant', 'team/widgets', { connectionId: secondAccount.id }))
    await openWorkflow()
    assert.equal(await change.getAttribute('aria-expanded'), 'false')
    await change.click()
    await repo.waitFor()
    assert.equal(await accountSelect.inputValue(), account.id, 'The effective source grant identifies the account even with another matching grant.')
    assert.equal(await accountSelect.getByRole('option', { name: /Kişisel/ }).count(), 0)
    assert.equal(await repo.inputValue(), 'team/widgets', 'The effective GitHub repository matches without regard to case.')
    await accountSelect.selectOption('')
    await repo.waitFor({ state: 'hidden' })
    await accountSelect.selectOption(secondAccount.id)
    await chooser.getByRole('status').getByText('Bu hesapta listelenen depo yok.').waitFor()
    assert.equal(await useSaved.count(), 0)
    await accountSelect.selectOption(account.id)
    await useSaved.click()
    await chooser.waitFor({ state: 'hidden' })
    await sourceField.getByText('Akışa özel depo', { exact: false }).waitFor()
    assert.equal(await dialog.getByLabel('Hedef dal', { exact: true }).inputValue(), 'release')
    assert.equal(saves.length, 1)

    connections = [personalAccount, { ...personalAccount, id: 'app-account', authMode: 'github_app' }]
    project.source = source('team/widgets')
    resources.length = 0
    const discoveryCount = discovery.length
    await openWorkflow()
    await sourceField.getByText(/GitHub Issue ile otomatik başlayan akışlar proje kapsamlı bir GitHub bağlantısı gerektirir/).waitFor()
    assert.equal(await change.getAttribute('aria-expanded'), 'false')
    await change.click()
    await sourceField.getByText('GitHub adresi gir', { exact: true }).waitFor()
    assert.equal(await chooser.count(), 0)
    assert.equal(discovery.length, discoveryCount)
    console.log('PASS: workflow GitHub account and repository defaults, explicit grants, pagination, retained reference, and Issue account scope.')

    connections = [projectKey, workflowKey]
    project.source = source('TEAM/Project')
    await openWorkflow()
    await change.click()
    const keyAccount = sourceField.getByRole('combobox', { name: 'GitHub depo bağlantısı', exact: true })
    const keyRepo = sourceField.getByRole('combobox', { name: 'GitHub deposu', exact: true })
    const useRepo = sourceField.getByRole('button', { name: 'Bu depoyu kullan', exact: true })
    const nextPage = sourceField.getByRole('button', { name: 'Sonraki sayfa', exact: true })
    const previousPage = sourceField.getByRole('button', { name: 'Önceki sayfa', exact: true })
    await keyRepo.waitFor()
    assert.equal(await keyAccount.inputValue(), projectKey.id)
    assert.equal(await keyRepo.inputValue(), 'team/project')
    await keyAccount.selectOption(workflowKey.id)
    await nextPage.click()
    await keyRepo.selectOption('team/workflow')
    await useRepo.click()
    await sourceField.getByText('team/workflow', { exact: true }).waitFor()

    await change.click()
    await nextPage.waitFor()
    assert.equal(await keyAccount.inputValue(), workflowKey.id, 'The workflow key outranks the project source key.')
    assert.equal(await keyRepo.inputValue(), '', 'The first page is partial and does not contain the effective repository.')
    let releaseLegacyPage
    holdLegacyPage = new Promise(resolve => { releaseLegacyPage = resolve })
    try {
      await nextPage.click()
      await keyRepo.waitFor({ state: 'hidden' })
      assert.equal(await useRepo.count(), 0, 'Pending discovery cannot confirm a selection from the previous page.')
    } finally {
      releaseLegacyPage()
      holdLegacyPage = undefined
    }
    await keyRepo.waitFor()
    assert.equal(await keyRepo.inputValue(), 'team/workflow', 'The effective repository is suggested on its later page.')
    await keyRepo.selectOption('team/other')
    await previousPage.click()
    await nextPage.click()
    await keyRepo.waitFor()
    assert.equal(await keyRepo.inputValue(), 'team/other', 'Returning to a page preserves the manual choice.')

    await sourceField.getByText('GitHub adresi gir', { exact: true }).click()
    await sourceField.getByRole('button', { name: 'Bu adresi kullan', exact: true }).click()
    await keyAccount.waitFor({ state: 'hidden' })
    await change.click()
    assert.equal(await keyAccount.inputValue(), '', 'An unrelated project preference does not choose an account for a manual workflow override.')
    assert.equal(await keyRepo.count(), 0)
    console.log('PASS: legacy workflow key preference, later-page repository suggestion, selection retention and unrelated project default isolation.')
  } finally {
    await page.close()
  }
}

module.exports = { githubOAuthRepositorySmoke }
