"""Issue synthesis to the editor's standard (surgery-journal-tracker skill v1.0, 2026-12).

Two AI passes, both through the OpenAI-compatible endpoint in .env (DeepSeek today):

1. Screening: every candidate is scored on the four-part rubric (design / scale / practice / relevance);
   answers must come from the rubric's fixed values, and a sample size must appear in the abstract.
2. Writing: Chinese copy for the picked items only, in the skill's report format.

Every number in generated text must appear in the paper's own title/abstract, otherwise that item falls
back to the abstract (原文摘录). Without an API key the issue is still built, with rule-based scores.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import requests

from pipeline.analyze import DESIGN_LEVELS, PRACTICE_LEVELS, format_n, item_key, scale_points
from pipeline.config import AppConfig, JournalConfig, iso_week_bounds, parse_iso_week

log = logging.getLogger("pipeline.synthesize")

SCHEMA_VERSION = 3
PROMPT_VERSION = "v3-2026-12"
# Bump one of these when its prompt changes; only that step is re-run (and re-paid) for cached papers.
SCREEN_VERSION = "s2"
COPY_VERSION = "c2"
SCREEN_BATCH = 8
WRITE_BATCH = 5
EXPRESS_BATCH = 12
LLM_WORKERS = 6
LLM_TIMEOUT = (10, 150)

DISCLAIMER_AI = "摘要由 AI 基于原文 abstract 生成，临床决策请以原文为准。"
DISCLAIMER_EXTRACTIVE = "摘要由原文 abstract 摘录（本期未生成 AI 中文解读），临床决策请以原文为准。"
RULE = "————————————"
BYE = "下期见 👋"

# ---------------------------------------------------------------------------
# Extractive helpers
# ---------------------------------------------------------------------------

_SECTION_LABELS = [
    ("methods and findings", "results"),
    ("conclusions and relevance", "conclusion"),
    ("design, setting, and participants", "methods"),
    ("design, setting and participants", "methods"),
    ("main outcomes and measures", "methods"),
    ("main outcome measures", "methods"),
    ("patients and methods", "methods"),
    ("materials and methods", "methods"),
    ("evidence review", "methods"),
    ("trial registration", "skip"),
    ("background", "background"),
    ("introduction", "background"),
    ("importance", "background"),
    ("context", "background"),
    ("objectives", "background"),
    ("objective", "background"),
    ("aims", "background"),
    ("aim", "background"),
    ("purpose", "background"),
    ("methods", "methods"),
    ("method", "methods"),
    ("design", "methods"),
    ("setting", "methods"),
    ("participants", "methods"),
    ("interventions", "methods"),
    ("intervention", "methods"),
    ("exposures", "methods"),
    ("exposure", "methods"),
    ("results", "results"),
    ("result", "results"),
    ("findings", "results"),
    ("observations", "results"),
    ("conclusions", "conclusion"),
    ("conclusion", "conclusion"),
    ("interpretation", "conclusion"),
    ("funding", "skip"),
]
_SECTION_RE = re.compile(
    r"(?:^|(?<=[.\s]))(" + "|".join(re.escape(lbl) for lbl, _ in _SECTION_LABELS) + r")\s*:\s*",
    re.IGNORECASE,
)
_LABEL_KIND = {lbl: kind for lbl, kind in _SECTION_LABELS}
# BJS-style abstracts: capitalised heading with no colon ("Methods We performed ...")
_BARE_LABELS = [
    "Background", "Introduction", "Objective", "Objectives", "Aim", "Aims", "Purpose", "Importance",
    "Methods", "Method", "Design", "Setting", "Participants", "Results", "Findings", "Conclusion",
    "Conclusions", "Interpretation", "Funding", "Trial registration",
]
_SECTION_BARE_RE = re.compile(
    r"(?:^|(?<=[.\s]))(" + "|".join(sorted(_BARE_LABELS + [x.upper() for x in _BARE_LABELS], key=len, reverse=True))
    + r")\s+(?=[A-Z0-9(])"
)
_SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(])")


def parse_sections(abstract: str) -> dict[str, str]:
    """Split a structured abstract into background/methods/results/conclusion text."""
    text = " ".join((abstract or "").split())
    matches = list(_SECTION_RE.finditer(text))
    if len(matches) < 2:
        matches = list(_SECTION_BARE_RE.finditer(text))
    if len(matches) < 2:
        return {}
    out: dict[str, str] = {}
    for i, m in enumerate(matches):
        kind = _LABEL_KIND.get(m.group(1).lower(), "skip")
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunk = text[m.end():end].strip()
        if kind != "skip" and chunk:
            out[kind] = (out.get(kind, "") + " " + chunk).strip()
    return out


def _sentences(text: str) -> list[str]:
    clean = " ".join((text or "").split()).strip()
    if not clean:
        return []
    return [s.strip() for s in _SENT_RE.split(clean) if len(s.strip()) > 20]


def _truncate(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # Prefer ending on a full sentence (". " followed by a capital — not "95% c.i. 0.74")
    ends = [m.start() for m in re.finditer(r"(?<=[.;])\s+(?=[A-Z])", cut)]
    if ends and ends[-1] > limit * 0.55:
        return cut[: ends[-1]].rstrip(";") + ("" if cut[ends[-1] - 1] == "." else "…")
    return cut.rsplit(" ", 1)[0].rstrip(" ,;:(") + "…"


def extractive_copy(abstract: str) -> tuple[str, str]:
    """(results-focused summary, author conclusion) taken verbatim from the abstract."""
    abstract = " ".join((abstract or "").split())
    if len(abstract) < 120:
        return "", ""
    sections = parse_sections(abstract)
    if sections.get("results"):
        summary = _truncate(sections["results"], 460)
        conclusion = sections.get("conclusion", "")
        if not conclusion:
            sents = _sentences(sections["results"])
            conclusion = sents[-1] if len(sents) > 2 else ""
        return summary, _truncate(conclusion, 320)

    sents = _sentences(abstract)
    if not sents:
        return _truncate(abstract, 460), ""
    conclusion = sents[-1] if len(sents) >= 3 else ""
    body = sents[1:-1] if len(sents) >= 4 else sents[:-1] if conclusion else sents
    with_numbers = [s for s in body if re.search(r"\d", s)]
    chosen = with_numbers or body[:2] or sents[:2]
    summary = _truncate(" ".join(chosen), 460)
    return summary, _truncate(conclusion, 320)




def abstract_for_prompt(text: str, limit: int) -> str:
    """Long abstracts keep their opening and their end (results, interpretation), never only the start."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    head = limit // 5
    return text[:head].rstrip() + " … " + text[-(limit - head - 3) :].lstrip()


def first_sentence(text: str, limit: int = 160) -> str:
    sents = _sentences(" ".join((text or "").split()))
    return _truncate(sents[0], limit) if sents else ""


# ---------------------------------------------------------------------------
# Number grounding
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")


def _norm_num(tok: str) -> str:
    tok = tok.replace(",", "")
    if "." in tok:
        tok = tok.rstrip("0").rstrip(".") or "0"
    return tok


# Journal typography: The Lancet writes decimals with a middle dot ("1·6"), and The Lancet and JAMA
# separate thousands with a space ("62 246"); the model rightly writes "1.6" and "62,246".
_DECIMAL_DOT_RE = re.compile(r"(?<=\d)[\u00b7\u2219\u22c5](?=\d)")
_THOUSANDS_SPACE_RE = re.compile(r"(?<=\d)[ \u00a0\u2009\u202f](?=\d{3}(?!\d))")


_UNITS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
          "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_WORD_NUM_RE = re.compile(
    r"\b(" + "|".join(_TENS[2:]) + r")(?:[- ](" + "|".join(_UNITS[1:10]) + r"))?\b|\b(" + "|".join(_UNITS[13:]) + r")\b",
    re.IGNORECASE,
)


def _word_numbers(text: str) -> set[str]:
    """Spelled-out numbers ("Twenty-three patients") as digits; ≤ 12 are always allowed anyway."""
    out = set()
    for m in _WORD_NUM_RE.finditer(text or ""):
        if m.group(3):
            out.add(str(_UNITS.index(m.group(3).lower())))
        else:
            out.add(str(_TENS.index(m.group(1).lower()) * 10 + (_UNITS.index(m.group(2).lower()) if m.group(2) else 0)))
    return out


def _num_set(text: str) -> set[str]:
    """Every number in the text, read both literally and with journal typography normalised.
    Reading both ways only adds candidates, so a number absent from the source is still caught."""
    text = _DECIMAL_DOT_RE.sub(".", text or "")
    out = set()
    for variant in (text, _THOUSANDS_SPACE_RE.sub("", text)):
        for tok in _NUM_RE.findall(variant):
            out.add(_norm_num(tok))
        # JAMA style drops the leading zero ("P<.001"); the model writes 0.001
        for m in re.finditer(r"(?<![\d.])\.(\d+)", variant):
            out.add(_norm_num("0." + m.group(1)))
    return out | _word_numbers(text)


# A number in generated text, allowing space-separated thousands ("28 522") as one token
_GEN_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*(?:[ \u00a0\u2009\u202f]\d{3}(?!\d)(?:[.,]\d+)*)*")


def _number_ok(n: str, src: set[str]) -> bool:
    if n in src:
        return True
    if n.isdigit() and int(n) <= 12:
        return True  # small counts are often spelled out in English ("three months")
    return n == "95"  # "95% CI"


def ungrounded_numbers(generated: str, source: str) -> list[str]:
    src = _num_set(source)
    missing = []
    for tok in _GEN_NUM_RE.findall(_DECIMAL_DOT_RE.sub(".", generated or "")):
        parts = re.split(r"[ \u00a0\u2009\u202f]", tok)
        if len(parts) > 1:
            # "28 522" is one number if the source has 28,522; otherwise judge the pieces separately
            if _number_ok(_norm_num("".join(parts)), src):
                continue
            missing.extend(p for p in parts if not _number_ok(_norm_num(p), src))
        elif not _number_ok(_norm_num(tok), src):
            missing.append(tok)
    return missing


def is_grounded(generated: str, source: str) -> bool:
    gen_nums = _NUM_RE.findall(generated or "")
    missing = ungrounded_numbers(generated, source)
    if not missing:
        return True
    return len(missing) == 1 and len(gen_nums) >= 8


# ---------------------------------------------------------------------------
# LLM transport
# ---------------------------------------------------------------------------


def _resolve_provider(cfg: AppConfig) -> str:
    provider = cfg.llm_provider
    if provider == "auto":
        provider = "gemini" if "generativelanguage" in (cfg.llm_base_url or "") else "openai_compat"
    return provider


def llm_enabled(cfg: AppConfig) -> bool:
    return bool(cfg.llm_api_key) and cfg.llm_provider != "none"


def _parse_json_text(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def _call_llm_json(cfg: AppConfig, system_prompt: str, user_prompt: str, max_tokens: int = 4000) -> dict[str, Any] | None:
    """One JSON-mode completion. Returns None on any failure (and logs why)."""
    if not llm_enabled(cfg):
        return None
    provider = _resolve_provider(cfg)

    for attempt in range(3):
        try:
            if provider == "gemini":
                model = cfg.llm_model or "gemini-2.5-flash"
                resp = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    params={"key": cfg.llm_api_key},
                    json={
                        "systemInstruction": {"parts": [{"text": system_prompt}]},
                        "contents": [{"parts": [{"text": user_prompt}]}],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "temperature": 0.3,
                            "maxOutputTokens": max_tokens,
                        },
                    },
                    timeout=LLM_TIMEOUT,
                )
            else:
                base_url = (cfg.llm_base_url or "https://api.openai.com/v1").rstrip("/")
                resp = requests.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {cfg.llm_api_key}", "Content-Type": "application/json"},
                    json={
                        "model": cfg.llm_model or "deepseek-chat",
                        "temperature": 0.3,
                        "max_tokens": max_tokens,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                    },
                    timeout=LLM_TIMEOUT,
                )

            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                log.warning("LLM HTTP %s, retrying (%d/2)", resp.status_code, attempt + 1)
                time.sleep(4 * (attempt + 1))
                continue
            if resp.status_code != 200:
                log.warning("LLM HTTP %s: %s", resp.status_code, resp.text[:200].replace("\n", " "))
                return None

            body = resp.json()
            if provider == "gemini":
                cand = body["candidates"][0]
                if cand.get("finishReason") == "MAX_TOKENS":
                    log.warning("LLM output truncated (max tokens)")
                    return None
                text = cand["content"]["parts"][0]["text"]
            else:
                choice = body["choices"][0]
                if choice.get("finish_reason") == "length":
                    log.warning("LLM output truncated (max_tokens=%d)", max_tokens)
                    return None
                text = choice["message"]["content"]
            data = _parse_json_text(text)
            if data is None:
                log.warning("LLM returned non-JSON content")
            return data
        except requests.Timeout:
            log.warning("LLM request timed out (attempt %d/3)", attempt + 1)
            if attempt < 2:
                time.sleep(3)
                continue
            return None
        except (requests.RequestException, KeyError, IndexError, ValueError, TypeError) as exc:
            log.warning("LLM request failed: %s", type(exc).__name__)
            return None
    return None




def _run_batches(fn, batches: list[Any]) -> list[Any]:
    """Run LLM batches concurrently (the transport is stateless); results keep the input order."""
    if not batches:
        return []
    with ThreadPoolExecutor(max_workers=min(LLM_WORKERS, len(batches))) as pool:
        return list(pool.map(fn, batches))


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

class LLMCache:
    """Generated copy and screening scores, so rebuilding an archive never pays twice."""

    def __init__(self, path: Path, model: str):
        self.path = path
        self.model = model
        self.data: dict[str, Any] = {}
        self.dirty = False
        if path.is_file():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                self.data = {}

    def key(self, kind: str, item_id: str) -> str:
        return f"{PROMPT_VERSION}|{self.model}|{kind}|{item_id}"

    def get(self, kind: str, item_id: str) -> dict[str, Any] | None:
        return self.data.get(self.key(kind, item_id))

    def put(self, kind: str, item_id: str, value: dict[str, Any]) -> None:
        self.data[self.key(kind, item_id)] = value
        self.dirty = True

    def save(self) -> None:
        if self.dirty:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            self.dirty = False



def _generated_map(data: dict[str, Any] | None, prefix: str) -> dict[str, Any]:
    """Per-paper copy keyed p1/p2… (or b1/b2… for briefs). Models usually nest it under "items" but
    sometimes return the keys at the top level or as a list; accept all three."""
    if not isinstance(data, dict):
        return {}
    items = data.get("items")
    if isinstance(items, dict):
        return items
    if isinstance(items, list):
        return {f"{prefix}{i}": v for i, v in enumerate(items, 1)}
    return {k: v for k, v in data.items() if re.fullmatch(prefix + r"\d+", k)}



# ---------------------------------------------------------------------------
# Pass 1: AI screening on the editor's rubric
# ---------------------------------------------------------------------------

SCREEN_SYSTEM = """你是《The Innovation》系列「顶刊周报」的筛选编辑。按给定评分表为候选文献逐条打分，用于决定哪些文章值得读者阅读。
规则：
1. 只依据给定的期刊、文章类型、标题与摘要判断，不要臆测。
2. 每个维度只能取评分表里给出的分值之一。
3. 只返回 JSON，不要输出任何其他文字。"""


def _screen_prompt(journal: JournalConfig, batch: list[dict[str, Any]]) -> str:
    items = []
    for i, p in enumerate(batch, 1):
        items.append(
            {
                "id": f"p{i}",
                "journal": p.get("source_short"),
                "type": ", ".join(p.get("pubtypes") or []) or ("RSS 条目" if p.get("is_news") else ""),
                "title": p.get("title"),
                "abstract": abstract_for_prompt(p.get("abstract") or p.get("snippet") or "", 2200) or "（无摘要）",
            }
        )
    payload = {
        "task": f"读者是{journal.label_zh}领域的临床医生与研究者。按评分表为每篇候选打分。",
        "rubric": {
            "design 研究设计强度": {str(k): v for k, v in DESIGN_LEVELS.items()},
            "practice 结论的实践含义": {str(k): v for k, v in PRACTICE_LEVELS.items()},
            f"relevance {journal.relevance_label}": {str(k): v for k, v in sorted(journal.relevance_levels.items(), reverse=True)},
        },
        "rules": [
            "kind：评论、述评、编者按、观点、通讯、回复、新闻、访谈填 short；原创研究、综述、指南填 research。",
            "short 类条目 design 一律为 8；叙述性综述（非系统综述）为 8；RCT 的二次分析或事后分析按 24 计；基础研究（细胞、动物、类器官）为 8。",
            "sample_size：摘要中纳入分析的总样本量（整数，如 4884；分组报告时填各组之和）；没有给出或无摘要填 null。",
            "无摘要条目只能按标题判断，practice 不超过 14。",
        ],
        "items": items,
        "output_format": {"items": {f"p{i}": {"kind": "research|short", "design": 0, "sample_size": None, "practice": 0, "relevance": 0} for i in range(1, len(batch) + 1)}},
    }
    return json.dumps(payload, ensure_ascii=False)


def _apply_screen(p: dict[str, Any], gen: dict[str, Any], relevance_levels: set[int]) -> bool:
    try:
        design, practice, relevance = int(gen.get("design")), int(gen.get("practice")), int(gen.get("relevance"))
    except (TypeError, ValueError):
        return False
    if design not in DESIGN_LEVELS or practice not in PRACTICE_LEVELS or relevance not in relevance_levels:
        return False
    kind = str(gen.get("kind") or "").strip().lower()
    short = p.get("is_news") or p["design"] == "commentary" or (kind == "short" and not p["has_abstract"])
    if short or p["design"] == "review":
        design = 8  # short texts, and narrative reviews (the rubric's 述评 row; systematic reviews are classified as meta)
    if not p["has_abstract"]:
        practice = min(practice, 14)
    n = gen.get("sample_size")
    if isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0 and p["has_abstract"]:
        n = int(n)
        src = _num_set(p.get("abstract") or "")
        ints = sorted({int(x) for x in src if x.isdigit() and 10 <= int(x) < 10_000_000})
        if str(n) in src or any(n - a in ints for a in ints if a < n):  # literal, or the sum of two arms
            p["sample_size"] = n
    p["short_form"] = bool(short)
    if short and p["design"] not in ("commentary", "news"):
        p["design"], p["design_zh"] = "commentary", "述评/观点"
    p["levels"] = {
        "design": design,
        "scale": scale_points(p.get("sample_size"), p["has_abstract"]),
        "practice": practice,
        "relevance": relevance,
    }
    p["screened_by"] = "ai"
    return True


def screen_with_llm(cfg: AppConfig, journal: JournalConfig, items: list[dict[str, Any]], stats: dict[str, int]) -> None:
    """Replace rule-based levels with the AI screener's rubric scores (cached per section and paper)."""
    if not llm_enabled(cfg) or not items:
        return
    cache = LLMCache(cfg.data_dir / "llm_cache.json", cfg.llm_model or "default")
    kind = f"screen-{journal.slug}@{SCREEN_VERSION}"
    levels = set(journal.relevance_levels)
    todo = []
    for p in items:
        cached = cache.get(kind, item_key(p))
        if cached and _apply_screen(p, cached, levels):
            stats["screen_cached"] += 1
        else:
            todo.append(p)
    batches = [todo[i : i + SCREEN_BATCH] for i in range(0, len(todo), SCREEN_BATCH)]
    log.info("  AI screening: %d cached, %d to score in %d batches", len(items) - len(todo), len(todo), len(batches))
    results = _run_batches(lambda b: _call_llm_json(cfg, SCREEN_SYSTEM, _screen_prompt(journal, b), max_tokens=2000), batches)
    for batch, data in zip(batches, results):
        gen = _generated_map(data, "p")
        for i, p in enumerate(batch, 1):
            g = gen.get(f"p{i}")
            if isinstance(g, dict) and _apply_screen(p, g, levels):
                cache.put(kind, item_key(p), g)
                stats["screen_ok"] += 1
            else:
                stats["screen_failed"] += 1
    cache.save()


# ---------------------------------------------------------------------------
# Pass 2: Chinese copy for the picked items
# ---------------------------------------------------------------------------

WRITE_SYSTEM = """你是《The Innovation》系列「顶刊周报」的医学编辑。读者是在微信里阅读的中国临床医生与研究者，希望 5 分钟内扫完本周顶刊。
硬性规则：
1. 只使用给定标题与摘要中的信息。所有数字（样本量、百分比、HR/OR/RR、95% CI、P 值、随访时间）必须与原文完全一致，不得换算、四舍五入或补充原文没有的数字、机构、药名、试验名。
2. 只复述原文结论（设计、样本量、终点、效应量），不作指南级推荐，不写原文没有的结论。
3. title_level=true 的条目没有摘要，只能依据标题谨慎概括；有摘要的条目不要写「摘要未报告」之类的话，结果就在摘要里。
   若条目带有 fix 字段，说明上一版有问题，按 fix 的要求改正。
4. 文风具体、克制，不用「重磅」「突破性」「颠覆」「值得关注」等空话。
5. 中文译题求准；术式、疾病、药物关键词首次出现可括注英文；期刊名使用给定简称。
6. 只返回 JSON，不要输出任何其他文字。"""

KIND_RULES = {
    "must": {
        "title_zh": "中文译题，准确简洁，保留试验名缩写",
        "summary_zh": "2–3 句、合计不超过 160 字：第 1 句设计、人群与样本量；第 2 句主要终点结果（效应量与 95% CI 如有）；第 3 句可写一项安全性或次要结果",
        "takeaway_zh": "💡 一句话：面向临床读者，回答「为什么值得点开」，≤ 40 字，不作推荐",
        "rationale_zh": "入选依据，格式「设计，规模，结果 → 含义」，≤ 50 字",
    },
    "sub": {
        "title_zh": "中文译题，准确简洁",
        "summary_zh": "2 句、合计不超过 100 字：第 1 句设计与样本量（≤ 35 字）；第 2 句主要结果（≤ 60 字）",
        "rationale_zh": "入选依据，格式「设计，规模，结果 → 含义」，≤ 50 字",
    },
    "glance": {
        "title_zh": "中文译题，准确简洁",
        "summary_zh": "一句话概括主要发现（写结果，不写研究设计），≤ 35 字，最多一个关键数字",
    },
}
STYLE_EXAMPLE = {
    "note": "虚构示例，只示范格式与语气；其中的数字与本批论文无关，绝不可抄用",
    "title_zh": "结直肠癌术后 CT 随访间隔 5 年 vs 3 年：非劣效随机对照试验",
    "summary_zh": "多中心 RCT 纳入 [N] 例 II–III 期结直肠癌术后患者，随机分为两种随访间隔。主要终点 [终点] [x]% vs [y]%（差值 [d]，95% CI [a]–[b]），达到预设非劣效界值；次要终点无显著差异。",
    "takeaway_zh": "随访频率减半而结局不劣，直接关系到术后随访资源的安排。",
    "rationale_zh": "RCT，n=[N]，非劣效成立 → 支持随访间隔从 3 年放宽至 5 年",
}


def _write_prompt(batch: list[dict[str, Any]]) -> str:
    papers = [
        {
            "id": f"p{i}",
            "kind": it["kind"],
            "journal": it["source_short"],
            "title": it["title_en"],
            "design_hint": it["design_zh"],
            "title_level": it["title_level"],
            "abstract": abstract_for_prompt(it["_abstract"] or "", 5000),
            **({"fix": it["_retry_note"]} if it.get("_retry_note") else {}),
        }
        for i, it in enumerate(batch, 1)
    ]
    payload = {
        "task": "为下列论文撰写中文解读，按 kind 使用对应字段与篇幅。",
        "fields_by_kind": KIND_RULES,
        "style_example": STYLE_EXAMPLE,
        "papers": papers,
        "output_format": {"items": {f"p{i}": {k: "" for k in KIND_RULES[it["kind"]]} for i, it in enumerate(batch, 1)}},
    }
    return json.dumps(payload, ensure_ascii=False)


def _express_prompt(batch: list[dict[str, Any]]) -> str:
    payload = {
        "task": "为下列观点、述评、通讯与新闻各写一行中文描述（忠实译题或概括主题，≤ 40 字）。",
        "items": [
            {"id": f"e{i}", "journal": it["source_short"], "title": it["title_en"], "snippet": (it["_abstract"] or "")[:300]}
            for i, it in enumerate(batch, 1)
        ],
        "output_format": {"items": {f"e{i}": {"title_zh": ""} for i in range(1, len(batch) + 1)}},
    }
    return json.dumps(payload, ensure_ascii=False)


MAX_LEN = {"glance": 60, "must": 240, "sub": 150}  # prompt limits + slack (the model cannot count characters exactly)


def copy_problem(it: dict[str, Any], gen: dict[str, Any]) -> str:
    """Why generated copy is unusable ('' if it is fine). The text doubles as the retry instruction."""
    vals = {k: (str(gen.get(k) or "")).strip() for k in KIND_RULES[it["kind"]]}
    missing = [k for k, v in vals.items() if not v and k != "takeaway_zh"]
    if missing:
        return f"缺少字段 {', '.join(missing)}"
    for k, v in vals.items():
        bad = ungrounded_numbers(v, it["_source_text"]) if v else []
        if bad:
            return f"{k} 含原文没有的数字 {'、'.join(bad[:4])}；只能逐字使用摘要里出现的数字，不要自行相加、换算或取整"
    return ""


def fit_length(text: str, limit: int) -> str:
    """Shorten to the limit at a sentence end, else at a clause end (，、；). A first sentence or clause that
    is itself too long is returned whole rather than cut mid-way."""
    if len(text) <= limit:
        return text
    best = text
    for boundary in (r"(?<=[。；！？])", r"(?<=[，、；。！？])"):
        parts = [x for x in re.split(boundary, text) if x]
        out = parts[0]
        for part in parts[1:]:
            if len(out) + len(part) > limit:
                break
            out += part
        out = out.rstrip("；，、 ")
        if len(out) <= limit:
            return out
        best = min(best, out, key=len)
    return best


def _apply_copy(it: dict[str, Any], gen: dict[str, Any]) -> bool:
    problem = copy_problem(it, gen)
    if problem:
        log.info("  rejected copy for %s: %s", it["id"], problem)
        it["_retry_note"] = problem
        return False
    vals = {k: (str(gen.get(k) or "")).strip() for k in KIND_RULES[it["kind"]]}
    it["title_zh"] = vals["title_zh"]
    summary = fit_length(vals["summary_zh"], MAX_LEN[it["kind"]])
    if it["kind"] == "glance" and len(summary) > MAX_LEN["glance"]:
        summary = ""  # a one-liner that is not one line: the Chinese title alone reads better
    it["summary"] = summary
    it["summary_lang"] = "zh"
    if vals.get("takeaway_zh"):
        it["takeaway"] = re.sub(r"^💡\s*(一句话[:：]\s*)?", "", vals["takeaway_zh"])
    if vals.get("rationale_zh"):
        it["rationale"] = re.sub(r"^入选依据[:：]\s*", "", vals["rationale_zh"])
    it["generated"] = True
    return True


def write_copy(cfg: AppConfig, papers: list[dict[str, Any]], express: list[dict[str, Any]], stats: dict[str, int]) -> None:
    cache = LLMCache(cfg.data_dir / "llm_cache.json", cfg.llm_model or "default")
    todo = []
    for it in papers:
        cached = cache.get(f"copy-{it['kind']}@{COPY_VERSION}", it["id"])
        if cached and _apply_copy(it, cached):
            stats["copy_cached"] += 1
        else:
            todo.append(it)
    for attempt in range(2):  # second round: only the rejected ones, told what was wrong
        batches = [todo[i : i + WRITE_BATCH] for i in range(0, len(todo), WRITE_BATCH)]
        failed = []
        for batch, data in zip(batches, _run_batches(lambda b: _call_llm_json(cfg, WRITE_SYSTEM, _write_prompt(b), max_tokens=4000), batches)):
            gen = _generated_map(data, "p")
            for i, it in enumerate(batch, 1):
                g = gen.get(f"p{i}")
                if isinstance(g, dict) and _apply_copy(it, g):
                    cache.put(f"copy-{it['kind']}@{COPY_VERSION}", it["id"], g)
                    stats["copy_ok"] += 1
                else:
                    it.setdefault("_retry_note", "上次没有返回该条目")
                    failed.append(it)
        todo = failed
        if not todo:
            break
        if attempt == 0:
            stats["copy_retried"] += len(todo)
    stats["copy_failed"] += len(todo)

    todo_e = []
    for it in express:
        cached = cache.get(f"copy-express@{COPY_VERSION}", it["id"])
        if cached and cached.get("title_zh") and is_grounded(cached["title_zh"], it["_source_text"]):
            it["title_zh"], it["generated"] = cached["title_zh"], True
            stats["copy_cached"] += 1
        else:
            todo_e.append(it)
    batches = [todo_e[i : i + EXPRESS_BATCH] for i in range(0, len(todo_e), EXPRESS_BATCH)]
    for batch, data in zip(batches, _run_batches(lambda b: _call_llm_json(cfg, WRITE_SYSTEM, _express_prompt(b), max_tokens=1500), batches)):
        gen = _generated_map(data, "e")
        for i, it in enumerate(batch, 1):
            g = gen.get(f"e{i}") if isinstance(gen.get(f"e{i}"), dict) else {}
            title_zh = str(g.get("title_zh") or "").strip()
            if title_zh and is_grounded(title_zh, it["_source_text"]):
                it["title_zh"], it["generated"] = title_zh, True
                cache.put(f"copy-express@{COPY_VERSION}", it["id"], {"title_zh": title_zh})
                stats["copy_ok"] += 1
            else:
                stats["copy_failed"] += 1
    cache.save()


SUB_INTRO_RULES = "intro_zh 100–200 字（硬上限 200 字）：串起本周各专科的主线，点名 2–3 项最值得看的研究，每项最多一个数字；数字只能来自给定内容；不作推荐。"


def write_sub_intro(cfg: AppConfig, week_label: str, blocks: list[dict[str, Any]]) -> str:
    items = [it for b in blocks for it in b["items"]]
    if not items or not llm_enabled(cfg):
        return ""
    payload = {
        "task": "为本期亚专科顶刊周报写「本期导读」，帮微信群读者判断要不要打开 PDF。",
        "week": week_label,
        "groups": [
            {"specialty": b["specialty"], "journal": b["journal"], "items": [{"title": it["title_zh"] or it["title_en"], "summary": it["summary"]} for it in b["items"]]}
            for b in blocks
            if b["items"]
        ],
        "rules": SUB_INTRO_RULES,
        "output_format": {"intro_zh": ""},
    }
    source = " ".join(f"{it['_source_text']} {it['summary']} {it['title_zh']}" for it in items)
    for _ in range(2):
        data = _call_llm_json(cfg, WRITE_SYSTEM, json.dumps(payload, ensure_ascii=False), max_tokens=1200)
        intro = re.sub(r"^本期导读[:：]\s*", "", str((data or {}).get("intro_zh") or "").strip())
        if not intro:
            continue
        bad = ungrounded_numbers(intro, source)
        if not bad:
            return fit_length(intro, 230)
        payload["fix"] = f"上一版含原文没有的数字 {'、'.join(bad[:4])}"
        log.info("  rejected subspecialty intro: %s", payload["fix"])
    return ""


# ---------------------------------------------------------------------------
# Report items
# ---------------------------------------------------------------------------


def basis_rule(p: dict[str, Any]) -> str:
    """入选依据 without AI: design + scale + level of evidence, from metadata only."""
    parts = [p["design_zh"]]
    if p.get("sample_size"):
        parts.append(f"n={p['sample_size']:,}")
    parts.append(PRACTICE_LEVELS[p["levels"]["practice"]].split("，")[0].split("/")[0].strip())
    return "，".join(parts) + f" → 评分 {p['score']}"


def build_item(p: dict[str, Any], kind: str, anchor: str) -> dict[str, Any]:
    summary_en, conclusion_en = extractive_copy(p.get("abstract") or "")
    return {
        "id": item_key(p),
        "anchor": anchor,
        "kind": kind,
        "pmid": p.get("pmid") or "",
        "doi": p.get("doi") or "",
        "url": p.get("url") or "",
        "title_en": p.get("title") or "",
        "title_zh": "",
        "source_name": p.get("source_name") or "",
        "source_short": p.get("source_short") or "",
        "specialty": p.get("specialty") or "",
        "pub_date": p.get("pub_date") or "",
        "is_news": bool(p.get("is_news")),
        "design_zh": p["design_zh"],
        "sample_size": p.get("sample_size"),
        "n_label": format_n(p.get("sample_size")),
        "score": p["score"],
        "levels": dict(p["levels"]),
        "screened_by": p.get("screened_by", "rules"),
        "title_level": bool(p.get("title_level")),
        "fill": bool(p.get("fill")),
        "summary": first_sentence(summary_en) if kind == "glance" else summary_en,
        "summary_lang": "en",
        "takeaway": conclusion_en if kind == "must" else "",
        "rationale": basis_rule(p) if kind in ("must", "sub") else "",
        "authors": (p.get("authors") or [""])[0] + (" 等" if len(p.get("authors") or []) > 1 else ""),
        "generated": False,
        # the screener's sample size is verified against the abstract (literal, or the sum of two arms)
        "_source_text": f"{p.get('title') or ''} {p.get('abstract') or ''} {p.get('snippet') or ''} {p.get('sample_size') or ''}",
        "_abstract": p.get("abstract") or p.get("snippet") or "",
    }


def week_labels(week_id: str) -> tuple[str, str, str]:
    year, week = parse_iso_week(week_id)
    start, end = iso_week_bounds(week_id)
    return (
        f"{year} 年第 {week} 周",
        f"{start.month}.{start.day}–{end.month}.{end.day}",
        f"{start.isoformat()} ~ {end.isoformat()}",
    )


# ---------------------------------------------------------------------------
# WeChat text (report-template.md) and subspecialty PDF source
# ---------------------------------------------------------------------------


def _title_line(it: dict[str, Any]) -> str:
    return it["title_zh"] or it["title_en"]


def _must_block(i: int, it: dict[str, Any]) -> str:
    lines = [f"{i}.【{it['source_short']}】{_title_line(it)}"]
    if it["title_zh"]:
        lines.append(f"   {it['title_en']}")
    if it["summary"]:
        lines.append(f"   {it['summary'] if it['summary_lang'] == 'zh' else '原文摘录：' + it['summary']}")
    if it["takeaway"] and it["summary_lang"] == "zh":
        lines.append(f"   💡 一句话：{it['takeaway']}")
    if it["rationale"]:
        lines.append(f"   入选依据：{it['rationale']}")
    lines.append(f"   🔗 {it['url']}")
    return "\n".join(lines)


def _glance_block(it: dict[str, Any]) -> str:
    head = f"【{it['source_short']}】{_title_line(it)}"
    if it["summary"] and it["summary_lang"] == "zh" and not it["title_level"]:
        head += f"（{it['summary'].rstrip('。；，')}）"
    if it["title_level"]:
        head += " · 标题级判断"
    second = f"   {it['title_en']} 🔗 {it['url']}" if it["title_zh"] else f"   🔗 {it['url']}"
    return f"{head}\n{second}"


def _express_line(it: dict[str, Any]) -> str:
    return f"·【{it['source_short']}】{_title_line(it)} 🔗 {it['url']}"


def rejected_preview(rejected: list[dict[str, Any]], limit: int, max_chars: int = 240) -> str:
    titles, used = [], 0
    for r in rejected[:limit]:
        t = r["title_en"].rstrip(".")
        t = t if len(t) <= 70 else t[:68].rstrip() + "…"
        if used + len(t) > max_chars and titles:
            break
        titles.append(t)
        used += len(t) + 1
    more = "｜……" if len(rejected) > len(titles) else ""
    return "｜".join(titles) + more


def build_wechat_text(rep: dict[str, Any]) -> str:
    """The copy-ready WeChat text, following references/report-template.md (link line added at build time)."""
    blocks = [f"📋 {rep['journal']['zh_title']} | {rep['week_label']}（{rep['date_short']}）", rep["disclaimer"]]
    if rep["must_read"]:
        blocks.append("━━ ★ 本周必读 ━━")
        blocks += [_must_block(i, it) for i, it in enumerate(rep["must_read"], 1)]
    if rep["glance"]:
        blocks.append("━━ ● 值得速览 ━━")
        blocks += [_glance_block(it) for it in rep["glance"]]
    if rep["express"]:
        blocks.append("━━ ▲ 速递 · 观点与新闻 ━━")
        blocks.append("\n".join(_express_line(it) for it in rep["express"]))
    blocks.append(RULE)
    blocks.append(rep["stats_zh"])
    blocks.append(rep["method_zh"])
    if rep["rejected_total"]:
        blocks.append(f"本期落选 {rep['rejected_total']} 篇（仅列题，供对照）：{rep['rejected_preview']}")
    blocks.append(BYE)
    return "\n\n".join(blocks) + "\n"


def build_sub_text(rep: dict[str, Any]) -> str:
    """Source for the subspecialty PDF, in the skeleton render_sub_report.py expects (SKILL.md step 5)."""
    blocks = [f"📋 亚专科顶刊周报 | {rep['week_label']}（{rep['date_short']}）", rep["disclaimer"]]
    if rep["sub_intro"]:
        blocks.append(f"本期导读：{rep['sub_intro']}")
    blocks += ["━━ 本期目录 ━━", "{{TOC}}"]
    by_specialty: dict[str, list[dict[str, Any]]] = {}
    for b in rep["subspecialty"]:
        if b["items"]:
            by_specialty.setdefault(b["specialty"], []).append(b)
    for specialty, groups in by_specialty.items():
        blocks.append(f"━━━━━━━━━ {specialty} ━━━━━━━━━")
        for b in groups:
            blocks.append(f"━━ {specialty} · {b['journal']} ━━")
            for i, it in enumerate(b["items"], 1):
                lines = [f"{i}.【{it['source_short']}】{_title_line(it)}"]
                if it["title_zh"]:
                    lines.append(f"   {it['title_en']}")
                if it["summary"]:
                    lines.append(f"   {it['summary'] if it['summary_lang'] == 'zh' else '原文摘录：' + it['summary']}")
                if it["rationale"]:
                    lines.append(f"   入选依据：{it['rationale']}")
                lines.append(f"   🔗 {it['url']}")
                blocks.append("\n".join(lines))
    blocks.append(RULE)
    blocks.append(rep["sub_stats_zh"])
    blocks.append(BYE)
    return "\n\n".join(blocks) + "\n"


def build_sub_intro_text(rep: dict[str, Any]) -> str:
    """The short forwardable note that tells group members whether to open the subspecialty PDF."""
    counts = []
    for b in rep["subspecialty"]:
        if b["items"]:
            counts.append(f"{b['specialty']}·{b['journal']} {len(b['items'])} 篇")
    lines = [f"📋 亚专科顶刊周报 | {rep['week_label']}（{rep['date_short']}）", ""]
    if rep["sub_intro"]:
        lines += [rep["sub_intro"], ""]
    lines.append("本期收录：" + "；".join(counts) + "。详见 PDF。")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------

def _strip_private(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_private(v) for k, v in obj.items() if not k.startswith("_")}
    if isinstance(obj, list):
        return [_strip_private(v) for v in obj]
    return obj


def synthesize_report(
    cfg: AppConfig,
    journal: JournalConfig,
    week_id: str,
    selection: dict[str, Any],
    counts: dict[str, int],
    llm_stats: dict[str, int],
) -> dict[str, Any]:
    slug = journal.slug
    sel = cfg.selection
    week_label, date_short, date_iso = week_labels(week_id)
    specialty_of = {s.name: s.specialty for s in journal.sub_sources}

    must = [build_item(p, "must", f"{slug}-m{i}") for i, p in enumerate(selection["must_read"], 1)]
    glance = [build_item(p, "glance", f"{slug}-g{i}") for i, p in enumerate(selection["glance"], 1)]
    express = [build_item(p, "express", f"{slug}-e{i}") for i, p in enumerate(selection["express"], 1)]
    blocks = []
    for bi, b in enumerate(selection["subspecialty"], 1):
        blocks.append(
            {
                "journal": b["journal"],
                "specialty": specialty_of.get(b["journal"], ""),
                "count": b["count"],
                "anchor": f"{slug}-sub{bi}",
                "items": [build_item(p, "sub", f"{slug}-sub{bi}-{i}") for i, p in enumerate(b["items"], 1)],
            }
        )
    sub_items = [it for b in blocks for it in b["items"]]

    sub_intro = ""
    if llm_enabled(cfg):
        write_copy(cfg, must + glance + sub_items, express, llm_stats)
        if journal.sub_sources:
            sub_intro = write_sub_intro(cfg, week_label, blocks)
    if sub_items and not sub_intro:
        by_spec: dict[str, int] = {}
        for b in blocks:
            if b["items"]:
                by_spec[b["specialty"]] = by_spec.get(b["specialty"], 0) + len(b["items"])
        sub_intro = "本期收录" + "、".join(f"{k} {v} 篇" for k, v in by_spec.items()) + "，各篇设计与主要结果见正文。"

    needed = must + glance + express + sub_items
    generated = sum(1 for it in needed if it["generated"])
    mode = "extractive" if generated == 0 else ("llm" if generated == len(needed) else "partial")

    n_main, n_sub = len(journal.main_sources), len(journal.sub_sources)
    journals_zh = f"{n_main} 刊" + (f" + {n_sub} 本亚专科刊" if n_sub else "")
    picked = f"收录必读 {len(must)} + 速览 {len(glance)} + 速递 {len(express)} 条" + (f" + 亚专科 {len(sub_items)} 篇" if n_sub else "")
    stats_zh = f"本期统计：{journals_zh}共筛得 {counts['pubmed_hits']} 篇 → 去重清洗 {counts['after_dedup']} 篇 → {picked}"

    method = (
        f"筛选口径：候选按「研究设计、样本量、实践含义、{journal.relevance_label}」四项评分排序；"
        f"必读需 ≥{sel['must_read_score']:g} 分，速览 ≥{sel['glance_score']:g} 分。"
    )
    if n_sub:
        method += f"亚专科刊独立成组、每刊限 {sel['sub_per_journal']:g} 篇（论文 + 新闻合计，需 ≥{sel['glance_score']:g} 分），不占主榜名额；"
    method += "无摘要条目标「标题级判断」，不进必读。"
    filled = sum(1 for it in must if it["fill"])
    if filled:
        method += f"必读线 {sel['must_read_score']:g} 分、本周仅 {selection['must_read_reached']} 篇达线，另 {filled} 篇为次优精选（≥{sel['must_read_fill_score']:g} 分）。"
    screened = [it for it in needed if it["screened_by"] == "ai"]
    if needed and not screened:
        method += "本期未启用 AI 语义评分，实践含义与相关性按规则估计。"

    rejected = [build_item(p, "rejected", "") for p in selection["rejected"]]
    report: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "journal": {
            "slug": slug,
            "name": journal.name,
            "short_code": journal.short_code,
            "label_zh": journal.label_zh,
            "zh_title": journal.zh_title,
            "subtitle": journal.subtitle,
            "accent": journal.accent,
            "accent_soft": journal.accent_soft,
            "relevance_label": journal.relevance_label,
        },
        "week_id": week_id,
        "week_label": week_label,
        "date_short": date_short,
        "date_range": date_iso,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "synthesizer_mode": mode,
        "llm_stats": dict(llm_stats),
        "disclaimer": DISCLAIMER_EXTRACTIVE if mode == "extractive" else DISCLAIMER_AI,
        "must_read": must,
        "must_read_reached": selection["must_read_reached"],
        "glance": glance,
        "express": express,
        "subspecialty": blocks,
        "sub_intro": sub_intro,
        "rejected": [{"title_en": r["title_en"], "source_short": r["source_short"], "url": r["url"], "score": r["score"]} for r in rejected],
        "rejected_total": len(rejected),
        "counts": {
            **counts,
            "journals_main": n_main,
            "journals_sub": n_sub,
            "must_read": len(must),
            "glance": len(glance),
            "express": len(express),
            "subspecialty": len(sub_items),
        },
        "stats_zh": stats_zh,
        "method_zh": method,
    }
    report["rejected_preview"] = rejected_preview(rejected, int(sel["rejected_preview"]))
    report["wechat_text"] = build_wechat_text(report)
    if n_sub:
        report["sub_stats_zh"] = (
            f"本期统计：{n_sub} 本亚专科刊共筛得 {sum(b['count'] for b in blocks)} 篇，收录 {len(sub_items)} 篇"
            f"（每刊最多 {sel['sub_per_journal']:g} 篇，按同一套四项评分排序，不足按实际数量出）。"
        )
        report["sub_text"] = build_sub_text(report) if sub_items else ""
        report["sub_intro_text"] = build_sub_intro_text(report) if sub_items else ""
    return _strip_private(report)
