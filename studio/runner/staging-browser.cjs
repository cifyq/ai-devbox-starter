'use strict';

const {readFileSync} = require('node:fs');
const {chromium} = require('/usr/local/lib/node_modules/playwright');

const screenshotLimit = 24 * 1024;
const navigationLimit = 8;
const commitPattern = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/;

function isMainDocument(page, request) {
    if (!request.isNavigationRequest() || request.resourceType() !== 'document')
        return false;
    try {
        return request.frame() === page.mainFrame();
    } catch {
        return true;
    }
}

async function checkPage(context, check, revision) {
    const page = await context.newPage();
    page.setDefaultTimeout(6500);
    const evidence = {id: check.id, kind: 'browser', url: check.url, steps: [], passed: false};
    let screenshot;
    let screenshotOmitted = false;
    let failedNavigation = false;
    const navigations = [];
    if (revision)
        evidence.expectedRevision = revision;
    page.on('response', response => {
        if (!isMainDocument(page, response.request()))
            return;
        if (navigations.length === navigationLimit) {
            failedNavigation = true;
            return;
        }
        const header = response.headers()['x-commit-sha'];
        const observedRevision = typeof header === 'string' && commitPattern.test(header) ? header : null;
        navigations.push({url: response.url().slice(0, 300), observedRevision});
    });
    page.on('requestfailed', request => {
        if (isMainDocument(page, request))
            failedNavigation = true;
    });
    page.on('popup', () => { failedNavigation = true; });

    function checkNavigation() {
        if (revision) {
            const mismatch = navigations.find(item => item.observedRevision !== revision);
            evidence.observedRevision = mismatch ? mismatch.observedRevision : (navigations.at(-1)?.observedRevision ?? null);
            if (mismatch) {
                evidence.url = mismatch.url;
                evidence.detail = 'A browser navigation did not attest to the requested deployed revision.';
                evidence.failureKind = 'revision';
            }
        }
        if (!evidence.failureKind && (failedNavigation || !navigations.length)) {
            evidence.detail = 'The isolated browser could not confirm the requested page navigation.';
            evidence.failureKind = 'infrastructure';
        }
        return !evidence.failureKind;
    }

    try {
        const response = await page.goto(check.url, {waitUntil: 'domcontentloaded'});
        evidence.status = response?.status() ?? null;
        evidence.title = (await page.title()).slice(0, 250);
        if (checkNavigation()) {
            if (evidence.status !== (check.status ?? 200))
                throw new Error('The page returned a different status.');
            if (check.titleContains && !evidence.title.includes(check.titleContains))
                throw new Error('The page title did not contain the expected text.');
            if (check.bodyContains && !(await page.locator('body').innerText()).includes(check.bodyContains))
                throw new Error('The page body did not contain the expected text.');
            for (const [index, step] of check.steps.entries()) {
                const target = page.locator('css=' + step.selector);
                const entry = {step: index + 1, kind: step.kind, passed: false};
                evidence.steps.push(entry);
                if (step.kind === 'click') {
                    await target.click();
                } else if (step.kind === 'fill') {
                    await target.fill(step.text);
                } else if (step.kind === 'expectText') {
                    const expected = target.filter({hasText: step.text});
                    await expected.waitFor({state: 'visible'});
                    const text = await expected.innerText();
                    entry.observedText = text.slice(0, 500);
                    if (!text.includes(step.text))
                        throw new Error('The selected element did not contain the expected text.');
                } else {
                    evidence.detail = 'An unsupported interaction was requested.';
                    evidence.failureKind = 'infrastructure';
                    break;
                }
                await page.waitForLoadState('domcontentloaded');
                if (!checkNavigation())
                    break;
                entry.passed = true;
            }
            evidence.passed = !evidence.failureKind;
        }
    } catch {
        if (checkNavigation()) {
            evidence.detail = 'The page or configured interaction did not meet its assertion.';
            evidence.failureKind = 'assertion';
        }
    } finally {
        for (const quality of [52, 26]) {
            try {
                const encoded = (await page.screenshot({type: 'jpeg', quality, timeout: 2000})).toString('base64');
                if (encoded.length <= screenshotLimit) {
                    screenshot = encoded;
                    screenshotOmitted = false;
                    break;
                }
                screenshotOmitted = true;
            } catch {
                break;
            }
        }
        evidence.passed = checkNavigation() && evidence.passed;
        await page.close();
    }
    return {evidence, screenshot, screenshotOmitted};
}

async function main() {
    const settings = JSON.parse(readFileSync(0, 'utf8'));
    const browser = await chromium.launch({headless: true});
    try {
        const context = await browser.newContext({acceptDownloads: false, serviceWorkers: 'block', viewport: {width: 960, height: 640}});
        await context.routeWebSocket('**/*', socket => socket.close());
        await context.route('**/*', async route => {
            const request = route.request();
            const url = new URL(request.url());
            const read = ['GET', 'HEAD', 'OPTIONS'].includes(request.method());
            if (!read || url.origin !== settings.origin)
                return route.abort();
            try {
                const response = await route.fetch({maxRedirects: 0, timeout: 8000});
                if (response.status() >= 300 && response.status() < 400)
                    return route.abort();
                return route.fulfill({response});
            } catch {
                return route.abort();
            }
        });
        const checks = [];
        let screenshot;
        let screenshotOmitted = false;
        for (const check of settings.checks) {
            const result = await checkPage(context, check, settings.revision);
            checks.push(result.evidence);
            screenshot = result.screenshot ?? screenshot;
            screenshotOmitted ||= result.screenshotOmitted;
        }
        process.stdout.write(JSON.stringify({checks, screenshot, screenshotOmitted: !screenshot && screenshotOmitted}));
    } finally {
        await browser.close();
    }
}

main().catch(() => { process.exitCode = 1; });
