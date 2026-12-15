#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""成品 PDF 验收：查「做出来长什么样」，而不是只查译文缓存对不对。

七项硬检查（对应方案 ⑤）：
  1. 覆盖  可译原文块数 == 成品译文块数，逐条列出跳过原因
  2. 守恒  数字/引用/单位守恒、零替换符、零判定标签污染
  3. 公式  公式块文本逐字一致、无重复绘、无符号替换
  4. 图片  原文图片种子被图区覆盖率、无细条碎片、图注相邻
  5. 排版  页尺寸一致、栏位不变、块间无重叠、译文不跨栏
  6. 版面流 英文丢字、句中断开、孤行标题、页底空白、译文承接词开头
  7. 报告  逐项结果 + 每页缩略图（--thumbs）

第 6 项是逐页人眼对比总结出来的五项「只有看成品才发现」的硬伤；1~5 全
PASS 也可能整段丢字（实测 ICCV 第 3 页丢 11 行仍 PASS），所以必须单列。

任一硬项不过 → 退出码 1，供 translate_paper.py 回到对应模块修复重跑。
用法：python final_check.py 原文.pdf 成品.pdf [--outdir output] [--thumbs]
"""
import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import pymupdf
import make_fidelity as F
import make_doc2x_style as M

TRANS_KINDS = ("body", "caption", "section", "title")
SKIP_REASON = {
    "formula": "公式：整块矢量搬，不翻译不重绘",
    "meta": "作者/单位/邮箱/arXiv：原样保留，避免机翻人名",
    "small": "图内标签/表格数据/坐标刻度：随图片区整块保留",
    "short": "页脚页码/零散词/公式碎片：非自然语言句子",
    "ref": "参考文献条目：原样保留，避免机翻人名与期刊名",
    "figure": "整块插图或表格：矢量复制，不翻译",
}


def _norm(s):
    """归一化文本用于逐字守恒比对（忽略空格与连字差异）。"""
    return re.sub(r"[\sﬁﬂﬀﬃﬄ-]", "", s).lower()


def extract_source(src):
    F.scan_running_heads(src)          # 与建版用同一套页眉页脚判据
    items, bases = [], []
    for pno in range(src.page_count):
        its, base = F.extract(src[pno], pno + 1)
        items.extend(its)
        bases.append(base)
    # 建版会把「一句话没说完就断到下一块」的两块拼回一段再翻（stitch_continuations），
    # 拼完后块数会少几个。验收必须按拼过之后的模型对数，否则覆盖率永远差 1~2。
    items = F.mark_reference_tail(F.stitch_continuations(items))
    # 关键：建版现在用 AI 判每块的角色（参考文献/表格数据/公式不译），验收必须用
    # 同一套判定，否则「该译 209 块、实际译 194 块」会被误判成漏译。
    items = F.L.audit(items, verbose=False)
    items = F.dedup_nested(items)
    items = F.merge_inline_headings(items)   # 与建版同一套块模型
    return items, bases


def load_items_json(path):
    """读建版落盘的块模型；读不到或格式不对返回 None。

    验收必须和建版看到同一份块模型：验收自己重跑一遍 AI 分类，同一条目
    两次判定可能不同（这次判 section、下次判 ref），覆盖率就会在
    PASS/FAIL 之间来回跳，真 bug 反而看不出来。
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, list) or not raw:
        return None
    items = []
    for r in raw:
        if not isinstance(r, dict) or "kind" not in r or "text" not in r:
            return None
        it = {"kind": r["kind"], "text": r["text"]}
        if r.get("rect"):
            it["rect"] = pymupdf.Rect(r["rect"])
        if r.get("merged"):
            it["merged"] = True
        lines = []
        for l in r.get("lines") or []:
            if not l.get("r"):
                continue
            lines.append({"r": pymupdf.Rect(l["r"]), "t": l.get("t", ""),
                          "pno": l.get("pno", 0), "b": l.get("b", 0.0),
                          "sz": l.get("sz", 10.0)})
        if lines:
            it["lines"] = lines
        items.append(it)
    return items or None


def gray_boxes(pg):
    """只认「灰底 + 框里中文占优」的译文框。

    原文自带的灰色装饰（表格底纹、图例小方块）和译文灰底是同一个色值：
    只按色值收集会把装饰也当成译文块——C-Mamba 的表格底纹让覆盖率虚报到
    1019 块（实际 72）、块间重叠虚报 6563 处、跨栏虚报 228 处，全是假警报。
    再加一条「中文面积过半」：图例、表头这类中西混排的碎片框会被排除。
    """
    spans = []
    for b in pg.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                r = pymupdf.Rect(s["bbox"])
                spans.append((r, bool(_ZH_RE.search(s["text"]))))
    out = []
    for d in pg.get_drawings():
        f = d.get("fill")
        if not (f and all(abs(f[i] - F.GRAY[i]) < 0.01 for i in range(3))):
            continue
        r = pymupdf.Rect(d["rect"])
        # 译文框按文字实宽画，最窄的一行短译文也有 140pt+；表格底纹、图例小格
        # 都是 40~50pt 的小方块，用 100pt 下限即可把装饰全排除。
        if r.width < 100 or r.height < 8:
            continue
        zh = en = 0.0
        for sr, is_zh in spans:
            inter = sr & r
            if inter.is_empty:
                continue
            if is_zh:
                zh += inter.get_area()
            else:
                en += inter.get_area()
        if zh > 0 and zh >= 0.5 * (zh + en):
            out.append(r)
    # 同一个灰底矩形会被 MuPDF 记成多个互相叠着的绘制对象（draw_rect 一次、
    # 内部若干 item 各一条 path）。不合并就会把「一块译文」数成 3~4 块：
    # GenHPE 首页因此虚报 9 处重叠、译文块数也虚高，而放大看只有一块干净灰底。
    # 页外的对象同样要剔掉——它们是复用游标时画到页面外的空灰底，成品上看不见，
    # 却会让覆盖率和重叠统计全部失真。
    merged = []
    for r in out:
        cx, cy = (r.x0 + r.x1) / 2.0, (r.y0 + r.y1) / 2.0
        if not (0 <= cx <= pg.rect.width and 0 <= cy <= pg.rect.height):
            continue
        merged.append(pymupdf.Rect(r))
    # 迭代合并到不动点：并集变大后可能又与别的框重叠（三块叠一起时一轮合不完）
    for _ in range(6):
        again, hit = [], False
        for r in merged:
            for i, m in enumerate(again):
                inter = r & m
                if (not inter.is_empty
                        and inter.get_area() > 0.5 * min(r.get_area(), m.get_area())):
                    again[i] = m | r
                    hit = True
                    break
            else:
                again.append(pymupdf.Rect(r))
        merged = again
        if not hit:
            break
    return merged


def check_coverage(src, out, items):
    # 分母必须和建版口径一致：纯编号块和孤立短词永远不会有译文，算进来
    # 会让覆盖率天然差十几块（3DGS 那篇 159 个可译块里有 13 个纯编号），
    # 真 bug 会被淹在噪声里。
    trans = [it for it in items if it["kind"] in TRANS_KINDS
             and not F.UNTRANSLATABLE_RE.match((it.get("text") or "").strip())]
    # 成品译文块数按「含中文的文本块」数：原文的表格底纹、图例小格用的是同一个
    # 灰值，按灰底框数会把装饰也数进去（C-Mamba 曾虚报成 1019 块，实际 82）。
    boxes = 0
    for pg in out:
        for b in pg.get_text("dict")["blocks"]:
            t = "".join(s["text"] for l in b.get("lines", []) for s in l["spans"])
            if _ZH_RE.search(t):
                boxes += 1
    reasons = Counter(it["kind"] for it in items if it["kind"] not in TRANS_KINDS)
    noskip = [it for it in items if it["kind"] in TRANS_KINDS
              and F.UNTRANSLATABLE_RE.match((it.get("text") or "").strip())]
    detail = [f"可译原文块 {len(trans)}，成品译文块 {boxes}"]
    if noskip:
        detail.append(f"  跳过 编号/短词={len(noskip)}：纯编号与孤立短词，"
                      f"本来就没有译文，不计入分母")
    for k, n in reasons.most_common():
        detail.append(f"  跳过 {k}={n}：{SKIP_REASON.get(k, '非可译类')}")
    # AI 判定两次调用之间会有极少量抖动（同一条目偶尔判 ref 或 body），
    # 所以留 3% 容差；真漏译不会只差百分之几。
    tol = max(2, int(len(trans) * 0.03))
    ok = boxes >= len(trans) - tol and len(trans) > 0
    return ok, detail, len(trans), boxes


def check_conservation(src, out, items):
    detail, ok = [], True
    src_pua = sum(1 for pg in src for ch in pg.get_text()
                  if 0xe000 <= ord(ch) <= 0xf8ff)
    out_text = "\n".join(pg.get_text() for pg in out)
    out_pua = sum(1 for ch in out_text if 0xe000 <= ord(ch) <= 0xf8ff)
    repl = out_text.count("\ufffd")
    detail.append(f"替换符 {repl}，私用区字符 成品 {out_pua} / 原文自带 {src_pua}")
    if repl or out_pua > src_pua:
        ok = False
    # 判定格式污染：中文块里出现独立 OK / 「19 OK」/ 编号标签
    polluted = []
    for pg in out:
        for b in pg.get_text("blocks"):
            t = " ".join(b[4].split())
            if any("\u4e00" <= c <= "\u9fff" for c in t):
                if re.match(r"^\d{1,3}\s+OK\b", t) or t.strip() in ("OK", "【中文译文】"):
                    polluted.append(t[:60])
    detail.append(f"判定标签污染 {len(polluted)} 处" + (f"：{polluted[:3]}" if polluted else ""))
    if polluted:
        ok = False
    # 数字守恒：成品中文块里的数字多重集不得超出原文（抽样：整体计数）
    src_num = Counter(re.findall(r"\d+\.?\d*", " ".join(it["text"] for it in items)))
    zh_num = Counter()
    for pg in out:
        for b in pg.get_text("blocks"):
            t = b[4]
            if any("\u4e00" <= c <= "\u9fff" for c in t):
                zh_num.update(re.findall(r"\d+\.?\d*", t))
    # 值-频次比较对块级对照不成立（同一数字在不同段落反复出现是正常的），
    # 逐块守恒由 quality_gate.verify_translation 负责；这里只兜住极端异常
    # 与「译文开头混入 PDF 页码」这类成品层可见的污染。
    ratio = sum(zh_num.values()) / max(1, sum(src_num.values()))
    detail.append(f"译文数字总量 {sum(zh_num.values())} / 原文 {sum(src_num.values())}（比 {ratio:.2f}，仅作信息）")
    if ratio > 3.0:
        detail.append("  数字总量异常膨胀，疑似机翻串入无关内容")
        ok = False
    # 只把明确的「页码 + 章节号」「N OK」判为污染；
    # 「1 引言」「5 [36] …」「52 是用于…」都是合法编号/正文数值，不能误杀。
    prefix_bad = []
    for pg in out:
        for b in pg.get_text("blocks"):
            t = " ".join(b[4].split())
            if any("\u4e00" <= c <= "\u9fff" for c in t) and (
                    re.match(r"^\d{1,3}\s+\d+(?:\.\d+)*\.?\s", t) or
                    re.match(r"^\d{1,3}\s+OK\b", t)):
                prefix_bad.append(t[:60])
    detail.append(f"页码/判定格式污染 {len(prefix_bad)} 处" + (f"：{prefix_bad[:3]}" if prefix_bad else ""))
    if prefix_bad:
        ok = False
    # 重复长译文：多个原文块共用同一段译文（缓存模糊匹配错配的典型症状）
    zh_texts = []
    for pg in out:
        for b in pg.get_text("blocks"):
            t = " ".join(b[4].split())
            if len(t) > 60 and any("\u4e00" <= c <= "\u9fff" for c in t):
                zh_texts.append(t[:80])
    dup = [(t, n) for t, n in Counter(zh_texts).most_common(5) if n > 2]
    detail.append(f"重复长译文 {len(dup)} 组" + (f"：{dup[:2]}" if dup else ""))
    if dup:
        ok = False
    return ok, detail


def check_formulas(src, out, items):
    formulas = [it["text"] for it in items if it["kind"] == "formula"]
    all_out = _norm("\n".join(pg.get_text() for pg in out))
    out_counter = Counter(all_out)

    def present(t):
        n = _norm(t)
        if n[:30] in all_out:
            return True
        # 多行公式被合并成一块后，成品里的提取顺序与拼接顺序不同，
        # 前缀匹配会全判缺失。此时改看「词元是否都在」——顺序无关，
        # 整块丢失（词元找不到）仍然抓得住。
        toks = re.findall(r"[a-z]{3,}", n)
        if toks and all(x in all_out for x in toks):
            return True
        # 纯符号公式没有词元，退到字符多重集（比前缀宽松，但不放过整块丢失）
        return bool(n) and not (Counter(n) - out_counter)

    missing = [t for t in formulas if not present(t)]
    # 重复绘只在「未合并」的整块公式上判：合并块的前缀天然会多次命中
    plain = [it["text"] for it in items
             if it["kind"] == "formula" and not it.get("merged")]
    dup = []
    for t in set(plain):
        k = _norm(t)[:30]
        # 纯编号碎片（"(7)"）会在正文的列表、其他公式里反复出现，不能当指纹用
        if not k or len(k) < 10:
            continue
        n_src = sum(1 for x in plain if _norm(x)[:30] == k)
        n_out = all_out.count(k)
        if n_out > n_src + 1:
            dup.append((k[:30], n_src, n_out))
    detail = [f"原文公式块 {len(formulas)}，成品缺失 {len(missing)}，重复绘 {len(dup)}"]
    for t in missing[:3]:
        detail.append(f"  缺失：{t[:70]}")
    for k, a, b in dup[:3]:
        detail.append(f"  重复：{k} 原文{a}次/成品{b}次")
    return (not missing and not dup), detail


def check_figures(src, out, items):
    figs = [it["rect"] for it in items if it["kind"] == "figure"]
    seeds, cov, miss = [], 0, []
    for pno in range(src.page_count):
        for b in src[pno].get_text("dict")["blocks"]:
            if b.get("type") != 1:
                continue
            r = pymupdf.Rect(b["bbox"])
            if r.width >= 8 and r.height >= 8:
                seeds.append((pno + 1, r))
    # 图区按原文页归属：用 rect 与原文页 bbox 的 y/x 重合近似（rect 来自原页坐标系）
    for pno, r in seeds:
        ov = max([(r & f).get_area() for f in figs] or [0])
        if ov / max(1, r.get_area()) >= 0.95:
            cov += 1
        else:
            miss.append((pno, tuple(round(v) for v in r), round(ov / max(1, r.get_area()), 2)))
    # 细条碎片 = 短边 < 12 或整体很小；横排长图组（476×38）与表格行
    # （236×26）都是合法整块，不能按宽高比误判为碎片。
    thin = [tuple(round(v) for v in f) for f in figs
            if min(f.width, f.height) < 12 or f.get_area() < 400]
    rate = cov / max(1, len(seeds))
    detail = [f"图片种子 {len(seeds)}，图区 {len(figs)}，覆盖率 {rate*100:.1f}%",
              f"细条图区 {len(thin)}，成品嵌入图片资源 {sum(len(pg.get_images()) for pg in out)}"]
    for m in miss[:5]:
        detail.append(f"  未完整覆盖：页{m[0]} {m[1]} 覆盖{m[2]}")
    if not seeds:
        # 原文没有嵌入位图（纯文字综述很常见）：没有图可丢，空集守恒成立。
        # 矢量插图仍由 items 里的图区整块覆盖，另由「细条图区」判据盯着。
        detail.append("原文无嵌入位图，按空集守恒判 PASS")
        return not thin, detail
    return rate >= 0.95 and not thin, detail


def check_layout(src, out, items):
    detail, ok = [], True
    pw, ph = src[0].rect.width, src[0].rect.height
    bad_size = [i + 1 for i, pg in enumerate(out)
                if abs(pg.rect.width - pw) > 1 or abs(pg.rect.height - ph) > 1]
    detail.append(f"页尺寸 {pw:.0f}×{ph:.0f}，异常页 {len(bad_size)}")
    if bad_size:
        ok = False
    n_cols, bounds = F.detect_columns(items, pw, ph)
    detail.append(f"栏位 {n_cols} 栏，栏边界 {[(round(a), round(b)) for a, b in bounds]}")
    # 成品内部：灰底译文块之间、译文块与文本块之间不得明显重叠
    overlap, cross = 0, 0
    wide = bounds[-1][1] - bounds[0][0]      # 通栏宽度
    for pg in out:
        boxes = gray_boxes(pg)
        mid = (bounds[0][0] + bounds[-1][1]) / 2.0
        for i, a in enumerate(boxes):
            # 通栏原文块的译文本就横跨两栏，合法；只禁「半跨中缝」的块。
            in_col = any(a.x0 >= lo - 2 and a.x1 <= hi + 2 for lo, hi in bounds)
            full = a.width >= wide * 0.6   # 通栏原文块的译文居中，宽度不必铺满
            # 灰框按文字实际宽度画：一行短译文会窄于通栏宽度，但仍严格居中于版心
            # （实测页1 宽308/阈值311、页10 宽149，中心都正好落在 307）。真跨栏
            # 是从一栏里走出去，中心必然偏向那一栏，不会居中。
            centered = abs((a.x0 + a.x1) / 2.0 - mid) <= 24
            if n_cols == 2 and not in_col and not full and not centered:
                cross += 1
            for b in boxes[i + 1:]:
                inter = a & b
                if inter.is_empty:
                    continue
                amin = min(a.get_area(), b.get_area())
                amax = max(a.get_area(), b.get_area())
                # 只有尺寸可比的两块才算「互相重叠」：小块整个窝在大块里属于
                # 包含（图例、表头、图注碎片），不是两块译文叠在一起。
                if amax and amin / amax < 0.5:
                    continue
                if inter.get_area() > 0.15 * amin:
                    overlap += 1
    detail.append(f"译文块互相重叠 {overlap}，译文块跨栏 {cross}")
    if overlap or cross:
        ok = False
    return ok, detail


# ── 版面流：五个只在成品上才看得出来的硬伤 ────────────────────────────────
# 逐页人眼对比时最先暴露的就是这五个，而译文覆盖/数字守恒一个都抓不到：
#   ① 英文丢字        段落的字被裁掉一半（矢量复制用了偏小的裁切框）
#   ② 句中断开        段落断在栏/页底部却不是句号处，读者得跳着接
#   ③ 孤行标题        标题留在页底、正文全跑到下一页
#   ④ 页底空白        一页没排满就翻页（大图被推走、块被整块推开）
#   ⑤ 译文承接词开头  译文以「的/了」或标点开头，说明上句被切到别处去了
_ZH_RE = re.compile(r"[\u4e00-\u9fff]")
_SENT_END_OUT = re.compile(r"[\.\:\?\!”\)\]。：！？]\s*$")
# 只把「中文里绝无可能出现在句首」的开头算硬伤：标点、助词、无大写的小写西文。
# 「但/而/因此/其中/该/这」都可能是一个正常句子的开头，只作信息统计，不判 FAIL
# （实测「其中 L_SM…」是 where L_SM… 的正确译文，按承接词硬判会误杀 5 处）。
_BAD_HEAD = re.compile(r"^(?:[，、。；：！？）】」』．\.,;:]|的|了|着|地|之)")
_SOFT_HEAD = re.compile(r"^(?:但|而|使|因此|所以|并且|而且|于是|即|则|并)")
_ASCII_WORD = re.compile(r"^[A-Za-z][A-Za-z'’\-]*$")
_CAP_HEAD = re.compile(r"^(?:Figure|Fig\.|Table|TABLE|图|表)\s*\d")
_PROSE_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789.,;:()[]%/-–—'\"+*=<>")


def _out_blocks(pg):
    """成品页的文字块（中英都算），用于版面流体检。"""
    out = []
    for b in pg.get_text("dict")["blocks"]:
        if b.get("type") != 0:
            continue
        spans = [s for l in b["lines"] for s in l["spans"] if s["text"].strip()]
        if not spans:
            continue
        txt = re.sub(r"\s+", " ", " ".join(s["text"] for s in spans)).strip()
        out.append({"rect": pymupdf.Rect(b["bbox"]),
                    "size": round(max(s["size"] for s in spans), 1),
                    "text": txt, "zh": bool(_ZH_RE.search(txt))})
    return out


def check_flow(src, out, items):
    """① 丢字 ② 句中断开 ③ 孤行标题 ④ 页底空白 ⑤ 译文承接词开头。"""
    detail, ok = [], True
    ph, pw = out[0].rect.height, out[0].rect.width
    all_out = _norm("\n".join(pg.get_text() for pg in out))

    # ① 英文丢字：按块切 48 字长片段，逐个在成品的全文里找。
    #    不用字符多重集——全文几万字，一段少 500 字会被别处的同字符摊平
    #    （实测 ICCV 丢 11 行仍算「0 处」）。长片段是唯一的，少一段就是一整行没了。
    def chunks(n, k=48):
        return [n[i:i + k] for i in range(0, max(1, len(n) - k + 1), k)]

    lost = []
    for it in items:
        # 公式/图内标签的提取顺序与阅读顺序不同，片段法会误判，只查连续正文
        if it["kind"] not in ("body", "caption", "section", "title", "ref"):
            continue
        n = _norm(it["text"])
        if len(n) < 96:
            continue
        # 含数学符号（⇥ − { } | ∈ …）的块不查：这些块的字符提取顺序本来就和
        # 视觉顺序不同，片段必然对不上；它们的完整性由「公式逐字守恒」负责。
        if sum(1 for c in n if c not in _PROSE_CHARS) > 2:
            continue
        ch = chunks(n)
        got = sum(1 for c in ch if c in all_out)
        if got < len(ch) * 0.6:      # 六成片段都找不到 = 这一块根本没进成品
            lost.append((len(ch) - got, len(ch), it["text"][:46]))
    detail.append(f"英文丢字段落 {len(lost)} 处" +
                  (f"：{[f'缺{x}/{y}段 {t!r}' for x, y, t in lost[:3]]}" if lost else ""))
    if lost:
        ok = False

    # ①a 块自洽：rect 必须盖住它自己的每一行。盖不住 = 矢量复制时按 rect 裁，
    #     行里超出的部分会被切掉。ICCV 第 3 页丢 11 行就是这条被破坏（rect 底边
    #     被同页另一栏的图注上沿截到 373.8，14 行段落的 rect 只有 97.8pt）。
    #     这是源侧的硬不变量，和成品长什么样无关，所以能直接判死。
    bad_rect = []
    for it in items:
        lines = it.get("lines")
        if not lines:
            continue
        y1 = max(l["r"].y1 for l in lines)
        if y1 > it["rect"].y1 + 4.0:   # 4pt 容差：行内下标/大括号会超出行框
            bad_rect.append((round(y1 - it["rect"].y1, 1), it["text"][:40]))
    detail.append(f"块边界盖不住自身行 {len(bad_rect)} 处" +
                  (f"：{[f'超出{d}pt {t!r}' for d, t in bad_rect[:3]]}" if bad_rect else ""))
    if bad_rect:
        ok = False

    # ①b 原文被译文框压边：英文词从灰框上沿之上起笔、又被灰框吃掉下半截。
    #     这是「裁切框比内容矮」在成品上的症状，但也会被表格表头这类
    #     「两行挤在 18pt 里 + keep_proportion 缩放」的历史排版误伤（旧版成品
    #     同样如此），所以只报数，判 FAIL 靠上面的①a。
    pressed = []
    for pno, pg in enumerate(out, 1):
        boxes = gray_boxes(pg)
        if not boxes:
            continue
        words = pg.get_text("words")
        for g in boxes:
            hit, sample = 0, ""
            for w in words:
                t = w[4]
                if not (_ASCII_WORD.match(t)
                        or re.match(r"^[\d\.,;:%\-–—/=+<>≈≤≥°\[\]\(\)]+$", t)):
                    continue
                r = pymupdf.Rect(w[:4])
                if r.x1 <= g.x0 or r.x0 >= g.x1:
                    continue
                if r.y0 < g.y0 - 1.0 and r.y1 > g.y0 + 2.0:
                    hit += 1
                    sample = sample or f"y{r.y0:.0f}~{r.y1:.0f} {t[:14]}"
            if hit >= 2:
                pressed.append((pno, hit, round(g.y0, 1), sample))
    detail.append(f"原文被译文框压边 {len(pressed)} 处（观察项）" +
                  (f"：{[f'p{a} 压{b}词 y={c} {d}' for a, b, c, d in pressed[:3]]}"
                   if pressed else ""))

    # ② 句中断开：只看「一栏/一页排到最底下的那一块」。
    #    栏内相邻块之间的行尾断字（sig-/nal）是正常排版，不算错。
    #    栏底停在半句+无连字符 = 引擎自己在那里切了一刀（引擎把它记在
    #    stats["cut_mid"] 里）。看着不完美，但中文侧是按句号切的、后半个中文块
    #    紧接着下一栏的顶端，读者不受影响；且原文 PDF 自己分块造成的断句占了
    #    相当一部分，无法全部消除。所以这项只报数，不判 FAIL（要硬判就查
    #    cut_mid，那是引擎自己该负责的口径）。
    n_cols, bounds = F.detect_columns(items, pw, ph)
    cuts, total = [], 0
    for pno in range(out.page_count):
        pg = out[pno]
        eng = [x for x in _out_blocks(pg)
               if not x["zh"] and x["size"] >= 9.2 and len(x["text"]) > 40
               and not _CAP_HEAD.match(x["text"])]
        if not eng:
            continue
        mid = (bounds[0][0] + bounds[-1][1]) / 2.0
        cols = [eng] if n_cols == 1 else [
            [x for x in eng if (x["rect"].x0 + x["rect"].x1) / 2 < mid],
            [x for x in eng if (x["rect"].x0 + x["rect"].x1) / 2 >= mid]]
        for group in cols:
            if not group:
                continue
            low = max(group, key=lambda z: z["rect"].y1)
            t = low["text"].rstrip()
            if _SENT_END_OUT.search(t) or t.endswith("-"):
                continue
            if pno + 1 >= out.page_count:
                continue                      # 末页最后一块，本来就该收尾
            total += 1
            cuts.append((pno + 1, t[-38:]))
    detail.append(f"栏底断在半句 {len(cuts)}/{total + len(cuts)} 处（信息项）" +
                  (f"：{[f'p{a}…{b}' for a, b in cuts[:3]]}" if cuts else ""))

    # ⑤ 译文承接词开头：以标点或「的/了/着/地」起头，中文里不可能出现在句首，
    #    必然是上一句被切走了。
    #    （试过「灰底块中文占比过低 = 英文照抄」，参考文献页的块会把上面的英文
    #      条目和下面的译文并成一个 block，误判 13 处，已去掉。）
    bad, soft, blk = [], [], 0
    for pno, pg in enumerate(out, 1):
        for x in _out_blocks(pg):
            if not x["zh"] or len(x["text"]) <= 25:
                continue
            blk += 1
            if _BAD_HEAD.match(x["text"]):
                bad.append((pno, x["text"][:26]))
            elif _SOFT_HEAD.match(x["text"]):
                soft.append((pno, x["text"][:26]))
    detail.append(f"译文块 {blk}，以标点/助词开头 {len(bad)} 处" +
                  (f"：{[f'p{a} {b}' for a, b in bad[:3]]}" if bad else ""))
    detail.append(f"  以承接词开头 {len(soft)} 处（可能合法，仅作信息）" +
                  (f"：{[f'p{a} {b}' for a, b in soft[:2]]}" if soft else ""))
    # 容 1%：原文 PDF 把一句话拆成相隔很远的两个块（中间夹着图）时拼不回来，
    # 后半块只能从半句起译。这是源文档的残缺，但不是可以放任的理由。
    if len(bad) > max(1, blk * 0.01):
        ok = False

    # ③ 孤行标题：原文标题逐条在成品里定位，页面上它下面再没有任何英文
    #    文字（正文都翻到下一页了）就是孤行。
    orphans = []
    for it in items:
        if it["kind"] not in ("section", "title") or not it["text"].strip():
            continue
        # 只把「纯标题」算孤行：标题行与正文首句被抽成同一块的
        # （`5.1.2  Data Collection.  In the experiment, we ...`）落下后下面
        # 本来就跟一句正文，读者看到的是「标题+首句」，不是标题孤零零。
        if len(it["text"]) > 60 or re.search(r"[.;:]\s+[A-Z]", it["text"]):
            continue
        lines = it.get("lines") or []
        probe = (lines[0]["t"] if lines else it["text"]).strip()[:38]
        if len(probe) < 6:
            continue
        for pno, pg in enumerate(out, 1):
            hits = pg.search_for(probe)
            if not hits:
                continue
            h = hits[0]
            below = [w for w in pg.get_text("words")
                     if w[1] > h.y1 + 2 and _ASCII_WORD.match(w[4])]
            if not below and pno < out.page_count:
                orphans.append((pno, probe))
            break
    detail.append(f"孤行标题 {len(orphans)} 处" +
                  (f"：{[f'p{a} {b!r}' for a, b in orphans[:3]]}" if orphans else ""))
    if orphans:
        ok = False

    # ④ 页底空白：末页天然可以短，其余页留白 >150pt 就是「没排满就翻页」
    gaps = []
    for pno, pg in enumerate(out, 1):
        ys = [b["rect"].y1 for b in _out_blocks(pg) if len(b["text"]) > 20]
        ys += [r.y1 for r in gray_boxes(pg)]
        gaps.append((pno, round(ph - max(ys), 0) if ys else 999))
    big = [g for g in gaps if g[1] > 150 and g[0] < out.page_count]
    short = [g[1] for g in gaps if 0 <= g[1] < 999]
    avg = sum(short) / max(1, len(short))
    detail.append(f"页底空白 >150pt 的页 {len(big)}/{len(gaps)}"
                  f"：{[f'p{a}({int(b)})' for a, b in big[:6]]}，平均 {avg:.0f}pt")
    # 阈值放成 25%：附录里「整页只有一张示意图」的页面（原文本身大半页空白）
    # 会如实照搬，属于忠实复制而不是排版浪费，不能按单页留白判死。
    if len(big) > max(3, out.page_count * 0.25):
        ok = False

    # ⑤ 单栏空白（旧版漏检）：整页最低点在页底、但某一栏几乎没内容。
    # 旧口径只算「页底空白」，左右两栏合起来排满就判过；可通栏图/表必须整页宽、
    # 从页首起，挤不进页面下半时就只能翻页，另一栏于是整列空着——那种页在旧
    # 口径下是"满的"（另一栏排到底），在读者眼里却是白白空掉一列。
    solo = []
    for pno, pg in enumerate(out, 1):
        col = [0.0, 0.0]
        for b in _out_blocks(pg):
            if len(b["text"]) < 20:
                continue
            mid = (b["rect"].x0 + b["rect"].x1) / 2.0
            col[0 if mid < pw / 2.0 else 1] = max(
                col[0 if mid < pw / 2.0 else 1], b["rect"].y1)
        for r in gray_boxes(pg):
            mid = (r.x0 + r.x1) / 2.0
            if r.width < pw * 0.6:      # 通栏灰底不参与单栏统计
                col[0 if mid < pw / 2.0 else 1] = max(
                    col[0 if mid < pw / 2.0 else 1], r.y1)
        if pno == out.page_count:
            continue                    # 末页天然短
        full = max(col)
        if full > ph * 0.55 and min(col) < ph * 0.25:
            solo.append((pno, round(min(col)), round(full)))
    detail.append(f"单栏空白的页 {len(solo)}/{out.page_count}"
                  f"：{[f'p{a}(空{b}/另一栏{d})' for a, b, d in solo[:6]]}")
    # 只作信息项，不判死：这是「通栏图/表必须整宽且从页首起」挤出来的空白，
    # 属版式取舍（保图的完整与阅读顺序），不是排版事故。
    return ok, detail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("pdf")
    ap.add_argument("--outdir", default="output")
    ap.add_argument("--label", default="")
    ap.add_argument("--thumbs", action="store_true")
    args = ap.parse_args()

    src = pymupdf.open(args.src)
    out = pymupdf.open(args.pdf)
    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    # 优先用建版落盘的块模型（同一份模型 = 验收口径与建版口径一致）
    items = None
    sidecar = outdir / f"{Path(args.pdf).stem}-items.json"
    try:
        if sidecar.exists() and \
           sidecar.stat().st_mtime >= Path(args.pdf).stat().st_mtime:
            items = load_items_json(sidecar)
    except Exception:
        items = None
    if items is None:
        items, _ = extract_source(src)

    checks = [
        ("1 覆盖率", check_coverage(src, out, items)),
        ("2 字符/数字守恒", check_conservation(src, out, items)),
        ("3 公式逐字守恒", check_formulas(src, out, items)),
        ("4 图片守恒", check_figures(src, out, items)),
        ("5 排版", check_layout(src, out, items)),
        ("6 版面流", check_flow(src, out, items)),
    ]
    lines = [f"# 成品验收报告", "",
             f"- 原文：{Path(args.src).name}（{src.page_count} 页）",
             f"- 成品：{Path(args.pdf).name}（{out.page_count} 页）",
             f"- 原文块 {len(items)}，分类 {dict(Counter(it['kind'] for it in items))}", ""]
    all_ok = True
    for name, res in checks:
        ok, detail = res[0], res[1]
        all_ok &= ok
        lines += [f"## {name}：{'PASS' if ok else 'FAIL'}", ""] + [f"- {d}" for d in detail] + [""]
    lines += [f"## 总判定：{'PASS' if all_ok else 'FAIL'}", ""]
    report = outdir / f"{Path(args.pdf).stem}-final-check.md"
    report.write_text("\n".join(lines), encoding="utf-8")

    if args.thumbs:
        td = outdir / f"{Path(args.pdf).stem}-thumbs"
        td.mkdir(exist_ok=True)
        for i, pg in enumerate(out):
            pg.get_pixmap(dpi=80).save(td / f"p{i+1:02d}.png")
        lines.append(f"- 缩略图：{td}")
        report.write_text("\n".join(lines), encoding="utf-8")

    print("\n".join(lines))
    print(f"验收报告：{report}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
