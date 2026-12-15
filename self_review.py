"""成品自查：把成品和原文摆在一起挑毛病，输出 self-review.md。

final_check 只管「守恒/排版」这类能用几何和字符数验的东西；译文本身是不是
人话它验不出来——Wi-Mesh 那一版六项全 PASS，可成品里有「模型 然后在……
中测试它」「环境略差……0 m」这种碎片，人一眼就知道不对，机器却判 PASS。
所以流程末尾再加一道内容自查：本地规则先筛可疑块，可疑的再交给大模型判
「碎片 / 完整」，最后按页列出问题清单，供改代码用。

用法：python self_review.py <原文.pdf> <成品.pdf> [-o 目录]
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_fidelity as M  # noqa: E402  （复用 AI 通道与术语表）

ZH = re.compile(r"[\u4e00-\u9fff]")
EN_WORD = re.compile(r"[A-Za-z][A-Za-z\-]{1,}")


def zh_blocks(pdf, src=None):
    """成品里所有含中文的文字块（页码, bbox, 文本, 原文同位置文本）。"""
    out = []
    doc = pymupdf.open(pdf)
    sdoc = pymupdf.open(src) if src else None
    for pno, page in enumerate(doc, 1):
        ref = sdoc[pno - 1] if sdoc and pno <= len(sdoc) else None
        for b in page.get_text("dict")["blocks"]:
            if b["type"] != 0:
                continue
            t = " ".join("".join(s["text"] for s in l["spans"]) for l in b["lines"])
            t = t.strip()
            if not (t and ZH.search(t)):
                continue
            src_t = ""
            if ref is not None:
                x0, y0, x1, y1 = b["bbox"]
                # 译文灰框贴在原英文下方，往上多看一点才能取到对应原文
                clip = pymupdf.Rect(x0 - 2, max(0, y0 - 16), x1 + 2, y1 + 3)
                try:
                    src_t = " ".join(ref.get_text("text", clip=clip).split())
                except Exception:
                    src_t = ""
            out.append((pno, [round(v, 1) for v in b["bbox"]], t, src_t))
    doc.close()
    if sdoc:
        sdoc.close()
    return out


def is_label(src_t):
    """原文同位置只是表头/行标签这类短标签时，短译文不算碎片。"""
    if not src_t or len(src_t) > 60:
        return False
    if re.search(r"[.?!]|。|？|！", src_t):
        return False
    return len(EN_WORD.findall(src_t)) <= 7


def mark_suspect(t, src_t=""):
    """本地规则：一眼可疑的地方，返回 (理由列表, 是否高危)。

    硬伤（省略号、句尾只剩一两个字、译文结构损坏）直接判高危；
    「块过短且未收句」只是可疑——章节标题本来就短（"可微 3D 高斯泼溅"、
    "逐场景误差指标"），大模型判「完整」就不该算高危，否则报告全是噪声。
    """
    why, bad = [], False
    hard = False
    label = is_label(src_t)
    if t.count("……") >= 1 or "......" in t or re.search(r"…\s*。?$", t):
        why.append("出现省略号（多半是被切断的碎片）")
        bad = True
        hard = True
    if len(t) <= 12 and not t.endswith(("。", "：", "）", ")", "？", "！", "、", "，", "；")):
        # 章节标题本来就短（「摘要」「4.4 人体图像提取」），不能当碎片。
        # 只有既短、又不是编号/无标点标题的，才可能是被切断的半句话。
        if not (re.match(r"(?:[0-9]+(?:\.[0-9]+)*|[A-Z]|[一二三四五六七八九十]+[、.])", t)
                or len(t) <= 6 or label):
            why.append("块过短且未收句（像是被切断的碎片）")
            bad = True          # 可疑而非硬伤：大模型判「完整」就不算高危
    zh_n = len(ZH.findall(t))
    en_n = len(EN_WORD.findall(t))
    if zh_n and en_n >= 3 and en_n * 2 >= zh_n:
        why.append(f"中英混排（英文词 {en_n} / 汉字 {zh_n}）")
    if re.search(r"[，。][\u4e00-\u9fff]{1,2}。$", t):
        why.append("句尾只剩一两个字")
        bad = True
        hard = True
    if M._broken_zh(t):
        why.append("译文结构损坏（引用重复粘贴 / 括号失衡）")
        bad = True
        hard = True
    return why, bad, hard


JUDGE_PROMPT = """下面是从论文英译中成品里抽出来的中文译文块，每块前面有编号。
请判断每一块是不是「碎片」：即句子被截断、明显缺主语/谓语、只剩半句话、
读下来不成句。正常的完整译文算「完整」。

只输出每行一条，形如「编号 碎片」或「编号 完整」，不要 JSON、不要解释：

{blocks}"""


def ai_judge(suspects, workers=8, batch=12):
    """把可疑块交给大模型判「碎片/完整」。返回 {下标: (判定, 理由)}。"""
    chans = M._ai_channels()
    if not chans or not suspects:
        return {}
    verdicts = {}
    for start in range(0, len(suspects), batch):
        part = suspects[start:start + batch]
        blocks = "\n".join(f"{start + k}. {s['text'][:300]}" for k, s in enumerate(part))
        try:
            raw = M.M.call_channel(chans[0], JUDGE_PROMPT.format(blocks=blocks),
                                   timeout=120, retries=1).strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
            # 模型输出格式放宽成「编号 碎片/完整」逐行，比 JSON 稳得多
            # （它经常把 key 也加引号、漏逗号，一格坏掉整批判定就没了）。
            for line in raw.splitlines():
                m = re.match(r"\s*(\d+)\s*[.、:：,，]?\s*(碎片|完整)", line)
                if not m:
                    continue
                i = int(m.group(1))
                if 0 <= i < len(suspects):
                    verdicts[i] = (m.group(2), "")
        except Exception as e:
            print(f"  [自查] 模型判定失败（跳过这批）：{e}", flush=True)
    return verdicts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("-o", "--outdir", default="")
    args = ap.parse_args()
    src, out = Path(args.src), Path(args.out)
    outdir = Path(args.outdir) if args.outdir else out.parent

    blocks = zh_blocks(out, src)
    suspects = []
    for pno, bbox, t, src_t in blocks:
        why, bad, hard = mark_suspect(t, src_t)
        if why:
            suspects.append({"pno": pno, "bbox": bbox, "text": t, "src": src_t,
                             "why": why, "bad": bad, "hard": hard})
    print(f"成品中文块 {len(blocks)} 个，本地规则命中可疑 {len(suspects)} 个", flush=True)
    verdicts = ai_judge(suspects)
    frag = [s for k, s in enumerate(suspects)
            if (verdicts.get(k, ("", ""))[0] == "碎片") or s.get("hard")]
    print(f"其中判为碎片/高危 {len(frag)} 个", flush=True)

    md = [f"# 成品自查：{out.name}", "",
          f"- 原文：`{src.name}`", f"- 成品：`{out.name}`",
          f"- 成品中文块 {len(blocks)} 个，规则命中可疑 {len(suspects)} 个，"
          f"判为碎片/高危 {len(frag)} 个", "",
          "## 问题清单（按页）", ""]
    if not frag:
        md.append("本轮未发现碎片化译文。")
    for s in frag:
        ai = verdicts.get(suspects.index(s), ("", ""))
        md += [f"### p{s['pno']}  bbox={s['bbox']}", "",
               f"- 判定：{ai[0] or '（规则命中）'}{'，' + ai[1] if ai[1] else ''}",
               f"- 命中规则：{'；'.join(s['why'])}",
               f"- 原文：{s['src'][:200] or '（取不到）'}",
               f"- 译文：{s['text'][:300]}", ""]
    md += ["## 计数", "",
           "| 页码 | 可疑块 |", "| --- | --- |"]
    by = {}
    for s in suspects:
        by[s["pno"]] = by.get(s["pno"], 0) + 1
    for pno in sorted(by):
        md.append(f"| {pno} | {by[pno]} |")

    path = outdir / f"{out.stem}-self-review.md"
    path.write_text("\n".join(md), encoding="utf-8")
    print(f"自查清单：{path}", flush=True)
    return 0 if not frag else 1


if __name__ == "__main__":
    sys.exit(main())
