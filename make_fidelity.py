"""保真版双语引擎：原文/图片矢量原样复制，只在正文段落下面加一段中文译文。

设计目标（对应用户要求）：
  1. 原文是啥就是啥：正文块用 PDF 矢量复制（show_pdf_page + clip），
     字体、斜体、数学符号、数字、引用编号全部原样，不重新渲染英文。
  2. 图片不能变：插图区域整块矢量复制，不翻译、不截图、不重编码。
  3. 就是在每段下面多一段翻译：正文段落后面紧跟一个浅灰底中文块。
  4. 不乱：图内小字（4~8pt 标签）归入图片区不翻译；表格整块保留；
     作者/单位/邮箱/arXiv 等 meta 不翻译。
  5. 普适：所有判断只用「相对字号 + 文本特征 + 空间聚类」，不针对某篇写死规则。

翻译沿用现有缓存（premium-cache.json 精译优先）+ 段落级机翻，保证速度。
"""
import argparse
import json
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from collections import Counter
from pathlib import Path

import pymupdf

import make_doc2x_style as M
import layout_ai as L

BASE = Path(__file__).resolve().parent
PAGE_W, PAGE_H = 595, 842
MARGIN = 46
LEFT, RIGHT = MARGIN, PAGE_W - MARGIN
BOTTOM = PAGE_H - MARGIN
COL_GAP = 16                      # 双栏间距
ZH_SIZE = 8.2                     # 兜底默认；实际按每页正文基准字号 × ZH_RATIO
ZH_RATIO = 0.82                   # 译文相对原文正文基准字号（原文 10pt → 译文 8.2pt）
ZH_LEADING = 1.35                 # 译文行距倍数
GRAY = (0.965, 0.965, 0.965)
INK = (0.18, 0.18, 0.18)
_ZHDRAWN = {}                     # 每页已画的译文灰框，用于同位置去重
_ZHGLOBAL = []                    # 全文档已出过的译文指纹（整段归一化，跨页去重）
_ZHCAP = []                       # 图注指纹（编号 + 去编号前缀后的前 12 字 + 长度）

# 这两类块永远不会有译文，翻译它们纯属浪费，还会拉低成品观感：
#   纯编号（章节号 "7.1"）——译出来还是 "7.1"，页面上多一个只含数字的灰框；
#   孤立短词（"with"、"based"）——不成句，翻译只会产出碎片。
# 建版（need_trans）与验收（final_check 的覆盖率分母）必须用同一条判据，
# 否则分母虚高、覆盖率永远差十几块，真 bug 会被淹在噪声里。
UNTRANSLATABLE_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)*\.?|[A-Za-z]{1,6})\s*$")

# 列表项标记：只认符号型项目符号。不用「-」（英文连字符断词时下一行可能
# 以 - 开头，会误切正文），也不用「1.」（那是章节标题的写法）。
_BULLET_RE = re.compile(
    r"^\s*(?:[\u2022\u25cf\u25aa\u2023\u2219\u25b8\u30fb\u00b7]|\(\d{1,2}\))\s*")

# 数学字体名特征（PDF 内嵌字体名是确定信息，用它认公式比猜符号更可靠）
MATH_FONT = re.compile(
    r"(Math|CMM|CMSY|CMMI|CMR|STIX|Symbol|Euclid|MTMI|MTSY|TXMI|MSBM|"
    r"rsfs|LucidaNewMath|TeXGyre|ComputerModern|Cambria)", re.I)
# 公式常见符号；出现密度高说明是公式行而非自然语言句子
MATH_SYM = re.compile(r"[=∑∈∉×÷±∂∇≤≥≈≠⊤⊥‖λσμθαβγδΓΔΦΨΩ{}_\\^]")


def load_cache():
    cache = {}
    for name in ("translation-cache.json", "premium-cache.json"):
        p = BASE / name
        if p.exists():
            try:
                cache.update(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                pass
    return cache


def dict_blocks(page):
    """取所有文本块：bbox / 文本 / 字号 / 字体 / 逐行信息。

    注意：这里**不切块**，一段就是一段，块高上限交给排版阶段处理。

    旧版对 ≥14 行且 ≥600 字符的块按固定 7 行切成逻辑段（当初是为了让译文
    塞得进栏内）。代价是切点落在句子中间：MM-Fi 20 页里有 8 个段落被切成
    「…categories, to / bridge the gap…」，每段各挂一条译文，中文永远读在
    半句话上（实测 22/86 个正文块句中断开）。

    现在改成保留整段 + 逐行 bbox：排版阶段放不下时，按**句末标点**找切点，
    中英同时切，切点永远落在句号上。
    """
    out = []
    for b in page.get_text("dict")["blocks"]:
        if b.get("type") != 0:
            continue
        lines = [l for l in b.get("lines", [])
                 if any(s.get("text", "").strip() for s in l.get("spans", []))]
        if not lines:
            continue
        def ltext(l):
            return " ".join(s["text"] for s in l["spans"]).strip()
        # PyMuPDF 的 line 不一定是「视觉行」：行内夹公式/上标时，同一行会被切成
        # 好几个 line（层级还乱，'∑' 的后半可能排到下一行前面）。按纵向重叠把
        # 碎片聚回视觉行，行内按 x 排序——否则后面按行切块会在半个字上落刀。
        rows = []
        probe = " ".join(ltext(l) for l in lines)
        if len(re.findall(r"[a-z]{3,}", probe)) <= 3:
            # 整块就是公式（几乎没有成词的小写单词）：保持原来的碎片粒度，
            # 交给 merge_formula_fragments 按墨迹连通去拼——先按视觉行合并
            # 会把上下限、括号拼成互不归属的几坨，公式反而被拆坏。
            for l in lines:
                sp = [x for x in l["spans"] if x.get("text", "").strip()]
                rows.append({"r": pymupdf.Rect(l["bbox"]), "t": ltext(l),
                             "tg": pymupdf.Rect(l["bbox"]),
                             "b": max((x["origin"][1] for x in sp),
                                      default=l["bbox"][3]),
                             "sz": max((x["size"] for x in sp), default=10.0)})
        for l in ([] if rows else sorted(lines, key=lambda z: (round(z["bbox"][1], 1), z["bbox"][0]))):
            r = pymupdf.Rect(l["bbox"])
            # 字形框：真实笔画的范围。行框（bbox）自带行高留白，上下相邻行天生
            # 就交叠 5~7pt；整块矢量搬运按矩形搬墨迹，留白交叠会把邻行笔画带走。
            tg = None
            for sp in l["spans"]:
                if sp.get("text", "").strip():
                    tg = pymupdf.Rect(sp["bbox"]) if tg is None else (tg | sp["bbox"])
            tg = r if tg is None else pymupdf.Rect(tg.x0 - 0.5, tg.y0 - 0.5,
                                                   tg.x1 + 0.5, tg.y1 + 0.5)
            t = ltext(l)
            base = max((sp["origin"][1] for sp in l["spans"]
                        if sp.get("text", "").strip()), default=r.y1)
            sz = max((sp["size"] for sp in l["spans"]
                      if sp.get("text", "").strip()), default=10.0)
            for row in rows:
                # 同一视觉行的判据是**基线**，不是行框的纵向重叠。
                # 含大括号/分式的行（CMEX10 可伸缩括号：10pt 字号却给出 37pt 高的
                # 行框）与下一行的行框重叠一大截，用重叠判据会把两个视觉行粘成
                # 一行；粘起来之后行内又按 (x0, 文本) 排序，同 x0 时按字母序，
                # 「R」开头排到「m」开头前面 → 整段文字倒序 → 译文跟着倒，
                # 验收也会判「英文丢字」（ArrayTrack 第 7、11 页实测两处）。
                # 基线差 ≤ 0.7 行高算同一行（上标/下标只差 1~4pt）。
                hb = max(1.0, min(row["r"].height, r.height))
                if abs(row["b"] - base) <= 0.7 * hb:
                    row["r"] |= r
                    row["tg"] |= tg
                    row["parts"].append((r.x0, round(r.y0, 1), t))
                    row["b"] = max(row["b"], base)
                    row["sz"] = max(row["sz"], sz)
                    break
            else:
                rows.append({"r": r, "parts": [(r.x0, round(r.y0, 1), t)],
                             "b": base, "sz": sz, "tg": pymupdf.Rect(tg)})
        rows.sort(key=lambda z: (z["r"].y0, z["r"].x0))
        # 行内按 (x0, y0) 排：同 x0 时用纵向位置定先后。
        # 不能按文本字母序兜底——「Running calibration…」会排到「measure is…」前面，
        # 整段原文倒过来，译文也倒（ArrayTrack 第 7 页实测）。
        for row in rows:
            if "parts" in row:
                row["t"] = " ".join(t for _, _, t in sorted(row["parts"]) if t).strip()
        rows = [x for x in rows if x["t"]]
        if not rows:
            continue
        # 一个 PDF block 里常常装着好几段（PyMuPDF 把整栏连续文字并成一个块）。
        # 不拆开的话「每段原文正下方一段译文」就失效：三段的译文全挤在整块末尾。
        # 按段首缩进 / 段间空行分组——这是排版里唯一可靠的段落信号。
        bx = min(x["r"].x0 for x in rows)
        paras = [[rows[0]]]
        for prev, row in zip(rows, rows[1:]):
            ind = row["r"].x0 >= bx + 3.5
            gap = row["r"].y0 - prev["r"].y1
            blank = gap > 0.75 * max(1.0, row["r"].height)
            ends = bool(re.search(r'[.:;!?]["\'”)]?$', prev["t"].rstrip()))
            # 项目符号单独成段：一条 bullet 必须有自己的译文和灰框，
            # 否则多条 bullet 挤进同一个灰框，中文里的「•」跑到句子中间。
            bullet = bool(_BULLET_RE.match(row["t"]))
            if blank or bullet or (ind and (ends or gap > 0.35 * max(1.0, row["r"].height))):
                paras.append([row])
            else:
                paras[-1].append(row)
        spans = [s for l in lines for s in l["spans"] if s.get("text", "").strip()]
        for para in paras:
            full = re.sub(r"\s+", " ", " ".join(x["t"] for x in para)).strip()
            if not full:
                continue
            r = pymupdf.Rect(para[0]["r"])
            for row in para[1:]:
                r |= row["r"]
            # 底边就用「末行行框」的底：rawdict 的行框就是这一行的墨迹（含分式、
            # 大括号的超深部分）。旧版在这里按「基线 + 0.3 字高」砍，公式行会被
            # 砍掉 5~22pt 的括号底；「半行鬼影」改由 extract 里按下一段散文块
            # 的上沿收边解决（那里有横向交集和基线两道护栏）。
            out.append({
                "rect": r, "text": full,
                "size": max(s["size"] for s in spans),
                "fonts": {s.get("font", "") for s in spans},
                "lines": [{"r": pymupdf.Rect(x["r"]), "t": x["t"],
                           "pno": page.number + 1,
                           "b": x["b"], "sz": x["sz"],
                           "tg": pymupdf.Rect(x.get("tg") or x["r"])}
                          for x in para],
            })
    return out


def body_size(blocks):
    """正文基准字号：只对 >=8pt 的字号按字符数取加权众数（避免图内小标签干扰）。"""
    c = Counter()
    for b in blocks:
        if b["size"] >= 8.0:
            c[round(b["size"])] += max(1, len(b["text"]))
    return c.most_common(1)[0][0] if c else 10.0


def _sentence_like(t):
    """短块是否是自然语言句子（用于把被误判为图内标签/零散词的成句块拉回译文）。

    判据：>=2 个英文单词 + 含常见虚词 + 符号/数字密度不高。
    这样 "∗ Work done when Fei Wang was a visiting PhD student at CMU." 会被译，
    而 "Settings CSI Equations"、"CSI tensor"、"k pd p i − gt p i k 2 2 2 p" 不会。
    """
    words = re.findall(r"[A-Za-z]{2,}", t)
    if len(words) < 2:
        return False
    if not re.search(r"\b(the|we|this|is|are|of|and|with|for|in|to|as|by|that|"
                     r"from|was|were|when|our|on|at|via|using|can|it|its)\b", t, re.I):
        return False
    syms = len(re.findall(r"[=∑∈×±∂∇≤≥≈≠{}()_^\\]", t))
    if syms >= 3 or len(re.findall(r"\d", t)) > len(words):
        return False
    return True


def _is_formula(b, base):
    """公式行判定：数学字体名 + 符号密度 + 行尾 (1)(2) 编号 + 独立短行。

    只用 PDF 内嵌字体名与文本结构特征，普适不针对某篇写死。命中后整块
    show_pdf_page 矢量复制，绝不进翻译、绝不用中文混排字体重绘（那会造成
    + 丢失、‖→!!、λ1→λ 1 以及重复绘一块公式）。
    """
    t = b["text"]
    if len(t) > 240:
        return False
    # 成句英文 = 正文，哪怕夹着行内公式也不能当公式跳过不译。
    # 判定只看「英文词数量」：公式行的英文词极少（如 multi-head/softmax 之类
    # 术语），而正文段落动辄十几个词（实测第 7 页 Adam 段、第 8 页
    # Label Smoothing 段都因夹 β/ε 被误判公式而漏译）。
    words = re.findall(r"[A-Za-z]{2,}", t)
    if len(words) >= 12 or (len(t) >= 100 and len(words) >= 8):
        return False
    fonts = b.get("fonts") or set()
    math_font = any(MATH_FONT.search(f) for f in fonts)
    syms = len(MATH_SYM.findall(t))
    numbered = bool(re.search(r"\(\d{1,2}[a-z]?\)\s*$", t))
    density = syms / max(1, len(t))
    if math_font and syms >= 1:
        return True
    if numbered and syms >= 2:
        return True
    if syms >= 3 and density > 0.05 and not re.search(
            r"\b(the|we|this|is|are|of|and|with|for|in|to|as|by|that|from)\b", t, re.I):
        return True
    return False


def _table_block(t):
    """整块表格数据（多行单元格被 PyMuPDF 合并成一块）：判为 small，按原文保留。

    这类块送进机翻只会得到「层类型 每层复杂度 顺序操作 …」一整行乱码，
    且会把表格的行列结构抹平，所以宁可不译。判据只看结构：
    token 数够多、没有成句标点、数字与短符号 token 占比高。
    """
    toks = t.split()
    if len(toks) < 20:
        return False
    if re.search(r"[.;]\s+[A-Z][a-z]", t):        # 有成句结构 → 是正文
        return False
    # 出现多个虚词说明是句子（"Where the projections are parameter matrices…"），
    # 表格单元里不会有成串的 the/of/are/that。
    if len(re.findall(r"\b(?:the|of|and|are|is|that|we|with|for|in|to|by|as|"
                      r"this|these|which|where|when|be|can|not)\b", t, re.I)) >= 4:
        return False
    num = 0
    for x in toks:
        core = x.strip("()[]{}.,;:|/")
        # 真正的英文单词（>=2 个字母）不算表格 token；
        # 其余（O / n / 2 / · / (1) / O(n) / 数字串）都算。
        if re.fullmatch(r"[A-Za-z]{2,}", core):
            continue
        if re.search(r"\d", x) or len(x) <= 6:
            num += 1
    return num / len(toks) > 0.45


def classify(b, base):
    t = b["text"]
    sz = b["size"]
    # 作者/单位/邮箱/arXiv/脚注通讯：原样保留，绝不机翻人名。
    # 必须限制长度：正文里出现 "University"/"Institute" 是常事，
    # 旧版无长度约束会把整段长正文误判为 meta 而漏译（第 8 页实测两处）。
    if len(t) < 180 and (re.search(r"\S+@\S+\.\w+", t) or t.startswith("arXiv:") or \
       re.search(r"Department of|University|Institute|E-mail|Code is available|"
                 r"corresponding author", t, re.I)):
        return "meta"
    # 作者行："Yang Chen 1, Jingcai Guo 1,2 *" —— 大写人名 + 上标数字，无句子标点
    if sz >= base + 0.5 and len(t) < 90 and not re.search(r"[.;:]", t) and \
       re.match(r"^[A-Z][a-z]+", t) and re.search(r"\d", t) and t.count(",") >= 1:
        return "meta"
    # 作者行另一种常见排版：用 †‡§¶∗ 等上标标记代替数字、无逗号
    # （无句读、无人称/虚词、人名式开头）——只靠结构特征，普适不写死
    if sz >= base + 0.5 and len(t) < 160 and not re.search(r"[.;:]", t) and \
       re.match(r"^[A-Z][a-z]+", t) and re.search(r"[†‡§¶∗]", t) and \
       not re.search(r"\b(the|and|of|with|for|in|on|we|this|is|are|to|as|by)\b", t, re.I):
        return "meta"
    # 参考文献条目：[12] 作者, 作者. 标题. 会议/期刊, 年份. —— 原样保留。
    # 只认「[编号] 开头 + 带年份/arXiv/Proc./pp.」这种书目签名，
    # 正文里引用 [12] 不会命中（不会出现在块首）。
    if re.match(r"^\[\d{1,3}\]\s*\S", t) and \
       (re.search(r"\b(?:19|20)\d{2}[a-z]?\b", t) or
        re.search(r"arXiv|Proc\.|pp\.|In [A-Z]|Press|Conference|Workshop", t)):
        return "ref"
    # 关键词行（Index Terms / Keywords）是摘要的一部分，读者要靠它检索，
    # 必须翻译；它常是单行、无句号，容易被后面的 small/short 判据吞掉。
    if re.match(r"^(Index\s+Terms|Key\s?words|KEYWORDS|关键词)\b", t, re.I) \
       and len(t) >= 12:
        return "body"
    # 公式：整块矢量搬，不翻译、不重绘（放在正文/短块判定之前）
    if _is_formula(b, base):
        return "formula"
    if re.match(r"^(Figure|Table|Algorithm)\s*\d+\s*[:.]", t, re.I):
        return "caption"
    # 整块表格数据：原样保留（机翻只会得到一行乱码、还会抹平行列）
    if _table_block(t):
        return "small"
    # 无框大表的单行数据：「7 Meneghello et.al. 2023 [136] 7 environments, 13 par-」
    # ——find_tables 认不出这种纯文字对齐的跨页大表（综述里 53 行），这些行
    # 会被当成章节标题或正文而翻译，等于把表格数据译成中文。只认「序号开头 +
    # [n] 引用 + 无成句标点 + 短」，不会误伤正文（正文不会以「数字+词」开头再挂引用号）。
    if re.match(r"^\d{1,2}\s+\S", t) and re.search(r"\[\s*\d{1,3}\s*\]", t) \
       and len(t) <= 170 and not re.search(r"[.;]\s+[A-Za-z]", t):
        return "small"
    # 表格里的硬件/链接行：「1Tx, 3Rx, 20MB, 5GHz https://…」——表格右半栏，
    # 与左半栏横向分离，行合并够不到它。正文里的 URL 要么长、要么以句号结尾。
    if len(t) <= 130 and not re.search(r"[.!?]\s*$", t) \
       and (re.search(r"https?://|www\.", t) or re.search(r"\b\d+\s*(?:Tx|Rx)\b", t)):
        return "small"
    # 章节标题：N. Title / N.N. Title / 纯标题词（Abstract/References…）
    if re.match(r"^\d+(\.\d+)*\.?\s+[A-Z]", t) or \
       t in ("Abstract", "References", "Conclusion", "Acknowledgments"):
        return "section"
    if sz >= base + 2.5 and len(t) < 170 and not t.endswith("."):
        return "title"
    # 短块若确实是自然语言句子，强制纳入可译集合（段段有译文）；
    # 图内标签、表头、公式碎片、坐标刻度仍按原文保留。
    sentence = _sentence_like(t)
    if sz < base * 0.85:
        return "body" if sentence else "small"
    if len(t) >= 28:
        return "body"
    return "body" if sentence else "short"


def _vector_figure_regions(page, blocks, base, exclude_rects):
    """矢量插图区：没有任何位图、只有路径 + 文字标签的图（TikZ/Visio 导出）。

    只认位图种子时，这类图会被拆成几十个文字块重新排版：综述第 3 页的
    taxonomy 图（69 条路径 / 22 个标签）因此散成一页孤立短句、后面留整页空白。

    不能按路径聚类（图被箭头和连线切成「一行一簇」），改成**以图内短标签
    聚类**、再要求该区域里确实有足够多的路径：标签是图的结构骨架，正文段落
    不会密集出现「短 + 无成句标点」的小块。
    """
    try:
        dr = [pymupdf.Rect(d["rect"]) for d in page.get_drawings()
              if d.get("rect")]
    except Exception:
        return []
    dr = [r for r in dr if r.width >= 4 and r.height >= 4
          and not any(r.intersects(e) for e in exclude_rects)]
    if len(dr) < 6:
        return []
    # 图内标签候选：短、无成句标点（正文必有 ". X" 这类句读）
    lab = [b for b in blocks
           if 2 <= len(b["text"].strip()) <= 120
           and not re.search(r"[.;:]\s+[A-Z][a-z]", b["text"])
           and not any(b["rect"].intersects(e) for e in exclude_rects)]
    if len(lab) < 3:
        return []
    rs = [pymupdf.Rect(b["rect"]) for b in lab]
    n = len(rs)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            a, b = rs[i], rs[j]
            ext = pymupdf.Rect(a.x0 - 25, a.y0 - 25, a.x1 + 25, a.y1 + 25)
            if ext.intersects(b):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(rs[i])
    out = []
    for gi in groups.values():
        if len(gi) < 3:
            continue
        g = gi[0]
        for r in gi[1:]:
            g |= r
        if g.width < 120 or g.height < 80:
            continue
        # 区内必须有足够的绘制路径（否则就是一段被切成小块的正文/列表）
        hits = sum(1 for r in dr if (r & g).get_area() >= 0.5 * r.get_area())
        if hits < 6:
            continue
        out.append(pymupdf.Rect(g.x0 - 4, g.y0 - 4, g.x1 + 4, g.y1 + 4) & page.rect)
    return out


def figure_regions(page, blocks, base, exclude_rects=None):
    """整块裁图（通用）：以 PDF 内真实图片块 bbox 为主骨架，图内小字作连接桥梁，
    按「矩形邻接」传递聚类成完整图区，整块矢量复制、不翻译、不拆碎。

    关键：图片块是版面里的确定信息，必须能独立成区（旧版只允许它「补齐」
    小字聚类出的区，遇到没有图内小字的纯拼图——如首页 17 个子图拼成的
    跨栏大图——就整块丢失）。横向容差小于双栏中缝，避免误并另一栏正文。
    """
    exclude_rects = exclude_rects or []
    # 1) 图片块：>=8pt 的作「种子」可独立成区；更小的多为位图化数学符号，
    #    只作为邻域并入候选，不单独驱动图区（否则会碎成一堆细条）。
    seeds, tiny = [], []
    for b in page.get_text("dict")["blocks"]:
        if b.get("type") != 1:
            continue
        r = pymupdf.Rect(b["bbox"])
        if any(r.intersects(e) for e in exclude_rects):
            continue
        if r.width < 8 or r.height < 8:
            tiny.append(r)
        else:
            seeds.append(r)
    # 1b) 矢量插图（无位图，只有路径 + 标签）也作种子
    seeds.extend(_vector_figure_regions(page, blocks, base, exclude_rects))
    # 2) 图内小字（< 0.85 基准字号）作为连接节点，不独立成区
    small = [b["rect"] for b in blocks if b["size"] < base * 0.85
             and not any(b["rect"].intersects(e) for e in exclude_rects)]
    nodes = [(r, True) for r in seeds] + [(r, False) for r in small]
    nodes.sort(key=lambda z: (z[0].y0, z[0].x0))
    groups = []                       # [merged_rect, has_seed]
    for r, is_seed in nodes:
        ext = pymupdf.Rect(r.x0 - 10, r.y0 - 26, r.x1 + 10, r.y1 + 26)
        hit = [g for g in groups if ext.intersects(g[0])]
        if hit:
            g = hit[0]
            for o in hit[1:]:
                g[0] |= o[0]
                g[1] = g[1] or o[1]
                groups.remove(o)
            g[0] |= r
            g[1] = g[1] or is_seed
        else:
            groups.append([pymupdf.Rect(r), is_seed])
    regs = []
    for r, has_seed in groups:
        if not has_seed:
            continue                 # 纯小字簇不是图
        regs.append(pymupdf.Rect(r.x0 - 4, r.y0 - 4, r.x1 + 4, r.y1 + 4) & page.rect)
    # 3) 位图化小符号并入邻域图区，保证不丢图内元素
    for j, r in enumerate(tiny):
        for i, g in enumerate(regs):
            ext = pymupdf.Rect(g.x0 - 10, g.y0 - 26, g.x1 + 10, g.y1 + 26)
            if ext.intersects(r):
                regs[i] = g | r      # 必须写回列表；循环变量 |= 不生效
                break
    # 4) 合并重叠图区，保证一幅图只裁一次
    merged = []
    for r in sorted(regs, key=lambda z: z.y0):
        if merged and r.intersects(merged[-1]):
            merged[-1] |= r
        else:
            merged.append(pymupdf.Rect(r))
    # 4b) 并排子图（如 Figure 2 的左右两张）合并成一整块：
    #     纵向重叠 >50% 且横向相邻即视为同一幅图的子图。
    #     不合并会把左右子图拆成上下两块、与各自子标题错位（实测）。
    #     单栏页的中缝不存在，容差可放宽；双栏页必须收紧，否则会把
    #     左右两栏的两幅不同插图误并成一块。
    mid = page.rect.width / 2.0
    def _dense(r):
        return len(r) >= 50
    left_n = sum(1 for b in blocks if _dense(b["text"]) and b["rect"].x1 <= mid + 10)
    right_n = sum(1 for b in blocks if _dense(b["text"]) and b["rect"].x0 >= mid - 10)
    gap_tol = 120 if (left_n < 2 or right_n < 2) else 40
    side = []
    for r in merged:
        hit = None
        for i, g in enumerate(side):
            ov = min(g.y1, r.y1) - max(g.y0, r.y0)
            gap = max(0.0, max(g.x0, r.x0) - min(g.x1, r.x1))
            if ov > 0.5 * min(g.height, r.height) and gap <= gap_tol:
                hit = i
                break
        if hit is None:
            side.append(pymupdf.Rect(r))
        else:
            side[hit] = side[hit] | r
    merged = side
    # 4c) 图顶子图标题（如 Figure 2 的「(left) Scaled Dot-Product Attention」）：
    #     这类标签是正常字号，不属于「图内小字」，紧贴图区上沿时会被裁掉半截
    #     （实测 Figure 2 只剩「t-Dot-Product Attention」）。把它们并入图区上边界。
    for i, r in enumerate(merged):
        ext = pymupdf.Rect(r)             # 纵向、横向都要扩：子图标题常比图框宽
        for b in blocks:
            br = b["rect"]
            if b["size"] < base * 0.9 or br.height > base * 2.6:
                continue                      # 只收单/双行的正常字号标签，不收正文段
            if len(b["text"]) > 80:
                continue
            if min(br.x1, r.x1) - max(br.x0, r.x0) < 0.6 * br.width:
                continue                      # 横向不覆盖本图，不是它的标题
            if r.y0 - 16 <= br.y1 <= r.y0 + 8:
                ext |= pymupdf.Rect(br.x0 - 2, br.y0 - 3, br.x1 + 2, br.y1)
        if ext != r:
            merged[i] = ext & page.rect
    # 5) 边界自检：图注作下边界锚点 + 正常字号正文不得被吞；收缩过猛则不收缩
    caps = [b["rect"] for b in blocks
            if re.match(r"^(Figure|Fig\.?)\s*\d+\s*[:.]", b["text"], re.I)]
    out = []
    for r in merged:
        t = _trim_body_intrusion(r, blocks, base)
        for cr in caps:
            if cr.x0 < t.x1 - 10 and cr.x1 > t.x0 + 10 and t.y0 < cr.y0 < t.y1:
                t = pymupdf.Rect(t.x0, t.y0, t.x1, cr.y0 - 2)
        if t.height < r.height * 0.25:
            t = r                   # 收缩成细条说明判错，保留原图区
        if t.width > 15 and t.height > 15:
            out.append(t)
    # 6) 兜底：收缩/聚类后仍漏掉的图片种子，就近并入图区（同栏小邻域），
    #    保证「原文每张图都在成品里」；不新造细条区，也不跨栏远距并图。
    for r in seeds:
        if any((r & g).get_area() / max(1, r.get_area()) >= 0.95 for g in out):
            continue
        best, bd = -1, 1e9
        for i, g in enumerate(out):
            d = max(0, g.x0 - r.x1, r.x0 - g.x1) + max(0, g.y0 - r.y1, r.y0 - g.y1)
            if d < bd:
                bd, best = d, i
        if best >= 0 and bd <= 36:
            out[best] = out[best] | r
    # 7) 图内小图标/碎块归并：短边很窄或面积很小的图区，紧邻另一图区就并进去。
    #    这类块多半是图内的图标、色块、箭头、人形标记（实测 Wi-Mesh 图里有个
    #    19×20 的人形图标被单独判成图区，验收按「细条图区」判 FAIL）。并进
    #    邻区既不丢图，也不会把一幅图裁成两半；距离 >18pt 的不动，避免把两幅
    #    真正独立的图粘在一起。
    changed = True
    while changed and len(out) > 1:
        changed = False
        for i, r in enumerate(out):
            if min(r.width, r.height) >= 16 and r.get_area() >= 600:
                continue
            best, bd = -1, 1e9
            for j, g in enumerate(out):
                if j == i:
                    continue
                d = max(0, g.x0 - r.x1, r.x0 - g.x1) + max(0, g.y0 - r.y1, r.y0 - g.y1)
                if d < bd:
                    bd, best = d, j
            if best >= 0 and bd <= 18:
                out[best] = out[best] | r
                out.pop(i)
                changed = True
                break
    return out


def _expand_to_rules(page, rect, blocks, base, self_b):
    """表格块补框线：无竖线的纯文字表 find_tables 认不出，文字 bbox 往往
    不含上下横线，整块复制后成品只剩文字、框线丢失（实测 Table 1）。
    这里把邻近且覆盖本块宽度的横线并入裁剪区；吞到别的正文/图注就放弃扩充。
    """
    out = pymupdf.Rect(rect)
    for d in page.get_drawings():
        r = pymupdf.Rect(d["rect"])
        if r.height <= 3 and r.width >= rect.width * 0.6:
            if min(r.x1, rect.x1) - max(r.x0, rect.x0) < 0.6 * rect.width:
                continue
            if rect.y0 - 30 <= r.y0 <= rect.y1 + 30:
                # 零高度线在 PyMuPDF 里算「空矩形」，并集会被忽略，
                # 必须先给它 1pt 厚度才真的能扩出去（实测过这一坑）。
                out |= pymupdf.Rect(r.x0, r.y0 - 0.5, r.x1, r.y1 + 0.5)
        elif r.width <= 3 and r.height >= rect.height * 0.6:
            if min(r.y1, rect.y1) - max(r.y0, rect.y0) < 0.6 * rect.height:
                continue
            if rect.x0 - 30 <= r.x0 <= rect.x1 + 30:
                out |= pymupdf.Rect(r.x0 - 0.5, r.y0, r.x1 + 0.5, r.y1)
    if out == rect:
        return rect
    for o in blocks:
        if o is self_b:
            continue
        if o["size"] >= base * 0.85 and \
           (o["rect"] & out).get_area() > 0.02 * max(1, o["rect"].get_area()):
            return rect                    # 会重复绘制别的文字 → 不扩充
    return out


def _trim_body_intrusion(rect, blocks, base):
    """把图区下边界收到第一个「正常字号」文字块顶部之前。

    图内标签普遍 < 0.9×基准字号，图注/正文 ≥ 基准字号——靠相对字号区分，
    不写死任何论文的数值。这样裁出来的图完整且不含图注/半截正文，
    图内小标签与子图全部保留。
    """
    floor = rect.y0 + rect.height * 0.5
    tops = [b["rect"].y0 for b in blocks
            if b["size"] >= base * 0.9
            and b["rect"].x0 < rect.x1 - 5 and b["rect"].x1 > rect.x0 + 5
            and floor < b["rect"].y0 < rect.y1]
    if tops:
        rect = pymupdf.Rect(rect.x0, rect.y0, rect.x1, min(tops) - 2)
    return rect


def order_items(items, page_w):
    """阅读顺序：单栏页按「行」排（同一排的并排块按 x），双栏页按「页顶通栏 → 左栏 → 右栏」。
    插图/表格矢量块用 sort_y（其后紧随的 caption 位置）参与排序。"""
    mid = page_w / 2.0
    n_cols, _ = detect_columns(items, page_w, 0)

    if n_cols == 1:
        # 单栏页不能套双栏的「通栏→左→右」分组：那会把作者网格、
        # 并排脚注这类同排块拆成互不相邻的三组（实测 8 位作者被打散）。
        # 按「行」聚类：纵向重叠 >50% 的块算同一行，行内按 x 从左到右。
        # 这样作者网格、跨栏摘要（左栏先、右栏后）都能按原文顺序读。
        rows = []                                  # [y0, y1, [items]]
        for it in sorted(items, key=lambda z: (z.get("sort_y", z["rect"].y0),
                                               z["rect"].x0)):
            r = it["rect"]
            y0 = it.get("sort_y", r.y0)
            merged = False
            for row in reversed(rows[-4:]):
                ov = min(row[1], r.y1) - max(row[0], y0)
                if ov > 0.5 * max(row[1] - row[0], max(1.0, r.height)) \
                   and row[0] - 2 <= y0:
                    row[2].append(it)
                    row[0] = min(row[0], y0)
                    row[1] = max(row[1], r.y1)
                    merged = True
                    break
            if not merged:
                rows.append([y0, r.y1, [it]])
        out = []
        for row in rows:
            out.extend(sorted(row[2], key=lambda z: z["rect"].x0))
        return out

    def key(it):
        r = it["rect"]
        y = it.get("sort_y", r.y0)
        if it.get("block") == "table":
            g = 2 if r.x0 >= mid else 0     # 表格跟随所在栏
        elif r.x0 < mid - 30 and r.x1 > mid + 30:
            g = -1
        elif r.x1 <= mid:
            g = 0
        else:
            g = 1
        return (g, round(y, 1))

    # 插图/文本块统一按几何判栏：跨栏大图与标题、图注同属 g=-1 组，
    # 组内按 y 排序，因此大图自然排在作者之后、图注之前（贴合原文位置）。
    return sorted(items, key=key)


def _table_like(t):
    """表格数据行/表头：数字或勾选符号密集，或含典型表格标记词。"""
    nums = len(re.findall(r"\d+\.?\d*", t))
    marks = len(re.findall(r"[✗✓†‡↓↑]", t))
    head = bool(re.search(r"MPJPE|PCK@|PA-MPJPE|Method|Strategy|Transformers?|"
                          r"Uniformity|TC-CL|Task Prompt|GCN", t, re.I))
    return (nums + marks >= 3) or (head and (nums >= 1 or marks >= 1)) or marks >= 2


def _text_table_regions(page, blocks, base):
    """无框线表格：靠「表格行特征 + 纵向成片」整块圈出来。

    find_tables() 只认有线条的表。综述里那张跨 4 页的数据集大表是纯文字对齐，
    逐行矢量复制后行列散开、表头还被机翻成中文。判据：含 [n] 引用 / URL /
    「1Tx 3Rx」的短行，且不以 [n] 开头（排除参考文献条目）、纵向连续成片、
    覆盖页高 25% 以上。区域上沿扩到 Table 图注下方，表头一起进表格区。
    """
    def is_row(b):
        t = b["text"]
        if len(t) > 300 or re.match(r"^\[\d{1,3}\]", t):
            return False
        # 正文段一律排除：有成句标点、数字 token 占比低。只靠「含 [n]」会把
        # 「approach [293], where the model is updated…」这类正文算成表格行，
        # 一旦成片就会把整页正文圈成表格、整段不翻译。
        if re.search(r"[.;]\s+[A-Z][a-z]", t):
            return False
        toks = t.split()
        if len(toks) < 4:
            return False
        num = sum(1 for x in toks if re.search(r"\d", x))
        if num / len(toks) < 0.25:
            return False
        return bool(re.search(r"\[\s*\d{1,3}\s*\]", t)
                    or re.search(r"https?://|www\.", t)
                    or re.search(r"\b\d+\s*(?:Tx|Rx)\b", t))
    rows = sorted((b for b in blocks if is_row(b)),
                  key=lambda z: (z["rect"].y0, z["rect"].x0))
    if len(rows) < 6:
        return []
    groups, cur = [], [rows[0]]
    for b in rows[1:]:
        if b["rect"].y0 - max(x["rect"].y1 for x in cur) <= 46:
            cur.append(b)
        else:
            groups.append(cur)
            cur = [b]
    groups.append(cur)
    out = []
    for g in groups:
        if len(g) < 4:
            continue
        r = pymupdf.Rect(g[0]["rect"])
        for b in g[1:]:
            r |= b["rect"]
        # 阈值取「5 行 / 40pt」而不是按页高比例：表格续页会被 URL 换行切成
        # 若干段（实测页 15 分成 3 段，各段 40~160pt），按页高会全部漏掉；
        # 而正文段落间距 90pt 以上、且数字占比不足，不会凑成 5 块一行。
        if r.height < 40:
            continue
        cap = None
        for b in blocks:
            if not re.match(r"^(Table|TABLE)\s*\d+\s*[:.]", b["text"], re.I):
                continue
            br = b["rect"]
            if -4 <= r.y0 - br.y1 <= 70 and \
               min(br.x1, r.x1) - max(br.x0, r.x0) >= 20:
                cap, r = b, pymupdf.Rect(r.x0, max(r.y0, br.y1 + 4), r.x1, r.y1)
                break
        # 跨页续表的碎片（URL 换行把一行切成多块）会散在表格上方。用 text 策略
        # 的整页框做参考：若行样已经覆盖该框的大半，说明整页都是表，直接把上沿
        # 抬到页内容顶端——但前提是这段空白里没有成句正文，免得把正文圈进表格。
        try:
            tt = page.find_tables(strategy="text").tables
        except Exception:
            tt = []
        if tt:
            tb = pymupdf.Rect(tt[0].bbox) & page.rect
            if r.height >= tb.height * 0.7:
                probe = pymupdf.Rect(tb.x0, tb.y0, tb.x1, max(tb.y0, r.y0 - 2))
                prose = any(
                    len(b["text"]) > 150
                    and re.search(r"[.;]\s+[A-Z][a-z]", b["text"])
                    and (b["rect"] & probe).get_area() > 0.5 * b["rect"].get_area()
                    for b in blocks)
                if not prose:
                    r = pymupdf.Rect(tb.x0, tb.y0, tb.x1, max(r.y1, tb.y1)) & page.rect
        r = pymupdf.Rect(r.x0 - 2, r.y0 - 2, r.x1 + 2, r.y1 + 2) & page.rect
        if r.height > 20:
            out.append((cap, r, [b for b in g if b is not cap]))
    # 同一张续表被 URL 换行切成几段（段间 40~60pt）：并成一块，否则段与段的
    # 空隙会按块间距重排，行距被拉大、行列错位。正文段落间距在 90pt 以上。
    out.sort(key=lambda z: z[1].y0)
    merged = []
    for cap, r, mem in out:
        if merged and r.y0 - merged[-1][1].y1 <= 80:
            prev = merged[-1]
            merged[-1] = (prev[0] or cap, prev[1] | r, prev[2] + mem)
        else:
            merged.append((cap, r, mem))
    # 表格下方的碎片（URL 换行把最后几行切得很碎，行特征追不干净）：只要该页
    # 已经判定是大表（占页高三成以上），且下方没有成句正文，就把下沿延到页内容底。
    fixed = []
    content_bottom = max((b["rect"].y1 for b in blocks
                          if _head_key(b["text"]) not in _RUNNING_HEAD_KEYS),
                         default=page.rect.y1)
    for cap, r, mem in merged:
        if r.height >= page.rect.height * 0.3:
            tail = pymupdf.Rect(r.x0, r.y1 + 2, r.x1, content_bottom)
            prose = any(
                len(b["text"]) > 150
                and re.search(r"[.;]\s+[A-Z][a-z]", b["text"])
                and (b["rect"] & tail).get_area() > 0.5 * b["rect"].get_area()
                for b in blocks)
            if not prose and tail.height > 6:
                r = pymupdf.Rect(r.x0, r.y0, r.x1,
                                 min(content_bottom + 2, page.rect.y1 - 50))
                mem = [b for b in blocks
                       if (b["rect"] & r).get_area() >= 0.5 * b["rect"].get_area()]
        fixed.append((cap, r, mem))
    return fixed


def table_regions(page, blocks, base):
    """识别表格区（通用，不针对某篇论文）。

    优先用 PyMuPDF 官方 find_tables() 得到精确表格 bbox（含表格线），
    再关联同栏最近的 Table N caption。这样表格只被矢量复制一次，
    不会跨栏误吞正文，也不会出现「表格文字重复 / 表格线丢失」。
    返回 [(caption块或None, 表格rect, rect内文本块)]。
    """
    mid = page.rect.width / 2.0
    rects = []
    try:
        found = page.find_tables()
        for t in found.tables:
            r = pymupdf.Rect(t.bbox)
            r = pymupdf.Rect(r.x0 - 2, r.y0 - 2, r.x1 + 2, r.y1 + 2) & page.rect
            if r.width > 20 and r.height > 6:
                rects.append(r)
    except Exception:
        pass
    if not rects:
        # 没有表格线时，先试「文本表格」：纯文字对齐的跨页大表（综述里 4 页）
        # 被逐行复制会行列散开、表头还被译成中文，必须整块矢量复制。
        return _text_table_regions(page, blocks, base)
    regions = []
    for r in rects:
        rcol = 0 if (r.x0 + r.x1) / 2 < mid else 1
        cap, best = None, 1e9
        for b in blocks:
            if not re.match(r"^(Table|TABLE)\s*\d+\s*[:.]", b["text"], re.I):
                continue
            br = b["rect"]
            if (0 if (br.x0 + br.x1) / 2 < mid else 1) != rcol:
                continue
            d = min(abs(br.y0 - r.y1), abs(r.y0 - br.y1))
            if d > 70 or min(br.x1, r.x1) - max(br.x0, r.x0) < 20:
                continue
            if d < best:
                cap, best = b, d
        # 图注/表注若被框进 bbox 里，必须切出去：否则整块矢量复制时
        # 图注左端会被裁掉（实测「Figure 5」被切成「ure 5」），
        # 而且图注拿不到自己的中文译文。切出去后它按独立 caption 块处理。
        for b in blocks:
            if not re.match(r"^(Figure|Table|Fig\.?|FIGURE|TABLE)\s*\d+\s*[:.]",
                            b["text"], re.I):
                continue
            br = b["rect"]
            if (br & r).get_area() < 0.5 * max(1, br.get_area()):
                continue
            if (br.y0 + br.y1) / 2 > (r.y0 + r.y1) / 2:
                r = pymupdf.Rect(r.x0, r.y0, r.x1, min(r.y1, br.y0 - 2))
            else:
                r = pymupdf.Rect(r.x0, max(r.y0, br.y1 + 2), r.x1, r.y1)
        if r.height <= 6:
            continue
        # 表格 rect 内的文本块并入矢量区，不再单独进正文流（避免复制两遍）
        members = []
        for b in blocks:
            br = b["rect"]
            ov = br & r
            if ov.is_empty or ov.get_area() / max(1, br.get_area()) < 0.5:
                continue
            if cap is not None and b is cap:
                continue
            members.append(b)
        regions.append((cap, r, members))
    return regions


# ------------------------------------------------------------ 页眉 / 页脚
# 跨页重复的 running head（「PREPRINT 3」「IEEE TRANSACTIONS… VOL.22」）单页看不出，
# 必须跨页比。命中后整条不进正文流，否则会像正文一样被搬进成品。
_RUNNING_HEAD_KEYS = set()


def _head_key(t):
    """去掉数字后的小写字母串：'PREPRINT 3' 与 'PREPRINT 7' 都归一成 'preprint'。"""
    return re.sub(r"[^A-Za-z]+", "", re.sub(r"\d+", "", t)).lower()


# 页眉页脚带：上 16% / 自 76% 往下。
# ACM 模板的「Manuscript submitted to ACM」落在页面 83% 处（双栏正文在它上面
# 结束），只认「贴顶 8.5% / 贴底 8%」会正好漏掉它——实测每处都独占一页，
# 还被译成「提交给ACM的手稿」。跨页同文的判据本身足够防误伤，位置可以放宽。
HEAD_BAND_TOP = 0.16
FOOT_BAND_FROM = 0.76


def scan_running_heads(doc):
    """扫描全文，返回跨页重复的页眉页脚键集合（同时写入模块全局）。

    判据：落在页眉页脚带 + 短文本（≤48 字）+ 不比正文大 +
    去掉数字后同文 + 至少在 30% 的页上出现（不足 3 页按 3 页）。
    这几条一起用，标题（长、大字号）、章节名（只出现在一页）都不会被误伤。
    """
    seen, height = {}, doc[0].rect.height if doc.page_count else 792.0
    for pno in range(doc.page_count):
        page = doc[pno]
        blocks = dict_blocks(page)
        base = body_size(blocks)
        for b in blocks:
            r = b["rect"]
            if not (r.y1 < height * HEAD_BAND_TOP or r.y0 > height * FOOT_BAND_FROM):
                continue
            t = b["text"].strip()
            if not t or len(t) > 110:
                continue
            if b["size"] > base * 1.05:
                continue
            k = _head_key(t)
            if k:
                seen.setdefault(k, set()).add(pno)
    thr = max(3, int(round(doc.page_count * 0.3)))
    keys = {k for k, pages in seen.items() if len(pages) >= thr}
    _RUNNING_HEAD_KEYS.clear()
    _RUNNING_HEAD_KEYS.update(keys)
    return keys


def extract(page, pno):
    blocks = dict_blocks(page)
    base = body_size(blocks)
    tabs = table_regions(page, blocks, base)
    # 插图区排除表格区，避免同一区域被当成图又当成表
    tab_rects = [r for _, r, _ in tabs]
    figs = figure_regions(page, blocks, base, exclude_rects=tab_rects)
    # 图区若把跨页重复的页眉（「PREPRINT 3」、右上角页码）圈了进去，整块矢量复制
    # 会把它一起搬进成品。把图区上沿抬到页眉文字下方——只抬这说明是页眉的那一行，
    # 不按固定比例切，免得切掉真正贴页顶的插图。
    hb = [b["rect"].y1 for b in blocks
          if _head_key(b["text"]) in _RUNNING_HEAD_KEYS
          and b["rect"].y1 < page.rect.height * HEAD_BAND_TOP]
    if hb:
        cut = max(hb) + 2
        figs = [pymupdf.Rect(r.x0, max(r.y0, cut), r.x1, r.y1) if r.y0 < cut else r
                for r in figs]
    fig_rects = [r for r in figs]
    # 表格区内的数据块不再单独进正文流（caption 除外）
    tab_members = set()
    for cap, r, members in tabs:
        tab_members.update(id(m) for m in members)

    items = []
    for b in blocks:
        r = b["rect"]
        # 跨页重复的页眉页脚（running head，如预印本每页的「PREPRINT 3」）
        if _RUNNING_HEAD_KEYS and len(b["text"].strip()) <= 110 and \
           (r.y1 < page.rect.height * HEAD_BAND_TOP
            or r.y0 > page.rect.height * FOOT_BAND_FROM) and \
           _head_key(b["text"]) in _RUNNING_HEAD_KEYS:
            continue
        # 页眉页脚：纯页码数字（贴页顶/页底）不进正文流，否则会在成品里
        # 飘到正文中间（实测「3」出现在段落之间）。
        if re.fullmatch(r"[ivxlcdmIVXLCDM]{1,6}|\d{1,4}", b["text"].strip()) and \
           (r.y0 > page.rect.height * 0.9 or r.y1 < page.rect.height * 0.08):
            continue
        # 侧边竖排水印（如 arXiv 时间戳）：不翻译，但整块原样搬回去。
        # 旧版在这里直接 continue 丢掉，成品就出现「原文有、成品没有」——
        # GenHPE 首页左侧的 arXiv:2503.09537v1 整条消失，用户对照原文一眼就看见。
        if r.width < 42 and r.height > 180 and r.height / max(1, r.width) > 4:
            items.append({"kind": "meta", "rect": r, "text": b["text"],
                          "lines": b.get("lines"), "pno": pno, "overlay": True})
            continue
        # 落在插图区内的文字一律并入图片，不翻译；
        # 判据是「本块有一半以上在图区内」——旧版按「块面积远小于图区」判，
        # 只擦到图区上沿 2pt 的子图标题（Figure 2 的 (left)/(right)）会被误吞。
        if any((r & f).get_area() >= r.get_area() * 0.5 for f in fig_rects):
            continue
        # 表格数据块并入表格矢量区，不翻译
        if id(b) in tab_members:
            continue
        kind = classify(b, base)
        if kind == "small" and _table_like(b["text"]):
            r = _expand_to_rules(page, r, blocks, base, b)
        # caption 若已被表格区覆盖，仍作为 caption 保留（给译文），但原文由表格区矢量复制
        items.append({"kind": kind, "rect": r, "text": b["text"],
                      "lines": b.get("lines")})
    for r in figs:
        items.append({"kind": "figure", "rect": r, "text": "", "pno": pno,
                      "block": "figure", "sort_y": r.y0})
    # 表格区：精确 bbox 整块矢量复制（含表格线），不翻译；
    # caption 不在表格 bbox 内，由单独的 caption 块给译文，不会重复画
    for cap, r, members in tabs:
        if r.height > 6:
            items.append({"kind": "figure", "rect": r, "text": "", "pno": pno,
                          "block": "table", "sort_y": r.y0})
    for it in items:
        it.setdefault("pno", pno)
        it.setdefault("base", base)
    # 行内公式会把末行的 bbox 撑进下一段的首行：矢量复制按 bbox 裁切时，就会把
    # 下一段的字头（半截字母）一起裁进来，成品里出现「半行鬼影」。所以块的底边
    # 只认「末行基线 + 0.3 字高」这个可视底，再按下一块的上沿收 0.6pt。
    #
    # 两条护栏（缺一条就出事故）：
    #  ① 候选上沿必须和本块有横向交集——只按 y 取「落在本块范围内的最小上沿」，
    #     同页另一栏的图注会被当成下一段，把本段拦腰截断。实测 ICCV 第 3 页：
    #     左栏 14 行段落被右栏「Figure 3.」图注（y=374.4）截到 373.8，11 行内容
    #     整块消失，只剩第 8 行上半截，译文灰框正好压在那半行上。
    #  ② 候选上沿必须落在本块末行基线之下——下一段的首字顶必然在它下面；
    #     落在基线之上的上沿属于块内部的图/公式，不能当本段的底。
    # 例外：末行里有大型公式字形（分式、大括号、Σ 下限）时，墨迹真的会超出
    # 「基线 + 0.3 字高」，这一行按行框走，否则括号底会被裁掉几个点。
    # 末行的行框就是它自己的墨迹底：rawdict 是按行分组的，行内公式（分式、
    # 大括号、Σ 下限）的超深墨迹也属于这一行，按「基线 + 0.3 字高」砍会把
    # 括号底切掉几个点（实测 ICCV 有 3 处、AdaPose 1 处被砍 5~21pt）。
    # 「半行鬼影」不靠砍墨迹解决，靠下面按下一块上沿收边解决。
    def _vis_bottom(lines):
        return lines[-1]["r"].y1

    # 只拿「散文类」块互相收边：公式/图区/表格的框本来就和正文行叠着，
    # 拿它们当下一段上沿会把正文本行以下 6~22pt 的墨迹一并砍掉
    # （实测 ICCV 有 3 处公式块、AdaPose 1 处公式行被砍）。
    prose_kinds = ("body", "caption", "section", "title", "ref")
    tops = [(round(x["rect"].y0, 1), x["rect"].x0, x["rect"].x1) for x in items
            if x["kind"] in prose_kinds]
    for it in items:
        lines = it.get("lines")
        if not lines or it["kind"] not in prose_kinds:
            continue
        r = it["rect"]
        last = lines[-1]
        vis = min(r.y1, _vis_bottom(lines))
        base_y = last["b"] if last.get("b") else last["r"].y0
        cut = vis
        near = [t for t, xa, xb in tops
                if base_y <= t <= r.y1 + 4.0
                and min(xb, r.x1) - max(xa, r.x0) > 12]
        if near:
            cut = min(min(near) - 0.6, vis)
        if cut < r.y1:
            r.y1 = cut
            lines[-1]["r"].y1 = min(lines[-1]["r"].y1, cut)
        # 底边还要盖住本块**更深的行**。大括号/矩阵括号的字形框比行框深得多
        # （CMEX10 可伸缩括号：10pt 字号却给出 37pt 高的行框），而行是按 y0 排的，
        # 括号碎片的 y0 比正文行小 → 排在前面 → 底边只认「末行行框」就把括号的
        # 下半截裁掉了（ArrayTrack 第 4 页实测底边低 14pt，成品上大括号缺一截）。
        # 放宽到本块自己的最深行，但不许越过下一段上沿——那正是要防的「半行鬼影」。
        deep = max(pymupdf.Rect(l["r"]).y1 for l in lines)
        if deep > r.y1:
            ceil = (min(near) - 0.6) if near else deep
            r.y1 = min(deep, max(ceil, r.y1))
    items = merge_formula_fragments(items, base)
    items = merge_broken_lines(items, base)
    items = split_mixed_rows(items, base)
    items = order_items(items, page.rect.width)
    _grow_formula_clips(items)
    assign_gaps(items, page.rect.width, base)
    return items, base


# 合并时遇到这些开头的块就当新段起点，不往前并
_NEW_BLOCK_HEADS = re.compile(
    r"^(CCS\s*Concepts|Additional\s+Key\s+Words|Index\s+Terms|Keywords?|"
    r"Categories\s+and\s+Subject|General\s+Terms|ACM\s+Reference\s+Format|"
    r"Abstract|References|Acknowledg|(?:Figure|Table|Fig\.?)\s*\d+)", re.I)

# 只合并这些类别的块（图/表/公式各走自己的合并逻辑）
_MERGE_OK_KINDS = {"body", "section", "title", "short", "ref"}


def _absorb_lines(p, it):
    """合并块时同步接上逐行信息（拼回整段后仍要能按句边界切）。"""
    a, b = p.get("lines"), it.get("lines")
    if not a or not b:
        p["lines"] = None
        return
    p["lines"] = a + b


def split_mixed_rows(items, base):
    """块里混进页眉/页码时把那一行拆出来。

    PyMuPDF 常把「靠右的页眉/页码」和「靠左的正文首行」抽进同一个 block
    （实测 Wi-Mesh 第 12 页：`Wang et al.` 与正文行被并成 rect(201,60,558,80)）。
    这种块横跨页中线，会被判成通栏块，要求「整页从页首起」——结果一整页
    右栏全空（成品 p12 右栏 721pt 空白）。

    判据是纯几何的：某一行与其余行横向重叠 < 25%，且这行不长（≤70 字），
    就把它独立出去（标 meta：页眉/页码本来不该翻译，也不该撑宽整块）。
    """
    out = []
    for it in items:
        lines = it.get("lines")
        if not lines or len(lines) < 2 or it["kind"] not in (
                "body", "short", "section", "title", "caption", "ref"):
            out.append(it)
            continue
        changed = True
        while changed and len(it.get("lines") or []) >= 2:
            changed = False
            ls = it["lines"]
            for pos in (0, -1):
                l = ls[pos]
                rest = None
                for k, o in enumerate(ls):
                    if k == (0 if pos == 0 else len(ls) - 1):
                        continue
                    rest = pymupdf.Rect(o["r"]) if rest is None else rest | o["r"]
                if rest is None:
                    continue
                ov = max(0.0, min(l["r"].x1, rest.x1) - max(l["r"].x0, rest.x0))
                if ov >= 0.25 * min(l["r"].width, rest.width) or len(l["t"]) > 70:
                    continue
                frag = dict(it)
                frag["lines"] = [l]
                frag["kind"] = "meta"          # 页眉/页码：不译
                frag["text"] = l["t"]
                frag["rect"] = pymupdf.Rect(l["r"])
                frag.pop("_nl", None)
                keep = [o for k, o in enumerate(ls)
                        if k != (0 if pos == 0 else len(ls) - 1)]
                it["lines"] = keep
                r = pymupdf.Rect(keep[0]["r"])
                for o in keep[1:]:
                    r |= o["r"]
                it["rect"] = r
                it["text"] = " ".join(o["t"] for o in keep).strip()
                out.append(frag)
                changed = True
        out.append(it)
    return out


def merge_broken_lines(items, base):
    """把被 PDF 拆成逐行的同一段落并回一整块。

    ACM/LaTeX 模板常把一段话的每一行输出成独立 block（行距、字距抖动让
    PyMuPDF 不再合并成段落）。直接排版的结果是：一段摘要被切成 12 块，每块
    各挂一条译文，读者看到一屏碎片；参考文献条目也被切碎，其中几行被判成
    正文而翻译（人名、期刊名被机翻，正是要避免的）。

    只合并「细块（单/双行）+ 纵向紧邻 + 横向对齐 + 非段落缩进 + 非新段标记」，
    上限 12 行——再多就另起一块，保证一段译文仍塞得下一栏。
    """
    out = []
    for it in items:
        # 表格一行的左右两半：左半「序号 方法 [n] 环境数」+ 右半「1Tx, 1Rx, 20MB, URL」
        # 横向不重叠，但同一条 y 带上紧邻。不合成一行的话右半会被当成正文翻译
        # （实测成品里出现「1发射，1接收，20MB」夹在表格中间）。
        # 只在上一块已经是表格数据时才并，避免把双栏正文的左右两段并起来。
        if out and out[-1].get("pno") == it.get("pno") \
           and (out[-1]["kind"] == "small"
                or (out[-1]["kind"] == "short"
                    and re.search(r"\[\s*\d{1,3}\s*\]", out[-1]["text"]))) \
           and len(out[-1]["text"]) <= 900 \
           and len(it["text"]) <= 170 \
           and not re.search(r"[.;]\s+[A-Z][a-z]", it["text"]):
            p = out[-1]
            pr, r = p["rect"], it["rect"]
            yov = min(pr.y1, r.y1) - max(pr.y0, r.y0)
            xgap = max(0.0, max(pr.x0, r.x0) - min(pr.x1, r.x1))
            if yov > 0.5 * min(pr.height, r.height) and xgap <= 30:
                p["rect"] = pr | r
                p["text"] = (p["text"] + " " + it["text"]).strip()
                _absorb_lines(p, it)
                continue
        # 表格数据行的续行（「ticipants, 5 actions」）紧跟在上一行表格数据下面 ——
        # 并进去继续不翻译，否则半行被译成中文、夹在表格中间。
        if out and out[-1]["kind"] in ("small", "short") \
           and out[-1].get("pno") == it.get("pno") \
           and it["kind"] in ("body", "short", "section") \
           and len(it["text"]) <= 170 \
           and not re.search(r"[.;]\s+[A-Z][a-z]", it["text"]):
            p = out[-1]
            pr, r = p["rect"], it["rect"]
            ov = min(pr.x1, r.x1) - max(pr.x0, r.x0)
            gap = r.y0 - pr.y1
            if -1.0 <= gap <= base * 0.85 and ov >= 0.35 * min(pr.width, r.width):
                p["rect"] = pr | r
                p["text"] = (p["text"] + " " + it["text"]).strip()
                _absorb_lines(p, it)
                continue
        if out and it["kind"] in (_MERGE_OK_KINDS | {"small"}) \
           and out[-1]["kind"] in _MERGE_OK_KINDS \
           and out[-1].get("pno") == it.get("pno"):
            p = out[-1]
            pr, r = p["rect"], it["rect"]
            ov = min(pr.x1, r.x1) - max(pr.x0, r.x0)
            gap = r.y0 - pr.y1
            if (not (p.get("_thin") and p["kind"] == "section"
                     and it["kind"] == "section")
                    and p.get("_thin") and r.height <= base * 1.9
                    and -1.0 <= gap <= base * 0.85
                    and ov >= 0.6 * min(pr.width, r.width)
                    and r.x0 - pr.x0 < 4.0            # 段落首行缩进 = 新段
                    and p.get("_nl", 1) < 12
                    and not _NEW_BLOCK_HEADS.match(it["text"])):
                p["rect"] = pr | r
                p["text"] = (p["text"] + " " + it["text"]).strip()
                _absorb_lines(p, it)
                p["_nl"] = p.get("_nl", 1) + 1
                if it["kind"] == "body":
                    p["kind"] = "body"
                continue
        it = dict(it)
        it["_thin"] = it["rect"].height <= base * 1.9
        it["_nl"] = 1
        out.append(it)
    # 合并后的参考文献条目：整块以 [n] 开头 + 带年份/出版信息 → 原样保留
    for it in out:
        t = it["text"]
        if re.match(r"^\[\d{1,3}\]\s*\S", t) and (
                re.search(r"\b(?:19|20)\d{2}[a-z]?\b", t)
                or re.search(r"arXiv|Proc\.|pp\.|Press|Conference|"
                             r"Workshop|Journal|Trans\.", t)):
            it["kind"] = "ref"
    # 由多行拼起来的表格行（「Action recognition 1 XRF55 [198] 4 env., 39 part., …」
    # 这类类别行不以序号开头，靠序号规则认不出）——带引用号 + 数字占比高 → 不翻译。
    # 不能用「无成句标点」判：表格里常夹 et al. / e.g.，会命中 ". X" 模式被放过。
    for it in out:
        t = it["text"]
        if it.get("_nl", 1) >= 2 and len(t) <= 900 \
           and re.search(r"\[\s*\d{1,3}\s*\]", t):
            toks = t.split()
            num = 0
            for x in toks:
                core = x.strip("()[]{}.,;:|/")
                if re.fullmatch(r"[A-Za-z]{2,}", core):
                    continue          # 纯英文词不算数字，否则正文全被误判
                if re.search(r"\d", x) or len(x) <= 6:
                    num += 1
            if len(toks) >= 25 and num / len(toks) > 0.45:
                it["kind"] = "small"
    return out


def _ink_bounds(page, r, near=6.0, pad=1.5, cap=20.0):
    """把图区的裁切框外扩到真实墨迹边界——只并图形路径与图像块，绝不并文字。

    PDF 里的图像块 bbox 常常比可见图形小：阴影、伸出的坐标轴、透明边、
    矢量路径都在 bbox 之外。按 bbox 裁出来就是「图被切短」。这里把邻近的
    图形/图像并进来，但守两条底线：外扩最多 20pt（否则页面级大框会把图区
    拉到整页宽），扩展区一旦碰到文字（图注/正文）就退回原框。
    """
    out = pymupdf.Rect(r)
    zone = pymupdf.Rect(r.x0 - near, r.y0 - near, r.x1 + near, r.y1 + near)
    page_area = page.rect.get_area()
    cands = []
    try:
        cands += [pymupdf.Rect(d["rect"]) for d in page.get_drawings()]
    except Exception:
        pass
    try:
        cands += [pymupdf.Rect(i["bbox"]) for i in page.get_image_info()]
    except Exception:
        pass
    for c in cands:
        # 整页白底/水印大框不能并进来，否则一个图区会吞掉整页
        if c.is_empty or c.get_area() > page_area * 0.6:
            continue
        if zone.intersects(c):
            out |= c
    # 外扩设上限：页面级的宽框（色条、栏框）可能包含整个图区，不设限会拉到整页
    out = pymupdf.Rect(max(r.x0 - cap, out.x0), max(r.y0 - cap, out.y0),
                       min(r.x1 + cap, out.x1), min(r.y1 + cap, out.y1))
    ink = pymupdf.Rect(out.x0 - pad, out.y0 - pad,
                       out.x1 + pad, out.y1 + pad) & page.rect
    base_box = pymupdf.Rect(r.x0 - pad, r.y0 - pad,
                            r.x1 + pad, r.y1 + pad) & page.rect
    for b in page.get_text("dict")["blocks"]:
        if b.get("type") != 0:
            continue
        tr = pymupdf.Rect(b["bbox"])
        if tr.intersects(r):
            continue                # 图区内部的标签本来就该一起裁走
        inter = tr & ink
        if not inter.is_empty and inter.get_area() >= 0.05 * max(1.0, tr.get_area()):
            return base_box          # 扩展会带进文字：退回原框，宁可少留白
    return ink


def dedup_nested(items):
    """公式/碎片块整块落在另一个「会被整块搬运」的块内 → 丢弃。

    为什么会有这种块：行间公式、行内符号在 PyMuPDF 里既被并进正文块，
    又单独成一个 formula 碎片块。正文块矢量搬运时已经把它带上了，
    碎片块再画一次，同一个符号就出现两遍（成品里表现为私用区字符多 1 个、
    公式旁多半个括号）。判据只认「整块被包含」，不碰相邻或只是部分重叠的。
    """
    hosts = [(it.get("pno"), it["rect"], i) for i, it in enumerate(items)
             if it.get("text", "").strip() and it["kind"] != "figure"]
    out, drop = [], 0
    for i, it in enumerate(items):
        if it["kind"] in ("formula", "small", "short"):
            a = it["rect"].get_area()
            if a > 1.0:
                for pno, r, j in hosts:
                    if j == i or pno != it.get("pno"):
                        continue
                    if r.get_area() <= a * 1.05:
                        continue
                    if (r & it["rect"]).get_area() >= 0.85 * a:
                        drop += 1
                        break
                else:
                    out.append(it)
                continue
        out.append(it)
    if drop:
        print(f"  嵌套去重：丢弃 {drop} 个已被宿主块包含的公式/碎片块", flush=True)
    return out


def split_wide_rows(items, pw):
    """整页宽的标题/作者/单位行块改成逐行搬，每行只裁字形框。

    这类块的行框天生交叠 5~7pt（字体 ascender/descender 的交叠），整块按矩形
    搬运会把邻行的笔画一起带走一份，成品里同一行出现两遍（PerceptAlign 首页
    作者行、单位行就都是这样重影的）。逐行搬 + 字形框之后，每行只带自己的墨迹。
    """
    fixed = 0
    for it in items:
        if it["kind"] not in ("meta", "title", "section"):
            continue
        lines = it.get("lines") or []
        if not lines or it["rect"].width < 0.55 * pw:
            continue
        rows = [pymupdf.Rect(l.get("tg") or l["r"]) for l in lines]
        if len(rows) == 1:
            it["clip"] = rows[0]
        else:
            it["_rows"] = rows
        fixed += 1
    if fixed:
        print(f"  宽块逐行：{fixed} 个标题/作者/单位行按字形框搬运", flush=True)
    return items


def tighten_row_overlap(items):
    """整页宽的标题/作者/单位行常常彼此纵向交叠几 pt，成品里同一行出现两道重影。

    整块矢量搬运是按矩形搬的（show_pdf_page 把 clip 里所有墨迹原样带走），
    两块的行框只要交叠 5~7pt（字体 ascender/descender 本来就会交叠），
    邻行的墨迹就被带进第二块里搬一遍。这里只在「横向几乎整页宽、彼此纵向
    交叠」的短块之间，按交叠区中线收边——中线永远落在两行文字墨迹之间的
    空白上，所以收边不会切掉任何一行文字。
    """
    metas = [it for it in items
             if it.get("lines") and len(it["lines"]) <= 4
             and it["rect"].width >= 360]
    fixed = 0
    for a in range(len(metas)):
        for b in range(a + 1, len(metas)):
            A, B = metas[a], metas[b]
            if A.get("pno") != B.get("pno"):
                continue
            ra, rb = pymupdf.Rect(A["rect"]), pymupdf.Rect(B["rect"])
            xov = min(ra.x1, rb.x1) - max(ra.x0, rb.x0)
            if xov < 0.8 * min(ra.width, rb.width):
                continue
            ov = min(ra.y1, rb.y1) - max(ra.y0, rb.y0)
            if ov <= 1.0:
                continue
            mid = (max(ra.y0, rb.y0) + min(ra.y1, rb.y1)) / 2.0
            if ra.y0 < mid:
                ra.y1 = min(ra.y1, mid)
                rb.y0 = max(rb.y0, mid)
            else:
                rb.y1 = min(rb.y1, mid)
                ra.y0 = max(ra.y0, mid)
            for it, r in ((A, ra), (B, rb)):
                if r.height > 4:
                    it["rect"] = r
                    it["clip"] = pymupdf.Rect(r)
            fixed += 1
    if fixed:
        print(f"  块间收边：标题/作者/单位行消除 {fixed} 处交叠", flush=True)
    return items


_NUM_BLOCK_RE = re.compile(r"\d+(?:\.\d+)*")
_HEAD_START_RE = re.compile(r"[A-Z\u4e00-\u9fff]")


def _is_num_block(it):
    """块文本是不是一个纯编号（章节号 "3.5"）。"""
    return bool(_NUM_BLOCK_RE.fullmatch((it.get("text") or "").strip()))


def _is_title_block(it):
    """按文本形态认标题，不看 kind。

    AI 分类每次判定会抖：同一块这次判 section、下次判 meta，靠 kind 做的
    判断迟早翻车（Attention 那篇的 "Positional Encoding" 就被判成过 meta，
    结果章节号没被并进来，成品上标题前面的编号整个消失）。
    判据：不是纯编号、长度不大、首字母大写或汉字、不以句号/冒号收尾。
    """
    t = (it.get("text") or "").strip()
    if not t or _is_num_block(it):
        return False
    if len(t) > 90 or t.endswith((".", "。", ":", "：")):
        return False
    return bool(_HEAD_START_RE.match(t[0]))


def merge_inline_headings(items):
    """把同一行的「章节号 + 标题」并成一块，并去掉同一位置重复的编号块。

    PDF 里 "3.5    Positional Encoding" 常被解析成两块：编号一块、标题一块。
    后果有两个：

      1) 标题块的 rect 横跨编号所在的位置，矢量复制时把编号也复制一遍，
         成品上同一行出现两个 "3.5"；
      2) 编号和标题各自落位，「标题不许孤行」的保护只作用在标题上，
         编号留在页底、标题的正文全跑到下一页 → 孤行标题（Attention 那篇
         单栏基线就栽在这里）。

    合并成一块后：编号只进几何、不进文本（译文仍然只译标题，缓存不用重灌），
    编号只印一次，标题连同下文一起翻页。
    编号与标题不在同一行的（ACM 那种编号单独占一行）不合并，版式原样。
    """
    # 注意：这里**不能**丢弃「看起来重复」的编号块。编号块是被
    # split_mixed_rows 从标题里拆出来的（同一行左右分开的两块），丢一份
    # 就等于丢掉成品里唯一那份可见的章节号——Attention 那篇的 "3.4"/"3.5"
    # 就是这样消失的。重复的编号让它们各自矢量复制即可，叠在同一个位置，
    # 肉眼看不出差别。

    # 同一行的「编号 + 标题」并成一块（编号只进几何，不进文本）。
    #    两种队列顺序都要认：
    #      编号在前（Attention："3.5" + "Positional Encoding"）
    #      标题在前（ACM 模板："DISCUSSION AND CONCLUSIONS" + "8"，
    #                标题块的 rect 横跨编号位置，所以编号在队列里排在后面）
    merged = []          # [(原索引, 块)]
    consumed = set()     # 被并掉的原索引
    i = 0
    while i < len(items):
        it = items[i]
        nxt = items[i + 1] if i + 1 < len(items) else None
        num = head = None
        if nxt is not None and it.get("rect") is not None \
           and nxt.get("rect") is not None \
           and abs(it["rect"].y0 - nxt["rect"].y0) <= 2.5:
            if _is_num_block(it) and _is_title_block(nxt):
                num, head = it, nxt
            elif _is_num_block(nxt) and _is_title_block(it):
                num, head = nxt, it
        if num is None:
            merged.append((i, it))
            i += 1
            continue
        m = dict(head)
        m["rect"] = pymupdf.Rect(num["rect"]) | pymupdf.Rect(head["rect"])
        m["lines"] = list(head.get("lines") or [])
        # 裁切框必须跟着并：只带标题的裁切框会把编号排除在复制范围外，
        # 成品上章节号直接消失——这是内容丢失，不是排版问题。
        # geom() 里 clip 是权威尺寸，复制范围也用它，所以这里必须给并集。
        hc, nc = head.get("clip"), num.get("clip")
        if hc is not None and nc is not None:
            m["clip"] = pymupdf.Rect(hc) | pymupdf.Rect(nc)
        elif hc is not None:
            m["clip"] = pymupdf.Rect(hc) | pymupdf.Rect(num["rect"])
        elif nc is not None:
            m["clip"] = pymupdf.Rect(nc) | pymupdf.Rect(head["rect"])
        else:
            m["clip"] = pymupdf.Rect(m["rect"])
        m["_num_ref"] = ((num.get("text") or "").strip(),
                         pymupdf.Rect(num["rect"]))
        merged.append((i, m))
        consumed.add(i)
        consumed.add(i + 1)
        i += 2

    # 同一个编号被拆成两块时（split_mixed_rows 会这么干），把另一份也并进来：
    # 留着不动它就多占一行版面，页底空白和孤行标题都会跟着变差。
    # 是「并进来」不是「丢掉」——丢掉就等于丢了成品里唯一那份可见的编号。
    drop = set()
    for jdx, (oi, m) in enumerate(merged):
        ref = m.get("_num_ref")
        if not ref:
            continue
        ntext, nrect = ref
        for kdx, (ki, o) in enumerate(merged):
            if kdx == jdx or ki in consumed:
                continue
            if (o.get("text") or "").strip() != ntext:
                continue
            orr = o.get("rect")
            if orr is None:
                continue
            inter = pymupdf.Rect(orr) & pymupdf.Rect(nrect)
            small = min(pymupdf.Rect(orr).get_area(), nrect.get_area())
            if not inter.is_empty and inter.get_area() >= 0.9 * max(1.0, small):
                drop.add(kdx)
    out = []
    for jdx, (oi, m) in enumerate(merged):
        if jdx in drop:
            continue
        m.pop("_num_ref", None)
        out.append(m)
    return out


def avoid_formula_overlap(items):
    """正文块的搬运框若被公式块压住一截，就把那一截交还公式块。

    原文排版常把「公式编号 + 紧跟的说明文字」并进正文块的第一行，正文块的 bbox
    于是往上伸进公式区域。公式块已经整块搬一次，正文块再把它那一截带一次，
    成品里公式就出现两遍（实测公式 (14) 被画两次，下面还堆一坨 pρ / 括号碎片）。
    处理分两步：
      ① 正文块里「与公式重叠、且本身只是编号/符号（没有成词英文）」的行，
         从正文块摘掉，把这行墨迹并进公式块（编号才不会丢）；
      ② 剩下与公式重叠的边，直接避让开。
    """
    f_items = [it for it in items if it["kind"] == "formula"]
    out, trimmed, taken = [], 0, 0
    for it in items:
        if it["kind"] in ("formula", "figure", "small") or not it.get("text", "").strip():
            out.append(it)
            continue
        r = pymupdf.Rect(it["rect"])
        dead = False
        cut = []
        for fi in f_items:
            if fi.get("pno") != it.get("pno"):
                continue
            pr = fi["rect"]
            inter = pr & r
            if inter.is_empty or inter.get_area() <= 0:
                continue
            if min(pr.x1, r.x1) - max(pr.x0, r.x0) < 0.5 * min(r.width, pr.width):
                continue
            if inter.height >= r.height * 0.92:
                dead = True
                break
            # ① 编号行交还公式块
            for l in list(it.get("lines") or []):
                lr = pymupdf.Rect(l["r"])
                la = max(1.0, lr.get_area())
                if (lr & pr).get_area() >= 0.35 * la and \
                   len(re.findall(r"[A-Za-z]{2,}", l["t"])) <= 1:
                    it["lines"].remove(l)
                    fi["rect"] = pymupdf.Rect(fi["rect"]) | lr
                    taken += 1
            pr = fi["rect"]
            if pr.y1 > r.y0 + 1 and pr.y1 < r.y1 - 3:
                r.y0 = pr.y1 + 0.5
                cut.append(pr)
                trimmed += 1
            elif pr.y0 < r.y1 - 1 and pr.y0 > r.y0 + 3:
                r.y1 = pr.y0 - 0.5
                cut.append(pr)
                trimmed += 1
        if dead:
            continue
        # 摘掉编号行后，上沿跟着剩下的第一行走
        if it.get("lines"):
            ys = [l["r"].y0 for l in it["lines"]]
            if ys:
                r.y0 = max(r.y0, min(ys) - 1)
            keep = []
            for l in it["lines"]:
                lr = pymupdf.Rect(l["r"])
                a = max(1.0, lr.get_area())
                if any((lr & pr).get_area() >= 0.9 * a for pr in cut):
                    continue
                keep.append(l)
            it["lines"] = keep
        # rect 必须盖住自己的每一行：矢量复制按 rect 裁，底边切进行里
        # 就会把那行的下标、大括号、希腊字母的下半截啃掉——内容直接丢失。
        # 公式避让把底边截到公式上沿之下时最容易踩到（3DGS 实测有一行的
        # 底边比 rect 低 6.1pt）。这里重新兜住行顶行底，宁可让公式墨迹
        # 多画一次，也不能少一行字。
        if it.get("lines"):
            y1 = max(pymupdf.Rect(l["r"]).y1 for l in it["lines"])
            if r.y1 < y1:
                r.y1 = y1
            y0 = min(pymupdf.Rect(l["r"]).y0 for l in it["lines"])
            if r.y0 > y0:
                r.y0 = y0
        if r.height < 6:
            continue
        it["rect"] = r
        out.append(it)
    if trimmed or taken:
        print(f"  公式避让：修正 {trimmed} 条边、把 {taken} 行编号交还公式块", flush=True)
    return out
    if trimmed:
        print(f"  公式避让：修正 {trimmed} 个正文块与公式重叠的搬运边", flush=True)
    return out


def merge_formula_fragments(items, base):
    """把同一个公式的 formula/short 碎片并成一整块（含上下限、编号）。

    LaTeX 排的公式常被 PyMuPDF 拆成「主行 + 上方的和式限 + 下方的限 + 编号」若干块。
    逐块搬会把 ∑ 与它的上下限拆散：AdaPose 第 9 页因此变成一页散字，右半页全空。
    判据只用「墨迹是否连在一起」：同一行（纵向重叠 >60%、横向间隙 ≤ base）或
    紧邻上下（横向有重叠、纵向间隙 ≤6pt）。跨栏间隙 12pt > base，不会把左右栏连起来。
    """
    cand = [it for it in items
            if it["kind"] == "formula"
            or (it["kind"] == "short" and len(it["text"].strip()) <= 30
                and not re.search(r"[.;:]\s+[A-Za-z]", it["text"]))]
    idx = {id(it): i for i, it in enumerate(cand)}
    parent = list(range(len(cand)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(cand)):
        ra = cand[i]["rect"]
        for j in range(i + 1, len(cand)):
            rb = cand[j]["rect"]
            yov = min(ra.y1, rb.y1) - max(ra.y0, rb.y0)
            xov = min(ra.x1, rb.x1) - max(ra.x0, rb.x0)
            ygap = max(0.0, max(ra.y0, rb.y0) - min(ra.y1, rb.y1))
            xgap = max(0.0, max(ra.x0, rb.x0) - min(ra.x1, rb.x1))
            same_row = yov > 0.6 * max(1.0, min(ra.height, rb.height)) and xgap <= base
            stacked = xov > 0 and ygap <= 6.0
            if same_row or stacked:
                a, b = find(i), find(j)
                if a != b:
                    parent[b] = a

    groups = {}
    for i in range(len(cand)):
        groups.setdefault(find(i), []).append(cand[i])

    # 第二轮：把「拼过之后的整块」再跟旁边的碎片比一次。LaTeX 常把 L_G= 这种
    # 前缀单独放一块，它只跟合并后的整块相邻、跟任何单个碎片都不相邻——只做
    # 一次两两比较会把它落下，成品里就多出一截游离的「L G =」。
    changed = True
    while changed and len(groups) > 1:
        changed = False
        keys = list(groups)
        for a in range(len(keys)):
            for b in range(a + 1, len(keys)):
                ga, gb = groups.get(keys[a]), groups.get(keys[b])
                if not ga or not gb:
                    continue
                ra = pymupdf.Rect(ga[0]["rect"])
                for it in ga[1:]:
                    ra |= it["rect"]
                rb = pymupdf.Rect(gb[0]["rect"])
                for it in gb[1:]:
                    rb |= it["rect"]
                yov = min(ra.y1, rb.y1) - max(ra.y0, rb.y0)
                xov = min(ra.x1, rb.x1) - max(ra.x0, rb.x0)
                ygap = max(0.0, max(ra.y0, rb.y0) - min(ra.y1, rb.y1))
                xgap = max(0.0, max(ra.x0, rb.x0) - min(ra.x1, rb.x1))
                if (yov > 0.6 * max(1.0, min(ra.height, rb.height)) and xgap <= base) \
                   or (xov > 0 and ygap <= 6.0):
                    ga.extend(gb)
                    del groups[keys[b]]
                    changed = True
                    break
            if changed:
                break

    drop = set()
    for comp in groups.values():
        if len(comp) < 2:
            continue
        rect = pymupdf.Rect(comp[0]["rect"])
        for it in comp[1:]:
            rect |= it["rect"]
        text = " ".join(t for t in (x["text"].strip() for x in sorted(
            comp, key=lambda z: (round(z["rect"].y0), z["rect"].x0))) if t)
        head = comp[0]
        head["rect"] = rect
        head["text"] = text
        head["kind"] = "formula"
        head["merged"] = True
        # 并进来的是好几块，逐行信息已经对不上 rect 了；公式不切块，直接丢掉
        head["lines"] = None
        for it in comp[1:]:
            drop.add(id(it))
    # 小块整个落在另一个公式块的矩形里（∑ 的下限、求和号这些），矩形的裁切
    # 已经把它一起搬走了；再单画一次就是「重复绘」。
    kept = [x for x in items if id(x) not in drop and x["kind"] == "formula"]
    for it in kept:
        area = it["rect"].get_area()
        for o in kept:
            if o is it or o["rect"].get_area() <= area:
                continue
            if (it["rect"] & o["rect"]).get_area() >= 0.9 * area:
                drop.add(id(it))
                break
    # 同一片公式常被拆成「跨行大块 + 单行小块」两个 small 碎片：裁切区互相包含，
    # 搬运时同一行被画两遍——成品里公式叠影，验收的「私用区字符」也会多出来。
    # 凡是 90% 落在另一个更大的同类小块里的，一律丢掉（外层裁切已把它一起搬走）。
    pool = [x for x in items
            if id(x) not in drop and x["kind"] in ("formula", "small", "short")]
    for it in pool:
        area = it["rect"].get_area()
        if not area:
            continue
        for o in pool:
            if o is it:
                continue
            if o["rect"].get_area() <= area * 1.02:
                continue
            if (it["rect"] & o["rect"]).get_area() >= 0.9 * area:
                drop.add(id(it))
                break
    return [it for it in items if id(it) not in drop]


def _grow_formula_clips(items):
    """给公式块算一个「墨迹裁剪区」clip，不动排版用的 rect。

    公式的上标重音会画在 bbox 之外：AdaPose 公式 (4) 的 L^{T̃}，那一横波浪号
    位于 bbox 上沿之上 1~3pt，按 bbox 裁就被整条切掉——文字层查不到、视觉上
    少一个符号。外扩量按到邻居文字块的间隙折半取，最大 4pt，绝不吃邻居的字。
    """
    others = [x["rect"] for x in items if x["kind"] != "formula"]
    for it in items:
        if it["kind"] != "formula":
            continue
        r = it["rect"]
        up = down = 4.0
        left = right = 2.0
        for o in others:
            if min(r.x1, o.x1) - max(r.x0, o.x0) <= 0:
                continue
            if o.y1 <= r.y0 + 0.5:
                up = min(up, max(0.5, (r.y0 - o.y1) * 0.5))
            elif o.y0 >= r.y1 - 0.5:
                down = min(down, max(0.5, (o.y0 - r.y1) * 0.5))
        for o in others:
            if min(r.y1, o.y1) - max(r.y0, o.y0) <= 0:
                continue
            if o.x1 <= r.x0 + 0.5:
                left = min(left, max(0.5, (r.x0 - o.x1) * 0.5))
            elif o.x0 >= r.x1 - 0.5:
                right = min(right, max(0.5, (o.x0 - r.x1) * 0.5))
        it["clip"] = pymupdf.Rect(r.x0 - left, r.y0 - up,
                                  r.x1 + right, r.y1 + down)


def assign_gaps(items, page_w, base):
    """记录每个块与同栏上一块之间的原文垂直间距（段落节奏），输出时保留。

    块内的空格、段首缩进、行距、词间距由矢量复制 100% 原样保留；
    这里补的是「块与块之间的空白」——老版写死 3pt 会抹平原文排版节奏。
    过大的间隙多因换栏/章节留白，按基准字号截断，避免浪费纸张。
    """
    mid = page_w / 2.0

    def col(r):
        if r.x0 < mid - 30 and r.x1 > mid + 30:
            return -1                       # 通栏（宽图/跨栏标题）
        return 0 if (r.x0 + r.x1) / 2 < mid else 1

    cap = base * 3.0
    for it in items:
        it["gap"] = 0.0
    n_cols, _ = detect_columns(items, page_w, 0)
    if n_cols == 1:
        # 单栏页：按 y 找「正上方的那一块」。同排并排块（作者网格/并排脚注）
        # 不算上一块，否则会被算出一整栏的间距（实测把同一段摘要切成两半）。
        prev_y1 = None
        for it in sorted(items, key=lambda z: (z["rect"].y0, z["rect"].x0)):
            r = it["rect"]
            if prev_y1 is None:
                prev_y1 = r.y1
            elif r.y0 > prev_y1 - 1.0:
                it["gap"] = min(max(r.y0 - prev_y1, 0.0), cap)
                prev_y1 = r.y1
            else:
                prev_y1 = max(prev_y1, r.y1)
        return items

    groups = {}
    for it in items:
        groups.setdefault(col(it["rect"]), []).append(it)
    for g in groups.values():
        g.sort(key=lambda z: z["rect"].y0)
        prev = None
        for it in g:
            if prev is not None:
                it["gap"] = min(max(it["rect"].y0 - prev["rect"].y1, 0.0), cap)
            prev = it
    return items


def norm_zh(s):
    """译文入稿前统一清洗，避免「豆腐块」。

    大模型会把原文里的数学斜体一类字符原样带回（𝑲 = U+1D472、𝒑、𝝀…）。
    SimSun 里没有这些字形，PyMuPDF 遇到没有的码位就写 0，成品文本层于是出现
    \x00，视觉上是一串豆腐块。NFKC 会把它们折叠回标准 ASCII（K、p、λ），
    再兜一遍控制字符与替换符。
    """
    if not s:
        return s
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("\x00", "").replace("\ufffd", "")
    s = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)
    # 译文开头残留的孤立标点/符号碎片：源块里经常把上一段的公式尾巴、编号
    # 碎片带进块首，模型照抄成「。非线性通过…」「, 权重衰减为 0.02」。
    # 中文段落不可能以句号/逗号起笔，这里统一剥掉（引号、括号开头是合法的，不动）。
    s = s.lstrip()
    if s and not s.startswith(("\u201c", "\u300c", "\u300e", "(", "\uff08", "[")):
        s = re.sub(r"^[,.;:\u3001\uff0c\uff1b\uff1a\u3002\u2026\u2014\-]+\s*", "", s)
    return s


def draw_translation(page, x, y, width, zh, size=None):
    """浅灰底中文译文块。字号按原文正文基准字号的比例自动收紧（更省纸、不压过原文）。
    复用主引擎的嵌入字体分段混排（中文宋体、西文 Times、符号 Cambria Math）。"""
    zh = norm_zh(zh)
    fs = size or ZH_SIZE
    M.register_fonts(page)
    lines = M.text_lines(zh, fs, False, width - 16)
    if not lines:
        return 0
    lh = fs * ZH_LEADING
    h = len(lines) * lh + 10
    page_bottom = page.rect.height - min(46, page.rect.width * 0.06) + 12
    if y + h > page_bottom:
        if os.environ.get("ZH_DEBUG"):
            print(f"  [ZHDBG] 放不下 y={y:.1f} h={h:.1f} lines={len(lines)} "
                  f"bottom={page_bottom:.1f} 超出={y + h - page_bottom:.1f}", flush=True)
        return 0
    page.draw_rect(pymupdf.Rect(x, y, x + width, y + h), color=None, fill=GRAY)
    ty = y + lh
    for line in lines:
        M.insert_rich(page, x + 8, ty, line, fs, INK)
        ty += lh
    return h + 7


def ai_translate_block(text):
    """缺译兜底链最后一环：本地段落机翻失败时，用已接入的 AI key 单块精译。

    只在有正规 key 时启用（免费匿名通道会限流，不进主路径）；
    复用 quality_gate 的 verify_translation 做数字/编号守恒校验。
    """
    if not os.environ.get("PDF2ZH_LLM_KEY"):
        return ""
    try:
        got = ai_translate_batch([text], timeout=120)
        if got.get(text):
            return got[text]
        chans = _ai_channels()
        if not chans:
            return ""
        prompt = ("Translate the following academic paper passage into simplified Chinese. "
                  "Use standard domain terminology consistently, keep every number, "
                  "citation bracket and symbol intact. Output only the Chinese "
                  "translation, no notes, no numbering.\n\n" + text)
        zh = M.call_channel(chans[0], prompt, timeout=90, retries=1).strip()
        zh = re.sub(r"^【中文译文】\s*", "", zh)
        ok, _ = M.verify_translation(text, zh)
        return zh if ok else ""
    except Exception:
        return ""


# ── 主翻译路径：DeepSeek 精译（术语统一 + 上下文 + 批量编号）─────────────
# 以前这里是 Bing 机翻优先、AI 只在机翻失败时兜底——那等于「没接入大模型」。
# 改成 AI 优先：机翻烂了就是烂了，宁可慢，也不要机翻腔的成品。
ZH_SYSTEM = """你是学术论文英译中专家，把给定的英文文本块翻译成简体中文学术论文语言。
硬性要求：
1. 忠实原意，语序自然流畅，用学术书面语；禁止逐词硬译和机翻腔。
2. 下列内容原样保留、不得翻译或改写：数学公式与符号、LaTeX、引用编号如 [2,18,26]、
   图表编号 Figure 1 / Table 2、单位（mm、m、fps、Hz）、URL、邮箱，以及模型/系统/
   算法专有名（Transformer、Wi-Fi、CSI、OpenPose、Azure Kinect、ResNet 等）。
3. 专业术语严格按术语表统一，全文不得换词；术语表未覆盖的按本领域惯例译并保持前后一致。
4. 只输出译文本身，不要解释、不要加引号、不要输出原文。"""

_GLOSSARY_FALLBACK = {
    "pose estimation": "姿态估计", "human pose": "人体姿态", "3D pose": "3D 姿态",
    "2D pose": "2D 姿态", "keypoint": "关键点", "joint": "关节", "skeleton": "骨架",
    "Channel State Information": "信道状态信息", "CSI": "CSI", "subcarrier": "子载波",
    "part affinity fields": "部分亲和场", "mean squared error": "均方误差",
    "cross-entropy": "交叉熵", "overfitting": "过拟合", "token": "标记",
    "self-attention": "自注意力", "encoder": "编码器", "decoder": "解码器",
    "heatmap": "热图", "occlusion": "遮挡", "millimeter-wave radar": "毫米波雷达",
    "transmitter": "发射端", "receiver": "接收端", "antenna": "天线",
    "phase denoising": "相位去噪", "end-to-end": "端到端", "inference": "推理",
    "ground truth": "真值", "baseline": "基线", "dataset": "数据集",
    "localization error": "定位误差", "top-down": "自顶向下", "bottom-up": "自底向上",
    "network architecture": "网络架构", "ablation study": "消融实验",
    "state of the art": "当前最优", "fine-tuning": "微调", "pretraining": "预训练",
}
_GLOSSARY = None


def glossary():
    """术语表：内置领域约定 + 程序目录下可编辑的 glossary.json。"""
    global _GLOSSARY
    if _GLOSSARY is None:
        g = dict(_GLOSSARY_FALLBACK)
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "glossary.json")
        try:
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    g.update(json.load(f))
        except Exception:
            pass
        _GLOSSARY = g
    return _GLOSSARY


def _parse_numbered(raw, n):
    """解析「<1> 译文」多行输出；对不上编号的按顺序补齐。"""
    parts = re.split(r"<+\s*(\d{1,3})\s*>+", raw)
    got = {}
    if len(parts) >= 3:
        for k in range(1, len(parts) - 1, 2):
            idx, body = int(parts[k]), parts[k + 1].strip()
            if body and 1 <= idx <= n:
                got[idx] = re.sub(r"\s*\n\s*", "", body)
    else:
        lines = [l.strip() for l in raw.splitlines() if l.strip()]
        for i, l in enumerate(lines[:n], 1):
            got[i] = re.sub(r"^\s*(?:<|＜)?\d+(?:>|＞)?[.、)]?\s*", "", l)
    return got


def ai_translate_batch(texts, prev="", nxt="", timeout=180):
    """一次请求翻多块，带术语表与前后上下文；返回 {原文: 译文}。

    只有整批一块都没解出来（或解析缺口太大）才算失败，由调用方逐块重试。
    """
    chans = _ai_channels()
    if not chans or not texts:
        return {}
    terms = "\n".join(f"  {k} → {v}" for k, v in glossary().items())
    numbered = "\n".join(f"<{i + 1}> {t}" for i, t in enumerate(texts))
    ctx = ""
    if prev:
        ctx += f"\n【上文，仅供理解，不要翻译】{prev[:300]}\n"
    if nxt:
        ctx += f"\n【下文，仅供理解，不要翻译】{nxt[:300]}\n"
    prompt = (f"{ZH_SYSTEM}\n\n【术语表】\n{terms}\n{ctx}\n"
              f"【待翻译文本，共 {len(texts)} 块】\n{numbered}\n\n"
              f"严格按「<1> 译文」「<2> 译文」逐行输出，共 {len(texts)} 行，"
              f"不要输出任何其他内容。")
    # 输出上限按批量长度动态给：中文约是英文字符的 0.6 倍、每字 1.6~2 tag，
    # 固定 4096 会把长批次的最后几块截掉（表现为「译了一半」）。
    cap = max(1024, min(8000, int(sum(len(t) for t in texts) * 1.8) + 400))
    try:
        raw = M.call_channel(chans[0], prompt, timeout=timeout, retries=1,
                             max_tokens=cap)
    except Exception:
        return {}
    got = _parse_numbered(raw, len(texts))
    out = {}
    for i, en in enumerate(texts, 1):
        zh = M.clean_zh_prefix(en, got.get(i, ""))
        if not zh or not _sane_len(en, zh):
            continue
        # 中文/英文的字符比大约是 1 : 2.5~3，正常落在 0.3~0.45 之间；
        # 低于 0.22 才算「漏译或输出被截断」，别把正常译文误杀（实测 0.38 误杀大片）。
        if len(en) > 150 and len(zh) < len(en) * 0.22:
            continue
        ok, _ = M.verify_translation(en, zh)
        if ok:
            out[en] = zh
    if len(out) < max(1, len(texts) * 0.6):
        return {}          # 解析大面积对不上：整批作废，让调用方逐块走
    if os.environ.get("P2Z_AI_DEBUG"):
        miss = [(len(en), len(M.clean_zh_prefix(en, got.get(i, ""))))
                for i, en in enumerate(texts, 1) if en not in out]
        print(f"  [批{len(texts)}] 解析{len(got)} 通过{len(out)} 缺{miss[:6]} "
              f"raw={raw[:60]!r}", flush=True)
    return out


def _llm_prewarm(todo, workers=8, max_chars=3500, max_blocks=8):
    """把待译块打包并发送 DeepSeek 精译。"""
    from concurrent.futures import ThreadPoolExecutor
    chans = _ai_channels()
    if not chans:
        return {}
    batches, cur, size = [], [], 0
    for t in todo:
        if cur and (size + len(t) > max_chars or len(cur) >= max_blocks):
            batches.append(cur)
            cur, size = [], 0
        cur.append(t)
        size += len(t)
    if cur:
        batches.append(cur)

    res, lock = {}, threading.Lock()
    t0 = time.time()

    def work(bt):
        i = todo.index(bt[0])
        prev = todo[i - 1] if i > 0 else ""
        nxt = todo[i + len(bt)] if i + len(bt) < len(todo) else ""
        got = ai_translate_batch(bt, prev, nxt)
        with lock:
            res.update(got)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(work, batches))
    print(f"  [AI 精译] {len(res)}/{len(todo)} 块（{len(batches)} 批 / "
          f"{workers} 并发，{time.time() - t0:.1f}s）", flush=True)
    return res


def lookup_strict(text, cache):
    """严格缓存查找：精确键命中，或「缓存键是本块子串」时按顺序拼回。

    禁用 M.lookup 的「本块是长缓存键的子串 → 返回整段长译文」反查：
    切分后的每个 7 行片段都是原 2961 字长键的子串，会让 6 个不同块
    拿到同一段长译文（实测），译文既重复又膨胀。
    """
    n = M.norm_key(text)
    for probe in (n, text):
        v = cache.get(probe)
        if v:
            return v
    if len(n) >= 40:
        hits = sorted([(n.find(k), len(k), v) for k, v in cache.items()
                       if len(k) >= 40 and k in n], key=lambda x: (x[0], -x[1]))
        if hits:
            cover = sum(l for _, l, _ in hits) / len(n)
            seen, parts = set(), []
            for _, _, v in hits:
                if v not in seen:
                    seen.add(v)
                    parts.append(v)
            z = " ".join(parts)
            if cover > 0.5 and len(z) <= max(120, len(text) * 2.2):
                return z
    return ""


def _sane_len(en, zh):
    return bool(zh) and len(zh) <= max(120, len(en) * 2.2)


def _broken_zh(zh):
    """译文明显坏掉的形态（括号失衡 / 长句重复粘贴 / 引用紧邻重复）。

    判据必须够窄。早先拿「带数字的 8 字片段重复」当特征，把 "PCKh@0.5"、
    "i ∈ R 1" 这类**正常**的术语/公式重复全判成坏译文——1689 条缓存里
    误报 108 条，真坏译文反而被淹了。现在只认三种硬伤：

      1) 括号/方括号数量失衡 ≥2（机翻截断最常见的痕迹）；
      2) 同一段 ≥10 个连续汉字出现两次（整段被重复粘贴）；
      3) 同一个引用编号块紧邻重复（"[39][39]"）。
    """
    if not zh:
        return False
    for o, c in (("[", "]"), ("（", "）"), ("(", ")")):
        if abs(zh.count(o) - zh.count(c)) >= 2:
            return True
    seen = set()
    for r in re.findall(r"[\u4e00-\u9fff]{10,}", zh):
        if r in seen:
            return True
        seen.add(r)
    if re.search(r"(\[\d{1,3}(?:[,\s]\d{1,3})*\])\s*\1", zh):
        return True
    return False


def purge_broken_cache():
    """把缓存里明显坏掉的译文剔掉（先备份）。

    坏译文一旦写进缓存就会被后面每一篇论文复用，越用越糟，
    而且完全看不出是哪来的。剔除前先留一份 .bak，出问题可回退。
    """
    total = 0
    for name in ("premium-cache.json", "translation-cache.json"):
        p = BASE / name
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        bad = [k for k, v in data.items()
               if isinstance(v, str) and _broken_zh(v)]
        if not bad:
            continue
        bak = p.with_name(p.name + ".bak-before-purge")
        try:
            if not bak.exists():
                shutil.copy2(p, bak)
        except Exception:
            pass
        for k in bad:
            data.pop(k, None)
        try:
            p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            print(f"  [缓存清理] {name}: 剔除 {len(bad)} 条坏译文"
                  f"（备份 {bak.name}）", flush=True)
            total += len(bad)
        except Exception as e:
            print(f"  [缓存清理] {name} 写回失败：{e}", flush=True)
    return total


# ── 并发翻译：原链路逐块串行，一篇 984 块的综述跑了 21 分钟还没出初版 ──
_local = threading.local()
_chans_lock = threading.Lock()
_chans_cache = None


def _bing_threadlocal(text):
    """每个线程一个 BingTranslator：pdf2zh 的实现持有会话状态，不能多线程共用。"""
    tr = getattr(_local, "tr", None)
    if tr is None:
        from pdf2zh.translator import BingTranslator
        tr = BingTranslator("en", "zh", "", ignore_cache=True)
        _local.tr = tr
    return tr.do_translate(text)


def _ai_channels():
    """AI 通道只探一次：healthy_channels() 会发真实请求，逐块重建会白烧几十秒。"""
    global _chans_cache
    if _chans_cache is None:
        with _chans_lock:
            if _chans_cache is None:
                try:
                    _chans_cache = M.healthy_channels(M.build_channels()) or []
                except Exception:
                    _chans_cache = []
    return _chans_cache


def prewarm_translations(items, cache, workers=16):
    """并发预热译文缓存；排版阶段只做几何，不再发请求。

    只填缓存，不改任何排版逻辑：build_pdf 里的 translate() 仍原样保留，
    此时全部命中缓存、瞬间返回。失败块仍走原来的「bing → AI」兜底。
    """
    from concurrent.futures import ThreadPoolExecutor
    todo, seen = [], set()
    for it in items:
        if it["kind"] not in ("body", "caption", "section", "title"):
            continue
        t = it["text"]
        if not t or t in seen:
            continue
        seen.add(t)
        if lookup_strict(t, cache):
            continue
        todo.append(t)
    if not todo:
        return 0

    ok = 0
    t0 = time.time()
    # 主路径：DeepSeek 精译（带术语表与上下文）。机翻只给 AI 翻不动的块兜底。
    ai_zh = {}
    if os.environ.get("PDF2ZH_LLM_KEY"):
        try:
            ai_zh = _llm_prewarm(
                todo, workers=int(os.environ.get("PDF2ZH_LLM_CONCURRENCY", "8")))
        except Exception as e:
            print(f"  [AI 精译] 失败：{e}", flush=True)

    def work(t):
        zh = ai_zh.get(t, "")
        if not _sane_len(t, zh):
            try:
                zh = _bing_threadlocal(t)
            except Exception:
                zh = ""
        if not _sane_len(t, zh):
            zh = ai_translate_block(t)
        if zh and _sane_len(t, zh):
            return t, M.clean_zh_prefix(t, zh)
        return t, ""

    ok = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for t, zh in ex.map(work, todo):
            if zh:
                cache[t] = zh
                ok += 1
    print(f"  [并发翻译] {ok}/{len(todo)} 块就绪"
          f"（{workers} 并发，{time.time() - t0:.1f}s）", flush=True)
    return ok


def translate(text, cache):
    """取译文；缓存 → 大模型精译 → 机翻兜底，最后剥离误带入的页码前缀。

    质量优先：机翻只当「大模型也翻不动」时的最后一道兜底，不再是主路径。
    """
    zh = lookup_strict(text, cache)
    if zh and _sane_len(text, zh) and not _broken_zh(zh):
        return M.clean_zh_prefix(text, zh)
    # 缓存里这条是坏的（重复粘贴的引用碎片等）：丢掉它重新翻，
    # 否则一页坏译文会被后续每一篇论文照抄。
    zh = ai_translate_block(text)
    if not _sane_len(text, zh) or _broken_zh(zh):
        try:
            zh = M.bing_translate(text)
        except Exception:
            zh = ""
    if zh and _sane_len(text, zh) and not _broken_zh(zh):
        zh = M.clean_zh_prefix(text, zh)
        cache[text] = zh
    n = M.norm_key(text)
    if n and n != text:
        cache[n] = zh          # 归一化键也要写回，否则下次又命中旧的坏值
    return zh


def est_zh_height(zh, width, size=None):
    """预估译文块高度，用于决定原文+译文能否一起放进同一栏。"""
    if not zh:
        return 0
    fs = size or ZH_SIZE
    lines = M.text_lines(zh, fs, False, width - 16)
    # 必须与 draw_translation 里的 h 完全一致，否则换页判定会偏松，
    # 导致「有译文却画不下被静默丢弃」（段段有译文的硬伤）。
    return len(lines) * (fs * ZH_LEADING) + 10 if lines else 0


def detect_columns(all_items, page_w, page_h):
    """从原文正文块的 x 分布自动检测栏结构（普适，不写死）。

    返回 (n_cols, col_bounds)：
      n_cols=1 → [(margin, page_w-margin)]
      n_cols=2 → [(left_x0, left_x1), (right_x0, right_x1)]
    只统计正文块（长文本、正常字号），排除图/表格/caption。
    """
    from collections import Counter
    body = [it for it in all_items
            if it["kind"] in ("body", "section")
            and len(it["text"]) >= 50 and it["rect"].width >= 60]
    if len(body) < 4:
        return 1, [(46, page_w - 46)]
    mid = page_w / 2.0
    left = [it["rect"] for it in body
            if it["rect"].x0 < mid - 20 and it["rect"].x1 <= mid + 20]
    right = [it["rect"] for it in body
             if it["rect"].x0 >= mid - 20]
    # 两栏都有足够正文块才算双栏
    if len(left) >= 2 and len(right) >= 2:
        lx0 = min(r.x0 for r in left)
        lx1 = max(r.x1 for r in left)
        rx0 = min(r.x0 for r in right)
        rx1 = max(r.x1 for r in right)
        return 2, [(lx0, lx1), (rx0, rx1)]
    return 1, [(46, page_w - 46)]


# ── 句边界切分：放不下时只在句号处断开，绝不让一段话断在半句上 ──────────────
# 放不下时，切点从「能放下的最后一行」往前找句号，最多退这么多行。
# 实测 3 / 6 / 9 对成品没有区别（栏底断句数 8 / 9 / 8）：栏底那些断在半句上的
# 地方几乎都是原文 PDF 自己在该处分的块（摘要跨页、段落在原栏底被切开），不是
# 我们切的。所以窗口保持 3，宁可少切几行也不为了句号把栏底空出一大块。
WIN = float(os.environ.get("P2Z_WIN", "3"))
_SENT_END = re.compile(r'[.\?!"”\)\]]$')
_ABBR_TAIL = re.compile(
    r'(?:\be\.g\.|\bi\.e\.|\bet\s+al\.|\bFig\.|\bFigs\.|\bTab\.|\bEq\.|\bEqs\.|'
    r'\bSec\.|\bSecs\.|\bvs\.|\bcf\.|\bNo\.|\bDr\.|\bMr\.|\bMs\.|\bJr\.|'
    r'\bProf\.|\bRef\.|\bCh\.|\bVol\.|\bpp\.|\bapprox\.|\bresp\.)$', re.I)


def _cut_after(lines):
    """可切位置：该行以句末标点收尾，且下一行确实像新句子开头。

    排除 e.g. / et al. / Fig. 3 这类内部句点（否则会切在缩写后面）。
    """
    idx = []
    for i in range(len(lines) - 1):
        t = lines[i]["t"].rstrip()
        nxt = lines[i + 1]["t"].lstrip()
        if not t or not nxt:
            continue
        if not _SENT_END.search(t):
            continue
        if _ABBR_TAIL.search(t) or re.search(r'\b[A-Z]\.$', t):
            continue
        if t.endswith(":"):            # 冒号后面是列表/枚举，连着更好读
            continue
        if not re.match(r'[A-Z0-9\[\(“"\'A-Z]', nxt):
            continue
        idx.append(i + 1)
    return idx


_ZH_SENT = re.compile(r'[^。！？]*[。！？]|[^。！？]+$')


def _split_zh(zh, frac):
    """按句号把译文切成两段，切点尽量落在 frac 对应的字数位置。

    中英句子数往往不等（英文一句被译成两句），所以按累计字数对齐而不是按句数，
    这样前半段覆盖的内容和它上面的英文大体相当，既不重复也不漏。
    """
    sents = [s for s in (m.group(0) for m in _ZH_SENT.finditer(zh)) if s.strip()]
    if len(sents) < 2:
        return None
    tot = sum(len(s) for s in sents)
    want = tot * frac
    best, acc, cut = None, 0, None
    for i, s in enumerate(sents[:-1], 1):
        acc += len(s)
        d = abs(acc - want)
        if best is None or d < best:
            best, cut = d, i
    a, b = "".join(sents[:cut]), "".join(sents[cut:])
    if not a.strip() or not b.strip():
        return None
    return a, b


def _group_segs(lines):
    """逐行信息 → 连续段（跨页拼回来的段落会有两段，来自不同源页）。"""
    segs = []
    for ln in lines:
        if segs and segs[-1]["pno"] == ln["pno"]:
            segs[-1]["r"] |= ln["r"]
        else:
            segs.append({"pno": ln["pno"], "r": pymupdf.Rect(ln["r"])})
    if lines:
        last = lines[-1]
        if last.get("b"):
            segs[-1]["r"].y1 = min(segs[-1]["r"].y1,
                                   last["b"] + 0.30 * last.get("sz", 10.0))
    return segs


def fit_body_widths(items):
    """把正文/图注块的 rect 横向撑到覆盖块内所有行。

    PyMuPDF 给的 block bbox 有时比块里的行窄（表格绕排、跨栏标题被栏边界截、
    行内公式把行宽算小）。搬运原块时 clip 用的是 rect，rect 窄就把行尾文字切掉
    —— 成品上表现为「Table 4: System performance compari」突然断在栏边；
    中文译文按窄宽排版也会被挤成一堆省略号（Wi-Mesh p18/p19 实测）。
    所以只做一件事：rect 横向取块内所有行的并集。
    """
    kinds = ("body", "caption", "section", "title", "short", "small", "ref")
    fixed = 0
    for it in items:
        if it["kind"] not in kinds:
            continue
        lines = it.get("lines") or []
        if len(lines) < 1:
            continue
        need = pymupdf.Rect(lines[0]["r"])
        for l in lines[1:]:
            need |= l["r"]
        r = pymupdf.Rect(it["rect"])
        if need.x1 > r.x1 + 1.0 or need.x0 < r.x0 - 1.0:
            r.x0, r.x1 = min(r.x0, need.x0), max(r.x1, need.x1)
            it["rect"] = r
            it.pop("_lay", None)
            fixed += 1
    if fixed:
        print(f"块宽回补：{fixed} 块 rect 撑到行宽（避免搬运裁字/译文挤成省略号）",
              flush=True)
    return items


def merge_zigzag_columns(items):
    """同一 y 带里左右并排的两条窄列正文，按行交替拼成一句再翻。

    PDF 有时把一段话排成两条窄列（左列第 1 行、右列第 1 行、左列第 2 行…）。
    逐块翻译就成断头话：左块是「data in three environments to train the」、
    右块是「model and then test it in」，各自都译不成句，成品上是一堆碎片
    中文（Wi-Mesh p12 实测「模型 然后在……中测试它」）。拼起来才是完整句子。
    原文照旧逐块搬运（版式不变），只是把合并后的整句交给左块翻一次。
    """
    kinds_ok = ("body", "caption", "short", "small")
    widths = sorted(it["rect"].width for it in items if it["kind"] == "body")
    if not widths:
        return items
    col = widths[min(len(widths) - 1, int(len(widths) * 0.9))]   # 接近整栏宽
    skip, n = set(), 0
    for i, a in enumerate(items):
        if i in skip or a["kind"] not in kinds_ok:
            continue
        la = a.get("lines") or []
        if len(la) < 3:
            continue
        for j in range(i + 1, min(i + 5, len(items))):
            b = items[j]
            if b["kind"] not in kinds_ok or b["pno"] != a["pno"]:
                continue
            lb = b.get("lines") or []
            if len(lb) < 3 or abs(len(la) - len(lb)) > 2:
                continue
            if abs(b["rect"].y0 - a["rect"].y0) > 8:
                continue
            if not (a["rect"].width < col * 0.72
                    and b["rect"].width < col * 0.72):
                continue
            # 左右按 x0 现判（块在列表里的先后不保证等于左右）
            left, right = (a, b) if a["rect"].x0 <= b["rect"].x0 else (b, a)
            if right["rect"].x0 < left["rect"].x1 - 14:
                continue                     # 横向大范围重叠：不是并排窄列
            lrows = la if left is a else lb
            rrows = lb if right is b else la
            rows = []
            for k in range(max(len(lrows), len(rrows))):
                t = lrows[k]["t"].strip() if k < len(lrows) else ""
                if k < len(rrows):
                    t = (t + " " + rrows[k]["t"].strip()).strip()
                if t:
                    rows.append(t)
            left["text"] = " ".join(rows)
            left["_zigzag"] = True
            right["_no_trans"] = True    # 另一半原文照搬，不重复翻译
            skip.add(j)
            n += 1
            break
    if n:
        print(f"并排窄列合并：{n} 对（按行交替拼成整句再翻）", flush=True)
    return items


_CAP_HEAD = re.compile(r"(?i)^(figure|fig\.|table|图|表)\s*[0-9]+")


def merge_caption_continues(items):
    """图注/表注被 PDF 切开的续行并回整条注文，整条译一次。

    逐块翻只会译出前半句：「Figure 7: Some examples with different」+
    「granularity of the surface…」，中文就成了「图7:一些与不同」——宾语没了
    （Wi-Mesh p12 实测，自查能检出但读者只会看到半句话）。合并后再翻，原文
    照旧按原段逐段堆叠搬运（走 _stitched 的多段机制），版式不动。
    """
    n, drop = 0, set()
    for i, it in enumerate(items):
        if it["kind"] != "caption" or it.get("_no_trans") or i in drop:
            continue
        if not _CAP_HEAD.match(it["text"]):
            continue
        j = i + 1
        while j < len(items) and j - i <= 3:
            nx = items[j]
            if nx.get("_no_trans") or nx["pno"] != it["pno"]:
                break
            if nx["kind"] not in ("caption", "body", "short", "small"):
                break
            if _CAP_HEAD.match(nx["text"]):
                break
            if nx["rect"].y0 - it["rect"].y1 > 9:      # 必须紧贴着上一段
                break
            if abs(nx["rect"].x0 - it["rect"].x0) > 18:  # 同一注文的同一左边
                break
            if not nx["text"].strip()[:1].islower():   # 续行必然接着上一句
                break
            it["lines"] = list(it["lines"]) + list(nx.get("lines") or [])
            it["text"] = (it["text"].rstrip() + " " + nx["text"].strip()).strip()
            it["rect"] = it["rect"] | nx["rect"]
            it["_stitched"] = True
            drop.add(j)
            n += 1
            j += 1
    if n:
        print(f"图注合并：{n} 段续行并回整条注文（整条译，避免半句）", flush=True)
    return [x for k, x in enumerate(items) if k not in drop]


def _segs_height(lines):
    """一组行的真实高度：单段取并集高度（行 bbox 会因行内公式互相重叠，
    相加会比真实块高高出几个点，按它排版会把最后一行挤到译文框里）。"""
    segs = _group_segs(lines)
    if len(segs) == 1:
        return segs[0]["r"].height
    return sum(s["r"].height for s in segs)


def stitch_continuations(items):
    """把「一句没说完 + 紧接着接着写」的两块拼回一整段再翻译。

    原文常在栏底/页底断句（…but they ⏎ suffer in poor lighting）。逐块处理时
    前半段永远以「但」收尾、后半段从半句起译，读者两处都读不顺。拼回一段后
    整句一起翻，流式排版时再按句边界切开，切点自然落在句号上。

    跨页（下一页的首块）和同页（同一栏里紧贴着的下一块）都算：PDF 把一段
    拆成两三个 block 是常态，不拼就会出现「译文以『的攻击』开头」这种断头话。
    """
    out, seen = [], set()
    for it in items:
        first_on_page = it["pno"] not in seen
        seen.add(it["pno"])
        p = out[-1] if out else None
        if p is not None and (first_on_page or it["pno"] == p["pno"]) \
           and _is_continuation(p, it):
            p["lines"] = list(p["lines"]) + list(it["lines"])
            p["text"] = (p["text"] + " " + it["text"]).strip()
            p["rect"] = p["rect"] | it["rect"]
            p["_stitched"] = True
            continue
        out.append(it)
    return out


# 参考文献条目：以 [n] / (n) / n. 开头；或带期刊会议标记但不像成句散文的行
# （PDF 常把一条文献拆成 2~3 个 block，第二块只剩「ACM Transactions on…」）
_REF_MARK = re.compile(r"^(?:\[\d{1,3}\]|\(\d{1,3}\)|\d{1,3}\.)\s+\S")
_REF_HINT = re.compile(
    r"\b(?:19|20)\d{2}\b|arXiv|Proc\.|Proceedings|Conference|Journal|Trans\.|"
    r"pp\.|vol\.|Press|Workshop|IEEE|ACM|Springer|doi|https?://", re.I)
_PROSE = re.compile(r"[.;:]\s+[A-Z][a-z]{2,}\s+[a-z]{2,}")
_APPENDIX_HEAD = re.compile(
    r"^(?:[A-Z]\s+)?(?:Appendix|Appendices|Supplementary)\b|^[A-Z]\.\s+\S", re.I)


_FOOTER_HINT = re.compile(
    r"Permission to make digital|Conference acronym|ACM ISBN|All rights reserved|"
    r"©\s?\d{4}|ISBN\s?978|https://doi\.org/10", re.I)


def mark_furniture(items):
    """页脚/版权行、以及每页重复印的论文标题行，一律按 meta（原样保留、不译）。

    ACM/NeurIPS 模板会把「Breaking Coordinate Overfitting: …」这种引用格式
    连同版权声明印在每页页脚，extract 把它判成 body 长段；这类块一旦进翻译，
    成品页脚就出现中文标题（PerceptAlign 实测 p1/p10/p14/p18 各一处，还让译文
    块以 ". 2018." 这种标点开头而被验收判 FAIL）。本地就能认，不必问模型。
    """
    title = ""
    for it in items:
        if it["kind"] == "title":
            t = re.sub(r"\s+", " ", (it.get("text") or "")).strip()
            if len(t) >= 20:
                title = t[:40]
                break
    for it in items:
        if it["kind"] not in ("body", "section", "short", "caption"):
            continue
        t = re.sub(r"\s+", " ", (it.get("text") or "")).strip()
        if not t:
            continue
        if _FOOTER_HINT.search(t) and len(t) <= 400:
            it["kind"] = "meta"
            continue
        if title and len(t) <= 300 and title in t:
            it["kind"] = "meta"        # 每页重复印的标题行
    return items


def mark_reference_tail(items):
    """参考文献区（最后一个 References 标题之后）的条目一律按 ref 处理。

    参考文献条目不总是以 [n] 开头——PDF 常把编号留在上一行末尾，于是
    「Human Activity Recognition Using Deep Learning…」这种条目被判成正文整条
    机翻，人名、期刊名全变成中文（Survey 实测多出 122 行中文参考文献）。
    也不能「References 之后全都算 ref」：NeurIPS/CVPR 的附录就排在参考文献
    后面，那样附录整章都不翻了（MM-Fi 实测少译 63 块、少 5 页）。
    所以逐块看内容：编号开头、带期刊会议标记、或紧接着上一条的短续行才算。
    """
    start = None
    for i, it in enumerate(items):
        t = (it.get("text") or "").strip()
        if re.fullmatch(r"(?i)\s*(references|bibliography|参考文献|參考文獻)\s*", t):
            start = i
        # 标题常和第一条文献被抽成一个块：「References [1] 2021. EasyMoCap…」。
        # 这种情况纯标题匹配永远落空，整个文献区就都不会被标，只能靠前缀认。
        # kind 不限：ACM 的「REFERENCES [1] …」整块常被判成 short（正文首行字号
        # 不大），漏掉这个分支就等于整个文献区不标 ref、58 条全被机翻（Wi-Mesh
        # 实测 p22~p25 全是中文文献条目）。
        elif (len(t) <= 600
              and re.match(r"(?i)^(references|bibliography)\b[\s:：]", t)):
            start = i
    if start is None:
        return items
    # 标题和第一条文献同块时，这一块本身也得标 ref，否则「REFERENCES [1] Fadel
    # Adib …」会被整块机翻成中文搁在文献区最前面。
    head = (items[start].get("text") or "").strip()
    if len(head) > 40 and (_REF_MARK.search(head) or _REF_HINT.search(head)):
        items[start]["kind"] = "ref"
    in_ref = False
    for it in items[start + 1:]:
        t = (it.get("text") or "").strip()
        if it["kind"] in ("section", "title") or _APPENDIX_HEAD.match(t):
            # 文献区里常有条目被 extract 判成 section（首行字号偏大、以年份/编号
            # 开头）。这种不能当章节标题直接 break —— 一旦 break，后面整片文献
            # 全泄漏成正文机翻（PerceptAlign 实测 p15~p17 漏 24 条）。
            if _REF_MARK.match(t) or _REF_HINT.search(t):
                it["kind"] = "ref"
                in_ref = True
                continue
            break                      # 附录/后续章节：照常翻译
        if it["kind"] not in ("body", "short", "small"):
            continue                   # 图/图注/公式/表格照旧
        # 进入参考文献区之后就很激进了：编号开头、带期刊会议/年份标记、或者
        # 只是条目的续行（短、没成句）都算文献。这一段里不会有真正的正文——
        # 有的话也在前面的 _APPENDIX_HEAD / section 处就 break 出去了。
        if _REF_MARK.match(t) or _REF_HINT.search(t) or len(t) < 300:
            it["kind"] = "ref"
            in_ref = True
        else:
            in_ref = False
    return items


def _is_continuation(p, it):
    if not (p.get("lines") and it.get("lines")):
        return False
    if p["kind"] not in ("body", "caption") or it["kind"] not in ("body", "caption"):
        return False
    if it["pno"] == p["pno"]:
        # 同页：必须是同一栏里紧贴着的下一块（图注/并排块会横向错开）
        if not (0.0 <= it["rect"].y0 - p["rect"].y1 < 4.0):
            return False
    elif it["pno"] != p["pno"] + 1:
        return False
    t = p["text"].rstrip()
    if not t or not re.search(r'[A-Za-z,;\-]$', t):        # 上一块没停在句号上
        return False
    if re.search(r'[.:;!?][\"\'”\)\]]?$', t):
        return False
    nxt = it["text"].lstrip()
    if not nxt or not (nxt[0].islower() or nxt[0] in "(["):
        return False
    return abs(it["rect"].x0 - p["rect"].x0) < 14


def build_pdf(all_items, src_doc, out_pdf, cache, do_translate=True):
    """保真栏位排版：完全保持你发来的原 PDF 排版。

    - 页面尺寸跟随原文（Letter/A4 自动）
    - 原文是双栏就双栏、单栏就单栏；原文块矢量复制，留在原来的栏位、
      保持原始宽度与字体，绝不居中堆叠、不拉伸
    - 每个原文段落正下方紧跟一个同栏同宽的浅灰底中文译文块
    - 图片/表格按原宽整块矢量复制，不翻译、不拆碎
    - 双栏按「栏独立推进」：某栏放不下时该块进缓冲，另一栏继续填，
      两栏都满才换页——既保住阅读顺序，又不白费半页（旧版实测多出 6 页）
    """
    src0 = src_doc[0]
    _ZHDRAWN.clear()
    _ZHGLOBAL.clear()
    PW, PH = src0.rect.width, src0.rect.height
    margin = min(46, PW * 0.06)
    n_cols, bounds = detect_columns(all_items, PW, PH)
    bottom = PH - margin + 12          # 原文页底部通常比 A4 余量大

    def col_of(it):
        """判断块属于哪一栏：通栏(跨两栏)返回 -1。"""
        if n_cols == 1:
            return 0
        r = it["rect"]
        mid = PW / 2.0
        if r.x0 < mid - 30 and r.x1 > mid + 30:
            return -1
        return 0 if (r.x0 + r.x1) / 2 < mid else 1

    # ── 页边竖排水印单独拎出来：覆盖式搬运，不进正文流 ──
    overlays = [it for it in all_items if it.get("overlay")]
    if overlays:
        all_items = [it for it in all_items if not it.get("overlay")]
    # ── 并发预热译文（原实现逐块串行：984 块的综述 21 分钟还没出初版） ──
    if do_translate:
        prewarm_translations(all_items, cache)

    # ── 预计算：尺寸 + 译文（每块只翻一次，摆放阶段纯几何） ──
    def geom(it):
        """算块的几何：分段（跨页拼回来的段有两段）、缩放后宽高、栏位。"""
        c = col_of(it)
        x0, x1 = (bounds[0][0], bounds[-1][1]) if c == -1 else bounds[c]
        avail = x1 - x0
        lines = it.get("lines")
        if it.get("_rows"):
            # 宽块逐行：每行一段，段间留出原来的行距
            segs = []
            for i2, rr in enumerate(it["_rows"]):
                s = {"pno": it["pno"], "r": pymupdf.Rect(rr)}
                s["gap"] = 0.0 if i2 == 0 else max(
                    0.0, s["r"].y0 - it["_rows"][i2 - 1].y1)
                segs.append(s)
        elif it.get("clip"):
            # 收过边的块：裁切框就是权威尺寸，别再让 lines 把它撑回去
            segs = [{"pno": it["pno"], "r": pymupdf.Rect(it["clip"])}]
        elif lines and it["kind"] not in ("formula", "figure") and not it.get("_stitched"):
            segs = _group_segs(lines)
            # 逐行信息和 rect 对不上（合并过的块）就按 rect 走，否则会被压扁
            if abs(sum(s["r"].height for s in segs) - it["rect"].height) > 1.5:
                segs = [{"pno": it["pno"], "r": pymupdf.Rect(it["rect"])}]
        elif lines and it.get("_stitched"):
            segs = _group_segs(lines)
        else:
            segs = [{"pno": it["pno"], "r": pymupdf.Rect(it["rect"])}]
        minx = min(s["r"].x0 for s in segs)
        for s in segs:
            s["dx"] = s["r"].x0 - minx
            s["h"] = s["r"].height
        iw = max(s["r"].width + s["dx"] for s in segs)
        ih = segs[0]["h"] if len(segs) == 1 else sum(
            s["h"] + s.get("gap", 0.0) for s in segs)
        scale = min(1.0, avail / iw) if iw > 0 else 1.0
        w, h = iw * scale, ih * scale
        it["_lay"] = {"c": c, "x0": x0, "avail": avail, "w": w, "h": h,
                      "scale": scale, "segs": segs, "zh": "", "zh_w": 0.0,
                      "zh_size": round(it.get("base", 10) * ZH_RATIO, 1),
                      "zh_h": 0.0, "total": h + 10}
        it["_lay"]["zh_w"] = min(w, avail)
        # 绕排窄块：原文里紧挨表格/图的正文被挤成窄条（宽不到整栏 6 成），
        # 译文若还按这条窄宽度断行，一段中文会被堆成三四截带省略号的碎块
        # （Wi-Mesh p19 实测「环境略差…… 0 m」），并且压回英文行中间。
        # 中文统一按整栏宽、从栏左边界起排：窄条的左侧本来就是表格/空白。
        if (it["kind"] in ("body", "caption", "short", "small")
                and c >= 0 and 30 < w < avail * 0.62):
            it["_lay"]["zh_w"] = avail
            it["_lay"]["zh_x"] = x0
        return it["_lay"]

    def set_zh(it, L, zh):
        L["zh"] = zh
        L["zh_h"] = est_zh_height(zh, L["zh_w"], L["zh_size"]) if zh else 0.0
        L["total"] = L["h"] + 3 + L["zh_h"] + 7

    for i, it in enumerate(all_items):
        L = geom(it)
        need_trans = do_translate and it["kind"] in ("body", "caption",
                                                     "section", "title") \
            and not it.get("_no_trans") \
            and not UNTRANSLATABLE_RE.match((it.get("text") or "").strip())
        set_zh(it, L, translate(it["text"], cache) if need_trans else "")
        it["_ord"] = i
        # 这块最少要占多高（切到最小可切块时）——判「标题会不会孤零零留在页底」
        lines = it.get("lines")
        if lines and len(lines) >= 5 and it["kind"] in (
                "body", "caption", "ref", "small", "short", "meta"):
            tot = sum(len(l["t"]) for l in lines) or 1
            h1 = _segs_height(lines[:3]) * L["scale"]
            zh_h = 0.0
            if L["zh"]:
                zs = _split_zh(L["zh"], sum(len(l["t"]) for l in lines[:3]) / tot)
                if zs:
                    zh_h = est_zh_height(zs[0], L["zh_w"], L["zh_size"])
            it["_min_h"] = min(L["total"], h1 + 3 + zh_h + 7)
        else:
            it["_min_h"] = it["_lay"]["total"]
        # 标题不许孤零零留在页底：落位时要求下面还能放下下一块的开头。
        # 「编号 + 标题」常被拆成两个块（`6` 与 `DISCUSSION` 各自一块，或整块被判
        # 成 small/short），所以不能只看 kind=section/title，要按文本形态认：
        # 以 `6`/`6.1`/`A.` 这类编号开头、整行短、无句号 → 当作标题块。
        _looks_heading = bool(re.match(
            r"(?:\d{1,2}(?:\.\d+)*|[A-Z])\s*[\.\-]?\s*[A-Z\u4e00-\u9fff]",
            it["text"].strip())) and len(it["text"]) <= 90 \
            and not it["text"].rstrip().endswith((".", "。"))
        if (it["kind"] in ("section", "title")
                or (_looks_heading and it["kind"] in ("short", "small"))) \
           and i + 1 < len(all_items):
            it["keep_next"] = True
            # 落位时要给下一块留多少：整块不可切的（图/表/公式）按整块高，
            # 可切正文只留开头一小段，否则大段落会把标题一路逼到下一页。
            nxt = all_items[i + 1]
            if nxt["kind"] in ("body", "caption", "ref", "small", "short",
                               "meta"):
                it["_next_need"] = min(
                    120.0, nxt.get("_min_h", 60.0) + nxt.get("gap", 0.0))
            else:
                if "_lay" not in nxt:
                    geom(nxt)          # 下一块还没轮到算几何，先算一份
                it["_next_need"] = nxt["_lay"]["total"] + nxt.get("gap", 0.0)

    # ── 插图与紧随其下的图注不拆页（Figure 1 曾出现图在第 4 页、注在第 5 页） ──
    for i in range(len(all_items) - 1):
        a, b = all_items[i], all_items[i + 1]
        if a["kind"] != "figure" or b["kind"] != "caption":
            continue
        if not re.match(r"^(Figure|Fig\.?|FIGURE|表|图)\s*\d+", b["text"], re.I):
            continue
        ar, br = a["rect"], b["rect"]
        if br.y0 < ar.y1 - 4 or br.y0 - ar.y1 > 40:
            continue                      # 图注不在图正下方，不粘
        la, lb = a["_lay"], b["_lay"]
        if la["c"] != lb["c"]:
            continue                      # 跨栏图注不粘，避免强行拉页
        glue = lb["total"]
        if la["total"] + glue < (bottom - margin) * 0.96:
            la["glue"] = glue             # 只有两者加起来放得下一整页才粘

    doc = pymupdf.open()
    page = None
    col_y = [margin] * n_cols
    row = {"sy": None, "y": None, "right": 0.0, "h": 0.0}
    stats = {"en": 0, "zh": 0, "fig": 0, "dropped": 0}
    pending = []
    carry = []          # place() 在句边界切开后，后半段先放这里，下一轮排队
    floats = []         # 通栏图/表：先漂到下一页顶部，把当前页剩下的地方留给文字

    def newpage():
        nonlocal page, col_y
        page = doc.new_page(width=PW, height=PH)
        col_y = [margin] * n_cols
        row.update({"sy": None, "y": None, "right": 0.0, "h": 0.0})
        # 页边竖排水印（arXiv 时间戳一类）：原位置覆盖上去，不进正文流。
        # 它一旦参与排版就会被当成正文块占位，整篇页数会明显变长（GenHPE 实测 26→30）。
        if page.number == 0 and overlays:
            for ov in overlays:
                try:
                    page.show_pdf_page(ov["rect"], src_doc, ov["pno"] - 1, clip=ov["rect"])
                except Exception as e:
                    print(f"  [警告] 水印搬运失败: {e}", flush=True)
        # 上一页因为「通栏图必须从页首起」被推迟的图，现在落到新页顶部
        while floats:
            f = floats.pop(0)
            if not place(f, -1):
                stats["dropped"] += 1
                print(f"  [警告] 通栏图放不下: {f['text'][:40]}", flush=True)

    def emit(it, x, y, w=None):
        L = it["_lay"]
        w = L["w"] if w is None else w
        dest = pymupdf.Rect(x, y, x + w, y + L["h"])
        if os.environ.get("P2Z_EMIT"):
            print(f"  [画] p{len(doc) - 1:>2} y={y:6.1f}~{dest.y1:6.1f} x={x:5.1f} "
                  f"clip={[round(v, 1) for v in (it.get('clip') or L['segs'][0]['r'])]} "
                  f"{it['kind']:<7} {it['text'][:30]!r}", flush=True)
        segs = L["segs"]
        clip = it.get("clip") or segs[0]["r"]
        if it["kind"] == "figure" and len(segs) == 1 and not it.get("clip"):
            # 图区 bbox 常比可见墨迹小（阴影、坐标轴、矢量路径伸出），按它裁
            # 就会切边。裁切框先外扩到真实墨迹，图就不会被裁短。
            clip = _ink_bounds(src_doc[segs[0]["pno"] - 1], clip)
        try:
            if len(segs) == 1 and not it.get("clip"):
                # 单段（绝大多数块）：整块一次搬运，位置与原文逐点一致
                page.show_pdf_page(dest, src_doc, segs[0]["pno"] - 1, clip=clip)
            else:
                # 多段（跨页拼回的一段）或自定义裁切：逐段向下堆叠
                yy = y
                for s in segs:
                    c = it["clip"] if (it.get("clip") and len(segs) == 1) else s["r"]
                    d = pymupdf.Rect(x + s["dx"] * L["scale"], yy,
                                     x + (s["dx"] + s["r"].width) * L["scale"],
                                     yy + s["h"] * L["scale"])
                    page.show_pdf_page(d, src_doc, s["pno"] - 1, clip=c)
                    yy += (s["h"] + s.get("gap", 0.0)) * L["scale"]
        except Exception as e:
            print(f"  [警告] 原文块复制失败: {e}", flush=True)
            return False
        # 公式保真回退：MuPDF 搬运 TeX 数学扩展字体（CMEX/CMSY）时会吃掉特殊字形
        # ——AdaPose 公式 (4) 的 L^{T̃} 上标波浪号整条消失，文字层也查不到，
        # 但视觉上少一个符号就是错的。搬完立刻回读该区域文本按字符多重集比对，
        # 一旦丢字就改画 6× 位图（视觉等同原版），并补一层不可见文本保持可搜索。
        if it["kind"] == "formula":
            want = re.sub(r"\s+", "", it["text"])
            got = re.sub(r"\s+", "", page.get_text("text", clip=dest))
            if want and (Counter(want) - Counter(got)):
                page.draw_rect(dest, color=None, fill=(1, 1, 1), width=0)
                pm = src_doc[it["pno"] - 1].get_pixmap(
                    matrix=pymupdf.Matrix(6, 6), clip=clip, alpha=False)
                sc = dest.width / clip.width
                ox = (it["rect"].x0 - clip.x0) * sc
                oy = (it["rect"].y0 - clip.y0) * sc
                page.insert_image(
                    pymupdf.Rect(x - ox, y - oy,
                                 x - ox + clip.width * sc, y - oy + clip.height * sc),
                    pixmap=pm, keep_proportion=False)
                try:
                    page.insert_text(pymupdf.Point(dest.x0 + 0.5, dest.y1 - 0.5),
                                     want, fontsize=1, fontname="helv",
                                     render_mode=3)
                except Exception:
                    pass
                stats["raster"] = stats.get("raster", 0) + 1
                print(f"  [位图保真] 公式丢字，改用位图: {want[:48]}", flush=True)
        if os.environ.get("P2Z_DUMP"):
            rows = 0
            _prev = globals().setdefault("_DUMP_PREV", set())
            _now = set()
            for _b in page.get_text("dict", clip=pymupdf.Rect(40, 95, 570, 210))["blocks"]:
                if _b["type"] != 0:
                    continue
                for _l in _b["lines"]:
                    _t = "".join(s["text"] for s in _l["spans"]).strip()
                    rows += 1
                    _now.add((round(_l["bbox"][1], 1), _t[:34]))
            _add = [x for x in _now if x not in _prev]
            _prev.clear()
            _prev.update(_now)
            print(f"    [dump] 上部行数={rows} 新增 {_add} 画 {it['kind']} "
                  f"segs={len(segs)} {it['text'][:20]!r}", flush=True)
        return True

    def tail(it, x, y, w=None):
        """画译文并推进游标，返回块尾 y。"""
        nonlocal col_y
        L = it["_lay"]
        zw = L["zh_w"]
        if w is not None and "zh_x" not in L:
            zw = min(L["zh_w"], w)
        zx = L.get("zh_x", x)
        yy = y + L["h"] + 3
        if it["kind"] == "figure":
            stats["fig"] += 1
            yy += 7
        if L["zh"]:
            # 同页译文去重：源 PDF 的标题/作者/单位行常被抽成几个互相叠着的块
            # （行框上下交叠 5~7pt），每块都出译文就会在同一处画 3~4 份，成品上
            # 是一团重影中文（GenHPE 首页实测 9 处、验收判「译文块互相重叠」）。
            # 这里按灰框位置判：与已画译文交集超过较小块的 50% 就跳过。
            _zh_rect = pymupdf.Rect(zx, yy, zx + zw, yy + L["zh_h"])
            _prev = _ZHDRAWN.setdefault(page.number, [])
            # 跨页同文案去重：源 PDF 会把一条图注在相邻两页各印一次，成品上
            # 就出现「图6:组合多帧以恢复完整人体。」和「图6:组合多帧」两份。
            # 去重键必须是「整条译文」的指纹，不能取前 N 个字：
            #   1) 不同句子共享开头 → 整段译文被误杀。实测 3DGS 一篇里，
            #      表5/6/8/9 的表题（键都是 MipNeRF3 / TanksTem）全被判重，
            #      "Our goals are to have fast…" 也和 "Our goal is to allow…"
            #      （键都是 我们的目标是实现）撞车，整段中文直接消失。
            #   2) 短键污染长键：章节号 "2" 的键 "2" 是 "21传统场景重建" 的
            #      前缀 → 真正的 2.1/2.2/2.3 小节标题译文全被误杀。
            # 现在键 = 整段归一化，逐字相同才算重复；图注跨页重印
            # （编号前缀可能不同）单独按「前 12 字 + 长度接近」放宽。
            _key = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", L["zh"])
            _dup = bool(_key) and _key in _ZHGLOBAL
            _core_n = ""
            _num = ""
            if not _dup and it["kind"] == "caption" and len(_key) >= 12:
                _m = re.match(r"(?i)^(figure|fig\.|table|图|表)\s*([0-9]+)", L["zh"])
                _num = (_m.group(1).lower() + _m.group(2)) if _m else ""
                _core = re.sub(r"(?i)^(figure|fig\.|table|图|表)\s*[0-9]+[.:：]?",
                               "", L["zh"])
                _core_n = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", _core)
                if len(_core_n) >= 12:
                    _fp = _core_n[:12]
                    # 必须编号相同才算重印：同一批表题的译文前缀天然相同
                    #（表4/5/6 都是「MipNeRF360场景…」），光看前缀会把
                    # 整组表题判成一组，表题就全都没了译文。
                    _dup = any(g[0] == _num and g[1].startswith(_fp)
                               and abs(g[2] - len(_core_n)) <= 8
                               for g in _ZHCAP if len(g) >= 3)
            for _p in _prev:
                _inter = _zh_rect & _p
                if _inter.is_empty:
                    continue
                if _inter.get_area() > 0.5 * min(_zh_rect.get_area(), _p.get_area()):
                    _dup = True
                    break
            if _dup:
                stats["zh_dup"] = stats.get("zh_dup", 0) + 1
                if os.environ.get("P2Z_EMIT"):
                    print(f"      [跳过重复译文] y={yy:6.1f} {it['kind']:<7} "
                          f"{it['text'][:30]!r}", flush=True)
                z = 0
            else:
                _prev.append(_zh_rect)
                if _key:
                    _ZHGLOBAL.append(_key)
                if _core_n:
                    _ZHCAP.append((_num, _core_n[:12], len(_core_n)))
                z = draw_translation(page, zx, yy, zw, L["zh"], L["zh_size"])
            if os.environ.get("P2Z_EMIT"):
                print(f"      译文 y={yy:6.1f} 估={L['zh_h']:5.1f} 实={(z - 7) if z else 0:5.1f} "
                      f"w={zw:5.1f} {it['kind']:<7} {L['zh'][:22]!r}", flush=True)
            if z:
                yy += z
                stats["zh"] += 1
            else:
                stats["dropped"] += 1
                # 两种丢弃原因要分开报：被判重和放不下完全是两回事，混在一句
                # 里会把排查方向带偏（3DGS 那次 14 段全是被判重，却一直显示
                # 「放不下」，害得人一直去调行高）。
                _why = "与前文重复" if _dup else "放不下"
                print(f"  [警告] 译文{_why}被丢弃: {it['text'][:60]}", flush=True)
            stats["en"] += 1
        return yy

    def anchor(it, c):
        """该块落在栏 c 时的 (x, 实际宽度)。

        横向缩进沿用它在原栏内的相对偏移，所以居中标题、缩进段首、
        作者网格这类排版特征在换栏后依然成立。
        """
        L = it["_lay"]
        if c == -1:
            x0, x1 = bounds[0][0], bounds[-1][1]
            w = min(L["w"], x1 - x0)
            return x0 + (x1 - x0 - w) / 2.0, w
        x0, x1 = bounds[c]
        avail = x1 - x0
        w = min(L["w"], avail)
        oc = L["c"]
        base = bounds[oc][0] if oc >= 0 else bounds[0][0]
        dx = it["rect"].x0 - base
        return x0 + max(0.0, min(dx, avail - w)), w

    def make_part(it, a, b, zh):
        """从整段里截出第 a..b 行，配指定的那段译文，做成可独立落位的块。"""
        sub = dict(it)
        sub["lines"] = it["lines"][a:b]
        sub["text"] = " ".join(l["t"] for l in sub["lines"]).strip()
        r = pymupdf.Rect(sub["lines"][0]["r"])
        for l in sub["lines"][1:]:
            r |= l["r"]
        sub["rect"] = r
        for k in ("clip", "_lay", "glue", "keep_next"):
            sub.pop(k, None)
        L = geom(sub)
        set_zh(sub, L, zh)
        sub["gap"] = 0.0
        return sub

    def split_item(it, avail):
        """把放不下的一块切成「放得下的前半 + 后半」；切不动返回 None。

        正文/图注：切点尽量落在句号行上（英文断在页边是正常排版，关键是
        译文必须断在句号上，见 _split_zh）；差两三行内没有句号行就多填几行。
        参考文献/零散块：没有译文，按行切，切点尽量落在条目开头 [n] 上。
        图/表/公式：整块搬，绝不切。
        """
        L = it["_lay"]
        lines = it.get("lines")
        if not lines or len(lines) < 5:
            return None
        kind = it["kind"]
        if kind not in ("body", "caption", "ref", "small", "short", "meta"):
            return None
        zh = L["zh"]
        tot = sum(len(l["t"]) for l in lines) or 1
        nice = set(_cut_after(lines)) if zh else set()
        if not zh:                            # 参考文献：按条目边界切更整齐
            for i in range(1, len(lines) - 1):
                if lines[i]["t"].lstrip().startswith("[") \
                   and lines[i - 1]["t"].rstrip().endswith((".", "]", ")")):
                    nice.add(i)
        fit = []
        for k in range(3, len(lines) - 1):
            h1 = _segs_height(lines[:k]) * L["scale"]
            if zh:
                frac = sum(len(l["t"]) for l in lines[:k]) / tot
                zs = _split_zh(zh, frac)
                if not zs:
                    continue
                zh_h1 = est_zh_height(zs[0], L["zh_w"], L["zh_size"])
                if h1 + 3 + zh_h1 + 7 > avail:
                    continue
                fit.append((k, zs[0], zs[1]))
            else:
                if h1 <= avail:
                    fit.append((k, "", ""))
        if not fit:
            return None
        best = fit[-1]
        for cand in reversed(fit):            # 宁可少放三行，也切在句号上
            if cand[0] in nice:
                if cand[0] >= best[0] - WIN:
                    best = cand
                break
        k, zh1, zh2 = best
        # 自报「自己把段落切在半句上」的次数：这类切点是引擎的责任（读者会
        # 在两栏/两页之间接半句话）。原文自己分块造成的不算——那部分靠
        # stitch_continuations 拼，拼不回的（跨栏）本来就该在那里断。
        if zh and k not in nice:
            stats["cut_mid"] = stats.get("cut_mid", 0) + 1
        return (make_part(it, 0, k, zh1),
                make_part(it, k, len(lines), zh2))

    def place(it, c=None):
        """把一块摆到栏 c（默认原文栏位）；放不下返回 (False, 0, 0)。

        放不下时不再整块推到下一页（那是一大片空白的来源）：先在句边界切开，
        前半留在当前页，后半推回队列。切不开才返回失败让调用方翻页。
        """
        nonlocal col_y
        L = it["_lay"]
        if c is None:
            c = L["c"]
        x, w = anchor(it, c)
        gap = it.get("gap", 0.0)
        y = (max(col_y) if c == -1 else col_y[c]) + gap
        # 图注粘合：宁可整块挪到下一页，也不把图与注拆到两页
        # （试过「留白过大就放弃粘合」，结果图落在页底、图注孤零零留在下一页，
        #  成品更像坏图，已回退）。
        need = L["total"] + L.get("glue", 0.0)
        # 标题不许孤零零留在页底：放下去之后连下一块的开头都放不下就不放。
        # 原来只在主循环里检查一次，但那时用的是「当前正在填的栏」的 y，
        # 块自己按原文栏位被判到另一栏时就会绕过检查——5.4 标题落左栏底、
        # 正文跑到右栏顶（Wi-Mesh p19 实测孤行）。
        if it.get("keep_next") and it.get("_next_need") and y > margin + 1 \
           and y + L["total"] + it["_next_need"] > bottom:
            return False, 0.0, 0.0
        if y + need > bottom:
            if not it.get("glue") and bottom - y >= it.get("_min_h", 0):
                sub = split_item(it, bottom - y)
                if sub:
                    a, b = sub
                    ok1, x1, y1 = place(a, c)
                    if ok1:
                        carry.append(b)
                        return True, x1, y1
            return False, 0.0, 0.0
        if not emit(it, x, y, w):
            return False, 0.0, 0.0
        if os.environ.get("PDF2ZH_TRACE"):
            print(f"  [放] p{len(doc) - 1:>2} y={y:6.1f} h={L['h']:5.1f} "
                  f"zh={L['zh_h']:5.1f} {it['kind']:<7} {it['text'][:36]!r}",
                  flush=True)
        yy = tail(it, x, y, w)
        if c == -1:
            col_y = [yy + 3] * n_cols
        else:
            col_y[c] = yy + 3
        return True, x, y

    # 补栏时允许提前搬过来的块类型：普通单栏内容。整幅图/表是通栏宽度，
    # 塞不进半栏，永远不参与补栏（否则会把图压窄或塞到栏里变形）。
    FILL_KINDS = ("body", "caption", "formula", "ref", "small", "short",
                  "list", "meta", "section")

    def fill_free_cols(qi, q, min_free=110.0, limit=10):
        """页尾补栏：本页有整栏空着时，先用紧随其后的单栏块把它填上。

        不看论文是哪家模板，只看几何：某一栏剩的高度 ≥ min_free，就把队列
        后面最近的单栏块搬进来。这样「左栏已满、右栏才开头就撞上通栏图」
        不会再白扔一整栏（实测 GenHPE p3/p13/p15/p23 各扔一整栏）。

        只搬「紧邻的连续块」，越过一整幅通栏图就停手——宁可留白，也不让
        阅读顺序跨过一张图乱跳。
        返回从 q 里删掉的块数。
        """
        filled = skipped = 0
        j = qi + 1
        while j < len(q) and skipped < 16 and filled < limit:
            it = q[j]
            L = it["_lay"]
            if L["c"] < 0 or it["kind"] not in FILL_KINDS:
                if filled:
                    break
                skipped += 1
                j += 1
                continue
            free = [bottom - y for y in col_y]
            c = max(range(n_cols), key=lambda k: free[k])
            if free[c] < min_free:
                break
            # 标题不参与补栏：补栏是「见空就塞」，塞进去的标题下面跟不进正文，
            # 就变成页底孤行标题（实测 Wi-Mesh p20『6 DISCUSSION』、
            # p21『8 ACKNOWLEDGMENTS』正是被补栏搬过去才孤立的）。
            if it.get("keep_next") or it["kind"] in ("section", "title"):
                skipped += 1
                j += 1
                continue
            # 也只有当整块放下后还留着一段下文空间时才搬，别把栏塞到刚好满
            if L["total"] + it.get("glue", 0.0) > free[c] - 110:
                skipped += 1
                j += 1
                continue
            ok, _, _ = place(it, c)
            if not ok:
                skipped += 1
                j += 1
                continue
            q.pop(j)
            filled += 1
        if filled:
            stats["prefill"] = stats.get("prefill", 0) + filled
        return filled

    def flush():
        """把缓冲块放到当前页；当前页也放不下就开新页。"""
        while pending:
            it = pending[0]
            ok, _, _ = place(it)
            if not ok:
                if max(col_y) > margin + 1:
                    newpage()
                    continue
                # 整块比一页还高：跳过并警告，避免死循环
                pending.pop(0)
                stats["dropped"] += 1
                print(f"  [警告] 块超过整页高度，已跳过: {it['text'][:50]}",
                      flush=True)
                continue
            pending.pop(0)

    newpage()
    cur = 0          # 双栏连续流：当前正在填的栏（0=左，1=右）
    queue = list(all_items)
    i = 0
    while i < len(queue):
        it = queue[i]
        L = it["_lay"]
        c = L["c"]
        # 单栏并排块（作者网格、多列脚注）：同一行、各自保留横向位置
        if n_cols == 1 and row["sy"] is not None \
           and abs(it["rect"].y0 - row["sy"]) <= 2.5 \
           and it["rect"].x0 > row["right"] + 1.0:
            y = row["y"]
            x = min(max(it["rect"].x0, 4.0), max(4.0, PW - 8.0 - L["w"]))
            if y + L["total"] + L.get("glue", 0.0) <= bottom and emit(it, x, y):
                yy = tail(it, x, y)
                row["right"] = max(row["right"], x + L["w"])
                row["h"] = max(row["h"], (yy + 3) - row["y"])
                col_y[0] = max(col_y[0], row["y"] + row["h"])
                i += 1
                continue

        # 标题不许孤零零留在页底：下面放不下下一块的开头就提前翻页
        if it.get("keep_next"):
            nxt = queue[i + 1] if i + 1 < len(queue) else None
            # 下一块是「整块不可切」的（图/表/公式）时必须按整块高算，按 120pt
            # 开头算会让标题留在页底、图和整节正文全跑到下一页（实测 Wi-Mesh
            # p20「6 DISCUSSION」、p21「8 ACKNOWLEDGMENTS」两处孤行标题）。
            # 可切的正文段才只看「开头一小段」，否则大段落会把标题一路逼走。
            if nxt is None:
                need_next = 0.0
            elif nxt["kind"] in ("body", "caption", "ref", "small", "short",
                                 "meta"):
                need_next = min(120.0, nxt.get("_min_h", 60.0) + nxt.get("gap", 0.0))
            else:
                need_next = nxt["_lay"]["total"] + nxt.get("gap", 0.0)
            cur_y = max(col_y) if (c == -1 or n_cols == 1) else col_y[cur]
            if cur_y + L["total"] + need_next > bottom \
               and cur_y > margin + 1 \
               and L["total"] <= bottom - margin - 30:
                # 右栏还整栏空着时别翻页：标题带下文转到右栏顶部才是正常的
                # 双栏流（直接翻页会把右栏整栏白扔，实测 Wi-Mesh p10 空 690pt）。
                if not (n_cols > 1 and cur == 0 and col_y[1] <= margin + 1):
                    newpage()
                    cur = 0

        if n_cols == 1:
            ok, x, y = place(it, 0)
            if not ok:
                newpage()
                ok, x, y = place(it, 0)
                if not ok:      # 单块比整页还高：只能丢弃并告警
                    stats["dropped"] += 1
                    print(f"  [警告] 块超过整页高度，已跳过: "
                          f"{it['text'][:50]}", flush=True)
            else:
                row.update({"sy": it["rect"].y0, "y": y, "right": x + L["w"],
                            "h": max(1.0, (y + L["total"]) - y)})
            if carry:
                queue.insert(i + 1, carry.pop())
            i += 1
            continue

        # ── 双栏：严格按阅读顺序连续流（左栏填满 → 右栏 → 下一页） ──
        if c == -1:                     # 通栏块必须从页首起，左右都空
            if cur != 0 or col_y[0] > col_y[1] + 1:
                # 页面还有一大截空白时，把通栏图连同它的图注一起漂到下一页顶部，
                # 当前页继续排文字——否则一张通栏图会把半页纸留在那里空着。
                # 已经在漂的队列非空时，后面再来的通栏块也只能跟着漂：这一页的
                # 页首已经被上一张图预定了，就地翻页会让本页剩下一大片空白
                # （实测 ICCV 第 11 页只放了三段就翻页，空白 611pt）。
                free = bottom - max(col_y)
                if floats or free > (bottom - margin) * 0.22:
                    group = 1
                    while i + group < len(queue) \
                            and queue[i + group]["kind"] == "caption" \
                            and re.match(r"^(Figure|Fig\.?|Table|TABLE)\s*\d+",
                                         queue[i + group]["text"], re.I):
                        group += 1
                    floats.extend(queue[i:i + group])
                    i += group
                    continue
                # 剩下的空白不多了，但可能整栏空着（左栏刚填满、右栏才开头）：
                # 立刻翻页就把这一整栏白扔了。先用后面的单栏块把它填上。
                if fill_free_cols(i, queue):
                    continue
                newpage()
                cur = 0
            ok, x, y = place(it, -1)
            if not ok:
                newpage()
                cur = 0
                ok, x, y = place(it, -1)
                if not ok and max(col_y) > margin + 1:
                    newpage()           # 新页顶部被浮动图占了，再翻一页
                    cur = 0
                    ok, x, y = place(it, -1)
                if not ok:
                    stats["dropped"] += 1
                    print(f"  [警告] 通栏块超过整页高度，已跳过: "
                          f"{it['text'][:50]}", flush=True)
            cur = 0
        else:
            ok, x, y = place(it, cur)
            if not ok and cur == 0:     # 左栏满了：接着往右栏写
                cur = 1
                ok, x, y = place(it, 1)
            if not ok:                  # 右栏也满了：翻页重来
                # 翻页前先把还空着的栏填上（这块本身太高放不下，别的块放得下）
                fill_free_cols(i, queue)
                if os.environ.get("P2Z_TRACE"):
                    print(f"  [翻页] 触发 {it['kind']} col_y="
                          f"{[round(v,1) for v in col_y]} {it['text'][:36]!r}",
                          flush=True)
                newpage()
                cur = 0
                ok, x, y = place(it, 0)
                if not ok and max(col_y) > margin + 1:
                    # 新页顶部被上一轮攒下的通栏图占了，把这一块挤成「放不下」。
                    # 再翻一页（此时 floats 已排空）才轮到它，绝不能丢内容。
                    newpage()
                    cur = 0
                    ok, x, y = place(it, 0)
                if not ok:
                    stats["dropped"] += 1
                    print(f"  [警告] 块超过整页高度，已跳过: "
                          f"{it['text'][:50]}", flush=True)
        if carry:
            queue.insert(i + 1, carry.pop())
        i += 1

    while carry:                        # 收尾：切出来的后半段必须落盘
        it = carry.pop(0)
        ok, _, _ = place(it, 0)
        if not ok:
            newpage()
            ok, _, _ = place(it, 0)
            if not ok:
                stats["dropped"] += 1
                print(f"  [警告] 尾段放不下被丢弃: {it['text'][:50]}", flush=True)

    if pending:
        flush()

    doc.set_metadata({"producer": "fidelity-bilingual-col"})
    # 先落一版不做子集化的，再让子集化版本和它比字符
    raw = out_pdf.with_name(out_pdf.stem + ".__raw.pdf")
    doc.save(raw, garbage=3, deflate=True)
    doc.close()
    _save_with_subset_check(raw, out_pdf)
    return stats


def _save_with_subset_check(raw, out_pdf):
    """子集化能显著减小体积，但 MuPDF 会吃掉数学扩展字体（CMEX/CMSY）的特殊字形。

    实例：AdaPose 公式 (4) 的 L^{T̃} 上标波浪号，子集化后整条消失——肉眼几乎
    看不出来，但成品承诺「公式原样搬运」，少一个符号就是错的。所以逐页做字符
    多重集比对：子集化后的每页必须仍包含原页的全部字符，否则整份退回未子集化。
    """
    from collections import Counter
    try:
        d = pymupdf.open(raw)
        before = [[b[4] for b in p.get_text("blocks")] for p in d]
        d.subset_fonts()
        after = [[b[4] for b in p.get_text("blocks")] for p in d]
        # 逐块比字符多重集：整页合并会被正文里一大堆普通字母稀释掉，
        # 少一个上标 'e' 根本看不出来，所以必须按块比。
        lost = []
        for i, (bs, as_) in enumerate(zip(before, after)):
            if len(bs) != len(as_) or any(Counter(x) - Counter(y)
                                          for x, y in zip(bs, as_)):
                lost.append(i + 1)
        d.save(out_pdf, garbage=3, deflate=True)
        d.close()
        if lost:
            raise RuntimeError(f"第 {lost[:5]} 页有字符被吃掉")
        raw.unlink(missing_ok=True)
    except Exception as e:
        print(f"  [提示] 放弃字体子集化（{e}），保留未子集化版本", flush=True)
        out_pdf.unlink(missing_ok=True)
        raw.replace(out_pdf)


def make_preview(pdf_path, png_path):
    d = pymupdf.open(pdf_path)
    n = min(2, d.page_count)
    p = d[0].get_pixmap(matrix=pymupdf.Matrix(1.25, 1.25), alpha=False)
    p.save(png_path)
    d.close()


def _items_json(items):
    """块模型 → 可 JSON 化的清单（验收按同一份模型对数）。"""
    out = []
    for it in items:
        r = it.get("rect")
        out.append({
            "kind": it.get("kind", ""),
            "text": it.get("text", ""),
            "rect": ([round(v, 2) for v in (r.x0, r.y0, r.x1, r.y1)]
                     if r is not None else None),
            "merged": bool(it.get("merged")),
            "lines": [{
                "r": [round(v, 2) for v in (l["r"].x0, l["r"].y0,
                                           l["r"].x1, l["r"].y1)],
                "t": l.get("t", ""),
                "pno": l.get("pno", 0),
                "b": round(l.get("b", 0.0), 2),
                "sz": round(l.get("sz", 10.0), 2),
            } for l in (it.get("lines") or []) if l.get("r") is not None],
        })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("-o", "--outdir", default="output")
    ap.add_argument("-p", "--pages", default="all")
    ap.add_argument("--label", default="fidelity")
    ap.add_argument("--no-preview", action="store_true")
    ap.add_argument("--no-translate", action="store_true")
    args = ap.parse_args()

    src = Path(args.pdf).resolve()
    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    cache = load_cache()
    doc = pymupdf.open(src)
    total = doc.page_count
    heads = scan_running_heads(doc)
    if heads:
        print(f"页眉页脚：跨页重复，整条剔除 {sorted(heads)}", flush=True)
    if args.pages == "all":
        pages = list(range(1, total + 1))
    else:
        pages = M.parse_pages(args.pages, total)
    all_items = []
    for pno in pages:
        items, base = extract(doc[pno - 1], pno)
        all_items.extend(items)
        print(f"第 {pno} 页：{len(items)} 块（正文基准字号 {base}pt）", flush=True)
    # 跨页续段先拼回整段再翻译（否则前半段永远以「但」收尾）
    before = len(all_items)
    all_items = stitch_continuations(all_items)
    all_items = fit_body_widths(all_items)
    all_items = merge_zigzag_columns(all_items)
    all_items = merge_caption_continues(all_items)
    if len(all_items) < before:
        print(f"跨页续段：拼回 {before - len(all_items)} 处（整段一起翻译）", flush=True)
    all_items = mark_furniture(all_items)
    all_items = mark_reference_tail(all_items)
    # 让大模型判「每块到底是什么、译不译」——替代靠期刊格式猜的正则。
    # 单栏/双栏/参考文献被合块的情况都靠它兜住；失败则自动沿用本地分类。
    all_items = L.audit(all_items)
    all_items = dedup_nested(all_items)
    all_items = merge_inline_headings(all_items)
    all_items = avoid_formula_overlap(all_items)
    out_pdf = outdir / f"{src.stem}-{args.label}.pdf"
    purge_broken_cache()
    stats = build_pdf(all_items, doc, out_pdf, cache, not args.no_translate)
    doc.close()
    # 把最终块模型落盘：验收（final_check）若自己重跑一遍 AI 分类，同一条目
    # 两次判定可能不同（这次 section、下次 ref），覆盖率就在 PASS/FAIL 之间抖。
    # 建版与验收看同一份模型，验的才是真的这个成品。
    try:
        sidecar = outdir / f"{src.stem}-{args.label}-items.json"
        sidecar.write_text(json.dumps(_items_json(all_items),
                                      ensure_ascii=False), encoding="utf-8")
        print(f"块模型：{sidecar}", flush=True)
    except Exception as e:
        print(f"  [提示] 块模型落盘失败：{e}", flush=True)
    print(f"完成：{out_pdf}  {stats}", flush=True)
    if not args.no_preview:
        png = outdir / f"{src.stem}-{args.label}-preview.png"
        make_preview(out_pdf, png)
        print(f"预览：{png}", flush=True)


if __name__ == "__main__":
    main()
