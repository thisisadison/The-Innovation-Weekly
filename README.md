# The Innovation 顶刊周报 · Weekly Briefing

Automated weekly briefing for *The Innovation* sister journals (*Medicine*, *Surgery*, *Oncology*, expandable to every sister journal), built to the editor's **surgery-journal-tracker skill v1.0 (2026-12)**. Surgery follows the skill exactly; medicine and oncology use the same rules with their own journals, as the skill suggests for reuse.

Each issue has:

- **★ 本周必读** — up to 5 papers scoring ≥ 78: Chinese title, English title, 2–3 sentence summary, 💡 一句话, 入选依据, DOI. Papers without an abstract never qualify. If fewer than 5 reach 78, the list is filled from papers ≥ 65 and 筛选口径 says so.
- **● 值得速览** — up to 10 papers scoring ≥ 52, one line each. Papers without an abstract are marked 「标题级判断」 and scored ×0.9.
- **▲ 速递 · 观点与新闻** — editorials, comments, letters and journal news with relevance ≥ 18.
- **亚专科顶刊** (surgery) — Endoscopy, GIE, Neurosurgery, J Neurosurg, JTCVS and Ophthalmology, up to 3 per journal, with a short 导读. They don't take places in the main list.
- **本期统计 / 筛选口径 / 本期落选** — the funnel, the rubric and the papers that didn't make it (title only).

## Where papers come from and how they are scored

- **Source:** PubMed E-utilities, by Entrez date over the ISO week (Monday–Sunday). The general journals (NEJM, Lancet, JAMA, BMJ, Nature, Science, Cell, Nat Med, BJS) only contribute articles that match the skill's surgery query. JAMA Surgery and Annals of Surgery contribute everything. Journal RSS feeds add news items that PubMed doesn't index.
- **Scoring:** the skill's rubric (`references/screening-rubric.md`):

  | Part | Points |
  | --- | --- |
  | Study design | 30 / 26 / 24 / 18 / 13 / 8 |
  | Sample size | 20 / 16 / 12 / 8 / 6 |
  | Practice implication | 25 / 21 / 14 / 8 |
  | Relevance to the section's readers | 25 / 18 / 12 / 6 |

  An AI screener (DeepSeek) chooses only from these menus. Its answers are checked: narrative reviews and short texts score 8 for design, title-only papers are capped at 14 for practice, and a sample size must appear in the abstract. Without an AI key, rule-based estimates are used.
- **Writing:** a second AI pass writes the Chinese copy for the selected papers only. Every number is checked against the abstract. Copy with a number the abstract doesn't contain is sent back once with the reason, then falls back to the quoted abstract. Accepted results are cached in `data/llm_cache.json`, so rebuilding is free.
- **No repeats:** a paper featured in an earlier issue of the same section is skipped.

## Outputs per issue

Next to each issue page, in `dist/<journal>/archive/<YYYY-Www>/`, using the skill's file names:

| File | What it is |
| --- | --- |
| `外科顶刊周报_<week>.md` | WeChat text in the skill's `report-template.md` format, ending with this issue's link |
| `外科顶刊周报_<week>.pdf` | Compact 2-page A4 PDF (`render_report.py --compact`) |
| `亚专科顶刊周报_<week>.pdf` | Subspecialty PDF with a clickable table of contents (`render_sub_report.py`) |
| `亚专科导读_<week>.md` | Short note for forwarding the subspecialty PDF |

Medicine and oncology use `医学顶刊周报_…` and `肿瘤顶刊周报_…` and have no subspecialty files. The two renderers are the editor's scripts, unchanged apart from one Python 3.9 compatibility line (`pipeline/render/`). PDFs need Google Chrome, Edge or Chromium (or `CHROME_PATH`). They are cached by content, so a rebuild only renders what changed. Without Chrome, the site falls back to print-to-PDF.

The issue page has buttons for 复制微信文本, 下载 PDF, 亚专科 PDF and 复制亚专科导读.

## Site layout: one page per week, journals as sliding tabs

Every page is one week. A sliding tab bar (医学 / 外科 / 肿瘤 …) switches between the sister journals published that week. A separate **选择周次** sheet moves between weeks: pick a year, then a week grouped by month.

| Path | What it is |
| --- | --- |
| `dist/index.html` | The latest week. Opens on the journal the reader chose last time |
| `dist/<journal>/index.html` | Fixed link that always shows that journal's latest issue |
| `dist/<journal>/archive/<YYYY-Www>/index.html` | Permanent link for one issue |
| `dist/weeks-data.js`, `dist/search-data.js` | Week list and search index (loaded on demand) |

A week is filed under the month its Thursday falls in (the ISO rule). Pages are self-contained static HTML with no external CDN, fonts or libraries, and relative links throughout.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # LLM settings; PubMed needs no key
```

## Running

```bash
.venv/bin/python -m pipeline.run                             # the last completed week
.venv/bin/python -m pipeline.run --weeks 2026-W48 2026-W49   # specific weeks, oldest first
```

- `--journals medicine surgery` — only some sections
- `--refetch` — query PubMed again (otherwise the stored candidates for that week are reused)
- `--build-only` — re-render `dist/` from `data/<journal>/<week>.json`
- `--no-pdf` — skip PDFs (faster while editing templates)

Issues in an older format are skipped by the site build until that week is regenerated.

Preview: `python3 -m http.server 8765 --directory dist`

## AI settings (DeepSeek now, Qwen later)

Any OpenAI-compatible service works. In `.env`:

```
LLM_PROVIDER=openai_compat
LLM_API_KEY=<key>
LLM_BASE_URL=https://api.deepseek.com/v1      # Qwen: https://dashscope-intl.aliyuncs.com/compatible-mode/v1
LLM_MODEL=deepseek-chat                        # Qwen: qwen-plus
```

To change a prompt, bump `SCREEN_VERSION` or `COPY_VERSION` in `pipeline/synthesize.py`. Only that step is re-run for cached papers.

## Adding or changing a section

Sections live under `journals:` in `config/journals.yaml`. Each section has:

- `relevance_label` and `relevance_levels` — the rubric's fourth part;
- optional `filter.pubmed_query` and `rss_keywords`;
- `sources` — each with `name`, `short`, `ta` (PubMed journal abbreviation), `tier` (A = all articles, B = only those matching the filter, S = subspecialty), `weight` and optional `rss` and `specialty`.

Thresholds and caps are under `selection:`. Run `python -m pipeline.run --journals <slug> --weeks <week>` after a change.

Set `site.base_url` to the public origin of `dist/`. The WeChat text then ends with the issue's permanent link; it is filled in at build time.

## Publishing (GitHub Pages, from this computer)

Reports are generated on this computer; GitHub Pages only serves the finished files, so the computer only needs to be on for the weekly run.

One-time setup:

1. On github.com, create a **public** repository (no README). Pages is free only for public repos.
2. Put its address in `config/journals.yaml` → `site.pages_repo`, e.g. `git@github.com:owner/innovation-weekly.git`. The site address (`https://owner.github.io/innovation-weekly/`) is derived from it and used for the link in the WeChat text.
3. Rebuild so the WeChat texts carry that link: `.venv/bin/python -m pipeline.run --build-only`
4. Publish, then turn Pages on once: repo **Settings → Pages → Deploy from a branch → `gh-pages`, `/ (root)`**.

Every week:

```bash
.venv/bin/python -m pipeline.run                 # fetch, score, write, build site + PDFs
open dist/index.html                              # read it before it goes out
.venv/bin/python -m pipeline.publish_pages       # push to GitHub Pages and wait until it is live
```

Each publish replaces the `gh-pages` branch with one commit holding exactly `dist/`, so the repo stays the size of the site. Commits use a neutral author, not your git name and email. Pushing uses this computer's existing GitHub login (SSH key); no token is stored in the project.
