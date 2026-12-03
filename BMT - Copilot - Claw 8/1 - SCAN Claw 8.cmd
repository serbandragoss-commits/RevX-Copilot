@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "REPORT=%SCRIPT_DIR%Bionic_Claw8_Last_Scan.txt"
set /p "CLOSE_BIONIC=Press ENTER to force-close the Bionic/LM Studio desktop UI and scan; type anything to cancel: "
if defined CLOSE_BIONIC (echo Scan cancelled.& pause& exit /b 0)
rem Force-close desktop UI only. Deliberately exclude lms.exe so the estimator CLI/server remains available.
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$targets=Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -match '^(LM Studio|LMStudio|Bionic|Bionic.*)$' -and $_.ProcessName -notmatch '^lms(\.exe)?$' }; if ($targets) { $targets | Stop-Process -Force -ErrorAction SilentlyContinue }"
timeout /t 2 /nobreak >nul
where py >nul 2>nul
if errorlevel 1 (set "PYTHON=python") else (set "PYTHON=py -3")
%PYTHON% "%SCRIPT_DIR%..\BMT - Copilot - Windows\bionic_model_tuner_windows.py" --profile claw8 %* > "%REPORT%" 2>&1
set "RESULT=%ERRORLEVEL%"
type "%REPORT%"
if not "%RESULT%"=="0" echo Scan failed with exit code %RESULT%.
pause
exit /b %RESULT%
