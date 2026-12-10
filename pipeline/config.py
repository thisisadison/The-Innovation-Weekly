"""Configuration loading and ISO-week calendar utilities."""

from __future__ import annotations

import datetime as dt
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ISO_WEEK_RE = re.compile(r"^(\d{4})-W(0[1-9]|[1-4]\d|5[0-3])$")


@dataclass(frozen=True)
class SourceConfig:
    name: str
    short: str
    ta: str  # PubMed journal abbreviation, used as "<ta>"[ta]
    tier: str = "A"  # A = every article, B = only articles matching the section filter, S = subspecialty group
    weight: int = 0  # journal bonus added to the deterministic (tie-break) score
    rss: str = ""
    specialty: str = ""  # tier S only, e.g. 神经外科


@dataclass(frozen=True)
class ThemeConfig:
    id: str
    name_zh: str
    name_en: str
    color: str
    keywords: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class JournalConfig:
    slug: str
    name: str
    short_code: str
    zh_title: str
    subtitle: str
    accent: str
    accent_soft: str
    sources: list[SourceConfig]
    themes: list[ThemeConfig]
    label_zh: str = ""
    relevance_label: str = "相关性"
    relevance_levels: dict[int, str] = field(default_factory=dict)
    pubmed_filter: str = ""
    rss_keywords: list[str] = field(default_factory=list)

    @property
    def main_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources if s.tier != "S"]

    @property
    def sub_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources if s.tier == "S"]


DEFAULT_SELECTION: dict[str, float] = {
    "must_read_max": 5,
    "must_read_score": 78,
    "must_read_fill_score": 65,
    "glance_max": 10,
    "glance_score": 52,
    "express_max": 10,
    "sub_per_journal": 3,
    "sub_rss_max": 12,
    "rejected_preview": 6,
    "title_level_factor": 0.9,
}


@dataclass(frozen=True)
class SiteConfig:
    brand: str
    subtitle_zh: str
    subtitle_en: str
    title_zh: str = "顶刊周报"
    # Public origin where dist/ is deployed (e.g. https://weekly.example.cn). Used only for the
    # absolute link inside the copy-ready WeChat text; pages themselves always use relative links.
    # Left empty, it is derived from pages_repo.
    base_url: str = ""
    pages_repo: str = ""  # GitHub repo that serves the site with GitHub Pages, e.g. git@github.com:owner/repo.git


@dataclass(frozen=True)
class AppConfig:
    site: SiteConfig
    journals: list[JournalConfig]
    root_dir: Path
    data_dir: Path
    dist_dir: Path
    templates_dir: Path
    db_path: Path
    llm_provider: str
    llm_api_key: str | None
    llm_base_url: str | None
    llm_model: str | None
    selection: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_SELECTION))
    type_weights: dict[str, int] = field(default_factory=dict)
    inference_block_pubtypes: list[str] = field(default_factory=list)

    def get_journal(self, slug: str) -> JournalConfig | None:
        for j in self.journals:
            if j.slug == slug:
                return j
        return None


_GITHUB_REPO_RE = re.compile(r"github\.com[:/]+([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")


def pages_url(repo: str) -> str:
    """GitHub Pages address of a repo URL ('' if it is not a GitHub repo URL)."""
    m = _GITHUB_REPO_RE.search(repo or "")
    if not m:
        return ""
    owner, name = m.group(1).lower(), m.group(2)
    return f"https://{owner}.github.io/" if name.lower() == f"{owner}.github.io" else f"https://{owner}.github.io/{name}/"


def parse_iso_week(week_id: str) -> tuple[int, int]:
    match = ISO_WEEK_RE.match(week_id.strip())
    if not match:
        raise ValueError(f"Invalid ISO week format: {week_id!r} (expected YYYY-Www)")
    return int(match.group(1)), int(match.group(2))


def iso_week_bounds(week_id: str) -> tuple[dt.date, dt.date]:
    year, week = parse_iso_week(week_id)
    start = dt.date.fromisocalendar(year, week, 1)
    end = dt.date.fromisocalendar(year, week, 7)
    return start, end


def prev_iso_week(week_id: str) -> str:
    start, _ = iso_week_bounds(week_id)
    prev_day = start - dt.timedelta(days=7)
    iso = prev_day.isocalendar()
    return f"{iso[0]:04d}-W{iso[1]:02d}"


def current_completed_weeks(n: int = 2, today: dt.date | None = None) -> list[str]:
    ref = today or dt.date.today()
    # Most recent completed Sunday
    days_since_sunday = (ref.weekday() + 1) % 7
    if days_since_sunday == 0:
        days_since_sunday = 7
    last_sunday = ref - dt.timedelta(days=days_since_sunday)
    weeks: list[str] = []
    for i in range(n - 1, -1, -1):
        d = last_sunday - dt.timedelta(days=7 * i)
        iso = d.isocalendar()
        weeks.append(f"{iso[0]:04d}-W{iso[1]:02d}")
    return weeks


def load_config(root_dir: Path | None = None) -> AppConfig:
    root = (root_dir or PROJECT_ROOT).resolve()
    load_dotenv(root / ".env", override=False)

    yaml_path = root / "config" / "journals.yaml"
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}

    site_raw = raw.get("site") or {}
    site = SiteConfig(
        brand=site_raw.get("brand", "The Innovation"),
        subtitle_zh=site_raw.get("subtitle_zh", "跨学科前沿研究周报中心"),
        subtitle_en=site_raw.get("subtitle_en", "Weekly Briefing"),
        title_zh=site_raw.get("title_zh", "顶刊周报"),
        base_url=(site_raw.get("base_url") or "").strip() or pages_url((site_raw.get("pages_repo") or "").strip()),
        pages_repo=(site_raw.get("pages_repo") or "").strip(),
    )

    journals: list[JournalConfig] = []
    for item in raw.get("journals", []):
        sources = [
            SourceConfig(
                name=src["name"],
                short=src.get("short", src["name"]),
                ta=src["ta"],
                tier=str(src.get("tier", "A")).upper(),
                weight=int(src.get("weight", 0)),
                rss=(src.get("rss") or "").strip(),
                specialty=src.get("specialty", ""),
            )
            for src in item.get("sources", [])
        ]
        themes = [
            ThemeConfig(
                id=t["id"],
                name_zh=t["name_zh"],
                name_en=t["name_en"],
                color=t.get("color", "#1e4fd8"),
                keywords=[kw.lower() for kw in t.get("keywords", [])],
            )
            for t in item.get("themes", [])
        ]
        filt = item.get("filter") or {}
        journals.append(
            JournalConfig(
                slug=item["slug"],
                name=item["name"],
                short_code=item["short_code"],
                zh_title=item["zh_title"],
                subtitle=item.get("subtitle", ""),
                accent=item.get("accent", "#1e4fd8"),
                accent_soft=item.get("accent_soft", "#eff5ff"),
                sources=sources,
                themes=themes,
                label_zh=item.get("label_zh") or item["zh_title"][:2],
                relevance_label=item.get("relevance_label", "相关性"),
                relevance_levels={int(k): str(v) for k, v in (item.get("relevance_levels") or {}).items()},
                pubmed_filter=(filt.get("pubmed_query") or "").strip(),
                rss_keywords=[k.lower() for k in filt.get("rss_keywords", [])],
            )
        )

    selection = dict(DEFAULT_SELECTION)
    selection.update(raw.get("selection") or {})

    return AppConfig(
        site=site,
        journals=journals,
        root_dir=root,
        data_dir=root / "data",
        dist_dir=root / "dist",
        templates_dir=root / "templates",
        db_path=root / "data" / "reports.db",
        llm_provider=(os.getenv("LLM_PROVIDER") or "auto").strip().lower(),
        llm_api_key=os.getenv("LLM_API_KEY") or None,
        llm_base_url=(os.getenv("LLM_BASE_URL") or "").strip() or None,
        llm_model=(os.getenv("LLM_MODEL") or "").strip() or None,
        selection=selection,
        type_weights={str(k).lower(): int(v) for k, v in (raw.get("type_weights") or {}).items()},
        inference_block_pubtypes=[str(x).lower() for x in raw.get("inference_block_pubtypes") or []],
    )
