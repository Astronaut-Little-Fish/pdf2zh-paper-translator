# Drop-to-Translate · Layout-Preserving Bilingual Papers

Drag a PDF — or an entire folder of PDFs — onto a desktop icon and get `<name>-bilingual.pdf` next to the original: **the original layout stays untouched, with a light-gray Chinese translation inserted under each body paragraph**. Fonts, type sizes, single/two-column layout, equations, figures, citation numbers and references are preserved verbatim.

This repository is the cleaned-up, reproducible version of a tool that used to live on the desktop and in a 1.5 GB development directory. It contains the desktop entry points, the orchestration layer, all core source files, the icon, a layout case library, sample reports, a full translated demo paper and installation instructions — 33 files in total. Virtual environments, generated output, caches and historical backups are excluded; see `docs/MANIFEST.md`.

[中文说明](README.zh-CN.md) · [MIT license](LICENSE) · [Work log](docs/WORKLOG.md)

---

## Demo: one paper, translated end to end

*Attention Is All You Need* (Vaswani et al., 2017), 23 pages, produced by the fidelity layout:

- [Download the bilingual PDF](samples/Attention-Is-All-You-Need-bilingual-demo.pdf) (2.2 MB)
- [Acceptance report](samples/Attention-Is-All-You-Need-%E5%8F%8C%E8%AF%AD%E5%AF%B9%E7%85%A7-%E9%AA%8C%E6%94%B6%E6%8A%A5%E5%91%8A.md)
- Two more QA / final-check reports from other papers live in `samples/`

![First page of the bilingual output](samples/Attention-Is-All-You-Need-bilingual-preview.png)

> The paper text inside the demo belongs to its original authors. The MIT license covers the code in this repository, **not** the paper. The PDF is included only to demonstrate the output format.

---

## 1. How the two desktop entry points fit together

```
Desktop "PDF拖入翻译.lnk"
   └─ cmd.exe /c  <engine-dir>\drop_translate.bat   (working dir = engine dir)
        ├─ writes its own directory to %LOCALAPPDATA%\pdf2zh-engine.txt
        └─ venv313\Scripts\python.exe drop_translate.py %*

Desktop "论文拖入翻译.bat"   ← a lighter relay entry point
   └─ reads %LOCALAPPDATA%\pdf2zh-engine.txt to find the engine directory
        └─ call <engine-dir>\drop_translate.bat %*
```

Design decisions, each made after hitting the corresponding problem:

- **The engine location is passed through a registration file**, not hard-coded into the desktop script. The whole engine directory can be moved without touching the entry points.
- The relay `.bat` strips a possible UTF-8 BOM and trailing spaces from the registration file, otherwise the path breaks.
- Arguments are forwarded verbatim with `%*`; all path joining happens in Python, avoiding cmd quoting, trailing-backslash and code-page issues.
- The `.lnk` is not assembled by hand. `make_shortcuts.py` clones and rewrites the system's built-in "Command Prompt" shortcut (pure Python + pylnk3, no COM), then reads it back to verify arguments, icon and working directory. Hand-built lnk files did not open in the Windows Shell.

> Desktop `.lnk` files contain machine-specific absolute paths and are **not** committed. The generator recreates them at install time on the current machine.

---

## 2. Repository layout

| Path | Purpose |
|---|---|
| `drop_translate.bat` / `drop_translate.py` | Drag-and-drop entry: collect PDFs / folders, deduplicate, skip existing `-bilingual.pdf`, call the orchestrator per file, open the results |
| `translate_paper.py` | General one-shot workflow orchestration (fidelity layout → AI QA → rebuild → acceptance → self-review) |
| `make_fidelity.py` | Core engine: vector-copy original blocks, crop figure regions, column-aware progression, gray-background translation under paragraphs |
| `quality_gate.py` | L1 local conservation checks + L2 AI semantic review + L3 correction write-back to the premium cache + L4 report |
| `final_check.py` | Seven hard acceptance checks on the finished PDF |
| `self_review.py` | Content-level review: fragmented translations, broken sentences, mixed layout |
| `layout_ai.py` | Layout role classification: local rules decide most blocks, only ambiguous ones go to the LLM |
| `make_doc2x_style.py` | Pluggable translation backends, academic glossary, placeholder protection for formulas/citations/URLs, translation cache |
| `make_shortcuts.py` | Generates desktop / "Send to" shortcuts, with self-check and `--install` |
| `desktop/论文拖入翻译.bat` | Verbatim desktop relay script (copy to the desktop) |
| `ai-config.json` | LLM profile template (**contains no keys**) |
| `setup.bat` | One-click Windows setup |
| `docs/paper-layout-cases.md` | Layout case library: six template families, structural cases, acceptance criteria, gap priorities |
| `docs/WORKLOG.md` | What was done on the project, organised by development thread |
| `docs/MANIFEST.md` | Full file manifest and exclusion notes |
| `LICENSE` | MIT license |
| `samples/` | A complete translated demo paper, its first-page preview, and three real QA / acceptance reports |

Supporting tools: `audit_compare.py` (per-page physical exam), `diff_review.py` (original ↔ output page mapping + side-by-side image), `prefetch_translations.py` (prefetch translations into the cache), `run_pdf2zh.py` (low-level pdf2zh API entry), `make_sentence_bilingual.py` (sentence-interleaved layout, an alternative experiment).

---

## 3. Installation (Windows)

1. Install Python 3.13 and clone this repository to a **stable path without spaces**.
2. Double-click `setup.bat`, or run these lines manually:

```bat
python -m venv venv313
venv313\Scripts\python.exe -m pip install -r requirements.txt
venv313\Scripts\python.exe make_shortcuts.py --install
```

3. `setup.bat` also optionally restores the icon from `assets/pdf-translate.ico.base64` (the `pdf-translate.ico` binary is already committed; if the icon is missing, the system default is used), copies `desktop/论文拖入翻译.bat` to the desktop, and registers `%LOCALAPPDATA%\pdf2zh-engine.txt`.
4. After running `drop_translate.bat` once, both desktop entry points resolve to the current repository directory.

**API key (optional, recommended)**: set `PDF2ZH_LLM_KEY` in `ai-config.json`, or use the `DEEPSEEK_API_KEY` / `PDF2ZH_LLM_KEY` environment variable. The default endpoint is `https://api.deepseek.com/v1` with model `deepseek-chat`. The code can also auto-discover a key from `~/.dsh/.credentials.yaml` configured by Harness; **credentials are read locally at runtime only and never committed**.

The local pipeline still runs without a key, but translation quality drops. `drop_translate.py` is currently locked to the LLM profile; other profiles are ignored with a notice.

---

## 4. Usage

- **Most common**: drag one PDF, several PDFs, or a whole folder onto the desktop "PDF拖入翻译" icon.
- **Context menu**: PDF → Send to → 逐句双语翻译 (created by `make_shortcuts.py --install`).
- **Command line**:

```bat
venv313\Scripts\python.exe translate_paper.py paper.pdf --label bilingual
venv313\Scripts\python.exe translate_paper.py paper.pdf --no-ai --preview-only
venv313\Scripts\python.exe final_check.py original.pdf output.pdf --outdir output --thumbs
```

Results land next to the original PDF as `<name>-bilingual.pdf`, together with a first-page preview, a qa-report, a final-check report, a self-review list and per-page thumbnails. **When acceptance fails, the output is renamed to `*-FAILED.pdf` so a bad result can never be mistaken for a good one.**

Environment variables: `PDF2ZH_PAGES` (default all), `PDF2ZH_THREADS` (default 3), `PDF2ZH_LABEL` (default bilingual), `PDF2ZH_ORDER` (default en-first), `PDF2ZH_NO_OPEN`, `PDF2ZH_NO_HOLD`, `PDF2ZH_LLM_MODEL` / `PDF2ZH_LLM_BASE` / `PDF2ZH_LLM_CONCURRENCY`.

---

## 5. Workflow (and why)

1. `make_fidelity.py`: PyMuPDF layout parsing → single/two-column and block-role detection → vector-copy the original, crop figure regions → add gray-background Chinese under each paragraph → first draft.
2. `quality_gate.py`: full local conservation checks (citation numbers, numeric values and units, mojibake, Chinese ratio) + LLM review only for suspicious blocks; corrections pass hard validation before being written back to the premium cache.
3. Rebuild the final PDF from the corrected cache.
4. `final_check.py` runs seven acceptance checks; on failure, rebuild once and re-check, and refuse delivery if it still fails.
5. `self_review.py` places the output beside the original and flags fragmented translations, broken sentences and mixed layout for code improvements.

Acceptance criteria and design trade-offs are in `docs/paper-layout-cases.md`. Known gaps (title/translation split across pages, cross-page tables, scanned PDF OCR, line numbers, three-column layouts) are listed there too, not hidden.

---

## 6. What is deliberately excluded

`venv313/` (virtual environment), `output/` (473 MB of generated PDFs and thumbnails), `premium-cache.json` and other translation caches, `*.bak-*` historical backups, sample PDFs / comparison PNGs, `vc_redist.x64.exe`, `pdf2zh-*.whl` and desktop `.lnk` files (machine-specific absolute paths) are all excluded by `.gitignore` and remain in the local development directory.

The icon `pdf-translate.ico` and its text form `assets/pdf-translate.ico.base64` are committed; `make_shortcuts.py` treats the icon as optional and falls back to the system default.

The single exception to the PDF/PNG exclusion is the demo output under `samples/`, explicitly whitelisted in `.gitignore` so people can see a real result. Everything else — including the 166 KB `make_fidelity.py`, the 61 KB `make_doc2x_style.py`, the 34.6 KB `final_check.py`, `samples/` and the docs — is in the repository; `git clone` plus section 3 reproduces the setup.

---

## 7. Privacy and license

- No API keys, account credentials or private files are included; `ai-config.json` is an empty-value template.
- The logic that reads `~/.dsh/.credentials.yaml` is runtime credential discovery; no credential content is carried in the code.
- Code in this repository is released under the **MIT license** (see `LICENSE`): free to use, modify and commercialise, as long as the copyright and license notice are kept; provided without warranty.
- Third-party dependencies keep their original licenses. The optional `pdf2zh` package is not distributed here; if you install it to use the related helper scripts, comply with that project's own terms.
- The demo PDF contains a third-party paper whose text belongs to its original authors; the MIT license does not apply to that paper.

---

## 8. Status

Public since 2026-12-15, built and tested on Windows with Python 3.13. Issues and pull requests are welcome.
