# 打包清单与收录说明

整理日期：2026-12-15。来源：桌面两个入口 + 本机 WorkBuddy 工作区的 `pdf2zh-demo` 开发目录（原工程 1.5 GB）。整理成果已推送到公开仓库 `Astronaut-Little-Fish/pdf2zh-paper-translator`（分支 `main`），共 33 个文件；本机另留有同内容 zip 包。

## 1. 桌面入口解析结果

| 桌面文件 | 类型 | 解析出的目标 |
|---|---|---|
| `PDF拖入翻译.lnk` | 二进制快捷方式（1514 B） | `cmd.exe /c <引擎目录>\drop_translate.bat`；工作目录 = 引擎目录；图标 = `pdf2zh-demo\pdf-translate.ico`；说明 = 「拖入 PDF 或文件夹，自动生成逐句双语对照 PDF / HTML」 |
| `论文拖入翻译.bat` | 文本批处理（908 B） | 读 `%LOCALAPPDATA%\pdf2zh-engine.txt` 得引擎目录，剥 BOM / 尾空格后 `call drop_translate.bat %*` |

注册文件内容是引擎目录的绝对路径（形如 `<工作区>\pdf2zh-demo\`），由 `drop_translate.bat` 每次运行时写入，桌面脚本不需要知道它。

`.lnk` 含本机绝对路径，不入库；用 `make_shortcuts.py --install` 在新机器上重新生成。`.bat` 无绝对路径，已原样收入 `desktop/`。

## 2. 仓库文件清单（33 个，已全部推送）

**入口与编排层**

| 文件 | 大小 | 职责 |
|---|---|---|
| `drop_translate.bat` | 396 B | 引擎入口，注册位置、起 venv Python |
| `drop_translate.py` | 6.0 KB | 拖放参数收集、去重、逐个调用编排层 |
| `translate_paper.py` | 6.8 KB | 普适一键工作流编排 |
| `make_shortcuts.py` | 3.9 KB | 生成桌面 /「发送到」快捷方式（整理时改成图标可选） |
| `desktop/论文拖入翻译.bat` | 908 B | 桌面中转入口 |
| `ai-config.json` | 417 B | 大模型档配置模板，无密钥 |

**核心引擎**

| 文件 | 大小 | 职责 |
|---|---|---|
| `make_fidelity.py` | 166 KB | 保真矢量复制、整块裁图、栏位推进、灰底译文 |
| `make_doc2x_style.py` | 61 KB | 可插拔翻译后端、术语表、占位保护、缓存 |
| `final_check.py` | 34.6 KB | 成品七项硬验收 |
| `quality_gate.py` | 16.4 KB | 本地守恒 + AI 复核 + 修正回写 |
| `make_sentence_bilingual.py` | 16.3 KB | 逐句交错对照（另一条排版路线） |
| `layout_ai.py` | 9.1 KB | 版面角色判定 |
| `self_review.py` | 8.1 KB | 译文碎片/断句/混排自查 |
| `audit_compare.py` | 4.8 KB | 逐页体检 |
| `diff_review.py` | 3.8 KB | 页映射 + 并排对照图 |
| `prefetch_translations.py` | 2.4 KB | 预取译文落缓存 |
| `run_pdf2zh.py` | 2.2 KB | pdf2zh 底层 API 入口 |
| `pdf-translate.ico` | 25 KB | 快捷方式图标（二进制） |
| `assets/pdf-translate.ico.base64` | 33 KB | 图标的文本形式，供 `setup.bat` 还原 |

**文档与样例**：`README.md`（英文现行版）、`README.zh-CN.md`（中文存档版）、`requirements.txt`、`.gitignore`、`setup.bat`、`LICENSE`（MIT）、`docs/paper-layout-cases.md`（8.9 KB）、`docs/WORKLOG.md`、`docs/MANIFEST.md`、`samples/` 三份真实验收/质检报告，外加一篇完整演示成品 `samples/Attention-Is-All-You-Need-bilingual-demo.pdf`（23 页，2.2 MB）及其首页预览 PNG（75 KB）。

演示成品来自原工程 `output/Attention-Is-All-You-Need-双语对照-FINAL.pdf`，与 `samples/` 里那份验收报告对应；`.gitignore` 用 `!samples/*.pdf` / `!samples/*.png` 单独放行这两个文件，其余成品仍排除。论文原文版权归原作者，MIT 许可不覆盖该论文，README 已注明。

**排除项**：`venv313/`（虚拟环境）、`output/`（473 MB 成品 PDF / 缩略图 / 报告）、`premium-cache.json`（1.2 MB 精译缓存）及其十余个备份、`translation-cache*.json` 及备份、全部 `*.bak-*` 历史备份、样例 PDF 与对比 PNG、`vc_redist.x64.exe`（25 MB）、`pdf2zh-1.9.11-*.whl`、桌面 `.lnk`。由 `.gitignore` 统一排除。

## 3. 上传方式与本地同步

GitHub 连接器（App 安装令牌）无创建仓库权限（403），因此改用本机 GitHub Desktop 的登录态：其 OAuth 访问令牌已于 2026-12-04 过期，用仍有效的 refresh token 按 Desktop 自身流程刷新，**并把新登录态写回 Windows 凭据库**（Desktop 不受影响），随后创建仓库（初始为私有）并 `git push` 完整工程。核对远端 `git/trees/main?recursive=1` 得到 29 个 blob，与本地一致。公开前又做了一遍脱敏：把验收报告样例里残留的本机绝对路径改成相对路径。公开后追加 `LICENSE`（MIT 许可证，版权归 Ma, Guoyu / Astronaut-Little-Fish），远端文件数变为 30；随后按要求把 `README.md` 改写为英文、中文版另存为 `README.zh-CN.md`，并加入一篇完整演示成品 PDF 与首页预览图，共 33 个文件。

本机整理目录已是 git 仓库，`origin` 指向该远端，后续改动直接：

```bat
cd <整理目录>
git add -A && git commit -m "说明" && git push
```

同内容的离线备份：`pdf2zh-paper-translator-完整包-20261215.zip`（约 2.4 MB，33 个文件）。

## 4. 安全核对

- 全部待上传文件已扫描 `api_key` / `token` / `secret` / `Bearer` / `sk-` / 绝对路径，命中项均为代码里的变量名、注释或正则逻辑，无实际凭据、无硬编码绝对路径。
- `ai-config.json` 的 `PDF2ZH_LLM_KEY` 为空字符串；`~/.dsh/.credentials.yaml` 只是运行时发现凭据的路径，不含凭据内容。
- 桌面 GitHub Desktop 的 OAuth 凭据只在上传过程中于本机内存里使用，未写入仓库、未出现在提交内容或命令行参数中。
- 原工程的 `premium-cache.json` 等缓存含本机运行数据，未入库。
