@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "REPORT=%SCRIPT_DIR%Bionic_Model_Tuner_Last_Apply.txt"
set "CONFIRM="
set /p "CONFIRM=Type APPLY exactly (uppercase) to tune verified local model defaults; anything else cancels: "
if not "%CONFIRM%"=="APPLY" (echo Apply cancelled. No settings changed.& pause& exit /b 0)
where py >nul 2>nul
if errorlevel 1 (set "PYTHON=python") else (set "PYTHON=py -3")
%PYTHON% "%SCRIPT_DIR%bionic_model_tuner_windows.py" --profile windows --apply --confirm APPLY %* > "%REPORT%" 2>&1
set "RESULT=%ERRORLEVEL%"
type "%REPORT%"
if not "%RESULT%"=="0" echo Apply failed with exit code %RESULT%.
pause
exit /b %RESULT%
