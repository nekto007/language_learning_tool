(() => {
    'use strict';

    // Free-form expressions are limited to four words. The server verifies the same rule.
    const MAX_EXPRESSION_WORDS = 4;
    function isShortExpression(text) {
        const words = text.match(/[A-Za-z]+(?:[-'’][A-Za-z]+)*/g)?.length || 0;
        return words >= 2 && words <= MAX_EXPRESSION_WORDS &&
            !/[.?!…]/.test(text.replace(/[.?!…]+["'”’»)]*$/, ''));
    }

    const reader = document.getElementById('readerBody');
    const chapter = document.getElementById('chapterContent');
    const rows = new Map();
    const paragraphNodes = [...chapter.querySelectorAll(':scope > p')];
    const paragraphIndex = new Map(paragraphNodes.map((node, index) => [node, index]));
    const spans = document.getElementById('reader-sentence-ranges');
    if (spans) for (const [paragraph, start, end] of JSON.parse(spans.textContent)) {
        if (!rows.has(paragraph)) rows.set(paragraph, []);
        rows.get(paragraph).push({start, end});
    }

    function paragraphFor(node) {
        const element = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
        const paragraph = element?.closest('p');
        return paragraphIndex.has(paragraph) ? paragraph : null;
    }

    function charOffset(paragraph, node, offset) {
        const prefix = document.createRange();
        prefix.selectNodeContents(paragraph);
        prefix.setEnd(node, offset);
        return [...prefix.toString()].length;
    }

    function sourceSpan(paragraph, start, end) {
        if (!paragraph) return null;
        const index = paragraphIndex.get(paragraph);
        const span = (rows.get(index) || []).find(item => end == null
            ? item.start <= start && start < item.end
            : item.start === start && item.end === end);
        if (!span) return null;
        return {text: [...paragraph.textContent].slice(span.start, span.end).join(''),
            offset: {paragraph: index, start: span.start}};
    }

    // Only provider output is labelled; hand-made translations are shown as they are.
    function shown(data) {
        return data.origin === 'openai' ? 'Машинный перевод: ' + data.translation : data.translation;
    }

    async function translate(source, signal) {
        const unavailable = 'Перевод сейчас недоступен';
        try {
            const response = await fetch(reader.dataset.sentenceEndpoint, {
                method: 'POST', credentials: 'same-origin', signal,
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content,
                },
                body: JSON.stringify(source),
            });
            const data = await response.json();
            if (data.error === 'sentence_translation_limit' || data.error === 'translation_not_ready') {
                const known = new Error(data.message);
                known.known = true;
                throw known;
            }
            if (!response.ok || !data.success) throw new Error(unavailable);
            return data;
        } catch (error) {
            if (error.name === 'AbortError' || error.known) throw error;
            throw new Error(unavailable);
        }
    }

    const wordPanel = document.getElementById('reader-word-sentence');
    if (wordPanel) {
        const result = wordPanel.querySelector('[role=status]');
        let source, previous, requested = false;
        window.LLTReaderSentence = {showWord(word) {
            previous?.abort();
            previous = null;
            const paragraph = word ? paragraphFor(word) : null;
            source = paragraph ? sourceSpan(paragraph, charOffset(paragraph, word, 0)) : null;
            wordPanel.hidden = !source;
            result.textContent = '';
            wordPanel.open = false;
            requested = false;
        }};
        wordPanel.addEventListener('toggle', async () => {
            if (!wordPanel.open || !source || requested) return;
            requested = true;
            const controller = new AbortController();
            previous = controller;
            result.textContent = 'Переводим…';
            try {
                const value = await translate(source, controller.signal);
                if (previous === controller) result.textContent = shown(value);
            } catch (error) {
                if (previous === controller) {
                    requested = false;
                    result.textContent = error.message;
                }
            }
        });
    }

    const trigger = document.getElementById('reader-phrase-trigger');
    const translateTrigger = document.getElementById('reader-sentence-trigger');
    const dialog = document.getElementById('readerPhrase');
    if (!dialog) return;
    // Phrase saving needs the study module; translating a selection does not.
    const canSave = Boolean(dialog.dataset.endpoint);
    const status = document.getElementById('reader-phrase-status');
    const translation = document.getElementById('reader-phrase-translation');
    const fields = document.getElementById('reader-phrase-fields');
    const toast = document.getElementById('reader-phrase-toast');
    const toastMessage = document.getElementById('reader-phrase-toast-message');
    const undo = document.getElementById('reader-phrase-undo');
    const form = dialog.querySelector('form');
    const submit = form.querySelector('button[type=submit]');

    let candidate, eligibilityTimer, eligibilityRequest;
    let pressed;
    let opened;
    let operation = 0;
    let returnFocus, toastTimer, undoReceipt;
    function announcePhrase(message, receipt) {
        clearTimeout(toastTimer);
        undoReceipt = receipt;
        undo.hidden = !receipt;
        toast.hidden = false;
        toastMessage.textContent = message;
        toastTimer = setTimeout(() => {
            if (document.activeElement === undo) reader.focus({preventScroll: true});
            toast.hidden = true;
            undoReceipt = null;
        }, 6000);
    }
    undo.addEventListener('click', async () => {
        if (!undoReceipt || undo.disabled) return;
        const receipt = undoReceipt;
        undo.disabled = true;
        try {
            const response = await fetch(dialog.dataset.undo, {
                method: 'POST', credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content,
                },
                body: JSON.stringify({receipt}),
            });
            if (!response.ok || !(await response.json()).success) throw new Error('undo');
            if (undoReceipt === receipt) announcePhrase('Добавление отменено');
        } catch (_) {
            if (undoReceipt === receipt) announcePhrase('Не удалось отменить добавление. Попробуйте ещё раз.', receipt);
        } finally {
            undo.disabled = false;
            if (undo.hidden && document.activeElement === undo) reader.focus({preventScroll: true});
        }
    });
    let placeDialog = null;
    if (window.ResizeObserver) new ResizeObserver(() => { if (dialog.open) placeDialog?.(); }).observe(dialog);

    function updateSelection() {
        if (pressed || dialog.open) return;
        clearTimeout(eligibilityTimer);
        eligibilityRequest?.abort();
        candidate = null;
        const selection = window.getSelection();
        if (selection?.rangeCount === 1 && !selection.isCollapsed) {
            const range = selection.getRangeAt(0);
            const paragraph = paragraphFor(range.startContainer);
            if (paragraph && paragraph === paragraphFor(range.endContainer)) {
                const raw = range.toString();
                const selected = raw.trim();
                if (selected.length && /[A-Za-z]/.test(selected)) {
                    const start = charOffset(paragraph, range.startContainer, range.startOffset);
                    const end = charOffset(paragraph, range.endContainer, range.endOffset);
                    candidate = {
                        selection: {paragraph: paragraphIndex.get(paragraph), start, end, revision: reader.dataset.revision},
                        saveable: false,
                        sentence: sourceSpan(paragraph, start + [...raw].length - [...raw.trimStart()].length,
                            end - ([...raw].length - [...raw.trimEnd()].length)),
                    };
                    if (canSave && [...selected].length <= 200) {
                        const current = candidate;
                        const short = !current.sentence && isShortExpression(selected);
                        eligibilityTimer = setTimeout(async () => {
                            const controller = new AbortController();
                            eligibilityRequest = controller;
                            try {
                                const data = await request(current.selection, controller.signal, dialog.dataset.eligibility);
                                if (candidate !== current || dialog.open) return;
                                current.saveable = data.saveable && (data.dictionary || short);
                                current.dictionary = data.dictionary;
                                renderSelectionButtons();
                            } catch (_) {
                                // Whole sentences remain translatable if the vocabulary lookup fails.
                            }
                        }, 140);
                    }
                }
            }
        }
        renderSelectionButtons();
    }

    function renderSelectionButtons() {
        if (trigger) trigger.hidden = !candidate?.saveable;
        if (translateTrigger) translateTrigger.hidden = !(candidate?.sentence || candidate?.saveable);
        placeBar();
    }

    // Keep the actions next to the selected text instead of a far corner of the page.
    const bar = (translateTrigger || trigger)?.parentElement;
    function placeBar() {
        if (!bar) return;
        const selection = window.getSelection();
        const rect = candidate && selection?.rangeCount ? selection.getRangeAt(0).getBoundingClientRect() : null;
        if (!rect || (!rect.width && !rect.height)) {
            bar.classList.remove('rdr-phrase-trigger--floating');
            return;
        }
        bar.classList.add('rdr-phrase-trigger--floating');
        const gap = 8;
        const margin = 12;
        const width = bar.offsetWidth;
        const height = bar.offsetHeight;
        // Touch browsers draw their own copy menu above a selection, so go below it there.
        const below = window.matchMedia('(pointer: coarse)').matches;
        let top = below ? rect.bottom + gap : rect.top - height - gap;
        if (top < margin) top = rect.bottom + gap;
        if (top + height > window.innerHeight - margin) top = Math.max(margin, rect.top - height - gap);
        const left = Math.min(Math.max(margin, rect.left + rect.width / 2 - width / 2),
            Math.max(margin, window.innerWidth - width - margin));
        bar.style.top = `${Math.round(top)}px`;
        bar.style.left = `${Math.round(left)}px`;
    }
    reader.addEventListener('scroll', placeBar, {passive: true});
    window.addEventListener('resize', placeBar);

    async function request(data, signal, endpoint = dialog.dataset.endpoint) {
        const response = await fetch(endpoint, {
            method: 'POST', signal,
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content,
            },
            body: JSON.stringify(data),
        });
        if (!response.ok) {
            const detail = await response.json().catch(() => null);
            const message = detail?.error === 'invalid_input' && detail.message
                ? detail.message
                : response.status === 409
                    ? 'Текст главы изменился. Обновите страницу и выделите фразу снова.'
                    : 'Не удалось получить данные. Попробуйте ещё раз.';
            throw new Error(message);
        }
        return response.json();
    }

    document.addEventListener('selectionchange', updateSelection);
    for (const button of [trigger, translateTrigger].filter(Boolean)) {
        button.addEventListener('pointerdown', event => {
            pressed = candidate;
            if (event.pointerType === 'mouse') event.preventDefault();
        });
        button.addEventListener('pointercancel', () => {
            pressed = null;
            updateSelection();
        });
        button.addEventListener('click', () => openPhrase(button === translateTrigger));
    }

    async function openPhrase(withTranslation) {
        const selection = pressed ?? candidate;
        pressed = null;
        if (!selection || !(selection.saveable || (withTranslation && selection.sentence))) return;
        opened = selection.saveable ? selection.selection : null;
        returnFocus = document.activeElement;
        const ticket = ++operation;
        fields.hidden = true;
        if (trigger) trigger.hidden = true;
        if (translateTrigger) translateTrigger.hidden = true;
        const selected = window.getSelection();
        const anchor = selected?.rangeCount ? selected.getRangeAt(0).getBoundingClientRect() : null;
        dialog.showModal();
        // The panel grows as the translation arrives; keep it beside the selection while it does.
        placeDialog = () => window.LLTAnchorReaderPanel?.(dialog, anchor?.width || anchor?.height ? anchor : null);
        placeDialog();
        status.textContent = withTranslation ? 'Переводим…' : 'Открываем фразу…';
        const phraseText = document.getElementById('reader-phrase-text');
        phraseText.textContent = selection.sentence?.text || '';
        translation.value = '';
        let readyToSave = false;
        try {
            const data = opened ? await request({...opened, include_cached_translation: true}) : null;
            if (ticket !== operation) return;
            phraseText.textContent = data?.english || selection.sentence?.text || '';
            readyToSave = Boolean(opened && data);
            const translated = data?.translation ? {translation: data.translation, origin: data.translation_origin}
                : withTranslation && selection.sentence ? await translate(selection.sentence) : null;
            if (ticket !== operation) return;
            const fitsField = translated && readyToSave && [...translated.translation].length <= 200;
            if (fitsField) translation.value = translated.translation;
            translation.placeholder = translation.value ? '' : 'Введите свой вариант';
            status.textContent = !translated ? (withTranslation ? 'Перевод этого выражения ещё не добавлен.' : '')
                : fitsField ? (translated.origin === 'openai' ? 'Машинный перевод' : '')
                    : withTranslation ? shown(translated) : '';
        } catch (error) {
            if (ticket === operation) status.textContent = error.message;
        } finally {
            if (ticket === operation && readyToSave) {
                fields.hidden = false;
                translation.focus();
                if (translation.value) translation.select();
            }
        }
    }
    form.addEventListener('submit', async event => {
        event.preventDefault();
        const value = translation.value.trim();
        if (!value || !opened || submit.disabled) return;
        submit.disabled = true;
        const ticket = operation;
        status.textContent = 'Сохраняем…';
        try {
            const data = await request({
                ...opened, translation: value, back: dialog.dataset.back, plan: dialog.dataset.plan === 'true',
            });
            if (ticket !== operation) return;
            dialog.close();
            announcePhrase(data.already_added ? 'Эта фраза уже в изучении' : 'Фраза добавлена в изучение',
                data.undo_receipt);
        } catch (error) {
            if (ticket === operation) status.textContent = error.message.startsWith('Выделите')
                ? error.message : 'Не удалось добавить. Попробуйте ещё раз';
        } finally {
            submit.disabled = false;
        }
    });
    dialog.querySelector('[data-phrase-close]').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => {
        operation++;
        opened = null;
        updateSelection();
        const focus = returnFocus && returnFocus !== trigger && returnFocus !== translateTrigger && reader.contains(returnFocus) ? returnFocus : reader;
        focus.focus({preventScroll: true});
    });
})();
