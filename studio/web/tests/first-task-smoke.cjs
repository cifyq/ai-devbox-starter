const assert = require('node:assert/strict')
const { openStep } = require('./steps.cjs')

async function firstTaskSmoke(browser, base) {
  const project = {
    id: 'first-task', name: 'İlk görev projesi', role: 'owner',
    source: { kind: 'git', location: 'https://github.com/team/first-task.git', ref: 'main' },
  }
  const personal = { id: 'personal-task', name: 'Kişisel görev projesi', role: 'owner', source: { kind: 'empty', location: '' } }
  const connection = (id, name, provider, scope = 'project', authMode = 'key') => ({ id, name, provider, scope, authMode })
  const codex = connection('project-codex', 'Ortak Codex', 'codex')
  const copilot = connection('project-copilot', 'Ortak Copilot', 'copilot')
  const personalCopilot = connection('personal-copilot', 'Kişisel Copilot', 'copilot', 'personal', 'device')
  const personalClaude = connection('personal-claude', 'Kişisel Claude', 'claude', 'personal')
  const projectWriter = connection('project-writer', 'Ortak PR anahtarı', 'github')
  const personalWriter = connection('personal-writer', 'Kişisel PR anahtarı', 'github', 'personal')
  const profile = {
    id: 'copilot-profile', name: 'Takım kodlayıcısı', revision: 3, agent: 'copilot', role: 'coder', connectionId: copilot.id,
    instructions: 'Fixture profile instructions.', skills: [], mcpServers: [],
  }
  const otherProfile = { ...profile, id: 'codex-profile', name: 'Codex kodlayıcısı', agent: 'codex', connectionId: codex.id }
  const bare = { id: 'bare-task', name: 'Bağlantısız görev projesi', role: 'owner',
    source: { kind: 'git', location: 'https://github.com/team/bare.git', ref: 'main' } }
  const owner = { id: 'first-owner', username: 'owner', isAdmin: true }
  const sourceOverride = { kind: 'git', location: 'https://github.com/team/override.git' }
  const initialSource = project.source
  const nextSource = { kind: 'git', location: 'https://github.com/team/new-default.git', ref: 'new-main' }
  const flows = new Map([[project.id, []], [personal.id, []], [bare.id, []]])
  const posted = []
  const runs = []
  let actor = owner
  let holdCreate
  let holdRun
  let repositoryGrants = []
  const page = await browser.newPage({ viewport: { width: 1180, height: 860 } })
  page.setDefaultTimeout(8_000)

  try {
    await page.route('**/api/**', route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (path === '/api/auth/me') return reply(actor)
      if (path === '/api/projects') return reply([project, personal, bare])
      if (path === '/api/action-catalog') return reply({ actions: [] })
      const [, id, tail] = /^\/api\/projects\/([^/]+)(.*)$/.exec(path) ?? []
      const list = flows.get(id)
      if (!list) return reply({ error: 'Unknown fixture request.' }, 404)
      if (tail === '/source' && request.method() === 'PUT') {
        project.source = request.postDataJSON()
        return reply(project)
      }
      if (tail === '/connections') return reply(id === project.id ? [codex, copilot, personalCopilot, projectWriter, personalWriter] : id === bare.id ? [codex] : [personalClaude])
      if (tail === '/connection-defaults') return reply(id === project.id
        ? { shared: { codex: codex.id, 'github-write': project.source.location.toLowerCase().includes('/first-task') ? projectWriter.id : undefined }, personal: {} }
        : id === bare.id ? { shared: { codex: codex.id }, personal: {} } : { shared: {}, personal: { claude: personalClaude.id } })
      if (tail === '/integrations/resources') return reply(repositoryGrants)
      if (tail === '/github-source') return reply({ source: project.source, connectionId: null })
      if (tail === '/github-source/app') return reply({ installUrl: null })
      if (tail === '/github-repositories') return reply({ repositories: [], hasMore: false })
      if (tail === '/agent-profiles') return reply(id === project.id ? [otherProfile, profile] : [])
      if (tail === `/agent-profiles/${profile.id}/test`) {
        assert.deepEqual(request.postDataJSON(), { revision: profile.revision })
        return reply({ ok: true, tools: {} })
      }
      if (tail === '/flows' && request.method() === 'POST') {
        const draft = request.postDataJSON()
        posted.push(draft)
        const flow = { ...draft, id: `task-${posted.length}`, revision: 1, connectionIds: draft.connectionIds ?? {} }
        const complete = (status = 201) => {
          if (status !== 201) return reply({ error: 'Taslak geçici olarak kaydedilemedi.' }, status)
          list.push(flow)
          return reply(flow, 201)
        }
        return holdCreate ? holdCreate.then(complete) : complete()
      }
      if (tail === '/flows') return reply(list)
      const flow = list.find(item => tail === `/flows/${item.id}` || tail.startsWith(`/flows/${item.id}/`))
      if (flow && tail.endsWith('/publish')) {
        flow.publishedVersion = 1
        return reply(flow)
      }
      if (flow && tail.endsWith('/published')) {
        const graph = structuredClone(flow.graph)
        const coder = graph.nodes.find(node => node.type === 'coder')
        if (coder?.config.profileId === profile.id) coder.config = { ...coder.config, agent: profile.agent, profile: { name: profile.name } }
        return reply({ version: flow.publishedVersion, graph, connectionIds: flow.connectionIds, source: id === project.id ? sourceOverride : personal.source })
      }
      if (flow) return reply(flow)
      if (tail === '/runs' && request.method() === 'POST') {
        const run = request.postDataJSON()
        runs.push(run)
        return holdRun ? holdRun.then((status = 201) => status === 201
          ? reply({ id: 'late-run' }, 201) : reply({ error: 'Yayımlanan sürüm değişti.' }, status)) : reply({ id: 'manual-run' }, 201)
      }
      if (tail === '/runs/manual-run') return reply({
        id: 'manual-run', flowId: runs.at(-1).flowId, status: 'succeeded', version: 1, input: runs.at(-1).input, steps: {},
      })
      return reply([])
    })

    const url = (projectId, suffix = '') => new URL(`/?project=${projectId}${suffix}`, base).href
    const button = name => page.getByRole('button', { name, exact: true })
    const dialog = page.getByRole('dialog', { name: 'Akış oluştur' })
    const template = dialog.getByLabel('Başlangıç şablonu')
    const draftName = dialog.getByLabel('Akış adı')
    const branch = dialog.getByLabel('Hedef dal', { exact: true })
    const coder = dialog.getByLabel('Kodlayıcı profili')
    const writer = dialog.getByLabel('GitHub yazma bağlantısı (isteğe bağlı)')
    const returnDraft = button('Akış taslağına dön')
    await page.goto(url(project.id, '&view=agents'))
    const profileCard = page.locator('article').filter({ has: page.getByRole('heading', { name: profile.name }) })
    await profileCard.getByRole('button', { name: 'Bağlantıyı test et' }).click()
    await profileCard.getByText('Son sürüm test edildi').waitFor()
    await page.getByRole('link', { name: 'Akışlar', exact: true }).click()
    for (const width of [320, 390]) {
      await page.setViewportSize({ width, height: 860 })
      await button('Akış oluştur').waitFor()
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `First-use page fits ${width}px`)
    }
    await button('Akış oluştur').click()
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, 'First-use dialog fits 390px')
    await page.setViewportSize({ width: 1180, height: 860 })
    assert.equal(await template.inputValue(), 'manual-task')
    assert.equal(await coder.inputValue(), profile.id, 'A tested profile takes precedence over an earlier untested profile.')
    await openStep(dialog, 'Ayarlar')
    await branch.waitFor()
    const delivery = dialog.getByRole('group', { name: 'Teslimat' })
    assert.equal(await delivery.getByRole('radio').count(), 3, 'Delivery choices are native radios.')
    assert.equal(await delivery.getByRole('radio', { name: 'Taslak çekme isteği', exact: true }).isChecked(), true, 'A configured GitHub writer enables draft PR delivery.')
    assert.equal(await delivery.getByRole('radio', { name: 'Hedef dala birleştir', exact: true }).isEnabled(), true)
    await delivery.getByText('Testler ve inceleme geçince çekme isteği açılır ve hedef dala otomatik birleştirilir.', { exact: false }).waitFor()

    await dialog.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await dialog.getByText('GitHub veya Azure DevOps adresi gir', { exact: true }).click()
    await dialog.getByLabel('Akışın HTTPS depo adresi').fill(sourceOverride.location)
    await dialog.getByRole('button', { name: 'Bu adresi kullan' }).click()
    await dialog.getByRole('radio', { name: 'Hedef dala birleştir', exact: true }).check()
    await openStep(dialog, 'Şablon')
    await draftName.fill('Panelden ödeme doğrulaması')
    await openStep(dialog, 'Ayarlar')
    await branch.fill('release')
    await writer.selectOption(personalWriter.id)

    const checkDraft = async () => {
      await dialog.getByText('team/override', { exact: true }).waitFor()
      assert.equal(await dialog.locator('[aria-current="step"]').innerText().then(text => text.includes('Ayarlar')), true, 'Returning reopens the step that was left.')
      assert.equal(await template.inputValue(), 'manual-task')
      assert.equal(await draftName.inputValue(), 'Panelden ödeme doğrulaması')
      assert.equal(await branch.inputValue(), 'release')
      await writer.getByRole('option', { name: /Kişisel PR anahtarı/ }).waitFor({ state: 'attached' })
      assert.equal(await writer.inputValue(), personalWriter.id)
      assert.equal(await coder.inputValue(), profile.id)
      assert.equal(await dialog.getByRole('radio', { name: 'Hedef dala birleştir', exact: true }).isChecked(), true)
    }

    await dialog.getByRole('button', { name: 'Bağlantılar', exact: true }).click()
    await returnDraft.waitFor()
    await page.goBack()
    await checkDraft()

    await dialog.getByRole('button', { name: 'Proje kaynakları', exact: true }).click()
    await returnDraft.click()
    await checkDraft()

    await dialog.getByRole('button', { name: 'Proje ayarları', exact: true }).click()
    await page.getByRole('dialog', { name: 'Kod kaynağını değiştir', exact: true }).getByRole('button', { name: 'Pencereyi kapat' }).click()
    await returnDraft.waitFor()
    const draftKey = `studio-flow-draft/v1/${owner.id}/${project.id}`
    const saved = await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)), draftKey)
    assert.deepEqual(saved.draft.linked, { source: sourceOverride })
    assert.equal(JSON.stringify(saved).includes(profile.instructions), false)
    assert.equal(new URL(page.url()).search.includes('release'), false)
    project.source = nextSource

    actor = { ...owner, id: 'another-owner' }
    await page.goto(url(project.id, '&view=connections&oauth=linked'))
    await page.getByRole('heading', { name: 'Bağlantılar' }).waitFor()
    assert.equal(await returnDraft.count(), 0, 'Another Studio user cannot recover the first user’s draft.')
    actor = owner
    await page.goto(url(personal.id, '&view=connections&oauth=linked'))
    await page.getByRole('heading', { name: 'Bağlantılar' }).waitFor()
    assert.equal(await returnDraft.count(), 0, 'Another project in the same tab cannot recover the draft.')
    await page.goto(url(project.id, '&view=connections&oauth=linked'))
    await returnDraft.click()
    await checkDraft()

    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(link => link.searchParams.get('flow') === 'task-1')
    const manual = posted[0]
    assert.deepEqual(manual.graph.nodes.map(node => node.type), ['trigger', 'coder', 'test', 'reviewer', 'deliver'])
    assert.deepEqual(manual.graph.nodes[0].config, { repository: sourceOverride })
    assert.deepEqual([manual.graph.nodes[1].config.profileId, manual.graph.nodes[1].config.profileRevision], [profile.id, profile.revision])
    // A profile-backed coder cannot run as an agent, so it keeps prompt execution without agent fields.
    assert.deepEqual([manual.graph.nodes[1].config.execution, manual.graph.nodes[1].config.interaction, manual.graph.nodes[1].config.agentLimits], [undefined, undefined, undefined])
    assert.match(manual.graph.nodes[1].config.prompt, /Panelde girilen görevin başlığını ve açıklamasını/)
    assert.equal(manual.graph.nodes[3].config.agent, 'copilot')
    assert.deepEqual(manual.graph.nodes[4].config, { mode: 'merge-pr', connection: 'delivery', base: 'release' })
    assert.deepEqual(manual.connectionIds, { copilot: copilot.id, delivery: personalWriter.id })
    assert.equal(await page.evaluate(key => sessionStorage.getItem(key), draftKey), null)

    await button('Yayımla ve çalıştır').click()
    const launch = page.getByRole('dialog', { name: 'Görevi çalıştır' })
    await launch.getByLabel('Görev başlığı').fill('Kart doğrulama hatasını düzelt')
    await launch.getByLabel('Görev açıklaması').fill('Geçersiz kart reddedilmeli.')
    await launch.getByText('Ek görev girdisi (JSON)', { exact: true }).click()
    await launch.getByRole('textbox', { name: 'Ek görev girdisi (JSON)' }).fill('{"fixtureInput":true}')
    await launch.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await launch.getByLabel(/Copilot/).selectOption(personalCopilot.id)
    await launch.getByRole('button', { name: 'Proje ayarlarını aç' }).click()
    await page.getByRole('dialog', { name: 'Kod kaynağını değiştir', exact: true }).getByRole('button', { name: 'Pencereyi kapat' }).click()
    await button('Görev formuna dön').click()
    assert.equal(await launch.getByLabel('Görev başlığı').inputValue(), 'Kart doğrulama hatasını düzelt')
    assert.equal(await launch.getByLabel('Görev açıklaması').inputValue(), 'Geçersiz kart reddedilmeli.')
    await launch.getByRole('button', { name: 'Çalıştır', exact: true }).click()
    await page.waitForURL(link => link.searchParams.get('run') === 'manual-run')
    assert.deepEqual(runs[0], {
      flowId: 'task-1', expectedVersion: 1, connectionIds: { copilot: personalCopilot.id },
      input: { title: 'Kart doğrulama hatasını düzelt', description: 'Geçersiz kart reddedilmeli.', fixtureInput: true },
    })

    project.source = initialSource
    await page.goto(url(project.id))
    await button('Akış oluştur').click()
    await template.selectOption('github-issue')
    await openStep(dialog, 'Ayarlar')
    assert.equal(await coder.inputValue(), profile.id)
    assert.equal(await writer.getByRole('option', { name: /Kişisel/ }).count(), 0)
    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(link => link.searchParams.get('flow') === 'task-2')
    assert.equal(posted[1].graph.nodes[0].config.githubIssueTask, true)
    assert.equal(posted[1].graph.nodes[1].config.profileId, profile.id)
    assert.deepEqual(posted[1].connectionIds, { copilot: copilot.id })

    await page.goto(url(personal.id))
    await button('Akış oluştur').click()
    await openStep(dialog, 'Ayarlar')
    await dialog.getByText(personalClaude.name, { exact: true }).waitFor()
    assert.equal(await dialog.getByLabel('Ajan sağlayıcısı').inputValue(), 'claude')
    assert.equal(await dialog.getByRole('radio', { name: 'Yalnızca kod farkı', exact: true }).isChecked(), true)
    for (const name of ['Taslak çekme isteği', 'Hedef dala birleştir'])
      assert.equal(await dialog.getByRole('radio', { name, exact: true }).isDisabled(), true, `${name} needs a GitHub repository.`)
    await dialog.getByText('Bu seçenek için bir GitHub deposu ve yazma izni gerekir.').first().waitFor()
    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await page.waitForURL(link => link.searchParams.get('flow') === 'task-3')
    assert.equal(posted[2].graph.nodes[1].config.connection, 'claude')
    assert.deepEqual(posted[2].graph.nodes[4].config, { mode: 'diff' })
    assert.equal(posted[2].connectionIds, undefined)

    const openInheritedDraft = async name => {
      await page.goto(url(project.id))
      await button('Akış oluştur').click()
      await draftName.fill(name)
      await openStep(dialog, 'Ayarlar')
      await writer.selectOption(personalWriter.id)
      await branch.fill('old-release')
    }
    const visitSourceSettings = () => dialog.getByRole('button', { name: 'Proje ayarları', exact: true }).click()
    const updateSource = async source => {
      await page.getByLabel('HTTPS depo adresi', { exact: true }).fill(source.location)
      await page.getByLabel('Dal, etiket veya commit (isteğe bağlı)').fill(source.ref)
      await button('Kaynağı kaydet').click()
      await page.getByText('Kod kaynağı güncellendi.', { exact: true }).waitFor()
      await returnDraft.click()
    }
    const checkInvalidated = async name => {
      await dialog.getByText('team/new-default', { exact: true }).waitFor()
      assert.equal(await draftName.inputValue(), name)
      assert.equal(await coder.inputValue(), profile.id)
      assert.equal(await dialog.getByRole('radio', { name: 'Taslak çekme isteği', exact: true }).isChecked(), true,
        'Draft PR stays the default while a writer connection can be chosen, even without a selected writer.')
      assert.equal(await branch.inputValue(), nextSource.ref)
      await writer.getByRole('option', { name: /Kişisel PR anahtarı/ }).waitFor({ state: 'attached' })
      assert.equal(await writer.inputValue(), '')
    }

    await openInheritedDraft('Kaynak ayarlarında bekleyen taslak')
    await visitSourceSettings()
    await updateSource({ ...initialSource, location: 'https://github.com/Team/First-Task', ref: 'next-ref' })
    assert.equal(await branch.inputValue(), 'old-release', 'A change to the same repository preserves the explicit target branch.')
    await writer.getByRole('option', { name: /Kişisel PR anahtarı/ }).waitFor({ state: 'attached' })
    assert.equal(await writer.inputValue(), personalWriter.id, 'A change to the same repository preserves the explicit writer.')
    await visitSourceSettings()
    await updateSource(nextSource)
    await dialog.getByText('Proje deposu değişti. Teslimat ayarlarını yeniden seçebilirsiniz.').waitFor()
    await checkInvalidated('Kaynak ayarlarında bekleyen taslak')
    await dialog.getByRole('button', { name: 'Pencereyi kapat' }).click()

    project.source = initialSource
    await openInheritedDraft('Hesap dönüşünde bekleyen taslak')
    await dialog.getByRole('button', { name: 'Bağlantılar', exact: true }).click()
    await returnDraft.waitFor()
    project.source = nextSource
    await page.goto(url(project.id, '&view=connections&oauth=linked'))
    await returnDraft.click()
    await checkInvalidated('Hesap dönüşünde bekleyen taslak')
    await dialog.getByRole('button', { name: 'Pencereyi kapat' }).click()

    project.source = nextSource
    await openInheritedDraft('Açık kod farkı seçimi')
    await writer.selectOption('')
    await dialog.getByRole('radio', { name: 'Taslak çekme isteği', exact: true }).check()
    await dialog.getByText('Yazma bağlantısını yukarıdan ya da çalıştırırken seçebilirsiniz.').waitFor()
    assert.equal(await dialog.getByText('bu depoya ayrı bir yazma bağlantısı veya izni ekleyin').count(), 0)
    await dialog.getByRole('radio', { name: 'Yalnızca kod farkı', exact: true }).check()
    await dialog.getByRole('button', { name: 'Bağlantılar', exact: true }).click()
    await returnDraft.click()
    assert.equal(await dialog.getByRole('radio', { name: 'Yalnızca kod farkı', exact: true }).isChecked(), true, 'A saved explicit diff choice is kept.')
    await dialog.getByRole('button', { name: 'Pencereyi kapat' }).click()

    await page.goto(url(bare.id))
    await button('Akış oluştur').click()
    await openStep(dialog, 'Ayarlar')
    assert.equal(await dialog.getByRole('radio', { name: 'Yalnızca kod farkı', exact: true }).isChecked(), true, 'Without a PR writer the default falls back to diff.')
    await dialog.getByText('Çekme isteği açmak için bir GitHub yazma bağlantısı gerekir', { exact: false }).waitFor()
    await dialog.getByText('Çekme isteği açmak için bir GitHub yazma bağlantısı gerekir', { exact: false }).getByRole('button', { name: 'Bağlantılar', exact: true }).waitFor()
    await dialog.getByRole('radio', { name: 'Taslak çekme isteği', exact: true }).check()
    await dialog.getByText('Çekme isteği için bu depoya ayrı bir yazma bağlantısı veya izni ekleyin.').waitFor()
    await dialog.getByRole('button', { name: 'Pencereyi kapat' }).click()

    const validGrant = { id: 'selected-checkout', name: 'Seçilen depo', kind: 'repository', provider: 'github', source: sourceOverride,
      config: { purposes: ['checkout'] } }
    repositoryGrants = [validGrant]
    await page.goto(url(project.id))
    await button('Akış oluştur').click()
    await openStep(dialog, 'Ayarlar')
    await dialog.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await dialog.getByLabel('Depo okuma izni').selectOption(validGrant.id)
    await dialog.getByText('team/override', { exact: true }).waitFor()
    await dialog.getByRole('radio', { name: 'Taslak çekme isteği', exact: true }).check()
    await writer.selectOption(personalWriter.id)
    await dialog.getByRole('button', { name: 'Bağlantılar', exact: true }).click()
    await returnDraft.waitFor()
    repositoryGrants = [{ ...validGrant, source: nextSource }]
    await page.goto(url(project.id, '&view=connections&oauth=linked'))
    await returnDraft.click()
    await dialog.getByText('team/override', { exact: true }).waitFor()
    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await dialog.getByRole('alert').getByText('Seçilen depo okuma izni artık kullanılamıyor.').waitFor()
    assert.equal(posted.length, 3, 'A grant reassigned to another repository cannot reuse the original writer.')
    await dialog.getByRole('button', { name: 'Pencereyi kapat' }).click()

    await page.goto(url(project.id))
    await button('Akış oluştur').click()
    await draftName.fill('Geç tamamlanan oluşturma')
    await openStep(dialog, 'Ayarlar')
    let releaseCreate
    holdCreate = new Promise(resolve => { releaseCreate = resolve })
    const postCreate = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/flows'))
    await dialog.getByRole('button', { name: 'Taslak oluştur' }).click()
    await postCreate
    await page.goBack()
    await dialog.waitFor({ state: 'hidden' })
    await button('Akış oluştur').click()
    await draftName.fill('Yeni bekleyen taslak')
    await openStep(dialog, 'Ayarlar')
    await dialog.getByRole('button', { name: 'Bağlantılar', exact: true }).click()
    await returnDraft.waitFor()
    const newerLocation = page.url()
    const newerDraft = await page.evaluate(key => sessionStorage.getItem(key), draftKey)
    const refreshedFlows = page.waitForResponse(response => response.request().method() === 'GET' && response.url().endsWith('/flows'))
    releaseCreate()
    await refreshedFlows
    holdCreate = undefined
    assert.equal(page.url(), newerLocation)
    assert.equal(await page.evaluate(key => sessionStorage.getItem(key), draftKey), newerDraft)
    await returnDraft.click()
    assert.equal(await draftName.inputValue(), 'Yeni bekleyen taslak')
    await dialog.getByRole('button', { name: 'Pencereyi kapat' }).click()
    await button('Geç tamamlanan oluşturma').waitFor()

    await page.goto(url(project.id, '&flow=task-1'))
    await button('Görevi çalıştır').click()
    await launch.getByLabel('Görev başlığı').fill('Geç tamamlanan çalıştırma')
    let releaseRun
    holdRun = new Promise(resolve => { releaseRun = resolve })
    const postRun = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/runs'))
    await launch.getByRole('button', { name: 'Çalıştır', exact: true }).click()
    await postRun
    await page.goBack()
    await launch.waitFor({ state: 'hidden' })
    await page.getByLabel('Proje', { exact: true }).selectOption(personal.id)
    await page.waitForURL(link => link.searchParams.get('project') === personal.id)
    const otherProject = page.url()
    const lateRun = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/runs'))
    releaseRun()
    await (await lateRun).finished()
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    await page.getByRole('button', { name: 'Panel görevi', exact: true }).waitFor()
    assert.equal(page.url(), otherProject)
    holdRun = undefined

    const requestFor = (path, method = 'POST') => page.waitForRequest(request => request.method() === method && request.url().endsWith(path))
    const responseFor = (path, method = 'POST') => page.waitForResponse(response => response.request().method() === method && response.url().endsWith(path))
    const waitForRender = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    const createFlow = dialog.getByRole('button', { name: 'Taslak oluştur', exact: true })
    const launchRun = launch.getByRole('button', { name: 'Çalıştır', exact: true })
    const openCreate = async name => {
      await page.goto(url(project.id))
      await button('Akış oluştur').click()
      await draftName.fill(name)
      await openStep(dialog, 'Ayarlar')
    }
    const openLaunch = async title => {
      await page.goto(url(project.id, '&flow=task-1'))
      await button('Görevi çalıştır').click()
      await launch.getByLabel('Görev başlığı').fill(title)
    }
    const visitConnections = () => dialog.getByRole('button', { name: 'Bağlantılar', exact: true }).click()
    const returnLaunch = button('Görev formuna dön')
    const expandLaunch = () => launch.getByRole('button', { name: 'Değiştir', exact: true }).click()
    const visitRunSettings = async () => {
      await expandLaunch()
      await launch.getByRole('button', { name: 'Proje ayarlarını aç' }).click()
      await page.getByRole('dialog', { name: 'Kod kaynağını değiştir', exact: true }).getByRole('button', { name: 'Pencereyi kapat' }).click()
    }

    await openCreate('Bağlantılarda tamamlanan taslak')
    holdCreate = new Promise(resolve => { releaseCreate = resolve })
    const suspendedCreate = requestFor('/flows')
    await createFlow.click()
    await suspendedCreate
    await visitConnections()
    await returnDraft.click()
    assert.equal(await dialog.getByRole('button', { name: 'Taslak oluşturuluyor…' }).isDisabled(), true)
    const createCount = posted.length
    await dialog.locator('form').evaluate(form => form.requestSubmit())
    await visitConnections()
    await returnDraft.waitFor()
    assert.equal(posted.length, createCount, 'Restoring a pending create cannot send it again.')
    assert.equal(await page.evaluate(key => sessionStorage.getItem(key), draftKey), null)
    const suspendedLocation = page.url()
    const createReceipt = responseFor('/flows', 'GET')
    releaseCreate()
    await createReceipt
    holdCreate = undefined
    await returnDraft.waitFor({ state: 'hidden' })
    assert.equal(page.url(), suspendedLocation)
    await page.goBack()
    await dialog.waitFor({ state: 'hidden' })
    await button('Bağlantılarda tamamlanan taslak').waitFor()

    await openCreate('Etkin formda reddedilen taslak')
    holdCreate = new Promise(resolve => { releaseCreate = resolve })
    const activeRejectedCreate = requestFor('/flows')
    await createFlow.click()
    await activeRejectedCreate
    releaseCreate(422)
    holdCreate = undefined
    await dialog.getByRole('alert').getByText('Taslak geçici olarak kaydedilemedi.').waitFor()
    assert.equal(await draftName.inputValue(), 'Etkin formda reddedilen taslak')
    assert.equal(await createFlow.isEnabled(), true)
    const successfulRetry = responseFor('/flows')
    await createFlow.click()
    await page.waitForURL(link => link.searchParams.get('flow') === `task-${posted.length}`)
    assert.equal((await successfulRetry).status(), 201)

    await openCreate('Bağlantılarda reddedilen taslak')
    holdCreate = new Promise(resolve => { releaseCreate = resolve })
    const suspendedRejectedCreate = requestFor('/flows')
    await createFlow.click()
    await suspendedRejectedCreate
    await visitConnections()
    await returnDraft.waitFor()
    const failedCreateReceipt = responseFor('/flows')
    releaseCreate(422)
    await (await failedCreateReceipt).finished()
    holdCreate = undefined
    await returnDraft.click()
    await dialog.getByRole('alert').getByText('Taslak geçici olarak kaydedilemedi.').waitFor()
    assert.equal(await draftName.inputValue(), 'Bağlantılarda reddedilen taslak')
    assert.equal(await createFlow.isEnabled(), true)

    await openLaunch('Ayarlarda tamamlanan çalıştırma')
    holdRun = new Promise(resolve => { releaseRun = resolve })
    const suspendedRun = requestFor('/runs')
    await launchRun.click()
    await suspendedRun
    await visitRunSettings()
    await returnLaunch.click()
    assert.equal(await launch.getByRole('button', { name: 'Başlatılıyor…' }).isDisabled(), true)
    const runCount = runs.length
    await launch.locator('form').evaluate(form => form.requestSubmit())
    await visitRunSettings()
    await returnLaunch.waitFor()
    assert.equal(runs.length, runCount, 'Restoring a pending run cannot launch it again.')
    const runLocation = page.url()
    const suspendedRunReceipt = responseFor('/runs')
    releaseRun()
    await (await suspendedRunReceipt).finished()
    await returnLaunch.waitFor({ state: 'hidden' })
    assert.equal(page.url(), runLocation)
    holdRun = undefined
    await page.goBack()
    await launch.waitFor({ state: 'hidden' })

    await openLaunch('Sürüm değişse de görev korunur')
    await launch.getByLabel('Görev açıklaması').fill('Kart kabul ölçütleri.')
    await launch.getByText('Ek görev girdisi (JSON)', { exact: true }).click()
    await launch.getByRole('textbox', { name: 'Ek görev girdisi (JSON)' }).fill('{"keepInput":true}')
    await expandLaunch()
    await launch.getByLabel(/Copilot/).selectOption(personalCopilot.id)
    holdRun = new Promise(resolve => { releaseRun = resolve })
    const activeConflict = requestFor('/runs')
    await launchRun.click()
    await activeConflict
    assert.equal(runs.at(-1).connectionIds.copilot, personalCopilot.id)
    flows.get(project.id)[0].publishedVersion = 2
    releaseRun(409)
    await launch.getByRole('alert').getByText(/Yeni sürümün bağlantılarını kontrol/).waitFor()
    await launch.getByText(/Yayımlanan v2 sürümü/).waitFor()
    assert.equal(await launch.getByLabel('Görev başlığı').inputValue(), 'Sürüm değişse de görev korunur')
    assert.equal(await launch.getByLabel('Görev açıklaması').inputValue(), 'Kart kabul ölçütleri.')
    assert.equal(await launch.getByRole('textbox', { name: 'Ek görev girdisi (JSON)' }).inputValue(), '{"keepInput":true}')
    await expandLaunch()
    assert.equal(await launch.getByLabel(/Copilot/).inputValue(), copilot.id)
    holdRun = undefined
    await launchRun.click()
    await page.waitForURL(link => link.searchParams.get('run') === 'manual-run')
    assert.equal(runs.at(-1).expectedVersion, 2)
    assert.deepEqual(runs.at(-1).connectionIds, {})

    await openLaunch('Terk edilen çalıştırma')
    holdRun = new Promise(resolve => { releaseRun = resolve })
    const staleRunPost = requestFor('/runs')
    await launchRun.click()
    await staleRunPost
    await page.goBack()
    await button('Akışlara dön').click()
    await button('Akış oluştur').click()
    await draftName.fill('Sürüm hatasından sonra yeni taslak')
    await openStep(dialog, 'Ayarlar')
    await visitConnections()
    await returnDraft.waitFor()
    const draftAfterRun = await page.evaluate(key => sessionStorage.getItem(key), draftKey)
    const staleRunReceipt = responseFor('/runs')
    releaseRun(409)
    await (await staleRunReceipt).finished()
    await waitForRender()
    holdRun = undefined
    assert.equal(await page.evaluate(key => sessionStorage.getItem(key), draftKey), draftAfterRun)
    await returnDraft.click()
    assert.equal(await draftName.inputValue(), 'Sürüm hatasından sonra yeni taslak')

    await page.setViewportSize({ width: 390, height: 860 })
    const composerProject = { ...personal, id: 'composer-fixture', source: initialSource }
    const composerFlows = []
    const composerPosts = { create: 0, publish: 0, run: 0 }
    const publishRevisions = []
    let runBody
    let publishedTask
    let releaseFlows
    await page.route('**/api/projects', route => route.fulfill({ json: [composerProject] }))
    await page.route(`**/api/projects/${composerProject.id}/**`, route => {
      const request = route.request()
      const path = new URL(request.url()).pathname.split(composerProject.id)[1]
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (path === '/connections') return reply([copilot, personalCopilot, personalWriter])
      if (path === '/connection-defaults') return reply({ personal: { 'github-write': personalWriter.id }, shared: {} })
      if (path === '/agent-profiles') return reply([{ ...profile, model: 'fixture-coding-model' }])
      if (path === '/flows' && request.method() === 'POST') {
        composerPosts.create += 1
        const flow = { ...request.postDataJSON(), id: 'composed-task', revision: 1, connectionIds: { copilot: copilot.id } }
        composerFlows.push(flow)
        return reply(flow, 201)
      }
      if (path === '/flows') return reply(composerFlows)
      if (path === '/flows/composed-task') return reply(composerFlows[0])
      if (path === '/flows/composed-task/draft') {
        const draft = request.postDataJSON()
        assert.equal(draft.revision, 1)
        composerFlows[0] = { ...composerFlows[0], graph: draft.graph, name: draft.name, revision: 2 }
        return reply(composerFlows[0])
      }
      if (path === '/flows/composed-task/publish') {
        composerPosts.publish += 1
        publishRevisions.push(request.postDataJSON().revision)
        if (composerPosts.publish === 1) return reply({ error: 'Yayımlama başarısız.' }, 503)
        if (composerPosts.publish === 2) {
          const graph = structuredClone(composerFlows[0].graph)
          graph.nodes.at(-1).config = { mode: 'merge-pr', connection: 'delivery', base: 'release' }
          composerFlows[0] = { ...composerFlows[0], graph, revision: 3,
            connectionIds: { copilot: copilot.id, delivery: personalWriter.id } }
          return reply({ error: 'Taslak sürümü değişti.' }, 409)
        }
        composerFlows[0] = { ...composerFlows[0], publishedVersion: 2 }
        publishedTask = { version: 2, graph: composerFlows[0].graph, connectionIds: composerFlows[0].connectionIds, source: initialSource }
        return reply(composerFlows[0])
      }
      if (path === '/flows/composed-task/published') return reply(publishedTask)
      if (path === '/runs' && request.method() === 'POST') {
        composerPosts.run += 1
        runBody = request.postDataJSON()
        if (composerPosts.run === 1) return reply({ error: 'Çalıştırma kaydedilemedi.' }, 503)
        return reply({ id: 'composed-run' }, 201)
      }
      if (path === '/runs/composed-run') return reply({
        id: 'composed-run', flowId: 'composed-task', status: 'succeeded', version: 2, input: runBody.input, steps: {},
      })
      return reply([])
    })
    await page.goto(url(composerProject.id))
    const launcher = page.getByRole('region', { name: 'Ne yapılmasını istiyorsunuz?' })
    const openTask = () => launcher.getByRole('button', { name: /^(Görev ver|Göreve devam et)$/ }).click()
    const composer = page.getByRole('dialog', { name: 'Görev ver', exact: true })
    const summary = composer.locator('dl')
    const giveTask = composer.getByRole('button', { name: 'Görev ver', exact: true })
    await openTask()
    await composer.getByRole('button', { name: 'Devam', exact: true }).click()
    assert.equal(await summary.isVisible(), false, 'An empty task does not continue to the next step.')
    await composer.getByLabel('Görev başlığı').fill('Sepet toplamını düzelt')
    await composer.getByLabel('Görev açıklaması ve kabul ölçütleri').fill('İndirimli toplam, kuruşa yuvarlanır.')
    await openStep(composer, 'Onay')
    await summary.getByText(/Takım kodlayıcısı.*fixture-coding-model/).waitFor()
    await summary.getByText('team/first-task').waitFor()
    await summary.getByText('main', { exact: true }).waitFor()
    await summary.getByText('Taslak çekme isteği', { exact: true }).waitFor()
    const taskBounds = await giveTask.boundingBox()
    assert.ok(taskBounds && taskBounds.y + taskBounds.height <= 860, 'Primary task action fits the mobile viewport')
    await openStep(composer, 'Ayarlar')
    await composer.getByRole('radio', { name: 'Yalnızca kod farkı', exact: true }).check()
    await openStep(composer, 'Onay')
    await summary.getByText('Kod farkı', { exact: true }).waitFor()
    await giveTask.click()
    const publishTask = composer.getByRole('button', { name: 'Akışı yayımla', exact: true })
    await publishTask.waitFor()
    const diffNote = composer.getByRole('status').filter({ hasText: 'Bu akış depoya bir şey göndermez; yalnızca indirilebilir kod farkı hazırlar.' })
    await diffNote.waitFor()
    await diffNote.getByRole('button', { name: 'Akışı düzenle' }).waitFor()
    assert.deepEqual(composerPosts, { create: 1, publish: 0, run: 0 })
    assert.equal(composerFlows[0].name, 'Görev akışı', 'A new task flow gets a generic name, not the task title.')
    assert.deepEqual(composerFlows[0].graph.nodes.at(-1).config, { mode: 'diff' })
    const manualGraph = structuredClone(composerFlows[0].graph)
    await publishTask.click()
    await composer.getByRole('alert').getByText('Yayımlama başarısız.').waitFor()
    assert.equal(await composer.getByLabel('Görev açıklaması ve kabul ölçütleri').inputValue(), 'İndirimli toplam, kuruşa yuvarlanır.')
    await openStep(composer, 'Görev')
    assert.equal(await composer.getByRole('button', { name: 'Başka görev hazırla' }).isEnabled(), true)
    await openStep(composer, 'Onay')
    await diffNote.getByRole('button', { name: 'Akışı düzenle' }).click()
    await page.waitForURL(link => link.searchParams.get('flow') === 'composed-task')
    await page.getByRole('textbox', { name: 'Akış adı', exact: true }).fill('Güncellenen sepet akışı')
    await button('Kaydet').click()
    await page.getByText('Taslak kaydedildi.', { exact: true }).waitFor()
    await button('Akışlara dön').click()
    await openStep(composer, 'Görev')
    await composer.getByText('Güncellenen sepet akışı', { exact: true }).waitFor()
    await openStep(composer, 'Onay')
    assert.deepEqual(composerPosts, { create: 1, publish: 1, run: 0 })
    await publishTask.click()
    await composer.getByRole('alert').getByText(/Görev akışı değişti/).waitFor()
    await summary.getByText('Hedef dala birleştir', { exact: true }).waitFor()
    await summary.getByText(/PR hedefi release/).waitFor()
    assert.equal(await diffNote.count(), 0, 'A merge flow does not show the diff-only note.')
    assert.equal(await composer.getByLabel('Görev başlığı').inputValue(), 'Sepet toplamını düzelt')
    assert.deepEqual(publishRevisions, [1, 2])
    assert.deepEqual(composerPosts, { create: 1, publish: 2, run: 0 })
    assert.equal(await launch.count(), 0)
    await publishTask.click()
    await launch.waitFor()
    assert.equal(await launch.getByLabel('Görev başlığı').inputValue(), 'Sepet toplamını düzelt')
    assert.equal(await launch.getByLabel('Görev açıklaması').inputValue(), 'İndirimli toplam, kuruşa yuvarlanır.')
    assert.deepEqual(publishRevisions, [1, 2, 3])
    assert.deepEqual(composerPosts, { create: 1, publish: 3, run: 0 })
    await launch.getByRole('button', { name: 'Değiştir', exact: true }).click()
    await launch.getByLabel(/Copilot/).selectOption(personalCopilot.id)
    await launch.getByRole('button', { name: 'Çalıştır', exact: true }).click()
    await launch.getByRole('alert').getByText('Çalıştırma kaydedilemedi.').waitFor()
    assert.deepEqual(runBody.connectionIds, { copilot: personalCopilot.id })
    await launch.getByRole('button', { name: 'Pencereyi kapat' }).click()
    await composer.getByText(/yayımlanan v2 ayarlarını/).waitFor()
    composerFlows[0] = { ...composerFlows[0], publishedVersion: 3, revision: 4 }
    publishedTask = { ...publishedTask, version: 3, source: nextSource }
    await composer.getByRole('button', { name: 'Çalıştırmayı hazırla' }).click()
    await launch.getByRole('alert').getByText(/Yayımlanan akış değişti/).waitFor()
    assert.equal(await launch.getByRole('button', { name: 'Çalıştır', exact: true }).isDisabled(), true)
    await launch.getByRole('button', { name: 'Pencereyi kapat' }).click()
    await composer.getByText(/yayımlanan v3 ayarlarını/).waitFor()
    await summary.getByText('team/new-default', { exact: false }).waitFor()
    assert.deepEqual(composerPosts, { create: 1, publish: 3, run: 1 })
    await composer.getByRole('button', { name: 'Çalıştırmayı hazırla' }).click()
    assert.equal(await launch.getByLabel('Görev açıklaması').inputValue(), 'İndirimli toplam, kuruşa yuvarlanır.')
    await launch.getByRole('button', { name: 'Çalıştır', exact: true }).click()
    await page.waitForURL(link => link.searchParams.get('run') === 'composed-run')
    assert.deepEqual(runBody, {
      flowId: 'composed-task', expectedVersion: 3, connectionIds: {},
      input: { title: 'Sepet toplamını düzelt', description: 'İndirimli toplam, kuruşa yuvarlanır.' },
    })
    await page.getByRole('link', { name: 'Akışlar', exact: true }).click()
    await openTask()
    await composer.getByLabel('Görev başlığı').fill('İkinci sepet görevi')
    await composer.getByLabel('Görev açıklaması ve kabul ölçütleri').fill('Boş sepetin toplamı sıfır.')
    const savedFlowSelect = composer.getByLabel('Görev akışı')
    // The flow that was just run is preselected and shown above the task fields, outside the settings.
    await composer.getByText(/Bu görev şu akışla çalışacak:/).waitFor()
    assert.equal(await savedFlowSelect.inputValue(), 'composed-task')
    assert.equal(await page.evaluate(() => Object.entries(localStorage).find(([key]) => key.startsWith('studio-task-flow/'))?.[1]), 'composed-task')
    assert.equal(await composer.getByRole('button', { name: 'Ayarlar', exact: true }).count(), 0, 'An existing flow shows no new-flow settings.')
    assert.deepEqual(composerPosts, { create: 1, publish: 3, run: 2 }, 'Opening the next task does not create or publish a flow.')
    await composer.getByRole('button', { name: 'Akışı düzenle' }).waitFor()
    await savedFlowSelect.selectOption('composed-task')
    await openStep(composer, 'Onay')
    await composer.getByRole('button', { name: 'Çalıştırmayı hazırla' }).click()
    await launch.waitFor()
    assert.equal(await launch.getByLabel('Görev başlığı').inputValue(), 'İkinci sepet görevi')
    await launch.getByRole('button', { name: 'Pencereyi kapat' }).click()
    const nonManual = { nodes: [publishedTask.graph.nodes[0]], edges: [] }
    composerFlows[0] = { ...composerFlows[0], graph: nonManual, publishedVersion: 4, revision: 5 }
    publishedTask = { ...publishedTask, graph: nonManual, version: 4 }
    await composer.getByRole('button', { name: 'Pencereyi kapat' }).click()
    await button('Akışları yenile').click()
    await launcher.getByRole('alert').getByText('Seçilen akış artık kullanılamıyor.').waitFor()
    await openTask()
    await composer.getByRole('alert').getByText('Seçilen akış artık kullanılamıyor.').waitFor()
    await openStep(composer, 'Görev')
    await savedFlowSelect.selectOption('')
    await openStep(composer, 'Ayarlar')
    await openStep(composer, 'Onay')
    await giveTask.waitFor()
    assert.equal(await composer.getByLabel('Görev başlığı').inputValue(), 'İkinci sepet görevi')
    assert.equal(await composer.getByLabel('Görev açıklaması ve kabul ölçütleri').inputValue(), 'Boş sepetin toplamı sıfır.')
    assert.deepEqual(composerPosts, { create: 1, publish: 3, run: 2 })
    // Preselection rules against a separate project: loading and failed flow lists, last-used with draft edits,
    // stale or non-task last-used ids, and the generic name on collision.
    const pick = { ...composerProject, id: 'pick-fixture' }
    const nonTask = { nodes: [manualGraph.nodes[0]], edges: [] }
    const taskFlow = (id, name, extra = {}) => ({ id, name, revision: 1, publishedVersion: 1, graph: manualGraph, connectionIds: { copilot: copilot.id }, ...extra })
    const published = { clean: taskFlow('clean', 'Temiz akış'), edited: taskFlow('edited', 'Düzenlenen akış', { draftDiffersFromPublished: true }),
      broken: taskFlow('broken', 'Bozulan akış', { draftDiffersFromPublished: true }),
      taken: taskFlow('taken', 'Görev akışı', { draftDiffersFromPublished: true }) }
    const publishedGraphs = { clean: manualGraph, edited: manualGraph, broken: nonTask, taken: nonTask }
    let pickList = []
    let holdFlows
    let failFlows = false
    let failPublished = false
    const pickPosts = []
    await page.route('**/api/projects', route => route.fulfill({ json: [pick] }))
    await page.route(`**/api/projects/${pick.id}/**`, async route => {
      const request = route.request()
      const path = new URL(request.url()).pathname.split(pick.id)[1]
      const reply = (json, status = 200) => route.fulfill({ json, status })
      if (path === '/connections') return reply([copilot, personalCopilot, personalWriter])
      if (path === '/connection-defaults') return reply({ personal: { 'github-write': personalWriter.id }, shared: {} })
      if (path === '/agent-profiles') return reply([{ ...profile, model: 'fixture-coding-model' }])
      if (path === '/flows' && request.method() === 'POST') {
        pickPosts.push(request.postDataJSON())
        return reply({ ...request.postDataJSON(), id: 'made', revision: 1 }, 201)
      }
      if (path === '/flows') {
        await holdFlows
        return failFlows ? reply({ error: 'Akışlar yüklenemedi.' }, 503) : reply(pickList)
      }
      const [, id, tail] = /^\/flows\/([^/]+)(.*)$/.exec(path) ?? []
      if (tail === '/published' && failPublished) return reply({ error: 'Yayımlanan sürüm okunamadı.' }, 503)
      if (tail === '/published' && publishedGraphs[id]) return reply({ version: 1, graph: publishedGraphs[id], connectionIds: { copilot: copilot.id }, source: initialSource })
      return reply([])
    })
    const lastUsedKey = `studio-task-flow/v1/${owner.id}/${pick.id}`
    const openPick = async (list, lastUsed) => {
      pickList = list
      await page.evaluate(([key, value]) => value ? localStorage.setItem(key, value) : localStorage.removeItem(key), [lastUsedKey, lastUsed])
      await page.goto(url(pick.id))
      await openTask()
    }
    const continueTask = composer.getByRole('button', { name: 'Devam', exact: true })
    const choice = () => composer.getByLabel('Görev akışı')
    holdFlows = new Promise(resolve => { releaseFlows = resolve })
    await openPick([published.clean])
    await composer.getByText('Görev akışları yükleniyor…').waitFor()
    await composer.getByRole('status').getByText('Görev akışı seçiliyor…').waitFor()
    await composer.getByLabel('Görev başlığı').fill('Yüklenirken görev')
    await composer.getByLabel('Görev açıklaması ve kabul ölçütleri').fill('Liste gelmeden akış oluşmaz.')
    assert.equal(await continueTask.isDisabled(), true, 'No task starts before the flow list loads.')
    assert.equal(pickPosts.length, 0)
    releaseFlows()
    await choice().waitFor()
    assert.equal(await choice().inputValue(), 'clean')
    holdFlows = undefined
    failFlows = true
    await openPick([published.clean])
    await composer.getByRole('alert').getByText('Akışlar yüklenemedi.').waitFor()
    assert.equal(await continueTask.isDisabled(), true, 'No flow is created while the flow list failed to load.')
    assert.equal(await page.getByText('Akışlar yükleniyor…').count(), 0, 'The library does not keep loading after the list failed.')
    failFlows = false
    await composer.getByRole('button', { name: 'Tekrar dene' }).click()
    await choice().waitFor()
    assert.equal(await choice().inputValue(), 'clean')
    assert.equal(pickPosts.length, 0)
    failPublished = true
    await openPick([published.edited])
    await composer.getByRole('alert').getByText('Yayımlanan sürüm okunamadı.').waitFor()
    assert.equal(await continueTask.isDisabled(), true, 'A failed published check does not default to a new flow.')
    failPublished = false
    await composer.getByRole('button', { name: 'Tekrar dene' }).click()
    await choice().waitFor()
    assert.equal(await choice().inputValue(), 'edited')
    assert.equal(pickPosts.length, 0)
    await openPick([published.clean, published.edited], 'edited')
    await choice().waitFor()
    assert.equal(await choice().inputValue(), 'edited', 'The last-used flow is kept even with unpublished edits.')
    await openPick([published.clean, published.edited], 'removed-flow')
    await choice().waitFor()
    assert.equal(await choice().inputValue(), 'clean', 'A stale last-used id falls back to the first runnable flow.')
    await openPick([published.broken, published.clean], 'broken')
    await choice().waitFor()
    assert.equal(await choice().inputValue(), 'clean', 'A last-used flow whose published version is not a panel task is skipped.')
    await openPick([published.broken, published.edited, published.taken])
    await choice().waitFor()
    assert.equal(await choice().inputValue(), 'edited', 'With no last-used flow, a flow with unpublished edits is preselected when its published version is a task.')
    await openPick([published.broken, published.taken])
    await choice().waitFor()
    assert.equal(await choice().inputValue(), '', 'Without a runnable flow the composer defaults to a new flow.')
    await composer.getByRole('button', { name: 'Ayarlar', exact: true }).waitFor()
    await composer.getByLabel('Görev başlığı').fill('Çakışan ad')
    await composer.getByLabel('Görev açıklaması ve kabul ölçütleri').fill('Genel ad numaralanır.')
    await openStep(composer, 'Onay')
    await giveTask.click()
    await composer.getByRole('button', { name: 'Akışı yayımla', exact: true }).waitFor()
    await openStep(composer, 'Görev')
    await composer.getByText('Taslak akış:').waitFor()
    assert.equal(pickPosts.length, 1)
    assert.equal(pickPosts[0].name, 'Görev akışı 2')
    console.log('PASS: mobile task entry, explicit publish and launch, draft and published-version recovery, and fallback from an unavailable saved flow.')

    console.log('PASS: first panel task with tested profile and configurable PR, scoped detour and OAuth restoration, manual launch draft, optional profile-backed GitHub intake, and personal-only manual fallback.')
    console.log('PASS: same-repository edits are retained, changed repositories invalidate held delivery settings, reassigned grants are rejected, and obsolete responses preserve the active draft or project.')
    console.log('PASS: pending and completed submissions survive return navigation without duplicates, rejected drafts retry, and run version conflicts retain the correct form.')
  } finally { await page.close() }
}

module.exports = { firstTaskSmoke }
