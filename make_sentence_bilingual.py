#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""逐句双语对照生成器：同一页内「一句英文 → 一句中文」交替排版。

pdf2zh 默认的 dual 模式是「原文整页 + 译文整页」交替，无法逐句交错。
本脚本从原文 PDF 抽取段落、按句切分，用 pdf2zh 环境里已验证可用的
Bing 免费翻译后端逐句翻译，再重排成逐句对照的 PDF / HTML。

用法:
  ./venv313/Scripts/python.exe make_sentence_bilingual.py paper.pdf -o output -p 1-3
可选:
  --order zh-first      中文在前、英文在后（默认英文在前）
  -t 3                  翻译并发数
  --no-translate        只做抽取与排版，复用已有翻译缓存
"""
import argparse
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 这台机器的 Smart App Control 会拦未签名 DLL；把运行库目录加入搜索路径
_dll_dir = HERE / "venv313" / "Scripts"
if _dll_dir.is_dir():
    os.add_dll_directory(str(_dll_dir))
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

import pymupdf  # noqa: E402

PAGE_W, PAGE_H = 595, 842
MARGIN = 52
TEXT_W = PAGE_W - 2 * MARGIN - 12
EN_FONT, ZH_FONT = "helv", "china-s"
EN_SIZE, ZH_SIZE = 9.8, 10.4
EN_LH, ZH_LH = 13.5, 15.0
EN_COLOR, ZH_COLOR = (0.10, 0.18, 0.34), (0.60, 0.17, 0.12)
GREY = (0.55, 0.57, 0.62)

SKIP_FRAGMENTS = (
    "Provided proper attribution",
    "reproduce the tables",
    "scholarly works",
    "Google hereby grants",
    "arXiv:",
    "permission to",
)
SECTION_RE = re.compile(r"^\d+(?:\.\d+)*\s+[A-Z][A-Za-z \-]{2,60}$")
ABBR_END_RE = re.compile(r"\b(?:e\.g|i\.e|et al|Fig|Eq|Sec|cf|vs|Dr|Prof|No|vol)\.$", re.I)

_width_cache = {}


def char_width(ch, font, size):
    key = (ch, font, size)
    if key not in _width_cache:
        if font == ZH_FONT and ord(ch) > 0x2E80:
            w = size  # CJK 全角
        else:
            w = pymupdf.get_text_length(ch, fontname="helv", fontsize=size)
        _width_cache[key] = w
    return _width_cache[key]


def wrap(text, font, size, max_w):
    lines, cur, cur_w, last_space = [], "", 0.0, -1
    for ch in text:
        cw = char_width(ch, font, size)
        if cur_w + cw > max_w and cur:
            # 中文禁则：标点不落在行首，把前一个字一并挪到下一行
            if font == ZH_FONT and ch in "。，、；：！？）】」』.,;:)]}" and len(cur) > 1:
                carry = cur[-1]
                lines.append(cur[:-1].rstrip())
                cur = carry + ch
                cur_w = sum(char_width(c, font, size) for c in cur)
                last_space = -1
                continue
            if font != ZH_FONT and 0 < last_space < len(cur) and (len(cur) - last_space) < 45:
                head, tail = cur[:last_space], cur[last_space:]
                lines.append(head.rstrip())
                cur = tail.lstrip() + ch
                cur_w = sum(char_width(c, font, size) for c in cur)
            else:
                lines.append(cur.rstrip())
                cur, cur_w = ch, cw
            last_space = -1
        else:
            cur += ch
            cur_w += cw
            if ch == " ":
                last_space = len(cur)
    if cur.strip():
        lines.append(cur.rstrip())
    return lines or [""]


def insert_mixed(page, x, y, text, size, color, bold=False):
    """中文用内置 CJK 字体、拉丁字符用 Helvetica。

    china-s 会把 ASCII 渲染成全角等宽（Transformer 变成 T r a n s f o r m e r），
    所以按连续片段分别指定字体，并累加水平位置。
    """
    segs = []
    for ch in text:
        kind = "en" if ord(ch) < 0x2E80 else "zh"
        if segs and segs[-1][0] == kind:
            segs[-1][1] += ch
        else:
            segs.append([kind, ch])
    for kind, s in segs:
        font = ("hebo" if bold else "helv") if kind == "en" else ZH_FONT
        page.insert_text((x, y), s, fontname=font, fontsize=size, color=color)
        x += sum(char_width(c, EN_FONT if kind == "en" else ZH_FONT, size) for c in s)


def should_skip(t):
    if len(t) < 3 or len(t) > 1500:
        return True
    if any(f.lower() in t.lower() for f in SKIP_FRAGMENTS):
        return True
    low = t.lower()
    if "equal contribution" in low or "listing order is random" in low:
        return True  # 首页作者贡献脚注，与正文无关
    if "proposed replacing" in low or "designed, implemented, tuned" in low or "spent countless long days" in low:
        return True  # 同上，脚注里逐人致谢的散句
    if "@" in t and (".com" in t or ".edu" in t or ".org" in t):
        return True  # 作者邮箱块
    if re.fullmatch(r"[\d\sA-Za-z]{1,18}", t) and re.search(r"\b(?:Aug|Jan|Feb|Mar|Apr|Jun|Jul|Sep|Oct|Nov|Dec|20\d\d)\b", t):
        return True  # 竖排日期 / 页码
    ascii_ratio = sum(1 for c in t if ord(c) < 128) / len(t)
    if ascii_ratio < 0.55:
        return True  # 公式 / 图表文字块，重排会乱码，跳过
    return False


def extract_paragraphs(page):
    """按双栏阅读顺序抽取段落：跨栏块 → 左栏 → 右栏。"""
    w = page.rect.width
    blocks = [b for b in page.get_text("blocks") if b[6] == 0 and b[4].strip()]
    full, left, right = [], [], []
    for b in blocks:
        x0, y0, x1, y1, text = b[:5]
        if (x1 - x0) > 0.62 * w:
            full.append(b)
        elif (x0 + x1) / 2 < w / 2:
            left.append(b)
        else:
            right.append(b)
    ordered = (
        sorted(full, key=lambda b: b[1])
        + sorted(left, key=lambda b: b[1])
        + sorted(right, key=lambda b: b[1])
    )
    paras = []
    for b in ordered:
        t = re.sub(r"\s*\n\s*", " ", b[4])
        t = re.sub(r"\s{2,}", " ", t).strip()
        if not should_skip(t):
            paras.append(t)
    return paras


def split_sentences(para):
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])", para)
    out = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if out and (len(p) < 28 or len(out[-1]) < 35 or ABBR_END_RE.search(out[-1])):
            out[-1] = out[-1].rstrip() + " " + p
        else:
            out.append(p)
    # 超长句再按分号切，避免一个单元占半页
    final = []
    for s in out:
        if len(s) > 420 and "; " in s:
            chunks = s.split("; ")
            buf = ""
            for c in chunks:
                if buf and len(buf) + len(c) > 300:
                    final.append(buf.strip())
                    buf = c
                else:
                    buf = (buf + "; " + c).strip("; ")
            if buf:
                final.append(buf.strip())
        else:
            final.append(s)
    return [s for s in final if len(s) > 3]


_local = threading.local()


def get_translator():
    if not hasattr(_local, "t"):
        from pdf2zh.translator import BingTranslator
        _local.t = BingTranslator("en", "zh", "", ignore_cache=True)
    return _local.t


def translate_one(s):
    for attempt in range(3):
        try:
            r = get_translator().do_translate(s)
            if r and r.strip():
                return re.sub(r"\s+", " ", r).strip()
        except Exception:
            time.sleep(0.8 * (attempt + 1))
    return None


def translate_all(sentences, cache_path, workers):
    cache = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    unique = list(dict.fromkeys(sentences))

    def is_bad(s):
        return s not in cache or str(cache[s]).startswith("[翻译失败")

    todo = [s for s in unique if is_bad(s)]
    if todo:
        print(f"需翻译 {len(todo)} 句（缓存命中 {len(unique) - len(todo)} 句，并发 {workers}）...", flush=True)
        done, failed = 0, 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(translate_one, s): s for s in todo}
            for fu in as_completed(futs):
                s = futs[fu]
                try:
                    r = fu.result()
                except Exception:
                    r = None
                if r:
                    cache[s] = r
                else:
                    cache[s] = "[翻译失败，原文见上]"
                    failed += 1
                done += 1
                if done % 10 == 0 or done == len(todo):
                    print(f"  进度 {done}/{len(todo)}，失败 {failed}", flush=True)
        # 失败句再串行补翻一次，避开并发限流
        bad = [s for s in todo if is_bad(s)]
        if bad:
            print(f"  串行补翻 {len(bad)} 句...", flush=True)
            for s in bad:
                r = translate_one(s)
                if r:
                    cache[s] = r
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    else:
        print("全部命中翻译缓存，无需联网。", flush=True)
    return cache


def build_pdf(units, out_pdf, title, zh_first):
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    y = MARGIN

    insert_mixed(page, MARGIN, y + 14, title, 14, (0.12, 0.14, 0.20), bold=True)
    insert_mixed(page, MARGIN, y + 32,
                 "逐句双语对照  ·  一句英文 / 一句中文  ·  Bing 机器翻译", 8.5, GREY)
    page.draw_line((MARGIN, y + 42), (PAGE_W - MARGIN, y + 42), color=(0.82, 0.84, 0.88), width=0.8)
    y += 54

    for en, zh in units:
        is_section = bool(SECTION_RE.match(en))
        e_size, z_size = (12.0, 12.0) if is_section else (EN_SIZE, ZH_SIZE)
        e_lines = wrap(en, EN_FONT, e_size, TEXT_W)
        z_lines = wrap(zh, ZH_FONT, z_size, TEXT_W)
        need = len(e_lines) * (e_size + 4) + len(z_lines) * (z_size + 4.5) + 12
        if y + need > PAGE_H - MARGIN:
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            y = MARGIN
        top = y
        pair = [(z_lines, ZH_COLOR, z_size, z_size + 4.5),
                (e_lines, EN_COLOR, e_size, e_size + 4)] if zh_first else [
               (e_lines, EN_COLOR, e_size, e_size + 4),
               (z_lines, ZH_COLOR, z_size, z_size + 4.5)]
        for lines, color, size, lh in pair:
            for ln in lines:
                insert_mixed(page, MARGIN + 10, y + size + 1, ln, size, color, bold=is_section)
                y += lh
            y += 2
        page.draw_line((MARGIN + 2, top + 2), (MARGIN + 2, y - 4),
                       color=(0.86, 0.87, 0.90), width=1.4)
        y += 9

    for i, pg in enumerate(doc):
        pg.insert_text((PAGE_W / 2 - 12, PAGE_H - 26), f"- {i + 1} -",
                       fontname=EN_FONT, fontsize=8, color=GREY)
    doc.save(str(out_pdf), garbage=3, deflate=True)
    doc.close()
    return out_pdf


HTML_TMPL = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{title}</title><style>
body{{background:#f6f7f9;color:#1b2030;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
margin:0;padding:32px 16px;line-height:1.75}}
.wrap{{max-width:860px;margin:0 auto;background:#fff;border:1px solid #e5e8ee;border-radius:14px;
padding:38px 44px;box-shadow:0 6px 24px rgba(20,30,60,.06)}}
h1{{font-size:21px;margin:0 0 6px}} .sub{{color:#8a90a0;font-size:13px;margin-bottom:26px;
border-bottom:1px solid #e8ebf2;padding-bottom:16px}}
.u{{border-left:3px solid #dfe3ec;padding:2px 0 2px 16px;margin:0 0 18px}}
.u:hover{{border-left-color:#8fa4d0;background:#fafbfe}}
.en{{color:#1a2e57;font-size:14.5px;margin:0 0 3px}}
.zh{{color:#9a2b1e;font-size:15px;margin:0}}
.sec{{font-weight:700;font-size:17px;margin:28px 0 14px;padding-top:14px;border-top:1px solid #eef0f5}}
.tag{{display:inline-block;font-size:10px;letter-spacing:.5px;color:#fff;background:#1a2e57;
border-radius:3px;padding:1px 5px;margin-right:7px;vertical-align:2px}}
.tag.z{{background:#9a2b1e}}
</style></head><body><div class="wrap"><h1>{title}</h1>
<div class="sub">逐句双语对照 · 一句英文 / 一句中文 · Bing 机器翻译 · 共 {n} 组</div>
{body}</div></body></html>"""


def build_html(units, out_html, title, zh_first):
    parts = []
    for en, zh in units:
        sec = bool(SECTION_RE.match(en))
        e = f'<p class="en"><span class="tag">EN</span>{esc(en)}</p>'
        z = f'<p class="zh"><span class="tag z">中</span>{esc(zh)}</p>'
        pair = z + e if zh_first else e + z
        parts.append(f'<div class="u">{pair}</div>')
    out_html.write_text(
        HTML_TMPL.format(title=esc(title), n=len(units), body="\n".join(parts)),
        encoding="utf-8",
    )


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def make_preview(pdf_path, png_path, pages=2):
    doc = pymupdf.open(str(pdf_path))
    imgs = []
    from PIL import Image
    for i in range(min(pages, doc.page_count)):
        pix = doc[i].get_pixmap(dpi=105)
        imgs.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    out = Image.new("RGB", (sum(im.width for im in imgs), max(im.height for im in imgs)), "white")
    x = 0
    for im in imgs:
        out.paste(im, (x, 0))
        x += im.width
    out.save(str(png_path))
    doc.close()
    return png_path


def parse_pages(spec, total):
    if str(spec).strip().lower() in ("all", "*", ""):
        return list(range(1, total + 1))
    out = []
    for part in str(spec).split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), min(int(b), total) + 1))
        elif part:
            out.append(int(part))
    return sorted(set(p for p in out if 1 <= p <= total))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("-o", "--output", default="output")
    ap.add_argument("-p", "--pages", default="all", help="页码范围，默认 all 全文")
    ap.add_argument("-t", "--threads", type=int, default=3)
    ap.add_argument("--order", choices=["en-first", "zh-first"], default="en-first")
    ap.add_argument("--cache", default=None, help="翻译缓存文件，默认放在脚本目录，跨文档复用")
    ap.add_argument("--label", default="bilingual", help="输出文件名后缀")
    ap.add_argument("--no-preview", action="store_true", help="跳过预览 PNG（拖放模式用）")
    args = ap.parse_args()

    src = Path(args.pdf).resolve()
    outdir = Path(args.output).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    stem = src.stem
    doc = pymupdf.open(str(src))
    pages = parse_pages(args.pages, doc.page_count)

    paras = []
    for pno in pages:
        paras.extend(extract_paragraphs(doc[pno - 1]))
    doc.close()
    sentences = []
    for para in paras:
        sentences.extend(split_sentences(para))
    print(f"原文 {len(pages)} 页 → {len(paras)} 段落 → {len(sentences)} 句", flush=True)
    if not sentences:
        print("没有抽取到可用文本，请换页码范围。")
        return 1

    cache_path = Path(args.cache) if args.cache else HERE / "translation-cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = translate_all(sentences, cache_path, args.threads)
    units = [(s, cache.get(s, "[翻译失败，原文见上]")) for s in sentences]

    zh_first = args.order == "zh-first"
    title = f"{stem.replace('-', ' ').title()}  ·  逐句双语对照"
    pdf_path = build_pdf(units, outdir / f"{stem}-{args.label}.pdf", title, zh_first)
    html_path = outdir / f"{stem}-{args.label}.html"
    build_html(units, html_path, title, zh_first)
    outputs = [pdf_path, html_path]
    if not args.no_preview:
        outputs.append(make_preview(pdf_path, outdir / f"preview-{args.label}.png"))

    for p in outputs:
        print(f"  {p}  ({p.stat().st_size / 1024:.0f} KB)", flush=True)
    failed = sum(1 for _, z in units if z.startswith("[翻译失败"))
    print(f"对照单元 {len(units)} 组，翻译失败 {failed} 组", flush=True)
    print(f"结果 PDF: {pdf_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
