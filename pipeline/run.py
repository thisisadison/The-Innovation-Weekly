"""CLI entry point: fetch → AI screening → selection → Chinese copy → static site (+ WeChat text and PDFs)."""

from __future__ import annotations

import argparse
import copy
import json
import logging
from collections import Counter

from pipeline.analyze import prepare_item, select_issue, total_score
from pipeline.build import build_site
from pipeline.config import AppConfig, JournalConfig, current_completed_weeks, load_config
from pipeline.db import get_conn, load_candidates, save_candidates, save_weekly_report
from pipeline.pubmed import collect_candidates, norm_title
from pipeline.synthesize import screen_with_llm, synthesize_report

REPORT_SCHEMA = 3


def featured_keys(cfg: AppConfig, journal_slug: str, week_id: str) -> set[str]:
    """pmid:/doi:/title: keys of everything featured in earlier issues of this section (cross-issue dedupe)."""
    keys: set[str] = set()
    for path in sorted((cfg.data_dir / journal_slug).glob("*.json")):
        if path.stem >= week_id:
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema") != REPORT_SCHEMA:
            continue
        items = data["must_read"] + data["glance"] + data["express"] + [it for b in data["subspecialty"] for it in b["items"]]
        for it in items:
            if it.get("pmid"):
                keys.add(f"pmid:{it['pmid']}")
            if it.get("doi"):
                keys.add(f"doi:{it['doi']}")
            keys.add(f"title:{norm_title(it['title_en'])}")
    return keys


def _all_items(cands: dict) -> list[dict]:
    return (
        cands["main"]
        + [p for v in cands["sub"].values() for p in v]
        + cands["news"]
        + [p for v in cands["sub_news"].values() for p in v]
    )


def build_issue(cfg: AppConfig, conn, journal: JournalConfig, week_id: str, refetch: bool, latest_week: str) -> dict:
    cands = None if refetch else load_candidates(conn, journal.slug, week_id)
    if cands is None:
        print(f"[{journal.slug} {week_id}] Fetching PubMed + RSS...", flush=True)
        cands = collect_candidates(
            journal,
            week_id,
            already_featured=featured_keys(cfg, journal.slug, week_id),
            sub_rss_max=int(cfg.selection["sub_rss_max"]),
            allow_undated_rss=(week_id == latest_week),
        )
        save_candidates(conn, journal.slug, week_id, cands)
    else:
        print(f"[{journal.slug} {week_id}] Using stored candidates (pass --refetch to query PubMed again)", flush=True)
    cands = copy.deepcopy(cands)

    items = _all_items(cands)
    for p in items:
        prepare_item(p, journal, cfg.type_weights, cfg.inference_block_pubtypes)
    stats: Counter[str] = Counter()
    screen_with_llm(cfg, journal, items, stats)
    for p in items:
        p["score"] = total_score(p, float(cfg.selection["title_level_factor"]))
    selection = select_issue(cands, cfg.selection)
    report = synthesize_report(cfg, journal, week_id, selection, cands["counts"], stats)
    save_weekly_report(conn, journal.slug, week_id, report["generated_at"], report["synthesizer_mode"], report)
    out = cfg.data_dir / journal.slug / f"{week_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    c = report["counts"]
    print(
        f"[{journal.slug} {week_id}] Saved {out.name} | candidates={c['after_dedup']} ★{c['must_read']} ●{c['glance']} "
        f"▲{c['express']} sub={c['subspecialty']} rejected={report['rejected_total']} mode={report['synthesizer_mode']} "
        f"ai={dict(stats)}",
        flush=True,
    )
    return report


def run_pipeline(
    cfg: AppConfig,
    weeks: list[str],
    journal_slugs: list[str] | None = None,
    build_only: bool = False,
    refetch: bool = False,
    pdf: bool = True,
) -> None:
    targets = [j for j in cfg.journals if not journal_slugs or j.slug in journal_slugs]
    if not targets:
        raise ValueError(f"No matching journals found for {journal_slugs}")
    if not build_only:
        latest = current_completed_weeks(1)[0]
        with get_conn(cfg.db_path) as conn:
            for j in targets:
                for week_id in sorted(weeks):  # oldest first, so later weeks can drop what earlier ones featured
                    build_issue(cfg, conn, j, week_id, refetch, latest)
    result = build_site(cfg, pdf=pdf)
    print(
        f"Built {len(result['pages'])} HTML pages, {result['issues']} issues, {result['search_records']} indexed papers, "
        f"{result['pdfs']} PDFs -> {cfg.dist_dir}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Build The Innovation weekly briefing")
    parser.add_argument(
        "--weeks",
        nargs="+",
        default=None,
        help="ISO weeks to generate (e.g. 2026-W48 2026-W49). Defaults to the last completed week only, so issues already checked and published are never rewritten.",
    )
    parser.add_argument("--journals", nargs="+", default=None, help="Subset of section slugs (medicine surgery oncology)")
    parser.add_argument("--build-only", action="store_true", help="Rebuild dist/ from data/<section>/<week>.json without fetching or AI calls")
    parser.add_argument("--refetch", action="store_true", help="Query PubMed/RSS again even if candidates for the week are stored")
    parser.add_argument("--no-pdf", action="store_true", help="Skip PDF rendering (needs Chrome)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = load_config()
    run_pipeline(
        cfg,
        weeks=args.weeks or current_completed_weeks(1),
        journal_slugs=args.journals,
        build_only=args.build_only,
        refetch=args.refetch,
        pdf=not args.no_pdf,
    )


if __name__ == "__main__":
    main()
