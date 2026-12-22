const assert = require('node:assert/strict')

async function githubConnectionSetupSmoke(browser, base) {
  const source = { kind: 'git', location: 'https://github.com/team/default.git' }
  const projectA = { id: 'repository-a', name: 'Proje A', role: 'member', source }
  const projectB = { ...projectA, id: 'repository-b', name: 'Proje B', role: 'owner' }
  const token = { id: 'reader', name: 'Eski GitHub anahtarı', scope: 'personal', provider: 'github', authMode: 'key' }
  const app = { ...token, id: 'legacy-app', name: 'Salt okunur GitHub uygulaması', authMode: 'github_app' }
  const oauth = { ...token, id: 'team-github', name: 'Takım GitHub hesabı', scope: 'project', authMode: 'oauth' }
  const installUrl = 'https://github.com/apps/example-studio/installations/new'
  const registrationUrl = 'https://github.com/organizations/team/settings/apps/new?state=manifest-state'
  const authorizationUrl = 'https://github.com/login/oauth/authorize?state=separate-oauth-state'
  const startRequests = [], completeRequests = [], loginRequests = []
  let admin = false, configured = false, linked = false, installState
  const urlFor = (project, params = {}) => new URL(`/?${new URLSearchParams({ project: project.id, view: 'connections', ...params })}`, base)
  const returnUrl = new URL(`/github-connect/return/${projectA.id}?code=temporary-code&state=manifest-state`, base)
  const page = await browser.newPage()
  page.setDefaultTimeout(8_000)
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const { pathname } = new URL(req.url())
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (pathname === '/api/auth/me') return reply({ id: 'repository-user', username: 'fixture', isAdmin: admin })
      if (pathname === '/api/projects') return reply([projectA, projectB])
      if (pathname.endsWith('/connections')) return reply(linked && pathname.includes(projectB.id) ? [token, app, oauth] : [token, app])
      if (pathname.endsWith('/integrations/providers')) return reply([{ provider: 'github', configured,
        installUrl: configured ? installUrl : undefined }, { provider: 'jira', configured: true }])
      if (pathname.endsWith('/github/setup/start')) {
        startRequests.push({ pathname, ...req.postDataJSON() })
        return reply({ action: startRequests.length === 1 ? 'https://example.test/setup?state=manifest-state' : registrationUrl,
          manifest: { name: 'Example Studio', setup_url: new URL('/github-connect/installed', base).href } })
      }
      if (pathname.endsWith('/github/setup/complete')) {
        completeRequests.push({ pathname, ...req.postDataJSON() })
        assert.ok(!req.headers().referer?.includes('temporary-code'))
        configured = true
        return reply({ installUrl })
      }
      if (pathname.endsWith('/integrations/login/github')) {
        loginRequests.push({ pathname, ...req.postDataJSON() })
        return reply({ authorizationUrl })
      }
      return reply([])
    })
    await page.route('https://github.com/**', route => {
      const req = route.request()
      const url = new URL(req.url())
      const link = (href, text) => route.fulfill({ contentType: 'text/html', body: `<a href="${href}">${text}</a>` })
      if (url.href === registrationUrl) {
        assert.equal(req.method(), 'POST')
        assert.match(req.postData(), /manifest=.*Example\+Studio/)
        return link(returnUrl.href.replaceAll('&', '&amp;'), 'Create GitHub App')
      }
      if (url.origin + url.pathname === installUrl) {
        installState = url.searchParams.get('state')
        assert.match(installState, /^[0-9a-f]{32}$/)
        const installed = new URL(`/github-connect/installed?installation_id=99&state=${installState}`, base)
        return link(installed.href.replaceAll('&', '&amp;'), 'Install')
      }
      if (url.href === authorizationUrl) {
        linked = true
        return link(urlFor(projectB, { oauth: 'linked' }).href.replaceAll('&', '&amp;'), 'Authorize')
      }
      return route.abort()
    })
    const button = name => page.getByRole('button', { name, exact: true })
    const add = button('Bağlantı ekle')
    const saved = page.getByRole('region', { name: 'Bağlı hesaplar ve servisler' })
    const repo = page.getByRole('region', { name: 'GitHub depo bağlantısı' })
    await page.goto(urlFor(projectA).href)
    await saved.getByText(token.name, { exact: true }).waitFor()
    await saved.getByText(app.name, { exact: true }).waitFor()
    assert.equal(await repo.count(), 0)
    await add.click()
    await repo.getByText(/bir Studio yöneticisi GitHub uygulamasını kaydetmelidir/).waitFor()
    assert.equal(await button('GitHub bağlantısını kur').count(), 0)
    await button('Jira ile bağlan').click()
    const serviceLogin = page.getByRole('dialog', { name: 'Jira ile bağlan' })
    await serviceLogin.getByText(/kişisel bağlantıyı kendi çalıştırmalarınızda/).waitFor()
    assert.equal(await serviceLogin.getByRole('combobox', { name: 'Kapsam' }).count(), 0)
    await page.keyboard.press('Escape')

    admin = true
    await page.reload()
    assert.equal(await button('GitHub erişimini ayarla').isVisible(), false)
    await add.click()
    await button('Copilot hesabını bağla').waitFor()
    await button('GitHub bağlantısını kur').click()
    const setup = page.getByRole('dialog', { name: 'GitHub depo bağlantısını kur' })
    await setup.getByRole('combobox', { name: 'GitHub uygulama sahibi' }).selectOption('organization')
    await setup.getByLabel('GitHub kuruluş adı').fill('team')
    await button('GitHub’da uygulamayı oluştur').click()
    await setup.getByRole('alert').getByText('GitHub bağlantı adresi doğrulanamadı.').waitFor()
    await button('GitHub’da uygulamayı oluştur').click()
    await page.getByRole('link', { name: 'Create GitHub App' }).click()
    await page.getByRole('link', { name: 'Install' }).click()
    await page.waitForURL(urlFor(projectA, { connect: 'github' }).href)
    await button('GitHub hesabını bağla').waitFor()
    assert.deepEqual(startRequests, Array(2).fill({
      pathname: `/api/projects/${projectA.id}/integrations/github/setup/start`, ownerType: 'organization', organization: 'team',
    }))
    assert.deepEqual(completeRequests, [{
      pathname: `/api/projects/${projectA.id}/integrations/github/setup/complete`, state: 'manifest-state', code: 'temporary-code',
    }])
    const firstState = installState
    await page.goto(new URL(`/github-connect/installed?state=${firstState}`, base).href)
    const selectProject = page.getByRole('link', { name: projectA.name, exact: true })
    assert.equal(new URL(await selectProject.getAttribute('href'), base).href, urlFor(projectA, { connect: 'github' }).href)
    assert.equal(new URL(page.url()).search, '')
    assert.equal(completeRequests.length, 1)

    admin = false
    await page.goto(urlFor(projectB).href)
    await add.click()
    await button('GitHub uygulamasını yükle').click()
    await page.getByRole('link', { name: 'Install' }).click()
    await page.waitForURL(urlFor(projectB, { connect: 'github' }).href)
    assert.notEqual(installState, firstState)
    await button('GitHub hesabını bağla').click()
    const login = page.getByRole('dialog', { name: 'GitHub depo hesabını bağla' })
    await login.getByRole('combobox', { name: 'Kapsam' }).selectOption('project')
    await login.getByRole('button', { name: 'Sağlayıcıda devam et' }).click()
    await page.getByRole('link', { name: 'Authorize' }).click()
    await saved.getByText(oauth.name, { exact: true }).waitFor()
    await page.getByText('Servis hesabı bağlandı.', { exact: true }).waitFor()
    await add.click()
    await button('Başka GitHub hesabı bağla').waitFor()
    assert.equal(await page.getByText(oauth.name, { exact: true }).count(), 1)
    assert.deepEqual(loginRequests, [{
      pathname: `/api/projects/${projectB.id}/integrations/login/github`, scope: 'project',
    }])
    await button('Akışlarda depo seç').click()
    await page.waitForURL(url => url.searchParams.get('project') === projectB.id && !url.searchParams.has('view'))
    assert.equal(completeRequests.length, 1)
    console.log('PASS: GitHub browser setup, safe manifest return, project-specific installation resume, and explicit project OAuth scope.')
  } finally {
    await page.close()
  }
}

module.exports = { githubConnectionSetupSmoke }
