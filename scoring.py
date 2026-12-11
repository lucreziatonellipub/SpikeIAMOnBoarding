"""Interview scores shared by the chat (app.py) and the startup schema update."""

DEFAULT_QUESTION_WEIGHT = 50


def has_answer(value) -> bool:
    """True only for an answer with actual content (same rule as app.is_non_empty_answer)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict) and "answer" in value:
        return has_answer(value.get("answer"))
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def calculate_completeness_score(questions, answers, weights=None):
    """Completeness 0-100 weighted by each question's admin-assigned criticality.

    Questions without a weight count as DEFAULT_QUESTION_WEIGHT, so a missing
    critical answer lowers the score more than a missing minor one.
    Returns None when there is no questionnaire to measure.
    """
    questionnaire_questions = list(dict.fromkeys(questions or []))
    if not questionnaire_questions:
        return None
    answer_map = answers if isinstance(answers, dict) else {}
    weight_map = weights or {}

    def weight(question):
        value = weight_map.get(question)
        return DEFAULT_QUESTION_WEIGHT if value is None else max(0, value)

    total = sum(weight(q) for q in questionnaire_questions)
    if total == 0:
        return None
    answered = sum(weight(q) for q in questionnaire_questions if has_answer(answer_map.get(q)))
    return round(answered * 100 / total, 2)


# How much of a question's weight an answer leaves open, by review status.
REVIEW_GAP = {"clear": 0.0, "partial": 0.5, "vague": 1.0, "missing": 1.0}


def open_review_items(items):
    """Reviewed answers that still need a follow-up with the target system owner."""
    return [i for i in items or [] if REVIEW_GAP.get(i.get("status"), 0) > 0]


# Share of every other open point added on top of the worst one.
OTHER_OPEN_POINTS_FACTOR = 0.25


def calculate_suggested_criticality(items, weights=None):
    """Suggested interview criticality 0-100 from the answer review.

    Each answer contributes its question's criticality times how much of it is
    still open (clear 0, partial 0.5, vague/missing 1). The worst contribution
    counts in full, because a single unclear critical answer is already a reason
    to contact the target system owner; every other open point adds a quarter of
    its own contribution, so many open points also make a call necessary.
    Capped at 100. Returns None when nothing was reviewed.
    """
    if not items:
        return None
    weight_map = weights or {}
    contributions = []
    for item in items:
        weight = weight_map.get(item.get("question"))
        weight = DEFAULT_QUESTION_WEIGHT if weight is None else max(0, weight)
        contributions.append(weight * REVIEW_GAP.get(item.get("status"), 0))
    contributions.sort(reverse=True)
    score = contributions[0] + OTHER_OPEN_POINTS_FACTOR * sum(contributions[1:])
    return round(min(score, 100), 2)


def effective_criticality(manual, suggested):
    """The admin's value wins; otherwise the suggestion."""
    return manual if manual is not None else suggested
