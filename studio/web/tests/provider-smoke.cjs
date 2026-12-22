const assert = require('node:assert/strict')

async function providerSmoke(browser, base) {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, permissions: ['clipboard-read', 'clipboard-write'] })
  try {
    const page = await context.newPage()
    const project = { id: 'provider-project', name: 'Platform', source: { kind: 'local', location: 'platform' }, role: 'owner' }
    const endpoint = `/api/projects/${project.id}`
    const devicePath = `${endpoint}/device-logins`
    const connections = []
    const canceled = []
    let polls = 0
    let wrongUrl = false

    await page.route('**/api/**', async route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ status, json })
      if (path === '/api/auth/me') return reply({ id: 'owner', username: 'owner', isAdmin: true })
      if (path === '/api/projects') return reply([project])
      if (path === `${endpoint}/connections` && req.method() === 'POST') {
        const data = req.postDataJSON()
        assert.deepEqual(data, { name: 'Ekip Claude', provider: 'claude', scope: 'project', secret: 'fixture-key' })
        const connection = { id: 'saved-claude', name: data.name, provider: 'claude', scope: 'project', authMode: 'key' }
        connections.push(connection)
        return reply(connection, 201)
      }
      if (path === `${endpoint}/connections`) return reply(connections)
      if (path === devicePath) {
        const { provider, name, ...rest } = req.postDataJSON()
        assert.deepEqual(rest, {})
        assert.ok(name.length > 0)
        const verificationUrl = wrongUrl ? 'https://auth.openai.com.example.invalid/codex/device'
          : provider === 'codex' ? 'https://auth.openai.com/codex/device' : 'https://github.com/login/device'
        return reply({ id: wrongUrl ? 'spoofed' : provider, status: 'pending', verificationUrl, userCode: 'WXYZ-9876' }, 201)
      }
      if (path === `${devicePath}/codex/poll`) {
        polls += 1
        if (polls === 1) return reply({ id: 'codex', status: 'pending', userCode: null, verificationUrl: null })
        if (polls === 2) return reply({ error: 'Bağlantı denetimi geçici olarak kullanılamıyor.' }, 503)
        const connection = { id: 'saved-codex', name: 'Kişisel Codex', provider: 'codex', scope: 'personal', authMode: 'device' }
        connections.push(connection)
        return reply({ id: 'codex', status: 'connected', connection })
      }
      if (path.startsWith(devicePath) && req.method() === 'DELETE') {
        canceled.push(path.split('/').at(-1))
        return route.fulfill({ status: 204 })
      }
      return reply([], 200)
    })

    await page.goto(new URL(`/?project=${project.id}&view=connections`, base).href)
    const button = name => page.getByRole('button', { name, exact: true })
    const dialog = page.getByRole('dialog')
    const add = button('Bağlantı ekle')
    const saved = page.getByRole('region', { name: 'Bağlı hesaplar ve servisler' })
    const codex = button('ChatGPT ile bağlan')
    await saved.getByText('Henüz bağlantı yok.').waitFor()
    assert.equal(await add.count(), 1)
    assert.equal(await add.getAttribute('aria-expanded'), 'false')
    assert.equal(await codex.count(), 0)
    assert.equal(await button('Erişim anahtarı ekle').count(), 0)
    await add.click()
    await codex.click()
    await dialog.getByText('Kişisel bağlantı · Kendi çalıştırmalarınız için.').waitFor()
    await dialog.getByText('Çalıştırmada hangi bağlantı kullanılır?').click()
    await dialog.getByText(/varsayılan bağlantıyı veya tek uygun bağlantıyı kullanır/).waitFor()
    await dialog.getByText('Değiştir', { exact: true }).waitFor()
    assert.equal(await dialog.getByLabel('Erişim anahtarı').count(), 0)
    await button('Giriş kodu al').click()
    const consent = dialog.getByRole('link', { name: 'ChatGPT girişini aç' })
    assert.equal(await consent.getAttribute('href'), 'https://auth.openai.com/codex/device')
    await button('Kodu kopyala').click()
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), 'WXYZ-9876')
    await button('Durumu tekrar kontrol et').waitFor({ timeout: 10000 })
    assert.equal(await consent.getAttribute('href'), 'https://auth.openai.com/codex/device')
    await button('Durumu tekrar kontrol et').click()
    await saved.getByText('Tarayıcı girişi', { exact: true }).waitFor()
    assert.equal(await add.getAttribute('aria-expanded'), 'false')
    assert.deepEqual(canceled, [])

    const copilot = button('Copilot hesabını bağla')
    await add.click()
    await copilot.click()
    await button('Giriş kodu al').click()
    assert.equal(await dialog.getByRole('link', { name: 'GitHub girişini aç' }).getAttribute('href'), 'https://github.com/login/device')
    const cancel = page.waitForResponse(response => response.url().endsWith('/device-logins/copilot') && response.request().method() === 'DELETE')
    await page.keyboard.press('Escape')
    await cancel
    assert.deepEqual(canceled, ['copilot'])
    await copilot.evaluate(element => { if (document.activeElement !== element) throw new Error('Canceled sign-in did not restore focus') })

    wrongUrl = true
    await codex.click()
    await button('Giriş kodu al').click()
    await dialog.getByRole('alert').getByText(/adresi tanınamadı/).waitFor()
    assert.equal(await consent.count(), 0)
    await button('Vazgeç').click()

    await button('Claude API anahtarı ekle').click()
    assert.equal(await dialog.getByRole('link', { name: 'Claude Console’u aç' }).getAttribute('href'), 'https://platform.claude.com/keys/api-keys')
    assert.equal(await dialog.getByLabel('Sağlayıcı').inputValue(), 'claude')
    await dialog.getByLabel('Bağlantı adı').fill('Ekip Claude')
    await dialog.getByLabel('Erişim anahtarı').fill('fixture-key')
    await dialog.getByLabel('Kapsam').selectOption('project')
    await dialog.getByRole('button', { name: 'Bağlantıyı kaydet' }).click()
    await saved.getByText('Ekip Claude', { exact: true }).waitFor()
    await page.getByText('Gelişmiş bağlantı ayarları', { exact: true }).click()
    await button('Erişim anahtarı ekle').click()
    await dialog.getByLabel('Sağlayıcı').selectOption('copilot')
    assert.equal(await dialog.getByRole('link', { name: 'GitHub erişim anahtarları' }).getAttribute('href'),
      'https://github.com/settings/personal-access-tokens')
    await page.keyboard.press('Escape')
    assert.deepEqual(canceled, ['copilot', 'spoofed'])
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    console.log('PASS: provider setup, trusted device URLs, pending code preservation, retry, cancellation, and project API keys.')
  } finally {
    await context.close()
  }
}

module.exports = { providerSmoke }
