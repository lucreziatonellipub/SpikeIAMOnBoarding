"""Solution Design generation: prompt mapping, Word rendering, single and combined routes."""
import io
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import patch

import docx
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import admin_dashboard as dashboard
import solution_design_docx as sd_docx
from models import OnboardingChatCheckpoint, OnboardingSession, Question

LLM_MARKDOWN = """# Current State (As-Is)

The directory has **two** domains: `CORP` and `EXT`.

- Domains:
    - `corp.example.test`
        - trusted by EXT
    - `ext.example.test`
- Sync: every 15 minutes

1. First step
2. Second step

## `CORP` layout

| Attribute | Rule |
|---|---|
| `sAMAccountName` | first initial + surname |
| Manager | [TO BE DEFINED] |
"""


def texts(document):
    return [(p.style.name, p.text) for p in document.paragraphs if p.text.strip()]


class RendererTests(TestCase):
    def test_markdown_becomes_clean_word_structure(self):
        doc = sd_docx.new_document('ACME - IGA - Solution Design', 'HR', [('Company', 'ACME')])
        sd_docx.add_markdown(doc, LLM_MARKDOWN, heading_offset=1)
        body = texts(doc)
        self.assertIn(('Heading 2', 'Current State (As-Is)'), body)        # offset applied
        self.assertIn(('Heading 3', 'CORP layout'), body)                  # no backticks in headings
        self.assertIn(('List Bullet 2', 'corp.example.test'), body)
        self.assertIn(('List Bullet 3', 'trusted by EXT'), body)           # 4-space nesting kept
        self.assertIn(('Normal', '2.\tSecond step'), body)
        joined = '\n'.join(t for _, t in body)
        self.assertNotIn('**', joined)
        self.assertNotIn('`', joined)
        table = doc.tables[-1]
        self.assertEqual([c.text for c in table.rows[0].cells], ['Attribute', 'Rule'])
        manager = table.rows[2].cells[1].paragraphs[0].runs[0]
        self.assertTrue(manager.italic)                                    # gaps are highlighted
        self.assertIsNotNone(manager._r.rPr.find('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}shd'))

    def test_open_points_table_only_lists_unclear_answers(self):
        doc = docx.Document()
        sd_docx.add_open_points(doc, [
            {'question': 'Q1', 'status': 'clear'},
            {'question': 'Q2', 'status': 'vague', 'reason': 'why', 'follow_up': 'ask'},
        ])
        self.assertEqual(len(doc.tables), 1)
        self.assertEqual([c.text for c in doc.tables[0].rows[1].cells], ['1', 'Q2', 'why', 'ask'])
        empty = docx.Document()
        sd_docx.add_open_points(empty, [{'question': 'Q1', 'status': 'clear'}])
        self.assertEqual(len(empty.tables), 0)


class PromptTests(TestCase):
    def prompt(self, system_type, scope='full'):
        s = OnboardingSession(company='ACME', target_system='X', system_type=system_type,
                              collected_data_original={'Q?': 'A'})
        return dashboard._build_llm_prompt(s, scope=scope)

    def test_each_system_type_gets_its_own_mapping(self):
        self.assertIn('MAPPING FOR AD-Azure', self.prompt('AD-Azure'))
        self.assertNotIn('MAPPING FOR Generic', self.prompt('AD-Azure'))
        self.assertIn('MAPPING FOR LDAP', self.prompt('LDAP'))
        self.assertIn('MAPPING FOR Target DB', self.prompt('Target DB'))
        self.assertIn('MAPPING FOR Generic', self.prompt('Something else'))

    def test_system_scope_only_for_combined_document(self):
        self.assertNotIn('SINGLE TARGET SYSTEM CHAPTER', self.prompt('LDAP'))
        self.assertIn('SINGLE TARGET SYSTEM CHAPTER', self.prompt('LDAP', scope='system'))


class GenerationRouteTests(TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        for table in (OnboardingChatCheckpoint.__table__, OnboardingSession.__table__, Question.__table__):
            table.create(self.engine)
        with Session(self.engine) as db:
            db.add_all([
                OnboardingSession(company='ACME', target_system='Corp AD', system_type='AD-Azure',
                                  collected_data_original={'Q?': 'A'},
                                  answer_review={'items': [{'question': 'Q?', 'status': 'partial',
                                                            'reason': 'r', 'follow_up': 'f'}]}),
                OnboardingSession(company='ACME', target_system='HR DB', system_type='Target DB',
                                  collected_data_original={'Q?': 'A'}),
                OnboardingSession(company='Empty', target_system='Nothing', system_type='LDAP'),
            ])
            db.commit()

        @contextmanager
        def test_db():
            with Session(self.engine) as db:
                yield db

        self.prompts = []

        def fake_llm(prompt, system_message=None, json_mode=False):
            self.prompts.append(prompt)
            return LLM_MARKDOWN

        for target, value in (('get_db', test_db), ('_call_llm', fake_llm)):
            patcher = patch.object(dashboard, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        dashboard.app.config['ENSURE_SCHEMA'] = False
        self.client = dashboard.app.test_client()
        with self.client.session_transaction() as session:
            session['authenticated'] = True

    def test_single_design_has_cover_content_and_open_points(self):
        response = self.client.post('/api/generate-solution-design/1')
        self.assertEqual(response.status_code, 200)
        self.assertIn('ACME_IGA_Solution_Design_Corp_AD.docx', response.headers['Content-Disposition'])
        doc = docx.Document(io.BytesIO(response.data))
        headings = [t for s, t in texts(doc) if s.startswith('Heading')]
        self.assertIn('Current State (As-Is)', headings)
        self.assertIn('Open points with the target system owner', headings)
        self.assertEqual(headings[-1], 'Appendix: Onboarding Interview Record')
        self.assertEqual([c.text for c in doc.tables[-1].rows[1].cells], ['1', 'Q?', 'A'])
        self.assertEqual(response.headers['X-Interview-Facts'], '0/0')
        generated = {row['target_system']: row['design_generated_at'] for row in self.client.get('/api/sessions').json}
        self.assertIsNotNone(generated['Corp AD'])
        self.assertIsNone(generated['HR DB'])  # only the generated system is marked
        self.assertEqual(self.client.post('/api/generate-solution-design/3').status_code, 400)
        self.assertEqual(self.client.post('/api/generate-solution-design/99').status_code, 404)

    def test_combined_design_writes_shared_sections_once_and_one_chapter_per_system(self):
        response = self.client.post('/api/generate-all-solution-designs', json={'company': 'ACME'})
        self.assertEqual(response.status_code, 200)
        doc = docx.Document(io.BytesIO(response.data))
        h1 = [t for s, t in texts(doc) if s == 'Heading 1']
        self.assertEqual(h1.count('Purpose of the Document'), 1)
        self.assertIn('Corp AD (AD-Azure)', h1)
        self.assertIn('HR DB (Target DB)', h1)
        self.assertEqual(h1[-1], 'Appendix: Onboarding Interview Records')
        self.assertEqual(len(self.prompts), 2)
        self.assertTrue(all('SINGLE TARGET SYSTEM CHAPTER' in p for p in self.prompts))
        generated = {row['target_system']: row['design_generated_at'] for row in self.client.get('/api/sessions').json}
        self.assertIsNotNone(generated['Corp AD'])
        self.assertIsNotNone(generated['HR DB'])
        self.assertIsNone(generated['Nothing'])  # other clients are untouched
        self.assertEqual(self.client.post('/api/generate-all-solution-designs', json={}).status_code, 400)
        self.assertEqual(self.client.post('/api/generate-all-solution-designs', json={'company': 'Nobody'}).status_code, 404)
        self.assertEqual(self.client.post('/api/generate-all-solution-designs', json={'company': 'Empty'}).status_code, 400)
