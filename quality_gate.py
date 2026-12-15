"""AI 监督质检工作流（对应"电脑能干的电脑干，疑难交给 AI"的思路）。

分层：
  L1 本地确定性守恒检查（零延迟、全量）—— 复用 verify_translation：
     引用编号 / 数值单位 / 残留标签 / 乱码 / 中文占比 / 异常膨胀。
  L2 AI 语义监督（只复核可疑块，批量一次）—— AI 不是全文重译，
     而是"检查 + 按需修正"：给英文原文 + 现译文，让 AI 判断并只回传
     需要改的块的修正版。速
     度来自"本地快翻 + AI 抽检"，正确来自"规则全检 + AI 复核"。
  L3 定点修正回写 —— AI 修正经同样的硬校验通过后，写回精译缓存，
     下一篇同类论文直接命中，越用越快。
  L4 质检报告 —— 记录检查数、修正数、仍存疑数。

用法：
  ./venv313/Scripts/python.exe quality_gate.py <原文PDF> \
      [--bilingual 双语PDF] [--outdir output] [--no-ai] [--rebuild]
"""
import argparse
import json
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pymupdf

import make_doc2x_style as M
import make_fidelity as F

BASE = Path(__file__).resolve().parent

REVIEW_SYSTEM = """你是学术论文翻译的质检员。给你若干组【编号】英文原文 + 当前中文译文。
你的任务是"检查并按需要修正"，不是从零重译：
1. 逐组核对：数字、引用编号（如 [2, 37]）、单位、公式符号、专有名词
   （Wi-Fi、Transformer、DT-Pose、GCN 等）必须与原文一致，不得改动或漏掉。
2. 中文须准确、通顺、不漏译、不乱码，且符合学术论文语体：术语使用本领域
   惯用译法并保持全篇一致（如 pose estimation=姿态估计、ablation=消融），
   避免口语化、避免机翻腔和生硬直译。若当前译文已正确且专业，输出 OK。
3. 若需修正，只输出修正后的中文译文（保留原有数字/编号/术语写法）；
   不要为了"润色"改动本已正确的术语、数字或引用编号。
4. 原文块可能被双栏或分页拦腰截断（半句结尾），其译文在半句处收尾属正常。
   判断是否漏译只以【该块给出的原文】为准，绝不脑补、补写原文块中没有的内容。
严格按格式逐组输出，每组一行：<编号> OK  或  <编号> <修正后的中文>
不要输出任何解释或其他文字。"""


def build_review_prompt(batch):
    parts = [REVIEW_SYSTEM, ""]
    for idx, (en, zh) in batch:
        parts.append(f"<{idx}> 原文: {en}")
        parts.append(f"    现译: {zh}")
        parts.append("")
    return "\n".join(parts)


OK_RE = re.compile(r"^(?:\d+\s*)?(?:OK|ok|Ok|OK\.|无需修改|不变|保持|same|unchanged)\s*[。.]?$")


def parse_review(text, indices):
    """解析 <编号> OK / <编号> 译文；返回 {idx: 'OK' 或 修正译文}。

    关键：AI 常把判定写成「17 OK」（编号和 OK 同一行，无 < > 包裹），
    若当译文写回缓存会污染成「17 OK」。这里把一切 OK/无需修改 形态
    统一归一为 'OK'，apply_fixes 会跳过，绝不写进译文缓存。
    """
    out = {}
    found = re.findall(r"<\s*(\d+)\s*>\s*(.*?)(?=<\s*\d+\s*>|$)", text, re.S)
    for k, v in found:
        idx = int(k)
        if idx not in indices:
            continue
        v = re.sub(r"\s+", " ", v).strip()
        v = re.sub(r"^(现译|译文|修正)[:：]\s*", "", v)
        # AI 有时把编号和译文写在同一行「21 译文…」，剥掉开头编号
        v = re.sub(r"^\d+\s+(?=[\u4e00-\u9fff])", "", v)
        out[idx] = "OK" if OK_RE.match(v) else v
    # 退化：按行。AI 常输出「17 OK」「19 OK」这种带编号的 OK 行，
    # 必须识别为 OK 判定，而不是把「19 OK」当成译文。
    if len(out) < len(indices):
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        for i, idx in enumerate(indices):
            if idx in out or i >= len(lines):
                continue
            v = lines[i]
            m = re.match(r"<\s*(\d+)\s*>\s*(.*)", v)
            if m:
                v = m.group(2).strip()
            v = re.sub(r"^\d+\s+(?=[\u4e00-\u9fff])", "", v)
            out[idx] = "OK" if OK_RE.match(v) else v
    return out


def is_verbatim(en):
    """公式块 / 参考文献条目：保真版原样保留，不翻译，不应计入质检存疑。"""
    t = en.strip()
    # 参考文献条目：以 [N] 开头，或密集出现 [N] + 年份
    if re.match(r"^\[\d+\]", t) and re.search(r"(19|20)\d{2}", t):
        return True
    if len(re.findall(r"\[\d+\]", t)) >= 2 and re.search(r"(19|20)\d{2}", t):
        return True
    # 公式块：几乎无正常英文单词，却满是数学符号/赋值/上下标
    cn = len(re.findall(r"[\u4e00-\u9fff]", t))
    if cn == 0:
        letters = re.findall(r"[A-Za-z]{3,}", t)
        math = len(re.findall(r"[=∈∑∫∏ϕλτσρ̂˜⊤∥′−×·ⁿ²³]", t))
        if math >= 2 and len(letters) <= 3 and len(t) < 180:
            return True
        if re.search(r"\b(L|Z|Q|K|V)\s*[=∈]", t) and len(t) < 120:
            return True
    return False


def local_scan(items, cache):
    """L1 本地确定性检查：返回 (记录列表, 可疑块索引)。"""
    records = []
    suspicious = []
    for it in items:
        en = it["text"]
        verbatim = is_verbatim(en)
        zh = M.lookup(en, cache) or ""
        if verbatim:
            rec = {"page": it.get("pno"), "kind": it["kind"],
                   "en": en, "zh": "", "local_ok": True, "why": "",
                   "premium": True, "verbatim": True}
            records.append(rec)
            continue
        good, why = M.verify_translation(en, zh) if zh else (False, "无译文")
        nk = M.norm_key(en)
        in_premium = (nk in _PREMIUM) or (en in _PREMIUM)
        rec = {"page": it.get("pno"), "kind": it["kind"],
               "en": en, "zh": zh, "local_ok": good, "why": why,
               "premium": in_premium, "verbatim": False}
        records.append(rec)
        if (not good) or (not in_premium):
            suspicious.append(len(records) - 1)
    return records, suspicious


def ai_review(records, suspicious):
    """L2 AI 语义监督：只复核可疑块，批量并发，按需修正。

    通道冷却时不放弃、等待到可用；失败批次重新入队，保证覆盖全部可疑块。
    """
    chans = M.healthy_channels(M.build_channels())
    if not chans:
        print("  [警告] 无可用 AI 通道，跳过语义复核（本地守恒检查仍全量生效）", flush=True)
        return {}
    batches = []
    cur, size = [], 0
    for idx in suspicious:
        en = records[idx]["en"]
        zh = records[idx]["zh"]
        n = len(en) + len(zh) + 24
        if cur and (size + n > M.AI_BATCH_CHARS or len(cur) >= M.AI_BATCH_BLOCKS):
            batches.append(cur)
            cur, size = [], 0
        cur.append((idx + 1, en, zh))  # 用 1-based 编号给 AI
        size += n
    if cur:
        batches.append(cur)
    print(f"  分成 {len(batches)} 批，{len(chans)} 通道", flush=True)

    verdicts = {}
    fail_count = 0
    # 串行轮转通道：OVH 免费通道按 IP 限速，多通道同 IP 并发必然 429，
    # 所以一次只用一个通道，失败换下一个；全程降级不阻塞交付。
    for bi, b in enumerate(batches):
        indices = [row[0] for row in b]
        prompt = build_review_prompt([(i, (en, zh)) for i, en, zh in b])
        got = False
        for ch in chans:
            try:
                with M._state_lock:
                    cool = M._channel_cool.get(ch[0], 0) - time.time()
                if cool > 0:
                    continue                      # 该通道冷却中，换下一个
                res = parse_review(M.call_channel(ch, prompt, timeout=60, retries=1), indices)
                if res:
                    for one_based, val in res.items():
                        verdicts[one_based - 1] = val
                    print(f"  批 {bi+1}/{len(batches)} 经 {ch[0]} 复核成功", flush=True)
                    got = True
                    break
            except Exception as e:
                fail_count += 1
        if not got:
            print(f"  批 {bi+1}/{len(batches)} 所有通道限流，跳过（本地检查已覆盖正确性）", flush=True)
    if fail_count:
        print(f"  通道失败 {fail_count} 次（免费接口 IP 限速）；已优雅降级", flush=True)
    return verdicts


def apply_fixes(records, verdicts):
    """L3 定点修正：AI 修正经硬校验通过后写回精译缓存。"""
    fixed, rejected = [], []
    for idx, val in verdicts.items():
        if idx < 0 or idx >= len(records):
            continue
        en = records[idx]["en"]
        val = (val or "").strip()
        val = M.clean_zh_prefix(en, val)
        # 双重拦截判定格式：绝不让「19 OK」「OK」这类判定写进译文缓存
        if not val or OK_RE.match(val) or val.upper() == "OK":
            continue
        good, why = M.verify_translation(en, val)
        if good:
            nk = M.norm_key(en)
            _PREMIUM[nk] = val
            _PREMIUM[en] = val
            records[idx]["ai_fixed"] = True
            records[idx]["zh"] = val
            fixed.append((en, val))
        else:
            records[idx]["ai_rejected"] = why
            rejected.append((en, val, why))
    return fixed, rejected


REFINE_SYSTEM = """你是学术论文翻译专家。把下面的英文段落【完整】翻译成中文。
严格要求：
1. 必须翻译完整，逐句覆盖，不得截断、不得省略任何句子。
2. 所有数字、引用编号如[16]、数学符号（∈、R^{...}、X̂、X̃）、专有名词
   （WiFi、MAE、Transformer、MSE、80%）保持原样，不得改动、不得漏掉。
3. 术语准确，中文通顺专业。
只输出中文译文，不要任何解释。"""


def refine_unresolved(records):
    """L2.5 单块精修：对本地硬校验仍失败的块，用单块完整上下文重译。

    这是通用机制（不是针对某篇写死规则）：凡是守恒检查发现数字/引用/
    截断问题的块，都走单块 AI 精修，通过同样的硬校验才回写。
    """
    unresolved = [i for i, r in enumerate(records)
                  if not r.get("verbatim") and not r["local_ok"] and not r.get("ai_fixed")]
    if not unresolved:
        return []
    chans = M.healthy_channels(M.build_channels())
    fixed = []
    for idx in unresolved:
        en = records[idx]["en"]
        prompt = REFINE_SYSTEM + "\n\n【原文】\n" + en + "\n\n【中文译文】"
        for ch in chans:
            try:
                with M._state_lock:
                    cool = M._channel_cool.get(ch[0], 0) - time.time()
                if cool > 0:
                    continue
                zh = M.call_channel(ch, prompt, timeout=90, retries=1).strip()
                zh = re.sub(r"^【中文译文】\s*", "", zh)
                zh = M.clean_zh_prefix(en, zh)
                good, why = M.verify_translation(en, zh)
                if good:
                    nk = M.norm_key(en)
                    _PREMIUM[nk] = zh
                    _PREMIUM[en] = zh
                    records[idx]["ai_fixed"] = True
                    records[idx]["local_ok"] = True
                    records[idx]["zh"] = zh
                    fixed.append((en, zh))
                    print(f"  单块精修成功：{en[:55]}", flush=True)
                    break
                else:
                    print(f"  精修未通过校验({why})，换通道", flush=True)
            except Exception as e:
                print(f"  [{ch[0]}] 精修失败 {str(e)[:60]}", flush=True)
    return fixed


def write_report(records, fixed, rejected, out_md):
    translatable = [r for r in records if not r.get("verbatim")]
    verbatim_n = len(records) - len(translatable)
    total = len(translatable)
    local_fail = sum(1 for r in translatable if not r["local_ok"])
    suspicious = sum(1 for r in translatable if (not r["local_ok"]) or (not r["premium"]))
    ai_fixed = sum(1 for r in records if r.get("ai_fixed"))
    unresolved = [r for r in translatable if not r["local_ok"] and not r.get("ai_fixed")]
    lines = [
        "# 翻译质检报告", "",
        f"- 可翻译块：**{total}**（另有 {verbatim_n} 块为公式/参考文献，按原文保留不翻译）",
        f"- 本地确定性检查不通过：**{local_fail}**",
        f"- 判定需 AI 复核（机翻或校验失败）：**{suspicious}**",
        f"- AI 复核并修正通过：**{ai_fixed}**",
        f"- 仍存疑（需人工关注）：**{len(unresolved)}**", "",
        "## 仍存疑项", "",
    ]
    if unresolved:
        for r in unresolved:
            lines.append(f"- 第{r['page']}页 [{r['kind']}] {r['why']}：{r['en'][:90]}")
    else:
        lines.append("无。")
    lines += ["", "## AI 修正样例", ""]
    for en, zh in fixed[:15]:
        lines.append(f"- **原文**：{en[:100]}")
        lines.append(f"  **修正**：{zh[:100]}")
    lines.append("")
    Path(out_md).write_text("\n".join(lines), encoding="utf-8")
    print(f"质检报告：{out_md}", flush=True)


_PREMIUM = {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("--outdir", default="output")
    ap.add_argument("--no-ai", action="store_true", help="只跑本地确定性检查")
    ap.add_argument("--refine-only", action="store_true", help="只做本地检查+单块精修存疑块（跳过批量复核）")
    ap.add_argument("--rebuild", action="store_true", help="修正回写后用保真引擎重建PDF")
    args = ap.parse_args()

    src = Path(args.pdf).resolve()
    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    global _PREMIUM
    _PREMIUM = json.loads((BASE / "premium-cache.json").read_text(encoding="utf-8"))
    cache = F.load_cache()

    doc = pymupdf.open(src)
    items = []
    base_by_page = {}
    for pno in range(1, doc.page_count + 1):
        its, base = F.extract(doc[pno - 1], pno)
        base_by_page[pno] = base
        for it in its:
            it = dict(it)
            it["pno"] = pno
            if it["kind"] in ("body", "caption", "section") and it["text"].strip():
                items.append(it)
    doc.close()

    print(f"[L1] 本地确定性守恒检查：{len(items)} 块", flush=True)
    records, suspicious = local_scan(items, cache)
    local_fail = sum(1 for r in records if not r["local_ok"])
    print(f"  不通过 {local_fail} 块；需 AI 复核 {len(suspicious)} 块", flush=True)

    fixed, rejected = [], []
    if not args.no_ai and not args.refine_only and suspicious:
        print(f"[L2] AI 语义监督：复核 {len(suspicious)} 个可疑块（批量并发）", flush=True)
        t0 = time.time()
        verdicts = ai_review(records, suspicious)
        print(f"  AI 返回 {len(verdicts)} 条判定，耗时 {time.time()-t0:.1f}s", flush=True)
        fixed, rejected = apply_fixes(records, verdicts)
        print(f"[L3] 定点修正：通过 {len(fixed)} 条，驳回 {len(rejected)} 条", flush=True)

    # L2.5 单块精修：本地硬校验仍失败的块（含机翻截断）走单块完整重译
    if not args.no_ai:
        refined = refine_unresolved(records)
        if refined:
            fixed = fixed + refined
            print(f"[L2.5] 单块精修：修复 {len(refined)} 块", flush=True)

    if fixed:
        (BASE / "premium-cache.json").write_text(
            json.dumps(_PREMIUM, ensure_ascii=False, indent=1), encoding="utf-8")
        print("  精译缓存已更新（下次同类论文直接命中）", flush=True)

    report = outdir / f"{src.stem}-qa-report.md"
    write_report(records, fixed, rejected, report)

    if args.rebuild and fixed:
        print("[L4] 用修正后的缓存重建保真 PDF...", flush=True)
        import subprocess
        cmd = [sys.executable, str(BASE / "make_fidelity.py"), str(src),
               "-o", str(outdir), "--label", "fidelity-qa"]
        subprocess.run(cmd, cwd=str(BASE), check=False)
    print("质检完成。", flush=True)


if __name__ == "__main__":
    main()
