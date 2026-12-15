"""让大模型当「大脑」判版面角色，取代写死的正则。

背景：单栏/双栏、ACM/IEEE/Springer 各种排版，靠正则判断「这是参考文献还是
正文」必然漏——实测 MobiCom 论文有 11 条参考文献被当成正文翻译（因为 PyMuPDF
把多个条目合进一块，块首不再是「[12]」，原来的「块首必须是 [编号]」判据直接失效）。

这里换分工：
  · AI（DeepSeek）：读懂每块文字，判定它是正文 / 小节标题 / 图注 / 表格数据 /
    公式 / 参考文献 / 作者单位 / 页眉页脚，并决定「译不译」。
  · 本地代码：只保留铁律——公式块永远不动、图区永远整块搬、没有文字的块不送审。
    其余以 AI 判断为准；AI 没给或给错的块，沿用本地原有分类。

调用一次（按批并发）就能覆盖整篇，成本可忽略，且不依赖任何期刊格式假设。
"""
import json
import os
import re

import make_doc2x_style as M

SYS = """你是学术论文 PDF 的版面分析专家。给你若干文本块，每块带「序号、页码、坐标框、本地初判、开头文字」。
请逐块判断它的真实角色，以及是否需要翻译成中文。

角色取值（只能从这里选）：
- body        正文段落（含摘要正文、方法、实验、结论）
- section     章节/小节标题（如 “3.2 Channel State Information”“Acknowledgments”）
- caption     图注或表注（如 “Figure 2: Overview of …”“TABLE I.”）
- table       表格里的数据（单元格、行列数字、✓/✗ 之类）
- formula     数学公式、行间推导、只有符号的行
- ref         参考文献条目（作者 + 标题 + 会议/期刊 + 年份）
- meta        作者、单位、邮箱、arXiv 编号、页眉页脚、页码、版权行、致谢中的基金编号
- figure_label 图内部的英文标注（坐标轴、图例、子图标题）

判断要点：
1. 参考文献条目即使被合并成一大块、或者块首不是 [编号]、甚至整块以标题开头，也要判 ref。
2. 判断靠内容语义，不靠位置猜测：“Proceedings of… ”“arXiv preprint…”“vol. 12, no. 3”“pp. 1045–1059” 是 ref。
3. 表格数据块里通常有大量数字、✓、-、缩写；不要因为某行看起来像句子就判 body。
4. 单栏、双栏、三栏都要正确处理；不要假设任何固定版式。
5. 拿不准时倾向 body（宁可多译，也不能把正文漏掉）。

输出严格为 JSON 对象，键是块序号（字符串），值是 [角色, 是否翻译]：
{"3": ["body", 1], "7": ["ref", 0], "12": ["table", 0]}
不要输出解释、不要 markdown、不要代码块标记。"""

ROLE_KIND = {
    "body": ("body", 1),
    "section": ("section", 1),
    "caption": ("caption", 1),
    "table": ("small", 0),
    "formula": ("formula", 0),
    "ref": ("ref", 0),
    "meta": ("meta", 0),
    "figure_label": ("small", 0),
}

_BANNED = ("```", "json")


def _line(idx, it):
    t = re.sub(r"\s+", " ", it.get("text", "")).strip()
    r = it["rect"]
    return (f"{idx}\tP{it.get('pno', 0)}\t"
            f"{int(r.x0)},{int(r.y0)},{int(r.x1)},{int(r.y1)}\t"
            f"{it['kind']}\t{t[:88]}")


def _parse(raw, n):
    """从模型输出里抠出 JSON；容忍 ```json 包裹与前后废话。"""
    s = raw.strip()
    s = re.sub(r"^\s*```(?:json)?", "", s)
    s = re.sub(r"```\s*$", "", s)
    try:
        obj = json.loads(s)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", s)
        if not m:
            return {}
        try:
            obj = json.loads(m.group(0))
        except Exception:
            return {}
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            try:
                idx = int(str(k).strip())
            except Exception:
                continue
            if isinstance(v, list) and v:
                out[idx] = (str(v[0]).strip().lower(),
                            1 if (len(v) > 1 and str(v[1]).strip() in ("1", "true", "True", "y")) else 0)
            elif isinstance(v, str):
                out[idx] = (v.strip().lower(), 1)
            elif isinstance(v, dict):
                role = str(v.get("role", "")).strip().lower()
                tr = 1 if str(v.get("tr", v.get("translate", 1))).strip() in ("1", "true", "True", "y") else 0
                out[idx] = (role, tr)
    return out


def _call(lines, timeout=180):
    chans = M.healthy_channels(M.build_channels()) or []
    if not chans:
        return {}
    prompt = (f"{SYS}\n\n【文本块清单，共 {len(lines)} 块】\n"
              "序号\t页\tx0,y0,x1,y1\t本地初判\t开头文字\n"
              + "\n".join(lines)
              + f"\n\n请输出包含 {len(lines)} 个键的 JSON 对象。")
    for ch in chans[:3]:
        try:
            raw = M.call_channel(ch, prompt, timeout=timeout, retries=1,
                                 max_tokens=min(4096, 60 + 40 * len(lines)))
            got = _parse(raw, len(lines))
            if len(got) >= max(3, len(lines) // 3):
                return got
        except Exception:
            continue
    return {}


def _sure(it, base=None):
    """本地就能定死的块：别再花 token 问模型。

    这层的原则是「本地能走就走本地，走不了才接 DeepSeek」。以下这些情况
    本地规则已经足够确定，送给模型只会白烧 token：
      · 图/公式 —— 本来就是整块搬运、不翻译；
      · 参考文献条目 —— 由编号/期刊标记/年份判死（mark_reference_tail 已标）；
      · 纯编号与符号（"(14)"、"[48]"、"(a)"）—— 没有成词的小写英文；
      · 图表题注 —— 以 Figure/Table 编号开头；
      · 图内小标签 —— small，随图区整块保留；
      · 短章节标题 —— 字号明显大于正文且短。
    真正模糊的是：短正文（可能是页脚/脚注/版权）、过长的 section、中等长度的
    meta（可能是被误判成 meta 的正文，漏译风险就在这儿），以及参考文献区里
    混进来的 body。
    """
    t = (it.get("text") or "").strip()
    k = it["kind"]
    if k in ("figure", "formula", "ref", "small"):
        return True
    if not t:
        return True
    if len(t) < 12 and not re.search(r"[a-zA-Z]{3,}", t):
        return True
    if re.match(r"^(?:Table|TABLE|Figure|Fig\.?)\s*\d+", t):
        return True
    bs = base or it.get("base") or 10.0
    sz = it.get("size") or bs
    if k == "section" and sz >= bs * 1.12 and len(t) <= 60:
        return True
    # 正文长段：够长（≥90 字）且字号落在正文区间。这种块送去模型，结局
    # 九成以上还是 body/要译，属纯浪费；文献区已经由 mark_reference_tail 单独标死。
    if k == "body" and len(t) >= 90 and sz <= 12.5:
        return True
    return False


def audit(items, workers=4, batch=45, verbose=True):
    """按 AI 的判断改写每块的 kind；失败时原样返回（本地规则兜底）。"""
    if os.environ.get("PDF2ZH_LAYOUT_AI", "1") == "0":
        return items
    from concurrent.futures import ThreadPoolExecutor

    cand = [(i, it) for i, it in enumerate(items)
            if it.get("text", "").strip() and it.get("kind") != "figure"
            and not _sure(it)]
    if len(cand) < 6:
        return items
    if verbose:
        print(f"  版式：本地定死 {len(items) - len(cand)} 块，"
              f"只送 {len(cand)} 块给模型（省 token）", flush=True)

    groups = [cand[k:k + batch] for k in range(0, len(cand), batch)]
    judged = {}
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for got in ex.map(lambda g: _call([_line(i, it) for i, it in g]), groups):
                judged.update(got)
    except Exception as e:
        if verbose:
            print(f"  [版式 AI] 调用失败，沿用本地规则：{e}", flush=True)
        return items

    if not judged:
        if verbose:
            print("  [版式 AI] 未取得判断，沿用本地规则", flush=True)
        return items

    changed = []
    for i, it in cand:
        got = judged.get(i)
        if not got:
            continue
        role, tr = got
        m = ROLE_KIND.get(role)
        if m is None:
            continue
        kind = m[0]
        # 模型认为「是正文但不要译」：当原样保留处理
        if role == "body" and tr == 0:
            kind = "meta"
        old = it["kind"]
        # 铁律：公式块不因 AI 判断改成别的（重绘公式的风险远大于收益）
        if old == "formula" and kind != "formula":
            continue
        if kind == old:
            continue
        it["kind"] = kind
        changed.append((it.get("pno", 0), old, kind, it.get("text", "")[:34]))

    if verbose:
        print(f"  [版式 AI] 复核 {len(judged)} 块，改写 {len(changed)} 块", flush=True)
        for pno, old, kind, t in changed[:6]:
            print(f"     p{pno} {old}→{kind}  {t!r}", flush=True)
    return items
