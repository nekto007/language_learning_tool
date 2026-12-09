/** Compare the remaining public and cabinet surfaces on a loopback-only QA fixture. */
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');
const { renderedContrast } = require('./brand_theme.cjs');
const { roles } = require('./brand_theme_course.cjs');

const [, , phase, origin, output] = process.argv;
const fixture = new URL(origin);
assert.ok(['before', 'after', 'sweep'].includes(phase) && fixture.hostname === '127.0.0.1' && output);
const filter = new RegExp(process.env.LLT_SITE_QA_FILTER || '.');

const pages = {
    learner: {
        achievements: '/study/achievements', leaderboard: '/study/leaderboard', insights: '/study/insights',
        plan_calendar: '/study/calendar', plan_stats: '/study/plan-stats', weekly_plan: '/study/weekly',
        writing_history: '/study/writing', statistics: '/study/stats', race: '/race', family: '/family',
        placement_cabinet: '/placement', account_changed: '/_qa/theme/pages/account_changed', settings: '/study/settings',
        public_profile_owner: '/u/qa_theme_learner',
    },
    onboarding: { onboarding: '/onboarding' },
    guest: {
        landing: '/', courses: '/courses/', course_level: '/courses/A1', dictionary: '/dictionary',
        word: '/dictionary/hello', grammar: '/grammar-lab/', grammar_list: '/grammar-lab/topics',
        login: '/login', register: '/register', reset_request: '/reset_password',
        public_profile: '/u/qa_theme_learner', streak: '/streak/qa_theme_learner',
        unsubscribe_error: '/unsubscribe', unsubscribe_done: '/unsubscribe?token=qa-inactive',
        placement_guest: '/placement', error_404: '/_qa/theme/not-found',
        privacy: '/privacy', mobile_support: '/support/mobile',
        error_403: '/_qa/theme/pages/403', error_500: '/_qa/theme/pages/500',
    },
};
const optional = JSON.parse(process.env.LLT_SITE_QA_ROUTES || '{}');
for (const [mode, routes] of Object.entries(optional)) Object.assign(pages[mode], routes);
const skipped = [];
const cabinetBlueprints = new Set([
    'words', 'study', 'writing_reviews_web', 'grammar_lab', 'books', 'learn', 'curriculum',
    'curriculum_lessons', 'book_courses', 'auth', 'family_web', 'race', 'onboarding', 'notifications', 'landing', 'modules', 'feedback', 'reader_words',
]);
const external = /oauth|telegram|google|^auth\.(?:resend|verify|logout|reset_|unsubscribe|register|login)|^static/;
const otherGet = new Set(['onboarding.placement_status', 'study.check_celebrations', 'feedback.serve_screenshot']);

function address(rule, supplied) {
    const found = Object.hasOwn(supplied, rule.endpoint) ? supplied[rule.endpoint] : {};
    if (typeof found === 'string') return found;
    if (rule.arguments.some(argument => found[argument] == null)) return null;
    return rule.rule.replace(/<(?:[^:>]+:)?([^>]+)>/g, (_, key) => encodeURIComponent(found[key]));
}

async function settle(page) {
    await page.mouse.move(0, 0);
    await page.evaluate(async () => {
        await document.fonts.ready;
        await new Promise(resolve => requestAnimationFrame(resolve));
        const active = document.getAnimations().filter(animation =>
            Number.isFinite(animation.effect?.getComputedTiming().endTime) && animation.playState === 'running');
        await Promise.race([
            Promise.allSettled(active.map(animation => animation.finished)),
            new Promise(resolve => setTimeout(resolve, 750)),
        ]);
    });
}
async function inspect(page, job) {
    const errors = [];
    const onError = error => errors.push(error.message);
    page.on('pageerror', onError);
    try {
        const response = await page.goto(job.url, {waitUntil: 'domcontentloaded', timeout: 15000});
        if (!response) throw new Error('Empty HTTP response');
        if (await page.locator('[data-practice-loading]').count()) {
            await page.locator('[data-practice-loading]').first().waitFor({state: 'hidden', timeout: 5000});
        }
        await settle(page);
        const document = await page.evaluate(() => ({
            theme: document.documentElement.dataset.theme || null,
            scope: document.querySelector('#main-content') ? '#main-content' :
                document.querySelector('.error-page') ? '.error-page' : 'body',
            overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - innerWidth,
            title: document.title,
            heading: (document.querySelector('main h1, .error-page h1, .error-title') || document.querySelector('h1'))?.textContent.trim(),
            layout: document.body.classList.contains('public-body') ? 'public' : 'cabinet',
            finalPath: location.pathname,
            themeControl: document.querySelectorAll('[data-cabinet-theme-choice]').length,
            charts: [...document.querySelectorAll('canvas')].filter(canvas => window.Chart?.getChart(canvas)).length,
        }));
        const status = response.status();
        const contentType = response.headers()['content-type'];
        const shownUrl = value => value.replace(/\/reset_password\/[^/?]+/, '/reset_password/<synthetic-token>');
        const result = {...job, url: shownUrl(job.url), status, contentType, ...document,
            finalPath: shownUrl(document.finalPath), errors};
        if (!contentType?.includes('text/html')) {
            if (phase !== 'sweep') result.failure = 'Expected HTML';
            return result;
        }
        result.roles = await roles(page, 'body', true);
        result.contrast = await renderedContrast(page, document.scope);
        if (!process.env.LLT_SITE_QA_NO_SHOTS && job.width !== 320 && phase !== 'sweep') {
            await page.screenshot({path: path.join(output, `${job.name}-${job.width}-${job.theme}.png`), animations: 'disabled'});
        }
        const wantedStatus = job.name === 'unsubscribe_error' ? 400 : job.name === 'account_changed' ? 403 :
            /^(?:error|cabinet)_/.test(job.name) ? Number(job.name.slice(-3)) : 200;
        if (phase === 'after' && process.env.LLT_SITE_QA_CHART &&
            ['insights', 'plan_stats'].includes(job.name) && !document.charts) result.failure = 'Expected a rendered chart';
        if (phase === 'after' && status !== wantedStatus) result.failure = `Expected HTTP ${wantedStatus}`;
        if (phase !== 'before' && document.theme !== job.theme) result.failure = 'Theme did not apply';
        if (phase === 'after' && document.layout === 'public' && document.themeControl) result.failure = 'Public theme control';
        return result;
    } catch (error) {
        return {...job, failure: error.message, errors};
    } finally { page.off('pageerror', onError); }
}

async function run() {
    await fs.mkdir(output, {recursive: true});
    const browser = await chromium.launch({executablePath: process.env.LLT_QA_CHROMIUM});
    const results = [];
    try {
        const widths = process.env.LLT_SITE_QA_WIDTHS?.split(',').map(Number) || [320, 390, 1440];
        const themes = phase === 'sweep' ? ['dark'] : ['light', 'dark'];
        const catalogue = await browser.newContext({baseURL: origin});
        await catalogue.request.get('/_qa/theme/identity/learner');
        let entries = Object.entries(pages);
        const fixtureResponse = await catalogue.request.get('/_qa/theme/fixtures');
        const fixtureData = fixtureResponse.ok() ? await fixtureResponse.json() : null;
        if (fixtureData && phase !== 'sweep') {
            const {grammar_slug, placement_id, review_id, cert_username, reset_url, consent_attempt_id} = fixtureData;
            Object.assign(pages.learner, {
                writing_review: '/study/writing/reviews/' + review_id,
                writing_consent: '/study/writing/review-request?attempt_id=' + consent_attempt_id,
                placement_review: '/placement/review/' + placement_id,
                rehearsal_owner: '/rehearsal/clothing/',
                grammar_cabinet: '/grammar-lab/', grammar_list_cabinet: '/grammar-lab/topics',
                grammar_topic_cabinet: '/grammar-lab/topic/' + grammar_slug,
                cabinet_403: '/_qa/theme/pages/403', cabinet_404: '/_qa/theme/pages/404',
                cabinet_500: '/_qa/theme/pages/500',
            });
            Object.assign(pages.guest, {
                grammar_topic: '/grammar-lab/topic/' + grammar_slug,
                rehearsal: '/rehearsal/clothing/',
                word_contrast: '/contrast/say/tell',
                certificate: '/u/' + cert_username + '/certificate/A1',
                unsubscribe_confirm: '/unsubscribe?token=qa-theme-unsubscribe',
                reset_password: reset_url,
            });
            entries = Object.entries(pages);
        }
        if (phase === 'sweep') {
            assert.ok(fixtureData, 'Missing the synthetic route fixture');
            const rules = await (await catalogue.request.get('/_qa/theme/routes')).json();
            const routes = {};
            const types = Object.fromEntries((await (await catalogue.request.get('/_qa/theme/lesson-types')).json()));
            const values = JSON.parse(process.env.LLT_SITE_SWEEP_PARAMS || '{}');
            for (const rule of rules) {
                if (!cabinetBlueprints.has(rule.endpoint.split('.')[0])) continue;
                if (rule.endpoint.startsWith('landing.') && rule.endpoint !== 'landing.clothing_rehearsal') continue;
                if (external.test(rule.endpoint) || otherGet.has(rule.endpoint) || /\/api\/|\/admin\/|\.png$/.test(rule.rule)) {
                    skipped.push({...rule, reason: 'integration, API or binary'});
                    continue;
                }
                const [blueprint, endpoint] = rule.endpoint.split('.');
                let params = {...fixtureData};
                if (blueprint === 'curriculum_lessons') {
                    const kind = endpoint.replace(/_lesson$/, '');
                    params.lesson_id = types[kind] ?? types[kind.replaceAll('_', '-')] ?? ({
                        lesson_detail: 1, final_test_results: types.final_test,
                        listening_quiz_alias: types.listening_quiz, card: types.anki_cards,
                    })[kind];
                }
                if (blueprint === 'book_courses') {
                    params = {...params, module_id: params.book_module_id, lesson_id: params.book_lesson_id};
                }
                if (blueprint === 'grammar_lab') params.slug = params.grammar_slug;
                if (blueprint === 'reader_words') params.word_id = params.reader_word_id;
                if (endpoint === 'confirm' && blueprint === 'writing_reviews_web') {
                    params = rule.rule + '?attempt_id=' + params.consent_attempt_id;
                }
                if (endpoint === 'topic_details') params.topic_id = params.study_topic_id;
                if (endpoint === 'placement_review_page') params.review_id = params.placement_id;
                if (endpoint === 'public_certificate') params.username = params.cert_username;
                if (Object.hasOwn(values, rule.endpoint)) params = values[rule.endpoint];
                const url = address(rule, {[rule.endpoint]: params});
                if (url === null) {
                    skipped.push({...rule, reason: 'missing synthetic fixture'});
                    continue;
                }
                const name = rule.endpoint + ':' + rule.rule;
                routes[name] = url;
            }
            entries = [['learner', routes]];
        }
        await catalogue.close();
        const jobs = themes.flatMap(theme => widths.flatMap(width => entries.map(([mode, routes]) => ({theme, width, mode, routes}))));
        let next = 0;
        await Promise.all(Array.from({length: 4}, async () => {
            while (next < jobs.length) {
                const {theme, width, mode, routes} = jobs[next++];
                const context = await browser.newContext({baseURL: origin, viewport: {width, height: 900}, colorScheme: mode === 'learner' ? (theme === 'dark' ? 'light' : 'dark') : theme, reducedMotion: 'reduce'});
                await context.route('**/*', route => {
                    const url = new URL(route.request().url());
                    if (url.origin === origin) return route.continue();
                    if (process.env.LLT_SITE_QA_CHART && url.href === 'https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js') {
                        return route.fulfill({path: process.env.LLT_SITE_QA_CHART, contentType: 'application/javascript'});
                    }
                    return route.abort();
                });
                const identity = await context.request.get('/_qa/theme/identity/' + mode);
                assert.equal(identity.status(), 200);
                await context.addInitScript(saved => localStorage.setItem('llt:theme', saved), mode === 'guest' ? (theme === 'dark' ? 'light' : 'dark') : theme);
                const page = await context.newPage();
                for (const [name, url] of Object.entries(routes)) {
                    if (!filter.test(name)) continue;
                    const result = await inspect(page, {name, url, theme, width, mode});
                    results.push(result);
                    console.log(name, width, theme, result.status, result.failure?.split('\n')[0] || 'ok');
                }
                await context.close();
            }
        }));
    } finally {
        await browser.close();
        await fs.writeFile(path.join(output, 'matrix.json'), JSON.stringify({results, skipped}, null, 2));
    }
    const fail = results.filter(row => row.failure || row.errors?.length || row.overflow > 0 ||
        row.contrast?.failures?.length || row.contrast?.manual?.length ||
        Object.values(row.roles?.diagnostics || {}).some(items => items.length));
    console.log(JSON.stringify({scenarios: results.length, failed: fail.length, skipped: skipped.length}));
    if (phase !== 'before' && fail.length) process.exitCode = 1;
}

run().catch(error => { console.error(error); process.exitCode = 1; });
