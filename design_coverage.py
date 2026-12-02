"""Check that a generated Solution Design contains the facts of the interview, and fill the gaps.

A "fact" is a distinctive token of an answer that a faithful document must repeat
verbatim: names with digits, underscores, dots or inner capitals (PFS_USERS,
svc_iga_pfs, SQLCL-PRD02, sAMAccountName, usp_PFS_ResetPassword), acronyms and
codes (PROD, EXT), numbers with two or more digits (1433, 2,300, 90). Plain prose
cannot be checked this way; the full interview is attached to the document as an
appendix for that reason.

When facts are missing, the LLM is asked only for ADDITIONS (section + markdown),
which are inserted in place: the draft is never rewritten, so nothing already in
it can be lost by the repair.
"""
import json
import re

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:/\\\-+=]*[A-Za-z0-9]|[A-Za-z0-9]")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")

# Capitalised words that are ordinary English at the start of a sentence or too generic to prove anything.
_GENERIC = {
    "IGA", "IT", "OK", "NO", "YES", "AND", "OR", "THE", "ID", "IDS", "N/A", "TBD", "EG", "IE", "ETC",
}

REPAIR_PROMPT = """You complete a Solution Design document written in markdown.
Some facts stated by the target system owner in the onboarding interview are missing from it.
For each missing fact, write the text that adds it to the most appropriate EXISTING section.

Rules:
- Use only what the interview answer says; do not invent anything and do not generalise.
- Repeat every technical name, value and number exactly as written in the answer.
- Write in the document's style: short bullet points ("- **Label:** value") or one short sentence.
- Use as "section" the exact heading text of an existing section of the document (without #).
- Do not repeat content that is already in the document.

Respond ONLY with JSON:
{"additions": [{"section": "exact heading text", "markdown": "- **Label:** value"}]}"""


def _norm(text):
    text = (text or "").replace("`", "").replace("*", "")
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)  # 2,300 -> 2300
    return text.lower()


def extract_facts(answer):
    """Distinctive tokens of one answer that must appear verbatim in the document."""
    facts = []
    for raw in _TOKEN.findall(re.sub(r"(?<=\d),(?=\d{3}\b)", "", str(answer or ""))):
        token = raw.strip(".:/-+=")
        if not token or token.upper() in _GENERIC:
            continue
        has_digit = any(c.isdigit() for c in token)
        technical = any(c in token for c in "_@\\=") or (("." in token or "-" in token) and has_digit)
        inner_capital = any(c.isupper() for c in token[1:]) and any(c.islower() for c in token)
        acronym = token.isupper() and len(token) >= 2 and token.isalpha()
        number = token.isdigit() and len(token) >= 2
        mixed = has_digit and any(c.isalpha() for c in token)
        dotted_name = "." in token and not token.replace(".", "").isdigit() and len(token) > 4
        if technical or inner_capital or acronym or number or mixed or dotted_name:
            if token not in facts:
                facts.append(token)
    return facts


def _present(fact, text):
    """Exact match, or every part of a compound name (TABLE.COLUMN, A/B) written separately."""
    needle = _norm(fact)
    if _word(needle, text):
        return True
    parts = [p for p in re.split(r"[./]", needle) if p]
    return len(parts) > 1 and not needle.startswith("http") and all(_word(p, text) for p in parts)


def _word(needle, text):
    """Whole-token match: SP must not be found inside "spezia", nor 14 inside 1433.

    A trailing underscore is allowed so that prefixes (TST_, PFS_SUPP_*) count as present.
    """
    pattern = r"(?<![a-z0-9_])" + re.escape(needle) + r"(?![a-z0-9]|_[a-z0-9])"
    return re.search(pattern, text) is not None


def coverage(answers, markdown):
    """Per question: facts and the ones missing from the document; plus overall numbers."""
    text = _norm(markdown)
    rows, total, found = [], 0, 0
    for question, answer in (answers or {}).items():
        facts = extract_facts(answer)
        missing = [f for f in facts if not _present(f, text)]
        total += len(facts)
        found += len(facts) - len(missing)
        rows.append({"question": question, "answer": answer, "facts": facts, "missing": missing})
    return {
        "items": rows,
        "facts": total,
        "found": found,
        "percent": 100.0 if total == 0 else round(found * 100 / total, 1),
        "missing": [r for r in rows if r["missing"]],
    }


def _parse_additions(raw):
    text = (raw or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return []
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return []
    additions = data.get("additions") if isinstance(data, dict) else None
    return [a for a in additions or [] if isinstance(a, dict) and str(a.get("markdown") or "").strip()]


def insert_additions(markdown, additions, fallback_heading="Additional Interview Details", fallback_level=1):
    """Insert each addition at the end of its section; unknown sections go to a final section."""
    lines = (markdown or "").rstrip("\n").split("\n")
    headings = []
    for idx, line in enumerate(lines):
        match = _HEADING.match(line.strip())
        if match:
            name = re.sub(r"[*_`]", "", match.group(2)).strip().lower()
            headings.append((idx, len(match.group(1)), name))
    inserts, orphans = {}, []
    existing = _norm(markdown)
    for addition in additions:
        if _norm(str(addition["markdown"]).strip()) in existing:
            continue  # already written, do not duplicate
        target = re.sub(r"[#*_`]", "", str(addition.get("section") or "")).strip().lower()
        block = str(addition["markdown"]).strip()
        position = None
        for n, (idx, level, name) in enumerate(headings):
            if name == target:
                # End of the section: just before the next heading of the same or a higher level.
                position = len(lines)
                for later_idx, later_level, _ in headings[n + 1:]:
                    if later_level <= level:
                        position = later_idx
                        break
                break
        if position is None:
            orphans.append(block)
        else:
            inserts.setdefault(position, []).append(block)
    out = []
    for idx in range(len(lines) + 1):
        for block in inserts.get(idx, []):
            out.extend(["", block, ""])
        if idx < len(lines):
            out.append(lines[idx])
    if orphans:
        out.extend(["", "#" * fallback_level + " " + fallback_heading, ""])
        for block in orphans:
            out.extend([block, ""])
    return "\n".join(out).strip() + "\n"


def complete_design(markdown, answers, llm, rounds=2):
    """Add the interview facts the draft left out; returns (markdown, coverage report).

    ``llm(system_prompt, user_message) -> str``. A failing repair call keeps the draft as is.
    """
    report = coverage(answers, markdown)
    for _ in range(rounds):
        if not report["missing"]:
            break
        gaps = [{"question": r["question"], "answer": r["answer"], "missing_facts": r["missing"]}
                for r in report["missing"]]
        user = json.dumps({"document": markdown, "missing": gaps}, ensure_ascii=False)
        try:
            additions = _parse_additions(llm(REPAIR_PROMPT, user))
        except Exception:
            break
        if not additions:
            break
        markdown = insert_additions(markdown, additions)
        report = coverage(answers, markdown)
    return markdown, report
