@echo off
rem Desktop entry: the engine registers its own location in
rem %LOCALAPPDATA%\pdf2zh-engine.txt, so moving the engine folder needs
rem no change here.
setlocal EnableDelayedExpansion
set "REG=%LOCALAPPDATA%\pdf2zh-engine.txt"
if not exist "%REG%" goto :noreg
set "ENGINEDIR="
for /f "usebackq delims=" %%i in ("%REG%") do set "ENGINEDIR=%%i"
rem Strip a possible UTF-8 BOM, then trailing spaces (both break the path).
if not exist "%ENGINEDIR%drop_translate.bat" set "ENGINEDIR=%ENGINEDIR:~1%"
:trim
if "!ENGINEDIR:~-1!"==" " (
  set "ENGINEDIR=!ENGINEDIR:~0,-1!"
  goto :trim
)
if exist "%ENGINEDIR%drop_translate.bat" goto :run
echo Engine location is invalid: %ENGINEDIR%
pause
exit /b 1
:noreg
echo Engine location file not found: %REG%
echo Run drop_translate.bat once inside pdf2zh-demo to register it.
pause
exit /b 1
:run
call "%ENGINEDIR%drop_translate.bat" %*
