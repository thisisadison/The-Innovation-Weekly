#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Vendored unchanged from the editor's surgery-journal-tracker skill v1.0 (2026-12), scripts/render_report.py.

把 surgery-weekly 的 markdown 研报渲染成 A4 打印用 PDF。

用法：
    python tools/render_report.py <报告.md> <输出.pdf> [--html 保留的html路径]

流程：md → 行式 HTML（按空行分块、块内换行即 <br>）→ Chrome headless 打印 PDF。
报告结构高度规整、不含 markdown 语法，因此不走通用 markdown 转换，直接按块渲染，
便于给 ★/●/▲ 条目做卡片/竖线式排版。

排版要点（2026-11 调整）：
- ★ 条目用左侧红竖线 + 允许跨页（break-inside:auto）。早期版本用圆角卡片 +
  break-inside:avoid，长条目会被整块推到下一页，A4 上常留出三成空白；改成竖线后
  版面填满、跨页处也只是一条线继续下去，不会出现被裁掉半截的框。
- ● / ▲ / 亚专科条目保持纯段落，靠缩进与【刊名】区分层级。
"""
from __future__ import annotations  # added: runs on Python 3.9
import re, sys, html, os, subprocess, tempfile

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


def esc_inline(s: str) -> str:
    """段内行内处理：转义 + 链接 + 关键词高亮。"""
    url = re.compile(r"(https?://[^\s，。）|]+)")
    s = html.escape(s)
    s = url.sub(lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', s)
    s = s.replace("入选依据：", '<span class="basis">入选依据：</span>')
    s = s.replace("💡 一句话：", '<span class="tip">💡 一句话：</span>')
    return s


def build_html(text: str) -> str:
    # 分隔线必须独占一块：报告里「————————————」后面常紧跟「本期统计：…」，
    # 若同一块内，块头被判为虚线后会把同块剩余文字一并丢掉（W46/W47 首版 PDF 即因此缺统计行）。
    text = re.sub(r"(?m)^([—–-]{3,})[ \t]*\n(?![ \t]*\n)", r"\1\n\n", text)
    blocks = re.split(r"\n\s*\n", text.strip())
    out = []
    for b in blocks:
        lines = [l for l in b.split("\n") if l.strip()]
        if not lines:
            continue
        head = lines[0].strip()
        body = "<br>".join(esc_inline(l.strip()) for l in lines)

        if head.startswith("📋"):
            out.append(f'<div class="doc-title">{esc_inline(head)}</div>')
        elif head.startswith("━━━━") and ("第一段" in head or "第二段" in head):
            out.append(f'<div class="part">{html.escape(head.strip("━ "))}</div>')
        elif re.match(r"^━━\s*[★●▲]", head):
            k = "h-must" if "★" in head else ("h-glance" if "●" in head else "h-express")
            out.append(f'<div class="sec {k}">{html.escape(head.strip("━ "))}</div>')
        elif head.startswith("【") and "·" in head and head.endswith("】") and len(head) < 30:
            out.append(f'<div class="sub">{html.escape(head.strip("【】"))}</div>')
        elif head.startswith("————"):
            out.append('<div class="rule"></div>')
        elif head.startswith("摘要由"):
            out.append(f'<div class="disclaimer">{body}</div>')
        elif head.startswith(("本期统计", "筛选口径", "本期落选")):
            # 尾部元信息（统计行 / 口径 / 落选清单）用小一号字，避免整段被推到新的一页
            out.append(f'<div class="meta">{body}</div>')
        elif head.startswith("本期说明"):
            out.append(f'<div class="note">{body}</div>')
        elif head.startswith("下期见"):
            out.append(f'<div class="bye">{body}</div>')
        elif re.match(r"^\d+\.\s*【", head):
            out.append(f'<div class="item">{body}</div>')
        elif head.startswith("·【"):
            out.append(f'<div class="flash">{body}</div>')
        else:
            out.append(f"<p>{body}</p>")
    return "\n".join(out)


CSS = """
@page { size: A4; margin: 14mm 13mm 14mm 13mm; }
* { box-sizing: border-box; }
body { font-family: "PingFang SC","Hiragino Sans GB","Heiti SC","Microsoft YaHei","Noto Sans CJK SC","Source Han Sans SC",-apple-system,sans-serif;
       font-size: 10.1pt; line-height: 1.7; color: #1f2328; margin: 0;
       -webkit-font-smoothing: antialiased; }
.doc-title { font-size: 18.5pt; font-weight: 700; color: #16324f; letter-spacing: .4px;
       border-bottom: 2.5px solid #16324f; padding-bottom: 9px; margin: 0 0 6px; }
.disclaimer { font-size: 8.9pt; color: #6f7783; background: #f5f6f8; border-left: 3px solid #c3c9d2;
       padding: 6px 10px; margin: 8px 0 2px; }
.note { font-size: 9.5pt; color: #333c48; background: #fbf8ef; border: 1px solid #e9dfc4;
       border-left: 3px solid #bf9b28; padding: 9px 12px; margin: 9px 0 16px; border-radius: 4px; }
.part { font-size: 12.4pt; font-weight: 700; color: #fff; background: #16324f;
       padding: 9px 14px; border-radius: 5px; margin: 20px 0 10px; letter-spacing: 1.2px; }
.sec { font-size: 11.2pt; font-weight: 700; padding: 7px 12px; border-radius: 5px; margin: 14px 0 9px; }
.h-must   { color: #8a1c1c; background: #fdeeee; border: 1px solid #f1c8c8; }
.h-glance { color: #17527d; background: #edf4fb; border: 1px solid #cde0f1; }
.h-express{ color: #495259; background: #f2f3f5; border: 1px solid #dadee4; }
.sub { font-size: 10.9pt; font-weight: 700; color: #16324f; border-left: 4px solid #bf9b28;
       padding-left: 9px; margin: 16px 0 8px; }
.rule { border-top: 1px dashed #b6bdc7; margin: 18px 0 9px; }
.bye { text-align: center; color: #6f7783; font-size: 9.6pt; margin-top: 9px;
       border-top: 1px solid #e3e6ea; padding-top: 6px; }
p { margin: 0 0 9px; }
/* ★ 条目：左侧红竖线，允许跨页，避免整块下推造成大片留白 */
.item { border-left: 3px solid #b23b3b; padding: 2px 0 2px 11px; margin: 0 0 12px;
        break-inside: auto; orphans: 3; widows: 3; }
.item .basis { color: #6b4a12; font-weight: 600; }
.item .tip { color: #14507a; font-weight: 600; }
.flash { padding: 6px 2px 6px 10px; border-left: 2px solid #cfd4db; margin: 0 0 6px; font-size: 9.9pt; }
.meta { font-size: 9.25pt; line-height: 1.55; color: #333c48; margin: 0 0 7px; }
a { color: #0f4d84; text-decoration: none; word-break: break-all; }
"""


COMPACT_CSS = """
body { font-size: 9.55pt; line-height: 1.58; }
.doc-title { font-size: 17.5pt; padding-bottom: 7px; }
.item { margin-bottom: 9px; border-left-width: 2.5px; }
.flash { font-size: 9.4pt; margin-bottom: 5px; }
.meta { font-size: 8.9pt; line-height: 1.5; }
.sec { margin: 11px 0 7px; padding: 6px 11px; }
"""


def md_to_pdf(md_path: str, pdf_path: str, html_path: str | None = None, compact: bool = False) -> None:
    text = open(md_path, encoding="utf-8").read()
    body = build_html(text)
    # 文档标题：取首行（📋 外科顶刊周报 | 2026 年第 47 周…）去掉图标
    first = text.strip().split("\n")[0].replace("📋", "").strip()
    htm = ('<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
           f"<title>{html.escape(first)}</title><style>{CSS}{COMPACT_CSS if compact else ''}</style></head><body>"
           + body + "</body></html>")

    if html_path:
        open(html_path, "w", encoding="utf-8").write(htm)
        src = html_path
        tmp = None
    else:
        fd, src = tempfile.mkstemp(suffix=".html")
        os.close(fd)
        open(src, "w", encoding="utf-8").write(htm)
        tmp = src

    chrome = _find_chrome()

    os.makedirs(os.path.dirname(os.path.abspath(pdf_path)) or ".", exist_ok=True)
    if os.path.exists(pdf_path):
        os.remove(pdf_path)

    # 必须用独立 user-data-dir：Chrome 已在运行（用户日常窗口）时，
    # headless 实例会去连已有 profile 并永久挂住（2026-11-29 实测 180s 超时）。
    profile = os.path.join(tempfile.gettempdir(), "wb-chrome-render-profile")
    os.makedirs(profile, exist_ok=True)
    proc = subprocess.run(
        [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
         "--no-first-run", "--disable-extensions", f"--user-data-dir={profile}",
         "--no-pdf-header-footer", f"--print-to-pdf={pdf_path}", src],
        capture_output=True, text=True, timeout=180,
    )
    if tmp:
        os.remove(tmp)
    if not os.path.exists(pdf_path):
        raise SystemExit("PDF 生成失败：\n" + (proc.stderr or proc.stdout)[-1500:])

    size = os.path.getsize(pdf_path)
    print(f"written {pdf_path}  {size/1024:.0f} KB  blocks={body.count('class=')}")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    html_out = None
    if "--html" in sys.argv:
        html_out = sys.argv[sys.argv.index("--html") + 1]
        args = [a for a in args if a != html_out]
    if len(args) < 2:
        raise SystemExit("用法: render_report.py <报告.md> <输出.pdf> [--html 保留路径] [--compact]")
    md_to_pdf(args[0], args[1], html_out, compact="--compact" in sys.argv)
