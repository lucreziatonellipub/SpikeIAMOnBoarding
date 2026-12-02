"""Answer review and the suggested interview criticality."""
import json
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import admin_dashboard as dashboard
from answer_review import ReviewError, review_answers, review_source
from models import OnboardingChatCheckpoint, OnboardingSession, Question
from scoring import calculate_suggested_criticality, effective_criticality, open_review_items

FENCE = "`" * 3


def review_for(status, question):
    """The checkable fields an LLM returns for an answer of the given kind."""
    asked = {'clear': [question], 'partial': [question, 'detail'], 'vague': [question]}[status]
    missing = {'clear': [], 'partial': ['detail'], 'vague': [question]}[status]
    return {'asked': asked, 'missing': missing, 'uncertain': status == 'vague',
            'evidence': '', 'reason': 'why ' + question, 'follow_up': 'ask ' + question}


def fake_llm(statuses):
    """LLM double: answers each item as the kind given for its question."""
    def llm(system_prompt, user_message):
        items = json.loads(user_message)['items']
        return FENCE + 'json\n' + json.dumps({'reviews': [
            dict(id=i['id'], **review_for(statuses[i['question']], i['question'])) for i in items
        ]}) + '\n' + FENCE
    return llm


def failing_llm(system_prompt, user_message):
    raise TimeoutError()


class ReviewAnswersTests(TestCase):
    def test_statuses_reasons_and_missing_answers(self):
        calls = []
        llm = fake_llm({'Protocol?': 'clear', 'Environments?': 'vague'})

        def recording_llm(system_prompt, user_message):
            calls.append(user_message)
            return llm(system_prompt, user_message)

        items = review_answers({'Protocol?': 'LDAPS on 636', 'Environments?': 'some', 'Owner?': '  '}, recording_llm)
        by_q = {i['question']: i for i in items}
        self.assertEqual(by_q['Protocol?']['status'], 'clear')
        self.assertEqual(by_q['Protocol?']['reason'], '')            # clear answers carry no follow-up
        self.assertEqual(by_q['Environments?']['status'], 'vague')
        self.assertEqual(by_q['Environments?']['follow_up'], 'ask Environments?')
        self.assertEqual(by_q['Owner?']['status'], 'missing')        # empty: decided without the LLM
        self.assertNotIn('Owner?', calls[0])

    def test_unusable_llm_output_raises(self):
        for raw in ('not json', '{"status": "error", "message": "API Error"}', '{"reviews": [{"id": 99}]}'):
            with self.assertRaises(ReviewError):
                review_answers({'Q?': 'a'}, lambda s, u, raw=raw: raw)
        with self.assertRaises(ReviewError):
            review_answers({'Q?': 'a'}, failing_llm)

    def test_status_is_derived_and_invented_gaps_are_dropped(self):
        def llm(system_prompt, user_message):
            return json.dumps({'reviews': [
                # Gap outside what the question asked: ignored, the answer stays clear.
                {'id': 1, 'asked': ['protocol'], 'missing': ['firewall rules'], 'uncertain': False},
                # The answer says it is not decided and covers nothing asked: vague.
                {'id': 2, 'asked': ['owner'], 'missing': ['Owner '], 'uncertain': True, 'reason': ''},
                # Model claims "clear"-like fields but gives no breakdown: not trusted.
                {'id': 3, 'status': 'clear'},
                # Some pieces missing, no text given: reason and question are built from them.
                {'id': 4, 'asked': ['count', 'per country'], 'missing': ['per country'], 'uncertain': False},
            ]})
        items = review_answers({'A?': 'LDAPS', 'B?': 'not decided', 'C?': 'x', 'D?': '3000'}, llm)
        self.assertEqual([i['status'] for i in items], ['clear', 'vague', 'partial', 'partial'])
        self.assertEqual(items[0]['follow_up'], '')
        self.assertEqual(items[2]['reason'], 'Not reviewed automatically.')
        self.assertEqual(items[3]['missing'], ['per country'])
        self.assertEqual(items[3]['follow_up'], 'Please provide: per country.')

    def test_review_source_prefers_usable_translation(self):
        self.assertEqual(review_source({'Q': 'si'}, {'Q': 'yes'}), {'Q': 'yes'})
        self.assertEqual(review_source({'Q': 'si'}, {'error': 'Traduzione fallita'}), {'Q': 'si'})
        self.assertEqual(review_source(None, None), {})


class SuggestedCriticalityTests(TestCase):
    def test_worst_open_answer_weighted_by_question_criticality(self):
        items = [
            {'question': 'Critical?', 'status': 'partial'},
            {'question': 'Minor?', 'status': 'vague'},
            {'question': 'Other?', 'status': 'clear'},
        ]
        weights = {'Critical?': 90, 'Minor?': 20, 'Other?': 100}
        self.assertEqual(calculate_suggested_criticality(items, weights), 50.0)   # 90 x 0.5 + 20 x 1 / 4
        self.assertEqual(calculate_suggested_criticality(items[1:], {}), 50.0)    # default weight
        self.assertEqual(calculate_suggested_criticality([items[2]], weights), 0.0)
        self.assertIsNone(calculate_suggested_criticality([], weights))
        self.assertEqual(len(open_review_items(items)), 2)

    def test_many_open_points_raise_the_suggestion(self):
        one = [{'question': 'Q0', 'status': 'partial'}]
        ten = [{'question': f'Q{i}', 'status': 'partial'} for i in range(10)]
        self.assertEqual(calculate_suggested_criticality(one, {}), 25.0)
        self.assertEqual(calculate_suggested_criticality(ten, {}), 81.25)       # 25 + 9 x 25 / 4
        many = [{'question': f'Q{i}', 'status': 'vague'} for i in range(20)]
        self.assertEqual(calculate_suggested_criticality(many, {}), 100.0)      # capped

    def test_manual_value_wins(self):
        self.assertEqual(effective_criticality(10, 80), 10)
        self.assertEqual(effective_criticality(None, 80), 80)
        self.assertEqual(effective_criticality(0, 80), 0)


class ReviewEndpointTests(TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        for table in (OnboardingChatCheckpoint.__table__, OnboardingSession.__table__, Question.__table__):
            table.create(self.engine)
        with Session(self.engine) as db:
            db.add_all([Question(question='Protocol?', system_type='LDAP', criticality_score=80),
                        Question(question='Environments?', system_type='LDAP', criticality_score=30)])
            s = OnboardingSession(company='ACME', target_system='HR', system_type='LDAP',
                                  collected_data_original={'Protocol?': 'boh', 'Environments?': 'PROD'},
                                  collected_data_english={'Protocol?': 'dunno', 'Environments?': 'PROD'})
            db.add(s)
            db.commit()
            self.session_id = s.id

        @contextmanager
        def test_db():
            with Session(self.engine) as db:
                yield db

        for target, value in (('get_db', test_db),
                              ('_review_llm', fake_llm({'Protocol?': 'vague', 'Environments?': 'clear'}))):
            patcher = patch.object(dashboard, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        dashboard.app.config['ENSURE_SCHEMA'] = False
        self.client = dashboard.app.test_client()
        with self.client.session_transaction() as session:
            session['authenticated'] = True

    def test_review_suggests_and_admin_override_wins(self):
        before = self.client.get(f'/api/sessions/{self.session_id}').json
        self.assertFalse(before['reviewed'])
        self.assertIsNone(before['effective_criticality'])

        reviewed = self.client.post(f'/api/sessions/{self.session_id}/review')
        self.assertEqual(reviewed.status_code, 200)
        self.assertEqual(reviewed.json['suggested_criticality'], 80.0)
        self.assertEqual(reviewed.json['open_points'], 1)
        self.assertEqual(reviewed.json['criticality_source'], 'suggested')

        detail = self.client.get(f'/api/sessions/{self.session_id}').json
        self.assertEqual(detail['answer_review']['items'][0]['answer'], 'dunno')   # English answers reviewed
        overview = self.client.get('/api/target-systems/overview').json
        self.assertEqual(overview['priority'][0]['criticality_score'], 80.0)
        self.assertEqual(overview['totals']['critical'], 1)

        confirmed = self.client.patch(f'/api/sessions/{self.session_id}', json={'criticality_score': 20})
        self.assertEqual(confirmed.json['effective_criticality'], 20.0)
        self.assertEqual(confirmed.json['criticality_source'], 'manual')
        # Re-reviewing refreshes the suggestion but keeps the admin's value.
        again = self.client.post(f'/api/sessions/{self.session_id}/review').json
        self.assertEqual(again['criticality_score'], 20.0)
        self.assertEqual(self.client.get('/api/target-systems/overview').json['totals']['critical'], 0)

    def test_review_failure_leaves_interview_untouched(self):
        with patch.object(dashboard, '_review_llm', lambda s, u: 'oops'):
            response = self.client.post(f'/api/sessions/{self.session_id}/review')
        self.assertEqual(response.status_code, 502)
        self.assertFalse(self.client.get(f'/api/sessions/{self.session_id}').json['reviewed'])
        self.assertEqual(self.client.post('/api/sessions/9999/review').status_code, 404)
        self.assertEqual(dashboard.app.test_client().post(f'/api/sessions/{self.session_id}/review').status_code, 302)
