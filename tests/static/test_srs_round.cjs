const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const vm = require('node:vm');

test('flashcards label both directions and the text with the displayed gloss locale', () => {
    const window = { I18N: {} };
    const document = { documentElement: { lang: 'ru' } };
    const proto = vm.runInNewContext(
        readFileSync('app/static/js/flashcard-session.js', 'utf8') + '\nFlashcardSession.prototype', { window, document }
    );
    const session = Object.create(proto);
    session.config = {};
    session.els = { frontDirection: {}, backDirection: {}, frontInstruction: {},
        frontWord: {}, backWord: {}, translationText: {} };
    session._updateQueueProgress = () => {};
    session._updateStateDisplay = () => {};
    session._setCardAudio = () => {};
    session.formatHint = () => '';

    for (const [direction, locale, label, instruction, frontLang, backLang] of [
        ['eng-rus', 'fr-FR', 'EN → FR', 'Вспомните перевод на французский.', 'en', 'fr-FR'],
        ['rus-eng', 'es-419', 'ES → EN', 'Вспомните, как это сказать по-английски.', 'es-419', 'en'],
        ['eng-rus', undefined, 'EN → RU', 'Вспомните перевод на русский.', 'en', 'ru'],
    ]) {
        session.cards = [{ direction, word: 'prompt', translation: 'answer', translation_locale: locale }];
        session.showCard(0);
        assert.equal(session.els.frontDirection.textContent, label);
        assert.equal(session.els.backDirection.textContent, label);
        assert.equal(session.els.frontInstruction.textContent, instruction);
        assert.equal(session.els.frontWord.lang, frontLang);
        assert.equal(session.els.backWord.lang, frontLang);
        assert.equal(session.els.translationText.lang, backLang);
    }

    document.documentElement.lang = 'en';
    window.I18N = { flashcard_direction: '{from} to {to}', flashcard_recall_translation: 'Recall the {language} gloss.' };
    session.cards = [{ direction: 'eng-rus', word: 'book', translation: 'livre', translation_locale: 'fr-FR' }];
    session.showCard(0);
    assert.equal(session.els.frontDirection.textContent, 'EN to FR');
    assert.equal(session.els.frontInstruction.textContent, 'Recall the French gloss.');
});

function setupAudio(card) {
    const document = { hidden: false };
    const proto = vm.runInNewContext(
        readFileSync('app/static/js/flashcard-session.js', 'utf8') + '\nFlashcardSession.prototype', { document }
    );
    const session = Object.create(proto);
    const played = [];
    function media() {
        const handlers = {};
        return {
            play() { played.push(this.src); return Promise.resolve(); },
            pause() {}, load() {}, replaceWith() {},
            cloneNode: media,
            getAttribute() { return this.src; }, removeAttribute() { delete this.src; },
            addEventListener(name, handler) { handlers[name] = handler; },
            dispatch(name) { handlers[name]?.(); },
        };
    }
    session.els = {frontAudioBtn: {}, backAudioBtn: {}, wordAudio: media()};
    session.config = { showAudio: true };
    session.currentCardIndex = 0;
    session.cards = [card];
    return { session, played, document };
}

test('English recording plays on the front once, reverse waits for reveal, missing audio stays silent', () => {
    const first = { direction: 'eng-rus', audio_url: '/word-a.mp3' };
    const { session, played } = setupAudio(first);
    session._setCardAudio(first);
    assert.ok(session.els.frontAudioBtn.hidden);
    session.els.wordAudio.dispatch('loadedmetadata');
    assert.equal(session.els.frontAudioBtn.hidden, false);
    session.flipCard();
    assert.deepEqual(played, ['/word-a.mp3']);
    const reverse = { direction: 'rus-eng', audio_url: '/word-b.mp3' };
    session.cards = [reverse];
    const previous = session.els.wordAudio;
    session._setCardAudio(reverse);
    previous.dispatch('error');
    assert.ok(session.els.frontAudioBtn.hidden);
    assert.equal(session.els.wordAudio.src, undefined);
    assert.ok(session.els.backAudioBtn.hidden);
    assert.equal(played.length, 1);
    session.flipCard();
    session._playWordAudio(true);
    session.els.wordAudio.dispatch('loadedmetadata');
    assert.equal(session.els.backAudioBtn.hidden, false);
    session.els.wordAudio.dispatch('error');
    assert.ok(session.els.backAudioBtn.hidden);
    assert.ok(session.els.frontAudioBtn.hidden);
    assert.deepEqual(played.slice(1), ['/word-b.mp3', '/word-b.mp3']);
    for (const url of [null, '', '  ']) {
        const missing = { direction: 'eng-rus', audio_url: url };
        session.cards = [missing];
        session._setCardAudio(missing);
        session.flipCard();
        assert.ok(session.els.backAudioBtn.hidden);
    }
    assert.equal(played.length, 3);
});

test('blocked first autoplay can recover inside the reveal gesture; disabled or hidden sessions stay quiet', async () => {
    const card = { direction: 'eng-rus', audio_url: '/word.mp3' };
    const { session, document, played } = setupAudio(card);
    const previous = session.els.wordAudio;
    const player = previous.cloneNode();
    const play = player.play;
    previous.cloneNode = () => player;
    player.play = () => Promise.reject({ name: 'NotAllowedError' });
    session._setCardAudio(card);
    await Promise.resolve();
    player.play = play;
    session.flipCard();
    assert.deepEqual(played, ['/word.mp3']);
    document.hidden = true;
    session._setCardAudio(card);
    document.hidden = false;
    session.config.showAudio = false;
    session._setCardAudio(card);
    session.flipCard();
    assert.ok(session.els.frontAudioBtn.hidden);
    assert.deepEqual(played, ['/word.mp3']);
});

test('finishing the last SRS step leaves results visible with a clickable plan exit', async () => {
    const node = () => ({ setAttribute() {}, style: {} });
    const dashboard = node(), next = node();
    const window = { location: { href: '/study/cards', search: '?from=linear_plan&slot=srs', pathname: '/study/cards' } };
    vm.runInNewContext(readFileSync('app/static/js/linear-plan-context.js', 'utf8'), {
        window, document: { addEventListener() {} }, URLSearchParams,
        fetch: async () => ({ ok: true, json: async () => ({ day_secured: true, next: null }) }),
    });
    const container = { ...node(), querySelector: s => s.includes('dashboard') ? dashboard : s.includes('next-slot') ? next : null };
    assert.equal(await window.linearPlanContext.applySrsPlanAwareCompletion(container), 'plan');
    assert.equal(window.location.href, '/study/cards');
    assert.equal(dashboard.href, '/dashboard?day_secured=1');
    assert.equal(next.style.display, 'none');
});

test('bilingual examples retain abbreviations and punctuation across course and legacy cards', () => {
    const { session } = setupAudio({});
    const en = 'My bedtime is at 10 p.m.';
    const ru = 'Моё время сна — в 10 вечера.';
    for (const examples of [en + '|' + ru, en + '<br>' + ru, en + '\n' + ru, en + ' ' + ru]) {
        assert.deepEqual({ ...session._extractExampleParts({examples}) }, { en, ru });
    }
    assert.deepEqual({ ...session._extractExampleParts({examples: ru + ' ' + en}) }, { en, ru });
    const authored = 'Choose A | B at 10 p.m.';
    assert.deepEqual({ ...session._extractExampleParts({example_en: authored, example_ru: ru, examples: 'old'}) },
        { en: authored, ru });
    assert.deepEqual({ ...session._extractExampleParts({example_en: en}) }, { en, ru: '' });
});

test('Card hints retain word boundaries and count letters without punctuation', () => {
    const {session} = setupAudio({});
    assert.equal(session.formatHint("Take it-back!"), 't___ __-____! · 10 букв');
    assert.equal(session.formatHint('Добрый день, привет'), 'д_____ ____ · 10 букв');
    assert.equal(session.formatHint('привет / здравствуйте'), 'п_____ · 6 букв');
    assert.equal(session.formatHint('I.'), '');
});

test('A repeated direction contributes one course grade while every rating advances the queue', () => {
    const {session} = setupAudio({});
    const first = {word_id: 1, direction: 'eng-rus', front:'hi', back:'привет'};
    const other = {word_id: 1, direction: 'rus-eng', front:'привет', back:'hi'};
    const withRetry = {...first, isRequeue:true};
    session.courseDraftKey = 'course';
    session.originalCards = [first, other];
    session.cards = [first, other, withRetry];
    session.courseGrades = {};
    session.sessionStats = {total:0, correct:0, incorrect:0};
    Object.assign(session.els, {gradedCount:{}, courseCoverage:{}, cardCounter:{}, progressFill:{style:{}}});
    session._recordGrade(first, false);
    session._updateQueueProgress(1);
    assert.equal(session.els.cardCounter.textContent, 'Осталось: 1');
    assert.equal(session.els.progressFill.style.width, '50%');
    session._recordGrade(other, true);
    session._recordGrade(withRetry, true);
    session._updateQueueProgress(3);
    assert.deepEqual(Object.values(session.courseGrades), [false, true]);
    assert.equal(session.sessionStats.total, 3);
    assert.equal(session.sessionStats.incorrect, 1);
    assert.equal(session.els.cardCounter.textContent, 'Осталось: 0');
    assert.equal(session.els.gradedCount.textContent, 'Оценено: 3');
    assert.equal(session.els.courseCoverage.textContent, 'Пройдено: 2 из 2 обязательных карточек');
    assert.equal(session.els.progressFill.style.width, '100%');
});

test('Card results show one source return and show only that return at course end', () => {
    const window = {location: {href: '/learn/20/?card_resume=1&card_session=42'}};
    const js = readFileSync('app/static/js/lesson-completion.js', 'utf8') + '\n'
        + readFileSync('app/static/js/flashcard-session.js', 'utf8') + '\nFlashcardSession.prototype';
    const proto = vm.runInNewContext(js, {window});
    const moduleUrl = '/learn/a1/module-2/';
    const next = {href:'/learn/21/', number:3, title:'Следующее занятие'};
    const plan = {is_daily_plan:true, dashboard_url:'/dashboard',
        next_slot_url:'/study/cards?source=linear_plan', next_slot_title:'Повторение слов — 20'};
    const cases = [
        {partial:false, receipt:{next_lesson:next}, primary:next.href, back:[moduleUrl, 'К списку уроков']},
        {partial:false, receipt:{}, primary:null, back:[moduleUrl, 'К списку уроков']},
        {partial:true, receipt:{}, primary:window.location.href, back:[moduleUrl, 'К списку уроков']},
        {partial:false, receipt:{daily_plan_ctx:plan}, primary:plan.next_slot_url, back:['/dashboard', 'К плану дня']},
        {partial:false, resultPlan:plan, receipt:{}, primary:plan.next_slot_url, back:['/dashboard', 'К плану дня']},
        {partial:true, resultPlan:plan, receipt:{}, primary:window.location.href, back:['/dashboard', 'К плану дня']},
        {partial:false, receipt:{daily_plan_ctx:{...plan, next_slot_url:null, day_secured:true}},
            primary:null, back:['/dashboard?day_secured=1', 'К плану дня']},
    ];
    for (const example of cases) {
        const session = Object.create(proto);
        const primary = {}, retry = {}, backClasses = new Set();
        const back = {classList: {toggle(name, on) { if (on) backClasses.add(name); else backClasses.delete(name); }}};
        const nodes = {'[data-result-primary]': primary, '[data-result-back]': back, '[data-result-retry]': retry};
        session.cardResult = {querySelector: selector => nodes[selector]};
        session.config = {lessonMode:true, backUrl:moduleUrl, resultDashboard:'/dashboard',
            resultPlan:example.resultPlan};
        session._setCardResultActions(example.receipt, example.partial);
        assert.equal(primary.hidden, !example.primary);
        assert.equal(primary.href ?? null, example.primary);
        assert.equal(retry.hidden, example.partial || !example.primary);
        assert.equal(back.hidden, !example.back);
        assert.equal(backClasses.has('lesson-result__primary'), !example.primary && example.back[0].startsWith('/dashboard'));
        if (example.back) assert.deepEqual([back.href, back.textContent], example.back);
    }
});

test('reader phrase badges describe the phrase on both sides without renaming word cards', () => {
    const Session = vm.runInNewContext(
        readFileSync('app/static/js/flashcard-session.js', 'utf8') + '\nFlashcardSession', {}
    );
    Session.prototype.init = () => {};
    const session = new Session({});
    session.els = { stateBadge: {}, backStateBadge: {} };
    for (const [card, expected] of [
        [{ word_id: 1, state: 'new' }, 'Новое слово'],
        [{ phrase_id: 1, state: 'new' }, 'Новая фраза'],
        [{ phrase_id: 1, state: 'review' }, 'На повторении'],
        [{ phrase_id: 1, state: 'review', is_mastered: true }, 'Освоена'],
        [{ phrase_id: 1, state: 'review', is_resting: true }, 'Временно отложена'],
        [{ phrase_id: 1, state: 'review', srs_excluded: true }, 'Исключена из повторений'],
    ]) {
        session._updateStateDisplay(card);
        assert.equal(session.els.stateBadge.textContent, expected);
        assert.equal(session.els.backStateBadge.textContent, expected);
    }
});
