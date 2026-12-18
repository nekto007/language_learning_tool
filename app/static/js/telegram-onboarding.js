(() => {
    const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
    const blocks = () => [...document.querySelectorAll('[data-telegram-offer]')];
    let pending = null;
    let timer = null;
    let checking = false;

    async function request(url, body) {
        const response = await fetch(url, body === undefined ? {cache: 'no-store'} : {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf || ''},
            body: JSON.stringify(body),
        });
        if (!response.ok) throw new Error('telegram_request_failed');
        return response.json();
    }

    function show(block, type) {
        const status = block.querySelector('[data-telegram-status]');
        status.textContent = block.querySelector(`template[data-telegram-${type}]`).content.textContent;
        status.hidden = false;
    }

    async function checkStatus() {
        const current = pending;
        if (!current || checking || document.hidden || Date.now() >= current.deadline || current.remaining <= 0) return;
        clearTimeout(timer);
        checking = true;
        current.remaining -= 1;
        try {
            const status = await request(current.block.dataset.statusUrl);
            if (pending !== current || !status.linked) return;
            pending = null;
            for (const block of blocks()) {
                block.hidden = block !== current.block;
                block.setAttribute('data-telegram-linked', '');
                block.querySelector('[data-telegram-prompt]').hidden = true;
                block.querySelector('[data-telegram-open]').hidden = true;
                show(block, 'connected');
            }
            document.dispatchEvent(new CustomEvent('llt:telegram-linked', {detail: status}));
        } catch (_) {
            // A short network interruption can recover on the next bounded probe.
        } finally {
            checking = false;
            if (pending === current && current.remaining && !document.hidden) timer = setTimeout(checkStatus, 1500);
        }
    }

    function onReturn() {
        if (!pending || document.hidden || Date.now() >= pending.deadline) return;
        if (Date.now() - pending.lastReturn >= 5000) {
            pending.lastReturn = Date.now();
            pending.remaining = 5;
        }
        checkStatus();
    }

    async function connect(block, button, payload) {
        const handoff = window.open('about:blank', '_blank');
        if (handoff) handoff.opener = null;
        try {
            const result = await request(block.dataset.connectUrl, payload);
            const url = new URL(result.url);
            if (url.origin !== 'https://t.me') throw new Error('telegram_invalid_origin');
            if (handoff && !handoff.closed) handoff.location.replace(url.href);
            else {
                const link = block.querySelector('[data-telegram-open]');
                link.href = url.href;
                link.hidden = false;
            }
            clearTimeout(timer);
            pending = {block, deadline: Date.now() + result.expires_in_seconds * 1000, remaining: 5, lastReturn: 0};
            show(block, 'waiting');
            checkStatus();
        } catch (_) {
            handoff?.close();
            show(block, 'error');
        } finally {
            button.disabled = false;
        }
    }

    document.addEventListener('click', async event => {
        const button = event.target.closest('button');
        const block = button?.closest('[data-telegram-offer]');
        if (!block || button.disabled) return;
        const payload = {source: block.dataset.telegramOffer};
        if (block.dataset.lessonId) payload.lesson_id = Number(block.dataset.lessonId);
        if (button.hasAttribute('data-telegram-connect')) {
            button.disabled = true;
            await connect(block, button, payload);
        } else if (button.hasAttribute('data-telegram-dismiss')) {
            button.disabled = true;
            try {
                await request(block.dataset.dismissUrl, payload);
                for (const offer of blocks()) if (offer.dataset.telegramOffer !== 'settings') offer.hidden = true;
            } catch (_) {
                show(block, 'error');
            } finally {
                button.disabled = false;
            }
        }
    });
    document.addEventListener('visibilitychange', onReturn);
    window.addEventListener('focus', onReturn);
    window.addEventListener('pageshow', onReturn);

    const lesson = document.querySelector('template[data-telegram-lesson-offer]');
    if (!lesson) return;
    let lastPanel = null;
    let loadingOffer = false;
    const target = '#lesson-completion, .lesson-result, .lesson-shell__result, #dictation-results, #comprehension-results';
    const observer = new MutationObserver(offerAfterCompletion);

    async function offerAfterCompletion() {
        if (loadingOffer) return;
        const panel = [...document.querySelectorAll(target)].find(element => element.getClientRects().length);
        if (!panel || panel === lastPanel) {
            if (!panel) lastPanel = null;
            return;
        }
        lastPanel = panel;
        loadingOffer = true;
        const content = lesson.content.cloneNode(true);
        const block = content.querySelector('[data-telegram-offer]');
        const lessonId = lesson.dataset.telegramLessonOffer;
        try {
            const query = new URLSearchParams({source: 'lesson', lesson_id: lessonId});
            const status = await request(block.dataset.statusUrl + '?' + query);
            if (status.offer) {
                observer.disconnect();
                block.dataset.lessonId = lessonId;
                panel.append(content);
            }
        } catch (_) {
            // The optional offer must not interrupt the lesson result.
        } finally {
            loadingOffer = false;
        }
    }

    observer.observe(document.querySelector('main') || document.body, {
        subtree: true, childList: true, attributes: true, attributeFilter: ['hidden', 'style', 'class'],
    });
    offerAfterCompletion();
})();
