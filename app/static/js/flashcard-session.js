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
            title: (globalThis.window?.I18N?.flashcard_session_flashcards || "Карточки"),
            showBookContext: false,
            showExamples: true,
            showTranslations: true,
            showAudio: true,
            onCompleteUrl: '/',
            onCompleteText: (globalThis.window?.I18N?.flashcard_session_continue || "Продолжить"),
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
                phrase_id: card.phrase_id,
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
        this.courseGrades = {};

        // Anti-repeat: track recently shown card IDs
        this.recentCardIds = [];
        this.RECENT_CARDS_LIMIT = 5;

        // Track if more cards are available (for extra study option)
        this.hasMoreNewCards = false;
        this.hasMoreReviewCards = false;

        // Session attempts tracking for requeue limit (max 3 shows per card)
        this.sessionAttempts = {};
        this.MAX_SESSION_ATTEMPTS = 3;

        this.STATE_LABELS = {
            new: (globalThis.window?.I18N?.flashcard_session_the_new_word || "Новое слово"), learning: (globalThis.window?.I18N?.flashcard_session_in_the_study || "В изучении"), review: (globalThis.window?.I18N?.flashcard_session_on_the_repeat || "На повторении"),
            relearning: (globalThis.window?.I18N?.flashcard_session_repeated_study || "Повторное изучение"), recovery: (globalThis.window?.I18N?.flashcard_session_additional_fixation || "Дополнительное закрепление"),
            resting: (globalThis.window?.I18N?.flashcard_session_temporarily_delayed || "Временно отложено"), mastered: (globalThis.window?.I18N?.flashcard_session_conquered || "Освоено"), excluded: (globalThis.window?.I18N?.flashcard_session_excluded_from_repetitions || "Исключено из повторений"),
        };

        // Fun completion messages
        this.completionMessages = [
            'Done',
            (globalThis.window?.I18N?.flashcard_session_ready_to || "Готово."),
            (globalThis.window?.I18N?.flashcard_session_and_beautiful || "Красава."),
            'Good job.',
            'Nice.',
            'Keep going.',
            (globalThis.window?.I18N?.flashcard_session_let_s_go_further || "Едем дальше."),
            'Mission complete',
            'Brain gains',
            (globalThis.window?.I18N?.flashcard_session_vocabulary_1_legend || "Vocabulary +1. Легенда."),
            (globalThis.window?.I18N?.flashcard_session_the_card_a || "Карточки? Разобрал(а)."),
            (globalThis.window?.I18N?.flashcard_session_you_keep_the_pace_it_s || "Ты держишь темп — это круто."),
            (globalThis.window?.I18N?.flashcard_session_the_small_victory_of_the_day || "Маленькая победа дня"),
            (globalThis.window?.I18N?.flashcard_session_your_english_is_growing || "Твой английский растёт"),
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
        this.browserDraftKey = this.courseDraftKey || (this.config.trackedRound
            ? `llt:study-cards:${this.config.sessionId}` : null);
        this.cardResult = document.getElementById(course ? 'confirmed-lesson-result' : 'srs-confirmed-result');
        this._bindEvents();
        this._bindRetryModal();
        this.els.bookSaveRetry?.addEventListener('click', () => this._saveBookVocabulary());
        this._removeTapDelay();

        if (this.config.isCompleted && this.config.completedStats) {
            const saved = this.config.completedStats;
            this._showCardResult({
                stats: {ratings: saved.ratings, percentage: saved.accuracy},
                xp_earned: saved.xp_awarded,
                xp_breakdown: saved.xp_breakdown,
                schedule_updated: saved.schedule_updated,
                both_directions: saved.both_directions,
                next_lesson: saved.next_lesson,
            }, {saved: true});
            return;
        }

        if (this.config.savedRound) {
            this._showCardResult(this.config.savedRound, {saved: true});
            return;
        }

        // If nothing to study, show message immediately
        if (this.config.nothingToStudy && !(this.config.trackedRound && this._readRoundDraft())) {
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

    _showCardResult(receipt, {saved = false, partial = false} = {}) {
        const result = this.cardResult;
        if (!result) return;
        const app = document.getElementById('flashcard-app');
        const course = this.config.lessonMode;
        const ratings = receipt.stats?.ratings;
        const title = result.querySelector('h2');
        title.textContent = partial ? (globalThis.window?.I18N?.flashcard_session_progress_saved || "Прогресс сохранён") : course
            ? (saved && !ratings ? (globalThis.window?.I18N?.flashcard_session_the_lesson_has_passed || "Урок уже пройден") : (globalThis.window?.I18N?.flashcard_session_lesson_complete || "Урок завершён!")) : (globalThis.window?.I18N?.flashcard_session_results_of_repeat || "Итог повторения");
        result.querySelector('[data-card-praise]').hidden = partial || !course || !ratings;
        result.querySelector('[data-card-fox]').hidden = partial;
        result.querySelector('[data-card-description]').textContent = partial
            ? (((globalThis.window?.I18N?.flashcard_session_passed_of_mandatory_cards_you_can || "Пройдено: {directions} из {required_directions} обязательных карточек. Можно продолжить с того же места.")).replace(/\{(\w+)\}/g, (_, name) => ({directions: ratings.directions, required_directions: receipt.required_directions})[name] ?? _))
            : course && ratings ? this._courseResultDescription(ratings.words, receipt.both_directions)
            : course ? (globalThis.window?.I18N?.flashcard_session_the_result_of_the_previous_passage || "Результат предыдущего прохождения.") : (globalThis.window?.I18N?.flashcard_session_your_repeat_ratings_are_retained || "Ваши оценки за повторение сохранены.");

        if (partial) result.querySelector('[data-card-directions-label]').textContent = (globalThis.window?.I18N?.flashcard_session_the_card_is_evaluated || "Карточек оценено");
        this._showRatingSummary(result.querySelector('[data-card-metrics]'), ratings);
        this._showRatingSummary(result.querySelector('[data-card-answers]'), ratings);
        const score = result.querySelector('[data-card-score]');
        const percentage = receipt.stats?.percentage;
        if (!partial && score && Number.isFinite(percentage)) {
            score.hidden = false;
            score.querySelector('.lesson-result__ring').style.setProperty('--known-ratio', `${percentage}%`);
            score.querySelector('[data-card-score-value]').textContent = `${Math.trunc(percentage)}%`;
            score.querySelector('[data-card-score-ratio]').textContent = ratings
                ? (((globalThis.window?.I18N?.flashcard_session_of || "{first_known} из {directions}")).replace(/\{(\w+)\}/g, (_, name) => ({first_known: ratings.first_known, directions: ratings.directions})[name] ?? _)) : '';
            score.querySelector('[data-card-score-label]').textContent = ratings
                ? (globalThis.window?.I18N?.flashcard_session_certainly_from_the_first_time || "Уверенно с первого раза") : (globalThis.window?.I18N?.flashcard_session_conserved_results || "Сохранённый результат");
            score.querySelector('[data-card-score-source]').hidden = !ratings;
        }

        result.querySelector('[data-card-schedule]').hidden = receipt.schedule_updated !== true;
        this._showXpBreakdown(result.querySelector('[data-card-xp-breakdown]'), receipt.xp_breakdown);
        this._setCardResultActions(receipt, partial);

        const modal = app.querySelector('#fc-retry-modal');
        if (modal) result.append(modal);
        const feedback = result.querySelector('.lesson-result__feedback');
        if (feedback) feedback.hidden = partial;
        window.LessonCompletion.showReceipt(result, {version: 1, xp_awarded: receipt.xp_earned}, app);
    }

    _pluralMessage(key, count, fallback) {
        const locale = globalThis.document?.documentElement?.lang || 'ru';
        const form = new Intl.PluralRules(locale).select(count);
        const messages = globalThis.window?.I18N?.[key] || fallback;
        const number = locale === 'ru' ? count : new Intl.NumberFormat(locale).format(count);
        return (messages[form] || messages.other).replace('{count}', () => number);
    }

    _courseResultDescription(words, bothDirections) {
        return bothDirections
            ? this._pluralMessage('cards_both_directions', words, {
                one: 'Вы потренировали {count} слово в обоих направлениях.',
                few: 'Вы потренировали {count} слова в обоих направлениях.',
                other: 'Вы потренировали {count} слов в обоих направлениях.',
            })
            : this._pluralMessage('cards_words_practised', words, {
                one: 'Вы потренировали {count} слово.',
                few: 'Вы потренировали {count} слова.',
                other: 'Вы потренировали {count} слов.',
            });
    }

    _setCardResultActions(receipt, partial) {
        const course = this.config.lessonMode;
        const plan = receipt.daily_plan_ctx ?? this.config.resultPlan;
        const next = receipt.next_lesson;
        const dashboard = {
            href: (plan?.dashboard_url || this.config.resultDashboard) + (!partial && plan?.day_secured ? '?day_secured=1' : ''),
            label: (globalThis.window?.I18N?.back_to_daily_plan || "К плану дня"),
            plan: true,
        };
        const module = {href: this.config.backUrl, label: (globalThis.window?.I18N?.flashcard_session_the_list_of_lessons || "К списку уроков")};
        let destination = {href: this.config.onCompleteUrl, label: this.config.onCompleteText};
        const planCourse = course && plan?.is_daily_plan;
        let back = course ? (planCourse ? dashboard : module) : null;
        if (partial) {
            destination = {href: window.location.href, label: (globalThis.window?.I18N?.flashcard_session_continuing_the_cards || "Продолжить карточки")};
        } else if (planCourse) {
            destination = plan.next_slot_url
                ? {href: plan.next_slot_url, label: (globalThis.window?.I18N?.flashcard_session_continue_the_plan || "Дальше по плану"), title: plan.next_slot_title, planned: true} : dashboard;
        } else if (course) {
            destination = next?.href
                ? {href: next.href, label: (globalThis.window?.I18N?.flashcard_session_the_next_lesson || "Следующий урок →"),
                    title: next.title, number: next.number}
                : module;
        } else if (this.config.planSrs) {
            const secured = receipt.xp_breakdown?.perfect_day > 0;
            destination = {href: this.config.backUrl + (secured ? '?day_secured=1' : ''), label: (globalThis.window?.I18N?.back_to_daily_plan || "К плану дня")};
        } else if (this.config.onCompleteUrl !== this.config.backUrl) {
            back = {href: this.config.backUrl, label: globalThis.window?.I18N?.flashcard_session_back_to_decks || 'К списку колод'};
        }
        window.LessonCompletion.setActions(this.cardResult, destination, back, {allowRetry: !partial});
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
            hintToggle: document.getElementById('hint-toggle'),
            frontDirection: document.getElementById('front-direction'),
            backDirection: document.getElementById('back-direction'),
            frontInstruction: document.getElementById('front-instruction'),
            gradedCount: document.getElementById('fc-graded-count'),
            courseCoverage: document.getElementById('fc-course-coverage'),
            gradeHelp: document.getElementById('fc-grade-help'),
            gradeHelpToggle: document.getElementById('fc-grade-help-toggle'),
            answerVariants: document.getElementById('fc-answer-variants'),
            source: document.getElementById('card-source-badge'),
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
            backStateBadge: document.getElementById('back-state-badge'),
            progressSection: document.querySelector('.cards-progress-section'),
            bookContext: document.getElementById('book-context'),
            bookContextText: document.getElementById('book-context-text'),
            freqBandBadge: document.getElementById('freq-band-badge'),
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

        this.els.hintToggle?.addEventListener('click', () => this._revealHint());
        this.els.gradeHelpToggle?.addEventListener('click', () => this._setRatingHelp(this.els.gradeHelp.hidden));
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
                if (self._rateInFlight || self.pendingGrade) return;
                if (!self.sessionStats.total) {
                    window.location.href = self.config.backUrl;
                    return;
                }
                if (self.currentCardIndex >= self.cards.length || confirm((globalThis.window?.I18N?.flashcard_session_finish_the_current_passage_only_the || "Завершить текущий проход? Учитываются только сохранённые оценки."))) {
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
        if (e.target?.closest?.('dialog[open]') || (e.target && ['INPUT', 'TEXTAREA'].includes(e.target.tagName))) {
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
        else if (cardFront && cardFront.style.display === 'flex' && e.code === 'Space'
            && !e.target?.closest?.('button, a, summary')) {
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
            if (this.config.planSrsCompleted) {
                this._showPlanSrsEmpty({plan_srs_state: 'completed'});
                return;
            }
            if (this.config.fetchCardsUrl) {
                const saved = this._readRoundDraft();
                this.originalCards = saved?.originalCards || await this.fetchCards();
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
                if (this.config.planSrs) {
                    await this._resolveEmptyPlanSrs();
                } else {
                    this._showNoCardsMessage();
                }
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

            // Update UI
            this.els.loadingSpinner.style.display = 'none';
            this.els.flashcardView.style.display = 'block';

            if (draft) {
                Object.assign(this.sessionStats, draft.stats);
                this.sessionAttempts = draft.attempts;
                this.pendingGrade = draft.pendingGrade;
                this.courseGrades = draft.grades || Object.fromEntries(
                    draft.queue.slice(0, Math.min(draft.index, draft.stats.total)).map(item => [item.key, null])
                );
                this.currentCardIndex = draft.index;
                this._updateQueueProgress(draft.index);
                if (draft.index === this.cards.length) {
                    // All grades were acknowledged before reload. The visible
                    // end button can retry saving the result without grading.
                    this.els.cardFront.style.display = 'none';
                    this.els.cardBack.style.display = 'none';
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

            if (this.config.trackedRound) params.set('web_card_session', this.config.sessionId);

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
                if (this.config.planSrs) return [];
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
            const identity = card.phrase_id ? 'phrase:' + card.phrase_id : card.word_id;
            if (!byWord[identity]) byWord[identity] = [];
            byWord[identity].push(card);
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
    _updateQueueProgress(startIndex) {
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
            this.els.newCardsCounter.textContent = (((globalThis.window?.I18N?.flashcard_session_number_of_new || "Новых: {newCount}")).replace("{newCount}", () => newCount));
        }
        if (this.els.studiedCardsCounter) {
            this.els.studiedCardsCounter.textContent = (((globalThis.window?.I18N?.flashcard_session_in_study || "В изучении: {learningCount}")).replace("{learningCount}", () => learningCount));
        }
        if (this.els.reviewCardsCounter) this.els.reviewCardsCounter.textContent = (((globalThis.window?.I18N?.flashcard_session_the_number || "На повтор: {reviewCount}")).replace("{reviewCount}", () => reviewCount));
        const rated = this.sessionStats.total;
        const remaining = this.cards.length - startIndex;
        const course = Boolean(this.courseDraftKey);
        const covered = Object.keys(this.courseGrades).length;
        const required = course ? new Set(this.originalCards.map(card => this._courseCardKey(card))).size : 0;
        if (this.els.cardCounter) this.els.cardCounter.textContent = (((globalThis.window?.I18N?.flashcard_session_the_remaining || "Осталось: {value1}")).replace("{value1}", () => course ? required - covered : remaining));
        if (this.els.gradedCount) this.els.gradedCount.textContent = (((globalThis.window?.I18N?.flashcard_session_approached_by || "Оценено: {rated}")).replace("{rated}", () => rated));
        const total = course ? required : rated + remaining;
        if (this.els.progressFill) {
            const percent = total ? (course ? covered : rated) / total * 100 : 0;
            this.els.progressFill.style.width = `${percent}%`;
            this.els.progressFill.parentElement?.setAttribute('aria-valuenow', Math.round(percent));
        }
        if (this.els.courseCoverage && course) {
            this.els.courseCoverage.textContent = (((globalThis.window?.I18N?.flashcard_session_visited_of_mandatory_cards || "Пройдено: {covered} из {required} обязательных карточек")).replace(/\{(\w+)\}/g, (_, name) => ({covered: covered, required: required})[name] ?? _));
            this.els.courseCoverage.hidden = false;
        }
        const exit = this.els.endSessionBtn?.querySelector('[data-fc-exit-label]');
        if (exit) exit.textContent = remaining ? (globalThis.window?.I18N?.flashcard_session_sign_out || "Выйти") : (globalThis.window?.I18N?.flashcard_session_opening_the_result || "Открыть итог");
    }

    _courseCardKey(card) {
        return JSON.stringify([card.phrase_id ? "phrase:" + card.phrase_id : card.word_id || null, card.direction, card.front, card.back]);
    }

    _readRoundDraft() {
        const key = this.browserDraftKey || this.courseDraftKey;
        if (!key) return null;
        try {
            const url = new URL(window.location.href);
            if (url.searchParams.get('card_resume') !== '1') return null;
            const draft = JSON.parse(sessionStorage.getItem(key));
            if (this.config.trackedRound && draft?.sessionId !== this.config.sessionId) return null;
            return draft;
        } catch (_) {
            return null;
        }
    }

    _loadCourseDraft() {
        const draft = this._readRoundDraft();
        const originals = new Map(this.originalCards.map(card => [this._courseCardKey(card), card]));
        const signature = JSON.stringify([...originals.keys()].sort());
        if (draft?.signature !== signature || !Array.isArray(draft.queue)
            || !Number.isInteger(draft.index) || draft.index < 0 || draft.index > draft.queue.length
            || draft.queue.some(item => !originals.has(item.key))) return null;
        return {
            ...draft,
            cards: draft.queue.map(item => ({...originals.get(item.key), ...item.requeue})),
        };
    }

    _saveCourseDraft(index, revealed = false) {
        const draftKey = this.browserDraftKey || this.courseDraftKey;
        if (!draftKey) return;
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
            sessionStorage.setItem(draftKey, JSON.stringify({
                signature, queue, index, revealed, stats: {total, correct, incorrect},
                attempts: this.sessionAttempts, grades: this.courseGrades, pendingGrade: this.pendingGrade,
                sessionId: this.config.sessionId,
                originalCards: this.config.fetchCardsUrl ? this.originalCards : undefined,
            }));
            const url = new URL(window.location.href);
            const changed = url.searchParams.get('card_resume') !== '1'
                || (this.config.trackedRound && url.searchParams.get('card_session') !== String(this.config.sessionId));
            if (changed) {
                url.searchParams.set('card_resume', '1');
                if (this.config.trackedRound) url.searchParams.set('card_session', this.config.sessionId);
                window.history.replaceState(window.history.state, '', url);
            }
        } catch (_) {
            // Browser storage may be disabled. The card lesson still works.
        }
    }

    _clearCourseDraft() {
        const draftKey = this.browserDraftKey || this.courseDraftKey;
        if (!draftKey) return;
        try {
            sessionStorage.removeItem(draftKey);
            const url = new URL(window.location.href);
            url.searchParams.delete('card_resume');
            url.searchParams.delete('retry');
            if (this.courseDraftKey) url.searchParams.delete('card_session');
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

        this._updateQueueProgress(index);
        this._saveCourseDraft(index);
        this.currentCardIndex = index;
        if (index >= this.cards.length) {
            if (this.els.cardFront) this.els.cardFront.style.display = 'none';
            if (this.els.cardBack) this.els.cardBack.style.display = 'none';
            if (this.els.showAnswerBtn) this.els.showAnswerBtn.style.display = 'none';
            this.completeSession();
            return;
        }

        const card = this.cards[index];

        if (this.els.source) {
            const sources = {lesson_vocab: (globalThis.window?.I18N?.flashcard_session_lessons_of_course || "Урок курса"), book_reading: (globalThis.window?.I18N?.flashcard_session_reading_the_book || "Чтение книги"),
                custom_list: (globalThis.window?.I18N?.flashcard_session_personal_list || "Личный список"), manual: (globalThis.window?.I18N?.flashcard_session_added_manually || "Добавлено вручную")};
            this.els.source.textContent = this.els.source.dataset.sessionSource || sources[card.source] || (globalThis.window?.I18N?.flashcard_session_vocabulary_review || "Повторение слов");
        }

        // Update state badge
        this._updateStateDisplay(card);

        // Reset card state
        if (this.els.cardFront) this.els.cardFront.style.display = 'flex';
        if (this.els.cardBack) this.els.cardBack.style.display = 'none';
        if (this.els.showAnswerBtn) this.els.showAnswerBtn.style.display = 'block';
        if (this.els.hintText) this.els.hintText.hidden = true;
        this._setRatingHelp(false);

        // Clear previous hint timeout
        if (this.hintTimeout) {
            clearTimeout(this.hintTimeout);
        }

        if (this.els.frontAudioBtn) this.els.frontAudioBtn.hidden = true;
        if (this.els.backAudioBtn) this.els.backAudioBtn.hidden = true;

        // Frequency band badge
        if (this.els.freqBandBadge) {
            const freqLabels = { 1: (globalThis.window?.I18N?.flashcard_session_top_of_1000 || "ТОП 1000"), 2: (globalThis.window?.I18N?.flashcard_session_top_of_3000 || "ТОП 3000"), 3: (globalThis.window?.I18N?.flashcard_session_rare || "Редкое") };
            const band = card.frequency_band;
            if (band && freqLabels[band]) {
                this.els.freqBandBadge.textContent = freqLabels[band];
                this.els.freqBandBadge.className = 'freq-badge freq-badge--' + band;
                this.els.freqBandBadge.hidden = false;
            } else {
                this.els.freqBandBadge.hidden = true;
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
            this.els.recoveryTools.hidden = !this.config.allowExclusion || !card.word_id || card.srs_excluded;
            this.els.recoveryTools.open = false;
            if (this.els.recoveryStatus) this.els.recoveryStatus.textContent = '';
        }

        const englishPrompt = card.direction === 'eng-rus';
        const glossLocale = card.translation_locale || 'ru';
        const glossLanguage = glossLocale.split('-')[0];
        const glossLabel = glossLanguage.toUpperCase();
        const dict = window.I18N || {};
        const direction = (dict.flashcard_direction || '{from} → {to}')
            .replace('{from}', englishPrompt ? 'EN' : glossLabel)
            .replace('{to}', englishPrompt ? glossLabel : 'EN');
        for (const label of [this.els.frontDirection, this.els.backDirection]) {
            if (label) label.textContent = direction;
        }
        if (this.els.frontInstruction) {
            if (!englishPrompt) {
                this.els.frontInstruction.textContent = dict.flashcard_recall_english || 'Вспомните, как это сказать по-английски.';
            } else if (glossLanguage === 'ru') {
                this.els.frontInstruction.textContent = dict.flashcard_recall_russian || 'Вспомните перевод на русский.';
            } else {
                const fallback = 'Вспомните перевод на {language}.';
                const instruction = dict.flashcard_recall_translation || fallback;
                const labelLocale = instruction === fallback ? 'ru' : document.documentElement.lang || 'ru';
                const language = typeof Intl.DisplayNames === 'function'
                    ? new Intl.DisplayNames([labelLocale, 'ru'], { type: 'language' }).of(glossLanguage)
                    : glossLabel;
                this.els.frontInstruction.textContent = instruction.replace('{language}', language);
            }
        }
        for (const prompt of [this.els.frontWord, this.els.backWord]) {
            if (prompt) {
                prompt.textContent = card.word;
                prompt.lang = englishPrompt ? 'en' : glossLocale;
            }
        }
        if (this.els.translationText) {
            this.els.translationText.textContent = card.translation;
            this.els.translationText.lang = englishPrompt ? glossLocale : 'en';
        }

        const variants = this._answerVariants(card.translation);
        if (this.els.answerVariants) this.els.answerVariants.hidden = variants.length < 2;
        const hint = this.formatHint(card.translation);
        if (this.els.hintText) this.els.hintText.textContent = hint;
        if (this.els.hintToggle) this.els.hintToggle.hidden = !hint;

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
            this.hintTimeout = setTimeout(() => this._revealHint(), 7000);
        }

        // Examples
        const example = (this.config.showExamples || card.is_recovery) ? this._extractExampleParts(card) : null;
        if (example && (example.en || example.ru)) {
            this._showExampleText(example.en, englishPrompt ? card.word : card.translation);
            if (this.els.exampleTranslation) {
                this.els.exampleTranslation.textContent = example.ru;
                this.els.exampleTranslation.lang = glossLocale;
            }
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
        if (card?.direction === 'rus-eng') this._setCardAudio(card, true);
        else if (card && this.audioBlocked) this._playWordAudio();
    }

    _setRatingHelp(open) {
        if (this.els.gradeHelp) this.els.gradeHelp.hidden = !open;
        this.els.gradeHelpToggle?.setAttribute('aria-expanded', String(open));
    }

    _setCardAudio(card, revealed = false) {
        const { wordAudio, frontAudioBtn, backAudioBtn } = this.els;
        if (frontAudioBtn) frontAudioBtn.hidden = true;
        if (backAudioBtn) backAudioBtn.hidden = true;
        this.audioBlocked = false;
        if (!wordAudio) return;

        // Each presentation owns a media element, so a delayed event from an
        // earlier recording cannot expose or hide controls for the new card.
        const player = wordAudio.cloneNode(false);
        player.removeAttribute('src');
        this.els.wordAudio = player;
        wordAudio.replaceWith(player);
        wordAudio.pause();
        wordAudio.removeAttribute('src');
        wordAudio.load();

        const url = typeof card.audio_url === 'string' && card.audio_url.trim();
        if (!this.config.showAudio || !url || (card.direction !== 'eng-rus' && !revealed)) return;
        player.addEventListener('loadedmetadata', () => {
            if (this.els.wordAudio !== player || player.error) return;
            if (frontAudioBtn) frontAudioBtn.hidden = card.direction !== 'eng-rus';
            if (backAudioBtn) backAudioBtn.hidden = false;
        }, {once: true});
        player.addEventListener('error', () => {
            if (this.els.wordAudio !== player) return;
            if (frontAudioBtn) frontAudioBtn.hidden = true;
            if (backAudioBtn) backAudioBtn.hidden = true;
        }, {once: true});
        player.src = url;
        this._playWordAudio();
    }

    _playWordAudio(restart = false) {
        const player = this.els.wordAudio;
        if (!player || !player.getAttribute('src') || player.error || document.hidden) return;
        this.audioBlocked = false;
        if (restart) player.currentTime = 0;
        player.play().catch(error => {
            if (this.els.wordAudio === player && error.name === 'NotAllowedError') {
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
        const locale = globalThis.document?.documentElement?.lang || 'ru';
        const date = new Date(restingUntilIso);
        const shown = iso.length !== 3 || isNaN(date.getTime()) ? restingUntilIso : locale === 'ru'
            ? `${iso[2]}.${iso[1]}`
            : new Intl.DateTimeFormat(locale, {day: 'numeric', month: 'short', timeZone: 'UTC'}).format(date);

        notice.textContent = '';
        const text = document.createElement('span');
        text.textContent = (((globalThis.window?.I18N?.flashcard_session_rests_to_returns_alone || "«{word}» отдыхает до {shown} — вернётся само")).replace(/\{(\w+)\}/g, (_, name) => ({word: word, shown: shown})[name] ?? _));
        notice.appendChild(text);

        const link = document.createElement('a');
        link.href = '/study/difficult-words';
        link.textContent = (globalThis.window?.I18N?.flashcard_session_difficult_words || "Трудные слова");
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
        if (!this.config.allowExclusion || !card?.word_id || this._rateInFlight || this.pendingGrade) return;
        const dialog = document.getElementById('fc-exclude-modal');
        if (!dialog) return;
        dialog.querySelector('[data-exclude-word]').textContent = card.direction === 'eng-rus' ? card.word : card.translation;
        const confirmed = await new Promise(resolve => {
            dialog.addEventListener('close', () => resolve(dialog.returnValue === 'exclude'), {once: true});
            dialog.returnValue = 'cancel';
            dialog.showModal();
        });
        if (!confirmed) return;

        const button = this.els.excludeWordBtn;
        if (button) button.disabled = true;
        this._rateInFlight = true;
        try {
            const response = await fetch('/study/api/exclude-word', {
                method: 'POST',
                credentials: 'same-origin',
                headers: this._csrfHeaders(),
                body: JSON.stringify({word_id: card.word_id, session_id: this.config.sessionId}),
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
            this.showCard(nextIndex);
        } catch (error) {
            console.error('Failed to exclude word from SRS:', error);
            if (this.els.recoveryStatus) this.els.recoveryStatus.textContent = (globalThis.window?.I18N?.flashcard_session_i_could_not_remove_the_word || "Не удалось убрать слово");
        } finally {
            this._rateInFlight = false;
            if (button) button.disabled = false;
        }
    }

    /**
     * Generate hint text from word.
     */
    _answerVariants(word) {
        return (word || '').split(/[,;|/\n]/).map(answer => answer.trim()).filter(Boolean);
    }

    formatHint(word) {
        const [answer] = this._answerVariants(word);
        if (!answer) return '';
        const letters = answer.match(/\p{L}\p{M}*/gu) || [];
        const count = letters.length;
        if (count < 3) return '';
        let first = true;
        const mask = answer.replace(/\p{L}\p{M}*/gu, letter => {
            if (!first) return '_';
            first = false;
            return letter.toLowerCase();
        });
        const size = this._pluralMessage('cards_hint_letters', count, {
            one: '{count} буква', few: '{count} буквы', other: '{count} букв',
        });
        return `${mask} · ${size}`;
    }

    _revealHint() {
        if (!this.els.hintText?.textContent) return;
        clearTimeout(this.hintTimeout);
        const focused = document.activeElement === this.els.hintToggle;
        this.els.hintText.hidden = false;
        if (this.els.hintToggle) this.els.hintToggle.hidden = true;
        if (focused) this.els.hintText.focus({preventScroll: true});
    }

    _recordGrade(card, correct) {
        this.sessionStats.total++;
        this.sessionStats[correct ? 'correct' : 'incorrect']++;
        if (this.courseDraftKey) {
            const key = this._courseCardKey(card);
            if (!Object.hasOwn(this.courseGrades, key)) this.courseGrades[key] = correct;
        }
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
        const cardKey = `${card.phrase_id ? "phrase:" + card.phrase_id : card.word_id}_${card.direction}`;
        this.sessionAttempts[cardKey] = (this.sessionAttempts[cardKey] || 0) + 1;

        if (!this.config.gradeUrl || (!card.word_id && !this.config.trackedRound)) {
            this._recordGrade(card, rating >= 3);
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
            let body = this.config.gradePayload(card, rating, this.config.sessionId, extraParams);
            if (this.config.trackedRound) {
                const pending = this.pendingGrade;
                if (pending && pending.index === this.currentCardIndex) {
                    body = pending.body;
                    rating = body.quality;
                    this.sessionAttempts[cardKey]--;
                } else {
                    const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
                    body = {...body, grade_id: id, round_card_key: card.round_card_key};
                    if (card.phrase_id) body.phrase_id = card.phrase_id;
                    this.pendingGrade = {index: this.currentCardIndex, body};
                    this._saveCourseDraft(this.currentCardIndex, true);
                }
            }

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
                    alert((globalThis.window?.I18N?.flashcard_session_the_session_is_over_reboot_the || "Сессия истекла. Перезагрузите страницу."));
                    window.location.reload();
                }
                return;
            }

            const data = await response.json();

            if (!response.ok) {
                console.error('Server error:', response.status, 'Content-Type:', contentType, 'Body:', data);

                if (response.status < 500) this.pendingGrade = null;
                if (response.status === 429 && data.error === 'daily_limit_exceeded') {
                    // In lesson mode the backend should never return 429, but if it does, continue silently
                    if (!this.config.lessonMode) {
                        alert((globalThis.window?.I18N?.flashcard_session_the_daily_limit_of_new_cards || "Дневной лимит новых карточек достигнут. Эта карточка не засчитана."));
                    }
                    this.showCard(this.currentCardIndex + 1);
                    return;
                }

                if (response.status === 400 || response.status === 401 || response.status === 403) {
                    if (this.config.lessonMode) {
                        window.location.href = this.config.backUrl;
                    } else {
                        alert((globalThis.window?.I18N?.flashcard_session_the_session_is_over_reboot_the || "Сессия истекла. Перезагрузите страницу."));
                        window.location.reload();
                    }
                    return;
                }

                alert(data.message || (globalThis.window?.I18N?.flashcard_session_there_was_a_mistake_try_again || "Произошла ошибка. Попробуйте ещё раз."));
                return;
            }

            this.pendingGrade = null;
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
                    alert((globalThis.window?.I18N?.flashcard_session_the_daily_limit_of_new_cards || "Дневной лимит новых карточек достигнут. Эта карточка не засчитана."));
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
            if (card.is_mastered && data.state && data.state !== 'review') {
                for (const item of this.cards) {
                    if (item.word_id && item.word_id === card.word_id) item.is_mastered = false;
                }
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

            }

            // Match the shared grading endpoint and count only confirmed responses.
            this._recordGrade(card, this.courseDraftKey ? rating === 3 : rating >= 2);

            // Move to next card
            this.showCard(this.currentCardIndex + 1);

        } catch (error) {
            console.error('Error rating card:', error);
            alert((globalThis.window?.I18N?.flashcard_session_i_could_not_keep_the_rating || "Не удалось сохранить оценку. Попробуйте ещё раз."));
        } finally {
            this._rateInFlight = false;
        }
    }

    /**
     * Complete the study session.
     */
    async completeSession() {
        if (this._completeInFlight || this._roundComplete) return;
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

        this._completeInFlight = true;
        try {
            const csrfMeta = document.querySelector('meta[name="csrf-token"]');
            const csrfToken = csrfMeta && csrfMeta.content;

            const body = this.config.completePayload
                ? this.config.completePayload(this.config.sessionId, this.sessionStats)
                : {session_id: this.config.sessionId};

            const response = await (window.LessonSave?.request ?? window.fetch)(this.config.completeUrl, {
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
                alert((globalThis.window?.I18N?.flashcard_session_i_could_not_finish_the_session || "Не удалось завершить сессию. Попробуйте ещё раз."));
                return;
            }

            const data = await response.json();

            if (!data.success) {
                console.warn('completeSession: server reported failure', data);
                alert((data && data.message) || (globalThis.window?.I18N?.flashcard_session_i_could_not_finish_the_session || "Не удалось завершить сессию. Попробуйте ещё раз."));
                return;
            }

            if (data.success) {
                if (!this.courseDraftKey || data.lesson_completed) this._clearCourseDraft();
                const stats = data.stats || {};
                const inDailyPlan = !!(data.daily_plan_ctx && data.daily_plan_ctx.is_daily_plan);
                if (this.cardResult) {
                    const partial = this.config.lessonMode && data.lesson_completed === false;
                    this._roundComplete = !partial;
                    this._showCardResult(data, {partial});
                    return;
                }
                this._roundComplete = true;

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
                    data.streak || 0,
                    data.xp_breakdown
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
                            nextBtn.textContent = dict.plan_next_slot || (globalThis.window?.I18N?.plan_next_slot || "Следующий слот плана");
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
            alert((globalThis.window?.I18N?.flashcard_session_i_could_not_finish_the_session || "Не удалось завершить сессию. Попробуйте ещё раз."));
        } finally {
            this._completeInFlight = false;
        }
    }

    /**
     * Mark lesson as complete via API.
     */
    async _markLessonComplete(signal) {
        try {
            const csrfMeta = document.querySelector('meta[name="csrf-token"]');
            const csrfToken = csrfMeta && csrfMeta.content;

            return await (window.LessonSave?.request ?? window.fetch)(this.config.markLessonCompleteUrl, {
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
        status.textContent = (globalThis.window?.I18N?.flashcard_session_keep_the_lesson || "Сохраняем урок…");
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
            status.textContent = (globalThis.window?.I18N?.flashcard_session_the_lesson_is_preserved || "Урок сохранён.");
            actions.hidden = false;
        } catch {
            status.textContent = (globalThis.window?.I18N?.flashcard_session_i_could_not_keep_the_lesson || "Не удалось сохранить урок. Ответы карточек уже записаны.");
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
    _showRatingSummary(element, ratings) {
        if (!element || !ratings) return;
        for (const count of element.querySelectorAll('[data-count]')) {
            const value = ratings[count.dataset.count];
            const tile = count.closest('.fc-result-metrics > div') || count.parentElement;
            tile.hidden = value == null;
            if (value != null) count.textContent = value;
        }
        element.hidden = false;
    }

    _showXpBreakdown(target, xp) {
        if (!target || !xp) return;
        const labels = {lesson:(globalThis.window?.I18N?.flashcard_session_for_lessons || "за урок"), session:(globalThis.window?.I18N?.flashcard_session_for_the_session || "за сессию"), slot:(globalThis.window?.I18N?.flashcard_session_repeat_according_to_the_plan || "за повторение по плану"),
            perfect_day:(globalThis.window?.I18N?.flashcard_session_for_the_implementation_of_the_plan || "за выполнение плана")};
        const parts = Object.entries(labels).filter(([key]) => xp[key] > 0)
            .map(([key, label]) => `+${xp[key]} XP ${label}`);
        target.textContent = parts.join(' · ');
        target.hidden = parts.length < 2;
    }

    _showCelebration(stats, xpEarned, level, totalXp, streak, xpBreakdown = null) {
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
            titleEl.textContent = this.config.planSrs || this.config.trackedRound
                ? (globalThis.window?.I18N?.flashcard_session_results_of_repeat || "Итог повторения") : this._getRandomCompletionMessage();
            if (this.config.planSrs) titleEl.focus({ preventScroll: true });
        }

        // Get stats values
        const wordsStudied = stats.words_studied || 0;
        const correct = stats.correct || 0;
        const percentage = stats.percentage || 0;

        this._showRatingSummary(document.getElementById('srs-round-ratings'), stats.ratings);
        this._showXpBreakdown(this.els.sessionComplete.querySelector('[data-card-xp-breakdown]'), xpBreakdown);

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
        const tokens = getComputedStyle(document.documentElement);
        const colors = ['brand-accent', 'success-text', 'hint-text', 'info-text']
            .map(role => tokens.getPropertyValue('--llt-' + role).trim());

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
        const state = card.srs_excluded ? 'excluded' : (card.resting_until || card.is_resting) ? 'resting'
            : card.is_recovery ? 'recovery' : card.state === 'review' && card.is_mastered ? 'mastered' : card.state;
        const defaultLabel = card.phrase_id ? (globalThis.window?.I18N?.flashcard_session_new_phrase || "Новая фраза") : this.STATE_LABELS.new;
        const phraseLabels = {
            new: defaultLabel,
            resting: (globalThis.window?.I18N?.flashcard_session_temporarily_delayed_2 || "Временно отложена"),
            mastered: (globalThis.window?.I18N?.flashcard_session_conquered_2 || "Освоена"),
            excluded: (globalThis.window?.I18N?.flashcard_session_excluded_from_repetitions_2 || "Исключена из повторений"),
        };
        const text = (card.phrase_id && phraseLabels[state]) || this.STATE_LABELS[state] || defaultLabel;
        for (const badge of [this.els.stateBadge, this.els.backStateBadge]) {
            if (badge) badge.textContent = text;
        }
    }

    _showExampleText(text, term) {
        const element = this.els.exampleText;
        if (!element) return;
        if (!term?.trim()) {
            element.textContent = text;
            return;
        }
        const literal = term.trim().replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const pattern = new RegExp('(?<![\\p{L}\\p{M}\\p{N}])' + literal + '(?![\\p{L}\\p{M}\\p{N}])', 'giu');
        const fragment = document.createDocumentFragment();
        let offset = 0;
        for (const match of text.matchAll(pattern)) {
            fragment.append(text.slice(offset, match.index));
            const highlight = document.createElement('strong');
            highlight.textContent = match[0];
            fragment.append(highlight);
            offset = match.index + match[0].length;
        }
        fragment.append(text.slice(offset));
        element.replaceChildren(fragment);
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

    async _resolveEmptyPlanSrs() {
        const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content;
        try {
            const response = await fetch(this.config.completeUrl, {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Accept': 'application/json',
                    'Content-Type': 'application/json',
                    ...(csrfToken && {'X-CSRFToken': csrfToken}),
                },
                body: JSON.stringify({session_id: this.config.sessionId, plan_empty: true}),
            });
            if (!response.ok) throw new Error('Empty plan slot could not be resolved');
            this._showPlanSrsEmpty(await response.json());
        } catch (error) {
            console.warn('Empty plan slot could not be resolved:', error);
            this._showPlanSrsEmpty({plan_srs_state: 'unavailable'});
        }
    }

    _showPlanSrsEmpty(data) {
        const panel = document.getElementById('plan-srs-empty');
        const title = document.getElementById('plan-srs-empty-title');
        const next = document.getElementById('plan-srs-next');
        if (!panel || !title || !next) return;
        const state = data.plan_srs_state;
        if (state === 'completed') {
            title.textContent = (globalThis.window?.I18N?.flashcard_session_repeated_for_today || "Повторение на сегодня выполнено");
        } else if (state === 'waiting') {
            title.textContent = this._pluralMessage('cards_waiting_time', data.minutes, {
                one: 'Следующие карточки будут доступны через {count} минуту',
                few: 'Следующие карточки будут доступны через {count} минуты',
                other: 'Следующие карточки будут доступны через {count} минут',
            });
        } else if (state === 'ready') {
            title.textContent = (globalThis.window?.I18N?.flashcard_session_the_cards_are_already_available_update || "Карточки уже доступны. Обновите страницу, чтобы их открыть.");
        } else {
            title.textContent = (globalThis.window?.I18N?.flashcard_session_repeat_is_not_available || "Сейчас повторение недоступно");
        }
        if (data.next_url) next.href = data.next_url;
        this.els.loadingSpinner.style.display = 'none';
        this.els.progressSection.style.display = 'none';
        panel.hidden = false;
        title.focus();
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
        alert((globalThis.window?.I18N?.flashcard_session_the_session_is_over_reboot_the || "Сессия истекла. Перезагрузите страницу."));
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
