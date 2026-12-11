/* One retry for lesson writes interrupted by a network or gateway failure. */
(() => {
    'use strict';

    const retryStatuses = new Set([502, 503, 504]);
    const latestSnapshot = new Map();

    async function request(url, options, isCurrent = () => true) {
        const headers = new Headers(options.headers);
        if (!headers.has('Accept')) headers.set('Accept', 'application/json');
        const init = {...options, headers};
        let response;
        let failure;

        try {
            response = await window.fetch(url, init);
            if (!retryStatuses.has(response.status)) return response;
        } catch (error) {
            // fetch reports a network failure as TypeError. Abort is intentional.
            if (!(error instanceof TypeError)) throw error;
            failure = error;
        }

        if (isCurrent() && !init.signal?.aborted) {
            await new Promise(resolve => setTimeout(resolve, 3000));
            if (isCurrent() && !init.signal?.aborted) {
                const retryHeaders = new Headers(headers);
                retryHeaders.set('X-LLT-Lesson-Retry', '1');
                return window.fetch(url, {...init, headers: retryHeaders});
            }
        }
        if (failure) throw failure;
        return response;
    }

    async function snapshot(url, options) {
        const token = Symbol();
        latestSnapshot.set(url, token);
        const isCurrent = () => latestSnapshot.get(url) === token;
        try {
            return await request(url, options, isCurrent);
        } finally {
            if (isCurrent()) latestSnapshot.delete(url);
        }
    }

    window.LessonSave = {request, snapshot};
})();
