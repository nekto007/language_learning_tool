/** node tests/browser/brand_theme_srs.cjs before|after http://127.0.0.1:PORT OUTPUT */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const { renderedContrast } = require('./brand_theme.cjs');

const [, , phase, origin, output] = process.argv;
const after = phase === 'after';
const cases = [
    ['hub', 'hub'], ['hub-empty', 'hub'], ['card-front', 'cards'], ['card-back', 'cards'],
    ['card-russian', 'cards'], ['card-help', 'cards'], ['card-recovery', 'cards'],
    ['card-rest', 'cards'], ['card-limit', 'cards'], ['card-empty', 'automatic'],
    ['card-result', 'cards'], ['card-hesitant', 'cards'], ['course-card', 'course'], ['book-card', 'book'],
    ['deck-create', 'create'], ['deck-edit', 'edit'], ['deck-settings', 'deck_settings'],
    ['quiz-select', 'quiz_select'], ['quiz-question', 'quiz'], ['quiz-correct', 'quiz'],
    ['quiz-wrong', 'quiz'], ['quiz-result', 'quiz'], ['quiz-shared', 'shared'],
    ['set-quiz', 'set_quiz'], ['matching-playing', 'matching'], ['matching-result', 'matching'],
    ['difficult', 'difficult'], ['difficult-practice', 'difficult_practice'],
    ['sets', 'sets'], ['set-detail', 'set_detail'],
];

async function addFixtureRoutes(context, name, urls, grades) {
    await context.route('**/study/api/get-study-items?**', route => {
        const [id, [word, translation]] = urls.words[0];
        const reverse = name === 'card-russian';
        const recovery = name === 'card-recovery';
        const make = number => ({
            id: number, card_id: number, word_id: id, direction_id: number, round_card_key: 'fixture-' + number,
            direction: reverse ? 'rus-eng' : 'eng-rus', front: reverse ? translation : word,
            back: reverse ? word : translation, word: reverse ? translation : word,
            translation: reverse ? word : translation, english: word, russian: translation,
            frequency_band: 1, example_en: 'I can see the backpack.', example_ru: 'Я вижу рюкзак.',
            is_new: !recovery, state: recovery ? 'relearning' : 'new', is_recovery: recovery,
        });
        return route.fulfill({ json: { status: name === 'card-limit' ? 'daily_limit_reached' : 'success',
            stats: { new_cards_limit: 10, new_cards_today: 10, reviews_limit: 10, reviews_today: name === 'card-empty' ? 10 : 0 },
            items: ['card-limit','card-empty'].includes(name) ? [] : name === 'card-rest' ? [make(1), make(2)] : [make(1)],
        } });
    });
    await context.route('**/study/api/update-study-item', route => {
        grades.push(route.request().postDataJSON().quality);
        return route.fulfill({ json: { success: true, card_id: 1,
            ...(name === 'card-rest' ? { resting_until: '2027-01-03' } : {}),
        } });
    });
    await context.route('**/study/api/complete-session', route => route.fulfill({
        json: { success: true, xp_earned: 8, total_xp: 9, stats: { total: 1, correct: 1, incorrect: 0 },
            ratings: { unknown: 0, hesitant: 0, known: 1 } },
    }));
    await context.route('**/study/api/get-quiz-questions?**', route => route.fulfill({
        json: { status: 'success', questions: [{ type: 'multiple_choice', text: 'Переведите слово «карта»',
            options: ['map', 'book', 'teacher', 'desk'], answer: 'map', word_id: 3 }] },
    }));
    await context.route('**/study/api/submit-quiz-answer', route => route.fulfill({ json: { success: true } }));
    await context.route('**/study/api/complete-quiz', route => route.fulfill({
        json: { success: true, xp_earned: 8, achievements: [{ icon: '★', name: 'Первые ответы' }] },
    }));
    await context.route('**/study/api/get-matching-words?**', route => route.fulfill({
        json: { status: 'success', words: urls.words.slice(1).map(([id, [word, translation]]) => ({ id, word, translation })) },
    }));
    await context.route('**/study/api/complete-matching-game', route => route.fulfill({ json: { success: true, xp_earned: 8 } }));
}

async function reachState(page, name, grades) {
    if (['course-card', 'book-card', 'card-front', 'card-back', 'card-russian', 'card-help', 'card-recovery',
        'card-rest', 'card-result', 'card-hesitant'].includes(name)) await page.locator('#card-front').waitFor();
    if (['book-card', 'card-back', 'card-help', 'card-rest', 'card-result', 'card-hesitant'].includes(name)) {
        await page.locator('#show-answer-btn').focus();
        await page.keyboard.press(name === 'card-help' ? 'Enter' : 'Space');
        await page.locator('#card-back').waitFor();
    }
    if (name === 'card-help') {
        const help = page.locator('#fc-grade-help-toggle');
        await help.click();
        await page.locator('#fc-grade-help').waitFor();
        if (after) {
            const rect = await help.boundingBox();
            assert.ok(rect.width >= 44 && rect.height >= 44);
        }
    }
    if (['card-rest', 'card-result', 'card-hesitant'].includes(name)) {
        const rating = name === 'card-rest' ? '1' : name === 'card-hesitant' ? '2' : '3';
        await page.keyboard.press(rating);
        await page.locator(name === 'card-rest' ? '.fc-rest-notice--visible' : ':is(.lesson-result--card, #session-complete):visible').first().waitFor();
        assert.deepEqual(grades, [Number(rating)]);
    }
    if (name === 'card-russian') {
        assert.equal(await page.locator('#front-word').getAttribute('lang'), 'ru');
        assert.match(await page.locator('#front-word').textContent(), /рюкзак/);
    }
    if (name === 'card-recovery') assert.match(await page.locator('#state-badge').textContent(), /закрепление|изучение/i);
    if (name === 'card-limit') await page.locator('#daily-limit-message').waitFor();
    if (name === 'card-empty') await page.locator(':is(#nothing-to-study,#no-cards-message):visible').first().waitFor();
    if (['quiz-question', 'quiz-correct', 'quiz-wrong', 'quiz-result', 'set-quiz'].includes(name)) {
        await page.locator('#multiple-choice-container .option-btn').first().waitFor();
        if (['quiz-correct', 'quiz-wrong', 'quiz-result'].includes(name)) {
            await page.locator('#multiple-choice-container .option-btn').nth(name === 'quiz-wrong' ? 1 : 0).click();
            await page.locator('#feedback-text').waitFor();
            if (name === 'quiz-result') {
                await page.locator('#next-btn').click();
                await page.locator('#session-complete').waitFor();
            }
        }
    }
    if (name.startsWith('matching-')) {
        await page.locator('#start-game-btn').click();
        const cards = page.locator('#matching-grid .flip-card');
        await cards.first().waitFor();
        if (name === 'matching-playing') await cards.first().click();
        if (name === 'matching-result') {
            const answers = await cards.locator('.flip-card-back').allTextContents();
            const pairs = [['backpack','рюкзак'],['map','карта'],['teacher','учитель'],['desk','парта'],
                ['reading','чтение'],['book','книга'],['classmate','одноклассник']];
            for (const pair of pairs) {
                const indices = pair.map(word => answers.findIndex(text => text.trim() === word));
                if (indices.some(i => i < 0)) continue;
                await cards.nth(indices[0]).click();
                await cards.nth(indices[1]).click();
                const close = page.locator('#flashcard-continue-btn:visible');
                if (await close.count()) await close.first().click();
            }
            await page.locator('#game-complete').waitFor();
        }
    }
}

async function capture(browser, name, urlKey, width, theme) {
    const context = await browser.newContext({ baseURL: origin, viewport: { width, height: 900 },
        colorScheme: theme, reducedMotion: 'reduce' });
    try {
        await context.route('**/*', route =>
            new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
        await context.addInitScript(choice => localStorage.setItem('llt:theme', choice), theme);
        const mode = ['hub-empty', 'card-empty'].includes(name) ? 'empty' : 'regular';
        const fixture = await context.request.get('/_qa/brand/login/' + mode);
        assert.equal(fixture.status(), 200);
        const urls = await fixture.json();
        if (name === 'quiz-shared') await context.clearCookies();
        const grades = [];
        await addFixtureRoutes(context, name, urls, grades);
        const page = await context.newPage();
        page.setDefaultTimeout(4500);
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        const response = await page.goto(urls[urlKey]);
        assert.equal(response.status(), 200, name);
        assert.equal(new URL(page.url()).pathname, new URL(urls[urlKey], origin).pathname, name);
        await reachState(page, name, grades);
        await page.evaluate(async () => {
            await document.fonts.ready;
            for (const animation of document.getAnimations()) {
                if (Number.isFinite(animation.effect?.getComputedTiming().endTime)) animation.finish();
            }
        });
        const layout = await page.evaluate(() => ({
            theme: document.documentElement.dataset.theme || null,
            overflow: document.documentElement.scrollWidth > innerWidth,
        }));
        if (after) {
            assert.equal(layout.theme, theme, name);
            assert.equal(layout.overflow, false, name);
            assert.deepEqual(errors, [], name);
        }
        const rendered = await renderedContrast(page, null);
        if (width > 320) {
            await page.screenshot({path: path.join(output, [name,width,theme,phase].join('-') + '.png'),
                fullPage:true, animations:'disabled'});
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
        for (const width of (after ? [390,1440,320] : [390,1440])) {
            for (const [name, urlKey] of cases.filter(([name]) => filter.test(name))) {
                for (const theme of ['light','dark']) {
                    try {
                        results.push(await capture(browser, name, urlKey, width, theme));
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
    console.log(phase, results.length, 'cases,', blocked, 'failed flows,', violations, 'contrast violations');
    assert.equal(blocked, 0);
    if (after) assert.equal(violations, 0);
}
main().catch(error => { console.error(error); process.exitCode = 1; });
