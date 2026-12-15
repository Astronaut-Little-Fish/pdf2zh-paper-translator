# 打包清单与收录说明

整理日期：2026-12-15。来源：桌面两个入口 + 本机 WorkBuddy 工作区的 `pdf2zh-demo` 开发目录（原工程 1.5 GB）。

## 1. 桌面入口解析结果

| 桌面文件 | 类型 | 解析出的目标 |
|---|---|---|
| `PDF拖入翻译.lnk` | 二进制快捷方式（1514 B） | `cmd.exe /c <引擎目录>\drop_translate.bat`；工作目录 = 引擎目录；图标 = `pdf2zh-demo\pdf-translate.ico`；说明 = 「拖入 PDF 或文件夹，自动生成逐句双语对照 PDF / HTML」 |
| `论文拖入翻译.bat` | 文本批处理（908 B） | 读 `%LOCALAPPDATA%\pdf2zh-engine.txt` 得引擎目录，剥 BOM / 尾空格后 `call drop_translate.bat %*` |

注册文件内容是引擎目录的绝对路径（形如 `<工作区>\pdf2zh-demo\`），由 `drop_translate.bat` 每次运行时写入，桌面脚本不需要知道它。

`.lnk` 含本机绝对路径，不入库；用 `make_shortcuts.py --install` 在新机器上重新生成。`.bat` 无绝对路径，已原样收入 `desktop/`。

## 2. 本地完整包（zip / 本地 git 仓库）

**入口与编排层**

| 文件 | 大小 | 职责 |
|---|---|---|
| `drop_translate.bat` | 396 B | 引擎入口，注册位置、起 venv Python |
| `drop_translate.py` | 6.0 KB | 拖放参数收集、去重、逐个调用编排层 |
| `translate_paper.py` | 6.8 KB | 普适一键工作流编排 |
| `make_shortcuts.py` | 3.6 KB | 生成桌面 /「发送到」快捷方式（整理时改成图标可选） |
| `desktop/论文拖入翻译.bat` | 908 B | 桌面中转入口 |
| `ai-config.json` | 417 B | 大模型档配置模板，无密钥 |

**核心引擎（体积较大，仅本地包收录）**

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

**文档与样例**：`README.md`、`requirements.txt`、`.gitignore`、`setup.bat`、`docs/paper-layout-cases.md`（8.9 KB）、`docs/WORKLOG.md`、`docs/MANIFEST.md`、`samples/` 三份真实验收/质检报告。

**排除项**：`venv313/`（虚拟环境）、`output/`（473 MB 成品 PDF / 缩略图 / 报告）、`premium-cache.json`（1.2 MB 精译缓存）及其十余个备份、`translation-cache*.json` 及备份、全部 `*.bak-*` 历史备份、样例 PDF 与对比 PNG、`vc_redist.x64.exe`（25 MB）、`pdf2zh-1.9.11-*.whl`、桌面 `.lnk`。由 `.gitignore` 统一排除。

## 3. GitHub 仓库实际推送的文件

GitHub 连接器按「逐文件推送文本内容」工作，无法直接推 1.5 GB 工程或二进制。因此远端仓库收录**工程说明 + 入口层 + 安装脚本 + 版式经验库**：

```
README.md  requirements.txt  .gitignore  setup.bat  ai-config.json
drop_translate.bat  drop_translate.py  translate_paper.py  make_shortcuts.py
desktop/论文拖入翻译.bat
docs/paper-layout-cases.md  docs/WORKLOG.md  docs/MANIFEST.md
```

上面第 2 节「核心引擎」表里的 13 个大文件、`samples/` 与图标资产保留在**本地完整包**（zip / 本地 git 仓库）中，两者路径一致，把本地包的文件直接放进远端仓库根目录即可补齐。

**补齐方法**（本机已装 git 与 GitHub Desktop，凭据走本机）：

```bat
cd <本地完整包目录>
git remote add origin https://github.com/Astronaut-Little-Fish/<仓库名>.git
git push -u origin main
```

整理目录已 `git init` 并提交过一次，remote 由使用者按实际仓库名添加。

## 4. 安全核对

- 全部待上传文件已扫描 `api_key` / `token` / `secret` / `Bearer` / `sk-` / 绝对路径，命中项均为代码里的变量名、注释或正则逻辑，无实际凭据、无硬编码绝对路径。
- `ai-config.json` 的 `PDF2ZH_LLM_KEY` 为空字符串；`~/.dsh/.credentials.yaml` 只是运行时发现凭据的路径，不含凭据内容。
- 原工程的 `premium-cache.json` 等缓存含本机运行数据，未入库。
