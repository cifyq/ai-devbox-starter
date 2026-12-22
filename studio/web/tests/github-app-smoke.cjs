const assert = require('node:assert/strict')

async function githubAppSmoke(browser, base) {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } })
  try {
    const project = {
      id: 'github-app-project', name: 'Özel depo', role: 'owner',
      source: { kind: 'git', location: 'https://github.com/sample-team/private-repo.git', ref: 'main' },
    }
    const user = { id: 'app-user', username: 'installer', isAdmin: true }
    const saved = { id: 'studio-app-grant', name: 'GitHub App sample-team/private-repo', provider: 'github', scope: 'personal', authMode: 'github_app' }
    const model = { id: 'model', name: 'Codex', provider: 'codex', scope: 'personal', authMode: 'key' }
    const key = { id: 'independent-github-key', name: 'Yedek okuma anahtarı', provider: 'github', scope: 'personal', authMode: 'key' }
    const origin = new URL(base).origin
    const settings = new URL(`/?project=${project.id}&view=settings&settings=github`, base)
    const connections = new URL(`/?project=${project.id}&view=connections`, base)
    const returned = new URL(`/github-app/return/${project.id}`, base)
    const installed = new URL(`/github-app/installed/${project.id}`, base)
    const projectPath = `/api/projects/${project.id}`
    const appPath = `${projectPath}/github-source/app`
    const registerUrl = 'https://github.com/organizations/sample-team/settings/apps/new?state=register-fixture'
    const installUrl = 'https://github.com/apps/devbox-studio-fixture/installations/new'
    const manifest = { redirect_url: returned.href, setup_url: installed.href, public: false, default_permissions: { contents: 'read' } }
    const steps = []
    let registered = false
    let verifiedRef
    let savedKeyRef
    let denied = false
    let finishGate
    let unsafeAction = false
    let preferenceUnavailable = false
    let listSavedApp = true
    const page = await context.newPage()
    page.setDefaultTimeout(8_000)
    await context.addCookies([{ name: 'studio_fixture', value: 'active', url: origin, sameSite: 'Strict', httpOnly: true }])
    await context.route('https://untrusted.test/**', route => {
      steps.push('unsafe navigation')
      return route.abort()
    })

    await page.route(`${origin}/github-app/**`, async route => {
      const url = new URL(route.request().url())
      if (url.pathname === returned.pathname && url.search) {
        const cookie = await route.request().headerValue('cookie')
        assert.ok(!cookie?.includes('studio_fixture='), 'The cross-site return must work without the initiating Strict cookie on the document request.')
      }
      await route.continue()
    })
    await context.route(url => url.origin === 'https://github.com', async route => {
      const req = route.request()
      const url = new URL(req.url())
      assert.equal(await req.headerValue('referer'), null)
      if (url.pathname.endsWith('/settings/apps/new')) {
        assert.equal(url.href, registerUrl)
        assert.equal(req.method(), 'POST')
        assert.deepEqual(JSON.parse(new URLSearchParams(req.postData()).get('manifest')), manifest)
        await route.fulfill({ contentType: 'text/html', body: `<a href="${returned.href}?code=short-lived-code&amp;state=register-fixture">Create GitHub App</a>` })
        return
      }
      assert.equal(url.origin + url.pathname, installUrl)
      const state = url.searchParams.get('state')
      assert.match(state, /^[a-f0-9]{32}$/)
      await route.fulfill({ contentType: 'text/html', body: `<a href="${installed.href}?installation_id=999&amp;setup_action=install&amp;state=${state}">Return to Studio</a>` })
    })
    await page.route('**/api/**', async route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply(user)
      if (path === '/api/projects') return reply([project])
      if (path === projectPath) return reply(project)
      if (path === `${projectPath}/github-source`) {
        if (preferenceUnavailable) return reply({ error: 'Kayıtlı erişim geçici olarak alınamadı.' }, 503)
        if (req.method() === 'PUT') {
          assert.deepEqual(req.postDataJSON(), { source: project.source, connectionId: key.id })
          savedKeyRef = project.source.ref
          steps.push(`save:key:${savedKeyRef}`)
          return reply({ repository: 'sample-team/private-repo', revision: 'a'.repeat(40) })
        }
        const connectionId = savedKeyRef === project.source.ref ? key.id : verifiedRef === project.source.ref ? saved.id : null
        return reply({ source: project.source, connectionId })
      }
      if (path === appPath) return reply({ installUrl: registered ? installUrl : null, canReset: registered && !verifiedRef })
      if (path === `${appPath}/start`) {
        assert.deepEqual(req.postDataJSON(), { source: project.source, ownerType: 'organization' })
        steps.push('start')
        return reply({ action: unsafeAction ? 'https://untrusted.test/settings/apps/new?state=fixture' : registerUrl, manifest })
      }
      if (path === `${appPath}/convert`) {
        assert.equal(req.method(), 'POST')
        assert.equal(await req.headerValue('origin'), origin)
        assert.match(await req.headerValue('cookie'), /studio_fixture=active/)
        assert.equal(await req.headerValue('referer'), null)
        assert.deepEqual(req.postDataJSON(), { state: 'register-fixture', code: 'short-lived-code' })
        assert.equal(page.url(), returned.href)
        steps.push('convert')
        registered = true
        return reply({ installUrl, canReset: true })
      }
      if (path === `${appPath}/finish`) {
        const { source } = req.postDataJSON()
        assert.deepEqual(req.postDataJSON(), { source: project.source })
        steps.push(`finish:${source.ref}`)
        await finishGate
        if (denied) return reply({ error: 'GitHub uygulamasının bu depoya okuma izni yok.' }, 422)
        verifiedRef = source.ref
        savedKeyRef = undefined
        return reply({ connectionId: saved.id, repository: 'sample-team/private-repo', revision: 'a'.repeat(40) })
      }
      if (path === `${appPath}/reset`) {
        assert.deepEqual(req.postDataJSON(), { source: project.source, installUrl })
        steps.push('reset')
        registered = false
        return route.fulfill({ status: 204 })
      }
      if (path === `${projectPath}/connections`) return reply(verifiedRef && listSavedApp ? [model, saved, key] : [model, key])
      if (path === `${projectPath}/connections/${saved.id}` && req.method() === 'DELETE') {
        steps.push('delete')
        registered = false
        verifiedRef = undefined
        return route.fulfill({ status: 204 })
      }
      if (path === `${projectPath}/flows/generate`) {
        if (preferenceUnavailable) {
          assert.deepEqual(req.postDataJSON(), { brief: 'Özel depoda test akışı', connectionId: model.id, sourceConnectionId: key.id })
          steps.push('generate:key')
          return reply({ error: 'Fixture model unavailable' }, 422)
        }
        assert.deepEqual(req.postDataJSON(), { brief: 'Özel depoda test akışı', connectionId: model.id })
        steps.push('generate')
        return reply({ id: 'generated-app-flow' }, 201)
      }
      return reply([])
    })

    const button = name => page.getByRole('button', { name, exact: true })
    const access = page.getByRole('region', { name: 'GitHub depo erişimi', exact: true })
    await page.goto(settings.href)
    await button('GitHub ile bağlan').waitFor()
    assert.equal(await page.getByLabel('Erişim anahtarı').count(), 0)
    await access.getByLabel('GitHub’da deponun sahibi kim?').selectOption('organization')
    unsafeAction = true
    await button('GitHub ile bağlan').click()
    await access.getByRole('alert').getByText('GitHub bağlantı adresi doğrulanamadı.').waitFor()
    assert.equal(page.url(), settings.href)
    unsafeAction = false
    await button('GitHub ile bağlan').click()
    await page.waitForURL(registerUrl)
    await page.getByRole('link', { name: 'Create GitHub App' }).click()
    await button('GitHub’da yükle').waitFor()
    assert.deepEqual(steps, ['start', 'start', 'convert'])
    assert.ok(page.url().startsWith(settings.href))
    await access.getByText('Only select repositories', { exact: true }).waitFor()
    await page.reload()
    await button('Bağlantıyı tamamla').waitFor()
    await button('GitHub’da yükle').click()
    await page.waitForURL(url => url.origin + url.pathname === installUrl)
    await page.getByRole('link', { name: 'Return to Studio' }).click()
    await access.getByText(/GitHub uygulaması bağlı/).waitFor()
    assert.deepEqual(steps, ['start', 'start', 'convert', 'finish:main'])

    denied = true
    let releaseFinish
    finishGate = new Promise(resolve => { releaseFinish = resolve })
    await button('Erişimi yeniden doğrula').click()
    await access.getByText('GitHub bağlantısı kontrol ediliyor…', { exact: true }).waitFor()
    assert.equal(await access.locator('.feedback.success').count(), 0)
    releaseFinish()
    finishGate = undefined
    await access.getByRole('alert').getByText(/bu depoya okuma izni yok/).waitFor()
    assert.equal(await access.locator('.feedback.success').count(), 0)
    assert.equal(verifiedRef, 'main')
    await button('Studio bağlantısını kaldır').click()
    const removal = page.getByRole('dialog', { name: 'Bağlantıyı kaldır', exact: true })
    await removal.getByText(new RegExp(saved.name)).waitFor()
    await page.keyboard.press('Escape')
    await removal.waitFor({ state: 'hidden' })
    denied = false
    await button('Erişimi yeniden doğrula').click()
    await access.getByText(/erişimi doğrulandı ve kaydedildi/).waitFor()
    assert.equal(await access.getByRole('alert').count(), 0)
    assert.equal(await button('Studio bağlantısını kaldır').count(), 0)

    const flows = new URL(`/?project=${project.id}`, base)
    const generation = page.getByRole('dialog', { name: 'Ajanla akış oluştur' })
    const sourceChoice = generation.getByRole('combobox', { name: 'Depo okuma bağlantısı' })
    const savedOption = sourceChoice.getByRole('option', { name: 'Projede doğrulanan GitHub bağlantısını kullan' })
    await page.goto(flows.href)
    await button('Ajanla akış oluştur').click()
    await savedOption.waitFor({ state: 'attached' })
    assert.equal(await sourceChoice.inputValue(), 'saved')
    await page.keyboard.press('Escape')

    preferenceUnavailable = true
    listSavedApp = false
    await page.goto(flows.href)
    await button('Ajanla akış oluştur').click()
    await generation.getByRole('alert').getByText('Kayıtlı erişim geçici olarak alınamadı.').waitFor()
    assert.equal(await sourceChoice.inputValue(), '')
    assert.equal(await sourceChoice.getByRole('option', { name: 'Herkese açık depo', exact: true }).count(), 0)
    await generation.getByLabel('Akış tarifi').fill('Özel depoda test akışı')
    await generation.getByLabel('Ajan bağlantısı').selectOption(model.id)
    assert.equal(await button('Taslak oluştur').isDisabled(), true)
    await sourceChoice.selectOption(key.id)
    await button('Taslak oluştur').click()
    await generation.getByRole('alert').getByText(/Sağlayıcı bağlantıyı reddetti/).waitFor()
    preferenceUnavailable = false
    await button('Kayıtlı erişimi yeniden yükle').click()
    await savedOption.waitFor({ state: 'attached' })
    assert.equal(await sourceChoice.inputValue(), key.id)
    assert.equal(await sourceChoice.getByRole('option', { name: /sample-team\/private-repo/ }).count(), 0)
    await sourceChoice.selectOption('saved')
    await button('Taslak oluştur').click()
    await page.waitForURL(url => url.searchParams.get('flow') === 'generated-app-flow')
    listSavedApp = true

    await page.goto(settings.href)
    await button('GitHub’da kurulumu yönet').click()
    await page.waitForURL(url => url.origin + url.pathname === installUrl)
    project.source = { ...project.source, ref: 'next' }
    await page.getByRole('link', { name: 'Return to Studio' }).click()
    await page.getByRole('alert').getByText(/Kurulum sırasında proje kaynağı değişti/).waitFor()
    assert.equal(page.url(), installed.href)
    assert.deepEqual(steps, ['start', 'start', 'convert', 'finish:main', 'finish:main', 'finish:main', 'generate:key', 'generate'])
    await page.getByRole('link', { name: 'Proje ayarlarına dön' }).click()
    await button('Bağlantıyı tamamla').waitFor()

    await page.goto(`${installed.href}?installation_id=forged&state=forged`)
    await button('Bağlantıyı tamamla').waitFor()
    assert.equal(steps.filter(step => step.startsWith('finish:')).length, 3)
    await button('GitHub’da yükle').click()
    await page.waitForURL(url => url.origin + url.pathname === installUrl)
    await page.goBack()
    await button('Bağlantıyı tamamla').click()
    await access.getByText(/erişimi doğrulandı ve kaydedildi/).waitFor()
    assert.equal(verifiedRef, 'next')

    await page.goto(connections.href)
    await page.getByText('GitHub uygulaması', { exact: true }).waitFor()
    await button(`${saved.name} bağlantısını kaldır`).click()
    await page.getByText(/Studio’daki depo erişimi kaldırılır/).waitFor()
    await page.keyboard.press('Escape')
    assert.equal(await page.getByText('GitHub uygulaması', { exact: true }).count(), 1)

    await page.goto(settings.href)
    const openLegacyAccess = () => access.getByText('Anahtar kullan veya herkese açık depoyu seç', { exact: true }).click()
    const legacyConnection = access.getByRole('combobox', { name: 'Depo okuma bağlantısı', exact: true })
    await openLegacyAccess()
    await legacyConnection.selectOption(key.id)
    await button('Doğrula ve kaydet').click()
    await access.getByText(/Seçiminiz yeni manuel çalıştırmalarınıza uygulanacak/).waitFor()
    denied = true
    await button('Bağlantıyı tamamla').click()
    await access.getByRole('alert').getByText(/bu depoya okuma izni yok/).waitFor()
    await access.getByText(/bu projenin Bağlantılar sayfasında/).waitFor()
    assert.equal(await button('Studio bağlantısını kaldır').count(), 0)
    assert.equal(await button('Kurulumu yeniden başlat').count(), 0)
    await button('GitHub uygulama bağlantılarını aç').click()
    await page.waitForURL(connections.href)
    await button(`${saved.name} bağlantısını kaldır`).click()
    await removal.getByText(new RegExp(saved.name)).waitFor()
    assert.equal(verifiedRef, 'next')
    await removal.getByRole('button', { name: 'Bağlantıyı kaldır', exact: true }).click()
    await page.getByText('GitHub uygulaması', { exact: true }).waitFor({ state: 'hidden' })
    await page.getByText('Gelişmiş bağlantı ayarları', { exact: true }).click()
    await button('GitHub erişimini ayarla').click()
    await button('GitHub ile bağlan').waitFor()
    await openLegacyAccess()
    assert.equal(await legacyConnection.inputValue(), key.id)
    assert.equal(verifiedRef, undefined)
    assert.equal(savedKeyRef, 'next')

    registered = true
    denied = true
    await page.goto(settings.href)
    await button('GitHub’da yükle').click()
    await page.waitForURL(url => url.origin + url.pathname === installUrl)
    await page.goBack()
    await button('Bağlantıyı tamamla').click()
    await access.getByRole('alert').getByText(/bu depoya okuma izni yok/).waitFor()
    await button('Kurulumu yeniden başlat').click()
    await button('Kurulumu sıfırla').click()
    await button('GitHub ile bağlan').waitFor()
    assert.deepEqual(steps, [
      'start', 'start', 'convert', 'finish:main', 'finish:main', 'finish:main', 'generate:key', 'generate',
      'finish:next', 'save:key:next', 'finish:next', 'delete', 'finish:next', 'reset',
    ])
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    console.log('PASS: GitHub App manifest and callback guards, generation preference retry, manual completion, saved and inactive App recovery, alternative key preservation, and reset.')
  } finally {
    await context.close()
  }
}

module.exports = { githubAppSmoke }
