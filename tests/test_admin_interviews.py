"""Admin interview lists use persisted checkpoint progress and phase."""
import json
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import admin_dashboard as dashboard
from models import OnboardingChatCheckpoint, OnboardingSession, Question


class AdminInterviewTests(TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        for table in (OnboardingChatCheckpoint.__table__, OnboardingSession.__table__, Question.__table__):
            table.create(self.engine)
        with Session(self.engine) as db:
            for thread, owner, step, progress in (
                ('active', 'alice', 'conversational_chat', 37),
                ('saving', 'bob', 'finalizing', 100),
                ('done', 'alice', 'completed', 100),
                ('new', 'carol', 'language', 0),
            ):
                state = {'company': 'ACME', 'system': 'HR', 'system_type': 'LDAP' if thread != 'new' else None, 'step': step,
                         'progress': 99, 'answers': {'Protocol?': 'LDAP'}}
                db.add(OnboardingChatCheckpoint(thread_id=thread, owner=owner, progress=progress, state_json=json.dumps(state)))
            db.add(OnboardingSession(company='ACME', target_system='HR', system_type='LDAP'))
            db.commit()

        @contextmanager
        def test_db():
            with Session(self.engine) as db:
                yield db

        patcher = patch.object(dashboard, 'get_db', test_db)
        patcher.start()
        self.addCleanup(patcher.stop)
        dashboard.app.config['ENSURE_SCHEMA'] = False
        self.client = dashboard.app.test_client()
        with self.client.session_transaction() as session:
            session['authenticated'] = True

    def test_lists_active_checkpoints_from_all_owners_with_database_progress(self):
        response = self.client.get('/api/interviews/in-progress')
        self.assertEqual(response.status_code, 200)
        rows = {row['thread_id']: row for row in response.json}
        self.assertEqual(set(rows), {'active', 'saving'})
        self.assertEqual(rows['active']['progress'], 37)
        self.assertEqual(rows['active']['status_label'], 'Questionnaire in progress')
        self.assertEqual(rows['saving']['step'], 'finalizing')
        self.assertEqual(rows['saving']['progress'], 100)
        self.assertNotIn('new', rows)
        self.assertNotIn('collected_data_original', rows['active'])

    def test_completed_results_remain_separate_without_duplicate_checkpoints(self):
        response = self.client.get('/api/sessions')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json), 1)
        self.assertEqual(response.json[0]['company'], 'ACME')

    def test_active_details_show_saved_answers_status_and_progress(self):
        with Session(self.engine) as db:
            checkpoint = db.get(OnboardingChatCheckpoint, 'active')
            state = json.loads(checkpoint.state_json)
            state.update(questions=['Protocol?', 'Environments?'], current_asked_question='Environments?',
                         document_partial={'Environments?': {'answer': 'PROD', 'missing': 'Test environment'}},
                         document_names=['requirements.pdf'])
            checkpoint.state_json = json.dumps(state)
            db.commit()
        response = self.client.get('/api/interviews/checkpoints/active')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['progress'], 37)
        self.assertEqual(response.json['collected_data_original'], {'Protocol?': 'LDAP'})
        self.assertEqual(response.json['questions'], ['Protocol?', 'Environments?'])
        self.assertEqual(response.json['current_question'], 'Environments?')
        self.assertEqual(response.json['document_partial']['Environments?']['missing'], 'Test environment')
        self.assertEqual(response.json['document_names'], ['requirements.pdf'])
        self.assertEqual(self.client.get('/api/interviews/checkpoints/missing').status_code, 404)

    def test_page_has_both_sections_and_admin_authentication_is_required(self):
        response = self.client.get('/interviews')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Completed interviews', response.data)
        self.assertIn(b'id="inProgressTable"', response.data)
        anonymous = dashboard.app.test_client()
        for url in ('/api/interviews/in-progress', '/api/interviews/checkpoints/active'):
            self.assertEqual(anonymous.get(url).status_code, 302)

    def test_database_progress_is_refreshed_on_the_next_request(self):
        with Session(self.engine) as db:
            checkpoint = db.get(OnboardingChatCheckpoint, 'active')
            checkpoint.progress = 64
            db.commit()
        rows = self.client.get('/api/interviews/in-progress').json
        self.assertEqual(next(row for row in rows if row['thread_id'] == 'active')['progress'], 64)

    def test_pagination_counts_and_page_changes_for_both_sections(self):
        with Session(self.engine) as db:
            for index in range(25):
                db.add(OnboardingSession(company=f'Company {index}', target_system='HR', system_type='LDAP'))
                db.add(OnboardingChatCheckpoint(
                    thread_id=f'page-{index:02}', owner='alice', progress=0,
                    state_json=json.dumps(dict(company='ACME', system='HR', system_type='LDAP', step='choose_method')),
                ))
            db.commit()
        for endpoint, total in (('/api/sessions', 26), ('/api/interviews/in-progress', 27)):
            first = self.client.get(endpoint + '?page=1&page_size=10').json
            second = self.client.get(endpoint + '?page=2&page_size=10').json
            self.assertEqual(first['total'], total)
            self.assertEqual(first['pages'], 3)
            self.assertEqual(len(first['items']), 10)
            self.assertEqual(len(second['items']), 10)
            self.assertNotEqual(first['items'], second['items'])
            last = self.client.get(endpoint + '?page=99&page_size=25').json
            self.assertEqual(last['page'], 2)
            self.assertEqual(len(last['items']), total - 25)
            self.assertEqual(self.client.get(endpoint + '?page=0&page_size=10').status_code, 400)
            self.assertEqual(self.client.get(endpoint + '?page=1&page_size=999').status_code, 400)

    def test_sessions_expose_scores_and_admin_sets_criticality(self):
        with Session(self.engine) as db:
            session_id = db.query(OnboardingSession.id).scalar()
            db.get(OnboardingSession, session_id).completeness_score = 87.5
            db.commit()
        row = self.client.get('/api/sessions').json[0]
        self.assertEqual(row['completeness_score'], 87.5)
        self.assertIsNone(row['criticality_score'])

        response = self.client.patch(f'/api/sessions/{session_id}', json={'criticality_score': '72.5'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['criticality_score'], 72.5)
        self.assertEqual(self.client.get(f'/api/sessions/{session_id}').json['criticality_score'], 72.5)
        self.assertEqual(self.client.get('/api/sessions?page=1&page_size=10').json['items'][0]['criticality_score'], 72.5)

        for bad in (101, -1, 'abc', True):
            self.assertEqual(self.client.patch(f'/api/sessions/{session_id}', json={'criticality_score': bad}).status_code, 400)
        self.assertEqual(self.client.patch(f'/api/sessions/{session_id}', json={}).status_code, 400)
        self.assertEqual(self.client.patch('/api/sessions/9999', json={'criticality_score': 10}).status_code, 404)
        cleared = self.client.patch(f'/api/sessions/{session_id}', json={'criticality_score': ''})
        self.assertIsNone(cleared.json['criticality_score'])
        self.assertEqual(dashboard.app.test_client().patch(f'/api/sessions/{session_id}', json={'criticality_score': 1}).status_code, 302)

    def test_question_criticality_round_trip_and_validation(self):
        created = self.client.post('/api/questions', json={'question': 'Q?', 'system_type': 'SAP', 'criticality_score': '80'})
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json['criticality_score'], 80)
        qid = created.json['id']
        self.assertEqual(self.client.put(f'/api/questions/{qid}', json={'criticality_score': 55}).json['criticality_score'], 55)
        self.assertEqual(self.client.put(f'/api/questions/{qid}', json={'criticality_score': 55.5}).status_code, 400)
        self.assertEqual(self.client.post('/api/questions', json={'question': 'X', 'criticality_score': 200}).status_code, 400)
        self.assertIsNone(self.client.put(f'/api/questions/{qid}', json={'criticality_score': ''}).json['criticality_score'])
        self.assertEqual(self.client.get('/api/questions').json[0]['criticality_score'], None)


    def test_overview_clusters_by_connector_and_orders_priority_queue(self):
        with Session(self.engine) as db:
            db.add_all([
                OnboardingSession(company='Beta', target_system='SAP ERP', system_type='SAP', criticality_score=90, completeness_score=60),
                OnboardingSession(company='Beta', target_system='Payroll DB', system_type='Target DB', criticality_score=90, completeness_score=40),
                OnboardingSession(company='Gamma', target_system='Corp AD', system_type='AD-Azure', criticality_score=50),
                OnboardingSession(company='Gamma', target_system='Mystery', system_type='Something else'),
            ])
            db.commit()
        data = self.client.get('/api/target-systems/overview').json
        clusters = {c['key']: c for c in data['clusters']}
        self.assertEqual(clusters['ldap']['systems'], 1)          # setUp session
        self.assertEqual(clusters['ldap']['in_progress'], 2)      # 'active' + 'saving' checkpoints
        self.assertEqual(clusters['generic']['systems'], 1)       # unknown type falls back to Generic
        self.assertEqual(clusters['sap']['critical'], 1)
        self.assertEqual(clusters['ad']['critical'], 0)
        self.assertEqual(clusters['ad']['avg_criticality'], 50)
        self.assertEqual(data['totals'], {'systems': 5, 'critical': 2, 'unscored': 2, 'in_progress': 2, 'clients': 3,
                                          'clients_in_progress': 1, 'clients_ready': 0, 'clients_designed': 0,
                                          'systems_to_act_on': 5, 'stalled': 0, 'designs_outdated': 0})
        order = [s['target_system'] for s in data['priority']]
        # Same criticality: the less complete system comes first; unscored last.
        self.assertEqual(order[:3], ['Payroll DB', 'SAP ERP', 'Corp AD'])
        self.assertEqual({s['criticality_score'] for s in data['priority'][3:]}, {None})
        self.assertEqual([c['key'] for c in data['clusters']][:2], ['sap', 'db'])
        self.assertEqual(dashboard.app.test_client().get('/api/target-systems/overview').status_code, 302)

    def test_interview_lists_filter_by_client_connector_criticality_and_attention(self):
        with Session(self.engine) as db:
            db.add_all([
                OnboardingSession(company='Beta  Corp', target_system='SAP ERP', system_type='SAP', criticality_score=90),
                OnboardingSession(company='beta corp', target_system='Payroll DB', system_type='Target DB', suggested_criticality=50),
                OnboardingSession(company='Gamma', target_system='Corp AD', system_type='AD-Azure', criticality_score=10),
            ])
            db.add(OnboardingChatCheckpoint(thread_id='beta-live', owner='dave', progress=10, state_json=json.dumps(
                dict(company='Beta Corp', system='HR LDAP', system_type='LDAP', step='conversational_chat'))))
            db.commit()

        def names(url):
            body = self.client.get(url).json
            return [row['target_system'] for row in (body['items'] if isinstance(body, dict) else body)]

        # Client match ignores case and repeated spaces; it applies to both lists.
        self.assertEqual(sorted(names('/api/sessions?company=BETA%20CORP')), ['Payroll DB', 'SAP ERP'])
        self.assertEqual(names('/api/interviews/in-progress?company=beta corp'), ['HR LDAP'])
        self.assertEqual(names('/api/sessions?q=payroll'), ['Payroll DB'])
        self.assertEqual(names('/api/sessions?connector=sap'), ['SAP ERP'])
        self.assertEqual(sorted(names('/api/interviews/in-progress?connector=ldap')), ['HR', 'HR', 'HR LDAP'])
        # Criticality bands use the criticality in force (manual, else suggested).
        self.assertEqual(names('/api/sessions?crit=high'), ['SAP ERP'])
        self.assertEqual(names('/api/sessions?crit=medium'), ['Payroll DB'])
        self.assertEqual(names('/api/sessions?crit=low'), ['Corp AD'])
        self.assertEqual(names('/api/sessions?crit=unset'), ['HR'])
        # In-progress interviews have no criticality yet: those filters do not narrow them.
        self.assertEqual(len(names('/api/interviews/in-progress?crit=high')), 3)
        paged = self.client.get('/api/sessions?page=1&page_size=10&sort=priority').json
        self.assertEqual([r['target_system'] for r in paged['items']][:3], ['SAP ERP', 'Payroll DB', 'Corp AD'])
        self.assertEqual(paged['total'], 4)
        self.assertEqual(names('/api/sessions?sort=company')[0], 'HR')  # ACME first

        with Session(self.engine) as db:
            s = db.query(OnboardingSession).filter_by(target_system='Corp AD').one()
            s.answer_review = {'items': [{'question': 'Q?', 'status': 'vague', 'reason': 'unclear'}]}
            db.commit()
        self.assertEqual(names('/api/sessions?attention=1'), ['Corp AD'])

        for bad in ('connector=oracle', 'crit=extreme', 'sort=random'):
            self.assertEqual(self.client.get('/api/sessions?' + bad).status_code, 400)

    def test_overview_groups_clients_and_counts_admin_actions(self):
        reviewed = {'reviewed_at': '2026-12-01T00:00:00', 'items': []}
        with Session(self.engine) as db:
            db.query(OnboardingSession).delete()
            db.query(OnboardingChatCheckpoint).delete()
            db.add_all([
                # Ready: reviewed, confirmed criticality, nothing open.
                OnboardingSession(company='Ready Co', target_system='AD', system_type='AD-Azure', criticality_score=30, answer_review=reviewed),
                # Review: one system is fine, the other has a suggestion to confirm and a vague answer.
                OnboardingSession(company='Busy  Co', target_system='SAP', system_type='SAP', criticality_score=80, answer_review=reviewed),
                OnboardingSession(company='busy co', target_system='DB', system_type='Target DB', suggested_criticality=95, answer_review={
                    'reviewed_at': '2026-12-01T00:00:00', 'items': [{'question': 'Q?', 'status': 'vague', 'reason': 'x'}]}),
                # In progress: a completed, settled system plus one interview still running.
                OnboardingSession(company='Live Co', target_system='LDAP', system_type='LDAP', criticality_score=10, answer_review=reviewed),
                OnboardingSession(company='New Co', target_system='Never reviewed', system_type='SAP'),
            ])
            db.add(OnboardingChatCheckpoint(thread_id='live', owner='x', progress=50, state_json=json.dumps(
                dict(company='Live Co', system='HR', system_type='Generic', step='conversational_chat'))))
            db.commit()
        data = self.client.get('/api/target-systems/overview').json
        clients = {c['company']: c for c in data['clients']}
        self.assertEqual(set(clients), {'Ready Co', 'Busy Co', 'Live Co', 'New Co'})
        busy = clients['Busy Co']
        self.assertEqual((busy['systems'], busy['critical'], busy['max_criticality'], busy['open_points'], busy['to_act_on']), (2, 2, 95, 1, 1))
        self.assertEqual(busy['connectors'], ['sap', 'db'])
        self.assertEqual({k: c['status'] for k, c in clients.items()},
                         {'Ready Co': 'ready', 'Busy Co': 'review', 'Live Co': 'in_progress', 'New Co': 'review'})
        self.assertEqual(clients['Live Co']['connectors'], ['ldap', 'generic'])
        self.assertEqual(data['clients'][0]['company'], 'Busy Co')  # critical systems first
        self.assertEqual(data['actions'], {'review': 1, 'confirm': 1, 'owner': 0, 'clarify': 1})
        self.assertEqual(data['totals']['systems_to_act_on'], 2)
        self.assertEqual(data['in_progress'][0]['thread_id'], 'live')
        names = lambda todo: sorted(r['target_system'] for r in self.client.get('/api/sessions?todo=' + todo).json)
        self.assertEqual(names('review'), ['Never reviewed'])
        self.assertEqual(names('confirm'), ['DB'])
        self.assertEqual(names('clarify'), ['DB'])
        self.assertEqual(names('any'), ['DB', 'Never reviewed'])
        self.assertEqual(self.client.get('/api/sessions?todo=nope').status_code, 400)

    def test_checkpoint_activity_orders_in_progress_and_flags_stalled_chats(self):
        from datetime import datetime, timedelta
        from sqlalchemy import update
        with Session(self.engine) as db:
            # A Core update, as the chat does, refreshes the last activity by itself.
            db.execute(update(OnboardingChatCheckpoint).where(OnboardingChatCheckpoint.thread_id == 'active').values(progress=40))
            db.get(OnboardingChatCheckpoint, 'saving').updated_at = datetime.utcnow() - timedelta(days=dashboard.STALLED_DAYS + 1)
            db.commit()
            self.assertGreater(db.get(OnboardingChatCheckpoint, 'active').updated_at, datetime.utcnow() - timedelta(minutes=1))
        rows = self.client.get('/api/interviews/in-progress').json
        self.assertEqual([r['thread_id'] for r in rows], ['active', 'saving'])  # latest activity first
        self.assertEqual([r['stalled'] for r in rows], [False, True])
        self.assertTrue(rows[0]['updated_at'].endswith('+00:00'))
        stalled = self.client.get('/api/interviews/in-progress?stalled=1').json
        self.assertEqual([r['thread_id'] for r in stalled], ['saving'])
        overview = self.client.get('/api/target-systems/overview').json
        self.assertEqual(overview['totals']['stalled'], 1)
        self.assertEqual(overview['clients'][0]['stalled'], 1)
        # Checkpoints saved before the column existed: activity unknown, never called stalled.
        with Session(self.engine) as db:
            db.get(OnboardingChatCheckpoint, 'saving').updated_at = None
            db.commit()
        self.assertEqual(self.client.get('/api/interviews/in-progress?stalled=1').json, [])

    def test_design_date_and_outdated_after_owner_answer_or_review(self):
        from datetime import datetime, timedelta
        reviewed = {'reviewed_at': '2026-12-01T10:00:00+00:00', 'items': []}
        with Session(self.engine) as db:
            s = db.query(OnboardingSession).one()
            s.criticality_score, s.answer_review = 20, reviewed
            s.design_generated_at = datetime(2026, 12, 2, 9, 0)
            db.query(OnboardingChatCheckpoint).delete()
            db.commit()
            session_id = s.id
        row = self.client.get('/api/sessions').json[0]
        self.assertEqual((row['design_generated_at'], row['design_outdated']), ('2026-12-02T09:00:00+00:00', False))
        overview = self.client.get('/api/target-systems/overview').json
        self.assertEqual(overview['clients'][0]['status'], 'designed')
        self.assertEqual(overview['totals']['clients_designed'], 1)

        with Session(self.engine) as db:
            s = db.get(OnboardingSession, session_id)
            s.owner_answers = {'Q?': {'answer': 'new', 'updated_at': '2026-12-03T08:00:00+01:00'}}
            db.commit()
        self.assertTrue(self.client.get(f'/api/sessions/{session_id}').json['design_outdated'])
        overview = self.client.get('/api/target-systems/overview').json
        # The owner answer is not reviewed yet, so the client is back to review; the design is out of date.
        self.assertEqual(overview['clients'][0]['designs_outdated'], 1)
        self.assertEqual(overview['totals']['designs_outdated'], 1)

    def test_facets_list_each_client_once_including_in_progress(self):
        with Session(self.engine) as db:
            db.add(OnboardingSession(company='acme', target_system='CRM', system_type='SAP'))
            db.add(OnboardingChatCheckpoint(thread_id='zeta', owner='eve', progress=5, state_json=json.dumps(
                dict(company='Zeta', system='X', system_type='SAP', step='conversational_chat'))))
            db.commit()
        facets = self.client.get('/api/interviews/facets').json
        self.assertEqual(facets['companies'], ['ACME', 'Zeta'])
        self.assertIn({'key': 'sap', 'label': 'SAP', 'tag': 'SAP', 'system_types': ['SAP']}, facets['connectors'])
        self.assertEqual(dashboard.app.test_client().get('/api/interviews/facets').status_code, 302)

    def test_every_page_can_open_the_interview_dialog(self):
        for url in ('/', '/interviews', '/clients', '/questions'):
            body = self.client.get(url).data
            self.assertIn(b'id="sessionModal"', body, url)
            self.assertIn(b'interview-details.js', body, url)

    def test_owner_is_only_in_the_detail_view(self):
        with Session(self.engine) as db:
            s = db.query(OnboardingSession).first()
            s.owner, s.thread_id = 'alice', 'done'
            db.commit()
            session_id = s.id
        self.assertEqual(self.client.get(f'/api/sessions/{session_id}').json['owner'], 'alice')
        self.assertNotIn('owner', self.client.get('/api/sessions').json[0])

class CompletenessScoreTests(TestCase):
    def setUp(self):
        import scoring
        self.ns = vars(scoring)

    def test_missing_critical_answers_weigh_more(self):
        score = self.ns['calculate_completeness_score']
        questions = ['Critical?', 'Minor?']
        weights = {'Critical?': 90, 'Minor?': 10}
        self.assertEqual(score(questions, {'Critical?': 'yes'}, weights), 90.0)
        self.assertEqual(score(questions, {'Minor?': {'answer': 'ok'}}, weights), 10.0)
        self.assertEqual(score(questions, {'Critical?': 'a', 'Minor?': 'b'}, weights), 100.0)
        # Unweighted questions use the default weight.
        self.assertEqual(score(questions, {'Critical?': 'a'}, {}), 50.0)
        self.assertEqual(score(questions, {'Critical?': '  '}, weights), 0.0)
        self.assertIsNone(score([], {}, {}))
        self.assertIsNone(score(questions, {}, {'Critical?': 0, 'Minor?': 0}))
