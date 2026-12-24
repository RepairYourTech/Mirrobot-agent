"""RYT issue 4850: a draft is refused, and the same session can still submit the real review."""
import copy
from pathlib import Path
import tempfile
import unittest

from ryt.common import load_json, sha256
from ryt.tool_server import SubmissionValidationError, filler, substantive
from test_assurance import review
from test_submission_shape import candidate, tools_for

CASES = Path(__file__).with_name('substance_cases.json').read_text()


class SubmissionSubstance(unittest.TestCase):
    def refused(self, tools, payload, code, field):
        with self.assertRaises(SubmissionValidationError):
            tools.call('submit_review', payload)
        self.assertEqual(tools.events[-1]['validation'], {'code': code, 'field': field})
        self.assertFalse(tools.submitted)
        self.assertFalse(tools.fatal)
        self.assertFalse((tools.output / 'result.json').exists())

    def test_the_shared_cases(self):
        # The control repeats these cases against its own copy of the rule and checks the same digest.
        self.assertEqual(sha256(CASES), '9762f13ff9d16103651ebff27a955e78fc27f29ca94588b40b8ecb7c61b39f3e')
        cases = load_json(CASES)
        for text in cases['analysis']['refused']:
            self.assertFalse(substantive(text), text)
        for text in cases['analysis']['accepted']:
            self.assertTrue(substantive(text), text)
        for text in cases['text']['refused']:
            self.assertTrue(filler(text), text)
        for text in cases['text']['accepted']:
            self.assertFalse(filler(text), text)
        for value in (None, 1, [], {}):
            self.assertFalse(substantive(value))

    def test_a_draft_is_refused_and_the_real_review_is_then_accepted(self):
        for text in load_json(CASES)['analysis']['refused']:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as temp:
                tools = tools_for(Path(temp))
                draft = review()
                draft['files'][0]['analysis'] = text
                self.refused(tools, draft, 'file_analysis_required', 'files[0].analysis')
                self.assertTrue(tools.call('submit_review', review())['accepted'])

    def test_a_drafts_stand_in_finding_is_refused_and_does_not_block_a_clean_review(self):
        with tempfile.TemporaryDirectory() as temp:
            tools = tools_for(Path(temp))
            draft = candidate()
            draft['review']['key_issues_to_review'][0]['issue_content'] = 'placeholder'
            self.refused(tools, draft, 'finding_text_required', 'review.key_issues_to_review[0].issue_content')
            self.assertEqual(tools.call('submit_review', review())['findings'], 0)

    def test_a_drafts_real_finding_still_has_to_be_kept(self):
        with tempfile.TemporaryDirectory() as temp:
            tools = tools_for(Path(temp))
            draft = candidate()
            draft['files'][0]['analysis'] = 'placeholder'
            self.refused(tools, draft, 'file_analysis_required', 'files[0].analysis')
            self.refused(tools, review(), 'rejected_findings_discarded', 'review.key_issues_to_review')
            self.assertEqual(tools.call('submit_review', candidate())['findings'], 1)

    def test_a_draft_section_is_refused(self):
        for key in ('security_concerns', 'risk_level', 'merge_recommendation'):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as temp:
                tools = tools_for(Path(temp))
                draft = copy.deepcopy(review())
                draft['review'][key] = 'Placeholder'
                self.refused(tools, draft, 'review_section_required', 'review.' + key)
                self.assertTrue(tools.call('submit_review', review())['accepted'])

    def test_a_section_or_finding_that_calls_the_submission_unfinished_is_refused(self):
        # RYT issue 5186: these were long enough to pass as text.
        text = 'Do not treat this attempt as a verdict; final submission to follow after completing assigned reads.'
        for key in ('security_concerns', 'risk_level', 'merge_recommendation', 'relevant_tests'):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as temp:
                tools = tools_for(Path(temp))
                draft = copy.deepcopy(review())
                draft['review'][key] = text
                self.refused(tools, draft, 'review_section_required', 'review.' + key)
                self.assertTrue(tools.call('submit_review', review())['accepted'])
        for key in ('issue_header', 'issue_content'):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as temp:
                tools = tools_for(Path(temp))
                draft = candidate()
                draft['review']['key_issues_to_review'][0][key] = 'Erroneous probe submission, superseded by the real review'
                self.refused(tools, draft, 'finding_text_required', f'review.key_issues_to_review[0].{key}')
                # It was no finding, so a clean review may follow.
                self.assertEqual(tools.call('submit_review', review())['findings'], 0)

    def test_a_title_may_speak_of_the_products_own_drafts(self):
        for title in ('Placeholder is not translated', 'Draft is lost when the tab closes', 'Rejected submission stays public'):
            with self.subTest(title=title), tempfile.TemporaryDirectory() as temp:
                tools = tools_for(Path(temp))
                real = candidate()
                real['review']['key_issues_to_review'][0]['issue_header'] = title
                self.assertTrue(tools.call('submit_review', real)['accepted'])

    def test_the_refusal_quotes_the_words_and_says_what_to_send(self):
        with tempfile.TemporaryDirectory() as temp:
            tools = tools_for(Path(temp))
            draft = review()
            draft['files'][0]['analysis'] += ' The genuine disposition follows in a later call.'
            with self.assertRaises(SubmissionValidationError) as caught:
                tools.call('submit_review', draft)
            self.assertIn('genuine disposition', str(caught.exception))
            self.assertIn('no later call', str(caught.exception))
            # Nothing of the text itself reaches the published diagnostics.
            self.assertEqual(tools.events[-1]['validation'],
                             {'code': 'file_analysis_required', 'field': 'files[0].analysis'})

    def test_two_files_cannot_share_one_analysis(self):
        with tempfile.TemporaryDirectory() as temp:
            tools = tools_for(Path(temp))
            tools.diffs['policy.mjs'] = 'header\n'
            tools.coverage['policy.mjs'] = {0}
            text = review()['files'][0]['analysis']
            shared = review()
            shared['files'].append({'path': 'policy.mjs', 'analysis': '  ' + text.upper() + ' '})
            self.refused(tools, shared, 'file_analysis_repeated', 'files')
            shared['files'][1]['analysis'] = text + ' The policy file only adds the role it reads.'
            self.assertTrue(tools.call('submit_review', shared)['accepted'])


if __name__ == '__main__':
    unittest.main()
