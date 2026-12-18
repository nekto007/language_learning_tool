const {test} = require('node:test');
const assert = require('node:assert/strict');
const {webcrypto} = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = ['answer-diff.js', 'answer-review.js', 'practice-question-view.js', 'translation-feedback.js', 'guided-practice.js']
  .map(file => fs.readFileSync(path.join(__dirname, '../../app/static/js', file), 'utf8')).join('\n');
const flush = () => new Promise(resolve=>setImmediate(resolve));

async function editor(options={}) {
  let document;
  class Element {
    constructor(tag) {this.tag=tag;this.children=[];this.dataset={};this.style={};this.attrs={};this.listeners={};this._text='';this.classList={add(){}};}
    get textContent(){return this._text+this.children.map(x=>x.textContent).join('');}
    set textContent(value){this._text=String(value);this.children=[];}
    append(...children){for(const item of children){const child=typeof item==='string'?document.createTextNode(item):item;child.parent=this;this.children.push(child);}}
    prepend(child){child.parent=this;this.children.unshift(child);}
    replaceChildren(...children){this.children=[];this.append(...children);}
    setAttribute(k,v){this.attrs[k]=v;}
    removeAttribute(k){delete this.attrs[k];}
    addEventListener(k,fn){this.listeners[k]=fn;}
    scrollIntoView(){}
    focus(){document.activeElement=this;}
    contains(element){return element===this || this.children.some(x=>x.contains(element));}
    get lastElementChild(){return this.children.at(-1);}
    get firstElementChild(){return this.children[0];}
    querySelectorAll(selector){
      const all=[];const walk=e=>{for(const child of e.children){all.push(child);walk(child);}};walk(this);
      return all.filter(e=>selector==='[data-check]'?e.dataset.check:selector==='[role="status"]'?e.attrs.role==='status':e.tag===selector);
    }
    querySelector(selector){if(selector==='[role="status"] h3')return this.querySelector('[role="status"]')?.querySelector('h3');return this.querySelectorAll(selector)[0]||null;}
  }
  const root=new Element('main'), screen=new Element('section'),error=new Element('p'),warning=new Element('p'),note=new Element('p'),goal=new Element('p');
  root.dataset={account:options.account||'7',lesson:'42',endpoint:'/curriculum/api/lesson/42/practice',resultExit:'/dashboard',...(options.review?{reviewOnly:'true'}:{})};
  if (options.errorReview) root.dataset.errorReview = 'true';
  if (options.dictationText) Object.assign(root.dataset, {
    dictationLayout: 'true', dictationText: options.dictationText,
  });
  if (options.activity) Object.assign(root.dataset, {
    endpoint: '/learn/error-review', startId: 'error_review:global', requestId: options.activity.requestId,
  });
  if (options.round || options.quiz) root.dataset.quizFamily = 'true';
  if (options.translation) root.dataset.translationLayout = 'true';
  const refs={'#practice-screen':screen,'#practice-error':error,'#practice-storage-warning':warning,'#practice-draft-note':note,'#practice-goal':goal};
  if (options.completion) {
    const panel = new Element('section');
    const summary = new Element('div');
    const xp = new Element('div');
    panel.append(summary, xp);
    panel.querySelector = selector => ({'[data-result-summary]': summary, '[data-result-xp]': xp})[selector] || null;
    refs['template[data-practice-result]'] = {content: {firstElementChild: {cloneNode: () => panel}}};
  }
  if (options.dictation) {
    root.dataset.dictationLayout = 'true';
    const audio = new Element('div');
    const reload = new Element('button'), rate = new Element('div');
    audio.querySelector = selector => ({'[data-audio-reload]': reload, '[data-audio-rate-menu]': rate})[selector];
    refs['[data-quiz-audio]'] = {content: {firstElementChild: {cloneNode: () => audio}}};
  }
  if (options.reading) {
    root.dataset.readingLayout = 'true';
    const passage = new Element('article');
    passage.querySelector = () => new Element('a');
    refs['.reading-passage'] = passage;
    const progress = new Element('div'), position = new Element('div');
    progress.append(position);
    const parts = {
      'a': new Element('a'), '[data-reading-question-position]': position,
      '[role="progressbar"]': new Element('div'), '.llt-lesson-progress__fill': new Element('div'),
    };
    progress.querySelector = selector => parts[selector];
    refs['[data-reading-question]'] = {content: {firstElementChild: {cloneNode: () => progress}}};
  }
  const exit=new Element('a');exit.href='/dashboard';
  if(options.result||options.history) root.dataset.resultPlan='/api/daily-plan/next-step';
  root.append(exit,screen);const query=root.querySelector.bind(root);root.querySelector=selector=>refs[selector]||query(selector);
  document={activeElement:null,getElementById:id=>id==='guided-practice'?root:null,querySelector:()=>({content:'csrf-test'}),createElement:tag=>new Element(tag),createTextNode:text=>{const e=new Element('#text');e.textContent=text;return e;}};
  const answer=options.answer??'My exact ANSWER!';
  const lesson={type:options.type||'quiz',quiz_phase:options.correction?'correction':'first',content_revision:options.revision||'r1',session_token:'signed-session',questions:[{id:'0',input:'text',instruction:'Write an answer',prompt:'A question',options:[]}],theory:[],support_mode:'off'};
  Object.assign(lesson, options.lesson);
  if (options.preview) {
    delete lesson.session_token;
    refs['#lesson-preview-document'] = {textContent: JSON.stringify(lesson)};
  }
  if (options.round) lesson.web_round = {id:'round', step:0, phase:'first', question_id:'0', remaining:0};
  if(options.correction) lesson.correction={attempt_id:'correction-id',first_score:50,previous_answers:{0:answer}};
  if(options.result||options.history) lesson.study_day='2026-11-24';
  const draft={revision:'r1',lessonType:lesson.type,index:options.result?1:0,answers:{0:answer},first:{0:answer},checks:{0:{correct:!!options.correct,expected:'Another answer',explanation:'An explanation'}},help:{},fragments:{},levels:{},readSteps:[],intro:false,disputes:options.disputes||{}};
  Object.assign(draft, options.draft);
  const key='llt:practice:'+root.dataset.account+':42:'+(lesson.correction?.attempt_id||'first');
  const rows=new Map(options.clean?[]:[[key,JSON.stringify(draft)]]);
  if(options.pending) {
    rows.set(key,JSON.stringify({...draft,pendingLesson:lesson,pendingSubmission:{session_token:'signed-session',answers:{0:answer}}}));
    rows.set('llt:practice:'+root.dataset.account+':42:active',key);
  }
  const storage={getItem:key=>rows.get(key)||null,setItem:(key,value)=>{if(options.quota)throw Error('quota');rows.set(key,value);},removeItem:key=>rows.delete(key)};
  const history=options.history&&{state:options.history,replaceState(next){this.state=next;}};
  const requests=[],planRequests=[],writes=[],identities=[],timers=[],events={};
  const roundRequests = [], previewRequests = [];
  let loadFails = options.loadFails;
  const fetch=async(url,init)=>{
    if (options.preview) previewRequests.push(url);
    if (options.activity) {
      const action = url.split('/').at(-1);
      const value = await options.activity[action](JSON.parse(init.body), lesson);
      return {ok:true,status:200,json:async()=>({success:true,account_id:root.dataset.account,...value})};
    }
    if (url.endsWith('/round-check') || url.endsWith('/round-draft')) {
      const call = {url, body: JSON.parse(init.body)};
      roundRequests.push(call);
      const value = url.endsWith('/round-check') ? await options.round.check(call) : await options.round.draft(call);
      return {ok:true,status:200,json:async()=>({success:true,...value})};
    }
    if(url.endsWith('/submit')) {
      writes.push(JSON.parse(init.body));
      return {ok:true,status:200,json:async()=>({success:true,lesson_id:42,...options.result})};
    }
    if(url.endsWith('?result_identity=1')) {
      identities.push(url);
      return {ok:true,status:200,json:async()=>({
        account_id:root.dataset.account,lesson:{id:42,type:lesson.type,content_revision:lesson.content_revision}
      })};
    }
    if(url.startsWith('/api/daily-plan/next-step?')) {
      planRequests.push(url);
      return {ok:true,status:200,json:async()=>({success:true,account_id:root.dataset.account,...await options.plan()})};
    }
    if (!url.endsWith('/dispute') && !url.endsWith('/dispute?weighted=1')) {
      if (loadFails) {
        loadFails = false;
        return {ok: false, status: 503, json: async () => ({success: false})};
      }
      return {ok: true, status: 200, json: async () => ({account_id: root.dataset.account, lesson})};
    }
    requests.push({url,init,body:JSON.parse(init.body)});
    return options.send ? options.send(requests.at(-1),requests.length) : {ok:true,status:200,json:async()=>({success:true})};
  };
  const window = {history,I18N:options.i18n,crypto:options.crypto,sessionStorage:storage,addEventListener(k,fn){events[k]=fn;},removeEventListener(){}};
  if (options.completion) window.LessonCompletion = {showReceipt() {}};
  vm.runInNewContext(source,{document,window,fetch,AbortController,setTimeout:fn=>{timers.push(fn);return fn;},clearTimeout:fn=>{const i=timers.indexOf(fn);if(i>=0)timers.splice(i,1);}});
  await flush();await flush();
  const buttons=()=>root.querySelectorAll('button');
  const click=async label=>{const el=buttons().find(x=>x.textContent===label);assert(el,'Missing button '+label);const result=el.listeners.click();await result;await flush();return el;};
  return {root,screen,error,warning,rows,requests,timers,buttons,click,draft,planRequests,events,history,writes,identities,roundRequests,previewRequests,answerReview:window.AnswerReview};
}

test('dictation shows only structured authored hints in a French interface', async () => {
  const questions = [
    {id: '0', prompt: 'A ___ · подсказка: Пропущенное слово'},
    {id: '1', prompt: 'A ___ · hint: Missing word'},
    {id: '2', prompt: 'A ___ · hint: Mot manquant'},
  ];
  const i18n = {
    guided_practice_the_missed_word: 'Mot manquant',
    guided_practice_showing_suggestions: 'Afficher les indices',
  };
  const open = async rows => {
    const editorState = await editor({dictation: true, type: 'dictation', lesson: {questions: rows}, i18n});
    assert.equal(editorState.screen.querySelectorAll('input').length, rows.length);
    return editorState;
  };
  const generic = await open(questions);
  assert(!generic.buttons().some(button => button.attrs['aria-controls'] === 'dictation-passage'));
  const authored = await open([...questions,
    {id: '3', prompt: 'A ___', dictation_hint: 'Un animal domestique'},
    {id: '4', prompt: 'A ___ · hint: Mot manquant', dictation_hint: 'Mot manquant'},
  ]);
  await authored.click('Afficher les indices');
  assert.deepEqual(authored.screen.querySelectorAll('input').map(field => field.placeholder),
    ['…', '…', '…', 'Un animal domestique…', 'Mot manquant…']);
});

test('reading review localizes raw grader labels and renders complete correction captions', async () => {
  const i18n = {
    guided_practice_my_answer: 'My answer:',
    guided_practice_the_first_answer: 'First answer:',
    guided_practice_the_correct_answer: 'Correct answer:',
    guided_practice_true: 'True',
    guided_practice_wrongly: 'False',
    guided_practice_the_truth: 'The truth',
    guided_practice_the_lie: 'The lie',
    corrected_on_second_attempt: 'Corrected on attempt 2',
    corrected_on_attempt: 'Corrected on attempt {rank}',
  };
  const options = [{value: 'true', label: 'Верно / True'}, {value: 'false', label: 'Неверно / False'}];
  const practice = await editor({
    reading: true, review: true, type: 'reading', i18n,
    lesson: {explanation_locale: 'ru', questions: [{id: '0', input: 'choice', prompt: 'A statement', options}]},
    result: {score: 0, feedback: [
      {id: '0', answer: 'Ложь', expected: 'Правда'},
      {id: '0', answer: 'Правда', web_resolution: {rank: 2, answer: 'Ложь'}},
      {id: '0', answer: 'Ложь', web_resolution: {rank: 3, answer: 'Верно / True'}},
    ]},
  });
  await practice.click('Сохранить результат');
  const paragraphs = practice.screen.querySelectorAll('p').map(el => el.textContent);
  for (const text of ['My answer: False', 'First answer: True', 'Correct answer: True', 'Correct answer: False',
    'Corrected on attempt 2', 'Corrected on attempt 3']) {
    assert(paragraphs.includes(text), text);
  }
  assert.doesNotMatch(paragraphs.join(' '), /Правда|Ложь|Верно \/ True/);
});

test('translation and audio reviews use complete localized attempt messages', async () => {
  const i18n = {
    corrected_on_second_attempt: 'Corregido en el segundo intento',
    corrected_on_attempt: 'Corregido en el intento {rank}',
  };
  const practice = await editor({
    translation: true, review: true, type: 'translation', i18n,
    result: {score: 90, feedback: [
      {id: '0', answer: 'I seen it.', web_resolution: {rank: 2, answer: 'I saw it.'}},
      {id: '0', answer: 'They go yesterday.', web_resolution: {rank: 3, answer: 'They went yesterday.'}},
    ]},
  });
  await practice.click('Сохранить результат');
  const translations = practice.screen.querySelectorAll('p').map(el => el.textContent);
  assert(translations.includes('Corregido en el segundo intento.'));
  assert(translations.includes('Corregido en el intento 3.'));
  const audio = practice.answerReview.render([2, 3].map(rank => ({rank, parts: [{text: 'Example answer'}]})));
  const audioLabels = audio.querySelectorAll('p').map(el => el.textContent);
  assert(audioLabels.includes('Corregido en el segundo intento'));
  assert(audioLabels.includes('Corregido en el intento 3'));
});

test('lesson XP breakdown recognizes listening by its reward value', async () => {
  const i18n = {guided_practice_course: 'XP', guided_practice_listening: 'XP'};
  for (const [xp_breakdown, showBreakdown] of [[{course: 5}, false], [{listening: 5}, true]]) {
    const practice = await editor({
      quiz: true, review: true, completion: true, i18n,
      result: {completed: true, score: 100, xp_breakdown},
    });
    await practice.click('Сохранить результат');
    assert.match(practice.screen.textContent, /\+5 XP/);
    assert.equal(Boolean(practice.screen.querySelector('small')), showBreakdown);
  }
});

for (const [options, key, translated, expected] of [
  [{}, 'question', 'Sur {total}, question {current}', 'Sur 2, question 1'],
  [{reading: true}, 'task', 'Sur {total}, exercice {current}', 'Sur 2, exercice 1'],
  [{correction: true}, 'correction', 'Sur {total}, correction {current}', 'Sur 2, correction 1'],
]) {
  test(`guided practice localizes the whole ${key} progress label`, async () => {
    const practice = await editor({
      ...options,
      i18n: {[`guided_practice_${key}_progress`]: translated},
      lesson: {questions: [
        {id: '0', input: 'text', prompt: 'First question'},
        {id: '1', input: 'text', prompt: 'Second question'},
      ]},
      draft: {theoryRead: true},
    });
    assert.match(practice.screen.textContent, new RegExp(expected));
  });
}

test('lesson preview browses real questions without fetching or saving a draft', async () => {
  const practice = await editor({
    preview: true,
    clean: true,
    lesson: {
      questions: [
        {id: '0', input: 'text', instruction: 'Write an answer', prompt: 'First prompt'},
        {id: '1', input: 'text', instruction: 'Write an answer', prompt: 'Second prompt'},
      ],
    },
  });
  assert.match(practice.screen.textContent, /First prompt/);
  const field = practice.screen.querySelector('textarea');
  field.value = 'An answer for preview';
  field.listeners.input();
  await practice.click('Следующее задание');
  assert.match(practice.screen.textContent, /Second prompt/);
  await practice.click('Предыдущее задание');
  assert.equal(practice.screen.querySelector('textarea').value, 'An answer for preview');
  assert.equal(practice.rows.size, 0);
  assert.deepEqual(practice.previewRequests, []);
});

test('dictation preview keeps blanks in the passage with no grading controls', async () => {
  const practice = await editor({
    preview: true,
    clean: true,
    type: 'dictation',
    dictationText: 'I {0} at {1}.',
    lesson: {
      questions: [
        {id: '0', input: 'text', prompt: 'Missing word'},
        {id: '1', input: 'text', prompt: 'Missing word'},
      ],
    },
  });
  const passage = practice.screen.querySelectorAll('div').find(element => element.className === 'practice-dictation__passage');
  assert.ok(passage, 'the preview renders a passage');
  assert.deepEqual(passage.children.map(element => element.tag), ['#text', 'span', '#text', 'span', '#text']);
  assert.deepEqual(passage.children.filter(element => element.tag === '#text').map(element => element.textContent),
    ['I ', ' at ', '.']);
  const fields = passage.querySelectorAll('input');
  assert.equal(fields.length, 2);
  assert.equal(fields[1].attrs['aria-label'], 'Пропуск 2');
  fields[1].value = 'home';
  fields[1].listeners.input();
  assert.match(practice.screen.textContent, /Заполнено: 1 из 2/);
  assert.equal(practice.buttons().length, 0);
  assert.deepEqual(practice.previewRequests, []);
  assert.equal(practice.rows.size, 0);
});

test('error review renders only the passage for the current comprehension question', async () => {
  const practice = await editor({
    errorReview: true,
    lesson: {
      support_mode: 'inline',
      theory: [
        {title: 'Lou’s day', body: 'Lou catches a bus.\n\nLou works at a bakery.'},
        {title: 'A rainy day', body: 'It rained all afternoon.'},
      ],
      questions: [
        {id: '0', input: 'text', prompt: 'Where does Lou work?', passage_index: 0},
        {id: '1', input: 'text', prompt: 'When did it rain?', passage_index: 1},
        {id: '2', input: 'text', prompt: 'I ___ here.'},
      ],
    },
    draft: {intro: true, checks: {0: {correct: true}, 1: {correct: true}}},
  });
  assert.equal(practice.screen.querySelectorAll('article').length, 0);
  await practice.click('К заданиям');
  assert.match(practice.screen.textContent, /Where does Lou work\?/);
  assert.deepEqual(practice.screen.querySelectorAll('article').map(article => article.textContent),
    ['Lou’s dayLou catches a bus.\n\nLou works at a bakery.']);
  await practice.click('Дальше');
  assert.match(practice.screen.textContent, /When did it rain\?/);
  assert.deepEqual(practice.screen.querySelectorAll('article').map(article => article.textContent),
    ['A rainy dayIt rained all afternoon.']);
  await practice.click('Дальше');
  assert.match(practice.screen.textContent, /I ___ here\./);
  assert.equal(practice.screen.querySelectorAll('article').length, 0);
});

for (const [label, crypto] of [
  ['randomUUID', webcrypto],
  ['getRandomValues fallback', {getRandomValues: webcrypto.getRandomValues.bind(webcrypto)}],
]) {
  test(`error review starts a new run on repeat and retains it across network retries (${label})`, async () => {
    const requestId = 'c0e67b17-4ca0-4077-a70a-35077362f836';
    const starts = [], submits = [];
    const practice = await editor({clean: true, errorReview: true, type: 'error_review', crypto, activity: {
      requestId,
      start(body, lesson) {
        starts.push(body);
        if (starts.length === 2) throw Error('lost start response');
        return {lesson: {...lesson, session_token: body.request_id}};
      },
      check({answer}) {
        return {feedback: {correct: answer === 'your', expected: 'your'}};
      },
      submit(body) {
        submits.push(body);
        if (submits.length === 2) throw Error('lost submit response');
        return {score: body.answers['0'] === 'your' ? 100 : 0};
      },
    }});
    async function answer(value) {
      await practice.click('К заданиям');
      const field = practice.screen.querySelector('textarea');
      field.value = value;
      field.listeners.input();
      await practice.click('Проверить ответ');
      await practice.click('Дальше');
    }

    await answer('our');
    const save = practice.buttons().find(button => button.textContent === 'Сохранить результат');
    await Promise.all([save.listeners.click(), save.listeners.click()]);
    assert.match(practice.screen.textContent, /0%/);
    assert.deepEqual(starts, [{item_id: 'error_review:global', request_id: requestId}]);
    assert.deepEqual(submits, [{session_token: requestId, answers: {'0': 'our'}}]);

    await practice.click('Повторить урок');
    await practice.click('Повторить загрузку');
    const repeated = starts[1].request_id;
    assert.notEqual(repeated, requestId);
    assert.match(repeated, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    assert.deepEqual(starts.slice(1), Array(2).fill({item_id: 'error_review:global', request_id: repeated}));

    await answer('your');
    await practice.click('Сохранить результат');
    await practice.click('Повторить загрузку');
    assert.deepEqual(submits.slice(1), Array(2).fill({session_token: repeated, answers: {'0': 'your'}}));
    assert.equal(starts.length, 3);
    assert.match(practice.screen.textContent, /100%/);
  });
}

test('quiz and grammar send the exact checked answer with CSRF, without changing its verdict',async()=>{
  for(const type of ['quiz','grammar']) {
    const p=await editor({type});await p.click('Оспорить ответ');
    assert.equal(p.requests.length,1);const call=p.requests[0];
    assert.equal(call.url,'/curriculum/api/lesson/42/practice/dispute');
    assert.equal(call.init.credentials,'same-origin');assert.equal(call.init.headers['X-CSRFToken'],'csrf-test');
    assert.deepEqual(call.body,{session_token:'signed-session',question_id:'0',answer:'My exact ANSWER!'});
    assert.match(p.screen.textContent,/Ответ передан на проверку/);
    assert(!p.buttons().some(x=>x.dataset.dispute));assert(!p.buttons().find(x=>x.textContent==='Дальше').disabled);
    const saved=JSON.parse(p.rows.get('llt:practice:7:42:first'));
    assert.equal(saved.checks[0].correct,false);assert.deepEqual(saved.first,p.draft.first);assert.equal(saved.result,undefined);
  }
});
test('correct answers, finals, mini-review, other lesson types and empty answers have no dispute action',async()=>{
  for(const options of [{correct:true},{type:'final_test'},{review:true},{type:'shadow_reading'},{answer:''}]) {
    const p=await editor(options);assert(!p.buttons().some(x=>x.dataset.dispute));assert.equal(p.requests.length,0);
  }
});
test('objective reading can dispute a wrong answer', async()=>{
  const p=await editor({type:'reading'}); assert(p.buttons().some(x=>x.dataset.dispute));
});
test('double click sends once and exposes an in-flight status until acknowledged',async()=>{
  let release;const pending=new Promise(resolve=>release=resolve);
  const p=await editor({send:()=>pending});const old=p.buttons().find(x=>x.dataset.dispute);
  const first=old.listeners.click();await flush();await old.listeners.click();
  assert.equal(p.requests.length,1);assert.match(p.screen.textContent,/Передаём ответ/);
  assert(p.buttons().filter(x=>x.dataset.dispute).every(x=>x.disabled));
  release({ok:true,status:200,json:async()=>({success:true})});await first;assert.match(p.screen.textContent,/Ответ передан/);
});
test('network or malformed acknowledgments remain retryable and do not claim success',async()=>{
  for(const fail of [()=>{throw Error('offline');},()=>({ok:false,status:503,json:async()=>({success:false})}),()=>({ok:true,status:200,json:async()=>({})})]) {
    const p=await editor({send:(_request,count)=>count===1?fail():{ok:true,status:200,json:async()=>({success:true})}});
    await p.click('Оспорить ответ');assert.match(p.screen.textContent,/Не удалось подтвердить/);assert(!p.screen.textContent.includes('Ответ передан на проверку'));
    await p.click('Повторить запрос');assert.equal(p.requests.length,2);assert.deepEqual(p.requests[0].body,p.requests[1].body);assert.match(p.screen.textContent,/Ответ передан/);
  }
});
test('a pending draft needs explicit retry; a sent draft does not send again or leak to another answer',async()=>{
  const pending=await editor({disputes:{0:{answer:'My exact ANSWER!',status:'pending'}}});
  assert.equal(pending.requests.length,0);assert.match(pending.screen.textContent,/Статус отправки неизвестен/);await pending.click('Повторить запрос');
  const sent=await editor({disputes:{0:{answer:'My exact ANSWER!',status:'sent'}}});assert.equal(sent.requests.length,0);assert(!sent.buttons().some(x=>x.dataset.dispute));
  const other=await editor({disputes:{0:{answer:'Previous answer',status:'sent'}}});assert(other.buttons().some(x=>x.textContent==='Оспорить ответ'));
});
test('timeout is an unconfirmed submission, with retry and no permanent lesson lock',async()=>{
  const p=await editor({send:call=>new Promise((_resolve,reject)=>call.init.signal.addEventListener('abort',()=>reject(Error('timeout'))))});
  const send=p.buttons().find(x=>x.dataset.dispute).listeners.click();await flush();assert.equal(p.timers.length,1);p.timers[0]();await send;
  assert.match(p.screen.textContent,/Не удалось подтвердить/);assert(p.buttons().some(x=>x.textContent==='Повторить запрос'&&!x.disabled));
  assert(!p.buttons().find(x=>x.textContent==='Дальше').disabled);
});
test('changed material explains refresh; authentication failure removes the old editor',async()=>{
  const changed=await editor({send:()=>({ok:false,status:409,json:async()=>({success:false,error:'lesson_changed'})})});await changed.click('Оспорить ответ');assert.match(changed.screen.textContent,/Обнови задание/);
  assert.equal(changed.buttons().find(x=>x.textContent==='Повторить загрузку').hidden,false);
  const expired=await editor({send:()=>({ok:false,status:401})});await expired.click('Оспорить ответ');assert.equal(expired.screen.children.length,0);assert.match(expired.error.textContent,/Войди в аккаунт/);
});
test('lesson loading can be retried from below the exercise after a failure', async () => {
  const practice = await editor({loadFails: true});
  const retry = practice.buttons().find(button => button.textContent === 'Повторить загрузку');
  assert.equal(practice.root.lastElementChild, retry);
  assert.equal(retry.hidden, false);
  await practice.click('Повторить загрузку');
  assert.equal(retry.hidden, true);
  assert.match(practice.screen.textContent, /A question/);
});
test('failed draft writes do not suppress the acknowledged status in the live tab',async()=>{
  const p=await editor({quota:true});await p.click('Оспорить ответ');assert.match(p.screen.textContent,/Ответ передан/);assert.equal(p.warning.hidden,false);
});

test('result appears before plan lookup, links to same-lesson correction, and drops yesterday’s link on restore',async()=>{
  let resolve, planned=new Promise(done=>{resolve=done;});
  const p=await editor({result:{completed:false,correction_pending:true,score:50},plan:()=>planned});
  await p.click('Сохранить результат');
  assert.match(p.screen.textContent,/Результат первой попытки: 50%/);
  assert.match(p.screen.textContent,/В первой попытке были ошибки\./);
  assert.match(p.screen.textContent,/Уточняем следующий шаг/);
  assert.deepEqual(p.planRequests,['/api/daily-plan/next-step?result_day=2026-11-24']);
  resolve({status:'next',title:'Работа над ошибками',url:'/learn/42/?quiz_phase=correction',lesson_id:42,quiz_phase:'correction'});
  await flush();
  assert.deepEqual(p.screen.querySelectorAll('a').map(a=>[a.textContent,a.href]),[
    ['Работа над ошибками','/learn/42/?quiz_phase=correction'],['К плану дня','/dashboard']
  ]);
  planned=Promise.resolve({status:'day_changed'});
  await p.events.pageshow({persisted:true});await flush();
  assert.match(p.screen.textContent,/Начался новый учебный день/);
  assert.match(p.screen.textContent,/Результат первой попытки: 50%/);
  assert.match(p.screen.textContent,/В первой попытке были ошибки\./);
  assert.equal(p.screen.querySelectorAll('a').length,1);
});

test('restoring the first receipt leaves the correction link to the live plan', async () => {
  const result = {completed: false, correction_pending: true, score: 50};
  const first = await editor({history: {}, result, plan: () => ({status: 'next',
    title: 'Работа над ошибками', url: '/learn/42/?quiz_phase=correction', lesson_id: 42, quiz_phase: 'correction'})});
  await first.click('Сохранить результат');
  assert.equal(first.screen.querySelectorAll('a').length, 2);

  for (const plan of [() => ({status: 'secured'}), () => { throw Error('offline'); }]) {
    const restored = await editor({history: first.history.state, clean: true, plan});
    assert.match(restored.screen.textContent, /Результат первой попытки: 50%/);
    assert.match(restored.screen.textContent, /В первой попытке были ошибки\./);
    assert.doesNotMatch(restored.screen.textContent, /назначена отдельным заданием/);
    assert.deepEqual(restored.screen.querySelectorAll('a').map(a => a.textContent), ['К плану дня']);
    assert.equal(restored.writes.length, 0);
  }
});

test('review and failed results skip lookup; plan failure or a repeated lesson preserves the score and exit',async()=>{
  const scenarios=[
    [{review:true,result:{completed:true,score:100}},0,null],
    [{result:{completed:false,score:25}},0,null],
    [{result:{completed:true,score:100},plan:()=>{throw Error('offline');}},1,/Не удалось обновить план/],
    [{result:{completed:true,score:100},plan:()=>({status:'next',title:'Тот же урок',url:'/learn/42/?quiz_phase=correction',lesson_id:42,quiz_phase:'correction'})},1,null]
  ];
  for(const [options,lookups,copy] of scenarios) {
    const p=await editor(options);await p.click('Сохранить результат');
    assert.equal(p.planRequests.length,lookups);
    assert.match(p.screen.textContent,new RegExp(options.result.score+'%'));
    if(copy) assert.match(p.screen.textContent,copy);
    assert.deepEqual(p.screen.querySelectorAll('a').map(a=>a.textContent),['К плану дня']);
  }
});

test('a slow old lookup cannot replace a newer result state, and a changed account clears the result',async()=>{
  let finishOld;
  const old=new Promise(done=>{finishOld=done;});
  let planned=old;
  const p=await editor({result:{completed:true,score:100},plan:()=>planned});
  await p.click('Сохранить результат');
  planned=Promise.resolve({status:'paused'});
  await p.events.pageshow({persisted:true});
  finishOld({status:'next',title:'Устаревшее задание',url:'/learn/43/',lesson_id:43});
  await flush();
  assert.match(p.screen.textContent,/План на паузе/);
  assert.doesNotMatch(p.screen.textContent,/Устаревшее задание/);
  planned=Promise.resolve({status:'next',account_id:'8',title:'Чужое задание',url:'/learn/43/'});
  p.events.pageshow({persisted:true});await flush();
  assert.equal(p.screen.children.length,0);
  assert.match(p.error.textContent,/Аккаунт изменился/);
});

test('confirmed correction is restored only from its history entry, without storing answers or repeating submission',async()=>{
  const p=await editor({history:{anotherEntryField:7},correction:true,plan:()=>({status:'secured'}),
    result:{completed:true,score:50,correct_count:1,total_count:1,feedback:[{answer:'PRIVATE original'}]}});
  await p.click('Сохранить результат');
  const saved=p.history.state;
  assert.equal(saved.anotherEntryField,7);
  assert.doesNotMatch(JSON.stringify(saved),/PRIVATE|signed-session|My exact ANSWER!/);
  const restored=await editor({history:saved,clean:true,plan:()=>({status:'secured'})});
  assert.equal(restored.writes.length,0);
  assert.equal(restored.identities.length,1);
  assert.match(restored.screen.textContent,/Исправлено: 1 из 1. Исходный результат 50% сохранён/);
  assert.match(restored.screen.textContent,/План на сегодня выполнен/);

  for(const options of [{account:'8'},{revision:'r2'}]) {
    const other=await editor({history:saved,clean:true,...options});
    assert.equal(other.history.state.lltPracticeResult,undefined);
    assert.doesNotMatch(other.screen.textContent,/50%/);
    assert(other.buttons().some(button=>button.textContent==='К заданиям'));
    assert.equal(other.writes.length,0);
  }
  const direct=await editor({history:{},clean:true});
  assert.equal(direct.identities.length,0);
  assert(direct.buttons().some(button=>button.textContent==='К заданиям'));
});

test('a retry receipt can restore a result; explicit repeat clears that history entry',async()=>{
  const p=await editor({history:{},pending:true,plan:()=>({status:'plan'}),result:{completed:true,score:100}});
  assert.equal(p.writes.length,1);
  assert.equal(p.writes[0].session_token,'signed-session');
  assert.equal(p.history.state.lltPracticeResult.result.score,100);
  await p.click('Повторить урок');
  assert.equal(p.history.state.lltPracticeResult,undefined);
  assert.equal(p.writes.length,1);
  assert(p.buttons().some(button=>button.textContent==='К заданиям'));
});


test('an exam renders the whole part of the score and keeps its raw receipt',async()=>{
  const p=await editor({type:'final_test', result:{score:42.86,passed:false,completed:false,correct_count:3,total_count:7}});
  await p.click('Сохранить результат');
  assert.match(p.screen.textContent,/Результат теста: 42%/);
  assert.doesNotMatch(p.screen.textContent,/42[.,]86|Исправлено:/);
});


test('sending an answer cancels the 350 ms draft and forbids new drafts during and after grading', async () => {
  let finish;
  const checking = new Promise(resolve => {finish = resolve;});
  const p = await editor({clean:true, round:{check:()=>checking, draft:()=>({})}});
  const field = p.screen.querySelector('textarea');
  const enter = value => {field.value=value;field.listeners.input();};
  enter('She is at home.');
  assert.equal(p.timers.length,1);
  const check = p.click('Проверить ответ');
  assert.equal(p.timers.length,0);
  enter('Late input while grading');
  assert.equal(p.timers.length,0);
  finish({
    feedback:{id:'0',correct:true,answer:'She is at home.'},
    round:{id:'round',step:1,phase:'final',question_id:null,remaining:0,result:{completed:true}},
  });
  await check;
  enter('Late callback after grading');
  assert.equal(p.timers.length,0);
  assert.deepEqual(p.roundRequests.map(call=>[call.url.split('/').at(-1),call.body.answer]),
    [['round-check','She is at home.']]);
});

test('a queued draft cannot start behind an in-flight draft after grading', async () => {
  let releaseDraft;
  const inFlight = new Promise(resolve => {releaseDraft = resolve;});
  const p = await editor({clean:true, round:{
    draft:()=>inFlight,
    check:()=>({
      feedback:{id:'0',correct:true,answer:'Final answer'},
      round:{id:'round',step:1,phase:'final',question_id:null,remaining:0,result:{completed:true}},
    }),
  }});
  const field = p.screen.querySelector('textarea');
  const enter = value => {field.value=value;field.listeners.input();};
  enter('Initial');
  p.timers.shift()();
  await flush();
  enter('Final answer');
  p.timers.shift()();
  await p.click('Проверить ответ');
  releaseDraft({});
  await flush();
  assert.deepEqual(p.roundRequests.map(call=>[call.url.split('/').at(-1),call.body.answer]),
    [['round-draft','Initial'],['round-check','Final answer']]);
});

test('answer dispute uses the French action and acknowledgement', async () => {
  const p = await editor({i18n: {
    answer_dispute_action: 'Contester la réponse',
    guided_practice_answer_sent_to_check: 'Réponse envoyée pour vérification',
  }});
  assert(p.buttons().some(button => button.textContent === 'Contester la réponse'));
  assert(!p.buttons().some(button => button.textContent === 'Оспорить ответ'));
  await p.click('Contester la réponse');
  assert.equal(p.requests.length, 1);
  assert(p.root.textContent.includes('Réponse envoyée pour vérification'));
});

test('already accepted weighted answer shows the localized resolution', async () => {
  const p = await editor({i18n: {answer_dispute_already_accepted: 'Cette réponse est déjà acceptée'},
    send: () => ({ok:true,status:200,json:async()=>({success:true,already_accepted:true})})});
  await p.click('Оспорить ответ');
  assert(p.root.textContent.includes('Cette réponse est déjà acceptée'));
  assert(!p.buttons().some(button => button.dataset.dispute));
});

test('weighted dispute sends the shown check step, even for an answer already reported at an earlier step', async () => {
  const p = await editor({clean:true, round:{
    draft:()=>({}),
    check:({body})=>({
      feedback:{id:'0',correct:false,answer:body.answer,check_step:body.step,expected:'Another answer'},
      round:{id:'round',step:body.step+1,phase:'correction',question_id:'0',remaining:1},
    }),
  }});
  const enter = value => {
    const field = p.screen.querySelector('textarea');
    field.value = value;
    field.listeners.input();
  };
  enter('Same answer');
  await p.click('Проверить ответ');
  await p.click('Оспорить ответ');
  assert.equal(p.requests[0].body.check_step,0);
  await p.click('К исправлениям');
  enter('Same answer');
  await p.click('Проверить ответ');
  await p.click('Оспорить ответ');
  assert.equal(p.requests[1].body.check_step,1);
  assert.equal(p.requests[1].body.answer,'Same answer');
});
