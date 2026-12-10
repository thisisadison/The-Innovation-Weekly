#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Vendored unchanged from the editor's surgery-journal-tracker skill v1.0 (2026-12), scripts/render_sub_report.py.

把亚专科周报 markdown 渲染成带目录页的 A4 PDF。

与 render_report.py 的差别：
1. 首页是封面 + 本期导读 + 目录（专科 / 期刊 / 篇数 / 页码），目录可点击跳转；
2. 每个专科自成一页（page-break），便于按专科翻阅；
3. 两遍渲染：第一遍出 PDF 后用 pypdf 定位每个期刊小节所在页，把真实页码写回目录再渲一次；
4. 最后用 pymupdf 给每页底部盖页码。

用法：
    python tools/render_sub_report.py <周报.md> <输出.pdf> [--html 保留的html]
"""
from __future__ import annotations  # added: runs on Python 3.9
import os
import re
import sys
import html
import subprocess
import tempfile

def _find_chrome() -> str:
    """按平台找 Chrome/Edge 可执行文件；可用环境变量 CHROME_PATH 覆盖。"""
    env = os.environ.get("CHROME_PATH")
    if env and os.path.exists(env):
        return env
    cands = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    raise SystemExit("未找到 Chrome/Edge。请安装 Chrome，或设置环境变量 CHROME_PATH 指向浏览器可执行文件。")


CHROME = None

PART_RE = re.compile(r"^━{3,}\s*(.+?)\s*━{3,}$")
GRP_RE = re.compile(r"^━{2}\s*([^━]+?·[^━]+?)\s*━{2}$")


# ---------- 解析 ----------

def parse(md_text: str):
    text = re.sub(r"(?m)^([—–-]{3,})[ \t]*\n(?![ \t]*\n)", r"\1\n\n", md_text)
    blocks = [b for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]

    cover = {"title": "", "disclaimer": "", "note": ""}
    parts = []  # [{name, groups:[{journal, specialty, items:[raw blocks], count}]}]
    meta = []

    for b in blocks:
        lines = [l.rstrip() for l in b.split("\n") if l.strip()]
        head = lines[0].strip()

        if head.startswith("📋"):
            cover["title"] = head
            continue
        if head.startswith("摘要由"):
            cover["disclaimer"] = " ".join(lines).strip()
            continue
        if head.startswith("本期导读"):
            cover["note"] = " ".join(lines).strip()
            continue
        if head.startswith("━━ 本期目录"):
            continue
        if head.strip() == "{{TOC}}":
            continue

        m = PART_RE.match(head)
        if m:
            parts.append({"name": m.group(1), "groups": []})
            continue

        m = GRP_RE.match(head)
        if m and parts:
            specialty, journal = [x.strip() for x in m.group(1).split("·", 1)]
            parts[-1]["groups"].append({"specialty": specialty, "journal": journal, "items": []})
            continue

        if re.match(r"^\d+\.\s*【", head) and parts and parts[-1]["groups"]:
            parts[-1]["groups"][-1]["items"].append(lines)
            continue

        if head.startswith(("本期统计", "筛选口径", "本期落选", "6 本 tier S", "下期见")):
            meta.append(lines)
            continue
        # 其余散段并进导读之后（一般不会有）
        cover.setdefault("extra", []).append(lines)

    return cover, parts, meta


# ---------- 渲染 ----------

def esc(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"(https?://[^\s，。）|]+)", r'<a href="\1">\1</a>', s)
    return s


def render_item(lines, idx):
    title = lines[0].strip()
    title = re.sub(r"^\d+\.\s*", "", title)
    en, body, basis, lnk = "", [], "", ""
    for l in lines[1:]:
        t = l.strip()
        if not t:
            continue
        if t.startswith("入选依据"):
            basis = t
        elif t.startswith("🔗"):
            lnk = t.lstrip("🔗 ").strip()
        elif re.match(r"^[A-Za-z0-9(\[\"'“]", t) and not body and not en and len(t) > 25:
            en = t
        else:
            body.append(t)
    out = [f'<div class="item"><div class="it-title"><span class="it-num">{idx:02d}</span>{esc(title)}</div>']
    if en:
        out.append(f'<div class="it-en">{esc(en)}</div>')
    if body:
        out.append('<div class="it-body">' + "<br>".join(esc(x) for x in body) + "</div>")
    tail = []
    if basis:
        tail.append(f'<div class="basis">{esc(basis)}</div>')
    if lnk:
        tail.append(f'<div class="lnk">{esc(lnk)}</div>')
    if tail:
        out.append('<div class="it-tail">' + "".join(tail) + "</div>")
    out.append("</div>")
    return "\n".join(out)


def build_html(cover, parts, meta, pages=None):
    total = sum(len(g["items"]) for p in parts for g in p["groups"])
    njournals = sum(len(p["groups"]) for p in parts)
    titlelevel = sum(1 for p in parts for g in p["groups"] for it in g["items"]
                     if any("标题级判断" in l for l in it))
    solid = total - titlelevel

    toc_rows = []
    pi = 0
    for p in parts:
        pi += 1
        cnt = sum(len(g["items"]) for g in p["groups"])
        toc_rows.append(
            f'<tr class="toc-part"><td class="tp-num">{pi:02d}</td>'
            f'<td class="tp-name" colspan="2">{esc(p["name"])}</td>'
            f'<td class="tp-cnt">{cnt} 篇</td>'
            f'<td class="tp-page"><a href="#part-{pi}">P.{pages.get(("part", pi), "–") if pages else "–"}</a></td></tr>'
        )
        for g in p["groups"]:
            key = ("grp", g["specialty"], g["journal"])
            pg = pages.get(key, "–") if pages else "–"
            toc_rows.append(
                f'<tr class="toc-jrn"><td></td><td class="tj-name">{esc(g["journal"])}</td>'
                f'<td class="tj-sp">{esc(g["specialty"])}</td><td class="tj-cnt">{len(g["items"])}</td>'
                f'<td class="tj-page"><a href="#grp-{esc(g["journal"])}">{("P." + str(pg)) if pg != "–" else "–"}</a></td></tr>'
            )

    body = []
    for pi, p in enumerate(parts, 1):
        body.append(f'<section class="part" id="part-{pi}">')
        body.append(f'<div class="part-head"><span class="part-idx">{pi:02d}</span>'
                    f'<span class="part-name">{esc(p["name"])}</span>'
                    f'<span class="part-cnt">{sum(len(g["items"]) for g in p["groups"])} 篇</span></div>')
        for g in p["groups"]:
            body.append(f'<div class="grp" id="grp-{esc(g["journal"])}">')
            body.append(f'<div class="grp-name">{esc(g["journal"])}'
                        f'<span class="grp-tag">{esc(g["specialty"])} · {len(g["items"])} 篇</span></div>')
            for i, it in enumerate(g["items"], 1):
                body.append(render_item(it, i))
            body.append("</div>")
        body.append("</section>")

    meta_html = []
    for lines in meta:
        head = lines[0]
        cls = "bye" if head.startswith("下期见") else "meta"
        meta_html.append(f'<div class="{cls}">' + "<br>".join(esc(l) for l in lines) + "</div>")

    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{html.escape(cover['title'].replace('📋','').strip())}</title><style>{CSS}</style></head><body>
<div class="cover">
  <div class="doc-title">{esc(cover['title'])}</div>
  <div class="disclaimer">{esc(cover.get('disclaimer',''))}</div>
  <div class="note">{esc(cover.get('note',''))}</div>
  <div class="toc-head">本期目录<span class="toc-sum">共 {len(parts)} 个专科 · {njournals} 本刊 · {total} 篇</span></div>
  <table class="toc">{''.join(toc_rows)}</table>
  <div class="toc-foot">点击目录中的页码可直接跳转；每个专科自成一节，按页翻阅即可。</div>
  <div class="cover-stats"><span class="cs-k">本期收录</span>{total} 篇<span class="cs-sep">·</span>实质研究 {solid} 篇<span class="cs-sep">·</span>标题级判断 {titlelevel} 篇<span class="cs-sep">·</span>{len(parts)} 个专科 / {njournals} 本刊</div>
  <div class="cover-note">条目说明：每条 = 1–2 句中文解读 +「入选依据」（研究设计 + 证据规模 + 实践含义）+ DOI。标「标题级判断」者为 PubMed 尚无摘要、仅按标题评估（总分 ×0.9），依据强度弱于有摘要者；某刊不足 3 篇即按实际数量出，不凑数。</div>
</div>
{''.join(body)}
<div class="tail">{''.join(meta_html)}</div>
</body></html>"""


CSS = """
@page { size: A4; margin: 13mm 13mm 15mm 13mm; }
* { box-sizing: border-box; }
body { font-family: "PingFang SC","Hiragino Sans GB","Heiti SC","Microsoft YaHei","Noto Sans CJK SC","Source Han Sans SC",-apple-system,sans-serif;
       font-size: 9.45pt; line-height: 1.55; color: #1f2328; margin: 0; -webkit-font-smoothing: antialiased; }
a { color: #0f4d84; text-decoration: none; word-break: break-all; }

/* 封面 */
.cover { page-break-after: always; }
.doc-title { font-size: 19pt; font-weight: 700; color: #16324f; letter-spacing: .3px;
       border-bottom: 2.5px solid #16324f; padding-bottom: 8px; }
.disclaimer { font-size: 8.6pt; color: #6f7783; background: #f5f6f8; border-left: 3px solid #c3c9d2;
       padding: 5px 9px; margin: 8px 0 10px; }
.note { font-size: 9.9pt; line-height: 1.78; color: #333c48; background: #fbf8ef;
       border: 1px solid #e9dfc4; border-left: 3px solid #bf9b28; padding: 9px 12px;
       border-radius: 4px; margin: 0 0 16px; }
.toc-head { font-size: 11pt; font-weight: 700; color: #16324f; border-left: 4px solid #bf9b28;
       padding-left: 8px; margin: 0 0 6px; }
.toc-sum { font-size: 8.6pt; font-weight: 400; color: #6f7783; margin-left: 10px; }
table.toc { width: 100%; border-collapse: collapse; }
table.toc td { padding: 7px 4px; border-bottom: 1px solid #eceff3; font-size: 10.2pt; }
tr.toc-part td { background: #16324f; color: #fff; font-weight: 700; border-bottom: none; padding: 6px 6px; }
tr.toc-part a { color: #fff; }
.tp-num { width: 34px; text-align: center; opacity: .75; }
.tp-cnt { width: 52px; text-align: right; font-weight: 400; opacity: .9; }
.tp-page { width: 46px; text-align: right; }
tr.toc-jrn td { color: #333c48; }
.tj-name { padding-left: 20px !important; }
.tj-sp { width: 78px; color: #7a8290; font-size: 8.6pt; }
.tj-cnt { width: 34px; text-align: right; color: #7a8290; font-size: 8.8pt; }
.tj-page { width: 46px; text-align: right; }
.toc-foot { font-size: 8.4pt; color: #7a8290; margin-top: 10px; }
.cover-stats { margin-top: 26px; border-top: 1px solid #e3e6ea; border-bottom: 1px solid #e3e6ea;
       padding: 11px 2px; font-size: 9.1pt; color: #333c48; }
.cs-k { font-weight: 700; color: #16324f; margin-right: 10px; }
.cs-sep { color: #c3c9d2; margin: 0 8px; }
.cover-note { font-size: 8.5pt; line-height: 1.62; color: #6f7783; background: #f7f8fa;
       border-left: 3px solid #c3c9d2; padding: 8px 11px; margin-top: 14px; }
.it-tail { break-inside: avoid; }

/* 专科页 */
section.part { margin-top: 20px; }
section.part:first-of-type { margin-top: 6px; }
.part-head { display: flex; align-items: baseline; border-bottom: 2px solid #16324f; padding-bottom: 6px;
       margin: 0 0 12px; }
.part-idx { font-size: 15pt; font-weight: 700; color: #bf9b28; margin-right: 9px; }
.part-name { font-size: 15pt; font-weight: 700; color: #16324f; letter-spacing: 1px; flex: 1; }
.part-cnt { font-size: 9pt; color: #6f7783; }
.grp { margin: 0 0 10px; }
.grp-name { font-size: 10.3pt; font-weight: 700; color: #16324f; background: #eef3f8;
       border-left: 4px solid #16324f; padding: 5px 9px; margin: 6px 0 9px; }
.grp-tag { font-size: 8.4pt; font-weight: 400; color: #6f7783; margin-left: 10px; }

.part-head { break-after: avoid; page-break-after: avoid; }
.grp-name { break-after: avoid; page-break-after: avoid; }
.item { border-left: 2.5px solid #bf9b28; padding: 0 0 0 10px; margin: 0 0 10px;
        break-inside: avoid; }
.it-title { font-weight: 700; font-size: 9.9pt; color: #1a1f26; margin-bottom: 1px; }
.it-num { color: #bf9b28; font-weight: 700; margin-right: 5px; }
.it-en { font-size: 8.35pt; color: #6f7783; font-style: italic; margin-bottom: 3px; line-height: 1.45; }
.it-body { margin-bottom: 3px; text-align: justify; }
.basis { font-size: 8.9pt; color: #6b4a12; background: #fdf9ee; padding: 3px 7px; border-radius: 3px; margin-bottom: 3px; }
.lnk { font-size: 8.4pt; color: #7a8290; }

.tail { margin-top: 14px; }
.meta { font-size: 8.6pt; line-height: 1.55; color: #333c48; margin: 0 0 6px;
        border-top: 1px dashed #d5dae1; padding-top: 6px; }
.bye { text-align: center; color: #6f7783; font-size: 9pt; margin-top: 8px; }
"""


# ---------- PDF ----------

def to_pdf(html_text: str, pdf_path: str) -> None:
    chrome = _find_chrome()
    fd, src = tempfile.mkstemp(suffix=".html")
    os.close(fd)
    open(src, "w", encoding="utf-8").write(html_text)
    if os.path.exists(pdf_path):
        os.remove(pdf_path)
    profile = os.path.join(tempfile.gettempdir(), "wb-chrome-render-profile")
    os.makedirs(profile, exist_ok=True)
    subprocess.run(
        [chrome, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-first-run",
         "--disable-extensions", f"--user-data-dir={profile}", "--no-pdf-header-footer",
         f"--print-to-pdf={pdf_path}", src],
        capture_output=True, text=True, timeout=180, check=False,
    )
    os.remove(src)
    if not os.path.exists(pdf_path):
        raise SystemExit("PDF 生成失败")


def _norm(s: str) -> str:
    import unicodedata
    # PDF 抽取常把汉字映射到 CJK 兼容/部首区（如「文」→「⽂」），NFKC 归一后再比
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s))


def locate_pages(pdf_path: str, parts):
    from pypdf import PdfReader
    reader = PdfReader(pdf_path)
    texts = [_norm(pg.extract_text() or "") for pg in reader.pages]
    pages = {}
    for pi, p in enumerate(parts, 1):
        for g in p["groups"]:
            # 页面上小节标题渲染为「刊名 + 专科 · N 篇」，抽取后无空格，据此定位
            needle = _norm(f'{g["journal"]}{g["specialty"]}·')
            found = None
            for i, t in enumerate(texts):
                if i == 0:
                    continue  # 跳过封面目录
                if needle in t:
                    found = i + 1
                    break
            pages[("grp", g["specialty"], g["journal"])] = found or "–"
        cand = [pages[("grp", g["specialty"], g["journal"])] for g in p["groups"]]
        nums = [c for c in cand if isinstance(c, int)]
        pages[("part", pi)] = min(nums) if nums else "–"
    return pages, len(texts)


def stamp_pages(pdf_path: str) -> int:
    import pymupdf
    doc = pymupdf.open(pdf_path)
    n = doc.page_count
    for i, page in enumerate(doc):
        r = page.rect
        txt = f"{i + 1} / {n}"
        try:
            page.insert_text((r.width / 2 - 14, r.height - 18), txt,
                             fontsize=7.5, fontname="china-s", color=(0.55, 0.58, 0.63))
        except Exception:
            page.insert_text((r.width / 2 - 12, r.height - 18), txt,
                             fontsize=7.5, color=(0.55, 0.58, 0.63))
    doc.saveIncr()
    doc.close()
    return n


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    html_out = None
    if "--html" in sys.argv:
        html_out = sys.argv[sys.argv.index("--html") + 1]
        args = [a for a in args if a != html_out]
    if len(args) < 2:
        raise SystemExit("用法: render_sub_report.py <报告.md> <输出.pdf> [--html 路径]")
    md_path, pdf_path = args[0], args[1]
    os.makedirs(os.path.dirname(os.path.abspath(pdf_path)) or ".", exist_ok=True)

    cover, parts, meta = parse(open(md_path, encoding="utf-8").read())

    # 第一遍：无页码，只为定位
    to_pdf(build_html(cover, parts, meta), pdf_path)
    pages, _ = locate_pages(pdf_path, parts)
    # 第二遍：写入真实页码
    final_html = build_html(cover, parts, meta, pages)
    to_pdf(final_html, pdf_path)
    n = stamp_pages(pdf_path)

    if html_out:
        open(html_out, "w", encoding="utf-8").write(final_html)

    print(f"written {pdf_path}  {os.path.getsize(pdf_path)/1024:.0f} KB  pages={n}")
    for pi, p in enumerate(parts, 1):
        print(f"  {pi:02d} {p['name']}  P.{pages[('part', pi)]}  "
              + " | ".join(f"{g['journal']}({len(g['items'])}) P.{pages[('grp', g['specialty'], g['journal'])]}"
                           for g in p["groups"]))


if __name__ == "__main__":
    main()
