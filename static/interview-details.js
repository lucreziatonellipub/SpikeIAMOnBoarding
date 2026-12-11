let interviewDetail = null;
let interviewDetailSource = null;
let interviewDetailFilter = 'all';
let interviewDetailLanguage = 'original';
let interviewDetailReturnFocus = null;
let interviewDetailRequest = 0;
let interviewDetailPreviousOverflow = null;
const interviewSummaryCache = new Map();

function detailAnswerText(value) {
    if (value == null) return '';
    if (typeof value === 'object' && 'answer' in value) return detailAnswerText(value.answer);
    if (typeof value === 'object' && Object.keys(value).length === 0) return '';
    return typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value);
}

function interviewQuestions(data) {
    const questions = new Map();
    [
        ...(data.questions || []),
        ...Object.keys(data.collected_data_original || {}),
        ...Object.keys(data.collected_data_english || {}),
        ...Object.keys(data.owner_answers || {}),
        ...(data.answer_review?.items || []).map(item => item.question),
    ].forEach(question => {
        if (!questions.has(question.trim())) questions.set(question.trim(), question);
    });
    return [...questions.values()];
}

function interviewHasAnswer(data, question) {
    return !!(data.owner_answers?.[question.trim()]?.answer
        || detailAnswerText(data.collected_data_original?.[question] ?? data.collected_data_english?.[question]).trim());
}

function getInterviewSummary(data, checkpoint) {
    // Historical final results don't contain the original questionnaire catalog.
    // Count their saved answers without inventing a historical question total.
    const catalog = Array.isArray(data.questions) && data.questions.length
        ? [...new Set(data.questions)] : null;
    const questions = catalog || interviewQuestions(data);
    const answered = questions.filter(question => interviewHasAnswer(data, question)).length;
    const facts = {
        company: data.company || 'Not specified',
        target: data.target_system || 'Not specified',
        type: data.system_type || 'Not specified',
        answered,
        total: catalog ? catalog.length : null,
        progress: checkpoint ? data.progress : 100,
        status: data.status_label || (checkpoint ? 'In progress' : 'Completed'),
    };
    const key = `${checkpoint ? 'checkpoint' : 'completed'}:${data.thread_id ?? data.id}`;
    const fingerprint = JSON.stringify(facts);
    const previous = interviewSummaryCache.get(key);
    if (previous?.fingerprint === fingerprint) return previous.text;
    const coverage = facts.total !== null
        ? `${answered} of ${facts.total} questions have been answered.`
        : `${answered} answers have been saved. The original question total is not available.`;
    const text = `Client ${facts.company} is onboarding ${facts.target}, a target of type ${facts.type}. ${coverage} Completion: ${facts.progress}%. Status: ${facts.status}.`;
    interviewSummaryCache.set(key, {fingerprint, text});
    return text;
}

async function openInterviewDetails(id, checkpoint = false, refresh = false) {
    const request = ++interviewDetailRequest;
    try {
        const response = await fetch(checkpoint ? '/api/interviews/checkpoints/' + encodeURIComponent(id) : '/api/sessions/' + id);
        if (!response.ok || response.redirected) throw new Error('Interview unavailable');
        const data = await response.json();
        if (request !== interviewDetailRequest) return;
        const search = refresh ? document.getElementById('detailSearch')?.value || '' : '';
        if (!refresh) {
            interviewDetailReturnFocus = document.activeElement;
            interviewDetailFilter = 'all';
            interviewDetailLanguage = 'original';
        }
        interviewDetail = data;
        interviewDetailSource = {id, checkpoint};
        document.getElementById('sessionModalTitle').textContent = [data.company, data.target_system, data.system_type].filter(Boolean).join(' · ');
        const questions = interviewQuestions(data);
        const answered = questions.filter(q => interviewHasAnswer(data, q)).length;
        const progress = checkpoint ? data.progress : 100;
        const meta = (label, value) => value ? `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(String(value))}</dd></div>` : '';
        document.getElementById('sessionModalContent').innerHTML = `
            <div class="detail-layout">
                <aside class="detail-summary">
                    <div class="detail-progress-number">${progress}%</div>
                    <div class="detail-progress-caption">Questionnaire completion</div>
                    <progress max="100" value="${progress}" aria-label="Questionnaire completion"></progress>
                    <div class="detail-progress-caption">${answered} answered · ${questions.length - answered} remaining</div>
                    ${checkpoint ? '' : interviewScoresHtml(data)}
                    <dl class="detail-metadata">
                        ${meta('Status', data.status_label || 'Completed')}
                        ${meta('Company', data.company)}${meta('Target system', data.target_system)}
                        ${meta('System type', data.system_type)}${meta('Interview user', data.owner || (checkpoint ? '' : 'Not recorded'))}
                        ${meta('Created', data.created_at ? new Date(data.created_at).toLocaleString() : '')}
                        ${meta('Documents', (data.document_names || []).join(', '))}
                        ${meta('Additional context', (data.other_infos || []).join('\n'))}
                    </dl>
                </aside>
                <section class="detail-main" aria-label="Interview answers">
                    <section class="detail-conversation-summary" aria-labelledby="conversationSummaryTitle">
                        <h3 id="conversationSummaryTitle">Conversation summary</h3>
                        <p>${escapeHtml(getInterviewSummary(data, checkpoint))}</p>
                    </section>
                    ${checkpoint ? '' : clarifyHtml(data)}
                    <div class="detail-toolbar">
                        <div class="detail-toolbar-top"><h3>Questionnaire & answers</h3><button class="btn detail-refresh" onclick="refreshInterviewDetails()">Refresh</button></div>
                        <input id="detailSearch" type="search" class="detail-search" placeholder="Search questions and answers…" aria-label="Search questions and answers">
                        <div class="detail-tabs">
                            <button class="detail-tab" data-filter="all" onclick="filterInterviewDetails('all')">All</button>
                            <button class="detail-tab" data-filter="answered" onclick="filterInterviewDetails('answered')">Answered</button>
                            <button class="detail-tab" data-filter="pending" onclick="filterInterviewDetails('pending')">To complete</button>
                            <span id="detailVisibleCount" class="detail-count"></span>
                        </div>
                        ${Object.keys(data.collected_data_english || {}).length ? `<div class="detail-tabs"><button class="detail-tab" data-language="original" onclick="setInterviewDetailLanguage('original')">Original answers</button><button class="detail-tab" data-language="english" onclick="setInterviewDetailLanguage('english')">English translation</button></div>` : ''}
                    </div>
                    <div class="detail-answers" id="detailAnswers"></div>
                </section>
            </div>`;
        document.getElementById('detailSearch').value = search;
        document.getElementById('detailSearch').addEventListener('input', renderInterviewAnswers);
        renderInterviewAnswers();
        if (interviewDetailPreviousOverflow === null) {
            interviewDetailPreviousOverflow = document.body.style.overflow;
            document.body.style.overflow = 'hidden';
        }
        document.getElementById('sessionModal').classList.add('active');
        setInterviewUrl(interviewDetailSource);
        if (!refresh) document.querySelector('#sessionModal .detail-close').focus();
        else document.querySelector('#sessionModal .detail-refresh').focus();
    } catch (error) {
        showToast('Failed to load interview: ' + error.message, 'error');
    }
}

const REVIEW_LABELS = {clear: 'Clear', partial: 'Partly clear', vague: 'Unclear', missing: 'Missing'};

function openReviewItems(data) {
    return (data.answer_review?.items || []).filter(item => item.status && item.status !== 'clear');
}

function interviewScoresHtml(data) {
    const completeness = data.completeness_score == null ? 'Not calculated' : formatScore(data.completeness_score) + '%';
    const suggested = data.suggested_criticality;
    const reviewed = !!data.answer_review;
    const suggestedText = data.owner_answers_pending_review ? 'Owner answers awaiting review' : suggested == null
        ? (reviewed ? 'No answers to review' : 'Answers not reviewed yet')
        : formatScore(suggested) + (data.open_points ? ' · ' + data.open_points + ' to clarify' : ' · nothing to clarify');
    return `<form class="detail-scores" onsubmit="saveInterviewCriticality(event, ${Number(data.id)})">
        <div><dt>Weighted completeness</dt><dd>${escapeHtml(completeness)}</dd></div>
        <div><dt>Suggested criticality</dt><dd>${escapeHtml(suggestedText)}</dd></div>
        <button type="button" class="btn btn-sm detail-review" id="detailReview" onclick="runAnswerReview(${Number(data.id)})">${reviewed ? 'Review answers again' : 'Review answers'}</button>
        <label for="detailCriticality">Confirmed criticality (0–100)</label>
        <div class="detail-score-row">
            <input id="detailCriticality" type="number" min="0" max="100" step="0.01" placeholder="${suggested == null ? 'Not set' : 'Use suggested (' + formatScore(suggested) + ')'}" value="${data.criticality_score ?? ''}">
            <button type="submit" class="btn btn-sm btn-primary">Save</button>
        </div>
        <p class="detail-score-hint">${suggested == null ? 'Set it yourself, or review the answers for a suggestion.' : 'Leave empty to use the suggestion.'}</p>
    </form>`;
}

function clarifyHtml(data) {
    const pending = data.owner_answers_pending_review;
    if (!data.answer_review && !pending) return '';
    const items = openReviewItems(data);
    const when = data.answer_review?.reviewed_at ? new Date(data.answer_review.reviewed_at).toLocaleString() : '';
    const body = items.length
        ? `<ol class="clarify-list">${items.map(item => `<li>
                <span class="clarify-status" data-status="${escapeHtml(item.status)}">${escapeHtml(REVIEW_LABELS[item.status] || item.status)}</span>
                <h4>${escapeHtml(item.question)}</h4>
                ${item.reason ? `<p>${escapeHtml(item.reason)}</p>` : ''}
                ${item.follow_up ? `<p class="clarify-ask"><span>Ask</span>${escapeHtml(item.follow_up)}</p>` : ''}
                ${ownerAnswerEditor(data, item.question)}
            </li>`).join('')}</ol>`
        : pending ? '' : '<p class="clarify-none">Every answer is clear enough to design the connector. No follow-up needed.</p>';
    return `<section class="detail-clarify" aria-labelledby="clarifyTitle">
        <div class="clarify-head"><h3 id="clarifyTitle">To clarify with the system owner</h3><span class="detail-count">${items.length ? items.length + ' open' : ''}${when ? (items.length ? ' · ' : '') + 'reviewed ' + escapeHtml(when) : ''}</span></div>
        ${pending ? `<p class="clarify-none">${pending} owner ${pending === 1 ? 'answer is' : 'answers are'} awaiting review. <button type="button" class="btn btn-sm" onclick="runAnswerReview(${Number(data.id)})">Review updated answers</button></p>` : ''}
        ${body}
    </section>`;
}

async function runAnswerReview(id) {
    const button = document.getElementById('detailReview');
    if (button.disabled) return;
    const source = interviewDetailSource;
    button.disabled = true;
    button.textContent = 'Reviewing…';
    try {
        const response = await fetch('/api/sessions/' + id + '/review', {method: 'POST'});
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.error || 'Review failed');
        showToast(body.open_points ? body.open_points + (body.open_points === 1 ? ' answer' : ' answers') + ' to clarify' : 'All answers are clear', 'success');
        refreshInterviewLists();
        if (source === interviewDetailSource) await refreshInterviewDetails();
    } catch (error) {
        showToast(error.message, 'error');
        button.disabled = false;
        button.textContent = interviewDetail?.answer_review ? 'Review answers again' : 'Review answers';
    }
}

function ownerAnswerEditor(data, question) {
    const key = question.trim();
    const saved = data.owner_answers?.[key];
    return `<details class="owner-answer-editor">
        <summary>${saved ? 'Edit owner answer' : 'Record owner answer'}</summary>
        <form data-question="${encodeURIComponent(key)}" onsubmit="saveOwnerAnswer(event)">
            <label>
                Answer collected from the system owner
                <textarea class="detail-search" name="answer" rows="3" maxlength="10000" required>${escapeHtml(saved?.answer || '')}</textarea>
            </label>
            <button type="submit" class="btn btn-sm btn-primary">Save owner answer</button>
            <p class="owner-answer-error" role="alert"></p>
        </form>
    </details>`;
}

async function saveOwnerAnswer(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const source = interviewDetailSource;
    const question = decodeURIComponent(form.dataset.question);
    const previous = interviewDetail.owner_answers?.[question];
    const button = form.querySelector('button[type="submit"]');
    const errorMessage = form.querySelector('[role="alert"]');
    button.disabled = true;
    errorMessage.textContent = '';
    try {
        const response = await fetch('/api/sessions/' + source.id + '/owner-answer', {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({question, answer: form.elements.answer.value, updated_at: previous?.updated_at}),
        });
        const body = await response.json().catch(() => ({}));
        if (response.redirected) throw new Error('Please log in again');
        if (!response.ok) throw new Error(body.error || 'Could not save the owner answer');
        showToast('Owner answer saved', 'success');
        refreshInterviewLists();
        if (source === interviewDetailSource) {
            await refreshInterviewDetails();
            const review = document.getElementById('detailReview');
            review?.focus();
        }
    } catch (error) {
        errorMessage.textContent = error.message;
    } finally {
        button.disabled = false;
    }
}

async function saveInterviewCriticality(event, id) {
    event.preventDefault();
    const input = document.getElementById('detailCriticality');
    try {
        const response = await fetch('/api/sessions/' + id, {
            method: 'PATCH',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({criticality_score: input.value}),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.error || 'Save failed');
        Object.assign(interviewDetail, body);
        showToast(body.criticality_source === 'manual' ? 'Criticality confirmed' : 'Using the suggested criticality', 'success');
        refreshInterviewLists();
    } catch (error) {
        showToast('Failed to save criticality: ' + error.message, 'error');
    }
}

function renderInterviewAnswers() {
    const data = interviewDetail;
    const original = data.collected_data_original || {};
    const answers = interviewDetailLanguage === 'english' ? data.collected_data_english || {} : original;
    const partial = data.document_partial || {};
    const questions = interviewQuestions(data);
    const query = document.getElementById('detailSearch').value.toLocaleLowerCase().trim();
    let visible = 0;
    const reviewByQuestion = new Map((data.answer_review?.items || []).map(item => [String(item.question).trim(), item]));
    const html = questions.map((question, index) => {
        const saved = data.owner_answers?.[question.trim()];
        const complete = interviewHasAnswer(data, question);
        const status = complete ? 'answered' : partial[question] ? 'partial' : 'pending';
        const answer = detailAnswerText(answers[question] ?? original[question] ?? partial[question]);
        if (interviewDetailFilter === 'answered' && !complete) return '';
        if (interviewDetailFilter === 'pending' && complete) return '';
        if (query && ![question, answer, saved?.answer].join(' ').toLocaleLowerCase().includes(query)) return '';
        visible++;
        const current = data.current_question === question;
        const review = reviewByQuestion.get(question.trim());
        const reviewTag = review && review.status !== 'clear' && review.status !== 'missing'
            ? ` · <span class="clarify-status" data-status="${escapeHtml(review.status)}">${escapeHtml(REVIEW_LABELS[review.status] || review.status)}</span>` : '';
        return `<article class="detail-answer" data-state="${status}">
            <div class="detail-answer-top"><span>Question ${index + 1}${current ? ' · Current question' : ''}</span><span class="detail-answer-state">${complete ? 'Answered' : status === 'partial' ? 'Partial answer' : 'Awaiting answer'}${reviewTag}</span></div>
            <h4>${escapeHtml(question)}</h4>
            <div class="detail-answer-text">${escapeHtml(answer || (saved ? 'No initial answer was saved.' : 'No answer has been saved yet.'))}</div>
            ${saved ? `<div class="owner-answer-saved">
                <h5>Owner follow-up · ${escapeHtml(new Date(saved.updated_at).toLocaleString())} ${data.pending_owner_questions?.includes(question.trim()) ? '· Awaiting review' : ''}</h5>
                <div class="detail-answer-text">${escapeHtml(saved.answer)}</div>
            </div>` : ''}
            ${partial[question]?.missing && !complete ? `<div class="detail-note">Still needed: ${escapeHtml(String(partial[question].missing))}</div>` : ''}
            ${interviewDetailSource.checkpoint ? '' : ownerAnswerEditor(data, question)}
        </article>`;
    }).join('');
    document.getElementById('detailAnswers').innerHTML = html || `<div class="detail-empty">${questions.length ? 'No questions match this filter.' : 'No questionnaire questions have been saved yet.'}</div>`;
    document.getElementById('detailVisibleCount').textContent = `${visible} of ${questions.length} questions`;
    document.querySelectorAll('[data-filter]').forEach(button => button.setAttribute('aria-pressed', button.dataset.filter === interviewDetailFilter));
    document.querySelectorAll('[data-language]').forEach(button => button.setAttribute('aria-pressed', button.dataset.language === interviewDetailLanguage));
}

function filterInterviewDetails(filter) {
    interviewDetailFilter = filter;
    renderInterviewAnswers();
}
function setInterviewDetailLanguage(language) {
    interviewDetailLanguage = language;
    renderInterviewAnswers();
}
async function refreshInterviewDetails() {
    if (interviewDetailSource) await openInterviewDetails(interviewDetailSource.id, interviewDetailSource.checkpoint, true);
}
function closeInterviewDetails() {
    ++interviewDetailRequest;
    const source = interviewDetailSource;
    interviewDetailSource = null;
    document.getElementById('sessionModal').classList.remove('active');
    if (interviewDetailPreviousOverflow !== null) document.body.style.overflow = interviewDetailPreviousOverflow;
    interviewDetailPreviousOverflow = null;
    setInterviewUrl(null);
    // Lists refresh while the dialog is open: return focus to the row as it is now.
    const row = source && document.querySelector(interviewRowSelector(source));
    (row || (interviewDetailReturnFocus?.isConnected ? interviewDetailReturnFocus : null))?.focus();
}

// The open interview lives in the URL (?session=ID or ?thread=ID), so it can be linked and survives a reload.
function setInterviewUrl(source) {
    const url = new URL(location.href);
    url.searchParams.delete('session');
    url.searchParams.delete('thread');
    if (source) url.searchParams.set(source.checkpoint ? 'thread' : 'session', source.id);
    if (url.href !== location.href) history.replaceState(history.state, '', url);
}
function interviewRowSelector(source) {
    return source.checkpoint
        ? '[data-thread-id="' + CSS.escape(String(source.id)) + '"]'
        : '[data-session-id="' + CSS.escape(String(source.id)) + '"]';
}
// Pages call this after an edit in the dialog, so their lists show the new scores.
function refreshInterviewLists() {
    if (typeof window.onInterviewChanged === 'function') window.onInterviewChanged();
}
// Any element with data-session-id / data-thread-id and class "row-link" opens that interview.
// Links, buttons and form controls inside the row keep their own behaviour.
function openInterviewFromRow(row) {
    if (row.dataset.threadId) openInterviewDetails(row.dataset.threadId, true);
    else openInterviewDetails(Number(row.dataset.sessionId));
}
document.addEventListener('click', event => {
    const row = event.target.closest('.row-link');
    if (!row || event.target.closest('a, button, input, select, textarea, label, summary')) return;
    if (window.getSelection()?.toString()) return;  // the user is selecting text, not opening
    openInterviewFromRow(row);
});
document.addEventListener('keydown', event => {
    const row = event.target.closest?.('.row-link');
    if (row && event.target === row && (event.key === 'Enter' || event.key === ' ')) {
        event.preventDefault();
        openInterviewFromRow(row);
    }
});
document.addEventListener('DOMContentLoaded', () => {
    const params = new URLSearchParams(location.search);
    if (params.get('thread')) openInterviewDetails(params.get('thread'), true);
    else if (Number(params.get('session'))) openInterviewDetails(Number(params.get('session')));
});
document.addEventListener('keydown', event => {
    if (!document.getElementById('sessionModal').classList.contains('active')) return;
    if (event.key === 'Escape') closeInterviewDetails();
    if (event.key === 'Tab') {
        const controls = [...document.querySelectorAll('#sessionModal button, #sessionModal input, #sessionModal summary, #sessionModal textarea')]
            .filter(el => !el.disabled && el.getClientRects().length);
        const first = controls[0], last = controls[controls.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
});
document.getElementById('sessionModal').addEventListener('click', event => {
    if (event.target.id === 'sessionModal') closeInterviewDetails();
});
