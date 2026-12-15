"""成品 vs 原文 差异审阅：建立页映射 + 拼对照图。

跑完一篇后用它生成对照材料，交给 AI 逐页看图找差异（版式、内容、图、公式、字体）。
用法：python diff_review.py <原文.pdf> <成品.pdf> [-o <输出目录>]
"""
import argparse
import pathlib
import re
import sys

import pymupdf

DPI = 90


def probes(src):
    """每页取首、末两段够长够独特的正文：首段定落点，末段定跨页范围。"""
    out = {}
    for i, pg in enumerate(src, 1):
        good = []
        for line in pg.get_text("text").splitlines():
            s = re.sub(r"\s+", " ", line).strip()
            if len(s) >= 45 and re.search(r"[A-Za-z]{4,}", s):
                good.append(s)
        if good:
            out[i] = (good[0], good[-1])
    return out


def locate(out, probe, start=0):
    """按阅读顺序往后找：从 start 页开始搜，命中即返回。

    不能全文乱找——摘要、页眉这类文字在成品里出现多次，全文首现会把附录页
    错配到首页（GenHPE 的 p9 就被配成了 p1）。原文和成品的块顺序是同一条流，
    所以「从上一页的落点往后找」才是对的，它同时天然给出跨页范围。
    """
    head = probe[:40]
    tail = probe[-40:]
    for j in range(start, len(out)):
        pg = out[j]
        if pg.search_for(head) or pg.search_for(tail):
            return j + 1
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("pdf")
    ap.add_argument("-o", "--outdir", default="")
    args = ap.parse_args()

    src = pymupdf.open(args.src)
    out = pymupdf.open(args.pdf)
    stem = pathlib.Path(args.pdf).stem
    outdir = pathlib.Path(args.outdir or pathlib.Path(args.pdf).parent / "diff-review")
    outdir.mkdir(parents=True, exist_ok=True)

    pr = probes(src)
    rows = []
    cur = 0
    for pno in range(1, src.page_count + 1):
        if pno not in pr:
            rows.append((pno, None, None))
            continue
        a = locate(out, pr[pno][0], cur)
        if a is None:                       # 往后找不着就当没定位，不回头
            rows.append((pno, None, None))
            continue
        b = locate(out, pr[pno][1], a)      # 末段探针的落点 = 这一页内容铺到哪
        rows.append((pno, a, b or a))
        cur = max(cur, (b or a) - 1)

    lines = ["# 页映射（原文 → 成品）", "",
             f"- 原文 {src.page_count} 页，成品 {out.page_count} 页", ""]
    for pno, a, b in rows:
        lines.append(f"- 原文 p{pno} → 成品 "
                     + ("未定位" if not a else (f"p{a}" if a == b else f"p{a}~p{b}")))
    (outdir / f"{stem}-pagemap.md").write_text("\n".join(lines), encoding="utf-8")

    made = []
    for pno, a, b in rows:
        if not a:
            continue
        cols = [src[pno - 1]] + ([out[a - 1]] if a else []) + ([out[b - 1]] if b and b != a else [])
        pixs = []
        for pg in cols:
            pm = pg.get_pixmap(dpi=DPI)
            pixs.append(pymupdf.Pixmap(pymupdf.csRGB, pm) if pm.n < 4 else pm)
        # 横向拼接；若某张太宽会在下面缩放到统一高度
        W = sum(p.width for p in pixs)
        H = max(p.height for p in pixs)
        canvas = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, W, H), False)
        canvas.clear_with(255)
        x = 0
        for p in pixs:
            p.set_origin(x, 0)
            canvas.copy(p, p.irect)
            x += p.width
        f = outdir / f"cmp-p{pno:02d}.png"
        canvas.save(f)
        made.append(f)
    print("\n".join(lines))
    print(f"\n对照图 {len(made)} 张 → {outdir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
