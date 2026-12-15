#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地复刻 Doc2X 式「块级双语对照」PDF。

流水线（对应 Doc2X 的三层架构，全部本地可跑）：
  1. 解析层：PyMuPDF 版面块抽取，按阅读顺序还原双栏，识别标题/作者/摘要/图注/公式。
  2. 翻译层：块级上下文翻译，可插拔后端
       fast  缓存优先 + 快速段落翻译（默认，全文通常几十秒）
       ai    免密钥 AI 大模型精译（可选，匿名接口按 IP 限速，慢）
       llm   自备 key 的任意 OpenAI 兼容端点（旧串行通道）
       bing  纯段落级机翻
       auto  等同 fast（保留兼容）
     内置学术术语表、公式/引用/URL 占位保护、前后块上下文、翻译缓存。
  3. 排版层：A4 流式重排，一个原文块 → 一个浅灰底译文块，标题加粗，公式符号保留。

用法：
  python make_doc2x_style.py 论文.pdf -o outdir -p all
环境变量：
  PDF2ZH_AI_BASE / PDF2ZH_AI_MODEL / PDF2ZH_AI_INTERVAL / PDF2ZH_AI_BATCH
  PDF2ZH_LLM_KEY / PDF2ZH_LLM_BASE / PDF2ZH_LLM_MODEL
"""
import argparse
import json
import os
import queue
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# 可选：同目录 ai-config.json 填一次付费 key 即可升级为高并发 AI 精译，
# 不必改系统环境变量；文件里的值只作为环境变量缺失时的默认。
def _load_ai_config():
    p = Path(__file__).resolve().parent / "ai-config.json"
    if not p.exists():
        return
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
        for k in ("PDF2ZH_LLM_KEY", "PDF2ZH_LLM_BASE", "PDF2ZH_LLM_MODEL",
                  "PDF2ZH_LLM_CONCURRENCY", "PDF2ZH_AI_BATCH", "PDF2ZH_AI_CHARS"):
            if cfg.get(k) and not os.environ.get(k):
                os.environ[k] = str(cfg[k])
    except Exception:
        pass


def _looks_like_api_key(v):
    v = (v or "").strip().strip("'\"")
    return len(v) >= 16 and re.fullmatch(r"[A-Za-z0-9_\-.]+", v) is not None


def _parse_dsh_credentials(text):
    """从 Harness 的 ~/.dsh/.credentials.yaml 文本里提取 DeepSeek 官方 API key。

    依据 Harness 自带文档（@deepseek-ai/dsh-credentials-local/README.md）：
        version: 1
        refs:                       # 按环境变量名存 key，Web Models 页写入这里
          DEEPSEEK_API_KEY: sk-…
        records:                    # per-plugin 记录，形如 <owner>/<id>
          llm-deepseek/<id>:
            kind: api-key
            key: sk-…
            env: DEEPSEEK_API_KEY
    账号登录 token（deepseek-account-platform/*）不是 API key，必须排除。
    """
    lines = (text or "").splitlines()
    # ① refs 段 / 任意缩进的 DEEPSEEK_API_KEY 赋值（Models 页面主路径）
    for line in lines:
        m = re.match(r"^\s+(?:-\s+)?DEEPSEEK_API_KEY\s*[:=]\s*['\"]?([^\s'\"]+)", line)
        if m and _looks_like_api_key(m.group(1)):
            return m.group(1).strip("'\"")
    # ② records 段中 deepseek-official / llm-deepseek 记录内的 key 字段
    for i, line in enumerate(lines):
        if not re.match(r"^\s{2,}[\w.\-/]+\s*:\s*$", line):
            continue
        if "llm-deepseek" not in line and "deepseek-official" not in line:
            continue
        for l in lines[i + 1:i + 12]:
            if re.match(r"^\s{2,}[\w.\-/]+\s*:\s*$", l):
                break                      # 下一个 record，别越界抓
            m = re.search(r"(?:apiKey|api_key|secret|token|key)\s*:\s*['\"]?"
                          r"([A-Za-z0-9_\-.]{16,})", l)
            if m and _looks_like_api_key(m.group(1)):
                return m.group(1)
    return ""


def _discover_dsh_key():
    """只读发现 DeepSeek Harness / 环境里已配置的官方 API key，不改 Harness 文件。

    优先级：ai-config.json（由调用方先加载）> DEEPSEEK_API_KEY 环境变量 >
    ~/.dsh/.credentials.yaml（Web Models 页面写入的位置）> 工程/用户 .env。
    """
    k = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if k:
        return k
    cred = Path.home() / ".dsh" / ".credentials.yaml"
    try:
        if cred.exists():
            k = _parse_dsh_credentials(cred.read_text(encoding="utf-8"))
            if k:
                return k
    except Exception:
        pass
    for env_file in (Path(__file__).resolve().parent / ".env", Path.home() / ".env"):
        try:
            if not env_file.exists():
                continue
            m = re.search(r"^\s*DEEPSEEK_API_KEY\s*=\s*['\"]?([^\s'\"]+)",
                          env_file.read_text(encoding="utf-8"), re.M)
            if m and _looks_like_api_key(m.group(1)):
                return m.group(1).strip("'\"")
        except Exception:
            pass
    return ""


_load_ai_config()
if not os.environ.get("PDF2ZH_LLM_KEY", "").strip():
    _dsh_key = _discover_dsh_key()
    if _dsh_key:
        os.environ["PDF2ZH_LLM_KEY"] = _dsh_key
        os.environ.setdefault("PDF2ZH_LLM_BASE", "https://api.deepseek.com/v1")
        os.environ.setdefault("PDF2ZH_LLM_MODEL", "deepseek-chat")
        print(f"[AI] 已接入 DeepSeek Harness 的 API key（{_dsh_key[:6]}…）", flush=True)

os.add_dll_directory(str(Path(__file__).resolve().parent / "venv313" / "Scripts"))
import pymupdf

from make_sentence_bilingual import char_width, wrap

PAGE_W, PAGE_H = 595, 842
LEFT, RIGHT = 70.9, 524.4
BOX_W = RIGHT - LEFT
BODY_X = 90.8          # 段首缩进
ZH_X = 85.0            # 灰框内译文起点
PAD = 8.0
SIZE, TITLE_SIZE = 10.0, 14.3
LH, TITLE_LH = 15.5, 20.0
BOTTOM = 790.0
GREY_BG = (0.9412, 0.9412, 0.9412)
INK = (0.08, 0.08, 0.08)
EN_FONT, EN_BOLD, ZH_FONT = "tiro", "tibo", "china-s"

# 学术术语表：从参考译文与领域惯例整理，保证全文一致性
GLOSSARY = {
    "pose estimation": "姿态估计", "human pose": "人体姿态",
    "3D pose": "3D 姿态", "2D pose": "2D 姿态",
    "keypoint": "关键点", "joint": "关节", "skeleton": "骨架",
    "Channel State Information": "信道状态信息", "CSI": "CSI",
    "part affinity fields": "部分亲和场", "mean squared error": "均方误差",
    "overfitting": "过拟合", "tokenization": "标记化", "token": "标记",
    "Transformer": "Transformer", "self-attention": "自注意力",
    "encoder": "编码器", "decoder": "解码器", "heatmap": "热图",
    "occlusion": "遮挡", "occlusion resilience": "抗遮挡能力",
    "privacy protection": "隐私保护", "millimeter-wave radar": "毫米波雷达",
    "transmitter": "发射端", "receiver": "接收端", "antenna": "天线",
    "subcarrier": "子载波", "phase denoising": "相位去噪",
    "end-to-end": "端到端", "state of the art": "当前最优",
    "inference": "推理", "ground truth": "真值", "baseline": "基线",
    "dataset": "数据集", "volunteer": "志愿者", "localization error": "定位误差",
    "top-down": "自顶向下", "bottom-up": "自底向上",
    "WiFi signals": "Wi-Fi 信号", "Wi-Fi signals": "Wi-Fi 信号",
}

SKIP_EXACT = re.compile(r"^(?:9\d\d|1\d{3}|\*Corresponding author\.?)$", re.I)
SKIP_FRAGMENTS = (
    "Provided proper attribution", "reproduce the tables", "scholarly works",
    "Google hereby grants", "arXiv:", "equal contribution", "listing order is random",
    "proposed replacing", "designed, implemented, tuned", "spent countless long days",
)
SECTION_RE = re.compile(r"^\d+(?:\.\d+)*\.?\s+[A-Z][A-Za-z \-]{2,60}$")
TITLE_RE = re.compile(r"^[A-Z][A-Za-z0-9 ,:;\-]{25,160}$")

# 字符「原样」显示，而不是把符号改写成文字。
# 实测：PyMuPDF 内置 Times 系字体（tiro）就覆盖 ∈ ∑ ∫ × ± ≤ ≥ λ，
# 且 cmap 由 PyMuPDF 管理，空格、连字符、引用编号提取都是 ASCII 原样。
# 反过来，嵌入外部 Times 会把空格映射成 NBSP、连字符映射成软连字符。
# 所以拉丁/数字/符号全用内置字体；只为中文嵌入宋体（接近 Doc2X 的 NotoSerifCJK）。
FONT_PATHS = {
    "cben": "C:/Windows/Fonts/cambria.ttc",   # 兜底：极少数 tiro 也没有的符号
    "cbzh": "C:/Windows/Fonts/simsun.ttc",
}
_FONT_LATIN = pymupdf.Font(fontname="tiro")


def clean_text(s):
    """只做归一与断词修复，符号一律原样保留。

    1. NFKC：数学斜体 𝑚 -> m、∗ -> *、全角数字 -> 半角（字符含义不变）
    2. 跨行断词：'pro- tection' -> 'protection'（Wi-Fi 这类无空格复合词不受影响）
    """
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"([A-Za-z])-\s+([a-z])", r"\1\2", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


# ---------------------------------------------------------------- 解析层
def classify(t):
    if SECTION_RE.match(t) or t in ("Abstract", "References", "Conclusion", "Acknowledgments"):
        return "section"
    if t.startswith("Figure ") or t.startswith("Table ") or t.startswith("Fig. "):
        return "caption"
    if TITLE_RE.match(t) and len(t) < 170 and not t.endswith("."):
        return "title"
    if ("@" in t and (".com" in t or ".edu" in t or ".org" in t)
            or re.search(r"corresponding author", t, re.I)
            or re.search(r"Code is available at|github\.com/", t, re.I)):
        return "meta"
    if re.match(r"^[A-Z][a-z]+(?: [A-Z][a-z]+){1,6}\d", t) or ("University" in t and len(t) < 200):
        return "meta"
    # 公式/孤立符号行：不翻译，原样保留
    if len(t) < 120 and re.search(r"[=∈∑∫±×ΔαβγθλσΦΩ]", t) and t.count(" ") < 14:
        return "formula"
    return "body"


IMAGE_STORE = {}   # key -> (png bytes, 原始宽, 原始高, 是否整页级图片)


def _dict_blocks(page):
    """一次解析拿到 (bbox, 文本, 字号中位数)，避免 get_text 重复扫描整页。

    字号是区分「要翻译的正文」与「不应翻译的图内文字/表格数据」的
    最可靠信号：正文一般 9~10pt，图内标签与表格数字只有 5~7pt。
    """
    from statistics import median
    out = []
    for b in page.get_text("dict")["blocks"]:
        if b.get("type", 0) != 0:
            continue
        spans = [s for l in b.get("lines", []) for s in l.get("spans", [])
                 if s.get("text", "").strip()]
        if not spans:
            continue
        sizes = []
        for s in spans:
            n = max(1, len(s["text"].strip()))
            sizes.extend([s["size"]] * min(n, 200))
        text = "\n".join("".join(s["text"] for s in l.get("spans", []))
                         for l in b.get("lines", []))
        out.append((tuple(b["bbox"]), text, median(sizes)))
    return out


def extract_blocks(page, page_no=0):
    """按阅读顺序还原：页顶通栏 → 左栏 → 跨栏图表 → 右栏。

    插图与文本块一起参与排序，位置照原文；图片本身不进入翻译流程。
    图内标签（小字号文字）与表格数据行不再当正文逐块翻译。
    """
    w, h = page.rect.width, page.rect.height
    dict_blocks = _dict_blocks(page)
    # 构造与 get_text("blocks") 同形状的 7 元组，供下游排序/分类复用
    raw = [(bb[0], bb[1], bb[2], bb[3], txt, 0, 0)
           for bb, txt, _ in dict_blocks if txt.strip()]
    sizes = {tuple(round(v, 2) for v in bb): sz for bb, _, sz in dict_blocks}
    from collections import Counter
    cnt = Counter()
    for _, _, v in dict_blocks:
        cnt[round(v, 1)] += 1
    # 正文基准只在 >=8pt 里选：图内小标签数量可能远多于正文块，
    # 直接取全局众数会把 6.9pt 的图注误当成正文字号。
    candidates = {k: v for k, v in cnt.items() if k >= 8.0}
    body_size = max(candidates, key=candidates.get) if candidates else 10.0
    small_cut = body_size * 0.85      # 低于此字号视为图内文字/表格数据

    # 图片：原论文的一张插图在 PDF 里常被拆成几十个互相重叠的透明图层，
    # 逐个图层当独立图片插入会把一整张图拆成十几张碎图（又小又乱，用户明确反对）。
    # 改为「整块裁过去」：把所有重叠图层聚类成一个图区域，从原文按该区域
    # 高分辨率裁一张完整图贴图过去 —— 图片内容与原文像素级一致、不翻译、不重排。
    img_boxes = []          # 聚类后的图区域 bbox，供下游图内文字过滤
    layer_rects = []
    for img in page.get_images(full=True):
        xref = img[0]
        if not hasattr(extract_blocks, "_rect_cache"):
            extract_blocks._rect_cache = {}
        ck = (id(page.parent), page.number, xref)
        if ck in extract_blocks._rect_cache:
            rects = extract_blocks._rect_cache[ck]
        else:
            try:
                rects = page.get_image_rects(xref) or []
            except Exception:
                rects = []
            extract_blocks._rect_cache[ck] = rects
        for rect in rects:
            bw, bh = rect.width, rect.height
            if bw < 15 or bh < 15 or bw * bh < 200:   # 滤掉 7x6 的图内小标记
                continue
            layer_rects.append(rect)

    # 并查集：重叠面积 > 较小图层的 12% 视为同一张图，合并其外接矩形
    def _cluster_layers(rects, overlap=0.12):
        n = len(rects)
        if not n:
            return []
        par = list(range(n))
        def find(x):
            while par[x] != x:
                par[x] = par[par[x]]
                x = par[x]
            return x
        for i in range(n):
            for j in range(i + 1, n):
                a, b = rects[i], rects[j]
                ix = max(0, min(a.x1, b.x1) - max(a.x0, b.x0))
                iy = max(0, min(a.y1, b.y1) - max(a.y0, b.y0))
                amin = min(a.get_area(), b.get_area())
                if amin > 0 and ix * iy / amin > overlap:
                    ra, rb = find(i), find(j)
                    if ra != rb:
                        par[rb] = ra
        groups = {}
        for i in range(n):
            groups.setdefault(find(i), []).append(rects[i])
        merged = []
        for g in groups.values():
            x0 = max(0, min(r.x0 for r in g))
            y0 = max(0, min(r.y0 for r in g))
            x1 = min(w, max(r.x1 for r in g))
            y1 = min(h, max(r.y1 for r in g))
            merged.append(pymupdf.Rect(x0, y0, x1, y1))
        return merged

    fig_regions = _cluster_layers(layer_rects)
    j = 0
    for rect in fig_regions:
        # 裁图下边界收缩：图层并集常把紧贴的图注/正文也框进来（图注与正文
        # 字号≈正文，图内标签只有 6~8pt）。把下边界收到第一个正文级文字块
        # 顶部，保证只裁到图本身；图注作为正文块单独翻译，不重复出现在图里。
        cut_y = rect.y1
        for bb, tt, tsz in dict_blocks:
            bx0, by0, bx1, by1 = bb
            if tsz < small_cut:          # 图内标签，保留在图里
                continue
            # 文字块横向需与图有明显重叠，且顶部落在图区域内部
            if min(bx1, rect.x1) - max(bx0, rect.x0) < max(30, 0.25 * rect.width):
                continue
            if rect.y0 + 8 < by0 < cut_y:
                cut_y = by0 - 2
        rect = pymupdf.Rect(rect.x0, rect.y0, rect.x1, max(rect.y0 + 15, cut_y))
        x0, y0, x1, y1 = rect.x0, rect.y0, rect.x1, rect.y1
        if rect.width < 15 or rect.height < 15:
            continue
        key = f"img-{page_no}-{j}"
        j += 1
        img_boxes.append((x0, y0, x1, y1))
        # 整块裁图：从原文该区域高分辨率渲染，贴过去即为完整原图
        try:
            png = page.get_pixmap(clip=rect, dpi=200).tobytes("png")
        except Exception:
            continue
        fullpage = rect.width > 0.72 * w
        IMAGE_STORE[key] = (png, rect.width, rect.height, fullpage, "")
        raw.append((x0, y0, x1, y1, f"@@IMG:{key}", 0, 0))

    full, left, right = [], [], []
    for b in raw:
        x0, y0, x1, y1 = b[:4]
        center = (x0 + x1) / 2
        # 论文首页的水印 / 作者 / 单位是「居中但不够宽」的块，
        # 只看宽度会误判成右栏正文，导致它们被排到引言之后。
        centered_top = abs(center - w / 2) < 0.08 * w and y0 < 0.30 * h
        wide = ((x1 - x0) > 0.72 * w
                or (x0 < 0.12 * w and x1 > 0.88 * w)
                or centered_top)
        if wide:
            full.append(b)
        elif center < w / 2:
            left.append(b)
        else:
            right.append(b)
    top = sorted([b for b in full if b[1] < 0.46 * h], key=lambda b: (b[1], b[0]))
    mid = sorted([b for b in full if b[1] >= 0.46 * h], key=lambda b: (b[1], b[0]))
    ordered = top + sorted(left, key=lambda b: (b[1], b[0])) + mid + \
        sorted(right, key=lambda b: (b[1], b[0]))

    # 表格：把 caption + 其下方连续的小字号数据块整块截图成图片保留。
    # 表格里的数字、↑↓ 符号、列对齐必须原样，逐行机翻会彻底打乱列（实测事故）。
    table_regions = []
    captions = [b for b in ordered
                if not b[4].startswith("@@IMG:")
                and re.match(r"^(Table|Fig\.|Figure)\s*\d+\s*[:\.]", b[4].strip(), re.I)]
    for b in ordered:
        if b[4].startswith("@@IMG:"):
            continue
        t0 = b[4].strip()
        if not re.match(r"^Table\s*\d+\s*[:\.]", t0, re.I):
            continue
        x0, y0, x1, y1 = b[:4]
        # 只在 caption 与「下一个 caption」之间收集数据块，避免吞进正文
        next_y = h
        for c in captions:
            if c is not b and c[1] > y1 and c[1] < next_y:
                next_y = c[1]
        members = []          # caption 留作正文块单独翻译，截图只含数据行
        for c in ordered:
            if c is b or c[4].startswith("@@IMG:"):
                continue
            if c[1] < y1 - 6 or c[1] >= next_y - 4:
                continue
            # 同栏（x 区间与 caption 重叠）
            if min(c[2], x1) - max(c[0], x0) < 20:
                continue
            sz = sizes.get(tuple(round(v, 2) for v in c[:4]), body_size)
            ct = c[4].strip()
            # 有些论文表格数据与正文同字号，靠「数字密度 + 表格标记」识别
            has_mark = bool(re.search(r"PCK|MPJPE|PA-|Setting|Method|Strategy|↑|↓|@", ct, re.I))
            nnums = len(re.findall(r"\d+\.?\d*", ct))
            toks = ct.split()
            digit_ratio = sum(1 for x in toks if re.search(r"\d", x)) / max(1, len(toks))
            if sz >= small_cut and not (has_mark and digit_ratio > 0.34):
                continue
            # 表格标记本身也算（如 "Task Prompt GCN Transformers" 表头）
            if not (has_mark or nnums >= 4 or sz < small_cut):
                continue
            members.append(c)
        if not members:
            continue
        members.sort(key=lambda m: m[1])
        ty0, ty1 = min(m[1] for m in members), max(m[3] for m in members)
        tx0, tx1 = min(m[0] for m in members), max(m[2] for m in members)
        clip = pymupdf.Rect(max(0, tx0 - 4), max(0, ty0 - 4),
                            min(w, tx1 + 4), min(h, ty1 + 6))
        try:
            png = page.get_pixmap(clip=clip, dpi=120).tobytes("png")
        except Exception:
            continue
        key = f"tab-{page_no}-{len(table_regions)}"
        # 第 5 位存表格原文，供排版层写入不可见文本层（数字可复制）
        table_text = "  ".join(c[4].strip().replace("\n", " ") for c in members)
        IMAGE_STORE[key] = (png, clip.width, clip.height, False, table_text)
        table_regions.append((ty0, ty1, tx0, tx1))
        raw.append((tx0, ty0, tx1, ty1, f"@@IMG:{key}", 0, 0))

    # 重新按阅读顺序整理（表格截图作为新块加入）
    full, left, right = [], [], []
    for b in raw:
        center = (b[0] + b[2]) / 2
        centered_top = abs(center - w / 2) < 0.08 * w and b[1] < 0.30 * h
        wide = ((b[2] - b[0]) > 0.72 * w
                or (b[0] < 0.12 * w and b[2] > 0.88 * w) or centered_top)
        if wide:
            full.append(b)
        elif center < w / 2:
            left.append(b)
        else:
            right.append(b)
    top = sorted([b for b in full if b[1] < 0.46 * h], key=lambda b: (b[1], b[0]))
    mid = sorted([b for b in full if b[1] >= 0.46 * h], key=lambda b: (b[1], b[0]))
    ordered = top + sorted(left, key=lambda b: (b[1], b[0])) + mid + \
        sorted(right, key=lambda b: (b[1], b[0]))

    out = []
    for b in ordered:
        raw_t = b[4]
        if raw_t.startswith("@@IMG:"):
            out.append(("image", raw_t[6:]))
            continue
        # 表格区域里的文字已被整块截图替代，逐行文本不再单独输出
        cx0, cy0, cx1, cy1 = b[:4]
        if any(cy0 >= t0 - 2 and cy1 <= t1 + 2 and
               min(cx1, x1) - max(cx0, x0) > 20 for t0, t1, x0, x1 in table_regions):
            continue
        sz = sizes.get(tuple(round(v, 2) for v in b[:4]), body_size)
        is_caption = bool(re.match(r"^(Figure|Fig\.|Table|Algorithm)\s*\d", raw_t.strip(), re.I))
        # 图内标签：字号明显小于正文，且是短标签/坐标刻度（不含句子标点），
        # 一律不翻译——它们属于插图本身，重排出来只会变成无意义的灰条。
        if sz < small_cut and not is_caption:
            tt = raw_t.strip()
            short_label = (len(tt) < 90 and not re.search(r"[.;:，。；：]\s", tt))
            bx0, by0, bx1, by1 = b[:4]
            inside = any(bx0 >= i0 - 2 and by0 >= j0 - 2 and
                         bx1 <= i1 + 2 and by1 <= j1 + 2
                         for i0, j0, i1, j1 in img_boxes)
            if inside or short_label:
                continue
        t = re.sub(r"\s*\n\s*", " ", raw_t)
        t = clean_text(re.sub(r"\s{2,}", " ", t).strip())
        if not t or len(t) < 6 or len(t) > 2600:
            continue
        # 插图内文字与公式碎片：PDF 里字符被拉开成 "C SI F e at ur e"，
        # 或 "Pf X" / "(7)" / "..." 之类。图片本身已单独保留，这些文本
        # 重排出来只会变成乱码，直接丢弃。
        toks = t.split()
        if len(toks) >= 3 and sum(1 for x in toks if len(x) <= 2) / len(toks) > 0.5:
            continue
        # 含数学符号的是公式块，必须保留原文，不能当成图内散字丢掉
        if (len(toks) >= 8
                and sum(1 for x in toks if len(x) == 1) / len(toks) > 0.25
                and not re.search(r"[=∈∑∫≈≤≥]", t)):
            continue
        if re.fullmatch(r"[\d\s\.\(\)\+\-=×/PfXKΣ⨁]+", t):
            continue
        # 数字密集行（表格数据/表头，无论有无 caption）：原样保留不翻译。
        # 这是普适规则——机翻会打乱列对齐、篡改数值，必须避免。
        ttoks = t.split()
        if len(ttoks) >= 4:
            digit_toks = sum(1 for x in ttoks if re.search(r"\d", x))
            if digit_toks / len(ttoks) >= 0.55:
                out.append(("formula", t))
                continue
        if SKIP_EXACT.match(t) or any(f.lower() in t.lower() for f in SKIP_FRAGMENTS):
            continue
        if re.fullmatch(r"[\d\sA-Za-z]{1,18}", t) and re.search(r"\b(?:Aug|Jan|Feb|Mar|Apr|Jun|Jul|Sep|Oct|Nov|Dec|20\d\d)\b", t):
            continue
        out.append((classify(t), t))
    return out


# ---------------------------------------------------------------- 翻译层
SYSTEM_PROMPT = """你是学术论文英译中专家。把给定的英文文本块翻译成简体中文学术论文语言。
硬性要求：
1. 忠实原意，语序自然流畅，用学术书面语，禁止逐词硬译和机翻腔。
2. 以下内容必须原样保留、不得翻译或改写：数学公式与符号、LaTeX、引用编号如 [2,18,26]、图表编号 Figure 1 / Table 2、单位（mm、m、fps、Hz）、URL、邮箱、以及模型/系统专有名（Transformer、Wi-Fi、CSI、Person-in-WiFi 3D、OpenPose、Azure Kinect 等）。
3. 专业术语严格按术语表统一，全文不得换词。
4. 人名按中文习惯音译并保留上标编号；机构名用地道中文译名。
5. 只输出译文本身，不要解释、不要加引号、不要输出原文。"""


def build_prompt(blocks, idx, batch):
    terms = "\n".join(f"  {k} → {v}" for k, v in GLOSSARY.items())
    prev_txt = blocks[idx - 1][1][:260] if idx > 0 else ""
    next_txt = blocks[min(idx + len(batch), len(blocks) - 1)][1][:260] if idx + len(batch) < len(blocks) else ""
    ctx = ""
    if prev_txt:
        ctx += f"\n【上文（仅供理解，不翻译）】{prev_txt}\n"
    if next_txt:
        ctx += f"\n【下文（仅供理解，不翻译）】{next_txt}\n"
    numbered = "\n".join(f"<{j + 1}> {t}" for j, t in enumerate(batch))
    return (f"{SYSTEM_PROMPT}\n\n【术语表】\n{terms}\n{ctx}\n"
            f"【待翻译文本块，共 {len(batch)} 块】\n{numbered}\n\n"
            f"输出格式严格为「<1> 译文」「<2> 译文」……每行一块，保留编号，"
            f"共 {len(batch)} 行，不要输出任何其他内容。")


def llm_call(prompt, base, key, model, timeout=120):
    url = base.rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.15, "max_tokens": 3000,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))["choices"][0]["message"]["content"]


# ------------------------------------------------- 免密钥 AI 精译（开源网关）
# Pollinations 匿名层：OpenAI 兼容、无需注册/API key，模型 openai-fast。
# 代价是按 IP 限速（约 45 秒 1 次），所以用大批量 + 共享上下文把请求数压到最低。
AI_BASE = os.environ.get("PDF2ZH_AI_BASE",
                         "https://text.pollinations.ai/openai/chat/completions")
AI_MODEL = os.environ.get("PDF2ZH_AI_MODEL", "openai-fast")
AI_MIN_INTERVAL = float(os.environ.get("PDF2ZH_AI_INTERVAL", "46"))
AI_BATCH_CHARS = int(os.environ.get("PDF2ZH_AI_CHARS", "12000"))
AI_BATCH_BLOCKS = int(os.environ.get("PDF2ZH_AI_BATCH", "16"))
_last_ai_call = [0.0]

# 多通道：不同服务商 / 不同模型各自独立限速，按 Doc2X 的思路并发。
# 本地只做解析/排版/图片/字体/缓存，只有「文本块 → 中文」这一步走 AI。
OVH_BASE = "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions"
FREE_CHANNELS = [
    ("ovh-gpt", OVH_BASE, "gpt-oss-120b", 32),
    ("ovh-llama", OVH_BASE, "Meta-Llama-3_3-70B-Instruct", 32),
    ("ovh-qwen", OVH_BASE, "Qwen2.5-VL-72B-Instruct", 32),
    ("ovh-mistral", OVH_BASE, "Mistral-Small-3.2-24B-Instruct-2506", 32),
    ("pollinations", AI_BASE, AI_MODEL, 46),
]
_channel_last = {}
_channel_cool = {}    # 通道名 -> 冷却截止时间戳
_channel_fails = {}   # 通道名 -> 连续 429/限流次数（成功后清零）
_state_lock = threading.Lock()


def healthy_channels(chans):
    """按健康度排序：未冷却、最近成功、少失败的通道优先。

    免密钥通道常按 IP 整体限速，某个端点连续 429 后短时间内其它同站端点
    也大概率不可用；把它们排后面可避免每块都白试数次（实测省下大量时间）。
    """
    now = time.time()
    with _state_lock:
        cool = dict(_channel_cool)
        fails = dict(_channel_fails)
    return sorted(chans, key=lambda c: (
        cool.get(c[0], 0) > now, fails.get(c[0], 0), cool.get(c[0], 0)))


def build_channels():
    """配了 key 就并发走付费/自有 OpenAI 兼容端点；否则用多条免密钥通道并发。"""
    key = os.environ.get("PDF2ZH_LLM_KEY", "").strip()
    if key:
        base = os.environ.get("PDF2ZH_LLM_BASE", "https://api.deepseek.com/v1")
        model = os.environ.get("PDF2ZH_LLM_MODEL", "deepseek-chat")
        n = max(1, int(os.environ.get("PDF2ZH_LLM_CONCURRENCY", "8")))
        chans = [(f"key-{i}", base.rstrip("/") + "/chat/completions", model, 1.0, key)
                 for i in range(n)]
    else:
        chans = [(a, b, c, d, "") for a, b, c, d in FREE_CHANNELS]
    with _state_lock:
        for name, _, _, _, _ in chans:
            _channel_last.setdefault(name, 0.0)
    return chans


def ai_call(prompt, timeout=180, retries=4):
    """调用免密钥 AI 接口；匿名层限速时按服务端给的秒数退避重试。"""
    body = json.dumps({
        "model": AI_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1, "max_tokens": 4096,
    }).encode("utf-8")
    for attempt in range(1, retries + 1):
        wait = AI_MIN_INTERVAL - (time.time() - _last_ai_call[0])
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(AI_BASE, data=body, headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (pdf2zh-local)",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                _last_ai_call[0] = time.time()
                return json.loads(r.read().decode("utf-8"))["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            _last_ai_call[0] = time.time()
            raw = e.read().decode("utf-8", "replace")
            secs = None
            m = re.search(r"Retry after (\d+)s", raw, re.I)
            if m:
                secs = int(m.group(1))
            hdr = e.headers.get("Retry-After")
            if hdr and hdr.isdigit():
                secs = int(hdr)
            if e.code in (402, 429) and secs and attempt < retries:
                print(f"  [AI 限速] 等待 {secs + 2}s 后重试（{attempt}/{retries}）", flush=True)
                time.sleep(secs + 2)
                continue
            raise RuntimeError(f"AI 接口 HTTP {e.code}: {raw[:200]}")
        except Exception as e:
            _last_ai_call[0] = time.time()
            if attempt < retries:
                print(f"  [AI 网络异常] {type(e).__name__}，5s 后重试（{attempt}/{retries}）", flush=True)
                time.sleep(5)
                continue
            raise
    raise RuntimeError("AI 接口重试次数用尽")


CITE_RE = re.compile(r"\[\s*\d+(?:\s*[,;]\s*\d+)*\s*\]")
NUMUNIT_RE = re.compile(r"\d[\d,.]*\s*(?:%|mm|cm|km|fps|Hz|GHz|ms|dB|mW)")
TAG_RE = re.compile(r"<\s*\d+\s*>")


def _norm_num(s):
    return "".join(s.split()).replace("，", ",").replace("；", ";").lower()


def clean_zh_prefix(en, zh):
    """剥离译文开头被 AI/机翻误带入的 PDF 页码等无关数字前缀（通用，不针对某篇）。

    判定：译文以「数字 + 空白」开头，且该数字既不是原文块的起始编号、
    也没有作为独立数值出现在原文块里 → 认定为页眉/页脚页码污染，剥离。
    原文自带的编号（1. Introduction / 2) Denoising / 表 3 ...）一律保留。
    """
    if not zh:
        return zh
    # 机翻有时把页码紧贴中文写在一起（「53身体分割的…」），故允许无空白；
    # 但只跟进中文，避免误伤「5 [36] …」这类文献编号。
    m = re.match(r"^(\d{1,3})\s*(?=[\u4e00-\u9fff])", zh)
    if not m:
        return zh
    num = m.group(1)
    src = en or ""
    if re.match(r"^\s*" + re.escape(num) + r"(?!\d)", src):
        return zh
    if re.search(r"(?<!\d)" + re.escape(num) + r"(?!\d)", src):
        return zh
    return zh[m.end():].lstrip()


def verify_translation(en, zh):
    """译文硬校验：中文占比、编号残留、引用编号与数值/单位守恒。"""
    if not zh:
        return False, "空译文"
    if TAG_RE.search(zh) or "\ufffd" in zh:
        return False, "残留编号标签或乱码字符"
    if len(re.findall(r"[\u4e00-\u9fff]", zh)) < 4 and len(zh) > 30:
        return False, "几乎没有中文"
    zh_cites = {_norm_num(c) for c in CITE_RE.findall(zh)}
    for c in CITE_RE.findall(en):
        if _norm_num(c) not in zh_cites:
            return False, f"引用编号丢失 {c}"
    zh_nums = {_norm_num(n) for n in NUMUNIT_RE.findall(zh)}
    for n in NUMUNIT_RE.findall(en):
        if _norm_num(n) not in zh_nums:
            return False, f"数值/单位丢失 {n}"
    if len(zh) > max(80, len(en) * 2.2):
        return False, "译文异常膨胀"
    return True, ""


def call_channel(ch, prompt, timeout=60, retries=2, max_tokens=4096):
    """单通道 OpenAI 兼容调用；每个通道独立节流，失败按服务端提示退避。"""
    name, url, model, interval, key = ch
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1, "max_tokens": max_tokens,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "User-Agent": "Mozilla/5.0 (pdf2zh-local)"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    for attempt in range(1, retries + 1):
        with _state_lock:
            if time.time() < _channel_cool.get(name, 0):
                raise RuntimeError(f"{name} 冷却中")
            wait = interval - (time.time() - _channel_last.get(name, 0.0))
        if wait > 0:
            time.sleep(wait)
        try:
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            with _state_lock:
                _channel_last[name] = time.time()
                _channel_cool.pop(name, None)
                _channel_fails[name] = 0
            content = data["choices"][0]["message"].get("content") or ""
            if not content:
                raise RuntimeError("空响应内容")
            return content
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            secs = 0
            m = re.search(r"Retry after (\d+)s", raw, re.I)
            if m:
                secs = int(m.group(1))
            elif e.code in (402, 429, 503):
                secs = max(30, int(interval))
            with _state_lock:
                _channel_last[name] = time.time()
                if e.code in (402, 429, 503):
                    n_fail = _channel_fails.get(name, 0) + 1
                    _channel_fails[name] = n_fail
                    # 连续限流逐级拉长冷却，避免每个块都重试同一批坏通道
                    _channel_cool[name] = time.time() + min(secs + 3 + 30 * (n_fail - 1), 300)
            if e.code in (402, 429, 503) and attempt < retries:
                time.sleep(min(secs + 2, 25))
                continue
            raise RuntimeError(f"{name} HTTP {e.code}: {raw[:160]}")
        except Exception:
            with _state_lock:
                _channel_last[name] = time.time()
            if attempt < retries:
                time.sleep(3)
                continue
            raise
    raise RuntimeError(f"{name} 重试次数用尽")


def probe_channels(chans):
    """先探一遍，只让当前可用的通道进并发池；避免限流通道反复重试拖死整篇。"""
    def probe(ch):
        try:
            if call_channel(ch, "Reply with OK only.", timeout=15, retries=1).strip():
                return ch
        except Exception:
            return None
        return None
    with ThreadPoolExecutor(max_workers=len(chans)) as pool:
        ok = [c for c in pool.map(probe, chans) if c]
    print(f"  通道探测：{len(ok)}/{len(chans)} 可用 -> {', '.join(c[0] for c in ok)}", flush=True)
    return ok


def ai_translate_all(blocks, todo, remember, save_premium):
    """多通道并发精译 + 逐块硬校验 + 不合格单块精修；返回仍未达标的块。"""
    chans = build_channels()   # 惰性冷却，不做主动探测以免浪费匿名配额

    def run_round(items, per_batch, rnd):
        q = queue.Queue()
        for k in range(0, len(items), per_batch):
            q.put(items[k:k + per_batch])
        bad, bad_lock = [], threading.Lock()

        def worker(ch):
            while True:
                try:
                    b = q.get_nowait()
                except queue.Empty:
                    return
                prompt = build_prompt(blocks, b[0][0], [t for _, t in b])
                try:
                    res = parse_llm_reply(call_channel(ch, prompt), len(b))
                    for j, (i, t) in enumerate(b):
                        zh = res.get(j, "")
                        good, why = verify_translation(t, zh)
                        if good:
                            with _state_lock:
                                remember(t, zh)
                        else:
                            with bad_lock:
                                bad.append((i, t))
                            if rnd == 0:
                                print(f"  [译文校验] {why}，稍后精修: {t[:60]}", flush=True)
                except Exception as e:
                    print(f"  [{ch[0]} 失败] {type(e).__name__}: {str(e)[:120]}", flush=True)
                    with bad_lock:
                        bad.extend(b)
                    q.task_done()
                    return          # 该通道本轮退场，剩余批次留给精修轮
                q.task_done()
                print(f"  通道 {ch[0]} 完成一批，剩余 {q.qsize()} 批", flush=True)

        with ThreadPoolExecutor(max_workers=len(chans)) as pool:
            list(pool.map(worker, chans))
        with _state_lock:
            save_premium()          # 每轮落盘，长任务中断不丢译文
        print(f"  本轮未达标 {len(bad)} 块", flush=True)
        return bad

    pending = run_round(todo, AI_BATCH_BLOCKS, 0)
    for rnd in (1, 2):
        if not pending:
            break
        print(f"  精修第 {rnd} 轮：{len(pending)} 块（单块上下文重译，耗时换质量）", flush=True)
        pending = run_round(pending, 1, rnd)
    return pending


def make_batches(todo):
    """按字符预算 + 块数上限分批，保证 prompt 不超过匿名层 16000 字符上限。"""
    batches, cur, size = [], [], 0
    for item in todo:
        n = len(item[1]) + 16
        if cur and (size + n > AI_BATCH_CHARS or len(cur) >= AI_BATCH_BLOCKS):
            batches.append(cur)
            cur, size = [], 0
        cur.append(item)
        size += n
    if cur:
        batches.append(cur)
    return batches


def parse_llm_reply(text, n):
    found = re.findall(r"<\s*(\d+)\s*>\s*(.*?)(?=<\s*\d+\s*>|$)", text, re.S)
    out = {}
    for k, v in found:
        out[int(k) - 1] = re.sub(r"\s+", " ", v).strip()
    if len(out) < n:  # 模型没按格式来，退化为按行切
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        for i, l in enumerate(lines[:n]):
            out.setdefault(i, re.sub(r"^<\d+>\s*", "", l))
    return out


def bing_translate(text):
    from pdf2zh.translator import BingTranslator
    if not hasattr(bing_translate, "_t"):
        bing_translate._t = BingTranslator("en", "zh", "", ignore_cache=True)
    return bing_translate._t.do_translate(text)


def norm_key(s):
    """归一化：去掉空格、标点、连字符断词，用于跨解析器匹配同一文本块。"""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", s.lower())


def lookup(t, cache):
    n = norm_key(t)
    # 短块只做精确匹配：前缀匹配会把 "Trans."(norm=trans) 误命中
    # 长文本 "transformer..." 的前缀，导致译文牛头不对马嘴。
    # 实测 DT-Pose 图内标签就因此整页出现「Trans. → Transformer」错配。
    probes = (n, t) if len(n) < 48 else (n, n[:70], n[:50], t)
    for probe in probes:
        if cache.get(probe):
            return cache[probe]
    # 两个解析器的块粒度不同：本地一个长块可能覆盖参考里的多个块。
    # 按它们在长块中出现的顺序，把对应译文拼回来。
    if len(n) >= 40:
        hits = [(n.find(k), len(k), v) for k, v in cache.items()
                if len(k) >= 40 and k in n]
        if hits:
            hits.sort(key=lambda x: (x[0], -x[1]))
            seen, parts = set(), []
            for _, _, v in hits:
                if v not in seen:
                    seen.add(v)
                    parts.append(v)
            return " ".join(parts)
        for k, v in cache.items():
            if len(k) >= 40 and n in k:
                return v
    return ""


def translate_blocks(blocks, engine, cache_path, premium_path, workers=3):
    cache = {}
    for p in (cache_path, premium_path):   # 后加载的精译库优先
        if p and Path(p).exists():
            try:
                cache.update(json.loads(Path(p).read_text(encoding="utf-8")))
            except Exception:
                pass
    premium = {}
    if premium_path and Path(premium_path).exists():
        try:
            premium = json.loads(Path(premium_path).read_text(encoding="utf-8"))
        except Exception:
            pass
    todo = [(i, t) for i, (k, t) in enumerate(blocks)
            if k not in ("formula", "meta", "image") and not lookup(t, cache)]
    print(f"共 {len(blocks)} 块，需翻译 {len(todo)} 块（缓存命中 {len(blocks) - len(todo)}）", flush=True)

    key = os.environ.get("PDF2ZH_LLM_KEY", "")
    base = os.environ.get("PDF2ZH_LLM_BASE", "https://open.bigmodel.cn/api/paas/v4")
    model = os.environ.get("PDF2ZH_LLM_MODEL", "glm-4-flash")
    use_llm = engine == "llm"          # 手动指定时才用旧的串行 key 通道
    use_ai = engine == "ai"            # 显式要求 AI 精译时才走限速通道
    use_fast = engine in ("fast", "auto")
    if engine == "llm" and not key:
        print("[错误] 指定 llm 引擎但未设置 PDF2ZH_LLM_KEY", flush=True)
        return [(k, t, "") for k, t in blocks]

    def remember(t, zh):
        """AI 精译写入精译库（归一化 key），普通缓存写原文 key。"""
        cache[t] = zh
        n = norm_key(t)
        premium[n] = zh
        premium[n[:70]] = zh

    def save_premium():
        """增量落盘：长任务中途被打断也不丢已完成的精译。"""
        if premium_path and premium:
            try:
                Path(premium_path).write_text(
                    json.dumps(premium, ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception as e:
                print(f"  [警告] 精译缓存写入失败: {e}", flush=True)

    if use_llm and todo:
        # 批量：每批 4 块，共享上下文，请求数降到 1/4
        batches = [todo[i:i + 4] for i in range(0, len(todo), 4)]
        done = 0
        with ThreadPoolExecutor(max_workers=min(workers, 3)) as pool:
            futs = {}
            for b in batches:
                futs[pool.submit(llm_call, build_prompt(blocks, b[0][0], [t for _, t in b]), base, key, model)] = b
            for fu in as_completed(futs):
                b = futs[fu]
                try:
                    res = parse_llm_reply(fu.result(), len(b))
                    for j, (i, t) in enumerate(b):
                        if res.get(j):
                            cache[t] = res[j]
                except Exception as e:
                    print(f"  [LLM 失败] {type(e).__name__}: {str(e)[:110]}", flush=True)
                done += 1
                if done % 5 == 0 or done == len(batches):
                    print(f"  批次进度 {done}/{len(batches)}", flush=True)
    elif use_ai and todo:
        # 多通道并发精译：本地负责解析/排版/图片/字体/缓存，AI 只做块级翻译。
        chans = build_channels()
        paid = bool(os.environ.get("PDF2ZH_LLM_KEY", "").strip())
        print(f"AI 精译：{len(todo)} 块 / 每批最多 {AI_BATCH_BLOCKS} 块，"
              f"{len(chans)} 条{'付费并发' if paid else '免密钥并发'}通道；"
              f"逐块硬校验 + 不合格单块精修，耗时换质量。", flush=True)
        pending = ai_translate_all(blocks, todo, remember, save_premium)
        if pending:
            print(f"  [错误] {len(pending)} 块经 2 轮精修仍未达标，本次不产出降级 PDF。", flush=True)
        save_premium()
    elif use_fast and todo:
        # 默认快速通道：本地负责符号/图片/排版，翻译只补未命中缓存的块。
        # 配了付费 key 就自动升级为高并发 AI 精译（不限速，质量更好）。
        if os.environ.get("PDF2ZH_LLM_KEY", "").strip():
            print("检测到付费 key：走高并发 AI 精译通道（本地仍负责解析与排版）", flush=True)
            pending = ai_translate_all(blocks, todo, remember, save_premium)
            if pending:
                print(f"  [错误] {len(pending)} 块精译未达标，本次不产出降级 PDF。", flush=True)
            save_premium()
        else:
            print(f"快速翻译：{len(todo)} 块（缓存命中 {len(blocks) - len(todo)}），"
                  f"并发 6；符号/图片/排版由本地排版层保证。", flush=True)
            done = 0
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = {pool.submit(bing_translate, t): (i, t) for i, t in todo}
                for fu in as_completed(futs):
                    _, t = futs[fu]
                    try:
                        r = fu.result()
                        if r:
                            cache[t] = r
                    except Exception:
                        pass
                    done += 1
                    if done % 20 == 0:
                        print(f"  进度 {done}/{len(todo)}", flush=True)
    elif engine == "bing" and todo:
        # 段落级机翻（仅手动指定 --engine bing，默认链路绝不回退）
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {pool.submit(bing_translate, t): (i, t) for i, t in todo}
            for fu in as_completed(futs):
                _, t = futs[fu]
                try:
                    r = fu.result()
                    if r:
                        cache[t] = r
                except Exception:
                    pass

    if cache_path and todo:
        Path(cache_path).write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    out = []
    for k, t in blocks:
        zh = "" if k in ("formula", "meta", "image") else lookup(t, cache)
        out.append((k, t, zh))
    return out


# ---------------------------------------------------------------- 排版层
def register_fonts(page):
    """每页注册嵌入字体。PyMuPDF 的自定义字体是按页生效的。"""
    for name, path in FONT_PATHS.items():
        page.insert_font(fontname=name, fontfile=path)


def insert_rich(page, x, y, text, size, color, bold=False):
    """按字符选字体：中文走宋体，拉丁/数字走 Times，Times 缺字形的符号走 Cambria Math。

    不替换、不改写任何符号，保证 ∈ ∑ × λ 91.7mm [2,18] 原样显示且可被复制。
    """
    segs = []
    for ch in text:
        if ord(ch) > 0x2E80:
            font = "cbzh"
        elif ord(ch) > 0xFF:
            # 内置字体只编码 WinAnsi，∈ λ ∑ 这类会直接丢字。交给嵌入的
            # Cambria Math，字符原样保留且可复制。
            font = "cben"
        else:
            font = "tibo" if bold else "tiro"
        if segs and segs[-1][0] == font:
            segs[-1][1] += ch
        else:
            segs.append([font, ch])
    for font, s in segs:
        # 纯空白行不写：MuPDF 的 insert_text 对「splitlines 后为空」的串会 raise
        # ValueError: max() iterable argument is empty，虽然被它自己吞掉，
        # 但每跑一篇都在日志里甩一段假 traceback，看起来像引擎坏了。
        if s.strip():
            page.insert_text((x, y), s, fontname=font, fontsize=size, color=color)
        is_cjk = font == "cbzh"
        x += sum(char_width(c, ZH_FONT if is_cjk else EN_FONT, size) for c in s)


TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'.,;:%()\[\]/$&+*=<>-]*|\s+|.", re.S)
NO_LINE_START = "。，、；：！？）】」』.,;:)]}%"


def text_lines(text, size, bold, width, first_indent=0):
    """英文按单词换行、中文按字换行；中文标点不落在行首。"""
    def tw(s):
        return sum(size if ord(c) > 0x2E80 else char_width(c, EN_FONT, size)
                   for c in s)

    lines, cur, cur_w = [], "", 0.0
    for tok in TOKEN_RE.findall(text):
        w = tw(tok)
        avail = width - (first_indent if not lines else 0)
        if cur and cur_w + w > avail:
            if tok.isspace():
                continue
            if tok in NO_LINE_START and len(cur) > 1:
                carry = cur[-1]
                lines.append(cur[:-1].rstrip())
                cur = carry + tok
                cur_w = tw(cur)
            else:
                lines.append(cur.rstrip())
                cur, cur_w = tok, w
        else:
            cur += tok
            cur_w += w
    if cur.strip():
        lines.append(cur.rstrip())
    return lines or [""]


def build_pdf(pairs, out_pdf, label, src_doc=None):
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    register_fonts(page)
    y = 72.0
    pageno = 1

    def newpage():
        nonlocal page, y, pageno
        page.insert_text((PAGE_W / 2 - 3, PAGE_H - 42), str(pageno),
                         fontname=EN_FONT, fontsize=10, color=INK)
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        register_fonts(page)
        y = 72.0
        pageno += 1

    expected_images = sum(1 for k, _, _ in pairs if k == "image")
    inserted_images = 0
    bad_images = []

    for kind, en, zh in pairs:
        if kind == "image":
            img = IMAGE_STORE.get(en)
            if img:
                if len(img) == 4 or (len(img) == 5 and isinstance(img[0], bytes)):
                    # 表格截图：(png, w, h, fullpage, [原文文本])
                    png, iw, ih, fullpage = img[:4]
                    hidden_text = img[4] if len(img) == 5 else ""
                else:                      # 原图懒加载：(None, xref, w, h, fullpage, bbox, pageno)
                    _, xref, iw, ih, fullpage, bbox, pageno = img
                    hidden_text = ""
                    png = None
                    if xref:
                        try:
                            raw = src_doc.extract_image(xref)
                            if raw and raw.get("image"):
                                # jpeg/png 原始字节可直接 insert_image，无需重编码
                                png = raw["image"]
                        except Exception:
                            png = None
                    if png is None and src_doc is not None:  # 兜底按原页截图，绝不丢图
                        try:
                            src_page = src_doc[pageno]
                            png = src_page.get_pixmap(
                                clip=pymupdf.Rect(*bbox), dpi=150).tobytes("png")
                        except Exception:
                            png = None
                    if png is None:
                        bad_images.append((en, "图片解码失败"))
                        continue
                max_h = 420 if fullpage else 300
                scale = min(BOX_W / iw, max_h / ih, 1.0)
                dw, dh = iw * scale, ih * scale
                if y + dh + 14 > BOTTOM and y > 100:
                    newpage()
                rect = pymupdf.Rect(LEFT + (BOX_W - dw) / 2, y,
                                    LEFT + (BOX_W + dw) / 2, y + dh)
                try:
                    page.insert_image(rect, stream=png)
                except Exception:
                    try:
                        pix = pymupdf.Pixmap(png)
                        if pix.n > 4:
                            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                        page.insert_image(rect, stream=pix.tobytes("png"))
                    except Exception as e:
                        bad_images.append((en, str(e)[:100]))
                        continue
                # 表格图写不可见文本层：数字/表头可复制（render_mode=3）
                if hidden_text:
                    # 按原文块分段写，避免单行溢出页面被裁剪
                    for li, seg in enumerate(hidden_text.split("  ")[:40]):
                        if not seg.strip():
                            continue
                        try:
                            page.insert_text((rect.x0 + 2, rect.y0 + 7 + li * 7),
                                             seg[:200], fontname=EN_FONT,
                                             fontsize=5, color=INK, render_mode=3)
                        except Exception:
                            pass
                inserted_images += 1
                y += dh + 14
            else:
                bad_images.append((en, "图片数据缺失"))
            continue
        en, zh = clean_text(en), clean_text(zh)
        is_title = kind in ("section", "title")
        size = TITLE_SIZE if is_title else SIZE
        lh = TITLE_LH if is_title else LH
        bold = is_title
        e_lines = text_lines(en, size, bold, BOX_W, first_indent=20 if kind == "body" else 0)
        z_lines = text_lines(zh, size, bold, BOX_W - 28) if zh else []
        # 原文块逐行流动、允许自然跨页（Doc2X 也是这样），
        # 不要整块搬到下一页，否则页底会留一大片空白。
        # 译文灰框是整体绘制，放不下时才单独换页。
        # 原文块：段首缩进 20pt
        for j, ln in enumerate(e_lines):
            if y + lh > BOTTOM:
                newpage()
            insert_rich(page, LEFT + (20 if (j == 0 and kind == "body") else 0),
                        y + size + 1, ln, size, INK, bold)
            y += lh
        y += 7
        # 译文块：浅灰底框 + 内缩文字
        if z_lines:
            box_h = len(z_lines) * lh + 2 * PAD
            if y + box_h > BOTTOM:
                newpage()
            page.draw_rect(pymupdf.Rect(LEFT, y, RIGHT, y + box_h),
                           color=None, fill=GREY_BG, width=0)
            yy = y + PAD
            for ln in z_lines:
                if yy + lh > BOTTOM + 30:
                    break
                insert_rich(page, ZH_X, yy + size + 1, ln, size, INK, bold)
                yy += lh
            y += box_h + 12
        else:
            y += 4
    page.insert_text((PAGE_W / 2 - 3, PAGE_H - 42), str(pageno),
                     fontname=EN_FONT, fontsize=10, color=INK)
    # 图片守恒：任何一张没插进去就不出 PDF，避免悄悄丢图
    if bad_images or inserted_images != expected_images:
        doc.close()
        raise RuntimeError(
            f"图片守恒失败：应保留 {expected_images} 张，实际插入 {inserted_images} 张；"
            f"失败明细 {bad_images[:3]}")
    print(f"  图片保留 {inserted_images}/{expected_images}", flush=True)
    # 只保留实际用到的字形，避免每页重复嵌入整套宋体导致体积暴涨
    try:
        doc.subset_fonts()
    except Exception:
        pass
    doc.save(str(out_pdf), garbage=3, deflate=True)
    doc.close()
    return out_pdf


def build_html(pairs, out_html, label):
    esc = lambda s: (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    parts = ["<!doctype html><html lang='zh'><meta charset='utf-8'>",
             "<style>body{max-width:820px;margin:36px auto;font:15px/1.85 'Segoe UI',sans-serif;color:#222}"
             ".u{margin:0 0 18px}.en{padding:2px 0}.zh{background:#f0f0f0;padding:9px 14px;border-radius:3px;margin-top:7px}"
             "h2,h3{margin:16px 0 4px}.u:hover .zh{background:#e6ecf5}</style>",
             f"<h1>{esc(label)} · 块级双语对照</h1>"]
    import base64
    for k, en, zh in pairs:
        if k == "image":
            img = IMAGE_STORE.get(en)
            if img:
                b64 = base64.b64encode(img[0]).decode()
                parts.append(f"<div class='u'><img src='data:image/png;base64,{b64}' "
                             "style='max-width:100%;border:1px solid #ddd'></div>")
            continue
        tag = "h2" if k in ("section", "title") else "div"
        parts.append(f"<div class='u'><{tag} class='en'>{esc(en)}</{tag}>")
        if zh:
            parts.append(f"<div class='zh'>{esc(zh)}</div>")
        parts.append("</div>")
    parts.append("</html>")
    Path(out_html).write_text("".join(parts), encoding="utf-8")
    return out_html


# ---------------------------------------------------------------- CLI
def parse_pages(spec, total):
    if spec.lower() == "all":
        return list(range(1, total + 1))
    out = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), min(int(b), total) + 1))
        elif part:
            out.append(int(part))
    return sorted(set(p for p in out if 1 <= p <= total))


def make_preview(pdf_path, png_path, pages=2):
    from PIL import Image
    d = pymupdf.open(str(pdf_path))
    ims = []
    for i in range(min(pages, d.page_count)):
        pix = d[i].get_pixmap(dpi=95)
        ims.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    d.close()
    if not ims:
        return None
    c = Image.new("RGB", (sum(i.width for i in ims), max(i.height for i in ims)), "white")
    x = 0
    for im in ims:
        c.paste(im, (x, 0)); x += im.width
    c.save(str(png_path))
    return png_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("-o", "--output", default=".")
    ap.add_argument("-p", "--pages", default="all")
    ap.add_argument("-t", "--threads", type=int, default=3)
    ap.add_argument("--engine", choices=["fast", "auto", "ai", "llm", "bing", "cache"], default="fast")
    ap.add_argument("--label", default="bilingual")
    # 兼容桌面拖放入口传的参数；默认只输出 PDF
    ap.add_argument("--no-preview", action="store_true")
    ap.add_argument("--order", choices=["en-first", "zh-first"], default="en-first")
    ap.add_argument("--html", action="store_true", help="额外输出网页版")
    ap.add_argument("--preview", action="store_true", help="额外输出预览图（调试用）")
    args = ap.parse_args()

    src = Path(args.pdf).resolve()
    outdir = Path(args.output).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    base = Path(__file__).resolve().parent
    doc = pymupdf.open(str(src))
    pages = parse_pages(args.pages, doc.page_count)
    blocks = []
    for pno in pages:
        blocks.extend(extract_blocks(doc[pno - 1], pno))
    # doc 保持打开：build_pdf 阶段要用它懒加载原始图片字节
    print(f"原文 {len(pages)} 页 → {len(blocks)} 个文档块", flush=True)
    if not blocks:
        return 1

    premium = base / "premium-cache.json"
    cache = base / "translation-cache-docs.json"
    pairs = translate_blocks(blocks, args.engine, cache, premium, args.threads)
    ok = sum(1 for _, _, z in pairs if z)
    print(f"译文完成 {ok}/{len(pairs)} 块", flush=True)
    # 绝不静默降级：正文本块必须有 AI 精译（或精译缓存命中），否则拒绝出 PDF。
    missing = [(k, t) for k, t, z in pairs
               if k not in ("formula", "meta", "image") and not z]
    if missing:
        print(f"[错误] 仍有 {len(missing)} 块没有 AI 译文，拒绝生成机翻 PDF。", flush=True)
        for k, t in missing[:5]:
            print(f"    [{k}] {t[:90]}", flush=True)
        print("请检查网络/接口状态后重试；已完成的译文已存入精译缓存，重试不会重复计费。", flush=True)
        return 2

    stem = src.stem
    pdf_path = build_pdf(pairs, outdir / f"{stem}-{args.label}.pdf", stem, src_doc=doc)
    print(f"  {pdf_path.name}  {pdf_path.stat().st_size / 1024:.0f} KB")
    if args.html:
        html_path = build_html(pairs, outdir / f"{stem}-{args.label}.html", stem)
        print(f"  {html_path.name}")
    if args.preview:
        png = make_preview(pdf_path, outdir / f"{stem}-{args.label}-preview.png")
        if png:
            print(f"  {Path(png).name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
