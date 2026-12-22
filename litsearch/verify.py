#!/usr/bin/env python3
"""Check required fields, citation metadata, and a literature run's internal consistency.

Identifier lookups check bibliographic identity, not full-text access or support for a research claim.

    verify.py <run-dir> [--mailto you@example.com] [--mailto-to crossref|datacite|both|neither]
                        [--threshold 0.90] [--offline]

Exits non-zero listing what it found, and touches nothing.

One distinction it is careful about: a record the API says does not exist is a *failure*, while a
record it could not reach because the network is down is *unchecked*. Collapsing those would let a
flaky connection read as a clean run, or a fabrication read as a network blip.

Standard library only, so it runs wherever the agent runs.
"""

from __future__ import annotations

import argparse
import csv
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path
from typing import NamedTuple

DOI = re.compile(r"^10\.\d{4,9}/\S+$", re.I)
# New-style identifiers (2007 onward) and old-style archive/number identifiers such as math/0608713.
ARXIV = re.compile(r"^(arxiv:)?(\d{4}\.\d{4,5}|[a-z][a-z-]*(?:\.[a-z]{2})?/\d{7})(v\d+)?$", re.I)
PMID = re.compile(r"^\d{1,8}$")
UA = "dss-litsearch-verify/0.2"


class Unreachable(Exception):
    """The source could not be contacted. Not the same as 'the record does not exist'."""


# arXiv asks API clients to leave three seconds between requests; a faster run is rate-limited.
ARXIV_INTERVAL = 3.0
_last_arxiv_request = 0.0


def retry_delay(error: urllib.error.HTTPError, attempt: int) -> float:
    """Honor a Retry-After header in seconds, capped at a minute; otherwise back off exponentially."""
    header = (error.headers.get("Retry-After") if error.headers else None) or ""
    if header.strip().isdigit():
        return min(float(header.strip()), 60.0)
    return 3.0 * 2 ** attempt if error.code == 429 else 2.0 ** attempt


def get(url: str, mailto: str | None = None, tries: int = 3) -> bytes:
    global _last_arxiv_request
    ua = f"{UA} mailto:{mailto}" if mailto else UA
    for attempt in range(tries):
        if urllib.parse.urlsplit(url).hostname == "export.arxiv.org":
            wait = _last_arxiv_request + ARXIV_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_arxiv_request = time.monotonic()
        try:
            req = urllib.request.Request(url)
            # A redirect may point to a service the researcher did not select.
            req.add_unredirected_header("User-Agent", ua)
            with urllib.request.urlopen(req, timeout=30) as r:
                # Reading inside the try: a connection dropped mid-body raises IncompleteRead, which is retried.
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return b""                      # a real answer: no such record
            if e.code in (429, 500, 502, 503) and attempt < tries - 1:
                time.sleep(retry_delay(e, attempt))
                continue
            raise Unreachable(f"HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
            if attempt < tries - 1:
                time.sleep(2 ** attempt)
                continue
            raise Unreachable(str(e)) from e
    raise Unreachable("retries exhausted")


def normalise(text: str) -> str:
    """Lowercase, strip markup and punctuation, and collapse whitespace, so formatting differences don't count.

    Registry titles can carry MathML or JATS tags (<mml:math>, <i>); the tag names are not part of the title."""
    text = re.sub(r"<[^>]*>", " ", text or "")
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def canonical_id(identifier: str) -> str:
    """Normalize supported bare identifiers without conflating arXiv versions."""
    value = identifier.strip()
    if value.startswith(("https://", "http://")):
        return value
    return re.sub(r"^arxiv:", "", value.lower())


def bibliography_ids(text: str, suffix: str) -> set[str]:
    """Read the identifier fields emitted by the skill, not arbitrary numbers in prose."""
    if suffix == ".bib":
        values = re.findall(r'\b(?:doi|pmid|eprint)\s*=\s*[{\"]([^}\"]+)', text, re.I)
    else:
        values = re.findall(r"^(?:DO|AN)\s+-\s+(.+)$", text, re.I | re.M)
    values += re.findall(r"https?://pubmed\.ncbi\.nlm\.nih\.gov/(\d+)/?", text, re.I)
    values += re.findall(r"https?://arxiv\.org/abs/((?:[a-z][a-z.-]*/)?[\d.]+(?:v\d+)?)", text, re.I)
    return {canonical_id(v) for v in values}


class RetractionCheck(NamedTuple):
    source: str
    notices: tuple[str, ...] = ()
    unavailable: str = ""


def crossref_retractions(record: dict, doi: str, source: str = "Crossref") -> RetractionCheck:
    # updated-by points from the original work to its notice. update-to points back.
    if str(record.get("DOI", "")).lower() != doi.lower():
        return RetractionCheck(source, unavailable="response does not identify the requested DOI")
    updates = record.get("updated-by", [])
    notices = []
    incomplete = not isinstance(updates, list)
    for item in updates if isinstance(updates, list) else []:
        if not isinstance(item, dict) or not item.get("type"):
            incomplete = True
        elif item["type"] == "retraction":
            target = item.get("DOI") or ""
            if isinstance(target, str) and DOI.fullmatch(target):
                notices.append(f"https://doi.org/{target}")
            else:
                notices.append(f"notice DOI unavailable (article: https://doi.org/{doi})")
    if incomplete and not notices:
        return RetractionCheck(source, unavailable="unreadable update metadata")
    return RetractionCheck(source, tuple(dict.fromkeys(notices)))


def pubmed_retractions(record: dict, pmid: str) -> RetractionCheck:
    references = record.get("references")
    types = record.get("pubtype")
    notices = []
    incomplete = not isinstance(references, list) or not isinstance(types, list)
    for ref in references if isinstance(references, list) else []:
        if not isinstance(ref, dict) or not isinstance(ref.get("reftype"), str):
            incomplete = True
        elif ref["reftype"].lower() == "retraction in":
            target = str(ref.get("pmid") or "")
            notice = ref.get("refsource") or "notice identifier unavailable"
            if PMID.fullmatch(target):
                notice = f"https://pubmed.ncbi.nlm.nih.gov/{target}/"
            notices.append(notice)
    if not notices and isinstance(types, list) and "Retracted Publication" in types:
        notices.append(f"marked as retracted, notice unavailable (article: https://pubmed.ncbi.nlm.nih.gov/{pmid}/)")
    if incomplete and not notices:
        return RetractionCheck("PubMed", unavailable="incomplete retraction metadata")
    return RetractionCheck("PubMed", tuple(dict.fromkeys(notices)))


def journal_retractions(doi: str, contact: str | None) -> RetractionCheck:
    if not DOI.fullmatch(doi):
        return RetractionCheck("arXiv", unavailable="no published DOI to check")
    try:
        raw = get(f"https://api.crossref.org/works/{urllib.parse.quote(doi, safe='')}", contact)
        if raw:
            record = json.loads(raw)["message"]
            return crossref_retractions(record, doi, source=f"Crossref (journal DOI {doi})")
    except (Unreachable, ValueError, KeyError, TypeError, AttributeError) as error:
        return RetractionCheck("Crossref", unavailable=f"journal DOI {doi}: {error}")
    return RetractionCheck("Crossref", unavailable=f"no record for journal DOI {doi}")


def crossref_versions(record: dict, identifier: str) -> dict:
    if str(record.get("DOI", "")).casefold() != identifier.casefold():
        return {}
    relations = record.get("relation") or {}
    if not isinstance(relations, dict):
        relations = {}
    if record.get("type") == "journal-article":
        kind, relation = "article", "has-preprint"
    elif (record.get("subtype") in ("preprint", "working-paper") or "is-preprint-of" in relations
          or (record.get("type") == "posted-content" and not record.get("subtype"))):
        kind, relation = "preprint", "is-preprint-of"
    else:
        return {}
    entries = relations.get(relation)
    if not isinstance(entries, list):
        entries = []
    linked = [r["id"].casefold() for r in entries
              if isinstance(r, dict) and r.get("id-type") == "doi"
              and isinstance(r.get("id"), str) and DOI.fullmatch(r["id"])]
    return {"kind": kind, "version_dois": linked}


def preprint_pairs(records: dict) -> tuple[set, set]:
    """Find included preprint/article pairs. Similar titles suggest review only."""
    articles_by_doi = defaultdict(set)
    articles_by_preprint = defaultdict(set)
    articles_by_author = defaultdict(list)
    for ident, item in records.items():
        if item.get("kind") != "article":
            continue
        articles_by_doi[(item.get("doi") or ident).casefold()].add(ident)
        for doi in item.get("version_dois", []):
            articles_by_preprint[doi].add(ident)
        author = normalise(item.get("author"))
        if author:
            articles_by_author[author].append(ident)

    confirmed, possible = set(), set()
    for ident, item in records.items():
        if item.get("kind") != "preprint":
            continue
        for doi in item.get("version_dois", []):
            confirmed.update((ident, article) for article in articles_by_doi.get(doi, ()))
        own_doi = (item.get("doi") or ident).casefold()
        confirmed.update((ident, article) for article in articles_by_preprint.get(own_doi, ()))
        title = normalise(item.get("title"))
        for article in articles_by_author.get(normalise(item.get("author")), ()):
            other = normalise(records[article].get("title"))
            if title and other and SequenceMatcher(None, title, other).ratio() >= 0.9:
                possible.add((ident, article))
    # Some registries classify working papers and their journal versions alike.
    for group in articles_by_author.values():
        for index, first in enumerate(group):
            for second in group[index + 1:]:
                a, b = (normalise(records[key].get("title")) for key in (first, second))
                if a and b and SequenceMatcher(None, a, b).ratio() >= 0.9:
                    possible.add((first, second))
    return confirmed, possible - confirmed


def fetch(identifier: str, mailto: str | None, mailto_to: str = "crossref") -> dict | None:
    """Return citation metadata and the source-specific retraction check for this identifier."""
    ident = identifier.strip()
    if DOI.match(ident):
        raw = get(f"https://api.crossref.org/works/{urllib.parse.quote(ident)}",
                  mailto if mailto_to in ("crossref", "both") else None)
        if not raw:
            # Crossref is one registration agency among several. Zenodo, Dryad, OSF and figshare
            # register with DataCite, and a Crossref 404 for one of those is not evidence of
            # anything. Ask DataCite before calling a record non-existent -- a false accusation
            # of fabrication costs more than the extra request.
            raw = get(f"https://api.datacite.org/dois/{urllib.parse.quote(ident)}",
                      mailto if mailto_to in ("datacite", "both") else None)
            if not raw:
                return None
            record = json.loads(raw)["data"]
            a = record["attributes"]
            registered = a.get("doi") or record.get("id")
            if registered and canonical_id(registered) != canonical_id(ident):
                return None
            titles = a.get("titles") or [{}]
            creators = a.get("creators") or [{}]
            creator = creators[0]
            group = creator.get("nameType") == "Organizational"
            fam = creator.get("name") if group else creator.get("familyName") or (creator.get("name") or "").split(",")[0]
            types = a.get("types") or {}
            resource_type = types.get("resourceTypeGeneral") if isinstance(types, dict) else None
            return {"title": titles[0].get("title", ""), "author": fam, "group_author": group,
                    "year": a.get("publicationYear"),
                    "kind": {"Preprint": "preprint", "JournalArticle": "article"}.get(resource_type),
                    "retraction": RetractionCheck("DataCite", unavailable="check the repository record for notices")}
        m = json.loads(raw)["message"]
        dates = m.get("published-print") or m.get("published-online") or m.get("issued") or {}
        parts = (dates.get("date-parts") or [[None]])[0]
        authors = m.get("author") or [{}]
        group = bool(authors[0].get("name") and not authors[0].get("family"))
        # A record can mark a consortium or an affiliation string as first author alongside the person who is.
        lead = next((a.get("family") for a in authors[1:] if a.get("family") and a.get("sequence") == "first"), "")
        return {"title": (m.get("title") or [""])[0],
                # Crossref keeps the subtitle in its own field; a cited title usually joins the two.
                "subtitle": (m.get("subtitle") or [""])[0],
                "author": authors[0].get("family") or authors[0].get("name", ""),
                "group_author": group, **({"lead_author": lead} if group and lead else {}),
                "year": parts[0] if parts else None,
                **crossref_versions(m, ident),
                "retraction": crossref_retractions(m, ident)}
    if ARXIV.match(ident):
        match = ARXIV.match(ident)
        bare = match.group(2) + (match.group(3) or "")
        raw = get(f"https://export.arxiv.org/api/query?id_list={bare}")
        root = ET.fromstring(raw) if raw else None
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entry = root.find("a:entry", ns) if root is not None else None
        if entry is None or entry.find("a:title", ns) is None:
            return None
        entry_id = entry.findtext("a:id", "", ns)
        # Old-style identifiers keep their archive prefix: .../abs/math/0608713v1.
        returned = entry_id.split("/abs/", 1)[-1]
        if returned != bare and (match.group(3) or re.sub(r"v\d+$", "", returned) != bare):
            return None
        name = entry.find("a:author/a:name", ns)
        author_name = (name.text or "").strip() if name is not None else ""
        group = bool(re.search(r"\b(collaboration|consortium|group|team)\b", author_name, re.I))
        published = (entry.findtext("a:published", "", ns) or "")[:4]
        journal_doi = entry.findtext("{http://arxiv.org/schemas/atom}doi", "").strip()
        contact = mailto if mailto_to in ("crossref", "both") else None
        return {"title": entry.findtext("a:title", "", ns),
                "author": author_name if group else (author_name.split() or [""])[-1], "group_author": group,
                "year": int(published) if published.isdigit() else None,
                "kind": "preprint", "version_dois": [journal_doi.casefold()] if DOI.fullmatch(journal_doi) else [],
                "retraction": journal_retractions(journal_doi, contact)}
    if PMID.match(ident):
        raw = get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
                  f"?db=pubmed&retmode=json&id={ident}")
        if not raw:
            return None
        rec = (json.loads(raw).get("result") or {}).get(ident)
        if not rec or "error" in rec:
            return None
        year = re.match(r"(\d{4})", rec.get("pubdate", "") or "")
        pubtypes = rec.get("pubtype") or []
        kind = ""
        if "Preprint" in pubtypes:
            kind = "preprint"
        elif "Journal Article" in pubtypes:
            kind = "article"
        doi = next((a["value"] for a in rec.get("articleids") or []
                    if isinstance(a, dict) and a.get("idtype") == "doi"
                    and isinstance(a.get("value"), str) and DOI.fullmatch(a["value"])), "")
        authors = rec.get("authors") or []
        first = authors[0] if authors else {}
        group = first.get("authtype", "").lower() in {"collectivename", "group"}
        name = first.get("name") or rec.get("sortfirstauthor") or ""
        surname = re.sub(r"\s+[A-Z]+$", "", name) if first else name.split(" ", 1)[0]
        return {"title": rec.get("title", ""),
                "author": name if group else surname, "group_author": group,
                "year": int(year.group(1)) if year else None,
                "kind": kind, "doi": doi,
                "retraction": pubmed_retractions(rec, ident)}
    raise ValueError(f"unrecognized identifier form: {identifier!r}")


def registry_name(ident):
    if PMID.fullmatch(ident):
        return "PubMed"
    if ARXIV.fullmatch(ident):
        return "arXiv"
    return "DOI registry"


def notice_reviewed(row, evidence):
    source = row.get("notice_source", "")
    date = row.get("notice_date", "")
    status = row.get("notice_status", "").strip().lower()
    return (source.startswith(("https://", "http://")) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date)
            and (status == "no notice found" or
                 (status == "retracted" and (evidence.get("retraction_inclusion_reason") or "").strip())))


def table_cells(line):
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def manual_decisions(path, problems):
    """Read the review table in unverified.md. Existing prose notes remain readable."""
    decisions = {}
    if not path.exists():
        return decisions
    fields = ["id", "title", "source", "verification", "decision"]
    in_table = False
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        cells = table_cells(line)
        if [v.lower() for v in cells] == fields:
            in_table = True
            continue
        if not line.lstrip().startswith("|"):
            in_table = False
        if not in_table or all(re.fullmatch(r"[-:\s]+", v) for v in cells):
            continue
        if len(cells) != len(fields) or not all(cells):
            problems.append(f"unverified.md line {lineno}: incomplete review record")
            continue
        row = dict(zip(fields, cells))
        key = canonical_id(row["id"])
        if key in decisions:
            problems.append(f"unverified.md repeats {key}")
        if row["verification"] not in ("confirmed", "unresolved") or row["decision"] not in (
                "included", "excluded", "pending", "duplicate"):
            problems.append(f"unverified.md line {lineno}: unknown verification or screening decision")
        if row["decision"] == "included" and row["verification"] != "confirmed":
            problems.append(f"unverified.md: unresolved record {key} cannot be counted as included")
        if row["verification"] == "confirmed" and not row["source"].startswith(("http://", "https://")):
            problems.append(f"unverified.md: supply the source URL confirming {key}")
        decisions[key] = row
    return decisions


def bib_entries(text, suffix):
    if suffix != ".bib":
        yield from (item for item in re.split(r"(?m)^ER\s+-[^\n]*", text) if item.strip())
        return
    start = re.compile(r"@([a-z]+)\s*([({])", re.I)
    cursor = 0
    while match := start.search(text, cursor):
        cursor = match.end()
        opener = match[2]
        closer = "}" if opener == "{" else ")"
        depth, braces, quoted, escaped = 1, 0, False, False
        while cursor < len(text) and depth:
            char = text[cursor]
            cursor += 1
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"' and not braces and depth == 1:
                quoted = not quoted
            elif not quoted:
                if opener == "(" and char == "{":
                    braces += 1
                elif opener == "(" and char == "}" and braces:
                    braces -= 1
                elif not braces:
                    depth += int(char == opener) - int(char == closer)
        if match[1].lower() not in {"comment", "string", "preamble"}:
            yield text[match.start():cursor]


def check_bibliographies(run, seen, manual, records, offline, mailto, mailto_to, problems, unchecked):
    ids = set(seen)
    pubmed_dois = {key: canonical_id(record["doi"]) for key, record in records.items()
                   if PMID.fullmatch(key) and record.get("doi")}
    # Saved PubMed summaries provide the DOI/PMID association during offline review too.
    for path in (run / "raw").glob("**/*.json"):
        try:
            data = json.loads(path.read_bytes())
        except (ValueError, UnicodeError):
            continue
        result = data.get("result") if isinstance(data, dict) else None
        if isinstance(result, dict):
            for key, rec in result.items():
                if PMID.fullmatch(key) and isinstance(rec, dict) and str(rec.get("uid", key)) == key:
                    for entry in rec.get("articleids") or []:
                        if isinstance(entry, dict) and entry.get("idtype") == "doi" and DOI.fullmatch(str(entry.get("value", ""))):
                            doi = canonical_id(entry["value"])
                            if key in pubmed_dois and pubmed_dois[key] != doi:
                                problems.append(f"Conflicting PubMed DOI records for {key}")
                            pubmed_dois[key] = doi
    known = {}
    for fname in ("references.bib", "references.ris"):
        path = run / fname
        if not path.exists():
            continue
        cited = set()
        for item in bib_entries(path.read_text(), path.suffix):
            keys = bibliography_ids(item, path.suffix)
            links = (re.findall(r'\burl\s*=\s*[{\"]([^}\"]+)', item, re.I) if path.suffix == ".bib"
                     else re.findall(r"^UR\s+-\s+(.+)$", item, re.M))
            keys.update(url.strip() for url in links if url.strip() in manual)
            if not keys:
                pattern = (r'\btitle\s*=\s*[{\"]([^}\"]+)' if path.suffix == ".bib" else r"^(?:TI|T1)\s+-\s+(.+)$")
                title = re.search(pattern, item, re.I | re.M)
                problems.append(f"{fname}: no recognized identifier for {title[1] if title else item.strip()[:100]}; review this entry")
                continue
            direct = keys & ids
            for key in sorted(keys - ids):
                if PMID.fullmatch(key) and key not in pubmed_dois and not offline and any(DOI.fullmatch(k) for k in ids):
                    if key not in known:
                        try:
                            rec = fetch(key, mailto, mailto_to)
                            known[key] = (rec or {}).get("doi") or ""
                        except (Unreachable, ValueError, KeyError, TypeError, ET.ParseError) as err:
                            unchecked.append(f"{fname}: PubMed alias {key} lookup unavailable ({err}). Retry this lookup.")
                            known[key] = None
                    if known[key]:
                        pubmed_dois[key] = canonical_id(known[key])
                matches = {other for other in ids if (pubmed_dois.get(key) == other or pubmed_dois.get(other) == key)}
                if matches:
                    direct.update(matches)
                elif offline and len(direct) == 1 and any(
                        (PMID.fullmatch(key) and DOI.fullmatch(other)) or
                        (DOI.fullmatch(key) and PMID.fullmatch(other)) for other in direct):
                    pmid = key if PMID.fullmatch(key) else next(iter(direct))
                    if pmid in pubmed_dois:
                        problems.append(f"{fname}: PubMed links {pmid} to {pubmed_dois[pmid]}, conflicting with this entry")
                    else:
                        unchecked.append(f"{fname}: DOI/PMID association for {pmid} needs a PubMed lookup")
                elif key not in known or known[key] is not None:
                    problems.append(f"{fname} cites {key}, which is not in evidence.csv or a verified alias")
            if len(direct) > 1:
                problems.append(f"{fname}: one entry matches multiple evidence records: {', '.join(sorted(direct))}")
            for duplicate in sorted(cited & direct):
                problems.append(f"{fname} repeats the entry for {duplicate}")
            cited.update(direct)
        for missing in sorted(ids - cited):
            problems.append(f"evidence.csv includes {missing}, which is not in {fname}")


def retrieved_count(path):
    """Count actual records returned on this page, never the registry's total hit estimate."""
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as f:
            return sum(1 for _ in csv.DictReader(f))
    if path.suffix.lower() in {".atom", ".xml"}:
        root = ET.parse(path).getroot()
        if root.tag == "{http://www.w3.org/2005/Atom}feed":
            return len(root.findall("{http://www.w3.org/2005/Atom}entry"))
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_bytes())
        if isinstance(data, list):
            return len(data)
        if isinstance(data, dict):
            for container, field in ((data, "results"), (data, "data"), (data.get("message"), "items"),
                                     (data.get("esearchresult"), "idlist"), (data, "records")):
                if isinstance(container, dict) and isinstance(container.get(field), list):
                    return len(container[field])
    return None


def check_queries(run, problems):
    path = run / "queries.md"
    lines = path.read_text().splitlines() if path.exists() else []
    header = re.compile(r"^##\s+Search requests\s*$", re.I)
    explicit = any(header.match(line) for line in lines)
    active = not explicit
    rows = []
    for line in lines:
        if line.startswith("#") and explicit:
            active = bool(header.match(line))
        elif active and line.lstrip().startswith("-") and (explicit or re.search(r"query=|status=|\]\(raw/", line)):
            rows.append(line.strip())
    if not rows:
        problems.append("queries.md has no query records")
    failed = 0
    count_paths = set()
    complete_counts = True
    for line in rows:
        if explicit and not re.match(r"^-\s+[^;]+;\s*\d{4}-\d{2}-\d{2};\s*query=\S", line, re.I):
            problems.append("queries.md: expected source, date, and query on request: " + line[:110])
        failed_request = re.search(r"(?:^|;)\s*status=failed(?:;|$)", line, re.I)
        if failed_request:
            failed += 1
            if not re.search(r"(?:^|;)\s*reason=\S", line):
                problems.append("queries.md failed request has no reason: " + line[:80])
            continue
        links = re.findall(r"\[([^]]*)\]\((raw/[^)]+)\)", line)
        if not links or (explicit and all(label.lower() != "response" for label, _ in links)):
            problems.append("queries.md query has no saved-response link: " + line[:80])
        for _, response in links:
            file = (run / response).resolve()
            if not file.is_relative_to((run / "raw").resolve()) or not file.is_file() or not file.stat().st_size:
                problems.append(f"queries.md response is missing or outside raw/: {response}")
                complete_counts = False
        if "kind=lookup" not in line and "status=recovered" not in line:
            counted = [link for label, link in links if label.casefold() == "records"]
            count_paths.update(counted or [link for _, link in links])
    total = 0
    for rel in sorted(count_paths) if complete_counts else []:
        try:
            count = retrieved_count(run / rel)
        except (ValueError, ET.ParseError, UnicodeError, csv.Error):
            count = None
        if count is None:
            complete_counts = False
        else:
            total += count
    return total if complete_counts else None, failed


def check_counts(run, screening, ids, decisions, retrieved, failed, problems):
    path = run / "README.md"
    if not path.is_file():
        return
    def decision(row):
        return (row.get("decision") or row.get("status") or row.get("stage") or "").strip().lower()
    stages = Counter(map(decision, screening))
    active_ids = [canonical_id(row.get("id") or "") for row in screening if decision(row) != "duplicate"]
    for key, n in Counter(active_ids).items():
        if not key or n > 1:
            problems.append(f"screening.csv: a nonduplicate record needs one unique identifier ({key!r}, {n} rows)")
    included = {canonical_id(row.get("id") or "") for row in screening if decision(row) == "included"}
    if included != ids:
        problems.append("screening.csv included identifiers differ from evidence.csv")
    if stages["included"] != len(ids):
        problems.append(f"screening.csv marks {stages['included']} records included, but evidence.csv has {len(ids)}")
    screened = defaultdict(set)
    for row in screening:
        screened[canonical_id(row.get("id") or "")].add(decision(row))
    for key, row in decisions.items():
        if row["decision"] not in screened[key]:
            problems.append(f"unverified.md decision for {key} differs from screening.csv")
    manual = sum(r["verification"] == "confirmed" and r["decision"] == "included" for r in decisions.values())
    unresolved = sum(r["verification"] == "unresolved" for r in decisions.values())
    unique = len(set(active_ids))
    totals = {"retrieved": retrieved, "unique": unique, "screened": unique - stages["pending"] - stages["awaiting review"],
              "included": stages["included"], "verified inclusions": len(ids) - manual,
              "manually verified inclusions": manual, "unresolved": unresolved}
    aliases = {"final count of inclusions": "included", "deduplicated": "unique",
               "included after deduplication": "unique", "automatically verified inclusions": "verified inclusions"}
    report = path.read_text()
    statuses = re.findall(r"(?im)^\s*(?:[-*]\s*)?retrieval status:\s*(complete|incomplete)\s*$", report)
    if len(statuses) != 1:
        problems.append("README.md needs one 'Retrieval status: complete' or 'incomplete' line")
    if failed and statuses != ["incomplete"]:
        problems.append("README.md must report incomplete retrieval while a failed request remains unresolved")
    counted = Counter()
    for line in report.splitlines():
        match = re.match(r"^\s*(?:[-*]\s+)?\|?\s*([A-Za-z ]+?)\s*[:|]\s*([\d,]+)\b", line)
        if not match:
            continue
        label = match[1].strip().lower()
        label = aliases.get(label, label)
        if label not in totals:
            continue
        counted[label] += 1
        number = int(match[2].replace(",", ""))
        expected = totals[label]
        if expected is None:
            problems.append("README.md retrieved count cannot be checked against the saved result pages")
        elif number != expected:
            problems.append(f"README.md reports {number} {label if label != 'verified inclusions' else 'inclusions'}; "
                            f"saved records show {expected} ({label})")
    if counted["verified inclusions"] != 1:
        problems.append("README.md needs one 'Verified inclusions: N' line from evidence.csv")
    if "retrieved" in counted and retrieved is not None and len(screening) != retrieved:
        problems.append(f"Saved result pages contain {retrieved} retrieved records; screening.csv has {len(screening)} rows")
    # Legacy runs reported only verified inclusions. Never claim their unreported stages passed.
    is_new = bool({"retrieved", "unique", "screened", "manually verified inclusions", "unresolved"} & counted.keys() or decisions)
    queries = run / "queries.md"
    if is_new or (queries.is_file() and re.search(r"(?im)^##\s+Search requests\s*$", queries.read_text())):
        for key in totals:
            if not counted[key]:
                problems.append(f"README.md needs a '{key.capitalize()}: N' count")
    if not problems:
        print("  Checked README counts: " + ", ".join(f"{k}={totals[k]}" for k in totals if counted[k]))


def check(run: Path, mailto: str | None, threshold: float, offline: bool,
          mailto_to: str = "crossref") -> tuple[list[str], list[str]]:
    problems: list[str] = []
    unchecked: list[str] = []

    for name in ("protocol.md", "queries.md", "screening.csv", "evidence.csv",
                 "unverified.md", "references.bib", "references.ris", "README.md"):
        if not (run / name).exists():
            problems.append(f"{name} is missing from the run directory")
    if not (run / "raw").is_dir():
        problems.append("raw/ is missing: the API responses are the run's evidence")
    if not (run / "evidence.csv").exists():
        return problems, unchecked

    with (run / "evidence.csv").open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or [])
        rows = list(reader)
    required = {"id", "title", "author", "year", "evidence", "source"}
    missing_fields = sorted(required - fields)
    if missing_fields:
        problems.append("evidence.csv missing required columns: " + ", ".join(missing_fields))
        return problems, unchecked

    # 1. Every row has an identifier, and no two rows share one.
    decisions = manual_decisions(run / "unverified.md", problems)
    manual = {ident for ident, row in decisions.items()
              if row["verification"] == "confirmed" and row["decision"] == "included"}
    screening = []
    if (run / "screening.csv").is_file():
        with (run / "screening.csv").open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            columns = set(reader.fieldnames or [])
            if "id" not in columns or not columns.intersection({"decision", "stage", "status"}):
                problems.append("screening.csv needs an id and a decision column")
            screening = list(reader)
    screening_by_id = {canonical_id(row.get("id") or ""): row for row in screening
                       if row.get("decision", "").lower() == "included"}
    seen: dict[str, int] = {}
    for i, row in enumerate(rows, start=2):
        for field in sorted(required):
            if not (row.get(field) or "").strip():
                problems.append(f"evidence.csv line {i}: missing {field}")
        if row.get("evidence") not in {"title", "abstract", "fulltext"}:
            problems.append(f"evidence.csv line {i}: evidence must be title, abstract, or fulltext")
        if not re.fullmatch(r"\d{4}", row.get("year") or ""):
            problems.append(f"evidence.csv line {i}: year must contain four digits")
        ident = canonical_id(row.get("id") or "")
        if not ident:
            problems.append(f"evidence.csv line {i}: no identifier — it belongs in unverified.md")
        elif ident not in manual and not (DOI.fullmatch(ident) or ARXIV.fullmatch(ident) or PMID.fullmatch(ident)):
            problems.append(f"evidence.csv line {i}: unsupported identifier form: {ident!r}")
        elif ident in seen:
            problems.append(f"evidence.csv line {i}: identifier {ident} also on line {seen[ident]}")
        else:
            seen[ident] = i

    # 2. Every identifier resolves, and the record matches what the evidence table claims. This is the
    # check the whole skill exists for.
    for ident in manual:
        if ident not in seen:
            problems.append(f"Manually included record {ident} needs an evidence.csv row")
        elif normalise(decisions[ident]["title"]) != normalise(rows[seen[ident] - 2]["title"]):
            problems.append(f"Manual title for {ident} differs from evidence.csv")
    records = {}
    if not offline:
        for ident, line in seen.items():
            claimed_title = rows[line - 2]["title"]
            if ident in manual:
                continue
            try:
                found = fetch(ident, mailto, mailto_to)
            except Unreachable as e:
                unchecked.append(f"{claimed_title} ({ident}): {registry_name(ident)} lookup unavailable ({e}). Retry this lookup.")
                continue
            except (KeyError, TypeError, IndexError, AttributeError, json.JSONDecodeError, ET.ParseError) as e:
                unchecked.append(f"{ident}: source response could not be interpreted ({e})")
                continue
            except ValueError as e:
                problems.append(f"evidence.csv line {line}: {e}")
                continue
            if found is None:
                problems.append(f"evidence.csv line {line}: {ident} does not resolve — "
                                "no matching record found; investigate or move it to unverified.md")
                continue
            unavailable = [key for key in ("title", "author", "year") if not found.get(key)]
            if unavailable:
                unchecked.append(f"{ident}: source metadata missing {', '.join(unavailable)}")
            records[ident] = found
            claimed = rows[line - 2]
            status = found["retraction"]
            if status.unavailable:
                review = screening_by_id.get(ident, {})
                if not notice_reviewed(review, claimed):
                    unchecked.append(f"{ident}: identity checked separately; retraction status unchecked "
                                     f"({status.source}: {status.unavailable}). Review the publisher or repository record.")
            elif status.notices:
                notice = f"{ident}: retraction flagged by {status.source}: " + ", ".join(status.notices)
                reason = (claimed.get("retraction_inclusion_reason") or "").strip()
                if reason:
                    print(f"  {notice}. Researcher's reason for inclusion: {reason}")
                else:
                    problems.append(f"{notice}. Review with the researcher before inclusion.")
            else:
                print(f"  {ident}: no retraction notice found in {status.source}")
            if claimed.get("title") and found.get("title"):
                # Compare with the registry title alone and, where the registry stores one, with the title
                # and subtitle joined. Either form may be the one cited; an unrelated title fails both.
                forms = [found["title"]] + ([f"{found['title']}: {found['subtitle']}"] if found.get("subtitle") else [])
                ratio = max(SequenceMatcher(None, normalise(claimed["title"]), normalise(form)).ratio()
                            for form in forms)
                if ratio < threshold:
                    problems.append(f"evidence.csv line {line}: title does not match the record "
                                    f"({ratio:.2f}) — the evidence table says {claimed['title'][:60]!r}, "
                                    f"{ident} is {found['title'][:60]!r}")
            if found.get("year") and not re.fullmatch(r"\d{4}", str(found["year"])):
                unchecked.append(f"{ident}: source year could not be interpreted")
            elif re.fullmatch(r"\d{4}", claimed.get("year") or "") and found.get("year"):
                # One year of slack: online-first and issue dates legitimately differ.
                if abs(int(claimed["year"]) - int(found["year"])) > 1:
                    problems.append(f"evidence.csv line {line}: year {claimed['year']} vs "
                                    f"{found['year']} on the record")
            if claimed.get("author") and found.get("author"):
                actual_author = normalise(found["author"])
                claimed_author = normalise(claimed["author"])
                # Some registry records put the whole name in the family field ("Yongchao Ge"), so a
                # person's surname may also match on the field's last word.
                surnames = {actual_author, (actual_author.split() or [""])[-1]}
                lead = normalise(found.get("lead_author"))
                matches = (claimed_author == actual_author if found.get("group_author") else
                           any(name and re.search(r"\b" + re.escape(name) + r"\b", claimed_author)
                               for name in surnames))
                if not matches and lead:
                    matches = bool(re.search(r"\b" + re.escape(lead) + r"\b", claimed_author))
                if not matches:
                    problems.append(f"evidence.csv line {line}: first author {claimed['author']!r} "
                                    f"is not {found['author']!r} on the record")

        by_doi = {}
        for ident, metadata in records.items():
            doi = canonical_id(metadata.get("doi") or (ident if DOI.fullmatch(ident) else ""))
            if doi:
                if doi in by_doi:
                    problems.append(f"{ident} and {by_doi[doi]} identify the same paper ({doi}); count it once")
                by_doi[doi] = ident
        confirmed, possible = preprint_pairs(records)
        for preprint, article in sorted(confirmed):
            problems.append(f"evidence.csv includes linked versions {preprint} and {article}. "
                            "Keep both in screening.csv and cite the version that supplied the evidence once.")
        for preprint, article in sorted(possible):
            print(f"  Possible versions: {preprint} and {article} have similar titles and authors. "
                  "Review the source records and keep them separate until confirmed.")

    check_bibliographies(run, seen, manual, records, offline, mailto, mailto_to, problems, unchecked)
    retrieved, failed = check_queries(run, problems)
    check_counts(run, screening, set(seen), decisions, retrieved, failed, problems)
    return problems, unchecked


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", type=Path, help="the run directory to check")
    ap.add_argument("--mailto", help="optional contact email for the selected services")
    ap.add_argument("--mailto-to", choices=("crossref", "datacite", "both", "neither"),
                    default="crossref", help="who receives --mailto (default: Crossref only)")
    ap.add_argument("--threshold", type=float, default=0.90, help="title similarity floor")
    ap.add_argument("--offline", action="store_true",
                    help="structural checks only; skips every network lookup")
    args = ap.parse_args()

    run = args.run.resolve()
    if not run.is_dir():
        sys.exit(f"error: no run directory at {run}")

    if not 0 <= args.threshold <= 1:
        ap.error("--threshold must be between 0 and 1")
    try:
        problems, unchecked = check(run, args.mailto, args.threshold, args.offline, args.mailto_to)
    except (OSError, UnicodeError, csv.Error) as error:
        sys.exit(f"error reading run files: {error}")

    for u in unchecked:
        print(f"  unchecked: {u}")
    if problems:
        print(f"{len(problems)} problem(s) in {run.name}:")
        for p in problems[:40]:
            print(f"  - {p}")
        if len(problems) > 40:
            print(f"  … and {len(problems) - 40} more")
        sys.exit(1)
    if unchecked:
        print(f"{len(unchecked)} record(s) could not be checked; the run is not verified.")
        sys.exit(2)
    with (run / "evidence.csv").open(newline="", encoding="utf-8-sig") as handle:
        n = len(list(csv.DictReader(handle)))
    report = (run / "README.md").read_text()
    if re.search(r"(?im)^\s*(?:[-*]\s*)?retrieval status:\s*incomplete\b", report):
        print("Retrieval is incomplete. Counts describe the records obtained so far.")
    scope = "structure only (--offline), retractions unchecked" if args.offline else "registry checks completed; manual confirmations recorded separately"
    print(f"{run.name}: {n} records pass ({scope}); required metadata present, "
          "bibliography entries matched and saved-response links checked. "
          "Full-text access and claim support require separate review.")


if __name__ == "__main__":
    main()
