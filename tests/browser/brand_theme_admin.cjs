/* Run against a loopback-only synthetic admin stand. */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const { renderedContrast } = require('./brand_theme.cjs');

const [origin, output] = process.argv.slice(2);
const vendor = process.env.LLT_ADMIN_THEME_VENDOR;
const filter = process.env.LLT_BRAND_CASE_FILTER ? new RegExp(process.env.LLT_BRAND_CASE_FILTER) : null;
const chartPages = new Set([
    'dashboard-charts', 'stats', 'acquisition', 'funnel', 'seo',
    'audio-charts', 'word-charts', 'book-charts', 'module-charts', 'system-charts',
]);
const assets = {
    '/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css': 'bootstrap.min.css',
    '/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js': 'bootstrap.bundle.min.js',
    '/npm/chart.js@4.4.0/dist/chart.umd.js': 'chart.umd.js',
};

async function routeAssets(context) {
    await context.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.origin === origin) return route.continue();
        const asset = assets[url.pathname];
        if (url.hostname !== 'cdn.jsdelivr.net' || !asset) return route.abort();
        if (!vendor) return route.continue();
        return route.fulfill({ path: path.join(vendor, asset),
            contentType: asset.endsWith('.css') ? 'text/css' : 'application/javascript' });
    });
}

async function auth(context, role) {
    const response = await context.request.get('/_qa/login/' + role);
    assert.ok(response.ok());
}

async function openThemeMenu(page) {
    await page.getByRole('button', { name: /Меню пользователя/ }).click();
    await page.locator('#admin-theme-choice').waitFor();
}

async function checkTheme(page, theme) {
    const values = await page.locator('html').evaluate(node => ({
        theme: node.dataset.theme, bootstrap: node.dataset.bsTheme, scheme: getComputedStyle(node).colorScheme,
        admin: node.classList.contains('llt-admin-document'),
    }));
    assert.equal(values.theme, theme);
    assert.equal(values.bootstrap, theme);
    if (values.admin || theme === 'dark') assert.equal(values.scheme, theme);
}

async function checkFirstPaint(browser, firstPath) {
    const context = await browser.newContext({ baseURL: origin, colorScheme: 'dark' });
    await routeAssets(context);
    try {
        await auth(context, 'admin');
        const page = await context.newPage();
        let releaseCss;
        let reachedCss;
        const css = new Promise(resolve => { releaseCss = resolve; });
        const reached = new Promise(resolve => { reachedCss = resolve; });
        await page.route('**/css/design-system.css?*', async route => {
            reachedCss();
            await css;
            await route.continue();
        });
        const navigation = page.goto(firstPath);
        try {
            await reached;
            await page.waitForFunction(() => document.documentElement.dataset.theme === 'dark');
            assert.equal(await page.locator('html').getAttribute('data-bs-theme'), 'dark');
        } finally { releaseCss(); }
        await navigation;
        await checkTheme(page, 'dark');
    } finally { await context.close(); }
}

async function checkSharedPreference(browser, firstPath) {
    const context = await browser.newContext({ baseURL: origin, colorScheme: 'light', viewport: { width: 390, height: 900 } });
    await routeAssets(context);
    try {
        await auth(context, 'admin');
        const page = await context.newPage();
        await page.goto(firstPath);
        await checkTheme(page, 'light');
        const cabinet = await context.newPage();
        await cabinet.setViewportSize({width: 1440, height: 900});
        await cabinet.goto('/learn/');
        await checkTheme(cabinet, 'light');
        await openThemeMenu(page);
        await page.locator('#admin-theme-choice').selectOption('dark');
        await cabinet.waitForFunction(() => document.documentElement.dataset.theme === 'dark');
        await checkTheme(page, 'dark');
        await checkTheme(cabinet, 'dark');
        await cabinet.locator('#userDropdown').click();
        await cabinet.locator('#cabinet-theme-choice').selectOption('light');
        await page.waitForFunction(() => document.documentElement.dataset.theme === 'light');
        await checkTheme(page, 'light');
        await page.locator('#admin-theme-choice').selectOption('dark');
        await page.reload();
        await openThemeMenu(page);
        assert.equal(await page.locator('#admin-theme-choice').inputValue(), 'dark');
        await page.keyboard.press('Tab');
        await page.locator('#admin-theme-choice').focus();
        assert.equal(await page.locator('#admin-theme-choice').evaluate(node => getComputedStyle(node).outlineStyle), 'solid');
        await page.locator('#admin-theme-choice').selectOption('system');
        await checkTheme(page, 'light');
        await page.keyboard.press('Escape');
        await page.locator('#admin-theme-choice').waitFor({state: 'hidden'});
        await page.emulateMedia({ colorScheme: 'dark' });
        await page.waitForFunction(() => document.documentElement.dataset.theme === 'dark');
        await checkTheme(page, 'dark');
    } finally { await context.close(); }

    const noStorage = await browser.newContext({ baseURL: origin, colorScheme: 'dark' });
    await routeAssets(noStorage);
    try {
        await noStorage.addInitScript(() => {
            for (const method of ['getItem', 'setItem']) {
                Storage.prototype[method] = () => { throw new DOMException('unavailable', 'SecurityError'); };
            }
        });
        await auth(noStorage, 'admin');
        const page = await noStorage.newPage();
        await page.goto(firstPath);
        await checkTheme(page, 'dark');
    } finally { await noStorage.close(); }
}

async function checkChartUpdate(page) {
    const before = await page.evaluate(() => {
        const canvases = [...document.querySelectorAll('canvas')];
        const charts = canvases.map(node => window.Chart?.getChart(node)).filter(Boolean);
        window.adminQaCharts = charts;
        return charts.map(chart => {
            const dataset = chart.getDatasetMeta(0);
            const first = dataset.data[0]?.options || dataset.dataset?.options;
            return { id: chart.id, value: chart.data.datasets[0]?.data,
                tick: window.Chart.defaults.color, fill: first?.backgroundColor, border: first?.borderColor };
        });
    });
    if (!before.length) return null;
    await openThemeMenu(page);
    const previous = await page.locator('html').getAttribute('data-theme');
    const next = previous === 'light' ? 'dark' : 'light';
    await page.locator('#admin-theme-choice').selectOption(next);
    await page.waitForFunction(() => window.Chart.defaults.color === window.LLTChartTheme.color('text-secondary'));
    const after = await page.evaluate(() => window.adminQaCharts.map(chart => {
        const dataset = chart.getDatasetMeta(0);
        const first = dataset.data[0]?.options || dataset.dataset?.options;
        return { id: window.Chart.getChart(chart.canvas).id, value: chart.data.datasets[0]?.data,
            tick: window.Chart.defaults.color, fill: first?.backgroundColor, border: first?.borderColor };
    }));
    assert.ok(after.every((chart, index) => {
        const old = before[index];
        return chart.id === old.id && JSON.stringify(chart.value) === JSON.stringify(old.value)
            && chart.tick !== old.tick && (!old.fill && !old.border || chart.fill !== old.fill || chart.border !== old.border);
    }), JSON.stringify({ before, after }));
    return { before, after };
}

async function preparePackage(page, requested, fixture) {
    const data = structuredClone(fixture);
    if (requested === 'package-conflict') data.operations[0].before.sha256 = '0'.repeat(64);
    await page.locator('#content-zip').setInputFiles({
        name: 'theme-audit.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(data)),
    });
    await page.getByRole('button', { name: 'Проверить файл' }).click();
    await page.locator('#content-patch-preview').waitFor();
    if (requested === 'package-preview') await page.getByText('Было → станет', { exact: true }).click();
    if (requested === 'package-conflict') await page.getByText('Конфликт', { exact: true }).waitFor();
}

async function checkControls(page, selector = null) {
    return page.evaluate(scope => {
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 1;
        const context = canvas.getContext('2d', { willReadFrequently: true });
        function pixel(color) {
            context.clearRect(0, 0, 1, 1);
            context.fillStyle = color;
            context.fillRect(0, 0, 1, 1);
            return [...context.getImageData(0, 0, 1, 1).data];
        }
        function background(node) {
            for (let ancestor = node; ancestor; ancestor = ancestor.parentElement) {
                const rgba = pixel(getComputedStyle(ancestor).backgroundColor);
                if (rgba[3] === 255) return rgba;
            }
            return pixel(getComputedStyle(document.body).backgroundColor);
        }
        function luminance(rgb) {
            return rgb.slice(0, 3).map(value => value / 255)
                .map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4)
                .reduce((sum, value, index) => sum + value * [.2126, .7152, .0722][index], 0);
        }
        const failures = [];
        let checks = 0;
        for (const node of (scope ? document.querySelector(scope) : document).querySelectorAll('select, button i, a i')) {
            if (node.closest(':disabled, [aria-disabled="true"]') || !node.getClientRects().length) continue;
            const rect = node.getBoundingClientRect();
            const style = getComputedStyle(node);
            if (!rect.width || rect.left >= innerWidth || rect.right <= 0 || style.visibility !== 'visible') continue;
            // A Bootstrap select has a decorative arrow image; its text is on its solid fill.
            const select = node.matches('select');
            const border = select && parseFloat(style.borderTopWidth) > 0;
            const paints = select
                ? [[style.color, background(node), 4.5], ...(border ? [[style.borderTopColor, background(node.parentElement), 3]] : [])]
                : [[style.color, background(node), 3]];
            for (const [color, surface, minimum] of paints) {
                const a = luminance(pixel(color));
                const b = luminance(surface);
                const ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
                checks++;
                if (ratio < minimum) failures.push({ selector: node.id || node.className,
                    foreground: color, background: surface.slice(0, 3), ratio: +ratio.toFixed(2), minimum });
            }
        }
        return {checks, failures};
    }, selector);
}

async function measure(page, name, width, theme) {
    const details = await page.evaluate(() => ({
        overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
        clipped: [...document.querySelectorAll('.admin-main *')].filter(node => {
            const box = node.getBoundingClientRect();
            const parent = node.closest('.table-responsive, .overflow-auto');
            return box.width && box.right > innerWidth + 2 && !parent;
        }).slice(0, 8).map(node => node.className || node.tagName),
    }));
    details.contrast = await renderedContrast(page, null);
    details.controls = await checkControls(page);
    return { name, width, theme, ...details };
}

async function runCase(context, spec, width, theme, fixture) {
    const [name, url] = spec;
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    try {
        const response = await page.goto(url);
        const status = name.startsWith('error-') ? Number(name.slice(-3)) : 200;
        assert.equal(response.status(), status, name);
        assert.equal(new URL(page.url()).pathname, new URL(url, origin).pathname, name);
        await checkTheme(page, theme);
        if (name.startsWith('package-')) await preparePackage(page, name, fixture);
        const result = await measure(page, name, width, theme);
        if (width !== 320) {
            await page.evaluate(() => window.scrollTo({top: 0, behavior: 'instant'}));
            await page.screenshot({path: path.join(output, [name, width, theme].join('-') + '.png'),
                fullPage: true, animations: 'disabled'});
        }
        if (chartPages.has(name) && theme === 'light' && width === 1440 && !errors.length) {
            if (name === 'dashboard-charts') await page.getByRole('tab', {name: 'Пользователи'}).click();
            try {
                result.charts = await checkChartUpdate(page);
                assert.ok(result.charts, 'Charts must have data in the synthetic fixture');
            }
            finally {
                await page.evaluate(() => localStorage.removeItem('llt:theme'));
            }
        }
        return { ...result, errors };
    } finally { await page.close(); }
}

async function checkReminderDialog(browser, url, theme) {
    const context = await browser.newContext({ baseURL: origin, colorScheme: theme,
        viewport: { width: 390, height: 900 }, reducedMotion: 'reduce' });
    await routeAssets(context);
    try {
        await auth(context, 'admin');
        const page = await context.newPage();
        let posts = 0;
        await page.route('**/admin/reminders/**', route => {
            if (route.request().method() === 'GET') return route.continue();
            posts++;
            return route.abort();
        });
        await page.goto(url);
        await checkTheme(page, theme);
        const box = page.locator('.user-checkbox:not(:disabled)').first();
        assert.ok(await box.count(), 'Expected a synthetic reminder recipient');
        const picker = page.locator('details').filter({has: box});
        if (!await box.isVisible()) await picker.locator('summary').click();
        await box.check();
        await page.locator('#send-reminders').click();
        const dialog = page.getByRole('dialog', { name: 'Отправить рассылку?' });
        await dialog.waitFor();
        const contrast = await renderedContrast(page, '#reminder-confirmation');
        const controls = await checkControls(page, '#reminder-confirmation');
        await page.screenshot({path: path.join(output, `reminder-dialog-390-${theme}.png`), animations: 'disabled'});
        await dialog.getByRole('button', {name: 'Отмена'}).click();
        await dialog.waitFor({state: 'hidden'});
        assert.equal(posts, 0);
        return {name: 'reminder-dialog', width: 390, theme, contrast, controls, posts};
    } finally { await context.close(); }
}

async function main() {
    assert.ok(origin && output);
    assert.equal(new URL(origin).hostname, '127.0.0.1');
    await fs.mkdir(output, { recursive: true });
    const browser = await chromium.launch({ executablePath: process.env.LLT_CHROMIUM_PATH });
    const results = [];
    try {
        const qa = await browser.newContext({baseURL: origin});
        await auth(qa, 'admin');
        const fixture = await (await qa.request.get('/_qa/theme-fixtures')).json();
        await qa.close();
        const specs = Object.entries(fixture.links);
        specs.push(['package-preview', fixture.links.packages], ['package-conflict', fixture.links.packages]);
        for (const width of [390, 1440, 320]) {
            if (width === 320 && process.env.LLT_ADMIN_SKIP_320) continue;
            for (const theme of ['light', 'dark']) {
                const context = await browser.newContext({baseURL: origin, viewport: {width, height: 900},
                    reducedMotion: 'reduce', colorScheme: theme});
                try {
                    await routeAssets(context);
                    await auth(context, 'admin');
                    for (const spec of specs) {
                        if (filter && !filter.test(spec[0])) continue;
                        if (width === 320 && !['overview', 'users', 'packages', 'reminders'].includes(spec[0])) continue;
                        try { results.push(await runCase(context, spec, width, theme, fixture.package)); }
                        catch (error) { results.push({name: spec[0], width, theme, error: String(error)}); }
                    }
                } finally { await context.close(); }
            }
        }
        if (!filter) {
            await checkFirstPaint(browser, fixture.links.overview);
            await checkSharedPreference(browser, fixture.links.overview);
            for (const theme of ['light', 'dark']) {
                results.push(await checkReminderDialog(browser, fixture.links.reminders, theme));
            }
            const editor = await browser.newContext({ baseURL: origin, colorScheme: 'dark', viewport: { width: 390, height: 900 } });
            try {
                await routeAssets(editor);
                await auth(editor, 'editor');
                results.push(await runCase(editor, ['editor-inbox', fixture.links.inbox], 390, 'dark', fixture.package));
            } finally { await editor.close(); }
        }
    } finally {
        await fs.writeFile(path.join(output, 'matrix.json'), JSON.stringify(results, null, 2));
        await browser.close();
    }
    const violations = results.filter(row => row.overflow || row.clipped?.length || row.error || row.errors?.length || row.contrast?.failures.length || row.controls?.failures.length);
    console.log(JSON.stringify({ cases: results.length, violations: violations.length,
        renderedChecks: results.reduce((sum, row) => sum + (row.contrast?.checks || 0) + (row.controls?.checks || 0), 0) }));
    assert.equal(violations.length, 0, 'See matrix.json for violations');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
