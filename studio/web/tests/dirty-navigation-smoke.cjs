const assert = require('node:assert/strict')

async function dirtyNavigationSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 1360, height: 840 } })
  try {
    const project = { id: 'verification', name: 'Doğrulama', source: { kind: 'local', location: 'fixture' }, role: 'owner' }
    const other = { ...project, id: 'other', name: 'Diğer proje' }
    const flow = {
      id: 'flow', name: 'Akış denemesi', revision: 3,
      graph: {
        nodes: [
          { id: 'first', type: 'trigger', x: 0, y: 0, label: 'Girdi', config: {} },
          { id: 'decision', type: 'condition', x: 255, y: 0, label: 'Koşul', config: { path: 'ready', operator: 'equals', value: true } },
        ],
        edges: [{ source: 'first', target: 'decision' }],
      },
    }
    await page.route('**/api/**', route => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', isAdmin: true } })
      if (path === '/api/projects') return route.fulfill({ json: [project, other] })
      if (path === '/api/projects/verification/flows') return route.fulfill({ json: [flow] })
      if (path === '/api/projects/verification/flows/flow') return route.fulfill({ json: flow })
      return route.fulfill({ json: [] })
    })
    const listHref = new URL('/?project=verification', base).href
    const editorHref = new URL('/?project=verification&flow=flow', base).href
    await page.goto(listHref)
    const openFlow = () => page.getByRole('button', { name: flow.name, exact: true }).click()
    const title = page.getByRole('textbox', { name: 'Akış adı', exact: true })
    const projectPicker = page.getByLabel('Proje', { exact: true })
    const exitEditor = page.getByRole('button', { name: 'Akışlara dön', exact: true })
    const agents = page.getByRole('link', { name: 'Ajanlarım', exact: true })

    async function expectDialog(action, type, accept = false) {
      const called = page.waitForEvent('dialog').then(async dialog => {
        assert.equal(dialog.type(), type)
        if (type === 'confirm') assert.match(dialog.message(), /Kaydedilmemiş değişiklikler/)
        await (accept ? dialog.accept() : dialog.dismiss())
      })
      await Promise.all([called, action()])
    }

    await openFlow()
    await title.fill('Düzenlenen akış')
    await expectDialog(() => exitEditor.click(), 'confirm')
    assert.equal(page.url(), editorHref)
    assert.equal(await title.inputValue(), 'Düzenlenen akış')

    await expectDialog(() => projectPicker.selectOption('other'), 'confirm')
    assert.equal(await projectPicker.inputValue(), project.id)
    await expectDialog(() => agents.click(), 'confirm')
    await expectDialog(() => page.goBack(), 'confirm')
    await page.waitForURL(editorHref)
    assert.equal(await title.inputValue(), 'Düzenlenen akış')

    const skip = page.getByRole('link', { name: 'İçeriğe geç' })
    await skip.focus()
    await skip.press('Enter')
    await page.waitForURL(`${editorHref}#studio-content`)
    await page.goBack()
    await page.waitForURL(editorHref)
    await expectDialog(() => page.evaluate(() => window.location.reload()), 'beforeunload')
    assert.equal(await title.inputValue(), 'Düzenlenen akış')

    await title.fill(flow.name)
    await page.getByRole('combobox', { name: 'Adım seç', exact: true }).selectOption('decision')
    const json = page.getByRole('textbox', { name: 'Karşılaştırılacak değer (JSON)', exact: true })
    await json.fill('{geçersiz')
    await expectDialog(() => exitEditor.click(), 'confirm')
    assert.equal(await json.inputValue(), '{geçersiz')
    await expectDialog(() => exitEditor.click(), 'confirm', true)
    await page.waitForURL(listHref)

    await openFlow()
    assert.equal(await title.inputValue(), flow.name)
    await exitEditor.click()
    await page.waitForURL(listHref)
    console.log('PASS: unsaved names and invalid JSON survive canceled Back, project change, workspace navigation, browser Back and reload; deliberate discard and clean navigation work.')
  } finally {
    await page.close()
  }
}

module.exports = { dirtyNavigationSmoke }
