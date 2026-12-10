"""Classification, the editor's four-part screening score, and issue selection.

Follows the editor's surgery-journal-tracker skill (references/screening-rubric.md, v1.0 2026-12):

  score = study design (0–30) + evidence scale (0–20) + practice implication (0–25) + reader relevance (0–25)

* ★ must-read: score ≥ 78, at most 5, abstract required. If fewer than 5 reach 78, runners-up scoring ≥ 65
  may fill the slots and the method note says so.
* ● worth a glance: score ≥ 52, at most 10. Items without an abstract are judged on the title only:
  score × 0.9 and never ★ (flagged 标题级判断).
* ▲ express: news, letters, comments and editorials (design ≤ 8) with relevance ≥ 18, one line each.
* Subspecialty (tier S) journals: ranked the same way, the best few per journal, never in ★/●.
* Ties are broken by the deterministic score (article-type weight + journal weight).

Design and scale are computed here; practice and relevance need judgement, which the AI screener
(pipeline.synthesize.screen_with_llm) supplies. Without it, conservative keyword fallbacks are used.
"""

from __future__ import annotations

import re
from typing import Any

from pipeline.config import JournalConfig

# ---------------------------------------------------------------------------
# Rubric (screening-rubric.md)
# ---------------------------------------------------------------------------

DESIGN_LEVELS: dict[int, str] = {
    30: "RCT / 指南 / 共识声明",
    26: "meta 分析 / 系统综述",
    24: "前瞻队列 / 目标试验仿真",
    18: "大样本回顾性、注册数据库研究",
    13: "横断面、单中心回顾、质性研究",
    8: "述评 / 方法学讨论 / 评论 / 基础研究（细胞、动物、类器官）",
}
SCALE_LEVELS: dict[int, str] = {20: "样本量 ≥ 5000", 16: "1000–4999", 12: "200–999", 8: "< 200", 6: "摘要未给出样本量"}
PRACTICE_LEVELS: dict[int, str] = {
    25: "阳性结果且可能直接改变现有术式、用药或诊疗流程",
    21: "阴性或非劣效，但足以推翻或放宽现行做法",
    14: "增量证据，支持或细化现有做法",
    8: "仅描述现状 / 提出假说 / 呼吁关注",
}
MIN_ABSTRACT = 120  # shorter "abstracts" are treated as missing

# ---------------------------------------------------------------------------
# Study design detection
# ---------------------------------------------------------------------------

DESIGNS: dict[str, tuple[str, int]] = {
    "guideline": ("共识/指南", 30),
    "rct": ("随机对照试验", 30),
    "meta": ("系统综述/荟萃分析", 26),
    "rct_secondary": ("RCT 二次分析", 24),
    "early_trial": ("早期/单臂临床试验", 24),
    "prospective": ("前瞻性研究", 24),
    "registry": ("大样本登记/人群研究", 18),
    "retro": ("回顾性研究", 13),
    "ai_model": ("模型/算法研究", 13),
    "cross": ("横断面/调查研究", 13),
    "study": ("临床研究", 13),
    "unknown": ("研究", 13),
    "review": ("综述", 8),
    "preclinical": ("基础研究", 8),
    "case": ("病例/技术报告", 8),
    "commentary": ("述评/观点", 8),
    "news": ("新闻", 8),
}

_RE = lambda p: re.compile(p, re.IGNORECASE)  # noqa: E731
RE_GUIDELINE = _RE(
    r"\b(consensus|guidelines?(?![-\s]?(concordant|adherent|recommended|based|directed|discordant|concordance|adherence))|"
    r"position statement|practice parameter|expert panel|delphi)\b"
)
RE_GUIDELINE_ABS = _RE(r"\b(delphi|expert consensus|consensus statement|consensus recommendations?|practice guideline was developed)\b")
RE_META = _RE(r"\b(meta-?analys[ie]s|systematic review|network meta|umbrella review)\b")
RE_RANDOM_TITLE = _RE(r"\b(randomi[sz]ed|randomised|randomization|randomisation)\b")
# Abstract evidence that *this* study randomised people (not just a mention of earlier trials)
RE_RANDOM_ABS = _RE(
    r"(\b(were|was|been|being)\s+(randomly\s+(assigned|allocated)|randomi[sz]ed)\b.{0,40}\b(to|into|between|1:1|2:1)\b)|"
    r"\brandomly (assigned|allocated)\b|\brandomi[sz]ed\s+(\d+:\d+|in a \d|to receive)\b|"
    r"\b(this|a|the)\s+(multicent(er|re)\s+|open-label\s+|double-blind\s+|phase \w+\s+|pragmatic\s+|cluster\s+)*randomi[sz]ed\b"
)
RE_TRIAL = _RE(r"\btrials?\b")
RE_SECONDARY = _RE(r"\b(secondary analysis|post hoc|post-hoc|exploratory analysis|ancillary study|prespecified analysis)\b")
RE_EARLY = _RE(r"\b(phase (i|ii|1|2|1b|2a|2b|i/ii|1/2)\b|single-arm|first-in-human|pilot (study|trial)|feasibility (study|trial))")
RE_PRECLIN = _RE(r"\b(mice|mouse|murine|rats?|in vitro|xenografts?|cell lines?|zebrafish|porcine|animal models?)\b")
RE_PROSPECTIVE = _RE(r"\bprospective(ly)?\b")
RE_REGISTRY = _RE(r"\b(nationwide|population-based|national (database|registry|cohort)|registry|claims data|target trial emulation|biobank|seer|ncdb|nsqip|medicare|electronic health records?)\b")
RE_RETRO = _RE(r"\b(retrospective(ly)?|cohort|case-control|chart review)\b")
RE_CROSS = _RE(r"\b(cross-sectional|survey|questionnaire)\b")
RE_REVIEW_TITLE = _RE(
    r"\b(review|overview|state of the art|primer|advances in|future directions|landscape|challenges and opportunities|"
    r"current status|roadmap|therapeutic advances)\b"
)
RE_CASE = _RE(r"\b(case reports?|case series|technical note|how i do it|video vignette|surgical technique)\b")
RE_AI = _RE(r"\b(deep learning|machine learning|artificial intelligence|large language models?|foundation models?|neural network)\b")

RE_SHORT_FORM_TITLE = _RE(
    r"\b(editorial|commentary|invited commentary|perspective|viewpoint|correspondence|comment on|comments? on|"
    r"in memoriam|obituary|book review|letter to the editor|spotlight|authors?['’]? reply|in reply|reply to|response to)\b"
)
RE_NOISE_TITLE = _RE(
    r"\b(erratum|corrigendum|correction to|retraction|retracted|expression of concern|withdrawn|visual abstract|"
    r"author reflections|highlighted research|research highlights?|"
    r"in this issue|news in brief|research watch)\b"
)
RE_RESEARCH_TITLE = _RE(
    r"\b(trial|study|cohort|analysis|randomi[sz]ed|outcomes?|association|associated|risk|effects?|versus|vs\.?|"
    r"phase|retrospective|prospective|patients|efficacy|safety|incidence|prevalence|predict\w*|comparison|evaluation|"
    r"contributions?|impact|trends?|predictors?|factors|validation|development|feasibility|experience|cost|"
    r"disparit\w*|mortality|survival|complications?|registry|nationwide|population|survey|consensus|guidelines?|"
    r"recommendations|"
    # declarative research titles ("X sustains Y", "X regulates Y")
    r"sustains?|drives?|regulates?|promotes?|enables?|induces?|reveals?|predicts?|improves?|reduces?|increases?|"
    r"confers?|mediates?|suppresses?|inhibits?|identifies|defines?|underlies|controls?|shapes?|triggers?)\b"
)

ENDPOINT_TERMS = (
    "mortality", "survival", "complication", "recurrence", "readmission", "guideline",
    "quality of life", "adverse event", "hazard ratio", "odds ratio", "relative risk",
)

# ---------------------------------------------------------------------------
# Sample size extraction
# ---------------------------------------------------------------------------

_N_UNITS = (
    r"(?:patients|participants|individuals|adults|children|adolescents|women|men|people|persons|cases|eyes|"
    r"subjects|procedures|infants|neonates|pregnancies|operations|surgeries|survivors|veterans|donors|"
    r"recipients|respondents|mothers|births|admissions|encounters|users|residents|implants|lesions|tumou?rs)"
)
RE_N_WORDS = re.compile(
    r"(\d{1,3}(?:[,   ]\d{3})+|\d+(?:\.\d+)?)(\s*(?:million|billion))?\s+(?:[A-Za-z-]+\s+){0,3}?" + _N_UNITS + r"\b",
    re.IGNORECASE,
)
RE_N_EQ = re.compile(r"\b[nN]\s*=\s*(\d{1,3}(?:[,   ]\d{3})+|\d+)\b")
# Head-counts of people screened are not the analysed sample
RE_N_SCREENED = re.compile(r"^.{0,30}\b(screened|assessed for eligibility|approached|invited|contacted)\b", re.IGNORECASE)


def _to_int(num: str, mult: str | None = None) -> int | None:
    clean = re.sub(r"[,   ]", "", num)
    try:
        val = float(clean)
    except ValueError:
        return None
    if mult:
        m = mult.strip().lower()
        val *= 1_000_000 if m == "million" else 1_000_000_000
    elif "." in clean:
        return None  # "2.5 patients" is not a head-count
    return int(val)


def extract_sample_size(abstract: str) -> int | None:
    """Largest plausible head-count mentioned in the abstract (None when absent)."""
    if not abstract:
        return None
    best: int | None = None
    for m in RE_N_WORDS.finditer(abstract):
        val = _to_int(m.group(1), m.group(2))
        if val is None or val < 5:
            continue
        if not m.group(2) and 1900 <= val <= 2100 and "," not in m.group(1):
            continue  # likely a year ("2019 patients" is vanishingly rare)
        if val > 50_000_000_000:
            continue
        if RE_N_SCREENED.search(abstract[m.end(): m.end() + 60]):
            continue
        best = val if best is None else max(best, val)
    for m in RE_N_EQ.finditer(abstract):
        val = _to_int(m.group(1))
        if val and val >= 5:
            best = val if best is None else max(best, val)
    return best


def format_n(n: int | None) -> str:
    if not n:
        return ""
    if n >= 1_000_000:
        val = n / 1_000_000
        return f"{val:.1f}".rstrip("0").rstrip(".") + " 百万"
    if n >= 10_000:
        val = n / 10_000
        return f"{val:.1f}".rstrip("0").rstrip(".") + " 万"
    return f"{n:,}"


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def is_noise(paper: dict[str, Any]) -> bool:
    return bool(RE_NOISE_TITLE.search(paper.get("title") or "")) or paper.get("doc_type") in ("erratum", "retraction")


def is_short_form(paper: dict[str, Any]) -> bool:
    """Editorials, commentaries and other pieces without original data."""
    if paper.get("is_preprint"):
        return False
    title = paper.get("title") or ""
    if paper.get("doc_type") in ("editorial", "letter", "paratext"):
        return True
    if RE_SHORT_FORM_TITLE.search(title):
        return True
    if RE_REVIEW_TITLE.search(title) or RE_GUIDELINE.search(title):
        return False
    has_abstract = len(paper.get("abstract") or "") >= 120
    if not has_abstract and paper.get("doc_type") != "review" and not RE_RESEARCH_TITLE.search(title):
        return True
    return False


def detect_design(paper: dict[str, Any]) -> str:
    title = paper.get("title") or ""
    abstract = paper.get("abstract") or ""
    text = f"{title} {abstract}"
    if is_short_form(paper):
        return "commentary"
    if RE_GUIDELINE.search(title):
        return "guideline"
    if RE_META.search(title):
        return "meta"
    if RE_RANDOM_TITLE.search(title) and RE_TRIAL.search(title):
        return "rct_secondary" if RE_SECONDARY.search(text) else "rct"
    if (paper.get("doc_type") == "review" or RE_REVIEW_TITLE.search(title)) and not RE_TRIAL.search(title):
        return "review"
    if RE_META.search(abstract):
        return "meta"
    if RE_RANDOM_ABS.search(abstract):
        return "rct_secondary" if RE_SECONDARY.search(text) else "rct"
    if RE_EARLY.search(text):
        return "early_trial"
    if RE_CASE.search(title):
        return "case"
    n = paper.get("sample_size")
    if RE_PRECLIN.search(text) and not (n and n >= 30):
        return "preclinical"
    if paper.get("doc_type") == "review" or RE_REVIEW_TITLE.search(title):
        return "review"
    if RE_GUIDELINE_ABS.search(abstract):
        return "guideline"
    if RE_REGISTRY.search(text):
        return "registry"
    if RE_PROSPECTIVE.search(text):
        return "prospective"
    if RE_RETRO.search(text):
        return "retro"
    if RE_AI.search(text):
        return "ai_model"
    if RE_CROSS.search(text):
        return "cross"
    return "study" if abstract else "unknown"


def tag_paper_themes(paper: dict[str, Any], journal: JournalConfig) -> tuple[list[str], int]:
    """Return (theme ids ranked by keyword hits, total hits). No match -> ([], 0)."""
    title_low = (paper.get("title") or "").lower()
    text = " ".join(
        [title_low, (paper.get("abstract") or "").lower(), " ".join(paper.get("concepts") or []).lower()]
    )
    scored: list[tuple[int, int, str]] = []
    total = 0
    for order, theme in enumerate(journal.themes):
        hits = 0
        for kw in theme.keywords:
            if kw in text:
                hits += 2 if kw in title_low else 1
        if hits > 0:
            scored.append((hits, -order, theme.id))
            total += hits
    scored.sort(reverse=True)
    return [tid for _, _, tid in scored[:3]], total




# ---------------------------------------------------------------------------
# Per-item preparation
# ---------------------------------------------------------------------------

SHORT_PUBTYPES = {"editorial", "comment", "letter", "news", "interview", "personal narrative", "lecture", "address", "newspaper article"}


def doc_type_from_pubtypes(pubtypes: list[str]) -> str:
    pts = {p.lower() for p in pubtypes}
    if pts & {"news", "newspaper article"}:
        return "news"
    if pts & {"editorial", "comment", "interview", "personal narrative", "lecture", "address"}:
        return "editorial"
    if "letter" in pts:
        return "letter"
    if pts & {"review", "systematic review", "meta-analysis", "scoping review"}:
        return "review" if not pts & {"systematic review", "meta-analysis"} else "article"
    return "article"


def classify_design(p: dict[str, Any]) -> str:
    """Design key from PubMed publication types first, then from title/abstract wording."""
    pts = {x.lower() for x in p.get("pubtypes") or []}
    if p.get("is_news"):
        return "news"
    if pts & SHORT_PUBTYPES:
        return "commentary"
    if pts & {"practice guideline", "guideline", "consensus development conference", "consensus development conference, nih"}:
        return "guideline"
    if pts & {"randomized controlled trial", "equivalence trial", "pragmatic clinical trial"}:
        text = f"{p.get('title') or ''} {p.get('abstract') or ''}"
        return "rct_secondary" if RE_SECONDARY.search(text) else "rct"
    if pts & {"meta-analysis", "systematic review", "network meta-analysis"}:
        return "meta"
    return detect_design(p)


def deterministic_score(p: dict[str, Any], type_weights: dict[str, int], block: list[str]) -> int:
    """The skill's tie-break score: best article-type weight (or a high-precision text inference) + journal weight."""
    pts = {x.lower() for x in p.get("pubtypes") or []}
    base = max([type_weights.get(x, 0) for x in pts] or [0]) or type_weights.get("_default", 45)
    if not pts & set(block) and base < 80:
        abstract = p.get("abstract") or ""
        idx = abstract.upper().find("RESULTS")
        hay = f"{p.get('title') or ''} {abstract[:idx] if idx > 0 else abstract[:600]}".lower()
        for pattern, score in (
            (r"randomly assigned|randomi[sz]ed controlled trial|non-?inferiority trial|equivalence trial", 100),
            (r"clinical practice guideline|practice guideline|consensus statement", 95),
            (r"meta-analysis", 85),
            (r"systematic review", 80),
        ):
            if re.search(pattern, hay):
                base = max(base, score)
                break
    return base + int(p.get("weight") or 0)


def scale_points(n: int | None, has_abstract: bool) -> int:
    if not has_abstract or n is None:
        return 6
    if n >= 5000:
        return 20
    if n >= 1000:
        return 16
    if n >= 200:
        return 12
    return 8


def fallback_practice(p: dict[str, Any]) -> int:
    """Without the AI screener: research with a strong design counts as incremental evidence."""
    if not p["has_abstract"] or p["levels"]["design"] <= 8:
        return 8
    return 14 if p["levels"]["design"] >= 24 else 8


def fallback_relevance(p: dict[str, Any]) -> int:
    hits = p.get("theme_hits", 0)
    if p.get("tier") in ("A", "S"):
        return 25 if hits >= 3 else 18
    if hits >= 3:
        return 18
    return 12 if hits >= 1 else 6


def prepare_item(p: dict[str, Any], journal: JournalConfig, type_weights: dict[str, int], block: list[str]) -> dict[str, Any]:
    p["doc_type"] = "news" if p.get("is_news") else doc_type_from_pubtypes(p.get("pubtypes") or [])
    p["has_abstract"] = len(p.get("abstract") or "") >= MIN_ABSTRACT
    p["theme_ids"], p["theme_hits"] = tag_paper_themes(p, journal)
    p["sample_size"] = extract_sample_size(p.get("abstract") or "") if p["has_abstract"] else None
    p["design"] = classify_design(p)
    p["design_zh"] = DESIGNS[p["design"]][0]
    design_pts = DESIGNS[p["design"]][1]
    if p["design"] == "retro" and (p["sample_size"] or 0) >= 1000:
        design_pts = 18  # 大样本回顾性
    p["short_form"] = p["design"] in ("commentary", "news")
    p["noise"] = is_noise(p)
    p["levels"] = {"design": design_pts, "scale": scale_points(p["sample_size"], p["has_abstract"])}
    p["levels"]["practice"] = fallback_practice(p)
    p["levels"]["relevance"] = fallback_relevance(p)
    p["screened_by"] = "rules"
    p["det_score"] = deterministic_score(p, type_weights, block)
    return p


def total_score(p: dict[str, Any], title_level_factor: float) -> int:
    raw = sum(p["levels"].values())
    p["title_level"] = not p["has_abstract"] and not p.get("is_news")
    return int(round(raw * title_level_factor)) if not p["has_abstract"] else int(raw)


def item_key(p: dict[str, Any]) -> str:
    return p.get("pmid") or p.get("doi") or p.get("url") or p.get("title", "")


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _rank(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda p: (p["score"], p["det_score"], len(p.get("abstract") or "")), reverse=True)


def select_issue(candidates: dict[str, Any], sel: dict[str, float]) -> dict[str, Any]:
    """Assign ★ / ● / ▲ / subspecialty / rejected from scored candidates (see module docstring)."""
    main = [p for p in candidates["main"] if not p["noise"]]
    research = _rank([p for p in main if not p["short_form"]])
    short = [p for p in main if p["short_form"]] + list(candidates.get("news") or [])

    must = [p for p in research if p["has_abstract"] and p["score"] >= sel["must_read_score"]][: int(sel["must_read_max"])]
    reached = len(must)
    if reached < sel["must_read_max"]:
        taken = {item_key(p) for p in must}
        for p in research:
            if len(must) >= sel["must_read_max"]:
                break
            if item_key(p) not in taken and p["has_abstract"] and p["score"] >= sel["must_read_fill_score"]:
                p["fill"] = True
                must.append(p)
    taken = {item_key(p) for p in must}
    glance = [p for p in research if item_key(p) not in taken and p["score"] >= sel["glance_score"]][: int(sel["glance_max"])]
    taken |= {item_key(p) for p in glance}

    express_pool = sorted(
        [p for p in short if p["levels"]["relevance"] >= 18],
        key=lambda p: (p["levels"]["relevance"], int(p.get("weight") or 0), p["det_score"]),
        reverse=True,
    )
    express = express_pool[: int(sel["express_max"])]
    taken |= {item_key(p) for p in express}
    rejected = _rank([p for p in main if item_key(p) not in taken])

    subspecialty = []
    for name, papers in (candidates.get("sub") or {}).items():
        pool = [p for p in papers if not p["noise"]] + list((candidates.get("sub_news") or {}).get(name, []))
        ranked = _rank(pool)
        picked = [p for p in ranked if p["score"] >= sel["glance_score"]][: int(sel["sub_per_journal"])]
        subspecialty.append({"journal": name, "count": len(pool), "items": picked})

    return {
        "must_read": must,
        "must_read_reached": reached,
        "glance": glance,
        "express": express,
        "rejected": rejected,
        "subspecialty": subspecialty,
    }
