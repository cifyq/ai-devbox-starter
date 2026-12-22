const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const { join } = require('node:path')
const { assertOpenPicker, supportsSelectPicker } = require('./select-picker.cjs')

const project = { id: 'canvas-project', name: 'Tuval projesi', role: 'owner', source: { kind: 'git', location: 'https://example.test/automation' } }
const secondProject = { ...project, id: 'another-project', name: 'Başka bir ekibin raporlama ve otomasyon çalışma alanı' }
const user = { id: 'canvas-user', username: 'canvas', isAdmin: false }
const projectPath = `/api/projects/${project.id}`
const flowPath = `${projectPath}/flows/canvas-flow`
const initialGraph = {
  nodes: [
    { id: 'trigger', type: 'trigger', label: 'Görev girdisi', x: 0, y: 0, config: {} },
    { id: 'decision', type: 'condition', label: 'Gönderim kontrolü', x: 258, y: 0, config: { path: 'send', value: true } },
    { id: 'http', type: 'http', label: 'Gönder', x: 516, y: 0, config: { method: 'GET', url: 'https://example.test/' } },
  ],
  edges: [{ source: 'trigger', target: 'decision' }, { source: 'decision', target: 'http', when: 'true' }],
}

async function canvasSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
  try {
    let flow = { id: 'canvas-flow', name: 'Otomasyon taslağı', graph: initialGraph, revision: 1, publishedVersion: 1, connectionIds: {} }
    let published = { version: 1, graph: initialGraph, connectionIds: {} }
    let draftGate
    await page.route('**/api/**', async route => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: user })
      if (path === '/api/projects') return route.fulfill({ json: [project, secondProject] })
      if (path === flowPath) return route.fulfill({ json: flow })
      if (path === `${flowPath}/published`) return route.fulfill({ json: published })
      if (path === `${flowPath}/draft` && route.request().method() === 'PUT') {
        const { revision, name, graph } = route.request().postDataJSON()
        if (draftGate) await draftGate.promise
        assert.equal(revision, flow.revision)
        flow = { ...flow, name, graph, revision: revision + 1 }
        return route.fulfill({ json: flow })
      }
      if (path === `${flowPath}/publish` && route.request().method() === 'POST') {
        assert.equal(route.request().postDataJSON().revision, flow.revision)
        flow = { ...flow, publishedVersion: flow.publishedVersion + 1 }
        published = { version: flow.publishedVersion, graph: flow.graph, connectionIds: flow.connectionIds }
        return route.fulfill({ json: flow })
      }
      if (path === `${projectPath}/flows`) return route.fulfill({ json: [flow] })
      if ([`${projectPath}/connections`, `${projectPath}/agent-profiles`].includes(path)) return route.fulfill({ json: [] })
      return route.fulfill({ status: 404, json: { error: `Unexpected request ${path}` } })
    })

    await page.goto(new URL(`/?project=${project.id}&flow=${flow.id}`, base).href)
    const button = name => page.getByRole('button', { name, exact: true })
    const palette = page.getByRole('dialog', { name: 'Adım türleri' })
    const search = page.getByRole('searchbox', { name: 'Adım ara' })
    const selector = page.getByRole('combobox', { name: 'Adım seç' })
    const inspector = page.getByRole('complementary', { name: 'Adım ayarları' })
    const conditionNode = page.locator('.react-flow__node[data-id="decision"]')
    const httpNode = page.locator('.react-flow__node[data-id="http"]')

    await selector.waitFor()
    assert.equal(await inspector.count(), 0, 'Keep the canvas open until a step is selected')
    const supportsPicker = await supportsSelectPicker(page)
    if (supportsPicker) {
      const railSelect = page.getByRole('combobox', { name: 'Proje', exact: true })
      await railSelect.click()
      await assertOpenPicker(railSelect)
      await page.keyboard.press('Escape')
      assert.equal(await railSelect.inputValue(), project.id, 'Closing the picker should preserve the current project')
    }

    await button('Adım ekle').focus()
    await page.keyboard.press('Enter')
    await search.waitFor()
    assert.ok(await search.evaluate(element => element === document.activeElement))
    await search.fill('tetikleyici')
    await palette.getByRole('status').getByText('Aramana uyan adım bulunamadı.').waitFor()
    await page.keyboard.press('Escape')
    await palette.waitFor({ state: 'hidden' })
    assert.ok(await button('Adım ekle').evaluate(element => element === document.activeElement))

    const rightStepBefore = await httpNode.boundingBox()
    const zoomBeforeSelection = await page.locator('.canvas-zoom').textContent()
    if (supportsPicker) {
      await selector.focus()
      await page.keyboard.press('Space')
      await assertOpenPicker(selector)
      await page.keyboard.press('ArrowDown')
      await page.keyboard.press('ArrowDown')
      await page.keyboard.press('Enter')
      assert.equal(await selector.inputValue(), 'decision')
    } else {
      await selector.selectOption('decision')
    }
    await inspector.waitFor()
    const rightStepAfter = await httpNode.boundingBox()
    const panel = await inspector.boundingBox()
    assert.ok(rightStepAfter.x + rightStepAfter.width <= panel.x, 'The inspector must leave the neighboring Gönder card visible')
    assert.ok(Math.abs(rightStepAfter.y - rightStepBefore.y) < 1, 'Opening the inspector must preserve vertical position')
    assert.ok(Math.abs(rightStepAfter.x - rightStepBefore.x) < panel.width, 'Opening the inspector may pan only far enough to make space')
    assert.equal(await page.locator('.canvas-zoom').textContent(), zoomBeforeSelection)
    assert.ok(await httpNode.evaluate(node => {
      const bounds = node.getBoundingClientRect()
      return node.contains(document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2))
    }), 'The neighboring card must remain clickable')
    if (supportsPicker) {
      const comparison = inspector.getByRole('combobox', { name: 'Karşılaştırma', exact: true })
      await comparison.click()
      await assertOpenPicker(comparison)
      await page.keyboard.press('Escape')
      assert.equal(await inspector.count(), 1, 'Escape should dismiss the open option menu and preserve the inspector')
      assert.ok(await comparison.evaluate(select => !select.matches(':open') && select === document.activeElement))
    }
    await inspector.getByRole('button', { name: 'Paneli kapat' }).click()
    assert.equal(await inspector.count(), 0)
    assert.ok(await selector.evaluate(element => element === document.activeElement))
    await selector.selectOption('decision')
    await button('Sonraki adımı ekle').click()
    await selector.selectOption('http')
    await palette.waitFor({ state: 'hidden', timeout: 1600 })
    await selector.selectOption('decision')
    assert.equal(await palette.count(), 0, 'Re-selecting a former source must not reveal the old palette')
    await button('Sonraki adımı ekle').click()
    await httpNode.press('Enter')
    await palette.waitFor({ state: 'hidden', timeout: 1600 })
    assert.equal(await selector.inputValue(), 'http')
    await selector.selectOption('decision')
    await button('Sonraki adımı ekle').click()
    await conditionNode.press('Escape')
    await palette.waitFor({ state: 'hidden', timeout: 1600 })
    assert.equal(await selector.inputValue(), '')
    await selector.selectOption('decision')
    await button('Sonraki adımı ekle').click()
    const multiSelect = await page.evaluate(() => /mac/i.test(navigator.platform)) ? 'Meta' : 'Control'
    await httpNode.press(`${multiSelect}+Enter`)
    await palette.waitFor({ state: 'hidden', timeout: 1600 })
    assert.equal(await page.locator('.react-flow__node.selected').count(), 2)
    assert.equal(await button('Sonraki adımı ekle').count(), 0)
    await selector.selectOption('http')
    await button('Sonraki adımı ekle').click()
    await page.locator('.react-flow__pane').click({ position: { x: 520, y: 80 } })
    await palette.waitFor({ state: 'hidden', timeout: 1600 })
    assert.equal(await selector.inputValue(), '')

    await selector.selectOption('decision')
    await button('Sonraki adımı ekle').click()
    const branch = palette.getByLabel('Çıkış dalı')
    if (supportsPicker) {
      await branch.click()
      await assertOpenPicker(branch)
      await page.keyboard.press('Escape')
      assert.equal(await palette.count(), 1, 'Escape should dismiss the open option menu and preserve the add-step panel')
      await branch.click()
      await branch.getByRole('option', { name: 'Yanlış', exact: true }).click()
      assert.equal(await branch.inputValue(), 'false')
    } else {
      await branch.selectOption('false')
    }
    await search.fill('inceleyici')
    await search.press('ArrowDown')
    const reviewer = palette.getByRole('button', { name: /İnceleyici/ })
    assert.ok(await reviewer.evaluate(element => element === document.activeElement))
    await reviewer.press('Enter')
    await palette.waitFor({ state: 'hidden' })
    const currentStepLabel = selector.locator('.select-current-value')
    const insertedStepId = await selector.inputValue()
    if (supportsPicker) {
      assert.ok(await currentStepLabel.isVisible())
      assert.equal(await currentStepLabel.innerText(), 'İnceleyici')
    }
    await page.getByLabel('Adım adı', { exact: true }).fill('Dal incelemesi')
    assert.equal(await selector.inputValue(), insertedStepId)
    assert.equal(await selector.locator('option:checked').textContent(), 'Dal incelemesi')
    if (supportsPicker) {
      assert.ok(await selector.evaluate(select => !select.matches(':open')))
      assert.ok(await currentStepLabel.isVisible())
      assert.equal(await currentStepLabel.innerText(), 'Dal incelemesi', 'The closed picker should show the renamed step')
    }
    await button('Kaydet').click()
    await page.getByRole('status').getByText('Taslak kaydedildi.').waitFor()

    const newer = flow.graph.nodes.find(node => node.type === 'reviewer')
    assert.equal(newer.label, 'Dal incelemesi')
    assert.deepEqual(flow.graph.edges.find(edge => edge.target === newer.id), { source: 'decision', target: newer.id, when: 'false' })
    assert.notEqual(newer.y, 0, 'Insertion should avoid the existing right-hand node')
    assert.equal(flow.graph.edges[1].target, 'http', 'The other branch must remain connected')

    const flowName = page.getByRole('textbox', { name: 'Akış adı', exact: true })
    async function renameWhileSaving(action, sentName, laterName, result) {
      draftGate = Promise.withResolvers()
      await flowName.fill(sentName)
      const save = page.waitForRequest(request => request.url().endsWith('/draft') && request.method() === 'PUT')
      await button(action).click()
      assert.equal((await save).postDataJSON().name, sentName)
      await flowName.fill(laterName)
      draftGate.resolve()
      draftGate = undefined
      await page.getByRole('status').getByText(result).waitFor()
      assert.equal(flow.name, sentName)
      assert.equal(await flowName.inputValue(), laterName, 'A response must preserve newer typing')
      assert.ok(await button('Kaydet').isEnabled())
    }
    await renameWhileSaving('Kaydet', 'First rename', 'Second rename', 'Taslak kaydedildi.')
    await renameWhileSaving('Yayımla', 'Second rename', 'Third rename', 'Akış yayımlandı.')
    assert.equal(flow.publishedVersion, 2)
    await button('Kaydet').click()
    await page.getByRole('status').getByText('Taslak kaydedildi.').waitFor()
    assert.equal(flow.name, 'Third rename')

    await selector.selectOption('')
    await button('Kimlik bilgisi eşlemeleri').click()
    await page.getByRole('complementary', { name: 'Bağlantı eşlemeleri' }).waitFor()
    await page.getByRole('combobox', { name: /codex/i }).last().waitFor()
    await button('Kimlik bilgisi eşlemeleri').click()
    const zoom = page.locator('.canvas-zoom')
    const zoomBefore = await zoom.textContent()
    await button('Yakınlaştır').click()
    await page.waitForFunction(before => document.querySelector('.canvas-zoom')?.textContent !== before, zoomBefore)
    await button('Akışın tamamını göster').click()

    await selector.selectOption(insertedStepId)
    await button('Sonraki adımı ekle').click()
    await search.fill('test')
    await palette.getByRole('button', { name: /^Test/ }).click()
    const testId = await selector.inputValue()
    const recipe = inspector.getByRole('combobox', { name: 'Test türü' })
    assert.equal(await recipe.inputValue(), 'project')
    await inspector.getByRole('textbox', { name: 'Özel depo bağlantı adı (isteğe bağlı)' }).fill('private-source')
    await recipe.selectOption('weatherforecast')
    await inspector.getByRole('textbox', { name: 'Proje yolu', exact: true }).fill('src/Sample.csproj')
    await button('Kaydet').click()
    await page.getByRole('status').getByText('Taslak kaydedildi.').waitFor()
    const testConfig = () => flow.graph.nodes.find(node => node.id === testId).config
    assert.deepEqual(testConfig(), { recipe: 'weatherforecast', project: 'src/Sample.csproj', sourceConnection: 'private-source' })
    await page.reload()
    await selector.selectOption(testId)
    assert.equal(await recipe.inputValue(), 'weatherforecast')
    assert.equal(await inspector.getByRole('textbox', { name: 'Proje yolu', exact: true }).inputValue(), 'src/Sample.csproj')
    await recipe.selectOption('command')
    await inspector.getByRole('textbox', { name: 'Test komutu' }).fill('npm test')
    await button('Kaydet').click()
    await page.getByRole('status').getByText('Taslak kaydedildi.').waitFor()
    assert.deepEqual(testConfig(), { command: 'npm test', sourceConnection: 'private-source' })
    await selector.selectOption('')

    await page.setViewportSize({ width: 390, height: 844 })
    await button('Adım ekle').click()
    await search.fill('donustur')
    await palette.getByRole('button', { name: /Dönüştür/ }).waitFor()
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    await search.press('Enter')
    await page.getByLabel('Adım adı', { exact: true }).waitFor()
    assert.equal(await page.getByLabel('Adım adı', { exact: true }).inputValue(), 'Dönüştür')
    console.log('PASS: canvas and compact rail pickers, keyboard search, branching insertion, inspector clearance, edits during save and publish, test modes, bindings, zoom and 390px layout.')
  } finally {
    await page.close()
  }
}

module.exports = { canvasSmoke }

if (require.main === module) {
  const npmEnv = { ...process.env, npm_config_prefix: undefined, NPM_CONFIG_PREFIX: undefined }
  const moduleDirectory = process.env.STUDIO_PLAYWRIGHT_MODULE_DIR || execFileSync('npm', ['root', '--global'], { env: npmEnv, encoding: 'utf8' }).trim()
  const { chromium } = require(join(moduleDirectory, 'playwright'))
  const base = new URL(process.env.STUDIO_TEST_URL || 'http://127.0.0.1:4176')
  assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(base.hostname), 'Run this smoke against a local dev server.')
  chromium.launch({ executablePath: process.env.STUDIO_CHROMIUM_EXECUTABLE })
    .then(async browser => {
      try {
        await canvasSmoke(browser, base)
      } finally {
        await browser.close()
      }
    }).catch(error => { console.error(error); process.exitCode = 1 })
}
