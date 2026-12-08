"""Regression checks for literature verification and portable skill packaging."""
import csv
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = load("litsearch_verify", "litsearch/verify.py")
portability = load("portability", "scripts/check-self-contained.py")


class LiteratureRun(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name)
        self.checked_source = {"retraction": verify.RetractionCheck("Crossref")}
        self.row = dict(id="10.1234/example", title="Heat exposure and birthweight",
                        author="Smith", year="2024", evidence="abstract", source="crossref")
        for name in ("protocol.md", "unverified.md", "README.md"):
            (self.run / name).write_text("Test fixture\n", encoding="utf-8")
        (self.run / "raw").mkdir()
        (self.run / "raw/search.json").write_text("{}")
        (self.run / "queries.md").write_text("- Crossref; query=heat; [response](raw/search.json)\n")
        self.write_evidence([self.row])
        self.write_screening([dict(id=self.row["id"], decision="included", stage="abstract")])
        self.write_bibliography([self.row["id"]])

    def write_evidence(self, rows, fields=None):
        (self.run / "README.md").write_text(f"Verified inclusions: {len(rows)}\nRetrieval status: complete\n")
        with (self.run / "evidence.csv").open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields or list(self.row), extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)

    def write_screening(self, rows):
        with (self.run / "screening.csv").open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["id", "decision", "stage"])
            writer.writeheader()
            writer.writerows(rows)

    def write_bibliography(self, identifiers):
        bib, ris = [], []
        for index, ident in enumerate(identifiers):
            field = "doi" if verify.DOI.fullmatch(ident) else ("pmid" if verify.PMID.fullmatch(ident) else "eprint")
            bib.append("@article{ref%d, %s={%s}}" % (index, field, ident))
            ris.append("TY  - JOUR\n%s  - %s\nER  -" % ("DO" if field == "doi" else "AN", ident))
        (self.run / "references.bib").write_text("\n".join(bib))
        (self.run / "references.ris").write_text("\n".join(ris))

    def check(self, offline=True):
        return verify.check(self.run, None, 0.9, offline)

    def test_complete_run_with_matching_metadata(self):
        with patch.object(verify, "fetch", return_value={**self.checked_source, "title": self.row["title"], "author": "Smith", "year": 2024}):
            self.assertEqual(self.check(offline=False), ([], []))

    def test_missing_column_is_rejected(self):
        self.write_evidence([self.row], fields=["id", "evidence", "source"])
        problems, _ = self.check()
        self.assertTrue(any("missing required columns" in p for p in problems))

    def test_required_values_cannot_be_blank(self):
        for field in self.row:
            with self.subTest(field=field):
                self.write_evidence([dict(self.row, **{field: ""})])
                problems, _ = self.check()
                self.assertTrue(any("missing " + field in p for p in problems))

    def test_duplicate_and_bad_identifier_checked_offline(self):
        self.write_evidence([self.row, dict(self.row, id="10.1234/EXAMPLE")])
        self.assertTrue(any("also on line" in p for p in self.check()[0]))
        self.write_evidence([dict(self.row, id="not-an-identifier")])
        self.assertTrue(any("unsupported identifier" in p for p in self.check()[0]))

    def test_missing_source_metadata_remains_unchecked(self):
        with patch.object(verify, "fetch", return_value={**self.checked_source, "title": self.row["title"]}):
            problems, unchecked = self.check(offline=False)
        self.assertEqual(problems, [])
        self.assertTrue(any("missing author, year" in p for p in unchecked))

    def test_unreachable_and_malformed_sources_are_not_verified(self):
        for error in (verify.Unreachable("offline"), json.JSONDecodeError("bad response", "?", 0)):
            with self.subTest(error=type(error).__name__), patch.object(verify, "fetch", side_effect=error):
                problems, unchecked = self.check(offline=False)
                self.assertEqual(problems, [])
                self.assertTrue(unchecked)

    def test_unresolved_record_differs_from_network_failure(self):
        with patch.object(verify, "fetch", return_value=None):
            problems, unchecked = self.check(offline=False)
        self.assertTrue(any("does not resolve" in p for p in problems))
        self.assertEqual(unchecked, [])

    def test_title_author_and_year_mismatch_detected(self):
        with patch.object(verify, "fetch", return_value={**self.checked_source, "title": "A different paper", "author": "Jones", "year": 2020}):
            problems, _ = self.check(offline=False)
        self.assertTrue(any("title does not match" in p for p in problems))
        self.assertTrue(any("first author" in p for p in problems))
        self.assertTrue(any("year" in p for p in problems))

    def test_author_substring_is_not_a_match(self):
        self.write_evidence([dict(self.row, author="Smithson")])
        with patch.object(verify, "fetch", return_value={**self.checked_source, "title": self.row["title"], "author": "Smith", "year": 2024}):
            self.assertTrue(any("first author" in p for p in self.check(offline=False)[0]))

    def test_online_first_year_tolerance(self):
        with patch.object(verify, "fetch", return_value={**self.checked_source, "title": self.row["title"], "author": "Smith", "year": "2023"}):
            self.assertEqual(self.check(offline=False), ([], []))

    def test_all_identifier_types_required_in_both_bibliographies(self):
        ids = [self.row["id"], "12345678", "2401.01234v2"]
        self.write_evidence([dict(self.row, id=ident) for ident in ids])
        self.write_screening([dict(id=ident, decision="included", stage="abstract") for ident in ids])
        self.write_bibliography(ids)
        self.assertEqual(self.check(), ([], []))
        (self.run / "references.ris").write_text("TY  - JOUR\nDO  - " + ids[0] + "\nER  -\n")
        problems, _ = self.check()
        self.assertTrue(any("12345678" in p and "references.ris" in p for p in problems))
        self.assertTrue(any("2401.01234v2" in p and "references.ris" in p for p in problems))

    def test_numbers_inside_doi_are_not_extra_identifiers(self):
        text = "@article{x, doi={10.1234/2401.01234}, year={2024}}"
        self.assertEqual(verify.bibliography_ids(text, ".bib"), {"10.1234/2401.01234"})

    def test_queries_must_link_existing_response_within_raw(self):
        for target in ("raw/missing.json", "raw/../protocol.md"):
            with self.subTest(target=target):
                (self.run / "queries.md").write_text("- query=heat; [response](" + target + ")\n")
                self.assertTrue(any("missing or outside raw" in p for p in self.check()[0]))

    def test_screening_counts_and_zero_results(self):
        self.write_screening([dict(id=self.row["id"], decision="excluded", stage="abstract")])
        self.assertTrue(any("marks 0 records included" in p for p in self.check()[0]))
        self.write_evidence([])
        self.write_bibliography([])
        self.assertEqual(self.check(), ([], []))

    def test_screening_identity_and_repeated_bibliography(self):
        self.write_screening([dict(id="10.1234/different", decision="included", stage="abstract")])
        self.write_bibliography([self.row["id"], self.row["id"]])
        problems = self.check()[0]
        for message in ("included identifiers differ", "references.bib repeats", "references.ris repeats"):
            self.assertTrue(any(message in problem for problem in problems), problems)

    def test_failed_request_is_incomplete_until_recovered(self):
        queries = self.run / "queries.md"
        report = self.run / "README.md"
        success = queries.read_text()
        queries.write_text(success + "- PubMed; status=failed; reason=timeout\n")
        self.assertTrue(any("incomplete retrieval" in p for p in self.check()[0]))
        report.write_text(report.read_text().replace(": complete", ": incomplete"))
        self.assertEqual(self.check(), ([], []))
        queries.write_text(success + "- PubMed; status=recovered; [response](raw/search.json)\n")
        report.write_text(report.read_text().replace(": incomplete", ": complete"))
        self.assertEqual(self.check(), ([], []))
        report.write_text("The search yielded 12 inclusions.")
        self.assertTrue(any("Verified inclusions" in p for p in self.check()[0]))
        report.write_text("Verified inclusions: 12\nRetrieval status: complete\n")
        self.assertTrue(any("reports 12 inclusions" in p for p in self.check()[0]))

    def test_pmid_and_doi_for_chersich_count_once(self):
        identifiers = ["10.1136/bmj.m3811", "33148618"]
        self.write_evidence([dict(self.row, id=ident) for ident in identifiers])
        self.write_screening([dict(id=ident, decision="included", stage="abstract") for ident in identifiers])
        self.write_bibliography(identifiers)
        record = dict(self.checked_source, doi=identifiers[0], title=self.row["title"], author="Smith", year=2024)
        with patch.object(verify, "fetch", return_value=record):
            self.assertTrue(any("same paper" in p for p in self.check(offline=False)[0]))
            self.write_evidence([dict(self.row, id=identifiers[0])])
            self.write_screening([dict(id=identifiers[0], decision="included", stage="abstract"),
                                  dict(id=identifiers[1], decision="duplicate", stage="abstract")])
            self.write_bibliography(identifiers[:1])
            self.assertEqual(self.check(offline=False), ([], []))

    def test_offline_cli_does_not_claim_live_verification(self):
        result = subprocess.run([sys.executable, str(ROOT / "litsearch/verify.py"), str(self.run), "--offline"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("structure only", result.stdout)
        self.assertNotIn("every identifier resolved", result.stdout)

    def test_arxiv_requested_version_is_preserved(self):
        atom = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/abs/2401.01234v2</id><title>A title</title><author><name>Jane Smith</name></author><published>2024-01-03</published></entry></feed>'
        with patch.object(verify, "get", return_value=atom) as get:
            result = verify.fetch("arxiv:2401.01234v2", None)
        self.assertIn("id_list=2401.01234v2", get.call_args.args[0])
        self.assertEqual(result["author"], "Smith")

    def test_doi_falls_back_to_datacite(self):
        record = {"data": {"attributes": {"titles": [{"title": self.row["title"]}],
                  "creators": [{"familyName": "Smith"}], "publicationYear": 2024}}}
        with patch.object(verify, "get", side_effect=[b"", json.dumps(record).encode()]) as get:
            found = verify.fetch(self.row["id"], None)
        self.assertEqual(found["year"], 2024)
        self.assertIn("api.datacite.org", get.call_args.args[0])


    def test_title_only_entries_are_named_even_after_an_entry_on_the_same_line(self):
        for file, extra in (("references.bib", "@article{unknown, title={Unmatched study}}"),
                            ("references.ris", "\nTY  - JOUR\nTI  - Unmatched study\nER  -")):
            with (self.run / file).open("a") as f:
                f.write(extra)
        problems, _ = self.check()
        for file in ("references.bib", "references.ris"):
            self.assertTrue(any(file in p and "Unmatched study" in p for p in problems), problems)

    def test_alias_requires_evidence_of_the_association_in_both_formats(self):
        doi, pmid = self.row["id"], "33148618"
        (self.run / "references.bib").write_text(f"@article{{one, doi={{{doi}}}, pmid={{{pmid}}}}}")
        (self.run / "references.ris").write_text(f"TY  - JOUR\nDO  - {doi}\nAN  - {pmid}\nER  -")
        problems, pending = self.check()
        self.assertFalse(problems)
        self.assertEqual(len(pending), 2)
        raw = self.run / "raw/pubmed.json"
        def summary(value):
            return {"result": {pmid: {"uid": pmid, "articleids": [{"idtype": "doi", "value": value}]}}}
        raw.write_text(json.dumps(summary(doi)))
        self.assertEqual(self.check(), ([], []))
        raw.write_text(json.dumps(summary("10.1234/different")))
        self.assertEqual(len(self.check()[0]), 2)
        raw.unlink()
        self.write_bibliography([pmid])
        record = dict(self.checked_source, doi=doi, title=self.row["title"], author="Smith", year=2024)
        with patch.object(verify, "fetch", return_value=record):
            self.assertEqual(self.check(offline=False), ([], []))
        self.write_bibliography([doi, pmid])
        raw.write_text(json.dumps(summary(doi)))
        self.assertEqual(sum("repeats" in p for p in self.check()[0]), 2)

    def save_counts(self, retrieved=1, unique=1, screened=1, automatic=1, manual=0, unresolved=0):
        (self.run / "README.md").write_text(
            f"Retrieved: {retrieved}\nUnique: {unique}\nScreened: {screened}\n"
            f"Verified inclusions: {automatic}\nManually verified inclusions: {manual}\n"
            f"Included: {automatic + manual}\nUnresolved: {unresolved}\nRetrieval status: complete\n")

    def test_each_reported_count_checked_against_search_and_decision_records(self):
        (self.run / "raw/search.json").write_text(json.dumps({"meta": {"count": 917}, "results": [self.row]}))
        (self.run / "queries.md").write_text("## Search requests\n- OpenAlex; 2026-12-08; query=heat; "
                                           "[response](raw/search.json)\n## Notes\n- Recheck query=heat later\n")
        self.assertTrue(any("Retrieved: N" in p for p in self.check()[0]))
        self.save_counts()
        self.assertEqual(self.check(), ([], []))
        self.save_counts(retrieved=999)
        with (self.run / "README.md").open("a") as f:
            f.write("| Included | 7 |\nFinal count of inclusions: 9\n")
        problems = self.check()[0]
        for reported in ("999", "7", "9"):
            self.assertTrue(any(f"reports {reported} " in p for p in problems), problems)
        with (self.run / "queries.md").open("r+") as f:
            content = f.read()
            f.seek(0)
            f.write(content.replace("## Notes", "- missing fields\n## Notes"))
        self.assertTrue(any("missing fields" in p for p in self.check()[0]))

    def test_confirmed_and_unresolved_manual_records_have_separate_counts(self):
        url = "https://publisher.example/article"
        pending = "local:pending"
        record = dict(self.row, id=url, title="A manually confirmed study")
        self.write_evidence([self.row, record])
        (self.run / "raw/search.json").write_text(json.dumps([self.row, record, {"id": pending}]))
        (self.run / "unverified.md").write_text(
            "| id | title | source | verification | decision |\n|---|---|---|---|---|\n"
            f"| {url} | {record['title']} | {url} | confirmed | included |\n"
            f"| {pending} | Unknown title | Search export | unresolved | pending |\n")
        self.write_screening([dict(id=k, decision=d, stage="abstract") for k, d in
                              ((self.row["id"], "included"), (url, "included"), (pending, "pending"))])
        with (self.run / "references.bib").open("a") as f:
            f.write(f"\n@article{{two, url={{{url}}}}}")
        with (self.run / "references.ris").open("a") as f:
            f.write(f"\nTY  - JOUR\nUR  - {url}\nER  -")
        self.save_counts(retrieved=3, unique=3, screened=2, manual=1, unresolved=1)
        self.assertEqual(self.check(), ([], []))
        self.save_counts(retrieved=3, unique=3, screened=2, automatic=2, manual=1, unresolved=1)
        self.assertTrue(any("reports 3 included" in p for p in self.check()[0]))
        review = self.run / "unverified.md"
        review.write_text(review.read_text().replace("unresolved | pending", "unresolved | included"))
        self.assertTrue(any("cannot be counted as included" in p for p in self.check()[0]))

    def test_interrupted_registry_responses_are_pending_with_source_and_retry(self):
        import http.client
        for error in (http.client.IncompleteRead(b"partial"), http.client.RemoteDisconnected(), ConnectionResetError()):
            with self.subTest(error=type(error).__name__), patch.object(verify.urllib.request, "urlopen", side_effect=error) as get, \
                    patch.object(verify.time, "sleep"):
                problems, pending = self.check(offline=False)
                self.assertEqual(problems, [])
                self.assertEqual(get.call_count, 3)
                self.assertTrue(any(self.row["id"] in p and "retry" in p.lower() and "DOI registry" in p for p in pending))

    def test_collective_author_and_source_specific_notice_review(self):
        pmid = "12345678"
        with patch.object(verify, "get", return_value=json.dumps({"result": {pmid: {
                "authors": [{"authtype": "CollectiveName", "name": "Birth Cohort Group"}],
                "title": "Study", "pubdate": "2024", "pubtype": ["Journal Article"], "references": []}}}).encode()):
            self.assertEqual(verify.fetch(pmid, None)["author"], "Birth Cohort Group")
        doi = self.row["id"]
        arxiv = "2401.01234"
        for ident in (doi, arxiv):
            with self.subTest(ident=ident):
                self.write_evidence([dict(self.row, id=ident, author="Birth Cohort Group")])
                self.write_bibliography([ident])
                self.write_screening([dict(id=ident, decision="included", stage="abstract")])
                def get(url, contact=None):
                    if "crossref.org" in url:
                        return b""
                    if "datacite.org" in url:
                        return json.dumps({"data": {"id": doi, "attributes": {"titles": [{"title": self.row["title"]}],
                            "creators": [{"nameType": "Organizational", "name": "Birth Cohort Group"}],
                            "publicationYear": 2024}}}).encode()
                    return (f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/abs/{arxiv}v1</id>'
                            f'<title>{self.row["title"]}</title><author><name>Birth Cohort Group</name></author>'
                            '<published>2024-01-03</published></entry></feed>').encode()
                with patch.object(verify, "get", side_effect=get):
                    problems, pending = self.check(offline=False)
                    self.assertEqual(problems, [])
                    self.assertTrue(any("retraction status unchecked" in p for p in pending))
                    (self.run / "screening.csv").write_text("id,decision,stage,notice_source,notice_date,notice_status\n"
                        f"{ident},included,abstract,https://publisher.example/notices,2026-12-08,no notice found\n")
                    self.assertEqual(self.check(offline=False), ([], []))


class Portability(unittest.TestCase):
    def test_project_instructions_allowed_but_private_dependency_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            skill = Path(directory) / "sample"
            skill.mkdir()
            source = skill / "SKILL.md"
            source.write_text("---\nname: sample\ndescription: Review a supplied project.\n---\nRead the project's AGENTS.md.\n")
            self.assertEqual(portability.check_skill(skill), [])
            sample_path = "/" + "Users/example/hidden/settings.md"
            source.write_text(source.read_text() + f"Read {sample_path}.\n")
            self.assertTrue(portability.check_skill(skill))

    def test_bundled_reference_is_also_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            skill = Path(directory) / "sample"
            (skill / "references").mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: sample\ndescription: Use a supplied template.\n---\nRead references/template.md.\n")
            sample_path = "~/" + ".config/example-tool/settings.md"
            (skill / "references/template.md").write_text(f"Read {sample_path}.\n")
            self.assertTrue(any("private" in p for p in portability.check_skill(skill)))

    def test_external_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            skill = base / "sample"
            skill.mkdir()
            (base / "private.md").write_text("Private file")
            (skill / "SKILL.md").write_text("---\nname: sample\ndescription: Review input.\n---\nRead linked.md.\n")
            (skill / "linked.md").symlink_to(base / "private.md")
            self.assertTrue(any("links outside" in p for p in portability.check_skill(skill)))

    def test_source_check_catches_comments_and_runtime_output(self):
        for text in ("# See docs/" + "notes/draft.md", 'print("private ' + 'development site")'):
            with self.subTest(text=text):
                self.assertTrue(portability.check_public_text(text))

    def test_source_check_accepts_public_product_documentation(self):
        text = "Read the supplied project instructions and bundled references/example-paper.md."
        self.assertEqual(portability.check_public_text(text), [])

    def test_excluded_text_is_not_echoed_in_failure_output(self):
        excluded = "example-unpublished-project"
        problems = portability.check_public_text(f"See {excluded}.", (excluded,))
        self.assertTrue(problems)
        self.assertNotIn(excluded, "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
