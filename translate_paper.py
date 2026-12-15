#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""普适一键论文翻译：任意 PDF 丢进来，保持它的原排版，每段下面加中文译文。

核心原则（用户明确要求）：发来什么排版就输出什么排版——
  原文是双栏就双栏、单栏就单栏、Letter 就 Letter、A4 就 A4；
  字体/字号/图片/公式/引用编号全部原样，只在每个段落正下方加一段灰底中文。

工作流（都是反复验证过的成熟逻辑）：
  1. make_fidelity.py：矢量复制原文块，留在原栏位 + 整块裁图 + 段下加译文。
  2. quality_gate.py：本地确定性守恒检查（数字/引用/符号）+ AI 语义质检可疑块，
     修正写回 premium-cache（parse_review 已修复「N OK」污染 bug）。
  3. 用修正后的缓存重建最终 PDF。
  4. 首页预览图，先看好坏再决定是否保存。

用法：
  python translate_paper.py <PDF> [--no-ai] [--preview-only]
  python translate_paper.py <PDF> -o <目录> --label bilingual

环境变量：
  PDF2ZH_NO_AI=1     跳过 AI 质检（纯本地，最快）
  PDF2ZH_LABEL       输出后缀，默认 bilingual
"""
import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
PY = sys.executable
FIDELITY = BASE / "make_fidelity.py"
QGATE = BASE / "quality_gate.py"
FCHECK = BASE / "final_check.py"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def run(cmd, desc):
    print(f"\n>>> {desc}", flush=True)
    t0 = time.time()
    rc = subprocess.run(cmd, cwd=str(BASE)).returncode
    print(f"<<< {desc} 完成（{time.time()-t0:.1f}s，退出码 {rc}）", flush=True)
    return rc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("-o", "--output", default=None, help="输出目录，默认原 PDF 旁")
    ap.add_argument("--label", default=os.environ.get("PDF2ZH_LABEL", "bilingual"))
    ap.add_argument("--no-ai", action="store_true", help="跳过 AI 质检（默认开启）")
    ap.add_argument("--preview-only", action="store_true", help="只生成到暂存区，不写原目录")
    args = ap.parse_args()

    src = Path(args.pdf).resolve()
    if not src.is_file() or src.suffix.lower() != ".pdf":
        print(f"[错误] 不是有效的 PDF：{src}")
        return 1

    outdir = Path(args.output).resolve() if args.output else \
        (BASE / "output" if args.preview_only else src.parent)
    outdir.mkdir(parents=True, exist_ok=True)

    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    os.environ["PYTHONIOENCODING"] = "utf-8"

    print("=" * 64)
    print(f"论文翻译（保持原排版）  {src.name}")
    print(f"输出目录  {outdir}")
    print(f"模式      {'仅预览' if args.preview_only else '正式'} / "
          f"{'本地快翻' if args.no_ai else '本地快翻 + AI 质检'}")
    print("=" * 64, flush=True)

    label = args.label

    # ---- 步骤 1：保真栏位排版 + 整块裁图 + 翻译，生成初版 ----
    rc = run([str(PY), str(FIDELITY), str(src), "-o", str(outdir),
              "--label", label], "保真排版/整块裁图/翻译，生成初版")
    if rc != 0:
        print("[失败] 初版生成失败，流程中止。")
        return rc

    # ---- 步骤 2：本地守恒检查 + AI 语义质检 ----
    if not args.no_ai:
        rc = run([str(PY), str(QGATE), str(src), "--outdir", str(outdir)],
                 "本地守恒检查 + AI 语义质检")
        if rc != 0:
            print("[警告] 质检异常，沿用初版继续。")

        # ---- 步骤 3：用修正后的缓存重建最终版 ----
        rc = run([str(PY), str(FIDELITY), str(src), "-o", str(outdir),
                  "--label", label], "用质检修正后的缓存重建最终版")
        if rc != 0:
            print("[警告] 重建失败，初版仍在。")

    # ---- 步骤 4：成品层验收（查做出来长什么样，而不是只查缓存） ----
    out_pdf = outdir / f"{src.stem}-{label}.pdf"
    fc_cmd = [str(PY), str(FCHECK), str(src), str(out_pdf),
              "--outdir", str(outdir), "--thumbs"]
    rc = run(fc_cmd, "成品验收：覆盖/守恒/公式/图片/排版/版面流")
    if rc != 0:
        print("[验收未通过] 回到排版模块重建一次后复验", flush=True)
        run([str(PY), str(FIDELITY), str(src), "-o", str(outdir),
             "--label", label], "验收回环：重建最终版")
        rc = run(fc_cmd, "成品验收复验")
    if rc != 0:
        # 验收没过就不能把成品留在原目录冒充成果：文件在，用户就以为成功了，
        # 点开才发现缺译文。改名成 *-FAILED.pdf，一眼可辨。
        if out_pdf.exists():
            bad = out_pdf.with_name(out_pdf.stem + "-FAILED.pdf")
            try:
                if bad.exists():
                    bad.unlink()
                out_pdf.rename(bad)
                print(f"[失败] 成品验收未通过，已标记为 {bad.name}；"
                      f"请查看验收报告逐项修复。")
            except Exception as e:
                print(f"[失败] 成品验收未通过（改名失败: {e}）；"
                      f"请查看验收报告逐项修复。")
        else:
            print("[失败] 成品验收未通过，不交付；请查看验收报告逐项修复。")
        return 1

    preview = outdir / f"{src.stem}-{label}-preview.png"
    report = outdir / f"{src.stem}-qa-report.md"
    fc_report = outdir / f"{out_pdf.stem}-final-check.md"

    # ---- 步骤 5：成品自查（内容层，找「不像人话」的地方） ----
    # 验收只验守恒和排版，碎片化译文能一路 PASS；这一步拿成品和原文比对，
    # 本地规则筛可疑块 + 大模型判「碎片/完整」，产出 self-review.md 清单。
    if not args.preview_only:
        run([str(PY), str(BASE / "self_review.py"), str(src), str(out_pdf),
             "-o", str(outdir)], "成品自查：译文碎片/断句/混排")

    print("\n" + "=" * 64)
    if out_pdf.exists():
        print(f"完成：{out_pdf}")
        print(f"  大小 {out_pdf.stat().st_size/1024/1024:.1f} MB")
    else:
        print("[错误] 未找到输出 PDF")
        return 1
    if preview.exists():
        print(f"预览：{preview}")
    if report.exists():
        print(f"质检报告：{report}")
    sr_report = outdir / f"{out_pdf.stem}-self-review.md"
    if sr_report.exists():
        print(f"自查清单：{sr_report}")
    if fc_report.exists():
        print(f"验收报告：{fc_report}")
        print(f"逐页缩略图：{outdir / (out_pdf.stem + '-thumbs')}")
    print("=" * 64, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
