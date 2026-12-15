#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""拖放入口：把 PDF 或文件夹交给 translate_paper.py 走普适一键工作流。

普适工作流 = 解析/整块裁图/翻译 → 本地守恒检查 → AI 质检修正 → 重建最终版，
对任意论文通用，输出与原 PDF 同目录的 <文件名>-bilingual.pdf。

由 drop_translate.bat 用 %* 原样转发参数，所有路径处理都在 Python 里完成，
避开 cmd 的引号、尾部反斜杠与代码页解析问题。

默认走快速通道：本地负责版面解析、符号、图片与排版，只有未命中缓存的文本块才翻译，
全文通常几十秒；已精译过的块永久沉淀进精译缓存，越用越快。
可选：PDF2ZH_LLM_KEY 填付费 key 后自动升级为高并发 AI 精译；
或设 PDF2ZH_ENGINE=ai 走免密钥 AI 精译（匿名接口按 IP 限速，较慢）。

可用环境变量覆盖：
  PDF2ZH_ENGINE  fast（默认）/ ai / llm / cache（只用缓存重建）
  PDF2ZH_PAGES   页码范围，默认 all（全文）
  PDF2ZH_THREADS 翻译并发，默认 3
  PDF2ZH_LABEL   输出文件名后缀，默认 bilingual
  PDF2ZH_ORDER   en-first（默认）或 zh-first
  PDF2ZH_NO_OPEN 设为 1 则不自动打开结果 PDF
  PDF2ZH_NO_HOLD 设为 1 则成功后不等待、直接关闭窗口
"""
import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
PY = BASE / "venv313" / "Scripts" / "python.exe"
SCRIPT = BASE / "translate_paper.py"

# Windows 控制台按 UTF-8 输出中文（Python 3.13 本身用 WriteConsoleW，这里是双保险）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ctypes.windll.kernel32.SetConsoleOutputCP(65001)
except Exception:
    pass


def env(name, default):
    return os.environ.get(name) or default


ENGINE = env("PDF2ZH_ENGINE", "llm")
if ENGINE != "llm":
    # 只保留大模型档（DeepSeek 逐块精译 + 语义质检 + 重建），
    # fast / cache / ai 等其余档位一律不跑：机翻口径出的稿子不再产出。
    print(f"[引擎] 已锁定大模型档，忽略 PDF2ZH_ENGINE={ENGINE}")
    ENGINE = "llm"
PAGES = env("PDF2ZH_PAGES", "all")
THREADS = env("PDF2ZH_THREADS", "3")
LABEL = env("PDF2ZH_LABEL", "bilingual")
ORDER = env("PDF2ZH_ORDER", "en-first")
NO_OPEN = bool(os.environ.get("PDF2ZH_NO_OPEN"))
NO_HOLD = bool(os.environ.get("PDF2ZH_NO_HOLD"))


def is_output(name):
    return name.lower().endswith(f"-{LABEL}.pdf".lower())


def collect(targets):
    found, seen = [], set()
    for raw in targets:
        p = Path(raw)
        if p.is_dir():
            for f in sorted(p.glob("*.pdf")):
                if is_output(f.name):
                    continue
                found.append(f)
        elif p.is_file():
            if not is_output(p.name):
                found.append(p)
        else:
            print(f"[跳过] 找不到: {raw}")
    out = []
    for f in found:
        key = str(f.resolve()).lower()
        if f.suffix.lower() == ".pdf" and key not in seen:
            seen.add(key)
            out.append(f.resolve())
    return out


def main():
    targets = sys.argv[1:]
    if not targets:
        print("这个图标不是用来双击的：请按住 PDF 文件，拖到图标上再松手。")
        print("也可以一次拖多个 PDF，或直接拖整个文件夹；")
        print("或者右键点 PDF → 发送到 → 逐句双语翻译。")
        print()
        print(f"结果保存在原 PDF 旁边：<文件名>-{LABEL}.pdf，并自动打开。")
        print()
        if not NO_HOLD:
            try:
                input("按回车关闭窗口...")
            except EOFError:
                pass
        return 1

    files = collect(targets)
    if not files:
        print("没有找到可翻译的 PDF（输出到同名 -bilingual.pdf 的文件会跳过）。")
        return 1

    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    os.environ["PYTHONIOENCODING"] = "utf-8"
    ok, fail, results = 0, 0, []

    for i, src in enumerate(files, 1):
        print()
        print("=" * 62)
        print(f"[{i}/{len(files)}] {src.name}")
        if ENGINE in ("fast", "cache", "bing"):
            print("本地快翻：解析/整块裁图/翻译/排版，跳过 AI 质检（最快）", flush=True)
        else:
            print("普适工作流：整块裁图 + 翻译 + 本地守恒检查 + AI 质检 + 重建（高质量）", flush=True)
        print("=" * 62, flush=True)
        out_pdf = src.with_name(f"{src.stem}-{LABEL}.pdf")
        # 普适工作流：默认走 AI 质检（高质量）；ENGINE=fast/cache 则跳过 AI（最快）。
        # 输出直接落在原 PDF 旁（translate_paper 默认行为），不用 -o。
        cmd = [str(PY), str(SCRIPT), str(src), "--label", LABEL]
        if ENGINE in ("fast", "cache", "bing"):
            cmd.append("--no-ai")
        try:
            rc = subprocess.run(cmd, cwd=str(BASE)).returncode
        except Exception as e:
            print(f"[失败] 启动翻译进程出错: {e}")
            rc = 1
        if rc == 0 and out_pdf.exists():
            ok += 1
            results.append(out_pdf)
            starter = getattr(os, "startfile", None)
            if starter and not NO_OPEN:
                try:
                    starter(str(out_pdf))
                except Exception as e:
                    print(f"[提示] 结果已生成，但自动打开失败: {e}")
        else:
            fail += 1
            print(f"[失败] {src.name}（退出码 {rc}）")

    print()
    print(f"完成：成功 {ok} 个，失败 {fail} 个。全文双语 PDF 就在原文件旁边。")
    for p in results:
        print(f"  {p}")
    if fail and not NO_HOLD:
        try:
            input("按回车关闭窗口...")
        except EOFError:
            pass
    elif not NO_HOLD:
        time.sleep(6)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
