"""Publish dist/ to GitHub Pages from this computer.

    python -m pipeline.publish_pages --dry-run   # show what would be published; pushes nothing
    python -m pipeline.publish_pages             # push dist/ to the gh-pages branch, then check the live site

The repo is site.pages_repo in config/journals.yaml (e.g. git@github.com:owner/innovation-weekly.git).
Pushing uses this computer's own git login (SSH key or keychain); no token is stored in the project.

Each publish replaces the gh-pages branch with one fresh commit holding exactly dist/, so the repo stays
the size of the site instead of growing with every week's PDFs. The archive itself is rebuilt from
data/ on every run, so nothing is lost: data/ (on this computer) is the source of truth.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

from pipeline.config import load_config, pages_url

BRANCH = "gh-pages"
# Commits are published, so they carry a neutral identity rather than the git user's own name and email.
COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "Innovation Weekly publisher",
    "GIT_AUTHOR_EMAIL": "publisher@innovation-weekly.invalid",
    "GIT_COMMITTER_NAME": "Innovation Weekly publisher",
    "GIT_COMMITTER_EMAIL": "publisher@innovation-weekly.invalid",
}
SKIP_NAMES = {".DS_Store", "Thumbs.db"}


def newest_week(dist: Path) -> str:
    raw = (dist / "weeks-data.js").read_text(encoding="utf-8")
    weeks = json.loads(raw[raw.index("=") + 1 :].strip().rstrip(";"))["weeks"]
    return weeks[0]["w"] if weeks else ""


def stage_site(dist: Path, out: Path) -> tuple[int, int]:
    """Copy dist/ into out/ ready for Pages; returns (files, bytes)."""
    shutil.copytree(dist, out, ignore=shutil.ignore_patterns(*SKIP_NAMES))
    (out / ".nojekyll").write_text("", encoding="utf-8")  # serve files as they are, no Jekyll processing
    files = [f for f in out.rglob("*") if f.is_file()]
    return len(files), sum(f.stat().st_size for f in files)


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env={**os.environ, **COMMIT_ENV})
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip())
    return proc.stdout.strip()


def push_site(site: Path, repo: str, message: str, branch: str = BRANCH) -> None:
    _git(["init", "-q", "-b", branch], site)
    _git(["add", "-A"], site)
    _git(["commit", "-q", "-m", message], site)
    _git(["push", "-q", "--force", repo, f"HEAD:refs/heads/{branch}"], site)


def check_live(url: str, week: str, wait_s: int = 300) -> str | None:
    """Wait for GitHub Pages to serve this build. Returns a problem description, or None when live."""
    marker = f'data-week="{week}"'
    deadline = time.time() + wait_s
    last = ""
    while time.time() < deadline:
        try:
            r = requests.get(url, params={"t": int(time.time())}, timeout=20)
            if r.status_code == 200 and marker in r.text:
                return None
            last = f"HTTP {r.status_code}" + (" (older build still served)" if r.status_code == 200 else "")
        except requests.RequestException as exc:
            last = type(exc).__name__
        time.sleep(15)
    if last.startswith("HTTP 404"):
        return (
            "the address returns 404. Turn Pages on once: repo Settings → Pages → Build and deployment → "
            f"Source: Deploy from a branch → Branch: {BRANCH}, folder / (root) → Save. Then wait a minute."
        )
    return f"not live after {wait_s // 60} minutes ({last}). Pages can be slow; check the repo's Actions tab."


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish dist/ to GitHub Pages")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be published without pushing")
    parser.add_argument("--no-check", action="store_true", help="Do not wait for the live site after pushing")
    args = parser.parse_args()

    cfg = load_config()
    dist = cfg.dist_dir
    if not (dist / "index.html").is_file():
        sys.exit("dist/ is empty. Run: python -m pipeline.run")
    repo = cfg.site.pages_repo
    if not repo:
        sys.exit('Set site.pages_repo in config/journals.yaml, e.g. "git@github.com:owner/innovation-weekly.git"')
    url = pages_url(repo)
    if not url:
        sys.exit(f"site.pages_repo is not a GitHub repo address: {repo}")
    week = newest_week(dist)
    if cfg.site.base_url.rstrip("/") != url.rstrip("/"):
        print(f"Note: WeChat texts link to {cfg.site.base_url or '(no address)'}, not {url}")

    with tempfile.TemporaryDirectory() as td:
        site = Path(td) / "site"
        n_files, n_bytes = stage_site(dist, site)
        print(f"{n_files} files, {n_bytes / 1e6:.1f} MB, newest week {week} -> {repo} ({BRANCH})")
        if args.dry_run:
            print(f"Dry run: nothing pushed. Site address: {url}")
            return
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        try:
            push_site(site, repo, f"Publish {week} ({stamp})")
        except RuntimeError as exc:
            msg = str(exc)
            hint = ""
            if "Repository not found" in msg or "does not appear to be a git repository" in msg:
                hint = "\nCreate the repo on github.com first (Public, no README), and check the name in site.pages_repo."
            elif "Permission denied" in msg or "Authentication failed" in msg:
                hint = "\nThis computer's GitHub login cannot push to that repo."
            sys.exit(f"Push failed: {msg}{hint}")
    print(f"Pushed. Site: {url}")
    if args.no_check:
        return
    print("Waiting for GitHub Pages to serve the new build (usually under 2 minutes)...")
    problem = check_live(url, week)
    print(f"Live: {url}" if problem is None else f"Check: {problem}")


if __name__ == "__main__":
    main()
