# -*- coding: utf-8 -*-
"""成品 vs 原文 逐页体检：只出数据，不改文件。

用法: python audit_compare.py <原文.pdf> <成品.pdf>
"""
import re, sys
from collections import Counter
import pymupdf

ZH = re.compile(r'[\u4e00-\u9fff]')
CONT = re.compile(r'^(但|而|使|以|并且|而且|因此|所以|即|并|则|于是|其|这|该|与|和|及|或)')
END_OK = re.compile(r'[\.\:\?\!”\)\]。：！？]\s*$')


def blocks(p, min_size=9.2):
    out = []
    for b in p.get_text("dict")["blocks"]:
        if b["type"] != 0:
            continue
        spans = [s for l in b["lines"] for s in l["spans"] if s["text"].strip()]
        if not spans:
            continue
        sz = max(s["size"] for s in spans)
        txt = " ".join(s["text"] for l in b["lines"] for s in l["spans"]).strip()
        txt = re.sub(r"\s+", " ", txt)
        out.append({"rect": pymupdf.Rect(b["bbox"]), "size": round(sz, 1), "text": txt,
                    "zh": bool(ZH.search(txt))})
    return out


def main(src_p, out_p):
    src, out = pymupdf.open(src_p), pymupdf.open(out_p)
    print(f"原文 {src.page_count} 页 / 成品 {out.page_count} 页  ({src_p.split('/')[-1]})")

    # 1 英文全文是否守恒（字符多重集）
    def alltext(d, zh=False):
        t = []
        for p in d:
            for b in blocks(p):
                if b["zh"] == zh:
                    t.append(b["text"])
        return " ".join(t)
    se, oe = alltext(src, False), alltext(out, False)
    a, b = Counter(re.sub(r"\s+", "", se)), Counter(re.sub(r"\s+", "", oe))
    lost, add = a - b, b - a
    print(f"\n[1] 英文文字守恒: 原文 {sum(a.values())} 字符 / 成品 {sum(b.values())}")
    print(f"    成品缺失 {sum(lost.values())} 字符 <{''.join(list(lost.elements())[:40])}>")
    print(f"    成品多出 {sum(add.values())} 字符 <{''.join(list(add.elements())[:40])}>")

    # 2 句中断开
    cuts, zh_cont, total = [], [], 0
    for i, p in enumerate(out):
        bs = blocks(p)
        for j, x in enumerate(bs):
            if x["zh"] or x["size"] < 9.2 or len(x["text"]) < 120:
                continue
            if re.search(r"\[\d+\]\s*$", x["text"]):
                continue
            total += 1
            if not END_OK.search(x["text"] + "."):
                if not END_OK.search(x["text"]):
                    cuts.append((i + 1, x["text"][-40:]))
        for x in bs:
            if x["zh"] and CONT.match(x["text"]) and len(x["text"]) > 25:
                zh_cont.append((i + 1, x["text"][:26]))
    print(f"\n[2] 英文正文块 {total}，句中断开 {len(cuts)}")
    for c in cuts[:8]:
        print(f"    p{c[0]:>2} …{c[1]}")
    print(f"[3] 译文以承接词开头（说明上句被切走）{len(zh_cont)} 处")
    for c in zh_cont[:8]:
        print(f"    p{c[0]:>2} {c[1]}…")

    # 4 每页底部空白 / 页数膨胀
    print("\n[4] 每页正文最低点与页底空白")
    gaps = []
    for i, p in enumerate(out):
        ys = [b["rect"].y1 for b in blocks(p) if len(b["text"]) > 20]
        if not ys:
            gaps.append((i + 1, 999))
            continue
        gaps.append((i + 1, round(p.rect.height - max(ys), 0)))
    big = [g for g in gaps if g[1] > 150]
    print(f"    空白 >150pt 的页 {len(big)}/{len(gaps)}: {[f'p{x[0]}({int(x[1])})' for x in big]}")
    print(f"    平均底部空白 {sum(g[1] for g in gaps if g[1] < 999)/max(1,len(gaps)):.0f}pt")

    # 5 译文块数 / 重复
    zs = []
    for i, p in enumerate(out):
        for x in blocks(p):
            if x["zh"] and len(x["text"]) > 8:
                zs.append((i + 1, x["text"]))
    print(f"\n[5] 译文块 {len(zs)}，其中重复 {sum(v-1 for v in Counter(t for _, t in zs).values() if v > 1)} 条")
    dup = [t for t, v in Counter(t for _, t in zs).items() if v > 1]
    for t in dup[:5]:
        print(f"    dup: {t[:50]}")

    # 6 与图/表区重叠：译文块是否压到图片
    print("\n[6] 译文压图检查")
    hit = 0
    for i, p in enumerate(out):
        pics = [pymupdf.Rect(x["bbox"]) for x in p.get_text("dict")["blocks"] if x["type"] == 1]
        imgs = [p.get_image_bbox(x, transform=False) for x in p.get_images(full=True)] \
            if False else []
        for x in blocks(p):
            if not x["zh"]:
                continue
            for r in pics:
                ov = (x["rect"] & r).get_area()
                if ov > 0.25 * x["rect"].get_area():
                    hit += 1
                    break
    print(f"    译文块被图片覆盖 >25% 的 {hit} 处")

    # 7 中文占全文字符比例
    zt = alltext(out, True)
    print(f"\n[7] 中文字符 {len(zt)}，占成品全文 {len(zt)/(len(zt)+sum(b.values()))*100:.0f}%")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
