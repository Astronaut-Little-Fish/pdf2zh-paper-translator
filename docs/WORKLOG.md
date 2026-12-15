# 工作整理：这套工具是怎么做出来的

按开发线索梳理，不写流水账。每条后面标了可核对的依据（目录里的文件、备份名、报告名）。时间跨度 2026-12-11 ~ 12-14，入口脚本最后修于 12-14 上午，桌面中转脚本 12-14 定稿。

---

## 1. 先把 pdf2zh 在本机跑通

本机 Windows 应用程序控制策略会拦截 `uv` 生成的 launcher exe，CLI 入口还会连带导入 BabelDOC 里一个被拦截的扩展模块。解决方式写在 `run_pdf2zh.py`：直接调底层 `pdf2zh.high_level.translate`，并把 VC++ 运行库目录加进 DLL 搜索路径。附带产物 `vc_redist.x64.exe`、`pdf2zh-1.9.11-py3-none-any.whl`（本地安装用，不入库）。

*依据：`run_pdf2zh.py` 文件头说明。*

## 2. 试过两条排版路线，最后选了「保真」

- **逐句交错对照**（`make_sentence_bilingual.py`）：同页内一句英文一句中文，用 pdf2zh 环境里验证过的 Bing 后端逐句翻译，另出 PDF/HTML。
- **Doc2X 式块级重排**（`make_doc2x_style.py`）：三层流水线（PyMuPDF 版面抽取 / 可插拔翻译后端 / A4 流式重排），带学术术语表、公式·引用·URL 占位保护、前后块上下文和翻译缓存。
- **最终路线：保真**（`make_fidelity.py`）。用户口径很明确——发来什么排版就输出什么排版。所以正文块用 `show_pdf_page + clip` 矢量复制，字体、斜体、数学符号、数字、引用编号一律不重新渲染；插图区域整块矢量复制不翻译不重编码；只在正文段落下方紧跟一段浅灰底中文。所有判断只用「相对字号 + 文本特征 + 空间聚类」，不针对某篇论文写死规则。

*依据：三个文件各自的模块说明；`make_fidelity.py.bak-before-layout`、`make_doc2x_style.py.bak-before-crop`。*

## 3. 翻译通道与缓存治理（踩坑最多的一块）

`make_doc2x_style.py` 里做了可插拔后端（`fast` 缓存优先 / `ai` 免密钥 / `llm` 自备 key 的 OpenAI 兼容端点 / `bing` 段落机翻），精译结果沉淀进 `premium-cache.json`，越用越快。

缓存被污染过、也被重复条目和机翻口径坑过，从备份名能看出治理顺序：`bak-polluted` → `bak-universal` → `bak-bing-20261212` → `bak-ai1-20261212` → `bak-dup211617` → `bak-before-poison-20261212` → `bak-qa` → `bak-v2` → `bak-before-purge`。`quality_gate.py` 里专门修了 `parse_review` 的「N OK」污染 bug。

**最终口径：只保留大模型档**（DeepSeek 逐块精译 + 语义质检 + 重建）。`drop_translate.py` 会把传进来的 `fast`/`cache`/`ai` 一律忽略并打印提示，不再产出机翻口径的稿子。

*依据：`drop_translate.py.bak-before-llm-lock`、`premium-cache.json.bak-*`、`translation-cache*.json.bak-*`、`quality_gate.py` 模块说明。*

## 4. 版面判断从正则换成「本地铁律 + 大模型」

靠正则判块角色会漏：实测 MobiCom 论文有 11 条参考文献被当成正文翻译，因为 PyMuPDF 把多个条目合成一块，块首不再是 `[12]`，原判据直接失效。`layout_ai.py` 改成让大模型读懂每块文字判角色和「译不译」，本地只保留三条铁律：公式块永远不动、图区永远整块搬、无文字块不送审；本地规则能定死的 76~84% 不花 token 问模型。

配套的 `docs/paper-layout-cases.md` 把六大模板家族（IEEE conf / CVPR·ICCV / ACM sigconf / AAAI / NeurIPS·ICLR·ICML / Springer·Elsevier·MDPI）、A~D 四组结构性情形、验收口径、缺口优先级全部列成表，新论文先判家族再对照规则覆盖情况。

*依据：`layout_ai.py` 模块说明、`docs/paper-layout-cases.md` §1/§2/§5。*

## 5. 质检与验收：从「查缓存」升级到「查成品」

分四层叠起来：

| 层 | 文件 | 干什么 |
|---|---|---|
| L1 | `quality_gate.py` | 全量本地确定性守恒检查：引用编号 / 数值单位 / 残留标签 / 乱码 / 中文占比 / 异常膨胀 |
| L2 | `quality_gate.py` | AI 语义监督只复核可疑块，批量一次返回需改的块 |
| L3 | `quality_gate.py` | 修正过硬校验后写回精译缓存，下一篇同类论文直接命中 |
| 成品验收 | `final_check.py` | 七项硬检查：覆盖 / 守恒 / 公式 / 图片 / 排版 / 版面流 / 报告 |

第 6 项「版面流」是逐页人眼对比总结出来的：**1~5 全 PASS 也可能整段丢字**（实测 ICCV 第 3 页丢 11 行仍 PASS），所以必须单列。`final_check.py` 的迭代线索：`bak-before-grayfix`（灰底压字）→ `bak-before-fix-20261214-1020` → `bak-before-fix-20261214-1300`。

再加一道内容层自查 `self_review.py`：Wi-Mesh 那一版六项全 PASS，成品里却有「模型 然后在……中测试它」这种碎片，机器判不出来、人一眼就知道不对，所以末尾让本地规则筛可疑块、大模型判「碎片 / 完整」、按页出清单。

人眼对照工具：`diff_review.py`（建原文页→成品页映射、拼并排对照图）、`audit_compare.py`（逐页体检只出数据不改文件）。

*依据：`final_check.py` / `quality_gate.py` / `self_review.py` 模块说明，`diff_review.py`、`audit_compare.py`。*

## 6. 编排层与「不交付不合格成品」

`translate_paper.py` 把上面几层串成普适一键流程：保真排版生成初版 → AI 质检 → 用修正缓存重建 → 成品验收（不过就回排版模块重建再复验）→ 成品自查出清单。

关键决策：**验收没过就不能把成品留在原目录冒充成果**，因为文件在用户就会以为成功了，点开才发现缺译文；所以改名成 `*-FAILED.pdf` 一眼可辨，并返回非零退出码。

*依据：`translate_paper.py` 第 4 步注释、`translate_paper.py.bak-before-fix-20261214-1020`、`self_review.py.bak-before-fix-20261214-1020`。*

## 7. 桌面拖入口的工程化

- `drop_translate.bat` 用 `%~dp0` 解析自身目录，整个引擎目录可搬家；跑一次就把位置写进 `%LOCALAPPDATA%\pdf2zh-engine.txt`。
- 桌面「论文拖入翻译.bat」读注册文件再 call 引擎，会剥离 BOM 和尾部空格（两者都会让路径失效）；注册文件不存在时给出明确提示而不是闪退。
- 参数 `%*` 原样转发给 `drop_translate.py`，路径收集、去重、跳过 `-bilingual.pdf` 输出、自动打开结果都在 Python 里做。
- `.lnk` 用 `make_shortcuts.py` 以系统「命令提示符」快捷方式为模板克隆改写（pylnk3，不调 COM），带自检与读回校验；从零拼出的 lnk 经 ShellExecuteEx 实测打不开，模板法才能用。

*依据：`drop_translate.bat.bak-engine`、`drop_translate.bat.bak-before-fix-20261214-1020`、桌面 `论文拖入翻译.bat.bak-engine`、`make_shortcuts.py` 注释。*

## 8. 回归验证覆盖的版式

`output/` 里留下了成体系的验收报告（本仓库 `samples/` 收了 3 份样例），覆盖：Attention Is All You Need（单栏 NeurIPS 风格）、Person-in-WiFi ICCV2019（CVF 双栏，多个 t16~t18d / final / probe 探针版本）、MM-Fi NeurIPS2023、Wi-Mose 2021、DT-Pose 2025、Wi-Mesh SenSys2022、PerceptAlign MobiCom2026、C-MambaPose 2026、AdaPose 2023、GenHPE 2025、WiFi-Sensing-Survey 2025。回归目录 `regress2`~`regress8` 记录了一轮轮重跑结果。

---

## 当前状态与遗留缺口

已完成：保真矢量复制、栏位判定与推进、整块裁图、公式/参考文献/图片/meta 不译、精译缓存、AI 版面判定、四层质检、七项成品验收、内容自查、桌面双入口、验收失败自动降级命名。

按 `docs/paper-layout-cases.md` §4 的优先级，仍待处理：

1. **D4 标题与译文分页**：标题块译文高度要计入 `need`，保证同页。
2. **A3 跨页续表**：上下页同结构表格各搬一次，或至少检测报告。
3. **C2 扫描件**：需要接 OCR，属大改；目前无文本层的 PDF 直接搬图，等于没翻译。
4. **A8 行号**（review 版左侧连续小数字）需规则丢弃。
5. **D3 精修**：末页/表格页整栏留白（`fill_free_cols` 已做几何补栏）。

其余未支持项：三栏（A6）、加密/权限限制 PDF（C5）、脚注单独处理（B13）、作者区两层文字重叠（C4）。
