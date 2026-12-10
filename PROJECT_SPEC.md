# 顶刊周报 · Project spec and handover prompt (as of 2026-12-10)

Paste this whole file into a new AI session (or hand it to whoever takes over) to continue the project.

---

## Your role

You are taking over **顶刊周报**, an automated weekly briefing for *The Innovation* sister journals. The code is in `innovation-reports/`. The current owner leaves in about a month (around 2027-01-10). After that, the project must keep running with **no one maintaining it day to day**.

## Working rules (follow these strictly)

1. **Plan first.** Before changing anything, state what you will change, which files, and how long it will take. Wait for a yes.
2. **One change at a time,** each ending in something the user can open or run. No side projects, no long silent runs.
3. **Don't change the editorial output** (selection rules, format, wording) without the editor's approval. The editor's skill is the spec.
4. **Never print secrets** (API keys, AccessKeys, tokens). The user pastes keys into `.env` themselves.
5. **Never push or publish without an explicit go-ahead,** and never send the user's personal details to outside services.
6. **Nothing may depend on the owner's personal accounts** after handover: GitHub, the AI key and any hosting must belong to a work or shared account.

## Goal and audience

- **What:** every week, pick the most important new papers from top journals and produce, for each section:
  - a WeChat-ready Chinese text;
  - A4 PDF(s);
  - a page on a public website with an archive of past weeks.
- **Sections:** 医学 (medicine), 外科 (surgery), 肿瘤 (oncology). More sister journals can be added later.
- **Readers:** PhD students, editors, surgeons, doctors and physicists, mostly in mainland China, reading inside WeChat. It is a **public** publication, so accuracy and reliable loading in China matter most.

## Editorial standard: the editor's skill

The spec is the editor's skill **surgery-journal-tracker v1.0 (2026-12)**: `SKILL.md`, `references/{screening-rubric, report-template, pubmed-query}.md`, `scripts/{render_report, render_sub_report}.py`.

**Surgery follows it exactly.** Medicine and oncology use the same rules with their own journals, as the skill suggests for reuse.

### Journals

**Surgery: 11 main journals + 6 subspecialty journals**

- **Tier B** (only articles matching the skill's surgery PubMed query): NEJM, Lancet, JAMA, BMJ, Nature, Science, Cell, Nat Med, BJS.
- **Tier A** (all articles): JAMA Surgery, Annals of Surgery.
- **Subspecialty (tier S)**, its own section, with no effect on the main list:

  | Specialty | Journals |
  | --- | --- |
  | 消化内镜 | Endoscopy, GIE |
  | 神经外科 | Neurosurgery, J Neurosurg |
  | 胸外科 | JTCVS |
  | 眼科 | Ophthalmology |

**Medicine (all tier A):** NEJM, Lancet, JAMA, BMJ, Nat Med, Sci Transl Med, Cell Rep Med.

**Oncology (all tier A):** Cancer Cell, Nat Cancer, Cancer Discov, JCO, Lancet Oncol, Ann Oncol, JAMA Oncol, Mol Cancer.

### Sources

- **PubMed E-utilities.** Articles are matched by their PubMed entry date (Entrez date), Monday–Sunday of the ISO week. No API key is needed. Requests send only a tool name, no email.
- **Journal RSS feeds,** for news and short items that PubMed doesn't index.

### Scoring (four parts, total 100)

| Part | Points |
| --- | --- |
| Study design | 30 / 26 / 24 / 18 / 13 / 8 |
| Sample size | 20 / 16 / 12 / 8 / 6 |
| Practice implication | 25 / 21 / 14 / 8 |
| Relevance to the section | 25 / 18 / 12 / 6 |

- An AI screener (DeepSeek) chooses only from these menu values, and its answers are checked:
  - narrative reviews and short texts get design 8;
  - title-only papers are capped at practice 14;
  - a sample size must appear in the abstract (or be the sum of two arms).
- Papers with no abstract are scored ×0.9 and labelled 「标题级判断」.

### Selection (`config/journals.yaml` → `selection`)

| Part | Rule |
| --- | --- |
| ★ 本周必读 | Up to 5 papers scoring ≥ 78; an abstract is required. If fewer than 5 qualify, fill with papers ≥ 65 and say so in 筛选口径 |
| ● 值得速览 | Up to 10 papers scoring ≥ 52 |
| ▲ 速递 · 观点与新闻 | Editorials, comments and news with relevance ≥ 18; up to 10 |
| Subspecialty | Up to 3 per journal, score ≥ 52 |
| Footer | 本期统计 (funnel), 筛选口径 (rules), 本期落选 (title-only list) |

- A paper featured in an earlier week of the **same** section is skipped.
- **Overlap between sections is allowed** (decided 2026-12-10).

### Writing

- A second AI pass writes the Chinese copy, for the picked papers only.
- **Every number must appear in the abstract.** If one doesn't, the copy is retried once with the reason. If it fails again, the item falls back to the quoted English abstract.
- Results are cached in `data/llm_cache.json`, so rebuilding costs nothing.

### Outputs per issue (skill file names)

All in `dist/<section>/archive/<YYYY-Www>/`:

| File | What it is |
| --- | --- |
| `<中文名>_<week>.md` | WeChat text in the skill's `report-template.md` format, ending with "完整解读与往期合集：<link>" and "下期见 👋" |
| `<中文名>_<week>.pdf` | Compact A4 PDF from the skill's `render_report.py --compact` (surgery: 2 pages) |
| `亚专科顶刊周报_<week>.pdf` | Surgery only. Subspecialty PDF with a clickable table of contents, from `render_sub_report.py` |
| `亚专科导读_<week>.md` | Surgery only. Short note to forward with the subspecialty PDF |

The section names are 外科顶刊周报, 医学顶刊周报 and 肿瘤顶刊周报.

### Deliberate deviations from the skill (tell the editor)

- ▲ is capped at 10; the skill has no cap.
- Subspecialty items need a score of at least 52.
- BMJ's RSS feed returns 404 and Annals of Surgery blocks RSS, so both come from PubMed only.

## Current implementation

**Stack:** Python 3.9+ with a `.venv`. PDFs need Chrome or Edge, plus `pypdf` and `pymupdf`. The site is static HTML built with Jinja2.

**Modules (`pipeline/`)**

| Module | What it does |
| --- | --- |
| `pubmed.py` | Fetches candidates from PubMed and RSS |
| `analyze.py` | Classifies study design, extracts sample size, scores by rules, selects ★/●/▲/subspecialty |
| `synthesize.py` | AI screening and AI writing, number checks, builds the WeChat and subspecialty texts |
| `pdf.py` + `render/` | The editor's two renderers, unchanged except one Python 3.9 line. PDFs are cached by content |
| `build.py` | Builds the website (one page per week, tabs per section, week picker, search) and writes the .md and .pdf files next to each issue page |
| `run.py` | Command-line entry point |
| `db.py` | SQLite storage in `data/reports.db` |
| `publish_pages.py` | Publishes to GitHub Pages |

**Data:**
- `data/<section>/<week>.json` holds each report (schema 3). This is the source of truth; the site is rebuilt from it.
- `data/llm_cache.json` holds the AI cache.

**Config:** `config/journals.yaml` has the sections, journals, selection thresholds, `site.pages_repo` and `site.base_url`.

**`.env` settings** (secret values are never shown):
- AI: `LLM_PROVIDER=openai_compat`, `LLM_API_KEY`, `LLM_BASE_URL=https://api.deepseek.com/v1`, `LLM_MODEL=deepseek-chat`.
- Optional: `CHROME_PATH`.
- Unused: `OPENALEX_API_KEY`, `UNPAYWALL_EMAIL`.

**Commands:**
```bash
.venv/bin/python -m pipeline.run                             # last completed week: fetch, score, write, build site + PDFs
.venv/bin/python -m pipeline.run --weeks 2026-W48 2026-W49   # specific weeks, oldest first
.venv/bin/python -m pipeline.run --build-only                # rebuild dist/ from data/ (no fetching, no AI)
.venv/bin/python -m pipeline.publish_pages --dry-run         # what would be published
.venv/bin/python -m pipeline.publish_pages                   # push dist/ to GitHub Pages, wait until live
.venv/bin/python -m pytest -q                                # 21 tests, all passing
```

**Status (2026-12-10):**
- Weeks 2026-W48 and 2026-W49 are generated for all 3 sections, including 8 PDFs.
- The reports are checked in the browser and the PDFs are verified.
- Everything currently runs on the owner's Mac.

## Hosting and operations: agreed target

- **Runs on a company Lenovo laptop (Windows).** Once a week, a scheduled task runs the pipeline and publishes the site to a public link. If the laptop was off on the scheduled day, the task runs when it's next turned on.
- **Public link: GitHub Pages** (free). The GitHub account must use a **work or shared email**, not a personal one. The repository is public, and only the built site goes into it.
- **Weekly use after handover:** the editor opens the link, copies the WeChat text, downloads the PDFs and posts them.
- **Long term:** company-owned hosting, i.e. a company subdomain plus a host in China or Hong Kong. Moving means changing `site.base_url` and the upload step. Leave forwarding pages on github.io so links in old WeChat posts keep working.

## Remaining work (in order; each step needs a go-ahead)

1. **Lenovo readiness** (code; about 45 min). Acceptance: on Windows, the weekly script runs end to end, unattended, and leaves a log file.
   - Force UTF-8 for subprocess output and the console, so Chinese text and emoji don't crash on Chinese-locale Windows.
   - Catch-up: generate any completed week from the last 4 that has no report yet.
   - Support a repo-only GitHub deploy key (an SSH key that can push to this one repository) for unattended pushes.
   - `weekly.cmd`: sets `PYTHONUTF8=1`, runs the pipeline then the publish step, and logs to `logs/`.
   - A PowerShell script that registers the Task Scheduler job. Settings:
     - weekly, **Tuesday 09:00** local time, so PubMed's US Sunday is complete;
     - start when available, allow on battery, wake to run, require network;
     - retry 3 times, 30 minutes apart.
   - A setup guide for the Lenovo.
2. **GitHub account** (the owner; 10 min): a work or shared email, and an empty public repository `innovation-weekly`. Put its address in `site.pages_repo`.
3. **Lenovo setup** (the owner, following the guide; about 1 hour). Acceptance: the link shows the latest week and the schedule is on.
   - Install Python and Git, copy the project folder (including `data/`), create the venv, install requirements, add `.env`.
   - Add the deploy key, run once by hand, then switch on the schedule.
4. **Test in China** (10 min): open the link inside WeChat on two phones in mainland China. If it's too slow or blocked, raise company hosting immediately.
5. **Handover:**
   - Replace the owner's personal DeepSeek key with a company-paid one.
   - Give the editor a one-page note: the link, the weekly routine, and "if it didn't update, check the laptop is on and online".
   - Record who owns the GitHub account and the laptop.

## Known risks

- **China access:** github.io can be slow or unreachable in mainland China and inside WeChat (checked in step 4).
- **IT restrictions:** IT may block installing Python or Git, scheduled tasks, or outbound access to PubMed, DeepSeek or GitHub. A company proxy would need `HTTPS_PROXY`. Ask IT early.
- **Laptop must be on:** it has to be switched on and online at least once a week.
- **No backup of `data/`:** only the built site is copied to GitHub. Back up the project folder to a work drive periodically.
- **AI reliability:** DeepSeek sometimes returns non-JSON. It is retried; papers that still fail fall back to the quoted abstract and show as `mode=partial`.
- **Storage:** the site grows by about 8 MB a week (PDFs). GitHub Pages' 1 GB limit would be reached in about 2 years.
