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
    ...['settings', 'stats', 'modules', 'referrals', 'feedback-list', 'feedback-thread', 'password', 'deletion']
        .map(page => ({ name: 'account-' + page, page, extended: true, user: page === 'stats' ? 'stats' : undefined })),
    ...['dictation-legacy', 'audio-fill-blank', 'audio-fill-blank-legacy', 'translation', 'translation-legacy',
        'listening-quiz', 'dialogue-completion-quiz', 'ordering-quiz', 'translation-quiz',
        'shadow-reading', 'listening-immersion', 'final-test', 'writing-consent', 'writing-review']
        .map(page => ({ name: page, page, extended: true })),
    { name: 'final-test-question', page: 'final-test', extended: true, open: '.exam-intro .exam-primary', panel: '.exam-card' },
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
    ...['success', 'error', 'hint', 'info'].flatMap(role => [
        [role, role + '-text', role + '-bg', 4.5],
        [role + '-solid', 'on-solid', role + '-solid', 4.5],
    ]),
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

async function renderedContrast(page, modal) {
    return page.evaluate(modalSelector => {
        const scope = modalSelector ? document.querySelector(modalSelector) : document.body;
        const styles = new Map();
        const style = node => {
            if (!styles.has(node)) styles.set(node, getComputedStyle(node));
            return styles.get(node);
        };
        // Computed colors may use CSS Color 4 (for example after color-mix).
        // A 1px canvas normalizes them into sRGB and preserves their alpha.
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 1;
        const ctx = canvas.getContext('2d', { willReadFrequently: true });
        const colors = new Map();
        function rgba(value) {
            if (!colors.has(value)) {
                ctx.clearRect(0, 0, 1, 1);
                ctx.fillStyle = value;
                ctx.fillRect(0, 0, 1, 1);
                const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
                colors.set(value, [r, g, b, a / 255]);
            }
            return colors.get(value);
        }
        function over(top, bottom) {
            const alpha = top[3] + bottom[3] * (1 - top[3]);
            if (!alpha) return [0, 0, 0, 0];
            return [0, 1, 2].map(i => (top[i] * top[3] + bottom[i] * bottom[3] * (1 - top[3])) / alpha)
                .concat(alpha);
        }
        const canvasColor = style(document.documentElement).colorScheme === 'dark'
            ? [18, 18, 18, 1] : [255, 255, 255, 1];
        function paint(layer, node) {
            for (let ancestor = node; ancestor; ancestor = ancestor.parentElement) {
                const css = style(ancestor);
                if (layer[3] < 1 && css.backgroundImage !== 'none') return { image: label(ancestor) };
                layer = over(layer, rgba(css.backgroundColor));
                layer[3] *= Number(css.opacity);
                if (layer[3] === 1) return { color: layer };
            }
            return { color: over(layer, canvasColor) };
        }
        function luminance(color) {
            return color.slice(0, 3).map(n => n / 255)
                .map(n => n <= 0.04045 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4)
                .reduce((sum, n, i) => sum + n * [0.2126, 0.7152, 0.0722][i], 0);
        }
        function label(node) {
            const cls = Array.from(node.classList).slice(0, 3).join('.');
            return node.localName + (node.id ? '#' + node.id : cls ? '.' + cls : '');
        }
        function visible(node, rectangles) {
            if (node.closest('[inert], .visually-hidden, .sr-only')) return false;
            if (style(node).visibility !== 'visible') return false;
            const clips = [];
            for (let parent = node; parent && parent !== document.body; parent = parent.parentElement) {
                const css = style(parent);
                if (Number(css.opacity) === 0 || css.clipPath.startsWith('inset(50%')) return false;
                if ((css.overflowX === 'hidden' || css.overflowX === 'clip')
                    && (css.overflowY === 'hidden' || css.overflowY === 'clip')) clips.push(parent.getBoundingClientRect());
            }
            return [...rectangles].some(rect => rect.width > 1 && rect.height > 1 && rect.right > 0
                && rect.left < document.documentElement.clientWidth
                && clips.every(clip => rect.right > clip.left && rect.left < clip.right
                    && rect.bottom > clip.top && rect.top < clip.bottom));
        }
        const failures = [];
        const manual = [];
        let checks = 0;
        function record(node, kind, value, minimum, text, backgroundFrom = node, foregroundFrom = node) {
            const bg = paint([0, 0, 0, 0], backgroundFrom);
            const fg = paint(rgba(value), foregroundFrom);
            if (bg.image || fg.image) {
                manual.push({ selector: label(node), kind, text, image: bg.image || fg.image });
                return;
            }
            const luminances = [luminance(bg.color), luminance(fg.color)].sort((a, b) => b - a);
            const ratio = (luminances[0] + .05) / (luminances[1] + .05);
            checks++;
            if (ratio < minimum) {
                failures.push({ selector: label(node), kind, text, ratio: +ratio.toFixed(2), minimum,
                    foreground: fg.color.slice(0, 3).map(Math.round), background: bg.color.slice(0, 3).map(Math.round) });
            }
        }
        function inactive(node) {
            return node.closest(':disabled, [aria-disabled="true"]') || (node.control && node.control.disabled);
        }
        function textThreshold(css) {
            const size = parseFloat(css.fontSize);
            return size >= 24 || (size >= 18.66 && Number(css.fontWeight) >= 700) ? 3 : 4.5;
        }
        const range = document.createRange();
        for (const node of [scope, ...scope.querySelectorAll('*')]) {
            if (inactive(node) || !visible(node, node.getClientRects())) continue;
            const css = style(node);
            for (const child of node.childNodes) {
                if (child.nodeType !== Node.TEXT_NODE || !child.textContent.trim()) continue;
                range.selectNodeContents(child);
                if (visible(node, range.getClientRects())) {
                    record(node, 'text', css.color, textThreshold(css), child.textContent.trim().slice(0, 110));
                }
            }
            if (!node.matches('textarea, select, input:not([type=hidden]):not([type=button]):not([type=submit])')) continue;
            const sides = ['Top', 'Right', 'Bottom', 'Left'].filter(side =>
                parseFloat(css['border' + side + 'Width']) > 0 && css['border' + side + 'Style'] !== 'none');
            for (const color of new Set(sides.map(side => css['border' + side + 'Color']))) {
                record(node, 'border', color, 3, node.name || node.type || '', node.parentElement, node.parentElement);
            }
            // A slider's numeric input value is not painted as text. The
            // slider boundary is still included in the border checks above.
            if (node.matches('input[type=range]')) continue;
            const placeholder = node.matches('textarea, input') && !node.value && node.placeholder;
            if (placeholder || node.value && !node.matches('input[type=checkbox], input[type=radio]')) {
                const ink = placeholder ? getComputedStyle(node, '::placeholder') : css;
                record(node, placeholder ? 'placeholder' : 'value', ink.color, textThreshold(ink),
                    String(placeholder || node.selectedOptions?.[0]?.textContent || node.value).trim().slice(0, 110));
            }
        }
        return { checks, failures, manual };
    }, modal);
}

async function runCase(browser, item, width, theme) {
    const context = await browser.newContext({
        baseURL: origin, viewport: { width, height: 900 }, colorScheme: theme, reducedMotion: 'reduce',
    });
    try {
        await context.route('**/*', route =>
            new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
        await context.addInitScript(choice => {
            localStorage.setItem('llt:theme', choice);
            let seed = 4499;
            Math.random = () => {
                seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
                return seed / 0x100000000;
            };
        }, theme);
        const login = await context.request.get('/_qa/brand/login/' + (item.user || 'regular'));
        assert.ok(login.ok());
        const urls = await login.json();
        const page = await context.newPage();
        const errors = [];
        page.on('pageerror', err => errors.push(err.message));
        assert.ok(urls[item.page], item.name);
        const response = await page.goto(urls[item.page]);
        assert.equal(response.status(), 200, item.name);
        assert.equal(new URL(page.url()).pathname, new URL(urls[item.page], origin).pathname, item.name);
        if (await page.locator('#practice-screen').count()) {
            await page.locator('#practice-screen[aria-busy="false"]').waitFor();
        }
        if (item.name === 'dashboard-regular') await page.locator('#daily-plan [data-state="current"]').first().waitFor();
        if (item.name === 'dashboard-secured') await page.locator('.fox-complete').waitFor();
        if (item.name === 'dashboard-new') await page.locator('.study-start').waitFor();
        if (item.name === 'dictation') await page.locator('#guided-practice[data-dictation-layout], .dictation-lesson').waitFor();
        if (item.open) {
            const trigger = page.locator(item.open);
            if (item.name === 'final-test-question') await trigger.waitFor();
            if (!await trigger.isVisible()) await page.locator('.navbar-toggler:visible').first().click();
            await trigger.click();
            if (item.finish) await page.locator(item.finish).click();
            await page.locator(item.panel).waitFor();
            if (item.name === 'final-test-question') await page.locator('.exam-intro').waitFor({ state: 'hidden' });
            if (item.name === 'notifications') await page.locator('#notif-list').getByText('Первое занятие', {exact:true}).waitFor();
        }
        await page.evaluate(async () => {
            await document.fonts.ready;
            await Promise.all([...document.images]
                .filter(img => img.loading !== 'lazy')
                .map(img => img.decode().catch(() => undefined)));
            await Promise.all([...document.querySelectorAll('audio[preload="metadata"]')].map(media => {
                if (media.readyState || media.error || !media.currentSrc) return;
                return new Promise(resolve => {
                    media.addEventListener('loadedmetadata', resolve, { once: true });
                    media.addEventListener('error', resolve, { once: true });
                    setTimeout(resolve, 750);
                });
            }));
            // Match screenshot animation handling without waiting for decorative infinite animations.
            for (const animation of document.getAnimations()) {
                if (Number.isFinite(animation.effect?.getComputedTiming().endTime)) animation.finish();
            }
        });
        const data = await page.evaluate(panel => ({
            theme: document.documentElement.dataset.theme || null,
            bootstrapTheme: document.documentElement.dataset.bsTheme || null,
            horizontalOverflow: document.documentElement.scrollWidth > innerWidth,
            background: getComputedStyle(document.body).backgroundColor,
            bodyText: getComputedStyle(document.body).color,
            headingFont: document.querySelector('main h1') && getComputedStyle(document.querySelector('main h1')).fontFamily,
            layout: ['main', 'main h1', '.xp-bar'].map(selector => {
                const rect = document.querySelector(selector)?.getBoundingClientRect();
                return rect && [rect.x, rect.y, rect.width, rect.height].map(Math.round);
            }),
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
        data.rendered = await renderedContrast(page, item.name === 'feedback' ? item.panel : null);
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
    const filter = process.env.LLT_BRAND_CASE_FILTER ? new RegExp(process.env.LLT_BRAND_CASE_FILTER) : null;
    try {
        for (const width of (candidate ? [390, 1440, 320] : [390, 1440])) {
            for (const item of cases) {
                if ((item.mobile && width >= 992) || (filter && !filter.test(item.name))) continue;
                if (width === 320 && item.extended) continue;
                for (const theme of (item.light ? ['light'] : ['light', 'dark'])) {
                    results.push(await runCase(browser, item, width, theme));
                }
            }
        }
        await fs.writeFile(path.join(output, phase + '.json'), JSON.stringify(results, null, 2));
        const failures = results.reduce((sum, item) => sum + item.rendered.failures.length, 0);
        console.log(phase, results.length, 'cases,', failures, 'rendered violations');
        if (candidate) assert.equal(failures, 0, 'See after.json for violations');
    } finally { await browser.close(); }
}
module.exports = { renderedContrast };
if (require.main === module) main().catch(error => { console.error(error); process.exitCode = 1; });
