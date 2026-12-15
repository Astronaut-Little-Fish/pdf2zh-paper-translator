"""预取全文译文并落盘缓存（后台跑，避免工具超时）。

对每篇论文按保真版的块切分提取块文本，用 bing 段落翻译，译文写入
translation-cache.json（原文 key），之后 make_fidelity.py 排版即秒级命中。
并发翻译，逐块落盘。
"""
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pymupdf

import make_doc2x_style as M
import make_fidelity as F

BASE = Path(__file__).resolve().parent
CACHE_PATH = BASE / "translation-cache.json"


def main():
    pdf = Path(sys.argv[1]).resolve()
    cache = F.load_cache()
    doc = pymupdf.open(pdf)

    todo = []
    for pno in range(1, doc.page_count + 1):
        items, _ = F.extract(doc[pno - 1], pno)
        for it in items:
            if it["kind"] not in ("body", "caption", "section", "title"):
                continue
            t = it["text"]
            if M.lookup(t, cache):
                continue
            todo.append(t)
    # 去重
    seen, uniq = set(), []
    for t in todo:
        k = M.norm_key(t)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(t)
    print(f"需翻译 {len(uniq)} 块（缓存命中 {len(todo) - len(uniq) + (len(todo)-len(set(M.norm_key(t) for t in todo)))}）", flush=True)

    translator = M.bing_translate
    done = [0]
    lock = __import__("threading").Lock()

    def one(t):
        try:
            return t, translator(t)
        except Exception as e:
            return t, ""

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(one, t): t for t in uniq}
        for fut in as_completed(futs):
            t, zh = fut.result()
            with lock:
                done[0] += 1
                if zh:
                    cache[t] = zh
                if done[0] % 10 == 0 or done[0] == len(uniq):
                    CACHE_PATH.write_text(
                        json.dumps(cache, ensure_ascii=False, indent=1),
                        encoding="utf-8")
                    print(f"  进度 {done[0]}/{len(uniq)}", flush=True)

    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for t in uniq if cache.get(t))
    print(f"完成：新译文 {ok}/{len(uniq)} 已落盘到 {CACHE_PATH.name}", flush=True)


if __name__ == "__main__":
    main()
