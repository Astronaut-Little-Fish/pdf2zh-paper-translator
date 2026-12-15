"""pdf2zh 本地运行入口。

本机 Windows 应用程序控制策略会拦截 uv 生成的 launcher exe，
并且 CLI 入口会连带导入 BabelDOC 中一个被拦截的扩展模块（tibs）。
因此这里直接调用底层翻译 API，并把 VC++ 运行库目录加入 DLL 搜索路径。
"""
import argparse
import os
from pathlib import Path

VENV_SCRIPTS = Path(__file__).parent / "venv313" / "Scripts"
os.add_dll_directory(str(VENV_SCRIPTS))

from pdf2zh.doclayout import DocLayoutModel  # noqa: E402
from pdf2zh.high_level import translate  # noqa: E402


def parse_pages(spec: str):
    pages = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            pages.extend(range(int(start) - 1, int(end)))
        else:
            pages.append(int(part) - 1)
    return pages


def main():
    ap = argparse.ArgumentParser(description="Translate a PDF paper with pdf2zh")
    ap.add_argument("pdf", help="input PDF file")
    ap.add_argument("-o", "--output", default="output", help="output directory")
    ap.add_argument("-p", "--pages", default="1-3", help="1-based pages, e.g. 1-3 or 1,3,5")
    ap.add_argument("-s", "--service", default="google", help="translation service")
    ap.add_argument("-li", default="en", help="source language")
    ap.add_argument("-lo", default="zh", help="target language")
    ap.add_argument("-t", "--thread", type=int, default=4, help="worker threads")
    args = ap.parse_args()

    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    pages = parse_pages(args.pages)

    print("Loading layout model ...", flush=True)
    model = DocLayoutModel.load_available()
    print(f"Translating {args.pdf} pages {args.pages} via {args.service} ...", flush=True)
    result = translate(
        files=[args.pdf],
        output=str(out),
        pages=pages,
        lang_in=args.li,
        lang_out=args.lo,
        service=args.service,
        thread=args.thread,
        model=model,
    )
    for mono, dual in result:
        print("MONO:", mono)
        print("DUAL:", dual)


if __name__ == "__main__":
    main()
