const assert = require('node:assert/strict')

async function githubSourceSmoke(browser, base) {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } })
  try {
    const page = await context.newPage()
    const project = {
      id: 'github-project', name: 'Platform deposu', role: 'owner',
      source: { kind: 'git', location: 'https://github.com/sample-team/platform.git', ref: 'main' },
    }
    const connections = [
      { id: 'existing-gh', name: 'Eski GitHub', provider: 'github', scope: 'personal', authMode: 'key' },
      { id: 'copilot-model', name: 'Copilot hesabı', provider: 'copilot', scope: 'personal', authMode: 'device' },
    ]
    const url = new URL(`/?project=${project.id}&view=connections`, base)
    const accessPath = `/api/projects/${project.id}/github-source`
    const verified = { repository: 'sample-team/platform', revision: 'a'.repeat(40) }
    const attempts = []
    let connectionId = null
    await context.route(url => url.host === 'github.com', route => route.fulfill({ body: 'GitHub page fixture' }))
    await page.route('**/api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'owner', username: 'owner', isAdmin: true })
      if (path === '/api/projects') return reply([project])
      if (path === accessPath && req.method() === 'GET') return reply({ source: project.source, connectionId })
      if (path === `${accessPath}/app`) return reply({ installUrl: null })
      if (path === accessPath || path === `${accessPath}/check`) {
        const payload = req.postDataJSON()
        assert.deepEqual(payload.source, project.source)
        attempts.push({ method: req.method(), connectionId: payload.connectionId })
        if (payload.connectionId === null) return reply({ error: 'Bu depo özel olabilir. Bir GitHub bağlantısı seçin.' }, 422)
        if (payload.connectionId === 'existing-gh' && req.method() === 'PUT')
          return reply({ error: 'GitHub anahtarının depo okuma izni yok.' }, 422)
        if (req.method() === 'PUT') connectionId = payload.connectionId
        return reply(verified)
      }
      if (path.endsWith('/connections')) {
        if (req.method() === 'GET') return reply(connections)
        assert.deepEqual(req.postDataJSON(), { name: 'Depo okuma', scope: 'personal', provider: 'github', secret: 'fixture-pat' })
        const added = { id: 'new-gh', name: 'Depo okuma', scope: 'personal', provider: 'github', authMode: 'key' }
        connections.push(added)
        return reply(added, 201)
      }
      if (path.endsWith('/source') && req.method() === 'PUT') {
        project.source = req.postDataJSON()
        return reply(project)
      }
      return reply([])
    })

    await page.goto(url.href)
    const button = name => page.getByRole('button', { name, exact: true })
    const access = page.getByRole('region', { name: 'GitHub depo erişimi', exact: true })
    const choice = access.getByRole('combobox', { name: 'Depo okuma bağlantısı' })
    const legacy = () => access.getByText('Anahtar kullan veya herkese açık depoyu seç', { exact: true }).click()
    await page.getByText('Gelişmiş bağlantı ayarları', { exact: true }).click()
    await button('GitHub erişimini ayarla').click()
    await button('GitHub ile bağlan').waitFor()
    await legacy()
    await choice.waitFor()
    assert.ok(await button('Doğrula ve kaydet').isDisabled())
    assert.equal(await choice.getByRole('option', { name: /Copilot/ }).count(), 0)
    assert.deepEqual(attempts, [])

    await choice.selectOption('public')
    await button('Erişimi sına').click()
    await access.getByRole('alert').getByText(/Bu depo özel olabilir/).waitFor()
    assert.deepEqual(attempts, [{ method: 'POST', connectionId: null }])

    await choice.selectOption('existing-gh')
    assert.equal(await access.getByRole('alert').count(), 0)
    await button('Erişimi sına').click()
    await access.getByText(/Uygulamak için seçimi kaydedin/).waitFor()
    assert.equal(connectionId, null)
    await button('Doğrula ve kaydet').click()
    await access.getByRole('alert').getByText(/GitHub anahtarının depo okuma izni yok/).waitFor()
    assert.equal(await access.getByText(/Uygulamak için seçimi kaydedin/).count(), 0)
    assert.equal(connectionId, null)

    await button('GitHub bağlantısı ekle').click()
    const connect = page.getByRole('dialog', { name: 'GitHub bağlantısı ekle', exact: true })
    await connect.waitFor()
    await page.keyboard.press('Escape')
    assert.equal(await choice.inputValue(), 'existing-gh')
    await button('GitHub bağlantısı ekle').click()
    const tokenLink = new URL(await connect.getByRole('link', { name: 'GitHub okuma anahtarı oluştur' }).getAttribute('href'))
    assert.equal(tokenLink.origin, 'https://github.com')
    assert.equal(tokenLink.searchParams.get('target_name'), 'sample-team')
    assert.equal(tokenLink.searchParams.get('contents'), 'read')
    await connect.getByText('sample-team/platform', { exact: true }).waitFor()
    assert.equal(await connect.getByLabel('Sağlayıcı').inputValue(), 'github')
    assert.ok(await connect.getByLabel('Sağlayıcı').isDisabled())
    await connect.getByLabel('Bağlantı adı').fill('Depo okuma')
    await connect.getByLabel('Erişim anahtarı').fill('fixture-pat')
    await connect.getByRole('button', { name: 'Bağlantıyı kaydet', exact: true }).click()
    await connect.waitFor({ state: 'hidden' })
    await choice.getByRole('option', { name: /Depo okuma/ }).waitFor({ state: 'attached' })
    assert.equal(await choice.inputValue(), 'new-gh')
    assert.equal(connectionId, null)
    await button('Doğrula ve kaydet').click()
    await access.getByText(/Seçiminiz yeni manuel çalıştırmalarınıza uygulanacak/).waitFor()
    assert.equal(connectionId, 'new-gh')

    const settings = new URL(page.url())
    await page.reload()
    await legacy()
    await choice.waitFor()
    assert.equal(await choice.inputValue(), 'new-gh')
    const advancedSource = () => page.getByText('HTTPS adresi, yerel klasör veya eski GitHub bağlantısı', { exact: true }).click()
    await button('Kaynağı değiştir').click()
    await advancedSource()
    const sourceRef = page.getByLabel('Dal, etiket veya commit (isteğe bağlı)')
    await sourceRef.fill('next')
    await access.waitFor({ state: 'hidden' })
    await page.getByText(/önce kaynağı kaydedin/).waitFor()
    connectionId = null
    await button('Kaynağı kaydet').click()
    await legacy()
    await choice.waitFor()
    assert.equal(await choice.inputValue(), '')
    await access.getByText('sample-team/platform · next', { exact: true }).waitFor()

    await button('Kaynağı değiştir').click()
    await advancedSource()
    const createLink = page.getByRole('link', { name: 'GitHub’da depo oluştur', exact: true })
    const createUrl = new URL(await createLink.getAttribute('href'))
    assert.equal(createUrl.origin, 'https://github.com')
    assert.equal(createUrl.pathname, '/new')
    assert.equal(createUrl.searchParams.get('visibility'), 'private')
    await page.getByText(/ilk commit’i oluşturun/).waitFor()
    const popup = context.waitForEvent('page')
    await createLink.click()
    const github = await popup
    await github.waitForURL(createUrl.href)
    assert.equal(page.url(), settings.href)
    await github.close()
    await page.getByRole('dialog', { name: 'Kod kaynağını değiştir', exact: true }).getByRole('button', { name: 'Pencereyi kapat' }).click()
    await button('Proje oluştur').click()
    const projectDialog = page.getByRole('dialog', { name: 'Proje oluştur', exact: true })
    const createFromDialog = projectDialog.getByRole('link', { name: 'GitHub’da depo oluştur', exact: true })
    const projectPopup = context.waitForEvent('page')
    await createFromDialog.click()
    await (await projectPopup).close()
    await projectDialog.getByLabel('HTTPS depo adresi').waitFor()
    assert.equal(await projectDialog.getByLabel('Kaynak türü').inputValue(), 'git')
    await page.keyboard.press('Escape')
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    assert.deepEqual(attempts, [
      { method: 'POST', connectionId: null },
      { method: 'POST', connectionId: 'existing-gh' },
      { method: 'PUT', connectionId: 'existing-gh' },
      { method: 'PUT', connectionId: 'new-gh' },
    ])
    console.log('PASS: GitHub access setup, explicit token selection, verification and save errors, source changes, and private repository creation link.')
  } finally {
    await context.close()
  }
}

module.exports = { githubSourceSmoke }
