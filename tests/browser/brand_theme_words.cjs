/** node tests/browser/brand_theme_words.cjs before|after http://127.0.0.1:PORT OUTPUT */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const { renderedContrast } = require('./brand_theme.cjs');

const [, , phase, origin, output] = process.argv;
const after = phase === 'after';
const cases = {
    hub: ['hub', '#decks-list .decks-card__title'],
    words: ['words', 'a[href^="/words/1"]'],
    'words-search': ['search', 'a[href^="/words/1"]'],
    'words-filter': ['filter', 'a.vocab-table__english, a.vocab-mobile-card__english'],
    'words-filter-empty': ['filter', '.vocab-empty'],
    'words-empty': ['empty', '.vocab-empty'],
    word: ['word', '.wdet-hero__word'],
    'word-audio': ['audio', 'button.wdet-hero__btn--glass'],
    'word-long-no-media': ['long', '.wdet-hero__word'],
    reader: ['reader', '#main-content .card details'],
    'reader-empty': ['reader', '#main-content h1', 'empty'],
    collections: ['collections', '.collection-card'],
    'collections-search': ['collections_search', '.collection-card'],
    'collections-empty': ['collections_empty', '.collections-empty'],
    collection: ['collection', '.cd-word'],
    'collection-empty': ['collection_empty', '.cd-empty'],
    topic: ['topic', '.td-word-card'],
    'topic-empty': ['topic_empty', '.td-empty'],
    custom: ['custom', '.custom-list-page input'],
    'custom-empty': ['custom_empty', '.custom-list__empty'],
    map: ['map', '.vocab-map__legend'],
    'public-dictionary': ['public_dictionary', '.pdict-title', 'guest'],
    'public-search': ['public_search', '.pdict-title', 'guest'],
    'public-empty': ['public_empty', '.pdict-empty', 'guest'],
    'public-word': ['public_word', '.pubw-hero__word', 'guest'],
    'public-audio': ['public_audio', 'button.pubw-cta--glass', 'guest'],
    'public-long-no-media': ['public_long', '.pubw-hero__word', 'guest'],
    contrast: ['contrast', '#main-content h1', 'guest'],
};

async function capture(browser, name, [key, selector, mode = 'regular'], width, theme) {
    const context = await browser.newContext({
        baseURL: origin, viewport: { width, height: 900 }, colorScheme: theme, reducedMotion: 'reduce',
    });
    try {
        await context.route('**/*', route =>
            new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
        await context.addInitScript(choice => localStorage.setItem('llt:theme', choice), theme);
        const fixture = await context.request.get('/_qa/brand/login/' + mode);
        assert.equal(fixture.status(), 200);
        const urls = await fixture.json();
        const page = await context.newPage();
        page.setDefaultTimeout(4500);
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        const url = new URL(urls[key], origin);
        if (name === 'words-filter-empty') url.searchParams.set('level', 'A2');
        const response = await page.goto(url.href);
        assert.equal(response.status(), 200, name);
        assert.equal(new URL(page.url()).pathname, url.pathname, name);
        await page.locator(selector).filter({ visible: true }).first().waitFor();
        if (name === 'reader') await page.locator('details summary').getByText('Примеры из книг').first().click();
        await page.evaluate(async () => {
            await document.fonts.ready;
            for (const animation of document.getAnimations()) {
                if (Number.isFinite(animation.effect?.getComputedTiming().endTime)) animation.finish();
            }
        });
        const layout = await page.evaluate(() => ({
            theme: document.documentElement.dataset.theme || null,
            overflow: document.documentElement.scrollWidth > innerWidth,
            scrollWidth: document.documentElement.scrollWidth,
        }));
        if (['word-audio', 'public-audio'].includes(name)) {
            const audio = page.locator('#audioPlayer');
            assert.ok(await audio.evaluate(node => node.paused));
            const fetched = page.waitForResponse(resp => resp.url().endsWith('/pronunciation_en_teacher.mp3'));
            await page.locator(selector).click();
            assert.ok((await fetched).ok());
            await page.waitForFunction(() => document.getElementById('audioPlayer').readyState >= 2);
            await audio.evaluate(node => node.pause());
            await page.locator(selector).blur();
        }
        const pageScope = '#main-content';
        if (after) {
            assert.equal(layout.theme, mode === 'guest' ? null : theme, name);
            assert.equal(layout.overflow, false, JSON.stringify(layout));
            assert.deepEqual(errors, [], name);
            if (key === 'words' || name.startsWith('words-')) {
                const fits = await page.locator('.vocab-filters').evaluate(card => {
                    const { left, right } = card.getBoundingClientRect();
                    return [...card.querySelector('.vocab-filters__grid').children].every(control => {
                        const bounds = control.getBoundingClientRect();
                        return bounds.left >= left && bounds.right <= right;
                    });
                });
                assert.ok(fits, 'filter controls must fit inside the card');
            }
            if (name === 'words-filter-empty' || name === 'words-empty') {
                const message = page.locator('.vocab-empty__title');
                assert.equal((await message.innerText()).trim(), 'По этим фильтрам слов нет');
                assert.equal(await page.locator('.vocab-empty__btn').getAttribute('href'), '/words');
            }
            if (name === 'words-filter') {
                assert.equal(await page.locator(selector).filter({ visible: true }).innerText(), 'schoolbag');
            }
            if (['words-filter', 'words-search', 'words-filter-empty', 'words-empty'].includes(name)) {
                const result = page.locator(selector).filter({ visible: true }).first();
                assert.ok(await result.evaluate(node => node.checkVisibility({ opacityProperty: true })));
            }
            if (['word', 'public-word', 'reader'].includes(name)) {
                const selector = name === 'reader' ? '.reader-vocabulary-page blockquote' : '.wprof-example';
                const example = page.locator(selector).filter({ visible: true }).first();
                assert.ok(await example.evaluate(node => {
                    const sample = document.createElement('span');
                    sample.style.backgroundColor = 'var(--llt-surface-accent)';
                    node.append(sample);
                    const same = getComputedStyle(node).backgroundColor === getComputedStyle(sample).backgroundColor;
                    sample.remove();
                    return same;
                }), 'example must use surface.accent');
            }
            if (name === 'hub') {
                const typography = await page.locator('#decks-list .decks-card__name').first().evaluate(node => ({
                    label: node.textContent.trim(), title: node.title, ellipsis: getComputedStyle(node).textOverflow,
                    clamp: getComputedStyle(node).webkitLineClamp,
                }));
                assert.ok(typography.label.length > 35);
                assert.equal(typography.title, typography.label);
                assert.ok(typography.ellipsis === 'ellipsis' || typography.clamp === '2');
            }
            if (['word', 'word-long-no-media', 'public-word', 'public-long-no-media'].includes(name)) {
                const term = await page.locator('.wdet-hero__word,.pubw-hero__word').evaluate(node => {
                    const css = getComputedStyle(node);
                    return [css.fontFamily, css.fontWeight, parseFloat(css.fontSize)];
                });
                assert.match(term[0], /Georgia/);
                assert.equal(term[1], '500');
                assert.ok(term[2] >= 36 && term[2] <= 48);
            }
            if (name.endsWith('no-media')) {
                assert.equal(await page.locator('.wdet-hero__btn--glass, button.pubw-cta--glass, .wprof-example').count(), 0);
            }
            for (const badge of await page.locator('.vocab-word-status,.vocab-word-frequency').filter({visible:true}).all()) {
                const fits = await badge.evaluate(node =>
                    node.clientWidth > 24 && node.scrollWidth <= node.clientWidth && node.scrollHeight <= node.clientHeight);
                assert.ok(fits, 'status or frequency label is clipped');
            }
            if (['words', 'collection', 'topic'].includes(name)) {
                for (const status of ['new', 'learning', 'review', 'mastered', 'excluded', 'not_added']) {
                    assert.ok(await page.locator('.vocab-word-status--' + status).filter({visible:true}).count(), status);
                }
            }
        }
        const rendered = await renderedContrast(page, pageScope);
        if (width > 320) {
            await page.screenshot({path: path.join(output, [name,width,theme,phase].join('-') + '.png'),
                fullPage:true, animations:'allow'});
        }
        return { case:name, width, requestedTheme:theme, ...layout, rendered };
    } finally { await context.close(); }
}

async function main() {
    assert.ok(['before','after'].includes(phase) && origin && output);
    await fs.mkdir(output, {recursive:true});
    const browser = await chromium.launch({executablePath:process.env.LLT_CHROMIUM_PATH});
    const filter = new RegExp(process.env.LLT_BRAND_CASE_FILTER || '.');
    const results = [];
    try {
        for (const width of (after ? [390,1440,320,1024,1280] : [390,1440])) {
            for (const [name, params] of Object.entries(cases).filter(([name]) => filter.test(name))) {
                if ([1024, 1280].includes(width) && !name.startsWith('words-filter')) continue;
                for (const theme of ['light','dark']) {
                    try {
                        results.push(await capture(browser, name, params, width, theme));
                    } catch (error) {
                        results.push({case:name,width,requestedTheme:theme,error:error.message});
                        console.error(name,width,theme,error.message);
                    }
                }
            }
        }
    } finally {
        await browser.close();
        await fs.writeFile(path.join(output, phase+'.json'), JSON.stringify(results,null,2));
    }
    const blocked = results.filter(row => row.error).length;
    const violations = results.reduce((sum,row) => sum + (row.rendered?.failures.length || 0), 0);
    const manual = results.reduce((sum,row) => sum + (row.rendered?.manual.length || 0), 0);
    console.log(phase, results.length, 'cases,', blocked, 'failed flows,', violations, 'contrast violations,', manual, 'manual');
    assert.equal(blocked, 0);
    if (after) {
        assert.equal(violations, 0);
        assert.equal(manual, 0);
    }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
