/** node tests/browser/brand_theme_grammar.cjs before|after http://127.0.0.1:PORT OUTPUT */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const { renderedContrast } = require('./brand_theme.cjs');

const [, , phase, origin, output] = process.argv;
const after = phase === 'after';
const types = ['multiple_choice', 'fill_blank', 'transformation', 'reorder', 'matching', 'true_false'];
const selectable = ['multiple_choice', 'reorder', 'matching', 'true_false'];
const cases = [
    { key: 'home', selector: '.grammar-hero__title' },
    { key: 'topics', selector: '.topics-hero__title' },
    { key: 'theory', selector: '.theory-table' },
    { key: 'weak', selector: '.progress-accuracy__value--low' },
    { key: 'mastered', selector: '.progress-accuracy__value--high' },
    { key: 'stats', selector: '.levels-chart' },
    { key: 'stats', selector: '.stats-empty', name: 'stats-empty', profile: 'empty' },
    { key: 'home', selector: '.grammar-hero__title', name: 'public-home', profile: 'guest' },
    { key: 'topics', selector: '.topics-hero__title', name: 'public-topics', profile: 'guest' },
    { key: 'theory', selector: '.theory-table', name: 'public-theory', profile: 'guest' },
    { key: 'theory', selector: '#complete-theory-error', name: 'theory-form-error' },
    ...types.flatMap(type => [
        'before-answer', 'correct', 'incorrect', ...(after ? ['hint'] : []),
        ...(after && selectable.includes(type) ? ['selected'] : []),
    ].map(state => ({ key: 'practice', type, state, name: type + '-' + state, selector: '#exercise-screen' }))),
    { key: 'practice', type: 'fill_blank', state: 'result', name: 'practice-result', selector: '#complete-screen' },
];

async function submitAnswer(page, type, correct) {
    switch (type) {
        case 'multiple_choice':
            await page.locator('.practice-option__text').filter({ hasText: correct ? /^goes$/ : /^going$/ }).click();
            break;
        case 'fill_blank':
            await page.locator('#user-answer').fill(correct ? 'am' : 'are');
            break;
        case 'transformation':
            await page.locator('#user-answer').fill(correct ? 'These are books.' : 'This are books.');
            break;
        case 'reorder':
            for (const word of (correct ? ['I', 'read', 'every', 'day'] : ['read', 'I', 'every', 'day'])) {
                await page.getByRole('button', { name: word, exact: true }).click();
            }
            break;
        case 'matching':
            await page.locator('#matching-left').getByRole('button', { name: 'I', exact: true }).click();
            await page.locator('#matching-right').getByRole('button', { name: correct ? 'am' : 'are', exact: true }).click();
            if (!correct) {
                await page.locator('#matching-feedback').getByText(/не образуют пару/).waitFor();
                return;
            }
            await page.locator('#matching-left').getByRole('button', { name: 'You', exact: true }).click();
            await page.locator('#matching-right').getByRole('button', { name: 'are', exact: true }).click();
            break;
        case 'true_false':
            await page.locator('[data-action="select-tf"][data-value="' + correct + '"]').click();
            break;
    }
    await page.locator('#check-btn').click();
    await page.locator('#feedback-area.' + (correct ? 'success' : 'error')).waitFor();
    if (after && type === 'multiple_choice') {
        assert.equal(await page.locator('.practice-exercise__submitted').innerText(),
            'Ваш ответ: ' + (correct ? 'goes' : 'going'));
        if (!correct) assert.equal(await page.locator('.practice-exercise__feedback-answer').innerText(), 'goes');
    }
}

async function reach(page, entry) {
    if (entry.name === 'theory-form-error') {
        await page.locator('#complete-theory-btn').click();
        return;
    }
    if (entry.key !== 'practice') return;
    await page.locator('#start-btn').click();
    if (entry.state === 'before-answer') return;
    if (entry.state === 'selected') {
        const controls = {
            multiple_choice: '.practice-option input', reorder: '.practice-word',
            matching: '.practice-matching__item', true_false: '.practice-tf__btn',
        };
        await page.locator(controls[entry.type]).first().press('Space');
        const selected = page.locator('.practice-option:has(input:checked), button.selected[aria-pressed="true"]');
        assert.equal(await selected.count(), 1);
        assert.equal(await page.locator('#feedback-area').isVisible(), false);
        const infoColor = await selected.evaluate(node => {
            const sample = document.createElement('span');
            sample.style.backgroundColor = 'var(--llt-info-bg)';
            node.append(sample);
            const same = getComputedStyle(node).backgroundColor === getComputedStyle(sample).backgroundColor;
            sample.remove();
            return same;
        });
        assert.ok(infoColor);
        return;
    }
    if (entry.state === 'hint') {
        await page.locator('#exercise-hint summary').press('Enter');
        await page.locator('#exercise-hint[open] p').waitFor();
        return;
    }
    await submitAnswer(page, entry.type, entry.state !== 'incorrect');
    if (entry.state === 'result') {
        await page.locator('#next-btn').click();
        assert.equal(await page.locator('#correct-count').innerText(), '1');
    }
}

async function capture(browser, entry, width, theme) {
    const name = entry.name || entry.key;
    const context = await browser.newContext({
        baseURL: origin, viewport: { width, height: 900 }, colorScheme: theme, reducedMotion: 'reduce',
    });
    try {
        await context.route('**/*', route =>
            new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
        await context.addInitScript(choice => localStorage.setItem('llt:theme', choice), theme);
        const fixture = await context.request.get('/_qa/brand/login/' + (entry.profile || 'regular'));
        assert.equal(fixture.status(), 200);
        const urls = await fixture.json();
        if (!process.env.LLT_BRAND_LIVE_GRADES) {
            await context.route('**/grammar-lab/api/exercise/*/submit', route => {
                const correct = entry.state !== 'incorrect';
                const submitted = route.request().postDataJSON().answer;
                assert.ok(submitted != null);
                if (entry.type === 'multiple_choice') {
                    assert.equal(submitted, correct ? '1' : '2');
                    return route.fulfill({json: {
                        is_correct: correct, xp_earned: correct ? 5 : 0, user_answer: submitted,
                        correct_answer: 1, explanation: 'Проверьте форму и порядок слов.',
                    }});
                }
                return route.fulfill({ json: { is_correct: correct, xp_earned: correct ? 5 : 0,
                    correct_answer: 'Авторский вариант', explanation: 'Проверьте форму и порядок слов.' } });
            });
        }
        await context.route('**/complete-theory', route => route.fulfill({ status: 500, body: '' }));
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        const errors = [];
        page.on('pageerror', err => errors.push(err.message));
        const url = entry.key === 'practice' ? urls.practice[entry.type] : urls[entry.key];
        const response = await page.goto(url);
        assert.equal(response.status(), 200, name);
        assert.equal(new URL(page.url()).pathname, new URL(url, origin).pathname, name);
        await reach(page, entry);
        await page.locator(entry.selector).first().waitFor();
        await page.evaluate(async () => {
            await document.fonts.ready;
            for (const animation of document.getAnimations()) {
                if (Number.isFinite(animation.effect?.getComputedTiming().endTime)) animation.finish();
            }
        });
        if (after && entry.key === 'theory' && entry.name !== 'theory-form-error') {
            assert.deepEqual(await page.locator('.theory-table tbody tr').first().locator('.theory-table__value').allTextContents(),
                ['I', 'go', 'I go to school.', 'Я хожу в школу.', 'Базовая форма']);
            assert.equal(await page.getByText('Краткая форма: walks.', { exact: true }).count(), 1);
            assert.ok(await page.locator('.theory-table thead th').count());
        }
        const layout = await page.evaluate(() => ({
            theme: document.documentElement.dataset.theme || null,
            overflow: document.documentElement.scrollWidth > innerWidth,
            scrollWidth: document.documentElement.scrollWidth,
        }));
        if (after) {
            assert.equal(layout.theme, entry.profile === 'guest' ? null : theme, name);
            assert.equal(layout.overflow, false, JSON.stringify(layout));
            assert.deepEqual(errors, [], name);
        }
        const rendered = await renderedContrast(page, '#main-content');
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
    const widths = process.env.LLT_BRAND_WIDTH ? [Number(process.env.LLT_BRAND_WIDTH)] : after ? [390,1440,320] : [390,1440];
    const jobs = widths.flatMap(width => cases.filter(entry => filter.test(entry.name || entry.key))
        .flatMap(entry => ['light', 'dark'].map(theme => [entry, width, theme])));
    const results = new Array(jobs.length);
    let cursor = 0;
    async function runJobs() {
        while (cursor < jobs.length) {
            const index = cursor++;
            const [entry, width, theme] = jobs[index];
            try {
                results[index] = await capture(browser, entry, width, theme);
            } catch (error) {
                const name = entry.name || entry.key;
                results[index] = {case:name,width,requestedTheme:theme,error:error.message};
                console.error(name,width,theme,error.message);
            }
        }
    }
    try {
        await Promise.all(Array.from({ length: 3 }, runJobs));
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
