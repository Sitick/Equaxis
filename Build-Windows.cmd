@echo off
setlocal
set "powershell=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"

echo Building the Equaxis Windows x64 ZIP...
"%powershell%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0packaging\windows\Build.ps1"
if not "%errorlevel%"=="0" goto failed

echo Building the Equaxis Windows x64 installer...
"%powershell%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0packaging\windows\Build-Setup.ps1"
if not "%errorlevel%"=="0" goto failed

echo.
echo Build complete. Results: "%~dp0dist"
pause
exit /b 0

:failed
set "buildExit=%errorlevel%"
echo.
echo Build failed with exit code %buildExit%.
pause
exit /b %buildExit%
