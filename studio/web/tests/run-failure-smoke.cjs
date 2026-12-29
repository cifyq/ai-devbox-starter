const assert = require('node:assert/strict')

async function runFailureSmoke(browser, base) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } })
  try {
    const project = { id: 'failed-project', name: 'Git projesi', role: 'owner', source: { kind: 'git', location: 'https://github.com/team/current', ref: 'main' } }
    const graph = { nodes: [
      { id: 'start', type: 'trigger', label: 'Başlat', x: 0, y: 0, config: {} },
      { id: 'test', type: 'test', label: 'API testi', x: 250, y: 0, config: { sourceConnection: ' \t ' } },
      { id: 'coder', type: 'coder', label: 'Kodlayıcı', x: 500, y: 0, config: {} },
    ], edges: [{ source: 'start', target: 'test' }, { source: 'test', target: 'coder' }] }
    const flow = { id: 'flow', name: 'API kontrolü', graph, revision: 1, publishedVersion: 1 }
    const oldSource = { kind: 'git', location: 'https://github.com/team/attempted.git', ref: 'retired' }
    const overriddenGraph = {
      ...graph,
      nodes: [{ ...graph.nodes[0], config: { repository: oldSource } }, graph.nodes[1]],
    }
    const run = {
      id: 'base-run', flowId: flow.id, status: 'failed', version: 1, source: oldSource, graph,
      createdAt: '2026-12-09T10:00:00Z', updatedAt: '2026-12-09T10:01:00Z',
      requestedBy: 'admin', steps: {}, error: 'The registered Git reference could not be fetched. Check its URL, reference and source connection.',
    }
    let admin = true
    let activeFlow = flow
    const snapshots = {
      structured: { ...run, error: 'Check repository read permission.', steps: {
        test: { status: 'failed', output: {
          errorCode: 'git_access_denied', repoAccess: 'anonymous', source: { ...oldSource, location: 'https://username:SECRET@github.com/team/attempted.git?token=QUERYSECRET' },
          summary: 'Repository access check.', artifacts: [{ name: 'Durum bilgisi', content: 'Git fixture' }],
        } },
      } },
      legacy: run,
      ref: { ...run, error: 'Unknown ref', steps: { test: { status: 'failed', output: { errorCode: 'git_ref_not_found', summary: 'Unknown ref' } } } },
      unavailable: { ...run, error: 'DNS failure', steps: { test: { status: 'failed', output: { errorCode: 'git_unavailable' } } } },
      test: { ...run, error: 'The test command failed.', steps: { test: { status: 'failed', output: { summary: 'Test çıktısı' } } } },
      restored: { ...run, status: 'succeeded', error: null, steps: { test: { status: 'succeeded', output: {
        summary: 'Project verification passed 1 of 1 checks.', packageRestore: { registries: ['nuget'], status: 'restored', packages: 3, testsOffline: true } } } } },
      restoredOnline: { ...run, status: 'succeeded', error: null, steps: { test: { status: 'succeeded', output: {
        summary: 'Release publish passed.', packageRestore: { registries: ['nuget'], status: 'restored', packages: 2, testsOffline: false } } } } },
      restoreFailed: { ...run, error: 'NuGet restore failed.', steps: { test: { status: 'failed', output: {
        errorCode: 'package_restore_failed', exitCode: 1, summary: 'NuGet restore failed for app/app.csproj.' } } } },
      servicesReady: { ...run, status: 'succeeded', error: null, steps: { test: { status: 'succeeded', output: {
        summary: 'Project verification passed 1 of 1 checks.', services: { status: 'ready', items: [
          { name: 'db', kind: 'postgres', version: '17', image: 'docker.io/library/postgres:17-alpine', imageId: 'sha256:0123456789abcdef0123', serverVersion: 'postgres (PostgreSQL) 17.12', status: 'healthy' },
          { name: 'cache', kind: 'redis', version: '7.2', image: 'docker.io/library/redis:7.2-alpine', imageId: 'sha256:fedcba9876543210fedc', serverVersion: 'Redis server v=7.2.17', status: 'healthy' }] } } } } },
      servicesFailed: { ...run, error: 'Services failed.', steps: { test: { status: 'failed', output: {
        errorCode: 'verification_unavailable', summary: 'Service db did not become healthy.', services: { status: 'failed', reason: 'unhealthy', items: [
          { name: 'db', kind: 'postgres', version: '17', status: 'unhealthy' }] } } } } },
      servicesCoder: { ...run, status: 'succeeded', error: null, steps: { coder: { status: 'succeeded', output: {
        execution: 'agent', summary: 'Agent finished.', services: { status: 'failed', reason: 'pull failed', items: [] } } } } },
      servicesCoderFailedSession: { ...run, error: 'The agent session failed.', steps: { coder: { status: 'failed', output: {
        errorCode: 'agent_failed', summary: 'The agent session failed.', services: { status: 'failed', reason: 'pull failed', items: [] } } } } },
      servicesCoderReady: { ...run, status: 'succeeded', error: null, steps: { coder: { status: 'succeeded', output: {
        execution: 'agent', summary: 'Agent finished.', services: { status: 'ready', items: [
          { name: 'db', kind: 'postgres', version: '17', image: 'docker.io/library/postgres:17-alpine', serverVersion: 'postgres (PostgreSQL) 17.12', status: 'healthy' }] } } } } },
      environmentBlocked: { ...run, status: 'succeeded', error: null, steps: { test: { status: 'succeeded', output: {
        verdict: 'approve', findings: [], environmentBlocked: ['<b>Gerçek</b> RabbitMQ gerekir: ortamda yok.', ' '] } } } },
      interrupted: { ...run, status: 'interrupted', error: 'The runner disconnected.' },
    }
    snapshots.workflowRef = { ...snapshots.ref, graph: overriddenGraph }

    await page.route('**/api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: { id: 'admin', username: 'admin', isAdmin: admin } })
      if (path === '/api/projects') return route.fulfill({ json: [{ ...project, role: admin ? 'owner' : 'member' }] })
      if (path.endsWith('/github-source')) return route.fulfill({ json: { source: project.source, connectionId: null } })
      if (path.endsWith('/github-source/app')) return route.fulfill({ json: { installUrl: null } })
      if (path.endsWith('/flows')) return route.fulfill({ json: [activeFlow] })
      if (path.endsWith('/flows/flow')) return route.fulfill({ json: activeFlow })
      if (path.endsWith('/flows/flow/published')) return route.fulfill({ json: { version: 1, graph, connectionIds: {} } })
      if (path.includes('/runs/')) {
        const id = path.split('/').at(-1)
        return route.fulfill({ json: { ...snapshots[id], id } })
      }
      return route.fulfill({ json: [] })
    })

    const open = key => page.goto(new URL(`/?project=${project.id}&view=runs&run=${key}`, base).href)
    const button = name => page.getByRole('button', { name, exact: true })
    const diagnostic = page.locator('.run-diagnostic')
    const result = page.getByRole('region', { name: 'Görev durumu', exact: true })
    await open('structured')
    await result.getByRole('heading', { name: 'Başarısız' }).waitFor()
    await result.getByText('API testi', { exact: true }).waitFor()
    await diagnostic.getByRole('heading', { name: 'Git deposuna erişilemedi', exact: true }).waitFor()
    assert.match(await diagnostic.innerText(), /https:\/\/github.com\/team\/attempted.git/)
    assert.match(await diagnostic.innerText(), /Studio bu istekte GitHub bağlantısı kullanmadı/)
    assert.doesNotMatch(await diagnostic.innerText(), /ayrıca seçilmiş depo bağlantıları/)
    assert.equal(await diagnostic.getByRole('button', { name: 'Akışı düzenle' }).count(), 0)
    assert.doesNotMatch(await diagnostic.innerText(), /username|SECRET|QUERYSECRET|team\/current/)
    await page.getByText('Ham adım çıktısı', { exact: true }).click()
    await page.getByText('Durum bilgisi', { exact: true }).waitFor()
    assert.doesNotMatch(await page.locator('body').innerText(), /username|SECRET|QUERYSECRET/)
    await button('GitHub erişimini ayarla').click()
    await page.waitForURL(url => url.searchParams.get('settings') === 'github')
    await page.getByRole('heading', { name: 'GitHub depo erişimi', exact: true }).waitFor()
    assert.equal(await button('Kaynağı değiştir').getAttribute('aria-expanded'), 'false')
    await page.goBack()
    await button('Yeni çalıştırma başlat').click()
    const startDialog = page.getByRole('dialog', { name: 'Görevi çalıştır' })
    await startDialog.getByRole('group', { name: 'Çalıştırma özeti' }).getByText(/team\/current/).waitFor()
    await startDialog.getByRole('button', { name: 'Değiştir', exact: true }).click()
    assert.equal(await startDialog.getByRole('combobox').count(), 0)
    await page.keyboard.press('Escape')

    await open('ref')
    await button('Proje kaynağını düzenle').click()
    await page.waitForURL(url => url.searchParams.get('settings') === 'source')
    await page.getByRole('heading', { name: 'Varsayılan kod kaynağı', exact: true }).waitFor()
    assert.equal(await button('Düzenlemeyi kapat').getAttribute('aria-expanded'), 'true')
    const sourceRef = page.getByRole('textbox', { name: 'Dal, etiket veya commit (isteğe bağlı)', exact: true })
    await sourceRef.waitFor()
    assert.equal(await sourceRef.inputValue(), project.source.ref)

    activeFlow = { ...flow, graph: overriddenGraph }
    await open('workflowRef')
    await button('Akış deposunu düzenle').click()
    await page.waitForURL(url => url.searchParams.get('flow') === flow.id)
    const inspector = page.locator('#editor-inspector')
    await inspector.getByRole('region', { name: 'Akış deposu' }).getByText(/team\/attempted/).waitFor()
    assert.equal(new URL(page.url()).searchParams.has('settings'), false)
    activeFlow = flow

    await open('legacy')
    await diagnostic.getByRole('heading', { name: 'Git kaynağı alınamadı', exact: true }).waitFor()
    assert.match(await diagnostic.innerText(), /retired/)
    assert.doesNotMatch(await diagnostic.innerText(), /Studio bu istekte GitHub bağlantısı kullanmadı/)
    assert.match(await diagnostic.innerText(), /yeni bir çalıştırma başlatın/)
    await open('unavailable')
    await button('Aynı kaynakla yeniden dene').waitFor()

    admin = false
    await open('structured')
    await button('GitHub erişimini ayarla').click()
    await button('GitHub ile bağlan').waitFor()
    assert.equal(await button('Kaynağı kaydet').count(), 0)
    await open('ref')
    await diagnostic.getByRole('heading', { name: 'Git referansı bulunamadı' }).waitFor()
    assert.equal(await button('Proje kaynağını düzenle').count(), 0)
    assert.match(await diagnostic.innerText(), /Studio yöneticinize/)
    await open('test')
    const evidence = page.getByRole('link', { name: 'Başarısız testi incele' })
    assert.equal(await evidence.getAttribute('href'), '#run-step-test')
    await open('restored')
    await page.getByTestId('package-restore').getByText("NuGet paketleri nuget.org'dan geri yüklendi (3 paket); testler ağsız çalıştı.").waitFor()
    assert.equal(await page.getByTestId('package-restore-failed').count(), 0)
    await open('restoredOnline')
    const online = page.getByTestId('package-restore')
    await online.waitFor()
    assert.equal((await online.innerText()).trim(), "NuGet paketleri nuget.org'dan geri yüklendi (2 paket).")
    await open('restoreFailed')
    await page.getByTestId('package-restore-failed').getByText('NuGet paketleri geri yüklenemedi. Yalnızca nuget.org paketleri kullanılabilir; ayrıntı için package-restore.log dosyasına bakın.').waitFor()
    assert.equal(await page.getByTestId('package-restore').count(), 0)
    await open('servicesReady')
    const ready = page.getByTestId('services-evidence')
    await ready.getByText('Servisler başlatıldı ve sağlıklı: db (PostgreSQL 17.12), cache (Redis server v=7.2.17); testler yalnızca bu servislere erişebilen iç ağda çalıştı.', { exact: true }).waitFor()
    assert.equal(await ready.locator('details').count(), 2)
    await ready.locator('details').first().getByText('0123456789ab', { exact: false }).waitFor({ state: 'attached' })
    await open('servicesFailed')
    await page.getByTestId('services-evidence').getByText('Servisler başlatılamadı: db (unhealthy). Ayrıntı için services.log dosyasına bakın.', { exact: true }).waitFor()
    await open('servicesCoder')
    await page.getByTestId('services-evidence').getByText('Ajan oturumunda servisler başlatılamadı; servisler test adımında başlatılır.', { exact: true }).waitFor()
    await open('servicesCoderFailedSession')
    await page.getByTestId('services-evidence').getByText('Ajan oturumunda servisler başlatılamadı; servisler test adımında başlatılır.', { exact: true }).waitFor()
    await open('servicesCoderReady')
    await page.getByTestId('services-evidence').getByText('Servisler başlatıldı ve sağlıklı: db (PostgreSQL 17.12); ajan oturumu bu servislere ve filtrelenmiş çıkış ağına erişebildi.', { exact: true }).waitFor()
    await open('environmentBlocked')
    const blocked = page.getByTestId('review-environment-blocked')
    await blocked.getByRole('heading', { name: 'Ortamda doğrulanamayanlar (engellemez)' }).waitFor()
    await blocked.getByText('İnceleyici bu maddeleri Studio test ortamının sağlayamadığı bir yetenek gerektirdiği için ayrı kaydetti; düzeltme turunu başlatmaz ve kodlayıcıya gönderilmez.', { exact: true }).waitFor()
    assert.deepEqual(await blocked.getByRole('listitem').allTextContents(), ['<b>Gerçek</b> RabbitMQ gerekir: ortamda yok.'])
    assert.equal(await blocked.locator('b').count(), 0)
    await open('restored')
    assert.equal(await page.getByTestId('services-evidence').count(), 0)
    await open('interrupted')
    await result.getByRole('heading', { name: 'Kesintiye uğradı' }).waitFor()
    await result.getByText('Devam etmeden önce kayıtlı adımları ve sağlayıcıdaki sonucu kontrol edin.').waitFor()
    await diagnostic.getByRole('heading', { name: 'Çalıştırma kesintiye uğradı' }).waitFor()
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
    console.log('PASS: distinct GitHub access, project source and workflow repository remedies, historical sanitized source, role-specific actions, fresh runs and validation evidence.')
  } finally {
    await page.close()
  }
}

module.exports = { runFailureSmoke }
