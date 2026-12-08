#!/usr/bin/env python3
"""Sync _bibliography/papers.bib with a Google Scholar profile.

Run by .github/workflows/update-publications.yml every week; can also be run
locally:

    pip install bibtexparser==1.4.3 beautifulsoup4 requests
    python bin/update_publications.py

How entries are handled
- Entries with a `scholar_id` field are managed by this script. Their
  bibliographic fields (title, authors, venue, volume, pages, year, ...) are
  refreshed from Scholar on every run; any other field you add by hand
  (pdf, abstract, selected, abbr, preview, doi, ...) is kept.
- Entries without `scholar_id` are yours: never touched or removed.
- Papers deleted from the Scholar profile are removed here too.
- Duplicate Scholar records of the same paper (same year, one title a prefix
  of the other, same first author) are listed once.
- Missing DOIs are looked up on Crossref (exact title + journal match only).

If Scholar blocks the request, the script exits with an error and leaves the
file untouched.
"""

import argparse
import random
import re
import sys
import time
import unicodedata
from pathlib import Path

import bibtexparser
import requests
from bs4 import BeautifulSoup
from bibtexparser.bparser import BibTexParser

SCHOLAR_URL = "https://scholar.google.com/citations"
CROSSREF_URL = "https://api.crossref.org/works"
DEFAULT_USER = "yUTGv4UAAAAJ"
DEFAULT_BIB = Path(__file__).resolve().parent.parent / "_bibliography" / "papers.bib"

# Fields this script owns on managed entries (refreshed from Scholar each run).
MANAGED_FIELDS = {
    "title", "author", "journal", "booktitle", "publisher", "volume",
    "number", "pages", "year", "month", "html", "scholar_id",
}
# Defaults given to newly added entries; editable afterwards.
NEW_ENTRY_DEFAULTS = {"bibtex_show": "true"}

FIELD_ORDER = [
    "title", "author", "journal", "booktitle", "volume", "number", "pages",
    "year", "month", "publisher", "doi", "html", "pdf", "abstract",
    "bibtex_show", "selected", "abbr", "preview", "scholar_id",
]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun",
          "jul", "aug", "sep", "oct", "nov", "dec"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class ScholarBlocked(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Google Scholar
# --------------------------------------------------------------------------

def _get(session, params):
    r = session.get(SCHOLAR_URL, params=params, headers=HEADERS, timeout=30)
    text = r.text
    if r.status_code != 200 or "gs_captcha" in text or "/sorry/" in r.url:
        raise ScholarBlocked(f"Google Scholar returned HTTP {r.status_code} ({r.url})")
    return BeautifulSoup(text, "html.parser")


def list_works(session, user):
    """All rows of the profile's article list."""
    rows, start = [], 0
    while True:
        soup = _get(session, {"user": user, "hl": "en", "cstart": start,
                              "pagesize": 100, "sortby": "pubdate"})
        if not soup.select_one("#gsc_prf_in"):
            raise ScholarBlocked("profile page has no author name; layout changed or blocked")
        page = soup.select("tr.gsc_a_tr")
        for tr in page:
            a = tr.select_one("a.gsc_a_at")
            if not a:  # "There are no articles in this profile."
                continue
            gray = tr.select("div.gs_gray")
            rows.append({
                "id": a.get("href", "").rsplit(":", 1)[-1],
                "title": a.get_text(strip=True),
                "authors": gray[0].get_text(strip=True) if gray else "",
                "venue": gray[1].get_text(strip=True) if len(gray) > 1 else "",
                "year": (tr.select_one(".gsc_a_h") or tr).get_text(strip=True)[:4],
            })
        if len(page) < 100:
            return rows
        start += 100
        time.sleep(random.uniform(2, 4))


def work_details(session, user, work_id):
    """Fields from the paper's Scholar detail page."""
    soup = _get(session, {"view_op": "view_citation", "hl": "en", "user": user,
                          "citation_for_view": f"{user}:{work_id}"})
    title_el = soup.select_one("#gsc_oci_title")
    if not title_el:
        raise ScholarBlocked(f"detail page for {work_id} has no title")
    fields = {}
    for row in soup.select("#gsc_oci_table .gs_scl"):
        k = row.select_one(".gsc_oci_field")
        v = row.select_one(".gsc_oci_value")
        if k and v:
            fields[k.get_text(strip=True)] = v.get_text(" ", strip=True)
    link = soup.select_one("a.gsc_oci_title_link")
    return {"title": title_el.get_text(" ", strip=True),
            "link": link.get("href") if link else "",
            "fields": fields}


# --------------------------------------------------------------------------
# Normalisation helpers
# --------------------------------------------------------------------------

def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def dedupe(rows):
    """Drop duplicate Scholar records of one paper; keep the longest title."""
    kept = []
    for row in sorted(rows, key=lambda r: -len(r["title"])):
        t = norm(row["title"])
        first = norm(row["authors"].split(",")[0]).split()[-1:] or [""]
        dup = False
        for k in kept:
            kt = norm(k["title"])
            kfirst = norm(k["authors"].split(",")[0]).split()[-1:] or [""]
            if (row["year"] == k["year"] and first == kfirst
                    and (kt.startswith(t) or t.startswith(kt))):
                print(f"  duplicate on Scholar, skipped: {row['title']!r} "
                      f"(same paper as {k['title']!r})")
                dup = True
                break
        if not dup:
            kept.append(row)
    return kept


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


def format_authors(s):
    names = [n for n in re.split(r",| and ", s) if n.strip() and n.strip() != "..."]
    return " and ".join(format_name(n) for n in names)


def to_entry(work_id, d):
    f = d["fields"]
    e = {"scholar_id": work_id, "title": tex_escape(d["title"])}
    authors = f.get("Authors") or f.get("Inventors") or ""
    if authors:
        e["author"] = format_authors(authors)
    if f.get("Journal"):
        e["ENTRYTYPE"], e["journal"] = "article", f["Journal"]
    elif f.get("Conference"):
        e["ENTRYTYPE"], e["booktitle"] = "inproceedings", f["Conference"]
    elif f.get("Book"):
        e["ENTRYTYPE"], e["booktitle"] = "incollection", f["Book"]
    elif f.get("Source"):
        e["ENTRYTYPE"], e["journal"] = "article", f["Source"]
    else:
        e["ENTRYTYPE"] = "misc"
    for src, dst in (("Volume", "volume"), ("Issue", "number"),
                     ("Publisher", "publisher")):
        if f.get(src):
            e[dst] = f[src]
    if f.get("Pages"):
        e["pages"] = re.sub(r"\s*[-–]+\s*", "--", f["Pages"])
    date = f.get("Publication date", "")
    m = re.match(r"(\d{4})(?:/(\d{1,2}))?", date)
    if m:
        e["year"] = m.group(1)
        if m.group(2):
            e["month"] = MONTHS[int(m.group(2)) - 1]
    for k in ("journal", "booktitle", "publisher"):
        if k in e:
            e[k] = tex_escape(e[k])
    if d.get("link"):
        e["html"] = d["link"]
    return e


# --------------------------------------------------------------------------
# Crossref DOI lookup
# --------------------------------------------------------------------------

def crossref_doi(e):
    venue = e.get("journal") or e.get("booktitle") or ""
    if not venue:
        return None
    first_author = e.get("author", "").split(",")[0]
    try:
        r = requests.get(CROSSREF_URL, timeout=30, params={
            "query.bibliographic": f"{e['title']} {first_author}",
            "rows": 5, "select": "DOI,title,container-title,issued",
            "mailto": "alireza@zoology.ubc.ca",
        })
        r.raise_for_status()
        items = r.json()["message"]["items"]
    except Exception as exc:  # never fail the sync over a DOI
        print(f"  crossref lookup failed: {exc}")
        return None
    t, v = norm(e["title"].replace("\\", "")), norm(venue.replace("\\", ""))
    for it in items:
        it_title = norm((it.get("title") or [""])[0])
        it_venue = norm((it.get("container-title") or [""])[0])
        it_year = str(((it.get("issued") or {}).get("date-parts") or [[None]])[0][0])
        year_ok = (not str(e.get("year", "")).isdigit()
                   or (it_year.isdigit() and abs(int(it_year) - int(e["year"])) <= 1))
        if it_title == t and it_venue and (it_venue in v or v in it_venue) and year_ok:
            return it["DOI"]
    return None


# --------------------------------------------------------------------------
# BibTeX read / merge / write
# --------------------------------------------------------------------------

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


def merge(existing, scholar_entries):
    by_sid = {e["scholar_id"]: e for e in existing if e.get("scholar_id")}
    taken = {e["ID"] for e in existing}
    out = [e for e in existing if not e.get("scholar_id")]  # manual entries
    seen = set()
    for new in scholar_entries:
        sid = new["scholar_id"]
        seen.add(sid)
        old = by_sid.get(sid)
        if old:
            merged = {k: v for k, v in old.items() if k not in MANAGED_FIELDS}
            merged.update(new)
            merged["ID"] = old["ID"]
        else:
            merged = dict(NEW_ENTRY_DEFAULTS, **new)
            merged["ID"] = make_key(new, taken)
            print(f"  new: {new['title']}")
        if not merged.get("doi"):
            doi = crossref_doi(merged)
            if doi:
                merged["doi"] = doi
        if merged.get("doi"):
            merged.pop("html", None)  # DOI button replaces Scholar's link
        out.append(merged)
    for sid, old in by_sid.items():
        if sid not in seen:
            print(f"  removed (no longer on Scholar): {old.get('title')}")
    return out


def sort_key(e):
    year = int(e["year"]) if str(e.get("year", "")).isdigit() else 0
    month = MONTHS.index(e["month"]) + 1 if e.get("month") in MONTHS else 0
    return (-year, -month, norm(e.get("title", "")))


def write_bib(path, entries):
    lines = [
        "---",
        "---",
        "",
        "% Synced from Google Scholar by bin/update_publications.py.",
        "% Entries with a scholar_id are refreshed automatically: edit their",
        "% metadata on Google Scholar. Extra fields you add here (pdf, abstract,",
        "% selected, abbr, preview, ...) are kept. Entries without scholar_id",
        "% are never touched.",
        "",
    ]
    for e in sorted(entries, key=sort_key):
        fields = [k for k in FIELD_ORDER if k in e]
        fields += sorted(k for k in e if k not in fields and k not in ("ID", "ENTRYTYPE"))
        lines.append(f"@{e.get('ENTRYTYPE', 'misc')}{{{e['ID']},")
        for k in fields:
            lines.append(f"  {k} = {{{e[k]}}},")
        lines.append("}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--user", default=DEFAULT_USER, help="Google Scholar user id")
    ap.add_argument("--bib", type=Path, default=DEFAULT_BIB)
    args = ap.parse_args()

    session = requests.Session()
    try:
        rows = list_works(session, args.user)
        print(f"Scholar profile lists {len(rows)} records")
        rows = dedupe(rows)
        entries = []
        for row in rows:
            time.sleep(random.uniform(2, 5))
            entries.append(to_entry(row["id"], work_details(session, args.user, row["id"])))
    except ScholarBlocked as exc:
        print(f"ERROR: {exc}. papers.bib left unchanged.", file=sys.stderr)
        return 2

    existing = read_bib(args.bib)
    if not entries and any(e.get("scholar_id") for e in existing):
        print("ERROR: Scholar returned no papers; refusing to empty the list.", file=sys.stderr)
        return 3

    write_bib(args.bib, merge(existing, entries))
    print(f"Wrote {args.bib}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
