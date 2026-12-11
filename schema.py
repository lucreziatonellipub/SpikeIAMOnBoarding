"""Keep the database schema in line with models.py automatically.

Called at startup by the chat (app.py) and the admin dashboard, so colleagues
only need `git pull` and a restart: no manual migration step.

Every step is idempotent and only adds things:
- creates missing tables (Base.metadata.create_all);
- adds the score columns and their checks to existing tables, plus the
  last-activity and Solution Design timestamps (left empty for older rows:
  their real date is unknown);
- fills Question.criticality_score from seed.py where it is still empty,
  without overwriting values an admin has already set;
- computes completeness_score for interviews completed before the column
  existed, from the answers they saved;
- links older completed interviews to the user and chat that produced them,
  when exactly one completed chat matches.

The answer review behind the suggested criticality needs the LLM, so it is
never run here: older interviews are reviewed from the dashboard on demand.
"""
import ast
import json
import logging
import threading
from pathlib import Path

from sqlalchemy import inspect, text

from models import Base
from scoring import calculate_completeness_score

LOGGER = logging.getLogger(__name__)
SEED_FILE = Path(__file__).with_name("seed.py")

# (table, column, SQL type, check constraint name or None, check condition)
ADDED_COLUMNS = [
    ("onboarding_sessions", "completeness_score", "NUMERIC(5, 2)",
     "ck_session_completeness_score", "completeness_score BETWEEN 0 AND 100"),
    ("onboarding_sessions", "criticality_score", "NUMERIC(5, 2)",
     "ck_session_criticality_score", "criticality_score BETWEEN 0 AND 100"),
    ("question", "criticality_score", "INTEGER",
     "ck_question_criticality_score", "criticality_score BETWEEN 0 AND 100"),
    ("onboarding_sessions", "owner", "VARCHAR(255)", None, None),
    ("onboarding_sessions", "thread_id", "VARCHAR(255)", None, None),
    ("onboarding_sessions", "suggested_criticality", "NUMERIC(5, 2)",
     "ck_session_suggested_criticality", "suggested_criticality BETWEEN 0 AND 100"),
    ("onboarding_sessions", "answer_review", "JSON", None, None),
    ("onboarding_sessions", "owner_answers", "JSON", None, None),
    ("onboarding_sessions", "design_generated_at", "TIMESTAMP", None, None),
    ("onboarding_chat_checkpoint", "updated_at", "TIMESTAMP", None, None),
]

_lock = threading.Lock()
_done = False


def seed_question_weights(seed_file=SEED_FILE):
    """Read {(question, system_type): criticality_score} from seed.py without running it."""
    try:
        tree = ast.parse(Path(seed_file).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        LOGGER.warning("SCHEMA_SEED_UNREADABLE file=%s", seed_file)
        return {}
    weights = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Question"):
            continue
        kwargs = {
            kw.arg: kw.value.value
            for kw in node.keywords
            if isinstance(kw.value, ast.Constant)
        }
        if isinstance(kwargs.get("question"), str) and isinstance(kwargs.get("criticality_score"), int):
            key = (kwargs["question"].strip(), kwargs.get("system_type"))
            weights[key] = kwargs["criticality_score"]
    return weights


def _add_score_columns(connection):
    inspector = inspect(connection)
    is_postgres = connection.dialect.name == "postgresql"
    for table, column, sql_type, check_name, condition in ADDED_COLUMNS:
        if not inspector.has_table(table):
            continue
        existing = {c["name"] for c in inspector.get_columns(table)}
        if column not in existing:
            # IF NOT EXISTS: chat and dashboard may start at the same moment.
            guard = "IF NOT EXISTS " if is_postgres else ""
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {guard}{column} {sql_type}"))
            LOGGER.info("SCHEMA_COLUMN_ADDED table=%s column=%s", table, column)
        if is_postgres and check_name:
            exists = connection.execute(
                text("SELECT 1 FROM pg_constraint WHERE conname = :name"), {"name": check_name}
            ).first()
            if not exists:
                connection.execute(text(f"ALTER TABLE {table} ADD CONSTRAINT {check_name} CHECK ({condition})"))


def _backfill_question_weights(connection, weights):
    if not weights:
        return 0
    rows = connection.execute(
        text("SELECT id, question, system_type FROM question WHERE criticality_score IS NULL")
    ).all()
    updated = 0
    for row_id, question, system_type in rows:
        weight = weights.get(((question or "").strip(), system_type))
        if weight is not None:
            connection.execute(
                text("UPDATE question SET criticality_score = :w WHERE id = :id"), {"w": weight, "id": row_id}
            )
            updated += 1
    if updated:
        LOGGER.info("SCHEMA_QUESTION_WEIGHTS_FILLED count=%d", updated)
    return updated


def _backfill_session_completeness(connection):
    """Score completed interviews saved before completeness_score existed.

    The questionnaire is the set of questions saved with the interview, so the
    score stays correct even if the question catalog changed since then.
    """
    rows = connection.execute(text(
        "SELECT id, system_type, collected_data_original FROM onboarding_sessions "
        "WHERE completeness_score IS NULL"
    )).all()
    if not rows:
        return 0
    weights = {}
    for question, system_type, weight in connection.execute(
        text("SELECT question, system_type, criticality_score FROM question")
    ):
        weights.setdefault(system_type, {})[(question or "").strip()] = weight
    updated = 0
    for row_id, system_type, answers in rows:
        if isinstance(answers, str):
            try:
                answers = json.loads(answers)
            except ValueError:
                answers = None
        if not isinstance(answers, dict) or not answers:
            continue
        type_weights = weights.get(system_type, {})
        score = calculate_completeness_score(
            list(answers), answers, {q: type_weights.get(q.strip()) for q in answers},
        )
        if score is not None:
            connection.execute(
                text("UPDATE onboarding_sessions SET completeness_score = :s WHERE id = :id"),
                {"s": score, "id": row_id},
            )
            updated += 1
    if updated:
        LOGGER.info("SCHEMA_SESSION_COMPLETENESS_FILLED count=%d", updated)
    return updated


def _backfill_session_owner(connection):
    """Fill owner/thread_id of older interviews from their completed chat checkpoint."""
    if not inspect(connection).has_table("onboarding_chat_checkpoint"):
        return 0
    sessions = connection.execute(text(
        "SELECT id, company, target_system, system_type FROM onboarding_sessions "
        "WHERE owner IS NULL AND thread_id IS NULL"
    )).all()
    if not sessions:
        return 0
    used = {row[0] for row in connection.execute(
        text("SELECT thread_id FROM onboarding_sessions WHERE thread_id IS NOT NULL"))}
    candidates = {}
    for thread_id, owner, state_json in connection.execute(
        text("SELECT thread_id, owner, state_json FROM onboarding_chat_checkpoint")
    ):
        try:
            state = json.loads(state_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(state, dict) or state.get("step") != "completed" or thread_id in used:
            continue
        key = (state.get("company"), state.get("system"), state.get("system_type"))
        candidates.setdefault(key, []).append((thread_id, owner))
    updated = 0
    for row_id, company, target_system, system_type in sessions:
        matches = candidates.get((company, target_system, system_type), [])
        if len(matches) != 1:
            continue  # unknown or ambiguous: leave it empty rather than guess
        thread_id, owner = matches[0]
        connection.execute(
            text("UPDATE onboarding_sessions SET owner = :o, thread_id = :t WHERE id = :id"),
            {"o": owner, "t": thread_id, "id": row_id},
        )
        updated += 1
    if updated:
        LOGGER.info("SCHEMA_SESSION_OWNER_FILLED count=%d", updated)
    return updated


def ensure_schema(engine, *, seed_file=SEED_FILE):
    """Bring the database up to date. Safe to call many times and from many processes."""
    global _done
    if _done:
        return
    with _lock:
        if _done:
            return
        Base.metadata.create_all(bind=engine)
        with engine.begin() as connection:
            _add_score_columns(connection)
            _backfill_question_weights(connection, seed_question_weights(seed_file))
            _backfill_session_completeness(connection)
            _backfill_session_owner(connection)
        _done = True
        LOGGER.info("SCHEMA_UP_TO_DATE")


def try_ensure_schema(engine):
    """Like ensure_schema, but never raises: returns False when the DB is unreachable."""
    try:
        ensure_schema(engine)
        return True
    except Exception as exc:  # DB down, permissions, ... -> retried on next call
        LOGGER.warning("SCHEMA_CHECK_DEFERRED reason=%s", exc.__class__.__name__)
        return False
