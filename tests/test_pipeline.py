"""Unit and integration tests for the 顶刊周报 pipeline (PubMed -> rubric -> ★/●/▲ -> WeChat text, PDFs, site)."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import Counter
from pathlib import Path

import pytest

import pipeline.synthesize as synth_mod
from pipeline.analyze import detect_design, extract_sample_size, is_noise, is_short_form, prepare_item, select_issue, total_score
from pipeline.build import build_site, issue_month, wechat_text
from pipeline.config import DEFAULT_SELECTION, AppConfig, JournalConfig, SiteConfig, SourceConfig, ThemeConfig, iso_week_bounds, load_config, prev_iso_week
from pipeline.pubmed import parse_efetch
from pipeline.synthesize import _apply_screen, fit_length, synthesize_report, ungrounded_numbers

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
TYPE_WEIGHTS = {"randomized controlled trial": 30, "meta-analysis": 26, "review": 8, "editorial": 4}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _journal(slug: str = "surgery", accent: str = "#0f766e", with_sub: bool = True) -> JournalConfig:
    sources = [
        SourceConfig(name="Annals of Surgery", short="Ann Surg", ta="Ann Surg", tier="A", weight=10),
        SourceConfig(name="JAMA Surgery", short="JAMA Surg", ta="JAMA Surg", tier="A", weight=10),
    ]
    if with_sub:
        sources.append(SourceConfig(name="Ophthalmology", short="Ophthalmology", ta="Ophthalmology", tier="S", specialty="眼科"))
    return JournalConfig(
        slug=slug,
        name=f"The Innovation {slug.title()}",
        short_code="TIS",
        zh_title="外科顶刊周报" if slug == "surgery" else "肿瘤顶刊周报",
        subtitle="Test subtitle",
        accent=accent,
        accent_soft="#f0fdfa",
        sources=sources,
        themes=[ThemeConfig(id="mis", name_zh="微创外科", name_en="MIS", color="#0f766e", keywords=["robotic", "laparoscopic", "gastrectomy"])],
        label_zh="外科" if slug == "surgery" else "肿瘤",
        relevance_label="外科相关性",
        relevance_levels={25: "直接改变外科决策", 18: "外科相关", 12: "间接相关", 6: "基本无关"},
    )


def _cfg(tmp_path: Path, journals: list[JournalConfig], **llm) -> AppConfig:
    return AppConfig(
        site=SiteConfig(brand="The Innovation", subtitle_zh="sub", subtitle_en="sub", base_url="https://weekly.example.cn"),
        journals=journals,
        root_dir=tmp_path,
        data_dir=tmp_path / "data",
        dist_dir=tmp_path / "dist",
        templates_dir=TEMPLATES,
        db_path=tmp_path / "data" / "reports.db",
        llm_provider=llm.get("llm_provider", "none"),
        llm_api_key=llm.get("llm_api_key"),
        llm_base_url=llm.get("llm_base_url"),
        llm_model=llm.get("llm_model"),
        selection=dict(DEFAULT_SELECTION),
        type_weights=TYPE_WEIGHTS,
        inference_block_pubtypes=[],
    )


RCT_ABSTRACT = (
    "Background: Robotic gastrectomy is increasingly used for gastric cancer. "
    "Methods: In this multicentre randomised trial, 400 patients were randomly assigned to robotic or laparoscopic gastrectomy. "
    "Results: Blood loss was lower with robotic surgery (52 mL vs 87 mL; P=0.003) and lymph node yield was higher (34.1 vs 29.8). "
    "Major complications occurred in 8.5% vs 11.0% (RR 0.77, 95% CI 0.41-1.43). "
    "Conclusions: Robotic gastrectomy reduced blood loss without increasing complications."
)
RETRO_ABSTRACT = (
    "We retrospectively reviewed 1,250 patients who underwent laparoscopic resection for rectal cancer at 12 centres. "
    "Anastomotic leak occurred in 7.2% of patients and was associated with neoadjuvant radiotherapy (OR 1.9). "
    "Five-year survival was 81.4%. These data support selective diversion after neoadjuvant therapy."
)
REVIEW_ABSTRACT = (
    "Procedural sedation is common outside the operating room. This narrative review summarises pharmacology, monitoring "
    "and rescue systems, and discusses newer agents and patients receiving GLP-1 receptor agonists before endoscopy."
)


def _art(pmid: str, title: str, abstract: str = "", source: str = "Ann Surg", pubtypes: list[str] | None = None, **kw) -> dict:
    names = {"Ann Surg": "Annals of Surgery", "JAMA Surg": "JAMA Surgery", "Ophthalmology": "Ophthalmology"}
    base = {
        "pmid": pmid,
        "doi": f"10.1000/{pmid}",
        "title": title,
        "abstract": abstract,
        "pub_date": "2026-12-01",
        "authors": ["Wei Zhang", "Li Chen"],
        "pubtypes": pubtypes or ["Journal Article"],
        "url": f"https://doi.org/10.1000/{pmid}",
        "source_name": names[source],
        "source_short": source,
        "tier": "S" if source == "Ophthalmology" else "A",
        "specialty": "眼科" if source == "Ophthalmology" else "",
        "weight": 10,
        "is_news": False,
    }
    base.update(kw)
    return base


def _candidates(suffix: str = "") -> dict:
    s = suffix
    return {
        "main": [
            _art(f"rct{s}", "Robotic versus laparoscopic gastrectomy for gastric cancer: a randomised clinical trial", RCT_ABSTRACT,
                 pubtypes=["Journal Article", "Randomized Controlled Trial"]),
            _art(f"retro{s}", "Anastomotic leak after laparoscopic resection for rectal cancer", RETRO_ABSTRACT, source="JAMA Surg"),
            _art(f"rev{s}", "Modern practice and safety systems of procedural sedation: a review", REVIEW_ABSTRACT, source="JAMA Surg",
                 pubtypes=["Journal Article", "Review"]),
            _art(f"tl{s}", "Outcomes of neoadjuvant therapy before robotic gastrectomy: a cohort study", ""),
            _art(f"ed{s}", "Robotic surgery and the learning curve", "", pubtypes=["Editorial"]),
        ],
        "sub": {"Ophthalmology": [
            _art(f"oph{s}", "Risk of ischemic optic neuropathy after routine cataract surgery: a self-controlled case series",
                 "In this self-controlled case series of 120,000 patients undergoing routine cataract surgery, the incidence rate ratio "
                 "of ischemic optic neuropathy in the 30 days after surgery was 2.47 (95% CI 1.95-3.12) compared with control periods.",
                 source="Ophthalmology"),
        ]},
        "news": [],
        "sub_news": {},
        "counts": {"pubmed_hits": 9, "after_dedup": 6},
    }


def _score(cfg: AppConfig, journal: JournalConfig, cands: dict, stats: Counter | None = None) -> dict:
    items = cands["main"] + [p for v in cands["sub"].values() for p in v] + cands["news"]
    for p in items:
        prepare_item(p, journal, cfg.type_weights, cfg.inference_block_pubtypes)
    synth_mod.screen_with_llm(cfg, journal, items, stats if stats is not None else Counter())
    for p in items:
        p["score"] = total_score(p, float(cfg.selection["title_level_factor"]))
    return select_issue(cands, cfg.selection)


def _report(cfg: AppConfig, journal: JournalConfig, week: str, suffix: str = "") -> dict:
    cands = _candidates(suffix)
    stats: Counter = Counter()
    return synthesize_report(cfg, journal, week, _score(cfg, journal, cands, stats), cands["counts"], stats)


# ---------------------------------------------------------------------------
# Helpers & classification
# ---------------------------------------------------------------------------


def test_iso_week_helpers() -> None:
    start, end = iso_week_bounds("2026-W49")
    assert start == dt.date(2026, 11, 30)
    assert end == dt.date(2026, 12, 6)
    assert prev_iso_week("2026-W49") == "2026-W48"
    assert prev_iso_week("2026-W01") == "2025-W52"


def test_sample_size_extraction() -> None:
    assert extract_sample_size("A total of 4,884 patients were randomly assigned.") == 4884
    assert extract_sample_size("3201 patients were assessed for eligibility and 599 patients were enrolled.") == 599
    assert extract_sample_size("Using data from more than 75 million adults aged 55 years or older.") == 75_000_000
    assert extract_sample_size("Between 2019 and 2023 we studied outcomes.") is None
    assert extract_sample_size("") is None


def test_design_detection() -> None:
    def design(title: str, abstract: str = "", doc_type: str = "article") -> str:
        p = {"title": title, "abstract": abstract, "doc_type": doc_type}
        p["sample_size"] = extract_sample_size(abstract)
        return detect_design(p)

    assert design("Robotic versus open surgery: a randomized clinical trial", RCT_ABSTRACT) == "rct"
    assert design("2026 AATS/STS expert consensus document: the small aortic root") == "guideline"
    assert design("Targeting RAS in pancreatic cancer: therapeutic advances and future directions", "Trials were randomized to receive therapy in earlier work.") == "review"
    assert design("Robotic surgery and the learning curve", "", "editorial") == "commentary"
    assert is_noise({"title": "Highlighted Research Articles", "doc_type": "article"})
    assert not is_short_form({"title": "Outcomes of neoadjuvant therapy: a cohort study", "abstract": "", "doc_type": "article"})


PUBMED_XML = b"""<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>41000001</PMID>
<Article><Journal><JournalIssue><PubDate><Year>2026</Year><Month>Dec</Month><Day>2</Day></PubDate></JournalIssue>
<ISOAbbreviation>Ann Surg</ISOAbbreviation></Journal>
<ArticleTitle>Robotic gastrectomy: a <i>randomised</i> trial.</ArticleTitle>
<Abstract><AbstractText Label="METHODS">400 patients were randomly assigned.</AbstractText>
<AbstractText Label="RESULTS">Blood loss was lower (P=0.003).</AbstractText></Abstract>
<AuthorList><Author><LastName>Zhang</LastName><ForeName>Wei</ForeName>
<AffiliationInfo><Affiliation>Fudan University, Shanghai, China.</Affiliation></AffiliationInfo></Author></AuthorList>
<PublicationTypeList><PublicationType>Journal Article</PublicationType><PublicationType>Randomized Controlled Trial</PublicationType></PublicationTypeList>
</Article><MedlineJournalInfo><MedlineTA>Ann Surg</MedlineTA></MedlineJournalInfo></MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="pubmed">41000001</ArticleId><ArticleId IdType="doi">10.1097/SLA.0001</ArticleId></ArticleIdList></PubmedData>
</PubmedArticle></PubmedArticleSet>"""


def test_parse_efetch_reads_the_fields_the_report_needs() -> None:
    (art,) = parse_efetch(PUBMED_XML)
    assert art["pmid"] == "41000001" and art["doi"].lower() == "10.1097/sla.0001"
    assert art["title"].startswith("Robotic gastrectomy: a randomised trial")
    assert "METHODS" in art["abstract"] and "P=0.003" in art["abstract"]
    assert art["medline_ta"] == "Ann Surg"
    assert "Randomized Controlled Trial" in art["pubtypes"]
    assert art["url"].startswith("https://doi.org/")


# ---------------------------------------------------------------------------
# Rubric + selection (references/screening-rubric.md)
# ---------------------------------------------------------------------------


def test_rule_scoring_and_selection_follow_the_rubric(tmp_path: Path) -> None:
    journal = _journal()
    cfg = _cfg(tmp_path, [journal])
    cands = _candidates()
    sel = _score(cfg, journal, cands)
    by_id = {p["pmid"]: p for p in cands["main"]}

    rct = by_id["rct"]
    assert rct["levels"]["design"] == 30 and rct["sample_size"] == 400
    assert rct["score"] == sum(rct["levels"].values())
    assert by_id["rev"]["levels"]["design"] == 8  # narrative review = the rubric's 述评 row
    tl = by_id["tl"]
    assert tl["title_level"] and tl["score"] == round(sum(tl["levels"].values()) * 0.9)

    must_ids = [p["pmid"] for p in sel["must_read"]]
    assert all(p["has_abstract"] for p in sel["must_read"])  # no abstract -> never ★
    assert "tl" not in must_ids
    for p in sel["must_read"]:
        assert p["score"] >= cfg.selection["must_read_score"] or (p.get("fill") and p["score"] >= cfg.selection["must_read_fill_score"])
    assert all(p["score"] >= cfg.selection["glance_score"] for p in sel["glance"])
    assert "ed" not in must_ids + [p["pmid"] for p in sel["glance"]]  # editorials only ever go to ▲
    assert [b["journal"] for b in sel["subspecialty"]] == ["Ophthalmology"]
    assert len(sel["subspecialty"][0]["items"]) <= cfg.selection["sub_per_journal"]


def test_ai_screen_is_validated_against_the_rubric() -> None:
    def item(**kw) -> dict:
        p = {"design": "rct", "design_zh": "随机对照试验", "has_abstract": True, "abstract": RCT_ABSTRACT, "is_news": False, "sample_size": None}
        p.update(kw)
        return p

    levels = {25, 18, 12, 6}
    p = item()
    assert _apply_screen(p, {"kind": "research", "design": 30, "sample_size": 400, "practice": 21, "relevance": 25}, levels)
    assert p["levels"]["design"] == 30 and p["levels"]["practice"] == 21
    assert p["sample_size"] == 400 and p["screened_by"] == "ai"
    assert not _apply_screen(item(), {"design": 31, "practice": 21, "relevance": 25}, levels)  # off-menu value
    assert not _apply_screen(item(), {"design": 30, "practice": 21, "relevance": 20}, levels)
    rev = item(design="review", design_zh="综述")
    assert _apply_screen(rev, {"design": 26, "practice": 14, "relevance": 25}, levels) and rev["levels"]["design"] == 8
    made_up = item()
    _apply_screen(made_up, {"design": 30, "sample_size": 9999, "practice": 21, "relevance": 25}, levels)
    assert made_up["sample_size"] is None  # a sample size the abstract does not contain is ignored
    arms = item(abstract="2084 patients received giredestrant and 2086 received standard endocrine therapy; follow-up was 32.3 months.")
    _apply_screen(arms, {"design": 30, "sample_size": 4170, "practice": 21, "relevance": 18}, levels)
    assert arms["sample_size"] == 4170  # the sum of two arms is accepted
    no_abs = item(has_abstract=False, abstract="")
    _apply_screen(no_abs, {"design": 30, "practice": 25, "relevance": 25}, levels)
    assert no_abs["levels"]["practice"] == 14  # title-only items are capped


# ---------------------------------------------------------------------------
# Report + WeChat text (references/report-template.md)
# ---------------------------------------------------------------------------


def test_extractive_report_follows_the_wechat_template(tmp_path: Path) -> None:
    journal = _journal()
    cfg = _cfg(tmp_path, [journal])
    rep = _report(cfg, journal, "2026-W49")
    assert rep["schema"] == 3 and rep["synthesizer_mode"] == "extractive"
    text = rep["wechat_text"]
    assert text.startswith("📋 外科顶刊周报 | 2026 年第 49 周（11.30–12.6）\n\n摘要由原文 abstract 摘录")
    assert "━━ ★ 本周必读 ━━" in text and "\n1.【Ann Surg】" in text
    assert "   入选依据：" in text and "   🔗 https://doi.org/10.1000/rct" in text
    assert "本期统计：" in text and "筛选口径：" in text
    assert text.rstrip().endswith("下期见 👋")
    assert not any(k.startswith("_") for it in rep["must_read"] for k in it)
    # Subspecialty part: PDF source in render_sub_report.py's skeleton, plus the forwardable intro
    sub = rep["sub_text"]
    assert sub.startswith("📋 亚专科顶刊周报 | 2026 年第 49 周") and "{{TOC}}" in sub
    assert "━━━━━━━━━ 眼科 ━━━━━━━━━" in sub and "━━ 眼科 · Ophthalmology ━━" in sub
    assert rep["sub_intro"] and "眼科 1 篇" in rep["sub_intro"]  # plain fallback without AI
    assert "本期收录：眼科·Ophthalmology 1 篇" in rep["sub_intro_text"]


def test_ai_copy_is_number_checked_and_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    journal = _journal(with_sub=False)
    cfg = _cfg(tmp_path, [journal], llm_provider="openai_compat", llm_api_key="test-key", llm_model="deepseek-chat")
    tries: dict[str, int] = {}

    def fake_llm(cfg, system_prompt, user_prompt, max_tokens=4000):
        payload = json.loads(user_prompt)
        if "rubric" in payload:  # screening pass
            out = {}
            for it in payload["items"]:
                rct = "randomised" in it["title"]
                out[it["id"]] = {"kind": "research", "design": 30 if rct else 13, "sample_size": 400 if rct else None,
                                 "practice": 21 if rct else 14, "relevance": 25 if rct else 18}
            return {"items": out}
        if "papers" in payload:  # writing pass
            out = {}
            for p in payload["papers"]:
                tries[p["title"]] = tries.get(p["title"], 0) + 1
                if "randomised" in p["title"] and tries[p["title"]] == 1:
                    out[p["id"]] = {"title_zh": "机器人对比腹腔镜胃切除", "summary_zh": "共纳入 9,999 例。", "takeaway_zh": "x", "rationale_zh": "RCT"}
                elif "randomised" not in p["title"]:
                    out[p["id"]] = {"title_zh": "中文标题", "summary_zh": "一项外科研究的主要发现。", "takeaway_zh": "", "rationale_zh": "回顾性研究"}
                else:
                    out[p["id"]] = {"title_zh": "机器人对比腹腔镜胃切除术：随机对照试验",
                                    "summary_zh": "多中心 RCT 纳入 400 例。出血 52 mL vs 87 mL（P=0.003）。",
                                    "takeaway_zh": "出血更少，并发症不增。", "rationale_zh": "多中心 RCT，n=400 → 可对照现有做法"}
            return {"items": out}
        return {"items": {i["id"]: {"title_zh": "机器人手术与学习曲线"} for i in payload["items"]}}

    monkeypatch.setattr(synth_mod, "_call_llm_json", fake_llm)
    rep = _report(cfg, journal, "2026-W49")
    first = rep["must_read"][0]
    assert first["pmid"] == "rct" and first["generated"] and first["summary_lang"] == "zh"
    assert "9,999" not in rep["wechat_text"] and "400 例" in first["summary"]
    assert tries["Robotic versus laparoscopic gastrectomy for gastric cancer: a randomised clinical trial"] == 2  # rejected, then retried
    assert rep["llm_stats"]["copy_retried"] >= 1 and rep["disclaimer"].startswith("摘要由 AI")
    assert "   💡 一句话：出血更少" in rep["wechat_text"]
    # cached: a rebuild does not call the model again for the same papers
    monkeypatch.setattr(synth_mod, "_call_llm_json", lambda *a, **k: pytest.fail("cache miss"))
    again = _report(cfg, journal, "2026-W49")
    assert again["must_read"][0]["generated"]


def test_fit_length_keeps_whole_sentences() -> None:
    text = "54 例接受新辅助 FLOT 后手术，53 例可分析；病理缓解率 43%。pCR 8%，R0 切除率 83%。"
    assert fit_length(text, 200) == text
    assert fit_length(text, 30) == "54 例接受新辅助 FLOT 后手术，53 例可分析"
    assert fit_length(text, 40) == "54 例接受新辅助 FLOT 后手术，53 例可分析；病理缓解率 43%。"
    assert ungrounded_numbers("纳入 23 例，随访 45 个月", "Twenty-three patients were followed for forty-five months") == []
    assert ungrounded_numbers("纳入 24 例", "Twenty-three patients") == ["24"]


def test_number_grounding() -> None:
    source = "4884 patients; 22.6% vs 24.6% (RR 0.91, 95% CI 0.83-1.01, P=.074)"
    assert ungrounded_numbers("4,884 例，22.6% vs 24.6%（RR 0.91，95% CI 0.83–1.01，P=0.074）", source) == []
    assert ungrounded_numbers("4,884 例，发生率 31.2%", source) == ["31.2"]
    assert ungrounded_numbers("3 个月随访", source) == []  # small counts are often spelled out in English


# ---------------------------------------------------------------------------
# Static site
# ---------------------------------------------------------------------------


def _relative_targets(html: str) -> list[str]:
    return [
        m.group(1)
        for m in re.finditer(r'(?:href|src)="([^"]+)"', html)
        if not m.group(1).startswith(("http://", "https://", "#", "mailto:", "javascript:")) and "'" not in m.group(1)
    ]


def test_build_site_pages_texts_and_search(tmp_path: Path) -> None:
    surgery = _journal()
    oncology = _journal("oncology", accent="#7c3aed", with_sub=False)
    cfg = _cfg(tmp_path, [surgery, oncology])
    for j, week, suffix in [(surgery, "2026-W48", "a"), (surgery, "2026-W49", "b"), (oncology, "2026-W49", "c")]:
        rep = _report(cfg, j, week, suffix)
        out = cfg.data_dir / j.slug / f"{week}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    (cfg.data_dir / "surgery" / "2026-W47.json").write_text(json.dumps({"schema": 2, "week_id": "2026-W47"}), encoding="utf-8")

    res = build_site(cfg, pdf=False)
    pages = set(res["pages"])
    assert {
        "index.html", "archive/index.html", "surgery/index.html", "surgery/archive/index.html",
        "surgery/archive/2026-W48/index.html", "surgery/archive/2026-W49/index.html",
        "oncology/index.html", "oncology/archive/2026-W49/index.html",
    } <= pages
    assert res["issues"] == 3 and res["pdfs"] == 0  # the old-format W47 file is skipped
    dist = cfg.dist_dir
    for rel in pages:
        path = dist / rel
        html = path.read_text(encoding="utf-8")
        assert not re.search(r"<(script|link)[^>]+(src|href)=\"https?://", html, re.I)
        for target in _relative_targets(html):
            assert (path.parent / target.split("#", 1)[0]).resolve().is_file(), f"{rel} -> {target}"
        assert not re.search(r"<ol class=\"(items|core-list)\">\s*</ol>", html)

    # WeChat text and subspecialty intro sit next to the issue page, with the skill's file names
    issue_dir = dist / "surgery/archive/2026-W49"
    md = (issue_dir / "外科顶刊周报_2026-W49.md").read_text(encoding="utf-8")
    assert "\n\n完整解读与往期合集：https://weekly.example.cn/surgery/archive/2026-W49/\n\n下期见 👋\n" in md
    assert (issue_dir / "亚专科导读_2026-W49.md").is_file()
    assert not (dist / "oncology/archive/2026-W49/亚专科导读_2026-W49.md").exists()

    w49 = (issue_dir / "index.html").read_text(encoding="utf-8")
    assert re.findall(r'class="jtab" role="tab" href="#([\w-]+)"', w49) == ["surgery", "oncology"]
    assert 'data-copy="wechat-surgery"' in w49 and 'data-copy="subintro-surgery"' in w49
    assert "★</span>本周必读" in w49 and "亚专科顶刊" in w49 and "本期统计与筛选口径" in w49
    assert "data-print" in w49  # no PDF built: falls back to print-to-PDF

    raw = (dist / "search-data.js").read_text(encoding="utf-8")
    records = json.loads(raw[raw.index("=") + 1 :].strip().rstrip(";"))
    assert any(r["k"] == "必读" and r["a"] for r in records)
    assert any(r["k"].startswith("亚专科") for r in records)
    assert {r["w"] for r in records} == {"2026-W48", "2026-W49"}


def test_wechat_link_is_set_at_build_time() -> None:
    report = {"journal": {"slug": "surgery"}, "week_id": "2026-W49", "wechat_text": "📋 标题\n\n筛选口径：x\n\n下期见 👋\n"}
    assert wechat_text(report, "") == "📋 标题\n\n筛选口径：x\n\n完整解读与往期合集见周报固定链接。\n\n下期见 👋\n"
    linked = wechat_text(report, "https://weekly.example.cn/")
    assert "完整解读与往期合集：https://weekly.example.cn/surgery/archive/2026-W49/\n\n下期见 👋" in linked
    assert linked.count("下期见") == 1


def test_issue_month_follows_the_iso_thursday() -> None:
    assert issue_month("2026-W49") == (2026, 12)  # 30 Nov – 6 Dec: Thursday is 3 Dec
    assert issue_month("2026-W48") == (2026, 11)
    assert issue_month("2026-W01") == (2026, 1)  # starts 29 Dec 2025, filed under January 2026
    assert issue_month("2025-W01") == (2025, 1)


def test_real_config_loads() -> None:
    cfg = load_config()
    assert [j.slug for j in cfg.journals] == ["medicine", "surgery", "oncology"]
    assert [j.label_zh for j in cfg.journals] == ["医学", "外科", "肿瘤"]


def test_grounding_reads_journal_number_typography() -> None:
    from pipeline.synthesize import ungrounded_numbers

    lancet = "Incidence fell by 87·3% (95% CI 80·1–92·0) among 1 234 567 women; HR 0·14."
    assert ungrounded_numbers("发病率下降 87.3%（95% CI 80.1–92.0），共 1,234,567 名女性，HR 0.14", lancet) == []
    assert ungrounded_numbers("HR 0·14", lancet) == []
    jama = "The study included 62 246 patients (28 407 in group A) between 2021 2026."
    assert ungrounded_numbers("纳入 62,246 例患者，其中 A 组 28,407 例", jama) == []
    # Numbers the abstract does not contain are still caught, including totals the model added up itself
    assert ungrounded_numbers("共 90,653 例", jama) == ["90,653"]
    assert ungrounded_numbers("HR 0.41", lancet) == ["0.41"]
    assert ungrounded_numbers("下降 87.4%", lancet) == ["87.4"]


def test_generated_copy_accepted_in_any_layout() -> None:
    from pipeline.synthesize import _generated_map

    copy = {"title_zh": "标题"}
    assert _generated_map({"items": {"p1": copy}}, "p") == {"p1": copy}
    assert _generated_map({"p1": copy, "p2": copy, "lead_zh": "x"}, "p") == {"p1": copy, "p2": copy}
    assert _generated_map({"items": [copy, copy]}, "b") == {"b1": copy, "b2": copy}
    assert _generated_map(None, "p") == {} and _generated_map({"items": None}, "p") == {}


def test_grounding_reads_spaced_thousands_in_generated_text() -> None:
    from pipeline.synthesize import ungrounded_numbers

    source = "A cohort of 28,522 patients with PDAC; median survival 43 months; 26,119 esophageal cancer cases."
    assert ungrounded_numbers("JACS 的 28 522 例胰腺癌队列；26 119 例食管癌", source) == []
    assert ungrounded_numbers("中位生存 43 个月", source) == []
    assert ungrounded_numbers("28 523 例", source) == ["28", "523"]  # wrong total is still caught


def test_github_pages_address_and_publish_to_a_repo(tmp_path: Path) -> None:
    import subprocess

    from pipeline.config import pages_url
    from pipeline.publish_pages import push_site, stage_site

    assert pages_url("git@github.com:Some-Org/innovation-weekly.git") == "https://some-org.github.io/innovation-weekly/"
    assert pages_url("https://github.com/some-org/innovation-weekly") == "https://some-org.github.io/innovation-weekly/"
    assert pages_url("git@github.com:owner/owner.github.io.git") == "https://owner.github.io/"
    assert pages_url("not a repo") == ""

    dist = tmp_path / "dist"
    (dist / "surgery/archive/2026-W49").mkdir(parents=True)
    (dist / "index.html").write_text("<p>首页</p>", encoding="utf-8")
    (dist / "surgery/archive/2026-W49/外科顶刊周报_2026-W49.pdf").write_bytes(b"%PDF-1.4")
    (dist / ".DS_Store").write_bytes(b"junk")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)

    for week in ("2026-W48", "2026-W49"):  # publishing twice keeps a single commit on the branch
        site = tmp_path / f"site-{week}"
        n_files, _ = stage_site(dist, site)
        assert n_files == 3 and (site / ".nojekyll").is_file() and not (site / ".DS_Store").exists()
        push_site(site, str(remote), f"Publish {week}")

    def git(*a: str) -> str:
        return subprocess.run(["git", "--git-dir", str(remote), *a], capture_output=True, text=True, check=True).stdout

    assert git("log", "--format=%s|%an|%ae", "gh-pages").strip() == "Publish 2026-W49|Innovation Weekly publisher|publisher@innovation-weekly.invalid"
    assert "surgery/archive/2026-W49/外科顶刊周报_2026-W49.pdf" in git("-c", "core.quotepath=off", "ls-tree", "-r", "--name-only", "gh-pages")
