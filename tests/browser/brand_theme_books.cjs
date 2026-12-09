/** node tests/browser/brand_theme_books.cjs before|after http://127.0.0.1:PORT OUTPUT */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const { renderedContrast } = require('./brand_theme.cjs');

const [, , phase, origin, output] = process.argv;
const candidate = phase === 'after';
const shotFilter = new RegExp(process.env.LLT_BOOK_QA_SCREENSHOTS || '.');
const core = {
    catalogue: '.page-header-primary', empty: '.page-header-primary', legacy_catalogue: '.bklist-page',
    details: '.book-hero', legacy_details: '.breadcrumb', reader: '#chapterContent',
    short_reader: '#chapterContent', words: '.words-header', legacy_words: '.breadcrumb',
    selection: '.rs-page', courses: '.bc-page', course: '.cd-page', module: '.ml-page',
};
const modes = {
    anki_session: ['reveal'],
    comprehension_check: ['correct', 'incorrect'],
    context_review: ['correct', 'incorrect'],
    discussion: ['example'],
    final_test: ['correct', 'incorrect'],
    grammar_bridge: ['correct', 'incorrect'],
    keyword_transform: ['correct', 'incorrect'],
    language_focus: ['correct', 'incorrect'],
    match_headings: ['correct', 'incorrect'],
    open_cloze: ['correct', 'incorrect'],
    phrase_cloze: ['correct', 'incorrect'],
    reading_mcq: ['correct', 'incorrect'],
    reading_passage: ['correct', 'incorrect'],
    retelling: ['sample'],
    summary: ['self-assessment'],
    text: [],
    vocabulary: ['reveal'],
    word_formation: ['correct', 'incorrect'],
};

async function reach(page, name, state) {
    const correct = state === 'correct';
    const click = selector => page.locator(selector).first().click();
    const choose = selector => page.locator(selector).nth(correct ? 0 : 1).click();
    const fill = (selector, value) => page.locator(selector).first().fill(correct ? value : 'unrelated');
    const expect = (yes, no) => page.locator(correct ? yes : no).first().waitFor();
    switch (name) {
    case 'words':
        await page.locator('#selectAll').check();
        await page.locator('#bulkActionsPanel.show').waitFor();
        break;
    case 'reader': {
        const scroller = page.locator('.rdr-body');
        if (state === 'settings') {
            await click('[data-reader-panel="readerSettings"]');
            await page.locator('#readerSettings[open]').waitFor();
        } else if (state === 'toc') {
            await click('[data-reader-panel="readerToc"]');
            await page.locator('#readerToc[open]').waitFor();
        } else {
            await scroller.evaluate((el, state) => {
                el.scrollTop = (el.scrollHeight - el.clientHeight) * (state === 'end' ? 1 : .5);
            }, state);
            if (state === 'word') {
                const word = page.locator('#chapterContent .word-clickable').filter({ hasText: /^garden$/i });
                const count = await word.count();
                await word.nth(Math.floor(count / 2)).click();
                await page.getByText('сад', {exact: true}).first().waitFor();
            }
        }
        break;
    }
    case 'comprehension_check':
        await choose('.cc-quiz__option');
        await expect('#feedback.correct, #feedback[class*="correct"]', '#feedback.incorrect, #feedback[class*="incorrect"]');
        break;
    case 'context_review':
        await choose('[data-choose-idx]');
        await expect('.cr-feedback--correct', '.cr-feedback--incorrect');
        break;
    case 'final_test':
        await click('[onclick="startTest()"]');
        await choose('.mt-option');
        await click('#next-btn');
        await page.locator('#results-status').waitFor();
        assert.equal(await page.locator('#results-score').innerText(), correct ? '100%' : '0%');
        break;
    case 'grammar_bridge':
        await click('[onclick="startPractice()"]');
        await choose('#options-list .option');
        await expect('#options-list .option.correct', '#options-list .option.incorrect');
        break;
    case 'keyword_transform':
        await fill('.transform-input', 'have been learning');
        await click('#check-btn');
        await expect('.transform-input.correct, .transform-item.correct', '.transform-input.incorrect, .transform-item.incorrect');
        break;
    case 'word_formation':
        await fill('.wf-input', 'development');
        await click('#check-btn');
        await expect('.wf-input.correct, .wf-item.correct', '.wf-input.incorrect, .wf-item.incorrect');
        break;
    case 'open_cloze':
        await fill('.gap-input', 'be');
        await click('#check-btn');
        await expect('.gap-input.correct', '.gap-input.incorrect');
        break;
    case 'language_focus':
        await fill('#fill-answer', 'found');
        await click('#check-btn');
        await expect('#practice-feedback[class*="correct"]', '#practice-feedback[class*="incorrect"]');
        break;
    case 'match_headings': {
        const answer = correct ? 'B' : 'A';
        await click('#heading-' + answer);
        await click('.answer-slot');
        await click('#check-btn');
        await expect('.answer-slot.correct, .paragraph-card.correct', '.answer-slot.incorrect, .paragraph-card.incorrect');
        break;
    }
    case 'phrase_cloze':
        await fill('.pc-gap__input', 'a letter');
        await page.locator('.pc-gap__input').first().press('Enter');
        await expect('.pc-gap--solved', '.pc-gap__input.incorrect, .pc-gap--wrong, .pc-gap__input--wrong');
        break;
    case 'reading_mcq':
        await choose('#options-list .option');
        await expect('#options-list .option.correct', '#options-list .option.incorrect');
        break;
    case 'reading_passage':
        await click(correct ? '.self-check-btn--true' : '.self-check-btn--false');
        await expect('.self-check-item.correct', '.self-check-item.incorrect');
        break;
    case 'discussion':
        await click('.toggle-example-btn');
        await page.locator('#example-1').waitFor();
        break;
    case 'summary':
        await click('.assessment-btn[data-value="3"]');
        await page.locator('.assessment-btn.selected').waitFor();
        break;
    case 'retelling':
        await click('#sample-toggle');
        await page.locator('#sample-content').waitFor();
        break;
    case 'anki_session':
    case 'vocabulary':
        await click(name === 'anki_session' ? '#reveal-btn' : '#show-answer-btn');
        await page.locator(name === 'anki_session' ? '.rating-btn' : '.rating-btn[data-rating]').first().waitFor();
        break;
    }
}

async function actionAudit(page, theme, dialog) {
    return page.evaluate(({ theme, dialog }) => {
        const scope = document.querySelector(dialog || '.reader-page, main') || document.body;
        const root = getComputedStyle(document.documentElement);
        const context = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
        function rgba(value) {
            context.clearRect(0, 0, 1, 1);
            context.fillStyle = 'transparent';
            context.fillStyle = value.trim();
            context.fillRect(0, 0, 1, 1);
            return [...context.getImageData(0, 0, 1, 1).data];
        }
        const luminance = color => color.slice(0, 3).map(channel => channel / 255)
            .map(channel => channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4)
            .reduce((sum, channel, index) => sum + channel * [.2126, .7152, .0722][index], 0);
        const roles = [
            'surface-page', 'surface-card', 'surface-accent', 'brand-accent', 'border-control', 'border-subtle',
            'action-primary', 'action-hover', 'action-pressed', 'action-on-primary', 'text-primary',
            ...['success', 'error', 'hint', 'info'].flatMap(state =>
                ['bg', 'text', 'solid'].map(role => state + '-' + role)),
        ];
        const colors = Object.fromEntries(roles.map(role => [role, rgba(root.getPropertyValue('--llt-' + role))]));
        const same = (left, right) => left.every((channel, index) => channel === right[index]);
        const describe = (element, css) => ({
            selector: element.tagName.toLowerCase() + (element.id ? '#' + element.id :
                [...element.classList].map(name => '.' + name).join('')),
            text: (element.getAttribute('aria-label') || element.getAttribute('title') || element.textContent).trim().replace(/\s+/g, ' ').slice(0, 85),
            background: css.backgroundColor,
            color: css.color,
        });
        const bright = [], stateActions = [], iconSpacing = [], roleMismatches = [];
        const range = document.createRange();
        let controls = 0;
        for (const element of scope.querySelectorAll('*')) {
            if (element.closest('[hidden], [inert], .visually-hidden') || !element.checkVisibility({ checkOpacity: true })) continue;
            const css = getComputedStyle(element);
            const control = element.matches('button, a[href], [role="button"], input[type="submit"]');
            if (control) controls++;
            const background = rgba(css.backgroundColor);
            const matchingRoles = roles.filter(role => same(background, colors[role]));
            if (theme === 'dark' && !element.matches('img, svg, path, video, canvas') &&
                background[3] >= 180 && luminance(background) > luminance(colors['surface-accent'])) {
                bright.push({...describe(element, css), roles: matchingRoles});
            }
            if (!control || element.matches(':disabled, [aria-disabled="true"]')) continue;
            const usesState = ['error-solid', 'success-solid', 'hint-solid'].some(role => matchingRoles.includes(role))
                || element.matches('.btn-info, .btn-success, .btn-warning, .btn-danger');
            if (usesState && !element.matches('.rating-btn, [data-rating]')) {
                stateActions.push(describe(element, css));
            }
            const primary = element.matches('.btn-primary, .book-primary, .rs-card__btn--read, .rs-card__btn--continue, .bklist-card__btn--read, .bklist-card__btn--continue');
            const secondary = element.matches('.book-secondary');
            if ((primary || secondary) && !element.matches('.rating-btn')) {
                const hover = element.matches(':hover');
                const expected = primary ? (hover ? 'action-hover' : 'action-primary')
                    : (hover ? 'surface-accent' : 'surface-card');
                const ink = primary ? 'action-on-primary' : 'text-primary';
                if (!matchingRoles.includes(expected) || !same(rgba(css.color), colors[ink]) ||
                    (secondary && !same(rgba(css.borderTopColor), colors['border-control']))) {
                    roleMismatches.push({...describe(element, css), expected});
                }
            }
            const icon = element.querySelector(':scope > :is(i[class], svg)');
            if (!icon || !icon.checkVisibility()) continue;
            const text = [...element.childNodes].find(node => node.nodeType === Node.TEXT_NODE && node.textContent.trim());
            const wrapped = [...element.children].find(node => node !== icon && node.matches('span') && node.textContent.trim());
            if (!text && !wrapped) continue;
            if (text) {
                range.setStart(text, text.textContent.search(/\S/));
                range.setEnd(text, text.length);
            }
            const label = text ? range.getBoundingClientRect() : wrapped.getBoundingClientRect();
            const art = icon.getBoundingClientRect();
            const gap = Math.max(label.left - art.right, art.left - label.right, label.top - art.bottom, art.top - label.bottom);
            if (label.width && art.width && gap < 3) iconSpacing.push({...describe(element, css), gap: Math.round(gap * 100) / 100});
        }
        return {controls, bright, stateActions, iconSpacing, roleMismatches};
    }, { theme, dialog });
}

async function scenario(browser, item, width, theme) {
    const context = await browser.newContext({
        baseURL: origin, viewport: {width, height: 900}, colorScheme: theme, reducedMotion: 'reduce',
    });
    try {
        await context.route('**/*', route => {
            const url = new URL(route.request().url());
            if (url.origin !== origin) return route.abort();
            // Each layout sample starts from an ungraded passage. Browser
            // interactions still exercise the real verdict and its color roles.
            if (item.name === 'reading_passage' && /\/lesson\/\d+\/progress$/.test(url.pathname)) {
                return route.fulfill({ json: {} });
            }
            if (url.pathname.endsWith('/brand-qa-cover.png')) {
                return route.fulfill({ contentType: 'image/png', path: path.resolve('app/static/img/book_courses_og.png') });
            }
            return route.continue();
        });
        await context.addInitScript(({theme, baseline}) => {
            localStorage.setItem('llt:theme', theme);
            if (baseline) localStorage.setItem('readerDarkTheme', String(theme === 'dark'));
        }, {theme, baseline: !candidate});
        const login = await context.request.get('/_qa/brand/login/regular');
        assert.equal(login.status(), 200);
        const urls = await login.json();
        const href = item.lesson ? urls.lessons[item.name] : urls[item.name];
        assert(href, item.name);
        const page = await context.newPage();
        page.setDefaultTimeout(2800);
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        const savedProgress = item.name === 'reading_passage'
            ? page.waitForResponse(response => /\/lesson\/\d+\/progress$/.test(response.url()), {timeout: 6000})
            : Promise.resolve();
        const response = await page.goto(href);
        await savedProgress;
        assert.equal(response.status(), 200);
        const selector = item.lesson ? '.bl-page, #flashcard-app' : core[item.name];
        await page.locator(selector).first().waitFor({state: 'attached'});
        if (item.name === 'vocabulary') await page.locator('#card-front').waitFor();
        if (item.name === 'reading_mcq') await page.locator('#options-list .option').first().waitFor();
        if (item.name === 'anki_session') {
            await page.waitForFunction(() => document.getElementById('word-text')?.textContent !== 'Loading...');
        }
        if (item.state) await reach(page, item.name, item.state);
        if (candidate) assert.equal(await page.locator('html').getAttribute('data-theme'), theme);
        await page.evaluate(async () => {
            await document.fonts.ready;
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            await Promise.allSettled(document.getAnimations().filter(animation => animation instanceof CSSTransition)
                .map(transition => transition.finished));
        });
        const dialog = item.state === 'settings' ? '#readerSettings' : item.state === 'toc' ? '#readerToc' : null;
        const rendered = await renderedContrast(page, dialog);
        const actions = process.env.LLT_BOOK_QA_ACTION_AUDIT ? await actionAudit(page, theme, dialog) : undefined;
        const dims = await page.evaluate(() => ({
            viewport: document.documentElement.clientWidth,
            document: document.documentElement.scrollWidth,
            reader: document.querySelector('.rdr-body')?.scrollWidth,
            readerViewport: document.querySelector('.rdr-body')?.clientWidth,
            outside: document.documentElement.scrollWidth > document.documentElement.clientWidth
                ? [...document.querySelectorAll('main *')].filter(el => el.getBoundingClientRect().right > innerWidth + 3)
                    .slice(0, 12).map(el => el.tagName + '.' + el.getAttribute('class'))
                : undefined,
        }));
        const overflow = dims.document > dims.viewport || dims.reader > dims.readerViewport;
        const label = item.name + (item.state ? '-' + item.state : '');
        if (width > 320 && !process.env.LLT_BOOK_QA_NO_PNG && shotFilter.test(label)) {
            await page.screenshot({path: path.join(output, [label, width, theme, phase].join('-') + '.png'),
                fullPage: item.name !== 'reader' && item.name !== 'short_reader' && !item.state, animations: 'disabled'});
        }
        return {name: label, width, theme, activeTheme: await page.locator('html').getAttribute('data-theme'),
            rendered, actions, overflow, dims, errors};
    } finally { await context.close(); }
}

async function main() {
    await fs.mkdir(output, {recursive: true});
    const cases = [
        ...Object.keys(core).map(name => ({name})),
        ...(process.env.LLT_BOOK_QA_ACTION_AUDIT ? [{name: 'words', state: 'bulk'}] : []),
        ...['word', 'end', 'settings', 'toc'].map(state => ({name: 'reader', state})),
        ...Object.entries(modes).flatMap(([name, states]) =>
            [null, ...states].map(state => ({name, lesson: true, state}))),
    ];
    const widths = process.env.LLT_BOOK_QA_WIDTHS?.split(',').map(Number) || [320, 390, 1440];
    const themes = process.env.LLT_BOOK_QA_THEMES?.split(',') || ['light', 'dark'];
    const filter = new RegExp(process.env.LLT_BOOK_QA_FILTER || '.');
    const jobs = cases.filter(item => filter.test(item.name + '-' + (item.state || 'initial')))
        .flatMap(item => widths.flatMap(width => themes.map(theme => ({item, width, theme}))));
    const browser = await chromium.launch({headless: true, executablePath: process.env.LLT_BOOK_QA_CHROMIUM});
    const results = [];
    let cursor = 0;
    try {
        await Promise.all(Array.from({length: 4}, async () => {
            while (cursor < jobs.length) {
                const {item, width, theme} = jobs[cursor++];
                try { results.push(await scenario(browser, item, width, theme)); }
                catch (error) {
                    const status = {name: item.name, state: item.state, width, theme, error: String(error)};
                    results.push(status);
                    console.error(status);
                }
            }
        }));
    } finally { await browser.close(); }
    await fs.writeFile(path.join(output, phase + '.json'), JSON.stringify(results, null, 2));
    const failed = results.filter(row => row.error || (candidate && (row.errors.length || row.overflow ||
        row.rendered.failures.length || row.rendered.manual.length || (row.actions &&
            (row.actions.stateActions.length || row.actions.roleMismatches.length || row.actions.iconSpacing.length ||
                row.actions.bright.some(surface => !surface.roles.length))))));
    console.log(JSON.stringify({scenarios: results.length, failed: failed.length}));
    if (failed.length) process.exitCode = 1;
}

main().catch(error => { console.error(error); process.exitCode = 1; });
