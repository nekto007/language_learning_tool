/** Run against the loopback course fixture. Arguments are before|after, origin and output directory. */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const { renderedContrast } = require('./brand_theme.cjs');

const [, , phase, origin, output] = process.argv;
if (require.main === module) assert.ok(['before', 'after'].includes(phase) && origin && output, 'before|after, QA origin and output directory are required');
const pageFilter = new RegExp(process.env.LLT_COURSE_QA_FILTER || '.');
const candidate = phase === 'after';
const coreLessons = {
    vocabulary: 1, card: 2, collocation_matching: 3, grammar: 4, sentence_completion: 5,
    reading: 6, listening_immersion: 7, listening_quiz: 8, audio_fill_blank: 9, shadow_reading: 10,
    dictation: 11, dialogue_completion_quiz: 12, ordering_quiz: 13, translation: 15,
    translation_quiz: 16, writing_prompt: 17, final_test: 18,
};
const journeys = Object.fromEntries(Object.entries(coreLessons).map(([name, id]) => [name, `/_qa/start/${id}`]));
Object.assign(journeys, {
    matching: '/_qa/start/2001?ui=legacy', quiz: '/_qa/start/2002?ui=legacy',
    sentence_correction: '/_qa/start/2003?ui=legacy', pronunciation: '/_qa/start/2004',
    idiom: '/_qa/start/2005', listening_playback: '/_qa/start/2006?ui=legacy',
    shadow_fallback: '/_qa/start/2007', empty_content: '/_qa/start/2008',
    text: '/_qa/start/2009?ui=legacy', collocation_pairs: '/_qa/start/2011',
    final_legacy_passed: '/_qa/final/passed', final_legacy_failed: '/_qa/final/failed', final_limited: '/_qa/final/limited',
    module_test_out: '/curriculum/module/1/test-out',
    legacy_collocation: '/_qa/start/3?ui=legacy', legacy_grammar: '/_qa/start/4?ui=legacy',
    legacy_translation: '/_qa/start/15?ui=legacy', legacy_audio_fill_blank: '/_qa/start/9?ui=legacy',
    catalogue: '/learn/', level: '/learn/A1/', module: '/learn/A1/module-1/',
    locked_module: '/learn/A1/module-2/', search: '/curriculum/search?q=hello',
    error_review: '/learn/error-review/', phrase_review: '/learn/phrase-review/',
    public_catalogue: '/courses/', public_level: '/courses/A1',
});
if (process.env.LLT_COURSE_QA_POPULATED_REVIEWS) {
    Object.assign(journeys, { error_review_questions: '/_qa/review/error', phrase_review_questions: '/_qa/review/phrase' });
}

async function roles(page, scopeSelector = 'main', extraSite = false) {
    return page.evaluate(({scopeSelector, extraSite}) => {
        const scope = document.querySelector(scopeSelector) || document.body;
        const root = getComputedStyle(document.documentElement);
        const probe = document.createElement('span');
        probe.hidden = true;
        document.body.append(probe);
        function color(role) {
            probe.style.color = root.getPropertyValue(`--llt-${role}`);
            return getComputedStyle(probe).color;
        }
        const accentSurface = color('surface-accent');
        const action = color('action-primary');
        const actionInk = color('action-on-primary');
        const siteAction = '.public-nav__link--primary,.land-btn--primary,.land-wod-cta,.auth-submit,.auth-btn,.pdict-btn,.prof-cta__btn,.strk-cta__btn,.cert-cta__btn,.unsubscribe-continue,.unsubscribe-confirm,.placement-primary,.onboarding-start-btn,.onboarding-next-btn,.weekly-plan__cta,.grammar-stats-empty__cta,#preview-register,#landing-share-copy';
        const siteExample = '.land-wod__example,.public-word-example,.pd-example,.pubw-related-example,.rehearsal-seller,.rehearsal-hint';
        const diagnostics = { primary: [], lightSurfaces: [], gaps: [], examples: [] };
        const counts = { primary: 0, surface: 0, gap: 0, example: 0 };
        function visible(element) {
            return element.getBoundingClientRect().width > 0 && element.getBoundingClientRect().height > 0 &&
                getComputedStyle(element).visibility === 'visible';
        }
        function label(node) {
            return `${node.tagName}.${String(node.className).split(' ').join('.')}: ${node.textContent.trim().slice(0, 70)}`;
        }
        for (const node of scope.querySelectorAll('button, a, input[type="submit"]')) {
            if (!visible(node) || node.matches(':disabled,[aria-disabled="true"]')) continue;
            const style = getComputedStyle(node);
            if (node.matches('.btn-primary,.lsn-btn--primary,.exam-primary,.mto-submit,.mto-result__btn,.llt-audio__play,.lesson-result__primary,[data-feedback-action],.cp-primary,.module-card-new:not(.module-card-new--completed) .module-card-new__action,.ml-lesson__btn:not(.ml-lesson__btn--completed),.pcat-banner__btn,#show-answer-btn,.li-playback__finish,#btn-next,#submit-btn,.grammar-reference__continue,.grammar-lesson-card__action') || extraSite && node.matches(siteAction)) {
                counts.primary++;
                if (style.backgroundColor !== action || style.color !== actionInk || style.backgroundImage !== 'none') {
                    diagnostics.primary.push([label(node), style.backgroundColor, style.color, style.backgroundImage]);
                }
            }
            const icon = node.querySelector(':scope > :is(i,svg,[class*="__icon"])');
            const words = [...node.childNodes].find(child => child !== icon && child.textContent.trim());
            if (!icon || !words || !visible(icon)) continue;
            const range = document.createRange();
            if (words.nodeType === Node.TEXT_NODE) {
                range.selectNodeContents(words);
                const start = words.textContent.search(/\S/);
                range.setStart(words, start);
                range.setEnd(words, words.textContent.trimEnd().length);
            } else {
                range.selectNodeContents(words);
            }
            const rectangles = [...range.getClientRects()];
            const box = icon.getBoundingClientRect();
            const sameLine = rectangles.find(rectangle => rectangle.top < box.bottom && rectangle.bottom > box.top);
            if (!sameLine) continue;
            const gap = Math.max(sameLine.left - box.right, box.left - sameLine.right);
            counts.gap++;
            if (gap < 3) diagnostics.gaps.push([label(node), Math.round(gap * 10) / 10]);
        }
        for (const node of scope.querySelectorAll('.example-text,.flashcard-example,.example-card,.idiom-example,.rule-example,.grammar-rule-examples > li,.practice-story p,.reading-passage,.final-test-reading-passage,.translation-source-card' + (extraSite ? ',' + siteExample : ''))) {
            if (!visible(node)) continue;
            counts.example++;
            const bg = getComputedStyle(node).backgroundColor;
            if (bg !== accentSurface) diagnostics.examples.push([label(node), bg]);
        }
        if (document.documentElement.dataset.theme === 'dark') {
            for (const node of scope.querySelectorAll('*')) {
                const box = node.getBoundingClientRect();
                // Tiny glyphs (progress dots, slider thumbs) are not surfaces.
                if (node.closest('svg') || box.width < 8 || box.height < 8 || !visible(node)) continue;
                counts.surface++;
                const bg = getComputedStyle(node).backgroundColor;
                const rgb = bg.match(/[\d.]+/g)?.map(Number);
                if (rgb?.length === 3 && rgb.every(channel => channel > 155) ||
                    rgb?.length === 4 && rgb[3] >= .75 && rgb.slice(0, 3).every(channel => channel > 155)) {
                    diagnostics.lightSurfaces.push([label(node), bg]);
                }
            }
        }
        probe.remove();
        return { counts, diagnostics };
    }, {scopeSelector, extraSite});
}

const testedStates = {
    ...(process.env.LLT_COURSE_QA_LEGACY_STATES ? { matching: ['correct', 'incorrect'], sentence_correction: ['correct', 'incorrect'] } : {}),
    grammar: ['correct', 'incorrect'], sentence_completion: ['correct', 'incorrect'],
    reading: ['correct', 'incorrect'], dialogue_completion_quiz: ['correct', 'incorrect'],
    ordering_quiz: ['correct', 'incorrect'], translation: ['correct', 'incorrect'],
    translation_quiz: ['correct', 'incorrect'], audio_fill_blank: ['correct', 'incorrect'],
    listening_quiz: ['correct', 'incorrect'], dictation: ['correct', 'incorrect'],
    final_test: ['question', 'passed', 'failed'], writing_prompt: ['save-error', 'completion'],
    card: ['reveal'], idiom: ['reveal'], pronunciation: ['self-assessment'], collocation_pairs: ['correct', 'incorrect'], vocabulary: ['word'], quiz: ['correct', 'incorrect'], shadow_reading: ['playback'], listening_playback: ['playback'],
};

const scenarioLessonIds = { grammar: 2010, collocation_pairs: 2011, listening_quiz: 2012, audio_fill_blank: 2013, dictation: 2014, ordering_quiz: 2015 };
const scenarioEntries = Object.fromEntries(Object.entries(scenarioLessonIds).map(([name, id]) => [name, `/_qa/start/${id}`]));

async function play(page, complete) {
    const control = page.locator('[data-audio-play]:visible').first();
    await control.click();
    const media = control.locator('xpath=ancestor::*[@data-llt-audio][1]//audio').first();
    await media.evaluate((audio, complete) => new Promise((resolve, reject) => {
        if (audio.ended || !complete && !audio.paused) { resolve(); return; }
        const timer = setTimeout(() => reject(new Error('Audio did not play')), 75000);
        audio.addEventListener(complete ? 'ended' : 'playing', () => { clearTimeout(timer); resolve(); }, { once: true });
        audio.addEventListener('error', () => { clearTimeout(timer); reject(new Error('Recording unavailable')); }, { once: true });
    }), complete);
    if (!complete) {
        await control.click();
        await assert.doesNotReject(() => media.evaluate(audio => { if (!audio.paused) throw new Error('Audio is still playing'); }));
    }
}

async function documentOf(page) {
    const reply = await page.request.get(await page.locator('#guided-practice').getAttribute('data-endpoint') + '?mode=course&weighted=1');
    assert.equal(reply.status(), 200);
    return (await reply.json()).lesson;
}

async function input(page, question, value) {
    const group = page.locator('.practice-answer-input').first();
    assert.equal(typeof value, 'string', question.id);
    if (question.input === 'choice') {
        await group.locator('input').filter({ visible: true }).evaluateAll((fields, answer) => {
            if (!fields.some(field => field.value === answer)) throw new Error('No matching displayed value');
        }, value);
        await group.locator('input[value="' + value + '"]').check();
    } else if (question.input === 'order') {
        for (const token of JSON.parse(value)) {
            if (token === question.order_terminal?.value) continue;
            await group.locator('[aria-label="Доступные слова"] [data-word-value="' + token + '"]:enabled').first().click();
        }
    } else if (question.input === 'match') {
        for (const [left, right] of Object.entries(JSON.parse(value))) {
            await group.locator('[data-en="' + left + '"]').click();
            await group.locator('[data-ru="' + right + '"]').click();
        }
    } else {
        await group.getByRole('textbox').first().fill(value);
    }
}

async function reach(page, name, state) {
    const screen = page.locator('#practice-screen');
    const button = (label, scope = page) => scope.getByRole('button', { name: label }).first();
    if (name === 'card') {
        await page.locator('#show-answer-btn').click();
    } else if (name === 'idiom') {
        await button('Показать значение').click();
    } else if (name === 'pronunciation') {
        await page.locator('.fallback-btn:visible').first().click();
        await page.locator('.pronunciation-item__self-assess--visible').waitFor();
    } else if (name === 'vocabulary') {
        await page.locator('.vocab-starter > summary').click();
        await page.locator('#vocab-starter-name').fill('Anna');
        await page.locator('#vocab-starter-country').fill('Canada');
        await page.locator('#vocab-starter-form [type=submit]').click();
        await page.locator('#vocab-starter-result:visible').waitFor();
    } else if (name === 'collocation_pairs') {
        const board = page.locator('[data-cp-board]');
        await board.locator('[data-en]').first().waitFor();
        const pairs = new Map([
            ['Good morning', 'Доброе утро'], ['Good afternoon', 'Добрый день'],
            ['Good evening', 'Добрый вечер'], ['Good night', 'Спокойной ночи'],
        ]);
        const right = [...pairs.values()];
        for (const [label, expected] of pairs) {
            await board.locator('[data-en]').filter({ hasText: label }).click();
            const match = state === 'correct' ? expected : right[(right.indexOf(expected) + 1) % right.length];
            await board.locator('[data-ru]').filter({ hasText: match }).click();
        }
        await page.locator('[data-cp-check]').click();
        await page.locator(state === 'correct' ? '[data-cp-result-intro]:visible' : '[data-cp-board] [data-state="incorrect"]:visible').first().waitFor();
    } else if (name === 'matching') {
        const [response] = await Promise.all([
            page.waitForResponse(reply => new URL(reply.url()).pathname.endsWith('/get-matching-words') && reply.ok()),
            page.locator('#start-game-btn').click(),
        ]);
        const { words } = await response.json();
        assert.ok(words.length >= 2);
        const first = page.locator('.flip-card').filter({ hasText: words[0].word }).first();
        const second = page.locator('.flip-card').filter({
            hasText: state === 'correct' ? words[0].translation : words[1].translation,
        }).first();
        await first.click();
        await second.click();
        if (state === 'correct') await page.locator('#word-popup:visible').waitFor();
        else assert.equal(await page.locator('.flip-card.matched').count(), 0);
    } else if (name === 'sentence_correction') {
        await page.locator('.sentence-correction-option-btn').filter({ hasText: state === 'correct' ? 'I am Anna.' : 'I are Anna.' }).click();
        await page.locator('#submit-btn').click();
        await page.locator(`.result-badge--${state}:visible`).waitFor();
    } else if (name === 'quiz') {
        await page.locator('#start-quiz-btn').click();
        const answer = state === 'correct' ? 'Good morning' : 'Good night';
        await page.locator('.answer-option').filter({ hasText: answer }).first().click();
        await page.locator(state === 'correct' ? '.answer-option.correct:visible' : '.answer-option.incorrect:visible').first().waitFor();
    } else if (state === 'playback') {
        await play(page, false);
    } else if (name === 'writing_prompt') {
        if (state === 'save-error') {
            await page.route('**/api/lesson/17/submit*', route => route.fulfill({ status: 503, json: { success: false } }));
        }
        try {
            await page.locator('#writing-response').fill('Hello! My name is Alex. I am from Canada. I am happy to meet you today. I am a student in Toronto.');
            await page.locator('#submit-btn').click();
            const target = state === 'save-error' ? '#writing-submit-status:visible' : '#lesson-completion:visible';
            await page.locator(target).first().waitFor();
        } finally {
            if (state === 'save-error') await page.unroute('**/api/lesson/17/submit*');
        }
    } else if (name === 'final_test') {
        const [started] = await Promise.all([
            page.waitForResponse(r => r.url().endsWith('/final-exam/v1/start') && r.ok()),
            button('Начать тест', screen).click(),
        ]);
        const opened = await started.json();
        if (state === 'question') {
            await screen.locator('.exam-question, .exam-card').first().waitFor();
            return;
        }
        const endpoint = await page.locator('#guided-practice').getAttribute('data-endpoint');
        const keys = await (await page.request.get('/_qa/answers/18')).json();
        const attempted = state === 'passed' ? keys.correct : { ...keys.correct, ...keys.incorrect };
        const csrf = await page.locator('meta[name="csrf-token"]').getAttribute('content');
        const result = await page.request.post(endpoint + '/submit', {
            data: { session_token: opened.lesson.session_token, answers: attempted },
            headers: { 'X-CSRFToken': csrf },
        });
        assert.equal(result.status(), 200, await result.text());
        const receipt = await result.json();
        assert.equal(receipt.passed, state === 'passed');
        await page.goto('/learn/18/?attempt=' + receipt.attempt_id);
        await page.locator('.exam-completion:visible').first().waitFor();
    } else {
        const lesson = await documentOf(page);
        const id = scenarioLessonIds[name] || coreLessons[name];
        const answerReply = await page.request.get('/_qa/answers/' + id);
        assert.equal(answerReply.status(), 200);
        const keys = (await answerReply.json())[state];
        const next = screen.getByRole('button', { name: /^(К заданиям|К вопросам|Начать задания)$/ }).first();
        const theory = page.locator('.grammar-reference__continue:visible').first();
        if (await theory.isVisible()) await theory.click();
        else if (await next.isVisible()) await next.click();
        const rule = page.getByRole('button', { name: 'Правило понятно — к практике' });
        if (await rule.isVisible()) await rule.click();
        if (name === 'dictation') {
            for (const [index, q] of lesson.questions.entries()) {
                await screen.locator('.practice-dictation__field').nth(index).fill(keys[q.id]);
            }
            await play(screen, true);
            await button('Проверить диктант', screen).click();
            const note = screen.getByText(state === 'incorrect' ? /Разберите ошибки|Исправьте/ : /Посмотреть результат/).first();
            await note.waitFor();
        } else {
            const question = lesson.questions.find(q => q.id === lesson.web_round?.question_id) || lesson.questions[0];
            await input(page, question, keys[question.id]);
            const check = screen.locator('[data-check]').first();
            if (await check.isDisabled() && await screen.locator('[data-audio-play]:visible').count()) await play(screen, true);
            const [reply] = await Promise.all([
                page.waitForResponse(response => /\/(?:round-check|check)$/.test(new URL(response.url()).pathname) &&
                    response.request().method() === 'POST'),
                check.click(),
            ]);
            assert.equal(reply.status(), 200, await reply.text());
            assert.equal((await reply.json()).feedback.correct, state === 'correct');
            await screen.locator('[data-feedback-action],.practice-reading-feedback,.translation-feedback').first().waitFor();
        }
    }
}

async function run() {
    const browser = await chromium.launch({ executablePath: process.env.LLT_QA_CHROMIUM });
    const results = [];
    await fs.mkdir(output, { recursive: true });
    try {
        for (const theme of ['light', 'dark']) {
            for (const width of [320, 390, 1440]) {
                if (process.env.LLT_COURSE_QA_WIDTH && width !== +process.env.LLT_COURSE_QA_WIDTH) continue;
                const context = await browser.newContext({ baseURL: origin, colorScheme: theme, viewport: { width, height: 900 }, reducedMotion: 'reduce' });
                await context.route('**/*', route =>
                    new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
                await context.addInitScript(theme => localStorage.setItem('llt:theme', theme), theme);
                const page = await context.newPage();
                page.setDefaultTimeout(6500);
                await page.goto(origin + '/_qa/start/1');
                for (const [baseName, url] of Object.entries(journeys)) {
                    const states = process.env.LLT_COURSE_QA_STATES ? testedStates[baseName] || [] : ['initial'];
                    for (const state of states) {
                        const name = state === 'initial' ? baseName : baseName + '-' + state;
                        const entry = state === 'initial' ? url : scenarioEntries[baseName] || url;
                        if (!pageFilter.test(name)) continue;
                        const errors = [];
                        const error = exception => errors.push(exception.message);
                        page.on('pageerror', error);
                        try {
                            const response = await page.goto(origin + entry, { waitUntil: 'load', timeout: 10000 });
                            await page.locator('[data-practice-loading]:visible').waitFor({ state: 'hidden', timeout: 5000 });
                            if (state !== 'initial') await reach(page, baseName, state);
                            await page.mouse.move(0, 0);
                            await page.evaluate(async () => {
                                // Measure the settled screen, including after a button is replaced.
                                await new Promise(resolve => requestAnimationFrame(resolve));
                                const finishing = document.getAnimations().filter(animation =>
                                    Number.isFinite(animation.effect?.getComputedTiming().endTime));
                                await Promise.allSettled(finishing.map(animation => animation.finished));
                            });
                            await page.evaluate(() => document.fonts.ready);
                            const rendered = await page.evaluate(() => ({
                                effective: document.documentElement.dataset.theme || null,
                                heading: (document.querySelector('main h1') || document.querySelector('h1'))?.textContent.trim(),
                                route: location.pathname,
                                overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - innerWidth,
                            }));
                            const isPublic = name.startsWith('public_');
                            const result = {
                                name, width, theme, status: response.status(), ...rendered, errors,
                                role: await roles(page),
                                contrast: await renderedContrast(page, isPublic ? ':is(.pcat-page,.plvl-page)' : 'main'),
                            };
                            results.push(result);
                            if (!process.env.LLT_COURSE_QA_NO_SHOTS && width !== 320) {
                                await page.screenshot({ path: path.join(output, `${name}-${width}-${theme}.png`), animations: 'disabled', timeout: 10000 });
                            }
                            if (candidate) {
                                assert.equal(result.status, 200);
                                assert.equal(result.effective, isPublic ? null : theme);
                                const lesson = entry.match(/\/_qa\/start\/(\d+)/);
                                if (lesson) assert.equal(result.route, `/learn/${lesson[1]}/`);
                                if (baseName.startsWith('final_')) assert.equal(result.route, '/learn/18/');
                                assert.ok(result.overflow <= 0, `overflow ${result.overflow}px`);
                                for (const [kind, violations] of Object.entries(result.role.diagnostics)) {
                                    assert.deepEqual(violations, [], kind);
                                }
                            }
                        } catch (error) {
                            if (results.at(-1)?.name === name && results.at(-1)?.width === width && results.at(-1)?.theme === theme) {
                                results.at(-1).failure = error.message;
                            } else {
                                results.push({ name, width, theme, failure: error.message });
                            }
                        } finally {
                            page.off('pageerror', error);
                        }
                        const last = results.at(-1);
                        const issue = last.failure?.split('\n')[0] || (last.contrast?.failures?.length ? 'contrast' : null);
                        console.log(name, width, theme, last.status, issue || 'ok');
                    }
                }
                await context.close();
            }
        }
    } finally {
        await browser.close();
        await fs.writeFile(path.join(output, 'matrix.json'), JSON.stringify(results, null, 2));
    }
    if (candidate && results.some(result => result.failure || result.errors?.length || result.contrast?.failures?.length)) process.exitCode = 1;
}

if (require.main === module) run().catch(error => { console.error(error); process.exitCode = 1; });
module.exports = { roles };
