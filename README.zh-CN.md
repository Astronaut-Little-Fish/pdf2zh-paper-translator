# PDF 拖入翻译 · 保真双语论文工具

> 本文件是中文存档版；仓库的现行说明为 [英文 README.md](README.md)。


把 PDF（或一整个文件夹的 PDF）拖到桌面图标上，自动在原文件旁边生成 `<文件名>-bilingual.pdf`：**原排版一动不动，只在每个正文段落下方加一段浅灰底中文译文**。字体、字号、双栏/单栏、公式、图片、引用编号、参考文献全部原样保留。

这套东西原本散落在桌面和 `pdf2zh-demo` 开发目录里（原工程 1.5 GB）。本仓库是整理后的完整工程：桌面入口、编排层、全部核心源码、图标、版式经验库、验收样例、一篇完整演示成品与安装说明，共 33 个文件；虚拟环境、输出成品、缓存与历史备份不入库。详见 `docs/MANIFEST.md`。

---

## 一、桌面两个入口是什么关系

```
桌面「PDF拖入翻译.lnk」
   └─ cmd.exe /c  <引擎目录>\drop_translate.bat    （工作目录=引擎目录）
        ├─ 把自身所在目录写进 %LOCALAPPDATA%\pdf2zh-engine.txt（注册引擎）
        └─ venv313\Scripts\python.exe drop_translate.py %*

桌面「论文拖入翻译.bat」  ← 另一个轻量中转入口
   └─ 读 %LOCALAPPDATA%\pdf2zh-engine.txt 得到引擎目录
        └─ call <引擎目录>\drop_translate.bat %*
```

设计要点（都是踩过坑之后定下来的）：

- **引擎位置靠注册文件传递**，而不是写死在桌面脚本里：整个 `pdf2zh-demo` 目录搬到哪都不用改桌面入口。
- 中转 `.bat` 会剥离注册文件可能带的 UTF-8 BOM 和尾部空格，否则路径会失效。
- 参数用 `%*` 原样转发给 Python，路径拼接全在 Python 里做，避开 cmd 的引号、尾部反斜杠和代码页问题。
- `.lnk` 不手写二进制，而是由 `make_shortcuts.py` 以系统自带的「命令提示符」快捷方式为模板克隆改写（纯 Python + pylnk3，不调用 COM），并读回校验参数/图标/工作目录。实测从零拼出的 lnk 系统 Shell 打不开。

> 桌面上的 `.lnk` 含本机绝对路径，**不适合入库**；仓库里提供生成脚本，安装时按当前机器重新生成。

---

## 二、目录结构

| 路径 | 作用 |
|---|---|
| `drop_translate.bat` / `drop_translate.py` | 拖放入口：收集 PDF / 文件夹、去重、跳过已生成的 `-bilingual.pdf`、逐个调用编排层、自动打开结果 |
| `translate_paper.py` | 普适一键工作流编排（保真排版 → AI 质检 → 重建 → 成品验收 → 成品自查） |
| `make_fidelity.py` | 核心引擎：矢量复制原文块、整块裁图、按栏位推进、段下加灰底译文 |
| `quality_gate.py` | L1 本地守恒检查 + L2 AI 语义复核 + L3 修正回写精译缓存 + L4 报告 |
| `final_check.py` | 成品 PDF 七项硬验收（覆盖/守恒/公式/图片/排版/版面流/报告） |
| `self_review.py` | 内容层自查，挑「碎片化译文、断句、混排」这类验收抓不到的问题 |
| `layout_ai.py` | 版面角色判定：本地铁律定死大部分，看不懂的才送大模型 |
| `make_doc2x_style.py` | 可插拔翻译后端与学术术语表、公式/引用/URL 占位保护、翻译缓存 |
| `make_shortcuts.py` | 生成桌面 /「发送到」快捷方式，带自检和 `--install` |
| `desktop/论文拖入翻译.bat` | 桌面中转入口原文（建议复制到桌面） |
| `ai-config.json` | 大模型档配置模板（**不含任何密钥**） |
| `docs/paper-layout-cases.md` | 版式情况库：六大模板家族、结构性情形清单、验收口径、缺口优先级 |
| `docs/WORKLOG.md` | 项目做过的工作整理（按开发线索梳理） |
| `docs/MANIFEST.md` | 完整文件清单与排除项说明 |
| `LICENSE` | MIT 开源许可证 |
| `samples/` | 一篇完整双语成品 PDF、首页预览图、三份真实产出的验收 / 质检报告样例 |

辅助工具：`audit_compare.py`（逐页体检）、`diff_review.py`（原文↔成品页映射 + 拼对照图）、`prefetch_translations.py`（预取译文落缓存）、`run_pdf2zh.py`（pdf2zh 底层 API 入口）、`make_sentence_bilingual.py`（逐句交错对照，另一套排版实验）。

---

## 三、安装（Windows）

1. 装 Python 3.13，把本仓库 clone 到一个**不带空格、路径稳定**的目录。
2. 双击 `setup.bat`（或手工执行下面几行）：

```bat
python -m venv venv313
venv313\Scripts\python.exe -m pip install -r requirements.txt
venv313\Scripts\python.exe make_shortcuts.py --install
```

3. `setup.bat` 还会：可选地从 `assets/pdf-translate.ico.base64` 还原图标（仓库里已有 `pdf-translate.ico` 本体，缺图标资产也能用系统默认图标）、把 `desktop/论文拖入翻译.bat` 复制到桌面、注册 `%LOCALAPPDATA%\pdf2zh-engine.txt`。
4. 运行过一次 `drop_translate.bat` 后，两个桌面入口就都指向当前仓库目录了。

**密钥（可选，但推荐）**：填 `ai-config.json` 里的 `PDF2ZH_LLM_KEY`，或设环境变量 `DEEPSEEK_API_KEY` / `PDF2ZH_LLM_KEY`。默认走 DeepSeek 官方端点 `https://api.deepseek.com/v1`、模型 `deepseek-chat`。代码也支持从 `~/.dsh/.credentials.yaml` 自动发现 Harness 里配置的 key；**这些凭据只在本机读取，绝不入库**。

不配 key 也能跑本地流程，但译文质量会下降；`drop_translate.py` 目前锁定大模型档，其他档位传进去会被忽略并提示。

---

## 四、用法

- **最常用**：把 1 个 PDF、多个 PDF，或整个文件夹拖到桌面「PDF拖入翻译」图标上。
- **右键**：PDF → 发送到 → 逐句双语翻译（由 `make_shortcuts.py --install` 生成）。
- **命令行**：

```bat
venv313\Scripts\python.exe translate_paper.py 论文.pdf --label bilingual
venv313\Scripts\python.exe translate_paper.py 论文.pdf --no-ai --preview-only
venv313\Scripts\python.exe final_check.py 原文.pdf 成品.pdf --outdir output --thumbs
```

结果落在原 PDF 旁边：`<文件名>-bilingual.pdf`，同时产出首页预览、qa-report、final-check 报告、self-review 清单与逐页缩略图。**验收不通过时成品会被改名成 `*-FAILED.pdf`，不会冒充成功成果**。

可用环境变量：`PDF2ZH_PAGES`（默认 all）、`PDF2ZH_THREADS`（默认 3）、`PDF2ZH_LABEL`（默认 bilingual）、`PDF2ZH_ORDER`（默认 en-first）、`PDF2ZH_NO_OPEN`、`PDF2ZH_NO_HOLD`、`PDF2ZH_LLM_MODEL` / `PDF2ZH_LLM_BASE` / `PDF2ZH_LLM_CONCURRENCY`。

---

## 五、工作流（为什么这么做）

1. `make_fidelity.py`：PyMuPDF 解析版面 → 判定单/双栏与块角色 → 原文矢量复制、图区整块裁图 → 段下加灰底中文 → 生成初版。
2. `quality_gate.py`：全量本地守恒检查（引用编号、数值单位、乱码、中文占比）+ 只把可疑块交大模型复核，修正经硬校验后写回精译缓存。
3. 用修正后的缓存重建最终 PDF。
4. `final_check.py` 七项成品验收；不通过则回到排版模块重建一次后复验，仍不通过就拒绝交付。
5. `self_review.py` 把成品和原文摆在一起，挑译文碎片/断句/混排，产出清单供改代码用。

验收口径与设计取舍详见 `docs/paper-layout-cases.md`。已知缺口（标题与译文分页、跨页续表、扫描件 OCR、行号、三栏）也列在那份文档里，没有隐藏。

---

## 六、仓库里刻意不收的东西

`venv313/`（虚拟环境）、`output/`（473 MB 成品 PDF 与缩略图）、`premium-cache.json` 等翻译缓存、`*.bak-*` 历史备份、样例 PDF / 对比 PNG、`vc_redist.x64.exe`、`pdf2zh-*.whl`、桌面 `.lnk`（含本机绝对路径）—— 全部由 `.gitignore` 排除。这些文件留在本地开发目录，不进版本库。

图标 `pdf-translate.ico` 与其文本形式 `assets/pdf-translate.ico.base64` 都已入库；`make_shortcuts.py` 已改为图标可选，缺图标时快捷方式用系统默认图标。

其余 33 个文件（含 `make_fidelity.py` 166 KB、`make_doc2x_style.py` 61 KB、`final_check.py` 34.6 KB 等大模块、`samples/` 与文档）全部在仓库里，`git clone` 后按第三节安装即可复现。

---

## 七、隐私与许可

- 不含任何 API key、账号凭据、个人隐私文件；`ai-config.json` 只是空值模板。
- 源码里读取本机 `~/.dsh/.credentials.yaml` 的逻辑属于「运行时发现凭据」，不携带凭据内容。
- 本仓库代码以 **MIT 许可证**开源（见 `LICENSE`）：可自由使用、修改、商用，只需保留版权和许可声明，且不提供任何担保。
- 第三方依赖各自遵循其原始许可。可选的 `pdf2zh` 未随仓库分发；若自行安装并启用相关辅助脚本，需另行遵守该项目自身的许可条款。
- `samples/` 里的演示成品 PDF 含第三方论文原文，版权归原作者所有，MIT 许可不适用于该论文；文件仅用于展示翻译效果。
