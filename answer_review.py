"""Review of interview answers, used to suggest the interview criticality.

At the end of an interview (and on demand from the admin dashboard) an LLM reads
every answer and says whether it is clear enough to design the integration, or
what still has to be asked to the target system owner. The suggested
criticality is then computed in scoring.py from these statuses and the
criticality the admins assigned to each question.

The LLM is passed in as a callable ``llm(system_prompt, user_message) -> str``,
so the chat and the dashboard can use their own Azure client and tests can use
a fake one.
"""
import json
from datetime import datetime, timezone

from scoring import has_answer

# clear: usable as is; partial: usable but something is missing;
# vague: not usable, must be asked again; missing: no answer at all.
REVIEW_STATUSES = ("clear", "partial", "vague", "missing")

SYSTEM_PROMPT = """You check the answers of an onboarding interview given by the owner of a target
system (Active Directory/Entra ID, SAP, database, LDAP or other application) that will be connected
to an identity governance platform. Your only job is to say, for each answer, which of the things
the QUESTION asks for are not provided by the ANSWER. You do not design anything and you do not
judge whether the answer is a good practice.

Use details from the system owner follow-up together with the initial answer.
When the follow-up explicitly corrects an initial detail, use the correction.

For every item return:
- "asked": the specific pieces of information the question explicitly requests, as short phrases
  taken from the question's own wording (1 to 5 phrases). Include only what the question asks.
  Never add information that is not requested, even if it would be useful for the integration.
  Examples introduced by "e.g.", "for example", "such as" or listed in brackets only illustrate
  the question: they are not separate pieces, and an answer does not have to cover each of them.
- "missing": the phrases of "asked", copied exactly, that the answer does not provide.
  A piece is PROVIDED when the answer gives a concrete value, list, name, number or rule for it,
  or states clearly that it does not exist or does not apply ("no API", "there are no AD groups",
  "never deleted"). A clear negative answer is a complete answer.
  Approximate figures count as provided when the question asks for approximate figures.
  Brevity is not a gap. Do not mark a piece missing because you would like more detail than asked.
- "uncertain": true ONLY if the answer itself says that information is unknown, not decided,
  still to be defined or confirmed, estimated without validation, partly available, or if the answer
  contradicts itself. Otherwise false.
- "evidence": when "missing" is not empty or "uncertain" is true, the shortest exact quote from the
  answer that shows the problem (or "" if the piece is simply not mentioned). Otherwise "".
- "reason": "" if nothing is missing and "uncertain" is false; otherwise one sentence naming the
  missing pieces or quoting the uncertainty. Only refer to what the answer says or omits.
- "follow_up": "" if nothing is missing and "uncertain" is false; otherwise ONE question for the
  owner that asks only for the missing or uncertain pieces.

Do not invent names, values or facts. Write reason and follow_up in English.
Respond ONLY with a JSON object, one entry per item, same ids:
{"reviews": [{"id": 1, "asked": ["..."], "missing": [], "uncertain": false, "evidence": "", "reason": "", "follow_up": ""}]}"""


class ReviewError(Exception):
    """The LLM could not be called or returned something unusable."""


def _answer_text(value):
    if isinstance(value, dict) and "answer" in value:
        value = value.get("answer")
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False)


def review_source(original, english):
    """Answers to review: the English translation when it is usable, else the original."""
    if isinstance(english, dict) and english and "error" not in english and "raw_response" not in english:
        return english
    return original if isinstance(original, dict) else {}


def _phrase(value):
    return " ".join(str(value or "").lower().split())


def _derive(review):
    """Status from the checkable fields; the model never picks the status directly.

    Gaps must be pieces the question asked for, so a gap the model made up
    outside the question is dropped instead of lowering the score.
    """
    asked = [str(a).strip() for a in review.get("asked") or [] if str(a).strip()]
    asked_keys = {_phrase(a) for a in asked}
    missing = [str(m).strip() for m in review.get("missing") or []
               if _phrase(m) in asked_keys]
    uncertain = review.get("uncertain") is True
    if not missing and not uncertain:
        return {"status": "clear", "asked": asked, "missing": [], "evidence": "", "reason": "", "follow_up": ""}
    status = "vague" if uncertain and asked and len(missing) == len(asked) else "partial"
    reason = str(review.get("reason") or "").strip()
    follow_up = str(review.get("follow_up") or "").strip()
    if not reason:
        reason = ("Not provided: " + "; ".join(missing) + ".") if missing else "The answer is not confirmed."
    if not follow_up:
        follow_up = ("Please provide: " + "; ".join(missing) + ".") if missing else "Please confirm the answer."
    return {"status": status, "asked": asked, "missing": missing,
            "evidence": str(review.get("evidence") or "").strip(), "reason": reason, "follow_up": follow_up}


def _parse_reviews(raw):
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):] if "{" in text else text
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ReviewError("LLM response is not JSON")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise ReviewError("LLM response is not valid JSON") from exc
    if data.get("status") == "error":
        raise ReviewError(str(data.get("message") or "LLM call failed"))
    reviews = data.get("reviews")
    if not isinstance(reviews, list):
        raise ReviewError("LLM response has no reviews list")
    return reviews


def review_answers(answers, llm):
    """Review every answer and return the list stored on the interview.

    ``answers`` maps question -> answer. Empty answers are marked "missing"
    without asking the LLM. Raises ReviewError when the LLM output is unusable;
    callers decide whether that blocks anything (it never should block saving).
    """
    items, result = [], []
    for question, value in (answers or {}).items():
        entry = {"question": str(question).strip(), "answer": _answer_text(value),
                 "status": "missing", "reason": "No answer was given.",
                 "follow_up": str(question).strip()}
        result.append(entry)
        if has_answer(value):
            items.append((len(items) + 1, entry))
    if items:
        payload = [{"id": i, "question": e["question"], "answer": e["answer"]} for i, e in items]
        try:
            raw = llm(SYSTEM_PROMPT, json.dumps({"items": payload}, ensure_ascii=False))
        except Exception as exc:  # network, missing key, ...
            raise ReviewError(str(exc) or exc.__class__.__name__) from exc
        by_id = {}
        for review in _parse_reviews(raw):
            if isinstance(review, dict):
                try:
                    by_id[int(review.get("id"))] = review
                except (TypeError, ValueError):
                    continue
        if not any(i in by_id for i, _ in items):
            raise ReviewError("LLM response does not match the questions")
        for i, entry in items:
            review = by_id.get(i)
            if not review or not review.get("asked"):
                # Not reviewed: flag it rather than silently calling it clear.
                entry.update(status="partial", reason="Not reviewed automatically.", follow_up="")
                continue
            entry.update(_derive(review))
    return result


def review_payload(items):
    """What is stored in OnboardingSession.answer_review."""
    return {
        "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "items": items,
    }
