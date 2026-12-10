"""Candidate collection from PubMed E-utilities and journal RSS feeds.

Ported from the editor's surgery-journal-tracker skill (scripts/pipeline.py, v1.0 2026-12):

* tier A journals: every article; tier B: only articles matching the section's PubMed filter;
  tier S (subspecialty): every article, searched journal by journal and kept in their own group.
* Window: PubMed entry date (EDAT) within the ISO week (Monday–Sunday), so a past week can be rebuilt.
* Errata, retractions and similar notices are dropped; same-title records are merged (abstract wins).
* Anything already featured in an earlier issue of the same section is dropped (the skill's advice:
  compare with earlier reports rather than trusting a "seen" database).
* RSS adds journal news for the ▲ section; tier B/A items must match the section's keywords.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any

import requests

from pipeline.config import JournalConfig, SourceConfig, iso_week_bounds

log = logging.getLogger(__name__)

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
# NCBI asks clients to identify themselves; a tool name is enough (no personal email is sent).
NCBI_TOOL = "innovation_weekly_briefing"
# Some publishers (Cell, LWW) refuse non-browser user agents for RSS.
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
REQUEST_GAP = 0.4  # seconds between E-utilities calls (limit without an API key: 3/s)

EXCLUDE_PUBTYPES = {
    "published erratum",
    "retraction of publication",
    "retracted publication",
    "duplicate publication",
    "expression of concern",
    "biography",
    "portrait",
}
EXCLUDE_TITLE_RE = re.compile(
    r"^(notice of retraction|retraction|revisions in text|correction|erratum|corrigendum|"
    r"expression of concern|in this issue|this week in|editors'? summary|thanks to (our )?(referees|reviewers)|"
    r"jama$|reviewer acknowledg)",
    re.IGNORECASE,
)
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def norm_title(title: str) -> str:
    """Title key used to merge duplicate records and to compare with earlier issues."""
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())[:60]


def _session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = f"{NCBI_TOOL}/1.0"
    return s


def _get(session: requests.Session, url: str, params: dict[str, str] | None = None, timeout: int = 60, retries: int = 3) -> requests.Response | None:
    for attempt in range(retries):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            if resp.status_code == 200:
                return resp
            log.warning("  GET %s -> HTTP %s (%d/%d)", url[:80], resp.status_code, attempt + 1, retries)
        except requests.RequestException as exc:
            log.warning("  GET %s failed (%d/%d): %s", url[:80], attempt + 1, retries, type(exc).__name__)
        time.sleep(2 * (attempt + 1))
    return None


def esearch(session: requests.Session, term: str, start: dt.date, end: dt.date) -> list[str]:
    params = {
        "db": "pubmed",
        "term": term,
        "retmode": "json",
        "retmax": "1000",
        "datetype": "edat",
        "mindate": start.strftime("%Y/%m/%d"),
        "maxdate": end.strftime("%Y/%m/%d"),
        "sort": "pub_date",
        "tool": NCBI_TOOL,
    }
    resp = _get(session, EUTILS + "esearch.fcgi", params)
    time.sleep(REQUEST_GAP)
    if resp is None:
        return []
    try:
        return list(resp.json()["esearchresult"]["idlist"])
    except (ValueError, KeyError) as exc:
        log.warning("  esearch: unexpected reply (%s)", exc)
        return []


def _text(el: ET.Element | None) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def _date(article: ET.Element, journal: ET.Element | None) -> str:
    ad = article.find("ArticleDate")
    if ad is not None and ad.findtext("Year"):
        try:
            return dt.date(int(ad.findtext("Year")), int(ad.findtext("Month") or 1), int(ad.findtext("Day") or 1)).isoformat()
        except ValueError:
            pass
    pd_ = journal.find("JournalIssue/PubDate") if journal is not None else None
    if pd_ is not None and pd_.findtext("Year"):
        month_raw = (pd_.findtext("Month") or "1").strip()
        month = _MONTHS.get(month_raw[:3].lower()) or (int(month_raw) if month_raw.isdigit() else 1)
        day = pd_.findtext("Day") or "1"
        try:
            return dt.date(int(pd_.findtext("Year")), month, int(day) if day.isdigit() else 1).isoformat()
        except ValueError:
            return pd_.findtext("Year") or ""
    return ""


def parse_efetch(xml_bytes: bytes) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        log.warning("  efetch: XML parse error (%s)", exc)
        return []
    out: list[dict[str, Any]] = []
    for art in root.iter("PubmedArticle"):
        med = art.find("MedlineCitation")
        a = med.find("Article") if med is not None else None
        if a is None:
            continue
        journal = a.find("Journal")
        abstract_parts = []
        for t in a.findall("Abstract/AbstractText"):
            txt = _text(t)
            if txt:
                label = t.get("Label")
                abstract_parts.append(f"{label}: {txt}" if label else txt)
        authors, affiliation = [], ""
        for au in a.findall("AuthorList/Author"):
            last = au.findtext("LastName")
            if last:
                if len(authors) < 3:
                    authors.append(f"{au.findtext('ForeName') or au.findtext('Initials') or ''} {last}".strip())
                if not affiliation:
                    affiliation = _text(au.find("AffiliationInfo/Affiliation"))
            elif au.findtext("CollectiveName") and len(authors) < 3:
                authors.append(au.findtext("CollectiveName"))
        doi = ""
        for eid in art.findall("PubmedData/ArticleIdList/ArticleId"):
            if eid.get("IdType") == "doi" and eid.text:
                doi = eid.text.strip().lower()
                break
        if not doi:
            for eloc in a.findall("ELocationID"):
                if eloc.get("EIdType") == "doi" and eloc.text:
                    doi = eloc.text.strip().lower()
                    break
        pmid = (med.findtext("PMID") or "").strip()
        out.append(
            {
                "pmid": pmid,
                "doi": doi,
                "title": _text(a.find("ArticleTitle")).rstrip(),
                "abstract": "\n".join(abstract_parts),
                "medline_ta": (med.findtext("MedlineJournalInfo/MedlineTA") or "").strip(),
                "iso_abbrev": (journal.findtext("ISOAbbreviation") or "").strip() if journal is not None else "",
                "pub_date": _date(a, journal),
                "authors": authors,
                "affiliation": affiliation[:200],
                "pubtypes": [pt.text.strip() for pt in a.findall("PublicationTypeList/PublicationType") if pt.text],
                "url": f"https://doi.org/{doi}" if doi else f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            }
        )
    return out


def efetch(session: requests.Session, pmids: list[str]) -> list[dict[str, Any]]:
    arts: list[dict[str, Any]] = []
    for i in range(0, len(pmids), 100):
        resp = _get(session, EUTILS + "efetch.fcgi", {"db": "pubmed", "id": ",".join(pmids[i : i + 100]), "retmode": "xml", "tool": NCBI_TOOL}, timeout=90)
        time.sleep(REQUEST_GAP)
        if resp is not None:
            arts.extend(parse_efetch(resp.content))
    return arts


def _source_for(art: dict[str, Any], sources: list[SourceConfig]) -> SourceConfig | None:
    keys = {art.get("medline_ta", "").lower(), art.get("iso_abbrev", "").lower()}
    for s in sources:
        if s.ta.lower() in keys:
            return s
    return None


def _is_excluded(art: dict[str, Any]) -> bool:
    if {p.lower() for p in art.get("pubtypes", [])} & EXCLUDE_PUBTYPES:
        return True
    return bool(EXCLUDE_TITLE_RE.match((art.get("title") or "").strip()))


def _merge_same_title(arts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    for a in arts:
        key = norm_title(a["title"])
        if not key:
            continue
        prev = by_key.get(key)
        if prev is None or (bool(a.get("abstract")), bool(a.get("doi"))) > (bool(prev.get("abstract")), bool(prev.get("doi"))):
            by_key[key] = a
    return list(by_key.values())


# ---------------------------------------------------------------------------
# RSS
# ---------------------------------------------------------------------------


def _lname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(item: ET.Element, *names: str) -> str:
    for ch in item:
        if _lname(ch.tag) in names and ch.text:
            return ch.text
    return ""


def _rss_date(raw: str) -> dt.date | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return email.utils.parsedate_to_datetime(raw).date()
    except (TypeError, ValueError):
        pass
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def in_pubmed(session: requests.Session, title: str, ta: str) -> bool:
    """True if PubMed already indexes this title in this journal (then it is an article, not news,
    and PubMed lists it in the week it was entered)."""
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9-]{3,}", title)][:8]
    if len(words) < 2:
        return False
    term = " AND ".join(f"{w}[ti]" for w in words) + f' AND "{ta}"[ta]'
    resp = _get(session, EUTILS + "esearch.fcgi", {"db": "pubmed", "term": term, "retmode": "json", "retmax": "0", "tool": NCBI_TOOL}, timeout=30, retries=2)
    time.sleep(REQUEST_GAP)
    try:
        return resp is not None and int(resp.json()["esearchresult"]["count"]) > 0
    except (ValueError, KeyError):
        return False


def fetch_rss(
    session: requests.Session,
    source: SourceConfig,
    start: dt.date,
    end: dt.date,
    keywords: list[str],
    allow_undated: bool,
) -> list[dict[str, Any]]:
    try:
        resp = session.get(source.rss, headers={"User-Agent": BROWSER_UA}, timeout=20)
    except requests.RequestException as exc:
        log.warning("  RSS %s failed: %s (PubMed results are used as usual)", source.short, type(exc).__name__)
        return []
    if resp.status_code != 200:
        log.warning("  RSS %s -> HTTP %s (PubMed results are used as usual)", source.short, resp.status_code)
        return []
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError:
        log.warning("  RSS %s: not a valid feed", source.short)
        return []
    items = []
    for it in (e for e in root.iter() if _lname(e.tag) in ("item", "entry")):
        title = re.sub(r"\s+", " ", _child(it, "title")).strip()
        # Feed housekeeping entries ("JAMA Surgery", "Issue information") are not articles
        if len(title) < 15 or norm_title(title) in (norm_title(source.name), norm_title(source.short)):
            continue
        link = _child(it, "link").strip()
        if not link:
            link = next((ch.get("href", "") for ch in it if _lname(ch.tag) == "link" and ch.get("href")), "")
        desc = re.sub(r"<[^>]+>", " ", _child(it, "description", "summary", "encoded"))
        desc = re.sub(r"\s+", " ", desc).strip()
        day = _rss_date(_child(it, "pubDate", "date", "published", "updated"))
        if day is None and not allow_undated:
            continue
        if day is not None and not (start - dt.timedelta(days=1) <= day <= end + dt.timedelta(days=1)):
            continue
        if keywords and not any(k in f"{title} {desc}".lower() for k in keywords):
            continue
        items.append(
            {
                "title": title,
                "url": link,
                "snippet": desc[:300],
                "pub_date": day.isoformat() if day else "",
                "source_name": source.name,
                "source_short": source.short,
                "tier": source.tier,
                "specialty": source.specialty,
                "weight": source.weight,
                "is_news": True,
            }
        )
    return items


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def collect_candidates(
    journal: JournalConfig,
    week_id: str,
    already_featured: set[str] | None = None,
    sub_rss_max: int = 12,
    use_rss: bool = True,
    allow_undated_rss: bool = False,
) -> dict[str, Any]:
    """Return {"main": [...], "sub": {name: [...]}, "news": [...], "sub_news": {name: [...]}, "counts": {...}}.

    already_featured holds pmid:/doi:/title: keys of items featured in earlier issues of this section.
    """
    start, end = iso_week_bounds(week_id)
    session = _session()
    featured = already_featured or set()

    tier_a = [s for s in journal.sources if s.tier == "A"]
    tier_b = [s for s in journal.sources if s.tier == "B"]
    queries = []
    if tier_a:
        queries.append("(" + " OR ".join(f'"{s.ta}"[ta]' for s in tier_a) + ")")
    if tier_b:
        q = "(" + " OR ".join(f'"{s.ta}"[ta]' for s in tier_b) + ")"
        queries.append(f"{q} AND {journal.pubmed_filter}" if journal.pubmed_filter else q)
    queries += [f'"{s.ta}"[ta]' for s in journal.sub_sources]

    pmids: list[str] = []
    for q in queries:
        ids = esearch(session, q, start, end)
        log.info("  PubMed %s: %d records  [%s]", week_id, len(ids), q[:70])
        pmids.extend(ids)
    pmids = list(dict.fromkeys(pmids))
    raw = efetch(session, pmids)

    kept: list[dict[str, Any]] = []
    for art in raw:
        src = _source_for(art, journal.sources)
        if src is None or _is_excluded(art):
            continue
        keys = {f"pmid:{art['pmid']}", f"title:{norm_title(art['title'])}"} | ({f"doi:{art['doi']}"} if art["doi"] else set())
        if keys & featured:
            continue
        art.update(
            {
                "source_name": src.name,
                "source_short": src.short,
                "tier": src.tier,
                "specialty": src.specialty,
                "weight": src.weight,
                "is_news": False,
            }
        )
        kept.append(art)
    kept = _merge_same_title(kept)

    news: list[dict[str, Any]] = []
    sub_news: dict[str, list[dict[str, Any]]] = {}
    if use_rss:
        known = {norm_title(a["title"])[:50] for a in raw} | {k[6:][:50] for k in featured if k.startswith("title:")}
        for src in journal.sources:
            if not src.rss:
                continue
            is_sub = src.tier == "S"
            items = fetch_rss(session, src, start, end, [] if is_sub else journal.rss_keywords, allow_undated_rss)
            fresh = []
            for it in items:
                key = norm_title(it["title"])[:50]
                if key in known or f"title:{norm_title(it['title'])}" in featured:
                    continue
                known.add(key)
                if in_pubmed(session, it["title"], src.ta):
                    continue
                fresh.append(it)
            if is_sub:
                sub_news[src.name] = fresh[:sub_rss_max]
            else:
                news.extend(fresh)
            log.info("  RSS %s: %d new items", src.short, len(fresh))

    main = [a for a in kept if a["tier"] != "S"]
    sub: dict[str, list[dict[str, Any]]] = {s.name: [] for s in journal.sub_sources}
    for a in kept:
        if a["tier"] == "S":
            sub[a["source_name"]].append(a)
    return {
        "main": main,
        "sub": sub,
        "news": news,
        "sub_news": sub_news,
        "counts": {"pubmed_hits": len(raw), "after_dedup": len(kept)},
    }
