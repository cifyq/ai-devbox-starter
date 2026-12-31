const assert = require('node:assert/strict')

async function projectSettingsSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 320, height: 850 } })
  const original = { kind: 'git', location: 'https://github.com/team/original.git', ref: 'release' }
  const legacy = { kind: 'git', location: 'https://github.com/team/legacy.git' }
  const oauthRepository = `team/${'browser-connected-repository-'.repeat(3)}catalog`
  const oauthSource = { kind: 'git', location: `https://github.com/${oauthRepository}.git` }
  const oauth = { id: 'browser', name: 'Ekip GitHub hesabı', provider: 'github', scope: 'project', authMode: 'oauth' }
  const key = { id: 'key', name: 'Eski depo anahtarı', provider: 'github', scope: 'personal', authMode: 'key' }
  const owner = { id: 'owner', username: 'owner', isAdmin: true }
  const colleague = { id: 'colleague', username: 'colleague', role: 'member' }
  const newMember = { id: 'new-member', username: 'new-member', role: 'member' }
  const project = { id: 'settings-project', name: 'Çalışma projesi', role: 'owner', source: original }
  const settings = new URL(`/?project=${project.id}&view=settings`, base).href
  const prefix = `/api/projects/${project.id}`
  const grants = []
  const sourceWrites = []
  const verificationWrites = []
  const memberWrites = []
  const memberDeletes = []
  const grantWrites = []
  let viewer = owner
  let members = [{ id: owner.id, username: owner.username, role: 'owner' }, colleague]
  let verificationAllowed = false
  let connectionId = null
  let appReads = 0
  let releaseGrant
  const delayedGrant = new Promise(resolve => { releaseGrant = resolve })

  try {
    await page.route('**/api/**', async route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (path === '/api/auth/me') return reply(viewer)
      if (path === '/api/projects') return reply([project])
      if (path === '/api/integrations/oauth/apps') {
        appReads++
        return reply([{ provider: 'github', configured: true, redirectUri: 'https://studio.example/oauth' }])
      }
      if (path === `${prefix}/connections`) return reply([oauth, key])
      if (path === `${prefix}/github-repositories`) return reply({ repositories: [{ fullName: 'team/legacy', defaultBranch: 'main' }], hasMore: false })
      if (path === `${prefix}/github-source/app`) return reply({ installUrl: null })
      if (path === `${prefix}/github-source`) {
        if (req.method() === 'GET') return reply({ source: project.source, connectionId })
        verificationWrites.push(req.postDataJSON())
        if (!verificationAllowed && req.postDataJSON().connectionId === key.id) return reply({ error: 'Anahtarın depo okuma izni yok.' }, 422)
        connectionId = req.postDataJSON().connectionId
        return reply({ repository: 'team/legacy', revision: 'a'.repeat(40) })
      }
      if (path === `${prefix}/integrations/discover`) {
        assert.equal(req.postDataJSON().connectionId, oauth.id)
        assert.equal(req.postDataJSON().kind, 'repositories')
        return reply({ items: [{ config: { repository: oauthRepository } }], hasMore: false })
      }
      if (path === `${prefix}/integrations/resources`) {
        if (req.method() === 'GET') return reply(grants)
        const body = req.postDataJSON()
        grantWrites.push(body)
        if (grantWrites.length === 1) return reply({ error: 'Fixture: grant creation failed' }, 422)
        await delayedGrant
        const grant = { ...body, id: 'g-read', source: oauthSource }
        grants.push(grant)
        return reply(grant, 201)
      }
      if (path === `${prefix}/source`) {
        const body = req.postDataJSON()
        sourceWrites.push(body)
        project.source = body.repositoryGrantId ? { ...oauthSource, ...body } : body
        connectionId = null
        return reply(project)
      }
      if (path === `${prefix}/members`) {
        if (req.method() === 'GET') return reply(members)
        const body = req.postDataJSON()
        memberWrites.push(body)
        if (body.createOnly && members.some(item => item.username === body.username)) return reply({ error: 'Already a project member.' }, 409)
        const record = { ...(members.find(item => item.username === body.username) ?? newMember), ...body }
        delete record.createOnly
        members = [...members.filter(item => item.id !== record.id), record]
        return reply(record)
      }
      if (path === `${prefix}/members/${colleague.id}` && req.method() === 'DELETE') {
        memberDeletes.push(colleague.id)
        members = members.filter(item => item.id !== colleague.id)
        return route.fulfill({ status: 204 })
      }
      return reply([])
    })

    const button = name => page.getByRole('button', { name, exact: true })
    const text = value => page.getByText(value, { exact: true })
    const summary = page.getByRole('region', { name: 'Varsayılan kod kaynağı' })
    const advanced = () => text('HTTPS adresi, yerel klasör veya eski GitHub bağlantısı').click()
    await page.goto(settings)
    await summary.getByText('team/original', { exact: true }).waitFor()
    await summary.getByText('release', { exact: true }).waitFor()
    await summary.getByText(/tetikleyici adımından o akışa özel bir depo/).waitFor()
    const editor = page.getByRole('dialog', { name: 'Kod kaynağını değiştir', exact: true })
    assert.equal(await editor.count(), 0)
    assert.equal(await button('Kaynağı kaydet').count(), 0)
    assert.equal(await button('GitHub ile bağlan').count(), 0)
    assert.equal(appReads, 0)
    await button('Kaynağı değiştir').click()
    await advanced()
    assert.equal(await page.getByLabel('HTTPS depo adresi').inputValue(), original.location)
    assert.equal(await page.getByLabel('Dal, etiket veya commit (isteğe bağlı)').inputValue(), original.ref)
    await text('GitHub deposu seç').click()
    await button('Bu depoyu kullan').click()
    await button('Kaynağı kaydet').click()
    await text('Kod kaynağı güncellendi.').waitFor()
    await page.getByRole('alert').getByText(/GitHub erişimi doğrulanamadı.*Anahtarın depo okuma izni yok/).waitFor()
    await summary.getByText('team/legacy', { exact: true }).waitFor()
    assert.deepEqual(sourceWrites, [legacy])
    assert.deepEqual(verificationWrites, [{ source: legacy, connectionId: key.id }])
    verificationAllowed = true
    await button('GitHub erişimini yeniden doğrula').click()
    await summary.getByText('GitHub depo erişimi doğrulandı ve kaydedildi.', { exact: true }).waitFor()
    assert.equal(sourceWrites.length, 1)
    assert.deepEqual(verificationWrites, Array(2).fill({ source: legacy, connectionId: key.id }))

    verificationAllowed = false
    await button('Kaynağı değiştir').click()
    await advanced()
    await text('GitHub deposu seç').click()
    await button('Bu depoyu kullan').click()
    const changedLegacy = { ...legacy, ref: 'next' }
    await page.getByLabel('Dal, etiket veya commit (isteğe bağlı)').fill(changedLegacy.ref)
    await button('Kaynağı kaydet').click()
    const failedVerification = summary.getByRole('alert').getByText(/GitHub erişimi doğrulanamadı/)
    await failedVerification.waitFor()
    const legacyAccess = page.getByRole('region', { name: 'GitHub depo erişimi', exact: true })
    await legacyAccess.getByText('GitHub uygulaması, anahtar veya açık depo kullan', { exact: true }).click()
    await legacyAccess.getByText('Anahtar kullan veya herkese açık depoyu seç', { exact: true }).click()
    await legacyAccess.getByRole('combobox', { name: 'Depo okuma bağlantısı', exact: true }).selectOption('public')
    await button('Doğrula ve kaydet').click()
    await legacyAccess.getByText(/Yeni manuel çalıştırmalar anahtarsız erişimi kullanacak/).waitFor()
    await failedVerification.waitFor({ state: 'hidden' })
    assert.equal(await button('GitHub erişimini yeniden doğrula').count(), 0)
    assert.deepEqual(sourceWrites, [legacy, changedLegacy])
    assert.deepEqual(verificationWrites.slice(2), [
      { source: changedLegacy, connectionId: key.id }, { source: changedLegacy, connectionId: null },
    ])

    await button('Kaynağı değiştir').click()
    const browserPicker = page.getByRole('region', { name: 'GitHub hesabından depo seç' })
    const repositories = browserPicker.getByRole('combobox', { name: 'GitHub deposu', exact: true })
    await repositories.selectOption(oauthRepository)
    await button('Depo izni oluştur ve seç').click()
    await browserPicker.getByRole('alert').getByText(/Depo izni kaydedilemedi/).waitFor()
    assert.ok(await button('Kaynağı kaydet').isEnabled())
    assert.ok(await editor.getByRole('button', { name: 'Pencereyi kapat' }).isEnabled())
    const grantRequest = page.waitForRequest(req => req.method() === 'POST' && new URL(req.url()).pathname === `${prefix}/integrations/resources`)
    await button('Depo izni oluştur ve seç').click()
    await grantRequest
    assert.ok(await button('Kaynağı kaydet').isDisabled())
    assert.ok(await editor.getByRole('button', { name: 'Pencereyi kapat' }).isDisabled())
    assert.ok(await repositories.isDisabled())
    await editor.locator('form').evaluate(form => form.requestSubmit())
    assert.deepEqual(sourceWrites, [legacy, changedLegacy])
    releaseGrant()
    const ref = page.getByLabel('Dal, etiket veya commit (isteğe bağlı)')
    await ref.fill('feature/read')
    await button('Kaynağı kaydet').click()
    await button('Kaynağı değiştir').waitFor()
    await summary.getByText(oauthRepository, { exact: true }).waitFor()
    await summary.getByText('feature/read', { exact: true }).waitFor()
    await summary.getByText(`${oauthRepository} · Proje`, { exact: true }).waitFor()
    assert.equal(await page.getByRole('region', { name: 'GitHub depo erişimi', exact: true }).count(), 0)
    assert.deepEqual(grantWrites, Array(2).fill({ name: oauthRepository, kind: 'repository', provider: 'github', connectionId: oauth.id,
      config: { repository: oauthRepository, purposes: ['checkout'] } }))
    assert.deepEqual(sourceWrites, [legacy, changedLegacy, { kind: 'git', repositoryGrantId: 'g-read', ref: 'feature/read' }])
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)

    await text('Proje üyeleri').click()
    await text(colleague.username).waitFor()
    await button('Üye ekle').click()
    const add = page.getByRole('dialog', { name: 'Projeye üye ekle' })
    await add.getByLabel('Kullanıcı adı').fill(newMember.username)
    await button('Proje erişimi ver').click()
    await text(`${newMember.username} için proje erişimi güncellendi.`).waitFor()
    await button('colleague rolünü değiştir').click()
    const edit = page.getByRole('dialog', { name: 'colleague rolünü değiştir' })
    assert.equal(await edit.getByLabel('Kullanıcı adı').inputValue(), colleague.username)
    assert.equal(await edit.getByLabel('Proje rolü').inputValue(), 'member')
    await edit.getByLabel('Proje rolü').selectOption('owner')
    await button('Rolü kaydet').click()
    await text('colleague için proje erişimi güncellendi.').waitFor()
    assert.deepEqual(memberWrites, [{ username: newMember.username, role: 'member', createOnly: true }, { username: colleague.username, role: 'owner' }])

    await button('Üye ekle').click()
    await add.getByLabel('Kullanıcı adı').fill(colleague.username)
    await button('Proje erişimi ver').click()
    await add.getByRole('alert').getByText(/Bu kullanıcının proje erişimi zaten var/).waitFor()
    await page.keyboard.press('Escape')
    await add.waitFor({ state: 'hidden' })
    await page.getByRole('listitem').filter({ has: text(colleague.username) }).getByText('Sahip', { exact: true }).waitFor()
    assert.deepEqual(memberWrites.at(-1), { username: colleague.username, role: 'member', createOnly: true })

    const deleteMember = button('colleague erişimini kaldır')
    await deleteMember.click()
    const remove = page.getByRole('dialog', { name: 'colleague erişimini kaldır' })
    await remove.getByText(/GitHub uygulaması bağlantıları bu projeden kaldırılacak/).waitFor()
    assert.deepEqual(memberDeletes, [])
    await button('Vazgeç').click()
    await remove.waitFor({ state: 'hidden' })
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'colleague erişimini kaldır')
    await deleteMember.click()
    await remove.getByRole('button', { name: 'Erişimi kaldır', exact: true }).click()
    await text('colleague için proje erişimi kaldırıldı.').waitFor()
    await text(colleague.username).waitFor({ state: 'hidden' })
    await page.waitForFunction(() => document.activeElement?.textContent.trim() === 'Üye ekle')
    assert.deepEqual(memberDeletes, [colleague.id])

    viewer = { ...owner, isAdmin: false }
    await page.reload()
    await summary.getByText(/Studio yöneticisi ve proje sahibi olmak gerekir/).waitFor()
    assert.equal(await button('Kaynağı değiştir').count(), 0)
    assert.equal(await text('Servis oturum uygulamaları · Studio geneli').count(), 0)
    await text('Proje üyeleri').click()
    await button('Üye ekle').waitFor()

    viewer = { ...owner, isAdmin: true }
    project.role = 'member'
    await page.reload()
    await summary.getByText(oauthRepository, { exact: true }).waitFor()
    assert.equal(await button('Kaynağı değiştir').count(), 0)
    await text('Proje üyeleri').click()
    await text(newMember.username).waitFor()
    assert.equal(await button('Üye ekle').count(), 0)
    assert.equal(await button('new-member erişimini kaldır').count(), 0)
    await text('Servis oturum uygulamaları · Studio geneli').click()
    await button('GitHub ayarları').waitFor()
    assert.equal(appReads, 1)

    console.log('PASS: Project settings shows the saved source, handles source and GitHub verification independently, uses browser grants, and enforces membership and app permissions.')
  } finally {
    await page.close()
  }
}

module.exports = { projectSettingsSmoke }
