"""Example interviews: the shared file and the optional, non-destructive import."""
from decimal import Decimal
from unittest import TestCase

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import example_interviews as examples
import seed_demo_interviews
from models import OnboardingSession


class ExampleFileTests(TestCase):
    def test_file_has_complete_interviews_and_no_personal_fields(self):
        records = examples.load_examples()
        self.assertGreater(len(records), 0)
        for record in records:
            self.assertNotIn('owner', record)
            self.assertNotIn('thread_id', record)
            self.assertTrue(record['company'] and record['target_system'] and record['system_type'])
            self.assertTrue(record['collected_data_original'] or record['collected_data_english'])

    def test_demo_seed_file_is_valid(self):
        records = examples.load_examples(seed_demo_interviews.DEMO_FILE)
        self.assertGreater(len(records), 0)
        for record in records:
            self.assertNotIn('owner', record)
            self.assertNotIn('thread_id', record)
            self.assertTrue(record['answer_review'])


class ImportTests(TestCase):
    RECORD = {
        'company': 'ACME', 'target_system': 'HR DB', 'system_type': 'Target DB',
        'collected_data_original': {'Q?': 'A'}, 'collected_data_english': {'Q?': 'A'},
        'completeness_score': 100.0, 'criticality_score': None, 'suggested_criticality': 28.75,
        'answer_review': {'items': []}, 'created_at': '2026-12-02T15:00:00',
    }

    def setUp(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        OnboardingSession.__table__.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.db.add(OnboardingSession(company='Acme ', target_system='Corp AD', system_type='AD-Azure',
                                      collected_data_original={'Q?': 'mine'}, owner='someone'))
        self.db.commit()

    def test_dry_run_writes_nothing(self):
        added, _ = examples.import_examples(self.db, [self.RECORD], OnboardingSession, dry_run=True)
        self.assertEqual(len(added), 1)
        self.assertEqual(self.db.query(OnboardingSession).count(), 1)

    def test_adds_missing_and_leaves_existing_untouched(self):
        existing = dict(self.RECORD, company='ACME', target_system='corp ad',
                        collected_data_original={'Q?': 'theirs'})
        added, skipped = examples.import_examples(self.db, [self.RECORD, existing], OnboardingSession)
        self.assertEqual((len(added), len(skipped)), (1, 1))
        mine = self.db.query(OnboardingSession).filter_by(target_system='Corp AD').one()
        self.assertEqual(mine.collected_data_original, {'Q?': 'mine'})
        self.assertEqual(mine.owner, 'someone')
        new = self.db.query(OnboardingSession).filter_by(target_system='HR DB').one()
        self.assertEqual(new.suggested_criticality, Decimal('28.75'))
        self.assertIsNone(new.owner)
        # Running it again adds nothing.
        again, _ = examples.import_examples(self.db, [self.RECORD], OnboardingSession)
        self.assertEqual(again, [])
        self.assertEqual(self.db.query(OnboardingSession).count(), 2)

    def test_export_round_trip_drops_owner(self):
        session = examples.from_record(self.RECORD, OnboardingSession)
        session.owner = 'someone'
        record = examples.to_record(session)
        self.assertEqual(record, self.RECORD)

    def test_round_trip_keeps_owner_answers_and_design_date(self):
        record = dict(self.RECORD, owner_answers={'Q?': {'answer': 'B'}},
                      design_generated_at='2026-12-03T10:00:00')
        session = examples.from_record(record, OnboardingSession)
        self.assertEqual(session.design_generated_at.year, 2026)
        self.assertEqual(examples.to_record(session), record)
