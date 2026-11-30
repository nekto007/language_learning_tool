/**
 * FlashcardSession - Shared flashcard engine
 * Extracted from study/cards.html
 *
 * Supports both AJAX card loading (study module) and
 * server-side pre-loaded cards (curriculum, book-courses).
 */
class FlashcardSession {
    constructor(config) {
        this.config = {
            cards: [],                      // Initial cards array (server-side)
            fetchCardsUrl: null,            // URL to fetch cards via AJAX (null = use inline cards)
            fetchCardsParams: {},           // Extra params for AJAX fetch
            gradeUrl: '/study/api/update-study-item',  // API to send rating
            gradePayload: null,             // Function(card, rating, sessionId, extraParams) => request body
            completeUrl: null,              // API for session completion (null = skip)
            completePayload: null,          // Function(sessionId) => request body
            onComplete: null,               // Callback(data) after completion
            markLessonCompleteUrl: null,    // API to mark lesson done
            sessionId: null,
            backUrl: '/',
            title: 'Карточки',
            showBookContext: false,
            showExamples: true,
            showTranslations: true,
            showAudio: true,
            onCompleteUrl: '/',
            onCompleteText: 'Продолжить',
            nothingToStudy: false,          // Show empty state
            limitReached: false,            // Show limit state
            dailyLimit: 20,
            newCardsToday: 0,
            deckId: null,
            extraStudy: false,
            lessonMode: false,
            ...config
        };

        // Default gradePayload if not provided
        if (!this.config.gradePayload) {
            this.config.gradePayload = (card, rating, sessionId, extraParams) => ({
                word_id: card.word_id,
                direction: card.direction,
                quality: rating,
                session_id: sessionId,
                is_new: card.is_new,
                deck_id: extraParams.deckId,
                extra_study: extraParams.extraStudy,
                lesson_mode: extraParams.lessonMode || false
            });
        }

        // Default completePayload if not provided
        if (!this.config.completePayload && this.config.completeUrl) {
            this.config.completePayload = (sessionId) => {
                const payload = { session_id: sessionId };
                const fp = this.config.fetchCardsParams || {};
                ['source', 'from', 'slot'].forEach((key) => {
                    if (fp[key] !== null && fp[key] !== undefined) {
                        payload[key] = fp[key];
                    }
                });
                return payload;
            };
        }

        // App state
        this.originalCards = [];
        this.cards = [];
        this.currentCardIndex = 0;
        this.sessionStartTime = Date.now();
        this.sessionStats = {
            total: 0,
            correct: 0,
            incorrect: 0,
            new_cards: 0,
            learning_cards: 0,
            review_cards: 0
        };
        this.hintTimeout = null;

        // Anti-repeat: track recently shown card IDs
        this.recentCardIds = [];
        this.RECENT_CARDS_LIMIT = 5;

        // Track if more cards are available (for extra study option)
        this.hasMoreNewCards = false;
        this.hasMoreReviewCards = false;

        // Session attempts tracking for requeue limit (max 3 shows per card)
        this.sessionAttempts = {};
        this.MAX_SESSION_ATTEMPTS = 3;

        // State configuration for display
        this.STATE_CONFIG = {
            'new': { label: 'НОВАЯ', class: 'bg-info', color: '#17a2b8' },
            'learning': { label: 'ИЗУЧЕНИЕ', class: 'bg-warning text-dark', color: '#ffc107' },
            'review': { label: 'ПОВТОР', class: 'bg-success', color: '#28a745' },
            'relearning': { label: 'ПЕРЕУЧИВАНИЕ', class: 'bg-danger', color: '#dc3545' }
        };

        // Fun completion messages
        this.completionMessages = [
            'Done',
            'Готово.',
            'Красава.',
            'Good job.',
            'Nice.',
            'Keep going.',
            'Едем дальше.',
            'Mission complete',
            'Brain gains',
            'Vocabulary +1. Легенда.',
            'Карточки? Разобрал(а).',
            'Ты держишь темп — это круто.',
            'Маленькая победа дня',
            'Твой английский растёт',
            'Flipped. Learned. Dominated.'
        ];

        // DOM elements (assigned in init)
        this.els = {};

        // Initialize
        this.init();
    }

    /**
     * Initialize: setup DOM references, load cards, bind events.
     */
    init() {
        this._cacheDom();
        const course = document.getElementById('flashcard-app')?.closest('[data-course-card-draft]');
        this.courseDraftKey = course ? `llt:course-cards:${course.dataset.courseCardDraft}` : null;
        this.courseResult = course?.querySelector('#confirmed-lesson-result');
        this._bindEvents();
        this._bindRetryModal();
        this.els.bookSaveRetry?.addEventListener('click', () => this._saveBookVocabulary());
        this._removeTapDelay();

        // If lesson already completed — skip loading the flashcard flow
        // entirely and show the celebration screen straight away using the
        // saved stats. The «Начать заново» button lets the user re-do the
        // lesson via a confirm-modal → retry=true reload.
        if (this.config.isCompleted && this.config.completedStats) {
            this._showCelebrationFromSavedStats(this.config.completedStats);
            const saved = this.config.completedStats;
            this._showCourseResult(saved.cards_studied, saved.correct, 0, true);
            return;
        }

        // If nothing to study, show message immediately
        if (this.config.nothingToStudy) {
            this.els.loadingSpinner.style.display = 'none';
            const progressSection = this.els.progressSection;
            if (progressSection) progressSection.style.display = 'none';
            const nothingEl = document.getElementById('nothing-to-study');
            if (nothingEl) nothingEl.style.display = 'block';
            return;
        }

        // Load cards
        this._loadCards();
    }

    /**
     * Bind the «Начать заново» modal — opens on retry button click and
     * navigates to ?retry=true on confirm. Only present when
     * `fc_retry_lesson_url` was supplied by the route.
     */
    _bindRetryModal() {
        const btn = document.getElementById('fc-retry-btn');
        const modal = document.getElementById('fc-retry-modal');
        if (!btn || !modal) return;
        const open = () => {
            modal.hidden = false;
            document.body.style.overflow = 'hidden';
            const confirmBtn = document.getElementById('fc-retry-confirm-btn');
            if (confirmBtn) confirmBtn.focus();
        };
        const close = () => {
            modal.hidden = true;
            document.body.style.overflow = '';
            btn.focus();
        };
        btn.addEventListener('click', open);
        const confirmBtn = document.getElementById('fc-retry-confirm-btn');
        if (confirmBtn) {
            confirmBtn.addEventListener('click', () => {
                const url = btn.dataset.retryUrl || this.config.retryLessonUrl;
                if (url) window.location.href = url;
            });
        }
        modal.querySelectorAll('[data-fc-retry-cancel]').forEach((el) => {
            el.addEventListener('click', close);
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && !modal.hidden) close();
        });
    }

    _showCourseResult(reviewed, correct, xp, saved = false) {
        const result = this.courseResult;
        if (!result || !window.LessonCompletion?.showReceipt) return;
        const app = document.getElementById('flashcard-app');
        result.querySelector('.lesson-result__actions').append(
            app.querySelector('[data-celebration-actions]')
        );
        const modal = app.querySelector('#fc-retry-modal');
        if (modal) result.append(modal);
        if (saved) {
            const title = result.querySelector('h2');
            title.textContent = title.dataset.savedTitle;
        }
        window.LessonCompletion.showReceipt(result, {
            version: 1,
            xp_awarded: xp,
            stats: {reviewed, correct},
        }, app);
    }

    /**
     * Replay the celebration screen for an already-completed lesson — no
     * cards re-played, just the same final numbers the learner saw last time.
     */
    _showCelebrationFromSavedStats(saved) {
        // Hide the in-progress UI bits.
        const loader = this.els.loadingSpinner;
        if (loader) loader.style.display = 'none';
        const progressSection = this.els.progressSection;
        if (progressSection) progressSection.style.display = 'none';
        if (this.els.endSessionBtn) this.els.endSessionBtn.style.display = 'none';
        // Hide the actual card faces (they live inside #flashcard-view
        // alongside #session-complete) — иначе обе стороны карты вылезут
        // сверху celebration-экрана. Сам #flashcard-view ОСТАВЛЯЕМ
        // видимым, потому что #session-complete лежит внутри него.
        const cardFront = document.getElementById('card-front');
        const cardBack = document.getElementById('card-back');
        if (cardFront) cardFront.style.display = 'none';
        if (cardBack) cardBack.style.display = 'none';
        if (this.els.flashcardView) this.els.flashcardView.style.display = 'block';

        const sessionComplete = document.getElementById('session-complete');
        if (sessionComplete) sessionComplete.style.display = 'flex';

        const titleEl = document.getElementById('celebration-title');
        if (titleEl) titleEl.textContent = 'Урок уже пройден';

        const studied = Math.max(0, Number(saved.cards_studied) || 0);
        const correct = Math.max(0, Number(saved.correct) || 0);
        const percentage = Math.max(0, Number(saved.accuracy) || 0);
        // Без анимации: на re-view не имеет смысла дёргать счётчики.
        const setText = (id, val) => {
            const el = document.getElementById(id);
            if (el) el.textContent = String(val);
        };
        setText('stats-words', studied);
        setText('stats-correct', correct);
        setText('stats-total', studied);
        setText('stats-score', Math.round(percentage));

        const ring = document.querySelector('.accuracy-progress');
        if (ring) {
            const circumference = 213.6;
            ring.style.strokeDashoffset = circumference - (percentage / 100) * circumference;
        }

        // XP/level — берём актуальные (мог вырасти от других уроков).
        setText('xp-earned-amount', 0);
        const xpBadge = document.querySelector('.xp-badge');
        if (xpBadge) xpBadge.style.display = 'none'; // на re-view не показываем «+0 XP»
        setText('current-level', saved.level || 1);

        const continueBtn = document.getElementById('fc-continue-btn');
        if (continueBtn) {
            continueBtn.href = this.config.onCompleteUrl;
            const span = continueBtn.querySelector('span');
            if (span) span.textContent = this.config.onCompleteText;
            else continueBtn.textContent = this.config.onCompleteText;
        }
    }

    /**
     * Cache DOM element references.
     */
    _cacheDom() {
        this.els = {
            flashcardView: document.getElementById('flashcard-view'),
            cardFront: document.getElementById('card-front'),
            cardBack: document.getElementById('card-back'),
            frontWord: document.getElementById('front-word'),
            backWord: document.getElementById('back-word'),
            frontAudioBtn: document.getElementById('front-audio-btn'),
            backAudioBtn: document.getElementById('back-audio-btn'),
            translationText: document.getElementById('translation-text'),
            examplesContainer: document.getElementById('examples-container'),
            exampleText: document.getElementById('example-text'),
            exampleTranslation: document.getElementById('example-translation'),
            hintText: document.getElementById('hint-text'),
            leechHint: document.getElementById('leech-hint'),
            leechHintText: document.getElementById('leech-hint-text'),
            cardCounter: document.getElementById('card-counter'),
            newCardsCounter: document.getElementById('new-cards-counter'),
            studiedCardsCounter: document.getElementById('studied-cards-counter'),
            reviewCardsCounter: document.getElementById('review-cards-counter'),
            progressFill: document.getElementById('progress-fill'),
            showAnswerBtn: document.getElementById('show-answer-btn'),
            loadingSpinner: document.getElementById('loading-spinner'),
            noCardsMessage: document.getElementById('no-cards-message'),
            dailyLimitMessage: document.getElementById('daily-limit-message'),
            sessionComplete: document.getElementById('session-complete'),
            bookSaveStatus: document.getElementById('book-vocabulary-save-status'),
            bookSaveRetry: document.getElementById('book-vocabulary-save-retry'),
            wordAudio: document.getElementById('word-audio'),
            endSessionBtn: document.getElementById('end-session-btn'),
            newCardsStats: document.getElementById('new-cards-stats'),
            reviewsStats: document.getElementById('reviews-stats'),
            stateBadge: document.getElementById('state-badge'),
            lapsesBadge: document.getElementById('lapses-badge'),
            recoveryBadge: document.getElementById('recovery-badge'),
            recoveryHint: document.getElementById('recovery-hint'),
            progressSection: document.querySelector('.cards-progress-section'),
            bookContext: document.getElementById('book-context'),
            bookContextText: document.getElementById('book-context-text'),
            unitTypeBadge: document.getElementById('unit-type-badge'),
            freqBandBadge: document.getElementById('freq-band-badge'),
            cardSourceBadge: document.getElementById('card-source-badge'),
            cardNote: document.getElementById('card-note'),
            cardNoteText: document.getElementById('card-note-text'),
            recoveryTools: document.getElementById('recovery-tools'),
            excludeWordBtn: document.getElementById('exclude-word-btn'),
            recoveryStatus: document.getElementById('recovery-status'),
        };
    }

    /**
     * Bind event listeners.
     */
    _bindEvents() {
        const self = this;

        // Show answer button
        if (this.els.showAnswerBtn) {
            this.els.showAnswerBtn.addEventListener('click', () => self.flipCard());
        }

        for (const button of [this.els.frontAudioBtn, this.els.backAudioBtn]) {
            if (button) button.addEventListener('click', () => this._playWordAudio(true));
        }
        document.addEventListener('visibilitychange', () => {
            if (document.hidden && this.els.wordAudio) this.els.wordAudio.pause();
        });
        window.addEventListener('pagehide', () => {
            if (this.els.wordAudio) this.els.wordAudio.pause();
        });

        if (this.els.excludeWordBtn) {
            this.els.excludeWordBtn.addEventListener('click', () => self.excludeCurrentWord());
        }

        // Rating buttons
        document.querySelectorAll('.rating-btn').forEach(button => {
            button.addEventListener('click', function() {
                const rating = parseInt(this.getAttribute('data-rating'));
                self.rateCard(rating);
            });
        });

        // End session button
        if (this.els.endSessionBtn) {
            this.els.endSessionBtn.addEventListener('click', () => {
                if (self._rateInFlight) return;
                if (confirm('Вы уверены, что хотите завершить сессию?')) {
                    try {
                        self.completeSession();
                    } catch (e) {
                        console.error('Error in complete session:', e);
                        window.location.href = self.config.backUrl;
                    }
                }
            });
        }

        // Keyboard shortcuts
        document.addEventListener('keydown', (e) => self._handleKeydown(e));
    }

    /**
     * Remove 300ms tap delay on touch devices.
     */
    _removeTapDelay() {
        // Modern browsers handle this via touch-action: manipulation or viewport meta,
        // but we ensure click handlers are responsive
        document.addEventListener('touchstart', function() {}, { passive: true });
    }

    /**
     * Handle keyboard shortcuts.
     */
    _handleKeydown(e) {
        if (e.target && ['INPUT', 'TEXTAREA'].includes(e.target.tagName)) {
            return;
        }
        const { cardBack, cardFront } = this.els;

        // Rating shortcuts when card back is visible
        if (cardBack && cardBack.style.display === 'flex') {
            if (e.key === '1') {
                e.preventDefault();
                this.rateCard(1);
            } else if (e.key === '2') {
                e.preventDefault();
                this.rateCard(2);
            } else if (e.key === '3') {
                e.preventDefault();
                this.rateCard(3);
            }
        }
        // Show answer when front card is visible and spacebar is pressed
        else if (cardFront && cardFront.style.display === 'flex' && e.code === 'Space') {
            e.preventDefault();
            this.flipCard();
        }
        // Ctrl+Shift+X for emergency exit
        else if (e.ctrlKey && e.shiftKey && e.key === 'X') {
            window.location.href = this.config.backUrl;
        }
    }

    /**
     * Load cards - either from AJAX or from inline config.
     */
    async _loadCards() {
        try {
            if (this.config.fetchCardsUrl) {
                this.originalCards = await this.fetchCards();
            } else {
                // Use pre-loaded cards from config
                this.originalCards = (this.config.cards || []).filter(
                    card => card.translation && card.translation.trim() !== ''
                );
            }

            // Check if a message was already shown during fetch
            if (this._noCardsMessageShown) {
                return;
            }

            if (!this.originalCards || this.originalCards.length === 0) {
                this._showNoCardsMessage();
                return;
            }

            const draft = this._loadCourseDraft();
            this.cards = draft?.cards || this.createAlternatingCards(this.originalCards);

            if (!this.cards || this.cards.length === 0) {
                this._showNoCardsMessage();
                return;
            }

            // Normalize: accept both 'state' and 'status' field names
            for (const card of this.cards) {
                if (!card.state && card.status) {
                    card.state = card.status;
                }
                if (!card.state) {
                    card.state = 'new';
                }
            }

            // Count cards by state
            let newCount = 0;
            let learningCount = 0;
            let reviewCount = 0;

            for (const card of this.cards) {
                if (card.state === 'new') {
                    newCount++;
                } else if (card.state === 'learning' || card.state === 'relearning') {
                    learningCount++;
                } else if (card.state === 'review') {
                    reviewCount++;
                }
            }

            this.sessionStats.new_cards = newCount;
            this.sessionStats.learning_cards = learningCount;
            this.sessionStats.review_cards = reviewCount;

            // Update counters
            if (this.els.newCardsCounter) {
                this.els.newCardsCounter.textContent = `Новых: ${newCount}`;
            }
            if (this.els.studiedCardsCounter) {
                this.els.studiedCardsCounter.textContent = `В изучении: ${learningCount}`;
            }
            if (this.els.reviewCardsCounter) {
                this.els.reviewCardsCounter.textContent = `На повтор: ${reviewCount}`;
            }

            // Update UI
            this.els.loadingSpinner.style.display = 'none';
            this.els.flashcardView.style.display = 'block';

            if (draft) {
                Object.assign(this.sessionStats, draft.stats);
                this.sessionAttempts = draft.attempts;
                this.currentCardIndex = draft.index;
                this._recountRemaining(draft.index);
                if (draft.index === this.cards.length) {
                    // All grades were acknowledged before reload. The visible
                    // end button can retry saving the result without grading.
                    this.els.cardFront.style.display = 'none';
                    this.els.cardBack.style.display = 'none';
                    this.els.progressFill.style.width = '100%';
                    return;
                }
            }
            this.showCard(draft?.index || 0);
            if (draft?.revealed) this.flipCard();
        } catch (error) {
            console.error('Error during initialization:', error);
            this.els.loadingSpinner.style.display = 'none';
            if (this.els.noCardsMessage) {
                this.els.noCardsMessage.style.display = 'block';
            }
        }
    }

    /**
     * Fetch cards from API (AJAX mode).
     */
    async fetchCards() {
        try {
            let url = this.config.fetchCardsUrl;
            const params = new URLSearchParams();

            // Add extra params from config
            const fp = this.config.fetchCardsParams || {};
            for (const [key, value] of Object.entries(fp)) {
                if (value !== null && value !== undefined) {
                    params.append(key, value);
                }
            }

            // Anti-repeat: exclude recently shown card IDs
            if (this.recentCardIds.length > 0) {
                params.append('exclude_card_ids', this.recentCardIds.join(','));
            }

            const qs = params.toString();
            if (qs) {
                url += (url.includes('?') ? '&' : '?') + qs;
            }

            const response = await fetch(url, {
                credentials: 'same-origin',
                headers: { 'Accept': 'application/json' },
            });

            // Auth/session loss: a 302 -> login serves HTML with ok=true, so
            // response.ok alone isn't enough. Detect 401/403 and non-JSON
            // bodies and surface a reload prompt instead of the misleading
            // empty-cards screen.
            const contentType = response.headers.get('content-type') || '';
            if (response.status === 401 || response.status === 403 || !contentType.includes('application/json')) {
                console.warn('fetchCards: non-JSON / unauthorized response', response.status, contentType);
                this._showSessionExpiredMessage();
                this._noCardsMessageShown = true;
                return [];
            }

            if (!response.ok) {
                throw new Error('Failed to fetch cards');
            }

            const data = await response.json();

            // Check for daily limit reached
            if (data.status === 'daily_limit_reached') {
                this._showDailyLimitMessage(data.stats);
                this._noCardsMessageShown = true;
                return [];
            }

            if (data.status === 'success' && (!data.items || data.items.length === 0)) {
                const remainingNewCards = (data.stats.new_cards_limit || 0) - (data.stats.new_cards_today || 0);
                const remainingReviews = (data.stats.reviews_limit || 0) - (data.stats.reviews_today || 0);

                if (remainingNewCards > 0 || remainingReviews > 0) {
                    this._showNoCardsInSourceMessage(data.stats);
                } else {
                    this._showNoCardsMessage();
                }
                this._noCardsMessageShown = true;
                return [];
            }

            // Store has_more flags for extra study option
            if (data.stats) {
                this.hasMoreNewCards = data.stats.has_more_new || false;
                this.hasMoreReviewCards = data.stats.has_more_reviews || false;
            }

            // Filter cards with valid translations
            return (data.items || []).filter(card => card.translation && card.translation.trim() !== '');
        } catch (error) {
            console.error('Error fetching cards:', error);
            this._showNoCardsMessage();
            this._noCardsMessageShown = true;
            return [];
        }
    }

    /**
     * Process cards: maintain priority order and spread out same-word cards.
     */
    createAlternatingCards(originalCards) {
        if (!originalCards || originalCards.length === 0) {
            return [];
        }

        const relearning = [];
        const learning = [];
        const review = [];
        const newCards = [];

        for (const card of originalCards) {
            if (card.state === 'relearning') {
                relearning.push(card);
            } else if (card.state === 'learning') {
                learning.push(card);
            } else if (card.is_new) {
                newCards.push(card);
            } else {
                review.push(card);
            }
        }

        return [
            ...this.spreadSameWordCards(this._shuffleArray(relearning)),
            ...this.spreadSameWordCards(this._shuffleArray(learning)),
            ...this.spreadSameWordCards(this._shuffleArray(review)),
            ...this.spreadSameWordCards(this._shuffleArray(newCards))
        ];
    }

    /**
     * Fisher-Yates shuffle.
     */
    _shuffleArray(arr) {
        const result = [...arr];
        for (let i = result.length - 1; i > 0; i--) {
            const j = Math.floor(Math.random() * (i + 1));
            [result[i], result[j]] = [result[j], result[i]];
        }
        return result;
    }

    /**
     * Spread out cards of the same word so they don't appear consecutively.
     */
    spreadSameWordCards(cards) {
        if (cards.length <= 2) return cards;

        const byWord = {};
        for (const card of cards) {
            if (!byWord[card.word_id]) byWord[card.word_id] = [];
            byWord[card.word_id].push(card);
        }

        const wordIds = Object.keys(byWord);
        if (wordIds.length === cards.length) return cards;

        const result = [];
        let hasMore = true;
        let round = 0;
        const shuffledWordIds = this._shuffleArray(wordIds);

        while (hasMore) {
            hasMore = false;
            for (const wordId of shuffledWordIds) {
                if (byWord[wordId].length > round) {
                    result.push(byWord[wordId][round]);
                    if (byWord[wordId].length > round + 1) {
                        hasMore = true;
                    }
                }
            }
            round++;
        }

        return result;
    }

    /**
     * Display a card at the given index.
     */
    _recountRemaining(startIndex = this.currentCardIndex + 1) {
        // Recount remaining cards ahead in the queue by state (Anki-style)
        let newCount = 0, learningCount = 0, reviewCount = 0;
        for (let i = startIndex; i < this.cards.length; i++) {
            const s = this.cards[i].state;
            if (s === 'new') newCount++;
            else if (s === 'learning' || s === 'relearning') learningCount++;
            else if (s === 'review') reviewCount++;
        }
        this.sessionStats.new_cards = newCount;
        this.sessionStats.learning_cards = learningCount;
        this.sessionStats.review_cards = reviewCount;
        if (this.els.newCardsCounter) {
            this.els.newCardsCounter.textContent = `Новых: ${newCount}`;
        }
        if (this.els.studiedCardsCounter) {
            this.els.studiedCardsCounter.textContent = `В изучении: ${learningCount}`;
        }
        if (this.els.reviewCardsCounter) {
            this.els.reviewCardsCounter.textContent = `На повтор: ${reviewCount}`;
        }
    }

    _courseCardKey(card) {
        return JSON.stringify([card.word_id || null, card.direction, card.front, card.back]);
    }

    _loadCourseDraft() {
        if (!this.courseDraftKey) return null;
        try {
            const url = new URL(window.location.href);
            if (url.searchParams.get('card_resume') !== '1') return null;
            const draft = JSON.parse(sessionStorage.getItem(this.courseDraftKey));
            const originals = new Map(this.originalCards.map(card => [this._courseCardKey(card), card]));
            const signature = JSON.stringify([...originals.keys()].sort());
            if (draft?.signature !== signature || !Array.isArray(draft.queue)
                || !Number.isInteger(draft.index) || draft.index < 0 || draft.index > draft.queue.length
                || draft.queue.some(item => !originals.has(item.key))) return null;
            return {
                ...draft,
                cards: draft.queue.map(item => ({
                    ...originals.get(item.key),
                    ...item.requeue,
                })),
            };
        } catch (_) {
            return null;
        }
    }

    _saveCourseDraft(index, revealed = false) {
        if (!this.courseDraftKey) return;
        try {
            const signature = JSON.stringify([...new Set(this.originalCards.map(card => this._courseCardKey(card)))].sort());
            const queue = this.cards.map(card => ({
                key: this._courseCardKey(card),
                requeue: card.isRequeue ? {
                    isRequeue: true, state: card.state, step_index: card.step_index,
                    lapses: card.lapses, difficulty_score: card.difficulty_score, is_recovery: card.is_recovery,
                } : undefined,
            }));
            const {total, correct, incorrect} = this.sessionStats;
            sessionStorage.setItem(this.courseDraftKey, JSON.stringify({
                signature, queue, index, revealed, stats: {total, correct, incorrect},
                attempts: this.sessionAttempts,
            }));
            const url = new URL(window.location.href);
            if (url.searchParams.get('card_resume') !== '1') {
                url.searchParams.set('card_resume', '1');
                window.history.replaceState(window.history.state, '', url);
            }
        } catch (_) {
            // Browser storage may be disabled. The card lesson still works.
        }
    }

    _clearCourseDraft() {
        if (!this.courseDraftKey) return;
        try {
            sessionStorage.removeItem(this.courseDraftKey);
            const url = new URL(window.location.href);
            url.searchParams.delete('card_resume');
            url.searchParams.delete('retry');
            window.history.replaceState(window.history.state, '', url);
        } catch (_) {
            // The accepted server result still takes precedence on reload.
        }
    }

    showCard(index) {
        if (!this.cards || this.cards.length === 0) {
            this._showNoCardsMessage();
            return;
        }

        this._saveCourseDraft(index);
        if (index >= this.cards.length) {
            if (this.els.cardFront) this.els.cardFront.style.display = 'none';
            if (this.els.cardBack) this.els.cardBack.style.display = 'none';
            if (this.els.showAnswerBtn) this.els.showAnswerBtn.style.display = 'none';
            this.completeSession();
            return;
        }

        const card = this.cards[index];
        this.currentCardIndex = index;

        // Update state badge
        this._updateStateDisplay(card);

        // Update progress
        const progress = ((index + 1) / this.cards.length) * 100;
        if (this.els.progressFill) {
            this.els.progressFill.style.width = `${progress}%`;
        }
        if (this.els.cardCounter) {
            this.els.cardCounter.textContent = `Карточка ${index + 1} из ${this.cards.length}`;
        }

        // Reset card state
        if (this.els.cardFront) this.els.cardFront.style.display = 'flex';
        if (this.els.cardBack) this.els.cardBack.style.display = 'none';
        if (this.els.showAnswerBtn) this.els.showAnswerBtn.style.display = 'block';
        if (this.els.hintText) this.els.hintText.classList.remove('visible');

        // Clear previous hint timeout
        if (this.hintTimeout) {
            clearTimeout(this.hintTimeout);
        }

        if (this.els.frontAudioBtn) this.els.frontAudioBtn.hidden = true;
        if (this.els.backAudioBtn) this.els.backAudioBtn.hidden = true;

        // Unit type badge (WORD / PHRASE / PATTERN)
        if (this.els.unitTypeBadge) {
            const unitType = card.unit_type;
            if (unitType) {
                this.els.unitTypeBadge.textContent = unitType.toUpperCase();
                this.els.unitTypeBadge.className = 'fc-unit-type fc-unit-type--' + unitType;
                this.els.unitTypeBadge.style.display = '';
            } else {
                this.els.unitTypeBadge.style.display = 'none';
            }
        }

        // Frequency band badge
        if (this.els.freqBandBadge) {
            const freqLabels = { 1: 'Топ 1000', 2: 'Топ 3000', 3: 'Редкое' };
            const band = card.frequency_band;
            if (band && freqLabels[band]) {
                this.els.freqBandBadge.textContent = freqLabels[band];
                this.els.freqBandBadge.className = 'freq-badge freq-badge--' + band;
                this.els.freqBandBadge.style.display = '';
            } else {
                this.els.freqBandBadge.style.display = 'none';
            }
        }

        // Source badge
        if (this.els.cardSourceBadge) {
            const sourceLabels = {
                'lesson_vocab': '📖 Урок',
                'book_reading': '📚 Книга',
                'custom_list': '✏️ Список',
                'manual': '✋ Вручную',
            };
            const src = card.source;
            if (src && sourceLabels[src]) {
                this.els.cardSourceBadge.textContent = sourceLabels[src];
                this.els.cardSourceBadge.className = 'card-source-badge card-source-badge--' + src.replace('_', '-');
                this.els.cardSourceBadge.style.display = '';
            } else {
                this.els.cardSourceBadge.style.display = 'none';
            }
        }

        // Usage note on back
        if (this.els.cardNote) {
            if (card.note) {
                this.els.cardNote.style.display = '';
                if (this.els.cardNoteText) this.els.cardNoteText.textContent = card.note;
            } else {
                this.els.cardNote.style.display = 'none';
            }
        }

        if (this.els.recoveryTools) {
            this.els.recoveryTools.style.display = card.is_recovery ? 'block' : 'none';
            if (this.els.recoveryStatus) this.els.recoveryStatus.textContent = '';
        }

        // Set card content
        if (this.els.frontWord) this.els.frontWord.textContent = card.word;
        if (this.els.backWord) this.els.backWord.textContent = card.word;
        if (this.els.translationText) this.els.translationText.textContent = card.translation;

        // Hint
        const hint = this.formatHint(card.translation);
        if (this.els.hintText) {
            this.els.hintText.textContent = hint;
            this.els.hintText.style.display = hint ? '' : 'none';
        }

        // Leech hint
        if (this.els.leechHint) {
            if (card.is_leech && card.leech_hint) {
                this.els.leechHint.style.display = 'block';
                if (this.els.leechHintText) this.els.leechHintText.textContent = card.leech_hint;
            } else {
                this.els.leechHint.style.display = 'none';
                if (this.els.leechHintText) this.els.leechHintText.textContent = '';
            }
        }

        // Book context (for book-course cards)
        if (this.config.showBookContext && this.els.bookContext) {
            if (card.book_context) {
                this.els.bookContext.style.display = 'block';
                if (this.els.bookContextText) this.els.bookContextText.textContent = card.book_context;
            } else {
                this.els.bookContext.style.display = 'none';
            }
        }

        this._setCardAudio(card);

        // Show hint after 7 seconds
        if (hint) {
            this.hintTimeout = setTimeout(() => {
                if (this.els.hintText) this.els.hintText.classList.add('visible');
            }, 7000);
        }

        // Examples
        const example = (this.config.showExamples || card.is_recovery) ? this._extractExampleParts(card) : null;
        if (example && (example.en || example.ru)) {
            if (this.els.exampleText) this.els.exampleText.textContent = example.en;
            if (this.els.exampleTranslation) this.els.exampleTranslation.textContent = example.ru;
            if (this.els.examplesContainer) this.els.examplesContainer.style.display = 'block';
        } else {
            if (this.els.examplesContainer) this.els.examplesContainer.style.display = 'none';
        }
    }

    /**
     * Flip card to reveal the answer side.
     */
    flipCard() {
        this._saveCourseDraft(this.currentCardIndex, true);
        if (this.els.cardFront) this.els.cardFront.style.display = 'none';
        if (this.els.cardBack) this.els.cardBack.style.display = 'flex';

        // Clear hint timeout
        if (this.hintTimeout) {
            clearTimeout(this.hintTimeout);
            this.hintTimeout = null;
        }

        const card = this.cards[this.currentCardIndex];
        if (card && (card.direction === 'rus-eng' || this.audioBlocked)) {
            this._playWordAudio();
        }
    }

    _setCardAudio(card) {
        const { wordAudio, frontAudioBtn, backAudioBtn } = this.els;
        const url = typeof card.audio_url === 'string' && card.audio_url.trim();
        const enabled = Boolean(this.config.showAudio && url && wordAudio);
        this.audioBlocked = false;
        if (frontAudioBtn) frontAudioBtn.hidden = !enabled || card.direction !== 'eng-rus';
        if (backAudioBtn) backAudioBtn.hidden = !enabled;
        if (!wordAudio) return;
        wordAudio.pause();
        if (!enabled) {
            wordAudio.removeAttribute('src');
            return;
        }
        wordAudio.src = url;
        if (card.direction === 'eng-rus') this._playWordAudio();
    }

    _playWordAudio(restart = false) {
        const player = this.els.wordAudio;
        if (!player || !player.getAttribute('src') || document.hidden) return;
        const card = this.cards[this.currentCardIndex];
        const attempt = (this.audioAttempt || 0) + 1;
        this.audioAttempt = attempt;
        this.audioBlocked = false;
        if (restart) player.currentTime = 0;
        player.play().catch(error => {
            if (this.audioAttempt === attempt && this.cards[this.currentCardIndex] === card && error.name === 'NotAllowedError') {
                // A tap on «Показать ответ» can unlock the first recording.
                this.audioBlocked = true;
            }
        });
    }

    _csrfHeaders() {
        const csrfMeta = document.querySelector('meta[name="csrf-token"]');
        const csrfToken = csrfMeta && csrfMeta.content;
        return {
            'Content-Type': 'application/json',
            ...(csrfToken && { 'X-CSRFToken': csrfToken }),
        };
    }

    /**
     * Tell the user a word was put to rest, and for how long.
     * Without this the card simply stops appearing for up to 90 days.
     */
    _showRestNotice(word, restingUntilIso) {
        let notice = document.getElementById('fc-rest-notice');
        if (!notice) {
            notice = document.createElement('div');
            notice.id = 'fc-rest-notice';
            notice.className = 'fc-rest-notice';
            notice.setAttribute('role', 'status');
            document.body.appendChild(notice);
        }

        const iso = String(restingUntilIso).split('-');
        const shown = iso.length === 3 ? `${iso[2]}.${iso[1]}` : restingUntilIso;

        notice.textContent = '';
        const text = document.createElement('span');
        text.textContent = `«${word}» отдыхает до ${shown} — вернётся само`;
        notice.appendChild(text);

        const link = document.createElement('a');
        link.href = '/study/difficult-words';
        link.textContent = 'Трудные слова';
        link.className = 'fc-rest-notice__link';
        notice.appendChild(link);

        notice.classList.add('fc-rest-notice--visible');
        clearTimeout(this._restNoticeTimeout);
        this._restNoticeTimeout = setTimeout(() => {
            notice.classList.remove('fc-rest-notice--visible');
        }, 7000);
    }

    async excludeCurrentWord() {
        const card = this.cards[this.currentCardIndex];
        if (!card || !card.is_recovery) return;
        if (this._rateInFlight) return;
        if (!window.confirm('Убрать это слово из повторений?')) return;

        const button = this.els.excludeWordBtn;
        if (button) button.disabled = true;
        this._rateInFlight = true;
        try {
            const response = await fetch('/study/api/exclude-word', {
                method: 'POST',
                credentials: 'same-origin',
                headers: this._csrfHeaders(),
                body: JSON.stringify({ word_id: card.word_id }),
            });
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error(data.message || 'exclude failed');

            // Both directions of the word leave the queue, so a sibling placed before the
            // current card shifts the remaining cards down by one each.
            const removedBefore = this.cards
                .slice(0, this.currentCardIndex)
                .filter(item => item.word_id === card.word_id).length;
            const nextIndex = this.currentCardIndex - removedBefore;
            this.cards = this.cards.filter(item => item.word_id !== card.word_id);
            this._recountRemaining();
            this.showCard(nextIndex);
        } catch (error) {
            console.error('Failed to exclude word from SRS:', error);
            if (this.els.recoveryStatus) this.els.recoveryStatus.textContent = 'Не удалось убрать слово';
        } finally {
            this._rateInFlight = false;
            if (button) button.disabled = false;
        }
    }

    /**
     * Generate hint text from word.
     */
    formatHint(word) {
        if (!word || word.length === 0) return '';

        let targetWord = word;
        if (word.includes(',')) {
            targetWord = word.split(',')[0].trim();
        }

        if (targetWord.length <= 2) {
            return '';
        }

        const firstChar = targetWord.charAt(0).toLowerCase();
        const underscores = '_'.repeat(Math.min(targetWord.length - 1, 8));
        const letterCount = targetWord.length;

        // Russian declension for "буква"
        let letterForm = 'букв';
        const lastDigit = letterCount % 10;

        if (letterCount % 100 >= 11 && letterCount % 100 <= 19) {
            letterForm = 'букв';
        } else if (lastDigit === 1) {
            letterForm = 'буква';
        } else if (lastDigit >= 2 && lastDigit <= 4) {
            letterForm = 'буквы';
        }

        return `Подсказка: ${firstChar}${underscores} (${letterCount} ${letterForm})`;
    }

    /**
     * Rate a card and move to the next.
     */
    async rateCard(rating) {
        if (this._rateInFlight) return;
        if (!this.cards || this.currentCardIndex >= this.cards.length) {
            console.error('Cannot rate card - invalid card index');
            return;
        }
        this._rateInFlight = true;

        const csrfMeta = document.querySelector('meta[name="csrf-token"]');
        const csrfToken = csrfMeta && csrfMeta.content;
        const card = this.cards[this.currentCardIndex];

        // Track session attempts
        const cardKey = `${card.word_id}_${card.direction}`;
        this.sessionAttempts[cardKey] = (this.sessionAttempts[cardKey] || 0) + 1;

        if (!this.config.gradeUrl || !card.word_id) {
            if (rating >= 3) {
                this.sessionStats.correct++;
            } else {
                this.sessionStats.incorrect++;
            }
            this.sessionStats.total++;
            this._recountRemaining();
            this.showCard(this.currentCardIndex + 1);
            this._rateInFlight = false;
            return;
        }

        try {
            const extraParams = {
                deckId: this.config.deckId,
                extraStudy: this.config.extraStudy,
                lessonMode: this.config.lessonMode
            };
            const body = this.config.gradePayload(card, rating, this.config.sessionId, extraParams);

            const response = await fetch(this.config.gradeUrl, {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    ...(csrfToken && { 'X-CSRFToken': csrfToken }),
                },
                body: JSON.stringify(body),
            });

            const contentType = response.headers.get('content-type');

            if (!contentType || !contentType.includes('application/json')) {
                const text = await response.text();
                console.error('Server error:', response.status, 'Content-Type:', contentType, 'Body:', text.substring(0, 500));
                if (this.config.lessonMode) {
                    // In lesson mode, session expiry should not block progress — navigate back cleanly
                    window.location.href = this.config.backUrl;
                } else {
                    alert('Сессия истекла. Перезагрузите страницу.');
                    window.location.reload();
                }
                return;
            }

            const data = await response.json();

            if (!response.ok) {
                console.error('Server error:', response.status, 'Content-Type:', contentType, 'Body:', data);

                if (response.status === 429 && data.error === 'daily_limit_exceeded') {
                    // In lesson mode the backend should never return 429, but if it does, continue silently
                    if (!this.config.lessonMode) {
                        alert('Дневной лимит новых карточек достигнут. Эта карточка не засчитана.');
                    }
                    this.showCard(this.currentCardIndex + 1);
                    return;
                }

                if (response.status === 400 || response.status === 401 || response.status === 403) {
                    if (this.config.lessonMode) {
                        window.location.href = this.config.backUrl;
                    } else {
                        alert('Сессия истекла. Перезагрузите страницу.');
                        window.location.reload();
                    }
                    return;
                }

                alert(data.message || 'Произошла ошибка. Попробуйте ещё раз.');
                return;
            }

            // Anti-repeat: track card_id
            if (data.card_id) {
                this.recentCardIds.push(data.card_id);
                while (this.recentCardIds.length > this.RECENT_CARDS_LIMIT) {
                    this.recentCardIds.shift();
                }
            }

            // Check daily limit exceeded
            if (!data.success && data.error === 'daily_limit_exceeded') {
                if (!this.config.lessonMode) {
                    alert('Дневной лимит новых карточек достигнут. Эта карточка не засчитана.');
                }
                this.showCard(this.currentCardIndex + 1);
                return;
            }

            // Handle buried cards
            if (data.is_buried) {
                console.log(`Card ${data.card_id} buried after ${this.MAX_SESSION_ATTEMPTS} attempts`);
            }
            // A multi-day rest makes the word vanish for up to 90 days; say so
            // instead of letting it disappear without explanation.
            if (data.resting_until) {
                this._showRestNotice(card.word, data.resting_until);
            }

            // Handle requeue
            let shouldRequeue = false;
            let requeuePosition = null;

            if (data.requeue_position !== null && data.requeue_position !== undefined && !data.is_buried) {
                if (this.sessionAttempts[cardKey] < this.MAX_SESSION_ATTEMPTS) {
                    shouldRequeue = true;
                    requeuePosition = data.requeue_position;
                }
            }

            if (shouldRequeue && requeuePosition !== null) {
                const oldState = card.state;
                const newState = data.state || card.state;

                const cardCopy = {
                    ...card,
                    isRequeue: true,
                    state: newState,
                    step_index: data.step_index !== undefined ? data.step_index : card.step_index,
                    lapses: data.lapses !== undefined ? data.lapses : card.lapses,
                    difficulty_score: data.difficulty_score !== undefined ? data.difficulty_score : card.difficulty_score,
                    is_recovery: data.is_recovery !== undefined ? data.is_recovery : card.is_recovery,
                };
                const insertAt = Math.min(this.currentCardIndex + requeuePosition, this.cards.length);
                this.cards.splice(insertAt, 0, cardCopy);
                console.log(`Card requeued at position +${requeuePosition}, state: ${newState} (session attempt ${this.sessionAttempts[cardKey]})`);

                // Update counters for state transitions
                if (oldState === 'new' && (newState === 'learning' || newState === 'relearning')) {
                    this.sessionStats.learning_cards++;
                    if (this.els.studiedCardsCounter) {
                        this.els.studiedCardsCounter.textContent = `В изучении: ${this.sessionStats.learning_cards}`;
                    }
                } else if (oldState === 'review' && newState === 'relearning') {
                    this.sessionStats.learning_cards++;
                    if (this.els.studiedCardsCounter) {
                        this.els.studiedCardsCounter.textContent = `В изучении: ${this.sessionStats.learning_cards}`;
                    }
                }
            }

            // Update session stats
            this.sessionStats.total++;

            // Recount remaining cards in queue (like Anki)
            this._recountRemaining();

            // Move to next card
            this.showCard(this.currentCardIndex + 1);

        } catch (error) {
            console.error('Error rating card:', error);
            alert('Не удалось сохранить оценку. Попробуйте ещё раз.');
        } finally {
            this._rateInFlight = false;
        }
    }

    /**
     * Complete the study session.
     */
    async completeSession() {
        if (this.els.wordAudio) this.els.wordAudio.pause();
        // If no completeUrl, show celebration with local stats
        if (!this.config.completeUrl) {
            this._showCelebration({
                words_studied: this.sessionStats.total,
                correct: this.sessionStats.total - this.sessionStats.incorrect,
                percentage: this.sessionStats.total > 0
                    ? Math.round(((this.sessionStats.total - this.sessionStats.incorrect) / this.sessionStats.total) * 100)
                    : 0
            }, 0, 1, 0, 0);

            // Mark lesson complete if URL provided
            if (this.config.markLessonCompleteUrl) {
                if (this.els.bookSaveStatus) {
                    await this._saveBookVocabulary();
                } else {
                    this._markLessonComplete();
                }
            }

            // Callback
            if (this.config.onComplete) {
                this.config.onComplete({
                    stats: this.sessionStats
                });
            }
            return;
        }

        try {
            const csrfMeta = document.querySelector('meta[name="csrf-token"]');
            const csrfToken = csrfMeta && csrfMeta.content;

            const body = this.config.completePayload
                ? this.config.completePayload(this.config.sessionId, this.sessionStats)
                : { session_id: this.config.sessionId };

            const response = await fetch(this.config.completeUrl, {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Accept': 'application/json',
                    'Content-Type': 'application/json',
                    ...(csrfToken && { 'X-CSRFToken': csrfToken })
                },
                body: JSON.stringify(body),
            });

            // A 302 -> login serves HTML with ok=true, so guard on content-type
            // before parsing. On non-JSON / non-OK responses don't abandon the
            // finished session — surface a retryable error.
            const contentType = response.headers.get('content-type') || '';
            if (!response.ok || !contentType.includes('application/json')) {
                console.warn('completeSession: non-JSON / error response', response.status, contentType);
                alert('Не удалось завершить сессию. Попробуйте ещё раз.');
                return;
            }

            const data = await response.json();

            if (!data.success) {
                console.warn('completeSession: server reported failure', data);
                alert((data && data.message) || 'Не удалось завершить сессию. Попробуйте ещё раз.');
                return;
            }

            if (data.success) {
                this._clearCourseDraft();
                const stats = data.stats || {};
                const inDailyPlan = !!(data.daily_plan_ctx && data.daily_plan_ctx.is_daily_plan);

                // UI-009: the celebration screen becoming visible also wakes the
                // MutationObserver in _flashcard_session.html, which asks
                // /api/daily-plan/next-slot for the same answer we already have
                // inline. Its fetch resolved ~200ms later and could hard-redirect
                // over freshly drawn CTAs. Claim the container BEFORE revealing
                // the screen so the observer stands down.
                if (inDailyPlan) {
                    const claimed = document.querySelector('[data-celebration-actions]');
                    if (claimed) {
                        claimed.setAttribute('data-plan-cta-source', 'inline');
                    }
                }

                this._showCelebration(
                    stats,
                    data.xp_earned || 0,
                    data.level || 1,
                    data.total_xp || 0,
                    data.streak || 0
                );

                // Show extra study button if more cards available (and we're
                // not in a daily-plan session — there the UI is locked to the
                // plan flow, "extra study" would derail it).
                if ((this.hasMoreNewCards || this.hasMoreReviewCards) && !inDailyPlan) {
                    const extraLink = document.getElementById('session-extra-study-link');
                    if (extraLink) {
                        extraLink.style.display = 'inline-flex';
                    }
                }

                // Refresh completion CTAs from the server-recomputed plan
                // context.  Covers the day-secured edge case: if finishing
                // this session closed the day, redirect to the dashboard
                // with the secured banner.
                if (inDailyPlan) {
                    const dp = data.daily_plan_ctx;
                    if (dp.day_secured && !dp.next_slot_url) {
                        try { if (window.linearPlanContext && typeof window.linearPlanContext.clear === 'function') window.linearPlanContext.clear(); } catch (e) {}
                        window.location.href = (dp.dashboard_url || '/dashboard') + '?day_secured=1';
                        return;
                    }
                    const actions = document.querySelector('[data-celebration-actions]');
                    if (actions) {
                        actions.setAttribute('data-completion-mode', 'plan');
                        let nextBtn = actions.querySelector('[data-plan-cta="next-slot"]');
                        if (!nextBtn && dp.next_slot_url) {
                            // _lesson_completion_actions.html only renders this
                            // anchor when a next slot was known at PAGE RENDER.
                            // Finishing the session can reveal one that wasn't —
                            // and the claim above already stood the observer's
                            // synthesis fallback down, so build it here or the
                            // learner is left with «На дашборд» alone.
                            nextBtn = document.createElement('a');
                            nextBtn.className = 'lsn-btn lsn-btn--primary lsn-btn--plan-equal';
                            nextBtn.setAttribute('data-plan-cta', 'next-slot');
                            const dict = window.I18N || {};
                            nextBtn.textContent = dict.plan_next_slot || 'Следующий слот плана';
                            actions.appendChild(nextBtn);
                        }
                        if (nextBtn && dp.next_slot_url) {
                            nextBtn.setAttribute('href', dp.next_slot_url);
                        }
                        const dashBtn = actions.querySelector('[data-plan-cta="dashboard"]');
                        if (dashBtn && dp.dashboard_url) {
                            dashBtn.setAttribute('href', dp.dashboard_url);
                        }
                    }
                }

                if (data.lesson_completed) {
                    this._showCourseResult(stats.words_studied, stats.correct, data.xp_earned);
                }

                // Mark lesson complete if URL provided
                if (this.config.markLessonCompleteUrl) {
                    this._markLessonComplete();
                }

                // Callback
                if (this.config.onComplete) {
                    this.config.onComplete(data);
                }
            }
        } catch (error) {
            // Don't blind-redirect away from a finished session on a transient
            // network/parse error — that abandons the user's completed work.
            // Warn and let them retry the «Завершить» action.
            console.warn('Error completing session:', error);
            alert('Не удалось завершить сессию. Попробуйте ещё раз.');
        }
    }

    /**
     * Mark lesson as complete via API.
     */
    async _markLessonComplete(signal) {
        try {
            const csrfMeta = document.querySelector('meta[name="csrf-token"]');
            const csrfToken = csrfMeta && csrfMeta.content;

            return await fetch(this.config.markLessonCompleteUrl, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    ...(csrfToken && { 'X-CSRFToken': csrfToken })
                },
                body: JSON.stringify({}),
                signal,
            });
        } catch (error) {
            console.error('Error marking lesson complete:', error);
        }
    }

    async _saveBookVocabulary() {
        if (this._bookSaveInFlight || this._bookSaveConfirmed) return;
        const { bookSaveStatus: status, bookSaveRetry: retry, sessionComplete } = this.els;
        const actions = sessionComplete.querySelector('[data-celebration-actions]');
        const focusWasOnRetry = document.activeElement === retry;
        this._bookSaveInFlight = true;
        status.textContent = 'Сохраняем урок…';
        if (focusWasOnRetry) status.focus();
        retry.hidden = true;

        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 12000);
        try {
            const response = await this._markLessonComplete(controller.signal);
            if (!response?.ok || response.redirected || (await response.json()).success !== true) {
                throw new Error('Lesson completion not confirmed');
            }
            this._bookSaveConfirmed = true;
            status.textContent = 'Урок сохранён.';
            actions.hidden = false;
        } catch {
            status.textContent = 'Не удалось сохранить урок. Ответы карточек уже записаны.';
            retry.hidden = false;
            if (focusWasOnRetry && document.activeElement === status) retry.focus();
        } finally {
            clearTimeout(timer);
            this._bookSaveInFlight = false;
        }
    }

    /**
     * Show celebration/completion screen.
     */
    _showCelebration(stats, xpEarned, level, totalXp, streak) {
        // Hide progress bar and cards
        if (this.els.progressSection) this.els.progressSection.style.display = 'none';
        if (this.els.cardFront) this.els.cardFront.style.display = 'none';
        if (this.els.cardBack) this.els.cardBack.style.display = 'none';
        if (this.els.noCardsMessage) this.els.noCardsMessage.style.display = 'none';
        if (this.els.dailyLimitMessage) this.els.dailyLimitMessage.style.display = 'none';
        const noCardsInSource = document.getElementById('no-cards-in-source-message');
        if (noCardsInSource) noCardsInSource.style.display = 'none';

        // Show completion screen
        if (this.els.flashcardView) this.els.flashcardView.style.display = 'block';
        if (this.els.sessionComplete) this.els.sessionComplete.style.display = 'flex';

        // Set random completion message
        const titleEl = document.getElementById('celebration-title');
        if (titleEl) {
            titleEl.textContent = this.config.planSrs ? 'Итог повторения' : this._getRandomCompletionMessage();
            if (this.config.planSrs) titleEl.focus({ preventScroll: true });
        }

        // Get stats values
        const wordsStudied = stats.words_studied || 0;
        const correct = stats.correct || 0;
        const percentage = stats.percentage || 0;

        const ratings = document.getElementById('srs-round-ratings');
        if (ratings && stats.ratings) {
            for (const count of ratings.querySelectorAll('[data-count]')) {
                count.textContent = stats.ratings[count.dataset.count];
            }
            ratings.hidden = false;
        }

        // Animate stats
        this.animateValue('stats-words', 0, wordsStudied, 800);
        this.animateValue('stats-correct', 0, correct, 800);
        this.animateValue('stats-total', 0, wordsStudied, 800);
        this.animateValue('stats-score', 0, percentage, 1000);
        this.animateValue('xp-earned-amount', 0, xpEarned, 1200);

        // Hide the header "Завершить" button on the completion screen —
        // it’s for early termination mid-session, not for a finished session.
        if (this.els.endSessionBtn) {
            this.els.endSessionBtn.style.display = 'none';
        }

        // Animate accuracy ring
        setTimeout(() => {
            const accuracyRing = document.querySelector('.accuracy-progress');
            if (accuracyRing) {
                const circumference = 213.6;
                const offset = circumference - (percentage / 100) * circumference;
                accuracyRing.style.strokeDashoffset = offset;
            }
        }, 300);

        // Update level
        const levelEl = document.getElementById('current-level');
        if (levelEl) levelEl.textContent = level;
        const totalXpEl = document.getElementById('total-xp');
        if (totalXpEl) totalXpEl.textContent = totalXp;

        // Show streak status
        if (streak > 0) {
            const streakEl = document.getElementById('streak-status');
            const streakDaysEl = document.getElementById('streak-days');
            if (streakEl && streakDaysEl) {
                streakDaysEl.textContent = streak;
                streakEl.style.display = 'flex';
            }
        }

        // Update action buttons
        const continueBtn = document.getElementById('fc-continue-btn');
        if (continueBtn) {
            continueBtn.href = this.config.onCompleteUrl;
            // Ставим текст только в <span> — иначе разметка с SVG-стрелкой
            // полностью затиралась бы textContent'ом.
            const span = continueBtn.querySelector('span');
            if (span) {
                span.textContent = this.config.onCompleteText;
            } else {
                continueBtn.textContent = this.config.onCompleteText;
            }
        }

        // Launch confetti
        this.launchConfetti();
    }

    /**
     * Confetti animation.
     */
    launchConfetti() {
        // Respect the OS "reduce motion" setting — a canvas RAF burst isn't
        // covered by the global CSS @media guard (audit E-093).
        if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
            return;
        }
        const canvas = document.getElementById('confetti-canvas');
        if (!canvas) return;

        const ctx = canvas.getContext('2d');
        canvas.width = canvas.offsetWidth;
        canvas.height = canvas.offsetHeight;

        const particles = [];
        const colors = ['#10b981', '#f59e0b', '#3b82f6', '#ec4899', '#8b5cf6', '#06b6d4'];

        for (let i = 0; i < 80; i++) {
            particles.push({
                x: canvas.width / 2,
                y: canvas.height / 2,
                vx: (Math.random() - 0.5) * 15,
                vy: (Math.random() - 0.5) * 15 - 5,
                color: colors[Math.floor(Math.random() * colors.length)],
                size: Math.random() * 8 + 4,
                rotation: Math.random() * 360,
                rotationSpeed: (Math.random() - 0.5) * 10,
                gravity: 0.2,
                friction: 0.99,
                opacity: 1
            });
        }

        function animate() {
            ctx.clearRect(0, 0, canvas.width, canvas.height);

            let activeParticles = 0;
            particles.forEach(p => {
                if (p.opacity <= 0) return;
                activeParticles++;

                p.vy += p.gravity;
                p.vx *= p.friction;
                p.vy *= p.friction;
                p.x += p.vx;
                p.y += p.vy;
                p.rotation += p.rotationSpeed;

                if (p.y > canvas.height * 0.8) {
                    p.opacity -= 0.02;
                }

                ctx.save();
                ctx.translate(p.x, p.y);
                ctx.rotate(p.rotation * Math.PI / 180);
                ctx.globalAlpha = p.opacity;
                ctx.fillStyle = p.color;
                ctx.fillRect(-p.size / 2, -p.size / 2, p.size, p.size * 0.6);
                ctx.restore();
            });

            if (activeParticles > 0) {
                requestAnimationFrame(animate);
            } else {
                ctx.clearRect(0, 0, canvas.width, canvas.height);
            }
        }

        animate();
    }

    /**
     * Animate number counting.
     */
    animateValue(elementId, start, end, duration) {
        const el = document.getElementById(elementId);
        if (!el) return;

        if (this.config.planSrs || (this.els.bookSaveStatus
            && window.matchMedia('(prefers-reduced-motion: reduce)').matches)) {
            el.textContent = end;
            return;
        }
        const range = end - start;
        const startTime = performance.now();

        function update(currentTime) {
            const elapsed = currentTime - startTime;
            const progress = Math.min(elapsed / duration, 1);
            const easeOut = 1 - Math.pow(1 - progress, 3);
            const current = Math.round(start + range * easeOut);
            el.textContent = current;

            if (progress < 1) {
                requestAnimationFrame(update);
            }
        }

        requestAnimationFrame(update);
    }

    // ========================================
    // Private helper methods
    // ========================================

    _getRandomCompletionMessage() {
        return this.completionMessages[Math.floor(Math.random() * this.completionMessages.length)];
    }

    _updateStateDisplay(card) {
        const state = card.state || 'new';
        const lapses = card.lapses || 0;

        if (this.els.stateBadge) {
            const config = this.STATE_CONFIG[state] || this.STATE_CONFIG['new'];
            this.els.stateBadge.textContent = config.label;
            this.els.stateBadge.className = 'badge ' + config.class;
        }

        if (this.els.lapsesBadge) {
            if (lapses > 0) {
                this.els.lapsesBadge.textContent = `Провалов: ${lapses}`;
                this.els.lapsesBadge.style.display = 'inline-block';
            } else {
                this.els.lapsesBadge.style.display = 'none';
            }
        }

        if (this.els.recoveryBadge) {
            this.els.recoveryBadge.style.display = card.is_recovery ? 'inline-block' : 'none';
        }
        if (this.els.recoveryHint) {
            this.els.recoveryHint.style.display = card.is_recovery ? 'block' : 'none';
        }
    }

    _extractExampleParts(card) {
        const en = typeof card.example_en === 'string' ? card.example_en.trim() : '';
        const ru = typeof card.example_ru === 'string' ? card.example_ru.trim() : '';
        if (en || ru) return { en, ru };

        const examples = card.examples;
        if (typeof examples !== 'string' || !examples.trim()) return { en: '', ru: '' };

        const withNewlines = examples.replace(/<br\s*\/?>/gi, '\n');
        const cleanedExamples = withNewlines.replace(/<[^>]*>/g, '');

        const lines = cleanedExamples.split('\n').filter(line => line.trim() !== '');

        if (lines.length >= 2) {
            return { en: lines[0].trim(), ru: lines[1].trim() };
        }

        // Older course cards join the English and Russian fields with a pipe.
        const separator = cleanedExamples.indexOf('|');
        if (separator >= 0 && /[А-Яа-яЁё]/.test(cleanedExamples.slice(separator + 1))) {
            return { en: cleanedExamples.slice(0, separator).trim(), ru: cleanedExamples.slice(separator + 1).trim() };
        }

        // Split an unmarked legacy pair only where the next language starts.
        const firstLetter = cleanedExamples.match(/[A-Za-zА-Яа-яЁё]/);
        const russianFirst = firstLetter && /[А-Яа-яЁё]/.test(firstLetter[0]);
        const boundary = russianFirst
            ? /([.!?;])\s*(?=[A-Za-z])/.exec(cleanedExamples)
            : /([.!?;])\s*(?=[А-Яа-яЁё])/.exec(cleanedExamples);
        if (boundary) {
            const end = boundary.index + (boundary[1] === ';' ? 0 : 1);
            const first = cleanedExamples.slice(0, end).trim();
            const second = cleanedExamples.slice(boundary.index + boundary[0].length).trim();
            return russianFirst ? { en: second, ru: first } : { en: first, ru: second };
        }

        return { en: cleanedExamples.trim(), ru: '' };
    }

    _showNoCardsMessage() {
        if (this.els.loadingSpinner) this.els.loadingSpinner.style.display = 'none';
        if (this.els.flashcardView) this.els.flashcardView.style.display = 'block';
        if (this.els.noCardsMessage) this.els.noCardsMessage.style.display = 'block';
    }

    /**
     * Session/auth was lost while loading cards (e.g. a 302 -> login served
     * HTML). Show a reload prompt instead of the misleading empty-cards
     * screen so the learner can re-authenticate and continue.
     */
    _showSessionExpiredMessage() {
        if (this.els.loadingSpinner) this.els.loadingSpinner.style.display = 'none';
        if (this.els.flashcardView) this.els.flashcardView.style.display = 'block';
        if (this.els.noCardsMessage) this.els.noCardsMessage.style.display = 'block';
        alert('Сессия истекла. Перезагрузите страницу.');
    }

    _showDailyLimitMessage(stats) {
        if (this.els.loadingSpinner) this.els.loadingSpinner.style.display = 'none';
        if (this.els.flashcardView) this.els.flashcardView.style.display = 'block';
        if (this.els.cardFront) this.els.cardFront.style.display = 'none';
        if (this.els.cardBack) this.els.cardBack.style.display = 'none';
        if (this.els.noCardsMessage) this.els.noCardsMessage.style.display = 'none';
        if (this.els.sessionComplete) this.els.sessionComplete.style.display = 'none';

        if (this.els.newCardsStats) {
            this.els.newCardsStats.textContent = `${stats.new_cards_today} / ${stats.new_cards_limit}`;
        }
        if (this.els.reviewsStats) {
            this.els.reviewsStats.textContent = `${stats.reviews_today} / ${stats.reviews_limit}`;
        }

        if (this.els.dailyLimitMessage) this.els.dailyLimitMessage.style.display = 'block';
    }

    _showNoCardsInSourceMessage(stats) {
        if (this.els.loadingSpinner) this.els.loadingSpinner.style.display = 'none';
        if (this.els.cardFront) this.els.cardFront.style.display = 'none';
        if (this.els.cardBack) this.els.cardBack.style.display = 'none';
        if (this.els.noCardsMessage) this.els.noCardsMessage.style.display = 'none';
        if (this.els.sessionComplete) this.els.sessionComplete.style.display = 'none';
        if (this.els.dailyLimitMessage) this.els.dailyLimitMessage.style.display = 'none';

        if (this.els.progressSection) this.els.progressSection.style.display = 'none';
        if (this.els.flashcardView) this.els.flashcardView.style.display = 'block';

        const noCardsInSourceMessage = document.getElementById('no-cards-in-source-message');
        if (!noCardsInSourceMessage) return;

        const title = document.getElementById('no-cards-title');
        if (title) {
            title.textContent = this._getRandomCompletionMessage();
        }

        const sessionNewCount = document.getElementById('session-new-count');
        const sessionReviewCount = document.getElementById('session-review-count');

        if (sessionNewCount) sessionNewCount.textContent = stats.new_cards_today || 0;
        if (sessionReviewCount) sessionReviewCount.textContent = stats.reviews_today || 0;

        noCardsInSourceMessage.style.display = 'block';
    }
}
