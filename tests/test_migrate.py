"""migrate.py lists exactly what the database lacks compared with models.py."""
from unittest import TestCase

from sqlalchemy import create_engine, text

import migrate


class MissingSchemaTests(TestCase):
    def test_lists_missing_columns_and_tables(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            connection.execute(text('CREATE TABLE onboarding_chat_checkpoint (thread_id VARCHAR(255) PRIMARY KEY, '
                                    'owner VARCHAR(255) NOT NULL, state_json TEXT NOT NULL, progress INTEGER NOT NULL)'))
        missing = migrate.missing_schema(engine)
        self.assertIn(('onboarding_chat_checkpoint', 'updated_at'), missing)
        self.assertIn(('onboarding_sessions', None), missing)
        self.assertNotIn(('onboarding_chat_checkpoint', 'progress'), missing)
        self.assertIn('column onboarding_chat_checkpoint.updated_at', migrate.describe(missing))
