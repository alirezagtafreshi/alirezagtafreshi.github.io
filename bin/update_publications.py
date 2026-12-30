#!/usr/bin/env python3
"""Add new papers to _bibliography/papers.bib from OpenAlex.

Run by .github/workflows/update-publications.yml twice a month; can also be
run locally:

    pip install bibtexparser==1.4.3 requests
    python bin/update_publications.py

How entries are handled
- Entries without an `openalex_id` field are yours: never touched or removed.
- A paper that is not in the file yet (by DOI or title) is added with an
  `openalex_id`. Its bibliographic fields are refreshed on later runs, e.g.
  when a preprint gets a journal; other fields you add (pdf, abstract,
  selected, abbr, ...) are kept. To take over an entry, delete `openalex_id`.
- Nothing is ever removed. To keep an unwanted paper off the page, delete its
  entry and add its DOI to IGNORE_DOIS below.
- Conference abstracts, datasets, corrections etc. are skipped (see TYPES).

If OpenAlex fails or its answer looks wrong, the script exits with an error
and leaves the file untouched. An API key is optional: set OPENALEX_API_KEY.
"""

import argparse
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

import bibtexparser
import requests
from bibtexparser.bparser import BibTexParser

OPENALEX_URL = "https://api.openalex.org/works"
DEFAULT_AUTHOR = "A5073372555"  # Alireza G. Tafreshi, UBC
DEFAULT_BIB = Path(__file__).resolve().parent.parent / "_bibliography" / "papers.bib"

# DOIs to leave off the page, lowercase, e.g. "10.1234/abcd".
IGNORE_DOIS = set()

# OpenAlex work type -> BibTeX entry type. Other types are skipped.
TYPES = {
    "article": "article",
    "review": "article",
    "letter": "article",
    "preprint": "article",
    "conference-paper": "inproceedings",
    "book-chapter": "incollection",
    "book": "book",
    "dissertation": "phdthesis",
}

# Fields refreshed on entries that have an openalex_id.
MANAGED_FIELDS = {
    "title", "author", "journal", "booktitle", "school", "publisher", "volume",
    "number", "pages", "year", "month", "doi", "html", "openalex_id",
}
NEW_ENTRY_DEFAULTS = {"bibtex_show": "true"}

FIELD_ORDER = [
    "title", "author", "journal", "booktitle", "school", "volume", "number",
    "pages", "year", "month", "publisher", "doi", "html", "pdf", "abstract",
    "bibtex_show", "selected", "abbr", "preview", "scholar_id", "openalex_id",
]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun",
          "jul", "aug", "sep", "oct", "nov", "dec"]


class SourceError(RuntimeError):
    pass


def fetch_works(author):
    """All works OpenAlex lists for the author."""
    params = {"filter": f"author.id:{author}", "per_page": 100,
              "sort": "publication_date:desc"}
    if os.environ.get("OPENALEX_API_KEY"):
        params["api_key"] = os.environ["OPENALEX_API_KEY"]
    works, page = [], 1
    while True:
        for attempt in range(4):
            try:
                r = requests.get(OPENALEX_URL, params={**params, "page": page}, timeout=30)
                if r.status_code == 200:
                    break
                problem = f"HTTP {r.status_code}"
            except requests.RequestException as exc:
                problem = type(exc).__name__  # the full message could show the key
            if attempt == 3:
                raise SourceError(f"OpenAlex request failed: {problem}")
            time.sleep(5 * 2 ** attempt)
        data = r.json()
        works += data["results"]
        if not data["results"] or len(works) >= data["meta"]["count"]:
            return works
        page += 1


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def tex_escape(s):
    return re.sub(r"(?<!\\)([&%#])", r"\\\1", s.strip())


def format_name(name):
    """'Alireza G Tafreshi' -> 'Tafreshi, Alireza G.'; 'AG Tafreshi' -> 'Tafreshi, A. G.'"""
    parts = name.replace(".", " ").split()
    if len(parts) < 2:
        return name.strip()
    last, given = parts[-1], parts[:-1]
    out = []
    for g in given:
        if len(g) <= 3 and g.isupper():          # initials, e.g. 'AG'
            out.extend(f"{c}." for c in g)
        elif len(g) == 1:
            out.append(g + ".")
        else:
            out.append(g)
    return f"{last}, {' '.join(out)}"


def bare_doi(s):
    return re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", (s or "").strip().lower())


def to_entry(w):
    title = re.sub(r"<[^>]+>", "", w["title"])
    e = {"ENTRYTYPE": TYPES[w["type"]], "openalex_id": w["id"].rsplit("/", 1)[-1],
         "title": tex_escape(re.sub(r"\s+", " ", title))}
    e["author"] = " and ".join(
        format_name(a["author"]["display_name"]) for a in w["authorships"])
    location = w.get("primary_location") or {}
    source = location.get("source") or {}
    venue = source.get("display_name") or ""
    field = {"article": "journal", "phdthesis": "school"}.get(e["ENTRYTYPE"], "booktitle")
    if venue and e["ENTRYTYPE"] != "book":
        e[field] = tex_escape(venue)
    if source.get("host_organization_name"):
        e["publisher"] = tex_escape(source["host_organization_name"])
    b = w.get("biblio") or {}
    if b.get("volume"):
        e["volume"] = b["volume"]
    if b.get("issue"):
        e["number"] = b["issue"]
    first, last = b.get("first_page"), b.get("last_page")
    if first:
        e["pages"] = f"{first}--{last}" if last and last != first else first
    m = re.match(r"(\d{4})-(\d{2})", w.get("publication_date") or "")
    if m:
        e["year"], e["month"] = m.group(1), MONTHS[int(m.group(2)) - 1]
    if w.get("doi"):
        e["doi"] = re.sub(r"^https?://doi\.org/", "", w["doi"])
    elif location.get("landing_page_url"):
        e["html"] = location["landing_page_url"]
    return e


def read_bib(path):
    if not path.exists():
        return []
    parser = BibTexParser(common_strings=True, ignore_nonstandard_types=False)
    parser.homogenize_fields = False
    with path.open(encoding="utf-8") as fh:
        return bibtexparser.load(fh, parser=parser).entries


def make_key(e, taken):
    last = norm(e.get("author", "anon").split(",")[0]).replace(" ", "") or "anon"
    word = next((w for w in norm(e["title"]).split() if len(w) > 3), "paper")
    base = f"{last}{e.get('year', '')}{word}"
    key, i = base, 1
    while key in taken:
        i += 1
        key = f"{base}{chr(ord('a') + i - 1)}"
    taken.add(key)
    return key


def merge(existing, works):
    """Return (entries, changed). Entries keep their order in `existing`."""
    out = [dict(e) for e in existing]
    taken = {e["ID"] for e in out}
    recognised = 0
    # Published versions first, so a preprint of the same paper is a duplicate.
    for w in sorted(works, key=lambda w: w["type"] == "preprint"):
        label = f"{w.get('title')!r} ({w['type']})"
        doi = bare_doi(w.get("doi"))
        if not w.get("title") or w["type"] not in TYPES or w.get("is_retracted"):
            print(f"  skipped: {label}")
            continue
        if doi and doi in IGNORE_DOIS:
            print(f"  ignored: {label}")
            continue
        new = to_entry(w)
        same = [i for i, e in enumerate(out)
                if e.get("openalex_id") == new["openalex_id"]
                or (doi and bare_doi(e.get("doi")) == doi)
                or norm(e.get("title", "").replace("\\", "")) == norm(w["title"])]
        if not same:
            entry = {**NEW_ENTRY_DEFAULTS, **new, "ID": make_key(new, taken)}
            out.append(entry)
            print(f"  new: {label}")
            continue
        recognised += 1
        old = out[same[0]]
        owned = old.get("openalex_id")
        if owned and (owned == new["openalex_id"] or w["type"] != "preprint"):
            kept = {k: v for k, v in old.items() if k not in MANAGED_FIELDS}
            out[same[0]] = {**kept, **new, "ID": old["ID"]}
    if existing and not recognised:
        raise SourceError("none of the papers already listed were found; "
                          "the OpenAlex author ID may have changed")
    return out, out != existing


def sort_key(e):
    year = int(e["year"]) if str(e.get("year", "")).isdigit() else 0
    month = MONTHS.index(e["month"]) + 1 if e.get("month") in MONTHS else 0
    return (-year, -month, norm(e.get("title", "")))


def write_bib(path, entries):
    lines = [
        "---",
        "---",
        "",
        "% New papers are added from OpenAlex by bin/update_publications.py.",
        "% Entries without an openalex_id are never touched. Entries with one are",
        "% refreshed, keeping any extra fields you add (pdf, abstract, selected, ...).",
        "",
    ]
    for e in sorted(entries, key=sort_key):
        fields = [k for k in FIELD_ORDER if k in e]
        fields += sorted(k for k in e if k not in fields and k not in ("ID", "ENTRYTYPE"))
        lines.append(f"@{e.get('ENTRYTYPE', 'misc')}{{{e['ID']},")
        lines += [f"  {k} = {{{e[k]}}}," for k in fields]
        lines += ["}", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--author", default=DEFAULT_AUTHOR, help="OpenAlex author ID")
    ap.add_argument("--bib", type=Path, default=DEFAULT_BIB)
    args = ap.parse_args()
    try:
        works = fetch_works(args.author)
        print(f"OpenAlex lists {len(works)} works")
        entries, changed = merge(read_bib(args.bib), works)
    except SourceError as exc:
        print(f"ERROR: {exc}. papers.bib left unchanged.", file=sys.stderr)
        return 2
    if changed:
        write_bib(args.bib, entries)
        print(f"Updated {args.bib}")
    else:
        print("Nothing to update")
    return 0


if __name__ == "__main__":
    sys.exit(main())
