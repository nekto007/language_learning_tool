/**
 * Lesson completion renderer (single owner of the lesson-page completion screen).
 *
 * Extracted verbatim from the inline showLessonCompletion in
 * lesson_base_template.html (now a thin shim) so the same logic can be reused
 * across surfaces — stage 2 of the lesson-completion-contract migration, see
 * docs/design/lesson-completion-contract.md §2.3.
 *
 * Labels come from window.I18N (rendered server-side by
 * components/_lesson_i18n.html) because an external .js file cannot call Jinja's
 * _(); a Russian fallback keeps it working if the bridge ever fails to load.
 *
 * window.LessonCompletion.show(opts), opts = { score, grade_name,
 * daily_plan_ctx, silent }. Behaviour is identical to the legacy inline helper:
 *   1. inline daily_plan_ctx → update the server-rendered [data-plan-cta]
 *      anchors in place / day-secured redirect (no fetch);
 *   2. plan context but NO inline ctx → fetchNextSlot() fallback (retired in a
 *      later stage once every call-site forwards the inline ctx);
 *   3. otherwise → reveal the standalone (catalog) CTAs.
 */
(function () {
  'use strict';

  function _t(key, fallback) {
    var dict = window.I18N || {};
    return (typeof dict[key] === 'string' && dict[key]) ? dict[key] : fallback;
  }

  function _setLeadingText(anchor, text) {
    // Replace the anchor's leading text node, preserving child elements (e.g.
    // the chevron SVG) that a blunt textContent assignment would wipe.
    var node = anchor.firstChild;
    while (node && node.nodeType !== Node.TEXT_NODE) {
      node = node.nextSibling;
    }
    if (node) {
      node.nodeValue = text + ' ';
    } else {
      anchor.insertBefore(document.createTextNode(text + ' '), anchor.firstChild);
    }
  }

  function presentNext(anchor, title, number, plan = false, iconContent = null) {
    if (!anchor?.parentElement) return;
    let card = anchor.parentElement.classList.contains('lesson-next') ? anchor.parentElement : null;
    if (typeof title !== 'string' || !title.trim()) {
      if (card) card.replaceWith(anchor);
      return;
    }
    if (!card) {
      card = document.createElement('div');
      card.className = 'lesson-next';
      const meta = document.createElement('div');
      meta.className = 'lesson-next__meta';
      const icon = document.createElement('span');
      icon.className = 'lesson-next__icon';
      icon.setAttribute('aria-hidden', 'true');
      const book = document.createElement('i');
      book.className = 'fas fa-book-open';
      icon.append(book);
      const copy = document.createElement('div');
      copy.className = 'lesson-next__copy';
      const caption = document.createElement('p');
      caption.className = 'lesson-next__caption';
      const name = document.createElement('p');
      name.className = 'lesson-next__title';
      copy.append(caption, name);
      meta.append(icon, copy);
      anchor.before(card);
      card.append(meta, anchor);
    }
    const caption = plan ? _t('plan_next_heading', 'Следующее задание по плану') : _t('next_lesson', 'Следующий урок');
    card.querySelector('.lesson-next__caption').textContent = !plan && Number.isInteger(number)
      ? caption + ' · №' + number : caption;
    const name = card.querySelector('.lesson-next__title');
    name.title = title;
    name.textContent = title;
    if (iconContent) card.querySelector('.lesson-next__icon').replaceChildren(iconContent);
  }

  function presentScore(parent, score, label = _t('result_score', 'Итоговый результат'), format = null) {
    if (!parent || !Number.isFinite(score)) return false;
    const value = format ? format(score) : Math.trunc(score) + '%';
    const metrics = document.createElement('div');
    metrics.className = 'lesson-result__score';
    const ring = document.createElement('div');
    ring.className = 'lesson-result__ring';
    ring.style.setProperty('--known-ratio', Math.max(0, Math.min(100, score)) + '%');
    ring.setAttribute('role', 'img');
    ring.setAttribute('aria-label', label + ': ' + value);
    const percent = document.createElement('span');
    percent.textContent = value;
    ring.append(percent);
    const caption = document.createElement('p');
    caption.textContent = label;
    metrics.append(ring, caption);
    parent.append(metrics);
    return true;
  }

  function show(opts) {
    opts = opts || {};
    var el = document.getElementById('lesson-completion');
    if (!el) return;
    var gradeEl = document.getElementById('completion-grade');
    var scoreEl = document.getElementById('completion-score');
    const branded = el.classList.contains?.('lesson-result') === true;
    const courseEntry = el.dataset?.courseEntry;
    const showRetry = opts.allowRetry === true || (branded && opts.allowRetry !== false);
    var titleEl = el.querySelector('.lsn-completion__title');

    // UI-010: grade and score used to be written while the container was still
    // display:none. Revealing a hidden node is not a content mutation, so the
    // aria-live region announced nothing — the learner got no signal that the
    // lesson had ended. Write them *after* the reveal instead, and move focus
    // into the panel, which in plan mode replaces the footer the learner's
    // focus was sitting in.
    function _fillResult() {
      if (titleEl && opts.title) {
        titleEl.textContent = opts.title;
      }
      if (gradeEl && opts.grade_name) {
        gradeEl.textContent = opts.grade_name;
      }
      if (scoreEl && Number.isFinite(opts.score)) {
        if (branded) {
          scoreEl.replaceChildren();
          presentScore(scoreEl, opts.score);
        } else scoreEl.textContent = Math.round(opts.score) + '%';
      }
    }

    function _hideLegacyFooter() {
      var legacyFooter = document.getElementById('lesson-footer');
      if (legacyFooter) {
        legacyFooter.classList.remove('lsn-footer--visible');
        legacyFooter.style.display = 'none';
      }
    }

    function _revealCompletion(mode) {
      el.setAttribute('data-completion-mode', mode);
      el.style.display = 'block';
      if (branded) {
        const actions = document.getElementById('completion-actions');
        const next = actions?.querySelector(mode === 'plan' ? '[data-plan-cta="next-slot"]' : '[data-standalone-cta="next-lesson"]');
        const back = actions?.querySelector(mode === 'plan' ? '[data-plan-cta="dashboard"]' : '[data-standalone-cta="back-to-lessons"]');
        const hasNext = next && next.getClientRects().length;
        if (hasNext) {
          const leading = next.closest('.lesson-next') || next;
          next.classList.add('lesson-result__primary');
          actions.prepend(leading);
        }
        if (back) {
          back.classList.remove('lsn-btn', 'lsn-btn--primary', 'lsn-btn--plan-equal', 'lsn-btn--outline');
          const dashboardPrimary = courseEntry === 'plan' && !hasNext;
          back.classList.toggle('lesson-result__primary', dashboardPrimary);
          back.classList.toggle('lesson-result__return', !dashboardPrimary);
        }
      }
      if (mode === 'plan' || branded) {
        _hideLegacyFooter();
      }
      // Fill on the next frame so the mutation lands on a visible node and the
      // live region actually announces it (UI-010).
      window.requestAnimationFrame(function () {
        _fillResult();
        if (!opts.silent && typeof el.focus === 'function') {
          el.focus({ preventScroll: true });
        }
      });
      if (!opts.silent) {
        el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    }

    function _renderPlanCtas(nextUrl, nextTitle, dashboardUrl) {
      var actions = document.getElementById('completion-actions');
      if (!actions) return;
      var nextBtn = actions.querySelector('[data-plan-cta="next-slot"]');
      if (!nextBtn && nextUrl && courseEntry === 'plan') {
        nextBtn = document.createElement('a');
        nextBtn.dataset.planCta = 'next-slot';
        actions.append(nextBtn);
      }
      if (nextBtn && nextUrl) {
        nextBtn.setAttribute('href', nextUrl);
        const label = courseEntry === 'plan' ? _t('continue_plan', 'Дальше по плану') : _t('plan_next', 'Следующий урок плана');
        _setLeadingText(nextBtn, label);
        nextBtn.style.display = '';
      } else if (nextBtn) {
        nextBtn.style.display = 'none';
      }
      presentNext(nextBtn, nextUrl ? nextTitle : null, null, true);
      var dashBtn = actions.querySelector('[data-plan-cta="dashboard"]');
      if (!dashBtn && courseEntry === 'plan') {
        dashBtn = document.createElement('a');
        dashBtn.dataset.planCta = 'dashboard';
        actions.append(dashBtn);
      }
      if (dashBtn) {
        if (dashboardUrl) {
          dashBtn.setAttribute('href', dashboardUrl);
        }
        const label = courseEntry === 'plan' ? _t('back_to_daily_plan', 'К плану дня') : _t('dashboard', 'На дашборд');
        _setLeadingText(dashBtn, label);
        dashBtn.style.display = '';
      }
    }

    function _renderRetryCta() {
      var actions = document.getElementById('completion-actions');
      if (!actions || document.getElementById('completion-retry-lesson')) return;

      var retryUrl = new URL(window.location.href);
      retryUrl.searchParams.delete('reset');
      retryUrl.searchParams.delete('retry_errors');
      retryUrl.searchParams.set('retry', 'true');

      var retry = document.createElement('a');
      retry.id = 'completion-retry-lesson';
      retry.className = branded ? 'lesson-result__return' : 'lsn-btn lsn-btn--outline';
      retry.href = retryUrl.toString();
      retry.textContent = branded ? opts.brandedRetryLabel || _t('retry_full_lesson', 'Пройти урок ещё раз')
        : opts.retry_label || _t('retry_lesson', 'Пройти ещё раз');
      if (branded) actions.append(retry);
      else actions.insertBefore(retry, actions.firstChild);
    }

    // Question-based practice keeps its result and explanations visible in
    // the daily plan as well as the catalogue, including after the final slot.
    if (showRetry) {
      _renderRetryCta();
    }

    var ctx = window.linearPlanContext;
    var inPlanContext = !!(ctx && typeof ctx.isActive === 'function' && ctx.isActive());

    // Prefer the refreshed daily_plan_ctx from the submit response when the
    // caller hands one over — already keyed to the just-completed lesson, and
    // saves the extra fetchNextSlot round-trip.
    if (courseEntry !== 'module' && opts.daily_plan_ctx && opts.daily_plan_ctx.is_daily_plan) {
      var dp = opts.daily_plan_ctx;
      if (dp.day_secured && !dp.next_slot_url && !opts.reviewResults && !showRetry) {
        try { if (ctx && typeof ctx.clear === 'function') { ctx.clear(); } } catch (_e) {}
        window.location.href = (dp.dashboard_url || '/dashboard') + '?day_secured=1';
        return;
      }
      _renderPlanCtas(dp.next_slot_url, dp.next_slot_title,
        dp.day_secured && !dp.next_slot_url ? (dp.dashboard_url || '/dashboard') + '?day_secured=1' : dp.dashboard_url);
      _revealCompletion('plan');
      return;
    }

    if (courseEntry === 'plan') {
      const next = el.querySelector('[data-plan-cta="next-slot"]');
      const dashboard = el.querySelector('[data-plan-cta="dashboard"]');
      _renderPlanCtas(next?.dataset.planNextSlotUrl, next?.dataset.planNextSlotTitle,
        dashboard?.getAttribute('href') || '/dashboard');
      _revealCompletion('plan');
      return;
    }

    if (courseEntry === 'module' || !inPlanContext) {
      if (typeof opts.score === 'number' && opts.score < 100 && opts.allowRetry !== false) {
        _renderRetryCta();
      }
      _revealCompletion('standalone');
      return;
    }

    // Plan context but no inline ctx — ask the server which baseline slot is
    // next. Stage 3 forwards the inline ctx from every call-site, retiring this.
    var fetcher = (ctx && typeof ctx.fetchNextSlot === 'function') ? ctx.fetchNextSlot : null;
    if (!fetcher) {
      _revealCompletion('standalone');
      return;
    }
    fetcher().then(function (data) {
      if (!data) {
        _revealCompletion('standalone');
        return;
      }
      if (data.day_secured && !data.next && !opts.reviewResults && !showRetry) {
        try { if (ctx && typeof ctx.clear === 'function') { ctx.clear(); } } catch (_e) {}
        window.location.href = '/dashboard?day_secured=1';
        return;
      }
      var next = data.next || {};
      _renderPlanCtas(next.url, next.title,
        data.day_secured && !data.next ? '/dashboard?day_secured=1' : '/dashboard');
      _revealCompletion('plan');
    }).catch(function () {
      _revealCompletion('standalone');
    });
  }

  function renderVocabularyStats(el, metrics, receipt) {
    const current = receipt.current_deck_metrics;
    const stats = receipt.stats;
    const values = current
      ? {familiar: current.review, new: current.learning, total: current.total}
      : stats && {familiar: stats.familiar, new: stats.new, total: stats.familiar + stats.new};
    metrics.hidden = !values;
    el.querySelector('[data-result-deck-state]').hidden = Boolean(current) || !values?.total;
    el.querySelector('[data-result-deck-current]').hidden = !current;
    if (!values) return;
    metrics.querySelectorAll('[data-vocabulary-label]').forEach(label => {
      const snapshotLabel = label.dataset.snapshot ??= label.textContent;
      label.textContent = current ? label.dataset.current : snapshotLabel;
    });
    metrics.querySelector('[data-vocabulary-total]').textContent = values.total;
    metrics.querySelector('[data-vocabulary-familiar]').textContent = values.familiar;
    metrics.querySelector('[data-vocabulary-new]').textContent = values.new;
  }

  function setActions(el, next, back, {allowRetry = true} = {}) {
    const primary = el.querySelector('[data-result-primary]');
    const secondary = el.querySelector('[data-result-back]');
    if (!primary || !secondary) return;
    const hasNext = Boolean(next?.href && next.href !== back?.href);
    primary.hidden = !hasNext;
    if (hasNext) {
      primary.href = next.href;
      primary.textContent = next.label;
    }
    presentNext(primary, hasNext ? next.title : null, next?.number, next?.planned === true, next?.icon);
    secondary.hidden = !back?.href;
    if (!secondary.hidden) {
      secondary.href = back.href;
      secondary.textContent = back.label;
      const dashboardPrimary = !hasNext && back.plan === true;
      secondary.classList.toggle('lesson-result__primary', dashboardPrimary);
      secondary.classList.toggle('lesson-result__return', !dashboardPrimary);
    }
    const retry = el.querySelector('[data-result-retry]');
    if (retry) retry.hidden = !allowRetry || (!hasNext && retry.tagName !== 'A');
  }

  function showReceipt(el, receipt, replace) {
    if (!el || !receipt || receipt.version !== 1) return false;
    const vocabularyMetrics = el.querySelector('[data-vocabulary-stats]');
    const stats = receipt.stats;
    if (vocabularyMetrics) {
      renderVocabularyStats(el, vocabularyMetrics, receipt);
    } else {
      const statsEl = el.querySelector('[data-result-stats]');
      if (statsEl) statsEl.hidden = !stats;
      if (statsEl && stats) {
        el.querySelector('[data-result-total]').textContent = stats.reviewed;
        el.querySelector('[data-result-correct]').textContent = stats.correct;
        const ring = el.querySelector('.lesson-result__ring');
        const weighted = Number.isFinite(stats.score);
        const ratio = weighted ? stats.score : stats.reviewed ? 100 * stats.correct / stats.reviewed : 0;
        ring.style.setProperty('--known-ratio', ratio + '%');
        const share = weighted ? Math.trunc(ratio) + '%' : stats.correct + '/' + stats.reviewed;
        el.querySelector('[data-result-share]').textContent = share;
        const accessibleScore = el.querySelector('[data-result-score-label]');
        if (accessibleScore) accessibleScore.textContent = _t('lesson_score', 'Итог урока') + ' ' + share;
      }
    }
    const xp = el.querySelector('[data-result-xp]');
    const rewards = receipt.xp_rewards?.filter(([, value]) => Number.isFinite(value) && value > 0);
    xp.hidden = !(rewards?.length || receipt.xp_awarded > 0);
    if (rewards?.length) {
      const icon = document.createElement('i');
      icon.className = 'fas fa-bolt';
      icon.setAttribute('aria-hidden', 'true');
      const label = document.createElement('span');
      label.textContent = (window.I18N?.lesson_completion_received_for_lesson || "Получено за урок");
      const total = document.createElement('strong');
      total.textContent = '+' + rewards.reduce((sum, [, value]) => sum + value, 0) + ' XP';
      xp.classList.add('lesson-result__xp--summary');
      xp.replaceChildren(icon, label, total);
      if (rewards.length > 1 || rewards[0][0] === 'Аудирование') {
        const detail = document.createElement('small');
        const names = {
          'Аудирование': _t('reward_listening', 'Аудирование'),
          'Урок': _t('reward_lesson', 'Урок'),
          'План дня': _t('reward_daily_plan', 'План дня'),
        };
        detail.textContent = rewards.map(([name, value]) => (names[name] || name) + ' +' + value).join(' · ');
        xp.append(detail);
      }
    } else if (!xp.hidden) xp.textContent = '+' + receipt.xp_awarded + ' XP';
    if (receipt.links || receipt.daily_plan) {
      const plan = receipt.daily_plan;
      const links = receipt.links || {};
      const next = plan
        ? {href: vocabularyMetrics && !plan.next_slot_title?.trim() ? null : plan.next_slot_url,
            title: plan.next_slot_title, planned: true,
            label: _t('continue_plan', 'Дальше по плану')}
        : {href: links.next_lesson, title: receipt.next_lesson_title, number: receipt.next_lesson_number,
            label: _t('next_lesson_action', 'Следующий урок →')};
      const back = plan
        ? {href: plan.dashboard_url + (plan.day_secured && !next.href ? '?day_secured=1' : ''), plan: true,
            label: _t('back_to_daily_plan', 'К плану дня')}
        : {href: links.module, label: _t('back_to_lessons', 'К списку уроков')};
      setActions(el, next, back);
    }

    if (!el.dataset.feedbackBound && el.dataset.feedbackUrl) {
      el.dataset.feedbackBound = 'true';
      const buttons = [...el.querySelectorAll('[data-result-rating]')];
      const status = el.querySelector('[data-result-feedback]');
      buttons.forEach(button => button.addEventListener('click', async () => {
        buttons.forEach(item => { item.disabled = true; });
        try {
          const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
          const response = await fetch(el.dataset.feedbackUrl, {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf || ''},
            body: JSON.stringify({rating: Number(button.dataset.resultRating)}),
          });
          if (!response.ok || !(await response.json()).success) throw new Error('feedback_save');
          button.setAttribute('aria-pressed', 'true');
          status.textContent = _t('thanks_feedback', 'Спасибо за отзыв!');
        } catch (_) {
          buttons.forEach(item => { item.disabled = false; });
          status.textContent = _t('feedback_error', 'Отзыв не сохранился. Попробуйте ещё раз.');
        }
      }));
    }

    if (replace) replace.hidden = true;
    el.hidden = false;
    el.querySelector('h2')?.focus({preventScroll: true});
    el.scrollIntoView({block: 'nearest'});
    return true;
  }

  window.LessonCompletion = { show, showReceipt, presentNext, presentScore, setActions };
})();
