@echo off
rem Resolve the engine from this script's own folder: the whole pdf2zh-demo
rem directory can be moved anywhere without editing this file.
set "HERE=%~dp0"
rem Register the engine location for the desktop entry point.
> "%LOCALAPPDATA%\pdf2zh-engine.txt" echo %HERE%
set "PDF2ZH_ENGINE=llm"
"%HERE%venv313\Scripts\python.exe" "%HERE%drop_translate.py" %*
if errorlevel 1 pause
