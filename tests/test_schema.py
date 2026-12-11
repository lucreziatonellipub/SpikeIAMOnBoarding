"""The schema update that runs at startup works on an existing, older database."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text

import schema


class SchemaUpdateTests(TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        # Tables as they were before the score columns existed.
        with self.engine.begin() as c:
            c.execute(text("CREATE TABLE onboarding_sessions (id INTEGER PRIMARY KEY, company TEXT)"))
            c.execute(text("CREATE TABLE question (id INTEGER PRIMARY KEY, question TEXT, system_type TEXT)"))
            c.execute(text("INSERT INTO question VALUES (1, ' Which objectClass?', 'LDAP'), (2, 'Custom admin question', 'SAP')"))
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.seed = Path(tmp.name) / "seed.py"
        self.seed.write_text(
            "db.add_all([\n"
            "    Question(question=' Which objectClass?', system_type='LDAP', criticality_score=75),\n"
            "    Question(question='No weight', system_type='LDAP'),\n"
            "])\n",
            encoding="utf-8",
        )

    def columns(self, table):
        return {c["name"] for c in inspect(self.engine).get_columns(table)}

    def run_update(self):
        with self.engine.begin() as c:
            schema._add_score_columns(c)
            schema._backfill_question_weights(c, schema.seed_question_weights(self.seed))

    def test_adds_columns_and_fills_seed_weights_idempotently(self):
        self.run_update()
        self.assertTrue({"completeness_score", "criticality_score"} <= self.columns("onboarding_sessions"))
        self.assertIn("criticality_score", self.columns("question"))
        with self.engine.connect() as c:
            weights = dict(c.execute(text("SELECT id, criticality_score FROM question")).all())
        self.assertEqual(weights, {1: 75, 2: None})

        # An admin edit is never overwritten and a second run changes nothing.
        with self.engine.begin() as c:
            c.execute(text("UPDATE question SET criticality_score = 10 WHERE id = 1"))
        self.run_update()
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("SELECT criticality_score FROM question WHERE id = 1")).scalar(), 10)

    def test_old_completed_interviews_get_completeness_from_saved_answers(self):
        self.run_update()
        with self.engine.begin() as c:
            c.execute(text("ALTER TABLE onboarding_sessions ADD COLUMN system_type TEXT"))
            c.execute(text("ALTER TABLE onboarding_sessions ADD COLUMN collected_data_original TEXT"))
            c.execute(text(
                "INSERT INTO onboarding_sessions (id, company, system_type, collected_data_original) VALUES "
                "(10, 'Old', 'LDAP', '{\" Which objectClass?\": \"groupOfNames\", \"Other?\": \"\"}'), "
                "(11, 'Empty', 'LDAP', NULL), "
                "(12, 'New', 'LDAP', '{\"Q\": \"a\"}')"
            ))
            c.execute(text("UPDATE onboarding_sessions SET completeness_score = 42 WHERE id = 12"))
            schema._backfill_session_completeness(c)
        with self.engine.connect() as c:
            scores = dict(c.execute(text("SELECT id, completeness_score FROM onboarding_sessions")).all())
        # weights: objectClass 75 (answered), Other? default 50 (empty) -> 75/125
        self.assertEqual(scores[10], 60)
        self.assertIsNone(scores[11])
        self.assertEqual(scores[12], 42)  # already scored: untouched

    def test_old_interviews_are_linked_to_their_completed_chat(self):
        self.run_update()
        state = lambda company, step="completed": json.dumps(
            {"company": company, "system": "HR", "system_type": "LDAP", "step": step})
        with self.engine.begin() as c:
            for col in ("target_system", "system_type"):
                c.execute(text(f"ALTER TABLE onboarding_sessions ADD COLUMN {col} TEXT"))
            c.execute(text("CREATE TABLE onboarding_chat_checkpoint (thread_id TEXT PRIMARY KEY, owner TEXT, state_json TEXT)"))
            c.execute(text("INSERT INTO onboarding_chat_checkpoint VALUES "
                           "('t1', 'alice', :a), ('t2', 'bob', :b1), ('t3', 'carol', :b2), ('t4', 'dave', :c)"),
                      {"a": state("Acme"), "b1": state("Beta"), "b2": state("Beta"), "c": state("Gamma", "conversational_chat")})
            c.execute(text("INSERT INTO onboarding_sessions (id, company, target_system, system_type) VALUES "
                           "(1, 'Acme', 'HR', 'LDAP'), (2, 'Beta', 'HR', 'LDAP'), (3, 'Gamma', 'HR', 'LDAP')"))
            schema._backfill_session_owner(c)
        with self.engine.connect() as c:
            rows = {r[0]: (r[1], r[2]) for r in c.execute(text("SELECT id, owner, thread_id FROM onboarding_sessions"))}
        self.assertEqual(rows[1], ("alice", "t1"))
        self.assertEqual(rows[2], (None, None))   # two matching chats: ambiguous, not guessed
        self.assertEqual(rows[3], (None, None))   # chat not completed

    def test_seed_parser_reads_real_seed_file(self):
        weights = schema.seed_question_weights()
        self.assertGreater(len(weights), 100)
        self.assertTrue(all(0 <= w <= 100 for w in weights.values()))

    def test_unreachable_database_does_not_raise(self):
        broken = create_engine("postgresql://user:pw@127.0.0.1:1/none", connect_args={"connect_timeout": 1})
        self.addCleanup(broken.dispose)
        # Another test module may already have updated a real DB in this process.
        with patch.object(schema, "_done", False):
            self.assertFalse(schema.try_ensure_schema(broken))
