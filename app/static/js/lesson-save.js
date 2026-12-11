/* One retry for a lesson write when its retry policy permits it. */
(() => {
    'use strict';

    // A lost response (504 or a network failure) can hide a committed grade.
    // During a rollout, 502/503 come from an unavailable upstream. A worker
    // crash after commit can still produce these statuses despite graceful shutdown.
    const submissionRetry = {statuses: new Set([502, 503]), network: false};
    const snapshotRetry = {statuses: new Set([502, 503, 504]), network: true};
    const latestSnapshot = new Map();

    async function send(url, options, retryOn, isCurrent = () => true) {
        const headers = new Headers(options.headers);
        if (!headers.has('Accept')) headers.set('Accept', 'application/json');
        const init = {...options, headers};
        let response;
        let failure;

        try {
            response = await window.fetch(url, init);
            if (!retryOn.statuses.has(response.status)) return response;
        } catch (error) {
            // fetch reports a network failure as TypeError. Abort is intentional.
            if (!retryOn.network || !(error instanceof TypeError)) throw error;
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

    function request(url, options) {
        return send(url, options, submissionRetry);
    }

    async function snapshot(url, options) {
        const token = Symbol();
        latestSnapshot.set(url, token);
        const isCurrent = () => latestSnapshot.get(url) === token;
        try {
            return await send(url, options, snapshotRetry, isCurrent);
        } finally {
            if (isCurrent()) latestSnapshot.delete(url);
        }
    }

    window.LessonSave = {request, snapshot};
})();
