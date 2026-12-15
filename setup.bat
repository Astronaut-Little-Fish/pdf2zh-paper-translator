@echo off
chcp 65001 >nul
setlocal
set "HERE=%~dp0"
cd /d "%HERE%"

echo === PDF 拖入翻译 · 一键安装 ===
echo 引擎目录: %HERE%
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没找到 python，请先安装 Python 3.13 并加入 PATH。
  pause
  exit /b 1
)

if not exist "venv313\Scripts\python.exe" (
  echo [1/6] 创建虚拟环境 venv313 ...
  python -m venv venv313 || goto :failed
) else (
  echo [1/6] 虚拟环境已存在，跳过。
)

echo [2/6] 安装依赖 ...
"venv313\Scripts\python.exe" -m pip install -r requirements.txt || goto :failed

echo [3/6] 还原图标 pdf-translate.ico ...
if exist "assets\pdf-translate.ico.base64" (
  "venv313\Scripts\python.exe" -c "import base64,pathlib; p=pathlib.Path('assets/pdf-translate.ico.base64'); q=pathlib.Path('pdf-translate.ico'); q.write_bytes(base64.b64decode(p.read_text().strip()))" || goto :failed
) else if exist "pdf-translate.ico" (
  echo       图标已在，跳过还原。
) else (
  echo       没有图标资产，快捷方式将使用系统默认图标。
)

echo [4/6] 注册引擎位置 ...
> "%LOCALAPPDATA%\pdf2zh-engine.txt" echo %HERE%

echo [5/6] 生成桌面 / 发送到菜单快捷方式 ...
"venv313\Scripts\python.exe" make_shortcuts.py --install || goto :failed

echo [6/6] 复制桌面中转脚本 ...
if exist "desktop" (
  copy /Y "desktop\*.bat" "%USERPROFILE%\Desktop\" >nul
)

echo.
echo 完成。把 PDF 拖到桌面「PDF拖入翻译」图标即可。
echo 若要启用高质量译文，请在 ai-config.json 填 PDF2ZH_LLM_KEY，
echo 或设置环境变量 DEEPSEEK_API_KEY。
echo.
pause
exit /b 0

:failed
echo.
echo [失败] 安装未完成，请看上面的错误信息。
pause
exit /b 1
