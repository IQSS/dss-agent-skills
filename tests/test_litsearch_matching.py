"""Registry formatting that must not count as a mismatch, and transient failures that must be retried."""
import email.message
import http.client
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

import test_helpers

verify = test_helpers.verify


class LiteratureRun(unittest.TestCase):
    """The run fixture from test_helpers, without re-running its tests."""
    setUp = test_helpers.LiteratureRun.setUp
    write_evidence = test_helpers.LiteratureRun.write_evidence
    write_screening = test_helpers.LiteratureRun.write_screening
    write_bibliography = test_helpers.LiteratureRun.write_bibliography
    check = test_helpers.LiteratureRun.check


ATOM = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/{id}</id><title>{title}</title>'
        '<author><name>Jane Smith</name></author><published>2006-08-29</published></entry></feed>')


class RegistryFormatting(LiteratureRun):
    def found(self, **fields):
        return {**self.checked_source, "title": self.row["title"], "author": "Smith", "year": 2024, **fields}

    def test_markup_in_a_registry_title_is_ignored(self):
        title = 'Adjusted <mml:math xmlns:mml="http://www.w3.org/1998/Math/MathML"><mml:mi>p</mml:mi></mml:math>-values'
        self.assertEqual(verify.normalise(title), "adjusted p values")
        self.write_evidence([dict(self.row, title="Adjusted p-values")])
        with patch.object(verify, "fetch", return_value=self.found(title=title)):
            self.assertEqual(self.check(offline=False), ([], []))

    def test_subtitle_stored_separately_still_matches(self):
        self.write_evidence([dict(self.row, title="Heat exposure and birthweight: A cohort study of urban births")])
        with patch.object(verify, "fetch", return_value=self.found(subtitle="A cohort study of urban births")):
            self.assertEqual(self.check(offline=False), ([], []))

    def test_subtitle_does_not_rescue_a_different_title(self):
        self.write_evidence([dict(self.row, title="Rainfall and crop yields: A cohort study of urban births")])
        with patch.object(verify, "fetch", return_value=self.found(subtitle="A cohort study of urban births")):
            self.assertTrue(any("title does not match" in p for p in self.check(offline=False)[0]))

    def test_crossref_subtitle_is_returned(self):
        record = {"message": {"title": ["Heat exposure"], "subtitle": ["A cohort study"], "author": [{"family": "Smith"}],
                              "issued": {"date-parts": [[2024]]}}}
        with patch.object(verify, "get", return_value=json.dumps(record).encode()):
            self.assertEqual(verify.fetch(self.row["id"], None)["subtitle"], "A cohort study")

    def crossref_authors(self, authors):
        record = {"message": {"title": [self.row["title"]], "author": authors, "issued": {"date-parts": [[2024]]}}}
        with patch.object(verify, "get", return_value=json.dumps(record).encode()):
            return verify.fetch(self.row["id"], None)

    def test_person_marked_first_beside_a_consortium_matches(self):
        found = self.crossref_authors([{"name": "On behalf of the Example Consortium", "sequence": "first"},
                                       {"given": "Jane", "family": "Smith", "sequence": "first"}])
        self.assertEqual(found["lead_author"], "Smith")
        with patch.object(verify, "fetch", return_value={**found, **self.checked_source}):
            self.assertEqual(self.check(offline=False), ([], []))

    def test_later_coauthor_is_not_the_first_author(self):
        found = self.crossref_authors([{"name": "Example Consortium", "sequence": "first"},
                                       {"given": "Jane", "family": "Smith", "sequence": "additional"}])
        self.assertNotIn("lead_author", found)
        with patch.object(verify, "fetch", return_value={**found, **self.checked_source}):
            self.assertTrue(any("first author" in p for p in self.check(offline=False)[0]))

    def test_full_name_in_the_family_field_matches_the_surname(self):
        with patch.object(verify, "fetch", return_value=self.found(author="Jane Smith")):
            self.assertEqual(self.check(offline=False), ([], []))

    def test_full_name_in_the_family_field_still_rejects_another_author(self):
        self.write_evidence([dict(self.row, author="Jones")])
        with patch.object(verify, "fetch", return_value=self.found(author="Jane Smith")):
            self.assertTrue(any("first author" in p for p in self.check(offline=False)[0]))


class OldStyleArxiv(LiteratureRun):
    def test_old_style_identifiers_are_supported(self):
        for ident in ("math/0608713", "arXiv:hep-th/9901001v2", "math.ST/0608713"):
            with self.subTest(ident=ident):
                self.assertTrue(verify.ARXIV.fullmatch(ident))
        self.assertFalse(verify.ARXIV.fullmatch("math/06087"))
        self.assertIn("math/0608713v1", verify.bibliography_ids("UR  - https://arxiv.org/abs/math/0608713v1", ".ris"))

    def test_old_style_identifier_resolves(self):
        atom = ATOM.format(id="math/0608713v1", title="A title").encode()
        with patch.object(verify, "get", return_value=atom) as get:
            found = verify.fetch("math/0608713", None)
        self.assertIn("id_list=math/0608713", get.call_args.args[0])
        self.assertEqual(found["author"], "Smith")

    def test_a_different_returned_record_is_rejected(self):
        atom = ATOM.format(id="math/0611108v1", title="A title").encode()
        with patch.object(verify, "get", return_value=atom):
            self.assertIsNone(verify.fetch("math/0608713", None))

    def test_old_style_run_passes(self):
        row = dict(self.row, id="math/0608713", source="arxiv")
        self.write_evidence([row])
        self.write_screening([dict(id=row["id"], decision="included", stage="abstract")])
        self.write_bibliography([row["id"]])
        found = {"retraction": verify.RetractionCheck("arXiv"), "title": row["title"], "author": "Smith", "year": 2024}
        with patch.object(verify, "fetch", return_value=found):
            self.assertEqual(self.check(offline=False), ([], []))


class Retries(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(verify.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def response(self, body):
        return io.BytesIO(body)

    def test_truncated_and_dropped_responses_are_retried(self):
        class Truncated(io.BytesIO):
            def read(self, *args):
                raise http.client.IncompleteRead(b"partial")

        failures = [Truncated(), http.client.RemoteDisconnected("closed")]
        with patch.object(verify.urllib.request, "urlopen", side_effect=failures + [self.response(b"ok")]):
            self.assertEqual(verify.get("https://api.crossref.org/works/10.1234/x"), b"ok")

    def test_rate_limit_honors_retry_after(self):
        headers = email.message.Message()
        headers["Retry-After"] = "7"
        limited = urllib.error.HTTPError("https://api.crossref.org", 429, "Too Many Requests", headers, io.BytesIO())
        with patch.object(verify.urllib.request, "urlopen", side_effect=[limited, self.response(b"ok")]):
            self.assertEqual(verify.get("https://api.crossref.org/works/10.1234/x"), b"ok")
        self.assertEqual(self.sleep.call_args.args[0], 7.0)

    def test_persistent_failure_is_unreachable_not_missing(self):
        with patch.object(verify.urllib.request, "urlopen", side_effect=ConnectionResetError("reset")):
            with self.assertRaises(verify.Unreachable):
                verify.get("https://api.crossref.org/works/10.1234/x")

    def test_arxiv_requests_are_spaced(self):
        verify._last_arxiv_request = 0.0
        with patch.object(verify.time, "monotonic", side_effect=[100.0, 100.0, 101.0, 104.0]), \
                patch.object(verify.urllib.request, "urlopen", side_effect=[self.response(b"a"), self.response(b"b")]):
            verify.get("https://export.arxiv.org/api/query?id_list=1")
            verify.get("https://export.arxiv.org/api/query?id_list=2")
        self.assertAlmostEqual(self.sleep.call_args.args[0], 2.0)


if __name__ == "__main__":
    unittest.main()
