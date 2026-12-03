@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "REPORT=%SCRIPT_DIR%Bionic_Model_Tuner_Last_Scan.txt"
set /p "CLOSE_BIONIC=Close all LM Studio/Bionic windows and processes before scan? Press ENTER to continue, or type N to cancel: "
if /i "%CLOSE_BIONIC%"=="N" (echo Scan cancelled.& pause& exit /b 0)
rem Close desktop UI only. Do not terminate lms.exe server/CLI processes.
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$names=@('LM Studio','Bionic'); Get-Process -ErrorAction SilentlyContinue | Where-Object { $names -contains $_.ProcessName } | Stop-Process -Force -ErrorAction SilentlyContinue"
timeout /t 2 /nobreak >nul
where py >nul 2>nul
if errorlevel 1 (set "PYTHON=python") else (set "PYTHON=py -3")
%PYTHON% "%SCRIPT_DIR%bionic_model_tuner_windows.py" --profile windows %* > "%REPORT%" 2>&1
set "RESULT=%ERRORLEVEL%"
type "%REPORT%"
if not "%RESULT%"=="0" echo Scan failed with exit code %RESULT%.
pause
exit /b %RESULT%
