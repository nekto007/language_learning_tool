/**
 * Repeatable site-theme visual matrix. The harness logs in through a synthetic
 * QA fixture and can run against the baseline or a candidate server.
 *
 * node tests/browser/brand_theme.cjs before|after http://127.0.0.1:PORT OUTPUT
 */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');

const [, , phase, origin, output] = process.argv;
const candidate = phase === 'after';
const cases = [
    { name: 'dashboard-regular', page: 'dashboard' },
    { name: 'dashboard-secured', page: 'dashboard', user: 'secured' },
    { name: 'dashboard-new', page: 'dashboard', user: 'new' },
    { name: 'account-menu', page: 'dashboard', open: '#userDropdown', panel: '.acct-menu.show' },
    { name: 'quick-actions', page: 'dashboard', open: '#quickActionsDropdown', panel: '[aria-labelledby="quickActionsDropdown"].show' },
    { name: 'notifications', page: 'dashboard', open: '#notif-bell', panel: '#notif-panel' },
    { name: 'more', page: 'dashboard', open: '[aria-controls="bottom-nav-dropdown"]', panel: '#bottom-nav-dropdown', mobile: true },
    { name: 'feedback', page: 'dashboard', open: '#feedback-fab', finish: '#feedback-popup-new', panel: '#feedback-modal' },
    { name: 'account-profile', page: 'account' },
    { name: 'dictation', page: 'dictation' },
    { name: 'legacy-study', page: 'legacy', light: true },
];
const tokenPairs = [
    ['body', 'text-primary', 'surface-page', 4.5],
    ['card', 'text-primary', 'surface-card', 4.5],
    ['secondary', 'text-secondary', 'surface-card', 4.5],
    ['secondary-page', 'text-secondary', 'surface-page', 4.5],
    ['link', 'brand-accent', 'surface-card', 4.5],
    ['primary', 'action-on-primary', 'action-primary', 4.5],
    ['primary-hover', 'action-on-primary', 'action-hover', 4.5],
    ['primary-pressed', 'action-on-primary', 'action-pressed', 4.5],
    ['control-border', 'border-control', 'surface-card', 3],
    ['focus', 'brand-accent', 'surface-card', 3],
    ...['success', 'error', 'hint', 'info'].map(role => [role, role + '-text', role + '-bg', 4.5]),
];

function luminance(hex) {
    return [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255)
        .map(n => n <= 0.04045 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4)
        .reduce((sum, n, i) => sum + n * [0.2126, 0.7152, 0.0722][i], 0);
}

async function paletteCheck(page) {
    const tokens = await page.evaluate(names => Object.fromEntries([...new Set(names)].map(name => [
        name, getComputedStyle(document.documentElement).getPropertyValue('--llt-' + name).trim(),
    ])), tokenPairs.flatMap(pair => pair.slice(1, 3)));
    return tokenPairs.map(([name, text, surface, minimum]) => {
        assert.match(tokens[text], /^#[a-f0-9]{6}$/i);
        assert.match(tokens[surface], /^#[a-f0-9]{6}$/i);
        const colors = [luminance(tokens[text]), luminance(tokens[surface])].sort((a, b) => b - a);
        const value = (colors[0] + 0.05) / (colors[1] + 0.05);
        assert.ok(value >= minimum, name + ': ' + value.toFixed(2));
        return { name, foreground: tokens[text], background: tokens[surface], ratio: +value.toFixed(2), minimum };
    });
}

async function runCase(browser, item, width, theme) {
    const context = await browser.newContext({
        baseURL: origin, viewport: { width, height: 900 }, colorScheme: theme, reducedMotion: 'reduce',
    });
    try {
        await context.route('**/*', route =>
            new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
        await context.addInitScript(choice => localStorage.setItem('llt:theme', choice), theme);
        const login = await context.request.get('/_qa/brand/login/' + (item.user || 'regular'));
        assert.ok(login.ok());
        const urls = await login.json();
        const page = await context.newPage();
        const errors = [];
        page.on('pageerror', err => errors.push(err.message));
        const response = await page.goto(urls[item.page]);
        assert.equal(response.status(), 200, item.name);
        if (item.name === 'dashboard-regular') await page.locator('#daily-plan [data-state="current"]').first().waitFor();
        if (item.name === 'dashboard-secured') await page.locator('.fox-complete').waitFor();
        if (item.name === 'dashboard-new') await page.locator('.study-start').waitFor();
        if (item.name === 'dictation') await page.locator('#guided-practice[data-dictation-layout], .dictation-lesson').waitFor();
        if (item.open) {
            const trigger = page.locator(item.open);
            if (!await trigger.isVisible()) await page.locator('.navbar-toggler:visible').first().click();
            await trigger.click();
            if (item.finish) await page.locator(item.finish).click();
            await page.locator(item.panel).waitFor();
            if (item.name === 'notifications') await page.locator('#notif-list').getByText('Первое занятие', {exact:true}).waitFor();
        }
        const data = await page.evaluate(panel => ({
            theme: document.documentElement.dataset.theme || null,
            bootstrapTheme: document.documentElement.dataset.bsTheme || null,
            horizontalOverflow: document.documentElement.scrollWidth > innerWidth,
            background: getComputedStyle(document.body).backgroundColor,
            bodyText: getComputedStyle(document.body).color,
            headingFont: document.querySelector('main h1') && getComputedStyle(document.querySelector('main h1')).fontFamily,
            panelRect: panel && (() => {
                const rect = document.querySelector(panel).getBoundingClientRect();
                return { left: Math.round(rect.left), right: Math.round(rect.right) };
            })(),
        }), item.panel);
        if (candidate) {
            if (item.light) {
                assert.notEqual(data.theme, 'dark');
            } else {
                assert.equal(data.theme, theme, item.name);
                assert.equal(data.bootstrapTheme, theme, item.name);
            }
            assert.equal(data.horizontalOverflow, false, item.name);
            if (data.panelRect) assert.ok(data.panelRect.left >= 0 && data.panelRect.right <= width, JSON.stringify({item:item.name,width,theme,...data}));
            assert.deepEqual(errors, [], item.name);
        }
        await page.evaluate(() => document.fonts.ready);
        if (width !== 320) {
            await page.screenshot({
                path: path.join(output, [item.name, width, theme, phase].join('-') + '.png'),
                fullPage: !item.panel, animations: 'disabled',
            });
        }
        if (candidate && item.name === 'dashboard-regular' && width === 1440) data.contrast = await paletteCheck(page);
        return { case: item.name, width, requestedTheme: theme, ...data, errors };
    } finally { await context.close(); }
}

async function main() {
    assert.ok(['before', 'after'].includes(phase) && origin && output);
    await fs.mkdir(output, { recursive: true });
    const browser = await chromium.launch({ executablePath: process.env.LLT_CHROMIUM_PATH });
    const results = [];
    try {
        for (const width of (candidate ? [390, 1440, 320] : [390, 1440])) {
            for (const item of cases) {
                if (item.mobile && width >= 992) continue;
                for (const theme of (item.light ? ['light'] : ['light', 'dark'])) {
                    results.push(await runCase(browser, item, width, theme));
                }
            }
        }
        await fs.writeFile(path.join(output, phase + '.json'), JSON.stringify(results, null, 2));
        console.log(phase, results.length, 'cases');
    } finally { await browser.close(); }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
