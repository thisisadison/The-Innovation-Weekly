"""PDF output with the editor's renderers (pipeline/render/, from the skill), cached by content.

A PDF is only re-rendered when its text changes, so rebuilding the site is fast and unchanged PDFs keep
identical bytes (the publish step then skips them). Needs Google Chrome, Edge or Chromium (or CHROME_PATH).
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from pipeline.config import PROJECT_ROOT

log = logging.getLogger("pipeline.pdf")

RENDER_VERSION = "skill-v1.0"  # bump if the vendored renderers or their options change
MODULES = {"main": ["pipeline.render.render_report", "--compact"], "sub": ["pipeline.render.render_sub_report"]}


def chrome_available() -> bool:
    try:
        from pipeline.render.render_report import _find_chrome

        _find_chrome()
        return True
    except SystemExit:
        return False


def render_pdf(md_text: str, out_pdf: Path, kind: str, cache_dir: Path, used: set[str] | None = None) -> bool:
    key = hashlib.sha256(f"{RENDER_VERSION}|{kind}|{md_text}".encode("utf-8")).hexdigest()[:32]
    cached = cache_dir / f"{key}.pdf"
    if used is not None:
        used.add(cached.name)
    if not cached.is_file():
        module, *flags = MODULES[kind]
        with tempfile.TemporaryDirectory() as td:
            md_path, pdf_path = Path(td) / "report.md", Path(td) / "report.pdf"
            md_path.write_text(md_text, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", module, str(md_path), str(pdf_path), *flags],
                    cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=420,
                )
            except subprocess.TimeoutExpired:
                log.warning("PDF %s timed out", out_pdf.name)
                return False
            if proc.returncode != 0 or not pdf_path.is_file():
                log.warning("PDF %s failed: %s", out_pdf.name, (proc.stderr or proc.stdout).strip()[-400:])
                return False
            cache_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(pdf_path, cached)
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(cached, out_pdf)
    return True


def prune_cache(cache_dir: Path, used: set[str]) -> None:
    """Drop cached PDFs that no current issue uses (old drafts of an issue)."""
    if not cache_dir.is_dir():
        return
    for f in cache_dir.glob("*.pdf"):
        if f.name not in used:
            f.unlink()
