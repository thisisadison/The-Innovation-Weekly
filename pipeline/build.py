"""Static site builder.

Every page is one week. A sliding tab bar switches between the sister journals published that week;
a separate 选择周次 picker (year -> month -> week) moves between weeks.

Output layout (all links relative, so dist/ works over https:// and file://):

    dist/index.html                              latest week (opens on the reader's last-chosen journal)
    dist/<journal>/index.html                    fixed link that always shows that journal's latest issue
    dist/<journal>/archive/<YYYY-Www>/index.html permanent link for one issue (that week, journal preselected)
    dist/<journal>/archive/<YYYY-Www>/<中文名>_<week>.md|.pdf   WeChat text and PDF (skill file names);
                                                  surgery adds 亚专科顶刊周报_<week>.pdf and 亚专科导读_<week>.md
    dist/<journal>/archive/index.html            redirect: latest issue with the week picker open
    dist/archive/index.html                      redirect: home with the week picker open
    dist/weeks-data.js                           week list for the picker (lazy-loaded)
    dist/search-data.js                          search index (lazy-loaded)
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import shutil
from collections import defaultdict
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from pipeline.config import AppConfig, iso_week_bounds
from pipeline.pdf import chrome_available, prune_cache, render_pdf
from pipeline.synthesize import BYE, SCHEMA_VERSION

log = logging.getLogger("pipeline.build")



def _excerpt(text: str, limit: int = 96) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for stop in ("。", "；", "，"):
        pos = cut.rfind(stop)
        if pos > limit * 0.6:
            return cut[: pos + 1] if stop == "。" else cut[:pos] + "…"
    return cut + "…"


def load_all_saved_reports(cfg: AppConfig) -> dict[str, dict[str, dict[str, Any]]]:
    """{journal_slug: {week_id: report}} for reports in the current schema, newest week first."""
    reports: dict[str, dict[str, dict[str, Any]]] = {}
    for j in cfg.journals:
        j_dir = cfg.data_dir / j.slug
        if not j_dir.is_dir():
            continue
        week_map: dict[str, dict[str, Any]] = {}
        for json_file in sorted(j_dir.glob("*.json")):
            data = json.loads(json_file.read_text(encoding="utf-8"))
            if data.get("schema") != SCHEMA_VERSION:
                log.warning("Skipping %s (old report format; regenerate that week)", json_file)
                continue
            week_map[data["week_id"]] = data
        if week_map:
            reports[j.slug] = dict(sorted(week_map.items(), key=lambda kv: kv[0], reverse=True))
    return reports


def _issue_path(slug: str, week_id: str) -> str:
    return f"{slug}/archive/{week_id}/index.html"


def _top_title(report: dict[str, Any]) -> str:
    first = (report.get("must_read") or report.get("glance") or [None])[0]
    return f"【{first['source_short']}】{first.get('title_zh') or first['title_en']}" if first else ""


LINK_PREFIX = "完整解读与往期合集"


def wechat_text(report: dict[str, Any], base_url: str) -> str:
    """The WeChat text with this issue's permanent link added before the sign-off. Set at build time,
    so issues written before the site had an address pick it up too."""
    body = report["wechat_text"].rstrip()
    if body.endswith(BYE):
        body = body[: -len(BYE)].rstrip()
    base = (base_url or "").rstrip("/")
    link = f"{LINK_PREFIX}：{base}/{report['journal']['slug']}/archive/{report['week_id']}/" if base else f"{LINK_PREFIX}见周报固定链接。"
    return f"{body}\n\n{link}\n\n{BYE}\n"


def _entry(report: dict[str, Any], number: int, is_latest: bool, base_url: str = "") -> dict[str, Any]:
    j = report["journal"]
    week = report["week_id"]
    has_sub = bool(report.get("sub_text"))
    return {
        "slug": j["slug"],
        "journal_name": j["name"],
        "zh_title": j["zh_title"],
        "label_zh": j.get("label_zh") or j["zh_title"][:2],
        "accent": j["accent"],
        "week_id": week,
        "week_label": report["week_label"],
        "week_num": _week_parts(week)[1],
        "year": issue_month(week)[0],
        "month": issue_month(week)[1],
        "date_short": report["date_short"],
        "number": number,
        "is_latest": is_latest,
        "path": _issue_path(j["slug"], week),
        "dir": f"{j['slug']}/archive/{week}/",
        "top_title": _top_title(report),
        "description": _excerpt(f"{j['zh_title']} {report['week_label']}：{_top_title(report)}", 120),
        "wechat_text": wechat_text(report, base_url),
        "md_name": f"{j['zh_title']}_{week}.md",
        "pdf_name": f"{j['zh_title']}_{week}.pdf",
        "pdf": None,  # set once the PDF exists
        "sub_pdf_name": f"亚专科顶刊周报_{week}.pdf" if has_sub else None,
        "sub_pdf": None,
        "sub_intro_name": f"亚专科导读_{week}.md" if has_sub else None,
        "sub_intro_text": report.get("sub_intro_text") or "",
        "report": report,
    }


def _week_parts(week_id: str) -> tuple[int, int]:
    year, week = week_id.split("-W")
    return int(year), int(week)


def issue_month(week_id: str) -> tuple[int, int]:
    """(year, month) an issue is filed under: the month of the week's Thursday (ISO rule), so each week belongs to one month."""
    start, _ = iso_week_bounds(week_id)
    thursday = start + dt.timedelta(days=3)
    return thursday.year, thursday.month


REDIRECT_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="0; url={target}"><title>往期浏览</title></head>
<body><p><a href="{target}">前往周报并选择周次</a></p></body></html>
"""


def _search_records(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Featured items (with their section) first, then the week's other screened papers (rejected, title only)."""
    j = report["journal"]
    groups = [("必读", report.get("must_read", [])), ("速览", report.get("glance", [])), ("速递", report.get("express", []))]
    groups += [(f"亚专科·{b['specialty']}", b["items"]) for b in report.get("subspecialty", [])]
    records: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(it: dict[str, Any], kind: str) -> None:
        key = it.get("doi") or it["url"]
        if key in seen:
            return
        seen.add(key)
        records.append(
            {
                "j": j["slug"], "jn": j["name"], "jl": j.get("label_zh") or j["zh_title"][:2],
                "w": report["week_id"], "wl": report["week_label"],
                "t": it["title_en"], "tz": it.get("title_zh") or "", "s": it["source_short"], "u": it["url"],
                "doi": it.get("doi") or "", "a": it.get("anchor") or "", "i": [], "k": kind,
                "g": it.get("design_zh") or "", "th": [],
            }
        )

    for kind, items in groups:
        for it in items:
            add(it, kind)
    for it in report.get("rejected", []):
        add(it, "")
    return records


def build_site(cfg: AppConfig, pdf: bool = True) -> dict[str, Any]:
    reports_by_journal = load_all_saved_reports(cfg)
    dist_dir = cfg.dist_dir
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)

    env = Environment(
        loader=FileSystemLoader(str(cfg.templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["n"] = lambda v: f"{int(v):,}"

    # ---- Issue registry -------------------------------------------------
    by_journal: dict[str, list[dict[str, Any]]] = {}  # oldest first
    for j in cfg.journals:
        week_map = reports_by_journal.get(j.slug)
        if not week_map:
            continue
        weeks_asc = sorted(week_map)
        entries = [_entry(week_map[w], i, w == weeks_asc[-1], cfg.site.base_url) for i, w in enumerate(weeks_asc, 1)]
        for i, e in enumerate(entries):
            e["prev"] = entries[i - 1] if i > 0 else None
            e["next"] = entries[i + 1] if i + 1 < len(entries) else None
        by_journal[j.slug] = entries
    by_week: dict[str, list[dict[str, Any]]] = defaultdict(list)  # sister journals in config order
    for j in cfg.journals:
        for e in by_journal.get(j.slug, []):
            by_week[e["week_id"]].append(e)
    total_issues = sum(len(v) for v in by_journal.values())

    week_tpl = env.get_template("week.html")
    built_pages: list[str] = []
    search_records: list[dict[str, Any]] = []

    def write(rel: str, html: str) -> None:
        out = dist_dir / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html, encoding="utf-8")
        built_pages.append(rel)

    def render_week(week_id: str, default_slug: str, root_prefix: str, is_evergreen: bool = False, is_home: bool = False) -> str:
        entries = by_week[week_id]
        default_entry = next(e for e in entries if e["slug"] == default_slug)
        return week_tpl.render(
            site=cfg.site,
            week_id=week_id,
            week_label=entries[0]["week_label"],
            date_short=entries[0]["date_short"],
            entries=entries,
            default_slug=default_slug,
            default_entry=default_entry,
            accent=default_entry["accent"],
            total_issues=total_issues,
            is_evergreen=is_evergreen,
            is_home=is_home,
            root_prefix=root_prefix,
        )

    # ---- WeChat text and PDFs, next to each issue page ------------------------
    pdf_cache = cfg.data_dir / "pdf_cache"
    used: set[str] = set()
    make_pdf = pdf and chrome_available()
    if pdf and not make_pdf:
        log.warning("No Chrome/Edge found (set CHROME_PATH): PDFs skipped, pages fall back to print-to-PDF")
    pdf_count = 0
    for entries in by_journal.values():
        for e in entries:
            out_dir = dist_dir / e["dir"]
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / e["md_name"]).write_text(e["wechat_text"], encoding="utf-8")
            if e["sub_intro_name"]:
                (out_dir / e["sub_intro_name"]).write_text(e["sub_intro_text"], encoding="utf-8")
            if make_pdf:
                if render_pdf(e["wechat_text"], out_dir / e["pdf_name"], "main", pdf_cache, used):
                    e["pdf"] = e["pdf_name"]
                    pdf_count += 1
                if e["sub_pdf_name"] and render_pdf(e["report"]["sub_text"], out_dir / e["sub_pdf_name"], "sub", pdf_cache, used):
                    e["sub_pdf"] = e["sub_pdf_name"]
                    pdf_count += 1
    if make_pdf:
        prune_cache(pdf_cache, used)

    # ---- Issue pages: one week, this journal preselected ---------------------
    for slug, entries in by_journal.items():
        for e in entries:
            search_records.extend(_search_records(e["report"]))
            write(e["path"], render_week(e["week_id"], slug, "../../../"))
            if e["is_latest"]:
                write(f"{slug}/index.html", render_week(e["week_id"], slug, "../", is_evergreen=True))
        write(f"{slug}/archive/index.html", REDIRECT_HTML.format(target="../index.html#weeks"))

    # ---- Data for the week picker and search -------------------------------
    weeks_payload = {
        "journals": {j.slug: {"l": j.label_zh, "c": j.accent} for j in cfg.journals if j.slug in by_journal},
        "weeks": [
            {
                "w": w,
                "y": issue_month(w)[0],
                "m": issue_month(w)[1],
                "n": by_week[w][0]["week_num"],
                "d": by_week[w][0]["date_short"],
                "j": [e["slug"] for e in by_week[w]],
            }
            for w in sorted(by_week, reverse=True)
        ],
    }
    (dist_dir / "weeks-data.js").write_text(
        "window.__INNOVATION_WEEKS__ = " + json.dumps(weeks_payload, ensure_ascii=False, separators=(",", ":")) + ";\n", encoding="utf-8"
    )
    search_js = "window.__INNOVATION_SEARCH__ = " + json.dumps(search_records, ensure_ascii=False, separators=(",", ":")) + ";\n"
    (dist_dir / "search-data.js").write_text(search_js, encoding="utf-8")

    # ---- Home: the latest week -------------------------------------------------
    if by_week:
        newest = max(by_week)
        write("index.html", render_week(newest, by_week[newest][0]["slug"], "./", is_home=True))
        write("archive/index.html", REDIRECT_HTML.format(target="../index.html#weeks"))

    return {"pages": built_pages, "search_records": len(search_records), "issues": total_issues, "weeks": len(by_week), "pdfs": pdf_count}
