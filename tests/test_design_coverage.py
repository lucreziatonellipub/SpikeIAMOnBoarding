"""Interview coverage of a generated Solution Design: fact extraction, matching, repair."""
import json
from unittest import TestCase

from design_coverage import _present, complete_design, coverage, extract_facts, insert_additions, _norm


class ExtractTests(TestCase):
    def test_keeps_technical_tokens_and_drops_prose(self):
        facts = extract_facts("Yes. The login svc_iga_pfs reaches SQLCL-PRD02 on TCP 1433; "
                              "about 2,300 users, codes SP, LI and dbo.usp_PFS_ResetPassword.")
        for expected in ('svc_iga_pfs', 'SQLCL-PRD02', 'TCP', '1433', '2300', 'SP', 'LI',
                         'dbo.usp_PFS_ResetPassword'):
            self.assertIn(expected, facts)
        for prose in ('Yes', 'The', 'login', 'users', 'and'):
            self.assertNotIn(prose, facts)

    def test_matching_is_whole_token(self):
        text = _norm("Shipyards: La Spezia. Port 14330. Prefix `PFS_SUPP_*` and TST_ profiles; c / countryCode.")
        self.assertFalse(_present('SP', text))           # not inside "spezia"
        self.assertFalse(_present('1433', text))         # not inside 14330
        self.assertTrue(_present('PFS_SUPP', text))      # prefix pattern
        self.assertTrue(_present('TST', text))
        self.assertTrue(_present('c/countryCode', text))  # compound written with spaces


class RepairTests(TestCase):
    ANSWERS = {'Port?': 'TCP 1433 on SQLCL-PRD02', 'Owner?': 'The IT team'}
    DRAFT = "# Connectivity\n\n- **Port:** 1433\n\n# Security\n\n- Encrypted\n"

    def test_coverage_reports_missing_facts(self):
        report = coverage(self.ANSWERS, self.DRAFT)
        self.assertEqual(report['missing'][0]['missing'], ['TCP', 'SQLCL-PRD02'])
        self.assertLess(report['percent'], 100)

    def test_additions_go_to_the_end_of_their_section_without_rewriting(self):
        out = insert_additions(self.DRAFT, [
            {'section': 'Connectivity', 'markdown': '- **Host:** SQLCL-PRD02'},
            {'section': 'Nope', 'markdown': '- orphan'},
            {'section': 'Security', 'markdown': '- Encrypted'},   # already there: skipped
        ])
        self.assertLess(out.index('SQLCL-PRD02'), out.index('# Security'))
        self.assertTrue(out.rstrip().endswith('- orphan'))
        self.assertIn('# Additional Interview Details', out)
        self.assertEqual(out.count('- Encrypted'), 1)
        self.assertIn('- **Port:** 1433', out)

    def test_complete_design_repairs_until_covered(self):
        calls = []

        def llm(system, user):
            calls.append(json.loads(user))
            return json.dumps({'additions': [{'section': 'Connectivity',
                                              'markdown': '- **Endpoint:** SQLCL-PRD02, TCP 1433'}]})

        out, report = complete_design(self.DRAFT, self.ANSWERS, llm)
        self.assertEqual(report['percent'], 100.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['missing'][0]['missing_facts'], ['TCP', 'SQLCL-PRD02'])

    def test_failing_repair_keeps_the_draft(self):
        def llm(system, user):
            raise RuntimeError('down')

        out, report = complete_design(self.DRAFT, self.ANSWERS, llm)
        self.assertEqual(out, self.DRAFT)
        self.assertLess(report['percent'], 100)
